# -*- coding: utf-8 -*-
"""
素染新章 · 建库阶段数据模型（纹样基因库）
============================================================
对应流程：
    完整纹样导入 → 三维分类标注（工艺×母题×支系）→ 结构拆解（人工定义单元标准）
    → 语义标注（文献 + 传承人，人工主导）→ 知识图谱构建

职责边界：
    · 本模块只做「标注数据与图谱」的读写，不改正式区 pattern 表；
    · 所有数据落在 db/srxz_search.db（MySQL 配置下走同一套 SQL 方言适配）；
    · 知识图谱是**派生数据**：由已审核标注通过 rebuild_graph() 重建，
      origin='auto' 的边可整体删除重建，origin='manual' 的边永不自动改动。

三条硬约束（不要因为接了 API 就放松）：
    1. 母题/支系/结构单元是**词典**，用 code 引用，不允许在标注里自由文本造词；
    2. 语义标注的人工主导体现在默认 draft + reviewed 必须带 reviewer；
    3. 传承人只存脱敏代号 speaker_code（ASCII 编码），不存真名、不存联系方式。

本模块不依赖 Flask，可被接口、自检脚本、离线导入共用。
"""
import json
import os
import re
import threading
from datetime import datetime

from . import store

SCHEMA_SQLITE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "schema_gene_bank.sql")
SCHEMA_MYSQL = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "schema_gene_bank_mysql.sql")
SCHEMA_KEY = "gene_bank_schema_version"
SCHEMA_VERSION = "1"

_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
_SPEAKER_RE = re.compile(r"^[A-Za-z0-9_-]{3,40}$")

SOURCE_TYPES = frozenset(("field", "literature", "informant", "ai_suggest", "other"))
STATUSES = frozenset(("draft", "reviewed", "rejected"))
UNIT_STATUSES = frozenset(("draft", "approved", "deprecated"))
# 两个「如实留空」的占位取值，单点定义，工具与统计共用同一份：
#   BRANCH_UNKNOWN —— 现有产地字段只到省级（含多省串）；village 709 条有值，
#     但其中 56 条是「（待补：具体村寨）」占位、653 条只到**县级**（268 个去重值，
#     最大一堆是「北京市东城区」）。县级地名属地理，不等于民族学支系，
#     所以宁可挂占位，也不冒充「施洞苗」这类支系认定。
#   CRAFT_UNKNOWN  —— 库内把工艺写成「未标注」，不是我们漏抽。
BRANCH_UNKNOWN = "B_UNKNOWN"
CRAFT_UNKNOWN = "未标注"
# ---------------- 结构单元标准（v1，见 docs/plan/structure_unit_standard.md）--------
# symmetry 用**封闭词表**，因为它会被下游的「结构引导修复」当约束用：
# 自由文本（「镜像」「大概左右对称」）没法喂给生成模型，也没法做一致性校验。
# 8 个取值覆盖传统纹样里能人工判断的对称类型，更复杂的平面群写进 geometry.group。
SYMMETRY_VALUES = ("none", "m1", "m2", "r2", "r4", "r6", "m2r4", "m2r6")
SYMMETRY_LABELS = {
    "none": "无对称（自由式）",
    "m1": "1 条镜像轴",
    "m2": "2 条互相垂直的镜像轴",
    "r2": "中心对称（180° 旋转）",
    "r4": "90° 旋转对称",
    "r6": "60° 旋转对称",
    "m2r4": "双轴镜像 + 90° 旋转（团花常见，等价 p4m）",
    "m2r6": "双轴镜像 + 60° 旋转（等价 p6m）",
}
# 标注员写中文时自动归一；写了词表外的词**直接报错**，不静默接受——
# 静默接受等于标准失效，三个月后库里又是一堆「镜像」「左右对称」的混合体。
SYMMETRY_ALIASES = {
    "": "", "none": "none", "无": "none", "无对称": "none", "自由式": "none",
    "镜像": "m1", "单轴镜像": "m1", "左右对称": "m1", "上下对称": "m1", "m1": "m1",
    "双轴镜像": "m2", "双向对称": "m2", "m2": "m2",
    "中心对称": "r2", "旋转180": "r2", "180度旋转": "r2", "r2": "r2",
    "90度旋转": "r4", "四重旋转": "r4", "r4": "r4",
    "60度旋转": "r6", "六重旋转": "r6", "r6": "r6",
    "团花": "m2r4", "p4m": "m2r4", "m2r4": "m2r4",
    "p6m": "m2r6", "m2r6": "m2r6",
}
# 单元类型：封闭六类，code 前缀 SU_。前缀不是装饰——知识图谱里 motif / branch /
# structure_unit 三类节点混在同一张边表里，靠前缀一眼能分清谁是谁。
UNIT_KINDS = ("SU_DANDU", "SU_SHIHE", "SU_TUANHUA", "SU_JIAOYU",
              "SU_ERFANG", "SU_SIFANG")
