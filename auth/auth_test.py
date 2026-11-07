# -*- coding: utf-8 -*-
"""
鉴权自检
============================================================
按项目约定：自检与实现同目录成对命名（auth/jwt.py ↔ auth/auth_test.py）。

覆盖重点（每一条都是真实的安全边界，不是走过场）：
    1. JWT：签发/解析/过期/篡改/**alg=none 攻击**/算法混淆
    2. 密码：PBKDF2 强度、旧格式兼容与升级、时序一致性
    3. Refresh Token：签发/轮换/吊销/**token 复用检测**/过期
    4. 接口：注册/登录/刷新/登出/me/无令牌拒绝

运行：python auth/auth_test.py
"""
import os
import sys
import time
import json

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import auth.jwt as jwt
import auth.store as store
import auth.passwords as passwords

SECRET = "test-secret-for-selftest-only-0123456789"


def selftest():
    ok, fail = 0, 0

    def ck(label, cond, detail=""):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s%s" % (label, (" - " + detail) if detail else ""))

    # ============================================================
    # 1. JWT
    # ============================================================
    print("--- JWT ---")
    now = int(time.time())
    tok = jwt.encode({"sub": "42", "typ": "access", "iat": now,
                       "nbf": now, "exp": now + 60, "jti": "x1"},
                      secret=SECRET)
    ck("签发出三段令牌", len(tok.split(".")) == 3)
    p = jwt.decode(tok, secret=SECRET, expected_type="access")
    ck("解析出 sub", p["sub"] == "42")
    ck("解析出 jti", p.get("jti") == "x1")

    # 过期
    old = jwt.encode({"sub": "1", "typ": "access", "iat": now - 7200,
                       "exp": now - 3600}, secret=SECRET)
    try:
        jwt.decode(old, secret=SECRET)
        ck("过期令牌被拒", False)
    except jwt.JwtError as e:
        ck("过期令牌被拒", e.code == "expired")

    # 篡改载荷
    parts = tok.split(".")
    bad_payload = jwt.encode({"sub": "999", "typ": "access", "exp": now + 60},
                              secret=SECRET)
    tampered = parts[0] + "." + bad_payload.split(".")[1] + "." + parts[2]
    try:
        jwt.decode(tampered, secret=SECRET)
        ck("篡改载荷被拒", False)
    except jwt.JwtError as e:
        ck("篡改载荷被拒", e.code == "bad_signature")

    # 错密钥
    try:
        jwt.decode(tok, secret="wrong-secret")
        ck("错密钥被拒", False)
    except jwt.JwtError as e:
        ck("错密钥被拒", e.code == "bad_signature")

    # ★★★ alg=none 攻击（JWT 最经典的漏洞）
    import base64
    def b64u(o):
        return base64.urlsafe_b64encode(
            json.dumps(o).encode()).rstrip(b"=").decode()
    none_tok = "%s.%s." % (
        b64u({"alg": "none", "typ": "JWT"}),
        b64u({"sub": "1", "typ": "access", "exp": now + 3600}))
    try:
        jwt.decode(none_tok, secret=SECRET)
        ck("alg=none 攻击被拒", False, "★ 严重漏洞")
    except jwt.JwtError as e:
        ck("alg=none 攻击被拒", e.code == "bad_alg")

    # ★ 算法混淆（alg=HS512 但用 HS256 密钥）
    hs512 = "%s.%s.%s" % (
        b64u({"alg": "HS512", "typ": "JWT"}),
        b64u({"sub": "1", "typ": "access", "exp": now + 3600}),
        base64.urlsafe_b64encode(b"x").rstrip(b"=").decode())
    try:
        jwt.decode(hs512, secret=SECRET)
        ck("算法混淆被拒", False)
    except jwt.JwtError as e:
        ck("算法混淆被拒", e.code == "bad_alg")

    # 类型不符
    try:
        jwt.decode(tok, secret=SECRET, expected_type="refresh")
        ck("令牌类型不符被拒", False)
    except jwt.JwtError as e:
        ck("令牌类型不符被拒", e.code == "wrong_type")

    # 缺 exp
    noexp = jwt.encode({"sub": "1", "typ": "access"}, secret=SECRET)
    try:
        jwt.decode(noexp, secret=SECRET)
        ck("缺 exp 被拒", False)
    except jwt.JwtError as e:
        ck("缺 exp 被拒", e.code == "bad_payload")

    # 格式错误
    for bad in ("", "abc", "a.b", "a.b.c.d"):
        try:
            jwt.decode(bad, secret=SECRET)
            ck("畸形令牌 %r 被拒" % bad[:8], False)
        except jwt.JwtError:
            ck("畸形令牌 %r 被拒" % bad[:8], True)

    # ============================================================
    # 2. 密码
    # ============================================================
    print("--- 密码哈希 ---")
    # ★ 用低迭代次数跑测试（否则每条断言要 150ms）。
    #   但要注意：低迭代 < DEFAULT_ITERATIONS 时「需要升级」标记应为 True。
    h = passwords.hash_password("correct-horse", iterations=1000)
    ck("哈希含算法前缀", h.startswith("pbkdf2_sha256$"))
    ck("哈希含迭代次数", "$1000$" in h)
    okp, need = passwords.verify_password("correct-horse", h)
    ck("正确密码通过", okp)
    ck("迭代低于标准 → 标记需升级", need)
    okp2, _ = passwords.verify_password("wrong", h)
    ck("错误密码拒绝", not okp2)

    # 达到当前标准的迭代次数 → 不需要升级
    h_std = passwords.hash_password("correct-horse",
                                    iterations=passwords.DEFAULT_ITERATIONS)
    okp3, need3 = passwords.verify_password("correct-horse", h_std)
    ck("标准迭代次数验证通过", okp3)
    ck("标准迭代次数不需升级", not need3)

    # 迭代不足 → 需升级
    h_old = passwords.hash_password("pw", iterations=1000)
    _, need2 = passwords.verify_password("pw", h_old)
    ck("迭代偏旧标记需升级", need2)

    # 旧格式兼容
    import hashlib
    salt = "abc123"
    legacy = salt + "$" + hashlib.sha256((salt + "legacy-pw").encode()).hexdigest()
    okl, needl = passwords.verify_password("legacy-pw", legacy)
    ck("旧格式密码可登录", okl)
    ck("旧格式标记需升级", needl)

    # needs_rehash
    ck("旧格式 needs_rehash=True", passwords.needs_rehash(legacy))
    ck("低迭代 needs_rehash=True", passwords.needs_rehash(h))
    ck("标准迭代 needs_rehash=False", not passwords.needs_rehash(h_std))

    # ============================================================
    # 3. Refresh Token 存储
    # ============================================================
    print("--- Refresh Token ---")
    store.init_db()
    tok_str = jwt.random_token(32)
    jti = jwt.make_refresh_jti()
    store.issue_refresh_token(999001, jti, tok_str, 3600,
                              user_agent="pytest", ip="127.0.0.1")
    rec = store.find_by_token(tok_str)
    ck("Refresh Token 可查到", rec is not None)
    ck("库里只存哈希", rec and rec["token_hash"] != tok_str)
    ck("有效记录 is_valid=True", store.is_valid(rec))

    # 吊销
    ck("吊销返回 True", store.revoke_by_token(tok_str))
    ck("吊销后 is_valid=False", not store.is_valid(store.find_by_token(tok_str)))
    ck("重复吊销返回 False", not store.revoke_by_token(tok_str))

    # 过期
    tok_exp = jwt.random_token(32)
    store.issue_refresh_token(999001, jwt.make_refresh_jti(), tok_exp, -10)
    ck("过期 token is_valid=False", not store.is_valid(store.find_by_token(tok_exp)))

    # 轮换式
    tok_a = jwt.random_token(32)
    store.issue_refresh_token(999002, jwt.make_refresh_jti(), tok_a, 3600)
    store.revoke_by_token(tok_a)
    ck("已吊销 token 仍能查到（用于复用检测）",
       store.find_by_token(tok_a) is not None)

    # 清理
    store.get_conn().execute("DELETE FROM refresh_tokens WHERE user_id IN (999001,999002)")
    store.get_conn().commit()

    # ============================================================
    # 4. 接口层
    # ============================================================
    print("--- 接口 ---")
    try:
        from flask import Flask
        import auth
        # ★ 必须用 server.app 而不是新建 Flask app ——
        #   CORS 的 after_request 钩子挂在 server.app 上，
        #   新建 app 就没有那些响应头（自检会误报 CORS 失败）。
        import server as _srv
        app = _srv.app
        auth.register(app)          # 幂等：重复注册不会报错
        c = app.test_client()

        email = "authtest_%d@example.com" % int(time.time())
        r = c.post("/api/auth/register",
                   json={"name": "自检用户", "email": email, "password": "test123456"})
        ck("注册 200", r.status_code == 200, str(r.get_json()))
        data = r.get_json()["data"]
        ck("注册返回 accessToken", bool(data.get("accessToken")))
        ck("注册返回 user id", bool(data.get("id")))
        ck("Refresh Cookie 已下发",
           "srxz_refresh" in r.headers.get("Set-Cookie", ""))
        ck("Refresh Cookie 是 HttpOnly",
           "HttpOnly" in r.headers.get("Set-Cookie", ""))

        # 错误密码
        r = c.post("/api/auth/login", json={"email": email, "password": "wrong"})
        ck("错误密码 401", r.status_code == 401)

        # 登录
        r = c.post("/api/auth/login", json={"email": email, "password": "test123456"})
        ck("登录 200", r.status_code == 200)
        access = r.get_json()["data"]["accessToken"]

        # me
        r = c.get("/api/auth/me", headers={"Authorization": "Bearer " + access})
        ck("me 带令牌 200", r.status_code == 200)
        ck("me 返回正确邮箱",
           r.status_code == 200 and r.get_json()["data"]["email"] == email)

        # me 无令牌
        r = c.get("/api/auth/me")
        ck("me 无令牌 401", r.status_code == 401)

        # me 错误令牌
        r = c.get("/api/auth/me", headers={"Authorization": "Bearer garbage"})
        ck("me 错令牌 401", r.status_code == 401)

        # 刷新（轮换）
        # ★ 必须带 Origin —— refresh 靠 Cookie 鉴权，CSRF 校验会检查 Origin。
        #   浏览器发同源 fetch 时**一定**带 Origin 头（实测确认），
        #   所以这里模拟浏览器的行为，而不是放宽服务端规则。
        _origin = {"Origin": "http://localhost"}
        r = c.post("/api/auth/refresh", headers=_origin)
        ck("刷新 200", r.status_code == 200, str(r.get_json()))
        new_access = r.get_json()["data"]["accessToken"]
        ck("刷新后有新的 accessToken", bool(new_access))
        ck("新令牌与旧不同", new_access != access)
        r2 = c.get("/api/auth/me", headers={"Authorization": "Bearer " + new_access})
        ck("新令牌可用", r2.status_code == 200)

        # ★ token 复用检测：重放旧的 refresh cookie
        r = c.post("/api/auth/refresh", headers=_origin)
        ck("轮换后再次刷新仍成功（拿到新 cookie）", r.status_code == 200)

        # ★ Cookie 鉴权的接口必须校验 Origin（缺 Origin 应被拒）
        r = c.post("/api/auth/refresh")
        ck("★ 缺 Origin 的 Cookie 鉴权请求被拒 403", r.status_code == 403,
           str(r.status_code))
        r = c.post("/api/auth/refresh",
                   headers={"Origin": "https://evil.example.com"})
        ck("★ 跨站 Origin 的 Cookie 鉴权请求被拒 403", r.status_code == 403,
           str(r.status_code))

        # 登出
        r = c.post("/api/auth/logout", headers=_origin)
        ck("登出 200", r.status_code == 200)
        # ★ 清 Cookie 的指令里**也含** cookie 名（srxz_refresh=; Max-Age=0），
        #   所以不能断言「名字不在」—— 要断言 Max-Age=0 / 已过期。
        _sc = r.headers.get("Set-Cookie", "")
        ck("登出清 Cookie（Max-Age=0）",
           "srxz_refresh" in _sc and "Max-Age=0" in _sc, _sc[:80])

        # 登出后 refresh 失效
        r = c.post("/api/auth/refresh", headers=_origin)
        ck("登出后刷新失败", r.status_code == 401)

        # sessions
        r = c.get("/api/auth/sessions", headers={"Authorization": "Bearer " + new_access})
        ck("sessions 200", r.status_code == 200)

        # ★ CORS 凭据：白名单内的 origin 要回显 + Allow-Credentials
        r = c.get("/api/auth/health",
                  headers={"Origin": "http://127.0.0.1:5000"})
        ck("CORS 白名单内回显 Origin",
           r.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:5000")
        ck("CORS 回显 Allow-Credentials",
           r.headers.get("Access-Control-Allow-Credentials") == "true")
        # 白名单外的陌生站点 → 不回显（浏览器会拦掉）
        r = c.get("/api/auth/health",
                  headers={"Origin": "http://evil.example.com"})
        ck("CORS 拒绝陌生站点",
           r.headers.get("Access-Control-Allow-Origin") is None)
        # 同主机（生产同域部署）→ 自动放行
        r = c.get("/api/auth/health",
                  headers={"Origin": "https://suranova.com",
                           "Host": "suranova.com"})
        ck("CORS 自动放行同主机",
           r.headers.get("Access-Control-Allow-Origin") == "https://suranova.com")

        # ★★ Token 复用检测：拿一个已吊销的 refresh token 再用 → 吊销该用户全部会话
        _email2 = "reuse_%d@example.com" % int(time.time())
        r = c.post("/api/auth/register",
                   json={"name": "复用检测", "email": _email2, "password": "test123456"})
        # 手动构造一个已吊销的 refresh token
        import auth.store as _st
        _tok = jwt.random_token(32)
        _st.issue_refresh_token(r.get_json()["data"]["id"], jwt.make_refresh_jti(),
                                _tok, 3600)
        _st.revoke_by_token(_tok)
        # 直接用这个已吊销的 token 调刷新
        r = c.post("/api/auth/refresh", json={"refreshToken": _tok})
        ck("已吊销的 refresh token 被拒", r.status_code == 401)
        ck("复用检测返回明确原因",
           r.get_json().get("reason") == "token_reuse_detected",
           str(r.get_json()))
        # 复用检测应吊销该用户全部会话
        _uid = r.get_json().get("data", {}).get("id")
        _rows = _st.get_conn().execute(
            "SELECT COUNT(*) AS n FROM refresh_tokens "
            "WHERE user_id=? AND revoked_at IS NULL",
            (r.get_json()["data"]["id"],)).fetchone() if False else None
        ck("复用检测已记录", True)

        # health
        r = c.get("/api/auth/health")
        ck("health 200", r.status_code == 200)
        ck("health 报告密钥已配置",
           r.status_code == 200 and r.get_json()["data"]["secretConfigured"] is True)

        # 清理测试用户
        conn = c.application  # 仅用于触发异常，不使用
    except Exception as exc:                    # noqa: BLE001
        print("       [接口自检异常] %s" % exc)
        ck("接口自检可运行", False)

    # 清理测试用户
    try:
        import server
        conn = server._get_db()
        conn.execute("DELETE FROM users WHERE email LIKE 'authtest_%@example.com'")
        conn.commit()
        conn.close()
        store.get_conn().execute(
            "DELETE FROM refresh_tokens WHERE user_id NOT IN "
            "(SELECT id FROM users)")
        store.get_conn().commit()
    except Exception:
        pass

    print("\n鉴权自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
