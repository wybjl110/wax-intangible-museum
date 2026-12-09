# -*- coding: utf-8 -*-
"""
素染新章 · 纹样检索数据访问层
============================================================
职责边界（只做数据，不管检索算法）：
    · 建库 / 迁移（schema_meta 记版本，幂等）
    · 纹样 CRUD + 过滤 + LIKE 兜底检索
    · 向量的读写（BLOB ↔ numpy），**向量真源在本库**
    · 检索日志

★ 关键设计：数据库是唯一真源，FAISS 是派生缓存
------------------------------------------------------------
    传统的「FAISS 存向量 + 单独 json 存 emb_id↔pattern_id 映射」是
    **三份状态**（FAISS 内部顺序 / json 映射 / 库记录），任何一次增删
    都可能三者不一致，且没有真源可校验。

    这里改成：
        pattern_embedding 表存 vector BLOB（float32 × dim）
        emb_index 由 ORDER BY id 派生，随时可从本表重建
        → 不需要 faiss_map.json
        → 启动时校验 count + model + dim + 内容哈希，不一致就重建

为什么不用 SQLAlchemy：
    服务器上是纯 Flask + 原生前端栈，requirements.txt 里没有 ORM，
    也不该为一个检索模块引入几百 KB 依赖和一层抽象。
    这里用标准库 sqlite3 / 直接走 PyMySQL（可选依赖），两条路径共用
    同一套 SQL，只在占位符与 DDL 上分叉。

两条运行路径：
    SQLite（默认，本地 / 单机小流量）
        DB_FILE=db/srxz_search.db
    MySQL（可选，多实例 / 并发写）
        DB_URL=mysql://user:pass@127.0.0.1:3306/srxz_search
        需要 pip install pymysql（没装则自动降级回 SQLite 并在日志里说明）
"""
import os
import re
import json
import time
import sqlite3
import hashlib
import threading
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_DIR = os.path.join(BASE_DIR, "db")
SCHEMA_SQLITE = os.path.join(DB_DIR, "schema_sqlite.sql")
SCHEMA_MYSQL = os.path.join(DB_DIR, "schema_mysql.sql")
DEFAULT_DB_FILE = os.path.join(DB_DIR, "srxz_search.db")

SCHEMA_VERSION = "1"


# ============================================================
# 配置
# ============================================================
def _env(name, default=""):
    """读环境变量；.env 由 server.py 的 dotenv 提前加载过，这里不重复加载。"""
    return (os.getenv(name) or "").strip()


DB_URL = _env("DB_URL")            # 非空 → 走 MySQL
DB_FILE = _env("DB_FILE") or DEFAULT_DB_FILE


def is_mysql():
    return DB_URL.lower().startswith(("mysql://", "mysql+pymysql://"))


# ============================================================
# 连接管理
# ============================================================
# SQLite：连接对象不能跨线程共享。Flask 多线程 + waitress 8 线程下，
# 每次请求新建连接开销大且易触发 "database is locked"。
# 这里用「线程局部连接 + WAL」：同线程复用，跨线程隔离。
_local = threading.local()
_write_lock = threading.RLock()


