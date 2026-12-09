# -*- coding: utf-8 -*-
"""
数据库 ↔ 前端 绑定层
============================================================
★ 这个模块解决的是「两份纹样数据必然漂移」的问题。

    绑定前：
        index.html 内嵌 `const patternData = [...]`（709 条，670KB）  ← 数据源
        db/srxz_search.db 的 pattern 表（709 条）                     ← 副本
        ai_studio.py 读 index.html，检索接口读 db
        → 前端补一条，后端不知道；库里改一条，页面不变

    绑定后：
        db/srxz_search.db 的 pattern 表                                ← **唯一真源**
        ├─→ 前端：响应页面时由服务端注入 patternData（全局变量名不变）
        └─→ 后端：ai_studio.py 直接查库

★ 为什么前端仍用「运行时注入」而不是直接读一个静态 JSON 文件：
    · 前端有 12 处 `patternData.xxx` 的**同步**访问（渲染卡片、详情弹窗、
      首页精选、濒危纹样…）。改成 fetch 异步会打乱这些同步流程。
    · 运行时注入让 `patternData` 仍是全局变量，所有调用点零改动。
    · 注入由服务端在响应页面时完成 —— 数据永远与库同一时刻一致。

★ 一致性怎么保证：
    1. 注入时记录条数与内容哈希，health 接口对外暴露，前端可自查
    2. 前端拿到数据后与元信息比对，不一致就在控制台明确告警
    3. 库不可用时降级到「压缩快照」（只含筛选/匹配需要的字段）

自检见 db/binding_test.py（按项目约定：自检不与实现混在一个 .py）。
"""
import os
import json
import hashlib
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 前端字段名（camelCase）↔ 库列名（snake_case）
# ★ 必须与 db/store.py 的 _COLS 严格对应，两处任一漏字段都会导致
#   前端拿到 undefined —— 前端「缺字段」比「多字段」危险得多，
#   因为 undefined 在页面上会静默显示为空，不报错。
FRONT_FIELDS = (
    ("id", "id"),
    ("name", "name"),
    ("category", "category"),
    ("ethnicity", "ethnicity"),
    ("village", "village"),
    ("craft", "craft"),
    ("color", "color"),
    ("difficulty", "difficulty"),
    ("price", "price"),
    ("description", "description"),
    ("meaning", "meaning"),
    ("features", "features"),
    ("blockchain", "blockchain"),
    ("copyright", "copyright"),
    ("endangered", "endangered"),
    ("collectDate", "collect_date"),
    ("image", "image"),
    ("imageStatus", "image_status"),
    ("region", "region"),
    ("completeness", "completeness"),
    ("display", "display"),
    ("copywrite_status", "copywrite_status"),
    ("cultural_origin", "cultural_origin"),
    ("modern_application", "modern_application"),
    ("consumer_vision", "consumer_vision"),
    ("data_collection_code", "data_collection_code"),
)

# 布尔字段：库里是 0/1，前端要 true/false
BOOL_FIELDS = ("endangered", "display")
# 数字字段：库里是字符串（SQLite 动态类型），前端要数字
INT_FIELDS = ("id", "price", "completeness")

