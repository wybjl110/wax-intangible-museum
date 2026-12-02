# -*- coding: utf-8 -*-
"""
管理员接口层
============================================================
★ 全部路由挂在 `/{隐形前缀}/api/...` 下 —— 与普通用户的 `/api/...` 物理分离。
    普通用户的任何令牌都无法访问这里（tok 独立密钥 + aud 校验）。

★ 三层鉴权链（每个接口都要过）
    gateway.require_gate  → 二次密钥 + IP 白名单
    require_admin_auth    → Access Token 校验 + 账号状态检查
    require_permission    → RBAC 权限点判定

★ 接口清单
    GET  {p}/api/health                 健康检查（仍需 gate）
    POST {p}/api/login                   管理员登录（账号密码 → MFA 挑战）
    POST {p}/api/login/mfa               提交 MFA 码，换取令牌
    POST {p}/api/refresh                 刷新令牌（轮换式）
    POST {p}/api/logout                  注销当前会话
    POST {p}/api/logout-all              下线全部会话
    GET  {p}/api/me                      当前管理员信息
    GET  {p}/api/sessions                登录会话列表
    POST {p}/api/change-password         修改本人密码
    GET  {p}/api/mfa/setup               获取 MFA 绑定信息
    POST {p}/api/mfa/enable              启用 MFA
    POST {p}/api/mfa/disable             关闭 MFA
    --- 账号管理 ---
    GET  {p}/api/admins                  管理员列表
    POST {p}/api/admins                  创建管理员（仅超管）
    GET  {p}/api/admins/<id>             管理员详情
    PUT  {p}/api/admins/<id>             修改管理员（仅超管）
    POST {p}/api/admins/<id>/password    重置密码（仅超管）
    POST {p}/api/admins/<id>/disable     禁用（离职）
    POST {p}/api/admins/<id>/enable      启用
    POST {p}/api/admins/<id>/force-logout 强制下线
    POST {p}/api/admins/<id>/roles       分配角色（仅超管）
    --- 角色权限 ---
    GET  {p}/api/roles                   角色列表
    GET  {p}/api/permissions             权限点列表
    POST {p}/api/roles/<id>/permissions  配置角色权限（仅超管）
    --- 审计 ---
    GET  {p}/api/audit/logs              审计日志查询
    GET  {p}/api/audit/stats             审计统计
    GET  {p}/api/audit/high-risk         高危操作
    GET  {p}/api/audit/export            导出 CSV
    --- 系统 ---
    GET  {p}/api/system/gateway          网关状态
    GET  {p}/api/system/ip-whitelist     IP 白名单
    POST {p}/api/system/ip-whitelist     增删白名单（仅超管）
"""
import os
import re
import json
import time
import hmac
import secrets
import threading
from functools import wraps
from datetime import datetime

from flask import request, jsonify, g, Response

from admin import schema, gateway, tokens, rbac, credentials, audit

try:
    import security as security_module
except Exception:      # noqa: BLE001
    security_module = None


# ============================================================
# 内部工具
# ============================================================
def _ip(req=None):
    req = req or request
    return gateway._client_ip(req)


def _ua(req=None):
    req = req or request
    return (req.headers.get("User-Agent") or "")[:200]


def _rid(req=None):
    req = req or request
    return req.headers.get("X-Request-Id", "")[:64] or secrets.token_hex(8)


def _allowed_users():
    """
    允许登录的管理员白名单（逗号分隔，环境变量 ADMIN_ALLOWED_USERS）。

    ★ 为什么不靠「库里只有一个账号」来保证唯一入口：
      库里随时可能被 `create-admin` 或后台接口加人，靠数量是**偶然**而不是**约束**。
      这里显式列白名单，只要名单里没有的账号，连密码都不给验机会。
      留空 = 不限制（保持向后兼容，不影响既有部署）。
    """
    raw = (os.getenv("ADMIN_ALLOWED_USERS") or "").strip()
    if not raw:
        return None
    return {u.strip() for u in raw.split(",") if u.strip()}


