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


# ============================================================
# 探针路由：验证「未捕获异常」是否被统一收口成 JSON。
# ★ 必须在发出第一个请求**之前**注册 —— Flask 在首次请求后禁止再注册路由
#   （RuntimeError: setup method 'route' can no longer be called）。
# ★ 异常消息里故意塞一个假密钥，用来断言它**不会**出现在响应体里。
# ============================================================
@S.app.route("/api/__probe_boom")
def _probe_boom():
    raise RuntimeError("probe failure /secret=DO-NOT-LEAK")


@S.app.route("/api/__probe_abort403")
def _probe_abort403():
    from flask import abort
    abort(403)


@S.app.route("/__probe_boom_page")
def _probe_boom_page():
    raise RuntimeError("page boom")


def selftest():
    ok, fail = 0, 0

    def ck(label, cond, detail=""):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s%s" % (label, (" - " + str(detail)) if detail else ""))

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

    # ★ 修复链的残片上传是**第二个**公开上传口，同一套闸必须同样生效。
    #   只测拒绝路径：拒绝发生在解码之前，不会触发 CLIP 编码（省 10 秒）。
    print("--- 修复链残片上传 ---")
    ratelimit.LIMITER.reset()
    r = c.post("/api/repair/identify",
               data={"image": (io.BytesIO(png_bytes()), "fake.jpg")},
               content_type="multipart/form-data")
    ck("修复链：改后缀上传被拒 400", r.status_code == 400, str(r.get_json())[:200])
    r = c.post("/api/repair/identify",
               data={"image": (io.BytesIO(b"<?php system($_GET[0]); ?>"), "shell.png")},
               content_type="multipart/form-data")
    ck("修复链：伪装成 PNG 的脚本被拒 400", r.status_code == 400, str(r.get_json())[:200])
    r = c.post("/api/repair/identify",
               data={"image": (io.BytesIO(png_bytes()), "x.exe")},
               content_type="multipart/form-data")
    ck("修复链：不允许的扩展名被拒 400", r.status_code == 400, str(r.get_json())[:200])
    # 缺文件 / 空文件
    r = c.post("/api/repair/identify", data={})
    ck("修复链：缺文件 400", r.status_code == 400, str(r.get_json())[:200])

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

    # ============================================================
    # 7. 健康探针与异常收口（生产加固）
    # ============================================================
    print("--- 健康探针与异常收口 ---")
    r = c.get("/health")
    d = r.get_json() or {}
    ck("health 200", r.status_code == 200)
    ck("health 报 uptime 与 pid", isinstance(d.get("uptimeSec"), int) and d.get("pid"))
    # ★ health 必须极轻：一旦它查库/加载模型，探活就变成压测。
    #   用「响应体里没有任何依赖明细」作为代理断言（比计时稳定）。
    ck("health 不查依赖（无 checks/patterns 字段）",
       "checks" not in d and "patterns" not in d, str(sorted(d.keys())))
    ck("health 响应体足够小（<300 字节，证明没带明细）", len(r.data) < 300, len(r.data))

    r = c.get("/ready")
    d = r.get_json() or {}
    ck("ready 200", r.status_code == 200)
    ck("ready 依赖项都检查了（库/向量/可写/限速状态共享）",
       {"patternDb", "imageVectors", "writable",
        "stateBackend"} <= set((d.get("checks") or {}).keys()),
       str(sorted((d.get("checks") or {}).keys())))
    _sb = (d.get("checks") or {}).get("stateBackend") or {}
    ck("ready 报出限速状态后端是否跨进程共享（多 worker 静默违约要能看见）",
       "shared" in _sb and "backend" in _sb, _sb)
    from db import store as _store  # server 已加载 .env，此处同进程共享 MySQL 配置
    _live_n = _store.count_patterns()
    ck("ready 的 patternDb 条数与正式区一致（跟库实时对账，不写死）",
       (d.get("checks") or {}).get("patternDb", {}).get("patterns") == _live_n,
       (d.get("checks") or {}).get("patternDb"))
    ck("ready 与 health 是分开的两个端点（ready 有 checks，health 没有）",
       "checks" in d)

    # 未捕获异常：必须回 JSON，且**不能泄露堆栈或异常原文**
    r = c.get("/api/__probe_boom")
    raw = r.data.decode("utf-8", "ignore")
    ck("api 未捕获异常 → 500", r.status_code == 500)
    ck("api 未捕获异常 → JSON 而不是 HTML",
       (r.content_type or "").startswith("application/json"), r.content_type)
    ck("响应体不含异常原文/假密钥", "DO-NOT-LEAK" not in raw and "RuntimeError" not in raw)
    ck("响应体不含堆栈片段", "Traceback" not in raw and "File \"" not in raw)
    ck("500 带 requestId（用户能报给管理员）",
       bool((r.get_json() or {}).get("requestId")))
    # 客户端自带 X-Request-Id 时应沿用，方便和服务端日志对上
    r = c.get("/api/__probe_boom", headers={"X-Request-Id": "probe-rid-001"})
    ck("沿用客户端传入的 X-Request-Id",
       (r.get_json() or {}).get("requestId") == "probe-rid-001",
       (r.get_json() or {}).get("requestId"))

    # abort() 是「有意抛的」，要按状态码规范返回，不能被当成 500
    r = c.get("/api/__probe_abort403")
    ck("api abort(403) → 403 JSON", r.status_code == 403
       and (r.content_type or "").startswith("application/json")
       and (r.get_json() or {}).get("code") == 403,
       (r.status_code, r.content_type))

    # 页面路由不受影响：非 /api 的未捕获异常仍走浏览器友好的 HTML
    r = c.get("/__probe_boom_page")
    ck("非 api 路径的未捕获异常仍是 HTML（不污染页面路由）",
       r.status_code == 500 and "text/html" in (r.content_type or ""), r.content_type)

    # 原本的 404 契约不能被 Exception handler 抢走，而且必须分两类
    r = c.get("/api/definitely-not-exist-xyz")
    ck("api 404 仍返回 JSON", r.status_code == 404
       and (r.content_type or "").startswith("application/json"))
    ck("api 404 文案可诊断（含路径，不是笼统的「资源不存在」）",
       "接口不存在" in ((r.get_json() or {}).get("msg") or "")
       and "/api/definitely-not-exist-xyz" in ((r.get_json() or {}).get("msg") or ""),
       (r.get_json() or {}).get("msg"))

    # ★ 安全属性：管理前缀内的 404 必须和「网关鉴权失败」长得一模一样。
    #   只要能靠文案/状态码区分这两者，隐形入口就能被枚举出来。
    #   （这个断言能抓住「有人把 404 handler 改成统一文案」这类回归。）
    from admin import gateway as _gw
    _prefix = _gw.PATH_PREFIX
    r_probe = c.get(_prefix + "/__no_such_admin_path__")
    r_gate = c.get(_prefix + "/api/governance/overview")     # 不带 Gate Key
    ck("管理前缀内 404 与网关失败状态码一致",
       r_probe.status_code == r_gate.status_code == 404,
       (r_probe.status_code, r_gate.status_code))
    ck("管理前缀内 404 与网关失败响应体完全一致（不可枚举）",
       r_probe.get_json() == r_gate.get_json(),
       (r_probe.get_json(), r_gate.get_json()))
    ck("管理前缀内的 404 不泄露「这是管理端」",
       "接口不存在" not in ((r_probe.get_json() or {}).get("msg") or ""),
       (r_probe.get_json() or {}).get("msg"))
    # ★ 换 method 也不能变成 405：否则「路径存在」与「路径不存在」在外部可观测，
    #   攻击者光靠翻 GET/POST 就能把隐形入口下的子路径枚举出来。
    r_post = c.post(_prefix + "/api/governance/overview")
    ck("管理前缀内换 method 仍回 404（不能靠 405 枚举子路径）",
       r_post.status_code == 404 and r_post.get_json() == r_gate.get_json(),
       (r_post.status_code, r_post.get_json()))

    r = c.post("/health")
    ck("health 用 POST → 405 且是 JSON", r.status_code == 405
       and (r.content_type or "").startswith("application/json"),
       (r.status_code, r.content_type))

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
