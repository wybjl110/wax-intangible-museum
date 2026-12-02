# -*- coding: utf-8 -*-
"""
治理流水线仓储层
============================================================
只做数据访问，不含业务逻辑。全部复用 db/store.py 的双后端访问层：
SQLite（默认）/ MySQL（DB_URL 驱动），占位符与 DDL 方言由本层适配。
多步写入（归档）用 transaction() 保证原子性。
"""
import json
import os
import re
from datetime import datetime

import db.store as store

_HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_SQLITE = os.path.join(_HERE, "schema.sqlite.sql")
SCHEMA_MYSQL = os.path.join(_HERE, "schema.mysql.sql")
_QMARK = re.compile(r"\?")


def _ph(sql):
    """SQLite 用 ?，MySQL 用 %s。"""
    return _QMARK.sub("%s", sql) if store.is_mysql() else sql


def _split_sql(ddl):
    """去掉注释行后按分号切分（本项目 DDL 无存储过程/触发器，安全）。"""
    kept = []
    for line in ddl.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        kept.append(line)
    return [x.strip() for x in "\n".join(kept).split(";") if x.strip()]


def init_schema():
    """幂等建治理三区表。缺 DDL 直接快速失败。"""
    path = SCHEMA_MYSQL if store.is_mysql() else SCHEMA_SQLITE
    if not os.path.exists(path):
        raise RuntimeError("治理 DDL 缺失：%s" % path)
    with open(path, "r", encoding="utf-8") as fp:
        ddl = fp.read()
    conn = store.get_conn()
    if store.is_mysql():
        with conn.cursor() as cur:
            for stmt in _split_sql(ddl):
                cur.execute(stmt)
        conn.commit()
    else:
        conn.executescript(ddl)
        conn.commit()
    _ensure_columns()
    _ensure_indexes()
    seed_builtin_sources()
    return True


def _ensure_indexes():
    """补列之后再建依赖新列的索引（老库 CREATE TABLE 被跳过，直接建索引会失败）。"""
    stmts = []
    if store.is_mysql():
        stmts.append("ALTER TABLE crawl_task ADD KEY ix_task_group (batch_group, status)")
    else:
        stmts.append("CREATE INDEX IF NOT EXISTS ix_task_group "
                     "ON crawl_task (batch_group, status)")
    for sql in stmts:
        try:
            store.execute(sql)
        except Exception:      # noqa: BLE001
            # 索引已存在（重复执行）等情况静默跳过，不影响主流程
            pass


def seed_builtin_sources():
    """自举示例源站（幂等）。

    ★ 只插入缺失项，不覆盖运维已改过的配置。
    ★ 示例源站仅用于本地样本；sample 模式不联网，不会触发真实抓取。
    """
    if q1("SELECT source_id FROM crawl_source WHERE code='demo_src'"):
        return False
    field_map = {
        "profile": "demo",
        "fields": {
            "name": {"selector": "h1"},
            "description": {"selector": "meta[name=\"description\"]", "attr": "content"},
            "image": {"selector": "meta[property=\"og:image\"]", "attr": "content"},
        },
    }
    now = datetime.now().isoformat(timespec="seconds")
    store.execute(
        "INSERT INTO crawl_source "
        "(code,name,base_url,level,license_type,license_note,robots_url,"
        " interval_min,interval_max,daily_quota,field_map_json,enabled,"
        " created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
        ("demo_src", "演示源站（仅本地样本，不联网）",
         "https://example.org/ich-patterns/", "L3", "limited",
         "演示源站不联网，仅用于内置样本；授权以每条记录自身声明为准（sample only）",
         "https://example.org/robots.txt", 1.5, 3.0, 50,
         json.dumps(field_map, ensure_ascii=False), now, now))
    return True


