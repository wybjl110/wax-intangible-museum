# -*- coding: utf-8 -*-
"""
管理员数据表结构与迁移
============================================================
★ 与普通用户（users / messages / refresh_tokens）**完全分离**：
    管理域用独立前缀 admin_，普通用户代码永远碰不到这些表；
    反过来，本模块也永远不读 users 表。
    物理隔离 = 一处出事不会横向污染另一处。

★ 表清单
    admin                     管理员账号（实名，一人一号）
    role                      角色（超级管理员 / 内部业务管理员 / 只读审计员）
    permission                权限点（细粒度操作，挂在角色上）
    admin_role                管理员↔角色 多对多
    role_permission           角色↔权限 多对多
    admin_audit_log           ★ 管理员操作审计日志（只增不删）
    admin_login_attempt       登录尝试（防爆破：IP + 账号双维度计数）
    admin_refresh_token       管理员 Refresh Token（存哈希，可吊销）
    admin_mfa_secret          MFA 密钥（TOTP 共享密钥 + 恢复码哈希）
    admin_ip_whitelist        IP 白名单（可选的访问隔离增强）
    admin_session             登录会话（设备管理 + 强制下线）

★ 为什么审计日志单独一张表而不是复用通用日志：
    审计日志的诉求与业务日志完全不同 ——
    业务日志可以滚动删除，审计日志**必须留存且不可删**。
    混在一张表里，清理策略会互相打架。
"""
import os
import sqlite3
import threading
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_FILE = os.getenv("ADMIN_DB_FILE") or os.path.join(BASE_DIR, "srxz.db")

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
    # ★ 外键约束必须显式开启 —— SQLite 默认关闭，否则关联表约束形同虚设
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def get_conn():
    """线程局部连接（与 auth/store.py 同样做法，避免跨线程共享）。"""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = _connect()
        _local.conn = conn
    return conn


def close_conn():
    """关闭本线程的管理库连接。

    ★ 自检用完 ADMIN_DB_FILE 的副本后必须调这个：Windows 下进程还占着
      文件句柄，rmtree 删不掉目录，临时副本会一直堆在 %TEMP% 里。
    """
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            _local.conn = None


def _now():
    return datetime.now().isoformat(timespec="seconds")


