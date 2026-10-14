# -*- coding: utf-8 -*-
"""
http_stress.py —— 真实 HTTP 并发压测（跨进程起真实服务）

与 stress_test.py 的区别：
  stress_test.py  进程内直接调函数，测的是业务逻辑与并发安全
  http_stress.py起真实 Flask 服务 + 真实 socket，测的是端到端可用性

这是部署前必须过的关：test_client 绕过 WSGI 层，无法暴露
- threaded=False 导致的请求串行阻塞
- 大文件传输 / 分块问题
- 真实 socket 层面的异常

运行：<venv>/Scripts/python.py http_stress.py [并发数] [轮次]
"""
from __future__ import annotations

import io
import multiprocessing
import os
import socket
import sys
import threading
import time

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = 5199

PRESETS = ["flat", "round", "vee", "chisel", "gouge", "needle"]


def _serve(port: int) -> None:
    """子进程入口：启动真实 Flask 服务。"""
    sys.path.insert(0, ROOT)
    import server
    server.app.run(host="127.0.0.1", port=port, threaded=True,
                   debug=False, use_reloader=False)


def wait_port(port: int, timeout: float = 30.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def png_bytes(seed: int, size: int = 140) -> bytes:
    from PIL import Image
    img = np.full((size, size, 3), (30, 45, 90), dtype=np.uint8)
    yy, xx = np.mgrid[0:size, 0:size]
    img[np.hypot(xx - size / 2, yy - size / 2) < 26 + seed % 14] = (240, 238, 232)
    b = io.BytesIO()
    Image.fromarray(img).save(b, "PNG")
    return b.getvalue()


def main() -> int:
    n_threads = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 4

    import requests

    proc = multiprocessing.Process(target=_serve, args=(PORT,), daemon=True)
    proc.start()
    if not wait_port(PORT):
        print("服务启动失败")
        proc.terminate()
        return 1
    print(f"真实服务已就绪127.0.0.1:{PORT}\n")

    # 本地测试必须绕过系统代理，否则 502/PROXY 干扰判定
    sess = requests.Session()
    sess.trust_env = False
    base = f"http://127.0.0.1:{PORT}"
    fails = []

    def ck(name, cond, detail=""):
        print(("  [OK] " if cond else "  [FAIL] ") + name + (f" - {detail}" if detail else ""))
        if not cond:
            fails.append(name)

    # ---- 1. 健康检查 ----
    try:
        r = sess.get(f"{base}/api/carve/health", timeout=10)
        ctype = r.headers.get("Content-Type", "")
        ck("健康检查(200+JSON)", r.status_code == 200 and "json" in ctype,
           f"{r.status_code} {ctype.split(';')[0]} {r.text[:60]}")
        j = r.json() if "json" in ctype else {}
        ck("健康检查含限流信息", "limits" in j and j["limits"]["maxUploadMB"] > 0,
           f"{j.get('limits')}")
    except Exception as e:
        print(f"  [FAIL] 健康检查异常 {type(e).__name__}: {str(e)[:80]}")
        proc.terminate()
        return 1

    # ---- 2. 预设接口 ----
    try:
        r = sess.get(f"{base}/api/carve/presets", timeout=10)
        ps = r.json().get("presets", []) if "json" in r.headers.get("Content-Type", "") else []
        ck("预设接口", r.status_code == 200 and len(ps) >= 4, f"{len(ps)} 把刻刀")
    except Exception as e:
        ck("预设接口", False, f"{type(e).__name__}: {str(e)[:40]}")

    # ---- 3. 静态页可访问（多人同时打开首页）----
    try:
        r = sess.get(base + "/", timeout=15)
        ck("首页可访问", r.status_code == 200 and len(r.content) > 100000,
           f"{len(r.content)//1024}KB")
    except Exception as e:
        ck("首页可访问", False, type(e).__name__)

    # ---- 4. 并发建模 ----
    print(f"\n并发建模：{n_threads} 线程 × {rounds} 轮 = {n_threads*rounds} 次")
    errs: list = []
    times: list = []
    lock = threading.Lock()

    def worker(k: int) -> None:
        for r in range(rounds):
            t0 = time.perf_counter()
            try:
                resp = sess.post(
                    f"{base}/api/carve/board",
                    files={"image": ("p.png", png_bytes(k * 10 + r), "image/png")},
                    data={"tolerance": str(r % 5), "depth": "2.5",
                          "presetKey": PRESETS[k % len(PRESETS)]},
                    timeout=40)
                with lock:
                    times.append(time.perf_counter() - t0)
                if resp.status_code == 200:
                    if resp.content[:4] != b"glTF":
                        errs.append(f"#{k} GLB 魔数错误")
                    if not resp.headers.get("X-Closed") == "1":
                        errs.append(f"#{k} 模型未闭合")
                elif resp.status_code != 422:
                    errs.append(f"#{k} HTTP {resp.status_code}: {resp.text[:50]}")
            except Exception as e:
                errs.append(f"#{k} {type(e).__name__}: {str(e)[:50]}")

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    t_start = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    wall = time.perf_counter() - t_start

    ck("并发无错误", not errs, f"{len(errs)} 错误 / {n_threads*rounds} 次")
    for e in errs[:5]:
        print(f"       {e}")
    if times:
        avg = sum(times) / len(times)
        print(f"       墙钟 {wall:.2f}s | 平均 {avg*1000:.0f}ms | 最慢 {max(times)*1000:.0f}ms")
        ck("平均响应 < 3s", avg < 3.0, f"{avg*1000:.0f}ms")

    # ---- 5. 并发下预设隔离（换刀必须产出不同几何）----
    seen: dict = {}

    def w2(k: int) -> None:
        key = ["flat", "round", "vee", "gouge"][k]
        for _ in range(3):
            try:
                r = sess.post(
                    f"{base}/api/carve/board",
                    files={"image": ("p.png", png_bytes(7), "image/png")},
                    data={"tolerance": "3", "presetKey": key}, timeout=40)
                if r.status_code == 200:
                    with lock:
                        # 用完整内容 + 响应头共同判定，排除"同一模型误判为不同"
                        sig = (r.content, r.headers.get("X-Max-Carve"),
                               r.headers.get("X-Preset"))
                        seen.setdefault(key, set()).add(sig)
            except Exception:
                pass

    ths = [threading.Thread(target=w2, args=(i,)) for i in range(4)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    ck("并发预设隔离（每次结果一致）",
       bool(seen) and all(len(v) == 1 for v in seen.values()),
       f"{ {k: len(v) for k, v in sorted(seen.items())} }")
    # 槽深应随刀法不同而不同：圆口/大扁刀刻得浅，錾刀刻得深
    carves = {k: list(v)[0][1] for k, v in seen.items() if v}
    ck("不同刻刀槽深不同", len(set(carves.values())) >= 3,
       f"槽深 {carves}")
    ck("刀法差异幅度合理",
       bool(carves) and max(float(v) for v in carves.values())
       > min(float(v) for v in carves.values()) * 1.15,
       "最深处应显著浅于最细处")

    # ---- 6. 恶意/异常输入（真实 HTTP）----
    print("\n--- 异常输入（真实 HTTP）---")
    bad_cases = [
        ("空 body", None, {}),
        ("非图片", b"not-an-image", {}),
        ("超大图(12MB)", b"\x89PNG" + b"\x00" * 12 * 1024 * 1024, {}),
        ("深度越界", png_bytes(1), {"depth": "999"}),
        ("分段越界", png_bytes(1), {"tolerance": "9", "depth": "9"}),
        ("未知预设", png_bytes(1), {"presetKey": "nonexistent-tool"}),
    ]
    for name, payload, form in bad_cases:
        try:
            files = {"image": ("p.png", payload, "image/png")} if payload else {}
            r = sess.post(f"{base}/api/carve/board", files=files, data=form, timeout=30)
            ct = r.headers.get("Content-Type", "")
            # 未知预设应静默回退默认刀（200 + GLB），而非报错
            if name == "未知预设":
                ck(name, r.status_code == 200 and r.content[:4] == b"glTF"
                   and r.headers.get("X-Preset") == "flat",
                   f"{r.status_code} 回退至 {r.headers.get('X-Preset')}")
                continue
            # 其余非法输入必须 4xx + JSON，绝不能 500
            ck(name, r.status_code in (400, 413, 422) and "json" in ct,
               f"{r.status_code} {ct.split(';')[0]}")
        except Exception as e:
            ck(name, False, f"{type(e).__name__}: {str(e)[:40]}")

    # ---- 7. 服务存活（压测后仍健康）----
    try:
        r = sess.get(f"{base}/api/carve/health", timeout=10)
        ck("压测后服务仍健康", r.status_code == 200)
    except Exception as e:
        ck("压测后服务仍健康", False, type(e).__name__)

    proc.terminate()
    print("\n" + "=" * 50)
    if fails:
        print(f"{len(fails)}/{len(set(fails))} 项失败:")
        for f in dict.fromkeys(fails):
            print("  - " + f)
        return 1
    print("全部通过 —— 真实 HTTP 并发可用")
    return 0


if __name__ == "__main__":
    sys.exit(main())