def _ensure_columns():
    """幂等补列：CREATE TABLE IF NOT EXISTS 不给已存在的表加新列。
    与 db/store.py 的 _ensure_columns 同理，保证老表平滑升级。"""
    wanted = {
        "crawl_source": {
            "field_map_json": "TEXT NOT NULL DEFAULT '{}'",
            "list_urls_json": "TEXT NOT NULL DEFAULT '[]'",
            "list_json": "TEXT NOT NULL DEFAULT '{}'",
            "paging_json": "TEXT NOT NULL DEFAULT '{}'",
            "incremental_json": "TEXT NOT NULL DEFAULT '{}'",
            "cursor_json": "TEXT NOT NULL DEFAULT '{}'",
            "robots_status": "INTEGER NOT NULL DEFAULT 0",
        },
        "crawl_snapshot": {"desensitized": "INTEGER NOT NULL DEFAULT 0"},
        "crawl_task": {
            "mode": "TEXT NOT NULL DEFAULT ''",
            "batch_group": "TEXT NOT NULL DEFAULT ''",
            "pages": "INTEGER NOT NULL DEFAULT 0",
            "cursor_json": "TEXT NOT NULL DEFAULT ''",
            "resume_of": "INTEGER NOT NULL DEFAULT 0",
        },
        "review_queue": {
            "uncertainty": "REAL NOT NULL DEFAULT 0.5",
            "model_mode": "TEXT NOT NULL DEFAULT ''",
            "model_pass": "REAL NOT NULL DEFAULT 0.5",
        },
    }
    try:
        if store.is_mysql():
            for table, cols in wanted.items():
                try:
                    have = {r.get("Field") or r.get("field")
                            for r in q("SHOW COLUMNS FROM `%s`" % table)}
                except Exception:
                    continue
                for col, ctype in cols.items():
                    if col not in have:
                        # MySQL 的 TEXT/BLOB 不允许 DEFAULT，统一退化为可达 NULL 的 MEDIUMTEXT
                        mt = "MEDIUMTEXT NULL" if "TEXT" in ctype.upper() else ctype
                        try:
                            store.execute("ALTER TABLE `%s` ADD COLUMN `%s` %s"
                                          % (table, col, mt))
                        except Exception as exc:  # noqa: BLE001
                            print("[gov] 补列 %s.%s 失败：%s" % (table, col, exc))
        else:
            for table, cols in wanted.items():
                have = {r["name"] for r in q("PRAGMA table_info(%s)" % table)}
                for col, ctype in cols.items():
                    if col not in have:
                        store.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, ctype))
    except Exception as exc:  # noqa: BLE001
        print("[gov] 补列检查跳过：%s" % exc)


class transaction:
    """多步写入原子上下文；跨 store 公开写操作串行化，避免并发穿插。"""

    def __enter__(self):
        self._lock = store._write_lock
        self._lock.acquire()
        self.conn = store.get_conn()
        return self

    def execute(self, sql, params=None):
        cur = self.conn.cursor() if store.is_mysql() else self.conn.execute(
            _ph(sql), params or ())
        if store.is_mysql():
            cur.execute(_ph(sql), params or ())
            rid = cur.lastrowid
            cur.close()
            return rid
        rid = cur.lastrowid
        cur.close()
        return rid

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self._lock.release()
        return False


# ---------------- 通用查询（透传 store）----------------
q = store.q
q1 = store.q1


def _insert(table, data):
    """普通单行写入（非事务），返回 lastrowid。"""
    keys = list(data.keys())
    sql = "INSERT INTO %s (%s) VALUES (%s)" % (
        table, ",".join(keys), ",".join("?" for _ in keys))
    return store.execute(sql, [data[k] for k in keys])


def _update(table, data, where, params):
    sets = ",".join("%s=?" % k for k in data)
    sql = "UPDATE %s SET %s WHERE %s" % (table, sets, where)
    return store.execute(sql, list(data.values()) + list(params))


# ==================== 采集区 ====================

def upsert_source(data):
    row = q1("SELECT source_id FROM crawl_source WHERE code=?", (data["code"],))
    if row:
        _update("crawl_source", data, "source_id=?", (row["source_id"],))
        return int(row["source_id"])
    return int(_insert("crawl_source", data))


def get_source(code=None, source_id=None):
    if source_id is not None:
        return q1("SELECT * FROM crawl_source WHERE source_id=?", (source_id,))
    return q1("SELECT * FROM crawl_source WHERE code=?", (code,))


def list_sources(only_enabled=False):
    sql = "SELECT * FROM crawl_source"
    if only_enabled:
        sql += " WHERE enabled=1"
    return q(sql + " ORDER BY source_id")


def set_source_state(source_id, **fields):
    return _update("crawl_source", fields, "source_id=?", (source_id,))


def create_task(data):
    return int(_insert("crawl_task", data))


def update_task(task_id, data):
    return _update("crawl_task", data, "task_id=?", (task_id,))


def get_task(task_id):
    return q1("SELECT * FROM crawl_task WHERE task_id=?", (task_id,))


def list_tasks(limit=20, batch_group=None):
    sql, params = "SELECT * FROM crawl_task WHERE 1=1", []
    if batch_group:
        sql += " AND batch_group=?"
        params.append(batch_group)
    sql += " ORDER BY task_id DESC LIMIT ?"
    params.append(limit)
    return q(sql, params)


def count_items_since(source_id=None, since=""):
    """当日/某时刻以来的抓取条数（配额统计口径）。"""
    sql, params = "SELECT COUNT(*) AS n FROM crawl_item WHERE collected_at>=?", [since]
    if source_id is not None:
        sql += " AND source_id=?"
        params.append(source_id)
    row = q1(sql, params)
    return int((row or {}).get("n") or 0)