# ---------------------------------------------------------------------------
# ★ 隐藏记录（display=0）注入策略
#
# 背景：公开列表 / 详情 / 向量检索一律只认 display != 0，但首页为了兼容
# 12 处同步读取 patternData 的老代码，历史上把全量 26 字段都注入进 HTML。
# 商业化后「草稿 / 未确权档案的完整描述出现在公开页面源码里」不合适。
#
# 三种策略由 PATTERN_HIDDEN_MODE 控制：
#   full    全量 26 字段（含隐藏记录，历史口径）
#   compact 隐藏记录保留检索与展示必需字段，其余长文本 / 溯源细节留空
#   strict  完全不注入隐藏记录（**当前默认**）
#
# ★ 2026-11-18 口径变更：默认由 full 改为 strict。
#   原因：管理员在后台把一条纹样设为「隐藏」(display=0) 之后，首页仍在完整展示它——
#   下架操作在公开页面不生效，这在产品语义上是错的，也把未确权档案的全文
#   暴露在了公开页面的源码里。
#
# ★ 切到 strict 的实际影响（已实测，非估计）：
#       注入条数  2889 → 2228      濒危区 4 → 3 条
#       民族下拉  47 → 9 个         产地筛选 28 → 12
#   这些都是「隐藏记录本来就不该出现在公开页面」的应有结果。
#   若某天需要让某些记录重新出现在首页，正确做法是把它的 display 置 1（重新公开），
#   而不是切回 full 把 661 条隐藏记录一起放出来。
HIDDEN_MODES = ("full", "compact", "strict")
HIDDEN_MODE = (os.getenv("PATTERN_HIDDEN_MODE") or "strict").strip().lower()
if HIDDEN_MODE not in HIDDEN_MODES:
    HIDDEN_MODE = "strict"

# ---------------------------------------------------------------------------
# ★ Phase 0 规模化阀门：内联注入的纹样条数上限。
#
# 0      = 不限制（注入全量，保持现状；当前 2889 条约 3.9MB）。
# >0     = 只把前 N 条（ORDER BY id）注入 HTML，作为「接口不可用时的离线兜底种子」。
#
# 为什么收紧注入是安全的：
#   前端主网格与详情已经走接口 —— frontend/public/pages/js/pattern-library.js
#   的 load() 调 /api/search/patterns 分页、详情调 /api/search/detail/<id>；
#   内联 patternData 只在接口失败（离线）时由 localRecords() 兜底。
#   所以减少注入条数不会动到正常线上体验，只缩小离线兜底集合。
#   代价：根 index.html 内联的 featured / endangered 等首页特性直接遍历
#   patternData，开启上限后它们只能看到前 N 条 —— 5 万级数据上线前，
#   需先把这几个首页特性也改成接口驱动（Phase 1），再打开本开关。
# ---------------------------------------------------------------------------
try:
    PATTERN_INJECT_LIMIT = int(os.getenv("PATTERN_INJECT_LIMIT") or 0)
except (TypeError, ValueError):
    PATTERN_INJECT_LIMIT = 0
if PATTERN_INJECT_LIMIT < 0:
    PATTERN_INJECT_LIMIT = 0

# 首页精选名单（必须与 frontend/public/pages/index.html 的 initHomeFeatured
# 中硬编码的名单完全一致）。开启 PATTERN_INJECT_LIMIT 时，这些纹样会被
# 优先保留在注入集合里，避免首页精选区因内联数据被截断而退化成「前 6 条」。
HOME_FEATURED_NAMES = frozenset([
    "蝴蝶妈妈纹", "百鸟衣纹", "饕餮纹", "锡绣几何纹", "银角纹（西江型）", "飞天纹",
])


def cap_records(records, limit):
    """Phase 0 规模化：把内联注入集合截断到 limit 条，但优先保留首页精选
    名单与濒危纹样，保证首页精选区 / 濒危区在截断后依然正常显示。

    ★ 主网格与详情已由前端走 /api/search/patterns 与 /api/search/detail
      接口，内联 patternData 只作离线兜底 + 首页特性源；因此截断内联集合
      不会影响正常线上网格/详情，只缩小离线兜底与首页特性的可选范围。
    """
    if not limit or limit <= 0 or len(records) <= limit:
        return records
    out, seen = [], set()
    for r in records:
        if r.get("name") in HOME_FEATURED_NAMES or r.get("endangered"):
            out.append(r)
            seen.add(r.get("id"))
    for r in records:
        if len(out) >= limit:
            break
        rid = r.get("id")
        if rid not in seen:
            out.append(r)
            seen.add(rid)
    return out