# ============================================================
# 建表
# ============================================================
SCHEMA = [
    # ---------------- 管理员账号 ----------------
    """
    CREATE TABLE IF NOT EXISTS admin (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        username          TEXT    NOT NULL UNIQUE,   -- 登录名（唯一，一人一号）
        real_name         TEXT    NOT NULL,          -- 实名（真实姓名/工号）
        email             TEXT    NOT NULL UNIQUE,
        phone             TEXT    DEFAULT '',
        employee_no       TEXT    DEFAULT '',        -- 工号/学号（可选，唯一）
        password_hash     TEXT    NOT NULL,          -- bcrypt 加盐哈希
        token_version     INTEGER NOT NULL DEFAULT 1,  -- ★ 令牌版本号，改密/禁用时+1
        status            TEXT    NOT NULL DEFAULT 'active',
                          -- active      正常
                          -- disabled    禁用（离职/停职）
                          -- locked      因安全策略锁定（需超管解锁）
                          -- pending     待首次设置密码（超管创建但未初始化）
        mfa_enabled       INTEGER NOT NULL DEFAULT 0,
        mfa_required      INTEGER NOT NULL DEFAULT 0,  -- 1=强制MFA（超管恒为1）
        failed_attempts   INTEGER NOT NULL DEFAULT 0,  -- 连续失败次数
        locked_until      TEXT,                     -- 锁定截止时间
        last_login_at     TEXT,
        last_login_ip     TEXT    DEFAULT '',
        password_changed_at TEXT,
        created_by        INTEGER,                  -- 创建者 admin.id
        created_at        TEXT    NOT NULL,
        updated_at        TEXT    NOT NULL,
        remark            TEXT    DEFAULT '',
        version           INTEGER NOT NULL DEFAULT 1  -- 乐观锁
    )
    """,
    # ---------------- 角色 ----------------
    """
    CREATE TABLE IF NOT EXISTS role (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        code          TEXT    NOT NULL UNIQUE,   -- super_admin / biz_admin / auditor
        name          TEXT    NOT NULL,
        description   TEXT    DEFAULT '',
        is_system     INTEGER NOT NULL DEFAULT 0,  -- 1=内置角色（不可删除）
        created_at    TEXT    NOT NULL,
        updated_at    TEXT    NOT NULL
    )
    """,
    # ---------------- 权限点 ----------------
    """
    CREATE TABLE IF NOT EXISTS permission (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        code          TEXT    NOT NULL UNIQUE,   -- 如 pattern:write
        name          TEXT    NOT NULL,
        module        TEXT    NOT NULL,          -- 所属模块（pattern/user/system/audit）
        action        TEXT    NOT NULL,          -- read/write/delete/manage
        description   TEXT    DEFAULT '',
        created_at    TEXT    NOT NULL
    )
    """,
    # ---------------- 管理员↔角色 ----------------
    """
    CREATE TABLE IF NOT EXISTS admin_role (
        admin_id      INTEGER NOT NULL,
        role_id       INTEGER NOT NULL,
        granted_by    INTEGER,
        granted_at    TEXT    NOT NULL,
        PRIMARY KEY (admin_id, role_id),
        FOREIGN KEY (admin_id) REFERENCES admin(id) ON DELETE CASCADE,
        FOREIGN KEY (role_id)  REFERENCES role(id)  ON DELETE CASCADE
    )
    """,
    # ---------------- 角色↔权限 ----------------
    """
    CREATE TABLE IF NOT EXISTS role_permission (
        role_id       INTEGER NOT NULL,
        permission_id INTEGER NOT NULL,
        granted_at    TEXT    NOT NULL,
        PRIMARY KEY (role_id, permission_id),
        FOREIGN KEY (role_id)       REFERENCES role(id)       ON DELETE CASCADE,
        FOREIGN KEY (permission_id) REFERENCES permission(id) ON DELETE CASCADE
    )
    """,
    # ---------------- ★ 审计日志（只增不删）----------------
    """
    CREATE TABLE IF NOT EXISTS admin_audit_log (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        actor_id        INTEGER,                 -- 操作者 admin.id（系统操作为 NULL）
        actor_name      TEXT    NOT NULL DEFAULT '',  -- 冗余存名字：人走了也要留痕
        actor_role      TEXT    NOT NULL DEFAULT '',
        action          TEXT    NOT NULL,        -- 操作码，如 admin.create / pattern.delete
        target_type     TEXT    NOT NULL DEFAULT '',  -- 目标对象类型
        target_id       TEXT    NOT NULL DEFAULT '',
        target_name     TEXT    NOT NULL DEFAULT '',
        result          TEXT    NOT NULL,        -- success / failure / denied
        error_code      TEXT    NOT NULL DEFAULT '',
        detail          TEXT    NOT NULL DEFAULT '',  -- JSON 文本
        ip              TEXT    NOT NULL DEFAULT '',
        user_agent      TEXT    NOT NULL DEFAULT '',
        request_id      TEXT    NOT NULL DEFAULT '',
        severity        TEXT    NOT NULL DEFAULT 'normal',  -- normal/high/critical
        created_at      TEXT    NOT NULL
    )
    """,
    # ---------------- 登录尝试（防爆破）----------------
    """
    CREATE TABLE IF NOT EXISTS admin_login_attempt (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        username      TEXT    NOT NULL DEFAULT '',
        ip            TEXT    NOT NULL,
        success       INTEGER NOT NULL DEFAULT 0,
        fail_reason   TEXT    NOT NULL DEFAULT '',
        user_agent    TEXT    NOT NULL DEFAULT '',
        created_at    TEXT    NOT NULL
    )
    """,
    # ---------------- 管理员 Refresh Token ----------------
    """
    CREATE TABLE IF NOT EXISTS admin_refresh_token (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id      INTEGER NOT NULL,
        jti           TEXT    NOT NULL UNIQUE,
        token_hash    TEXT    NOT NULL,          -- 只存 SHA-256
        device_id     TEXT    NOT NULL DEFAULT '',
        expires_at    TEXT    NOT NULL,
        created_at    TEXT    NOT NULL,
        revoked_at    TEXT,
        revoked_by    INTEGER,
        revoked_reason TEXT   NOT NULL DEFAULT '',
        user_agent    TEXT    DEFAULT '',
        ip            TEXT    DEFAULT '',
        FOREIGN KEY (admin_id) REFERENCES admin(id) ON DELETE CASCADE
    )
    """,
    # ---------------- MFA 密钥 ----------------
    """
    CREATE TABLE IF NOT EXISTS admin_mfa_secret (
        admin_id        INTEGER PRIMARY KEY,
        secret_enc      TEXT    NOT NULL,        -- ★ 加密存储的 TOTP 共享密钥
        recovery_hashes TEXT    NOT NULL DEFAULT '[]',  -- 恢复码哈希 JSON 数组
        enabled         INTEGER NOT NULL DEFAULT 0,
        created_at      TEXT    NOT NULL,
        updated_at      TEXT    NOT NULL,
        FOREIGN KEY (admin_id) REFERENCES admin(id) ON DELETE CASCADE
    )
    """,
    # ---------------- 登录会话（设备管理）----------------
    """
    CREATE TABLE IF NOT EXISTS admin_session (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        admin_id      INTEGER NOT NULL,
        device_id     TEXT    NOT NULL,
        device_label  TEXT    NOT NULL DEFAULT '',
        ip            TEXT    NOT NULL DEFAULT '',
        user_agent    TEXT    NOT NULL DEFAULT '',
        created_at    TEXT    NOT NULL,
        last_active_at TEXT,
        revoked_at    TEXT,
        revoked_by    INTEGER,
        FOREIGN KEY (admin_id) REFERENCES admin(id) ON DELETE CASCADE
    )
    """,
    # ---------------- IP 白名单 ----------------
    """
    CREATE TABLE IF NOT EXISTS admin_ip_whitelist (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        cidr          TEXT    NOT NULL UNIQUE,   -- 支持单 IP 与 CIDR
        label         TEXT    NOT NULL DEFAULT '',
        enabled       INTEGER NOT NULL DEFAULT 1,
        created_by    INTEGER,
        created_at    TEXT    NOT NULL
    )
    """,
]

INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_admin_status ON admin (status)",
    "CREATE INDEX IF NOT EXISTS ix_admin_realname ON admin (real_name)",
    "CREATE INDEX IF NOT EXISTS ix_ar_admin ON admin_role (admin_id)",
    "CREATE INDEX IF NOT EXISTS ix_ar_role ON admin_role (role_id)",
    "CREATE INDEX IF NOT EXISTS ix_rp_role ON role_permission (role_id)",
    "CREATE INDEX IF NOT EXISTS ix_rp_perm ON role_permission (permission_id)",
    "CREATE INDEX IF NOT EXISTS ix_audit_actor ON admin_audit_log (actor_id)",
    "CREATE INDEX IF NOT EXISTS ix_audit_action ON admin_audit_log (action)",
    "CREATE INDEX IF NOT EXISTS ix_audit_time ON admin_audit_log (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_audit_sev ON admin_audit_log (severity)",
    "CREATE INDEX IF NOT EXISTS ix_audit_target ON admin_audit_log (target_type, target_id)",
    "CREATE INDEX IF NOT EXISTS ix_attempt_ip ON admin_login_attempt (ip)",
    "CREATE INDEX IF NOT EXISTS ix_attempt_user ON admin_login_attempt (username)",
    "CREATE INDEX IF NOT EXISTS ix_attempt_time ON admin_login_attempt (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_art_admin ON admin_refresh_token (admin_id)",
    "CREATE INDEX IF NOT EXISTS ix_art_hash ON admin_refresh_token (token_hash)",
    "CREATE INDEX IF NOT EXISTS ix_art_exp ON admin_refresh_token (expires_at)",
    "CREATE INDEX IF NOT EXISTS ix_session_admin ON admin_session (admin_id)",
]


