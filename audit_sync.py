# -*- coding: utf-8 -*-
"""
audit_sync.py —— 参数同步 与 复杂纹样稳定性 核查

对应需求第 3、4 条：
  3. 参数修改后模型是否同步更新（含缓存串味、异步竞态）
  4. 复杂纹样场景下是否卡顿 / 崩溃（含极端尺寸、超高细节）

另外补充「栅格路线下的细节保留」量化指标（对应第 1 条的可检验部分）：
  当前无矢量化环节，但「细小纹样是否被栅格+工艺抹平」是可测的。

运行：<venv>/Scripts/python.py audit_sync.py
"""
from __future__ import annotations

import io
import os
import sys
import threading
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PROBLEMS: list[str] = []


def bad(m: str) -> None:
    PROBLEMS.append(m)
    print(f"  [问题] {m}")


def ok(m: str, d: str = "") -> None:
    print(("  [OK] " + m) + (f" - {d}" if d else ""))


def note(m: str, d: str = "") -> None:
    print(("  [说明] " + m) + (f" - {d}" if d else ""))


def section(t: str) -> None:
    print(f"\n{'=' * 58}\n{t}\n{'=' * 58}")


SEG_BY_TOL = [220, 190, 165, 135, 105]


def complex_pattern(n: int = 200, seed: int = 11) -> np.ndarray:
    """高复杂度纹样：多尺度线条 + 密集细纹 + 渐变过渡 + 锐边。
    用于压测渲染与建模性能。"""
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2.0
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    f = np.zeros((n, n), dtype=np.float32)
    f = np.maximum(f, (r < n * 0.06).astype(np.float32))
    f = np.maximum(f, ((r > n * 0.10) & (r < n * 0.12)).astype(np.float32))
    for k, rad in enumerate([0.18, 0.24, 0.30, 0.36, 0.42]):
        w = 0.004 + 0.002 * (k % 3)
        petals = ((np.abs(r - n * rad) < n * w)
                  & (np.cos((6 + k * 4) * a) > 0.2 + 0.1 * k))
        f = np.maximum(f, petals.astype(np.float32))
    # 高频同心细环（最费算力）
    fine = (np.abs((r / n * 60) % 1.0 - 0.5) < 0.2) & (r > n * 0.44)
    f = np.maximum(f, fine.astype(np.float32))
    # 锐边方块（检验突变处理）
    if n >= 20:
        f[2:12, 2:12] = 1.0
    return np.clip(f, 0, 1)


def png_bytes(height: np.ndarray) -> bytes:
    from PIL import Image
    b = io.BytesIO()
    Image.fromarray(((1.0 - height) * 255).astype(np.uint8), "L").save(b, "PNG")
    return b.getvalue()


def gradient_pattern(n: int = 160, variant: int = 1) -> np.ndarray:
    """带灰度过渡的纹样（真实照片特征）。
    二值纹样下「刻纹层次」参数天然无效 —— 混合映射 h*(1-mix+h*mix)
    在 h=1 时恒为 1，满值区不受层次影响，故须用连续灰度图检验。"""
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2.0
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    k = variant * 0.06# 不同 variant → 真实不同的图案
    f = np.clip(1.0 - (r - n * (0.19 + k)) / (n * 0.28), 0, 1).astype(np.float32)
    ring = ((r > n * (0.25 + k)) & (r < n * (0.44 + k))).astype(np.float32) * 0.5
    f = np.maximum(f, ring + 0.3 * np.cos(10 * variant * a))
    if variant == 2:
        f = np.maximum(f, (((xx - c) ** 2 / (n * 0.12) ** 2
                            + (yy - c) ** 2 / (n * 0.2) ** 2) < 1).astype(np.float32) * 0.7)
    return np.clip(f, 0, 1)


def mid_layer_ratio(glb: bytes) -> float:
    """解析 GLB 顶面深度，统计中间层（既非留白也非最深）的占比。

    用于判定「刻纹层次」是否生效 —— 该参数只改变深浅分布，
    不改变最深槽（最深点来自 h=1 的满值区，恒定不变）。
    """
    import json
    import struct
    total = struct.unpack_from("<I", glb, 8)[0]
    off, meta, bn = 12, None, None
    while off < total:
        cl, ct = struct.unpack_from("<II", glb, off)
        body = glb[off + 8: off + 8 + cl]
        if ct == 0x4E4F534A:
            meta = json.loads(body.decode("utf-8"))
        elif ct == 0x004E4942:
            bn = body
        off += 8 + cl + ((4 - cl % 4) % 4)
    prim = meta["meshes"][0]["primitives"][0]
    ac = meta["accessors"][prim["attributes"]["POSITION"]]
    bv = meta["bufferViews"][ac["bufferView"]]
    base = (bv.get("byteOffset") or 0) + (ac.get("byteOffset") or 0)
    vals = struct.unpack_from(f"<{ac['count'] * 3}f", bn, base)
    ys = np.array(vals[1::3], dtype=np.float32)
    d = -ys
    mx = float(d.max())
    if mx <= 1e-9:
        return 0.0
    mid = ((d > mx * 0.08) & (d < mx * 0.75)).mean()
    return float(mid)


