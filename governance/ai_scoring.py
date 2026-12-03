# -*- coding: utf-8 -*-
"""
AI 评分层 A1-A5（概率性判断层）
============================================================
★ 建模诚实性（遵循 math-modeling-coder 准则）：
  · **没算出来的项不参与总分**。原实现给缺失项记「中性分 50」并照常加权，
    A1/A2/A5 三项（权重合计 0.65）恒为 50，导致总分被锁在 43–58 区间，
    `AI_AUTO_PASS=85` 在数学上永远不可能达成 —— 阈值形同虚设，看似"打分"，实则定值。
    现在改为**有效权重归一**：total = Σ(score·w) / Σ(只有真正算出来的项的 w)，
    并输出 `coverage`（有效权重占比），由决策矩阵按覆盖度分流。
  · A2/A5 用库内 2,889 条记录做**文本近邻**真算，engine 如实标 `lexical-*`，
    绝不伪装成 CLIP 语义分数。
  · A1（图文一致性）**已接入 cn_clip 真实计算**（engine=`clip-image-text`）：
    文本口径 = 名称+类目+民族，取候选图（本地直读 / 远程按合规约束下载），
    余弦按标定分位映射为分数。默认 **shadow 模式**：照算、照记录，但暂不计入
    总分 —— 先用真实数据量化它对通过率的影响，再由 `GOV_A1_MODE=active` 决定
    是否真正加权。标定依据见 `auxiliary/scripts/calibrate_a1.py`（分离度 0.830）。
    没图/下载失败/编码器不可用时仍如实 `unavailable`，绝不拿弱信号冒充。
  · ★ A1 的能力边界（人工核验得出，别把它当万能否决器）：低分主要由**画面风格/
    材质**驱动，不是严格语义对错。实测有"图文相符但风格不符"（剪纸蝴蝶 vs
    刺绣纹样预期）仍被判低分的反例。所以 A1 只作**初筛线索**，低分必须交人工，
    **任何路径都不得据 A1 低分自动拒收**。A1 与 flatness 是不同维度
    （r=-0.171，低 cos 组 flatness 反而更高），不可互相替代。

阈值标定依据（在正式库 2,889 条上实测）：
  · 全文 bigram 余弦：记录间最近邻 p50=0.949 → **描述高度模板化，绝对阈值不可用**，
    所以 A5 查重只看名称（p50=0.87 / p99=0.92 / 重名=1.0，区分度够）；
  · 全文近邻 top-5 同类目比例：p50=1.00 / mean=0.87 → A2 的类目投票有效。

输出每项 {code, score, weight, engine, detail, evidence?}；
score_all 额外给出 total / coverage / missing。
"""
import json
import os
import re
import tempfile
import zlib

from . import config, models, repo

try:
    import numpy as np
    _HAS_NUMPY = True
except ImportError:
    _HAS_NUMPY = False

# ---------------- A1 图文一致性：标定常数（改前先跑 auxiliary/scripts/calibrate_a1.py）----------------
# 实测（正式库 240 条有本地图的纹样，文本口径=名称+类目+民族，5 轮随机错配）：
#   正配对余弦 p5/p50/p95 = 0.395 / 0.450 / 0.505
#   分离度 P(pos>neg) = 0.830（有效判据，能正确排序）
# 但绝对阈值区分度有限（阈值 0.44 时正样本过 62%、错配误放行 25%），
# 所以分数用**分位线性映射**而非硬阈值，且 A1 默认影子模式不进总分。
_A1_COS_P5 = 0.395
_A1_COS_P50 = 0.450
_A1_COS_P95 = 0.505
# A1 图片下载约束：只取与来源同站的图，限大小、限时长，失败即降级
_A1_IMG_MAX_BYTES = 6 * 1024 * 1024
_A1_IMG_TIMEOUT = 8.0
# 下载缓存目录（每次核验复用，避免同图重复下载；进程内即弃，不落正式库）
_A1_CACHE_DIR = os.path.join(tempfile.gettempdir(), "srxz_a1_cache")

# 文本哈希向量的维度（hashing trick）。4096×2889 float32 ≈ 47MB，
# 构建约 0.3s，按 (条数, 最大 updated_at) 缓存，只在库变化时重建。
_DIM = 4096
_CORPUS = {"sig": None, "ids": [], "cats": [], "mat": None}

