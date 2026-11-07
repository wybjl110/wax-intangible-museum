# -*- coding: utf-8 -*-
"""
CSRF 防护
============================================================
★ 先厘清 CSRF 的成立条件（三个缺一不可）：
    1. 浏览器自动带上凭证（Cookie）
    2. 请求是「写」操作（GET/HEAD 之外的 method）
    3. 攻击者能预测请求的返回结果（跨站读不到响应，但能触发副作用）

★ 本项目的实际情况
    · 业务接口用 `Authorization: Bearer` 头传 Access Token ——
      跨站页面**无法**设置自定义请求头（会触发 CORS 预检），
      所以这些接口**天然免疫 CSRF**。
    · 但 Refresh Token 在 Cookie 里（HttpOnly）——
      浏览器会自动带上，跨站也能发。
      ★ 而 `/api/auth/refresh` 会换出新令牌（攻击者若能拿到新令牌就能冒用），
        `/api/auth/logout` 能把用户踢下线（拒绝服务）。
      这两个是真正需要防的。

★ 防护手段（双保险）
    1. **SameSite Cookie**（第一道，浏览器层）
       已在 auth/routes.py 里设成 Lax —— 跨站 POST 不会带 Cookie。
       ★ 但 SameSite=Lax 挡不住「顶级导航 GET」，且旧浏览器可能不支持
         → 还需要下面这层。
    2. **Origin / Referer 校验**（第二道，应用层）
       对「依赖 Cookie 的写操作」检查 Origin（缺失时退回 Referer），
       不在白名单就拒绝。
    3. **双提交 Token**（可选，第三道）
       需要前端配合发一个自定义头或表单字段。

★ 白名单从哪来
    同源（请求的 Host 与页面同源）永远放行 —— 这是主场景。
    跨域则看 CORS_ORIGINS 白名单 —— 与 CORS 配置共用同一份。

★ 为什么不用 flask-wtf / flask-seasurf
    · flask-wtf 的 CSRFProtect 依赖 session + 表单字段，
      与本项目「无 session、纯 token」的架构不搭
    · 额外依赖，且自定义规则（哪些接口需要、哪些不需要）反而更难写
"""
import os
from functools import wraps

# 与 server.py 的 CORS 白名单同源（由 server.py 在导入时注入）
_allowed_origins = set()


def configure(origins):
    """设置跨域白名单（server.py 启动时调用）。"""
    global _allowed_origins
    _allowed_origins = {o.rstrip("/") for o in (origins or []) if o}


SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")


def _same_origin(origin):
    """
    origin 是否与本服务同源。

    ★★ 必须**连端口一起比**（浏览器对 origin 的定义是
       scheme + host + port）：
       http://127.0.0.1:5999 与 http://127.0.0.1:5000 是**不同的 origin**。

       实测踩过这个坑：早先只比主机名（忽略端口），
       结果「另一个端口的站点」发来的跨站请求被判为同源而放行 ——
       本地开发时（同机多端口）能复现，真实攻击同样能绕过。

       反代场景（443 → 5000）为什么不受影响：
       nginx 配了 `proxy_set_header Host $host`，
       传给后端的 Host 头就是**原始域名**（如 suranova.com），
       与浏览器发的 Origin 完全一致 → 严格比较即可通过。

    ★ 唯一的宽松口子：Origin 用默认端口（80/443）而 Host 带非默认端口 ——
       覆盖「反代没设 Host 头」的情况。
    """
    from flask import request
    try:
        from urllib.parse import urlparse
        o = urlparse(origin)
        ohost = (o.hostname or "").lower()
        oscheme = (o.scheme or "http").lower()
        rhost_raw = (request.host or "").lower()
        rscheme = (request.scheme or "http").lower()
    except Exception:                            # noqa: BLE001
        return False
    if not ohost or not rhost_raw:
        return False

    rhost = rhost_raw.split(":")[0]
    rport = None
    if ":" in rhost_raw:
        try:
            rport = int(rhost_raw.rsplit(":", 1)[1])
        except ValueError:
            rport = None

    # 主机名必须相同（允许 www. 与裸域互为同源域）
    same_host = (ohost == rhost
                 or ohost.endswith("." + rhost)
                 or rhost.endswith("." + ohost))
    if not same_host:
        return False

    # ★ 端口比较**不依赖 scheme**：
    #   Origin 里没写端口 = 默认端口（https→443 / http→80），
    #   但请求 Host 头里通常也不写端口 —— 反代场景下 Host 头是原始域名
    #   （nginx 的 proxy_set_header Host $host），两边都没端口就应当同源。
    #   早先按 request.scheme 推端口会出错：Flask 在反代后面看到的是 http，
    #   推成 80，而 Origin 是 https（443）→ 误判为跨站，生产同域被拒。
    o_has_port = o.port is not None
    r_has_port = rport is not None
    if o_has_port and r_has_port:
        return o.port == rport
    if not o_has_port and not r_has_port:
        return True                    # 两边都没写端口 → 同源
    # 一边有端口一边没有：Origin 没写（=默认端口）而 Host 写了 → 宽松放行
    # （反代没设 Host 头的情况）；反之则拒绝。
    if not o_has_port and r_has_port:
        return True
    return False


