# -*- coding: utf-8 -*-
"""
安全子系统自检
============================================================
★ 每个断言都对应一个**真实的攻击手法**，不是走过场：
    限流   → 连续请求是否真被拦住
    CSRF   → 跨站 Origin 是否真被拒
    校验   → 超长/类型错/危险字符是否真被拒
    签名   → 篡改/重放/过期是否真被拒
    上传   → ★ 改后缀、伪装魔数、超大图、损坏文件是否真被拒

运行：python security/security_test.py
"""
import os
import sys
import io
import time
import json
import shutil
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

# ★ 限流自检必须隔离状态目录，理由有两条，都是真踩过的坑：
#   ① 可复现性：.env 里 GOV_STATE_BACKEND=file 时，限流计数落在共享
#      状态目录（默认 %TEMP%/srxz_gov_state）。全量自检里前一套用例刚
#      打过 `gov:rl:all:127.0.0.1`（cur=4），本套的"前 3 次放行"断言
#      就会被历史计数带崩 —— 同一份代码时绿时红，自检失去意义。
#   ② 不干扰线上：那个目录也是正在运行的服务用的。自检往里写计数，
#      等于临时改动了真实的限流窗口。
#   所以给本进程一个临时目录，跑完删掉。注意只换目录、不换后端类型：
#   后端选择（memory/file/redis）由 state_file.py、rate_limit_crossproc.py
#   专门覆盖，这里要测的是限流算法本身。
STATE_DIR = tempfile.mkdtemp(prefix="srxz_sectest_")
os.environ["GOV_STATE_DIR"] = STATE_DIR

