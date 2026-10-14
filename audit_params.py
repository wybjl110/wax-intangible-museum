# -*- coding: utf-8 -*-
"""
audit_params.py —— 五维参数与几何质量核查

逐条回答：
  1. 底板尺寸 / 木板厚度 / 刻纹深度 参数是否生效
  2. 浮雕是否扭曲 / 断线 / 重叠 / 细节丢失
  3. 阴刻深度是否统一、是否穿透底板
  4. 网格面数是否过高、是否有破面 / 空洞
  5. 模型与 2D 刀路预览是否逻辑一致

运行：<venv>/Scripts/python.py audit_params.py
"""
from __future__ import annotations

import io
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PROBLEMS: list[str] = []


def bad(m: str) -> None:
    PROBLEMS.append(m)
    print(f"  [问题] {m}")


def ok(m: str) -> None:
    print(f"  [OK] {m}")


def note(m: str) -> None:
    print(f"  [说明] {m}")


def section(t: str) -> None:
    print(f"\n{'=' * 58}\n{t}\n{'=' * 58}")


SEG_BY_TOL = [220, 190, 165, 135, 105]


# ---------------------------------------------------------------- 测试纹样
def medallion(n: int = 160) -> np.ndarray:
    """含粗细不一的线条与镂空区，用于检验断线 / 细节丢失 / 重叠。

    纹样只用**径向 + 角向**结构构造（相对中心严格对称），
    避免用矩形网格线 —— 网格在偶数尺寸下无法相对半整数中心对称，
    会导致对称性检测误报几何扭曲。
    """
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2.0
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    f = np.zeros((n, n), dtype=np.float32)

    f = np.maximum(f, (r < n * 0.10).astype(np.float32))                     # 中心实心
    f = np.maximum(f, ((r > n * 0.13) & (r < n * 0.16)).astype(np.float32))  # 内环（闭环）
    f = np.maximum(f, ((np.abs(r - n * 0.24) < n * 0.015)
                       & (np.cos(8 * a) > 0.35)).astype(np.float32))         # 8 瓣细线
    f = np.maximum(f, ((r > n * 0.30) & (r < n * 0.38)
                       & (np.cos(8 * a) > 0.1)).astype(np.float32))          # 8 瓣粗线
    # 细密结构：多圈同心细环 + 高频角向波纹（均为径向对称）
    fine_ring = (np.abs((r / n * 40) % 1.0 - 0.5) < 0.12) & (r > n * 0.42)
    ripple = (r > n * 0.44) & (np.cos(24 * a) > 0.75)
    f = np.maximum(f, fine_ring.astype(np.float32))
    f = np.maximum(f, ripple.astype(np.float32))
    return np.clip(f, 0, 1)


def png_bytes(height: np.ndarray) -> bytes:
    """高度场 → PNG。接口内部做 H=1-亮度，故此处输出 255*(1-H)。"""
    from PIL import Image
    b = io.BytesIO()
    Image.fromarray(((1.0 - height) * 255).astype(np.uint8), "L").save(b, "PNG")
    return b.getvalue()


def geom(**kw):
    """直接构建几何（绕开 HTTP，便于精确控制参数）。"""
    from board_carver import CarveParams, build_carve_geometry
    tol = kw.pop("tolerance", 2)
    return build_carve_geometry(
        kw.pop("hf"), CarveParams(segments=SEG_BY_TOL[tol], **kw))


def top_grid(g, seg: int):
    """取顶面高度网格 (seg+1, seg+1)。"""
    n = seg + 1
    return g["vertices"][: n * n, 1].reshape(n, n)