# compact 模式下隐藏记录保留的字段：足够渲染首页精选 / 濒危区 / 3D 下拉
# 与筛选匹配，又不暴露 description / meaning / cultural_origin 等长文本。
_COMPACT_KEEP = frozenset((
    "id", "name", "category", "ethnicity", "craft", "features", "image",
    "imageStatus", "display", "copyright", "price", "endangered",
    "region", "village", "data_collection_code", "collectDate",
))


def mask_hidden_record(rec):
    """隐藏记录脱敏：保留键结构（前端缺字段比空字段更危险），只清空值。"""
    out = {}
    for k, v in rec.items():
        if k in _COMPACT_KEEP:
            out[k] = v
        elif k in BOOL_FIELDS:
            out[k] = False
        elif k in INT_FIELDS:
            out[k] = 0
        else:
            out[k] = ""
    return out

# 页面里必须**唯一**出现的占位符。
# ★ 唯一性很重要：服务端用 replace(token, value, 1) 只替换第一处，
#   如果同一个串出现两次（比如 `const X = X;`），会替换到错的那个。
TOKENS = ("__PATTERN_DATA_JSON__", "__PATTERN_META_JSON__",
          "__PATTERN_SNAPSHOT_JSON__", "__PATTERN_SOURCE_VALUE__")


def row_to_front(row):
    """库行 → 前端字段结构（字段名 camelCase、类型对齐前端原数据）。"""
    out = {}
    for front, col in FRONT_FIELDS:
        v = row.get(col, "")
        if front in BOOL_FIELDS:
            out[front] = bool(v)
        elif front in INT_FIELDS:
            try:
                out[front] = int(v or 0)
            except (TypeError, ValueError):
                out[front] = 0
        else:
            out[front] = "" if v is None else str(v)
    return out


def load_front_records(include_hidden=True, hidden_mode=None):
    """
    从库读纹样，转成前端结构。

    include_hidden=True → 含 display=0 的记录（默认）。
      前端原数据就是全量，AI 工坊的版样库也需要全量
      （版样锚点匹配用全量，min_score 阈值是在全量上标定的）。
    hidden_mode 覆盖模块级 HIDDEN_MODE，便于自检逐模式验证。

    ★ strict 与 include_hidden=False 等价；compact 只脱敏隐藏记录，
      可见记录始终原样输出。
    """
    import db.store as store
    mode = (hidden_mode or HIDDEN_MODE)
    if mode not in HIDDEN_MODES:
        mode = "full"
    sql = "SELECT * FROM pattern"
    if not include_hidden or mode == "strict":
        sql += " WHERE display != 0"
    sql += " ORDER BY id"
    rows = [row_to_front(r) for r in store.q(sql)]
    if mode == "compact":
        rows = [r if r.get("display") else mask_hidden_record(r) for r in rows]
    return rows


