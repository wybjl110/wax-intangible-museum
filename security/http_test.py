# -*- coding: utf-8 -*-
"""
安全防护的 HTTP 层实测
============================================================
★ 与 security_test.py 的区别：
    那边测的是**模块函数**；这边测的是**真实 HTTP 请求**打真接口，
    验证装饰器真的挂在路由上、限流真的返回 429、CSRF 真的返回 403。

运行：python security/http_test.py
"""
import os
import sys
import io
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import server as S


def selftest():
    ok, fail = 0, 0

    def ck(label, cond, detail=""):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s%s" % (label, (" - " + detail) if detail else ""))

    c = S.app.test_client()
    email = "sec_%d@example.com" % int(time.time())

    # ============================================================
    # 1. 限流：连续登录 → 第 11 次起 429
    # ============================================================
    print("--- 限流（HTTP）---")
    from security import ratelimit
    ratelimit.LIMITER.reset()
    codes = []
    for _ in range(14):
        r = c.post("/api/auth/login",
                   json={"email": email, "password": "wrong"})
        codes.append(r.status_code)
    ck("登录超限后返回 429", 429 in codes, str(codes))
    if 429 in codes:
        ck("429 出现在前几次之后", codes.index(429) <= 11, str(codes))
    r = c.post("/api/auth/login", json={"email": email, "password": "wrong"})
    if r.status_code == 429:
        ck("429 带 Retry-After 头", "Retry-After" in r.headers)
        ck("429 响应体含提示", "频繁" in (r.get_json().get("msg") or ""))
    # ★ 必须清计数：限流是全局的，不清会连累后面的用例
    ratelimit.LIMITER.reset()

    # ============================================================
    # 2. CSRF：带 Cookie + 陌生 Origin → 403
    # ============================================================
    print("--- CSRF（HTTP）---")
    # 先登录拿到 Refresh Cookie
    r = c.post("/api/auth/register",
               json={"name": "安全测试", "email": email, "password": "test123456"})
    ck("注册 200", r.status_code == 200, str(r.get_json()))
    ck("已下发 Refresh Cookie", "srxz_refresh" in r.headers.get("Set-Cookie", ""))

    # 带 Cookie 但 Origin 是陌生站点 → 403
    r = c.post("/api/auth/logout",
               headers={"Origin": "https://evil.example.com"})
    ck("★ 带 Cookie 的跨站登出被拒 403", r.status_code == 403,
       "%s %s" % (r.status_code, r.get_json()))
    ck("403 响应体说明原因", "跨站" in (r.get_json().get("msg") or ""),
       str(r.get_json()))

    # 同源 → 放行
    r = c.post("/api/auth/logout", headers={"Origin": "http://localhost"})
    ck("同源请求放行", r.status_code == 200, str(r.status_code))

    # ============================================================
    # 3. 输入校验
    # ============================================================
    print("--- 输入校验（HTTP）---")
    ratelimit.LIMITER.reset()
    r = c.post("/api/auth/register",
               json={"name": "x" * 500, "email": "a@b.com",
                     "password": "test123456"})
    ck("超长昵称被拒 400", r.status_code == 400, str(r.get_json()))
    ck("错误信息说明是哪个字段", "昵称" in (r.get_json().get("msg") or "")
       or "字符" in (r.get_json().get("msg") or ""), str(r.get_json()))

    r = c.post("/api/auth/register",
               json={"name": "ok", "email": "not-email", "password": "test123456"})
    ck("非法邮箱被拒 400", r.status_code == 400, str(r.get_json()))

    r = c.post("/api/auth/register",
               json={"name": "ok", "email": "x%d@y.com" % int(time.time()),
                     "password": "123"})
    ck("过短密码被拒 400", r.status_code == 400, str(r.get_json()))

    # ============================================================
    # 4. 文件上传
    # ============================================================
    print("--- 文件上传（HTTP）---")
    from PIL import Image
    ratelimit.LIMITER.reset()

    def png_bytes(w=64, h=64):
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (100, 50, 80)).save(buf, format="PNG")
        return buf.getvalue()

    # 正常上传
    r = c.post("/api/search/image",
               data={"image": (io.BytesIO(png_bytes()), "ok.png")},
               content_type="multipart/form-data")
    ck("正常 PNG 上传被接受", r.status_code == 200, str(r.get_json())[:200])

    # ★ 改后缀：PNG 内容写成 .jpg
    r = c.post("/api/search/image",
               data={"image": (io.BytesIO(png_bytes()), "fake.jpg")},
               content_type="multipart/form-data")
    ck("★ 改后缀上传被拒 400", r.status_code == 400, str(r.get_json())[:200])

    # ★ 伪装成图片的脚本
    r = c.post("/api/search/image",
               data={"image": (io.BytesIO(b"<?php system($_GET[0]); ?>"), "shell.png")},
               content_type="multipart/form-data")
    ck("★ 伪装成 PNG 的脚本被拒 400", r.status_code == 400, str(r.get_json())[:200])

    # 不允许的扩展名
    r = c.post("/api/search/image",
               data={"image": (io.BytesIO(png_bytes()), "x.exe")},
               content_type="multipart/form-data")
    ck("不允许的扩展名被拒 400", r.status_code == 400, str(r.get_json())[:200])

    # ============================================================
    # 5. 上传目录与清理
    # ============================================================
    print("--- 上传目录 ---")
    up_dir = os.path.join(BASE_DIR, "static", "upload_temp")
    from security import upload as _up
    scan = _up.scan_upload_dir(up_dir)
    ck("上传目录已创建", scan["exists"] is True)
    ck("上传的文件数 > 0", scan["count"] > 0, str(scan))
    ck("★ 落盘文件都是 .png（重编码结果）",
       all(f.endswith(".png") for f in os.listdir(up_dir)),
       str(os.listdir(up_dir)[:5]))
    n = _up.cleanup_dir(up_dir, max_age_seconds=0)
    ck("清理生效", n > 0)
    ck("清理后目录为空", len(os.listdir(up_dir)) == 0)

    # ============================================================
    # 6. 安全体检接口
    # ============================================================
    print("--- 体检接口 ---")
    r = c.get("/api/security/health")
    ck("security health 200", r.status_code == 200)
    d = r.get_json()["data"]
    ck("含五个子系统的状态",
       all(k in d for k in ("ratelimit", "csrf", "signature", "upload", "validation")))

    # 清理测试用户
    conn = S._get_db()
    conn.execute("DELETE FROM users WHERE email LIKE 'sec_%@example.com'")
    conn.commit()
    conn.close()

    print("\n安全 HTTP 实测：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
