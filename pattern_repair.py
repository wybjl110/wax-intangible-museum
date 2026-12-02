# -*- coding: utf-8 -*-
"""
纹样修复 · 第一段：母题识别 + 同母题完整变体检索
============================================================
修复阶段的链路是：

    残片上传 → **母题识别** → **检索同母题+同支系的完整变体** → 结构引导修复
             → 传统色约束还原 → 输出修复图 + 文化依据说明

本模块只做前两段，其余三段**明确不做**，原因写在 BLOCKED 里并随接口返回——
不做的部分要说清楚为什么，不能返回一个空数组让人以为「没有缺陷」。

设计约束（都是踩过坑之后定下来的）
------------------------------------------------------------
1. **不用绝对相似度阈值**。CLIP 图像塔在纹样这种同质纹理上把余弦普遍压到 0.9 上下
   （实测 top1 与 top5 差常常 < 0.002），任何绝对阈值都是常数函数。
   只用**邻居投票占比**。
2. **档位来自留一法标定，不是拍脑袋**。`auxiliary/scripts/calibrate_motif_id.py`
   在 2245 条库内图像向量上留一法（拿自己的向量当残片、把自比挖掉），
   600 样本，结果见 PROFILES 注释。改阈值前先重跑那个脚本。
3. **不确定就说不确定**。判定不成立时返回 `decided=false` + 候选分布 + 原因，
   不硬挑一个最高票当成答案。
4. **支系不猜**。库内 `branch` 只有 1 条占位词典、`pattern_taxonomy` 全部
   `B_UNKNOWN`，所以「同支系」这一段如实返回不可用，不拿 region 地名冒充。
5. **只读**。本模块任何函数都不写库。

接口
------------------------------------------------------------
    POST /api/repair/identify     残片 → 母题判定 + 候选 + 变体（multipart: image）
    GET  /api/repair/variants     按母题取完整变体
    GET  /api/repair/status       修复链各段可用性 + 缺口成因

★ 与 pattern_search.py / board_engine.py 同构：模块自带自检，
  在项目根执行 `python pattern_repair.py`。
"""
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import request, jsonify

import db.store as store
import db.search as search
import db.embed as embed
import security
import security.upload as security_upload

IMAGE_MODEL = search.IMAGE_MODEL
UPLOAD_TMP = os.path.join(BASE_DIR, "static", "upload_temp")
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
ALLOWED_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
MAX_TOP_K = 50

# ---------------------------------------------------------------- 标定档位
# 来源：auxiliary/scripts/calibrate_motif_id.py（留一法，2245 条图像向量，600 样本）
# 多数类基线 top-1 = 36.3%（图案纹 816 条），低于它的准确率等于没学。
#   档位        N   min_votes   判定率    判定内准确率
#   loose       5      3/5      77.5%      70.1%
#   balanced    7      5/7      44.7%      79.9%
#   strict      3      3/3      38.2%      86.5%
# ★ 「判定率 × 准确率」是取舍关系，没有免费的午餐：想多判就得多错。
#   默认取 balanced —— 修复场景里判错的代价（拉错变体、修成别的纹样）比不判高。
#
# ★ 真实裁剪残片复核（`--crop`，中心 50%，已剔除原图，三次共 124 条）：
#   判定 39/124 = 31.5%，判定内正确 30/39 = 76.9%。
#   比留一法低一点（裁剪丢了边框与构图信息，本来就该低），量级一致 →
#   说明「留一法标定 → 真实残片」能外推。
#   n=39 时 95% 置信区间约 61%~89%，所以对外只说「三四成能判、判了约四分之三对」，
#   不要说「准确率 77%」这种把区间当点估计的话。
# ★ 试过「多裁块投票」（中心+左上+右下三块，要求 ≥2 票）：
#   60 条样本上 判定率 28.3%→21.7%、准确率 76.5%→76.9%，**没有增益**（只是更少判），
#   编码成本 ×3。故不采用——不要因为某次小样本好看就加机制。
PROFILES = {
    "loose":    {"neighbors": 5, "min_votes": 3, "judged": 0.775, "accuracy": 0.701},
    "balanced": {"neighbors": 7, "min_votes": 5, "judged": 0.447, "accuracy": 0.799},
    "strict":   {"neighbors": 3, "min_votes": 3, "judged": 0.382, "accuracy": 0.865},
}
# 真实残片上的实测值（与上面的留一法值分开写，别混着用）
CROP_MEASURED = {"samples": 124, "judged": 39, "judgedRate": 0.315, "accuracy": 0.769,
                 "note": "真实裁剪残片，三次抽样汇总；n=39，区间宽，只作量级参考"}
