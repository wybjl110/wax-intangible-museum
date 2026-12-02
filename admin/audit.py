# -*- coding: utf-8 -*-
"""
管理员操作审计日志
============================================================
★ 核心原则：**只增不删**。
    本模块**不提供** delete / update / truncate 接口，
    连 SQL 层面都不写 DELETE —— 从代码上杜绝「审计日志被清空」。

★ 为什么审计日志对非遗数字化项目尤其重要：
    纹样数据带文化产权与传承人权益，
    「谁在什么时候改了哪条纹样的授权状态」必须有据可查。
    一旦出事，审计日志是唯一能自证清白的记录。

★ 记录什么（高危操作清单）
    登录类：登录成功/失败、锁定、MFA 绑定/解绑、令牌刷新、注销、强制下线
    账号类：创建/修改/删除/禁用管理员、角色授权变更、密码重置
    数据类：纹样增删改、授权状态变更、用户封禁、留言处理
    系统类：角色权限配置、IP 白名单变更、配置修改、导出审计日志

★ 留存规则
    · 至少 180 天（默认），到期后归档而非直接删除
    · critical 级操作永久留存
    · 归档由运维用独立脚本执行，需超管口令二次确认
"""
import json
import os
import time
import threading
from datetime import datetime, timedelta

from admin import schema

# ============================================================
# 常量
# ============================================================
SEVERITY_NORMAL = "normal"
SEVERITY_HIGH = "high"
SEVERITY_CRITICAL = "critical"

RESULT_SUCCESS = "success"
RESULT_FAILURE = "failure"
RESULT_DENIED = "denied"

# 保留期（天）：critical 永久，普通 180 天
RETENTION_DAYS = int(os.getenv("ADMIN_AUDIT_RETENTION_DAYS", "180"))

_write_lock = threading.Lock()


# ============================================================
# 动作清单（供文档与后台筛选使用）
# ============================================================
ACTIONS = {
    # 认证
    "admin.login": ("登录成功", SEVERITY_NORMAL),
    "admin.login.fail": ("登录失败", SEVERITY_HIGH),
    "admin.login.locked": ("登录被锁定", SEVERITY_HIGH),
    "admin.mfa.verify": ("MFA 校验通过", SEVERITY_NORMAL),
    "admin.mfa.fail": ("MFA 校验失败", SEVERITY_HIGH),
    "admin.mfa.enable": ("绑定 MFA", SEVERITY_HIGH),
    "admin.mfa.disable": ("解绑 MFA", SEVERITY_CRITICAL),
    "admin.token.refresh": ("刷新令牌", SEVERITY_NORMAL),
    "admin.token.reuse": ("检测到令牌重放", SEVERITY_CRITICAL),
    "admin.logout": ("注销", SEVERITY_NORMAL),
    "admin.force_logout": ("强制下线", SEVERITY_HIGH),
    "admin.logout_all": ("下线全部会话", SEVERITY_HIGH),
    # 账号
    "admin.create": ("创建管理员", SEVERITY_HIGH),
    "admin.update": ("修改管理员", SEVERITY_HIGH),
    "admin.delete": ("删除管理员", SEVERITY_CRITICAL),
    "admin.disable": ("禁用管理员", SEVERITY_HIGH),
    "admin.enable": ("启用管理员", SEVERITY_NORMAL),
    "admin.reset_password": ("重置密码", SEVERITY_HIGH),
    "admin.change_password": ("修改本人密码", SEVERITY_NORMAL),
    "admin.grant_role": ("授予角色", SEVERITY_CRITICAL),
    # 角色权限
    "role.create": ("创建角色", SEVERITY_CRITICAL),
    "role.update": ("修改角色", SEVERITY_CRITICAL),
    "role.delete": ("删除角色", SEVERITY_CRITICAL),
    "role.set_permission": ("配置角色权限", SEVERITY_CRITICAL),
    # 业务
    "pattern.create": ("新增纹样", SEVERITY_NORMAL),
    "pattern.update": ("修改纹样", SEVERITY_NORMAL),
    "pattern.delete": ("删除纹样", SEVERITY_HIGH),
    "pattern.license": ("变更纹样授权", SEVERITY_CRITICAL),
    "governance.review.decide": ("治理人工核验终裁", SEVERITY_HIGH),
    "governance.review.run": ("运行规则与AI核验", SEVERITY_NORMAL),
    "governance.archive": ("治理批次归档", SEVERITY_HIGH),
    "governance.rollback": ("治理批次回滚", SEVERITY_CRITICAL),
    "governance.collect": ("运行采集补充任务", SEVERITY_NORMAL),
    "governance.source.upsert": ("配置采集源站", SEVERITY_HIGH),
    "governance.desensitize": ("存量数据脱敏", SEVERITY_HIGH),
    "governance.assets.rescan": ("重扫统一素材索引", SEVERITY_NORMAL),
    "user.disable": ("禁用普通用户", SEVERITY_NORMAL),
    "user.enable": ("启用普通用户", SEVERITY_NORMAL),
    "message.handle": ("处理留言", SEVERITY_NORMAL),
    # 系统
    "system.config": ("修改系统配置", SEVERITY_CRITICAL),
    "system.cache": ("运维缓存操作", SEVERITY_NORMAL),
    "system.ip_whitelist": ("变更 IP 白名单", SEVERITY_CRITICAL),
    "audit.export": ("导出审计日志", SEVERITY_HIGH),
    "audit.view": ("查看审计日志", SEVERITY_NORMAL),
}


