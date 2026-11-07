# -*- coding: utf-8 -*-
"""
鉴权数据存储（Refresh Token / 会话）
============================================================
★ 为什么 Refresh Token 存服务端：
    Access Token 是无状态的（签发即可用，15 分钟过期）。
    Refresh Token 存服务端才有「可吊销」能力 ——
    用户登出、改密码、被封禁，服务端删掉记录即立刻失效。
    只靠 JWT 做不到这点（签出去的令牌在有效期内无法收回）。

★ 只存哈希，不存明文：
    数据库里存 Refresh Token 的 SHA-256 哈希。
    拿到库也换不出可用的 Refresh Token。
    （Refresh Token 本身已是 256 位随机数，熵足够高，
      但存哈希是 defense in depth —— 万一库泄露，直接用不了。）

★ 表结构
    refresh_tokens
        id            自增主键
        user_id       所属用户
        jti           令牌唯一 id（对外可见，进库前先查）
        token_hash    SHA-256 哈希（库里只有这个）
        expires_at    过期时间（ISO8601）
        created_at    签发时间
        revoked_at    吊销时间（NULL = 未吊销）
        user_agent    签发时的 UA（便于识别设备）
        ip            签发时的 IP
    索引：token_hash（查）、user_id（列出该用户所有会话）

    ★ 轮换式刷新：每次刷新都作废旧 token、发新的。
      如果检测到「已吊销的 token 被再次使用」→ 说明 token 被偷了
      → 吊销该用户**所有**会话（OAuth 2.0 BCP 的标准做法）。
"""
import os
import sqlite3
import hashlib
import threading
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_FILE = os.getenv("AUTH_DB_FILE") or os.path.join(BASE_DIR, "srxz.db")

_local = threading.local()
_write_lock = threading.RLock()


# ============================================================
# 连接
# ============================================================
def _connect():
    conn = sqlite3.connect(DB_FILE, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def get_conn():
    """线程局部连接（同 db/store.py 的做法，避免跨线程共享）。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect()
        _local.conn = conn
    return conn


def _now():
    return datetime.now()


def _iso(dt=None):
    return (dt or datetime.now()).isoformat(timespec="seconds")


# ============================================================
# 建表
# ============================================================
def init_db():
    """建表（幂等）。"""
    conn = get_conn()
    with _write_lock:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS refresh_tokens (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                jti         TEXT    NOT NULL UNIQUE,
                token_hash  TEXT    NOT NULL,
                expires_at  TEXT    NOT NULL,
                created_at  TEXT    NOT NULL,
                revoked_at  TEXT,
                user_agent  TEXT    DEFAULT '',
                ip          TEXT    DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS ix_rt_user ON refresh_tokens (user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_rt_hash ON refresh_tokens (token_hash)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_rt_exp  ON refresh_tokens (expires_at)")
        conn.commit()


def hash_token(token):
    """Refresh Token → SHA-256 哈希（库中只存这个）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ============================================================
# 签发 / 吊销 / 查询
# ============================================================
def issue_refresh_token(user_id, jti, token, expires_in_seconds,
                        user_agent="", ip=""):
    """登记一个 Refresh Token。返回记录 id。"""
    init_db()
    expires_at = _iso(_now() + timedelta(seconds=int(expires_in_seconds)))
    with _write_lock:
        conn = get_conn()
        cur = conn.execute(
            "INSERT INTO refresh_tokens "
            "(user_id, jti, token_hash, expires_at, created_at, user_agent, ip) "
            "VALUES (?,?,?,?,?,?,?)",
            (int(user_id), jti, hash_token(token), expires_at, _iso(),
             (user_agent or "")[:200], (ip or "")[:60]))
        conn.commit()
        return cur.lastrowid


def find_by_token(token):
    """按明文 token 查记录（含已吊销的 —— 用于检测 token 复用）。"""
    init_db()
    row = get_conn().execute(
        "SELECT * FROM refresh_tokens WHERE token_hash=?",
        (hash_token(token),)).fetchone()
    return dict(row) if row else None


def find_by_jti(jti):
    init_db()
    row = get_conn().execute(
        "SELECT * FROM refresh_tokens WHERE jti=?", (jti,)).fetchone()
    return dict(row) if row else None


def revoke_by_token(token):
    """吊销一个 Refresh Token。返回是否真的吊销了（原本就有效的话）。"""
    init_db()
    with _write_lock:
        conn = get_conn()
        cur = conn.execute(
            "UPDATE refresh_tokens SET revoked_at=? "
            "WHERE token_hash=? AND revoked_at IS NULL",
            (_iso(), hash_token(token)))
        conn.commit()
        return cur.rowcount > 0


def revoke_all_for_user(user_id, except_jti=None):
    """吊销某用户的全部会话（改密码 / 检测到 token 被盗时用）。"""
    init_db()
    with _write_lock:
        conn = get_conn()
        if except_jti:
            cur = conn.execute(
                "UPDATE refresh_tokens SET revoked_at=? "
                "WHERE user_id=? AND revoked_at IS NULL AND jti != ?",
                (_iso(), int(user_id), except_jti))
        else:
            cur = conn.execute(
                "UPDATE refresh_tokens SET revoked_at=? "
                "WHERE user_id=? AND revoked_at IS NULL",
                (_iso(), int(user_id)))
        conn.commit()
        return cur.rowcount


def is_valid(record):
    """记录是否仍然可用（未吊销 + 未过期）。"""
    if not record:
        return False
    if record.get("revoked_at"):
        return False
    try:
        exp = datetime.fromisoformat(record["expires_at"])
    except (KeyError, ValueError):
        return False
    return exp > _now()


def list_user_sessions(user_id):
    """列出用户的有效会话（用于「登录设备管理」）。"""
    init_db()
    rows = get_conn().execute(
        "SELECT jti, created_at, expires_at, revoked_at, user_agent, ip "
        "FROM refresh_tokens WHERE user_id=? ORDER BY created_at DESC",
        (int(user_id),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["active"] = is_valid(d)
        out.append(d)
    return out


def purge_expired():
    """清理过期且已吊销的记录（定时任务调用）。返回清理条数。"""
    init_db()
    with _write_lock:
        conn = get_conn()
        cur = conn.execute(
            "DELETE FROM refresh_tokens WHERE expires_at < ?", (_iso(_now() - timedelta(days=7)),))
        conn.commit()
        return cur.rowcount


def count_active(user_id=None):
    init_db()
    if user_id is None:
        row = get_conn().execute(
            "SELECT COUNT(*) AS n FROM refresh_tokens "
            "WHERE revoked_at IS NULL AND expires_at > ?", (_iso(),)).fetchone()
    else:
        row = get_conn().execute(
            "SELECT COUNT(*) AS n FROM refresh_tokens "
            "WHERE user_id=? AND revoked_at IS NULL AND expires_at > ?",
            (int(user_id), _iso())).fetchone()
    return int(row["n"])