def build_stats():
    """首页对外数字的唯一来源（全库口径）。

    ★ 为什么口径是「全库」而不是「可见」：
      首页要回答的是「我们收录了多少、覆盖多少民族、多少濒危」，
      这是档案体量；「已开放浏览多少条」是另一层信息，作为小字并列给出。
      两者混用才会自相矛盾（原来 458 无来源、47 用全库、34% 用过期分母）。
    ★ 为什么单独查 SQL 而不从 records 算：strict 模式下 records 只有可见集，
      直接从它算会把 2889 算成 2228、47 民族算成 9。
    ★ 失败一律降级为 None，前端保留 HTML 里的静态兜底值，绝不让首页 500。
    """
    stats = {"total": None, "visible": None, "ethnicTotal": None,
             "ethnicVisible": None, "endangered": None, "endangeredRate": None,
             "traceable": None, "sourceCount": None, "copyrightDone": None}
    try:
        import db.store as store
        row = store.q1(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(CASE WHEN display != 0 THEN 1 ELSE 0 END), 0) AS visible, "
            "COALESCE(SUM(CASE WHEN endangered = 1 THEN 1 ELSE 0 END), 0) AS endangered, "
            "COALESCE(SUM(CASE WHEN copywrite_status = 'completed' THEN 1 ELSE 0 END), 0) "
            "       AS copyright_done, "
            "COUNT(DISTINCT CASE WHEN TRIM(COALESCE(ethnicity, '')) <> '' "
            "                   THEN TRIM(ethnicity) END) AS ethnic_total, "
            "COUNT(DISTINCT CASE WHEN display != 0 AND TRIM(COALESCE(ethnicity, '')) <> '' "
            "                   THEN TRIM(ethnicity) END) AS ethnic_visible "
            "FROM pattern") or {}
        total = int(row.get("total") or 0)
        stats.update({
            "total": total,
            "visible": int(row.get("visible") or 0),
            "ethnicTotal": int(row.get("ethnic_total") or 0),
            "ethnicVisible": int(row.get("ethnic_visible") or 0),
            "endangered": int(row.get("endangered") or 0),
            "endangeredRate": round(int(row.get("endangered") or 0) * 100.0 / total, 1)
                              if total else 0.0,
            # ★ 首页原来写「版权登记 15」，库内 copywrite_status='completed' 只有 3 条。
            #   这个数字是对外的权属陈述，必须用库内真值。
            "copyrightDone": int(row.get("copyright_done") or 0),
        })
    except Exception as exc:  # noqa: BLE001
        print("[warn] 首页统计（pattern）失败，前端用静态兜底：%s" % exc)
    # 溯源覆盖：有 pattern_source 记录的纹样数（治理库才有这张表，缺表不算错）
    try:
        import db.store as store
        stats["traceable"] = int(store.q1(
            "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_source "
            "WHERE pattern_id > 0")["n"])
        stats["sourceCount"] = int(store.q1(
            "SELECT COUNT(*) AS n FROM crawl_source WHERE enabled = 1")["n"])
    except Exception as exc:  # noqa: BLE001
        print("[info] 首页统计（溯源/源站）不可用，留空：%s" % exc)
    return stats


def build_payload(hidden_mode=None):
    """
    生成注入用的完整载荷。

    返回 dict：
        records  —— 纹样（前端 patternData 用，受 PATTERN_HIDDEN_MODE 影响，
                   并受 PATTERN_INJECT_LIMIT 条数上限约束）
        snapshot —— 压缩快照（库不可用时的降级用）
        meta     —— 条数 / 哈希 / 时间戳（一致性校验用）+ stats（首页对外数字）
    """
    mode = (hidden_mode or HIDDEN_MODE)
    all_records = load_front_records(include_hidden=True, hidden_mode=mode)
    # ★ count 永远是全量（与库一致，供健康/一致性校验与首页统计使用）；
    #   injectedCount 才是真正注入 HTML 的条数（受 PATTERN_INJECT_LIMIT 约束）。
    records = cap_records(all_records, PATTERN_INJECT_LIMIT)
    snapshot = [_snapshot_of(r) for r in records]
    meta = {
        "count": len(all_records),
        "injectedCount": len(records),
        "injectLimit": PATTERN_INJECT_LIMIT or None,
        "visibleCount": sum(1 for r in all_records if r.get("display")),
        "ethnicCount": len({r.get("ethnicity") for r in all_records if r.get("ethnicity")}),
        "categoryCount": len({r.get("category") for r in all_records if r.get("category")}),
        "stats": build_stats(),
        # 内容哈希：前端可与 /api/search/health 的值比对。
        # 上限开启时哈希只覆盖注入的那部分，离线兜底自洽即可。
        "hash": data_hash(records),
        "generatedAt": _now(),
        "source": "db",
        "hiddenMode": mode if mode in HIDDEN_MODES else "full",
    }
    return {"records": records, "snapshot": snapshot, "meta": meta}