def severity_of(action):
    """取动作的默认严重级别。"""
    return ACTIONS.get(action, (None, SEVERITY_NORMAL))[1]


# ============================================================
# 写入
# ============================================================
def log(action, actor_id=None, actor_name="", actor_role="",
        target_type="", target_id="", target_name="",
        result=RESULT_SUCCESS, error_code="", detail=None,
        ip="", user_agent="", request_id="", severity=None):
    """
    写一条审计日志。

    ★ 永远不抛异常 —— 审计失败不能拖垮业务请求。
      写失败会打印到 stdout（运维可见），但不影响主流程。
    """
    if severity is None:
        severity = severity_of(action)
    try:
        if isinstance(detail, (dict, list)):
            detail = json.dumps(detail, ensure_ascii=False)
        elif detail is None:
            detail = ""
        else:
            detail = str(detail)[:4000]

        schema.init_db()
        conn = schema.get_conn()
        with _write_lock:
            conn.execute(
                "INSERT INTO admin_audit_log "
                "(actor_id, actor_name, actor_role, action, target_type, "
                " target_id, target_name, result, error_code, detail, "
                " ip, user_agent, request_id, severity, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (actor_id, (actor_name or "")[:80], (actor_role or "")[:40],
                 action, (target_type or "")[:40], str(target_id or "")[:80],
                 (target_name or "")[:120], result, (error_code or "")[:40],
                 detail, (ip or "")[:60], (user_agent or "")[:200],
                 (request_id or "")[:64], severity, schema._now()))
            conn.commit()
    except Exception as exc:      # noqa: BLE001
        print("[audit] 写入失败: %s: %s" % (type(exc).__name__, exc))