DEFAULT_PROFILE = os.getenv("REPAIR_PROFILE", "balanced")

# ---------------------------------------------------------------- 不做的部分
# ★ 这几项不是「还没排期」，是**当前数据/算力不具备**。接口里逐个返回原因，
#   前端据此显示「不可用」，而不是显示一个空结果让人以为「这条没有」。
BLOCKED = {
    "branch": {
        "available": False,
        "reason": "库内支系 0 条：pattern_taxonomy 全部 B_UNKNOWN，branch 词典只有 1 条占位。"
                  "「同支系」无法收窄，只能用母题。不拿 region 地名冒充支系。",
    },
    "structure": {
        "available": False,
        "reason": "structure_unit / pattern_structure 均为 0 条：单元标准（对称性/几何参数/"
                  "示例图）尚未制定，没有标准就无法做结构引导修复（ControlNet/频域约束）。",
    },
    "color": {
        "available": False,
        "reason": "color 字段是自由文本（478 个去重值，如「靛蓝底白花」「金、红、蓝」），"
                  "无 hex、56 条是「（待补：具体配色）」占位，2180 条为空；"
                  "COLOR_KB 只有 5 个色且是生成用提示词。无法据此建立 LAB 约束区间。",
    },
    "semantic": {
        "available": False,
        "reason": "semantic_annotation 0 条：文化依据说明需文献引用与传承人口述，"
                  "属人工主导环节，采集侧与本模块都产不出。",
    },
}


# ================================================================ 工具
def _ok(data, **extra):
    body = {"code": 200, "data": data}
    body.update(extra)
    return jsonify(body)


def _err(msg, code=400):
    return jsonify({"code": code, "msg": msg}), code


def _l1_by_name():
    """category 名称 → L1 母题 code。

    ★ L1 九大类在 `motif` 表里 code 与 `pattern.category` 名称一一对应，
      但**不能反着用**（拿 name 去 join pattern），因为 category 是权威字段，
      而 motif 表可能有人手工改过 name。这里只用于给前端一个可点的 code。
    """
    rows = store.q("SELECT code, name FROM motif WHERE parent_code='' OR parent_code IS NULL")
    return {str(r["name"]): r["code"] for r in rows}


def _l2_notes(ids):
    """取一批纹样的 L2 母题标注（只取 parent_code 非空的）。

    返回 {pattern_id: {"code","name","status"}}，status 用来提示「标注本身还没复核」。
    """
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    rows = store.q(
        "SELECT t.pattern_id AS pid, t.motif_code AS code, t.status AS status, m.name AS name "
        "FROM pattern_taxonomy t JOIN motif m ON m.code = t.motif_code "
        "WHERE m.parent_code <> '' AND t.pattern_id IN (%s)" % ph, list(ids))
    out = {}
    for r in rows:
        out.setdefault(int(r["pid"]), {"code": r["code"], "name": r["name"],
                                       "status": r["status"]})
    return out


def _vote(items, n, key):
    """在 top-n 邻居上按 key 做多数票。返回 [(值, 票数)]，票数降序、同票按值稳定排序。"""
    counts = {}
    for it in items[:n]:
        v = key(it)
        if v in (None, ""):
            continue
        counts[v] = counts.get(v, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0])))