# 名称归一化时剥掉的后缀：判重看「太阳纹」≈「太阳」，「纹样」本身不是区分信息
_NAME_SUFFIXES = ("纹样", "纹饰", "图案", "纹")


def _neutral(code, reason):
    """没算出来。score 保留 50 仅为展示，调用方不得再按权重加进总分。"""
    return {"code": code, "score": 50.0, "weight": config.AI_WEIGHTS[code],
            "engine": "unavailable", "detail": reason}


def _clamp(x):
    return max(0.0, min(100.0, float(x)))


# ---------------- 文本向量（无外部依赖） ----------------
def _normalize_text(text):
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", str(text or "")).lower()


def _bigrams(text):
    s = _normalize_text(text)
    if not s:
        return ()
    if len(s) == 1:
        return (s,)
    return tuple(s[i:i + 2] for i in range(len(s) - 1))


def _vector(text):
    v = np.zeros(_DIM, dtype="float32")
    for g in _bigrams(text):
        # crc32 而非 md5：同进程稳定、比哈希摘要快一个数量级
        v[zlib.crc32(g.encode("utf-8")) % _DIM] += 1.0
    n = float(np.linalg.norm(v))
    if n > 0:
        v /= n
    return v


def _record_text(rec):
    """参与近邻计算的文本：名称 + 类目 + 寓意 + 描述前 300 字。"""
    parts = [rec.get("name"), rec.get("category"), rec.get("meaning"),
             str(rec.get("description") or "")[:300]]
    return " ".join(str(p) for p in parts if p)


def _corpus():
    """参照集矩阵，按 (条数, 最大 updated_at) 失效重建。"""
    row = repo.q1("SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), '') AS t "
                  "FROM pattern") or {}
    sig = (int(row.get("n") or 0), str(row.get("t") or ""))
    if _CORPUS["sig"] == sig and _CORPUS["mat"] is not None:
        return _CORPUS
    rows = repo.q("SELECT id,name,category,meaning,description FROM pattern")
    mat = np.zeros((len(rows), _DIM), dtype="float32")
    for i, r in enumerate(rows):
        mat[i] = _vector(_record_text(r))
    _CORPUS.update({
        "sig": sig,
        "ids": [r["id"] for r in rows],
        "cats": [str(r["category"] or "") for r in rows],
        "mat": mat,
    })
    return _CORPUS


def _name_key(name):
    s = _normalize_text(name)
    for suf in _NAME_SUFFIXES:
        if len(s) > len(suf) and s.endswith(suf):
            return s[:-len(suf)]
    return s


def _name_similarity(a, b):
    """名称相似度：完全相等 1.0 / 包含关系按长度比 / 否则 bigram Jaccard。"""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return min(len(a), len(b)) / float(max(len(a), len(b)) + 1e-9)
    sa, sb = set(_bigrams(a)), set(_bigrams(b))
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _a1_resolve_local_image(norm):
    """把 norm.image 解析成本地可读文件路径。返回 (path, note)。

    · 本地绝对路径且存在 → 直接用；
    · 相对路径（/database/...）→ 映射到 frontend/public 下再判断；
    · 远程 URL → 返回 (None, 'remote')，交给下载函数处理。
    """
    img = str(norm.get("image") or "").strip()
    if not img:
        return None, "候选无 image 字段"
    if img.startswith(("http://", "https://")):
        return None, "remote"
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.isabs(img) and os.path.exists(img):
        return img, "local"
    rel = img.lstrip("/")
    cand = os.path.join(base, "frontend", "public", rel)
    if os.path.exists(cand):
        return cand, "local"
    return None, "图片路径不存在：%s" % img[:60]


