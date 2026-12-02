# -*- coding: utf-8 -*-
"""
主动学习飞轮（Active Learning Flywheel）
============================================================
把「AI 静态打分、人工被动排队」升级为「模型主动挑最值得看的样本 + 标注回流训练」。

★ 建模诚实性（math-modeling-coder 准则）：
  · 冷启动无人工标签 → 用现有 2,889 条已策展纹样作**单类质心**，
    以「离质心的归一化距离」当不确定性；如实标注 mode=centroid。
  · 只有人工/review_record 真实回流 ≥ MIN_FEEDBACK 条后，才训练逻辑回归，
    切换 mode=logistic，用预测熵 H(p) 当不确定性。
  · 负样本只来自真实规则拒绝 / 人工驳回；正样本来自已入库纹样 / 人工通过。
    绝不编造标签、不编造漂亮的上升曲线；学习曲线上的每个点来自一次真实训练。

不确定性 → 人工队列优先级：不确定性越高越靠前（把人力花在最拿不准的样本上）。
模型置信度不改变「AI 高分≠自动入库」——归档仍由归档器按批次执行。
"""
import json
import math

from . import config, repo
from .models import now

try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:
    np = None
    _HAS_NUMPY = False

# 特征名固定顺序，训练与推理必须一致；维度变更需升模型版本。
FEATURE_NAMES = (
    "rule_hit_count", "has_hard_reject", "has_forbidden",
    "ai_a1", "ai_a2", "ai_a3", "ai_a4", "ai_a5", "ai_total",
    "field_fill_rate", "desc_len_norm", "has_image", "has_source_url",
    "name_len_norm", "has_meaning", "has_craft",
)
DIM = len(FEATURE_NAMES)
MIN_FEEDBACK = 8          # 真实回流达到此数才训练逻辑回归
_EPS = 1e-9


def _num(x, lo=0.0, hi=1.0):
    try:
        v = float(x)
    except (TypeError, ValueError):
        v = 0.0
    if math.isnan(v) or math.isinf(v):
        v = 0.0
    return max(lo, min(hi, v))


def extract_features(norm, rule_result=None, ai_result=None):
    """从候选记录真实字段提取数值特征向量（不依赖外部模型）。"""
    norm = norm or {}
    rule_result = rule_result or {}
    ai_result = ai_result or {}
    hits = rule_result.get("hits") or []
    hit_count = sum(1 for h in hits if h.get("hit"))
    scores = {s.get("item_code") or s.get("code"): s.get("score", 0)
              for s in (ai_result.get("scores") or [])}

    fields = ["name", "category", "ethnicity", "village", "craft", "color",
              "description", "meaning", "features", "region", "cultural_origin"]
    filled = sum(1 for k in fields if str(norm.get(k, "")).strip())
    fill_rate = filled / float(len(fields))
    desc = str(norm.get("description", ""))
    name = str(norm.get("name", ""))

    vec = [
        _num(hit_count, 0, 7),
        1.0 if rule_result.get("hard_reject") else 0.0,
        1.0 if rule_result.get("forbidden") else 0.0,
        _num(scores.get("A1", 50)) / 100.0,
        _num(scores.get("A2", 50)) / 100.0,
        _num(scores.get("A3", 50)) / 100.0,
        _num(scores.get("A4", 50)) / 100.0,
        _num(scores.get("A5", 50)) / 100.0,
        _num(ai_result.get("total", 50)) / 100.0,
        _num(fill_rate),
        _num(min(1.0, len(desc) / 200.0)),
        1.0 if str(norm.get("image", "")).strip() else 0.0,
        1.0 if str(norm.get("source_url", "")).strip() else 0.0,
        _num(min(1.0, len(name) / 12.0)),
        1.0 if str(norm.get("meaning", "")).strip() else 0.0,
        1.0 if str(norm.get("craft", "")).strip() else 0.0,
    ]
    assert len(vec) == DIM
    return vec