# 这两种失败是「识别即拒」：URL 守卫与 robots 判定在发请求之前就拦下了，
# 对方站点一次都没被打扰。配额限制的是「打扰对方的次数」，
# 没发出去的请求不该占额度 —— 否则一个含大量 Disallow 路径的站点，
# 能把当日配额空烧干净，任务还会以「配额用尽」暂停，看着像采满了。
NO_REQUEST_FAIL_REASONS = ("robots_disallow",)
_NO_REQUEST_PREFIXES = ("url_guard:",)


def count_requests_since(source_id=None, since=""):
    """实际对外请求数（配额的真正口径，见上）。

    ★ fail_reason 可能为 NULL（历史行），NULL 会让 NOT IN 整个失效，
      所以必须显式写 IS NULL 分支。
    """
    sql = "SELECT COUNT(*) AS n FROM crawl_item WHERE collected_at>=?"
    params = [since]
    if source_id is not None:
        sql += " AND source_id=?"
        params.append(source_id)
    sql += (" AND (fail_reason IS NULL OR fail_reason NOT IN (%s))"
            % ",".join("?" * len(NO_REQUEST_FAIL_REASONS)))
    params.extend(NO_REQUEST_FAIL_REASONS)
    for pref in _NO_REQUEST_PREFIXES:
        sql += " AND (fail_reason IS NULL OR fail_reason NOT LIKE ?)"
        params.append(pref + "%")
    row = q1(sql, params)
    return int((row or {}).get("n") or 0)


def count_task_items(task_id):
    row = q1("SELECT COUNT(*) AS n FROM crawl_item WHERE task_id=?", (task_id,))
    return int((row or {}).get("n") or 0)


def get_item(source_id, url_hash, version=1):
    return q1("SELECT * FROM crawl_item WHERE source_id=? AND url_hash=? AND version=?",
              (source_id, url_hash, version))


def insert_item(data):
    return int(_insert("crawl_item", data))


def update_item(item_id, data):
    return _update("crawl_item", data, "item_id=?", (item_id,))


def get_item_by_id(item_id):
    return q1("SELECT * FROM crawl_item WHERE item_id=?", (item_id,))


def list_items(status=None, source_id=None, limit=100, offset=0):
    sql, params = "SELECT * FROM crawl_item WHERE 1=1", []
    if status:
        sql += " AND status=?"
        params.append(status)
    if source_id:
        sql += " AND source_id=?"
        params.append(source_id)
    sql += " ORDER BY item_id DESC LIMIT ? OFFSET ?"
    params += [limit, offset]
    return q(sql, params)


def insert_snapshot(data):
    return int(_insert("crawl_snapshot", data))


def get_snapshot(snapshot_id):
    return q1("SELECT * FROM crawl_snapshot WHERE snapshot_id=?", (snapshot_id,))


def mark_snapshots_clean(before):
    return store.execute(
        "UPDATE crawl_snapshot SET cleaned=1 WHERE cleaned=0 AND expire_at<?", (before,))


# ==================== 核验区 ====================

def enqueue(data):
    """入核验队列；同一 item 只入一次（唯一键冲突则忽略）。"""
    existing = q1("SELECT queue_id FROM review_queue WHERE item_id=?", (data["item_id"],))
    if existing:
        return int(existing["queue_id"])
    return int(_insert("review_queue", data))


def list_queue(status=None, priority=None, limit=50, offset=0):
    sql, params = "SELECT * FROM review_queue WHERE 1=1", []
    if status:
        sql += " AND status=?"
        params.append(status)
    if priority:
        sql += " AND priority=?"
        params.append(priority)
    # ★ 主动学习：不确定性优先（模型最拿不准的排最前），其次才是原优先级/AI分。
    #   uncertainty 默认 0.5，未重排的项退化为原有排序，兼容旧数据。
    sql += " ORDER BY uncertainty DESC, CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, ai_score ASC, queue_id ASC"
    sql += " LIMIT ? OFFSET ?"
    params += [limit, offset]
    return q(sql, params)


def get_queue(queue_id):
    return q1("SELECT * FROM review_queue WHERE queue_id=?", (queue_id,))


def update_queue(queue_id, data):
    return _update("review_queue", data, "queue_id=?", (queue_id,))


def add_record(data):
    return int(_insert("review_record", data))


def list_records(item_id):
    return q("SELECT * FROM review_record WHERE item_id=? ORDER BY record_id", (item_id,))


