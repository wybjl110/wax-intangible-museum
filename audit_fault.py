# -*- coding: utf-8 -*-
"""
audit_fault.py —— 退化输入压力测试（容错能力评估）

依次输入四类"坏"纹样：
  A. 模糊纹样（低对比、失焦、噪声）
  B. 线条残缺（断裂、斑驳、掉笔）
  C. 超大尺寸（分辨率极端、宽高比极端）
  D. 极细纹样（亚像素线、密集网格）

对每类记录：
  · 是否崩溃 / 报错
  · 生成的模型是否有效（闭合、有限、无退化）
  · 语义是否失真（纹样还能不能认出来）
  · 加工指标是否合理

运行：<venv>/Scripts/python.py audit_fault.py
"""
from __future__ import annotations

import io
import math
import os
import sys
import time

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

RESULTS: list[dict] = []


def rec(case: str, group: str, status: str, detail: str) -> None:
    """status: OK / DEGRADED / FAIL"""
    RESULTS.append({"case": case, "group": group, "status": status, "detail": detail})
    icon = {"OK": "[OK]", "DEGRADED": "[降级]", "FAIL": "[失效]"}[status]
    print(f"  {icon} {case}" + (f" — {detail}" if detail else ""))


def section(t: str) -> None:
    print(f"\n{'=' * 62}\n{t}\n{'=' * 62}")


def to_png(arr: np.ndarray, gray: bool = True) -> bytes:
    """高度场(高=要刻) → PNG。接口内部做 H=1-亮度，故输出 255*(1-H)。"""
    from PIL import Image
    img = ((1.0 - np.clip(arr, 0, 1)) * 255).astype(np.uint8)
    b = io.BytesIO()
    if gray:
        Image.fromarray(img, "L").save(b, "PNG")
    else:
        Image.fromarray(np.stack([img] * 3, axis=2), "RGB").save(b, "PNG")
    b.seek(0)
    return b.getvalue()


# ------------------------------------------------------------------ 退化输入
def blurry(n=200, sigma=6.0, contrast=0.12, noise=0.02, seed=1):
    """A. 模糊：低对比 + 高斯失焦 + 噪声"""
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2.0
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    base = ((r < n * 0.28) | ((np.abs(r - n * 0.34) < n * 0.02) & (np.cos(8 * a) > 0.1)))
    f = base.astype(np.float32)
    # 高斯模糊
    k = int(sigma * 3) | 1
    x = np.arange(k) - k // 2
    g = np.exp(-(x ** 2) / (2 * sigma ** 2));g /= g.sum()
    for _ in range(2):
        f = np.apply_along_axis(lambda m: np.convolve(m, g, "same"), 0, f)
        f = np.apply_along_axis(lambda m: np.convolve(m, g, "same"), 1, f)
    # 低对比压缩
    f = 0.5 + (f - 0.5) * contrast
    # 噪声
    rng = np.random.RandomState(seed)
    f = f + rng.normal(0, noise, f.shape)
    return np.clip(f, 0, 1)


def broken(n=200, gap=0.35, patch=0.3, seed=2):
    """B. 残缺：线条断裂 + 斑驳掉笔"""
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2.0
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    f = np.zeros((n, n), dtype=np.float32)
    for k in range(5):
        rad = n * (0.14 + k * 0.09)
        w = n * (0.012 + 0.004 * (k % 3))
        ring = (np.abs(r - rad) < w)
        # 角向断裂：部分角度不画
        keep = np.cos((6 + k * 3) * a) > (gap * 2 - 1)
        f = np.maximum(f, (ring & keep).astype(np.float32))
    # 斑驳：随机擦除
    rng = np.random.RandomState(seed)
    erase = rng.rand(n, n) < patch * 0.35
    f[erase] = 0.0
    # 局部斑块污染
    for _ in range(12):
        cy, cx = rng.randint(0, n, 2)
        rr = rng.randint(2, 7)
        f[max(0, cy - rr):cy + rr, max(0, cx - rr):cx + rr] = rng.uniform(0.3, 0.9)
    return np.clip(f, 0, 1)