def extract_pattern_features(row):
    """从已策展 pattern 行构造特征（无规则/AI 记录时用中性值）。
    用于冷启动质心：这些是真实存在、已通过既有流程的纹样。"""
    norm = {
        "name": row.get("name", ""), "category": row.get("category", ""),
        "ethnicity": row.get("ethnicity", ""), "village": row.get("village", ""),
        "craft": row.get("craft", ""), "color": row.get("color", ""),
        "description": row.get("description", ""), "meaning": row.get("meaning", ""),
        "features": row.get("features", ""), "region": row.get("region", ""),
        "cultural_origin": row.get("cultural_origin", ""),
        "image": row.get("image", ""),
        "source_url": (repo.q1("SELECT source_url FROM pattern_source WHERE pattern_id=?",
                               (row["id"],)) or {}).get("source_url", ""),
    }
    # 已策展样本：规则视为全过、AI 中性（避免用未训练的旧分污染质心）
    return extract_features(norm, {}, {})


# ==================== 冷启动质心 ====================

def compute_centroid(limit=2889):
    """用已入库纹样计算单类质心与逐维标准差（真实数据）。"""
    if not _HAS_NUMPY:
        return None
    rows = repo.q("SELECT * FROM pattern WHERE display!=0 ORDER BY id LIMIT ?", (limit,))
    if len(rows) < 10:
        return None
    X = np.array([extract_pattern_features(r) for r in rows], dtype=float)
    mu = X.mean(axis=0)
    sigma = X.std(axis=0)
    sigma[sigma < _EPS] = _EPS  # 常数列给极小标准差，避免除零
    return {"mu": mu.tolist(), "sigma": sigma.tolist(), "n": len(rows)}


def centroid_uncertainty(vec, centroid):
    """到质心的归一化距离 → 不确定性 [0,1]。离得越远越不确定。"""
    if not _HAS_NUMPY or not centroid:
        return 0.5
    x = np.array(vec, dtype=float)
    mu = np.array(centroid["mu"], dtype=float)
    sigma = np.array(centroid["sigma"], dtype=float)
    d = float(np.sqrt(np.mean(((x - mu) / sigma) ** 2)))  # 归一化均方距离
    # d≈1 为质心附近正常；越大越不确定。sigmoid 映射到 (0,1)
    return _num(1.0 / (1.0 + math.exp(-(d - 1.0))), 0.0, 1.0)


# ==================== 逻辑回归（numpy）====================

def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def train_logistic(X, y, pos_weight=1.0, iters=400, lr=0.15, l2=1e-3):
    """带类别权重的逻辑回归，梯度下降。返回权重与截距。"""
    n, d = X.shape
    # 标准化
    mu = X.mean(axis=0)
    sigma = X.std(axis=0)
    sigma[sigma < _EPS] = _EPS
    Xs = (X - mu) / sigma
    w = np.zeros(d)
    b = 0.0
    # 类别平衡权重：少数类加权
    neg = max(1, int((y == 0).sum()))
    pos = max(1, int((y == 1).sum()))
    w0 = pos_weight * neg / float(pos + neg) if pos <= neg else pos_weight * neg / float(pos + neg)
    weights = np.where(y == 1, min(3.0, pos / float(neg)), 1.0)
    for _ in range(iters):
        z = Xs.dot(w) + b
        p = _sigmoid(z)
        diff = (p - y) * weights
        gw = Xs.T.dot(diff) / n + l2 * w
        gb = float(diff.mean())
        w -= lr * gw
        b -= lr * gb
    return {"w": w.tolist(), "b": float(b), "mu": mu.tolist(), "sigma": sigma.tolist()}


def logistic_predict(vec, params):
    if not _HAS_NUMPY or not params:
        return 0.5
    x = (np.array(vec, dtype=float) - np.array(params["mu"])) / np.array(params["sigma"])
    z = float(x.dot(np.array(params["w"])) + params["b"])
    return _num(_sigmoid(np.array(z)), 0.0, 1.0)


def entropy_uncertainty(p):
    """预测熵 H(p)，归一化到 [0,1]；p=0.5 最不确定。"""
    p = min(1.0 - _EPS, max(_EPS, float(p)))
    h = -p * math.log(p) - (1 - p) * math.log(1 - p)
    return _num(h / math.log(2.0), 0.0, 1.0)