UNIT_KIND_LABELS = {
    "SU_DANDU": "单独纹样（无重复，自由式）",
    "SU_SHIHE": "适合纹样（受外轮廓约束）",
    "SU_TUANHUA": "团花（适合纹样子类：中心放射 + ≥4 次旋转）",
    "SU_JIAOYU": "角隅纹样（只出现在角/边缘）",
    "SU_ERFANG": "二方连续（沿一个方向平移重复）",
    "SU_SIFANG": "四方连续（沿两个方向平移重复）",
}
UNIT_CODE_PREFIX = "SU_"


def _unit_code(value):
    """结构单元 code：必须 `SU_` 开头且大写 ASCII。

    不做成「建议」而做成硬校验：`structure_unit` 现在是 0 条，此刻收紧零成本；
    等库里攒了几百条再收紧，就得写迁移脚本逐个改名。
    """
    v = _code(value, "code")
    if not v.startswith(UNIT_CODE_PREFIX):
        raise GeneBankError("结构单元 code 必须以 %s 开头（见 docs/plan/"
                            "structure_unit_standard.md），收到：%s"
                            % (UNIT_CODE_PREFIX, v))
    return v


def _unit_kind(geometry):
    """geometry.kind 若给出，必须是六类之一（不给出=允许，如实留空）。"""
    if not isinstance(geometry, dict):
        return
    kind = geometry.get("kind")
    if kind in (None, ""):
        return
    if str(kind) not in UNIT_KINDS:
        raise GeneBankError("geometry.kind 必须是 %s 之一，收到：%s"
                            % ("/".join(UNIT_KINDS), str(kind)[:40]))


def _symmetry(value):
    """把标注员写的对称性归一到封闭词表；空值合法（= 未标注，如实留空）。"""
    raw = ("" if value is None else str(value)).strip()
    if raw == "":
        return ""
    key = raw.lower().replace(" ", "").replace("_", "")
    for alias, code in SYMMETRY_ALIASES.items():
        if alias.replace("_", "") == key:
            return code
    raise GeneBankError(
        "symmetry 只接受 %s 或中文别名（见 docs/plan/structure_unit_standard.md），收到：%s"
        % ("/".join(SYMMETRY_VALUES), raw[:40]))
# 工艺关键词：用于回答「未标注那 1276 条还有多少能从名称/特征里救回来」。
# 只认**工艺本身**的词，不含「蓝」「银」这类材质/色名——那是猜不是证。
CRAFT_KEYWORDS = ("刺绣", "织锦", "蜡染", "银饰", "扎染", "挑花", "编织", "剪纸",
                  "唐卡", "年画", "壁画", "漆器", "木雕", "缂丝", "潮绣", "苏绣",
                  "蓝印", "堆绣", "皮影", "景泰蓝")
RELATIONS = frozenset(("has_motif", "belongs_to_branch", "parent_motif",
                       "has_unit", "composed_of", "documented_by"))
NODE_TYPES = frozenset(("pattern", "motif", "branch", "structure_unit", "semantic"))

_INIT_LOCK = threading.Lock()
_INITED = False


class GeneBankError(ValueError):
    """建库数据不合法。接口层映射为 400，不暴露堆栈。"""


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _s(value, field, maxlen=200, required=False):
    v = "" if value is None else str(value).strip()
    if required and not v:
        raise GeneBankError("%s 不能为空" % field)
    if len(v) > maxlen:
        raise GeneBankError("%s 超过 %d 字符" % (field, maxlen))
    return v