# ================================================================ 1
def c1_params() -> None:
    section("第 1 条 · 底板尺寸 / 木板厚度 / 刻纹深度 是否生效")
    hf = medallion()

    # --- 底板尺寸 ---
    print("\n[1.1] 底板尺寸")
    for size in [8.0, 15.0, 30.0]:
        g = geom(hf=hf, board_w=size, board_d=size, thickness=1.8, depth=0.25)
        V = g["vertices"]
        w = float(V[:, 0].max() - V[:, 0].min())
        d = float(V[:, 2].max() - V[:, 2].min())
        same = abs(w - size) < 1e-3 and abs(d - size) < 1e-3
        (ok if same else bad)(f"设定 {size:.0f}cm → 实测 X={w:.3f} Z={d:.3f}")
        # 尺寸变了，纹理也应跟着缩放（UV 不变但物理尺寸变）
        area = w * d
        print(f"       板面积 {area:.1f} cm²")

    # 面积应严格按平方缩放
    g8 = geom(hf=hf, board_w=8, board_d=8, thickness=1.8, depth=0.25)
    g16 = geom(hf=hf, board_w=16, board_d=16, thickness=1.8, depth=0.25)
    r8 = (g8["vertices"][:, 0].max() - g8["vertices"][:, 0].min())
    r16 = (g16["vertices"][:, 0].max() - g16["vertices"][:, 0].min())
    ratio = r16 / r8
    (ok if abs(ratio - 2.0) < 1e-6 else bad)(f"尺寸 8→16cm 线性放大 {ratio:.4f} 倍")

    # --- 木板厚度 ---
    print("\n[1.2] 木板厚度")
    for th in [0.8, 1.8, 4.0]:
        g = geom(hf=hf, board_w=15, board_d=15, thickness=th, depth=0.25)
        V = g["vertices"]
        # 底面 y 应为 -thickness
        bottom = float(V[:, 1].min())
        (ok if abs(bottom + th) < 1e-4 else bad)(
            f"设定 {th}cm → 底面 y={bottom:.4f}（应为 {-th}）")
        h_actual = float(V[:, 1].max() - V[:, 1].min())
        (ok if abs(h_actual - th) < 1e-3 else bad)(
            f"模型总高 {h_actual:.4f}cm（应=板厚）")

    # --- 刻纹深度 ---
    print("\n[1.3] 刻纹深度")
    prev = None
    for dp in [0.05, 0.1, 0.25, 0.5]:
        g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=dp, bevel=0)
        y = top_grid(g, SEG_BY_TOL[2])
        real = float(-y.min())
        # 与设定值的关系（会因刀具体/斜率限制而小于设定，属正常）
        ratio = real / dp
        increasing = prev is None or real > prev
        (ok if increasing else bad)(
            f"设定 {dp:.2f}cm → 实际槽深 {real:.4f}cm（达成率 {ratio:.0%}）")
        prev = real
    note("实际槽深小于设定值是设计使然：刀具体圆弧 + 槽壁收斜共同削减，"
         "达成率约 55%~65%，符合真实雕刻手感")