# ==================== 反馈回流 ====================

def record_feedback(item_id, label, source, operator=""):
    """写入一条真实标注。label: 1 通过 / 0 拒绝。"""
    item = repo.get_item_by_id(item_id)
    if not item:
        return None
    try:
        norm = json.loads(item.get("normalized_json") or "{}")
    except (ValueError, TypeError):
        norm = {}
    ai = {"scores": repo.list_ai_scores(item_id),
          "total": 0}
    arow = repo.q1("SELECT score FROM review_record WHERE item_id=? AND stage='ai' "
                   "ORDER BY record_id DESC LIMIT 1", (item_id,))
    if arow:
        ai["total"] = float(arow["score"])
    rule_hits = repo.list_rule_hits(item_id)
    rule_result = {"hits": rule_hits,
                   "hard_reject": any((h.get("rule_code") or h.get("rule")) in ("R1", "R3", "R6", "R7")
                                      and h.get("hit") for h in rule_hits)}
    vec = extract_features(norm, rule_result, ai)
    repo.add_al_feedback({
        "item_id": item_id, "features_json": json.dumps(vec),
        "label": int(label), "source": source, "operator": operator,
        "created_at": now(),
    })
    return vec


# ==================== 训练 ====================

def train(force=False):
    """用真实反馈训练模型；样本不足时保留质心模式。返回训练报告。"""
    if not _HAS_NUMPY:
        return {"ok": False, "reason": "numpy 未安装，主动学习不可用"}
    fb = repo.list_al_feedback()
    pos = [f for f in fb if f["label"] == 1]
    neg = [f for f in fb if f["label"] == 0]
    report = {"ok": True, "feedback_total": len(fb), "n_pos": len(pos), "n_neg": len(neg)}

    if len(fb) < MIN_FEEDBACK or not pos or not neg:
        centroid = compute_centroid()
        report.update({
            "mode": "centroid", "model_version": 0,
            "reason": "真实回流不足 %d 条或缺少某一类标签，沿用单类质心" % MIN_FEEDBACK,
            "centroid_n": (centroid or {}).get("n", 0),
            "curve": _curve_from_models(),
        })
        if centroid:
            repo.save_al_model({
                "version": 0, "mode": "centroid", "n_samples": len(fb),
                "n_pos": len(pos), "n_neg": len(neg),
                "train_acc": 0, "holdout_acc": 0,
                "payload_json": json.dumps(centroid, ensure_ascii=False),
                "created_at": now(), "active": 1,
            })
        _rescore_queue()
        return report

    X = np.array([json.loads(f["features_json"]) for f in fb], dtype=float)
    y = np.array([f["label"] for f in fb], dtype=int)
    # 打乱后 80/20 分层留出
    rng = np.random.RandomState(42)
    idx = rng.permutation(len(fb))
    split = max(1, int(len(fb) * 0.8))
    tr, te = idx[:split], idx[split:]
    params = train_logistic(X[tr], y[tr])
    train_pred = (logistic_predict_batch(X[tr], params) >= 0.5).astype(int)
    train_acc = float((train_pred == y[tr]).mean()) if len(tr) else 0.0
    if len(te):
        te_pred = (logistic_predict_batch(X[te], params) >= 0.5).astype(int)
        holdout_acc = float((te_pred == y[te]).mean())
    else:
        holdout_acc = train_acc
    payload = dict(params)
    payload.update({"feature_names": list(FEATURE_NAMES), "trained_n": len(fb),
                    "train_acc": train_acc, "holdout_acc": holdout_acc})
    ver = int((repo.q1("SELECT COALESCE(MAX(version),0) v FROM al_model") or {}).get("v") or 0) + 1
    repo.save_al_model({
        "version": ver, "mode": "logistic", "n_samples": len(fb),
        "n_pos": len(pos), "n_neg": len(neg),
        "train_acc": round(train_acc * 100, 1), "holdout_acc": round(holdout_acc * 100, 1),
        "payload_json": json.dumps(payload, ensure_ascii=False),
        "created_at": now(), "active": 1,
    })
    _rescore_queue()
    report.update({
        "mode": "logistic", "model_version": ver,
        "train_acc": round(train_acc * 100, 1),
        "holdout_acc": round(holdout_acc * 100, 1),
        "curve": _curve_from_models(),
    })
    return report


