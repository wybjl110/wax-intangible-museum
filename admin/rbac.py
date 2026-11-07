# -*- coding: utf-8 -*-
"""
RBAC 角色权限模型
============================================================
★ 模型
    admin  ──< admin_role >──  role  ──< role_permission >──  permission

    管理员可拥有多个角色（如既是业务管理员又是审计员），
    权限取**并集**。超管额外享有「隐式全权限」—— 不依赖权限表，
    即使权限表被误改，超管仍可管理系统。

★ 鉴权两级
    1. 角色级  是不是超管 / 是不是某个角色 → 决定「能不能进这块业务」
    2. 权限级  有没有具体权限点            → 决定「能不能做这个操作」

★ 为什么权限点存在库里而不是写死在代码里：
    新增业务模块时不用改代码就能授权；同时权限表本身就是
    「谁能做什么」的单一事实来源，便于审计与交接。
"""
import json
from functools import wraps

from admin import schema

# 角色码
ROLE_SUPER_ADMIN = "super_admin"
ROLE_BIZ_ADMIN = "biz_admin"
ROLE_AUDITOR = "auditor"


# ============================================================
# 查询
# ============================================================
def get_admin(admin_id):
    """取管理员行。"""
    schema.init_db()
    row = schema.get_conn().execute(
        "SELECT * FROM admin WHERE id=?", (int(admin_id),)).fetchone()
    return dict(row) if row else None


def get_admin_by_username(username):
    """按登录名取管理员行。"""
    schema.init_db()
    row = schema.get_conn().execute(
        "SELECT * FROM admin WHERE username=?", (username or "",)).fetchone()
    return dict(row) if row else None


def get_admin_by_email(email):
    schema.init_db()
    row = schema.get_conn().execute(
        "SELECT * FROM admin WHERE email=?", (email or "",)).fetchone()
    return dict(row) if row else None


def get_roles(admin_id):
    """取管理员的角色列表。"""
    schema.init_db()
    rows = schema.get_conn().execute(
        "SELECT r.* FROM role r JOIN admin_role ar ON ar.role_id = r.id "
        "WHERE ar.admin_id=? ORDER BY r.id",
        (int(admin_id),)).fetchall()
    return [dict(r) for r in rows]


def get_permissions(admin_id):
    """取管理员的权限点并集（来自角色分配）。"""
    schema.init_db()
    rows = schema.get_conn().execute(
        "SELECT DISTINCT p.code FROM permission p "
        "JOIN role_permission rp ON rp.permission_id = p.id "
        "JOIN admin_role ar ON ar.role_id = rp.role_id "
        "WHERE ar.admin_id=?", (int(admin_id),)).fetchall()
    return [r["code"] for r in rows]


def get_effective_permissions(admin_id, role_codes=None):
    """
    取有效权限集。

    ★ 超管返回特殊标记 "*" —— 代表全部权限。
      这样即使权限表被误删某些行，超管依然能操作。
    """
    if role_codes is None:
        role_codes = [r["code"] for r in get_roles(admin_id)]
    if ROLE_SUPER_ADMIN in role_codes:
        return ["*"]
    return get_permissions(admin_id)


def has_role(admin_id, role_code):
    return any(r["code"] == role_code for r in get_roles(admin_id))


def is_super_admin(admin_id, role_codes=None):
    if role_codes is None:
        role_codes = [r["code"] for r in get_roles(admin_id)]
    return ROLE_SUPER_ADMIN in role_codes