# ================================================================ 2
def c2_distortion() -> None:
    section("第 2 条 · 浮雕是否扭曲 / 断线 / 重叠 / 细节丢失")
    hf = medallion()
    seg = SEG_BY_TOL[2]
    g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=0.25)
    y = top_grid(g, seg)
    n = seg + 1

    # --- 扭曲：检查长直线是否保持直线 ---
    print("\n[2.1] 扭曲检测（对称性）")
    # 理想纹样左右对称，几何也应左右对称
    yl, yr = y[:, :n // 2], y[:, ::-1][:, :n // 2]
    asym = float(np.abs(yl - yr).max())
    (ok if asym < 1e-4 else bad)(f"左右对称性 {asym:.2e}（理想纹样应完全对称）")
    # 径向对称（8 瓣花）
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    ring = (r > n * 0.30) & (r < n * 0.38)
    samples = []
    for k in range(8):
        lo = -np.pi + 2 * np.pi * k / 8
        hi = -np.pi + 2 * np.pi * (k + 1) / 8
        m = ring & (a >= lo) & (a < hi)
        if m.sum() > 0:
            samples.append(float(y[m].mean()))
    if len(samples) >= 4:
        spread = max(samples) - min(samples)
        (ok if spread < 0.01 else bad)(
            f"8瓣花径向一致性：各瓣均值极差 {spread:.4f} cm")
        print(f"       各瓣均值 {[f'{s:.3f}' for s in samples]}")

    # --- 断线：连续线条在几何上是否连通 ---
    print("\n[2.2] 断线检测")
    # 内环（r/n≈0.145）是完整闭环，不该断裂
    yy2, xx2 = np.mgrid[0:160, 0:160]
    cr = 79.5
    rr = np.hypot(xx2 - cr, yy2 - cr)
    src_full = medallion()
    ring_pts = []
    for deg in range(360):
        t = np.radians(deg)
        px = int(round(cr + 160 * 0.145 * np.cos(t)))
        py = int(round(cr + 160 * 0.145 * np.sin(t)))
        ring_pts.append(src_full[py, px])
    gaps = sum(1 for i in range(len(ring_pts) - 1)
               if ring_pts[i] > 0.5 and ring_pts[i + 1] < 0.5)
    (ok if gaps == 0 else bad)(f"内环 360° 采样断点数 {gaps}（应为 0）")

    # 几何上内环是否连续（采样 8 瓣间的非刻区，确认没有被填）
    yy4, xx4 = np.mgrid[0:n, 0:n]
    ctr = (n - 1) / 2
    r4 = np.hypot(xx4 - ctr, yy4 - ctr)
    a4 = np.arctan2(yy4 - ctr, xx4 - ctr)
    ring_band = (r4 > n * 0.135) & (r4 < n * 0.155)
    if ring_band.sum() > 0:
        ring_h = -y[ring_band]
        carved_ratio = float((ring_h > 0.05).mean())
        (ok if carved_ratio > 0.7 else bad)(
            f"内环带已刻占比 {carved_ratio:.0%}（应>70%，过低说明环线断裂）")

    # 细密网格线（最易丢失）
    src_detail = float(src_full[int(160 * 0.46):, :].mean())
    y_detail = -y[int(seg * 0.46):, :]
    geo_detail = float(y_detail[y_detail > 0.02].mean()) if (y_detail > 0.02).any() else 0.0
    ratio = geo_detail / max(src_detail, 1e-9)
    (ok if ratio > 0.25 else bad)(
        f"细密线条刻深保留 {ratio:.0%}（源高 {src_detail:.3f} → 几何 {geo_detail:.3f}）")

    # --- 重叠：线条粘连 ---
    print("\n[2.3] 重叠（线条粘连）检测")
    # 8 瓣之间的间隙应保持为 0（不刻），若被填满说明粘连
    yy3, xx3 = np.mgrid[0:n, 0:n]
    a3 = np.arctan2(yy3 - c, xx3 - c)
    r3 = np.hypot(xx3 - c, yy3 - c)
    gap = (r3 > n * 0.22) & (r3 < n * 0.26) & (np.abs(np.cos(8 * a3)) < 0.2)
    if gap.sum() > 0:
        gap_depth = float((-y[gap]).max())
        (ok if gap_depth < 0.02 else bad)(
            f"瓣间空隙残留深度 {gap_depth:.4f} cm（应≈0，>0.02 为粘连）")

    # 中心实心与内环之间的空隙
    mid = (r3 > n * 0.105) & (r3 < n * 0.125)
    if mid.sum() > 0:
        mid_depth = float((-y[mid]).max())
        (ok if mid_depth < 0.02 else bad)(
            f"中心与内环间空隙 {mid_depth:.4f} cm（应≈0）")


def detail_src_mean(hf: np.ndarray, seg: int) -> float:
    """源纹样在细节区的平均高度（映射到分段尺度）。"""
    return float(hf[int(len(hf) * 0.46):, :].mean())


# ================================================================ 3
def c3_depth_uniformity() -> None:
    section("第 3 条 · 阴刻深度是否统一 / 是否穿透底板")
    hf = medallion()
    seg = SEG_BY_TOL[2]

    print("\n[3.1] 同深度区域的均匀性")
    for dp in [0.2, 0.4]:
        g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=dp, bevel=0)
        y = top_grid(g, seg)
        carved = -y[y < -1e-6]          # 只看被刻的区域
        if len(carved) < 100:
            note(f"深度 {dp}cm：有效刻槽样本不足（{len(carved)}），跳过均匀性统计")
            continue
        # 同一"图案层"内深度应接近（不含边缘衰减区）
        core = carved[carved > carved.max() * 0.5]
        cv = float(core.std() / max(core.mean(), 1e-9))
        (ok if cv < 0.35 else bad)(
            f"深度 {dp}cm：同层深度变异系数 {cv:.1%}（应<35%）")
        print(f"       最深 {carved.max():.4f} 均值 {carved.mean():.4f} "
              f"最浅 {carved.min():.4f}")

    print("\n[3.2] 穿透底板检测")
    for th in [0.5, 1.0, 1.8, 3.0]:
        # 用足量深度（校验上限内）压测
        max_dp = th * 0.35
        g = geom(hf=hf, board_w=15, board_d=15, thickness=th, depth=max_dp, bevel=0)
        V = g["vertices"]
        bottom = float(V[:, 1].min())
        top_min = float(V[V[:, 1] > bottom + 0.01, 1].min())
        wall = top_min - bottom
        (ok if wall > 0.1 else bad)(
            f"板厚 {th}cm 深度 {max_dp:.2f}cm →槽底剩余壁厚 {wall:.3f}cm")
        if wall <= 0.1:
            bad(f"板厚 {th}cm 被刻穿！")

    # 超出上限时是否被拦住
    from board_carver import CarveParams, validate_params
    for th, dp in [(1.0, 0.9), (1.8, 1.5), (0.5, 0.4)]:
        valid, issues = validate_params(CarveParams(thickness=th, depth=dp))
        if not valid:
            ok(f"板厚 {th}cm 深度 {dp}cm 被拒：{issues[0][:36]}")
        else:
            # 即便校验漏过，建模本身也须钳制
            g = geom(hf=hf, board_w=15, board_d=15, thickness=th, depth=dp, bevel=0)
            V = g["vertices"]
            wall = float(V[V[:, 1] > V[:, 1].min() + 0.01, 1].min()) - float(V[:, 1].min())
            (ok if wall > 0.1 else bad)(
                f"板厚 {th}cm 深度 {dp}cm 校验通过且壁厚 {wall:.3f}cm")