# 首页每次请求都要全表读 2889 行、逐条算哈希、再序列化 3 份 JSON，
# 实测约 150ms。数据只在导入/编辑时变化，按指纹缓存即可把重复请求降到 ~1ms。
_PAYLOAD_CACHE = {"sig": None, "payload": None}
_PAYLOAD_LOCK = threading.Lock()


def payload_signature():
    """轻量数据指纹：总条数 + 可见条数 + 最近更新时间。

    ★ 不能只看文件 mtime：SQLite WAL 模式下写入先进 -wal，主库 mtime 可能不变；
      也不能只看条数：改一条已有纹样的内容不会改变条数。
      upsert_pattern() 每次写都会刷新 updated_at，所以两者组合能捕获增删改。

    ★ 为什么还要 `visible`（display != 0 的条数）：
      后台改纹样会顺手写 updated_at，但运维用 SQL 直接下架
      （`UPDATE pattern SET display=0 WHERE id=…`）通常不会动 updated_at。
      少了这一维，签名不变 → 首页缓存不失效 → 下架后首页照旧显示，
      而且要等到下一次有任何改动才「突然」生效，排查起来极其费劲。
    """
    import db.store as store
    row = store.q1("SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), '') AS t, "
                   "COALESCE(SUM(CASE WHEN display != 0 THEN 1 ELSE 0 END), 0) AS v "
                   "FROM pattern") or {}
    return (int(row.get("n") or 0), str(row.get("t") or ""),
            int(row.get("v") or 0))


def cached_payload():
    """按数据指纹返回注入载荷；自建库/表未就绪时退回实时构建。"""
    try:
        sig = payload_signature()
    except Exception:  # noqa: BLE001
        return build_payload()
    with _PAYLOAD_LOCK:
        if _PAYLOAD_CACHE["sig"] == sig and _PAYLOAD_CACHE["payload"] is not None:
            return _PAYLOAD_CACHE["payload"]
        payload = build_payload()
        # generatedAt 会随缓存冻结，语义变为「这份数据的生成时间」而非请求时间；
        # 一致性校验用的是 meta.hash（只基于 records），不受影响。
        _PAYLOAD_CACHE["sig"] = sig
        _PAYLOAD_CACHE["payload"] = payload
        return payload


def _snapshot_of(rec):
    """压缩快照：只保留筛选与手动指定需要的字段。

    ★ 不含 description / meaning / cultural_origin 等长文本 ——
      离线兜底只用于「展示列表 + 手动指定版样」，不需要完整描述。
      体积从 670KB 降到几十 KB，代价是兜底时看不到完整构图描述。
    """
    return {
        "id": rec.get("id"),
        "name": rec.get("name"),
        "category": rec.get("category"),
        "ethnicity": rec.get("ethnicity"),
        "craft": rec.get("craft"),
        "features": rec.get("features"),
        "display": rec.get("display"),
    }


def data_hash(records):
    """纹样集合的内容哈希（用于一致性校验）。"""
    h = hashlib.sha256()
    for r in records:
        h.update(json.dumps(r, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return h.hexdigest()


def _now():
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")


def render_js(payload):
    """
    把载荷渲染成前端注入脚本。

    ★ 输出的是一个**立即执行**的 IIFE，给 `window.patternData` 赋值 ——
      前端 12 处 `patternData.xxx` 的同步访问全部照旧，不用改一行。
    """
    records = payload["records"]
    snapshot = payload["snapshot"]
    meta = payload["meta"]
    return (
        "/* 纹样数据由服务端从数据库注入 —— 数据库是唯一真源。\n"
        "   本文件由 db/binding.py 在响应页面时生成，\n"
        "   不要手工编辑；数据变更请改数据库。 */\n"
        "(function(){\n"
        "  window.__PATTERN_META__ = %s;\n"
        "  window.patternData = %s;\n"
        "  window.__PATTERN_SNAPSHOT__ = %s;\n"
        "})();\n"
    ) % (json.dumps(meta, ensure_ascii=False),
         json.dumps(records, ensure_ascii=False, separators=(",", ":")),
         json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")))