def _code(value, field):
    v = _s(value, field, 64, required=True)
    if not _CODE_RE.match(v):
        raise GeneBankError("%s 只能是 2-64 位 ASCII 字母/数字/下划线/连字符" % field)
    return v


def _conf(value):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise GeneBankError("confidence 必须是 0~1 的数字")
    if not 0.0 <= v <= 1.0:
        raise GeneBankError("confidence 必须在 0~1 之间")
    return v


def _status(value):
    v = _s(value, "status", 16) or "draft"
    if v not in STATUSES:
        raise GeneBankError("status 必须是 %s 之一" % "/".join(sorted(STATUSES)))
    return v


def _unit_status(value):
    v = _s(value, "status", 16) or "draft"
    if v not in UNIT_STATUSES:
        raise GeneBankError("结构单元 status 必须是 %s 之一" % "/".join(sorted(UNIT_STATUSES)))
    return v


def _source_type(value):
    v = _s(value, "source_type", 24) or "field"
    if v not in SOURCE_TYPES:
        raise GeneBankError("source_type 必须是 %s 之一" % "/".join(sorted(SOURCE_TYPES)))
    return v


def _json_text(value, field):
    if value is None or value == "":
        return "{}"
    if isinstance(value, str):
        try:
            obj = json.loads(value)
        except (ValueError, TypeError):
            raise GeneBankError("%s 不是合法 JSON" % field)
    else:
        obj = value
    if not isinstance(obj, dict):
        raise GeneBankError("%s 必须是 JSON 对象" % field)
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def _speaker(value):
    v = _s(value, "speaker_code", 40)
    if v and not _SPEAKER_RE.match(v):
        raise GeneBankError("speaker_code 必须是 3-40 位 ASCII 代号，禁止填真名")
    return v


def _aliases(value):
    """别名只接受 字符串 / 列表 / 元组；null、数字、字典一律拒绝。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = [a.strip() for a in value.split(",") if a.strip()]
    elif isinstance(value, (list, tuple)):
        items = [str(a).strip() for a in value if str(a).strip()]
    else:
        raise GeneBankError("aliases 必须是字符串、数组或 null")
    for a in items:
        if len(a) > 120:
            raise GeneBankError("aliases 单项不能超过 120 字符")
    return items[:20]


def _limit(value, default=200, maximum=500):
    """分页上限钳制：负数在 SQLite 里表示『不限制』，必须拦住。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, maximum))


def init_gene_bank():
    """幂等建表。可在部署时显式调用；模块首次写入也会自动调用。"""
    global _INITED
    with _INIT_LOCK:
        path = SCHEMA_MYSQL if store.is_mysql() else SCHEMA_SQLITE
        with open(path, "r", encoding="utf-8") as fp:
            ddl = fp.read()
        for stmt in store._split_sql(ddl):
            store.execute(stmt)
        try:
            if store.get_meta(SCHEMA_KEY) != SCHEMA_VERSION:
                store.set_meta(SCHEMA_KEY, SCHEMA_VERSION)
        except Exception:                        # noqa: BLE001
            pass                                 # schema_meta 可能尚未建立，不影响表结构
        _INITED = True
    return True


def _ensure():
    if not _INITED:
        init_gene_bank()


def _pattern_exists(pid):
    try:
        n = int(pid)
    except (TypeError, ValueError):
        raise GeneBankError("pattern_id 必须是整数")
    row = store.q1("SELECT id FROM pattern WHERE id=?", (n,))
    if not row:
        raise GeneBankError("纹样不存在：%s" % n)
    return n


def _dict_exists(table, code, label):
    row = store.q1("SELECT code FROM %s WHERE code=?" % table, (code,))
    if not row:
        raise GeneBankError("%s 不存在：%s（请先在词典中登记）" % (label, code))
    return code