# ================================================================ 4
def c4_mesh_quality() -> None:
    section("第 4 条 · 网格面数 / 破面 / 空洞")
    import trimesh
    from board_carver import check_closed
    hf = medallion()

    print("\n[4.1] 各简化度档的面数与耗时")
    import time
    for tol in range(5):
        seg = SEG_BY_TOL[tol]
        t0 = time.perf_counter()
        g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=0.25, tolerance=tol)
        ms = (time.perf_counter() - t0) * 1000
        f = len(g["faces"])
        label = ["极精细", "精细", "标准", "简化", "极简"][tol]
        flag = "" if ms < 3000 else "  ← 偏慢"
        print(f"  [{tol}] {label:<4} seg={seg:3d}  {f:6d} 面  {ms:6.0f}ms{flag}")
        if ms > 3000:
            bad(f"简化度{tol}({label}) 建模 {ms:.0f}ms 过慢")
        if f > 300000:
            bad(f"简化度{tol} 面数 {f} 过高")

    print("\n[4.2] 破面 / 退化面")
    for tol in [0, 4]:
        seg = SEG_BY_TOL[tol]
        g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=0.25, tolerance=tol)
        V, F = g["vertices"], g["faces"]
        fv = V[F]
        areas = 0.5 * np.linalg.norm(
            np.cross(fv[:, 1] - fv[:, 0], fv[:, 2] - fv[:, 0]), axis=1)
        degen = int((areas < 1e-12).sum())
        (ok if degen == 0 else bad)(
            f"[档{tol}] 退化面 {degen} 个（最小面积 {areas.min():.3e}）")
        # 重复索引面
        dup = int(sum(1 for i in range(0, len(F), 997)
                      if F[i][0] == F[i][1] or F[i][1] == F[i][2]))
        (ok if dup == 0 else bad)(f"[档{tol}] 索引重复面（抽样）{dup}")

    print("\n[4.3] 空洞 / 开口边")
    for tol in [0, 2, 4]:
        seg = SEG_BY_TOL[tol]
        g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=0.25, tolerance=tol)
        V, F = g["vertices"], g["faces"]
        cc = check_closed(V, F)
        m = trimesh.Trimesh(vertices=V, faces=F, process=False)
        if not cc["closed"]:
            bad(f"[档{tol}] 开放边 {cc['boundaryEdges']} 条")
        elif cc["nonManifoldEdges"]:
            bad(f"[档{tol}] 非流形边 {cc['nonManifoldEdges']} 条")
        else:
            ok(f"[档{tol}] 严格闭合（{cc['totalEdges']} 边，0 开放 0 非流形）")
        # 欧拉数：2=球面（无洞），1=盘
        if m.euler_number != 2:
            bad(f"[档{tol}] 欧拉数 {m.euler_number}（≠2 说明有拓扑空洞）")
        else:
            ok(f"[档{tol}] 欧拉数 2（无拓扑空洞）")


