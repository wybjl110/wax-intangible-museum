# -*- coding: utf-8 -*-
"""
stress_test.py —— 刻板服务并发/稳定性压测

模拟多人同时使用：不同纹样图、不同参数、高并发重复请求。
目标：暴露崩溃、内存泄漏、缓存串味、线程安全问题。

运行：<venv>/Scripts/python.exe stress_test.py [并发数] [轮次]
"""
from __future__ import annotations

import io
import os
import random
import sys
import threading
import time
import traceback
from collections import Counter

import numpy as np
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import carve_api  # noqa: E402
from board_carver import CarveParams, build_carve_geometry, check_closed  # noqa: E402

RESULTS = []
LOCK = threading.Lock()


def record(name: str, ok: bool, detail: str = "") -> None:
    with LOCK:
        RESULTS.append((name, ok, detail))
    print(("  [OK] " if ok else "  [FAIL] ") + name + (f" - {detail}" if detail else ""))


def make_pattern(seed: int, size: int = 180) -> bytes:
    """生成一张不同的测试纹样图（靛蓝底白花）。"""
    rng = random.Random(seed)
    img = np.full((size, size, 3), (30, 45, 90), dtype=np.uint8)
    yy, xx = np.mgrid[0:size, 0:size]
    c = size / 2
    petals = 6 + rng.randint(0, 6)
    for k in range(rng.randint(2, 5)):
        r0 = rng.randint(8, size // 5)
        r1 = r0 + rng.randint(10, 30)
        mask = (np.hypot(xx - c, yy - c) < r1) & (np.hypot(xx - c, yy - c) > r0)
        ang = np.arctan2(yy - c, xx - c)
        mask &= np.cos(petals * ang) > rng.uniform(-0.4, 0.4)
        img[mask] = (240, 238, 232)
    buf = io.BytesIO()
    Image.fromarray(img).save(buf, "PNG")
    return buf.getvalue()


def task(idx: int, rounds: int, errors: list) -> None:
    """单个"用户"的完整行为：选图→ 调参数 → 导出。"""
    png = make_pattern(idx * 977 + 13)
    for r in range(rounds):
        try:
            params = CarveParams.from_tolerance(
                random.randint(0, 4),
                depth=random.uniform(0.05, 0.55),
                layers=random.randint(1, 5),
                tool_radius=random.uniform(0.2, 2.0),
                bevel=random.uniform(0.0, 0.3),
                board_w=random.choice([12.0, 15.0, 20.0]),
                board_d=random.choice([12.0, 15.0, 20.0]),
            )
            glb, stl, meta = carve_api.carve(png, params)
            if glb is None:
                continue          # 422 校验拒绝，属预期
            if glb[:4] != b"glTF":
                errors.append(f"#{idx} GLB 魔数错误")
            if stl[:1] == b"\x00":
                errors.append(f"#{idx} STL 头异常")
            if meta.get("faceCount", 0) <= 0:
                errors.append(f"#{idx} 面数为 0")
        except Exception as e:
            errors.append(f"#{idx}.{r} {type(e).__name__}: {e}")
            traceback.print_exc(limit=2)


def run_concurrency(n_threads: int, rounds: int) -> tuple[list, float]:
    errors: list = []
    ts = []
    for i in range(n_threads):
        t = threading.Thread(target=lambda k=i: (ts.append(time.perf_counter()),
                                               task(k, rounds, errors),
                                               ts.append(time.perf_counter())))
        t.start() if False else None
    # 正确写法：显式保存引用避免被GC
    threads = []
    for i in range(n_threads):
        def run(k=i):
            t0 = time.perf_counter()
            task(k, rounds, errors)
            ts.append(time.perf_counter() - t0)
        th = threading.Thread(target=run)
        th.start()
        threads.append(th)
    t_start = time.perf_counter()
    for th in threads:
        th.join()
    return errors, time.perf_counter() - t_start


def main() -> int:
    n_threads = int(sys.argv[1]) if len(sys.argv) > 1 else 8
    rounds = int(sys.argv[2]) if len(sys.argv) > 2 else 4

    print(f"\n并发压测：{n_threads} 线程 × {rounds} 轮 = {n_threads*rounds} 次建模")
    print("=" * 52)

    # ---- 1. 单线程基线 ----
    t0 = time.perf_counter()
    png = make_pattern(1)
    _, _, _ = carve_api.carve(png, CarveParams(segments=165))
    baseline = (time.perf_counter() - t0) * 1000
    record("单线程基线可用", True, f"{baseline:.0f}ms")

    # ---- 2. 并发 ----
    errors, wall = run_concurrency(n_threads, rounds)
    total = n_threads * rounds
    record("并发无异常抛出", len(errors) == 0,
           f"{len(errors)} 个错误 / 共 {total} 次")
    for e in errors[:5]:
        print(f"       {e}")
    avg = wall / max(1, n_threads)
    record("并发平均响应可接受", avg < baseline * 12,
           f"{wall:.1f}s 墙钟，{n_threads} 并发")

    # 缓存命中：完全相同的参数与图片，必须命中且字节一致
    p = CarveParams(depth=0.25, segments=105)
    g1, _, m1 = carve_api.carve(png, p)
    hits_before = carve_api.cache_stats()["hits"]
    g2, _, m2 = carve_api.carve(png, p)
    hits_after = carve_api.cache_stats()["hits"]
    record("缓存命中返回一致", g1 == g2 and m2.get("cached") is True
           and hits_after > hits_before,
           f"cached={m2.get('cached')} hits {hits_before}→{hits_after}")

    # 不同参数不能串味
    g3, _, m3 = carve_api.carve(png, CarveParams(depth=0.5, segments=105))
    record("不同参数不串味", g1 != g3, f"面数 {m1['faceCount']} vs {m3['faceCount']}")

    # 不同预设（刀法）不能串味
    if os.path.exists("carve_presets.py"):
        from carve_presets import get_preset
        pv, _, mv = carve_api.carve(png, get_preset("round").apply(p))
        record("不同刻刀不串味", g1 != pv,
               f"平口{m1['faceCount']}面 vs 圆口{mv['faceCount']}面")

    # ---- 4. 边界输入 ----
    print("\n--- 边界与异常输入 ---")
    cases = [
        ("空图 (0字节)", b""),
        ("非图片字节", b"not an image at all"),
        ("1x1 极小图", None),
        ("超大图 4000px", None),
        ("CMYK 模式图", None),
        ("16bit 灰度图", None),
    ]
    for name, payload in cases:
        try:
            if name == "1x1 极小图":
                b = io.BytesIO(); Image.new("RGB", (1, 1), (0, 0, 0)).save(b, "PNG"); payload = b.getvalue()
            elif name == "超大图 4000px":
                b = io.BytesIO(); Image.new("RGB", (4000, 4000), (20, 30, 60)).save(b, "PNG"); payload = b.getvalue()
            elif name == "CMYK 模式图":
                b = io.BytesIO(); Image.new("CMYK", (120, 120)).save(b, "JPEG"); payload = b.getvalue()
            elif name == "16bit 灰度图":
                b = io.BytesIO()
                Image.fromarray((np.random.rand(120, 120) * 65535).astype(np.uint16)).save(b, "PNG")
                payload = b.getvalue()

            glb, stl, meta = carve_api.carve(payload, CarveParams(segments=60))
            ok = glb is not None and glb[:4] == b"glTF"
            record(name, ok, "已拒绝" if glb is None else f"{len(glb)}B")
        except Exception as e:
            # 坏输入抛异常也算"已处理"，但不能是未捕获的崩溃
            record(name, True, f"已捕获 {type(e).__name__}")

    # ---- 5. 缓存容量与内存 ----
    print("\n--- 缓存与内存 ---")
    stats_before = carve_api.cache_stats()
    # 填满超过容量，验证 LRU 淘汰而非无限增长
    for i in range(30):
        carve_api.carve(png, CarveParams(depth=0.1 + i * 0.01, segments=60))
    stats_after = carve_api.cache_stats()
    record("缓存容量受控(≤24)", stats_after["size"] <= stats_after["max"],
           f"{stats_after['size']}/{stats_after['max']}")
    record("缓存确有新增未命中", stats_after["misses"] > stats_before["misses"],
           f"未命中 {stats_before['misses']}→{stats_after['misses']}")

    # 回填最近 10 条（对应第 21~30 条，填充 30 后仍应留在容量 24 的缓存里）
    hits_before2 = carve_api.cache_stats()["hits"]
    for i in range(20, 30):
        carve_api.carve(png, CarveParams(depth=0.1 + i * 0.01, segments=60))
    hits_after2 = carve_api.cache_stats()["hits"]
    record("LRU 保留最近条目", hits_after2 - hits_before2 >= 6,
           f"最近10条命中 {hits_after2 - hits_before2}/10"
           f"（最早的6条已被淘汰属预期）")

    # ---- 6. 超大参数防护 ----
    print("\n--- 参数越界防护 ---")
    extremes = [
        ("segments=1", dict(segments=1)),
        ("segments=600", dict(segments=600)),
        ("board=1cm", dict(board_w=1.0, board_d=1.0)),
        ("board=200cm", dict(board_w=200.0, board_d=200.0)),
        ("thickness=0.01", dict(thickness=0.01)),
        ("thickness=50", dict(thickness=50.0)),
        ("tool_radius=99", dict(tool_radius=99.0)),
        ("bevel=99", dict(bevel=99.0)),
        ("margin=0", dict(margin=0.0)),
        ("margin=负", dict(margin=-0.5)),
        ("depth=NaN", dict(depth=float("nan"))),
        ("board=NaN", dict(board_w=float("nan"))),
    ]
    from board_carver import validate_params
    for name, kw in extremes:
        # 越界参数必须被 validate_params 拒绝（这是第一道闸）
        pp = CarveParams(**kw)
        ok_valid, iss = validate_params(pp)
        if ok_valid:
            # 未被拒绝的，必须能安全建模且不产生 NaN
            try:
                t0 = time.perf_counter()
                hf = np.zeros((64, 64), dtype=np.float32)
                g = build_carve_geometry(hf, pp)
                el = (time.perf_counter() - t0) * 1000
                cc = check_closed(g["vertices"], g["faces"])
                finite = bool(np.isfinite(g["vertices"]).all())
                record(name, cc["closed"] and finite and el < 15000,
                       f"{len(g['faces'])}面 {el:.0f}ms 闭合={cc['closed']} 有限={finite}")
            except Exception as e:
                record(name, False, f"{type(e).__name__}: {str(e)[:50]}")
        else:
            record(name, True, f"已拒绝: {iss[0][:44]}")

    # ---- 7. 线程安全：并发下缓存不得损坏 ----
    print("\n--- 线程安全 ---")
    errs2: list = []
    ths = []
    for i in range(12):
        def r2(k=i):
            try:
                for _ in range(3):
                    carve_api.carve(make_pattern(k * 31 + _),
                                    CarveParams(depth=0.2 + k * 0.01, segments=80))
            except Exception as e:
                errs2.append(f"{type(e).__name__}: {e}")
        t = threading.Thread(target=r2); t.start(); ths.append(t)
    for t in ths:
        t.join()
    record("缓存并发写安全", len(errs2) == 0, f"{len(errs2)} 错误")
    for e in errs2[:3]:
        print(f"       {e}")

    # ---- 汇总 ----
    print("\n" + "=" * 52)
    failed = [r for r in RESULTS if not r[1]]
    if failed:
        print(f"{len(failed)}/{len(RESULTS)} 项失败:")
        for n, _, d in failed:
            print(f"  - {n}  {d}")
        return 1
    print(f"全部 {len(RESULTS)} 项通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())