# ============================================================
# 词典：母题 / 支系 / 结构单元标准
# ============================================================
def upsert_motif(code, name, parent_code="", aliases=(), note="", actor=""):
    _ensure()
    c = _code(code, "code")
    n = _s(name, "name", 120, required=True)
    p = _s(parent_code, "parent_code", 64)
    if p and p == c:
        raise GeneBankError("母题不能以自己为上级")
    if p:
        _dict_exists("motif", p, "上级母题")
    al = json.dumps(_aliases(aliases), ensure_ascii=False)
    now = _now()
    old = store.q1("SELECT code FROM motif WHERE code=?", (c,))
    if old:
        # 词典没有 created_by 字段：更新时不能凭空造列，actor 只用于调用方审计。
        store.execute(
            "UPDATE motif SET name=?, parent_code=?, aliases=?, note=?, "
            "updated_at=? WHERE code=?",
            (n, p, al, _s(note, "note", 500), now, c))
    else:
        store.execute(
            "INSERT INTO motif(code,name,parent_code,aliases,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (c, n, p, al, _s(note, "note", 500), now, now))
    return store.q1("SELECT * FROM motif WHERE code=?", (c,))


def list_motifs(parent_code=None, keyword="", limit=200):
    _ensure()
    sql, args = "SELECT * FROM motif WHERE 1=1", []
    if parent_code is not None:
        sql += " AND parent_code=?"; args.append(_s(parent_code, "parent_code", 64))
    if keyword:
        sql += " AND (name LIKE ? OR code LIKE ? OR aliases LIKE ?)"
        kw = "%" + _s(keyword, "keyword", 80) + "%"
        args.extend((kw, kw, kw))
    sql += " ORDER BY code LIMIT ?"; args.append(_limit(limit, 200, 500))
    return store.q(sql, args)


def upsert_branch(code, name, ethnicity="", region="", note="", actor=""):
    _ensure()
    c = _code(code, "code")
    n = _s(name, "name", 120, required=True)
    now = _now()
    row = store.q1("SELECT code FROM branch WHERE code=?", (c,))
    if row:
        store.execute(
            "UPDATE branch SET name=?,ethnicity=?,region=?,note=?,updated_at=? WHERE code=?",
            (n, _s(ethnicity, "ethnicity", 40), _s(region, "region", 80),
             _s(note, "note", 500), now, c))
    else:
        store.execute(
            "INSERT INTO branch(code,name,ethnicity,region,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (c, n, _s(ethnicity, "ethnicity", 40), _s(region, "region", 80),
             _s(note, "note", 500), now, now))
    return store.q1("SELECT * FROM branch WHERE code=?", (c,))


def list_branches(ethnicity=None, limit=200):
    _ensure()
    sql, args = "SELECT * FROM branch WHERE 1=1", []
    if ethnicity:
        sql += " AND ethnicity=?"; args.append(_s(ethnicity, "ethnicity", 40))
    sql += " ORDER BY code LIMIT ?"; args.append(_limit(limit, 200, 500))
    return store.q(sql, args)


