# -*- coding: utf-8 -*-
"""
部署形态模拟：验证「绑到数据库」后线上仍然正常
============================================================
★ 为什么需要这个测试：
    绑定纹样数据到数据库后，首页**不能**再由 nginx 直接伺服静态文件 ——
    静态文件里的 `__PATTERN_DATA_JSON__` 占位符没人替换 → 纹样库全空。
    所以 nginx 的 `location = /` 与 SPA 兜底都改成反代给后端。

    这个脚本用本地的一个模拟 nginx 路由规则的服务器，把两种形态各跑一遍：
      ① 本地形态：后端伺服 frontend/public/pages/index.html（资源无前缀）
      ② 部署形态：后端伺服根目录 index.html（资源带前缀，nginx 直出）

    重点验证：
      · 首页拿到的是**注入过的**数据（不是占位符）
      · 页面引用的静态资源路径与伺服方式**匹配**（否则全 404）
      · 资源真的能取到（模拟 nginx 的 web root 映射）

运行：python db/deploy_sim.py
"""
import os
import sys
import re
import threading
import http.server
import socketserver
import urllib.request

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

WEB_ROOT = BASE_DIR          # 部署形态的 nginx web root = 项目根


def _start_mock_nginx(port):
    """
    起一个模拟 nginx 的静态服务器（只伺服 web root 下的文件）。
    部署形态下 nginx 从项目根伺服 /frontend/public/pages/... 等路径。
    """
    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=WEB_ROOT, **kw)

        def log_message(self, *a):
            pass

    socketserver.TCPServer.allow_reuse_address = True
    httpd = socketserver.TCPServer(("127.0.0.1", port), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def _fetch(url, timeout=30):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace")


def _check_page(html, label, expect_prefix):
    """检查页面：占位符已替换、数据已注入、资源路径与形态匹配。"""
    ok = True
    print("  [%s] 页面检查" % label)

    # 1. 占位符必须已被替换
    left = re.findall(r"__PATTERN_[A-Z_]+__", html)
    # __PATTERN_META__ 等是变量名不是占位符，排除
    left = [x for x in left if x.endswith("_JSON__") or x.endswith("_VALUE__")]
    if left:
        print("       FAIL 残留未替换占位符: %s" % set(left))
        ok = False
    else:
        print("       OK   无残留占位符")

    # 2. 数据来源必须是 db
    m = re.search(r"window\.__PATTERN_SOURCE__ = '([^']*)'", html)
    src = m.group(1) if m else None
    if src == "db":
        print("       OK   数据来源 = db")
    else:
        print("       FAIL 数据来源 = %r（应为 db）" % src)
        ok = False

    # 3. patternData 条数
    m2 = re.search(r"const patternData = (\[.*?\]);\n", html, re.S)
    n = -1
    if m2:
        import json
        try:
            n = len(json.loads(m2.group(1)))
        except Exception:
            n = -1
    if n > 0:
        print("       OK   patternData %d 条" % n)
    else:
        print("       FAIL patternData 条数异常: %d" % n)
        ok = False

    # 4. 资源路径前缀必须与形态匹配
    m3 = re.search(r'src="([^"]*chart\.umd[^"]*)"', html)
    ref = m3.group(1) if m3 else ""
    has_prefix = "frontend/public/pages/" in ref
    if has_prefix == expect_prefix:
        print("       OK   资源路径形态匹配: %s" % (ref or "(未找到)"))
    else:
        print("       FAIL 资源路径形态不符: %s（期望带前缀=%s）" % (ref, expect_prefix))
        ok = False
    return ok, ref, n


def run_local_form():
    """① 本地形态：后端伺服 frontend/public/pages/index.html"""
    print("\n=== ① 本地形态（后端伺服无前缀版）===")
    os.environ.pop("INDEX_STYLE", None)
    import importlib
    import server
    importlib.reload(server)
    c = server.app.test_client()
    r = c.get("/")
    html = r.get_data(as_text=True)
    ok, ref, n = _check_page(html, "local", expect_prefix=False)
    # 本地：资源由后端伺服，取一个验证
    if ref:
        path = "/" + ref.lstrip("./")
        rr = c.get(path)
        print("       %s 资源 %s -> %s" % ("OK  " if rr.status_code == 200 else "FAIL",
                                        path, rr.status_code))
        if rr.status_code != 200:
            ok = False
    return ok


def run_deploy_form(mock_port=8099):
    """② 部署形态：后端伺服根目录 index.html，静态资源由 mock nginx 出"""
    print("\n=== ② 部署形态（后端伺服带前缀版 + mock nginx 出静态）===")
    httpd = _start_mock_nginx(mock_port)
    try:
        os.environ["INDEX_STYLE"] = "deploy"
        import importlib
        import server
        importlib.reload(server)
        c = server.app.test_client()
        r = c.get("/")
        html = r.get_data(as_text=True)
        ok, ref, n = _check_page(html, "deploy", expect_prefix=True)
        if ref:
            # mock nginx 从项目根伺服
            url = "http://127.0.0.1:%d/%s" % (mock_port, ref.lstrip("./"))
            try:
                st, body = _fetch(url)
                print("       %s mock nginx 资源 %s -> %s（%d 字节）"
                      % ("OK  " if st == 200 else "FAIL", ref, st, len(body)))
                if st != 200:
                    ok = False
            except Exception as exc:
                print("       FAIL 取资源异常 %s: %s" % (ref, exc))
                ok = False
        # 数据库接口也要通
        rr = c.get("/api/search/health")
        print("       %s /api/search/health -> %s"
              % ("OK  " if rr.status_code == 200 else "FAIL", rr.status_code))
        if rr.status_code != 200:
            ok = False
        return ok
    finally:
        httpd.shutdown()
        os.environ.pop("INDEX_STYLE", None)


def main():
    print("=" * 60)
    print("部署形态模拟：绑库后的首页可用性")
    print("=" * 60)
    ok1 = run_local_form()
    ok2 = run_deploy_form()
    print("\n" + "=" * 60)
    total_ok = ok1 and ok2
    print("结果：%s" % ("全部通过 ✓" if total_ok else "有失败项 ✗"))
    return 0 if total_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