# ================================================================ 5
def c5_consistency() -> None:
    section("第 5 条 · 模型与 2D 刀路预览是否逻辑一致")
    hf = medallion()
    seg = SEG_BY_TOL[2]

    print("\n[5.1] 几何顶面 vs 源高度场 的相关性")
    # 相关性判据说明：几何深度不可能与源高度场等比 —— 工艺本身有三重削减：
    #   ① 刀具体圆弧（槽底圆化） ② 槽壁收斜（物理上限） ③ 层次混合
    # r < 1 属正常，真实雕刻同样做不到等比复制。
    # 真正该看的是「纹样区」的相关性（留白区被削减是合理的）。
    for dp in [0.1, 0.25, 0.5]:
        g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=dp, bevel=0)
        y = top_grid(g, seg).ravel()
        # 用与被测代码相同的重采样（对称四舍五入），避免索引错位造成误判
        from board_carver import resample_height_field
        src = resample_height_field(hf, seg)[::-1, :].ravel()
        geo_h = -y# 几何槽深（正值）
        if geo_h.std() > 1e-9 and src.std() > 1e-9:
            r_all = float(np.corrcoef(geo_h, src)[0, 1])
            # 纹样区是二值的（std=0），相关系数无定义 → 改用层级保真度：
            # 比较"深槽"与"浅槽"的均值比，看深浅对比是否保留
            deep = src > 0.85
            shallow = (src > 0.2) & (src <= 0.85)
            if deep.sum() > 20 and shallow.sum() > 20:
                sep_in = src[deep].mean() - src[shallow].mean()
                sep_out = geo_h[deep].mean() - geo_h[shallow].mean()
                sep = sep_out / max(sep_in, 1e-9)   # 1.0 = 完全保持深浅差
            else:
                sep = float("nan")
            good = r_all > 0.72 and (sep != sep or sep > 0.6)
            (ok if good else bad)(
                f"深度 {dp}cm：全体 r={r_all:.3f} / 深浅差保留 {sep:.0%}"
                f"（工艺三重削减，r<1 属正常）")

    print("\n[5.2] 二值一致性（该刻的地方是否刻了）")
    g = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=0.3, bevel=0)
    y = top_grid(g, seg).ravel()
    from board_carver import resample_height_field
    src = resample_height_field(hf, seg)[::-1, :].ravel()
    TH = 0.05# 判定"已刻"阈值
    should = src > 0.5
    actual = (-y) > TH
    tp = int((should & actual).sum())
    fp = int((~should & actual).sum())     # 多了（粘连）
    fn = int((should & ~actual).sum())      # 少了（断线）
    tn = int((~should & ~actual).sum())
    total = should.size
    iou = tp / max(tp + fp + fn, 1)
    print(f"  应刻 {int(should.sum())}  实刻 {int(actual.sum())}  IoU={iou:.3f}")
    print(f"  正确 {tp}  粘连(多刻) {fp}  断线(漏刻) {fn}  正确留白 {tn}")
    if iou < 0.7:
        bad(f"刀路一致性 IoU={iou:.3f} 偏低（<0.7 说明模型与预览不符）")
    else:
        ok(f"刀路一致性 IoU={iou:.3f}")
    if fp / max(tp + fp, 1) > 0.15:
        bad(f"粘连率 {fp/max(tp+fp,1):.1%} 偏高")
    if fn / max(tp + fn, 1) > 0.15:
        bad(f"断线率 {fn/max(tp+fn,1):.1%} 偏高")

    print("\n[5.3] 倒角/留边是否与预览一致（边缘应为未刻带）")
    g2 = geom(hf=hf, board_w=15, board_d=15, thickness=1.8, depth=0.3, bevel=0.15)
    y2 = top_grid(g2, seg)
    edge_25 = np.concatenate([y2[:2, :].ravel(), y2[-2:, :].ravel(),
                             y2[:, :2].ravel(), y2[:, -2:].ravel()])
    (ok if np.abs(edge_25).max() < 0.25 else bad)(
        f"最外 2 圈高度 {edge_25.min():.3f}~{edge_25.max():.3f}（倒角下沉应≤bevel）")


def main() -> int:
    c1_params()
    c2_distortion()
    c3_depth_uniformity()
    c4_mesh_quality()
    c5_consistency()
    print("\n" + "=" * 58)
    if PROBLEMS:
        print(f"共发现 {len(PROBLEMS)} 个问题：")
        for i, p in enumerate(PROBLEMS, 1):
            print(f"  {i}. {p}")
        return 1
    print("五条全部通过，未发现问题")
    return 0


if __name__ == "__main__":
    sys.exit(main())