from security import ratelimit
from security import csrf
from security import validation
from security import signature
from security import upload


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
    # 1. 限流
    # ============================================================
    print("--- 限流 ---")
    rl = ratelimit.RateLimiter()
    # 连续 5 次，限 3 → 前 3 次放行，第 4 次起被拦
    results = [rl.allow("k1", limit=3, window=60)[0] for _ in range(6)]
    ck("超限后被拦", results[:3] == [True, True, True], str(results))
    ck("第 4 次起全部被拦", not any(results[3:]), str(results))
    ok2, retry = rl.allow("k1", limit=3, window=60)
    ck("被拦时给出 Retry-After", not ok2 and retry > 0, "retry=%s" % retry)

    # 不同 key 互不影响
    ck("不同 key 互不影响", rl.allow("k2", limit=3, window=60)[0] is True)

    # 窗口过期后恢复
    # ★ 用轮询而不是固定 sleep：固定等待会因调度抖动而 flaky
    #   （窗口=1 秒时，sleep 1.3s 偶尔仍落在同一个窗口内）。
    rl2 = ratelimit.RateLimiter()
    for _ in range(5):
        rl2.allow("k3", limit=2, window=1)
    recovered = False
    for _ in range(20):                       # 最多等 4 秒
        time.sleep(0.25)
        if rl2.allow("k3", limit=2, window=1)[0]:
            recovered = True
            break
    ck("窗口过期后恢复放行", recovered)

    # 清理机制
    rl3 = ratelimit.RateLimiter(cleanup_interval=0)
    rl3.allow("k4", limit=10, window=60)
    ck("有统计接口", isinstance(rl3.stats(), dict))

    # ============================================================
    # 2. CSRF
    # ============================================================
    print("--- CSRF ---")
    from flask import Flask
    app = Flask(__name__)
    csrf.configure(["https://good.example.com"])
    with app.test_request_context("/api/x", method="POST",
                                  headers={"Origin": "https://good.example.com"}):
        okc, _ = csrf.check_csrf()
        ck("白名单内 Origin 放行", okc)
    # ★ 判定依据是「接口是否声明依赖 Cookie 鉴权」（g._csrf_cookie_auth），
    #   不是「有没有带 Cookie」——
    #   带 Cookie 就校验会把正常的登录/登出一起拦了（浏览器登录后就有 Cookie）。
    from flask import g
    # ① 声明依赖 Cookie 鉴权（refresh / logout 这类）
    with app.test_request_context("/api/x", method="POST",
                                  headers={"Origin": "https://evil.example.com",
                                           "Cookie": "srxz_refresh=abc"}):
        g._csrf_cookie_auth = True
        okc, reason = csrf.check_csrf()
        ck("★ Cookie 鉴权接口的跨站写请求被拒", not okc, reason)
    with app.test_request_context("/api/x", method="POST",
                                  headers={"Origin": "https://evil.example.com",
                                           "Cookie": "other=abc"}):
        g._csrf_cookie_auth = True
        okc, reason = csrf.check_csrf()
        ck("★ 带其它 Cookie 的跨站写请求也被拒", not okc, reason)
    with app.test_request_context("/api/x", method="POST",
                                  headers={"Cookie": "srxz_refresh=abc"}):
        g._csrf_cookie_auth = True
        okc, reason = csrf.check_csrf()
        ck("★ 无 Origin/Referer 的写请求被拒", not okc, reason)
    with app.test_request_context("/api/x", method="POST",
                                  headers={"Origin": "https://good.example.com",
                                           "Cookie": "srxz_refresh=abc"}):
        g._csrf_cookie_auth = True
        okc, _ = csrf.check_csrf()
        ck("Cookie 鉴权接口的同源写请求放行", okc)
    # ② 声明不依赖 Cookie（Bearer 鉴权）
    with app.test_request_context("/api/x", method="POST",
                                  headers={"Origin": "https://evil.example.com"}):
        g._csrf_cookie_auth = False
        okc, _ = csrf.check_csrf()
        ck("Bearer 鉴权接口免疫 CSRF", okc)
    with app.test_request_context("/api/x", method="GET",
                                  headers={"Origin": "https://evil.example.com",
                                           "Cookie": "srxz_refresh=abc"}):
        g._csrf_cookie_auth = True
        okc, _ = csrf.check_csrf()
        ck("GET 是安全方法，放行", okc)

    # ★★ 同源判定必须**连端口一起比**（origin = scheme + host + port）
    #   实测踩过：只比主机名时，「另一个端口的站点」发来的跨站请求被判同源而放行。
    #   本地开发同机多端口正好能复现，真实攻击同样能绕过。
    _origin_cases = [
        ("http://127.0.0.1:5000", "127.0.0.1:5000", True, "同源同端口"),
        ("http://127.0.0.1:5999", "127.0.0.1:5000", False, "★ 同主机不同端口"),
        ("https://suranova.com", "suranova.com", True, "生产同域"),
        ("https://evil.example.com", "suranova.com", False, "陌生站"),
        ("https://good.example.com", "suranova.com", True, "白名单"),
        ("https://www.suranova.com", "suranova.com", True, "www 子域"),
        ("https://suranova.com", "suranova.com:8080", True, "反代未设 Host 头"),
    ]
    for _o, _h, _expect, _label in _origin_cases:
        with app.test_request_context("/api/x", method="POST",
                                      headers={"Origin": _o, "Host": _h}):
            g._csrf_cookie_auth = True
            okc, _r = csrf.check_csrf()
            ck("同源判定：%s" % _label, okc == _expect,
               "%s 期望%s 实际%s" % (_o, _expect, okc))

    # ============================================================
    # 3. 输入校验
    # ============================================================
    print("--- 输入校验 ---")
    v = validation.Validator()
    v.str("正常值", "f", min_len=1, max_len=10)
    ck("正常字符串通过", not v.failed)

    v = validation.Validator()
    v.str("x" * 100, "f", max_len=10)
    ck("超长字符串被拒", v.failed)

    v = validation.Validator()
    v.int("abc", "f")
    ck("非整数被拒", v.failed)

    v = validation.Validator()
    v.int(999999, "f", max_value=100)
    ck("超范围整数被拒", v.failed)

    v = validation.Validator()
    v.email("not-an-email")
    ck("非法邮箱被拒", v.failed)

    v = validation.Validator()
    v.email("a@b.com")
    ck("正常邮箱通过", not v.failed)

    v = validation.Validator()
    v.enum("恶意", "f", allowed=["安全"])
    ck("枚举外的值被拒", v.failed)

    v = validation.Validator()
    v.str("<script>alert(1)</script>", "f")
    ck("★ 脚本注入被拒", v.failed)

    v = validation.Validator()
    v.str("../../etc/passwd", "f")
    ck("★ 路径穿越被拒", v.failed)

    v = validation.Validator()
    v.array(["a"] * 200, "f", max_len=100)
    ck("超长数组被拒", v.failed)

    # 转义
    esc = validation.escape('<img src=x onerror="alert(1)">')
    ck("HTML 转义生效", "<" not in esc and "&lt;" in esc, esc[:40])

    # 控制字符
    ck("控制字符被清除", "\x00" not in validation.strip_control("a\x00b"))

    # ============================================================
    # 4. 接口签名
    # ============================================================
    print("--- 接口签名 ---")
    secret = "sign-test-secret"
    ts = int(time.time())
    nonce = "abc123"
    sig = signature.sign("POST", "/api/x", ts, nonce, b"body", secret)
    ck("签名是 hex", len(sig) == 64)

    okv, msg = signature.verify("POST", "/api/x", b"body",
                                {"X-Sign-Timestamp": str(ts),
                                 "X-Sign-Nonce": nonce,
                                 "X-Sign-Signature": sig},
                                secret=secret, check_nonce=False)
    ck("正确签名通过", okv, msg)

    okv, msg = signature.verify("POST", "/api/x", b"TAMPERED",
                                {"X-Sign-Timestamp": str(ts),
                                 "X-Sign-Nonce": nonce,
                                 "X-Sign-Signature": sig},
                                secret=secret, check_nonce=False)
    ck("★ body 被篡改 → 验签失败", not okv, msg)

    okv, msg = signature.verify("GET", "/api/x", b"body",
                                {"X-Sign-Timestamp": str(ts),
                                 "X-Sign-Nonce": nonce,
                                 "X-Sign-Signature": sig},
                                secret=secret, check_nonce=False)
    ck("★ method 被改 → 验签失败", not okv, msg)

    okv, msg = signature.verify("POST", "/api/x", b"body",
                                {"X-Sign-Timestamp": str(ts),
                                 "X-Sign-Nonce": nonce,
                                 "X-Sign-Signature": sig},
                                secret="wrong-secret", check_nonce=False)
    ck("★ 错密钥 → 验签失败", not okv, msg)

    # 时间戳过期
    old_ts = ts - 1000
    old_sig = signature.sign("POST", "/api/x", old_ts, nonce, b"body", secret)
    okv, msg = signature.verify("POST", "/api/x", b"body",
                                {"X-Sign-Timestamp": str(old_ts),
                                 "X-Sign-Nonce": nonce,
                                 "X-Sign-Signature": old_sig},
                                secret=secret, window=300, check_nonce=False)
    ck("★ 过期时间戳被拒", not okv, msg)

    # 缺头
    okv, msg = signature.verify("POST", "/api/x", b"body", {}, secret=secret)
    ck("缺签名头被拒", not okv)

    # nonce 重放
    n2 = "replay-nonce-1"
    s2 = signature.sign("POST", "/api/x", ts, n2, b"body", secret)
    h2 = {"X-Sign-Timestamp": str(ts), "X-Sign-Nonce": n2, "X-Sign-Signature": s2}
    okv, _ = signature.verify("POST", "/api/x", b"body", h2, secret=secret,
                               check_nonce=True)
    ck("首次 nonce 通过", okv)
    okv, msg = signature.verify("POST", "/api/x", b"body", h2, secret=secret,
                                check_nonce=True)
    ck("★ nonce 重放被拒", not okv, msg)

    # ============================================================
    # 5. 文件上传
    # ============================================================
    print("--- 文件上传 ---")
    from PIL import Image

    def make_png(w=64, h=64, color=(120, 30, 60)):
        buf = io.BytesIO()
        Image.new("RGB", (w, h), color).save(buf, format="PNG")
        return buf.getvalue()

    good = make_png()
    try:
        ext, fmt, w, h = upload.validate_image(good, "test.png")
        ck("正常 PNG 通过校验", ext == ".png" and fmt == "PNG" and w == 64)
    except upload.UploadError as e:
        ck("正常 PNG 通过校验", False, e.message)

    # ★ 改后缀：把 PNG 改名成 .jpg
    try:
        upload.validate_image(good, "test.jpg")
        ck("★ 改后缀（PNG→.jpg）被拒", False)
    except upload.UploadError as e:
        ck("★ 改后缀（PNG→.jpg）被拒", True, e.message)

    # ★ 伪装成图片的文本
    try:
        upload.validate_image(b"<?php system($_GET[0]); ?>", "shell.png")
        ck("★ 伪装成 PNG 的脚本被拒", False)
    except upload.UploadError as e:
        ck("★ 伪装成 PNG 的脚本被拒", True, e.message)

    # ★ 伪装成图片的脚本（改后缀也躲不过）
    try:
        upload.validate_image(b"<?php system($_GET[0]); ?>", "shell.jpg")
        ck("★ 伪装成 JPG 的脚本被拒", False)
    except upload.UploadError as e:
        ck("★ 伪装成 JPG 的脚本被拒", True, e.message)

    # 不允许的扩展名
    try:
        upload.validate_image(good, "test.exe")
        ck("不允许的扩展名被拒", False)
    except upload.UploadError as e:
        ck("不允许的扩展名被拒", True, e.message)

    # ★ 尺寸过小
    try:
        upload.validate_image(make_png(2, 2), "tiny.png")
        ck("★ 过小的图片被拒", False)
    except upload.UploadError as e:
        ck("★ 过小的图片被拒", True, e.message)

    # ★ 超过总像素上限
    try:
        upload.validate_image(make_png(7000, 7000), "huge.png")
        ck("★ 超大像素图被拒", False)
    except upload.UploadError as e:
        ck("★ 超大像素图被拒", True, e.message)

    # ★ 超过字节上限
    try:
        upload.validate_image(good, "big.png", max_bytes=10)
        ck("★ 超过大小上限被拒", False)
    except upload.UploadError as e:
        ck("★ 超过大小上限被拒", True, e.message)

    # 损坏的 JPEG（头对但内容坏）
    broken = b"\xff\xd8\xff" + b"garbage" * 100
    try:
        upload.validate_image(broken, "broken.jpg")
        ck("★ 损坏的 JPEG 被拒", False)
    except upload.UploadError as e:
        ck("★ 损坏的 JPEG 被拒", True, e.message)

    # ★ 重编码：原始字节里的附加内容应消失
    tainted = good + b"\x00TRAILING_PAYLOAD"
    try:
        png_bytes = upload.reencode_as_png(tainted)
        ck("★ 重编码后原始附加内容消失",
           b"TRAILING_PAYLOAD" not in png_bytes)
    except Exception as e:                       # noqa: BLE001
        ck("★ 重编码后原始附加内容消失", False, str(e))

    # 落盘：文件名不含原始名、扩展名固定 png
    import tempfile
    tmpd = tempfile.mkdtemp(prefix="upload_test_")
    try:
        path, meta = upload.safe_save(good, "../../evil name.png", tmpd)
        ck("落盘成功", os.path.exists(path))
        ck("★ 文件名不含原始名", "evil" not in os.path.basename(path))
        ck("★ 文件名不含路径分隔符",
           os.sep not in os.path.basename(path) and ".." not in os.path.basename(path))
        ck("★ 落盘扩展名固定为 .png", path.endswith(".png"))
        ck("落盘文件在目标目录内",
           os.path.realpath(path).startswith(os.path.realpath(tmpd) + os.sep))
        # 清理
        n = upload.cleanup_dir(tmpd, max_age_seconds=0)
        ck("清理目录生效", n >= 1 and not os.path.exists(path))
        # 扫描目录（必须在删目录之前）
        scan = upload.scan_upload_dir(tmpd)
        ck("扫描目录可用", scan["exists"] is True)
    finally:
        import shutil
        shutil.rmtree(tmpd, ignore_errors=True)

    print("\n安全自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    try:
        ok, fail = selftest()
    finally:
        # 隔离状态目录用完即删，不在 %TEMP% 里留垃圾
        shutil.rmtree(STATE_DIR, ignore_errors=True)
    raise SystemExit(1 if fail else 0)
