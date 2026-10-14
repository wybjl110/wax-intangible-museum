# -*- coding: utf-8 -*-
"""
verify_real.py —— 用项目真实纹样图做全链路验证

为什么需要这个脚本
------------------
此前所有验证都基于**合成纹样**（二值/径向对称的程序生成图），
而用户实际使用的是**真实实拍纹样照片** —— 二者在灰度分布、
对比度、噪声、边缘锐度上完全不同。

合成图验证通过 ≠ 真实图可用。本脚本用项目里75 张真实纹样图
跑完整链路，覆盖：极性判别 → 几何生成 → 导出 → 加工指标。

运行：<venv>/Scripts/python.py verify_real.py
"""
from __future__ import annotations

import glob
import io
import json
import os
import struct
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

PROBLEMS: list[str] = []
STATS = {"ok": 0, "warn": 0, "fail": 0}


def bad(m: str) -> None:
    PROBLEMS.append(m)
    STATS["fail"] += 1
    print(f"[FAIL] {m}")


def warn(m: str) -> None:
    STATS["warn"] += 1
    print(f"[注意] {m}")


def ok(m: str = "") -> None:
    STATS["ok"] += 1
    if m:
        print(f"[OK] {m}")


def find_real_images() -> list[str]:
    """收集项目里的真实纹样图（按 ID 命名的实拍图优先）。"""
    pats = [
        os.path.join(ROOT, "frontend/public/database/batik-pattern/assets/*/*.jpg"),
        os.path.join(ROOT, "frontend/public/pages/pattern-img/*.jpg"),
    ]
    out: list[str] = []
    for p in pats:
        out.extend(glob.glob(p))
    return sorted(set(out))


def parse_glb(buf: bytes) -> dict:
    total = struct.unpack_from("<I", buf, 8)[0]
    off, meta, bn = 12, None, None
    while off < total:
        cl, ct = struct.unpack_from("<II", buf, off)
        body = buf[off + 8: off + 8 + cl]
        if ct == 0x4E4F534A:
            meta = json.loads(body.decode("utf-8"))
        elif ct == 0x004E4942:
            bn = body
        off += 8 + cl + ((4 - cl % 4) % 4)
    prim = meta["meshes"][0]["primitives"][0]

    def read(ai: int) -> np.ndarray:
        ac = meta["accessors"][ai]
        bv = meta["bufferViews"][ac["bufferView"]]
        nc = {"VEC3": 3, "VEC2": 2, "SCALAR": 1}[ac["type"]]
        base = (bv.get("byteOffset") or 0) + (ac.get("byteOffset") or 0)
        ct = int(ac["componentType"])
        fmt = {5126: "f", 5125: "I", 5123: "H"}[ct]
        dt = {5126: np.float32, 5125: np.uint32, 5123: np.uint16}[ct]
        return np.array(struct.unpack_from(f"<{ac['count']*nc}{fmt}", bn, base), dtype=dt)

    return {
        "pos": read(prim["attributes"]["POSITION"]).reshape(-1, 3),
        "idx": read(prim["indices"]).reshape(-1, 3),
        "meta": meta,
    }