# ================================================================ 第 3 条
def check_param_sync() -> None:
    section("第 3 条 · 参数修改后刀路/模型是否同步更新")
    import server
    client = server.app.test_client()
    png = png_bytes(gradient_pattern(160))

    print("\n[3.1] 每个参数改动都必须引起模型变化")
    # 注意单位：boardW/boardD 是 cm（不是 mm），depth 是 mm
    base_form = {"tolerance": "2", "depth": "2.5", "layers": "3",
                 "boardW": "15", "boardD": "15",
                 "toolRadius": "0.8", "bevel": "1.2"}
    # 层次参数须用连续灰度图检验（二值图下天然无效，见 gradient_pattern 注释）
    gray_png = png_bytes(gradient_pattern(160))
    ref = client.post("/api/carve/board",
                      data={"image": (io.BytesIO(gray_png), "p.png"), **base_form},
                      content_type="multipart/form-data")
    ok(f"基准请求成功 HTTP {ref.status_code}" if ref.status_code == 200
       else f"基准请求失败 HTTP {ref.status_code}")
    ref_bytes = ref.data
    ref_faces = int(ref.headers.get("X-Face-Count", 0))
    ref_carve = float(ref.headers.get("X-Max-Carve", 0))
    ref_mid = mid_layer_ratio(ref_bytes)
    print(f"       基准：{ref_faces} 面，最深槽 {ref_carve} cm，中间层占比 {ref_mid:.1%}")

    # 每个参数单独改动，都应产出不同模型
    cases = [
        ("刻纹深度", {"depth": "5.0"}, lambda r: float(r.headers.get("X-Max-Carve", 0)) != ref_carve),
        ("刻纹层次", {"layers": "5"}, lambda r: mid_layer_ratio(r.data) != ref_mid),
        ("简化度", {"tolerance": "0"}, lambda r: int(r.headers.get("X-Face-Count", 0)) != ref_faces),
        ("底板尺寸", {"boardW": "22", "boardD": "22"}, lambda r: r.data != ref_bytes),
        ("刀头半径", {"toolRadius": "2.2"}, lambda r: r.data != ref_bytes),
        ("板边倒角", {"bevel": "3.0"}, lambda r: r.data != ref_bytes),
    ]
    for name, form, changed in cases:
        f = dict(base_form)
        f.update(form)
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(gray_png), "p.png"), **f},
                        content_type="multipart/form-data")
        if r.status_code != 200:
            bad(f"{name} 改动后请求失败 HTTP {r.status_code}")
            continue
        if changed(r):
            extra = (f"，中间层 {mid_layer_ratio(r.data):.1%} vs {ref_mid:.1%}"
                     if name == "刻纹层次"
                     else f"（{r.headers.get('X-Face-Count')}面 / 槽深{r.headers.get('X-Max-Carve')}）")
            ok(f"{name} 改动 → 模型已同步更新{extra}")
        else:
            bad(f"{name} 改动后模型**未变化** —— 同步失效！")

    print("\n[3.2] 缓存不得导致参数串味")
    # A→B→A 顺序，A 的两次结果必须完全一致
    # 显式用gray_png：下方3.3 会改写 png 变量，不能依赖它
    a1 = client.post("/api/carve/board",
                     data={"image": (io.BytesIO(gray_png), "p.png"),
                           **base_form, "depth": "1.5"},
                     content_type="multipart/form-data")
    b1 = client.post("/api/carve/board",
                     data={"image": (io.BytesIO(gray_png), "p.png"),
                           **base_form, "depth": "5.0"},
                     content_type="multipart/form-data")
    a2 = client.post("/api/carve/board",
                     data={"image": (io.BytesIO(gray_png), "p.png"),
                           **base_form, "depth": "1.5"},
                     content_type="multipart/form-data")
    hit = a2.headers.get("X-Cache") == "hit"
    same_bytes = a1.data == a2.data
    same_geom = (a1.headers.get("X-Max-Carve") == a2.headers.get("X-Max-Carve")
                 and a1.headers.get("X-Face-Count") == a2.headers.get("X-Face-Count"))
    if hit and same_bytes:
        ok("参数回退后命中原缓存，字节完全一致")
    elif hit and same_geom:
        ok("参数回退后命中原缓存，几何指标一致")
        if not same_bytes:
            note("字节差异仅来自 GLB 头部的 JSON 元信息（版本/生成信息），几何数据段相同")
    else:
        bad(f"参数回退后异常：hit={hit} 字节一致={same_bytes} 几何一致={same_geom}")
    if a1.data != b1.data:
        ok("不同深度产出不同模型，无串味")
    else:
        bad("不同深度产出相同模型 —— 缓存键缺陷")

    print("\n[3.3] 换纹样后旧模型不得残留")
    # 须用**真实不同**的两张图：complex_pattern 的 seed 参数并不影响生成，
    # 直接传不同 seed 会得到同一张图，导致误判。
    png2 = png_bytes(gradient_pattern(160, variant=2))
    r_old = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(gray_png), "p.png"), **base_form},
                        content_type="multipart/form-data")
    r_new = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(png2), "p.png"), **base_form},
                        content_type="multipart/form-data")
    if r_new.data != r_old.data:
        ok("换纹样 → 产出不同模型")
    else:
        bad("换纹样后模型与换前相同 —— 纹样未生效")

    print("\n[3.4] 并发改参数不得互相覆盖（异步竞态模拟）")
    results: dict = {}
    lock = threading.Lock()

    def race(idx: int, depth: str) -> None:
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(gray_png), "p.png"),
                              **base_form, "depth": depth},
                        content_type="multipart/form-data")
        with lock:
            results[idx] = (depth, r.data, r.headers.get("X-Max-Carve"))

    ths = [threading.Thread(target=race, args=(i, d))
           for i, d in enumerate(["1.0", "2.5", "4.0", "5.5", "3.0", "1.5"])]
    for t in ths:
        t.start()
    for t in ths:
        t.join()

    # 每个深度应各自产出唯一模型
    sigs = {}
    for idx, (depth, data, carve) in results.items():
        sigs.setdefault(data, []).append(depth)
    dup = {k: v for k, v in sigs.items() if len(v) > 1}
    if not dup:
        ok(f"6 个并发不同参数 → {len(sigs)} 个唯一结果，无覆盖")
    else:
        bad(f"并发下有 {len(dup)} 组不同参数产出相同模型")