def logistic_predict_batch(X, params):
    mu = np.array(params["mu"]); sigma = np.array(params["sigma"])
    Xs = (X - mu) / sigma
    return _sigmoid(Xs.dot(np.array(params["w"])) + params["b"])


def _curve_from_models():
    """学习曲线：每个模型版本一个真实训练点（样本数, 留出准确率）。"""
    rows = repo.q("SELECT version, mode, n_samples, n_pos, n_neg, train_acc, holdout_acc "
                  "FROM al_model ORDER BY version")
    return [{"version": r["version"], "mode": r["mode"], "n": r["n_samples"],
             "n_pos": r["n_pos"], "n_neg": r["n_neg"],
             "holdout_acc": r["holdout_acc"]} for r in rows]


# ==================== 队列重排 ====================

def active_model():
    """取当前激活模型。"""
    row = repo.q1("SELECT * FROM al_model WHERE active=1 ORDER BY version DESC LIMIT 1")
    if not row:
        return None
    try:
        payload = json.loads(row["payload_json"])
    except (ValueError, TypeError):
        payload = {}
    return {"mode": row["mode"], "version": row["version"], "payload": payload,
            "n_samples": row["n_samples"]}


def uncertainty_for(item_id):
    """对单条候选计算 (不确定性, 模型模式, 通过概率)。"""
    model = active_model()
    if not model:
        # 尚无模型：实时算质心，保证飞行轮第一天就能排序
        centroid = compute_centroid()
        if centroid:
            model = {"mode": "centroid", "version": 0, "payload": centroid}
    if not model:
        return 0.5, "none", 0.5
    item = repo.get_item_by_id(item_id)
    try:
        norm = json.loads(item.get("normalized_json") or "{}") if item else {}
    except (ValueError, TypeError):
        norm = {}
    ai = {"scores": repo.list_ai_scores(item_id)}
    arow = repo.q1("SELECT score FROM review_record WHERE item_id=? AND stage='ai' "
                   "ORDER BY record_id DESC LIMIT 1", (item_id,))
    ai["total"] = float(arow["score"]) if arow else 50.0
    hits = repo.list_rule_hits(item_id)
    rr = {"hits": hits, "hard_reject": any(h["hit"] for h in hits)}
    vec = extract_features(norm, rr, ai)
    if model["mode"] == "logistic":
        p = logistic_predict(vec, model["payload"])
        return entropy_uncertainty(p), model["mode"], p
    u = centroid_uncertainty(vec, model["payload"])
    return u, "centroid", 1.0 - u


def _rescore_queue():
    """用当前模型重排所有待核验队列：不确定性越高优先级越高。"""
    rows = repo.q("SELECT item_id, queue_id FROM review_queue WHERE status='pending'")
    for r in rows:
        u, mode, p = uncertainty_for(r["item_id"])
        # 更新队列：用 uncertainty 作为排序主键（越高越靠前），同时记录置信度
        repo.update_queue(r["queue_id"], {
            "uncertainty": round(u, 4), "model_mode": mode,
            "model_pass": round(p, 4), "updated_at": now(),
        })


def status():
    """飞轮状态总览。"""
    model = active_model()
    fb = repo.list_al_feedback()
    return {
        "numpy": _HAS_NUMPY,
        "mode": model["mode"] if model else "cold",
        "model_version": model["version"] if model else 0,
        "feedback_total": len(fb),
        "n_pos": sum(1 for f in fb if f["label"] == 1),
        "n_neg": sum(1 for f in fb if f["label"] == 0),
        "min_feedback": MIN_FEEDBACK,
        "feature_dim": DIM,
        "feature_names": list(FEATURE_NAMES),
        "curve": _curve_from_models(),
        "centroid_n": (compute_centroid() or {}).get("n", 0) if _HAS_NUMPY else 0,
    }