def upsert_structure_unit(code, motif_code, name, definition, symmetry="",
                          geometry=None, example_image="", status="draft", actor=""):
    _ensure()
    c = _unit_code(code)
    m = _code(motif_code, "motif_code")
    _dict_exists("motif", m, "母题")
    st = _unit_status(status)
    _unit_kind(geometry)
    now = _now()
    vals = (m, _s(name, "name", 120, required=True),
            _s(definition, "definition", 2000, required=True),
            _symmetry(symmetry), _json_text(geometry, "geometry"),
            _s(example_image, "example_image", 300), st,
            _s(actor, "actor", 80), now)
    row = store.q1("SELECT code FROM structure_unit WHERE code=?", (c,))
    if row:
        # created_by 是「首次创建人」，更新时不覆盖。
        store.execute(
            "UPDATE structure_unit SET motif_code=?,name=?,definition=?,symmetry=?,"
            "geometry_json=?,example_image=?,status=?,updated_at=? WHERE code=?",
            vals[:7] + (now, c))
    else:
        store.execute(
            "INSERT INTO structure_unit(code,motif_code,name,definition,symmetry,"
            "geometry_json,example_image,status,created_by,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (c,) + vals[:8] + (now, now))
    return store.q1("SELECT * FROM structure_unit WHERE code=?", (c,))


def list_structure_units(motif_code=None, status=None, limit=200):
    _ensure()
    sql, args = "SELECT * FROM structure_unit WHERE 1=1", []
    if motif_code:
        sql += " AND motif_code=?"; args.append(_code(motif_code, "motif_code"))
    if status:
        sql += " AND status=?"; args.append(_unit_status(status))
    sql += " ORDER BY code LIMIT ?"; args.append(_limit(limit, 200, 500))
    return store.q(sql, args)


# ============================================================
# 标注：三维分类 / 结构拆解 / 语义
# ============================================================
def add_taxonomy(pattern_id, craft, motif_code, branch_code, source_type="field",
                 source_ref="", confidence=1.0, status="draft", annotator="", note=""):
    """幂等写入一条（纹样×工艺×母题×支系）标注。"""
    _ensure()
    pid = _pattern_exists(pattern_id)
    cr = _s(craft, "craft", 60, required=True)
    mc = _code(motif_code, "motif_code")
    bc = _code(branch_code, "branch_code")
    _dict_exists("motif", mc, "母题")
    _dict_exists("branch", bc, "支系")
    st = _status(status)
    if st == "reviewed" and not _s(annotator, "annotator", 80):
        raise GeneBankError("审核通过的标注必须留下 annotator")
    now = _now()
    vals = (pid, cr, mc, bc, _source_type(source_type),
            _s(source_ref, "source_ref", 200), _conf(confidence), st,
            _s(annotator, "annotator", 80), _s(note, "note", 500), now, now)
    exists = store.q1(
        "SELECT id FROM pattern_taxonomy WHERE pattern_id=? AND craft=? "
        "AND motif_code=? AND branch_code=?", (pid, cr, mc, bc))
    if exists:
        store.execute(
            "UPDATE pattern_taxonomy SET source_type=?,source_ref=?,confidence=?,"
            "status=?,annotator=?,note=?,updated_at=? WHERE id=?", vals[4:11] + (exists["id"],))
        rid = exists["id"]
    else:
        rid = store.execute(
            "INSERT INTO pattern_taxonomy(pattern_id,craft,motif_code,branch_code,"
            "source_type,source_ref,confidence,status,annotator,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", vals)
    return store.q1("SELECT * FROM pattern_taxonomy WHERE id=?", (rid,))


def list_taxonomy(pattern_id=None, motif_code=None, branch_code=None,
                  status=None, limit=200):
    _ensure()
    sql, args = "SELECT * FROM pattern_taxonomy WHERE 1=1", []
    if pattern_id is not None:
        sql += " AND pattern_id=?"; args.append(_pattern_exists(pattern_id))
    if motif_code:
        sql += " AND motif_code=?"; args.append(_code(motif_code, "motif_code"))
    if branch_code:
        sql += " AND branch_code=?"; args.append(_code(branch_code, "branch_code"))
    if status:
        sql += " AND status=?"; args.append(_status(status))
    sql += " ORDER BY pattern_id, id LIMIT ?"; args.append(_limit(limit, 200, 500))
    return store.q(sql, args)


def add_structure(pattern_id, unit_code, unit_no=0, position=None, params=None,
                  annotator="", status="draft", note=""):
    _ensure()
    pid = _pattern_exists(pattern_id)
    uc = _code(unit_code, "unit_code")
    _dict_exists("structure_unit", uc, "结构单元")
    try:
        no = int(unit_no)
    except (TypeError, ValueError):
        raise GeneBankError("unit_no 必须是整数")
    if no < 0 or no > 999:
        raise GeneBankError("unit_no 超出 0~999")
    st = _status(status)
    now = _now()
    vals = (pid, uc, no, _json_text(position, "position"),
            _json_text(params, "params"), _s(annotator, "annotator", 80), st,
            _s(note, "note", 500), now, now)
    exists = store.q1("SELECT id FROM pattern_structure WHERE pattern_id=? AND "
                      "unit_code=? AND unit_no=?", (pid, uc, no))
    if exists:
        store.execute("UPDATE pattern_structure SET position_json=?,params_json=?,"
                      "annotator=?,status=?,note=?,updated_at=? WHERE id=?",
                      vals[3:9] + (exists["id"],))
        rid = exists["id"]
    else:
        rid = store.execute(
            "INSERT INTO pattern_structure(pattern_id,unit_code,unit_no,position_json,"
            "params_json,annotator,status,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)", vals)
    return store.q1("SELECT * FROM pattern_structure WHERE id=?", (rid,))


def list_structure(pattern_id=None, limit=200):
    _ensure()
    sql, args = "SELECT * FROM pattern_structure WHERE 1=1", []
    if pattern_id is not None:
        sql += " AND pattern_id=?"; args.append(_pattern_exists(pattern_id))
    sql += " ORDER BY pattern_id, unit_no, id LIMIT ?"
    args.append(_limit(limit, 200, 500))
    return store.q(sql, args)


def add_semantic(pattern_id, source_type, statement, source_ref="", citation="",
                 speaker_code="", confidence=1.0, status="draft", reviewer=""):
    """语义标注写入。默认 draft；reviewed 必须给出 reviewer 且来源可溯。"""
    _ensure()
    pid = _pattern_exists(pattern_id)
    st = _status(status)
    src = _source_type(source_type)
    text = _s(statement, "statement", 4000, required=True)
    spk = _speaker(speaker_code)
    if st == "reviewed":
        if not _s(reviewer, "reviewer", 80):
            raise GeneBankError("审核通过的语义标注必须留下 reviewer")
        if not _s(source_ref, "source_ref", 200) and not _s(citation, "citation", 2000):
            raise GeneBankError("审核通过的语义标注必须有文献出处或采集编号")
    if src == "informant" and not spk:
        raise GeneBankError("传承人口述必须提供脱敏 speaker_code")
    now = _now()
    rid = store.execute(
        "INSERT INTO semantic_annotation(pattern_id,source_type,statement,source_ref,"
        "citation,speaker_code,confidence,status,reviewer,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (pid, src, text, _s(source_ref, "source_ref", 200),
         _s(citation, "citation", 2000), spk, _conf(confidence), st,
         _s(reviewer, "reviewer", 80), now, now))
    return store.q1("SELECT * FROM semantic_annotation WHERE id=?", (rid,))