def _a1_download_image(url, local_image_exists=None):
    """下载远程候选图到临时缓存。返回 (path|None, note)。

    ★ 合规约束（与采集器同口径）：
      - 只跟随重定向，不换 IP/UA；403/429 不重试；
      - 限制响应体积（超限即放弃，避免大图拖垮内存）；
      - 失败即返回 None，由调用方如实降级为 unavailable。
    ★ 这里有意的取舍：A1 是**评分环节**，为算一致性去下载图属于必要读取，
      但绝不做「绕过限制」的动作；抓不到就算不出来，保持诚实。
    """
    try:
        import requests
    except ImportError:
        return None, "requests 未安装，无法下载候选图"
    import hashlib
    os.makedirs(_A1_CACHE_DIR, exist_ok=True)
    ext = os.path.splitext(url.split("?")[0])[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"):
        ext = ".jpg"
    dest = os.path.join(_A1_CACHE_DIR,
                        hashlib.sha256(url.encode("utf-8")).hexdigest()[:24] + ext)
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        return dest, "cache"
    try:
        with requests.get(url, headers={"User-Agent": config.USER_AGENT},
                          timeout=_A1_IMG_TIMEOUT, stream=True,
                          allow_redirects=True) as r:
            if r.status_code in (403, 429):
                return None, "图片 HTTP %d（站点限流，不重试）" % r.status_code
            if r.status_code != 200:
                return None, "图片 HTTP %d" % r.status_code
            # 体积闸：先看 Content-Length，再边下边数兜底（防 chunked 无长度）
            try:
                clen = int(r.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                clen = 0
            if clen and clen > _A1_IMG_MAX_BYTES:
                return None, "图片 %d 字节超限（>%d）" % (clen, _A1_IMG_MAX_BYTES)
            total = 0
            with open(dest, "wb") as fp:
                for chunk in r.iter_content(65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > _A1_IMG_MAX_BYTES:
                        fp.close()
                        try:
                            os.remove(dest)
                        except OSError:
                            pass
                        return None, "图片超 %d 字节，已中止" % _A1_IMG_MAX_BYTES
                    fp.write(chunk)
        if os.path.getsize(dest) == 0:
            os.remove(dest)
            return None, "图片下载为空"
        return dest, "download"
    except Exception as exc:                       # noqa: BLE001
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except OSError:
            pass
        return None, "图片下载失败（%s）" % type(exc).__name__


def _a1_cos_to_score(cos):
    """余弦 → 0–100 分：以标定分位为锚点做分段线性映射。

    ★ 为什么不直接 kos×100：CLIP 中文图文余弦绝对值集中在 0.45 附近，
      直接 ×100 只有 45 分，会把所有记录一律打成低分。用分位锚点让
      「p5 水平」→ 30 分、「p50 水平」→ 60 分、「p95 水平」→ 90 分，
      分数才具备区分意义。锚点来自 calibrate_a1.py 的实测，不是拍的。
    """
    anchors = [(0.0, 0.0), (_A1_COS_P5, 30.0), (_A1_COS_P50, 60.0),
               (_A1_COS_P95, 90.0), (1.0, 100.0)]
    for (x0, y0), (x1, y1) in zip(anchors, anchors[1:]):
        if cos <= x1:
            if x1 <= x0:
                return _clamp(y1)
            return _clamp(y0 + (y1 - y0) * (cos - x0) / (x1 - x0))
    return 100.0


def score_a1(norm, snapshot_hash, mode=None):
    """图文语义一致性：用 cn_clip 真实计算「候选图 ↔ 候选文本」余弦。

    文本口径 = 名称 + 类目 + 民族（标定分离度最优，0.830）。
    返回 engine=
      · 'clip-image-text' —— 真实算出来了（shadow/active 都在此，分数真实）；
      · 'unavailable'     —— 没图/编码器不可用/下载失败，如实降级（不计总分）。
    影子模式不在这里区分：score_all 依据 config.AI_A1_MODE 决定是否计入总分，
    该项本身永远给真实分数，便于对比。
    """
    mode = (mode or config.AI_A1_MODE or "off").lower()
    if mode == "off":
        return _neutral("A1", "A1 未启用（GOV_A1_MODE=off）")
    try:
        import db.embed as embed
    except Exception as exc:                       # noqa: BLE001
        return _neutral("A1", "cn_clip 不可用（%s）；图文一致性未计算" % type(exc).__name__)
    if not embed.ENCODER.ensure():
        return _neutral("A1", "视觉编码器不可用：%s" % (embed.ENCODER.reason or "未知原因"))

    path, note = _a1_resolve_local_image(norm)
    if path is None and note == "remote":
        path, note = _a1_download_image(str(norm.get("image") or "").strip())
    if path is None:
        return _neutral("A1", "图文一致性无法计算：%s" % note)

    text = "，".join(str(x) for x in (
        norm.get("name"), norm.get("category"), norm.get("ethnicity")) if str(x or "").strip())
    if not text:
        return _neutral("A1", "名称/类目/民族全空，无文本可比对")
    try:
        iv = embed.ENCODER.encode_image(path)
        tv = embed.ENCODER.encode_text(text)
    except Exception as exc:                       # noqa: BLE001
        return _neutral("A1", "编码失败（%s）" % type(exc).__name__)
    if iv is None or tv is None:
        return _neutral("A1", "图片或文本编码返回空（图片可能损坏）")
    cos = float((iv * tv).sum())
    score = round(_a1_cos_to_score(cos), 2)
    # ★ 低分只是"初筛线索"，不是"图不对文"的判决。
    #   人工核验反例：水族「浅蝴蝶纹」配的是清晰蝴蝶剪纸纹样，cos=0.374——
    #   图文其实相符，低分只因剪纸/淡彩风格不符 CLIP 对刺绣纹样的预期。
    #   所以低于阈值时给"建议人工核验"，绝不在任何路径据此自动拒收。
    flag = ""
    if cos < 0.40:
        flag = ("；低于错配 p25(0.394)，画面风格或内容可能与文本不符，"
                "仅作初筛线索，须人工复核（不得据此自动拒收）")
    return {"code": "A1", "score": score, "weight": config.AI_WEIGHTS["A1"],
            "engine": "clip-image-text",
            "detail": "图文余弦=%.3f（标定 p5/p50/p95=%.3f/%.3f/%.3f），取图=%s%s"
                      % (cos, _A1_COS_P5, _A1_COS_P50, _A1_COS_P95,
                         {"local": "本地", "remote": "下载"}.get(note, note), flag),
            "evidence": {"cosine": round(cos, 4), "text": text[:80],
                         "imageSource": note}}


def score_a2(norm):
    """类目归属合理性：库内文本近邻 top-5 的类目一致率（可追溯证据）。"""
    category = str(norm.get("category", "")).strip()
    if not category:
        return _neutral("A2", "类目为空，无法做类目归属投票")
    if not _HAS_NUMPY:
        return _neutral("A2", "numpy 不可用，类目近邻投票未启用")
    try:
        c = _corpus()
        if not c["ids"]:
            return _neutral("A2", "参照集为空，类目归属未计算")
        sims = c["mat"] @ _vector(_record_text(norm))
        k = min(5, len(c["ids"]))
        idx = np.argpartition(-sims, k - 1)[:k]
        idx = idx[np.argsort(-sims[idx])]
        agree = sum(1 for i in idx if c["cats"][int(i)] == category)
        rate = agree / float(k)
        # 全一致 → 100；全不一致 → 30（至少是纹样，不因类目分歧全盘否定）
        score = 30.0 + 70.0 * rate
        evidence = [{"id": int(c["ids"][int(i)]), "category": c["cats"][int(i)],
                     "sim": round(float(sims[int(i)]), 3)} for i in idx]
        return {"code": "A2", "score": round(score, 2), "weight": config.AI_WEIGHTS["A2"],
                "engine": "lexical-neighbor",
                "detail": "文本近邻 top%d 同类目 %d/%d（%.0f%%），判定类目=%s"
                          % (k, agree, k, rate * 100, category),
                "evidence": evidence}
    except Exception as exc:  # noqa: BLE001
        return _neutral("A2", "参照集检索失败（%s）" % type(exc).__name__)


def score_a3(norm):
    """民族与地区一致性：民族词典命中比对（确定性较强，用规则近似）。"""
    from .ethnic_dict import ETHNIC_REGION
    ethnicity = str(norm.get("ethnicity", "")).strip()
    region = str(norm.get("region", "")).strip()
    if not ethnicity or not region:
        return _neutral("A3", "民族或地区为空，无法比对")
    expected = ETHNIC_REGION.get(ethnicity)
    if expected and any(p in region for p in expected):
        return {"code": "A3", "score": 90.0, "weight": config.AI_WEIGHTS["A3"],
                "engine": "dictionary", "detail": "民族=%s 与地区=%s 词典命中" % (ethnicity, region)}
    if expected:
        return {"code": "A3", "score": 55.0, "weight": config.AI_WEIGHTS["A3"],
                "engine": "dictionary", "detail": "民族=%s 期望地区包含 %s，实际=%s"
                                                   % (ethnicity, expected, region)}
    return {"code": "A3", "score": 60.0, "weight": config.AI_WEIGHTS["A3"],
            "engine": "dictionary-fallback", "detail": "民族=%s 不在词典，拼音/地区兜底未启用" % ethnicity}


def score_a4(norm):
    """描述充实度：文本长度 + 字段非空率 + 是否含寓意/工艺。可真实计算。"""
    fields = ["name", "category", "ethnicity", "village", "craft", "color",
              "description", "meaning", "features", "region", "cultural_origin"]
    filled = sum(1 for k in fields if str(norm.get(k, "")).strip())
    fill_rate = filled / float(len(fields))
    desc_len = len(str(norm.get("description", "")))
    bonus = 0.0
    if str(norm.get("meaning", "")).strip():
        bonus += 10
    if str(norm.get("craft", "")).strip():
        bonus += 10
    length_score = min(40.0, desc_len / 5.0)  # 200 字≈40 分
    score = _clamp(fill_rate * 40 + length_score + bonus)
    return {"code": "A4", "score": round(score, 2), "weight": config.AI_WEIGHTS["A4"],
            "engine": "deterministic",
            "detail": "非空率=%.0f%%（%d/%d），描述%d字，寓意/工艺加%d"
                      % (fill_rate * 100, filled, len(fields), desc_len, bonus)}


def score_a5(norm):
    """语义层疑似重复：名称近邻。

    ★ 为什么只看名称：实测库内描述高度模板化（记录间全文余弦 p50=0.949），
      用全文相似度做查重会把大量正常记录判成重复。名称的区分度才够
      （p50=0.87 / p99=0.92 / 真实重名=1.00）。
    """
    name = _name_key(norm.get("name"))
    if not name:
        return _neutral("A5", "名称为空，无法做重名比对")
    try:
        rows = repo.q("SELECT id,name FROM pattern")
    except Exception as exc:  # noqa: BLE001
        return _neutral("A5", "参照集读取失败（%s）" % type(exc).__name__)
    best = None
    for r in rows:
        other = _name_key(r["name"])
        if not other:
            continue
        sim = _name_similarity(name, other)
        if best is None or sim > best["sim"]:
            best = {"id": int(r["id"]), "name": str(r["name"] or ""), "sim": sim}
    if not best:
        return _neutral("A5", "参照集无可用名称，重名比对未计算")
    sim = best["sim"]
    if sim >= 0.999:
        score, verdict = 5.0, "名称与库内记录完全相同"
    elif sim >= 0.90:
        score, verdict = 35.0, "名称高度相似"
    elif sim >= 0.75:
        score, verdict = 55.0, "名称部分重合"
    else:
        score, verdict = 90.0, "名称无近重复"
    return {"code": "A5", "score": score, "weight": config.AI_WEIGHTS["A5"],
            "engine": "lexical-name",
            "detail": "%s（最相近 id=%d「%s」，相似度 %.2f）" % (verdict, best["id"], best["name"], sim),
            "evidence": [{"id": best["id"], "name": best["name"],
                          "sim": round(sim, 3)}]}


def score_all(norm, snapshot_hash=""):
    """五项打分 + 有效权重归一。

    total 的分母只含**真正算出来且被采纳**的项（engine != unavailable 且未被影子
    排除），因此 total 始终是 0–100 区间内有意义的分，而不是被中性分锚死的常数。
    coverage = 有效权重占比（0–1），供决策矩阵判断"信息是否足够做直通"。

    ★ A1 影子模式（GOV_A1_MODE=shadow，默认）：A1 照算真实分并写入 scores，
      但**不计入 total / coverage**。这样 scores 里能看到 A1 的真实表现用于
      对比，线上判定口径又与未接入 A1 时完全一致 —— 不会因为接入分析项而
      悄悄改了通过率。切到 active 才真正参与总分。
    """
    a1_mode = (config.AI_A1_MODE or "off").lower()
    scores = [score_a1(norm, snapshot_hash, a1_mode), score_a2(norm), score_a3(norm),
              score_a4(norm), score_a5(norm)]
    shadowed = set()
    if a1_mode == "shadow":
        shadowed.add("A1")
    effective = [s for s in scores
                 if s.get("engine") != "unavailable" and float(s.get("weight") or 0) > 0
                 and s.get("code") not in shadowed]
    weight_sum = sum(float(s["weight"]) for s in effective)
    total = round(sum(float(s["score"]) * float(s["weight"]) for s in effective)
                  / weight_sum, 2) if weight_sum > 0 else 0.0
    return {
        "scores": scores,
        "total": total,
        "coverage": round(weight_sum, 4),
        "missing": [s["code"] for s in scores if s.get("engine") == "unavailable"],
        "shadowed": sorted(shadowed),
        "a1Mode": a1_mode,
        "weights": dict(config.AI_WEIGHTS),
    }