def _connect_sqlite():
    os.makedirs(os.path.dirname(DB_FILE) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL：读写并发不互斥，这是 SQLite 能扛住多线程读的关键
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _connect_mysql():
    try:
        import pymysql
        from urllib.parse import urlparse, unquote
    except ImportError:
        raise RuntimeError(
            "DB_URL 指向 MySQL，但未安装驱动。请执行：pip install pymysql；"
            "或清空 DB_URL 改用 SQLite。"
        )
    u = urlparse(DB_URL.replace("mysql+pymysql://", "mysql://", 1))
    return pymysql.connect(
        host=u.hostname or "127.0.0.1",
        port=u.port or 3306,
        user=unquote(u.username or "root"),
        password=unquote(u.password or ""),
        database=(u.path or "/srxz_search").lstrip("/"),
        charset="utf8mb4",
        autocommit=False,
        connect_timeout=10,
        cursorclass=pymysql.cursors.DictCursor,
    )


def get_conn():
    """
    取当前线程的连接；不可用则自动降级 SQLite。

    ★ sqlite3 没有 ping() 方法 —— 早先这里无条件调 conn.ping()，
      每次都抛 AttributeError，被 except 吞掉后**重建连接**，
      表现为每次查询固定多花 ~7ms（建连接 + 重设 4 条 PRAGMA）。
      现按方言分别处理：
        · MySQL：ping() 真存在，用于探测服务端是否已断开
        · SQLite：连接不会「静默断开」，不需要 ping，直接复用
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        if _is_mysql_conn(conn):
            try:
                conn.ping(reconnect=True)
                return conn
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                _local.conn = None
        else:
            return conn
    if is_mysql():
        # ★ 开机竞态防线（2026-12-09）：开机自启时 mysqld 与本服务由不同
        #   启动项并行拉起，第一次连接常落在 mysqld 完成初始化（约 3~5s）
        #   之前 → 早先直接降级 SQLite，而降级路径下检索路由注册会崩，
        #   整个后端变成残废且不会自愈（守护看到端口活着就不重拉）。
        #   这里先有界重试（共 ~15s），等 MySQL 就绪；仍失败才降级兜底。
        last_err = None
        for attempt in range(5):
            try:
                conn = _connect_mysql()
                if attempt:
                    print("[db] MySQL 第 %d 次重试后连上" % (attempt + 1))
                break
            except Exception as e:
                last_err = e
                if attempt < 4:
                    print("[db] MySQL 暂不可用（%d/5），3s 后重试…" % (attempt + 1))
                    time.sleep(3.0)
        else:
            # 驱动缺失或重试后仍连不上 → 降级，绝不让检索功能整体挂掉
            print("[db] MySQL 持续不可用（%s），降级到 SQLite：%s" % (last_err, DB_FILE))
            conn = _connect_sqlite()
    else:
        conn = _connect_sqlite()
    _local.conn = conn
    return conn


def _is_mysql_conn(conn):
    """判断连接对象是不是 PyMySQL 连接（SQLite 连接没有 ping）。"""
    return hasattr(conn, "ping")


def close_conn():
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _local.conn = None


# ============================================================
# SQL 方言适配
# ============================================================
# SQLite 占位符 ?, MySQL 占位符 %s。全部 SQL 一律用 ? 书写，
# 执行前统一替换 —— 这样两套 DDL 之外只剩这一处分叉。
_PYSQL_ONLY = re.compile(r"\?")


def _to_mysql_sql(sql):
    return _PYSQL_ONLY.sub("%s", sql)


def q(sql, params=None):
    """执行查询，返回 list[dict]。"""
    conn = get_conn()
    if is_mysql():
        sql = _to_mysql_sql(sql)
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            return list(cur.fetchall())
    cur = conn.execute(sql, params or ())
    rows = [dict(r) for r in cur.fetchall()]
    cur.close()
    return rows


def q1(sql, params=None):
    """执行查询，返回首行 dict 或 None。"""
    rows = q(sql, params)
    return rows[0] if rows else None


def execute(sql, params=None):
    """执行写操作，返回 lastrowid。线程安全：写操作串行化。"""
    with _write_lock:
        conn = get_conn()
        if is_mysql():
            sql = _to_mysql_sql(sql)
            with conn.cursor() as cur:
                cur.execute(sql, params or ())
                conn.commit()
                return cur.lastrowid
        cur = conn.execute(sql, params or ())
        conn.commit()
        rid = cur.lastrowid
        cur.close()
        return rid


def executemany(sql, seq):
    """批量写。参数为 dict 列表。"""
    if not seq:
        return 0
    with _write_lock:
        conn = get_conn()
        if is_mysql():
            sql = _to_mysql_sql(sql)
            with conn.cursor() as cur:
                cur.executemany(sql, seq)
                conn.commit()
                return cur.rowcount
        cur = conn.executemany(sql, seq)
        conn.commit()
        n = cur.rowcount
        cur.close()
        return n


# ============================================================
# 建库 / 迁移
# ============================================================
def init_db():
    """建表（幂等）。SQLite 与 MySQL 各用各的 DDL 文件。"""
    path = SCHEMA_MYSQL if is_mysql() else SCHEMA_SQLITE
    if not os.path.exists(path):
        raise RuntimeError("缺少 DDL 文件：%s" % path)
    with open(path, "r", encoding="utf-8") as fp:
        ddl = fp.read()
    conn = get_conn()
    # ★ 必须先补列再跑 DDL：DDL 里 `CREATE INDEX ... (batch_no)` 会在
    #   老库上失败（CREATE TABLE IF NOT EXISTS 不会给已存在的表加列），
    #   整个 init_db() 抛错，服务起不来。补列对新建库是空操作。
    _ensure_columns()
    if is_mysql():
        with conn.cursor() as cur:
            for stmt in _split_sql(ddl):
                cur.execute(stmt)
            conn.commit()
    else:
        conn.executescript(ddl)
        conn.commit()
    _ensure_columns()
    # 拼音列补齐：老库刚补列时 name_pinyin 全空，拼音检索会静默失效。
    # 日常启动这里只是一次 COUNT（已有值就跳过），不会反复全表重算。
    try:
        missing = q1("SELECT COUNT(*) AS n FROM pattern "
                     "WHERE COALESCE(name_pinyin,'')='' AND COALESCE(name,'') != ''")
        if int((missing or {}).get("n") or 0):
            done, left = backfill_phonetic()
            print("[db] 拼音索引回填 %d 条（剩余 %d）" % (done, left))
    except Exception as exc:  # noqa: BLE001
        print("[db] 拼音回填跳过：%s" % exc)
    set_meta("schema_version", SCHEMA_VERSION)
    set_meta("initialized_at", datetime.now().isoformat(timespec="seconds"))
    return SCHEMA_VERSION


def _ensure_columns():
    """幂等补列：CREATE TABLE IF NOT EXISTS 不会给**已存在**的表加新列。

    ★ 扩库时会不断给溯源表加字段（批次号等），线上库不可能删了重建，
      所以必须在这里做一次轻量迁移。每次启动跑一遍，只有缺列时才 ALTER。
    """
    wanted = {
        "pattern_source": {
            "batch_no": ("TEXT NOT NULL DEFAULT ''",
                         "VARCHAR(40) NOT NULL DEFAULT ''"),
        },
        "pattern": {
            # 拼音检索列：老库补列后由 backfill_phonetic() 回填。
            "name_pinyin": ("TEXT NOT NULL DEFAULT ''",
                            "VARCHAR(255) NOT NULL DEFAULT ''"),
            "name_initials": ("TEXT NOT NULL DEFAULT ''",
                              "VARCHAR(64) NOT NULL DEFAULT ''"),
        },
    }
    try:
        if is_mysql():
            for table, cols in wanted.items():
                try:
                    rows = q("SHOW COLUMNS FROM `%s`" % table)
                except Exception:
                    continue          # 表还没建：交给后续 DDL
                have = {r.get("Field") or r.get("field") for r in rows}
                for col, (_sqlite, mysql_type) in cols.items():
                    if col not in have:
                        try:
                            execute("ALTER TABLE `%s` ADD COLUMN `%s` %s"
                                    % (table, col, mysql_type))
                        except Exception as exc:  # noqa: BLE001
                            print("[db] 补列 %s.%s 失败：%s" % (table, col, exc))
        else:
            for table, cols in wanted.items():
                try:
                    rows = q("PRAGMA table_info(%s)" % table)
                except Exception:
                    continue
                if not rows:
                    continue          # 表不存在
                have = {r.get("name") for r in rows}
                for col, (sqlite_type, _mysql) in cols.items():
                    if col not in have:
                        try:
                            execute("ALTER TABLE %s ADD COLUMN %s %s"
                                    % (table, col, sqlite_type))
                        except Exception as exc:  # noqa: BLE001
                            print("[db] 补列 %s.%s 失败：%s" % (table, col, exc))
    except Exception as exc:  # noqa: BLE001
        # 迁移失败不能让整个服务起不来：记录告警，功能会降级为「不写批次」。
        print("[db] 补列迁移未完成（不影响检索）：%s" % exc)


def _split_sql(ddl):
    """按分号切分 DDL，跳过注释行与空语句。"""
    out = []
    for raw in ddl.split(";"):
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("--")]
        stmt = "\n".join(lines).strip()
        if stmt:
            out.append(stmt)
    return out


def get_meta(key, default=""):
    row = q1("SELECT value FROM schema_meta WHERE `key`=?", (key,))
    return row["value"] if row else default


def set_meta(key, value):
    """写 meta（upsert）。"""
    if is_mysql():
        execute("INSERT INTO schema_meta (`key`,`value`) VALUES (?,?) "
                "ON DUPLICATE KEY UPDATE value=VALUES(value)", (key, str(value)))
    else:
        execute("INSERT INTO schema_meta (`key`,`value`) VALUES (?,?) "
                "ON CONFLICT(`key`) DO UPDATE SET value=excluded.value", (key, str(value)))


# ============================================================
# 纹样字段映射
# ============================================================
# 前端 patternData 的 26 个 key → 库列名。
# ★ 必须逐字对齐前端源数据（frontend/public/pages/index.html），
#   否则前端补一条字段、后端不知道，两份数据必然漂移。
_COLS = [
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
]

PATTERN_COLS = [c for _, c in _COLS]
_SOURCE_KEYS = [k for k, _ in _COLS]


def _norm(rec):
    """把源记录规整成库行 dict（类型对齐 + 布尔转 0/1 + 补时间戳）。"""
    now = datetime.now().isoformat(timespec="seconds")
    row = {}
    for src, dst in _COLS:
        v = rec.get(src, "")
        if dst in ("endangered", "display"):
            row[dst] = 1 if v else 0
        elif dst in ("price", "completeness"):
            try:
                row[dst] = int(v or 0)
            except (TypeError, ValueError):
                row[dst] = 0
        elif dst == "id":
            row[dst] = int(v)
        else:
            row[dst] = "" if v is None else str(v)
    row["source_hash"] = hashlib.sha256(
        json.dumps({k: rec.get(k) for k in _SOURCE_KEYS},
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    row["created_at"] = now
    row["updated_at"] = now
    return row


def _phonetic_of(name):
    """拼音列的值；pypinyin 缺失时返回空串（检索退化为中文 LIKE）。"""
    try:
        import db.phonetic as phonetic
        return phonetic.pinyin_of(name), phonetic.initials_of(name)
    except Exception:  # noqa: BLE001
        return "", ""


def backfill_phonetic(force=False, limit=0):
    """回填/修补拼音列，返回 (已处理, 仍为空)。

    ★ 老库补列后 name_pinyin 全是空串，拼音检索会静默失效 —— 这正是
      「加列不加数据」的典型坑。init_db 之后调用一次即可；幂等。
    force=True 时按当前 name 全量重算（改名后需要）。
    """
    sql = "SELECT id, name FROM pattern"
    if not force:
        sql += " WHERE COALESCE(name_pinyin,'')='' OR COALESCE(name_initials,'')=''"
    sql += " ORDER BY id"
    if limit:
        sql += " LIMIT %d" % int(limit)
    rows = q(sql)
    done = 0
    for r in rows:
        pinyin, initials = _phonetic_of(r.get("name"))
        execute("UPDATE pattern SET name_pinyin=?, name_initials=? WHERE id=?",
                (pinyin, initials, int(r["id"])))
        done += 1
    left = q1("SELECT COUNT(*) AS n FROM pattern "
              "WHERE COALESCE(name_pinyin,'')='' AND COALESCE(name,'') != ''")
    return done, int((left or {}).get("n") or 0)


def upsert_pattern(rec):
    """写入/更新一条纹样。同一 id 覆盖（幂等，可反复导入）。"""
    row = _norm(rec)
    pid = row["id"]
    pinyin, initials = _phonetic_of(row.get("name"))
    exists = q1("SELECT id FROM pattern WHERE id=?", (pid,))
    if exists:
        sets = ", ".join("%s=?" % c for c in PATTERN_COLS if c != "id")
        vals = [row[c] for c in PATTERN_COLS if c != "id"]
        execute("UPDATE pattern SET %s, name_pinyin=?, name_initials=?, "
                "source_hash=?, updated_at=? WHERE id=?" % sets,
                vals + [pinyin, initials, row["source_hash"], row["updated_at"], pid])
    else:
        cols = ", ".join(PATTERN_COLS + ["name_pinyin", "name_initials",
                                         "source_hash", "created_at", "updated_at"])
        ph = ", ".join(["?"] * (len(PATTERN_COLS) + 5))
        vals = ([row[c] for c in PATTERN_COLS] +
                [pinyin, initials, row["source_hash"], row["created_at"], row["updated_at"]])
        execute("INSERT INTO pattern (%s) VALUES (%s)" % (cols, ph), vals)
    # 标签重建：源 features 是逗号串，拆成规整标签
    execute("DELETE FROM pattern_tag WHERE pattern_id=?", (pid,))
    tags = [t.strip() for t in str(rec.get("features") or "").split(",") if t.strip()]
    if tags:
        now = datetime.now().isoformat(timespec="seconds")
        executemany("INSERT INTO pattern_tag (pattern_id, tag, created_at) VALUES (?,?,?)",
                    [(pid, t, now) for t in sorted(set(tags))])
    return pid


def upsert_asset(pattern_id, kind, path, size=0, checksum=""):
    """登记一个可公开访问的纹样资源；同 kind+path 重复导入只更新元信息。"""
    now = datetime.now().isoformat(timespec="seconds")
    exists = q1("SELECT id FROM pattern_asset WHERE kind=? AND path=?", (kind, path))
    values = (int(pattern_id), int(size or 0), checksum or "", now, kind, path)
    if exists:
        execute("UPDATE pattern_asset SET pattern_id=?, bytes=?, checksum=?, created_at=? "
                "WHERE kind=? AND path=?", values)
    else:
        execute("INSERT INTO pattern_asset "
                "(pattern_id, kind, path, bytes, checksum, created_at) VALUES (?,?,?,?,?,?)",
                (int(pattern_id), kind, path, int(size or 0), checksum or "", now))
    return True


def upsert_source(pattern_id, source):
    """保存原始文件与网络来源，供授权核查；本地路径不会经公开详情接口返回。"""
    fields = ("original_name", "original_path", "original_bytes", "original_checksum",
              "source_url", "source_image_url", "source_keyword", "width", "height")
    values = [source.get(k, "") for k in fields]
    for i in (2, 7, 8):
        values[i] = int(values[i] or 0)
    now = datetime.now().isoformat(timespec="seconds")
    # ★ batch_no 只在显式传入时更新：重跑旧文件的 --verify / --fix-names
    #   不该把历史记录改挂到新批次上。
    batch_no = str(source.get("batch_no") or "").strip()
    exists = q1("SELECT pattern_id FROM pattern_source WHERE pattern_id=?", (int(pattern_id),))
    if exists:
        sql = ("UPDATE pattern_source SET original_name=?, original_path=?, original_bytes=?, "
               "original_checksum=?, source_url=?, source_image_url=?, source_keyword=?, "
               "width=?, height=?, imported_at=?")
        args = values + [now]
        if batch_no:
            sql += ", batch_no=?"
            args.append(batch_no)
        execute(sql + " WHERE pattern_id=?", args + [int(pattern_id)])
    else:
        cols = ("pattern_id, original_name, original_path, original_bytes, original_checksum, "
                "source_url, source_image_url, source_keyword, width, height, imported_at")
        vals = [int(pattern_id)] + values + [now]
        ph = ["?"] * len(vals)
        if batch_no:
            cols += ", batch_no"
            vals.append(batch_no)
            ph.append("?")
        execute("INSERT INTO pattern_source (%s) VALUES (%s)"
                % (cols, ",".join(ph)), vals)
    return True


# ============================================================
# 导入批次台账（扩库准备）
# ============================================================
def start_batch(batch_no, source_root="", note=""):
    """开一个导入批次；批次号重复时复用原记录。"""
    now = datetime.now().isoformat(timespec="seconds")
    if q1("SELECT id FROM import_batch WHERE batch_no=?", (batch_no,)):
        return batch_no
    execute("INSERT INTO import_batch (batch_no, source_root, note, created_at) "
            "VALUES (?,?,?,?)", (batch_no, str(source_root)[:1000], str(note)[:500], now))
    return batch_no


def finish_batch(batch_no, scanned=0, new_records=0, updated=0,
                 duplicates=0, failed=0, report_path=""):
    execute("UPDATE import_batch SET scanned=?, new_records=?, updated=?, duplicates=?, "
            "failed=?, report_path=?, finished_at=? WHERE batch_no=?",
            (int(scanned), int(new_records), int(updated), int(duplicates), int(failed),
             str(report_path)[:1000], datetime.now().isoformat(timespec="seconds"), batch_no))


def batch_list(limit=20):
    return q("SELECT * FROM import_batch ORDER BY id DESC LIMIT ?", (int(limit),))


def batch_patterns(batch_no, limit=200, offset=0):
    """列出某批次导入的档案（用于按批次核查 / 回滚）。"""
    return q("SELECT p.id, p.name, p.ethnicity, s.original_path, s.original_checksum "
             "FROM pattern_source s JOIN pattern p ON p.id=s.pattern_id "
             "WHERE s.batch_no=? ORDER BY p.id LIMIT ? OFFSET ?",
             (batch_no, int(limit), int(offset)))


def find_by_checksum(checksum):
    """按原始文件 SHA-256 找已导入记录（内容去重）。"""
    if not checksum:
        return []
    return q("SELECT pattern_id, original_path FROM pattern_source "
             "WHERE original_checksum=? LIMIT 20", (checksum,))


def count_patterns(display_only=False):
    """纹样总数。

    ★ display_only=True 时只数「深度录入」的可见纹样（display!=0），
      与前端 renderPatterns() 和 facets() 同口径。
      默认 False —— 全库 709 条是 AI 版样库的口径（ai_studio 用的是全量）。
    """
    if display_only:
        return q1("SELECT COUNT(*) AS n FROM pattern WHERE display != 0")["n"]
    return q1("SELECT COUNT(*) AS n FROM pattern")["n"]


def like_pattern(keyword):
    """把用户输入转成 LIKE 字面量：% _ \\ 需转义，配合 SQL 的 ESCAPE '\\'。

    不转义时用户搜 '%' 或 '_' 会命中全部记录（实测 2228/2228），
    等于把「搜索」变成「列出全部」，也可用来放大全表扫描。
    """
    return "%" + str(keyword).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


KEYWORD_FIELDS = ("name", "name_pinyin", "name_initials", "ethnicity", "category",
                  "craft", "features", "description", "meaning", "region",
                  "village", "data_collection_code")
# 词数上限：防止有人粘一段长文本拼出上百个 LIKE，把 2,889 行的库扫成百万次匹配。
KEYWORD_MAX_TOKENS = 6


def keyword_tokens(keyword):
    return [t for t in re.split(r"\s+", str(keyword or "").strip()) if t][:KEYWORD_MAX_TOKENS]


def keyword_condition(keyword, alias="p", with_tag=False):
    """关键词条件（列表 / 计数 / 兜底检索共用一份口径）。

    ★ 词间 AND、词内跨字段 OR：输入「白族 花」= 既是白族又命中花。
      旧实现把整串当一个子串 LIKE，这类组合直接 0 结果。
    ★ 拼音列参与 OR：敲 taiyangwen / tyw 也能命中「太阳纹」。
    返回 (sql_fragment, args)；无关键词时返回 ("", [])。
    """
    tokens = keyword_tokens(keyword)
    if not tokens:
        return "", []
    clauses, args = [], []
    for token in tokens:
        like = like_pattern(token)
        parts = ["%s.%s LIKE ? ESCAPE '\\'" % (alias, c) for c in KEYWORD_FIELDS]
        args.extend([like] * len(KEYWORD_FIELDS))
        if with_tag:
            parts.append("t.tag LIKE ? ESCAPE '\\'")
            args.append(like)
        clauses.append("(" + " OR ".join(parts) + ")")
    return " AND ".join(clauses), args


def _browse_filters(ethnicity=None, category=None, craft=None, keyword=None,
                    copyright=None, display_only=True):
    """网页纹样库的统一过滤口径；列表与计数共用，避免 total 和结果漂移。"""
    where, args = [], []
    if display_only:
        where.append("p.display != 0")
    for col, value in (("ethnicity", ethnicity), ("category", category),
                       ("craft", craft), ("copyright", copyright)):
        if value:
            where.append("p.%s=?" % col)
            args.append(value)
    cond, cond_args = keyword_condition(keyword)
    if cond:
        where.append(cond)
        args.extend(cond_args)
    return where, args


def count_patterns_filtered(ethnicity=None, category=None, craft=None,
                             display_only=True, keyword=None, copyright=None):
    """按结构化条件和关键词计数。"""
    where, args = _browse_filters(ethnicity, category, craft, keyword,
                                  copyright, display_only)
    sql = "SELECT COUNT(*) AS n FROM pattern p"
    if where:
        sql += " WHERE " + " AND ".join(where)
    return q(sql, args)[0]["n"]


# ============================================================
# 查询
# ============================================================
def list_patterns(ethnicity=None, category=None, craft=None, limit=50, offset=0,
                  display_only=True, keyword=None, sort="default", copyright=None):
    """纹样库组合查询：关键词、民族、分类、工艺、授权状态、排序与分页。"""
    where, args = _browse_filters(ethnicity, category, craft, keyword,
                                  copyright, display_only)
    order = {
        "default": "p.id ASC",
        "newest": "p.id DESC",
        "oldest": "p.id ASC",
        "name": "p.name ASC, p.id ASC",
    }.get(sort, "p.id ASC")
    sql = "SELECT p.* FROM pattern p"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY %s LIMIT ? OFFSET ?" % order
    args.extend([int(limit), int(offset)])
    return q(sql, args)


def get_pattern(pid):
    return q1("SELECT * FROM pattern WHERE id=?", (pid,))


def get_patterns_by_ids(ids):
    """按 id 批量取（保持传入顺序）。"""
    if not ids:
        return []
    ph = ", ".join(["?"] * len(ids))
    rows = q("SELECT * FROM pattern WHERE id IN (%s)" % ph, list(ids))
    order = {v: i for i, v in enumerate(ids)}
    rows.sort(key=lambda r: order.get(r["id"], 999999))
    return rows


def search_like(keyword, limit=50, display_only=True, filters=None):
    """
    ★ 兜底路径：纯 SQL LIKE 模糊检索，不走任何 AI 向量。

    为什么必须有这条：向量模型加载失败 / 编码服务超时 / 低配服务器
    内存吃紧时，检索功能不能整个挂掉 —— 降级到关键词匹配，
    返回结构与向量检索完全一致，前端无需分支。

    ★ display_only 默认 True：与 list_patterns / 前端 renderPatterns 同口径。
    ★ filters 必须下推到 SQL：早期版本先 LIMIT 再在 Python 里按民族过滤，
      「花 + 白族」会因为前 N 条 LIKE 命中里没有白族而静默返回 0 条
      （实测库里有 840 条白族却返回 0）。过滤条件一定要在 LIMIT 之前。
    """
    kw = (keyword or "").strip()
    if not kw:
        return []
    tokens = keyword_tokens(kw)
    first = like_pattern(tokens[0]) if tokens else like_pattern(kw)
    # 排序权重按**首个词**算：名称命中 > 特征命中 > 描述命中 > 其他，
    # 这样「白族 花」里真正叫「花」的排前面，而不是纯按 id。
    sql = """
        SELECT DISTINCT p.*,
            (CASE WHEN p.name LIKE ? ESCAPE '\\' THEN 0
                  WHEN p.name_pinyin LIKE ? ESCAPE '\\' THEN 1
                  WHEN p.features LIKE ? ESCAPE '\\' THEN 2
                  WHEN p.description LIKE ? ESCAPE '\\' THEN 3
                  ELSE 4 END) AS _rank
        FROM pattern p
        LEFT JOIN pattern_tag t ON t.pattern_id = p.id
        WHERE 1=1
    """
    select_args = [first] * 4
    where_args = []
    if display_only:
        sql += " AND p.display != 0"
    cond, cond_args = keyword_condition(kw, with_tag=True)
    # keyword_condition 自带括号分组（词间 AND），这里必须整体包一层，
    # 否则后面的结构化过滤会只作用到最后一个 OR 分组上。
    sql += " AND (" + cond + ")"
    where_args.extend(cond_args)
    for col in ("ethnicity", "category", "craft", "copyright"):
        value = (filters or {}).get(col)
        if value:
            sql += " AND p.%s = ?" % col
            where_args.append(value)
    sql += " ORDER BY _rank ASC, p.id ASC LIMIT ?"
    return q(sql, select_args + where_args + [int(limit)])


def all_tags():
    """全部标签 + 计数（标签云 / 过滤面板）。"""
    return q("SELECT tag, COUNT(*) AS n FROM pattern_tag "
             "GROUP BY tag ORDER BY n DESC, tag ASC")


# ============================================================
# 向量存取（★ 唯一真源在这一层）
# ============================================================
def save_embedding(pattern_id, model, vector, emb_index=None):
    """
    存一条向量。vector 必须是 numpy float32 一维数组。
    emb_index 缺省时按 pattern_embedding 现有最大 id +1 派生。
    """
    import numpy as np
    v = np.asarray(vector, dtype=np.float32).ravel()
    dim = int(v.size)
    blob = v.tobytes()                       # float32 小端
    norm = float(np.linalg.norm(v))
    if emb_index is None:
        # emb_index 在**同一模型内**递增 —— 不同模型各有一套行号空间，
        # 不能共用全局最大值，否则文本与图像的行号会互相错位。
        row = q1("SELECT COALESCE(MAX(emb_index), -1) AS m FROM pattern_embedding "
                 "WHERE model=?", (model,))
        emb_index = int(row["m"]) + 1
    now = datetime.now().isoformat(timespec="seconds")
    # ★ 唯一键是 (pattern_id, model)，不是单独的 pattern_id。
    #   实测踩过：早先只按 pattern_id 匹配已有行 → 存图像向量时把
    #   同一条纹样的**文本向量覆盖掉了**（文本 709 条掉到 644 条，
    #   正好少了那 65 条有图的纹样）。两种语义空间必须并存。
    exists = q1("SELECT id FROM pattern_embedding "
                "WHERE pattern_id=? AND model=?", (pattern_id, model))
    if exists:
        execute("UPDATE pattern_embedding SET dim=?, emb_index=?, "
                "embedding=?, norm=?, created_at=? WHERE pattern_id=? AND model=?",
                (dim, emb_index, blob, norm, now, pattern_id, model))
    else:
        execute("INSERT INTO pattern_embedding "
                "(pattern_id, model, dim, emb_index, embedding, norm, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (pattern_id, model, dim, emb_index, blob, norm, now))
    return emb_index


def load_all_embeddings(model=None):
    """
    读全部向量，返回 (ids, emb_index_list, matrix)。
    matrix 形状 (N, dim) float32，已 L2 归一化。
    ★ FAISS 索引就是从这里的 matrix 构建的 —— 索引坏了就重建，
      不需要任何外部映射文件。
    """
    import numpy as np
    sql = "SELECT pattern_id, emb_index, dim, embedding, norm FROM pattern_embedding"
    args = []
    if model:
        sql += " WHERE model=?"
        args.append(model)
    sql += " ORDER BY emb_index ASC"
    rows = q(sql, args)
    if not rows:
        return [], [], np.zeros((0, 0), dtype=np.float32)
    dim = int(rows[0]["dim"])
    ids, idxs = [], []
    mat = np.zeros((len(rows), dim), dtype=np.float32)
    for i, r in enumerate(rows):
        v = np.frombuffer(r["embedding"], dtype=np.float32)
        if v.size != dim:                   # 维度不一致的脏数据直接跳过，不猜
            continue
        n = float(r["norm"] or 0.0)
        if n > 0:
            v = v / n
        ids.append(int(r["pattern_id"]))
        idxs.append(int(r["emb_index"]))
        mat[len(ids) - 1] = v
    mat = mat[:len(ids)]
    return ids, idxs, mat


def embedding_count(model=None):
    if model:
        return q1("SELECT COUNT(*) AS n FROM pattern_embedding WHERE model=?", (model,))["n"]
    return q1("SELECT COUNT(*) AS n FROM pattern_embedding")["n"]


def delete_embeddings(model=None):
    if model:
        return execute("DELETE FROM pattern_embedding WHERE model=?", (model,))
    return execute("DELETE FROM pattern_embedding")


def embedding_meta(model):
    """该模型下向量集合的指纹：条数 + 维度 + 内容哈希。
    启动时用它校验 FAISS 缓存是否与库一致。"""
    rows = q("SELECT emb_index, dim, embedding FROM pattern_embedding "
             "WHERE model=? ORDER BY emb_index ASC", (model,))
    if not rows:
        return {"count": 0, "dim": 0, "hash": ""}
    h = hashlib.sha256()
    for r in rows:
        h.update(str(r["emb_index"]).encode())
        h.update(r["embedding"] if isinstance(r["embedding"], (bytes, bytearray))
                 else bytes(r["embedding"]))
    return {"count": len(rows), "dim": int(rows[0]["dim"]), "hash": h.hexdigest()}


# ============================================================
# 检索日志
# ============================================================
def log_search(mode, query, engine, filters=None, top_k=0, latency_ms=0, hit_count=0):
    execute("INSERT INTO search_log "
            "(mode, query, engine, filters, top_k, latency_ms, hit_count, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (mode, (query or "")[:500], engine,
             json.dumps(filters or {}, ensure_ascii=False),
             int(top_k), int(latency_ms), int(hit_count),
             datetime.now().isoformat(timespec="seconds")))


def search_stats(days=7):
    since = (datetime.now().timestamp() - days * 86400)
    rows = q("SELECT engine, COUNT(*) AS n, AVG(latency_ms) AS avg_ms "
             "FROM search_log WHERE created_at >= ? GROUP BY engine",
             (datetime.fromtimestamp(since).isoformat(timespec="seconds"),))
    return rows


# ============================================================
# 自检
# ============================================================
def selftest():
    """建库 + 读写 + 兜底检索的自检。返回 (通过数, 失败数)。"""
    ok, fail = 0, 0

    def ck(label, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s" % label)

    init_db()
    ck("建表后 pattern 存在", q1("SELECT name FROM sqlite_master WHERE type='table' AND name='pattern'")
       or (is_mysql() and q1("SHOW TABLES LIKE 'pattern'")))

    rec = {
        "id": 999901, "name": "自检纹样", "category": "几何纹", "ethnicity": "苗族",
        "craft": "蜡染", "price": 100, "features": "自检标签A,自检标签B",
        "description": "自检描述文本", "meaning": "自检寓意", "endangered": False,
        "display": True, "completeness": 10, "collectDate": "2026-01-01",
    }
    upsert_pattern(rec)
    got = get_pattern(999901)
    ck("写入后可读回", got is not None and got["name"] == "自检纹样")
    ck("布尔转 0/1", got["display"] == 1 and got["endangered"] == 0)
    ck("标签拆分入库", len(q("SELECT * FROM pattern_tag WHERE pattern_id=?", (999901,))) == 2)
    ck("upsert 幂等（重复写不报错）", upsert_pattern(rec) == 999901 and count_patterns() >= 1)

    hits = search_like("自检纹样", limit=10)
    ck("LIKE 兜底命中", any(h["id"] == 999901 for h in hits))
    hits2 = search_like("自检标签A", limit=10)
    ck("LIKE 兜底命中标签", any(h["id"] == 999901 for h in hits2))

    # display 口径：可见集 / 全量必须分开
    n_all = count_patterns()
    n_vis = count_patterns(display_only=True)
    ck("全库计数 >= 可见计数", n_all >= n_vis)
    ck("可见计数过滤了 display=0", n_vis == count_patterns_filtered(display_only=True))
    ck("带条件计数可用", count_patterns_filtered(ethnicity="苗族") <= n_vis)
    # 列表接口默认只返回可见纹样
    # 扩容后可见纹样可能超过 1000 条；limit 必须跟着实际可见数走，
    # 否则断言测的是分页上限，不是 display 口径。
    lst = list_patterns(limit=max(1000, n_vis))
    ck("列表默认不含 display=0", all(r["display"] != 0 for r in lst))
    ck("列表长度等于可见数", len(lst) == n_vis)

    import numpy as np
    v = np.random.rand(512).astype(np.float32)
    save_embedding(999901, "selftest-model", v)
    ids, idxs, mat = load_all_embeddings("selftest-model")
    ck("向量读回条数正确", len(ids) >= 1)
    ck("向量维度 512", mat.shape[1] == 512)
    ck("向量已归一化", abs(float(np.linalg.norm(mat[0])) - 1.0) < 1e-3)
    meta = embedding_meta("selftest-model")
    ck("向量指纹可生成", meta["count"] >= 1 and len(meta["hash"]) == 64)
    ck("向量指纹稳定（两次一致）", meta["hash"] == embedding_meta("selftest-model")["hash"])

    # ★ 两个语义空间必须并存：同一纹样可以同时有文本向量与图像向量
    save_embedding(999901, "selftest-model-image", v)
    n_text = embedding_count("selftest-model")
    n_img = embedding_count("selftest-model-image")
    ck("文本与图像向量互不覆盖", n_text >= 1 and n_img >= 1)
    if not (n_text >= 1 and n_img >= 1):
        print("  text=%d image=%d（存一套覆盖了另一套？）" % (n_text, n_img))
    ck("同纹样两套向量并存",
       q1("SELECT COUNT(*) AS n FROM pattern_embedding "
          "WHERE pattern_id=? AND model IN ('selftest-model','selftest-model-image')",
          (999901,))["n"] == 2)
    ids_t, _, _ = load_all_embeddings("selftest-model")
    ids_i, _, _ = load_all_embeddings("selftest-model-image")
    ck("按模型分别加载互不干扰",
       999901 in ids_t and 999901 in ids_i)
    # 清掉其中一套，另一套必须还在
    delete_embeddings("selftest-model-image")
    ck("删一套不影响另一套",
       embedding_count("selftest-model") >= 1
       and embedding_count("selftest-model-image") == 0)

    log_search("text", "自检纹样", "like", {"a": 1}, 10, 3, 1)
    ck("检索日志写入", len(search_stats(0)) >= 1)

    # 清理自检数据
    execute("DELETE FROM pattern_embedding WHERE pattern_id=?", (999901,))
    execute("DELETE FROM pattern_tag WHERE pattern_id=?", (999901,))
    execute("DELETE FROM pattern WHERE id=?", (999901,))

    print("db 自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