def list_semantic(pattern_id=None, status=None, limit=200):
    _ensure()
    sql, args = "SELECT * FROM semantic_annotation WHERE 1=1", []
    if pattern_id is not None:
        sql += " AND pattern_id=?"; args.append(_pattern_exists(pattern_id))
    if status:
        sql += " AND status=?"; args.append(_status(status))
    sql += " ORDER BY pattern_id, id LIMIT ?"; args.append(_limit(limit, 200, 500))
    return store.q(sql, args)


# ============================================================
# 知识图谱
# ============================================================
def add_edge(src_type, src_id, relation, dst_type, dst_id, evidence="",
             weight=1.0, origin="manual", status="active"):
    _ensure()
    st, dt = _s(src_type, "src_type", 24), _s(dst_type, "dst_type", 24)
    rel = _s(relation, "relation", 40)
    if st not in NODE_TYPES or dt not in NODE_TYPES:
        raise GeneBankError("src_type / dst_type 必须是 %s 之一" % "/".join(sorted(NODE_TYPES)))
    if rel not in RELATIONS:
        raise GeneBankError("relation 必须是 %s 之一" % "/".join(sorted(RELATIONS)))
    org = _s(origin, "origin", 16)
    if org not in ("auto", "manual"):
        raise GeneBankError("origin 只能是 auto 或 manual")
    exists = store.q1(
        "SELECT id FROM knowledge_edge WHERE src_type=? AND src_id=? AND relation=? "
        "AND dst_type=? AND dst_id=?", (st, _s(src_id, "src_id", 64), rel,
                                        dt, _s(dst_id, "dst_id", 64)))
    if exists:
        return store.q1("SELECT * FROM knowledge_edge WHERE id=?", (exists["id"],))
    rid = store.execute(
        "INSERT INTO knowledge_edge(src_type,src_id,relation,dst_type,dst_id,evidence,"
        "weight,origin,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (st, _s(src_id, "src_id", 64), rel, dt, _s(dst_id, "dst_id", 64),
         _s(evidence, "evidence", 500), _conf(weight), org,
         _s(status, "status", 16) or "active", _now()))
    return store.q1("SELECT * FROM knowledge_edge WHERE id=?", (rid,))


