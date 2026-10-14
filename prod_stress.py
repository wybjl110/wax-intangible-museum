# -*- coding: utf-8 -*-
"""
prod_stress.py —— 生产模式（waitress / 多进程）并发压测

与 http_stress.py 的区别：后者用 Flask 开发服务器，本脚本用 waitress
（生产 WSGI 服务器），验证真实部署形态下的并发表现。

运行：<venv>/Scripts/python.py prod_stress.py [并发数] [轮次]
"""
from __future__ import annotations

import io
import multiprocessing
import os
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = 5220

PRESETS = ["flat", "round", "vee", "chisel", "gouge", "needle"]


def _waitress(port: int) -> None:
    """子进程入口：以 waitress 启动生产配置。"""
    sys.path.insert(0, ROOT)
    from waitress import serve

    import server
    serve(server.app, host="127.0.0.1", port=port, threads=8,
          max_request_body_size=8 * 1024 * 1024 + 64 * 1024,
          channel_timeout=120)


def _wait(port: int, timeout: float = 30.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def png_bytes(seed: int, size: int = 140) -> bytes:
    """生成测试纹样图（靛蓝底白花）。"""
    import numpy as np
    from PIL import Image
    img = np.full((size, size, 3), (30, 45, 90), dtype=np.uint8)
    yy, xx = np.mgrid[0:size, 0:size]
    img[np.hypot(xx - size / 2, yy - size / 2) < 26 + seed % 14] = (240, 238, 232)
    b = io.BytesIO()
    Image.fromarray(img).save(b, "PNG")
    return b.getvalue()


def main() -> int:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 4

    import requests
    sess = requests.Session()
    sess.trust_env = False
    base = f"http://127.0.0.1:{PORT}"

    proc = multiprocessing.Process(target=_waitress, args=(PORT,), daemon=True)
    proc.start()
    if not _wait(PORT):
        print("waitress 启动失败")
        proc.terminate()
        return 1
    print(f"waitress 生产模式已就绪 127.0.0.1:{PORT}（8 线程）\n")

    fails = []

    def ck(name, cond, detail=""):
        print(("  [OK] " if cond else "  [FAIL] ") + name + (f" - {detail}" if detail else ""))
        if not cond:
            fails.append(name)

    try:
        r = sess.get(f"{base}/api/carve/health", timeout=10)
        ck("健康检查", r.status_code == 200)
    except Exception as e:
        ck("健康检查", False, type(e).__name__)
        proc.terminate()
        return 1

    # ---- 并发建模 ----
    errs: list = []
    times: list = []
    lock = threading.Lock()

    def worker(k: int) -> None:
        for j in range(rounds):
            t0 = time.perf_counter()
            try:
                resp = sess.post(
                    f"{base}/api/carve/board",
                    files={"image": ("p.png", png_bytes(k * 10 + j), "image/png")},
                    data={"tolerance": str(j % 5), "depth": "2.5",
                          "presetKey": PRESETS[k % len(PRESETS)]},
                    timeout=40)
                with lock:
                    times.append(time.perf_counter() - t0)
                if resp.status_code == 200 and resp.content[:4] != b"glTF":
                    errs.append(f"#{k} 魔数错")
                elif resp.status_code not in (200, 422):
                    errs.append(f"#{k} HTTP {resp.status_code}")
            except Exception as e:
                errs.append(f"#{k} {type(e).__name__}")

    ths = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    t0 = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    wall = time.perf_counter() - t0

    ck("并发建模无错误", not errs, f"{len(errs)} 错误 / {n*rounds} 次")
    for e in errs[:5]:
        print(f"       {e}")
    if times:
        avg = sum(times) / len(times)
        print(f"       墙钟 {wall:.2f}s | 平均 {avg*1000:.0f}ms | 最慢 {max(times)*1000:.0f}ms")

    # ---- 首页并发（多人同时打开）----
    home_err: list = []

    def home() -> None:
        for _ in range(5):
            try:
                r = sess.get(base + "/", timeout=25)
                if r.status_code != 200:
                    home_err.append(r.status_code)
            except Exception as e:
                home_err.append(type(e).__name__)

    ths = [threading.Thread(target=home) for _ in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    ck("首页并发访问", not home_err, f"8线程×5次，错误 {len(home_err)}")

    # ---- STL 导出并发 ----
    stl_err: list = []

    def exp(k: int) -> None:
        try:
            r = sess.post(f"{base}/api/carve/stl",
                          files={"image": ("p.png", png_bytes(k), "image/png")},
                          data={"tolerance": "4"}, timeout=40)
            if r.status_code != 200:
                stl_err.append(f"#{k} HTTP {r.status_code}")
            elif len(r.content) < 1000:
                stl_err.append(f"#{k} 内容过短 {len(r.content)}B")
        except Exception as e:
            stl_err.append(f"#{k} {type(e).__name__}")

    ths = [threading.Thread(target=exp, args=(i,)) for i in range(6)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    ck("STL 导出并发", not stl_err, f"6 线程，错误 {len(stl_err)}")

    try:
        r = sess.get(f"{base}/api/carve/health", timeout=10)
        ck("压测后服务健康", r.status_code == 200)
    except Exception as e:
        ck("压测后服务健康", False, type(e).__name__)

    proc.terminate()
    print("\n" + "=" * 50)
    if fails:
        print(f"{len(fails)} 项失败:")
        for f in dict.fromkeys(fails):
            print("  - " + f)
        return 1
    print("全部通过 —— 生产模式（waitress）并发可用")
    return 0


if __name__ == "__main__":
    sys.exit(main())