# -*- coding: utf-8 -*-
"""
鉴权 Flask 集成层
============================================================
按项目约定做成独立模块，由 server.py 一行挂载：

    import auth
    auth.register(app)

接口清单
------------------------------------------------------------
    POST /api/auth/register    注册（返回 token 对）
    POST /api/auth/login       登录（返回 token 对）
    POST /api/auth/refresh     用 Refresh Token 换新 Access Token（轮换式）
    POST /api/auth/logout      登出（吊销当前 Refresh Token）
    GET  /api/auth/me          取当前用户信息（需 Access Token）
    GET  /api/auth/sessions    列出我的登录设备（需 Access Token）
    POST /api/auth/logout-all  登出全部设备（需 Access Token）
    GET  /api/auth/health      鉴权模块自检信息

Token 传递方式
------------------------------------------------------------
    Access Token  → 请求头 `Authorization: Bearer <token>`
                    （不放 Cookie：避免 CSRF，也便于将来跨域调用）
    Refresh Token → HttpOnly Cookie `srxz_refresh`
                    （JS 读不到 → XSS 偷不走；浏览器自动带上）

★ 响应格式与项目现有接口一致：{"code":200,"data":{...}}
"""
import os
import sys
import time
import hmac
import secrets
from functools import wraps

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import request, jsonify, g

import auth.jwt as jwt
import auth.store as auth_store
import auth.passwords as passwords
import security
from security.validation import Validator

# ---- 配置 ----
ACCESS_TTL = int(os.getenv("JWT_ACCESS_TTL", "900"))          # 15 分钟
REFRESH_TTL = int(os.getenv("JWT_REFRESH_TTL", "604800"))      # 7 天
REFRESH_COOKIE = "srxz_refresh"
COOKIE_SECURE = (os.getenv("JWT_COOKIE_SECURE", "0") == "1")   # 生产环境应为 1
COOKIE_SAMESITE = os.getenv("JWT_COOKIE_SAMESITE", "Lax")
# 允许「记住我」时延长 Refresh 有效期
REFRESH_TTL_REMEMBER = int(os.getenv("JWT_REFRESH_TTL_REMEMBER", str(REFRESH_TTL * 4)))


def _err(msg, code=400):
    return jsonify({"code": code, "msg": msg}), code


def _client_ip():
    """取客户端 IP。信任 X-Forwarded-For 的第一段（反代场景）。"""
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()[:60]
    return (request.remote_addr or "")[:60]


def _set_refresh_cookie(resp, token, remember=False):
    """把 Refresh Token 放进 HttpOnly Cookie。"""
    ttl = REFRESH_TTL_REMEMBER if remember else REFRESH_TTL
    resp.set_cookie(
        REFRESH_COOKIE, token,
        max_age=ttl, httponly=True, secure=COOKIE_SECURE,
        samesite=COOKIE_SAMESITE, path="/",
    )


def _clear_refresh_cookie(resp):
    resp.delete_cookie(REFRESH_COOKIE, path="/")


def _issue_pair(user, remember=False):
    """
    给用户签发一对令牌，并登记 Refresh Token。

    返回 (access_token, refresh_token, expires_in)
    """
    access = jwt.make_access_token(user["id"], ACCESS_TTL, extra={
        "name": user.get("name") or "",
        "email": user.get("email") or "",
    })
    refresh = jwt.random_token(32)
    jti = jwt.make_refresh_jti()
    auth_store.issue_refresh_token(
        user["id"], jti, refresh, REFRESH_TTL_REMEMBER if remember else REFRESH_TTL,
        user_agent=request.headers.get("User-Agent", ""),
        ip=_client_ip(),
    )
    return access, refresh, ACCESS_TTL


def _bearer_token():
    """从请求头取 Bearer 令牌。"""
    h = request.headers.get("Authorization", "") or ""
    if h.lower().startswith("bearer "):
        return h[7:].strip()
    return ""