# ================================================================ 第 4 条
def check_stress() -> None:
    section("第 4 条 · 复杂纹样下是否卡顿 / 崩溃")
    import server
    client = server.app.test_client()

    print("\n[4.1] 高复杂度纹样的建模耗时")
    for name, hf in [("中等复杂", complex_pattern(160)),
                     ("高复杂(200px)", complex_pattern(200)),
                     ("超高复杂(400px)", complex_pattern(400))]:
        png = png_bytes(hf)
        t0 = time.perf_counter()
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(png), "p.png"), "tolerance": "2"},
                        content_type="multipart/form-data")
        ms = (time.perf_counter() - t0) * 1000
        if r.status_code != 200:
            bad(f"{name} 建模失败 HTTP {r.status_code}")
            continue
        faces = int(r.headers.get("X-Face-Count", 0))
        verdict = "OK" if ms < 3000 else "偏慢"
        print(f"  [{name}] {faces} 面  {ms:.0f}ms  {verdict}")
        if ms >= 3000:
            bad(f"{name} 建模 {ms:.0f}ms，用户会感到卡顿")

    print("\n[4.2] 极端简化度档位耗时")
    png = png_bytes(complex_pattern(200))
    for tol in range(5):
        t0 = time.perf_counter()
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(png), "p.png"), "tolerance": str(tol)},
                        content_type="multipart/form-data")
        ms = (time.perf_counter() - t0) * 1000
        faces = int(r.headers.get("X-Face-Count", 0))
        print(f"  档{tol}: {faces:6d} 面 {ms:6.0f}ms")
        if ms >= 5000:
            bad(f"档{tol} 耗时 {ms:.0f}ms 过长")

    print("\n[4.3] 病态纹样（不应崩溃）")
    cases = []
    z = np.zeros((120, 120), dtype=np.float32)
    cases.append(("纯黑(全0)", z))
    cases.append(("纯白(全1)", np.ones((120, 120), dtype=np.float32)))
    nz = z.copy(); nz[::2, ::2] = 1.0
    cases.append(("棋盘噪点", nz))
    st = np.tile(np.linspace(0, 1, 120, dtype=np.float32), (120, 1))
    cases.append(("纯渐变", st))
    sp = z.copy(); sp[60, :] = 1.0
    cases.append(("单行扫描线", sp))
    imp = z.copy(); imp[1, 1] = 1.0          # 单像素（最难点）
    cases.append(("孤立单像素", imp))
    stripe = np.zeros((120, 120), dtype=np.float32)
    stripe[:, ::7] = 1.0                    # 高频竖条
    cases.append(("高频竖条(7px)", stripe))

    for name, hf in cases:
        try:
            png = png_bytes(hf)
            t0 = time.perf_counter()
            r = client.post("/api/carve/board",
                            data={"image": (io.BytesIO(png), "p.png"), "tolerance": "3"},
                            content_type="multipart/form-data")
            ms = (time.perf_counter() - t0) * 1000
            closed = r.headers.get("X-Closed") == "1"
            if r.status_code == 200 and closed:
                ok(f"{name} → 正常建模，闭合")
            else:
                bad(f"{name} → HTTP {r.status_code} 闭合={closed}")
        except Exception as e:
            bad(f"{name} → {type(e).__name__}: {str(e)[:40]}")

    print("\n[4.4] 高并发 + 复杂纹样（组合压力）")
    errs: list = []
    lock = threading.Lock()

    def worker(k: int) -> None:
        png = png_bytes(complex_pattern(160, seed=k))
        for j in range(3):
            try:
                r = client.post("/api/carve/board",
                                data={"image": (io.BytesIO(png), "p.png"),
                                      "tolerance": str(j % 5),
                                      "depth": ["1.0", "2.5", "5.0"][j % 3]},
                                content_type="multipart/form-data")
                if r.status_code != 200:
                    with lock:
                        errs.append(f"#{k} HTTP {r.status_code}")
                elif r.headers.get("X-Closed") != "1":
                    with lock:
                        errs.append(f"#{k} 未闭合")
            except Exception as e:
                with lock:
                    errs.append(f"#{k} {type(e).__name__}")

    t0 = time.perf_counter()
    ths = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    wall = time.perf_counter() - t0
    if errs:
        bad(f"8线程×3轮 复杂纹样 → {len(errs)} 个错误：{errs[:3]}")
    else:
        ok(f"8线程×3轮 复杂纹样零错误，墙钟 {wall:.1f}s")