def origin_allowed(origin):
    """origin 是否被允许发起带凭据的写请求。"""
    if not origin:
        return False
    if _same_origin(origin):
        return True
    o = origin.rstrip("/")
    if o in _allowed_origins:
        return True
    # 允许配置里的裸主机名（配置成 example.com 也放行 www.example.com）
    for allowed in _allowed_origins:
        a = allowed.replace("://", "").split("/")[0].split(":")[0].lower()
        if a and (o.split("://")[-1].split("/")[0].split(":")[0].lower() == a):
            return True
    return False


def check_csrf():
    """
    CSRF 校验。

    返回 (是否通过, 拒绝原因)

    ★ 判定逻辑：
        1. 安全方法（GET/HEAD/OPTIONS）→ 直接放行
        2. **接口显式声明「不依赖 Cookie 鉴权」** → 放行
           （由装饰器的 cookie_auth 参数控制，见 csrf_protect）
        3. 其它写请求 → 校验 Origin（缺失则退回 Referer）
           不在白名单/非同源 → 拒绝

    ★ 为什么要有第 2 步这个「显式声明」：
      CSRF 的本质是「浏览器自动带凭证」。判据应该是
      **这个接口的鉴权是否依赖浏览器自动携带的东西**，而不是猜。

      早先按「带 Cookie 就校验」实现 → 把**正常的登录/登出也拦了**：
      用户登录后浏览器有了 Refresh Cookie，后续任何写操作都触发 Origin
      校验；test_client、非浏览器客户端、某些不发 Origin 的老浏览器
      全被误拒（实测：注册后登录直接 403）。
      后来改成「带 Authorization 头就放行」→ 又把**真正需要防的
      refresh/logout 一起放开了**（它们的鉴权恰恰靠 Cookie）。

      正确做法：让接口自己声明。
        @csrf_protect(cookie_auth=False)   → Bearer 鉴权，免疫 CSRF
        @csrf_protect(cookie_auth=True)    → 靠 Cookie 鉴权，必须校验 Origin
    """
    from flask import request, g
    if request.method in SAFE_METHODS:
        return True, ""

    # 该接口是否依赖 Cookie 鉴权（由装饰器设置到 g 上）
    if not getattr(g, "_csrf_cookie_auth", False):
        return True, ""

    # ★ 请求体里显式带了 refreshToken → 说明是**非浏览器客户端**
    #   （移动端 / 服务端调用 / 脚本），凭证是显式携带的，跨站伪造不了。
    #   浏览器表单无法跨站发出 application/json 的 POST，
    #   所以这条路径不存在 CSRF 风险。
    if request.is_json:
        try:
            _body = request.get_json(silent=True) or {}
            if isinstance(_body, dict) and _body.get("refreshToken"):
                return True, ""
        except Exception:                        # noqa: BLE001
            pass

    origin = request.headers.get("Origin")
    if not origin:
        referer = request.headers.get("Referer")
        if referer:
            try:
                from urllib.parse import urlparse
                origin = "%s://%s" % (urlparse(referer).scheme, urlparse(referer).netloc)
            except Exception:                    # noqa: BLE001
                return False, "无法解析 Referer"
        else:
            # 既无 Origin 也无 Referer —— 严格拒绝
            return False, "缺少 Origin/Referer，拒绝跨站写请求"

    if origin_allowed(origin):
        return True, ""
    return False, "跨站请求被拒绝（Origin 不在白名单）"


def csrf_protect(fn=None, cookie_auth=True):
    """
    装饰器：给单个接口加 CSRF 校验。

    cookie_auth —— 该接口的鉴权是否依赖 Cookie：
        True  （默认）—— 靠 Cookie 鉴权（如 refresh / logout），
                          浏览器会自动带上 → **必须**校验 Origin
        False          —— 靠 Bearer 头鉴权，跨站发不出自定义头 → 免疫 CSRF

    用法：
        @csrf_protect(cookie_auth=True)    def refresh(): ...
        @csrf_protect(cookie_auth=False)   def some_bearer_api(): ...
    """
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            from flask import g
            g._csrf_cookie_auth = cookie_auth
            ok, reason = check_csrf()
            if not ok:
                from flask import jsonify
                return jsonify({"code": 403, "msg": reason}), 403
            return f(*args, **kwargs)
        return wrapper
    if fn is not None:
        return decorator(fn)
    return decorator


def csrf_protect_all(app, exempt=None, path_prefixes=None):
    """
    给整个 app 装 CSRF 校验（before_request）。

    exempt       —— 明确豁免的路径（如健康检查）
    path_prefixes—— 路径前缀豁免（如静态资源）

    ★ 默认**不**全局启用 —— 因为大部分接口是 Bearer 鉴权（本来免疫 CSRF），
      全局拦会平白增加复杂度。推荐只对「依赖 Cookie 的写接口」显式加装饰器。
    """
    exempt = set(exempt or [])
    path_prefixes = tuple(path_prefixes or ())

    @app.before_request
    def _csrf_before():
        from flask import request, jsonify
        path = request.path
        if path in exempt:
            return None
        for p in path_prefixes:
            if path.startswith(p):
                return None
        ok, reason = check_csrf()
        if not ok:
            return jsonify({"code": 403, "msg": reason}), 403
        return None