# ============================================================
# 迁移入口
# ============================================================
def init_db():
    """
    建表（幂等，可重复调用）。

    ★ 只做「建表 + 建索引」，**不做 DROP**：
        审计日志表一旦建好就永久存在，任何清理逻辑都不允许碰它。
    """
    conn = get_conn()
    with _write_lock:
        for sql in SCHEMA:
            conn.execute(sql)
        for sql in INDEXES:
            conn.execute(sql)
        conn.commit()
    return True


# ============================================================
# 内置角色与权限（幂等初始化）
# ============================================================
ROLES = [
    ("super_admin", "超级管理员",
     "系统最高权限：管理员账号全生命周期、角色权限配置、审计日志管理、强制下线。不设不可删除。", 1),
    ("biz_admin", "内部业务管理员",
     "业务侧管理：纹样与数据维护、留言处理、内容审核。不能管理管理员账号与角色权限。", 1),
    ("auditor", "只读审计员",
     "只读：查看审计日志与数据统计，不可做任何写操作。用于合规检查与交接审计。", 1),
]

# 权限点：(code, name, module, action, description)
PERMISSIONS = [
    # 管理员账号管理
    ("admin:read",    "查看管理员列表",   "admin",   "read",   "查看管理员账号列表与详情"),
    ("admin:create",  "创建管理员",       "admin",   "create", "创建新的管理员账号（仅超管）"),
    ("admin:update",  "修改管理员",       "admin",   "update", "修改管理员资料、角色、状态"),
    ("admin:delete",  "删除管理员",       "admin",   "delete", "删除管理员账号（超管不可被删除）"),
    ("admin:reset_pwd", "重置他人密码",   "admin",   "manage", "重置指定管理员的登录密码"),
    ("admin:force_logout", "强制下线",     "admin",   "manage", "吊销指定管理员的全部会话令牌"),
    # 角色与权限
    ("role:read",     "查看角色",         "role",    "read",   "查看角色与权限配置"),
    ("role:write",    "配置角色权限",     "role",    "write",  "创建/修改角色及其权限点"),
    # 纹样与业务数据
    ("pattern:read",  "查看纹样",         "pattern", "read",   "查看纹样库与检索结果"),
    ("pattern:write", "维护纹样",         "pattern", "write",  "新增/修改/下架纹样"),
    ("pattern:delete", "删除纹样",        "pattern", "delete", "物理删除纹样记录"),
    # 治理后台（细粒度，便于后续扩展）
    ("pattern.govern.view",    "进入治理后台",   "govern", "read",   "查看治理看板、采集记录与素材索引"),
    ("pattern.govern.collect", "执行采集补充",   "govern", "write",  "运行采集任务与人工素材补充入库"),
    ("pattern.govern.review",  "人工核验",       "govern", "review", "处理核验队列、提交通过/驳回/转疑难"),
    ("pattern.govern.edit",    "修改纹样记录",   "govern", "write",  "修改正式区纹样字段，写入审计留痕"),
    ("pattern.govern.archive", "归档与回滚",     "govern", "manage", "按批次归档入库与软删除回滚"),
    ("pattern.govern.assets",  "维护素材索引",   "govern", "manage", "重扫统一图片素材索引"),
    ("pattern.govern.desensitize", "存量数据脱敏", "govern", "manage", "扫描并脱敏历史快照与采集区结构化字段"),
    # 用户与留言
    ("user:read",     "查看普通用户",     "user",    "read",   "查看普通用户账号信息"),
    ("user:manage",   "管理普通用户",     "user",    "manage", "禁用/启用普通用户账号"),
    ("message:read",  "查看留言",         "message", "read",   "查看用户留言"),
    ("message:reply", "处理留言",         "message", "write",  "回复/标记留言"),
    # 审计
    ("audit:read",    "查看审计日志",     "audit",   "read",   "查询管理员操作审计日志"),
    ("audit:export",  "导出审计日志",     "audit",   "export", "导出审计日志文件"),
    # 系统
    ("system:config", "修改系统配置",     "system",  "manage", "修改系统级配置项"),
    ("system:cache",  "运维缓存操作",     "system",  "manage", "清理缓存等运维操作"),
]