# ================================================================ 变体检索
def variants(category=None, motif_code=None, limit=12, include_hidden=False):
    """同母题的完整变体。

    「完整」的排序依据是 `pattern.completeness`（库内取值 20/50/60/65/70），
    不是我们自己编的分数。★ 2180 条的 completeness 都是 20，所以这个排序
    对大批量导入的那批**区分度很低**，接口把 completeness 原样带出去，
    让人自己看得到「为什么它排在前面」，而不是被一个黑箱排序糊弄。

    ★ category 用 `pattern.category`（权威字段，100% 有值）；
      motif_code 走 `pattern_taxonomy`（L2 只有 361 条，召回天然就窄）。
      两者都不传 → 直接报错，不返回「全库随机 12 条」冒充变体。
    """
    if not category and not motif_code:
        raise ValueError("必须给 category 或 motif_code —— 不传参数的『变体』没有意义")

    where, args = [], []
    if motif_code:
        where.append("p.id IN (SELECT pattern_id FROM pattern_taxonomy WHERE motif_code=?)")
        args.append(motif_code)
    if category:
        where.append("p.category = ?")
        args.append(category)
    if not include_hidden:
        where.append("p.display <> 0")
    where.append("p.image IS NOT NULL AND p.image <> ''")
    sql = ("SELECT p.id, p.name, p.category, p.ethnicity, p.region, p.craft, "
           "p.image, p.completeness FROM pattern p WHERE " + " AND ".join(where) +
           " ORDER BY CAST(p.completeness AS INTEGER) DESC, p.id ASC LIMIT ?")
    args.append(int(limit))
    rows = store.q(sql, args)

    # 每条变体附上它的 L2 母题（有就带，没有就空——不猜）
    l2 = _l2_notes([int(r["id"]) for r in rows])
    items = []
    for r in rows:
        pid = int(r["id"])
        items.append({
            "id": pid,
            "name": r["name"],
            "category": r["category"],
            "ethnicity": r["ethnicity"],
            "region": r["region"],
            "craft": r["craft"],
            "image": r["image"],
            "completeness": r["completeness"],
            "motifLevel2": (l2.get(pid) or {}).get("code") or "",
            "motifLevel2Name": (l2.get(pid) or {}).get("name") or "",
        })
    return items


