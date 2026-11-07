# -*- coding: utf-8 -*-
"""
安全子系统
============================================================
    security.ratelimit   请求限流（滑动窗口近似，零依赖）
    security.csrf        CSRF 防护（SameSite + Origin 校验）
    security.validation  输入校验（字段级 + 组合式）
    security.signature   接口签名（HMAC-SHA256，防重放防篡改）
    security.upload      文件上传安全（魔数嗅探 + 重编码落盘）
    security.security_test  自检

挂载：server.py 里
    import security
    security.register(app)
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from security import ratelimit     # noqa: E402
from security import csrf          # noqa: E402
from security import validation   # noqa: E402
from security import signature     # noqa: E402
from security import upload        # noqa: E402

# ============================================================
# 限流装饰器
# ============================================================
def rate_limit(group="default", user_from="g"):
    """
    装饰器：给接口加限流。

    用法：
        @app.route("/api/x")
        @rate_limit("auth")
        def x(): ...

    user_from="g" → 从 flask.g.current_user 取用户 id（登录后按用户额外限流）
    """
    from functools import wraps
    from flask import jsonify, g, request

    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            uid = None
            if user_from == "g":
                uid = getattr(g, "current_user", {}).get("id") \
                    if getattr(g, "current_user", None) else None
            ok, msg, retry = ratelimit.check_limit(group, user_id=uid)
            if not ok:
                resp = jsonify({"code": 429, "msg": msg,
                                "retryAfter": retry})
                resp.headers["Retry-After"] = str(retry)
                return resp, 429
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def csrf_protect(fn=None, cookie_auth=True):
    """装饰器：给接口加 CSRF 校验。

    cookie_auth —— 该接口鉴权是否依赖 Cookie（True=依赖，必须校验 Origin；
    False=Bearer 鉴权，跨站发不出自定义头，免疫 CSRF）。
    ★ 必须透传这个参数 —— 早先只写 `csrf_protect(fn)`，
      调用方传 cookie_auth=False 会直接抛 TypeError，
      表现为「鉴权接口未启用」（注册失败 → 405）。
    """
    return csrf.csrf_protect(fn, cookie_auth=cookie_auth)


def require_sign(fn):
    """装饰器：要求请求带有效签名。"""
    return signature.require_sign(fn)


def register(app):
    """
    把安全子系统的公共配置挂到 app 上。

    ★ 不在这里全局启用 CSRF / 签名 ——
      那些要按接口逐个开（见下方各模块的装饰器）。
      这里只做：注入 CORS 白名单到 CSRF 模块、注册安全体检接口。
    """
    # CSRF 白名单与 CORS 白名单共用一份
    origins = list(getattr(app, "_srxz_cors_origins", []) or [])
    csrf.configure(origins)

    @app.route("/api/security/health", methods=["GET"])
    def security_health():
        """安全子系统状态（不含敏感信息）。"""
        from flask import jsonify
        from security import upload as _up
        return jsonify({"code": 200, "data": {
            "ratelimit": ratelimit.stats(),
            "csrf": {
                "allowedOrigins": sorted(csrf._allowed_origins),
                "safeMethods": list(csrf.SAFE_METHODS),
            },
            "signature": {
                "secretConfigured": signature.secret_configured(),
                "nonceTtl": signature.NONCES.ttl,
            },
            "upload": _up.scan_upload_dir(
                os.path.join(BASE_DIR, "static", "upload_temp")),
            "validation": {
                "maxUploadBytes": _up.MAX_UPLOAD_BYTES,
                "allowedTypes": sorted(set(_up.ALLOWED_TYPES.keys())),
                "maxPixels": _up.MAX_IMAGE_PIXELS,
            },
        }})

    return True


__all__ = ["ratelimit", "csrf", "validation", "signature", "upload",
           "rate_limit", "csrf_protect", "require_sign", "register"]