def rebuild_graph():
    """从已审核标注重建派生边。manual 边保留；多次调用结果一致。"""
    _ensure()
    store.execute("DELETE FROM knowledge_edge WHERE origin='auto'")
    added = 0
    for r in store.q("SELECT * FROM motif WHERE parent_code!=''"):
        add_edge("motif", r["code"], "parent_motif", "motif", r["parent_code"],
                 origin="auto", evidence="motif.parent_code")
        added += 1
    for r in store.q("SELECT * FROM pattern_taxonomy WHERE status='reviewed'"):
        pid = str(r["pattern_id"])
        add_edge("pattern", pid, "has_motif", "motif", r["motif_code"],
                 origin="auto", evidence="taxonomy#%s" % r["id"],
                 weight=r["confidence"])
        add_edge("pattern", pid, "belongs_to_branch", "branch", r["branch_code"],
                 origin="auto", evidence="taxonomy#%s" % r["id"],
                 weight=r["confidence"])
        added += 2
    for r in store.q("SELECT * FROM structure_unit WHERE status='approved'"):
        add_edge("motif", r["motif_code"], "has_unit", "structure_unit", r["code"],
                 origin="auto", evidence="structure_unit#%s" % r["id"])
        added += 1
    for r in store.q("SELECT * FROM pattern_structure WHERE status='reviewed'"):
        add_edge("pattern", str(r["pattern_id"]), "composed_of", "structure_unit",
                 r["unit_code"], origin="auto", evidence="structure#%s" % r["id"])
        added += 1
    for r in store.q("SELECT * FROM semantic_annotation WHERE status='reviewed'"):
        add_edge("pattern", str(r["pattern_id"]), "documented_by", "semantic",
                 str(r["id"]), origin="auto",
                 evidence="%s#%s" % (r["source_type"], r["id"]),
                 weight=r["confidence"])
        added += 1
    return {"added": added, "auto_edges": store.q1(
        "SELECT COUNT(*) AS n FROM knowledge_edge WHERE origin='auto'")["n"]}


def list_edges(src_type=None, src_id=None, relation=None, dst_type=None,
               dst_id=None, limit=500):
    _ensure()
    sql, args = "SELECT * FROM knowledge_edge WHERE status='active'", []
    for col, val, label in (("src_type", src_type, "src_type"),
                            ("src_id", src_id, "src_id"),
                            ("relation", relation, "relation"),
                            ("dst_type", dst_type, "dst_type"),
                            ("dst_id", dst_id, "dst_id")):
        if val is not None:
            sql += " AND %s=?" % col
            args.append(_s(val, label, 64))
    sql += " ORDER BY id LIMIT ?"; args.append(_limit(limit, 500, 2000))
    return store.q(sql, args)


def export_graph(limit=2000):
    """给前端/图分析用的节点+边。节点由边推导，避免多份节点状态。"""
    _ensure()
    edges = list_edges(limit=limit)
    nodes = {}
    for e in edges:
        for prefix in ("src", "dst"):
            key = (e[prefix + "_type"], str(e[prefix + "_id"]))
            nodes.setdefault(key, {"type": key[0], "id": key[1], "edges": 0})
            nodes[key]["edges"] += 1
    return {"nodes": list(nodes.values()), "edges": edges}