def _body():
    """安全地解析 JSON body（不让异常冒到 Flask 默认处理器）。"""
    try:
        data = json.loads(request.data or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:      # noqa: BLE001
        return {}


def _err(msg, code=400, **extra):
    payload = {"code": code, "msg": msg}
    payload.update(extra)
    return jsonify(payload), code


def _ok(data=None, **extra):
    payload = {"code": 200, "data": data if data is not None else {}}
    payload.update(extra)
    return jsonify(payload), 200


# ============================================================
# 鉴权装饰器
# ============================================================
def require_admin_auth(fn):
    """
    装饰器：校验管理员 Access Token。

    ★ 每次请求都查一次 admin 表 —— 因为账号状态（禁用/锁定）
      必须**立即**生效，不能等 Access Token 自然过期。
      （15 分钟的窗口期内被禁用的账号仍能操作，是不可接受的风险。）
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        header = request.headers.get("Authorization", "") or ""
        if not header.startswith("Bearer "):
            return _err("缺少管理员令牌", 401)
        token = header[7:].strip()
        try:
            payload = tokens.decode(token, expected_type=tokens.TYPE_ACCESS)
        except tokens.TokenError as exc:
            return _err(exc.message, 401, reason=exc.code)

        admin_id = int(payload["sub"])
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在或已删除", 401)
        if row["status"] == "disabled":
            return _err("账号已被禁用，请联系超级管理员", 403)
        if row["status"] == "pending":
            return _err("账号尚未完成初始化", 403)

        locked, remain, _ = credentials.is_locked(row)
        if locked:
            return _err("账号处于锁定状态，剩余 %d 秒" % remain, 423)

        # ★ 令牌版本号校验：改密码/重置密码/禁用账号后版本号 +1，
        #   此前签发的所有 Access Token 立即作废（不等到期）。
        if int(payload.get("tv") or 1) != int(row.get("token_version") or 1):
            return _err("令牌已失效，请重新登录", 401)

        roles = [r["code"] for r in rbac.get_roles(admin_id)]
        g.admin_ctx = {
            "id": admin_id,
            "username": row["username"],
            "real_name": row["real_name"],
            "role": (roles[0] if roles else ""),
            "roles": roles,
            "is_super": rbac.ROLE_SUPER_ADMIN in roles,
            "permissions": payload.get("perms") or [],
        }
        return fn(*args, **kwargs)
    return wrapper


def _gate(fn):
    """装饰器：叠加网关校验（隐形路径 + 二次密钥 + IP 白名单）。"""
    return gateway.require_gate(fn)


def _rate_limit(group, limit=None):
    """装饰器：复用 security 模块的限流（若已加载）。"""
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if security_module is not None:
                try:
                    ok, msg, retry = security_module.ratelimit.check_limit(
                        group, user_id=None)
                    if not ok:
                        resp = _err("请求过于频繁，请稍后再试", 429)
                        resp[0].headers["Retry-After"] = str(retry)
                        return resp
                except Exception:   # noqa: BLE001
                    pass
            return fn(*args, **kwargs)
        return wrapper
    return decorator


# ============================================================
# 注册
# ============================================================
def register(app):
    """把管理端接口挂到 Flask app。"""
    schema.bootstrap()

    p = gateway.PATH_PREFIX

    # ============================================================
    # 统一 404 响应
    # ============================================================
    # ★ 为什么要接管 404：
    #   路径不存在时 Flask 默认返回 HTML 错误页，
    #   而「路径对但密钥错」返回 JSON —— 攻击者能靠**响应格式差异**
    #   枚举出管理后台的真实路径，隐形入口就白做了。
    #   所以：管理端相关的任何 404 都返回与网关失败**完全相同**的 JSON。
    #
    # ★ 但「接管」不等于「全部接管」：这个 handler 是**全局**注册的（Flask 只能有一个），
    #   早先它连 /api/* 的 404 也一起盖成了「资源不存在」，导致 server.py 里那份
    #   可诊断的文案从未生效。判定逻辑现在统一在 http_errors.py，两边同源，避免再飘。
    @app.errorhandler(404)
    def _admin_404(_e):
        from http_errors import response as _404_response
        return _404_response(request.path)

    # ============================================================
    # 健康检查
    # ============================================================
    @app.route(p + "/api/health", methods=["GET"])
    @_gate
    def admin_health():
        return _ok({
            "ok": True,
            "time": datetime.now().isoformat(timespec="seconds"),
            "admins": schema.table_count("admin"),
            "auditLogs": schema.table_count("admin_audit_log"),
            "activeSessions": tokens.count_active(),
            "hashAlgorithm": credentials.kdf_info()["algorithm"],
        })

    # ============================================================
    # 登录
    # ============================================================
    @app.route(p + "/api/login", methods=["POST"])
    @_gate
    @_rate_limit("admin_login")
    def admin_login():
        """
        管理员登录（第一阶段：账号密码）。

        ★ 若账号启用了 MFA，**不返回令牌**，只返回一个短效的
          challenge ticket —— 正确性由第二阶段验证。
          这样密码泄露者拿不到任何可用令牌。
        """
        data = _body()
        username = (data.get("username") or "").strip()
        password = data.get("password") or ""
        ip = _ip()
        ua = _ua()

        if not username or not password:
            return _err("请输入账号和密码", 400)

        # ★ 单账号锁定：白名单外的账号直接按「账号或密码错误」处理。
        #   连 bcrypt 都不跑会让响应明显变快 → 可被用来判断「这个账号存不存在/被禁」，
        #   所以照样跑一次 dummy_verify 拉平耗时，并记一条 fail 审计。
        allowed = _allowed_users()
        if allowed is not None and username not in allowed:
            credentials.dummy_verify()
            credentials.record_attempt(username, ip, False, "not_allowed", ua)
            audit.log("admin.login.fail", result=audit.RESULT_DENIED,
                      error_code="not_allowed", target_type="admin",
                      target_name=username, ip=ip, user_agent=ua)
            return _err("账号或密码错误", 401)

        # IP 级限流：防止用一个 IP 批量试不同账号
        if credentials.ip_is_rate_limited(ip):
            audit.log("admin.login.fail", result=audit.RESULT_DENIED,
                      error_code="ip_rate_limited", target_type="admin",
                      target_name=username, ip=ip, user_agent=ua)
            return _err("当前 IP 登录失败次数过多，请稍后再试", 429)

        row = rbac.get_admin_by_username(username)

        # 账号不存在 → 也做一次假校验，让响应时间与「密码错误」一致
        if not row:
            credentials.dummy_verify()
            credentials.record_attempt(username, ip, False, "no_such_user", ua)
            audit.log("admin.login.fail", result=audit.RESULT_FAILURE,
                      error_code="no_such_user", target_type="admin",
                      target_name=username, ip=ip, user_agent=ua,
                      severity=audit.SEVERITY_HIGH)
            return _err("账号或密码错误", 401)

        # 状态检查
        if row["status"] == "disabled":
            credentials.record_attempt(username, ip, False, "disabled", ua)
            audit.log("admin.login.fail", result=audit.RESULT_DENIED,
                      error_code="account_disabled", actor_id=row["id"],
                      actor_name=row["real_name"], target_type="admin",
                      target_id=row["id"], target_name=username,
                      ip=ip, user_agent=ua)
            return _err("账号已被禁用，请联系超级管理员", 403)

        locked, remain, _ = credentials.is_locked(row)
        if locked:
            credentials.record_attempt(username, ip, False, "locked", ua)
            audit.log("admin.login.locked", result=audit.RESULT_DENIED,
                      error_code="account_locked", actor_id=row["id"],
                      actor_name=row["real_name"], target_type="admin",
                      target_id=row["id"], target_name=username,
                      ip=ip, user_agent=ua)
            return _err("账号已锁定，请 %d 秒后重试" % remain, 423)

        # 密码校验
        ok, need_upgrade = credentials.verify_password(password, row["password_hash"])
        if not ok:
            now_locked, remain = credentials.register_failure(row)
            credentials.record_attempt(username, ip, False, "bad_password", ua)
            audit.log("admin.login.fail", result=audit.RESULT_FAILURE,
                      error_code="bad_password", actor_id=row["id"],
                      actor_name=row["real_name"], target_type="admin",
                      target_id=row["id"], target_name=username,
                      ip=ip, user_agent=ua, severity=audit.SEVERITY_HIGH)
            if now_locked:
                return _err("密码错误次数过多，账号已锁定 %d 分钟"
                            % credentials.LOCK_MINUTES, 423)
            return _err("账号或密码错误", 401)

        # 密码哈希需要升级 → 顺手升级
        if need_upgrade:
            try:
                new_hash = credentials.hash_password(password)
                conn = schema.get_conn()
                with schema._write_lock:
                    conn.execute(
                        "UPDATE admin SET password_hash=?, updated_at=? WHERE id=?",
                        (new_hash, schema._now(), row["id"]))
                    conn.commit()
            except Exception:   # noqa: BLE001
                pass

        credentials.reset_failures(row["id"])

        # ---- MFA 分支 ----
        mfa_row = _get_mfa(row["id"])
        mfa_enabled = bool(mfa_row and mfa_row["enabled"])
        mfa_required = bool(row["mfa_required"]) or mfa_enabled

        if mfa_required:
            ticket = _issue_mfa_ticket(row["id"])
            audit.log("admin.login", actor_id=row["id"],
                      actor_name=row["real_name"], target_type="admin",
                      target_id=row["id"], target_name=username,
                      ip=ip, user_agent=ua, detail={"stage": "mfa_required"})
            return _ok({
                "stage": "mfa",
                "ticket": ticket,
                "mfaType": "totp",
                "expiresIn": 300,
                "message": "请输入动态验证码完成二次验证",
            })

        return _complete_login(row, ip, ua, remember=bool(data.get("remember")))

    @app.route(p + "/api/login/mfa", methods=["POST"])
    @_gate
    @_rate_limit("admin_login")
    def admin_login_mfa():
        """登录第二阶段：提交 TOTP / 恢复码，换取令牌。"""
        data = _body()
        ticket = (data.get("ticket") or "").strip()
        code = (data.get("code") or "").strip()
        ip = _ip()
        ua = _ua()

        info = _peek_mfa_ticket(ticket)
        if not info:
            return _err("验证会话已失效，请重新登录", 401)
        if info["exp"] < time.time():
            _consume_mfa_ticket(ticket)
            return _err("验证会话已过期，请重新登录", 401)
        # ★ 失败次数限制：防止拿票据暴力猜 6 位码（100万种可能）
        if info["fails"] >= MFA_MAX_FAILS:
            _consume_mfa_ticket(ticket)
            audit.log("admin.mfa.fail", result=audit.RESULT_DENIED,
                      error_code="too_many_mfa_fails", actor_id=info["admin_id"],
                      target_type="admin", target_id=info["admin_id"],
                      ip=ip, user_agent=ua, severity=audit.SEVERITY_CRITICAL)
            return _err("验证码错误次数过多，请重新登录", 429)

        row = rbac.get_admin(info["admin_id"])
        if not row or row["status"] != "active":
            _consume_mfa_ticket(ticket)
            return _err("账号不可用", 403)

        mfa_row = _get_mfa(row["id"])
        secret = credentials.decrypt_secret(mfa_row["secret_enc"]) if mfa_row else ""

        passed = False
        used_recovery = False
        if secret and credentials.verify_totp(secret, code):
            passed = True
        elif code and credentials.consume_recovery_code(row["id"], code):
            passed = True
            used_recovery = True

        if not passed:
            # ★ 失败不消费票据（允许重试），但累加失败次数
            _mark_mfa_ticket_failed(ticket)
            credentials.record_attempt(row["username"], ip, False, "bad_mfa", ua)
            audit.log("admin.mfa.fail", result=audit.RESULT_FAILURE,
                      error_code="bad_mfa", actor_id=row["id"],
                      actor_name=row["real_name"], target_type="admin",
                      target_id=row["id"], target_name=row["username"],
                      ip=ip, user_agent=ua, severity=audit.SEVERITY_HIGH)
            return _err("验证码不正确", 401)

        # ★ 验证通过 → 消费票据（一次性）
        _consume_mfa_ticket(ticket)
        audit.log("admin.mfa.verify", actor_id=row["id"],
                  actor_name=row["real_name"], target_type="admin",
                  target_id=row["id"], target_name=row["username"],
                  ip=ip, user_agent=ua,
                  detail={"recovery": used_recovery})
        return _complete_login(row, ip, ua, remember=bool(data.get("remember")))

    # ============================================================
    # 令牌
    # ============================================================
    @app.route(p + "/api/refresh", methods=["POST"])
    @_gate
    def admin_refresh():
        """刷新令牌（轮换式）。旧令牌立即作废；重放则吊销全部会话。"""
        token = request.cookies.get(tokens.COOKIE_NAME, "")
        if not token:
            return _err("缺少刷新令牌", 401)
        rec = tokens.find_by_token(token)
        if not rec:
            return _err("刷新令牌无效", 401)

        if rec.get("revoked_at"):
            # ★ 已吊销的令牌又被使用 → 令牌被盗 → 吊销该管理员全部会话
            tokens.revoke_all_for_admin(rec["admin_id"], "token_reuse_detected")
            audit.log("admin.token.reuse", result=audit.RESULT_DENIED,
                      error_code="token_reuse_detected", actor_id=rec["admin_id"],
                      target_type="admin_refresh_token", target_id=rec["jti"],
                      ip=_ip(), user_agent=_ua(),
                      severity=audit.SEVERITY_CRITICAL)
            return _err("检测到令牌异常，已下线全部会话，请重新登录", 401)

        if rec["expires_at"] <= schema._now():
            return _err("刷新令牌已过期，请重新登录", 401)

        row = rbac.get_admin(rec["admin_id"])
        if not row or row["status"] != "active":
            tokens.revoke_all_for_admin(rec["admin_id"], "account_not_active")
            return _err("账号不可用", 403)

        # 轮换：吊销旧的，签发新的
        tokens.revoke_by_token(token, rec["admin_id"], "rotated")
        new_token = tokens.make_refresh_token()
        ttl = tokens.REFRESH_TTL
        tokens.issue_refresh_token(rec["admin_id"], new_token,
                                   device_id=rec.get("device_id", ""),
                                   ttl_seconds=ttl, user_agent=_ua(), ip=_ip())

        perms = rbac.get_effective_permissions(rec["admin_id"])
        roles = [r["code"] for r in rbac.get_roles(rec["admin_id"])]
        access = tokens.make_access_token(
            rec["admin_id"], row["username"], roles[0] if roles else "", perms,
            token_version=int(row.get("token_version") or 1))

        audit.log("admin.token.refresh", actor_id=rec["admin_id"],
                  actor_name=row["real_name"], target_type="admin",
                  target_id=rec["admin_id"], target_name=row["username"],
                  ip=_ip(), user_agent=_ua())

        resp = _ok({
            "accessToken": access,
            "expiresIn": tokens.ACCESS_TTL,
            "tokenType": "Bearer",
        })
        tokens.set_refresh_cookie(resp[0], new_token, max_age=ttl)
        return resp

    @app.route(p + "/api/logout", methods=["POST"])
    @_gate
    def admin_logout():
        """注销当前会话。"""
        token = request.cookies.get(tokens.COOKIE_NAME, "")
        ctx = getattr(g, "admin_ctx", None)
        admin_id = ctx["id"] if ctx else None
        if token:
            tokens.revoke_by_token(token, admin_id, "logout")
        audit.log("admin.logout", actor_id=admin_id,
                  actor_name=ctx["real_name"] if ctx else "",
                  actor_role=ctx["role"] if ctx else "",
                  target_type="admin", target_id=admin_id,
                  ip=_ip(), user_agent=_ua())
        resp = _ok({"message": "已注销"})
        tokens.clear_refresh_cookie(resp[0])
        return resp

    @app.route(p + "/api/logout-all", methods=["POST"])
    @_gate
    @require_admin_auth
    def admin_logout_all():
        """下线全部会话（含其他设备）。"""
        ctx = g.admin_ctx
        n = tokens.revoke_all_for_admin(ctx["id"], "logout_all", ctx["id"])
        audit.log("admin.logout_all", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=ctx["id"],
                  target_name=ctx["username"], ip=_ip(), user_agent=_ua(),
                  detail={"revoked": n}, severity=audit.SEVERITY_HIGH)
        resp = _ok({"revoked": n, "message": "已下线全部会话"})
        tokens.clear_refresh_cookie(resp[0])
        return resp

    @app.route(p + "/api/me", methods=["GET"])
    @_gate
    @require_admin_auth
    def admin_me():
        ctx = g.admin_ctx
        row = rbac.get_admin(ctx["id"])
        row.pop("password_hash", None)
        row["roles"] = rbac.get_roles(ctx["id"])
        row["permissions"] = rbac.get_effective_permissions(ctx["id"])
        return _ok(row)

    @app.route(p + "/api/sessions", methods=["GET"])
    @_gate
    @require_admin_auth
    def admin_sessions():
        ctx = g.admin_ctx
        if ctx["is_super"]:
            items = tokens.list_active_sessions()
        else:
            items = tokens.list_active_sessions(ctx["id"])
        # 不返回 token_hash
        for it in items:
            it.pop("token_hash", None)
        return _ok({"sessions": items, "total": len(items)})

    # ============================================================
    # 密码
    # ============================================================
    @app.route(p + "/api/change-password", methods=["POST"])
    @_gate
    @require_admin_auth
    def admin_change_password():
        """修改本人密码。改完必须吊销全部会话（防会话劫持残留）。"""
        ctx = g.admin_ctx
        data = _body()
        old = data.get("oldPassword") or ""
        new = data.get("newPassword") or ""

        row = rbac.get_admin(ctx["id"])
        ok, _ = credentials.verify_password(old, row["password_hash"])
        if not ok:
            audit.log("admin.change_password", result=audit.RESULT_FAILURE,
                      error_code="bad_old_password", actor_id=ctx["id"],
                      actor_name=ctx["real_name"], target_type="admin",
                      target_id=ctx["id"], ip=_ip(), user_agent=_ua(),
                      severity=audit.SEVERITY_HIGH)
            return _err("原密码不正确", 400)

        passed, errors = credentials.check_password_strength(
            new, username=ctx["username"], real_name=ctx["real_name"])
        if not passed:
            return _err("；".join(errors), 400)

        new_hash = credentials.hash_password(new)
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "UPDATE admin SET password_hash=?, password_changed_at=?, "
                "token_version=token_version+1, updated_at=? WHERE id=?",
                (new_hash, schema._now(), schema._now(), ctx["id"]))
            conn.commit()
        # ★ 改密码后吊销全部会话 —— 别人可能已经拿到当前令牌
        n = tokens.revoke_all_for_admin(ctx["id"], "password_changed", ctx["id"])

        audit.log("admin.change_password", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=ctx["id"],
                  target_name=ctx["username"], ip=_ip(), user_agent=_ua(),
                  detail={"sessionsRevoked": n}, severity=audit.SEVERITY_HIGH)

        resp = _ok({"message": "密码已修改，请重新登录", "sessionsRevoked": n})
        tokens.clear_refresh_cookie(resp[0])
        return resp

    # ============================================================
    # MFA
    # ============================================================
    @app.route(p + "/api/mfa/setup", methods=["GET"])
    @_gate
    @require_admin_auth
    def admin_mfa_setup():
        """获取 MFA 绑定信息（密钥 + otpauth URI）。"""
        ctx = g.admin_ctx
        row = _get_mfa(ctx["id"])
        if row and row["enabled"]:
            return _ok({
                "enabled": True,
                "message": "MFA 已启用，如需重新绑定请先关闭",
            })
        secret = credentials.generate_totp_secret()
        _store_mfa(ctx["id"], secret, enabled=False)
        plains, hashes = credentials.generate_recovery_codes(8)
        _set_recovery_hashes(ctx["id"], hashes)
        return _ok({
            "enabled": False,
            "secret": secret,
            "otpauthUri": credentials.build_otpauth_uri(secret, ctx["username"]),
            "recoveryCodes": plains,      # ★ 只在此刻明文返回一次
            "message": "请用验证器 App 扫码并保存恢复码",
        })

    @app.route(p + "/api/mfa/enable", methods=["POST"])
    @_gate
    @require_admin_auth
    def admin_mfa_enable():
        """确认 TOTP 码后启用 MFA。"""
        ctx = g.admin_ctx
        data = _body()
        code = (data.get("code") or "").strip()
        row = _get_mfa(ctx["id"])
        if not row:
            return _err("请先获取 MFA 绑定信息", 400)
        secret = credentials.decrypt_secret(row["secret_enc"])
        if not credentials.verify_totp(secret, code):
            audit.log("admin.mfa.enable", result=audit.RESULT_FAILURE,
                      error_code="bad_code", actor_id=ctx["id"],
                      actor_name=ctx["real_name"], target_type="admin",
                      target_id=ctx["id"], ip=_ip(), user_agent=_ua())
            return _err("验证码不正确", 400)
        _set_mfa_enabled(ctx["id"], True)
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute("UPDATE admin SET mfa_enabled=1, updated_at=? WHERE id=?",
                         (schema._now(), ctx["id"]))
            conn.commit()
        audit.log("admin.mfa.enable", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=ctx["id"],
                  target_name=ctx["username"], ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)
        return _ok({"enabled": True, "message": "MFA 已启用"})

    @app.route(p + "/api/mfa/disable", methods=["POST"])
    @_gate
    @require_admin_auth
    def admin_mfa_disable():
        """
        关闭 MFA。

        ★ 策略：超管**不能**关闭自己的 MFA（防止绕过二次验证）。
          普通管理员关闭自己的 MFA 需要重新验证密码。
        """
        ctx = g.admin_ctx
        data = _body()
        if ctx["is_super"]:
            return _err("超级管理员不可关闭 MFA（防止绕过二次验证）", 403)
        password = data.get("password") or ""
        row = rbac.get_admin(ctx["id"])
        ok, _ = credentials.verify_password(password, row["password_hash"])
        if not ok:
            audit.log("admin.mfa.disable", result=audit.RESULT_FAILURE,
                      error_code="bad_password", actor_id=ctx["id"],
                      actor_name=ctx["real_name"], target_type="admin",
                      target_id=ctx["id"], ip=_ip(), user_agent=_ua())
            return _err("密码不正确", 400)
        _set_mfa_enabled(ctx["id"], False)
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute("UPDATE admin SET mfa_enabled=0, updated_at=? WHERE id=?",
                         (schema._now(), ctx["id"]))
            conn.commit()
        audit.log("admin.mfa.disable", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=ctx["id"],
                  target_name=ctx["username"], ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_CRITICAL)
        return _ok({"enabled": False, "message": "MFA 已关闭"})

    # ============================================================
    # 账号管理
    # ============================================================
    @app.route(p + "/api/admins", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("admin:read")
    def admin_list():
        """管理员列表（分页）。"""
        status = request.args.get("status")
        keyword = request.args.get("keyword")
        limit = min(int(request.args.get("limit", 50)), 200)
        offset = int(request.args.get("offset", 0))
        items = rbac.list_admins(status=status, keyword=keyword,
                                 limit=limit, offset=offset)
        return _ok({"admins": items, "limit": limit, "offset": offset})

    @app.route(p + "/api/admins", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_create():
        """
        创建管理员（**仅超管**）。

        ★ 无自助注册 —— 普通用户接口无法创建管理账号。
        ★ 一人一号：username / email / employee_no 三者查重。
        """
        ctx = g.admin_ctx
        data = _body()
        username = (data.get("username") or "").strip()
        real_name = (data.get("realName") or "").strip()
        email = (data.get("email") or "").strip().lower()
        phone = (data.get("phone") or "").strip()
        employee_no = (data.get("employeeNo") or "").strip()
        role_codes = data.get("roles") or ["biz_admin"]
        remark = (data.get("remark") or "").strip()

        # 校验
        errors = []
        if not username or not re_username(username):
            errors.append("账号名不合法（4-32位，字母开头，可含数字下划线点）")
        if not real_name:
            errors.append("真实姓名不能为空")
        if not email or "@" not in email:
            errors.append("邮箱格式不正确")
        if errors:
            return _err("；".join(errors), 400)

        if schema.admin_exists(username=username):
            return _err("该账号名已被占用", 409)
        if schema.admin_exists(email=email):
            return _err("该邮箱已被占用", 409)
        if employee_no:
            row = schema.get_conn().execute(
                "SELECT id FROM admin WHERE employee_no=?", (employee_no,)).fetchone()
            if row:
                return _err("该工号/学号已被占用", 409)

        # 角色校验
        role_ids, role_err = _resolve_roles(role_codes)
        if role_err:
            return _err(role_err, 400)

        # 密码：超管可指定，否则生成随机初始密码
        password = data.get("password") or ""
        if password:
            passed, perrs = credentials.check_password_strength(
                password, username=username, real_name=real_name)
            if not passed:
                return _err("；".join(perrs), 400)
        else:
            password = credentials.generate_password(16)

        pwd_hash = credentials.hash_password(password)
        now = schema._now()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT INTO admin (username, real_name, email, phone, "
                "employee_no, password_hash, status, mfa_required, created_by, "
                " created_at, updated_at, remark) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (username, real_name, email, phone, employee_no, pwd_hash,
                 "active", 1 if "super_admin" in role_codes else 0,
                 ctx["id"], now, now, remark))
            admin_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            for rid in role_ids:
                conn.execute(
                    "INSERT OR IGNORE INTO admin_role "
                    "(admin_id, role_id, granted_by, granted_at) VALUES (?,?,?,?)",
                    (admin_id, rid, ctx["id"], now))
            conn.commit()

        audit.log("admin.create", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=username,
                  detail={"realName": real_name, "email": email,
                          "roles": role_codes},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)

        return _ok({
            "id": admin_id,
            "username": username,
            "roles": role_codes,
            "initialPassword": password,   # ★ 只在创建时返回一次
            "message": "账号已创建，请将初始密码通过安全渠道交给本人并要求立即修改",
        })

    @app.route(p + "/api/admins/<int:admin_id>", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("admin:read")
    def admin_detail(admin_id):
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        row.pop("password_hash", None)
        row["roles"] = rbac.get_roles(admin_id)
        row["permissions"] = rbac.get_effective_permissions(admin_id)
        return _ok(row)

    @app.route(p + "/api/admins/<int:admin_id>", methods=["PUT"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_update(admin_id):
        """修改管理员资料与角色。"""
        ctx = g.admin_ctx
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)

        data = _body()
        fields, args = [], []
        for field, col in (("realName", "real_name"), ("phone", "phone"),
                           ("remark", "remark"), ("employeeNo", "employee_no")):
            if field in data:
                fields.append("%s=?" % col)
                args.append((data.get(field) or "").strip())

        email = (data.get("email") or "").strip().lower()
        if email and email != row["email"]:
            if "@" not in email:
                return _err("邮箱格式不正确", 400)
            if schema.admin_exists(email=email):
                return _err("该邮箱已被占用", 409)
            fields.append("email=?")
            args.append(email)

        # 角色变更
        role_codes = data.get("roles")
        if role_codes is not None:
            role_ids, role_err = _resolve_roles(role_codes)
            if role_err:
                return _err(role_err, 400)
            # ★ 不允许把最后一个超管降级 —— 否则系统失去最高权限
            if row["id"] != ctx["id"] and "super_admin" not in role_codes:
                if _is_last_super_admin(row["id"]):
                    return _err("系统必须保留至少一名超级管理员", 400)
            rbac.set_admin_roles(admin_id, role_ids, ctx["id"])

        if fields:
            fields.append("updated_at=?")
            args.append(schema._now())
            args.append(admin_id)
            conn = schema.get_conn()
            with schema._write_lock:
                conn.execute(
                    "UPDATE admin SET %s WHERE id=?" % ",".join(fields), args)
                conn.commit()

        audit.log("admin.update", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"],
                  detail={"fields": [f for f in data.keys() if f != "password"]},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)
        return _ok({"id": admin_id, "message": "已更新"})

    @app.route(p + "/api/admins/<int:admin_id>/password", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_reset_password(admin_id):
        """重置他人密码（仅超管）。重置后强制该账号下线。"""
        ctx = g.admin_ctx
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        data = _body()
        password = data.get("password") or credentials.generate_password(16)
        if not data.get("password"):
            passed, perrs = credentials.check_password_strength(
                password, username=row["username"], real_name=row["real_name"])
            if not passed:
                return _err("；".join(perrs), 400)
        pwd_hash = credentials.hash_password(password)
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "UPDATE admin SET password_hash=?, password_changed_at=?, "
                "failed_attempts=0, locked_until=NULL, "
                "token_version=token_version+1, updated_at=? WHERE id=?",
                (pwd_hash, schema._now(), schema._now(), admin_id))
            conn.commit()
        # ★ 重置密码后强制下线 —— 旧会话可能仍持有有效令牌
        n = tokens.revoke_all_for_admin(admin_id, "password_reset", ctx["id"])

        audit.log("admin.reset_password", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"],
                  detail={"sessionsRevoked": n},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)
        return _ok({
            "id": admin_id,
            "newPassword": password,   # ★ 只返回一次
            "sessionsRevoked": n,
            "message": "密码已重置，该账号全部会话已下线",
        })

    @app.route(p + "/api/admins/<int:admin_id>/disable", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_disable(admin_id):
        """
        禁用账号（**人员流转核心**：离职/停职）。

        ★ 禁用同时吊销全部会话 —— 令牌立刻失效，不等过期。
        """
        ctx = g.admin_ctx
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        if row["id"] == ctx["id"]:
            return _err("不能禁用自己", 400)
        if _is_last_super_admin(admin_id):
            return _err("系统必须保留至少一名超级管理员", 400)

        data = _body()
        reason = (data.get("reason") or "").strip()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "UPDATE admin SET status='disabled', "
                "token_version=token_version+1, updated_at=? WHERE id=?",
                (schema._now(), admin_id))
            conn.commit()
        n = tokens.revoke_all_for_admin(admin_id, "account_disabled", ctx["id"])

        audit.log("admin.disable", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"],
                  detail={"reason": reason, "sessionsRevoked": n},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)
        return _ok({"id": admin_id, "sessionsRevoked": n,
                    "message": "账号已禁用，全部会话已下线"})

    @app.route(p + "/api/admins/<int:admin_id>/enable", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_enable(admin_id):
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "UPDATE admin SET status='active', failed_attempts=0, "
                "locked_until=NULL, updated_at=? WHERE id=?",
                (schema._now(), admin_id))
            conn.commit()
        audit.log("admin.enable", actor_id=g.admin_ctx["id"],
                  actor_name=g.admin_ctx["real_name"],
                  actor_role=g.admin_ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"],
                  ip=_ip(), user_agent=_ua())
        return _ok({"id": admin_id, "message": "账号已启用"})

    @app.route(p + "/api/admins/<int:admin_id>/force-logout", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("admin:force_logout")
    def admin_force_logout(admin_id):
        """强制下线指定管理员的全部会话。"""
        ctx = g.admin_ctx
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        n = tokens.revoke_all_for_admin(admin_id, "forced_by_admin", ctx["id"])
        audit.log("admin.force_logout", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"], detail={"revoked": n},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)
        return _ok({"id": admin_id, "revoked": n, "message": "已强制下线"})

    @app.route(p + "/api/admins/<int:admin_id>/roles", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_set_roles(admin_id):
        """分配角色（仅超管）。"""
        ctx = g.admin_ctx
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        role_codes = _body().get("roles") or []
        role_ids, role_err = _resolve_roles(role_codes)
        if role_err:
            return _err(role_err, 400)
        if "super_admin" not in role_codes and _is_last_super_admin(admin_id):
            return _err("系统必须保留至少一名超级管理员", 400)
        rbac.set_admin_roles(admin_id, role_ids, ctx["id"])
        audit.log("admin.grant_role", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"], detail={"roles": role_codes},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_CRITICAL)
        return _ok({"id": admin_id, "roles": role_codes, "message": "角色已更新"})

    # ============================================================
    # 角色与权限
    # ============================================================
    @app.route(p + "/api/roles", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("role:read")
    def admin_roles():
        return _ok({
            "roles": rbac.list_roles(),
            "permissions": rbac.list_permissions(),
            "matrix": rbac.describe_permission_map(),
        })

    @app.route(p + "/api/roles/<int:role_id>/permissions", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_set_role_permissions(role_id):
        """配置角色权限（仅超管）。"""
        ctx = g.admin_ctx
        role = None
        for r in rbac.list_roles():
            if r["id"] == role_id:
                role = r
                break
        if not role:
            return _err("角色不存在", 404)

        perm_ids = _body().get("permissionIds")
        if perm_ids is None:
            codes = _body().get("permissions")
            if codes is None:
                return _err("缺少 permissionIds 或 permissions", 400)
            perm_map = {p["code"]: p["id"] for p in rbac.list_permissions()}
            perm_ids = [perm_map[c] for c in codes if c in perm_map]
        try:
            perm_ids = [int(x) for x in perm_ids]
        except (TypeError, ValueError):
            return _err("permissionIds 格式错误", 400)

        rbac.set_role_permissions(role_id, perm_ids)
        audit.log("role.set_permission", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="role", target_id=role_id,
                  target_name=role["code"],
                  detail={"permissionCount": len(perm_ids)},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_CRITICAL)
        return _ok({"roleId": role_id, "permissionCount": len(perm_ids),
                    "message": "权限已更新"})

    # ============================================================
    # 审计
    # ============================================================
    @app.route(p + "/api/audit/logs", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("audit:read")
    def admin_audit_logs():
        result = audit.query(
            actor_id=request.args.get("actorId", type=int),
            action=request.args.get("action"),
            severity=request.args.get("severity"),
            result=request.args.get("result"),
            target_type=request.args.get("targetType"),
            keyword=request.args.get("keyword"),
            since=request.args.get("since"),
            until=request.args.get("until"),
            limit=min(request.args.get("limit", 100, type=int), 500),
            offset=request.args.get("offset", 0, type=int),
        )
        return _ok(result)

    @app.route(p + "/api/audit/stats", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("audit:read")
    def admin_audit_stats():
        return _ok(audit.stats())

    @app.route(p + "/api/audit/high-risk", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("audit:read")
    def admin_audit_high_risk():
        days = request.args.get("days", 7, type=int)
        return _ok({"items": audit.high_risk_actions(days=days)})

    @app.route(p + "/api/audit/export", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("audit:export")
    def admin_audit_export():
        """导出审计日志为 CSV。"""
        ctx = g.admin_ctx
        result = audit.query(
            action=request.args.get("action"),
            severity=request.args.get("severity"),
            since=request.args.get("since"),
            until=request.args.get("until"),
            limit=min(request.args.get("limit", 5000, type=int), 20000),
        )
        csv_text = audit.export_csv(result["items"])
        audit.log("audit.export", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin_audit_log",
                  detail={"count": len(result["items"])},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_HIGH)
        return Response(
            "﻿" + csv_text,           # BOM：Excel 打开不乱码
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition":
                     'attachment; filename="admin_audit_%s.csv"'
                     % datetime.now().strftime("%Y%m%d_%H%M%S")})

    # ============================================================
    # 系统
    # ============================================================
    @app.route(p + "/api/system/gateway", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("system:config")
    def admin_gateway_status():
        """网关状态（★ 不返回密钥本体）。"""
        return _ok(gateway.status())

    @app.route(p + "/api/system/ip-whitelist", methods=["GET"])
    @_gate
    @require_admin_auth
    @rbac.require_permission("system:config")
    def admin_ip_list():
        rows = schema.get_conn().execute(
            "SELECT * FROM admin_ip_whitelist ORDER BY id").fetchall()
        return _ok({"items": [dict(r) for r in rows]})

    @app.route(p + "/api/system/ip-whitelist", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_ip_add():
        """新增 IP 白名单条目。"""
        ctx = g.admin_ctx
        data = _body()
        cidr = (data.get("cidr") or "").strip()
        label = (data.get("label") or "").strip()
        if not cidr:
            return _err("cidr 不能为空", 400)
        if not _valid_cidr(cidr):
            return _err("cidr 格式不合法（应为 IP 或 CIDR，如 10.0.0.0/8）", 400)
        try:
            conn = schema.get_conn()
            with schema._write_lock:
                conn.execute(
                    "INSERT INTO admin_ip_whitelist "
                    "(cidr, label, enabled, created_by, created_at) "
                    "VALUES (?,?,1,?,?)",
                    (cidr, label, ctx["id"], schema._now()))
                conn.commit()
        except Exception as exc:      # noqa: BLE001
            if "UNIQUE" in str(exc):
                return _err("该网段已存在", 409)
            raise
        audit.log("system.ip_whitelist", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin_ip_whitelist", target_name=cidr,
                  detail={"action": "add", "label": label},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_CRITICAL)
        return _ok({"cidr": cidr, "message": "已添加"})

    @app.route(p + "/api/system/ip-whitelist/<int:row_id>", methods=["DELETE"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_ip_remove(row_id):
        """删除 IP 白名单条目。"""
        ctx = g.admin_ctx
        row = schema.get_conn().execute(
            "SELECT * FROM admin_ip_whitelist WHERE id=?", (row_id,)).fetchone()
        if not row:
            return _err("条目不存在", 404)
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute("DELETE FROM admin_ip_whitelist WHERE id=?", (row_id,))
            conn.commit()
        audit.log("system.ip_whitelist", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin_ip_whitelist", target_id=row_id,
                  target_name=row["cidr"], detail={"action": "remove"},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_CRITICAL)
        return _ok({"message": "已删除"})

    # ============================================================
    # 人员流转：离职注销
    # ============================================================
    @app.route(p + "/api/admins/<int:admin_id>/offboard", methods=["POST"])
    @_gate
    @require_admin_auth
    @rbac.require_super_admin
    def admin_offboard(admin_id):
        """
        **人员流转：成员退出/离职一键处理**。

        一次调用完成：禁用账号 + 吊销全部会话 + 解除角色授权 +
        记录审计（含离职原因）。账号行保留 —— 因为审计日志要能查到「谁离过职」，
        物理删除会破坏审计链的完整性。
        """
        ctx = g.admin_ctx
        row = rbac.get_admin(admin_id)
        if not row:
            return _err("账号不存在", 404)
        if row["id"] == ctx["id"]:
            return _err("不能对自己执行离职流程", 400)
        if _is_last_super_admin(admin_id):
            return _err("系统必须保留至少一名超级管理员", 400)

        data = _body()
        reason = (data.get("reason") or "成员离职/退出").strip()

        # 1) 禁用
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "UPDATE admin SET status='disabled', failed_attempts=0, "
                "locked_until=NULL, token_version=token_version+1, "
                "updated_at=? WHERE id=?",
                (schema._now(), admin_id))
            conn.commit()
        # 2) 吊销全部会话（令牌立即失效）
        n = tokens.revoke_all_for_admin(admin_id, "offboarded", ctx["id"])
        # 3) 解除角色
        rbac.set_admin_roles(admin_id, [], ctx["id"])
        # 4) 关闭 MFA
        _set_mfa_enabled(admin_id, False)

        audit.log("admin.disable", actor_id=ctx["id"],
                  actor_name=ctx["real_name"], actor_role=ctx["role"],
                  target_type="admin", target_id=admin_id,
                  target_name=row["username"],
                  detail={"offboard": True, "reason": reason,
                          "sessionsRevoked": n, "rolesRevoked": True},
                  ip=_ip(), user_agent=_ua(),
                  severity=audit.SEVERITY_CRITICAL)
        return _ok({
            "id": admin_id,
            "sessionsRevoked": n,
            "message": "离职流程已完成：账号已禁用、全部会话已下线、角色已解除",
        })

    return app


# ============================================================
# 内部辅助函数
# ============================================================
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._]{3,31}$")


def re_username(name):
    """账号名合法性：字母开头，4-32 位。"""
    return bool(_USERNAME_RE.match(name or ""))


def _valid_cidr(text):
    import ipaddress
    try:
        if "/" in text:
            ipaddress.ip_network(text, strict=False)
        else:
            ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def _resolve_roles(role_codes):
    """
    把角色码列表解析为角色 id 列表。

    返回 (role_ids, error_message)。error 非空表示失败。
    """
    if not isinstance(role_codes, list):
        return [], "roles 必须是数组"
    valid = {r["code"]: r["id"] for r in rbac.list_roles()}
    ids = []
    for code in role_codes:
        code = (str(code)).strip()
        if code not in valid:
            return [], "未知角色：%s" % code
        ids.append(valid[code])
    if not ids:
        return [], "至少需要一个角色"
    return ids, ""


def _is_last_super_admin(admin_id):
    """判断是否会把系统搞成「零个超管」。"""
    supers = schema.get_conn().execute(
        "SELECT a.id FROM admin a JOIN admin_role ar ON ar.admin_id = a.id "
        "JOIN role r ON r.id = ar.role_id "
        "WHERE r.code='super_admin' AND a.status='active'").fetchall()
    return len(supers) <= 1 and any(s["id"] == admin_id for s in supers)


def _get_mfa(admin_id):
    row = schema.get_conn().execute(
        "SELECT * FROM admin_mfa_secret WHERE admin_id=?",
        (int(admin_id),)).fetchone()
    return dict(row) if row else None


def _store_mfa(admin_id, secret, enabled=False):
    now = schema._now()
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "INSERT OR REPLACE INTO admin_mfa_secret "
            "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (int(admin_id), credentials.encrypt_secret(secret), "[]",
             1 if enabled else 0, now, now))
        conn.commit()


def _set_mfa_enabled(admin_id, enabled):
    now = schema._now()
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "INSERT OR IGNORE INTO admin_mfa_secret "
            "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (int(admin_id), credentials.encrypt_secret(
                credentials.generate_totp_secret()), "[]",
             1 if enabled else 0, now, now))
        conn.execute(
            "UPDATE admin_mfa_secret SET enabled=?, updated_at=? WHERE admin_id=?",
            (1 if enabled else 0, now, int(admin_id)))
        conn.commit()


def _set_recovery_hashes(admin_id, hashes):
    """设置恢复码哈希（upsert —— 记录不存在时先建）。"""
    import json as _json
    now = schema._now()
    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "INSERT OR IGNORE INTO admin_mfa_secret "
            "(admin_id, secret_enc, recovery_hashes, enabled, created_at, updated_at) "
            "VALUES (?,?,?,0,?,?)",
            (int(admin_id), credentials.encrypt_secret(
                credentials.generate_totp_secret()), "[]", now, now))
        conn.execute(
            "UPDATE admin_mfa_secret SET recovery_hashes=?, updated_at=? "
            "WHERE admin_id=?",
            (_json.dumps(hashes), now, int(admin_id)))
        conn.commit()


# ---- MFA challenge ticket（短期凭证，用于登录第二阶段）----
# ★ 三态设计：
#     _peek_mfa_ticket       只看不删 —— 验证失败时票据要保留，允许用户重试
#     _mark_mfa_ticket_failed 累加失败次数（防暴力猜 6 位码）
#     _consume_mfa_ticket    真正销毁 —— 验证通过或票据作废时
_MFA_TICKETS = {}
_mfa_lock = threading.Lock()
MFA_MAX_FAILS = 5


def _issue_mfa_ticket(admin_id, ttl=300):
    """签发 MFA 挑战票据（5 分钟内有效）。"""
    ticket = secrets.token_urlsafe(24)
    with _mfa_lock:
        _MFA_TICKETS[ticket] = {"admin_id": int(admin_id),
                                "exp": time.time() + ttl,
                                "fails": 0}
        # 顺手清理过期票据
        now = time.time()
        for k in [k for k, v in _MFA_TICKETS.items() if v["exp"] < now]:
            _MFA_TICKETS.pop(k, None)
    return ticket


def _peek_mfa_ticket(ticket):
    """查看票据（不消费）。"""
    with _mfa_lock:
        return _MFA_TICKETS.get(ticket)


def _mark_mfa_ticket_failed(ticket):
    """标记一次失败（票据保留，可重试）。"""
    with _mfa_lock:
        info = _MFA_TICKETS.get(ticket)
        if info:
            info["fails"] = info.get("fails", 0) + 1


def _consume_mfa_ticket(ticket):
    """消费票据（销毁，一次性）。"""
    with _mfa_lock:
        return _MFA_TICKETS.pop(ticket, None)


def _complete_login(row, ip, ua, remember=False):
    """登录成功后的统一处理：签发令牌 + 记录审计。"""
    admin_id = row["id"]
    roles = [r["code"] for r in rbac.get_roles(admin_id)]
    perms = rbac.get_effective_permissions(admin_id)

    access = tokens.make_access_token(
        admin_id, row["username"], roles[0] if roles else "", perms,
        token_version=int(row.get("token_version") or 1))

    refresh = tokens.make_refresh_token()
    ttl = tokens.REFRESH_TTL_REMEMBER if remember else tokens.REFRESH_TTL
    device_id = secrets.token_hex(8)
    tokens.issue_refresh_token(admin_id, refresh, device_id=device_id,
                               ttl_seconds=ttl, user_agent=ua, ip=ip)

    conn = schema.get_conn()
    with schema._write_lock:
        conn.execute(
            "UPDATE admin SET last_login_at=?, last_login_ip=?, updated_at=? "
            "WHERE id=?", (schema._now(), ip, schema._now(), admin_id))
        conn.commit()

    credentials.record_attempt(row["username"], ip, True, "", ua)
    audit.log("admin.login", actor_id=admin_id, actor_name=row["real_name"],
              actor_role=roles[0] if roles else "",
              target_type="admin", target_id=admin_id,
              target_name=row["username"], ip=ip, user_agent=ua,
              detail={"deviceId": device_id, "remember": remember})

    resp = _ok({
        "accessToken": access,
        "expiresIn": tokens.ACCESS_TTL,
        "tokenType": "Bearer",
        "username": row["username"],
        "realName": row["real_name"],
        "roles": roles,
        "permissions": perms,
        "isSuper": rbac.ROLE_SUPER_ADMIN in roles,
    })
    tokens.set_refresh_cookie(resp[0], refresh, max_age=ttl)
    return resp