def add_rule_hits(item_id, hits, created_at):
    """写入“当前这轮”的规则命中快照。

    ★ 先清旧行再写：规则命中是**当前判定**，不是历史流水。
      原来只追加不清理，重新核验一次就多 7 行 —— 实测 95 条条目堆到 1134 行，
      前端规则面板里同一个 R3 重复出现十几次，看着像规则反复误判。
      历史判定在 review_record.detail_json 里完整保留（每轮一条），不靠这张表。
    """
    if not hits:
        return
    store.execute("DELETE FROM review_rule_hit WHERE item_id=?", [item_id])
    rows = [{
        "item_id": item_id, "rule_code": h["rule"], "hit": 1 if h["hit"] else 0,
        "detail": h.get("detail", ""), "created_at": created_at,
    } for h in hits]
    for r in rows:
        _insert("review_rule_hit", r)


def list_rule_hits(item_id):
    return q("SELECT * FROM review_rule_hit WHERE item_id=? ORDER BY hit_id", (item_id,))


def add_ai_scores(item_id, scores, created_at):
    for s in scores:
        _insert("review_ai_score", {
            "item_id": item_id, "item_code": s["code"], "score": s["score"],
            "weight": s["weight"], "engine": s["engine"], "detail": s.get("detail", ""),
            "created_at": created_at,
        })


def list_ai_scores(item_id):
    return q("SELECT * FROM review_ai_score WHERE item_id=? ORDER BY score_id", (item_id,))


# ==================== 正式区（归档/回滚）====================

def next_pattern_id():
    row = q1("SELECT COALESCE(MAX(id),0)+1 AS nid FROM pattern")
    return int(row["nid"])


def archive_bundle(pattern, source, provenance, batch):
    """归档原子操作：pattern + pattern_source + pattern_provenance + 批次计数。
    batch 形如 {'id': 批次主键, 'add_new': 1, 'add_updated': 0, ...}
    """
    pid = int(pattern["id"])
    with transaction() as tx:
        pkeys = list(pattern.keys())
        tx.execute("INSERT INTO pattern (%s) VALUES (%s)" % (
            ",".join(pkeys), ",".join("?" for _ in pkeys)),
            [pattern[k] for k in pkeys])
        skeys = list(source.keys())
        tx.execute("INSERT INTO pattern_source (%s) VALUES (%s)" % (
            ",".join(skeys), ",".join("?" for _ in skeys)),
            [source[k] for k in skeys])
        vkeys = list(provenance.keys())
        tx.execute("INSERT INTO pattern_provenance (%s) VALUES (%s)" % (
            ",".join(vkeys), ",".join("?" for _ in vkeys)),
            [provenance[k] for k in vkeys])
        tx.execute("UPDATE import_batch SET new_records=new_records+?, updated=updated+?, "
                   "duplicates=duplicates+?, failed=failed+? WHERE id=?", (
                       batch.get("add_new", 0), batch.get("add_updated", 0),
                       batch.get("add_duplicates", 0), batch.get("add_failed", 0),
                       batch["id"]))
    return pid


def create_batch(data):
    return int(_insert("import_batch", data))


def get_batch(batch_id):
    return q1("SELECT * FROM import_batch WHERE id=?", (batch_id,))


def list_batches(limit=50):
    return q("SELECT * FROM import_batch ORDER BY id DESC LIMIT ?", (limit,))


def set_pattern_display(pattern_id, display):
    """软删除/恢复：只置 display，不物理删除。"""
    return _update("pattern", {"display": display, "updated_at": _now()},
                   "id=?", (pattern_id,))


def list_batch_patterns(batch_no):
    return q("SELECT pattern_id FROM pattern_source WHERE batch_no=?", (batch_no,))


def content_hash_exists(checksum):
    return q1("SELECT pattern_id FROM pattern_source WHERE original_checksum=? LIMIT 1",
              (checksum,))


def _now():
    from datetime import datetime
    return datetime.now().replace(tzinfo=None).isoformat(timespec="seconds")


# ==================== 主动学习飞轮 ====================

def add_al_feedback(data):
    """回流一条真实标注；同 item+source 已存在则跳过（幂等）。"""
    row = q1("SELECT id FROM al_feedback WHERE item_id=? AND source=?",
             (data["item_id"], data["source"]))
    if row:
        return int(row["id"])
    return int(_insert("al_feedback", data))


def list_al_feedback():
    return q("SELECT * FROM al_feedback ORDER BY id")


def save_al_model(data):
    version = int(data["version"])
    # 单写锁内先置非激活，再 upsert 当前版本为激活，保证同一时刻只有一个激活模型
    with store._write_lock:
        store.execute("UPDATE al_model SET active=0 WHERE active=1")
        exists = q1("SELECT version FROM al_model WHERE version=?", (version,))
        if exists:
            keys = [k for k in data if k != "version"]
            _update("al_model", {k: data[k] for k in keys}, "version=?", (version,))
        else:
            _insert("al_model", data)
    return version