def list_roles():
    schema.init_db()
    rows = schema.get_conn().execute(
        "SELECT * FROM role ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def list_permissions():
    schema.init_db()
    rows = schema.get_conn().execute(
        "SELECT * FROM permission ORDER BY module, action, id").fetchall()
    return [dict(r) for r in rows]


def list_admins(status=None, keyword=None, limit=50, offset=0):
    """分页列管理员（附角色）。"""
    schema.init_db()
    sql = "SELECT * FROM admin WHERE 1=1"
    args = []
    if status:
        sql += " AND status=?"
        args.append(status)
    if keyword:
        sql += " AND (username LIKE ? OR real_name LIKE ? OR email LIKE ?)"
        kw = "%" + keyword + "%"
        args += [kw, kw, kw]
    sql += " ORDER BY id LIMIT ? OFFSET ?"
    args += [int(limit), int(offset)]
    rows = schema.get_conn().execute(sql, args).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("password_hash", None)      # ★ 绝不外泄
        d["roles"] = get_roles(d["id"])
        d["permissions"] = get_effective_permissions(d["id"])
        out.append(d)
    return out


# ============================================================
# 授权变更
# ============================================================
def set_admin_roles(admin_id, role_ids, granted_by=None):
    """
    设置管理员的角色（覆盖式）。

    ★ 事务内完成：先删旧关联再插新的，中途失败不会留下半套权限。
    """
    schema.init_db()
    conn = schema.get_conn()
    now = schema._now()
    with schema._write_lock:
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM admin_role WHERE admin_id=?",
                         (int(admin_id),))
            for rid in role_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO admin_role "
                    "(admin_id, role_id, granted_by, granted_at) VALUES (?,?,?,?)",
                    (int(admin_id), int(rid), granted_by, now))
            conn.execute("UPDATE admin SET updated_at=? WHERE id=?",
                         (now, int(admin_id)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return True


def set_role_permissions(role_id, permission_ids):
    """设置角色的权限点（覆盖式）。"""
    schema.init_db()
    conn = schema.get_conn()
    now = schema._now()
    with schema._write_lock:
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM role_permission WHERE role_id=?",
                         (int(role_id),))
            for pid in permission_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO role_permission "
                    "(role_id, permission_id, granted_at) VALUES (?,?,?)",
                    (int(role_id), int(pid), now))
            conn.execute("UPDATE role SET updated_at=? WHERE id=?",
                         (now, int(role_id)))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return True


# ============================================================
# 装饰器
# ============================================================
def require_permission(perm_code):
    """
    装饰器：要求当前管理员具备指定权限点。

    ★ 权限从 **JWT 载荷里的权限快照** 判定，不再查库 ——
      每个请求少一次数据库往返，且即使权限刚被调整，
      已签发的 Access Token 在 15 分钟内仍按旧权限走（可预期）。
      紧急撤权要立即生效 → 走 revoke_all_for_admin 强制下线。
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            from flask import g, jsonify, request

            ctx = getattr(g, "admin_ctx", None)
            if not ctx:
                return jsonify({"code": 401, "msg": "未认证"}), 401
            perms = ctx.get("permissions") or []
            if "*" in perms or perm_code in perms:
                return fn(*args, **kwargs)
            return jsonify({
                "code": 403,
                "msg": "权限不足：需要 %s" % perm_code,
                "need": perm_code,
            }), 403
        return wrapper
    return decorator


def require_super_admin(fn):
    """装饰器：仅超级管理员可访问。"""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        from flask import g, jsonify
        ctx = getattr(g, "admin_ctx", None)
        if not ctx:
            return jsonify({"code": 401, "msg": "未认证"}), 401
        if ctx.get("role") == ROLE_SUPER_ADMIN or \
                ctx.get("is_super"):
            return fn(*args, **kwargs)
        return jsonify({"code": 403, "msg": "仅超级管理员可执行此操作"}), 403
    return wrapper


def require_role(*role_codes):
    """装饰器：要求具备指定角色之一。"""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            from flask import g, jsonify
            ctx = getattr(g, "admin_ctx", None)
            if not ctx:
                return jsonify({"code": 401, "msg": "未认证"}), 401
            if ctx.get("is_super"):
                return fn(*args, **kwargs)
            roles = ctx.get("roles") or []
            if any(r in role_codes for r in roles):
                return fn(*args, **kwargs)
            return jsonify({
                "code": 403,
                "msg": "需要以下角色之一：%s" % ", ".join(role_codes),
            }), 403
        return wrapper
    return decorator


def describe_permission_map():
    """
    返回「角色 → 权限」全景（供后台展示与文档生成）。
    """
    schema.init_db()
    conn = schema.get_conn()
    out = {}
    for role in list_roles():
        rows = conn.execute(
            "SELECT p.code, p.name, p.module FROM permission p "
            "JOIN role_permission rp ON rp.permission_id = p.id "
            "WHERE rp.role_id=? ORDER BY p.module, p.id",
            (role["id"],)).fetchall()
        out[role["code"]] = {
            "name": role["name"],
            "description": role["description"],
            "isSystem": bool(role["is_system"]),
            "permissions": [dict(r) for r in rows],
        }
    return out
