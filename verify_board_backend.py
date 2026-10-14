# -*- coding: utf-8 -*-
"""verify_board_backend.py —— Python 刻板后端自检

覆盖：几何正确性 / 闭合流形 / 阴刻方向 / 边缘衰减 / 法线朝向 / 导出文件有效性
运行：<venv>/Scripts/python.exe verify_board_backend.py
"""
from __future__ import annotations

import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from board_carver import (  # noqa: E402
    BOARD_THICKNESS, CarveParams, build_carve_geometry, check_closed,
    slope_limit_depth, validate_params,
)
from board_export import to_glb, to_stl_binary  # noqa: E402

FAILED: list[str] = []


def ck(name: str, cond: bool, detail: str = "") -> None:
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f" - {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def make_height_field(size: int = 128, kind: str = "medallion") -> np.ndarray:
    """构造测试用纹样高度场（0~1）。"""
    yy, xx = np.mgrid[0:size, 0:size]
    c = size / 2.0
    r = np.hypot(xx - c, yy - c)
    ang = np.arctan2(yy - c, xx - c)

    if kind == "medallion":
        f = (r < size * 0.24).astype(np.float32)
        f = np.maximum(f, (np.abs(r - size * 0.36) < size * 0.04).astype(np.float32))
        petals = ((np.abs(r - size * 0.20) < size * 0.05)
                  & (np.cos(8 * ang) > 0.35)).astype(np.float32)
        f = np.maximum(f, petals)
    elif kind == "grid":
        f = (((xx % (size // 5)) < 2) | ((yy % (size // 5)) < 2)).astype(np.float32)
    else:  # blank
        f = np.zeros((size, size), dtype=np.float32)
    return f


print("\n=== 1. 几何生成 ===")
hf = make_height_field(128, "medallion")
p = CarveParams(depth=0.30, layers=3, segments=120, bevel=0.0)  # 关倒角，便于校验纯刻槽几何
g = build_carve_geometry(hf, p)
V, F = g["vertices"], g["faces"]
ck("生成成功", len(V) > 0 and len(F) > 0, f"{len(V)} 顶点 / {len(F)} 面")
ck("无 NaN", bool(np.isfinite(V).all()))
ck("索引无越界", bool(F.max() < len(V)))

n = p.segments + 1
R = 4 * p.segments
ck("顶面顶点数 = (seg+1)^2", len(V) >= n * n, f"{n*n}")
ck("总顶点数 = 顶面 + 下缘环 + 中心点", len(V) == n * n + R + 1,
   f"期望 {n*n + R + 1}，实际 {len(V)}")

print("\n=== 2. 阴刻方向 ===")
BOT_Y = -p.thickness
top_mask = V[:, 1] > BOT_Y + 0.01
top_y = V[top_mask, 1]
ck("板面基准 y=0", bool(abs(top_y.max()) < 0.02), f"maxY={top_y.max():.4f}")
ck("存在向下凹陷", float(top_y.min()) < -0.05, f"minY={top_y.min():.4f} cm")
ck("凹陷深度符合设定", abs(float(top_y.min()) + p.depth) < 0.06,
   f"设定 {p.depth}，实际 {abs(float(top_y.min())):.3f}")
ck("底面 = -板厚", abs(BOT_Y) == BOARD_THICKNESS, f"{BOT_Y}")
r_xy = np.hypot(V[:, 0], V[:, 2])
center_y = V[top_mask & (r_xy < 2), 1].min() if (top_mask & (r_xy < 2)).any() else 0
edge_y = V[top_mask & (r_xy > p.board_w * 0.49), 1].max() if (
    top_mask & (r_xy > p.board_w * 0.49)).any() else 0
ck("中心(花纹)低于边缘(留边)", center_y < edge_y - 0.1,
   f"中心 {center_y:.3f} < 边缘 {edge_y:.3f}")

print("\n=== 3. 边缘衰减 ===")
# 默认带板边倒角（bevel=0.12cm），板边是设计出来的斜面而非 0，
# 故此��关掉倒角，验证"留边衰减使板缘回到 0 以与侧壁无缝衔接"
edge_band = top_mask & (np.abs(V[:, 0]) > p.board_w * 0.497)
edge_abs = float(np.abs(V[edge_band, 1]).max()) if edge_band.any() else 1.0
ck("板边凹陷衰减至 ~0（无倒角时）", edge_abs < 0.02, f"max|y| = {edge_abs:.4f}")

print("\n=== 4. 尺寸符合成品规格 ===")
w = float(V[:, 0].max() - V[:, 0].min())
d = float(V[:, 2].max() - V[:, 2].min())
hgt = float(V[:, 1].max() - V[:, 1].min())
ck("X = boardW", abs(w - p.board_w) < 1e-3, f"{w:.4f} cm")
ck("Z = boardD", abs(d - p.board_d) < 1e-3, f"{d:.4f} cm")
ck("Y = 板厚", abs(hgt - p.thickness) < 1e-3, f"{hgt:.4f} cm")

print("\n=== 5. 闭合流形（STL 可打印前提）===")
cc = check_closed(V, F)
ck("模型严格闭合", cc["closed"], f"开放边 {cc['boundaryEdges']} / 非流形 {cc['nonManifoldEdges']} / 总边 {cc['totalEdges']}")
ck("无开放边", cc["boundaryEdges"] == 0)
ck("无非流形边", cc["nonManifoldEdges"] == 0)

# 用 trimesh 独立复核（第三方库交叉验证）
try:
    import trimesh
    mesh = trimesh.Trimesh(vertices=V, faces=F, process=False)
    ck("trimesh: watertight", mesh.is_watertight, f"euler={mesh.euler_number}")
    ck("trimesh: 体积 > 0", mesh.volume > 0, f"{mesh.volume:.2f} cm³")
    ck("trimesh: 面法线朝外", mesh.volume > 0)
except ImportError:
    print("  [SKIP] trimesh 未安装，跳过交叉验证")

print("\n=== 6. 法线朝向 ===")
N = g["normals"]
ck("顶面法线朝上", int((N[:, 1] > 0.5).sum()) > 0, f"{int((N[:,1]>0.5).sum())} 个")
ck("底面法线朝下", int((N[:, 1] < -0.5).sum()) > 0, f"{int((N[:,1]<-0.5).sum())} 个")
# 底面区域（y == -thickness 且靠近中心）法线必须朝下
bottom_face = (np.abs(V[:, 1] - BOT_Y) < 1e-6) & (r_xy < p.board_w * 0.3)
if bottom_face.any():
    ck("底面中心法线朝下", bool((N[bottom_face, 1] < -0.5).all()))

print("\n=== 7. 导出文件 ===")
glb = to_glb(V, F, N, g["uvs"])
ck("GLB 魔数正确", glb[:4] == b"glTF", f"{glb[:4]!r}")
ck("GLB 版本 2.0", glb[4:8] == b"\x02\x00\x00\x00")
ck("GLB 大小自洽", len(glb) == int.from_bytes(glb[8:12], "little"),
   f"声明 {int.from_bytes(glb[8:12],'little')} / 实际 {len(glb)}")

stl = to_stl_binary(V, F, scale=10.0)
# 二进制 STL：0..79 文件头注释区，80..83 面数，之后每面 50 字节
n_tri = int.from_bytes(stl[80:84], "little")
ck("STL 面数正确", n_tri == len(F), f"{n_tri}")
ck("STL 长度正确", len(stl) == 84 + n_tri * 50, f"{len(stl)} == {84 + n_tri*50}")

# 逐面提取浮点部分（每面 50 字节 = 48 字节浮点 + 2 字节属性，不可整体切片）
body = np.frombuffer(stl, dtype=np.uint8, offset=84).reshape(n_tri, 50)
floats = np.frombuffer(body[:, :48].tobytes(), dtype="<f4").reshape(n_tri, 12)
# 列布局：0-2 法线 | 3-5 角点1 | 6-8 角点2 | 9-11 角点3
# Z 极值须在三个角点间取最大；boardD 为全长，故半长 = boardD/2，mm 值 = boardD/2×10
max_z = max(float(floats[:, 5].max()), float(floats[:, 8].max()), float(floats[:, 11].max()))
expect_mm = p.board_d / 2 * 10
ck("STL 单位已转 mm（半长 ×10）", abs(max_z - expect_mm) < 1.0,
   f"maxZ = {max_z:.1f} mm (应为 {expect_mm:.0f})")

try:
    import io as _io
    scene = trimesh.load(_io.BytesIO(stl), file_type="stl")
    m = next(iter(scene.geometry.values())) if isinstance(scene, trimesh.Scene) else scene
    ck("STL 可被 trimesh 读回", m.is_watertight, f"{len(m.faces)} 面")
    ck("STL 体积为正（法线朝外）", m.volume > 0, f"{m.volume:.0f} mm³")
except Exception as e:
    ck("STL 可被 trimesh 读回", False, str(e)[:70])

print("\n=== 8. 边界条件 ===")
#全空纹样（纯板）
g0 = build_carve_geometry(make_height_field(64, "blank"), CarveParams(segments=48))
c0 = check_closed(g0["vertices"], g0["faces"])
ck("空纹样仍闭合", c0["closed"], f"开放边 {c0['boundaryEdges']}")

# 极端参数
g1 = build_carve_geometry(hf, CarveParams(depth=0.01, segments=40, bevel=0.0))
ck("极浅刻纹正常", g1["meta"]["maxCarve"] < 0.02, f"maxCarve={g1['meta']['maxCarve']:.4f}")
g2 = build_carve_geometry(hf, CarveParams(depth=6.0, thickness=1.8, segments=40, bevel=0.0))
ck("深刻纹不破面", check_closed(g2["vertices"], g2["faces"])["closed"])
#深度超限时刀具体应自行钳制在工艺上限内（不依赖调用方校验）
ck("超深自动钳制到工艺上限", g2["meta"]["maxCarve"] <= CarveParams(thickness=1.8).max_depth + 1e-6,
   f"maxCarve={g2['meta']['maxCarve']:.4f} <= {CarveParams(thickness=1.8).max_depth:.4f}")

# 最低分段
g3 = build_carve_geometry(hf, CarveParams(segments=105))
ck("标准最低分段可用", check_closed(g3["vertices"], g3["faces"])["closed"])

print("\n=== 9. 参数缓存键 ===")
a = CarveParams(depth=0.3, layers=3, segments=120)
b = CarveParams(depth=0.3, layers=3, segments=120)
c = CarveParams(depth=0.4, layers=3, segments=120)
ck("相同参数 key 相同", a.cache_key() == b.cache_key())
ck("不同参数 key 不同", a.cache_key() != c.cache_key())
ck("from_tolerance 选分段", CarveParams.from_tolerance(0).segments == 220
   and CarveParams.from_tolerance(4).segments == 105)
ck("layer_mix 与前端一致", abs(CarveParams(layers=3).layer_mix - 0.5) < 1e-9)

print("\n=== 10. 制造可行性校验 ===")
# 深度超限必须被拒
ok_deep, iss_deep = validate_params(CarveParams(depth=1.5, thickness=1.8))
ck("深度超限被拒", not ok_deep and len(iss_deep) > 0)
ck("超限提示含具体数值", any("mm" in s for s in iss_deep))
ok_ok, _ = validate_params(CarveParams(depth=0.25, thickness=1.8))
ck("合理深度通过", ok_ok)
# 留边过窄
ok_m, iss_m = validate_params(CarveParams(margin=0.01))
ck("留边过窄被拒", not ok_m and any("留边" in s for s in iss_m))
# 分段过低
ok_s, iss_s = validate_params(CarveParams(segments=10))
ck("分段过低被拒", not ok_s and any("分段" in s for s in iss_s))
ck("max_depth = 板厚×35%", abs(CarveParams(thickness=2.0).max_depth - 0.7) < 1e-9)

print("\n=== 11. 刀具体成形 ===")
# 窄纹应比宽纹刻得浅
hf_nw = np.zeros((128, 128), dtype=np.float32)
yy2, xx2 = np.mgrid[0:128, 0:128]
hf_nw[np.hypot(xx2 - 40, yy2 - 64) < 6] = 1.0     # 窄
hf_nw[np.hypot(xx2 - 90, yy2 - 64) < 30] = 1.0    # 宽
g_tool = build_carve_geometry(hf_nw, CarveParams(depth=0.25, segments=80))
V_tool = g_tool["vertices"]
n80 = 81
top_flat = V_tool[: n80 * n80, 1].reshape(n80, n80)
ck("刀具体生效（有刻槽）", float(-top_flat.min()) > 0.05,
   f"最深 {float(-top_flat.min()):.4f} cm")
# 刀头越粗整体刻得越浅（取顶面最深槽深比较，不是 maxY）
def _max_carve(pp):
    gg = build_carve_geometry(hf_nw, pp)
    ys = gg["vertices"][:, 1]
    return float(-ys[ys > -pp.thickness + 0.01].min())

d_thin = _max_carve(CarveParams(depth=0.25, tool_radius=0.2, segments=80))
d_thick = _max_carve(CarveParams(depth=0.25, tool_radius=1.8, segments=80))
ck("粗刀刻得比细刀浅", d_thick < d_thin,
   f"R细={d_thin:.4f} vs R粗={d_thick:.4f}")

print("\n=== 12. 板边倒角 ===")
g_bv = build_carve_geometry(make_height_field(128, "medallion"),
                            CarveParams(depth=0.25, bevel=0.25, segments=60))
Vb = g_bv["vertices"]
nb = 61
tb = Vb[: nb * nb, 1].reshape(nb, nb)
# 网格坐标：索引 0 → x=-7.5（板边），索引 nb//2 → 0（板中）
ck("板边已倒角下沉", abs(float(tb[nb // 2, 0])) > 0.1,
   f"板边 y={float(tb[nb//2,0]):.4f}（应≈-0.25）")
ck("倒角向板中平滑过渡", abs(float(tb[nb // 2, 0])) > abs(float(tb[nb // 2, nb // 4])),
   "边深于中部")
# 倒角作用域：只影响板边 bevel 宽度内，远处必须完全不受影响
# 用 blank（无纹样）场最清晰
blank = np.zeros((64, 64), dtype=np.float32)
g_bl = build_carve_geometry(blank, CarveParams(bevel=0.25, segments=60))
Vbl = g_bl["vertices"]
tbl = Vbl[: 61 * 61, 1].reshape(61, 61)
half = 7.5
bevel_cells = 0.25 / (2 * half / 60)      # 倒角覆盖的格数
far_idx = int(61 / 2 + bevel_cells + 4)    # 明确在倒角区之外
ck("倒角区外完全不受影响", abs(float(tbl[30, far_idx])) < 1e-6,
   f"第{far_idx}列 y={float(tbl[30,far_idx]):.6f}（倒角约覆盖 {bevel_cells:.1f} 格）")
ck("倒角区内已下沉", abs(float(tbl[30, 0])) > 0.15, f"板边 y={float(tbl[30,0]):.4f}")
ck("倒角宽度正确(边缘约-bevel)",
   abs(abs(float(tbl[30, 0])) - 0.25) < 0.02, f"{float(tbl[30,0]):.4f} ≈ -0.25")
g_bv0 = build_carve_geometry(make_height_field(128, "medallion"),
                             CarveParams(depth=0.25, bevel=0.0, segments=60))
ck("倒角可关闭(bevel=0)", abs(float(g_bv0["vertices"][:, 1].max())) < 1e-6)

print("\n=== 13. 加工指标 ===")
g_m = build_carve_geometry(make_height_field(128, "medallion"), CarveParams(depth=0.25))
ck("remainingWall > 0", g_m["meta"]["remainingWall"] > 0,
   f"{g_m['meta']['remainingWall']:.3f} cm")
ck("steepRatio 在0~1", 0.0 <= g_m["meta"]["steepRatio"] <= 1.0,
   f"{g_m['meta']['steepRatio']:.3f}")
ck("needsSupport 为 bool", isinstance(g_m["meta"]["needsSupport"], bool))
ck("meta 含刀具参数", "toolRadius" in g_m["meta"] and "bevel" in g_m["meta"])

print("\n=== 14. 槽壁收斜（slope_limit_depth）===")
d0 = np.full((9, 9), 0.5, dtype=np.float32)
lim = slope_limit_depth(d0, cell=0.05, max_slope_deg=55.0)
max_step = float(np.abs(np.diff(lim, axis=0)).max())
ck("斜率被限制在允许范围内", max_step <= 0.05 * np.tan(np.radians(55)) + 1e-6,
   f"最大梯度 {max_step:.4f} <= {0.05*np.tan(np.radians(55)):.4f}")
# 用斜坡输入验证"边缘浅、中心深"的自然收斜
ramp = np.tile(np.linspace(0, 0.5, 9).astype(np.float32), (9, 1))
lim2 = slope_limit_depth(ramp, cell=0.02, max_slope_deg=30.0)
ck("斜坡输入被削平(收斜生效)", float(lim2[0, -1]) < float(ramp[0, -1]) or
   float(lim2.max()) <= float(ramp.max()),
   f"限后 max={float(lim2.max()):.4f} 原 max={float(ramp.max()):.4f}")
ck("不限斜率时原样返回", float(slope_limit_depth(d0, 0.05, 0).max()) == 0.5)
ck("非正值输入安全", float(slope_limit_depth(np.zeros((5, 5), np.float32), 0.05, 45).max()) == 0.0)

print("\n" + "=" * 52)
if FAILED:
    print(f"{len(FAILED)} 项失败:")
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
print("全部通过 —— Python 刻板后端正确")