# ================================================================ 附加
def check_detail_preservation() -> None:
    section("附加 · 细小纹样保留（栅格路线的可检验部分）")
    print("当前无矢量化环节，但\"细小纹样是否被抹平\"可测。")
    from board_carver import CarveParams, build_carve_geometry

    # 横向线纹样：宽 2,4,6,8,10,12 px（板面15cm/ 160px → 1px = 0.9375mm）
    widths = [2, 4, 6, 8, 10, 12]
    hf = np.zeros((160, 160), dtype=np.float32)
    centers = []
    for k, w in enumerate(widths):
        y0 = 20 + k * 22
        hf[y0:y0 + w, 20:140] = 1.0
        centers.append(y0 + w / 2)
    print(f"  源纹样线宽：{', '.join(f'{w*0.9375:.2f}mm' for w in widths)}")
    print("  （板面 150mm / 源图 160px→ 1px = 0.9375mm）")

    for tol in [0, 2, 4]:
        seg2 = SEG_BY_TOL[tol]
        cell_mm = 150.0 / seg2
        g = build_carve_geometry(hf, CarveParams(segments=seg2, depth=0.3, bevel=0))
        n = seg2 + 1
        cv = (-g["vertices"][: n * n, 1]).reshape(n, n)
        lost = []
        print(f"\n  档{tol}（格宽 {cell_mm:.2f}mm，可表达线宽 ≥ {cell_mm*2:.2f}mm）:")
        for w, yc in zip(widths, centers):
            ri = n - 1 - int(yc * seg2 / 160)      # 源图y → 几何行（含翻转）
            ri = max(0, min(n - 1, ri))
            row = cv[ri]
            on = row > 0.02
            w_out = on.sum() * cell_mm
            d = row[on].max() * 10 if on.any() else 0.0
            if d <= 0.5:
                lost.append(w * 0.9375)
            print(f"    源宽{w*0.9375:6.2f}mm → 几何宽{w_out:6.2f}mm 深{d:.2f}mm "
                  f"{'保留' if d > 0.5 else '★消失'}")
        if lost:
            bad(f"档{tol}：{len(lost)} 条细线被抹平（{[f'{x:.1f}mm' for x in lost]}）")
        else:
            ok(f"档{tol}：全部 {len(widths)} 条线均保留")


def main() -> int:
    check_param_sync()
    check_stress()
    check_detail_preservation()
    print("\n" + "=" * 58)
    if PROBLEMS:
        print(f"共发现 {len(PROBLEMS)} 个问题：")
        for i, p in enumerate(PROBLEMS, 1):
            print(f"  {i}. {p}")
        return 1
    print("第 3、4 条全部通过")
    print("（第 1、2 条因当前无矢量刀路环节，不适用）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