# ================================================================ 母题识别
def identify(vector, profile=None, top_k=20, filters=None, exclude_id=None):
    """残片向量 → 母题判定 + 候选分布 + 变体。

    vector: 512 维图像向量（由 embed.ENCODER.encode_image 产出）
    ★ 传向量而不是路径，是为了让自检能直接拿库内已有向量跑，不必反复编码。

    返回里的 decided 是**唯一**的判定开关：
      decided=True  → 给出 level1，并附上标定的准确率，让人知道这个结论有多可信
      decided=False → 不给 level1，只给候选分布和原因
    """
    prof = PROFILES.get(profile or DEFAULT_PROFILE)
    if not prof:
        raise ValueError("未知档位：%s（可选 %s）" % (profile, "/".join(PROFILES)))

    # ★ 零向量 / 含 NaN 的向量必须当场拒绝。
    #   余弦对零向量无定义，索引实现通常会返回「前 N 条」（按 id 顺序），
    #   那批邻居恰好同类就会凑出一次「判定」——这是凭空生成的结论，比报错坏得多。
    try:
        norm2 = sum(float(x) * float(x) for x in vector)
    except (TypeError, ValueError):
        raise ValueError("向量含非数值元素")
    if not norm2 or norm2 != norm2 or norm2 in (float("inf"), float("-inf")):
        return {
            "decided": False,
            "reason": "输入向量是零向量或含非法值，无法做相似度判定（不猜）",
            "engine": "none", "latencyMs": 0, "profile": profile or DEFAULT_PROFILE,
            "candidates": [], "neighbors": [], "variants": [],
            "blocked": BLOCKED,
        }

    n = int(prof["neighbors"])
    t0 = time.perf_counter()
    items, engine, _dt = search.search_by_vector(
        vector, top_k=max(int(top_k), n), filters=filters or {}, mode="image",
        model=IMAGE_MODEL)
    if exclude_id is not None:
        items = [it for it in items if int(it["pattern"]["id"]) != int(exclude_id)]
    latency = int((time.perf_counter() - t0) * 1000)

    if not items:
        return {
            "decided": False,
            "reason": "图像向量库无匹配 —— 需要先跑 build_image_vectors；不是『这条不存在』",
            "engine": engine, "latencyMs": latency, "profile": profile or DEFAULT_PROFILE,
            "candidates": [], "neighbors": [], "variants": [],
            "blocked": BLOCKED,
        }

    votes = _vote(items, n, lambda it: it["pattern"].get("category"))
    top_cat, top_votes = (votes[0] if votes else ("", 0))
    decided = bool(top_cat) and top_votes >= int(prof["min_votes"])
    share = round(top_votes / float(n), 3) if n else 0.0

    # L2：只在**同一批邻居**里有 L2 标注时才给，且要求至少 2 票
    l2map = _l2_notes([int(it["pattern"]["id"]) for it in items[:n]])
    l2_votes = {}
    for it in items[:n]:
        v = l2map.get(int(it["pattern"]["id"]))
        if v:
            l2_votes[v["code"]] = l2_votes.get(v["code"], 0) + 1
    l2_top, l2_best = (None, 0)
    if l2_votes:
        code, cnt = sorted(l2_votes.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        l2_best = cnt
        if cnt >= 2:
            l2_top = {"code": code, "name": l2map_name(code), "votes": cnt, "of": n,
                      "share": round(cnt / float(n), 3)}

    l1_code = _l1_by_name().get(top_cat, "") if decided else ""

    out = {
        "decided": decided,
        "profile": profile or DEFAULT_PROFILE,
        "profileCalibration": {"judgedRate": prof["judged"], "accuracy": prof["accuracy"],
                               "neighbors": n, "minVotes": prof["min_votes"],
                               "note": "留一法实测；判定内准确率即『判了之后对的比例』"},
        "share": share,
        "votes": top_votes,
        "of": n,
        "motifLevel1": {"code": l1_code, "name": top_cat} if decided else None,
        "candidates": [
            {"name": c, "code": _l1_by_name().get(c, ""), "votes": v,
             "share": round(v / float(n), 3)}
            for c, v in votes[:5]
        ],
        "motifLevel2": l2_top,
        "motifLevel2Note": (
            ("邻居里有 %d 条带 L2 标注，最高 %d 票%s"
             % (len(l2map), l2_best, "" if l2_top else "（不足 2 票，不判）"))
            if l2_votes else
            "邻居里没有任何 L2 母题标注（库内 L2 仅 361 条 / 12.5%），这一层无法判定"),
        "engine": engine,
        "latencyMs": latency,
        "neighbors": [
            {"id": int(it["pattern"]["id"]), "name": it["pattern"].get("name"),
             "category": it["pattern"].get("category"),
             "score": it["score"],
             "motifLevel2": (l2map.get(int(it["pattern"]["id"])) or {}).get("code") or "",
             "motifLevel2Status": (l2map.get(int(it["pattern"]["id"])) or {}).get("status") or ""}
            for it in items[:n]
        ],
        "blocked": BLOCKED,
    }
    if not decided:
        out["reason"] = ("邻居投票分散：最高 %d/%d 票，未达档位 %s 的 %d 票门槛。"
                         "看 candidates 自己选，不替你决定。"
                         % (top_votes, n, out["profile"], int(prof["min_votes"])))

    # 变体：判定了就按判定取；没判定就按最高票候选取，并标明这是「候选对应的变体」
    if decided or top_cat:
        out["variants"] = variants(category=top_cat, limit=12)
        out["variantsBasis"] = ("按母题「%s」取" % top_cat) if decided else \
            ("按候选「%s」（未判定，仅供参考）取" % top_cat)
    else:
        out["variants"] = []
        out["variantsBasis"] = "无候选，取不到变体"

    # ★ 未判定时，只给最高票候选的变体会把人往一个**没被确认**的方向带
    #   （实测：真值植物纹、最高票图案纹 3/7，只展示图案纹变体等于答非所问）。
    #   所以把前三个候选各自的变体都摆出来，让人自己比。
    if not decided and len(votes) > 1:
        out["variantsByCandidate"] = [
            {"name": c, "code": _l1_by_name().get(c, ""), "votes": v,
             "share": round(v / float(n), 3),
             "items": variants(category=c, limit=4)}
            for c, v in votes[:3]
        ]
    else:
        out["variantsByCandidate"] = []
    return out


def l2map_name(code):
    row = store.q1("SELECT name FROM motif WHERE code=?", (code,))
    return row["name"] if row else code


# ================================================================ HTTP
def register(app):
    @app.route("/api/repair/status")
    def repair_status():
        """修复链各段可用性。前端据此决定显示什么，而不是显示空结果。"""
        try:
            img_n = store.embedding_count(IMAGE_MODEL)
            return _ok({
                "stages": {
                    "identify": {
                        "available": bool(img_n),
                        "reason": "" if img_n else "图像向量库为空，需先跑 build_image_vectors",
                        "imageVectors": img_n,
                        "profiles": PROFILES,
                        "default": DEFAULT_PROFILE,
                        # 上传上限由后端下发：前端写死一个 "12MB" 就会在后端调阈值后
                        # 出现「前端放行、后端 413」这种夹生状态。
                        "maxUploadBytes": MAX_UPLOAD_BYTES,
                        # 对外只说量级，不把区间当点估计（见 CROP_MEASURED 注释）
                        "measuredOnCrops": CROP_MEASURED,
                    },
                    "variants": {
                        "available": True,
                        "reason": "",
                        "motifLevel1": store.q1(
                            "SELECT COUNT(*) AS n FROM pattern WHERE category <> ''")["n"],
                        "motifLevel2": store.q1(
                            "SELECT COUNT(DISTINCT t.pattern_id) AS n FROM pattern_taxonomy t "
                            "JOIN motif m ON m.code=t.motif_code "
                            "WHERE m.parent_code <> ''")["n"],
                    },
                    "branch": BLOCKED["branch"],
                    "structure": BLOCKED["structure"],
                    "color": BLOCKED["color"],
                    "semantic": BLOCKED["semantic"],
                }
            })
        except Exception as err:               # noqa: BLE001
            return _err("读取修复链状态失败：%s" % err, 500)

    @app.route("/api/repair/variants")
    def repair_variants():
        try:
            category = (request.args.get("category") or "").strip()
            motif = (request.args.get("motif") or "").strip()
            try:
                limit = int(request.args.get("limit") or 12)
            except ValueError:
                return _err("limit 必须是整数")
            limit = max(1, min(limit, 60))
            items = variants(category=category or None, motif_code=motif or None,
                             limit=limit,
                             include_hidden=request.args.get("hidden") == "1")
            return _ok({"total": len(items), "items": items,
                        "branch": BLOCKED["branch"]})
        except ValueError as err:
            return _err(str(err))
        except Exception as err:               # noqa: BLE001
            return _err("取变体失败：%s" % err, 500)

    @app.route("/api/repair/identify", methods=["POST"])
    @security.rate_limit("upload")
    # 公开接口，鉴权不依赖 Cookie → 免疫 CSRF（与 /api/search/image 同口径）
    @security.csrf_protect(cookie_auth=False)
    def repair_identify():
        path = None
        try:
            if "image" not in request.files:
                return _err("缺少上传文件（字段名 image）")
            f = request.files["image"]
            if not f or not f.filename:
                return _err("上传文件为空")

            # 与 /api/search/image 走同一套上传安全闸：大小 → 扩展名 → 魔数 →
            # 真实解码 → 尺寸 → 重编码成 PNG（原始字节里的附加内容全部丢弃）
            blob = f.read()
            try:
                path, _meta = security_upload.safe_save(
                    blob, f.filename, UPLOAD_TMP,
                    max_bytes=MAX_UPLOAD_BYTES, keep_png=True)
            except security_upload.UploadError as err:
                return _err(err.message, err.code)

            try:
                vec = embed.ENCODER.encode_image(path)
            except Exception as exc:           # noqa: BLE001
                vec = None
                enc_note = str(exc)
            else:
                enc_note = embed.ENCODER.reason or ""
            if vec is None:
                return _err("图像编码不可用：%s" % (enc_note or "编码器未就绪")[:200], 503)

            # ★ 过滤只从 form 读，绝不碰 request.json —— multipart 请求读 json 会 415
            filters = {}
            for k in ("ethnicity", "category", "craft"):
                v = (request.form.get(k) or "").strip()
                if v:
                    filters[k] = v
            profile = (request.form.get("profile") or "").strip() or None

            data = identify(vec, profile=profile, top_k=20, filters=filters or None)
            data["uploadBytes"] = len(blob)
            return _ok(data)
        except ValueError as err:
            return _err(str(err))
        except Exception as err:               # noqa: BLE001
            return _err("识别失败：%s" % err, 500)
        finally:
            # 残片是用户上传内容，不留在服务器上
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass


# ================================================================ 自检
def selftest():
    ok = fail = 0

    def ck(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  [PASS] " + name + (("  " + str(extra)) if extra else ""))
        else:
            fail += 1
            print("  [FAIL] " + name + (("  " + str(extra)) if extra else ""))

    from server import app as flask_app    # noqa: E402
    print("[1] 档位标定自洽")
    ck("三档齐全", set(PROFILES) == {"loose", "balanced", "strict"})
    # 判定率越高准确率越低 —— 若这条不成立，说明标定表被手改过
    ck("loose 判定率 > balanced > strict",
       PROFILES["loose"]["judged"] > PROFILES["balanced"]["judged"] > PROFILES["strict"]["judged"])
    ck("loose 准确率 < balanced < strict",
       PROFILES["loose"]["accuracy"] < PROFILES["balanced"]["accuracy"]
       < PROFILES["strict"]["accuracy"])
    ck("min_votes 不超过邻居数",
       all(p["min_votes"] <= p["neighbors"] for p in PROFILES.values()))
    ck("默认档位存在", DEFAULT_PROFILE in PROFILES, DEFAULT_PROFILE)
    ck("真实残片实测值自洽",
       CROP_MEASURED["judged"] <= CROP_MEASURED["samples"]
       and 0 < CROP_MEASURED["judgedRate"] <= 1
       and 0 < CROP_MEASURED["accuracy"] <= 1,
       (CROP_MEASURED["judged"], CROP_MEASURED["samples"]))
    # 裁剪复核用的是默认档位，所以拿默认档位的留一法值比；超出 5 个点就说明
    # 评测里混进了泄漏（曾经漏传 exclude_id，准确率虚高到 90.9%）。
    ck("实测值不高于同档位留一法（裁剪丢信息，不该更高）",
       CROP_MEASURED["accuracy"] <= PROFILES[DEFAULT_PROFILE]["accuracy"] + 0.05,
       (CROP_MEASURED["accuracy"], PROFILES[DEFAULT_PROFILE]["accuracy"]))

    print("[2] 缺口如实标注（不做的部分要给原因）")
    for key in ("branch", "structure", "color", "semantic"):
        item = BLOCKED[key]
        ck("%s 标记为不可用且给了原因" % key,
           item["available"] is False and len(item["reason"]) > 20)
    ck("支系原因里点明不拿 region 冒充",
       "region" in BLOCKED["branch"]["reason"])

    print("[3] 变体检索")
    cat = store.q1("SELECT category, COUNT(*) AS n FROM pattern "
                   "WHERE display<>0 AND image<>'' AND category<>'' "
                   "GROUP BY category ORDER BY n DESC LIMIT 1")
    items = variants(category=cat["category"], limit=8)
    ck("按类别取到变体", len(items) > 0, len(items))
    ck("变体类别全部一致", all(i["category"] == cat["category"] for i in items))
    ck("变体都带图", all(i["image"] for i in items))
    ck("变体带 completeness（排序依据可见）",
       all("completeness" in i for i in items))
    ck("变体按 completeness 降序",
       [int(i["completeness"] or 0) for i in items] ==
       sorted([int(i["completeness"] or 0) for i in items], reverse=True))
    try:
        variants()
        ck("无参数取变体应报错", False)
    except ValueError:
        ck("无参数取变体报错（不返回全库随机样本冒充变体）", True)

    print("[4] 母题识别（用库内已有图像向量，零编码）")
    ids, _, mat = store.load_all_embeddings(IMAGE_MODEL)
    if not ids:
        ck("图像向量库可用", False, "空了，后续识别断言的跑不了")
        print("\n自检：%d 通过 / %d 失败" % (ok, fail))
        return ok, fail
    ck("图像向量库可用", len(ids) > 100, len(ids))

    # 拿一条真实纹样自己的向量当残片，把自比挖掉 —— 它应当被判成自己的类目
    probe = 0
    pid = int(ids[probe])
    row = store.q1("SELECT category FROM pattern WHERE id=?", (pid,))
    got = identify(mat[probe], profile="loose", exclude_id=pid)
    ck("自比已挖掉（邻居里没有自己）",
       all(nb["id"] != pid for nb in got["neighbors"]))
    ck("邻居数等于档位 N", len(got["neighbors"]) == PROFILES["loose"]["neighbors"],
       len(got["neighbors"]))
    ck("投票口径自洽（votes + 票数 = N 内）",
       got["votes"] <= got["of"] and got["of"] == PROFILES["loose"]["neighbors"],
       (got["votes"], got["of"]))
    ck("候选 shares 之和 ≤ 1",
       sum(c["share"] for c in got["candidates"]) <= 1.0001)
    ck("判定结果给出标定信息", got.get("profileCalibration", {}).get("accuracy", 0) > 0)
    ck("变体非空且带依据说明", bool(got["variants"]) and bool(got.get("variantsBasis")))
    print("       （本条真实类目=%s，判定=%s，%d/%d 票）"
          % (row["category"], (got.get("motifLevel1") or {}).get("name", "未判定"),
             got["votes"], got["of"]))

    # 空白向量 → 必须判不出来，不能硬挑一个
    blank = identify([0.0] * len(mat[probe]), profile="strict")
    ck("空向量不硬判（decided=False 或 无候选）",
       (not blank["decided"]) or not blank["candidates"], blank.get("reason", "")[:40])
    ck("空向量仍返回 blocked 说明", bool(blank.get("blocked")))

    # 未判定时必须把各候选的变体都摆出来，不能只给最高票那个（会把人带偏）
    strict_out = identify(mat[probe], profile="strict", exclude_id=pid)
    if not strict_out["decided"] and len(strict_out["candidates"]) > 1:
        ck("未判定时按候选分组给变体",
           len(strict_out["variantsByCandidate"]) >= 2,
           len(strict_out["variantsByCandidate"]))
        ck("候选分组最多 3 组且每组带票数",
           len(strict_out["variantsByCandidate"]) <= 3
           and all("votes" in g and isinstance(g["items"], list)
                   for g in strict_out["variantsByCandidate"]))
        ck("未判定的变体依据里写明「未判定」",
           "未判定" in strict_out["variantsBasis"], strict_out["variantsBasis"])
    else:
        ck("未判定时按候选分组给变体", True, "本条恰被判成唯一结果，跳过")
    # ★ 曾经在这里踩过：把未达阈值的票数记成 0，于是文案读起来像「一条都没投」。
    #   用源码级断言钉住这个措辞。
    #   注意：断言里的 needle 必须拼出来，不能直接写成字面量——否则它自己就被扫到了。
    with open(os.path.abspath(__file__), encoding="utf-8") as fp:
        _src = fp.read()
    ck("L2 措辞不把未达阈值的票数说成 0", ("最高 " + "0 票") not in _src)

    print("[5] 接口")
    client = flask_app.test_client()
    r = client.get("/api/repair/status")
    d = (r.get_json() or {}).get("data") or {}
    ck("status 200", r.status_code == 200)
    ck("status 列出六段", set(d.get("stages", {})) ==
       {"identify", "variants", "branch", "structure", "color", "semantic"})
    ck("status 里 branch 不可用且带原因",
       d["stages"]["branch"]["available"] is False and d["stages"]["branch"]["reason"])
    # 上传上限与档位必须由后端下发：前端写死 12MB，后端一调阈值就出现
    # 「前端放行、后端拒绝」的夹生状态。
    ck("status 下发上传上限（前端不写死）",
       d["stages"]["identify"].get("maxUploadBytes") == MAX_UPLOAD_BYTES,
       d["stages"]["identify"].get("maxUploadBytes"))
    ck("status 下发全部档位与默认档位",
       set(d["stages"]["identify"].get("profiles") or {}) == set(PROFILES)
       and d["stages"]["identify"].get("default") == DEFAULT_PROFILE)

    r = client.get("/api/repair/variants?category=" + cat["category"])
    ck("GET variants 200", r.status_code == 200)
    r = client.get("/api/repair/variants")
    ck("GET variants 无参数 400", r.status_code == 400)
    r = client.get("/api/repair/variants?category=x&limit=abc")
    ck("GET variants limit 非整数 400", r.status_code == 400)

    r = client.post("/api/repair/identify", data={})
    ck("identify 缺文件 400", r.status_code == 400)

    import io
    r = client.post("/api/repair/identify", data={
        "image": (io.BytesIO(b"not an image"), "a.png")},
        content_type="multipart/form-data")
    ck("identify 假图片被拒（魔数/解码闸）", r.status_code in (400, 413, 415),
       r.status_code)

    # 真的跑一次上传：用库内一条纹样的真实图片
    img = store.q1("SELECT image FROM pattern WHERE image LIKE '/database/%' "
                   "AND display<>0 LIMIT 1")
    img_path = os.path.join(BASE_DIR, "frontend", "public", img["image"].lstrip("/"))
    if os.path.exists(img_path):
        with open(img_path, "rb") as fp:
            raw = fp.read()
        # ★ 文件名必须与真实内容一致：上传闸会校验「扩展名 vs 魔数」，
        #   把 webp 内容命名成 frag.png 会被判 400（这是防伪装，不是 bug）。
        fname = "frag" + (os.path.splitext(img_path)[1] or ".png")
        r = client.post("/api/repair/identify", data={
            "image": (io.BytesIO(raw), fname)},
            content_type="multipart/form-data")
        body = r.get_json() or {}
        ck("identify 真图 200", r.status_code == 200 and body.get("code") == 200,
           r.status_code)
        dd = body.get("data") or {}
        ck("identify 返回判定开关", "decided" in dd)
        ck("identify 返回候选分布", isinstance(dd.get("candidates"), list))
        ck("identify 返回变体", isinstance(dd.get("variants"), list))
        ck("identify 隐含 block 说明", bool(dd.get("blocked")))
        # 上传的临时文件必须被删掉
        leftovers = [x for x in os.listdir(UPLOAD_TMP)] if os.path.isdir(UPLOAD_TMP) else []
        ck("残片不留在服务器上", len(leftovers) <= 1, len(leftovers))
    else:
        print("  [SKIP] 本地图片不存在，跳过真图上传")

    print("[6] 只读性")
    before = store.q1("SELECT COUNT(*) AS n FROM pattern")["n"]
    identify(mat[1], profile="balanced")
    after = store.q1("SELECT COUNT(*) AS n FROM pattern")["n"]
    ck("识别不写库（pattern 条数不变）", before == after, (before, after))

    print("\n修复链自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    _ok_n, _fail_n = selftest()
    raise SystemExit(1 if _fail_n else 0)