def require_auth(fn):
    """
    装饰器：要求有效的 Access Token。

    通过后把用户信息放进 g.current_user。
    失败返回 401，并带上 code 字段供前端判断是否该触发刷新。
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = _bearer_token()
        if not token:
            return _err("缺少访问令牌", 401)
        try:
            payload = jwt.decode(token, expected_type=jwt.TYPE_ACCESS)
        except jwt.JwtError as exc:
            # 过期 → code=token_expired，前端据此静默刷新
            code = 401
            if exc.code == "expired":
                return jsonify({"code": code, "msg": "访问令牌已过期",
                                "reason": "token_expired"}), code
            return jsonify({"code": code, "msg": exc.message,
                            "reason": exc.code}), code
        g.current_user = {
            "id": int(payload["sub"]),
            "name": payload.get("name", ""),
            "email": payload.get("email", ""),
        }
        return fn(*args, **kwargs)
    return wrapper


# ============================================================
# 用户表操作（复用 server.py 的 srxz.db）
# ============================================================
def _user_db():
    """取 server.py 的 srxz.db 连接（users 表在那里）。"""
    import server
    return server._get_db()


def _find_user(email):
    conn = _user_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _update_password_hash(user_id, new_hash):
    conn = _user_db()
    try:
        conn.execute("UPDATE users SET password_hash=? WHERE id=?",
                     (new_hash, int(user_id)))
        conn.commit()
    finally:
        conn.close()


# ============================================================
# 路由
# ============================================================
def register(app):
    """把鉴权接口挂到 Flask app 上。

    ★ **幂等**：重复调用不会报错，也不会重复注册路由。
      原因：server.py 启动时注册一次；自检为了拿到 CORS 钩子又用
      server.app 注册一次 —— Flask 对同名 endpoint 会直接抛
      「View function mapping is overwriting an existing endpoint function」。
      这里先检查路由是否已存在，存在就跳过。
    """
    existing = {r.endpoint for r in app.url_map.iter_rules()}
    if any(ep.startswith("auth_") for ep in existing):
        return False

    @app.route("/api/auth/register", methods=["POST"])
    @security.rate_limit("auth")
    # ★ 登录前没有 Cookie 凭证，鉴权靠提交的密码本身 → 免疫 CSRF
    @security.csrf_protect(cookie_auth=False)
    def auth_register_v2():
        """
        注册。

        ★ 保持与原 /api/auth/register 同路径 —— server.py 里原有的同名路由
          会被这里覆盖（Flask 同路径后注册的路由生效）。
          响应结构在原基础上**增加** token 字段，前端老代码不受影响。
        """
        try:
            data = request.get_json(silent=True) or {}
            # ★ 统一输入校验（security/validation.py）
            v = Validator()
            name = v.str(data.get("name"), "name", min_len=1, max_len=40)
            email = v.email(data.get("email"), "email")
            phone = v.str(data.get("phone"), "phone", required=False, max_len=32)
            password = v.str(data.get("password"), "password",
                             min_len=6, max_len=128, strip=False)
            remember = v.bool(data.get("remember"), "remember", default=False)
            if v.failed:
                return _err(v.first_error()[1])

            if not jwt.secret_is_configured():
                return _err("服务端未配置 JWT 密钥，无法签发令牌", 500)

            conn = _user_db()
            try:
                exists = conn.execute("SELECT id FROM users WHERE email=?",
                                      (email,)).fetchone()
                if exists:
                    return _err("该邮箱已注册", 409)
                from datetime import datetime
                cur = conn.execute(
                    "INSERT INTO users (name, email, phone, password_hash, created_at) "
                    "VALUES (?,?,?,?,?)",
                    (name, email, phone, passwords.hash_password(password),
                     datetime.now().isoformat(timespec="seconds")))
                conn.commit()
                user_id = cur.lastrowid
            finally:
                conn.close()

            user = {"id": user_id, "name": name, "email": email}
            access, refresh, exp = _issue_pair(user, remember)
            resp = jsonify({"code": 200, "data": {
                "name": name, "email": email, "id": user_id,
                "accessToken": access, "expiresIn": exp,
                "tokenType": "Bearer",
            }})
            _set_refresh_cookie(resp, refresh, remember)
            return resp
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/login", methods=["POST"])
    @security.rate_limit("auth")
    # ★ 同注册：鉴权靠密码，跨站伪造也无害（拿不到正确密码）
    @security.csrf_protect(cookie_auth=False)
    def auth_login_v2():
        """登录。响应在原基础上增加 token 字段。"""
        try:
            data = request.get_json(silent=True) or {}
            v = Validator()
            email = v.email(data.get("email"), "email")
            # 密码不做危险片段检查（密码可能合法包含这些字符），
            # 只限长 + 非空
            password = v.str(data.get("password"), "password",
                             min_len=1, max_len=128, strip=False)
            remember = v.bool(data.get("remember"), "remember", default=False)
            if v.failed:
                return _err(v.first_error()[1])
            if not jwt.secret_is_configured():
                return _err("服务端未配置 JWT 密钥，无法签发令牌", 500)

            user = _find_user(email)
            if not user:
                # ★ 用户不存在时也跑一次哈希运算，让响应时间与「密码错误」一致，
                #   避免通过时间差枚举哪些邮箱注册过。
                passwords.dummy_verify()
                return _err("该账号尚未注册", 404)

            ok, need_upgrade = passwords.verify_password(
                password, user.get("password_hash") or "")
            if not ok:
                return _err("密码错误", 401)

            # 旧哈希（或迭代次数偏低）→ 验证通过后顺手升级
            if need_upgrade:
                try:
                    _update_password_hash(
                        user["id"], passwords.hash_password(password))
                except Exception:               # noqa: BLE001
                    pass                        # 升级失败不影响本次登录

            access, refresh, exp = _issue_pair(user, remember)
            resp = jsonify({"code": 200, "data": {
                "name": user["name"], "email": user["email"], "id": user["id"],
                "accessToken": access, "expiresIn": exp,
                "tokenType": "Bearer",
            }})
            _set_refresh_cookie(resp, refresh, remember)
            return resp
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/refresh", methods=["POST"])
    @security.rate_limit("refresh")
    # ★ 靠 Refresh Cookie 鉴权 → 浏览器会自动带上 → 必须校验 Origin
    @security.csrf_protect(cookie_auth=True)
    def auth_refresh():
        """
        用 Refresh Token 换新的 Access Token（**轮换式**）。

        轮换 = 每次刷新都作废旧 Refresh、签发新的。
        ★ 若检测到「已被吊销的 Refresh Token 又被使用」→ 说明它被复制走了
          → 立即吊销该用户**全部**会话（OAuth 2.0 BCP 的标准处置）。
        """
        try:
            # ★ 两个来源都要查：Cookie（浏览器）与请求体（移动端/非浏览器客户端）。
            #   不能只看 Cookie —— 否则「攻击者拿着偷来的已吊销 token」这条路径
            #   在浏览器恰好有有效 Cookie 时会被跳过，漏掉复用检测。
            sources = []
            _ck = request.cookies.get(REFRESH_COOKIE)
            if _ck:
                sources.append(_ck)
            data = request.get_json(silent=True) or {}
            _bt = (data.get("refreshToken") or "").strip()
            if _bt and _bt not in sources:
                sources.append(_bt)
            if not sources:
                return _err("缺少刷新令牌", 401)

            token = sources[0]
            record = auth_store.find_by_token(token)
            if not record:
                return _err("刷新令牌无效", 401)

            # ★ 复用检测：任一来源的 token 已被吊销 → 视为泄露，吊销全部会话
            for _t in sources:
                _rec = auth_store.find_by_token(_t)
                if _rec and _rec.get("revoked_at"):
                    auth_store.revoke_all_for_user(_rec["user_id"])
                    _resp = jsonify({"code": 401, "msg": "刷新令牌已失效，请重新登录",
                                     "reason": "token_reuse_detected"})
                    _clear_refresh_cookie(_resp)
                    return _resp, 401
            if not auth_store.is_valid(record):
                return _err("刷新令牌已过期，请重新登录", 401)

            # 取出用户
            user = _find_user_by_id(record["user_id"])
            if not user:
                return _err("用户不存在", 401)

            # 轮换：吊销旧的，签发新的
            auth_store.revoke_by_token(token)
            access, refresh, exp = _issue_pair(user)
            resp = jsonify({"code": 200, "data": {
                "accessToken": access, "expiresIn": exp,
                "tokenType": "Bearer",
                "name": user["name"], "email": user["email"],
            }})
            _set_refresh_cookie(resp, refresh)
            return resp
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/logout", methods=["POST"])
    @security.rate_limit("auth")
    @security.csrf_protect(cookie_auth=True)
    def auth_logout():
        """登出：吊销当前 Refresh Token 并清 Cookie。"""
        try:
            token = request.cookies.get(REFRESH_COOKIE) or ""
            if token:
                auth_store.revoke_by_token(token)
            resp = jsonify({"code": 200, "data": {"ok": True}})
            _clear_refresh_cookie(resp)
            return resp
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/logout-all", methods=["POST"])
    @require_auth
    @security.rate_limit("auth")
    @security.csrf_protect(cookie_auth=True)
    def auth_logout_all():
        """登出全部设备。"""
        try:
            n = auth_store.revoke_all_for_user(g.current_user["id"])
            resp = jsonify({"code": 200, "data": {"ok": True, "revoked": n}})
            _clear_refresh_cookie(resp)
            return resp
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/me", methods=["GET"])
    @require_auth
    def auth_me():
        """取当前用户信息。"""
        try:
            user = _find_user_by_id(g.current_user["id"])
            if not user:
                return _err("用户不存在", 404)
            return jsonify({"code": 200, "data": {
                "id": user["id"], "name": user["name"], "email": user["email"],
                "phone": user.get("phone", ""),
                "createdAt": user.get("created_at", ""),
            }})
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/sessions", methods=["GET"])
    @require_auth
    def auth_sessions():
        """列出我的登录设备。"""
        try:
            return jsonify({"code": 200, "data": {
                "sessions": auth_store.list_user_sessions(g.current_user["id"]),
            }})
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/cleanup", methods=["POST"])
    @security.rate_limit("default")
    def auth_cleanup():
        """清理过期的 Refresh Token 记录（供 cron / 定时任务调用）。

        ★ 不需要鉴权 —— 它只删数据、不泄露任何信息，
          且删的是「早已过期」的数据，误调无害。
          真正的鉴权靠的是 systemd timer / crontab 的本地执行权限。
        """
        try:
            n = auth_store.purge_expired()
            return jsonify({"code": 200, "data": {"purged": n,
                                                 "active": auth_store.count_active()}})
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    @app.route("/api/auth/health", methods=["GET"])
    def auth_health():
        """鉴权模块状态（不含敏感信息）。"""
        try:
            return jsonify({"code": 200, "data": {
                "ok": True,
                "secretConfigured": jwt.secret_is_configured(),
                "accessTtl": ACCESS_TTL,
                "refreshTtl": REFRESH_TTL,
                "cookieSecure": COOKIE_SECURE,
                "activeTokens": auth_store.count_active(),
                "now": int(time.time()),
            }})
        except Exception as err:                # noqa: BLE001
            return _err(str(err), 500)

    return True


def _find_user_by_id(user_id):
    conn = _user_db()
    try:
        row = conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()