def oversized(h=240, w=64, scale_cm=15.0):
    """C. 超大：极小分辨率 / 极端宽高比（横幅）/ 大范围值"""
    yy, xx = np.mgrid[0:h, 0:w]
    f = np.zeros((h, w), dtype=np.float32)
    if w >= 8:
        for k in range(w // 8):
            f[:, k * 8:k * 8 + 3] = 1.0
    else:
        f[:] = 1.0
    return np.clip(f, 0, 1)


def hairlines(n=200, period=3, duty=0.25, width_px=1):
    """D. 极细：亚像素密集线条 + 高频网格"""
    yy, xx = np.mgrid[0:n, 0:n]
    f = np.zeros((n, n), dtype=np.float32)
    # 周期3px、占空比 25% 的竖线 → 亚像素级
    phase = (xx % period) < max(1, int(period * duty))
    f = np.maximum(f, phase.astype(np.float32))
    # 单像素网格（最极端）
    f = np.maximum(f, ((yy % 2 == 0) & (xx % 2 == 0)).astype(np.float32) * 0.8)
    return np.clip(f, 0, 1)


# ------------------------------------------------------------------ 检验
def evaluate(name: str, group: str, png: bytes, form: dict | None = None) -> dict:
    """跑一次建模并评估结果"""
    import server
    client = server.app.test_client()
    data = {"image": (io.BytesIO(png), "p.png"), "tolerance": "2", "depth": "2.5"}
    if form:
        data.update(form)

    t0 = time.perf_counter()
    try:
        r = client.post("/api/carve/board", data=data,
                        content_type="multipart/form-data")
    except Exception as e:
        rec(name, group, "FAIL", f"接口抛异常 {type(e).__name__}: {str(e)[:50]}")
        return {}
    ms = (time.perf_counter() - t0) * 1000

    if r.status_code != 200:
        j = r.get_json() if "json" in r.headers.get("Content-Type", "") else {}
        reason = (j.get("issues") or [str(j.get("error", ""))])[0]
        # 4xx 属于"礼貌拒绝"，算容错成功
        status = "OK" if r.status_code in (400, 413, 422) else "FAIL"
        rec(name, group, status,
            f"HTTP {r.status_code}（{ms:.0f}ms）{reason[:52]}")
        return {}

    # 解析并校验几何
    import json
    import struct
    try:
        total = struct.unpack_from("<I", r.data, 8)[0]
        off, meta, bn = 12, None, None
        while off < total:
            cl, ct = struct.unpack_from("<II", r.data, off)
            body = r.data[off + 8: off + 8 + cl]
            if ct == 0x4E4F534A:
                meta = json.loads(body.decode("utf-8"))
            elif ct == 0x004E4942:
                bn = body
            off += 8 + cl + ((4 - cl % 4) % 4)
        prim = meta["meshes"][0]["primitives"][0]

        def read(ai):
            ac = meta["accessors"][ai]
            bv = meta["bufferViews"][ac["bufferView"]]
            nc = {"VEC3": 3, "VEC2": 2, "SCALAR": 1}[ac["type"]]
            base = (bv.get("byteOffset") or 0) + (ac.get("byteOffset") or 0)
            ct = int(ac["componentType"])
            fmt = {5126: "f", 5125: "I", 5123: "H"}[ct]
            dt = {5126: np.float32, 5125: np.uint32, 5123: np.uint16}[ct]
            return np.array(struct.unpack_from(f"<{ac['count']*nc}{fmt}", bn, base),
                            dtype=dt)

        pos = read(prim["attributes"]["POSITION"]).reshape(-1, 3)
        idx = read(prim["indices"]).reshape(-1, 3)
    except Exception as e:
        rec(name, group, "FAIL", f"GLB 解析失败 {type(e).__name__}: {str(e)[:40]}")
        return {}

    issues = []
    if not np.isfinite(pos).all():
        issues.append("含 NaN/Inf")
    if r.headers.get("X-Closed") != "1":
        issues.append("模型不闭合")
    if len(idx) == 0:
        issues.append("零三角面")

    # 退化面
    fv = pos[idx]
    areas = 0.5 * np.linalg.norm(
        np.cross(fv[:, 1] - fv[:, 0], fv[:, 2] - fv[:, 0]), axis=1)
    degen = int((areas < 1e-12).sum())
    if degen > 0:
        issues.append(f"退化面 {degen}")

    # 面数异常
    faces = len(idx)
    if faces > 300000:
        issues.append(f"面数失控 {faces}")

    # 语义保留：板心区域实际刻了多少
    # ★ 必须排除板边倒角区 —— 倒角是设计出来的斜面，不是纹样，
    #   若不排除，纯色图也会因倒角显示为"刻槽占比 100%"，掩盖真实问题。
    y = pos[:, 1]
    board = float(pos[:, 0].max() - pos[:, 0].min())
    inner = np.abs(pos[:, 0]) < board * 0.35      # 中央 70% 区域
    core = -y[inner]                # 正值 = 槽深
    carve_ratio = float((core > 1e-6).mean()) if len(core) else 0.0
    core_std = float(core.std())
    max_carve = float(r.headers.get("X-Max-Carve", 0) or 0)

    detail = (f"{faces}面 {ms:.0f}ms 槽深{max_carve:.3f}cm "
              f"板心刻槽{carve_ratio*100:.1f}% 起伏σ{core_std:.4f}")
    if issues:
        rec(name, group, "FAIL", detail + " ← " + "、".join(issues))
    elif ms > 3000:
        rec(name, group, "DEGRADED", detail + " ← 耗时过长")
    elif carve_ratio < 0.001:
        rec(name, group, "DEGRADED", detail + " ← 几乎没刻出任何东西")
    elif core_std < 0.005and core.mean() > 0.002:
        # 板心被"均匀浅刻"：有深度但几乎无起伏 —— 这是无纹样输入的典型症状。
        # 判据：起伏σ 极小（<0.005cm）且均值不为 0（确实刻下去了）
        rec(name, group, "DEGRADED",
            detail + f" ← **板心均匀浅刻 {core.mean()*10:.2f}mm 且无起伏（无有效纹样）**")
    elif carve_ratio > 0.97and core_std < 0.02:
        # 整板刻满且起伏很弱：多半是噪声驱动的浅刻，纹样已不可辨识
        rec(name, group, "DEGRADED",
            detail + " ← 整板浅刻但起伏弱，纹样辨识度低")
    else:
        rec(name, group, "OK", detail)
    return {"carve_ratio": carve_ratio, "max_carve": max_carve,
            "faces": faces, "ms": ms}


# ================================================================ 各组
def group_blur() -> None:
    section("A · 模糊纹样（低对比 / 失焦 / 噪声）")
    print("预期：高度场被抹平，槽浅但不应崩溃\n")
    cases = [
        ("轻微模糊 σ=2 对比0.5", blurry(200, 2.0, 0.5, 0.01)),
        ("中度模糊 σ=5 对比0.25", blurry(200, 5.0, 0.25, 0.02)),
        ("严重模糊 σ=10 对比0.1", blurry(200, 10.0, 0.1, 0.02)),
        ("极糊 σ=15 对比0.05", blurry(200, 15.0, 0.05, 0.03)),
        ("纯噪声", np.clip(np.random.RandomState(9).rand(200, 200), 0, 1)),
        ("几乎纯色(常量0.5)", np.full((200, 200), 0.5, dtype=np.float32)),
    ]
    for name, arr in cases:
        evaluate(name, "A", to_png(arr))


def group_broken() -> None:
    section("B · 线条残缺（断裂 / 斑驳 / 掉笔）")
    print("预期：断续的槽，仍应闭合且不粘连\n")
    for name, arr in [
        ("轻微残缺 gap=0.1", broken(200, 0.1, 0.1)),
        ("中度残缺 gap=0.35", broken(200, 0.35, 0.3)),
        ("严重残缺 gap=0.6", broken(200, 0.6, 0.5)),
        ("几乎全碎 gap=0.85", broken(200, 0.85, 0.7)),
    ]:
        evaluate(name, "B", to_png(arr))


def group_oversize() -> None:
    section("C · 超大尺寸（分辨率与宽高比极端）")
    print("预期：小图/极端比例不得崩溃，大图须受控\n")
    import server
    client = server.app.test_client()

    # 极小分辨率
    for w, h in [(1, 1), (2, 2), (4, 4), (8, 8), (3, 200)]:
        arr = np.random.RandomState(w * h).rand(h, w).astype(np.float32)
        evaluate(f"极小 {w}x{h}", "C", to_png(arr))

    # 极端宽高比
    for w, h in [(400, 8), (8, 400), (600, 20), (1000, 6)]:
        arr = (np.mgrid[0:h, 0:w][1] % 7 < 3).astype(np.float32)
        evaluate(f"极端比例 {w}x{h}", "C", to_png(arr))

    # 巨幅图（触发上限）
    big = np.tile(np.linspace(0, 1, 3000, dtype=np.float32), (3000, 1))
    png = to_png(big)
    print(f"       （3000x3000，PNG {len(png)//1024}KB）")
    evaluate("巨幅 3000x3000", "C", png)

    # 超大物理尺寸（应被 validate_params 拦）
    arr = np.random.RandomState(3).rand(120, 120).astype(np.float32)
    evaluate("板尺寸 200cm", "C", to_png(arr), {"boardW": "200", "boardD": "200"})
    evaluate("板尺寸 0.5cm", "C", to_png(arr), {"boardW": "0.5", "boardD": "0.5"})


def group_hairline() -> None:
    section("D · 极细纹样（亚像素线 / 密集网格）")
    print("预期：细线应尽量保留，掉到格宽以下则无法表达\n")
    for name, arr in [
        ("线宽1px 周期3px", hairlines(200, 3, 0.3)),
        ("线宽1px 周期2px", hairlines(200, 2, 0.4)),
        ("线宽1px 周期1px(全满)", hairlines(200, 1, 1.0)),
        ("1px 棋盘格", hairlines(200, 1, 1.0) * 0),
        ("高频 200x200 棋盘", (np.indices((200, 200)).sum(axis=0) % 2).astype(np.float32)),
    ]:
        evaluate(name, "D", to_png(arr))

    # 极简档下的表现（格宽最大，最易丢细节）
    print()
    arr = hairlines(200, 3, 0.3)
    evaluate("极细线 + 极简档", "D", to_png(arr), {"tolerance": "4"})
    evaluate("极细线 + 极精细档", "D", to_png(arr), {"tolerance": "0"})


def summary() -> None:
    section("汇总 · 容错能力评估")
    groups: dict[str, dict[str, int]] = {}
    for r in RESULTS:
        groups.setdefault(r["group"], {}).setdefault(r["status"], 0)
        groups[r["group"]][r["status"]] += 1

    names = {"A": "模糊纹样", "B": "线条残缺", "C": "超大尺寸", "D": "极细纹样"}
    print(f"{'类别':<12}{'正常':>6}{'降级':>6}{'失效':>6}   结论")
    total_fail = 0
    for g in sorted(groups):
        d = groups[g]
        ok, deg, fail = d.get("OK", 0), d.get("DEGRADED", 0), d.get("FAIL", 0)
        total_fail += fail
        if fail == 0 and deg == 0:
            concl = "✅ 完全容错"
        elif fail == 0:
            concl = "⚠️ 可用但有降级"
        else:
            concl = "❌ 存在失效"
        print(f"{names.get(g, g):<12}{ok:>6}{deg:>6}{fail:>6}   {concl}")

    print()
    fails = [r for r in RESULTS if r["status"] == "FAIL"]
    degs = [r for r in RESULTS if r["status"] == "DEGRADED"]
    print(f"总计 {len(RESULTS)} 项：正常 {len(RESULTS)-len(fails)-len(degs)}、"
          f"降级 {len(degs)}、失效 {len(fails)}")
    if fails:
        print("\n失效明细：")
        for r in fails:
            print(f"  [{r['group']}] {r['case']} — {r['detail']}")
    if degs:
        print("\n降级明细：")
        for r in degs:
            print(f"  [{r['group']}] {r['case']} — {r['detail']}")
    return total_fail


def main() -> int:
    group_blur()
    group_broken()
    group_oversize()
    group_hairline()
    fails = summary()
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