def stats():
    """建库进度总览：各类标注数量与覆盖率 + 缺口口径。

    ★ coverage 只统计 status='reviewed'：规则预标（draft）不算数，
      否则跑一遍预标就能把覆盖率刷到 100%，仪表就失去意义了。
    ★ gaps 是对外说真话的地方，四个数各有明确含义：
      · motifLevel2：真正落到**具体母题**的纹样数（只挂 L1 大类的不算）
      · branchPending：支系仍为「待定」的纹样数
      · craftUnknown：工艺字段本身是「未标注」的纹样数
      · structureMissing / semanticMissing：结构与语义还一条没有的纹样数
    """
    _ensure()

    def count(table, where=""):
        return store.q1("SELECT COUNT(*) AS n FROM %s %s" % (table, where))["n"]

    total = count("pattern")
    reviewed_patterns = store.q1(
        "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_taxonomy "
        "WHERE status='reviewed'")["n"]
    # 具体母题 = 词典里 parent_code 非空的那一层（L1 大类是所有纹样都会挂的）
    l2_patterns = store.q1(
        "SELECT COUNT(DISTINCT t.pattern_id) AS n FROM pattern_taxonomy t "
        "JOIN motif m ON m.code = t.motif_code WHERE m.parent_code <> ''")["n"]
    branch_pending = store.q1(
        "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_taxonomy "
        "WHERE branch_code = ?", (BRANCH_UNKNOWN,))["n"]
    craft_unknown = store.q1(
        "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_taxonomy "
        "WHERE craft = ?", (CRAFT_UNKNOWN,))["n"]
    structured = store.q1(
        "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_structure")["n"]
    documented = store.q1(
        "SELECT COUNT(DISTINCT pattern_id) AS n FROM semantic_annotation")["n"]

    # ---- 缺口成因的「依据数字」 ----
    # 这些数字原先写死在前端面板的说明文字里，一旦库变了就开始说谎，
    # 所以统一由后端算、前端只渲染（同首页 stats 的教训：硬编码 458/47/34% 至今对不上）。
    region_values = store.q1(
        "SELECT COUNT(DISTINCT region) AS n FROM pattern "
        "WHERE region IS NOT NULL AND TRIM(region) <> ''")["n"]
    region_top = store.q1(
        "SELECT COUNT(*) AS n FROM pattern WHERE region = ("
        "  SELECT region FROM pattern WHERE region IS NOT NULL AND TRIM(region) <> '' "
        "  GROUP BY region ORDER BY COUNT(*) DESC LIMIT 1)")["n"]
    # region 里含「/」的是「分布地」而非「归属地」（一串并列多省），
    # 这类记录谈不上支系归属——先说清楚它到底有多少条，别拿省级字段硬推。
    region_multi = store.q1(
        "SELECT COUNT(*) AS n FROM pattern WHERE region LIKE '%/%'")["n"]
    village_filled = store.q1(
        "SELECT COUNT(*) AS n FROM pattern "
        "WHERE village IS NOT NULL AND TRIM(village) <> ''")["n"]
    village_ph = store.q1(
        "SELECT COUNT(*) AS n FROM pattern WHERE village LIKE '%待补%'")["n"]
    village_distinct = store.q1(
        "SELECT COUNT(DISTINCT village) AS n FROM pattern "
        "WHERE village IS NOT NULL AND TRIM(village) <> '' AND village NOT LIKE '%待补%'")["n"]
    # 工艺还能从文本救回多少：只扫「未标注」那些条，关键词表见 CRAFT_KEYWORDS
    craft_recoverable = 0
    rows = store.q(
        "SELECT name, features, color, category FROM pattern "
        "WHERE craft IS NULL OR TRIM(craft) = '' OR craft = ?", (CRAFT_UNKNOWN,))
    for r in rows:
        blob = " ".join(str(r.get(k) or "") for k in ("name", "features", "color", "category"))
        if any(k in blob for k in CRAFT_KEYWORDS):
            craft_recoverable += 1

    return {
        "patterns": total,
        "motifs": count("motif"),
        "branches": count("branch"),
        "structureUnits": count("structure_unit"),
        "taxonomyRows": count("pattern_taxonomy"),
        "structureRows": count("pattern_structure"),
        "semanticRows": count("semantic_annotation"),
        "edges": count("knowledge_edge", "WHERE status='active'"),
        "reviewedPatterns": reviewed_patterns,
        # coverage = 已审核纹样的**条数**占比，不是标注行数占比。
        # 一条纹样有多个母题时，用行数算会把覆盖率放大 N 倍。
        "coverage": round(reviewed_patterns / total, 4) if total else 0.0,
        # ---- 以下为「已落草稿」与「仍缺依据」的分开口径 ----
        "draftPatterns": store.q1(
            "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_taxonomy "
            "WHERE status='draft'")["n"],
        "motifLevel2": l2_patterns,
        "gaps": {
            "patterns": total,
            "motifLevel1": store.q1(
                "SELECT COUNT(DISTINCT pattern_id) AS n FROM pattern_taxonomy")["n"],
            "motifLevel2": l2_patterns,
            "branchPending": branch_pending,
            "craftUnknown": craft_unknown,
            "structureMissing": total - structured,
            "semanticMissing": total - documented,
        },
        # 缺口成因的「依据数字」：前端面板直接引用，不在 HTML 里写死。
        "basis": {
            "regionValues": region_values,
            "regionTopDup": region_top,
            "regionMulti": region_multi,
            "villageFilled": village_filled,
            "villagePlaceholder": village_ph,
            "villageReal": village_filled - village_ph,
            "villageDistinct": village_distinct,
            "craftRecoverable": craft_recoverable,
        },
    }