# 角色 → 权限映射
ROLE_PERMISSIONS = {
    "super_admin": [p[0] for p in PERMISSIONS],          # 超管拥有全部权限
    "biz_admin": [
        "admin:read",
        "pattern:read", "pattern:write", "pattern:delete",
        "pattern.govern.view", "pattern.govern.collect",
        "pattern.govern.review", "pattern.govern.edit",
        "pattern.govern.archive", "pattern.govern.assets",
        "pattern.govern.desensitize",
        "user:read", "user:manage",
        "message:read", "message:reply",
        "audit:read",
    ],
    "auditor": [
        "admin:read",
        "pattern:read", "user:read", "message:read",
        "pattern.govern.view",
        "audit:read", "audit:export",
    ],
}


def seed():
    """
    初始化内置角色、权限与关联（幂等）。

    ★ 幂等策略：只在「缺失时插入」，绝不覆盖已存在的配置。
        管理员在后台调整过角色权限后，重启服务不能把配置打回原形。
    """
    conn = get_conn()
    now = _now()
    with _write_lock:
        # 权限
        for code, name, module, action, desc in PERMISSIONS:
            conn.execute(
                "INSERT OR IGNORE INTO permission (code,name,module,action,description,created_at) "
                "VALUES (?,?,?,?,?,?)",
                (code, name, module, action, desc, now))

        # 角色
        for code, name, desc, is_sys in ROLES:
            conn.execute(
                "INSERT OR IGNORE INTO role (code,name,description,is_system,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (code, name, desc, is_sys, now, now))

        # 角色↔权限
        role_ids = {r["code"]: r["id"] for r in
                    conn.execute("SELECT id,code FROM role").fetchall()}
        perm_ids = {r["code"]: r["id"] for r in
                    conn.execute("SELECT id,code FROM permission").fetchall()}
        for role_code, perm_codes in ROLE_PERMISSIONS.items():
            rid = role_ids.get(role_code)
            if not rid:
                continue
            for pc in perm_codes:
                pid = perm_ids.get(pc)
                if not pid:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO role_permission (role_id,permission_id,granted_at) "
                    "VALUES (?,?,?)", (rid, pid, now))
        conn.commit()


def bootstrap():
    """建表 + 种子数据，一步到位。"""
    init_db()
    seed()
    return True


# ============================================================
# 便捷查询
# ============================================================
def admin_exists(username=None, email=None):
    """按登录名或邮箱判断管理员是否已存在。"""
    conn = get_conn()
    if username:
        row = conn.execute("SELECT id FROM admin WHERE username=?", (username,)).fetchone()
        if row:
            return True
    if email:
        row = conn.execute("SELECT id FROM admin WHERE email=?", (email,)).fetchone()
        if row:
            return True
    return False


def table_count(table):
    """统计某表行数（只允许白名单表名，防注入）。"""
    allowed = {"admin", "role", "permission", "admin_role", "role_permission",
               "admin_audit_log", "admin_login_attempt", "admin_refresh_token",
               "admin_mfa_secret", "admin_session", "admin_ip_whitelist"}
    if table not in allowed:
        raise ValueError("非法表名: %r" % table)
    row = get_conn().execute("SELECT COUNT(*) AS n FROM %s" % table).fetchone()
    return int(row["n"])