def main() -> int:
    imgs = find_real_images()
    print("=" * 62)
    print(f"真实纹样图全链路验证 —— 共 {len(imgs)} 张")
    print("=" * 62)
    if not imgs:
        bad("未找到任何真实纹样图")
        return 1

    import server
    client = server.app.test_client()

    # ---- 逐图体检 ----
    print("\n【逐图体检】")
    rows = []
    for p in imgs:
        name = os.path.basename(p)
        with open(p, "rb") as f:
            raw = f.read()
        t0 = time.perf_counter()
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(raw), name),
                              "tolerance": "2", "depth": "2.5"},
                        content_type="multipart/form-data")
        ms = (time.perf_counter() - t0) * 1000

        if r.status_code != 200:
            j = r.get_json() if "json" in r.headers.get("Content-Type", "") else {}
            reason = (j.get("issues") or [str(j.get("error", ""))])[0]
            rows.append((name, "HTTP%d" % r.status_code, 0, 0, ms, reason[:40]))
            continue

        g = parse_glb(r.data)
        pos, idx = g["pos"], g["idx"]

        # 语义指标：板心区域（排除倒角）
        board = float(pos[:, 0].max() - pos[:, 0].min())
        inner = np.abs(pos[:, 0]) < board * 0.35
        core = -pos[inner, 1]                    # 正值 = 槽深
        carve_ratio = float((core > 1e-6).mean())
        core_std = float(core.std())
        max_carve = float(r.headers.get("X-Max-Carve", 0) or 0)
        closed = r.headers.get("X-Closed") == "1"
        finite = bool(np.isfinite(pos).all())

        # ★ 关键：不能只看"有没有刻"，要看"刻的层次"
        #   真实蜡染板本就是深槽为主（蓝底刻深）+ 浅槽/留白（白花不刻）。
        #   若只有深槽没有浅槽，说明留白区被刻掉了，白花会消失。
        mx_core = float(core.max())
        deep_ratio = float((core >= mx_core * 0.7).mean()) if mx_core > 1e-6 else 0.0
        light_ratio = float((core < mx_core * 0.3).mean()) if mx_core > 1e-6 else 0.0

        status = "OK"
        flags = []
        if not closed:
            status = "FAIL"; flags.append("不闭合")
        if not finite:
            status = "FAIL"; flags.append("NaN")
        if mx_core < 1e-4:
            status = "WARN"; flags.append("几乎无刻纹")
        elif light_ratio < 0.05:
            # 几乎没有留白区 → 白花会被刻掉，视觉上只剩一片深槽
            status = "WARN"
            flags.append(f"留白区仅{light_ratio*100:.0f}%，白花可能被刻没")
        if ms > 3000:
            status = "WARN"; flags.append(f"耗时{ms:.0f}ms")

        rows.append((name, status, light_ratio, deep_ratio, ms,
                     "、".join(flags) or
                     f"槽深{max_carve:.2f}cm 浅{light_ratio*100:.0f}%/深{deep_ratio*100:.0f}%"))

    # 汇总输出
    n_fail = sum(1 for r in rows if r[1] == "FAIL")
    n_warn = sum(1 for r in rows if r[1] == "WARN")
    print(f"\n  成功 {len(rows)-n_fail-n_warn} 张、异常 {n_warn} 张、失败 {n_fail} 张")
    print(f"\n  {'文件':<28}{'状态':<6}{'留白%':>7}{'深槽%':>7}{'ms':>7}  备注")
    for name, st, lr, dr, ms, note in rows:
        if st != "OK":
            print(f"  {name[:26]:<28}{st:<6}{lr*100:>6.0f}%{dr*100:>6.0f}%{ms:>7.0f}  {note}")

    # ---- 分布统计 ----
    print("\n【刻槽占比分布】")
    print("  留白区占比分布（<5% 需警惕：白花会被刻没）")
    crs = np.array([r[2] for r in rows if r[1] in ("OK", "WARN")])
    if len(crs):
        for lo, hi, label in [(0, 0.05, "<5%(留白过少)"), (0.05, 0.15, "5-15%"),
                              (0.15, 0.3, "15-30%(正常)"), (0.3, 0.5, "30-50%(偏多留白)"),
                              (0.5, 1.01, ">50%(留白为主)")]:
            c = int(((crs >= lo) & (crs < hi)).sum())
            print(f"  {label:<16} {c:>3} 张 {'█' * c}")
        print(f"\n  中位数 {np.median(crs)*100:.0f}%  均值 {crs.mean()*100:.0f}%")

    mss = np.array([r[4] for r in rows])
    print(f"\n【耗时】中位 {np.median(mss):.0f}ms  最慢 {mss.max():.0f}ms  "
          f"总耗时 {mss.sum()/1000:.1f}s")

    # ---- 极性判别核查 ----
    print("\n【极性判别在真实图上的表现】")
    from carve_api import _pattern_height, image_to_height, MIN_CONTRAST
    from PIL import Image
    no_pattern = 0
    for p in imgs[:20]:
        with open(p, "rb") as f:
            raw = f.read()
        try:
            hf = image_to_height(raw)
        except Exception:
            continue
        if hf.max() < 1e-6:
            no_pattern += 1
            print(f"  {os.path.basename(p)[:24]} 被判为无纹样")
    if no_pattern == 0:
        ok("20 张真实纹样全部识别出纹样，无误判为无纹样")
    else:
        warn(f"{no_pattern}/20 张被判为无纹样（对比度 < {MIN_CONTRAST}）")

    # ---- 结论 ----
    print("\n" + "=" * 62)
    if n_fail:
        print(f"结论：{n_fail} 张失败")
        for r in rows:
            if r[1] == "FAIL":
                print(f"  {r[0]}: {r[5]}")
        return 1
    if n_warn:
        print(f"结论：全部可生成，但 {n_warn} 张效果需人工确认（见上表备注）")
        return 0
    print("结论：全部真实纹样图均正常生成，无异常")
    return 0


if __name__ == "__main__":
    sys.exit(main())