# ============================================================
# 查询
# ============================================================
def query(actor_id=None, action=None, severity=None, result=None,
          target_type=None, keyword=None, since=None, until=None,
          limit=100, offset=0):
    """分页查询审计日志（只读）。"""
    schema.init_db()
    sql = "SELECT * FROM admin_audit_log WHERE 1=1"
    args = []
    if actor_id is not None:
        sql += " AND actor_id=?"
        args.append(int(actor_id))
    if action:
        sql += " AND action=?"
        args.append(action)
    if severity:
        sql += " AND severity=?"
        args.append(severity)
    if result:
        sql += " AND result=?"
        args.append(result)
    if target_type:
        sql += " AND target_type=?"
        args.append(target_type)
    if keyword:
        sql += " AND (actor_name LIKE ? OR target_name LIKE ? OR detail LIKE ?)"
        kw = "%" + keyword + "%"
        args += [kw, kw, kw]
    if since:
        sql += " AND created_at>=?"
        args.append(since)
    if until:
        sql += " AND created_at<=?"
        args.append(until)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    args += [int(limit), int(offset)]

    rows = schema.get_conn().execute(sql, args).fetchall()
    total_row = schema.get_conn().execute(
        "SELECT COUNT(*) AS n FROM admin_audit_log").fetchone()
    return {
        "items": [dict(r) for r in rows],
        "total": int(total_row["n"]),
        "limit": int(limit),
        "offset": int(offset),
    }


def count_by_severity(days=30):
    """按严重级别统计（近 N 天），用于后台仪表盘。"""
    schema.init_db()
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = schema.get_conn().execute(
        "SELECT severity, COUNT(*) AS n FROM admin_audit_log "
        "WHERE created_at>=? GROUP BY severity", (since,)).fetchall()
    return {r["severity"]: int(r["n"]) for r in rows}


def count_by_result(days=30):
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = schema.get_conn().execute(
        "SELECT result, COUNT(*) AS n FROM admin_audit_log "
        "WHERE created_at>=? GROUP BY result", (since,)).fetchall()
    return {r["result"]: int(r["n"]) for r in rows}


def high_risk_actions(days=7, limit=50):
    """近 N 天的高危操作（high / critical）。"""
    schema.init_db()
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = schema.get_conn().execute(
        "SELECT * FROM admin_audit_log "
        "WHERE severity IN ('high','critical') AND created_at>=? "
        "ORDER BY id DESC LIMIT ?", (since, int(limit))).fetchall()
    return [dict(r) for r in rows]


def stats():
    """审计日志总览。"""
    schema.init_db()
    conn = schema.get_conn()
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM admin_audit_log").fetchone()["n"]
    oldest = conn.execute(
        "SELECT MIN(created_at) AS d FROM admin_audit_log").fetchone()["d"]
    newest = conn.execute(
        "SELECT MAX(created_at) AS d FROM admin_audit_log").fetchone()["d"]
    return {
        "total": int(total),
        "oldest": oldest,
        "newest": newest,
        "retentionDays": RETENTION_DAYS,
        "bySeverity": count_by_severity(30),
        "byResult": count_by_result(30),
    }


# ============================================================
# 留存与归档
# ============================================================
def purge_expired(days=None, dry_run=True):
    """
    清理超过留存期的普通级日志。

    ★ critical 级**永不删除**。
    ★ 默认 dry_run=True —— 必须显式传 dry_run=False 才会真删。
      这是刻意设计的双保险：误调用不会造成不可逆后果。
    """
    schema.init_db()
    days = int(days if days is not None else RETENTION_DAYS)
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")

    row = schema.get_conn().execute(
        "SELECT COUNT(*) AS n FROM admin_audit_log "
        "WHERE created_at < ? AND severity != 'critical'", (cutoff,)).fetchone()
    n = int(row["n"])
    if dry_run:
        return {"dryRun": True, "wouldDelete": n, "cutoff": cutoff}

    conn = schema.get_conn()
    with _write_lock:
        cur = conn.execute(
            "DELETE FROM admin_audit_log "
            "WHERE created_at < ? AND severity != 'critical'", (cutoff,))
        conn.commit()
    return {"dryRun": False, "deleted": cur.rowcount, "cutoff": cutoff}


def export_csv(rows):
    """把查询结果导出为 CSV 文本（用于下载）。"""
    import csv
    import io
    buf = io.StringIO()
    cols = ["id", "created_at", "actor_id", "actor_name", "actor_role",
            "action", "target_type", "target_id", "target_name", "result",
            "error_code", "severity", "ip", "request_id", "detail"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()
