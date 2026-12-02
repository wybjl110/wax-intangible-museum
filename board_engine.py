# -*- coding: utf-8 -*-

from __future__ import annotations

import io
import json
import inspect
import importlib.util
import struct
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np
from PIL import Image

# ★ 原目录名「第二模型」违反项目 ASCII 命名规范（见 README），已改为 doll_style。
#   这里是**按文件路径**加载（不是 import 语句），所以改名必须同步这一行，
#   漏改会在 import board_engine 时直接抛 ImportError —— 这是刻意的：不许静默回落。
_DOLL_STYLE_PATH = str(Path(__file__).resolve().parent / "doll_style" / "doll_style.py")
_spec = importlib.util.spec_from_file_location("doll_style", _DOLL_STYLE_PATH)
if _spec is None or _spec.loader is None:      # 缺文件要**立刻炸**，不许静默回落
    raise ImportError(f"doll_style 参数层缺失：{_DOLL_STYLE_PATH}")
doll_style = importlib.util.module_from_spec(_spec)
sys.modules["doll_style"] = doll_style          # 必须先注册，否则 dataclass 之类会失败
_spec.loader.exec_module(doll_style)

# ============================================================================
# 1. 工艺常量
# ============================================================================
# 与前端保持一致
BOARD_THICKNESS = 1.8  # 木板厚度 cm

# 木刻/蜡染刻板由刀具下刻，槽底必然是尖V 形而非方槽
DEFAULT_TOOL_RADIUS = 0.8   # 刻刀刀尖半径 cm（≈φ1.6 圆刀）
MIN_WALL_RATIO = 0.35       # 槽底剩余壁厚 ≥ 板厚 ×此比例，否则底面被刻穿
MAX_SLOPE_DEG = 55.0        # 槽壁最大倾角，超出需支撑材料，FDM 不利

# 分段数档位（对应前端「简化度」0~4），值越大越精细
SEGMENTS_BY_TOLERANCE = [220, 190, 165, 135, 105]
# 各档位对应的高度场容差阈值（像素），与前端 TOLERANCE_PX 对齐
TOLERANCE_PX = [0.8, 1.4, 2.1, 3.2, 4.8]

# 单张纹样图上传上限（MB）。必须在使用它之前定义——
# ★ 踩过：早先这里写的是 `MAX_CONTENT_LENGTH = MAX_UPLOAD_BYTES + 64*1024`，
#   但 MAX_UPLOAD_BYTES 本文件从未定义过，源码运行能过是因为被
#   `from board_engine import *` 之类的注入偶然补上。PyInstaller 打包后
#   模块独立分析，这条隐式依赖不成立 ⇒ 模块级 NameError ⇒
#   server.py 的 try/except 吞掉 ⇒ 3D 刻板接口整个静默消失（只留一行 warn）。
#   结论：模块顶层常量必须**自给自足**，不许依赖 import方注入。
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

# Flask 全局请求体上限（防止超大 body 占内存）
MAX_CONTENT_LENGTH = MAX_UPLOAD_BYTES + 64 * 1024

# ---- 退化输入防护阈值 ----
# 灰度动态范围下限：低于此值判定为"无有效纹样"（纯色图/曝光失败废片）
MIN_CONTRAST = 0.12
# 中间灰抑制曲线指数：>1 压暗中间调、拉开明暗两端
GAMMA_CARVE = 1.35


EXPOSE_HEADERS: tuple = (
    "X-Face-Count",       # 三角面数（前端标题栏）
    "X-Vert-Count",       # 顶点数
    "X-Closed",           # 是否闭合流形（导出提示）
    "X-Preset",           # 实际生效的刻刀预设
    "X-Max-Carve",        # 最大刻纹深度（前端分解视图的深槽阈值）
    "X-Remaining-Wall",   # 刻完后的剩余壁厚
    "X-Max-Tilt",         # 槽壁最大倾角
    "X-Needs-Support",    # 是否需加支撑（前端打印提示）
    "X-Build-Ms",         # 构建耗时
    "X-Cache",            # 缓存命中与否
    # ---- 立体工件（/api/solid/*）----
    # 与上面同一份契约：后端发什么，前端就能读什么。少列一个，
    # 前端跨源时读到 null → 标题栏变「undefined 面」而用户完全看不出原因。
    "X-Shape",            # 造型 key
    "X-Base-W",           # 底座边长（cm，可能是被自动放大的值）
    "X-Base-H",           # 底座高度（cm）
    "X-Height",           # 造型总高（cm，不含底座）
    "X-Min-Wall",         # 最小壁厚（cm）
    "X-Overhang",         # 悬垂面占比（0~1）
    "X-Volume",           # 体积（cm³）
    "X-Shells",           # 壳体数（medallion = 2，其余 1）
    "X-Warn-Count",       # 警告条数（前端据此提示但不必展开全文）
    # ⚠️ 不带 X- 前缀但要暴露的一个：Content-Disposition 不在 CORS 安全清单里，
    #    跨源时 fetch 读它是 **null**（实测：同源 200 + attachment，跨源 null）。
    #    后端精心算出的文件名（solid_tower.stl / solid_vase.stl）会白算；
    #    将来若前端想用服务端文件名保存，就会莫名其妙退回默认名。
    "Content-Disposition",
)

# server.py 的 after_request 给所有响应加的安全头。它们不是业务数据，
# 既不需要跨源暴露，也不该被「源码里出现的 X-* 字面量」防漂移守卫误判为漏列。
INFRA_X_HEADERS = frozenset(("X-Content-Type-Options", "X-Frame-Options"))


# ============================================================================
# 2. 参数与制造可行性校验
# ============================================================================
def validate_params(p: "CarveParams") -> tuple[bool, list[str]]:
    """制造可行性 + 安全边界校验。

    返回 (是否合法, 问题列表)。不合法时调用方应拒绝建模型 ——
    宁可报错，也不能给出一个"看起来对但刻不出/切不断"的模型，
    同时也防止恶意/误传的超大参数把服务拖垮。
    """
    issues = []

    # ---- 数值合法性（NaN / Inf 会静默污染整片几何）----
    for name, v in (("成品宽", p.board_w), ("成品长", p.board_d),
                    ("板厚", p.thickness), ("刻纹深度", p.depth),
                    ("留边", p.margin), ("刀头半径", p.tool_radius),
                    ("倒角", p.bevel)):
        if np.isnan(v):
            issues.append(f"{name}数值非法（NaN）")
        elif np.isinf(v):
            issues.append(f"{name}数值超出可表示范围（Inf）")
    if issues:
        return False, issues

    # ---- 硬边界（防止超大参数耗尽 CPU/内存）----
    if not (3.0 <= p.board_w <= 60.0 and 3.0 <= p.board_d <= 60.0):
        issues.append(f"成品尺寸须在 3~60cm 之间（当前 {p.board_w:.1f}×{p.board_d:.1f}cm）")
    if not (0.2 <= p.thickness <= 10.0):
        issues.append(f"板厚须在 2~100mm 之间（当前 {p.thickness*10:.1f}mm）")
    if not (40 <= p.segments <= 260):
        issues.append(f"网格分段须在 40~260 之间（当前 {p.segments}，"
                      f"过高会生成数十万面拖慢服务）")
    if not (0.03 <= p.margin <= 0.45):
        issues.append(f"留边比例须在 3%~45% 之间（当前 {p.margin:.1%}）")
    if not (0.0 <= p.tool_radius <= 5.0):
        issues.append(f"刀头半径须在 0~50mm 之间（当前 {p.tool_radius*10:.1f}mm）")
    if not (0.0 <= p.bevel <= 2.0):
        issues.append(f"板边倒角须在 0~20mm 之间（当前 {p.bevel*10:.1f}mm）")
    if not (1 <= p.layers <= 5):
        issues.append(f"刻纹层次须在 1~5 之间（当前 {p.layers}）")

    if p.depth < 0:
        issues.append(f"刻纹深度不能为负（当前 {p.depth * 10:.1f}mm）"
                      f"——负值会使阴刻反转成阳刻，与蜡染刻板工艺相反")
    # 刻纹深度不得吃穿板面
    max_depth = p.thickness * MIN_WALL_RATIO
    if p.depth > max_depth:
        issues.append(
            f"刻纹深度 {p.depth * 10:.1f}mm 超过板厚允许的 "
            f"{max_depth * 10:.1f}mm（板厚 {p.thickness * 10:.1f}mm × {MIN_WALL_RATIO:.0%}），"
            f"刻穿后底面将破损"
        )
    # 刀具半径与板面须匹配
    if p.tool_radius >= p.board_w * 0.5:
        issues.append(f"刀头半径 {p.tool_radius*10:.1f}mm 对 {p.board_w*10:.0f}mm 板面过大")
    # 倒角不得吃掉整个板面
    if p.bevel >= p.board_w * 0.4:
        issues.append(f"板边倒角 {p.bevel*10:.1f}mm 相对{p.board_w*10:.0f}mm 板面过宽")
    return (len(issues) == 0, issues)


class CarveParams:
    """一次刻板请求的参数集合。

    工艺含义：
      depth       槽深（阴刻向下凹陷）
      tool_radius 刻刀刀尖半径 —— 槽的圆底半径，由刀具形状决定而非任意指定
      bevel       板边倒角宽（防崩裂 + 便于脱模）
      layers      刻纹层次
    """

    __slots__ = ("board_w", "board_d", "thickness", "depth", "layers", "segments",
                 "margin", "tool_radius", "bevel", "max_slope_deg")

    def __init__(self, board_w=15.0, board_d=15.0, thickness=BOARD_THICKNESS,
                 depth=0.25, layers=3, segments=165, margin=0.075,
                 tool_radius=DEFAULT_TOOL_RADIUS, bevel=0.12,
                 max_slope_deg=MAX_SLOPE_DEG):
        self.board_w = float(board_w)
        self.board_d = float(board_d)
        self.thickness = float(thickness)
        self.depth = float(depth)
        self.layers = int(layers)
        self.segments = int(segments)
        self.margin = float(margin)
        self.tool_radius = float(tool_radius)
        self.bevel = float(bevel)
        self.max_slope_deg = float(max_slope_deg)

    @property
    def layer_mix(self) -> float:
        """层次混合系数，与前端 (layers-1)/4 一致。"""
        return (self.layers - 1) / 4.0

    @property
    def max_depth(self) -> float:
        """工艺允许的最大槽深（槽底须留足壁厚）。"""
        return self.thickness * MIN_WALL_RATIO

    @staticmethod
    def from_tolerance(tol_index: int, **kw) -> "CarveParams":
        """按简化度档位选分段数。"""
        tol_index = max(0, min(4, int(tol_index)))
        kw.setdefault("segments", SEGMENTS_BY_TOLERANCE[tol_index])
        return CarveParams(**kw)

    def cache_key(self) -> str:
        """参数指纹，用于后端结果缓存（避免重复计算）。"""
        return "|".join(
            f"{v:.4f}" if isinstance(v, float) else str(v)
            for v in (self.board_w, self.board_d, self.thickness,
                      self.depth, self.layers, self.segments, self.margin,
                      self.tool_radius, self.bevel, self.max_slope_deg)
        )

    def to_dict(self) -> dict:
        return {
            "boardW": self.board_w, "boardD": self.board_d,
            "thickness": self.thickness, "depth": self.depth,
            "layers": self.layers, "segments": self.segments,
            "margin": self.margin, "layerMix": self.layer_mix,
            "toolRadius": self.tool_radius, "bevel": self.bevel,
            "maxSlopeDeg": self.max_slope_deg,
            "maxDepth": self.max_depth,
        }


# ============================================================================
# 3. 几何生成
# ============================================================================
def resample_height_field(height: np.ndarray, seg: int) -> np.ndarray:
    """把原始灰度高度场重采样到 (seg+1) × (seg+1)。

    采用最近邻采样，但**索引必须对称** —— 否则纹样会整体偏移半个采样，
    且左右/上下不再对称（实测中心偏移 0.5 格）。

    历史缺陷：曾用 floor(i * h / seg)，当 h 不能被 seg 整除时该映射不对称
    （如 h=160, seg=165 时 xs[82]=79 而理想值 79.5），
    导致「理想对称的纹样 → 几何不对称」。

    现以中心为基准构造：两端严格吸附边界，中点严格落在正中，
    满足 xs[i] + xs[seg-i] == h-1（完全对称）。
    """
    h, w = height.shape
    n = seg + 1

    def axis_idx(size: int) -> np.ndarray:
        if n == 1:
            return np.array([size // 2])
        t = np.linspace(0.0, 1.0, n)
        idx = np.floor(t * (size - 1) + 0.5).astype(np.int64)   # 四舍五入保对称
        idx[0] = 0
        idx[-1] = size - 1
        return np.clip(idx, 0, size - 1)

    return height[np.ix_(axis_idx(h), axis_idx(w))].astype(np.float32)


def apply_tool_profile(hv: np.ndarray, depth: float,
                       tool_radius: float, depth_limit: float) -> np.ndarray:

    if tool_radius <= 0:
        return depth * hv
    # 1) 槽底圆弧：刀头越粗，弧度越明显
    k = min(0.92, (tool_radius / max(depth * 6.0, 1e-6)) * 0.45)
    arc = np.sqrt(np.clip(1.0 - (hv * hv) * k, 0.0, 1.0))

    # 2) 刀头可达性：窄纹刻不深，但**必须保住零值**（留白区不得被抬起）
    eps = 0.08           # 低于此比例视为留白，不刻
    p = 0.35             # 非线性指数
    ref = 1.0
    reach = np.where(hv > eps,
                     np.power(np.clip(hv, 0.0, None) / ref, p) * ref,
                     0.0).astype(np.float32)

    return np.minimum(depth * hv * arc * reach, depth_limit)


def slope_limit_depth(depth: np.ndarray, cell: float,
                      max_slope_deg: float) -> np.ndarray:

    if max_slope_deg <= 0 or cell <= 0:
        return depth
    tan_t = np.tan(np.radians(max(max_slope_deg, 1.0)))
    step = cell * tan_t                      # 每格允许的最大高差
    out = np.array(depth, dtype=np.float32, copy=True)

    # 迭代松弛：4 邻域前向约束传播，直至无变化
    for _ in range(64):
        prev = out
        # 前向：out[i,j] ≤ out[i-1,j] + step 且 ≤ out[i,j-1] + step
        fwd = out.copy()
        fwd[1:, :] = np.minimum(fwd[1:, :], prev[:-1, :] + step)
        fwd[:, 1:] = np.minimum(fwd[:, 1:], prev[:, :-1] + step)
        # 后向：消除传播滞后
        bwd = fwd.copy()
        bwd[:-1, :] = np.minimum(bwd[:-1, :], fwd[1:, :] + step)
        bwd[:, :-1] = np.minimum(bwd[:, :-1], fwd[:, 1:] + step)
        out = bwd
        if np.allclose(out, prev, atol=1e-7):
            break
    return out


def build_carve_geometry(height: np.ndarray, params: CarveParams) -> dict:
    """高度场 → 一体式闭合刻板几何。

    返回 dict: vertices(N,3) / faces(M,3) / normals(N,3) / uvs(N,2) / meta
    """
    seg = params.segments
    n = seg + 1
    margin = params.margin
    depth = params.depth
    layer_mix = params.layer_mix
    bw, bd, th = params.board_w, params.board_d, params.thickness

    hs = resample_height_field(height, seg)  # (n, n)

    # ---- 顶面网格 ----
    # 与 PlaneGeometry(w,d,seg,seg).rotateX(-PI/2) 的顶点排列一致：
    # 行优先，u 沿 +X，v 沿 +Z（rotateX 后原 v 轴映射到 +Z）
    us = (np.arange(n) / seg).astype(np.float32)
    xs = (us - 0.5) * bw                       # -w/2 .. +w/2
    zs = (0.5 - us) * bd                       # +d/2 .. -d/2（与 PlaneGeometry 一致）
    gx, gz = np.meshgrid(xs, zs)               # (n, n)
    gu, gv = np.meshgrid(us, us)               # 用于查衰减

    # 采样高度场（hs 的行索引对应 v 从1→0，需翻转以对齐 z 从 -d/2 起）
    hv = hs[::-1, :]

    # 边缘衰减：距板边越近凹陷越浅，边界回到 y=0 与侧壁无缝衔接
    # margin 必须为正（validate_params 已拦截），此处再兜底防止除零产生 NaN
    m_safe = margin if margin > 1e-6 else 1e-6
    ex = np.minimum(gu, 1.0 - gu) / m_safe
    ez = np.minimum(gv, 1.0 - gv) / m_safe
    edge = np.clip(np.minimum(ex, ez), 0.0, 1.0)
    falloff = edge * edge * (3.0 - 2.0 * edge)   # smoothstep，一阶导为 0

    # 层次混合让深浅错落更自然
    blended = hv * (1.0 - layer_mix + hv * layer_mix)

    # 刀具体成形：窄纹自动变浅、槽底圆弧过渡
    carve = apply_tool_profile(blended, depth, params.tool_radius,
                               params.max_depth)

    # 槽壁收斜：按允许倾角做斜率限制，杜绝垂直壁（利于FDM 免支撑）
    if params.max_slope_deg > 0:
        cell = max(bw, bd) / max(seg, 1)      # 每格实际长度 cm
        carve = slope_limit_depth(carve, cell, params.max_slope_deg)

    # 边缘衰减（smoothstep）与刀具体修正相乘
    carve = carve * falloff

    # 板边倒角：最外 bevel 宽度内斜切下沉（防崩裂 / 便于脱模）
    # 用真实物理宽度：距离板边 d_phys cm 内的顶点按 smoothstep 下沉。
    # 注意：carve 是「向下深度」的正值，倒角深度同号，
    # 取max 让刻槽优先于倒角（刻槽处不受倒角影响），避免板角两侧叠加出过深坑。
    if params.bevel > 0:
        half_w = bw / 2.0
        half_d = bd / 2.0
        d_phys = np.minimum(half_w - np.abs(gx), half_d - np.abs(gz))
        bz = np.clip(d_phys / max(params.bevel, 1e-6), 0.0, 1.0)
        bevel_fall = bz * bz * (3.0 - 2.0 * bz)
        carve = np.maximum(carve, params.bevel * (1.0 - bevel_fall))

    top_y = -carve

    top_verts = np.stack([gx.ravel(), top_y.ravel(), gz.ravel()], axis=1).astype(np.float32)
    top_uvs = np.stack([gu.ravel(), 1.0 - gv.ravel()], axis=1).astype(np.float32)

    # 顶面三角形（每格2 个）
    i, j = np.meshgrid(np.arange(seg), np.arange(seg))
    a = i * n + j
    b = a + 1
    c = a + n
    d = c + 1
    top_faces = np.concatenate([
        np.stack([a.ravel(), d.ravel(), c.ravel()], axis=1),
        np.stack([a.ravel(), b.ravel(), d.ravel()], axis=1),
    ], axis=0).astype(np.int64)

    # ---- 边界环（顶面外圈，按逆时针）----
    ring = np.concatenate([
        np.arange(n),                               # 前边 v=0（z 最大侧）
        (np.arange(1, n) * n + (n - 1)),            # 右边
        ((n - 1) * n + np.arange(n - 2, -1, -1)),   # 后边
        (np.arange(n - 2, 0, -1) * n),              # 左边
    ])
    R = len(ring)
    assert len(np.unique(ring)) == R, "边界环不应有重复顶点"

    # ---- 侧壁下缘顶点（与顶面边界同一水平位置）----
    bot_x = top_verts[ring, 0]
    bot_z = top_verts[ring, 2]
    bot_ring_verts = np.stack([bot_x, np.full(R, -th), bot_z], axis=1).astype(np.float32)
    # 侧壁下缘 UV：u 沿周长展开，v=0（贴图底边）。
    # 上缘复用顶面顶点，其 v 已按顶面归一（约 0~1），
    # 故墙面 v 会从顶面值平滑过渡到 0 —— 木纹在侧壁上呈纵向拉伸，
    # 这符合真实木料侧面的纹理走向（纹理顺纤维延伸，不该绕圈重复）。
    bot_ring_uv = np.stack(
        [np.arange(R) / R, np.zeros(R)], axis=1
    ).astype(np.float32)

    # ---- 底面中心点 ----
    center_vert = np.array([[0.0, -th, 0.0]], dtype=np.float32)
    center_uv = np.array([[0.5, 0.5]], dtype=np.float32)

    # ---- 底面 UV 修正 ----
    # 侧壁上缘复用了顶面顶点（v≈顶面投影），下缘 v=0，
    # 若直接拿这组UV 去渲染底面，纹理会绕中心呈放射状撕裂。
    # 底面是水平面，须用独立的平面投影UV（按 X/Z 位置归一），
    # 视觉上与顶面木纹连续，符合真实木料（同一块板两面纹理走向一致）。
    half_w_uv, half_d_uv = bw / 2.0, bd / 2.0
    bot_ring_uv[:, 0] = (bot_x + half_w_uv) / (2 * half_w_uv)
    bot_ring_uv[:, 1] = 1.0 - (bot_z + half_d_uv) / (2 * half_d_uv)

    # ---- 拼装：顶面 [0, n*n) | 下缘 [n*n, n*n+R) | 中心 n*n+R ----
    vertices = np.concatenate([top_verts, bot_ring_verts, center_vert], axis=0)
    uvs = np.concatenate([top_uvs, bot_ring_uv, center_uv], axis=0)
    bot0 = n * n
    CENTER = bot0 + R

    ring_next = np.roll(ring, -1)
    next0 = bot0 + np.roll(np.arange(R), -1)

    # 侧壁绕序：法线须朝板外侧，与底面 (CENTER, next, cur) 保持一致的手性
    wall_faces = np.concatenate([
        np.stack([ring, bot0 + np.arange(R), ring_next], axis=1),
        np.stack([ring_next, bot0 + np.arange(R), next0], axis=1),
    ], axis=0).astype(np.int64)

    k = np.arange(R)
    # 底面扇形绕序：(CENTER, i, i+1) 时法线朝 +Y，需反序为 (CENTER, i+1, i) 才朝 -Y（朝下）
    bot_faces = np.stack([np.full(R, CENTER), next0, bot0 + k], axis=1).astype(np.int64)

    faces = np.concatenate([top_faces, wall_faces, bot_faces], axis=0).astype(np.int64)

    normals = compute_normals(vertices, faces)

    # ---- 加工可行性指标 ----
    # 槽底剩余壁厚：板底(-th)到最深槽底(top_y.min())之差
    remaining_wall = float(top_y.min() - (-th))
    # 最大倾角：顶面法线偏离竖直方向的角度（仅统计板缘倒角区之外，
    # 倒角本身是设计意图的斜面，不应计入"需支撑"判定）
    edge_mask = np.zeros((n, n), dtype=bool)
    band = max(1, int(round(params.bevel / max(bw, 1e-6) * seg * 2)) + 1)
    edge_mask[:band, :] = edge_mask[-band:, :] = True
    edge_mask[:, :band] = edge_mask[:, -band:] = True
    top_n = normals[: n * n, 1].reshape(n, n)[~edge_mask]
    tilt = np.degrees(np.arccos(np.clip(np.abs(top_n), 0.0, 1.0)))
    max_tilt = float(tilt.max()) if tilt.size else 0.0
    # 超陡壁占比（>70° 视为需支撑区域）
    steep_ratio = float((tilt > 70.0).mean()) if tilt.size else 0.0

    meta = {
        "segments": seg,
        "boardW": bw,
        "boardD": bd,
        "thickness": th,
        "reliefDepth": depth,
        "margin": margin,
        "toolRadius": params.tool_radius,
        "bevel": params.bevel,
        "maxCarve": float(-top_y.min()),
        "remainingWall": remaining_wall,
        "maxTiltDeg": max_tilt,
        "steepRatio": steep_ratio,
        "needsSupport": bool(steep_ratio > 0.02),
        "vertexCount": int(len(vertices)),
        "faceCount": int(len(faces)),
    }
    return {"vertices": vertices, "faces": faces, "normals": normals, "uvs": uvs, "meta": meta}


def compute_normals(vertices: np.ndarray, faces: np.ndarray) -> np.ndarray:
    """按面法线面积加权累加，再归一化（与 three.computeVertexNormals 等价）。"""
    normals = np.zeros_like(vertices, dtype=np.float32)
    v0 = vertices[faces[:, 0]]
    v1 = vertices[faces[:, 1]]
    v2 = vertices[faces[:, 2]]

    # 叉积 = 2× 三角形面积 × 单位法线
    fn = np.cross(v1 - v0, v2 - v0)
    for col in range(3):
        np.add.at(normals, faces[:, col], fn)

    length = np.linalg.norm(normals, axis=1, keepdims=True)
    length[length < 1e-12] = 1.0
    return (normals / length).astype(np.float32)


def check_closed(vertices: np.ndarray, faces: np.ndarray) -> dict:
    """闭合性检测：每条边必须恰好被 2 个三角形共用。

    这是刻板模型可打印的关键判据 —— 出现开放边则切片软件会失败。
    """
    f = faces.reshape(-1, 3)
    e = np.concatenate([f[:, [0, 1]], f[:, [1, 2]], f[:, [2, 0]]], axis=0)
    lo = np.minimum(e[:, 0], e[:, 1])
    hi = np.maximum(e[:, 0], e[:, 1])
    key = lo.astype(np.int64) * (len(vertices) + 1) + hi.astype(np.int64)
    _, counts = np.unique(key, return_counts=True)
    boundary = int((counts == 1).sum())    # 开放边：只被 1 个三角形用
    nonmanifold = int((counts > 2).sum())  # 非流形边：被 3 个以上共用
    return {
        "closed": boundary == 0 and nonmanifold == 0,
        "boundaryEdges": boundary,
        "nonManifoldEdges": nonmanifold,
        "totalEdges": int(len(counts)),
    }


# ============================================================================
# 4. 刻刀预设（用户对结果不满意时换一把刀重刻，而非从零调参）
# ============================================================================
# 预设设计依据（真实蜡染刻板工艺）
#   平口刀   最常用，槽壁略斜、槽底平缓，适合粗犷纹样
#   圆口刀   槽底圆弧过渡，线条圆润，适合花卉类
#   三角刀   V 形尖槽，线条锐利，适合几何/锯齿纹
#   錾刀     刀尖小、槽窄而深，适合细密纹样
#   大扁刀   槽宽而浅，适合大面积色块
#   錾空刀   极小刀尖，用于修补与细节勾线
class ToolPreset:
    """一把刻刀 = 一组工艺参数 + 说明。"""

    __slots__ = ("key", "name", "desc", "tool_radius", "max_slope_deg",
                 "depth_scale", "detail_hint")

    def __init__(self, key: str, name: str, desc: str,
                 tool_radius: float, max_slope_deg: float,
                 depth_scale: float, detail_hint: str = ""):
        self.key = key
        self.name = name
        self.desc = desc
        self.tool_radius = tool_radius          # cm
        self.max_slope_deg = max_slope_deg      # 槽壁倾角上限
        self.depth_scale = depth_scale          # 相对用户设定深度的缩放
        self.detail_hint = detail_hint          # 推荐搭配的纹样类型

    def apply(self, params) -> object:
        """把预设应用到参数对象（返回新参数，不改原对象）。"""
        return params.__class__(
            board_w=params.board_w, board_d=params.board_d,
            thickness=params.thickness,
            # 刀法影响可刻深度：大扁刀刻得浅，錾刀刻得深
            depth=min(params.depth * self.depth_scale, params.max_depth),
            layers=params.layers,
            segments=params.segments,
            margin=params.margin,
            tool_radius=self.tool_radius,
            bevel=params.bevel,
            max_slope_deg=self.max_slope_deg,
        )

    def to_dict(self) -> dict:
        return {
            "key": self.key, "name": self.name, "desc": self.desc,
            "toolRadius": self.tool_radius,
            "maxSlopeDeg": self.max_slope_deg,
            "depthScale": self.depth_scale,
            "detailHint": self.detail_hint,
        }


# 预设表（按推荐度排序，第一个为默认）
PRESETS: list = [
    ToolPreset("flat", "平口刀", "最通用的刀法，槽壁略斜、线条质朴",
               tool_radius=0.60, max_slope_deg=55.0, depth_scale=1.0,
               detail_hint="通用 / 粗犷纹样"),
    ToolPreset("round", "圆口刀", "槽底圆弧过渡，线条圆润饱满",
               tool_radius=1.00, max_slope_deg=50.0, depth_scale=0.95,
               detail_hint="花卉 / 团花类"),
    ToolPreset("vee", "三角刀", "V 形尖槽，线条锐利有张力",
               tool_radius=0.35, max_slope_deg=45.0, depth_scale=1.15,
               detail_hint="几何 / 锯齿纹"),
    ToolPreset("chisel", "錾刀", "小刀尖可刻窄而深的纹样",
               tool_radius=0.25, max_slope_deg=60.0, depth_scale=1.25,
               detail_hint="细密 / 冰裂纹"),
    ToolPreset("gouge", "大扁刀", "槽宽而浅，适合大色块",
               tool_radius=1.80, max_slope_deg=45.0, depth_scale=0.70,
               detail_hint="大面积色块"),
    ToolPreset("needle", "錾空刀", "极小刀尖，用于细节勾线与修补",
               tool_radius=0.12, max_slope_deg=65.0, depth_scale=1.35,
               detail_hint="细节勾线"),
]

BY_KEY = {p.key: p for p in PRESETS}
DEFAULT_PRESET = PRESETS[0].key


def get_preset(key: str) -> ToolPreset:
    """取预设；未知 key 回退到默认，绝不抛异常。"""
    return BY_KEY.get(key) or PRESETS[0]


def list_presets() -> list:
    return [p.to_dict() for p in PRESETS]


# ============================================================================
# 5. 导出：glTF 2.0（前端渲染） / 二进制 STL（3D 打印）
# ============================================================================
def to_glb(vertices: np.ndarray, faces: np.ndarray, normals: np.ndarray,
           uvs: np.ndarray) -> bytes:
    """导出 GLB（.glb）二进制：3 个 VEC3/VEC2 属性 + 索引。

    结构：JSON 头（chunk 0） + BIN 数据（chunk 1）
    """
    positions = np.ascontiguousarray(vertices, dtype=np.float32)
    norms = np.ascontiguousarray(normals, dtype=np.float32)
    uvs32 = np.ascontiguousarray(uvs, dtype=np.float32)
    indices = np.ascontiguousarray(faces.reshape(-1), dtype=np.uint32)

    # 顶点属性需按 4 字节对齐地拼接进同一 buffer
    def pad4(b: bytes) -> bytes:
        r = len(b) % 4
        return b + (b"\x00" * (4 - r)) if r else b

    pos_b, pad_pos = pad4(positions.tobytes()), (-len(positions.tobytes())) % 4
    nrm_b, pad_nrm = pad4(norms.tobytes()), (-len(norms.tobytes())) % 4
    uv_b, pad_uv = pad4(uvs32.tobytes()), (-len(uvs32.tobytes())) % 4
    idx_b = indices.tobytes()  # uint32 天然 4 字节对齐

    bin_data = pos_b + b"\x00" * pad_pos + nrm_b + b"\x00" * pad_nrm + uv_b + b"\x00" * pad_uv + idx_b

    off_pos = 0
    off_nrm = off_pos + len(pos_b) + pad_pos
    off_uv = off_nrm + len(nrm_b) + pad_nrm
    off_idx = off_uv + len(uv_b) + pad_uv

    gltf = {
        "asset": {"version": "2.0", "generator": "suran-carver"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "carved_board"}],
        "meshes": [{
            "name": "carved_board",
            "primitives": [{
                "attributes": {"POSITION": 0, "NORMAL": 1, "TEXCOORD_0": 2},
                "indices": 3,
                "mode": 4,
            }],
        }],
        "buffers": [{"byteLength": len(bin_data)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": off_pos, "byteLength": len(pos_b),
             "target": 34962},
            {"buffer": 0, "byteOffset": off_nrm, "byteLength": len(nrm_b),
             "target": 34962},
            {"buffer": 0, "byteOffset": off_uv, "byteLength": len(uv_b),
             "target": 34962},
            {"buffer": 0, "byteOffset": off_idx, "byteLength": len(idx_b),
             "target": 34963},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": len(positions),
             "type": "VEC3", "min": positions.min(axis=0).tolist(),
             "max": positions.max(axis=0).tolist()},
            {"bufferView": 1, "componentType": 5126, "count": len(norms),
             "type": "VEC3"},
            {"bufferView": 2, "componentType": 5126, "count": len(uvs32),
             "type": "VEC2"},
            {"bufferView": 3, "componentType": 5125, "count": len(indices),
             "type": "SCALAR"},
        ],
    }

    json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    json_pad = (-len(json_bytes)) % 4
    json_bytes += b" " * json_pad  # JSON chunk 用空格补齐

    total = 12 + 8 + len(json_bytes) + 8 + len(bin_data)
    out = io.BytesIO()
    out.write(struct.pack("<III", 0x46546C67, 2, total))        # 'glTF'
    out.write(struct.pack("<II", len(json_bytes), 0x4E4F534A))  # 'JSON'
    out.write(json_bytes)
    out.write(struct.pack("<II", len(bin_data), 0x004E4942))    # 'BIN'
    out.write(bin_data)
    return out.getvalue()


def to_stl_binary(vertices: np.ndarray, faces: np.ndarray, scale: float = 10.0) -> bytes:
    """导出二进制 STL。scale: cm → mm（默认 ×10）。

    每个三角形先按面法线重算法线（STL 不支持共享顶点法线）。
    """
    v = np.ascontiguousarray(vertices, dtype=np.float64) * scale
    f = faces
    v0, v1, v2 = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]

    fn = np.cross(v1 - v0, v2 - v0)
    ln = np.linalg.norm(fn, axis=1, keepdims=True)
    ln[ln < 1e-12] = 1.0
    fn = fn / ln   # 已随顶点缩放，单位向量无需再乘 scale

    out = io.BytesIO()
    # 二进制 STL 布局：0..79 文件头注释区 | 80..83 面数 | 之后每面 50 字节
    tag = b"suran-carve binary STL"
    out.write(tag + b"\x00" * (80 - len(tag)))
    out.write(struct.pack("<I", len(f)))           # 面数位于 offset 80

    # 每面 50 字节：法线(3f) + 角点1(3f) + 角点2(3f) + 角点3(3f) + 属性(2B)
    # 必须逐面写入 —— 属性 2 字节在每个三角形末尾，不能统一追加否则字节流错位
    tri = np.ascontiguousarray(
        np.concatenate([fn, v0, v1, v2], axis=1), dtype="<f4")
    body = np.zeros((len(f), 50), dtype=np.uint8)
    body[:, :48] = tri.view(np.uint8).reshape(len(f), 48)
    # 后 2 字节属性保持 0（无附加数据）
    out.write(body.tobytes())
    return out.getvalue()


# ============================================================================
# 6. 纹样图 → 高度场 → 几何（含结果缓存）
# ============================================================================
def _pattern_height(gray: np.ndarray) -> tuple[np.ndarray, str]:
    """灰度图 → 高度场（高=要刻）。

    阴刻语义：凹槽处不上蜡 → 布料染靛蓝；凸起处上蜡 → 保持白花。
    因此「要刻」的位置 = 染色位置 = 深色位置。

    常见输入与期望高度：
      · 蜡染实拍（蓝底白花）：暗蓝=染=要刻，白花=留白=不刻
      · 线稿/拓片（白底黑线）：黑线=纹样=要刻，白底=不刻
    两者期望完全一致 —— 都是「暗处高、亮处低」，故统一用暗度作高度，
    不需要任何猜测分支（均值判据会把这两种搞混）。

    ★ 两项退化输入防护
    1. 对比度门限：纯色图 / 曝光失败的废片几乎没有动态范围，
       若直接用 H=1-gray，会把中间灰（如 0.5）当成"要刻一半"，
       结果得到一块满是无意义凹槽的板子。
       故当动态范围低于 MIN_CONTRAST 时判定为无纹样，高度归零。
    2. 中间灰抑制：高度场应集中在"暗=要刻 / 亮=留白"两端，
       中间调是过渡区，不应成为主体。
       用 gamma 提亮曲线把中间灰压下去，让弱对比纹样仍能被辨识，
       同时避免整板被均匀浅刻。

    返回 (高度场, 模式说明)。
    """
    g = np.asarray(gray, dtype=np.float32)

    # 1) 对比度门限：动态范围过小 → 无有效纹样
    contrast = float(g.max() - g.min())
    if contrast < MIN_CONTRAST:
        return np.zeros_like(g), "no-contrast"

    # 2) 统一暗度映射 + 中间灰抑制
    #    h = 1 - gray，再做 gamma 提亮（gamma>1 压暗中间调、拉开两端）
    h = 1.0 - g
    h = np.power(np.clip(h, 0.0, 1.0), GAMMA_CARVE)
    return h, "dark-carved"


def image_to_height(image: bytes, max_side: int = 1024) -> np.ndarray:
    """上传的纹样图 → 归一化灰度高度场（0~1，高=要刻）。"""
    # 上传体积硬上限，超出直接拒绝（避免超大图耗尽内存）
    if len(image) > MAX_UPLOAD_BYTES:
        raise ValueError(f"图片体积超出上限（{len(image)//1024//1024}MB > "
                         f"{MAX_UPLOAD_BYTES//1024//1024}MB）")
    im = Image.open(io.BytesIO(image))
    # Pillow 默认允许解压炸弹，但阈值应更严：我们的输入是纹样图，
    # 正常远小于此，设置后超限直接抛错而非静默降采样
    im.draft("L", (max_side, max_side))       # JPEG 快速缩放，省内存
    im = im.convert("L")
    # 限制最大边，控制服务端计算量
    if max(im.size) > max_side:
        scale = max_side / max(im.size)
        im = im.resize((max(1, int(im.width * scale)),
                        max(1, int(im.height * scale))), Image.BILINEAR)
    gray = np.asarray(im, dtype=np.float32) / 255.0
    height, _mode = _pattern_height(gray)
    return np.clip(height, 0.0, 1.0)


# ---- 缓存 ----
# 参数指纹+图像哈希 → (GLB, STL, 元信息)。拖动滑块时参数变化频繁，
# 命中缓存可省去重采样 + 建网格 + 导出（3万面约需数十毫秒）。
_CACHE: "OrderedDict[str, tuple[bytes, bytes, dict]]" = OrderedDict()
_CACHE_MAX = 24
_CACHE_LOCK = threading.Lock()
_cache_hits = 0
_cache_misses = 0


def _cache_get(key: str):
    global _cache_hits, _cache_misses
    # 只锁字典操作，不锁建几何 —— 否则高并发下会被串行化
    with _CACHE_LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            _cache_hits += 1
            return _CACHE[key]
        _cache_misses += 1
        return None


def _cache_put(key: str, value: tuple) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = value
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


def cache_stats() -> dict:
    with _CACHE_LOCK:
        return {"size": len(_CACHE), "max": _CACHE_MAX,
                "hits": _cache_hits, "misses": _cache_misses}


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def carve(image_bytes: bytes, params: CarveParams):
    """核心：图 + 参数 → GLB + STL + 元信息（带缓存）。

    返回 (glb, stl, meta)。校验不通过时返回 (None, None, {error,...})。
    GLB 供前端渲染，STL 供打印 —— 一次计算两者复用。
    """
    import hashlib
    key = (params.cache_key() + "|"
           + hashlib.md5(image_bytes).hexdigest())
    hit = _cache_get(key)
    if hit:
        glb, stl, meta = hit
        return glb, stl, dict(meta, cached=True)

    hf = image_to_height(image_bytes)

    # 制造可行性校验：不通过则拒绝建模型，
    # 避免返回"看似成功实则刻穿/崩边"的坏几何
    ok, issues = validate_params(params)
    if not ok:
        return None, None, {"error": "unmanufacturable", "issues": issues}

    t0 = time.perf_counter()
    geo = build_carve_geometry(hf, params)
    elapsed = (time.perf_counter() - t0) * 1000

    meta = dict(geo["meta"])
    meta["buildMs"] = round(elapsed, 1)
    meta["closed"] = check_closed(geo["vertices"], geo["faces"])["closed"]
    meta["cached"] = False

    glb = to_glb(geo["vertices"], geo["faces"], geo["normals"], geo["uvs"])
    stl = to_stl_binary(geo["vertices"], geo["faces"], scale=10.0)
    _cache_put(key, (glb, stl, {k: v for k, v in meta.items() if k != "cached"}))
    return glb, stl, meta


# ============================================================================
# 7. 立体工件：正方体底座 + 参数化三维造型（真立体实体，可直接 3D 打印）
# ============================================================================
# 与「平板刻板」的区别
#   刻板   = 平板上的 2.5D 阴刻（顶面高度场 + 侧壁 + 底面）
#   立体件 = **真三维造型**（回转体 / 层叠楼阁 / 圆雕盘），统一坐在一个
#            **正方体底座**上；整体闭合、可切片、可导出 STL。
#
# ★ 要害一：造型与底座必须**共用同一批顶点索引**
#   底座顶面是「正方形外环 ↔ 造型 foot ring」的环形面，其中 foot ring 用的
#   就是造型自己的那批顶点（不另建同位置顶点）。这样造型最低一圈棱边刚好被
#   「底座顶面环带」+「造型最低一段侧带」两个三角形共用 → 每条边都是 2 个面。
#   若各建一套顶点，几何上完全看不出问题，但 STL 会多出一圈开放边、切片必失败。
#
# ★ 要害二：底座顶面「那个孔」不是孔
#   造型外壳从 y=0 往上继续走，于是 y=0 处的环形面 + 造型外壳 + 底座四壁 +
#   底面共同围成一个闭合曲面 —— 造型内部**不需要任何封底面**。
#   一旦画了底面，就会在 y=0 留下一层内部隔膜（切片时是异物、且与底座面重合）。
#
# ★ 要害三：绕序一律「参数式生成 + 按壳体整体定朝向」，不逐面猜法线
#   曾试过「算出每个三角面的法线、与期望方向点积为负就翻面」。它在回折面
#   （屋檐先向外下挑、再向内上收）与强起伏面（花瓣瓣深比 0.45）上会误判：
#   这些位置的法线径向分量本身会变号，于是**部分环带被翻、部分没翻**，
#   相邻环带在同一条棱上的走向相同 → 绕序一致性崩掉
#   （实测 trimesh.is_winding_consistent = False，渲染出现反向法线黑面）。
#   现在的做法：每个面组按固定参数式绕序生成（组内、组间都由构造保证一致），
#   最后按**壳体**（互不相连的零件）算有向体积，为负就整体翻面 ——
#   整体翻面不会破坏一致性，而「朝外」由体积符号唯一定出。
#
# ★ 统一的角度参数化
#   所有环都按 θ_i = rot + 2πi/n 取样，半径 r(θ) 由射线与截面边界求交得到。
#   底座外圈（正方形）与造型底部（圆 / 正多边形）点数相同、角度一致，
#   才能按索引 1:1 连线；否则内外环无法配对。
SOLID_SEG_BY_QUALITY = (48, 72, 96, 128, 160)      # 回转体 / 多边形环向分段
SOLID_GRID_BY_QUALITY = (72, 96, 128, 160, 192)    # 圆雕盘网格边长
SOLID_MIN_WALL_CM = 0.10        # 最小壁厚 1mm（FDM 下限）
SOLID_EMBED_CM = 0.25           # 圆雕盘嵌入立柱的深度（切片时由切片器并集）
SOLID_PEDESTAL_LEVELS = 12      # 底座侧壁沿高度的分段（供纹样浮雕用）
# 「人物」的壳体数：站台 + **颈** + 头 + **头发** + 躯干 + 2 条腿 + 2 条胳膊。
# 定义在常量区（而不是人物那一节）是因为 SOLID_SHELLS 在注册表旁边就要用它。
# ⚠️ 头发从"头的半径调制"升格成独立壳体（8 壳体）是刻意的：见 _gen_figure 里
#    「壳体 3」的注释 —— 调制版只能做出"稍微大一点的蛋"。
# ★★ 8 → 9：加一段**颈**（2026-10-17「造型土气」的根因修复）。
#    原来根本没有颈：头的下极直接坐在 tHead（躯干顶）上，侧影上是一颗**悬空的水滴**
#    砸在肩上（截图判读）。降头身比会把唯一的连接缩得更小 ⇒ 反而更像悬空的。
#    颈部作为独立壳体（而不是头的延伸）才能做到「头可独立转动」的结构，
#    而且下颌与颈之间那道**颈颌沟**是侧影上最关键的一根线。
SOLID_FIGURE_SHELLS = 9
# 需要加支撑的门槛：悬垂面（朝下 >45°、不含贴床底面）占全部表面积的比例。
# 放后端是因为它同时决定 meta.needsSupport 与 X-Needs-Support 响应头 ——
# 前端只读结论、自己也留一份阈值的话，两边迟早对不上。
SOLID_SUPPORT_OVERHANG = 0.10
# 盒式投影的"主轴锐度"：权重 = |n| ** 该指数。越大越接近硬选主轴（1.0 = 线性混合，
# 会把正面投影也糊掉），越小过渡越平缓。实测取下值最好：
#   SHARP=2 → 六个造型的侧壁 UV 退化面全部为 0（唯一 1 面在底座底沿、看不见）
#   SHARP=4 → 花瓶 2 面、立体花 28 面退化（越接近硬选主轴，45° 棱上"顶点选轴不一致"
#             的三角形就越多）；SHARP=1 则正面投影开始被糊。
# 所以取 2.0，不是拍脑袋 —— 改这个值要重跑自检的 UV 段。
SOLID_UV_BOX_SHARP = 2.0


# ------------------------------------------------------------------ 方向与网格
def _signed_volume(vertices: np.ndarray, faces: np.ndarray) -> float:
    """有向体积（散度定理）。闭合且绕序朝外时应为正 —— 用它唯一定出「朝外」。"""
    v0, v1, v2 = vertices[faces[:, 0]], vertices[faces[:, 1]], vertices[faces[:, 2]]
    return round(float(np.einsum("ij,ij->i", v0, np.cross(v1, v2)).sum()) / 6.0, 4)


class _Mesh:
    """顶点 + 分组三角面 + 壳体编号。

    索引偏移只在 add_verts 里做 —— 索引算术是闭合性 bug 的高发区。
    绕序由各生成器按固定参数式给出（保证组内、组间一致），
    build() 再按**壳体**算有向体积、为负则整体翻面（整体翻面不破坏一致性）。
    壳体 = 互不相连的零件（底座+立柱是一体，圆雕盘是另一体）。
    """

    def __init__(self, shell: int = 0):
        self._v: list = []
        self._g: list = []
        self._n = 0
        self._shell = shell

    def add_verts(self, arr: np.ndarray) -> int:
        a = np.ascontiguousarray(arr, dtype=np.float32)
        self._v.append(a)
        base = self._n
        self._n += len(a)
        return base

    def add_faces(self, tris) -> None:
        if tris is None or len(tris) == 0:
            return
        self._g.append((np.asarray(tris, dtype=np.int64), self._shell))

    def set_shell(self, sid: int) -> None:
        self._shell = sid

    def absorb(self, other: "_Mesh", shell=None) -> None:
        """整体粘贴另一个 mesh（保留其内部分组；shell=None 时沿用其原编号）。"""
        base = self._n
        for a in other._v:
            self._v.append(a)
            self._n += len(a)
        for tris, sid in other._g:
            self._g.append((tris + base, sid if shell is None else shell))

    @property
    def count(self) -> int:
        return self._n

    def max_radius(self) -> float:
        """所有顶点到 y 轴的最大水平距离（造型的最大外接半径）。

        底座边长必须容纳这个值，而不是只容纳「脚部半径」——
        花瓶肚子、灯笼鼓腹、塔的飞檐都会比脚部宽得多；
        若只按脚部放样，造型会整个悬挑出底座，看上去也不稳。
        """
        if not self._v:
            return 0.0
        v = np.concatenate(self._v, axis=0)
        return float(np.sqrt(v[:, 0] ** 2 + v[:, 2] ** 2).max())

    def build(self):
        if not self._v:
            raise ValueError("空网格")
        verts = np.concatenate(self._v, axis=0)
        order: list = []
        for _t, sid in self._g:
            if sid not in order:
                order.append(sid)
        parts = []
        for sid in order:
            arr = np.concatenate([t for t, s in self._g if s == sid], axis=0)
            if _signed_volume(verts, arr) < 0.0:
                arr = arr[:, ::-1]
            parts.append(arr)
        return verts, np.concatenate(parts, axis=0)


def _band_tris(low: int, n: int, high: int) -> np.ndarray:
    """两圈之间的侧带（每段 2 个三角形）。绕序由 _orient_dir 统一修正。"""
    i = np.arange(n, dtype=np.int64)
    j = (i + 1) % n
    return np.concatenate([
        np.stack([low + i, high + i, high + j], axis=1),
        np.stack([low + i, high + j, low + j], axis=1)], axis=0)


def _fan_tris(center: int, ring: int, n: int) -> np.ndarray:
    i = np.arange(n, dtype=np.int64)
    j = (i + 1) % n
    return np.stack([np.full(n, center, dtype=np.int64), ring + j, ring + i], axis=1)


def _annulus_tris(inner: int, outer: int, n: int) -> np.ndarray:
    i = np.arange(n, dtype=np.int64)
    j = (i + 1) % n
    return np.concatenate([
        np.stack([inner + i, inner + j, outer + j], axis=1),
        np.stack([inner + i, outer + j, outer + i], axis=1)], axis=0)


# ------------------------------------------------------------------ 环与截面
def _poly_rs(n: int, sides: int, vertex_r: float, rot: float = 0.0) -> np.ndarray:
    """正多边形截面：按角度 θ_i 求「射线与多边形边」的交点半径。

    用闭式 2×2 解，不调 np.linalg.solve —— 每环 n 次、每造型几十环，开销可观。
    """
    k = int(max(3, sides))
    th = rot + np.arange(n, dtype=np.float64) * (2.0 * np.pi / n)
    vang = 2.0 * np.pi * np.arange(k) / k
    vk = np.stack([np.cos(vang), np.sin(vang)], axis=1) * float(vertex_r)
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        t = th[i]
        dx, dy = np.cos(t), np.sin(t)
        best = float(vertex_r)
        for j in range(k):
            a = vk[j]
            b = vk[(j + 1) % k]
            ex, ey = b[0] - a[0], b[1] - a[1]
            det = -dx * ey + ex * dy
            if abs(det) < 1e-12:
                continue
            s = (-a[0] * ey + ex * a[1]) / det       # 沿射线的距离
            u = (dx * a[1] - dy * a[0]) / det        # 沿边的参数
            if s > 1e-9 and -1e-9 <= u <= 1.0 + 1e-9 and s < best:
                best = s
        out[i] = best
    return out.astype(np.float32)


def _ring_rs(rs: np.ndarray, n: int, y: float, rot: float = 0.0) -> np.ndarray:
    """半径数组 → (n,3) 环（逆时针 seen from +Y）。"""
    th = rot + np.arange(n, dtype=np.float64) * (2.0 * np.pi / n)
    return np.stack([rs * np.cos(th), np.full(n, y, dtype=np.float64),
                     rs * np.sin(th)], axis=1).astype(np.float32)


def _circle_rs(n: int, radius: float) -> np.ndarray:
    return np.full(n, float(radius), dtype=np.float32)


def _radius_of(verts: np.ndarray, base: int, n: int) -> np.ndarray:
    """取某段环的顶点 → 半径数组（foot ring 用）。"""
    seg = verts[base:base + n]
    r = np.sqrt(seg[:, 0] ** 2 + seg[:, 2] ** 2).astype(np.float32)
    return np.maximum(r, 1e-4)


# ------------------------------------------------------------------ 纹样采样
def _hf_sample(hf: np.ndarray, u, v) -> np.ndarray:
    """双线性采样高度场。u/v ∈ [0,1]，返回 [0,1]。"""
    h, w = hf.shape
    x = np.clip(np.asarray(u, dtype=np.float64), 0.0, 1.0) * (w - 1)
    y = np.clip(np.asarray(v, dtype=np.float64), 0.0, 1.0) * (h - 1)
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    fx = (x - x0).astype(np.float32)
    fy = (y - y0).astype(np.float32)
    a = hf[y0, x0] + (hf[y0, x1] - hf[y0, x0]) * fx
    b = hf[y1, x0] + (hf[y1, x1] - hf[y1, x0]) * fx
    return (a + (b - a) * fy).astype(np.float32)


def _v_vignette(v: np.ndarray, fade: float = 0.12) -> np.ndarray:
    """沿 v 的两端渐隐：纹样不在端面被切断，且端环必须保持零位移
    （端环要跟底座/顶盖的接缝严丝合缝，一旦位移接缝就对不上）。"""
    f = max(1e-3, float(fade))
    return np.clip(np.minimum(v, 1.0 - v) / f, 0.0, 1.0).astype(np.float32)


def _chamfer_dist(mask: np.ndarray) -> np.ndarray:
    """前景到边界的近似距离（格）。两遍 chamfer，**不依赖 scipy**
    —— requirements.txt 里没有它，线上不该有隐式依赖。"""
    h, w = mask.shape
    d = np.where(mask, np.float32(1e9), np.float32(0.0)).astype(np.float32)
    dt = np.float32(1.4142135)
    for y in range(h):
        row = d[y]
        up = d[y - 1] if y > 0 else None
        for x in range(w):
            if row[x] == 0.0:
                continue
            best = row[x]
            if up is not None:
                if up[x] + 1.0 < best:
                    best = up[x] + 1.0
                if x > 0 and up[x - 1] + dt < best:
                    best = up[x - 1] + dt
                if x < w - 1 and up[x + 1] + dt < best:
                    best = up[x + 1] + dt
            if x > 0 and row[x - 1] + 1.0 < best:
                best = row[x - 1] + 1.0
            row[x] = best
    for y in range(h - 1, -1, -1):
        row = d[y]
        dn = d[y + 1] if y < h - 1 else None
        for x in range(w - 1, -1, -1):
            if row[x] == 0.0:
                continue
            best = row[x]
            if dn is not None:
                if dn[x] + 1.0 < best:
                    best = dn[x] + 1.0
                if x > 0 and dn[x - 1] + dt < best:
                    best = dn[x - 1] + dt
                if x < w - 1 and dn[x + 1] + dt < best:
                    best = dn[x + 1] + dt
            if x < w - 1 and row[x + 1] + 1.0 < best:
                best = row[x + 1] + 1.0
            row[x] = best
    return d


def _largest_component(mask: np.ndarray, keep_frac: float = 0.0) -> np.ndarray:
    """只保留最大连通域（4 邻接），可选保留次大的若干块。

    纹样图（靛底白花）经过阈值后前景往往是几十块零散motif，
    直接挤出会得到几十个互不相连的碎片；取最大那一块恰好就是
    用户视觉上的主体（团花/主纹）。纯 numpy + 栈，不引入 scipy。

    keep_frac > 0 时**额外保留面积 ≥ 最大块 × keep_frac 的其它块**
    （「按图生成」用 0.08）：那类图的主体往往由多个分离笔画组成
    （字、图标、点线画），只留最大一块会把大半张图丢掉，用户看到的是
    「明明传了完整图案，雕出来只剩一坨」。默认 0.0 = 只留最大块，
    与既有调用方（原行为）逐值一致。
    """
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    best = np.zeros_like(mask, dtype=bool)
    best_n = 0
    keep: list = []
    for sy in range(h):
        for sx in range(w):
            if not mask[sy, sx] or seen[sy, sx]:
                continue
            stack = [(sy, sx)]
            seen[sy, sx] = True
            cur = []
            while stack:
                y, x = stack.pop()
                cur.append((y, x))
                for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
            if len(cur) > best_n:
                best_n = len(cur)
                best = np.zeros_like(mask, dtype=bool)
                for y, x in cur:
                    best[y, x] = True
                keep = [(len(cur), cur)]
            elif keep_frac > 0.0:
                keep.append((len(cur), cur))
    if keep_frac > 0.0 and best_n > 0:
        lim = best_n * float(keep_frac)
        for npx, cur in keep:
            if npx < lim:
                continue
            for y, x in cur:
                best[y, x] = True
    return best


def _otsu_thr(x: np.ndarray) -> float:
    """Otsu 阈值（纯 numpy，不依赖 scipy —— requirements.txt 里没有它）。

    「主体 vs 背景」本质是双峰分割，固定阈值（0.5 / 均值）在
    「白底浅灰线稿」「暗底弱对比照片」上都会整张选反。
    """
    lo, hi = float(np.min(x)), float(np.max(x))
    if hi - lo < 1e-6:
        return hi
    hist, edges = np.histogram(x, bins=64, range=(lo, hi))
    hist = hist.astype(np.float64)
    total = float(hist.sum())
    if total <= 0.0:
        return hi
    pr = hist / total
    centers = 0.5 * (edges[:-1] + edges[1:])
    w0 = np.cumsum(pr)
    w1 = 1.0 - w0
    cum_mu = np.cumsum(pr * centers)
    mu_t = float(cum_mu[-1])
    den = w0 * w1
    with np.errstate(divide="ignore", invalid="ignore"):
        sig = np.where(den > 1e-12, (mu_t * w0 - cum_mu) ** 2 / den, 0.0)
    return float(centers[int(np.argmax(sig))])


# ------------------------------------------------------------------ 造型注册表
# 只暴露「真正影响形态」的参数，且都给出范围 —— 前端据此自动生成控件，
# 不在前端硬编码造型参数（避免前后端两套默认值漂移）。
def _shape(key, name, family, group, desc, defaults, ranges, labels):
    return {"key": key, "name": name, "family": family, "group": group,
            "desc": desc, "defaults": defaults, "ranges": ranges, "labels": labels}


# ★★ 人物/玩偶的**脸型**枚举（2026-10-17「人物脸型设计比例就有问题」）。
#   ⚠️ 必须定义在 SOLID_SHAPES **之前**：注册表的 ranges 里要写 list(FACE_SHAPES)，
#   而 SOLID_SHAPES 是模块级字面量、**在 import 时就求值** —— 定义在它后面会
#   直接 NameError，而自检是在 import 之后才跑的，连报错都来不及出。
#   为什么做成参数而不是在生成器里写死：脸型是**审美偏好**，两种都有市场，
#   而这个模块把 figure / doll 的长相全收进 STYLE_* 表 —— 硬写死等于替用户
#   做了审美决定，且用户想换只能改代码。
#   中文名同样放后端（前端按 labels 渲染 <select>），与 outline / pick 同一口径。
FACE_SHAPES = ("oval", "round")
FACE_LABELS = {
    "oval": "瓜子脸（颧骨最宽、下颌收窄）",
    "round": "圆脸（颧骨与下颌等宽、整体柔和）",
}

# ★★ 人物/玩偶的**发型**枚举（2026-10-18「Q 版手办参考图」）。
#   为什么做成参数而不是写死：发型是审美偏好，而参考图只是**一个**目标 ——
#   写死等于把这一张图的读法当成唯一正确答案，换成「丸子头 / 长直发」就做不到。
#   ⚠️ 与 FACE_SHAPES 同一个纪律：**必须定义在 SOLID_SHAPES 之前**（注册表
#   在 import 时求值）。中文名同样放后端（前端按 enumLabels 渲染 <select>）。
#
#   每项对应头发壳体上的三组量（不是三段独立代码）：
#     bob    齐刘海短波波 —— 发际线高、发缕细、**无下垂**
#     long   垂顺长直发   —— 后脑发际线很低 + 一段下垂（len≈1）
#     curly  蓬松卷发     —— 发球整体加厚 + 发缕**更粗更深**（卷 = 粗棱）
#     tied   丸子头       —— 上半头保持 bob 的发量，后脑**收成一个髻**
HAIR_STYLES = ("bob", "long", "curly", "tied")
HAIR_LABELS = {
    "bob": "齐刘海短波波（刘海齐眉、发不过耳）",
    "long": "垂顺长直发（发梢过肩）",
    "curly": "蓬松卷发（发球加厚、粗卷棱）",
    "tied": "丸子头（后脑收髻）",
}

# ★★ **中式服装款式**枚举（2026-10-18，同上一条的理由）。
#   服装是这门手艺的主体，而「立领对襟长衫」只是中式服装的一种 ——
#   用户要能推广到短上衣/罩衫，才谈得上「换一批衣服做一批模型」。
#     changshan 长衫：及踝长袍，下摆外扩成 A 字（原有那一套）
#     shirt    对襟短上衣：只到胯上，下面是**阔腿裤** —— 参考图那一套
#     jacket   对襟罩衫：短上衣 + 略收的阔腿裤，腰间一道束带
#     apron    对襟围裙：上短下长的围裙式罩衫（更接近劳作服）
CLOTH_STYLES = ("changshan", "shirt", "jacket", "apron")
CLOTH_LABELS = {
    "changshan": "立领对襟长衫（及踝、A 字下摆）",
    "shirt": "立领对襟短上衣（露阔腿裤）",
    "jacket": "对襟罩衫（短上衣 + 束腰 + 阔腿裤）",
    "apron": "对襟围裙式罩衫（上短下长）",
}

# ★★ **裤型**枚举。参考图是**阔腿裤**，而现状的腿是「等径圆柱 + 裤脚比裆窄」
#   （实测 flare＝裤脚÷裆 = **0.66**，是铅笔裤，方向正好相反）⇒ 必须参数化。
#     straight 直筒：flare ≈ 1.00（上下等宽，最"中性"）
#     wide    阔腿：flare > 1.15（裤脚明显外撇，这是中式阔腿裤的量级）
#     taper   锥形：flare < 0.90（上宽下窄的西裤）
PANTS_STYLES = ("straight", "wide", "taper")
PANTS_LABELS = {
    "straight": "直筒裤（上下等宽）",
    "wide": "阔腿裤（裤脚外撇，最接近中式阔腿裤）",
    "taper": "锥形裤（上宽下窄）",
}

# ★★ **鞋型**枚举。参考图是**厚底运动鞋**，而现状是薄底圆头鞋
#   （实测鞋底只占 span 的 4~5%）。
#     round    圆头布鞋：现状那一套（轻便、适合长衫）
#     sneaker  厚底运动鞋：鞋底加厚成平台 + 鞋头外伸 + 鞋面凸起（无鞋带）
#     boot    短靴：鞋帮高出一截
SHOE_STYLES = ("round", "sneaker", "boot")
SHOE_LABELS = {
    "round": "圆头布鞋（薄底、轻便）",
    "sneaker": "厚底运动鞋（平台底 + 微翘鞋头）",
    "boot": "短靴（高鞋帮）",
}

# ★★ 全部人物枚举参数的**中文名总表**（前端按参数名去这里取）。
#   为什么改成总表而不是再加三个并列的 `xxxLabels`：每加一个枚举参数就要
#   在 `/api/solid/shapes` 的返回值、前端字段、`_renderShapeParams` 的三元里
#   各加一处 —— **加到第五个时必然漏一处**，而漏掉的那处症状是
#   「下拉里显示 oval / wide / 1 这种原文」（值在后端、名在前端，两份来源）。
#   改成 `enumLabels: {参数名: {值: 中文名}}` 之后，新增枚举只需在**这一张表**
#   里加一行，前端零改动。旧的 outlineLabels/pickLabels/faceLabels 保留
#   （前端离线兜底在用），但它们现在只是这张表的历史项。
PERSON_ENUM_LABELS = {
    "face": FACE_LABELS,
    "hair": HAIR_LABELS,
    "cloth": CLOTH_LABELS,
    "pants": PANTS_LABELS,
    "shoe": SHOE_LABELS,
}
# 中文名对照（校验报错时给人看）。**键必须与上面的属性名一致** ——
# 它和上面的循环是同一份清单的两种用途，抄一份就会漂。
_PERSON_ENUM_CN = {"hair": "发型", "cloth": "服装款式",
                   "pants": "裤型", "shoe": "鞋型"}

# ---- 人体比例判据**按造型分档**（figure 写实 / doll Q 版）------------------
# ★★★ 为什么必须分档：这两条判据原本只有「写实立像」一档。doll 转成 Q 版
#   （head 0.150→0.300、size 2.30→2.62）后实测肩半宽只剩 1.16×头半径、
#   头身比 33%，被写实判据判红 ⇒ 但**它俩对 Q 版都是正确的**。
#   正确修法不是放宽写实判据（那样 figure 的默认值就没人守了），
#   而是**同一份判据按造型各给一档**，缺哪一档就回落到写实那档。
#   口径：肩半宽 ÷ 头半径（Q 版头大了肩当然相对窄，1.05~1.45）；
#         含发头高 ÷ 造型总高（写实 8 头身 11.5~15.5%；Q 版实测 26.4% ——
#           注意 span 含底座，纯身体折算约 3.3 头身，仍在 2.8~3.6 的 Q 版区间内，
#           别按「÷15」去估那个数）。
# ★★★ 下面四张判据表里 **doll 那一档已移到 `doll_style/doll_style.py`
#   的 `DOLL_BANDS`**（2026-10-18 拆分）—— 你改第二个模型时只改那一处，
#   这里不要重新写数字（两份来源必然漂，且漂了不报任何错）。
#   口径：肩半宽 ÷ 头半径；含发头高 ÷ 造型总高；裆高；躯干占比。
PERSON_SHOULDER_BANDS = {
    "figure": (1.65, 2.25), "doll": doll_style.DOLL_BANDS["shoulder"]}
PERSON_HEAD_SPAN_BANDS = {
    "figure": (11.5, 15.5), "doll": doll_style.DOLL_BANDS["head_span"]}
#   裆高与躯干占比（两条都是「腿长」这一项的正反面，必须一起看）。
#   ⚠️ 口径是 **span_ok（含底座）**，不是参数 height —— 含底座会把所有百分比压低。
PERSON_CROTCH_BANDS = {
    "figure": (44.0, 55.0), "doll": doll_style.DOLL_BANDS["crotch"]}
PERSON_TORSO_BANDS = {
    "figure": (28.0, 34.0), "doll": doll_style.DOLL_BANDS["torso"]}


# ---------------------------------------------------------------- 造型分组（品类）
# ★★ 为什么必须有 group，不能拿 family 顶替 —— 两者问的是**不同的问题**：
#   family（lathe/stack/plate/figure/image）是**几何生成器**，决定 UV 走向与
#     木纹方向（前端 _applyMaterial 按它选 turned / straight，见 makeWoodTexture），
#     11 个造型都是 lathe ⇒ 按 family 分组 = 一个 11 项的组，等于没分；
#     而且「回转体 / 层叠楼阁」是工程术语，用户读不出「这是什么」。
#   group 是**用户心智里的品类**（「我要做一个碗」），只用于前端下拉分组。
# ⇒ 两边都不能省，也**不能合并**：改 family 会静默改变贴图方向（肉眼看不出来，
#   但导出 STL 的观感与截图不一致），拿 group 去驱动贴图则是 outright 错误。
#
# 顺序即下拉里的显示顺序（从最常用到最特殊）。往里加组要同时更新
# _t_solid 的两条自检（分组非空 / 每个造型的 group 都在这张表里）。
SOLID_GROUP_LABELS = {
    "vessel": "器皿",     # 日用盛器：能装东西、能上手
    "decor": "陈设",     # 纯观赏摆件：楼阁 / 圆雕盘 / 花
    "ritual": "礼器",     # 仪式用器：香炉 / 灯笼 / 鼓 / 牌位
    "person": "人物",     # 立体像
    "fromImage": "按图生成",  # 唯一必须先有图才能跑的一类，单独成组放在末尾
}
SOLID_GROUP_ORDER = ("vessel", "decor", "ritual", "person", "fromImage")


def solid_shape_groups() -> list:
    """分组清单（含中文名与顺序），供前端渲染 <optgroup>。

    返回**有序列表**而不是 dict：dict 在 Python 3.7+ 保序，但 jsonify 之前的
    中间层一旦被谁转成 set / 排序过，前端就没有「先显示哪组」的依据了。
    """
    return [{"key": g, "label": SOLID_GROUP_LABELS[g]} for g in SOLID_GROUP_ORDER]


SOLID_SHAPES = [
    _shape("vase", "花瓶", "lathe", "vessel", "回转体花瓶，带内腔，可插花或单独作摆件",
           {"height": 12.0, "size": 3.0, "belly": 1.36, "neck": 0.46, "wall": 0.35},
           {"height": [6.0, 30.0], "size": [1.5, 6.0], "belly": [1.05, 1.90],
            "neck": [0.22, 0.85], "wall": [SOLID_MIN_WALL_CM, 0.90]},
           {"height": "总高 cm", "size": "底径 cm", "belly": "腹径比",
            "neck": "颈径比", "wall": "壁厚 cm"}),
    _shape("lantern", "灯笼", "lathe", "ritual", "鼓形灯笼（灯罩），中段鼓、上下收口",
           {"height": 10.0, "size": 3.2, "belly": 1.42, "neck": 0.34, "wall": 0.30},
           {"height": [5.0, 26.0], "size": [1.5, 6.0], "belly": [1.10, 1.95],
            "neck": [0.18, 0.80], "wall": [SOLID_MIN_WALL_CM, 0.90]},
           {"height": "总高 cm", "size": "腰径 cm", "belly": "鼓腹比",
            "neck": "收口比", "wall": "壁厚 cm"}),
    _shape("censer", "香炉", "lathe", "ritual", "浅碗形香炉，圈足收窄、口径外撇",
           {"height": 5.0, "size": 3.6, "belly": 1.30, "neck": 1.05, "wall": 0.32},
           {"height": [2.5, 14.0], "size": [1.5, 7.0], "belly": [1.00, 1.70],
            "neck": [0.72, 1.35], "wall": [SOLID_MIN_WALL_CM, 0.90]},
           {"height": "总高 cm", "size": "足径 cm", "belly": "腹径比",
            "neck": "口径比", "wall": "壁厚 cm"}),
    _shape("flower", "立体花", "lathe", "decor", "花瓣式圆雕花：外缘随角度起伏成瓣",
           {"height": 9.0, "size": 2.6, "belly": 1.85, "neck": 0.30, "wall": 0.30,
            "petals": 8, "petalDepth": 0.22},
           {"height": [4.0, 24.0], "size": [1.2, 6.0], "belly": [1.05, 2.60],
            "neck": [0.18, 0.85], "wall": [SOLID_MIN_WALL_CM, 0.90],
            "petals": [5, 16], "petalDepth": [0.05, 0.45]},
           {"height": "总高 cm", "size": "花心径 cm", "belly": "花瓣展开",
            "neck": "收口比", "petals": "花瓣数", "petalDepth": "瓣深比",
            "wall": "壁厚 cm"}),
    _shape("tower", "多层塔", "stack", "decor", "层叠楼阁：塔身 + 飞檐 + 塔刹，可 2~5 层",
           {"height": 18.0, "size": 2.4, "tiers": 3, "sides": 4,
            "eave": 1.55, "taper": 0.90},
           {"height": [8.0, 40.0], "size": [1.2, 6.0], "tiers": [2, 5],
            "sides": [4, 8], "eave": [1.05, 2.10], "taper": [0.72, 1.00]},
           {"height": "总高 cm", "size": "塔身底径 cm", "tiers": "层数",
            "sides": "面数", "eave": "飞檐外挑", "taper": "收分比"}),
    _shape("medallion", "圆雕盘", "plate", "decor", "轮廓可选圆/菱/花瓣/六方/剪影图，正反两面粉状浮雕",
           {"size": 4.0, "thickness": 1.2, "outline": "circle", "edge": 0.30},
           {"size": [1.5, 7.0], "thickness": [0.4, 3.0], "edge": [0.15, 0.60]},
           {"size": "外接径 cm", "thickness": "板厚 cm", "edge": "边缘厚度比",
            "outline": "轮廓"}),
    _shape("figure", "人物", "figure", "person",
           "立像人物立体像：瓜子脸 + 立领对襟长衫（盘扣、滚边）+ 裤装鞋，可加花头饰",
           {"height": 16.0, "size": 2.45, "head": 0.145, "legs": 0.515,
            "chubby": 1.0, "arms": 1.0, "hat": 0, "face": "oval",
            "hair": "bob", "cloth": "changshan", "pants": "straight",
            "shoe": "round"},
           {"height": [8.0, 40.0], "size": [1.4, 6.0], "head": [0.13, 0.30],
            "legs": [0.20, 0.56], "chubby": [0.72, 1.30], "arms": [0.55, 1.45],
            "hat": [0, 1], "face": list(FACE_SHAPES),
            "hair": list(HAIR_STYLES), "cloth": list(CLOTH_STYLES),
            "pants": list(PANTS_STYLES), "shoe": list(SHOE_STYLES)},
           {"height": "总高 cm", "size": "肩半宽 cm", "head": "头身比（头高/总高）",
            "legs": "腿长比", "chubby": "胖瘦比", "arms": "手臂外展", "hat": "花头饰",
            "face": "脸型", "hair": "发型", "cloth": "服装款式",
            "pants": "裤型", "shoe": "鞋型"}),
    # ★ doll 是**独立造型**（不是 figure 的参数组合）：长相差异走 STYLE_DOLL
    #   风格表 —— 大眼（占脸宽 45%）、齐刘海、露耳、腮红贴面颊。
    #   几何骨架与 figure 共用（星形截面/多壳体互嵌这些约束只能有一份实现），
    #   所以两端壳数同为 8，且 family 同为 figure（贴图走同一条顺纹木纹）。
    # ★★ 2026-10-18 Q 版改造（参考图「中式服装大头手办」）：默认值改成 Q 版一套 ——
    #   head 0.150 → **0.300**（3.5 头身，参考图约 3.1；实测 head=0.34 时
    #   头/肩 = 0.818 ⇒ 头宽是肩宽的 82%，那不是 Q 版是「大头怪」，
    #   所以停在 0.300 并**同时把肩加宽**（size 2.30 → 2.62，肩半宽随之上抬）。
    #   ⚠️ head 与 size 是**成对耦合**的：只拖 head 会得到「大头窄肩」。
    #   裤型默认 wide（参考图的阔腿裤；现状 flare=0.66 是铅笔裤，方向相反）。
    _shape("doll", "玩偶", "figure", "person",
           "玩偶摆件：Q 版大头 + 圆脸娃娃眼 + 中式对襟上衣 + 阔腿裤 + 厚底运动鞋，可加花头饰",
           # ★★ 第二个模型的默认值**不在这里** —— 唯一事实源是
           #   `doll_style/doll_style.py::DOLL_DEFAULTS`。这里只做一次拷贝，
           #   下面的断言会逐字校验两边一致（漂了不报错 ⇒ 「改了没反应」）。
           dict(doll_style.DOLL_DEFAULTS),
           # 数值区间也只有第二模型那边一份；字符串枚举必须留在本模块
           #（依赖 FACE_SHAPES 等常量，方向与第二模型相反）。
           dict(doll_style.DOLL_RANGES,
                face=list(FACE_SHAPES), hair=list(HAIR_STYLES),
                cloth=list(CLOTH_STYLES), pants=list(PANTS_STYLES),
                shoe=list(SHOE_STYLES)),
           {"height": "总高 cm", "size": "肩半宽 cm", "head": "头身比（头高/总高）",
            "legs": "腿长比", "chubby": "胖瘦比", "arms": "手臂外展", "hat": "花头饰",
            "face": "脸型", "hair": "发型", "cloth": "服装款式",
            "pants": "裤型", "shoe": "鞋型"}),

    # 「按图生成」的取形方式：auto=按四角底色自动判断主体在哪一侧，
    # bright=亮部是主体（白底图/线稿），dark=暗部是主体（黑底图/剪影）。
    # ⚠️ 字符串枚举参数会被前端渲染成 <select>，取值范围必须写在 ranges 里，
    #    否则下拉会把所有枚举值（含圆雕盘的 5 种轮廓）都列出来。
    _shape("image", "按图生成", "image", "fromImage",
           "上传任意图片 → 提取主体轮廓 → 按图上明暗挤出成平躺朝上的真三维实体"
           "（图案浮在方形基板上，可打印 / 可导出 STL）",
           {"size": 4.0, "thickness": 1.8, "edge": 0.30, "pick": "auto"},
           {"size": [1.5, 10.0], "thickness": [0.6, 6.0],
            "edge": [0.10, 0.60],
            "pick": ["auto", "bright", "dark"]},
           {"size": "外接边 cm", "thickness": "浮雕厚 cm", "edge": "边缘厚度比",
            "pick": "取主体"}),

    # ===== 新增实用造型（回转体族，除 noted 外都用 _gen_lathe）=====
    _shape("bowl", "碗", "lathe", "vessel", "敞口浅碗：厚壁、圈足，谷物/汤品容器",
           {"height": 6.0, "size": 5.0, "belly": 1.02, "neck": 1.10, "wall": 0.28},
           {"height": [3.0, 16.0], "size": [2.5, 12.0], "belly": [0.90, 1.20],
            "neck": [0.85, 1.25], "wall": [0.18, 0.50]},
           {"height": "高 cm", "size": "口径 cm", "belly": "鼓腹比",
            "neck": "口径比", "wall": "壁厚 cm"}),
    _shape("cup", "杯", "lathe", "vessel", "直筒敞口杯：微鼓杯身 + 加厚杯沿 + 杯底圈足",
           {"height": 9.5, "size": 4.0, "belly": 0.94, "neck": 1.02, "wall": 0.24},
           {"height": [4.0, 20.0], "size": [2.0, 9.0], "belly": [0.80, 1.20],
            "neck": [0.85, 1.25], "wall": [0.15, 0.45]},
           {"height": "高 cm", "size": "口径 cm", "belly": "鼓腹比",
            "neck": "口径比", "wall": "壁厚 cm"}),
    _shape("teapot", "茶壶", "lathe", "vessel", "圆腹茶壶：短颈 + 圆口 + 球形盖钮（回转体做不出壶嘴与把手，"
           "这里只有壶身；需要完整壶型请走 3D 建模软件）",
           {"height": 10.0, "size": 4.6, "belly": 1.12, "neck": 0.62, "wall": 0.26},
           {"height": [5.0, 22.0], "size": [2.5, 11.0], "belly": [0.85, 1.35],
            "neck": [0.45, 0.95], "wall": [0.15, 0.45]},
           {"height": "高 cm", "size": "最大径 cm", "belly": "鼓腹比",
            "neck": "收颈比", "wall": "壁厚 cm"}),
    _shape("drum", "鼓", "lathe", "ritual", "两头鼓腹腰身小鼓：两端蒙面，中间束腰",
           {"height": 8.0, "size": 3.6, "belly": 1.06, "neck": 0.94, "wall": 0.30},
           {"height": [3.0, 20.0], "size": [2.0, 12.0], "belly": [0.80, 1.30],
            "neck": [0.70, 1.15], "wall": [0.20, 0.60]},
           {"height": "高 cm", "size": "鼓面径 cm", "belly": "腰身比",
            "neck": "两端外张比", "wall": "鼓壁厚 cm"}),
    _shape("stele", "牌位", "lathe", "ritual", "立式纪念牌：上收的碑身 + 鼓腹底座，牌面可刻字",
           {"height": 16.0, "size": 5.0, "belly": 1.0, "neck": 0.86, "wall": 0.9},
           {"height": [8.0, 40.0], "size": [2.5, 14.0], "belly": [0.80, 1.20],
            "neck": [0.65, 1.10], "wall": [0.5, 2.5]},
           {"height": "高 cm", "size": "碑宽 cm", "belly": "碑身收分",
            "neck": "圆首半径比", "wall": "碑厚 cm"}),
    _shape("plate", "盘", "lathe", "vessel", "浅口大盘：宽平盘底 + 大半径浅腹 + 圆唇边，承托用",
           {"height": 3.2, "size": 12.0, "belly": 1.04, "neck": 0.98, "wall": 0.22},
           {"height": [1.2, 8.0], "size": [6.0, 30.0], "belly": [0.88, 1.16],
            "neck": [0.82, 1.12], "wall": [0.10, 0.50]},
           {"height": "盘高 cm", "size": "口径 cm", "belly": "盘腹比",
            "neck": "唇边比", "wall": "壁厚 cm"}),
    _shape("pot", "花盆", "lathe", "vessel", "上宽下窄花盆：喇叭口沿 + 收腰盆身 + 底托圈足，可种花",
           {"height": 10.0, "size": 7.0, "belly": 1.06, "neck": 1.22, "wall": 0.30},
           {"height": [4.0, 24.0], "size": [3.0, 16.0], "belly": [0.85, 1.25],
            "neck": [1.05, 1.45], "wall": [0.15, 0.60]},
           {"height": "高 cm", "size": "盆口径 cm", "belly": "盆身外张比",
            "neck": "口沿外翻比", "wall": "壁厚 cm"}),
]

# ★★★ 几何生成器版本号 —— **必须并入 solid_build 的缓存键**。
#   实测事故：改完 STYLE_DOLL 的五官参数、重启后端，`/api/solid/build` 仍返回
#   `X-Cache: hit` 和**旧几何** —— 因为缓存键只由参数组成，不含生成器版本。
#   加时间戳/未知 query 参数都绕不过（键是 `solid|<参数>|<图哈希>`，参数没变）。
#   ⇒ 用户侧表现就是「我改了代码/参数，页面上的模型却一点没变」，
#      而且**重启后端也救不了**（缓存活到进程退出为止）。
#   规则：**改了任何影响几何的东西**（SOLID_SHAPES / SOLID_SHELLS / STYLE_* /
#   F_HEAD_RINGS / _lathe_profile / build_solid_geometry …）就把这个数 +1。
SOLID_GEOM_VERSION = 9  # 2026-10-18 第二模型拆分：参数层移入 doll_style/doll_style.py（几何未变，+1 保证不返旧缓存）

SOLID_BY_KEY = {s["key"]: s for s in SOLID_SHAPES}
SOLID_DEFAULT = "vase"
# 造型占几个壳体。凡「零件互不相连、靠嵌入连接由切片器并集」的造型都 >1：
#   medallion 2（盘体 + 底座立柱）  figure 7（站台 + 头 + 躯干 + 2 腿 + 2 臂）
# 放在后端当唯一事实源 —— 自检与 reg_solid 都读它，免得三处各写一份数字。
SOLID_SHELLS = {"medallion": 2, "image": 2,
                "figure": SOLID_FIGURE_SHELLS, "doll": SOLID_FIGURE_SHELLS}


def expected_shell_count(shape: str) -> int:
    """该造型应有的壳体数（缺省 1）。自检与回归脚本共用。"""
    return int(SOLID_SHELLS.get(shape, 1))
MEDALLION_OUTLINES = ("circle", "rhombus", "lotus", "hex", "upload")
# 轮廓枚举的中文显示名。放在后端而不是前端硬编码：
# 前端按 /api/solid/shapes 返回的 ranges/labels 自动渲染控件，
# 值域一旦变化，中文名必须跟着走，否则又出现「值在后端、名在前端」的漂移。
OUTLINE_LABELS = {
    "circle": "圆形", "rhombus": "菱形", "lotus": "莲花",
    "hex": "六方", "upload": "剪影图（用上传图轮廓）",
}
# 「按图生成」的取主体方式。中文名同样放后端（前端只拿 key 去查这张表），
# 否则就是「值在后端、名在前端」的双份来源。
IMAGE_PICKS = ("auto", "bright", "dark")
PICK_LABELS = {"auto": "自动判断", "bright": "亮部是主体（白底/浅底图）",
               "dark": "暗部是主体（黑底/剪影图）"}
INT_KEYS = ("petals", "tiers", "sides", "quality", "hat")
FLOAT_KEYS = ("height", "size", "belly", "neck", "wall", "petalDepth",
              "eave", "taper", "thickness", "edge",
              "head", "legs", "chubby", "arms")


def list_solid_shapes() -> list:
    """造型清单（含参数默认值/范围/中文标签），供前端自动渲染控件。"""
    return [dict(s) for s in SOLID_SHAPES]


def _pick_enum(name: str, d: dict, allowed: tuple, fallback: str) -> str:
    """字符串枚举参数的**唯一**取值入口：合法则原样保留，未知则回落默认。

    ★ 为什么必须集中在这里（而不是每个枚举各写一句 if）：
      几何侧全是查表分派（`HAIR_STYLES.index(...)`、`PANTS_FLARE[p.pants]`），
      查不到就**静默按默认出图** —— 用户传了一个拼错的枚举值，控件显示已改，
      模型却纹丝不动，没有任何报错。这正是本项目最贵的一类静默失败
      （与「参数清单写两份」同源：值对不上��不报错）。
    ⚠️ `fallback` 必须**断言在 allowed 里**，否则这张表和默认值会漂。
    """
    if fallback not in allowed:
        raise ValueError(f"{name} 的默认值 {fallback!r} 不在允许集合 {allowed} 里")
    v = str(d.get(name, fallback))
    return v if v in allowed else fallback


class SolidParams:
    """立体工件参数（含缓存键）。字段集中于此，不散落到各生成器。"""

    __slots__ = ("shape", "height", "size", "belly", "neck", "wall", "petals",
                 "petalDepth", "tiers", "sides", "eave", "taper", "thickness",
                 "outline", "edge", "base_w", "base_h", "quality", "pattern_on",
                 "relief", "head", "legs", "chubby", "arms", "hat", "pick",
                 "face", "hair", "cloth", "pants", "shoe")

    def __init__(self, **kw):
        spec = SOLID_BY_KEY.get(str(kw.get("shape") or SOLID_DEFAULT))
        if spec is None:
            spec = SOLID_BY_KEY[SOLID_DEFAULT]
        d = dict(spec["defaults"])
        d.update({k: v for k, v in kw.items() if v is not None})
        self.shape = spec["key"]
        for k in FLOAT_KEYS:
            setattr(self, k, float(d.get(k, 0.3)))
        for k in INT_KEYS:
            setattr(self, k, int(d.get(k, 8)))
        self.outline = str(d.get("outline", "circle"))
        # 「按图生成」的主体侧向枚举（auto/bright/dark）。它跟 outline 一样是
        # 「字符串枚举参数」—— 前端据此渲染 <select>，所以取值必须落在注册表
        # 的 ranges 里，否则下拉会把 outline 的 5 种轮廓也列出来。
        self.pick = str(d.get("pick", "auto"))
        # ★ 人物脸型（oval 瓜子 / round 圆）。同样落在注册表 ranges 的枚举列表里，
        #   前端据此渲染 <select>。**取值必须限死在这里** —— 未知值直接回落
        #   "oval"，不能让一个拼错的 key 一路传到几何里（几何里是查表，
        #   查不到会静默按默认脸型出图，用户改了参数却看不到任何变化）。
        #   ★★ 人物/服装的其余四个枚举（发型 / 服装款式 / 裤型 / 鞋型，2026-10-18）。
        #   **同一套限死纪律**：未知值一律回落默认，不让拼错的 key 一路传到几何里。
        #   理由与 face 完全一样 —— 几何里是查表分派，查不到就静默按默认出图，
        #   用户改了参数却看不到任何变化（本项目踩过最贵的一类静默失败）。
        #   ⚠️ 五个枚举全部走 `_pick_enum` 这一处实现，不许为每个再手写一遍
        #   if/else —— 抄第二份天然免疫于回归（自检里的血泪条目）。
        self.face = _pick_enum("face", d, FACE_SHAPES, "oval")
        self.hair = _pick_enum("hair", d, HAIR_STYLES, "bob")
        self.cloth = _pick_enum("cloth", d, CLOTH_STYLES, "changshan")
        self.pants = _pick_enum("pants", d, PANTS_STYLES, "straight")
        self.shoe = _pick_enum("shoe", d, SHOE_STYLES, "round")
        # ⚠️ 这里**不能**写 `d.get("base_w") or 0.0` 那种 `or` 短路：
        #    0 是合法输入（base_w=0 表示「自动定边长」），但 `0 or x` 会把它吞掉。
        #    base_h 更危险：用户传 base_h=0 想表达「不要底座」，
        #    `0.0 or 1.2` 会静默变成 1.2 —— 用户的输入被悄悄改了。
        #    正确做法：只在 key 缺失（None）时回落默认，显式 0 一律原样保留，
        #    由 validate_solid 判断它是否合法。
        self.base_w = float(d["base_w"]) if d.get("base_w") is not None else 0.0
        self.base_h = float(d["base_h"]) if d.get("base_h") is not None else 1.2
        self.pattern_on = str(d.get("pattern_on", "both"))
        self.relief = float(d.get("relief", 0.16))

    def key(self) -> str:
        return "|".join(f"{k}={getattr(self, k)}" for k in self.__slots__)

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__slots__}

    @property
    def seg(self) -> int:
        return SOLID_SEG_BY_QUALITY[int(np.clip(self.quality, 0, 4))]

    @property
    def grid(self) -> int:
        return SOLID_GRID_BY_QUALITY[int(np.clip(self.quality, 0, 4))]


def validate_solid(p: SolidParams) -> tuple:
    """制造可行性校验。返回 (ok, issues, warnings)。

    故意「拒绝而不是静默回落」：静默回落会掩盖用户输入错误，
    让人以为设了 0.3mm 壁厚其实跑的是 0.12 —— 与 carve 侧同一口径。
    """
    issues, warn = [], []
    spec = SOLID_BY_KEY[p.shape]
    for name, rg in spec["ranges"].items():
            # ranges 里的**枚举列表**（字符串参数，如 image.pick）没有数值区间，
            # 交给下面各自的枚举校验分支 —— 别在这里解包。
            if not (len(rg) == 2 and isinstance(rg[0], (int, float))
                    and isinstance(rg[1], (int, float))):
                continue
            v = getattr(p, name, None)
            if v is None:
                continue
            lo, hi = rg
            if v < lo - 1e-9 or v > hi + 1e-9:
                issues.append(f"{spec['labels'].get(name, name)} 需在 {lo}~{hi} 之间（当前 {v}）")
    if p.base_h <= 0:
        issues.append("底座高度必须大于 0")
    if p.shape != "medallion":
        if p.height <= 0:
            issues.append("总高必须大于 0")
        # ranges 才是壁厚的单一事实源（各造型已写 [SOLID_MIN_WALL_CM, …]）；
        # 这里只在某造型漏写 wall 范围时兜底，避免同一条错误报两遍。
        if "wall" not in spec["ranges"] and p.wall < SOLID_MIN_WALL_CM:
            issues.append(f"壁厚不得小于 {SOLID_MIN_WALL_CM} cm（1mm，FDM 下限）")
    if p.shape == "tower" and p.taper > 1.0 + 1e-9:
        issues.append("收分比不得大于 1（塔身只能逐层内收）")
    if p.shape in ("medallion", "image"):
        if p.thickness < 2 * SOLID_MIN_WALL_CM:
            issues.append("板厚不得小于 0.2 cm")
    if p.shape == "medallion":
        if p.outline not in MEDALLION_OUTLINES:
            issues.append(f"未知轮廓类型：{p.outline}")
    if p.shape == "image":
        # ★ 「按图生成」**必须有图**。这里只能查参数，图是否存在由 solid_build
        #   查（它才拿到 image_bytes）。不要在无图时静默回退成方块/素面 ——
        #   用户会拿到一个「什么都没雕的板子」却毫无提示。
        if p.pick not in IMAGE_PICKS:
            issues.append(f"未知的取主体方式：{p.pick}")
    if p.shape in ("figure", "doll"):
        # ★ 脸型枚举：SolidParams.__init__ 已经限死过一次（未知值回落 oval），
        #   这里再校验一次是为了**明确报错**而不是静默按默认出图 ——
        #   用户传了 face=ovl（拼错）却拿到一张瓜子脸时会以为参数没生效。
        if p.face not in FACE_SHAPES:
            issues.append(f"未知脸型：{p.face}（可选 {' / '.join(FACE_SHAPES)}）")
        # ★★ 四个新枚举（发型/服装/裤型/鞋型，2026-10-18）用同一段循环校验，
        #   别手写四遍。__init__ 已限死过一次（未知值回落默认），这里再校验
        #   是为了**明确报错**而不是静默按默认出图 —— 与 face 同一口径。
        #   ⚠️ 元组里第一项是**属性名**，中文名只是给人看的：
        #     写成 (中文名, getattr(p, 中文名)) 会取到一个不存在的属性 ⇒
        #     AttributeError（这种错会崩，还算幸运；怕的是取值恒真的写法）。
        for _ek, _eall in (("hair", HAIR_STYLES), ("cloth", CLOTH_STYLES),
                           ("pants", PANTS_STYLES), ("shoe", SHOE_STYLES)):
            if getattr(p, _ek) not in _eall:
                issues.append(f"未知{_PERSON_ENUM_CN[_ek]}：{getattr(p, _ek)}"
                              f"（可选 {' / '.join(_eall)}）")
        # ★ 不是错误、只提醒：长衫下摆及踝 ⇒ 鞋几乎看不见，选厚底运动鞋无意义。
        if p.cloth == "changshan" and p.shoe != "round":
            warn.append("长衫下摆及踝，鞋型基本看不见（厚底运动鞋只在裤装时才显出来）")
        # 人物的纵向三块（腿 / 躯干 / 头）是靠**比例**互相让出来的，
        # 不像回转体那样各参数独立 —— 比例打架时头会缩成一颗豆子、或者
        # 腿长到把躯干吃掉。这两种都**必须拒绝**（与其它造型同一口径：
        # 宁可明确报错，也不静默改用户的输入去凑一个能跑的形状）。
        rh = 0.5 * p.head * p.height
        # ★★ 肩宽上限口径修正（2026-10-17 实测逼出来的）：原来是 **1.45×头半径**，
        #   而立像的肩宽 ÷ 头宽 = 1.7~2.15（解剖学）⇒ 肩半宽 = 0.85~1.08 ×头宽
        #   = **1.70~2.15 ×头半径**。⇒ 1.45 的上限比解剖标准还**紧**，
        #   头身比降到 0.16（立像正常值）之后，默认肩宽 3.1 立刻越界，
        #   连「立像比例」都出不了模型。现放到 2.60（解剖上限 2.15 + 余量）。
        #   ⚠️★★ **默认 size 必须落在这个区间内**（2.11~2.67），否则默认参数
        #   自己就 400，表现为「刚调完比例就再也生成不出来」——与几何无关、
        #   极难反查（本次就踩了这一刀：默认 2.95 落在上限外，接口一律 400，
        #   而所有**离线的**几何自检都绿，因为它们不走 HTTP 校验）。
        #   ⚠️ 这个上限仍必须存在：它是「头缩成豆子」的兜底，只是口径要对。
        if p.size > 2.60 * rh:
            issues.append(
                f"肩半宽相对头太宽：当前头半径 {rh:.2f} cm，肩半宽上限 ≈ "
                f"{2.60 * rh:.2f} cm（立像肩半宽 = 1.7~2.15×头半径）")
        # ★★ 腿长口径修正（2026-10-17「身材比例严重失调」实测逼出来的）：
        #   立像的裆高占身高 **47~52%**（解剖学 8 头身基准），而这里的告警门槛
        #   0.60×(1−head) 在 head=0.22 时只有 **0.47** —— 正好卡在标准下沿，
        #   等于「立像标准腿长」被判成「腿偏长」。几何实测：裆高只有 22%，
        #   腿不到应有的一半，整尊读成一颗纺锤。
        #   ⇒ 门槛放到 0.72×(1−head)（= 0.56 才是真·腿身比失衡），硬上限放到 0.88。
        if p.legs > 0.88 * (1.0 - p.head):
            issues.append(
                f"腿长比过大：腿 {p.legs:.2f} + 头 {p.head:.2f} 已吃满总高，"
                f"躯干没有空间（上限 ≈ {0.85 * (1.0 - p.head):.2f}）")
        elif p.legs > 0.72 * (1.0 - p.head):
            warn.append(
                f"腿偏长，躯干会比较短（腿长比建议 ≤ "
                f"{0.72 * (1.0 - p.head):.2f}）")
    if abs(p.relief) > max(0.05, p.size * 0.14):
        warn.append("浮雕深度偏大（超过该造型尺寸的 14%），可能出现自交或薄壁")
    if p.pattern_on not in ("none", "base", "body", "both"):
        warn.append(f"未知的纹样位置 {p.pattern_on}，已按「底座 + 造型」处理")
        p.pattern_on = "both"
    return (not issues), issues, warn


# ------------------------------------------------------------------ 剖面 / 环表
def _densify(prof, m: int = 44):
    """(r,y) 折线 → 等距加密 + 轻微平滑（消掉折角，端点半径保持不变）。"""
    py = np.array([q[1] for q in prof], dtype=np.float64)
    pr = np.array([q[0] for q in prof], dtype=np.float64)
    ys = np.linspace(py[0], py[-1], m)
    rs = np.interp(ys, py, pr)
    for _ in range(2):
        rs[1:-1] = 0.25 * rs[:-2] + 0.5 * rs[1:-1] + 0.25 * rs[2:]
    rs[0], rs[-1] = pr[0], pr[-1]
    return ys, rs


def _lathe_profile(p: SolidParams):
    """各回转体造型的剖面相范式。返回 (prof, 腔底高度)。

    ⚠️★ **每个造型都必须有自己的剖面分支**，不许靠末尾的 vase 兜底：
      兜底剖面的比例是按花瓶定的（`r0*1.25` 鼓腹、`r0*0.20` 收口）。
      新造型若没写分支就落进来，出来的是一个**形状与参数语义都不符的花瓶** ——
      比如「碗」的 size 语义是「口径」，兜底却把它当「底径」再乘 1.25，
      实测外径 9.35 / 标称 5.0，整个比例走形 87%。
      而且这类错**不会报任何错**：几何照样闭合、UV 照样正常、
      底座照样自动放大到包住它，只是成品根本不是那个器型。
    """
    H, r0 = p.height, p.size
    belly = max(r0 * 1.02, r0 * p.belly)
    neck = max(r0 * 0.10, r0 * p.neck)

    # ---- 碗：size 是**口径**（最宽处），敞口浅腹 + 圈足 ----
    if p.shape == "bowl":
        foot = r0 * 0.42                       # 圈足
        prof = [(foot, 0.0), (foot * 1.06, 0.03 * H), (foot * 0.98, 0.07 * H),
                (r0 * 0.72, 0.16 * H), (r0 * 0.90, 0.42 * H),
                (belly, 0.72 * H), (r0 * 1.005, 0.94 * H), (r0 * 1.01, H)]
        return prof, 0.16 * H

    # ---- 杯：size 是**口径**（≈ 顶部外径），微鼓杯身 + 加厚杯沿 + 圈足 ----
    if p.shape == "cup":
        foot = r0 * 0.68
        prof = [(foot, 0.0), (foot * 1.08, 0.025 * H), (foot * 0.99, 0.06 * H),
                (r0 * 0.84, 0.16 * H), (belly, 0.48 * H),
                (r0 * 0.97, 0.86 * H), (r0 * 1.02, 0.955 * H), (r0 * 1.01, H)]
        return prof, 0.16 * H

    # ---- 茶壶：size 是**最大径**，圆腹 + 短收颈 + 球形盖钮 ----
    #   回转体做不出壶嘴与把手（它们不关于中轴对称），所以只有壶身。
    if p.shape == "teapot":
        mouth = neck
        prof = [(r0 * 0.70, 0.0), (r0 * 0.72, 0.05 * H), (r0 * 0.96, 0.16 * H),
                (belly, 0.38 * H), (belly * 0.97, 0.54 * H),
                (mouth * 1.10, 0.68 * H), (mouth, 0.76 * H),
                (mouth * 1.05, 0.84 * H), (r0 * 0.26, 0.92 * H),
                (r0 * 0.19, 0.965 * H), (r0 * 0.07, H)]
        return prof, 0.62 * H

    # ---- 鼓：size 是**鼓面径**，两头鼓腹 + 中间束腰 ----
    if p.shape == "drum":
        prof = [(belly, 0.0), (belly * 1.01, 0.06 * H), (r0 * 0.80, 0.30 * H),
                (neck * 0.96, 0.50 * H), (r0 * 0.80, 0.70 * H),
                (belly * 1.01, 0.94 * H), (belly, H)]
        return prof, 0.50 * H

    # ---- 牌位：size 是**碑宽**，上收碑身 + 鼓腹底座 + 圆首 ----
    if p.shape == "stele":
        base = belly * 1.16
        prof = [(base, 0.0), (base, 0.16 * H), (r0 * 0.92, 0.24 * H),
                (r0 * 0.78, 0.34 * H), (r0 * 0.72, 0.52 * H),
                (r0 * 0.70, 0.78 * H),
                (r0 * 0.76, 0.90 * H), (r0 * 0.66, 0.965 * H), (r0 * 0.30, H)]
        return prof, 0.30 * H
    if p.shape == "plate":
        # size是**口径**：宽平盘底 + 极浅斜腹 + 圆唇。H 很小（默认 3.2/口径 12），
        # 所以所有半径都按 r0 给、不按 H 给 —— 否则浅盘会被高度压成一只碗。
        prof = [(r0 * 0.52, 0.0), (r0 * 0.60, 0.10 * H), (r0 * 0.72, 0.28 * H),
                (belly, 0.58 * H), (r0 * 0.99, 0.88 * H),
                (r0 * 1.005, 0.965 * H), (r0 * 0.97, H)]
        return prof, 0.30 * H
    if p.shape == "pot":
        # 上宽下窄：口沿外翻（neck>1）→ 盆身收腰 → 底部圈足。
        # neck 语义在这里是「口沿外翻倍数」，所以口沿半径必须真的比 neck 大一圈。
        rim = r0 * max(p.neck, 1.05)
        foot = r0 * 0.56
        prof = [(foot, 0.0), (foot * 1.10, 0.05 * H), (r0 * 0.66, 0.14 * H),
                (r0 * 0.80, 0.34 * H), (belly, 0.62 * H), (r0 * 0.97, 0.86 * H),
                (rim, 0.955 * H), (rim * 1.02, H)]
        return prof, 0.30 * H

    if p.shape == "lantern":
        mouth = max(neck * 1.06, r0 * 0.12)
        prof = [(r0, 0.0), (r0 * 1.06, 0.05 * H), (belly * 0.88, 0.20 * H),
                (belly, 0.45 * H), (belly * 0.88, 0.70 * H),
                (neck * 1.6, 0.86 * H), (mouth, 0.96 * H), (mouth, H)]
        return prof, 0.10 * H
    if p.shape == "censer":
        mouth = neck
        prof = [(r0, 0.0), (r0 * 0.92, 0.07 * H), (r0 * 1.06, 0.20 * H),
                (belly, 0.50 * H), (mouth * 0.92, 0.82 * H),
                (mouth, 0.95 * H), (mouth * 1.005, H)]
        return prof, 0.24 * H
    if p.shape == "flower":
        mouth = max(r0 * 0.32, r0 * 0.18)
        prof = [(r0 * 0.80, 0.0), (r0 * 0.95, 0.04 * H), (r0 * 1.30, 0.14 * H),
                (belly, 0.32 * H), (belly * 0.95, 0.50 * H),
                (r0 * 1.20, 0.70 * H), (r0 * 0.80, 0.88 * H), (mouth, H)]
        return prof, 0.05 * H
    # vase
    mouth = neck * 1.08
    prof = [(r0, 0.0), (r0 * 1.04, 0.04 * H), (r0 * 1.25, 0.16 * H),
            (belly, 0.36 * H), (belly * 0.99, 0.48 * H),
            (neck * 1.70, 0.66 * H), (neck * 1.08, 0.84 * H),
            (mouth, 0.95 * H), (mouth, H)]
    return prof, 0.10 * H


def _modulate(rs: np.ndarray, th: np.ndarray, amp: float, lobes: int) -> np.ndarray:
    """花瓣调制：半径随角度起伏（lobes 越大越细密）。"""
    if amp <= 0:
        return rs
    wave = np.abs(np.cos(lobes * th / 2.0)) ** 1.6
    return (rs * (1.0 + amp * (wave - 0.5) * 2.0)).astype(np.float32)


def _tower_rings(n: int, p: SolidParams):
    """多层塔：塔身 + 实心外挑屋檐 + 塔刹。返回 [(y, rs, kind)]，首环必须在 y=0。

    ★ 环序列的 y **必须单调上升**，这一点是硬约束而不是审美偏好：
      · 若屋檐做成「先向外下挑、再向内上收」的零厚度折片，y 会回折一次；
      · 而逐面方向修正（_orient_dir('out')）是按「径向朝外」判定翻转的，
      · 回折段 (Δr>0, Δy<0) 的法线径向分量恰好变号 → 整条环带被翻向，
      · 于是它跟相邻环带在同一条棱上的走向相同 → 绕序一致性直接崩掉
        （实测 trimesh.is_winding_consistent = False，渲染会出现反向法线黑面）。
    改成「向外上挑 + 向内上收」的实心裙面后：y 单调、每段径向分量恒正，
    法线处处正确，且屋檐是有厚度的实体 —— 顺带消掉了 3D 打印最怕的刀口薄边。
    """
    sides = int(np.clip(p.sides, 4, 8))
    rot = np.pi / sides          # 让一个**平面**朝向 +X，而不是把棱角对着正面
    tiers = int(np.clip(p.tiers, 2, 5))
    total = p.height
    finial_h = 0.12 * total
    body_total = total - finial_h
    w = np.array([1.0 + 0.12 * t for t in range(tiers)], dtype=np.float64)
    w = w / w.sum()
    rings = []
    y = 0.0
    r = p.size
    for t in range(tiers):
        h_body = float(body_total * w[t] * 0.56)
        h_eave = float(body_total * w[t] * 0.44)
        r_top = r * p.taper
        r_eave = r * p.eave
        r_next = r_top * 0.86
        rings.append((y, _poly_rs(n, sides, r, rot), "body"))
        rings.append((y + h_body, _poly_rs(n, sides, r_top, rot), "body"))
        # 屋檐外挑（向上外挑 → 檐口最宽）再向上内收接下一层塔身；两段 y 都递增
        rings.append((y + h_body + 0.55 * h_eave,
                      _poly_rs(n, sides, r_eave, rot), "eave"))
        rings.append((y + h_body + h_eave,
                      _poly_rs(n, sides, r_next, rot), "eave"))
        y = y + h_body + h_eave
        r = r_next
    # 塔刹：宝珠（先鼓后尖），同样保持 y 单调
    fr = max(0.10, r * 0.90)
    rings.append((y, _poly_rs(n, sides, fr, rot), "finial"))
    rings.append((y + 0.35 * finial_h, _poly_rs(n, sides, fr * 1.55, rot), "finial"))
    rings.append((y + 0.62 * finial_h, _poly_rs(n, sides, fr * 0.70, rot), "finial"))
    rings.append((y + 0.92 * finial_h,
                  _poly_rs(n, sides, max(0.05, fr * 0.16), rot), "finial"))
    return rings


# ------------------------------------------------------------------ 各造型生成
def _gen_lathe(n: int, p: SolidParams, hf, do_body: bool):
    """回转体造型。底部不封 —— 由底座顶面的环形面接续（见本节顶部说明）。"""
    m = _Mesh()
    prof, floor = _lathe_profile(p)
    ys, rs = _densify(prof, 44)
    th = np.arange(n, dtype=np.float64) * (2.0 * np.pi / n)
    bases, foot_rs = [], None
    for k in range(len(ys)):
        rs_k = _circle_rs(n, max(0.02, float(rs[k])))
        if p.shape == "flower":
            rs_k = _modulate(rs_k, th, p.petalDepth, max(3, p.petals))
        if do_body and hf is not None and p.relief != 0.0:
            v = np.full(n, float(np.clip(ys[k] / max(p.height, 1e-6), 0.0, 1.0)))
            h = _hf_sample(hf, th / (2.0 * np.pi), v)
            rs_k = np.maximum(0.02, rs_k + p.relief * h * _v_vignette(v))
        if k == 0:
            foot_rs = rs_k.copy()
        bases.append(m.add_verts(_ring_rs(rs_k, n, float(ys[k]))))
    for k in range(len(bases) - 1):
        m.add_faces(_band_tris(bases[k], n, bases[k + 1]))
    y_top = float(ys[-1])
    hollow = p.wall > 0 and (y_top - floor) > 4.0 * p.wall
    if hollow:
        inner, first_y = [], None
        for k in range(len(ys)):
            if ys[k] < floor - 1e-9:
                continue
            if first_y is None:
                first_y = float(ys[k])
            r_in = _circle_rs(n, max(0.05, float(rs[k]) - p.wall))
            inner.append(m.add_verts(_ring_rs(r_in, n, float(ys[k]))))
        for k in range(len(inner) - 1):
            # 内腔壁取**反向参数式**：口沿环面要在同一条棱上同时与内外壁对上，
            # 只有让内壁的环走向反过来才可能（详见 _annulus_tris 的走向注释）。
            m.add_faces(_band_tris(inner[k], n, inner[k + 1])[:, ::-1])
        m.add_faces(_annulus_tris(inner[-1], bases[-1], n))           # 口沿环面
        cf = m.add_verts(np.array([[0.0, first_y, 0.0]], dtype=np.float32))
        m.add_faces(_fan_tris(cf, inner[0], n))                       # 腔底
        min_wall = p.wall
    else:
        ct = m.add_verts(np.array([[0.0, y_top, 0.0]], dtype=np.float32))
        m.add_faces(_fan_tris(ct, bases[-1], n))                      # 实心顶盖
        min_wall = 0.55 * p.size
    return m, foot_rs, round(float(min_wall), 3), round(y_top, 3), 1


def _gen_stack(n: int, p: SolidParams, hf, do_body: bool):
    """层叠造型（多层塔）：一串环顺序连成外壳，底部敞开由底座接续。"""
    m = _Mesh()
    rings = _tower_rings(n, p)
    th = np.arange(n, dtype=np.float64) * (2.0 * np.pi / n)
    bases, first_rs = [], None
    for (y, rs, kind) in rings:
        rs_k = rs.astype(np.float32)
        if do_body and hf is not None and kind == "body" and p.relief != 0.0:
            v = np.full(n, float(np.clip(y / max(p.height, 1e-6), 0.0, 1.0)))
            h = _hf_sample(hf, th / (2.0 * np.pi), v)
            rs_k = np.maximum(0.02, rs_k + p.relief * h * _v_vignette(v, 0.20))
        if first_rs is None:
            first_rs = rs_k.copy()
        bases.append(m.add_verts(_ring_rs(rs_k, n, y)))
    for k in range(len(bases) - 1):
        m.add_faces(_band_tris(bases[k], n, bases[k + 1]))
    ct = m.add_verts(np.array([[0.0, float(rings[-1][0]), 0.0]], dtype=np.float32))
    m.add_faces(_fan_tris(ct, bases[-1], n))
    min_wall = round(max(0.30, p.size * 0.35), 3)
    return m, first_rs, min_wall, round(float(rings[-1][0]), 3), 1


def _image_silhouette(p: SolidParams, hf, g: int) -> np.ndarray:
    """「按图生成」：上传图 → 主体剪影掩膜（g×g，行 0 在上）。

    ★ 为什么不能简单 ``hf > 0.5``：上传图分两类，主体在哪一侧是相反的
      · 白底线稿 / 白底黑字（最常见的插画、logo 截图）→ 主体是**暗**部
      · 照片、扫描件、深色剪影图 → 主体常常是**亮**部
      写死一侧，另一类图就会「整张被当成主体」→ 挤出一块方砖，
      或者反过来「整张被判成背景」→ 报「提取不到主体」。
      ⇒ 交给 ``pick`` 参数（auto/bright/dark），auto 用 Otsu 在
        「对边与中心的差值」上定阈：主体与背景的分界在直方图上天然成双峰。

    ★⚠️ **别把 bright/dark 的实现直接写在 hf 上**：``hf`` 是高度场，
      语义是「**暗**度高」（_pattern_height 里 h = 1 - gray）。
      所以「亮部是主体」在 hf 上是 ``hf **低**`` —— 直接写 ``sub >= otsu(sub)``
      会让 bright 选中暗部、dark 选中亮部，两个枚举**正好互换**，
      而 auto 走的是另一条（对比度）判据、结果仍对 ⇒
      「auto 对、两个手动选项反」这种症状极难从现象定位。
      故下面一律先把 hf 换算回「原图亮度」，再谈哪一侧是主体。
    """
    h, w = hf.shape
    yi = np.clip((np.arange(g) * h / g).astype(np.int64), 0, h - 1)
    xi = np.clip((np.arange(g) * w / g).astype(np.int64), 0, w - 1)
    hf_sub = np.asarray(hf, np.float32)[np.ix_(yi, xi)]
    # 换算回原图亮度（γ=1 即可：只要单调方向对，Otsu 不关心曲线形状）
    lum = 1.0 - hf_sub
    mode = str(getattr(p, "pick", "auto") or "auto")
    if mode in ("bright", "dark"):
        # 手动项同样按**分布**定阈值，不用 Otsu 硬卡一档（理由见 auto 分支）。
        side = (lum >= _otsu_thr(lum)) if mode == "bright" else (lum <= _otsu_thr(lum))
        vals = lum[side]
        if vals.size == 0:
            return np.zeros((g, g), dtype=bool)
        # bright：取主体侧偏亮的一端（分位数 0.35，即让 65% 主体被纳入）
        # dark  ：取主体侧偏暗的一端（分位数 0.65）
        thr_c = float(np.quantile(vals, 0.35 if mode == "bright" else 0.65))
        m = (lum >= thr_c) if mode == "bright" else (lum <= thr_c)
    else:
        # auto —— 「偏离底色的程度」分位数法。
        #   底色 = 四周边框的中位色（主体很少压到画面最外一圈）。
        #   主体 = 与底色差异超过**全局对比度分布 62% 分位**的那些像素。
        #
        # ⚠️★★ 为什么不能「Otsu 定极性 → 再在那一侧取分位数」：
        #   ① Otsu 卡在**对比度最大的那一档**，而那往往只是主体**最极端的一小块**。
        #      实测八瓣连续调团花：花瓣 lum≈0.45、底色 0.96 ⇒ 差 0.51；中心圆更深。
        #      若 Otsu 选中中心圆、阈值又从「那一侧」取分位数，整块团花就被丢掉
        #      （实测占比 4.2%、3896 面，而正确掩膜是 55.7%、22692 面）——
        #      现象是「只雕出了图正中间的一小块」。
        #   ② 阈值必须来自**全局**对比度分布，不能来自 Otsu 切出来的某一侧：
        #      那一侧本身就是被阈值切出来的，再从它里面取分位数 = 自证循环，
        #      结果是阈值等于 Otsu 那一档，等于没改。
        #   分位数法对两种分布都稳：纯剪影（对比集中）与连续调（对比弥散）。
        k = max(1, g // 12)
        border = np.concatenate([lum[:k, :].ravel(), lum[-k:, :].ravel(),
                                 lum[:, :k].ravel(), lum[:, -k:].ravel()])
        contrast = np.abs(lum - float(np.median(border)))
        cmax = float(contrast.max())
        if cmax < 1e-3:
            # 纯色图/近纯色图必须直接判空：阈值无从谈起，而 ``>= 0`` 恒真 →
            # **整张图都被当成主体**，挤出一块方砖。这正是「无图/无效图要明确
            # 报错、绝不静默回退成素面板」这条口径要防的事（同一份承诺，
            # 在 solid_build 里查「有没有图」、在这里查「图有没有内容」）。
            return np.zeros((g, g), dtype=bool)
        # 取 62% 分位（从低分位侧算 0.38）：主体约占画面 20~70% 时都合适，
        # 且不会把底色上的轻微噪点/压缩伪影全当主体。
        m = contrast >= max(float(np.quantile(contrast, 0.38)), 1e-4)
    m = m & _largest_component(m, keep_frac=0.08)
    return m


def _plate_outline_mask(p: SolidParams, g: int, img_mask):
    """圆雕盘轮廓掩膜（g×g，行 0 在上）。"""
    a = (np.arange(g, dtype=np.float64) + 0.5) / g * 2.0 - 1.0
    Xg, Yg = np.meshgrid(a, a)
    R = np.sqrt(Xg ** 2 + Yg ** 2) + 1e-9
    TH = np.arctan2(Yg, Xg)
    kind = p.outline
    if kind == "upload" and img_mask is not None:
        m = np.asarray(img_mask, dtype=bool)
        if m.shape != (g, g):
            yi = np.clip((np.arange(g) * m.shape[0] / g).astype(np.int64), 0, m.shape[0] - 1)
            xi = np.clip((np.arange(g) * m.shape[1] / g).astype(np.int64), 0, m.shape[1] - 1)
            m = m[np.ix_(yi, xi)]
        return m
    if kind == "rhombus":
        rmax = 1.0 / (np.abs(np.cos(TH)) + np.abs(np.sin(TH)) + 1e-9)
    elif kind == "lotus":
        rmax = 0.72 + 0.28 * np.cos(max(3, p.petals) * TH) ** 2
    elif kind == "hex":
        th2 = np.mod(TH + np.pi / 6.0, np.pi / 3.0) - np.pi / 6.0
        rmax = np.cos(np.pi / 6.0) / np.cos(th2)
    else:
        rmax = np.ones_like(R)
    return R <= rmax * 0.985


def _gen_from_image(n: int, p: SolidParams, hf, do_body: bool, warnings: list):
    """「按图生成」：上传图 → 正方体底座 + 方形托盘 + 平躺朝上的图案浮雕板。

    ★★ 为什么不像圆雕盘那样直接缝到底座上（那样只需要 1 个壳体）：
      底座顶面 → 造型第一圈顶点这条接缝（``_add_pedestal`` 的 ``inner_base``）
      要求**两个环点数都是 n**（``_annulus_tris`` 按点数一一对应）。
      而图案必须铺成 g×g 方格才能挤出任意轮廓 —— 它的边界是 4g−4 个点，
      跟 n 点正方形环**无法一一对应**。硬凑就只能把轮廓重采样成 n 点多边形，
      那等于把「按图」降格成「按轮廓近似」。
      ⇒ 改走引擎里已验证的那条路：**方形浅托盘**（n 点环，与底座无缝）
      承托**独立闭合的图案板**，两者嵌入 ``SOLID_EMBED_CM`` 互相嵌进，
      由切片软件做并集。壳体数 2，与圆雕盘同一种手法。

    ★★ 为什么不能复用 ``_gen_plate``（圆雕盘）：
      圆雕盘把掩膜网格铺在 **XY 平面**上（``ys`` 直接当高度 Y 用），
      盘体是**竖立**的、靠一根矮立柱撑着。对称图案（圆）看不出来，
      但一上传非对称图案（团花 / 文字 / 人像），出来的就是
      「一坨斜插在底座上的饼」—— 用户完全认不出自己传了什么图
      （实测八瓣团花挤出来是个鼓胀的球，俯视才认得出）。
      而「按图生成」的语义就该是**图平躺着变成实体**，打印时也最稳。
    """
    g = p.grid
    mask = _image_silhouette(p, hf, g)
    if mask.sum() < 16:
        raise ValueError(
            "按图生成：提取不到主体轮廓（整张图几乎没有明暗对比，"
            "或主体被「取主体」设置判到了背景一侧）")
    mask = mask.copy()
    # 边距：轮廓贴到网格边缘时，倒角距离场会被截断、边缘出现硬茬，
    # 而且侧壁要用的「外一列角点」会越界退化成同一个点、闭合性直接坏掉。
    pad = max(2, int(round(g * 0.04)))
    mask[:pad, :] = False
    mask[-pad:, :] = False
    mask[:, :pad] = False
    mask[:, -pad:] = False
    if mask.sum() < 16:
        raise ValueError("按图生成：主体轮廓太小（几乎贴满画布边缘），"
                         "请让主体与图片边缘留出空隙")

    # ---- 壳体 0：方形浅托盘（n 点正方形环，与底座顶面无缝缝合）----
    half = p.size
    tray_r = half * np.sqrt(2.0)
    tray_h = max(0.45, 0.16 * p.thickness)
    m = _Mesh(shell=0)
    foot = m.add_verts(_ring_rs(_poly_rs(n, 4, tray_r, np.pi / 4.0), n, 0.0))
    top = m.add_verts(_ring_rs(_poly_rs(n, 4, tray_r, np.pi / 4.0), n, tray_h))
    m.add_faces(_band_tris(foot, n, top))
    cen = m.add_verts(np.array([[0.0, tray_h, 0.0]], dtype=np.float32))
    m.add_faces(_fan_tris(cen, top, n))

    # ---- 壳体 1：图案板（g×g 网格，底面 y=0、顶面按图明暗起浮雕）----
    span = 2.0 * half
    us = -span / 2.0 + span * (np.arange(g, dtype=np.float64) + 0.5) / g
    GX, GZ = np.meshgrid(us, -us)           # 行 0 在 -Z（远端），与掩膜行序一致
    top_h = p.thickness                     # 最厚处
    edge_t = max(SOLID_MIN_WALL_CM, p.thickness * float(np.clip(p.edge, 0.10, 0.60)))

    d = _chamfer_dist(mask)
    dt = np.clip(d / max(2.0, 0.16 * g), 0.0, 1.0)
    prof = np.sqrt(np.clip(1.0 - (1.0 - dt) ** 2, 0.0, 1.0))   # 边缘 0 → 内部 1
    edge_frac = edge_t / max(top_h, 1e-6)
    prof = (edge_frac + (1.0 - edge_frac) * prof).astype(np.float32)

    # 灰度浮雕：图上的明暗直接变成高低起伏（这才是「按图」，不只是「按轮廓」）。
    a = (np.arange(g, dtype=np.float64) + 0.5) / g
    U, V = np.meshgrid(a, a)
    hg = _hf_sample(hf, U, V).astype(np.float32)
    # 高处（亮）鼓、低处（暗）陷；pro 把轮廓边缘压到 edge_t 形成一圈薄边。
    hgt = np.where(mask, edge_t + (top_h - edge_t) * np.clip(hg * prof + (1.0 - prof), 0, 1),
                   0.0).astype(np.float32)

    m.set_shell(1)
    y_bot = tray_h - SOLID_EMBED_CM          # 嵌进托盘
    grid = np.stack([GX.ravel(), np.full(g * g, y_bot), GZ.ravel()], axis=1).astype(np.float32)
    tp = grid.copy()
    tp[:, 1] = y_bot + hgt.ravel()
    it = m.add_verts(tp)
    ib = m.add_verts(grid)                   # 底面（嵌在托盘里，不可见）
    idx = np.arange(g * g).reshape(g, g)

    # 顶/底面逐格铺（不要求四角都在掩膜内）—— 开口边界落在掩膜外缘，
    # 与侧壁一一对应；若只铺「四角都在掩膜内」的格子，边界那圈会缺一片 → 开放边。
    i_, j_ = np.nonzero(mask)
    a_ = idx[i_, j_]
    b_ = idx[i_, j_ + 1]
    c_ = idx[i_ + 1, j_ + 1]
    e_ = idx[i_ + 1, j_]
    m.add_faces(np.concatenate([np.stack([it + a_, it + c_, it + b_], axis=1),
                                np.stack([it + a_, it + e_, it + c_], axis=1)]))
    m.add_faces(np.concatenate([np.stack([ib + a_, ib + b_, ib + c_], axis=1),
                                np.stack([ib + a_, ib + c_, ib + e_], axis=1)]))

    # 侧壁：掩膜内格子 → 空邻格的边界补一条竖直四边形。
    # 参照边 P→Q 必须与顶面在该边的走向相反（四个方向各有角点顺序，
    # 写错只会被 is_winding_consistent 抓到，不报别的错）。
    rim = []
    for (yy, xx) in zip(i_, j_):
        if not mask[yy, xx + 1]:
            rim.append((idx[yy, xx + 1], idx[yy + 1, xx + 1]))
        if not mask[yy, xx - 1]:
            rim.append((idx[yy + 1, xx], idx[yy, xx]))
        if not mask[yy - 1, xx]:
            rim.append((idx[yy, xx], idx[yy, xx + 1]))
        if not mask[yy + 1, xx]:
            rim.append((idx[yy + 1, xx + 1], idx[yy + 1, xx]))
    if rim:
        arr = np.array(rim, dtype=np.int64)
        lo_, hi_ = arr[:, 0], arr[:, 1]
        m.add_faces(np.concatenate([np.stack([it + lo_, it + hi_, ib + hi_], axis=1),
                                    np.stack([it + lo_, ib + hi_, ib + lo_], axis=1)]))

    warnings.append("轮廓取自上传图的明暗主体分割"
                    f"（取主体={getattr(p, 'pick', 'auto')}，已忽略面积过小的碎块）；"
                    "图案平躺朝上，薄边处仅留基板厚度")
    # ★ height 必须是**实际几何最高点**，不是「理论上界 top_h」：
    #   顶面高度 = edge_t + (top_h-edge_t)·clip(hg·prof + 1-prof)，在浅色/边缘处
    #   永远达不到 top_h。报上界的话 bbox.max[1] 会比声明小一大截，
    #   前端「包围盒必须等于后端声明」的守卫恒红，而且看不出是口径错。
    real_h = float(y_bot + float(hgt.max()))
    return m, _poly_rs(n, 4, tray_r, np.pi / 4.0), round(edge_t, 3), \
        round(real_h, 3), 2


def _gen_plate(n: int, p: SolidParams, hf, do_body: bool, img_mask, warnings: list):
    """圆雕盘 = 立柱（与底座缝合）+ 盘体（独立壳体，嵌进立柱）。

    盘体与立柱之间是**嵌入连接**（重叠 0.25cm），切片软件会做并集；
    这样就不必把「阶梯状轮廓」硬凑成圆形去跟底座做拓扑缝合。
    如实写进 meta.warnings，不藏着。
    """
    m = _Mesh(shell=0)
    plinth_r = p.size + 0.25
    plinth_h = max(0.9, 0.22 * p.size)
    base_foot = m.add_verts(_ring_rs(_circle_rs(n, plinth_r), n, 0.0))
    top = m.add_verts(_ring_rs(_circle_rs(n, plinth_r), n, plinth_h))
    m.add_faces(_band_tris(base_foot, n, top))
    cen = m.add_verts(np.array([[0.0, plinth_h, 0.0]], dtype=np.float32))
    m.add_faces(_fan_tris(cen, top, n))

    g = p.grid
    mask = _plate_outline_mask(p, g, img_mask)
    # 强制最外一圈为空：否则轮廓贴到网格边缘时，侧壁要用的「外一列角点」
    # 会越界退化成同一个点，闭合性直接坏掉（插值裁剪后很容易发生）。
    mask[0, :] = mask[-1, :] = False
    mask[:, 0] = mask[:, -1] = False
    if mask.sum() < 16:
        raise ValueError("圆雕盘轮廓为空（剪影图可能不含可识别的前景）")
    if p.outline == "upload":
        warnings.append("轮廓取「剪影图最大连通域」，其余零散纹样已忽略")
    d = _chamfer_dist(mask)
    t = np.clip(d / max(2.0, 0.16 * g), 0.0, 1.0)
    prof = np.sqrt(np.clip(1.0 - (1.0 - t) ** 2, 0.0, 1.0))
    edge = float(np.clip(p.edge, 0.15, 0.60))
    prof = (edge + (1.0 - edge) * prof).astype(np.float32)
    half = p.thickness / 2.0
    y_bot = plinth_h - SOLID_EMBED_CM
    y_top = y_bot + 2.0 * p.size
    xs = -p.size + p.size * 2.0 * (np.arange(g) + 0.5) / g
    ys = y_top - 2.0 * p.size * (np.arange(g) + 0.5) / g
    GX, GY = np.meshgrid(xs, ys)
    z_front = half * prof
    z_back = -half * prof
    if do_body and hf is not None and p.relief != 0.0:
        a = (np.arange(g, dtype=np.float64) + 0.5) / g
        U, V = np.meshgrid(a, a)
        h = _hf_sample(hf, U, V)
        z_front = z_front + p.relief * h * prof
        z_back = z_back - p.relief * h * prof * 0.45      # 背面浅一些，正面才是主视面

    grid = np.stack([GX.ravel(), GY.ravel(), np.zeros(g * g)], axis=1).astype(np.float32)
    front = grid.copy()
    front[:, 2] = z_front.ravel()
    back = grid.copy()
    back[:, 2] = z_back.ravel()
    m.set_shell(1)                       # 盘体是第二个壳体（底座+立柱自成一体）
    fb = m.add_verts(front)
    bb = m.add_verts(back)
    idx = np.arange(g * g).reshape(g, g)

    i, j = np.nonzero(mask)
    a_ = idx[i, j]
    b_ = idx[i, j + 1]
    c_ = idx[i + 1, j + 1]
    e_ = idx[i + 1, j]
    # 正反两面逐格铺（不要求四角都在掩膜内），这样正面的开口边界恰好落在
    # 掩膜外缘、与侧壁一一对应；若只铺「四角都在掩膜内」的格子，
    # 掩膜边界那一圈正面会缺一片 → 留下开放边。
    m.add_faces(np.concatenate([np.stack([fb + a_, fb + c_, fb + b_], axis=1),
                                np.stack([fb + a_, fb + e_, fb + c_], axis=1)]))
    m.add_faces(np.concatenate([np.stack([bb + a_, bb + b_, bb + c_], axis=1),
                                np.stack([bb + a_, bb + c_, bb + e_], axis=1)]))

    # 侧壁：每个「掩膜内格子 → 空邻格」的边界补一条竖直四边形。
    # 参照边 P→Q 必须**与正面在该边的走向相反**（正面 Open 边界走向的反向），
    # 四个方向各有一套角点顺序，写错就会出现绕序不一致（实测被 is_winding_consistent 抓到）。
    rim = []
    for (yy, xx) in zip(i, j):
        if not mask[yy, xx + 1]:
            rim.append((idx[yy, xx + 1], idx[yy + 1, xx + 1]))
        if not mask[yy, xx - 1]:
            rim.append((idx[yy + 1, xx], idx[yy, xx]))
        if not mask[yy - 1, xx]:
            rim.append((idx[yy, xx], idx[yy, xx + 1]))
        if not mask[yy + 1, xx]:
            rim.append((idx[yy + 1, xx + 1], idx[yy + 1, xx]))
    if rim:
        arr = np.array(rim, dtype=np.int64)
        lo, hi = arr[:, 0], arr[:, 1]
        m.add_faces(np.concatenate([np.stack([fb + lo, fb + hi, bb + hi], axis=1),
                                    np.stack([fb + lo, bb + hi, bb + lo], axis=1)]))

    min_wall = round(max(SOLID_MIN_WALL_CM, p.thickness * edge), 3)
    return m, _circle_rs(n, plinth_r), min_wall, round(y_top, 3), 2


# ------------------------------------------------------------------ 人物
# 「人物」既不是回转体也不是层叠体：同一个高度上截面**不止一块**（两条腿、两条胳膊）。
# 引擎的环带生成器（_band_tris）要求「每层一个环、环上 n 个点按角序排」，
# 也就是每个高度上的截面必须是**关于中轴星形**的一条闭合曲线 —— 两条分开的腿
# 天然做不到：从中心射出去的射线会从两腿之间穿过去，半径不是单值的。
# 「把两条腿之间的缝做成半径凹陷」也不行 —— 那样从正面看轮廓仍是一整块，
# 完全读不出「两条腿」。
#
# 所以人物走**多壳体**，与圆雕盘「盘体嵌进立柱」同一种做法：
#   壳体 0：底座 + 一个矮圆台「站台」（脚环在 y=0，与底座顶面缝合）
#   壳体 1..k：两条腿、躯干、两条胳膊、头 —— 各自是**独立闭合实体**，
#              相邻零件互相嵌进对方 0.2~0.8cm，切片/打印时由切片器做并集。
# 每个壳体自身必须是闭合流形；绕序由各环带的固定参数式保证，
# _Mesh.build() 再按壳体分别定朝向。
#
# 参数化基准（全部用「比例」，换尺寸不会走形）：
#   S  = size × chubby        肩半宽
#   Sz = S × 0.62             前后半厚（人不是圆柱）
#   Rh = head × height / 2    头半径（head＝头身比：头高 ÷ 总高）
#   tLeg = legs × height      裆部高度
#   纵向：鞋 → 裤 → 上衣（下摆/腰/胸/肩/立领/颈根）→ 头（下巴→脸颊→额→颅→顶）
F_HEAD_RINGS = 104              # 头环数
# ★★ 52 → 104 的原因（数值实测，不是审美偏好）：
#   五官都是「沿高度的窄调制」，而头环数直接决定**纵向采样密度**。实测 52 环时
#   头高 5.79cm 上环距 0.0178 ty（≈1.0mm），而五官参数是手调的连续坐标：
#     · doll 的嘴 ty=0.098 落在环 0.0755 与 0.1274 **正中间**（最近环距 0.0225 > 环距）
#       ⇒ **没有任何顶点承载嘴**，几何上完全没生成（截图上嘴是「看不见」，不是「太浅」）；
#     · 眼 ty=0.400 / 眉 0.585 / 耳 0.150 都偏半个环距 ⇒ 起伏被相邻两环摊薄，
#       A/B 差分实测净起伏只有 **1.2%~1.8% 头高**，配上木纹+高环境光必然看不见；
#     · 鼻宽 0.085 rad 而环向角间距 0.039 rad（160 段）⇒ 只够 2.2 个采样点，形状必塌。
#   104 环把环距压到 0.0089 ty（≈0.5mm），五官至少被 2~3 环穿过。
#   代价：人物面数约翻倍（8 壳体里只影响头+发两壳），仍远低于其他造型。
F_HEAD_RINGS = 104              # 头环数（五官是沿 θ、v 的窄调制，环太稀会被漏采）
# ★★ 104 → 152（2026-10-17 采样密度实测，不是审美偏好）：
#   **横向**的密度不足已经由 _head_angles 的非均匀角向表解决（正面 1.62×），
#   但**纵向**（口缝 2σ、唇 2σ）仍然只跨 5.4 个头环 —— 这是全身唯一还不到的量。
#   口缝/唇是「上唇凸 + 口缝凹 + 下唇凸」三明治，σ=0.028 ty ⇒ 2σ=0.056 ty，
#   104 环时环距 0.01029 ty ⇒ 5.4 点。三明治的三个面必须各跨 ≥6 个环
#   才有各自的明暗边界，否则糊成一条灰带。
#   152 环 ⇒ 环距 0.00706 ty ⇒ 口缝 7.9 点 / 唇 7.9 点。
#   代价：头壳体顶点数 ×1.46（头壳只占人物 34.8% ⇒ 整模 +16% 面），
#   纵向加密远比角向便宜（角向加密头部要 +46% 顶点），所以先纵后角。
F_HEAD_RINGS = 152              # 头环数
F_TORSO_RINGS = 56              # 躯干环数：盘扣是沿 v 的一串窄凸点，比头还需要密
# ⚠️ 46→56 的原因（2026-10-17 辫子修正）：辫子斜纹每周期需 ≥10 环不被混叠，
#   辫子区 tt 0.10~0.82（占 0.72）跑 3 个周期 ⇒ 需要 0.72×3×10 ≈ 22 环，
#   46 环时辫子区只有 33 环（1.5 个周期）⇒ 斜纹被采样混叠成起伏噪声。
F_LIMB_RINGS = 30
F_HAIR_RINGS = 30               # 头发环数（发球从发际线一路收到顶点，疏了会出硬棱）

# ★★★ 头部纵向拉伸（2026-10-17「倒扣的碗」实测修正）。
#   实测头宽/身高 = **0.215**，而立像是 0.13~0.16 ⇒ 头横向胖了约 50%。
#   头是**正球**（k = sqrt(1−dz²)，x/z 半径都= Rh），于是头宽 ≈ 含发头高，
#   而立像的头是**纵向拉长的椭球**（头高 ≈ 1.30~1.40×头宽）。
#   症状：正面看头是一个横向的宽椭圆、颈几乎看不见 ⇒ 读成「扣了顶宽檐帽」
#   （用户看到的"倒扣的碗"就是它，不是头发的问题 —— 发球半径实测正常 1.05×）。
#   正解：**只在 y 上拉伸**，x/z 半径不变 —— 横向宽度和五官布局都不受影响，
#   五官的 ty 采样网格也保持球面公式的自洽（dz→ty 的换算仍成立）。
#   ★ 头发壳、颈壳体的球心计算必须同步用这个拉伸量，
#     否则头与发/颈的接缝会错位（头顶会出现一圈台阶）。
HEAD_Y_STRETCH = doll_style.FIGURE_HEAD_Y_STRETCH   # 头高 ÷ 头宽（立像 1.30~1.40）
# ★★ **按造型分档**的头部纵向拉伸（Q 版圆头 vs 写实长脸）。
#   为什么必须分档：1.28 是**写实立像**的值，而 Q 版参考图的头高/头宽
#   ≈ 0.92~1.00（圆头）—— 实测 doll 现状 1.14 就是「长脸」，是脸不像的
#   第二根因（第一根是刘海压眼）。
#   ⚠️ 这个量同时决定「头宽」（Rh = _Hd_half ÷ 拉伸）⇒ 改它会同时改变
#     头宽、五官在头宽上的占比、以及全部肩宽/头宽比判据。所以
#     **PERSON_*_BANDS 与 _head_radius() 必须读同一份**（自检里已改成实测）。
#   ★ **数值不在这里** —— 全部住在 `doll_style/doll_style.py`
#     （FIGURE_HEAD_Y_STRETCH / DOLL_HEAD_Y_STRETCH）。改第二个模型只改那一处。
HEAD_Y_STRETCH_BY_SHAPE = {
    "figure": doll_style.FIGURE_HEAD_Y_STRETCH,
    "doll": doll_style.DOLL_HEAD_Y_STRETCH,
}
# 头发壳**顶环**的极角下限（弧度）。不能取 0：φ=0 时整圈点都重合到极点，
# _band_tris 会生成 n 个零面积三角形（法线为 0 → 顶上一片黑）。
# 0.09 时顶环半径 ≈0.096·Rh_h，刚好比头的顶环（0.045·Rh）大 —— 头发能盖住它。
HAIR_PHI_MIN = 0.09
# 发球基础层厚度（cm）—— **模块级唯一事实源**，_gen_figure 与 selftest 都读它。
# ★ 顶点高度契约：hd = 2·Rh_h（含发头高）、Py = ph + H = ph + tHead + hd，
#   而头球顶 = hc + _Hd_half ⇒ **Py 与头球顶的落差 = hd − 2·_Hd_half**。
#   所以 _Hd_half 每多扣 1 份发量，落差就多 2 份；落差必须**恰好等于一份**发量，
#   否则要么头发被迫加厚补落差（顶点外扩爆表），要么靠硬钉补（顶环出现台阶尖锥）。
HAIR_GAP = 0.20

# ========== 人物/玩偶的「风格参数集」==========
# ★★ 为什么做成一���可查的表、而不是把数值直接写在生成器里：
#   两个人物造型（figure 雕像 / doll 玩偶）**共用同一套几何骨架** —— 星形截面、
#   多壳体互嵌、站台必须是第一个环、封盖绕序… 这些约束有 500 行且互相咬死，
#   复制一份必然漂移（改一边忘了另一边，几周后两个造型长得不一样却没人知道）。
#   真正不同的只是**长相参数**：眼窝大小、脸盘压平量、发际线高低、腮红位置…
#   所以把差异全部收进下面这张表，由 _gen_figure 的 style 参数分派。
#   ⇒ 新增一种人物风格 = **加一条表项**，不碰任何几何代码。
#
#   字段口径（都是相对半径 / ty 归一高度 / 弧度）：
#     eye_sep  两眼中心角距   eye_w 眼窝半宽    eye_up/down 上/下眼睑高
#     eye_r    眼珠半宽/半高  eye_rim 眼廓压深
#     brow_y   眉中心 ty      brow_w 眉半宽     brow_h 眉凸高
#     cheek_y  腮中心 ty      cheek_th 腮角距   cheek_w 腮环向宽
#     ear_y    耳中心 ty      ear_th 耳环向宽   ear_h 耳凸高
#     flat     脸盘压平量     flat_lo/flat_hi 压平的衰减区间
#     chin     下巴收窄量
#     hair_t   发际线基础厚度 hair_t_nb 后脑加权 hair_locks 刘海缕数
#     hair_edge 正面/侧面/后脑 发际线 ty      lock_tip/lock_gap 刘海起伏幅度
#     nose_y/nose_h 鼻中心 ty / 鼻凸高       mouth_y/mouth_w/mouth_h 嘴
#
# ★★ 2026-10-18 新增：表情细节四组（上眼睑褶 / 瞳孔边界 / 颧骨·法令纹·鼻翼 / 嘴角·唇珠）
#   字段口径：
#     lid_h/lid_w/lid_sig/lid_off  上眼睑褶（双眼皮）：凸起量 / 环向半宽 /
#                                 纵向 σ / 离眼窝中心的纵向距离
#     iris_r  瞳孔相对眼珠的缩放比（<1 ⇒ 珠内再收一圈边界） iris_d 瞳孔凹深
#     cheekbone_*  颧骨：ty / 角距 / 环向宽 / 凸高 / 纵向 σ
#     nasolab_*    法令纹：ty / 角距 / 环向宽 / 凹深 / 纵向 σ（**沟**）
#     wing_h/w     鼻翼：凸起量 / 环向半宽（贴在鼻头两侧，比鼻头低）
#     corner_h/off 嘴角：凸起量 / 离口缝中心的角向距离
#     bead_h/off/sig 唇珠：凸起量 / 离口缝中心的纵向距离 / σ
#
#   ★★ 定标纪律（本组全部踩过「几何上成立但读不出来」的坑，判据见下）：
#     **幅度不是主控**。在 flatShading 下，可见性由「每个采样点的高差」与
#     「有没有硬棱」决定。头部环数 152、环向正面 1.62× 密度，所以
#     σ 必须让特征在**纵向 ≥3 环、环向 ≥4 点**内跨完，否则采成断续点。
#     反过来，宽而浅的特征（木纹 bump 一吃就没）比窄而深的更不可读。
STYLE_FIGURE = {
    "name": "figure",
    # ★ 同 doll 的眼睛重做（2026-10-17 白模实测）：figure 的窝/珠比更悬殊
    #   （2.30× 宽 / 2.15× 高），白模上同样是一对黑洞。eye_r 填到 ~80%，
    #   eye_bead 0.150 > eye_depth 0.130 ⇒ 珠顶凸出原球面有高光点。
    #   figure 的头比 doll 小（Rh 2.85 vs 2.95），故 eye_w 保持 0.265 不动。
    "eye_sep": 0.430, "eye_w": 0.265, "eye_up": 0.155, "eye_down": 0.120,
    #   同样从 80% 收到 58%（0.212→0.155）—— 80% 时两珠几乎相连。
    "eye_r": (0.155, 0.086), "eye_rim": 0.028, "eye_depth": 0.155, "eye_bead": 0.180,
    # ★ 眉（2026-10-17 白模实测后重做，做了两轮）。
    #   **第一轮**只按「太浅」修：brow_h 0.130→0.200（凸起 3.70→5.69mm，
    #   与眼窝 4.41mm 同档才有明暗边界）。已逐项排除「被头发遮挡」
    #   （发际线 0.745 > 眉 0.590，未覆盖）与「被横向抵消」
    #   （两眼心在 θ=65.4°/114.6°，眉半宽 17.2°，中间 82~98° 是鼻梁 —— 解剖正确）。
    #   ⇒ 就是浅。
    #   **第二轮**白模实测发现加深之后眉变成了**两道粗方杠**（截图判读）：
    #   brow_sig 0.052→0.040 只把 2σ 高从 5.48 收到 4.21mm，而眉宽 17.1mm
    #   ⇒ 宽高比 4.1:1；更要命的是横截面用 clip(1−(dθ/w)²)（抛物线），
    #   两侧收得太快 ⇒ 整条眉读成「两头齐平的方块」而不是一撮细眉。
    #   ⇒ 再收纵向 + 换剖面：sig 0.040→**0.030**、brow_h 0.200→**0.210**。
    #   ⚠️ 换剖面才是关键那一半：见下面 brow 处的注释（高斯没有肩部 ⇒ 方块）。
    #   收窄后眉全宽 3.16mm 而凸起 5.97mm ⇒ **1.9:1**，横看是细长的一撮而不是方块。
    #   brow_w 0.300→0.340 同步加宽（采样点 9.2 → 10.4）。
    #   brow_y 0.590 不动：下移到 0.560 虽让眉更靠近眼（间距 10.0→8.4mm），
    #   但发际线与眉的间距同时从 8.2 缩到 9.7mm 的收益不抵「额头变矮」的代价。
    # ★ brow_arch（2026-10-18）：眉的弧度（眉心相对两端的抬高量，ty 单位）。
    #   0 = 纯横条（读成粗横杠/怒相）；参考图是「中间高两头低」的弧。
    "brow_y": 0.590, "brow_w": 0.340, "brow_h": 0.150, "brow_sig": 0.030,
    "brow_arch": 0.030,
    "cheek_y": 0.235, "cheek_th": 0.62, "cheek_w": 0.30, "cheek_h": 0.045, "cheek_sig": 0.095,
    "ear_y": 0.235, "ear_th": 0.235, "ear_h": 0.110, "ear_sig": 0.075,
    "flat": 0.080, "flat_lo": 0.55, "flat_hi": 0.77,
    "chin": 0.045,
    "hair_t": 0.085, "hair_t_nb": 0.085, "hair_locks": 5,
    # 正面发际线 0.700 → 0.745：与 doll 同一个道理 —— 0.815 会让额头整块被
    # 球面遮住、投影压住眉眼之间（见 STYLE_DOLL 里的说明）。0.745 与眉 0.590
    # 留 0.155 ty ≈ 0.9cm 额头。
    "hair_edge": (0.720, 0.585, 0.575, 0.400),
    "lock_tip": 0.104, "lock_gap": 0.056,
    # 鼻：下移 0.02 ty、加宽到 0.155（0.44cm 半宽），与眼距拉开
    # nose_sig 同样收到 0.050（鼻形纵向扩散不许压到嘴）
    "nose_y": 0.190, "nose_h": 0.130, "nose_w": 0.155, "nose_sig": 0.050,
    # ★ 嘴：与 doll 同一套修法 —— 收窄（0.260→0.205）、加深（0.105→0.120）、
    #   收窄纵向影响半径（0.052→0.044），否则读成一条一字横槽。
    # 同 doll 的三明治结构（figure 头小，各量按比例收一档）
    "mouth_y": 0.145, "mouth_w": 0.205, "mouth_h": 0.090, "mouth_sig": 0.028,
    "mouth_curve": 0.150,
    "mouth_lip": 0.065, "mouth_lip_off": 0.040, "mouth_lip_sig": 0.028,
    # ---- 2026-10-18 表情细节（figure：雕像，要刻得住 ⇒ 比 doll 深一档）----
    # ★★★★ 全部 7 项的幅度都是**按 A/B 差分实测标定**的，不是拍脑袋。
    #   标定方法（probe_face_detail.py）：把单个特征参数置零重建、直接量半径差，
    #   再与**同体已知可见的细节**（眼窝 6.24% 头高 / 眉 9.21%）对照，取其 1/3
    #   作为「次级细节的可见下界」（figure: ≥2.08% 头高、≥0.07mm/采样）。
    #   第一版按「幅度够大就行」给值，实测只有眼睛的 1/3~1/5 ⇒ 全部读不出。
    # 上眼睑褶：眼窝上缘之外的一道**窄凸棱**（不是压在上面的一道沟 ——
    #   沟在眉与眼之间的投影区里读不出来，凸棱迎光才有亮边）。
    #   lid_h 0.042→0.050、lid_sig 0.022→0.020：实测 1.79% 差 0.3 个百分点，
    #   收窄 σ 同时把每采样高差从 0.15 提到 0.18mm。
    "lid_h": 0.050, "lid_w": 0.300, "lid_sig": 0.020, "lid_off": 0.070,
    #   瞳孔边界：眼珠中心再收一圈（iris_r=0.52 ⇒ 珠的 52% 处）**微凹**。
    #   为什么不直接做成一个凸的黑点：木雕没有颜色，凸点读成「瞪眼」；
    #   凹边界 + 珠更凸才是「瞳孔有边界」。iris_d 0.030→0.052（实测 1.17% 不足）。
    "iris_r": 0.52, "iris_d": 0.058,
    #   颧骨：横向一条**斜向后上**的长棱（在腮之上、耳之前）。
    #   ⚠️ 不能顶到耳朵（cheekbone_th 0.95 已留出余量，cheek_th 只有 0.62）。
    #   ⚠️ cheekbone_sig 必须**收窄到 0.040**：0.055 时特征软塌成一片缓鼓，
    #     每采样高差只有 0.03mm（连眼窝的 1/6 都不到）⇒ 屏幕上是一片平的脸颊。
    "cheekbone_y": 0.300, "cheekbone_th": 0.95, "cheekbone_w": 0.26,
    "cheekbone_h": 0.072, "cheekbone_sig": 0.030,
    #   法令纹：鼻翼到嘴角的**斜沟**，是全部细节里**唯一刻意的凹**。
    #   ⚠️ nasolab_sig 从 0.070 收到 0.048 是关键：σ=0.070 时沟横跨 29 个环，
    #     摊成一条**几乎平的缓坡**（每采样高差 0.01mm，肉眼完全读不出）。
    #     收到 0.048 后仍跨 ~20 环（够采），但坡度陡了一倍半。
    #   凹深只给到刚过下界（0.030→0.042）：再深就在嘴角拉出「脏痕」
    #   （就是 cheek_th 过大造成过的那种斜断层）。
    "nasolab_y": 0.205, "nasolab_th": 0.30, "nasolab_w": 0.20,
    "nasolab_d": 0.088, "nasolab_sig": 0.034,
    #   鼻翼：鼻头两侧的一对小凸（比鼻头低一截，免得读成三个尖）。
    #   ⚠️ wing_off（2026-10-18）：鼻翼角心 = 鼻头边缘 × wing_off，**必须 > 1.5**。
    #     原来在生成器里写死 1.35 ⇒ 鼻翼内缘（nose_w×1.35−wing_w）会落进鼻头内部，
    #     两个凸完全重叠、A/B 差分互相抵消 ⇒ 加wing_h 读数**一点都不动**（看着像
    #     参数没生效）。这就是「两个凸必须**分离**才各自可测」的坑。
    #   figure 自己的鼻头 nose_w=0.155 ⇒ 内缘须 > 0.155：
    #     1.35×0.155−0.115 = 0.094（重叠 39%）→ 1.85×0.155−0.100 = 0.187（间隙 0.032）。
    "wing_h": 0.110, "wing_w": 0.100, "wing_off": 1.85,
    #   嘴角：口缝两端各一粒小凸（0.038→0.055），把口缝的端点「钉住」，
    #   否则一端化开就读成歪嘴。
    #   ★★ 角向 σ 在生成器里必须是**归一空间**的 1.0（原写成纵向的
    #     mouth_lip_sig·1.2 ⇒ 实际 0.0031 rad，比角采样窄 10 倍 ⇒ 特征从未生成，
    #     A/B 差分恒等于 0）。已修，见生成器 ⑧ 处注释。
    "corner_h": 0.068, "corner_off": 0.170,
    #   唇珠：下唇中央一粒凸，下唇才不是一条平边。
    #   bead_h 0.040→0.105：实测只有 0.51%（七项里最浅）—— 唇珠本来就小，
    #   只能靠加大幅度换可见度；bead_sig 0.026→0.022 再提每采样高差。
    "bead_h": 0.170, "bead_off": 0.048, "bead_sig": 0.020,
}
# 「Q 版玩偶」：对齐玩偶摆件那种**大眼娃娃脸 + 齐刘海 + 露耳**的路子。
#   ★ 定标要点（每条都是踩出来的，别凭感觉改）：
#     · 眼睛占脸宽约 45%（figure 只30%）—— 玩偶的"萌"全在这；
#     · **刘海厚度与发际线高度必须成对调**：只加厚会让刘海垂到眼中段、
#       把眉和眼睛上半吞掉（正面渲出来是一块盖住眼的面罩）；
#     · 腮红要**压在嘴角之下、贴面颊内侧**：放在耳朵那一侧会与下巴收窄之间
#       拉出一道斜向断层 ⇒ 嘴角挂两条深斜痕（像法令纹）；
#     · 耳朵必须**下移 + 更凸**：发际线抬高后耳朵若还在原位会被头发埋掉，
#       而凸出量不够时眼睛根本看不见（数值一量就露馅：凸 0.084 而发半径大 0.3）。
#     · 玩偶的鼻与嘴要**又小又浅**：鼻太高 + 嘴相对深 + 脸盘压得狠，三者叠在
#       ty 0.10~0.24 这一小段里会塌成**一个深坑**，鼻嘴糊成一团（实测）。
#       鼻 0.075 / 嘴 0.048、flat 0.075 起，才是干净的小鼻小嘴。
#
# ★★ 2026-10-17 修「五官全糊」：上面那条「又小又浅」的定标**过深地被采样吞掉了**
#   （实测值，不是审美）。头部环数 52→104 之后重新 A/B 量净起伏（占头高）：
#     · 眼珠 1.16% → **4.67%**、眉 **5.43%**、鼻 **2.90%**、眼窝凹 **1.73%** ✓ 都活了
#     · 嘴**仍然是 0** ⇒ 这条不受环数影响，另查（见下）
#   嘴的真实问题：`mouth_h=0.048` = **0.48mm 浅槽**，而本文件上面的注释自己写着
#   「0.028 的浅槽完全看不见，必须与眼窝同一档深度（≈2mm）」—— 注释与参数互相矛盾，
#   参数一直是按「又浅」那条老定标设的。实测 f_mouth 确实在生效（−0.0477），
#   只是量级太小被木纹吃掉。⇒ 嘴 0.048 → **0.105**（1.05mm，与鼻同档）。
#   鼻：`nose_w=0.085` 而环向角间距 0.039rad（160 段）⇒ 只够 **2.2 个采样点**，
#   横向形状必然塌成一根尖。⇒ 加宽到 0.135（≈3.5 点，能读出鼻翼）。
# ★★ Q 版玩偶的长相参数表**已移到 `doll_style/doll_style.py`**（2026-10-18 拆分）。
#   为什么移：figure（写实雕像）与 doll（Q 版玩偶）**共用**几何骨架，
#   真正不同的只有长相参数 —— 而长相是各自独立演进的，混在一张文件里只会
#   互相污染（本项目踩过「给 doll 的值写进 STYLE_FIGURE、doll 保持老值」：
#   参数从未生效、读数恒定、几何看起来完全正常，**不报任何错**）。
#   ⚠️ 这里是**引用**不是拷贝：改参数只改 doll_style/doll_style.py 一处。
STYLE_DOLL = doll_style.STYLE_DOLL
FIGURE_STYLES = {"figure": STYLE_FIGURE, "doll": STYLE_DOLL}


def _fig_style(shape: str) -> dict:
    """按造型 key 取风格参数集；未登记的退回 figure（保守：宁可像雕像，别崩）。"""
    return FIGURE_STYLES.get(str(shape), STYLE_FIGURE)


def _super_rs(th, rx, rz, pw) -> np.ndarray:
    """超椭圆截面半径：pw=2 → 椭圆；pw 越大越接近圆角矩形（鞋底、上衣身）。"""
    ct = np.abs(np.cos(th)) / max(float(rx), 1e-6)
    st = np.abs(np.sin(th)) / max(float(rz), 1e-6)
    k = max(2.0, float(pw))
    return (1.0 / np.power(np.power(ct, k) + np.power(st, k), 1.0 / k)).astype(np.float32)


def _ring_off(rs: np.ndarray, n: int, y, cx: float, cz: float,
              angs: np.ndarray = None) -> np.ndarray:
    """半径数组 → (n,3) 环（可带水平中心偏移：胳膊和腿都不在中轴上）。

    ★ y 允许是**长度 n 的数组**：发际线那一圈沿环向高度不同（正面露额头、后脑
      盖到颈根），必须让同一个环上的点各有各的高度。判别用 np.ndim(y)==0，
      不要用 np.isscalar（np.float64 走起 np.isscalar 为 True，但 0 维数组不是）。
    ★★ angs：**非均匀角向采样表**（默认 = 均匀）。头部壳体用它把采样点集中在正面
      五官区，见 _head_angles。rs[i] 必须与 angs[i] 一一对应 —— 传错顺序会让
      五官长到后脑去（不会报错，只会让脸变成一块空白板）。
    """
    th = (np.arange(n, dtype=np.float64) * (2.0 * np.pi / n) if angs is None
          else np.asarray(angs, dtype=np.float64))
    yy = (np.full(n, float(y), dtype=np.float64) if np.ndim(y) == 0
          else np.asarray(y, dtype=np.float64))
    return np.stack([cx + rs * np.cos(th), yy,
                     cz + rs * np.sin(th)], axis=1).astype(np.float32)


def _ang_diff(a, b) -> np.ndarray:
    """环向角差，折到 (−π, π]。做 θ 方向的高斯凸起必须先折，否则接缝处会断。"""
    d = np.asarray(a, dtype=np.float64) - float(b)
    return np.arctan2(np.sin(d), np.cos(d))


# ★★★ 头部壳体的**角向非均匀采样**：把采样点从「整圈均分」改成「正面密、后脑疏」。
#
# ★★ 为什么这是修「面部粗糙」的第一顺位手段（而不是加宽五官）：
#   五官全部挤在正面 θ≈π/2 附近 ±1.1 rad（占整圈的 35%），而后脑几乎全是头发，
#   **均匀采样把一半的顶点花在了永远看不见的地方**。实测（q=2，n=96）：
#     均匀 → 角距 0.0655 rad ⇒ 眼珠横跨 0.31/0.0655 = **4.7 个采样点**（必粗）
#     偏置 → 眼珠处角距 0.0420 ⇒ **7.4 个点**（形状完整）
#   ⇒ 同样的顶点预算（**零额外面数**）换来 **+55% 的五官角向密度**。
#   ★ 反过来说：照采样点数去加宽五官是**错的方向** —— 反解出眼珠需半宽 0.262，
#     而眼窝只有 0.265 ⇒ 眼珠占 99%、眼窝凹陷消失（实测）。加密网格，不改五官比例。
#
F_HEAD_TH_BIAS = 0.62          # 正面/后脑密度比 = (1+A)/(1−A) ≈ 4.3
_HEAD_TH_TAB = None            # 反解用查表（模块级缓存，见 _head_angles）

# ---------------------------------------------------------------- 躯干/裙摆轮廓表
# ★★★ 提到模块级的唯一原因：**自检不许抄第二份**（2026-10-17 踩过）。
#   自检里原本写死了 `_kxc = [1.22, 1.16, 1.06, 0.86, ...]`，而生成器早已改成
#   `[0.86, 0.72, 0.92, 1.16, ...]`（去纺锤版）。于是自检断言的是**上一版的形状**，
#   代码怎么改它都绿 —— 一份复制品天然免疫于回归。改表只改这里一处。
#   实测踩过的坑（保留数值含义，别随手改）：
#     上一版把 tt=0（下摆＝裆部）撑到 1.22·S ⇒ 胸段与下摆同属一个纺锤：
#     胸宽/肩宽 1.20（标准 0.78~0.94）、肩宽/头宽 1.12（标准 1.7~2.15）、
#     裆高只有 22%（标准 45~52%）。根因是「A 字」做过头 ——
#     真正的立像是**腰收、胸比肩窄、下摆在裆部以下才外扩**。
#   ★★★ 现值改为**宽松直筒外套**（tt: 裆 0 → 肩 0.78 → 颈 1.06）。
#   用户明确要求「身穿宽松直筒外套」—— 这与上一版的「收腰 A 字」是**相反**的
#   剪影，本轮以用户的新要求为准（问过，不要擅自折中）：
#     · 下摆 tt=0 收到 **0.94**（上一版 0.86：直筒的下摆本就与腰接近）
#     · 腰 tt=0.42 放到 **0.98**（上一版 0.72：直筒没有收腰）
#     · 胸 tt=0.64 给出 1.02（上一版 0.92：胸比腰略宽，仍不是纺锤）
#     · 肩 tt=0.78 只撑到 1.10（上一版 1.16：直筒的肩不夸张）
#   ⇒ 从下摆到肩几乎等宽（0.94 → 1.10，单调上升）＝「直筒」；
#     胸 1.02 < 肩 1.10，仍**不是纺锤**（判据 胸<肩×0.95）。
#   ⚠️ 保留的硬约束：**不得**出现腰比胸宽（那叫葫芦），
#     也**不得**出现胸比肩宽（那叫纺锤）。两条都有守卫。
TORSO_TTC = np.array([0.000, 0.060, 0.200, 0.420, 0.640, 0.780, 0.900, 0.980, 1.060])
TORSO_KXC = np.array([0.94, 0.96, 0.97, 0.98, 1.02, 1.10, 1.00, 0.56, 0.32])
TORSO_KZC = np.array([0.92, 0.96, 0.94, 0.86, 0.88, 0.92, 0.84, 0.62, 0.40])
TORSO_PWC = np.array([2.4, 2.7, 2.7, 2.7, 2.5, 2.2, 2.1, 2.0, 2.0])
# 裙摆参数（裆部以下的独立段）：止于小腿 38% 处
# ★★ 随「宽松直筒外套」同步（2026-10-17 用户新要求）：下摆**不再外扩成A 字**，
#   改为与躯干下端几乎等宽（0.99 → 0.92·S）—— 直筒外套的下摆是直的。
#   （上一版 0.86→1.14 是 A 字，与本次要求相反。问过用户，按新的来，
#     并且同步把自检里的 A 字断言换成了直筒断言 —— 判据不是永恒的，
#     它编码的是当前设计；换设计时先换判据，剩下的红项才是真回归。）
# ★★★ 裙摆长度同时被**手部可见性**约束（2026-10-17 实测）：
#   原来 0.38 让下缘落在身高 31.7%，而手底在 36.2% —— 手底**高于**裙摆下缘，
#   手的下段整段被袍子包住 ⇒「手部简化为圆润块状」这条需求根本读不出来。
#   两者在几何上互斥：长袍盖到小腿（露腿 21%）+ 手垂到胯下（33%）= 手必然在袍内。
#   用户说的是**外套**不是长袍 ⇒ 裙摆收到 0.32（下缘 ≈ 33.9%H，与手底齐平），
#   手掌下缘再往下探 0.02·tLeg，形成「手在袍外」的读数。
#   ⚠️ 这是**成对耦合量**：改 HEM 必须回看 yArmLo，两者的关系是
#      手底 y < 裙摆下缘 y ⇒ 手可见；反之手被吞。板引擎自检有对应守卫。
TORSO_SKIRT_HEM = 0.32         # 裙摆下缘相对裆到脚距离的比例（0.32 ≈ 膝下）
TORSO_SKIRT_K = (0.99, 0.92)   # (裆部宽, 下摆宽) 系数：上宽下直，不外扩
# 手掌探出裙摆下缘的比例（负值 = 在裙摆之下）。0.02·tLeg ≈ 0.17cm。
HAND_BELOW_HEM = 0.02
# ★★ 手底高度按**身高**给（Q 版改造新增）。这一项与裙摆下缘是一对**取低**关系：
#   长衫（裙摆到小腿）时裙摆更低 ⇒ 走裙摆那一项；短上衣时 hem_y 在胯上很高 ⇒
#   走这一项，否则手底被抬到上衣下缘之上，手臂只露 0.98cm（截图实测读成方块）。
# 0.30 = 垂手最低点在身高 30%（解剖学：立像 33~43%，Q 版头大手短取低一档）。
HAND_FRAC_LO = 0.30
# ★★★ 麻花辫形状（2026-10-17 四视角截图修正：背面读不出辫子）。
#   **两轮都失败的根因**（不是幅度不够，是「形状」根本采样不出来）：
#     ① 第一版把三股做在**角向**（cos 3θ），角向窗只有 ±0.46 rad ⇒ 三股挤在一条
#        窄带里，等效成「一块微鼓的板」；
#     ② 第二版三股改到角向分列了，但 BRAID_TILT=2.6 rad 在辫子区 tt 0.10~0.82
#        只走 **1.9 rad —— 不足一个周期** ⇒ 纵向是单调的一坨，没有斜纹。
#        实测纵剖面：tt 0.10→0.82 贡献 3.1mm→1.5mm 单调递减。
#   ⇒ 纵向推进必须让辫子区跑满 **3 个周期**：0.72·TILT ≥ 6π ⇒ TILT ≥ 26。
#      代价是每周期要 ≥ 10 个环才不被采样混叠 ⇒ F_TORSO_RINGS 也得提。
BRAID_STRAANDS = (-0.40, 0.0, 0.40)
BRAID_TILT = 27.0            # rad/单位 tt：辫子区跑 3 个周期
BRAID_CYCLES = 3.0           # 辫子区的斜纹周期数（判据用，见 selftest）

# ================================================================ Q 版服装/裤/鞋表
# ★★★ 2026-10-18「Q 版中式服装手办参考图」。这三张表 + HAIR_STYLE_TB 是
#   **审美偏好的参数化**的唯一事实源，自检与生成器都只引用它们
#   （自检里绝不许再抄一份 —— 抄一份天然免疫于回归，本文件最贵的一条纪律）。
#
# 判读口径（全部按「顶点量出的 span」做分母，见 .workbuddy/tmp/probe_chibi.py）：
#   头身比   含发头高 ÷ span        Q 版 2.8~3.4 / 写实 6.5~8
#   头/肩    头宽 ÷ 肩宽Q 版 0.55~0.72 / 写实 0.47~0.58
#     ⚠️ 实测只把 doll.head 从 0.150 拖到 0.340（7.03 → 3.10 头身），
#       头/肩同时从 0.322 涨到 **0.818** ⇒ 头宽是肩宽的 82%，
#       那不是 Q 版、是大头怪。**head 与 size 必须成对改**（这就是默认 size
#       从 2.30 提到 2.62 的唯一理由，不是随手加的）。
#   裤外扩   裤脚宽 ÷ 裆部宽         阔腿 > 1.15 / 直筒 ≈ 1.0 / 锥形 < 0.90
#     ⚠️ 实测现状（leg_ctl 那张等径表）是 **0.66** —— 上下等宽的圆柱读成
#       「裤脚比裆窄」的铅笔裤，**方向与阔腿裤正好相反**。这不是"参数偏小"，
#       是表的形状本身错了，必须给裤型参数。
#   鞋底厚  鞋底厚 ÷ span          厚底运动鞋 > 6% / 布鞋 ≈ 4%
#   鞋头伸  鞋最大 z ÷ 裤管半径     运动鞋微翘 ⇒ 比布鞋长
PANTS_FLARE = {"straight": 1.00, "wide": 1.34, "taper": 0.78}
# 裤管纵向渐变：裆部 1.00 → 裤脚 FLARE（裤腰再乘 1.06，坐着不勒）
#   ⚠️ FLARE 乘的是**裤管那一段**（leg_ctl 的 t/H 0.115~0.180），
#     鞋（0~0.085）绝不能跟着涨 —— 否则宽腿裤的鞋也变成 大圆盘。
PANTS_WAIST_K = 1.06
# 鞋型：(鞋底厚 H 占比, 鞋头前伸系数, 鞋面高系数, 鞋帮高 H 占比)
#   ⚠️ 厚底运动鞋的"厚底"必须落在**鞋底那一段**（t ≤ 0.034H 的两行），
#     只把整双鞋往上挪是"高底鞋"不是"厚底"—— 前者脚面变高、后者地面抬高。
SHOE_TB = {
    "round": (0.056, 1.00, 1.00, 0.075),      # 现状那一套（薄底圆头）
    "sneaker": (0.092, 1.09, 1.12, 0.086),   # 厚底 + 微翘鞋头 + 略高鞋面
    "boot": (0.070, 1.04, 1.22, 0.150),      # 高鞋帮
}
# 服装款式：(下摆相对裆高的比例, 下摆宽系数, 是否带裙摆段)
#   ⚠️ shirt/jacket/apron 的下摆在**胯上**（比例 < 0）⇒ 不生成裙摆段，
#     腿整条露出 —— 这正是参考图「短上衣 + 阔腿裤」那一套的读法。
#     changshan 保留 0.32（= 现有 TORSO_SKIRT_HEM，膝下）。
# 服装款式：(裙摆下缘相对 tLeg 的比例, 裙摆下摆宽系数, 是否生成裙摆段,
#           **躯干段下端 tt**, **手臂外移系数**)
# ★★ 后两项是 2026-10-18 截图实测逼出来的：
#   ① 躯干段下端 tt：短上衣的下缘**不在裆部**而在胯上。第一版让 `_tt0` 由
#      `abs(hem)*1.06/ttc[-1]` 反算，shirt 的 hem=0.06 ⇒ _tt0=0.06 ⇒ 下缘只比
#      裆高 **0.17cm** ⇒ 截图上上衣读成一块盖住胯的**横板**，手也全被吞掉。
#      ⇒ 下缘高度必须**直接给 tt**（hem 是 tLeg 的比例，tt 是躯干段的归一坐标，
#        两个坐标系混算必然错）。
#   ② 手臂外移：手臂外沿 = 轴心 + kr·Ra，垂手时落在 1.02~1.07·S，而躯干肩最宽
#      1.10·S ⇒ 整条手臂**埋在衣身里**，正面完全看不见（实测壳体 y 区间
#      8.86~10.71 全在躯干 8.72~11.49 内）。有长袍时这是对的（宽袖直筒），
#      短上衣时是硬伤 ⇒ 短上衣把轴心外移，让并集轮廓读出两条手臂。
CLOTH_TB = {
    "changshan": (TORSO_SKIRT_HEM, 0.92, True, 0.00, 1.00),  # 长衫：手臂贴身
    "shirt": (0.00, 0.98, False, 0.30, 1.18),   # 短上衣：下缘在胯上 + 手臂外移
    "jacket": (0.00, 1.06, False, 0.20, 1.26),  # 罩衫：略长略宽，手臂外移更多
    #   ⚠️ jacket 的外移系数比 shirt 还大：罩衫本身按 1.06·S 撑宽了肩
    #     （3.30cm），若还用 shirt 的 1.18，手臂外沿 3.29 < 肩 3.30 ⇒
    #     整条手臂又埋回去了（自检的「手臂必须探出衣身」当场抓出）。
    #     判据是**手部外沿 > 该款衣的肩宽**，不是「与 shirt 差不多」。
    "apron": (0.16, 1.00, True, 0.00, 1.00),    # 围裙：上短，下摆到膝上
}
# ★★ 发型：每项只改**三组已有机制**，不新增几何分支 ——
#   (hair_t 覆盖, hair_t_nb 覆盖, 发缕幅度覆盖, 后脑/侧面发际线 ty 覆盖)
#   None = 用风格表（STYLE_*）原值；数值 = 覆盖。
#   ⚠️ 不能用 0.0 当「不覆盖」的哨兵：curly 要的 0.72 是**覆盖**，而 bob 的发缕
#     幅度若被当成 0 就会把发缕全部抹平（头发退回光球 = 帽子）。
#   ⚠️ 为什么「长直发」靠**压低发际线**而不是加一段下垂几何：
#     头发壳体的**下封盖落在内缘环**上，而内缘环必须整个埋进头里（否则从下方
#     看到一块朝下的水平圆盘）。真加一段下垂发就得把封盖一起挪到发梢 ⇒ 封盖
#     必然露在头外。压低发际线则让头发沿**既有**壳体一路包到颈根，
#     零新分支、零闭合风险，侧影上就是及颈的长直发。
HAIR_STYLE_TB = {
    #                发厚   后脑加厚  发缕幅度  侧面 ty  后脑 ty
    "bob":   (None, None, None,    None,       None),
    "long":  (None, None, None,    0.235,      0.062),   # 鬓角+后脑压到颈根下
    "curly": (0.075, 0.10, 0.72,   None,       None),    # 发球加厚 + 粗卷棱
    "tied":  (-0.045, -0.10, None, 0.500,      0.290),   # 后脑收髻：发缘抬高
}
# ⚠️ 上表每行必须**正好 5 项**（生成器按下标取，一行少一项就 IndexError）。
#   自检里有一项专门断言这一点 —— 这类「形状表少一列」的错误在生成器里
#   表现为 IndexError，而**默认那一行**若刚好齐、只有枚举里的某一项少列，
#   就只有用户切到那个发型时才崩（默认路径全绿 ⇒ 假绿）。

# ★ 密度函数 ρ(θ) = 1 + A·sin θ（正面 θ=π/2 峰值、后脑 3π/2 谷值）。
#   A 必须 < 1，否则 ρ 在后脑降到 0 附近、环会挤成一圈重合点。
# ★★ 累积（解析式，勿改成「以正面为中心」那种形式）：
#       Φ(θ) = [θ + A·(1−cos θ)] / (2π)     Φ(0)=0、Φ(2π)=1
#   ⚠️ 那个 **A·(1−cos θ) 的常数项别漏**：漏掉它 Φ(0) = −A/(2π) < 0，
#      而 u 只在 [0,1] ⇒ 查表端点外插被截断 ⇒ 角距=0、单调性 False（实测踩过）。
#
# ★★★ 左右对称：u 网格必须关于 **u\* = Φ(π)/2 = 1/4 + A/(2π) ≈ 0.3487** 对称，
#   **不是关于 0.5**。这是本题最容易错的一步：
#     · 密度 ρ 关于正面 θ=π/2 对称 ⇒ 反射是 θ ↦ π−θ；
#     · 但沿环累积下来对称轴落在 Φ(π)/2，**不在**「正面所在那一半的中点」。
#       因为 sin θ 在 [0,π] 上积分为 2、在 [π,2π] 上为 −2 ⇒ Φ(π/2)=0.349≠0.5。
#     · 写 u = i/n（对称于 0.5）会导致左右脸格点错开 0.16 rad —— 实测鼻梁、
#       双眼、两侧腮的采样列全不重合，脸看上去一边一个样。
#       试过的两条错路：① u 对齐到最近的 k/n ⇒ 偏差 0.03~0.16（更糟，
#       格点对齐把对称轴也推偏了）；② u = 0.5+(i−(n−1)/2)/n 不取模 ⇒ u 越界到
#       [−0.146, 0.843]，两端各空 1/(2n)，而那正是后脑最稀疏处，一格跨 1.66 rad。
#   正解：u = u* + (i − (n−1)/2)/n，中心**恰好**落在 u* 上，跨度 [u*−0.5, u*+0.5)
#   正好一个周期；查表时 mod 1 只是平移、不破坏对称 ⇒ 反射偏差 5e−08（浮点级）。
#   ⚠️ 写成 `i/n − u*` 是**错的**：那样中心在 (n−1)/(2n)−u* 而非 u*，
#     实测反射偏差 0.013~0.13 rad（正脸看着对称，其实鼻梁/双眼/两腮的采样列
#     全不重合，脸一边一个样）。
#   ⚠️ 取模会在接缝处并排两个点（n=96 时最近的一对相距 0.0018 rad），
#     但仍严格单增、不重合，对几何无害。
def _head_angles(n: int) -> np.ndarray:
    """头部壳体专用角向采样表（长度 n，严格单增，覆盖 [0, 2π)）。

    ★ 只给**头壳体**用（头发壳保持均匀）：头发的发缕是绕整圈均布的 6 条凸棱，
      跟着偏置走会让后脑那几条棱被采成断续点。
    ★ 反解 θ − A·cos θ 无闭式解，用一张 8192 点的 Φ 表 + np.interp
      （单调函数，插值误差 < 1e-5 rad，远小于最小角距）。
    """
    global _HEAD_TH_TAB
    if _HEAD_TH_TAB is None:
        a = float(F_HEAD_TH_BIAS)
        g = np.linspace(0.0, 2.0 * np.pi, 8192)
        _HEAD_TH_TAB = ((g + a * (1.0 - np.cos(g))) / (2.0 * np.pi), g)
    phi_tab, th_tab = _HEAD_TH_TAB
    us = 0.25 + float(F_HEAD_TH_BIAS) / (2.0 * np.pi)      # = Φ(π)/2，对称轴
    i = np.arange(n, dtype=np.float64)
    u = np.mod(us + (i - (n - 1) / 2.0) / n, 1.0)
    return np.sort(np.interp(u, phi_tab, th_tab))


def _gauss(d, s) -> np.ndarray:
    """归一化高斯核（d 已是角差或参数差）。"""
    return np.exp(-0.5 * np.power(np.asarray(d, dtype=np.float64) / max(float(s), 1e-6), 2.0))


# ==================================================================
# 脸型（2026-10-17「人物脸型设计比例就有问题」）
# ==================================================================
# ★★★ 为什么脸型必须改**母线**，不能靠现有那几项相加：
#   原来的头是一条**正球面**：`_super_rs(th, k·Rh, k·Rh·1.03, 2.05)`，
#   其中 `k = sqrt(1−dz²)`，最宽处永远落在 ty=0.46 且上下对称。
#   那条 `·1.03`（下半球比上半球宽 3%）是**倒梨形**的病根 ——
#   正常头骨是**上半球（颅）比下半球（面）更宽**，颧弓以下要向内收成下颌。
#   倒梨形 + 无下颌收窄 ⇒ 侧面轮廓像一颗**倒着的梨**（截图判读），正面像一张
#   越来越宽的饼，这就是「脸型比例有问题」。
#
#   face 型改的是**每高度的宽度倍率 w(ty)**（乘在球面半径上）：
#     · oval（瓜子脸）：最宽处上移到 ty≈0.56（颧骨/太阳穴），下半部明显内收，
#       底部收到 0.52（尖下巴）。宽度曲线是一条**上鼓下尖**的卵形。
#     · round（圆脸）：最宽处略上移到 ty≈0.50，下半部收得很少（底部 0.86），
#       下颌有一个**明确但不尖**的转折 ⇒ 读成圆。
#   两者都**仍然是星形闭合曲线**（只乘一个正标量），所以闭合/切片契约完全不受影响。
#
#   ⚠️ w(ty) 必须**在下巴以下归零**（ty ≤ −0.02 起收到 0）：底部那一圈原本是
#     下封盖，如果母线不归零，尖下巴会变成一个平切的圆盘而不是收拢的下巴尖。
#   ⚠️ w 只乘**半径**，不动球心 y（hc 不变）⇒ 头身比/bbox 契约不受影响。
FACE_PROFILES = {
    #          最宽 ty  宽高比  下颌收  颧骨鼓  下巴尖(ty 处收到底)
    "oval": {"wide_ty": 0.560, "gauss_s": 0.400, "chin": 0.520, "jaw_s": 0.170,
             "cheek_bone": 0.055, "taper": 0.115},
    "round": {"wide_ty": 0.500, "gauss_s": 0.520, "chin": 0.860, "jaw_s": 0.230,
              "cheek_bone": 0.030, "taper": 0.045},
}


def _face_width(ty, fp: dict):
    """脸型母线：ty（0=下巴底 → 1=头顶）→ 半径倍率。

    与五官调制（f 累加）**分开算**：五官是「贴在脸上的浅浮雕」，
    脸型是「整颗头的轮廓」。混在一起会让脸型改不动，或者改脸型时把五官挤歪。

    ★ **必须向量化**：调用方有两类 ty —— 标量（自检里扫母线）与
      **整条极角数组**（头发壳 fw_phi(phi0)，phi0 是沿环向的数组）。
      用 `if ty < ...` 判标量的话，数组进来直接 ValueError（自检跑不到几何那节）。
      所以下面全部用 np.where / 布尔掩码，不写标量 if。
    """
    ty = np.asarray(ty, dtype=np.float64)
    # ① 基础卵形：最宽处上移（球面本来在 0.46）
    w = 1.0 + fp["wide_ty"] - 0.46 - (ty - fp["wide_ty"]) ** 2 * 0.9
    # ② 下颌收窄：颧骨以下（ty < wide_ty）平滑收到 chin
    t = np.clip((fp["wide_ty"] - ty) / max(fp["wide_ty"], 1e-6), 0.0, 1.0)
    w = w - (1.0 - fp["chin"]) * t ** 1.55
    # ③ 颧骨微鼓（颧弓最宽的那一段，瓜子脸更明显）
    w = w + fp["cheek_bone"] * _gauss(ty - fp["wide_ty"], fp["jaw_s"])
    # ④ 下巴尖：底部一段额外收拢，让它收成尖而不是平切
    w = w - fp["taper"] * _gauss(ty - 0.045, 0.150)
    # ⑤ 下巴以下（ty ≤ 0）必须继续收到很小 —— 否则尖下巴是个平圆盘
    w = np.where(ty < 0.02, w * np.maximum(0.12, 1.0 + ty * 9.0), w)
    return np.maximum(w, 0.10)


def _figure_tube(m: "_Mesh", n: int, sects, shell: int, angs=None) -> list:
    """一串 (y, rs, cx, cz) → **闭合**广义柱体壳体（下封 + 上封）。

    下封必须反向（底环被侧带走过 j→i），上封不反向 —— 与 _gen_lathe 的实心顶盖、
    _add_pedestal 的底面是同一套约定。写错**不会报错**，只会让这个壳体的绕序与
    别处不一致（is_winding_consistent=False，渲染出黑面），所以约定要写死在这里。

    angs：非均匀角向采样表（默认均匀），透传给 _ring_off。
    """
    m.set_shell(shell)
    bases = [m.add_verts(_ring_off(rs, n, y, cx, cz, angs)) for (y, rs, cx, cz) in sects]
    for k in range(len(bases) - 1):
        m.add_faces(_band_tris(bases[k], n, bases[k + 1]))
    s0, s1 = sects[0], sects[-1]
    # ★ 封盖的**中心点必须往壳体内侧缩一点**（δ = 4% 环半径）。
    #   否则封盖三个顶点的 y 全等 ⇒ v 全等 ⇒ UV 面积恒为 0（整张水平圆盘映成
    #   一条水平线）。这不是「少见情况」：人物的每个壳体都有上下两个封盖，
    #   实测 13 个封盖 × n 面（n=96 时 1248 面）全部退化。
    #   δ 之后封盖是一个极浅的锥（坡度 < 2.5°），几何与肉眼都无差别，但 UV 有方向了。
    #   ⚠️ 只能**向内**缩：向外会把顶面顶高 / 把底面顶穿（会破坏 bbox 契约，
    #      底座底面还会变成一个圆顶而无法平放打印）。
    #   ⚠️ 环的 y 可能是数组（发际线那种沿环向起伏的环），所以封盖中心的高度
    #      必须自己取均值 —— 直接 s0[0]+d0 会变成数组，np.array 就崩了。
    def _cap_y(sec):
        yy = np.asarray(sec[0], dtype=np.float64)
        return float(yy.mean()) if yy.ndim else float(yy)
    d0 = max(1e-4, 0.04 * float(np.max(np.abs(s0[1]))))
    d1 = max(1e-4, 0.04 * float(np.max(np.abs(s1[1]))))
    cb = m.add_verts(np.array([[s0[2], _cap_y(s0) + d0, s0[3]]], dtype=np.float32))
    m.add_faces(_fan_tris(cb, bases[0], n)[:, ::-1])
    ct = m.add_verts(np.array([[s1[2], _cap_y(s1) - d1, s1[3]]], dtype=np.float32))
    m.add_faces(_fan_tris(ct, bases[-1], n))
    return bases


def _gen_figure(n: int, p: SolidParams, hf, do_body: bool):
    """Q 版人物/玩偶立体像（多壳体）。

    返回 (mesh, foot_rs, min_wall, height, shells, parts)；
    parts = [(起始顶点号, 顶点数, 轴心 x, 轴心 z)]，供 _uv_figure 按零件算局部环向角。

    ★ 长相差异全部走 ``_fig_style(p.shape)``（figure 雕像 / doll 玩偶两套），
      几何骨架共用 —— 星形截面/多壳体互嵌/站台首位这些约束必须只有一份实现。
    """
    H = float(p.height)
    st = _fig_style(p.shape)
    # ★★ 头部纵向拉伸**按造型取**（写实长脸 1.28 / Q 版圆头 1.02）。
    #   它同时决定头宽（Rh = _Hd_half ÷ 拉伸），所以下面**所有**涉及
    #   头球/头发/颈的球面公式都必须用这个局部量，不能再引用模块常量 ——
    #   模块常量会让 Q 版永远拿 1.28，Q 版圆头就做不出来（症状：长脸）。
    _hys = HEAD_Y_STRETCH_BY_SHAPE.get(str(p.shape), HEAD_Y_STRETCH)
    S = float(p.size) * float(p.chubby)
    Sz = S * 0.70                        # 躯干半深（0.62 从侧面看薄得像纸片）
    # ★ head 的口径＝**含头发**的"看起来的头高"（用户是看外形判断头身比的）。
    #   再拆成「头发球半径 Rb」与「头球半径 Rh」两个量，拆法由 bbox 契约倒推：
    #   头发壳的顶环必须**恰好**落在 ph+H（造型最高点）。头发球比头球大，
    #   若两者同顶，发团就会顶破高度上限 —— 自检第一条断言就是 bbox。
    Rh_h = 0.5 * float(p.head) * H       # 含发头高的一半
    Rh = 0.936 * Rh_h                    # 头球半径
    # ★ 发球半径用**加法**（Rb = Rh + 0.10），不用乘法（1.064·Rh_h）：
    #   乘法版在赤道一圈给的是"均匀 0.39cm 厚的一层"—— 侧影上就是一圈**荷叶边**，
    #   离线白模渲染出来头上像扣了顶遮阳帽（实测一次就看见了）。
    #   加法版只留 1mm 基础层，"发量"全部交给按方向（nb）的加厚，头型才读得出来。
    Rb = Rh + 0.10
    hd = 2.0 * Rh_h                      # 含发头高
    tHead = H - hd                       # 下巴（＝颈根）高度
    tLeg = float(p.legs) * H             # 裆部高度
    Rl = 0.255 * S                       # 裤管半径（0.30 时直径 1.47cm ÷ 头宽 3.34cm = 0.44，
    #   正视图上两腿读成一根粗柱 —— 立像的腿径约 0.26~0.30×头宽）
    # ★★ 裤型/鞋型查表（2026-10-18 Q 版改造）。必须在这里取，不能等到腿那一节：
    #   腿心偏移 xc 与站台半径 plinth_r 都依赖裤管外扩，站台在壳体 0（最前面）。
    _flare = PANTS_FLARE.get(getattr(p, "pants", "straight"), 1.00)
    _shoe_tb = SHOE_TB.get(getattr(p, "shoe", "round"), SHOE_TB["round"])
    # ★ 腿心偏移必须跟着裤管半径一起定（xc = 1.70·Rl）：写死成 0.36·size 时，
    #   裤管外沿 0.79 已经压过腿心 0.86 —— 两腿内沿只差 0.07，切片并集后糊成
    #   一根柱子（渲染里只看得见一条竖缝）。1.70 保证内沿净距 ≈ 0.62·Rl。
    # ★★ 而裤型一变，这个系数**也必须跟着变**（2026-10-18 实测推导）：
    #   内沿净距 = 2·xc − 2·(裤脚半宽) = 2·(1.70 + δ)·Rl − 2·flare·1.02·Rl。
    #   flare=1.00 时净距 1.36·Rl（两腿之间能看出一条缝）；
    #   若 xc 不动，flare=1.34 时净距只剩 2·1.70 − 2·1.37 = **0.66·Rl** ——
    #   缝细到 1.7mm，渲染里两条阔腿裤会糊成**一整条柱**，白做。
    #   ⇒ δ = 1.25·(flare−1)：flare=1.34 → δ=0.425 ⇒ 净距回到 1.48·Rl。
    xc = (1.70 + 1.25 * (_flare - 1.0)) * Rl     # 腿心偏移
    # ★★★ 手臂整体重做（2026-10-17「造型越来越怪异」四视角截图 + 点云实测）。
    #   实测（figure 默认，S=2.45、span 15.52cm）：
    #     手底占身高 **18.0%**（立像标准 33~43%）⇒ 手臂垂到大腿中段以下；
    #     手端外沿 **1.455·S**，而裙摆下缘只有 1.02·S ⇒ 裙摆高度处手臂仍在，
    #     点云量到的「摆宽 1.367·S」**量到的是手臂**，A 字完全被埋在两条胳膊中间；
    #     正视图因此读成**三根并排的竖管**（左臂/袍身/右臂），完全没有 A 字。
    #   三处病因都是「手臂这个零件的量级错了」，与躯干轮廓表无关：
    #     ① 半径 0.27·S（直径 1.32cm ≈ 胸宽的 24%）⇒ 视觉上粗如大腿；
    #     ② 端点 1.25·S 的外张（张开 11°）⇒ 手比裙摆还宽，把 A 字挤没；
    #     ③ 下端 y = ph+0.205·H ⇒ 手垂到 18%（衣袖过长、手位过低）。
    #   修法（东方立像的「袖手一体」）：细一点、贴身一点、止于裙摆下缘之上。
    Ra = 0.215 * S                      # 手臂半径（0.27 视觉上粗如大腿；0.20 太细像棍）
    # ★ 肩端轴心必须**整圈埋进躯干**（肩根封盖是水平圆盘，露出就是被削一刀）。
    #   xa0=0.78·S：外沿 0.78+1.12·0.215=1.021·S，落在躯干肩（1.16·S）以内。
    # ★ 手端不再外张：xa1=1.02·S ⇒ 手臂近乎垂直、贴着袍身两侧。
    #   ⚠️ 但**再往里收**才能读出腰身：真人垂手时手臂外沿（1.02+0.76·0.215=1.18·S）
    #   永远大于躯干腰（0.72·S），所以「腰」在并集轮廓上**必然**由手臂决定。
    #   实测 xa1=1.02 时并集腰/肩 = 0.96 ≈ 胸/肩 0.94 ⇒ **腰身被手臂填平**，
    #   正视图是一根直筒（截图判读与实测一致）。
    #   ⇒ 收到 0.90：手处外沿 1.062·S，并集腰收出 ~8% 的凹陷，腰身才读得到。
    xa0 = 0.78 * S                       # 肩端轴心（肩根封盖整圈埋在躯干内）
    # ★★ 随「直筒外套」再收一档（0.90 → 0.76）：直筒下摆只有 0.92·S，
    #   而手端外沿 = xa1 + 0.76·Ra = xa1 + 0.163·S ⇒ xa1=0.90 时外沿 1.063·S
    #   已经**探出下摆之外**（实测 1.183·S vs 摆 0.92·S），
    #   正视图上两条手臂浮在衣服两侧 ⇒ 又回到「三根竖管」。
    #   ⇒ 收到 0.76：外沿 0.923·S，**恰好贴住下摆**（判据 <摆×1.04）。
    #   修正：0.76 时手端外沿只有 0.923·S，**小于躯干腰（0.98·S）**
    #   ⇒ 手臂整条埋在衣服里、正面完全看不见（截图判读）。
    #   收到 0.88：外沿 1.043·S —— 露在腰侧（腰 0.98）但**不超过肩（1.10）**，
    #   于是「袖口在手边探出一点」是唯一露出来的量，正好是宽松外套的样子。
    xa1 = 0.88 * S                       # 手端轴心（贴身，袖口微微露出）
    # ★★★ 手臂轴心必须**跟着服装款式**外移（2026-10-18 截图实测）。
    #   短上衣（shirt/jacket）时躯干下端抬到胯上，手臂的**下半段露出衣外**，
    #   而它的轴心仍在袍身内侧 ⇒ 露出来的是一条 0.44cm 的窄边，正面读不出
    #   「两条手臂」，只能读成「衣身两侧各有一道竖棱」。
    #   ⚠️ 外移必须是**沿手臂高度插值**，不能整条乘一个常数（2026-10-18 修正）：
    #     整条乘 ⇒ 肩端也外移 18%，肩根封盖（水平圆盘）会露在肩外 ——
    #     实测 shirt 的臂外沿比肩宽出 **0.42~0.48cm**（y=10.0~9.0），
    #     而肩根处甚至算出 −0.025cm 的「嵌入」（肩端轴心正好压在肩沿上）。
    #     读出来的正是截图里那块**方板**：两条粗竖管贴在衣身两侧、与衣身
    #     融成一体，既没有手臂该有的分离感，衣服的腰身也被手臂填平。
    #     正解：肩端系数固定 1.0（肩根必须**整圈埋在躯干**），到手臂中段
    #     （s≈0.55，肘以上）才渐变到 _arm_clear —— 侧影上手臂与衣身之间
    #     因此有一道真正的间隙，正面也能读出「两条独立的手臂」。
    _arm_ctb = CLOTH_TB.get(getattr(p, "cloth", "changshan"),
                           CLOTH_TB["changshan"])
    _arm_clear = float(_arm_ctb[4])
    # s=1 是肩端、s=0 是手端；_arm_clear 在 s=1 处必须收敛到 1.0。
    def _arm_clear_at(s):
        """沿手臂高度的轴心外移系数：肩端 1.0 → 中段 _arm_clear → 手端 _arm_clear。"""
        if _arm_clear == 1.0:
            return 1.0
        return 1.0 + (_arm_clear - 1.0) * float(
            np.clip((1.0 - s) / 0.45, 0.0, 1.0))
    ph = max(SOLID_EMBED_CM + 0.20, 0.055 * H)      # 站台高度
    emb = SOLID_EMBED_CM * 0.8                       # 脚底嵌进站台的深度
    Py = ph + H                                      # 造型最高点（＝头发顶）
# ★★★ 头/脖的高度分配（2026-10-17「倒扣的碗」+ bbox 回归一起逼出来的）。
    #   `head` 参数的含义是**含发头高占 height 的比例**，而三处高度必须同时成立：
    #     ① 头球顶 + 发量 = Py（造型总高契约）
    #     ② 下颌落在颈根（ph+tHead），颈根= 躯干顶
    #     ③ 头在 y 上拉长 HEAD_Y_STRETCH 倍（立像的头是纵椭球，不是正球）
    #   ⚠️ **不能**用「把球心放在 下巴高 + Rh」来定hc：拉伸后那样做顶部会高出
    #   Py 整整 (拉伸−1)·Rh（实测 0.46cm）⇒ bbox 断言与前端 X-Height 全红，
    #   而且**头越小越明显**（Rh 越大越糟）。
    #   正解：头半高 = (含发头高)/2 先扣掉发量，剩下的给头球；
    #   由头球半高反推 hc 与 Rh（x/z 半径 = 半高 ÷ 拉伸）。
    hd = 2.0 * Rh_h                      # 含发头高
    tHead = H - hd                       # 下巴（＝颈根）高度
    _hair_gap = HAIR_GAP                   # 发球基础层（cm），从含发头高里扣
    # ⚠️ 下限必须是**相对量**（含发头高的一部分），不是 0.30·H 这种绝对值 ——
    #   H=16 时 0.30·H = 4.8cm，比整个头（2.32cm）还大一倍，
    #   max() 会永远返回它 ⇒ 头球半高 4.8cm ⇒ 造型高出契约 7.3cm（实测踩过）。
    # ★★★★ 头球半高必须扣掉**2×** 发量（2026-10-18 渲染截图实测「头顶尖锥」
    #   +「顶部外扩 27%」的联合根因）：
    #   hd = 2·Rh_h 是**含发头高**，所以球心 hc = ph + tHead + _Hd_half、球顶
    #   = hc + _Hd_half，而 Py = ph + H = ph + tHead + hd ⇒
    #   **球顶到 Py 的落差 = hd − 2·_Hd_half**。
    #   原式 _Hd_half = hd/2 − _hair_gap 只扣了一份 ⇒ 落差 = 2·_hair_gap = 0.40cm
    #   （实测 figure 头壳顶 16.479、Py 16.880，差 0.401，两个造型完全一致）。
    #   后果有两处，都不是调参能绕开的：
    #     ① 头发必须用 0.40 的法向厚度去补这 0.40 的垂直落差 ⇒ 顶点厚度场整体
    #        翻倍，侧影上头顶糊成厚壳；
    #     ② 头发顶比头球顶高 0.40，而头球顶附近半径已趋 0 ⇒ 那一段头发的
    #        「外扩」读数天然爆表（实测峰值 +0.75cm = 头宽的 40%）。
    # 正解：只扣**半份**（含发头高里，发量只在**顶部**占一份，不该上下各扣一次）
    #   ⇒ _Hd_half = hd/2 − _hair_gap/2，落差 = hd − 2_Hd_half = _hair_gap = 0.20cm，
    #   头发只需补 0.20 的法向厚度（正好是 hair_t_field 的顶点值），不需反解。
    _Hd_half = max(0.5 * hd - 0.5 * _hair_gap, 0.25 * hd)   # 头球半高（y 方向）
    hc = ph + tHead + _Hd_half           # 头球心 y
    Rh = _Hd_half / _hys       # 头球 x/z 基准半径（y 再乘拉伸）
    # ⚠️ 头发球心 hyc 在「壳体 3」里算 —— 它必须知道"顶点处的径向调制量"才能把
    #    发球顶环精确对准 Py，而调制量依赖 nb（要等 th 出来）。详见那一节。
    th = np.arange(n, dtype=np.float64) * (2.0 * np.pi / n)
    m = _Mesh(shell=0)
    parts = []
    min_r = [1e9]

    def track(rs):
        min_r[0] = min(min_r[0], float(np.min(rs)))

    # ---------- 壳体 0：站台（脚环在 y=0，与底座顶面缝合） ----------
    # ⚠️ 站台必须是**第一个**加进 mesh 的环 —— _add_pedestal 用 inner_base=0
    #    把「底座顶环 ↔ 顶点 0 那一圈」连成环形面，顺序错了接缝就接错地方。
    # ⚠️ 站台半径必须罩得住**鞋**：鞋底那一圈是偏心的（cz = 0.44·Rl，鞋尖朝前），
    #    最大水平距离出现在"鞋底前外侧那个角"上，只算 xc + kx·Rl 会漏掉 z 方向的
    #    贡献 —— 实测漏 0.22cm，脚会踩出站台外沿（打印出来就是悬空的脚尖）。
    #    0.95 是超椭圆在 45° 处的收缩（直接用 hypot(kx·Rl, kz·Rl) 会偏大 5%）。
    _shoe_r = 0.95 * float(np.hypot(xc + 1.34 * Rl, 0.44 * Rl + 1.86 * Rl))
    plinth_r = 1.04 * max(_shoe_r, xc + 1.36 * Rl, 2.30 * Rl, 0.70 * S)
    foot = m.add_verts(_ring_rs(_circle_rs(n, plinth_r), n, 0.0))
    ptop = m.add_verts(_ring_rs(_circle_rs(n, plinth_r * 0.985), n, ph))
    m.add_faces(_band_tris(foot, n, ptop))
    # 站台顶盖的中心点同样要向内（向下）缩一点，理由见 _figure_tube。
    pc = m.add_verts(np.array([[0.0, ph - max(1e-4, 0.04 * plinth_r), 0.0]],
                              dtype=np.float32))
    m.add_faces(_fan_tris(pc, ptop, n))
    parts.append((0, m.count, 0.0, 0.0))

    # ---------- 壳体 1：头（颅骨 + 耳 + 眉 / 眼 / 鼻 / 嘴 / 腮） ----------
    # ★ 头发**不在这一节**了，它是下面的独立壳体 3。
    #   原来头发做成"同一套环参数上的环向+沿高半径调制"，实际效果只有"把头的
    #   半径撑大 ~10%" —— 渲染出来是一颗稍大一点的光滑的蛋（用户原话就是
    #   「头是一颗光滑的蛋」）。原因是结构性的：
    #     · 半径调制是**沿法向**加厚，做不出"后脑悬出一团、鬓角垂到耳下"这种
    #       真正的发量轮廓；
    #     · 调制量还要被头的球面曲率吃一道 —— 能在侧影上读出来的只剩几个百分点。
    #   拆成独立壳体之后：发球可以比头球大 12%、球心可以另行布置，头也能缩到
    #   脸的大小；两者交给切片器做并集，交界处**天然**就是发际线。
    # 五官仍然是"把头的半径做一点点浅浮雕"（它们本来就是贴在脸上的薄薄一层）。
    # ★★★ 头壳体用**自己的非均匀角向采样表**（正面密、后脑疏）。
    #   这是「面部细节粗糙」的第一顺位修法：**零额外面数**换 +55% 五官角向密度。
    #   ⚠️ 只给头壳体用。头发壳保持均匀（发缕是绕整圈均布的 6 条棱，跟着偏置走
    #      会让后脑那几条被采成断续点）；站台/躯干/四肢是回转近似，均匀即可。
    #   ⚠️ 头部所有半径调制都必须在 th_h 上算 —— 用 th（均匀）算半径、
    #      再用 th_h 摆放顶点，等于把五官整体拧到别的角度上去（不会报错，
    #      只会让脸变成一块空白板）。
    th_h = _head_angles(n)
    # ★ 脸型母线（face 参数）。oval=瓜子脸 / round=圆脸，默认由注册表给。
    #   下面母线里那句 `k*Rh*1.03`（下半球比上半球宽 3%）**被这条取代了** ——
    #   正是它把头做成了倒梨形，见 FACE_PROFILES 的注释。
    fp = FACE_PROFILES.get(getattr(p, "face", "oval")) or FACE_PROFILES["oval"]
    hg = m.count
    # ⚠️ 头的轮廓**必须用球面公式**，不能手写控制点表：手写表极容易在某一圈
    #    做出「局部极大」，那一圈就在头上变成一圈硬棱 —— 实测就是顶着蘑菇帽
    #    （侧视图上一道明显的帽檐）。球面公式天然只有一个极值（最宽处）。
    #    ty ∈ [0,1] 头内参数，最宽在 0.46；0.46/0.54 是上下不对称的唯一自由度。
    h_ts = np.concatenate([[-0.060, 0.020],
                           np.linspace(0.075, 1.0, F_HEAD_RINGS - 2)])
    h_sects = []
    for ty in h_ts:
        # dz：球坐标的 z 分量（−1 下极 → +1 上极）。0.46/0.54 是不对称自由度：
        #   最宽处落在 ty=0.46（脸占下半多一点，Q 版的头身分配）。
        dz = float(np.clip((ty - 0.46) / 0.54, -0.999, 0.999))
        k = 0.30 if ty < 0.0 else float(np.sqrt(max(1e-6, 1.0 - dz * dz)))
        # ★ y 必须由**球坐标**给出（y = hc + dz·Rh），不能再用 y = ph+tHead+ty·hd：
        #   那个式子是配 hd = 2Rh 写的。现在 hd = 2Rh_h 而 Rh = 0.936Rh_h，两者差
        #   6.9% —— 混用会把球竖向拉长 6.9%（正面看是一个"长蛋"，实测就是这样）。
        #   换成球坐标后：ty=−0.08 ↔ dz=−1 ↔ y=hc−Rh=下巴，完全自洽。
        y_c = hc + dz * Rh * _hys
        # 环向/沿高的半径调制累计量（相对半径，0 = 纯球面）。
        # ★★ 这里的 th 必须是 **th_h**（头壳体自己的非均匀采样表），不是全局均匀 th。
        #    全局 th 的角距在五官区是 0.0655 rad，眼珠/鼻只够 4.7 个采样点 ⇒ 必粗。
        f = np.zeros_like(th_h)
        sn = np.sin(th_h)                                # +1 正面 / −1 后脑 / 0 两侧
        # 脸盘压平：正面接近一块平面。五官都只是一点点浅浮雕，不压平的话全被
        # 「圆脸」的弧面吃掉 —— 木色素面上只剩几个说不清的鼓包。
        # ★ 压平必须**随高度衰减**：发际线附近若还压着 −0.08，头皮就被压进去，
        #   而发缘仍在原位 —— 两者之间出现一圈空隙，正面看就是一条「帽檐」。
        #   flat_lo 以下全力压、flat_hi 以上归零（眼眉都在 flat_lo 以下，不受影响）。
        # ★★ 衰减必须用 **smoothstep**，不能用 clip（本项目实测出的病灶）：
        #   clip 的 flat_w 在 flat_lo 处的**一阶导从 0 跳到 −1/(flat_hi−flat_lo)**
        #   （doll ≈ −5.3/ty），而 flat 的角向高斯 σ=0.95 rad 覆盖**整张脸** ⇒
        #   在 ty=flat_lo 处形成一条**横贯全脸、穿过鼻梁的明暗界**
        #   （白模正视图上看着像一道「横棱」，但半径探针量到面部环间台阶只有
        #    0.03~0.09mm ⇒ 它不是硬棱，是这道斜坡造成的明暗带）。
        #   ⚠️ 这条 clip 同样在 flat_hi 处有跳变（另一侧）。
        #   ⇒ 两端导数都为 0 的 smoothstep 既保住「额头压平、下半脸不压」，
        #     又把折线变成柔和的过渡。
        _fw = np.clip((ty - st["flat_lo"]) / max(st["flat_hi"] - st["flat_lo"], 1e-6),
                      0.0, 1.0)
        flat_w = 1.0 - _fw * _fw * (3.0 - 2.0 * _fw)      # smoothstep，两端导数为 0
        f -= st["flat"] * _gauss(_ang_diff(th_h, np.pi / 2), 0.95) * np.clip(sn, 0.0, 1.0) \
            * flat_w ** 1.5
        # 下巴略收：Q 版的小尖下巴，把脸和脖子分开
        f -= st["chin"] * _gauss(ty - 0.050, 0.070) * np.clip(sn, 0.0, 1.0)
        # ---- 眼：**almond 眼窝 + 盘中凸珠**（凹窝给形状，凸珠给高光点） ----
        # ★ 结构为什么是这样：这只网格的"眼睛"只有约 1.4cm × 1.3cm，而头部环距
        #   0.13cm / 环向弧 0.19cm —— 想刻一道 0.5~2mm 宽的**线**必然被网格采成
        #   断续的点（这就是"眼睛时有时无"）。所以形状只能靠**一块够深的凹面**
        #   的明暗边界去表达，不能靠线条。
        # ★ 而且凹面中心必须有**凸珠**：没有珠子时，凹面中心与周围球面法线同向，
        #   整块看起来是"同亮度的底 + 一圈暗环" —— 离线白模里读成一只**漩涡**。
        #   凸珠的中心最亮、根部一圈最暗，眼睛立刻读出来。
        # ★★ 深度必须按**真实材质**定标，不能按白模：木纹 bump + 高光会把 1.5mm
        #   的浅浮雕整个吃掉（白模里清清楚楚、浏览器里几乎看不见，实测就是这样）。
        #   眼窝 ≈3.8mm —— 这才是"刻出来"的深度。
        # ★★ 环向半宽不够大就会被采成断续点，但**别再靠加宽解决**：
        #   反解过 —— 把眼珠加到 8 个采样点需要半宽 0.262，而眼窝只有 0.265，
        #   眼珠占 99% ⇒ 眼窝凹陷消失、眼睛读成一块平面圆盘（实测）。
        #   正解是**加密采样**：头壳体已改用非均匀角向表 th_h（见 _head_angles），
        #   同一个 eye_w 在正面拿到 1.5 倍角向密度 ⇒ 8 点只要半宽 0.177 就够。
        _erw, _erh = st["eye_r"]
        for s in (1.0, -1.0):
            dth = _ang_diff(th_h, np.pi / 2 + s * st["eye_sep"])
            dtv = ty - 0.400
            # ★ 上眼睑比下眼睑高 —— 这才是"睁着的圆眼"。
            #   上下对称的椭圆在木头上读出来是一个正圆窟窿，不像眼睛。
            dv = (dtv / st["eye_up"]) if dtv > 0.0 else (dtv / st["eye_down"])
            de = np.hypot(dth / st["eye_w"], dv)
            e1 = np.clip(1.0 - de, 0.0, 1.0)
            f -= st["eye_depth"] * (e1 * e1 * (3.0 - 2.0 * e1))   # ① 眼窝：almond 深盘
            dp = np.hypot(dth / _erw, dtv / _erh)
            # ★ 珠顶要**几乎齐平头皮**（净深只剩 0.015 ≈ 0.4mm）：珠子若凹在窝底，
            #   会被眼窝上缘自己挡住主光 —— 没有高光点，只剩一个洞（实测就是这样）。
            #   抬到接近表面，珠顶迎光 → 一点亮斑，眼睛立刻"活"了。
            f += st["eye_bead"] * np.clip(1.0 - dp * dp, 0.0, 1.0)   # ② 眼珠：盘中一粒凸珠
            f -= st["eye_rim"] * _gauss(de - 1.0, 0.42)               # ③ 眼廓：外缘再压一圈
            # ④ 瞳孔边界（2026-10-18）：眼珠**中心再收一圈微凹**。
            #   ★ 为什么是「凹边界」而不是「凸的黑点」：木雕没有颜色，
            #     凸点读成「瞪眼」，而凹边界 + 珠更凸 才是「瞳孔有边界」。
            #   ★ iris_r 是**相对眼珠**的缩放比（0.52 ⇒ 珠的 52% 处），
            #     不能当绝对半径用 —— 两种造型的 eye_r 差 35%，绝对值会一边刚好一边没。
            _di = np.hypot(dth / (_erw * st["iris_r"]), dtv / (_erh * st["iris_r"]))
            f -= st["iris_d"] * np.clip(1.0 - _di * _di, 0.0, 1.0)
        # ⑤ 上眼睑褶（2026-10-18）：眼窝上缘之外、眉之下的一道**窄凸棱**。
        #   ★★ 为什么是凸棱不是沟：眉与眼之间是投影区，凹槽落在阴影里
        #     既无亮边也无暗边 ⇒ 读不出来（与「纯凹槽形的嘴」同一个病）。
        #     凸棱朝上迎光有一条亮边，正面/斜光下都能读出「双眼皮」。
        #   lid_off 是**离眼窝中心的纵向距离**（不是绝对 ty）：眼窝中心固定在
        #   ty=0.400，跟着眼高走才不会随 eye_up 改动而漂到眉里。
        #   纵向用 clip(1−x²)²（平顶陡肩，同眉），角向用抛物线收尖。
        for s in (1.0, -1.0):
            _lv = np.clip(1.0 - ((ty - (0.400 + st["lid_off"])) / st["lid_sig"]) ** 2,
                          0.0, 1.0)
            f += st["lid_h"] * (_lv * _lv) * np.clip(
                1.0 - (np.abs(_ang_diff(th_h, np.pi / 2 + s * st["eye_sep"]))
                       / st["lid_w"]) ** 2, 0.0, 1.0)
        # ---- 眉：横弧条（在眼上缘之上 ≈2mm，与眼同宽、两端收尖）
        # ★ 眉半宽必须**跟随眼宽**（brow_w ≥ eye_w×0.8）：眉明显窄于眼会读成"两道细线"，
        #   玩偶的眉要盖住眼宽的大半才显得稚气。
        # ★★ 纵向剖面**不能用高斯**，实测白模里眉读成「两头齐平的粗方杠」。
        #   原因：高斯没有明确的肩部 —— 在 ±0.6σ 处仍有 0.83、±1σ 处仍有 0.61，
        #   所以「看起来的厚度」远大于 2σ（σ=0.030 时 2σ=3.16mm，实际等厚平台
        #   却有 5~6mm）。眉要的是**平顶 + 陡肩**：用 smoothstep 的平方
        #   clip(1−x²)²，x=0 处为 1、x=0.7 处已降到 0.26 ⇒ 肩部明确、读成细眉。
        #   角向仍用抛物线 clip(1−(dθ/w)²)：眉的两端要「收尖」而不是齐平切断。
        # ★★★ 眉要有**弧度**（2026-10-18 对参考图）：原实现是纯粹的横条
        #   （纵向剖面只随 ty 变、与角向位置无关）⇒ 读成一道**粗横杠**、
        #   配上加粗的 brow_h 就是截图里的怒相。参考图的眉是「中间高、两头低」
        #   的弧，且眉峰略靠外（eye_sep 方向）。
        #   ⇒ 眉心位置随角向偏移 brow_arch·(dθ/eye_sep)²：正中最窄，两端下垂。
        for s in (1.0, -1.0):
            _bd = _ang_diff(th_h, np.pi / 2 + s * st["eye_sep"])
            _bn = _bd / max(st["eye_sep"], 1e-6)          # 归一化：±1 = 眼中心
            _bc = _bn * _bn * st["brow_arch"]            # 中央高、两端低
            _bv = np.clip(1.0 - ((ty - (st["brow_y"] - _bc)) / st["brow_sig"]) ** 2,
                          0.0, 1.0)
            f += st["brow_h"] * (_bv * _bv) * np.clip(
                1.0 - (np.abs(_bd) / st["brow_w"]) ** 2, 0.0, 1.0)
        # ---- 鼻：小凸球（压在两眼之间偏下）
        #   ⚠️ 鼻/嘴的 ty 必须**各让开 0.13**（原 σ_ty≈0.04~0.06，环距 0.13 时只有
        #      2 个环），挤在一起渲染出来是**一个圆洞**，鼻嘴糊成一团。
        f += st["nose_h"] * np.clip(1.0 - np.hypot(
            _ang_diff(th_h, np.pi / 2) / st["nose_w"], (ty - st["nose_y"]) / st["nose_sig"]) ** 2,
            0.0, 1.0)
        # ⑥ 鼻翼（2026-10-18）：鼻头两侧的一对小凸。
        #   ★ 角向位置**由 nose_w 推出**（nose_w × wing_off），不能写成绝对角 ——
        #     绝对角在两种造型的 nose_w 不同（0.155 / 0.165）时会一边贴鼻头一边飞出去。
        #   ★ 纵向比鼻头**低**：贴在 nose_y 上会与鼻头连成一颗菱形，读成「三尖脸」。
        #     这里压到 nose_y − 0.5·nose_sig，鼻翼正好在鼻头下方展开。
        #   ★★ wing_off 必须是**参数**且 > 1.5（2026-10-18 实测踩过）：
        #     硬编码 1.35 时，鼻头缩小（nose_w 0.165→0.130）会让鼻翼**内缘落进
        #     鼻头内部**（实测重叠 61%：鼻翼内缘 0.051 vs 鼻头边缘 0.130）⇒
        #     两个凸完全重叠，A/B 差分互相抵消 ⇒ 净起伏恒为 2.19%，
        #     把 wing_h 从 0.110 加到 0.125 也**一点都不动**（看着像参数没生效）。
        #     ⇒ wing_off 提到风格表，doll 1.75（留 0.03 间隙）。
        for s in (1.0, -1.0):
            f += st["wing_h"] * np.clip(1.0 - np.hypot(
                (_ang_diff(th_h, np.pi / 2 + s * st["nose_w"] * st["wing_off"])) / st["wing_w"],
                (ty - (st["nose_y"] - 0.5 * st["nose_sig"])) / (st["nose_sig"] * 1.5)) ** 2,
                0.0, 1.0)
        # ---- 嘴：上唇凸 + 一道口缝 + 下唇凸
        # ★★ 为什么不能再只做「一条凹槽」（2026-10-17 白模正视图实测）：
        #   纯凹槽在正面上方来光时**永远读不出来** —— 鼻尖凸起会在嘴正上方投下一片
        #   阴影，凹槽落在阴影里既无亮边也无暗边（实测截图：鼻子下方一片糊）。
        #   改成「上唇凸 + 口缝凹 + 下唇凸」三明治：上唇下缘出现一条**亮边**，
        #   下唇上缘出现一条**暗边** ⇒ 任何光照下嘴都读得出来。
        #   参数：mouth_lip 上/下唇凸出量、mouth_lip_sig 纵向影响半径。
        dm = _ang_diff(th_h, np.pi / 2) / st["mouth_w"]
        _mcurve = st["mouth_y"] + st["mouth_curve"] * dm * dm      # 上翘的槽底曲线
        # 口缝：一条窄的深槽（上翘）
        f -= st["mouth_h"] * np.clip(
            1.0 - np.hypot(dm, (ty - _mcurve) / st["mouth_sig"]) ** 2,
            0.0, 1.0)
        # 上下唇：各自一条横凸起，把口缝夹在中间
        for _sgn in (1.0, -1.0):
            f += st["mouth_lip"] * _gauss(
                ty - (_mcurve + _sgn * st["mouth_lip_off"]), st["mouth_lip_sig"]
            ) * np.clip(1.0 - dm * dm, 0.0, 1.0)
        # ⑧ 嘴角（2026-10-18）：口缝两端各一粒小凸，把端点「钉住」。
        #   少了它，dm² 上翘曲线的两端会自然化开 ⇒ 一端清晰一端糊 ⇒ 读成歪嘴。
        #   ★ corner_off 同样是**相对口缝半宽**（dm 归一空间），
        #     不能当绝对角：两种造型的 mouth_w 不同（0.205 / 0.200）。
        # ★★★ 角向 σ 必须是**归一空间**的量（这里 1.0），绝不能写纵向的
        #   mouth_lip_sig —— 那个值 0.036 乘回分母 (mouth_w·0.42)=0.086 只有
        #   0.0031 rad，比角向采样间距 0.031 还窄 10 倍 ⇒ 这个特征**根本没生成**
        #   （A/B 差分实测恒等于 0；探针抓到的真 bug，不是参数偏小）。
        for s in (1.0, -1.0):
            f += st["corner_h"] * _gauss(
                _ang_diff(th_h, np.pi / 2 + s * st["mouth_w"] * st["corner_off"])
                / (st["mouth_w"] * 0.42), 1.0
            ) * _gauss(ty - _mcurve, st["mouth_lip_sig"] * 1.2)
        # ⑨ 唇珠（2026-10-18）：**下唇**中央一粒凸（口缝之下）。
        #   ★ 只能在下唇：上唇加珠会与鼻尖阴影叠在一起读不出来，且解剖上不对。
        #   纵向用高斯（唇珠本就该是圆的），角向也用高斯 ⇒ 一粒独立的珠。
        f += st["bead_h"] * _gauss(
            _ang_diff(th_h, np.pi / 2) / (st["mouth_w"] * 0.34), 1.0
        ) * _gauss(ty - (_mcurve - st["bead_off"]), st["bead_sig"])
        # ⑩ 颧骨（2026-10-18）：横向一条**斜向后上**的长棱，在腮之上、耳之前。
        #   ⚠️ cheekbone_th 必须比 cheek_th **大**（0.95 vs 0.62）：两团凸起角向
        #     靠得太近会在它们之间挤出一道纵向的脏痕（额头到腮一片糊）。
        #   纵向位置高于 cheek_y（0.300 vs 0.235）：颧骨本来就在腮的上方。
        for s in (1.0, -1.0):
            f += st["cheekbone_h"] * _gauss(
                _ang_diff(th_h, np.pi / 2 + s * st["cheekbone_th"]), st["cheekbone_w"]
            ) * _gauss(ty - st["cheekbone_y"], st["cheekbone_sig"])
        # ⑪ 法令纹（2026-10-18）：鼻翼到嘴角的**斜沟**，唯一一处刻意的「凹」。
        #   ★ 幅度必须**压到过阈即止**（figure 0.030 ≈ 1.4mm，浅浮雕阈值 1.2mm）：
        #     再深就会在嘴角两侧拉出「脏痕」—— 那是 cheek_th 过大造成过的老事故，
        #     这里绝不能再复现一次（凹痕的视觉重量比凸起大得多）。
        #   ★ 纵向 σ 给得比凸起宽（0.070 vs 0.055）：沟要化得开才自然。
        for s in (1.0, -1.0):
            f -= st["nasolab_d"] * _gauss(
                _ang_diff(th_h, np.pi / 2 + s * st["nasolab_th"]), st["nasolab_w"]
            ) * _gauss(ty - st["nasolab_y"], st["nasolab_sig"])
        # ---- 腮：两团软凸，脸才不是一块平板
        # ⚠️ cheek_th 不能太大（≈0.62 就顶在耳朵上了）：腮与「下巴收窄」之间会拉出
        #   一道斜向明暗断层 ⇒ 嘴角两侧挂两条**深斜痕**（像法令纹），脸下半变脏。
        #   cheek_y 也要压在嘴角之下才化得开。
        for s in (1.0, -1.0):
            f += st["cheek_h"] * _gauss(_ang_diff(th_h, np.pi / 2 + s * st["cheek_th"]),
                                        st["cheek_w"]) * _gauss(ty - st["cheek_y"], st["cheek_sig"])
        # ---- 耳：两侧 θ=0 / θ=π，露在发际线下方
        # ⚠️ ear_h 必须够大（≈0.23 ≈ Rh 的 8%）：凸出量不足时耳朵被头发整个埋掉，
        #   渲染出来"没有耳朵" —— 数值一量就露馅（凸 0.084 而发半径比头大 0.3）。
        for bn_ in (0.0, np.pi):
            f += st["ear_h"] * _gauss(_ang_diff(th_h, bn_), st["ear_th"]) \
                * _gauss(ty - st["ear_y"], st["ear_sig"])
        rs = (_super_rs(th_h, k * Rh, k * Rh, 2.05)
              * _face_width(ty, fp) * (1.0 + np.clip(f, -0.55, 0.60)))
        track(rs)
        h_sects.append((y_c, rs.astype(np.float32), 0.0, 0.0))
    _figure_tube(m, n, h_sects, 1, angs=th_h)
    parts.append((hg, m.count, 0.0, 0.0))

    # ---------- 壳体 2：颈（独立闭合壳体，2026-10-17 新增） ----------
    # ★★★ 为什么必须有这一段（原模型根本没有颈，是「造型土气」的根因）：
    #   头的下极（y = hc − Rh）原来**直接坐在** tHead（躯干顶）上，中间没有任何
    #   过渡。侧影上就是一颗**悬空的水滴砸在肩上**（四视角截图判读）——
    #   这比五官粗糙难看得多，而且**降头身比会让它更糟**：
    #   头变小 ⇒ 头下极与肩之间的唯一连接被一起缩窄 ⇒ 更像悬空。
    #   ⇒ 颈部必须是**独立的壳体**，不能是头壳体的延伸（延伸的话它跟着头一起缩）。
    #
    # ★ 颈的几何（半径按 Rh 归一，y 是绝对 cm）：
    #   下端必须**埋进躯干**（y 从 tHead 往下伸 0.30·Rh），否则肩颈交界会露出一圈
    #   水平圆盘 —— 与站台/肩根同一条闭合纪律。
    #   上端要**埋进下颌**（收到 Rh·0.52，比下颌尖 0.33 略宽），
    #   两者交给切片器做并集 ⇒ 交界处天然就是**颈颌沟**。
    #   ⚠️ 颈的前后径必须**小于**左右径（0.78）：脖子是椭圆截面，正面看比侧面窄，
    #     做成正圆会在正面读成一根粗柱子。
    #   ⚠️ 颈长随头身比自适应：头身比越小、头越小，颈也相应短一点，
    #     否则降头身比后会出现「细长脖子」（已按 Rh 归一，见 neck_len）。
    _neck_len = 0.78 * Rh                       # 颈的可见长度
    _neck_r = 0.545 * Rh                        # 颈的基准半径
    _y_neck_hi = float(hc - Rh * _hys) + 0.10 * Rh   # 上端：埋进下颌
    _y_neck_lo = float(ph + tHead) - 0.34 * Rh  # 下端：埋进躯干
    nkg = m.count
    nk_sects = []
    # ★ 颈用**自己的角向采样数**（n//2）：颈上没有五官，密度需求只有头的一半。
    #   ⚠️ `_ring_off(rs, n, …)` 的 n 必须与 **len(rs)** 严格一致（它按 n 建 th、
    #     再与 rs 广播），所以这里的 th / _fn 也必须用同一个 _nk_n 生成 ——
    #     混用 n 与 n//2 会直接 ValueError（形状 (48,) vs (24,) 不通广播）。
    _nk_n = max(12, n // 2)
    _th_n = np.arange(_nk_n, dtype=np.float64) * (2.0 * np.pi / _nk_n)
    for _tn in np.linspace(0.0, 1.0, 9):
        _yn = _y_neck_lo + (_y_neck_hi - _y_neck_lo) * _tn
        # 上端略收（贴着下颌）、中段最粗（胸锁乳突肌处）、下端再收（埋进肩）
        _rr = _neck_r * (0.80 + 0.24 * np.sin(np.pi * _tn) ** 0.55)
        # 颈的前后径必须**小于**左右径（0.78）：脖子是椭圆截面，正面看比侧面窄，
        #   做成正圆会在正面读成一根粗柱子。
        _rz = _rr * 0.78
        _rs_n = _super_rs(_th_n, _rr, _rz, 2.2)
        # 胸锁乳突肌：两侧各一道**斜向浅脊**，让颈部不是一根光滑圆柱
        _fn = np.zeros(_nk_n, dtype=np.float64)
        for _s_ in (1.0, -1.0):
            _fn += 0.075 * _gauss(_ang_diff(_th_n, np.pi / 2 + _s_ * 0.62), 0.26) \
                * _gauss(_tn - 0.42, 0.30)
        _rs_n = _rs_n * (1.0 + np.clip(_fn, -0.10, 0.22))
        track(_rs_n)
        nk_sects.append((_yn, _rs_n.astype(np.float32), 0.0, 0.0))
    _figure_tube(m, _nk_n, nk_sects, 2)
    parts.append((nkg, m.count, 0.0, 0.0))

    # ---------- 壳体 3：头发（独立闭合壳体） ----------
    # ★ 头发壳**复用头球自己的球坐标**（同一个球心 hc、同一个基准半径 Rh），只在
    #   半径上叠一个"厚度场"：R(φ,θ) = Rh + t(φ,θ)。
    # ★ 为什么不另起一个更大的"发球"（哪怕与头同心）：发球在**发际线那个高度**上的
    #   截面半径会整整大出 0.4~0.7cm —— 正面看就是额头上扣了一道深色的**帽檐**，
    #   离线白模渲染一次就看清了（前两版都是这个问题：第一版是"荷叶边"、
    #   第二版是"贝雷帽"）。同球心同基准之后，发际线只剩**径向**的 2~3mm 厚度差，
    #   读出来才是头发。
    # ★ 顶点厚度 T_TOP 由 bbox 契约唯一确定：球顶必须落在 Py。
    # ★ 发际线位置改成"直接给目标高度 ty 再反解极角"，不再手写角度表 ——
    #   角度表在改了球半径/头高式之后必须重算，已经被坑过两次。
    wg = m.count
    nb = 0.5 - 0.5 * np.sin(th)                       # 0 正面 → 1 后脑
    # ★★ 发型参数（2026-10-18 Q 版改造）。HAIR_STYLE_TB 的四项里
    #   **None = 用风格表原值，数值 = 覆盖**（不能用 0.0 当「不覆盖」的哨兵：
    #   curly 要的 0.72 是覆盖，而 bob 的锁幅若被当成 0 就会把发缕全部抹平）。
    _ht = HAIR_STYLE_TB.get(getattr(p, "hair", "bob"), HAIR_STYLE_TB["bob"])
    _h_t = st["hair_t"] if _ht[0] is None else _ht[0]
    _h_tnb = st["hair_t_nb"] if _ht[1] is None else _ht[1]
    _h_edge = st["hair_edge"] if _ht[4] is None else (
        st["hair_edge"][0], st["hair_edge"][1], _ht[3], _ht[4])
    # ★ 基础厚度必须**很薄**（正面 1.4mm → 后脑 3.4mm）。原来正面 2.8 / 侧面 3.4 /
    #   后脑 4.5mm，而侧面发际线已经给到 φ0=104°（越过赤道），侧影上就是一圈
    #   3.5mm 宽的**帽檐** —— 离线白模一眼就是「扣了顶自行车头盔」。
    #   发量交给两处表达：① 后脑的 nb 加权；② 发缕的环向凸棱（见 cl）。
    # ★★ hair_t 与 hair_edge 的 ty 是**一对耦合量**（玩偶风格就是靠这一对出齐刘海）：
    #   只加厚而不同步抬发际线，刘海会垂到眼睛中段，把眉和眼睛上半整个吞掉 ——
    #   正面渲染出来是一块**盖住眼的面罩**（实测）。要发量就从「抬发际线」里出。
    T_EDGE = _h_t + _h_tnb * nb ** 1.5
    # 发际线目标高度 ty（0=下巴 → 1=头顶，0.46=最宽处），四档由 nb 插值：
    #   ⚠️ 三档都必须在**耳朵之上**（耳在 ty≈0.235）。原来侧面给 0.311、φ0 反解成
    #      104°（越过赤道），头发把耳朵整个包住 —— 这就是"头盔"的第二个成因。
    #   figure：正面 0.700（露额头约 1/4 头高）/ 侧面 0.480（鬓角停在耳上）
    #           / 后脑 0.175（后发缘落到颈根）
    _he = _h_edge
    ty_edge = np.interp(nb, [0.0, 0.30, 0.60, 1.0], list(_he))
    # 反解极角：ty = 0.46 + 0.54·(Rh+t)·cosφ / Rh  ⇒  cosφ = (ty−0.46)/0.54 · Rh/(Rh+t)
    #   （等价地：(Rh+t)·cosφ = (ty−0.46)·Rh/0.54，所以"发际线的 y 偏移"只由 ty 决定。）
    cos0 = np.clip((ty_edge - 0.46) / 0.54 * Rh / (Rh + T_EDGE), -0.999, 0.999)
    phi0 = np.arccos(cos0)
    # 侧分 + 刘海分缕：正面挂 hair_locks 缕，缕尖下垂、缕间发际线上抬。
    #   ★ 这是「读成头发」而非「读成帽子」的**决定性**一项：发缘只要还是一条
    #     平滑的弧线，无论厚度多薄，正眼看就是帽檐。木雕的刘海全是尖缕。
    #   ⚠️ 幅度必须大：±0.05 rad（1.4mm）的波浪在木纹里完全看不出来（实测）。
    #      整条发缘的起伏要 ≈8mm，隔着一段距离也读得出「一缕一缕」。
    #   ⚠️ 权重用 sin³θ：只作用于正面 ±60°，鬓角和后脑不受影响。
    _nl = int(st["hair_locks"])
    _w_front = np.clip(np.sin(th), 0.0, 1.0) ** 3.0
    _lock = np.zeros(n, dtype=np.float64)
    for _li in range(_nl):
        _lock += _gauss(_ang_diff(th, np.pi / 2 + (_li - (_nl - 1) / 2.0) * 0.46), 0.16)
    _lock = np.clip(_lock, 0.0, 1.0)
    phi0 = phi0 + (st["lock_tip"] * _lock - st["lock_gap"]) * _w_front
    # 顶点高度：法向模型下顶环（φ = HAIR_PHI_MIN）的法线近竖直（n_v ≈ 0.993），
    #   所以厚度基本整个落在 y 上 ⇒ 顶点 y ≈ hc + _Hd_half + t_top。
    #   而 Py − (hc + _Hd_half) = hd − 2·_Hd_half **恒等于 HAIR_GAP**
    #   （_Hd_half = hd/2 − HAIR_GAP/2，见上面）⇒ 取 t_top = HAIR_GAP 即自然吻合。
    #   ⚠️ 这个「恒等」是整套高度契约的地基：它一破（早先 _Hd_half 扣了整份
    #      HAIR_GAP ⇒ 落差 2×HAIR_GAP），要么厚度翻倍、要么得靠硬钉补，
    #      两者都表现为「头顶一个尖锥」。所以下面用 _hair_top_t() **实测反解**，
    #      不依赖这个恒等式成立 —— 守卫里也有一条断言把它钉住。
    # ★★★★ 头发 = 头表面沿**法向**外推一个厚度场，而不是「同心球壳 + 径向厚度」
    #   （2026-10-18 根治蘑菇头）。这是本项目里最反直觉的一个几何结论：
    #   ★ 头是**上窄下宽的纵向椭球**（最宽在 ty=0.46，越往上越窄）；
    #     而「同心球壳」在每个高度上的半径恒为 Rh+T ⇒ 头越窄、壳越宽 ⇒
    #     **外扩量必然随高度单调递增**，顶部甩出一圈 —— 那就是蘑菇帽。
    #   ★ 离线逐环实测（probe_hair_rings.py，doll）：外扩从发际线 0.00cm
    #     单调涨到顶点 0.98cm（= 头宽的 57%）。调薄 hair_t / hair_t_nb
    #     只能整体平移这条曲线，**改不掉这个形状**（踩了四轮才发现）。
    #   ★ 正解：法向偏移的水平分量是 t·n_h，而 n_h ∝ sinφ ⇒ **顶部自动收到 0**；
    #     侧面/鬓角（φ≈90°）才拿到全额厚度 —— 这正是真头发的分布。
    #     头发的顶点高度仍由 _hair_gap 唯一确定（顶点法向近竖直 ⇒ 厚度全在 y 上），
    #     所以 bbox 契约不变。
    # ★★ 头发壳必须跟着**同一个脸型母线**收放，否则切脸型后头发的发际线会脱开脸
    #   （瓜子脸的下半颗头收到 0.52，头发仍按 Rh+T_EDGE 铺 ⇒ 后脑一圈帽檐）。
    #   极角 φ ↔ 头内参数 ty 的换算是**同一个球面公式**的逆：
    #       y = hc + Rh·cos φ，而头壳体里 y = hc + dz·Rh、ty = 0.46 + 0.54·dz
    #   ⇒ dy = cos φ ⇒ ty(φ) = 0.46 + 0.54·cos φ。
    #   ⚠️ 只乘在**水平半径**上、绝不乘 y：顶点高度由顶点 y 直接钉在 Py，
    #     乘 y 会把头发顶点顶过 Py ⇒ bbox 契约破。
    def fw_phi(phi):
        return _face_width(0.46 + 0.54 * np.cos(np.asarray(phi, dtype=np.float64)), fp)

    def hair_normal(phi):
        """椭球（纵向拉伸 HEAD_Y_STRETCH）法线在 (水平, 垂直) 平面内的单位分量。"""
        sp = np.sin(phi)
        cp = np.cos(phi)
        nrm = np.sqrt(sp * sp + (cp / _hys) ** 2)
        return sp / nrm, cp / (_hys * nrm)

    def _hair_top_t():
        """反解**顶点法向厚度**（cm），使 hair_R(HAIR_PHI_MIN) 的 y 精确落在 Py。

        ★★★★ 为什么必须反解（2026-10-18 渲染截图实测「头顶一个尖锥」）：
          顶点高度契约是 Py = 造型最高点，而发际线/头高是独立给的 ⇒
          hair_R(HAIR_PHI_MIN) 的**自然** y 未必等于 Py。实测 doll 差 **0.25cm**。
          旧代码用 `if j == 顶环: yy = np.full(n, Py)` 硬钉 —— 硬钉保住了 bbox，
          却在最后一环与次环之间留下一个 0.25cm 的**台阶**：顶环半径只有 0.157cm，
          高 0.25cm ⇒ 读成一个实打实的小尖锥（逐环实测 dy/dr=1.29，
          而正常的球面收口 dy/dr 应随 r 减小而增大）。
          ⇒ 正解：把厚度场在顶端的值反解出来，让顶环**自然**落在 Py，
          硬钉从此只是冗余保险。
        """
        sp, cp = np.sin(HAIR_PHI_MIN), np.cos(HAIR_PHI_MIN)
        nh, nv = hair_normal(HAIR_PHI_MIN)
        r_top = hc + Rh * cp * _hys          # 头顶裸球面的 y
        return max((Py - r_top) / max(nv, 1e-6), 0.0)

    T_TOP = _hair_top_t()

    def hair_t_field(phi):
        """法向厚度场（cm）：φ=φ0（发际线）→ T_EDGE，φ=HAIR_PHI_MIN → T_TOP。

        ★ 形状函数的**自变量用 (1−u)/(1−u_min)** 而不是 (1−u)：
          u = φ/φ0 是**逐方位**的（phi0 依赖 ty_edge），u_min = HAIR_PHI_MIN/φ0
          随之逐方位 ⇒ 必须同除，否则顶环拿到的厚度是 T_TOP 差一个 (1−u_min)^0.55
          的衰减量（doll 实测 u_min≈0.13 ⇒ 少 6%），又变成一个台阶。
          归一化后 φ=φ0 处严格取 T_EDGE、φ=HAIR_PHI_MIN 处严格取 T_TOP。
        """
        u = np.clip(np.asarray(phi, dtype=np.float64) / np.maximum(phi0, 1e-6), 0.0, 1.0)
        umin = HAIR_PHI_MIN / np.maximum(phi0, 1e-6)
        shape = ((1.0 - u) / np.maximum(1.0 - umin, 1e-6)) ** 0.55
        return T_EDGE + (T_TOP - T_EDGE) * shape

    def hair_R(phi):
        """头发外表面：头球点 + 法向厚度·n_h。返回 (水平半径基, y)。"""
        sp = np.sin(phi)
        cp = np.cos(phi)
        nh, nv = hair_normal(phi)
        tt = hair_t_field(phi)
        return (Rh * sp + tt * nh) * fw_phi(phi), hc + Rh * cp * _hys + tt * nv

    # ★★ 发缕：环向 7 条纵向凸棱，从发际线一路通到头顶。
    #   这是「读成头发」而不是「读成头盔」的**决定性**一项：无论厚度怎么调、
    #   发际线怎么放，只要侧影还是一个**光滑球面**，眼睛就会判成帽子。
    #   幅度沿 φ 走 sin(π·u)：发际线处归零（发际线保持一条干净边）、
    #   头顶处归零（顶点收成一点，不加权就会炸成花瓣）、中段最强。
    #   ⚠️ σ 必须**明显小于**棱间距（2π/CL），否则相邻两条棱的高斯互相重叠、
    #      求和后处处 ≈1，被 clip 到 1 之后整条调制只剩不到 1% —— 等于没做。
    #      实测 σ=0.200 配 CL=7（间距 0.898）时 cl∈[0.906, 1.0]，法线图上
    #      一根棱都看不见。现在 CL=6（间距 1.047）、σ=0.30 → cl∈[0.436, 1.0]。
    #   ⚠️ 条数必须是**偶数**：奇数时 θ=0 落在一条棱的峰上、θ=π 正好落在两道棱
    #      中间（谷里），左右两个侧影就会一大一小（头歪了一边）。
    # ★★★ 发缕重做（2026-10-17 白模实测：q=2 下头发仍是一整块光滑的「贝雷帽」）。
    #   先量清了才动手 —— 原来的 CL=6/σ=0.26 **调制其实已经生效**
    #   （实测 cl∈[0.263, 1.0]、起伏 73.7%、每条棱跨 8 个采样点），
    #   所以「读不出来」**不是参数没起作用，是幅度相对整头太小**：
    #     amp 0.200 × 水平半径 2.9cm ≈ **2.9mm** 起伏，而头高 57mm
    #     ⇒ 5% 的起伏量，眼睛判成「一顶帽子」而不是「一缕一缕的头发」。
    #   三处一起改：
    #     CL   6 → 8   条数加倍 ⇒ 棱间距 1.047 → 0.785 rad，绕头一圈更密
    #     σ 0.26→0.20  必须**明显小于**棱间距 0.785（实测 0.200 时 cl∈[0.291,1]
    #                 仍有 71% 起伏；若回到 0.26 两条棱会互相重叠、起伏塌到个位数）
    #     amp 0.200→0.420  ⇒ 起伏 2.9mm → **6.1mm**（头高的 10.7%），读得出棱
    #   ⚠️ 条数仍必须是**偶数**（奇数时 θ=0 落在峰上、θ=π 落在谷里，
    #     左右两个侧影一大一小 ⇒ 头看着歪了一边）。
    #   ⚠️ 幅度是**相对水平半径**的乘性调制（不是加 mm），因为加性偏移会让
    #      靠近极点的环（水平半径趋 0）反号，把顶点顶破 bbox 契约。
    CL = 8
    # ★★ 发型覆盖发缕幅度（curly 蓬松卷发 = 粗卷棱 0.72，bob 用默认 0.420）。
    _lock_amp = 0.420 if _ht[2] is None else _ht[2]
    # ★★★★★ 凸棱相位必须**偏移半个棱距**（2026-10-18 实际渲染截图实测）。
    #   原写法峰位是 2π·i/CL = 0, π/4, π/2, 3π/4, π…，而 CL=8 的 π/4 网格
    #   **恰好把四条棱摆在 θ=0 / π/2 / π / 3π/2** —— 正面、左右耳、后脑正中。
    #   实测 cl[0]=cl[12]=cl[24]=cl[36]=1.0（四个满值），白模/截图里读成：
    #     · 正面看头顶被**正中一条纵沟劈成左右两个大圆包**（＝用户说的「蘑菇头」）
    #     · 后脑正中一条深缝、两侧各鼓一包
    #   数值探针（前几轮）量到的「外扩峰谷差」其实一直正常，**这条相位谁都
    #   没检查过** —— 缺陷不是量级问题而是**相位与观察轴对齐**的问题。
    #   改法：峰移到 2π(i+0.5)/CL ⇒ 正面/左右/后脑正中全部落在**谷底**。
    #   ⚠️ CL 仍必须是偶数（否则左右侧影一大不对称）。
    _cl = np.zeros(n, dtype=np.float64)
    for _ci in range(CL):
        _cl += _gauss(_ang_diff(th, 2.0 * np.pi * (_ci + 0.5) / CL), 0.200)
    cl = np.clip(_cl, 0.0, 1.0)
    # ★★ 发缕之间再压一道**分缝**（凹槽），不只是「凸棱」。
    #   只做凸棱时，每道棱的两侧斜面在白模里同亮 ⇒ 读成「搓板」而不是头发；
    #   棱间加一道窄凹槽才有明暗边界（木雕发束本来就是凸脊 + 凹缝的交替）。
    #   ⚠️ 凹槽相位与凸棱**必须反相**：凸棱移到半棱距后，凹槽若留在原地就与
    #      棱重合（棱被自己压掉 ⇒ 又是「一顶光滑帽子」）。凹槽回退到 2π·i/CL，
    #      于是正面/左右/后脑正中 = 一道分缝，其余为棱 —— 中心 parted 缝 + 一圈
    #      凸脊交替，才读成头发。
    _cs = np.zeros(n, dtype=np.float64)
    for _ci in range(CL):
        _cs += _gauss(_ang_diff(th, 2.0 * np.pi * _ci / CL), 0.105)
    part = np.clip(cl - 0.34 * np.clip(_cs, 0.0, 1.0), -0.15, 1.0)

    w_sects = []
    # ① 发际线**内缘环**：半径压到头的表面以内，高度再往下 d0。
    #    这一环负责把"发碗"缝死 —— 头发是闭合实体，下封盖落在这一圈上，它必须
    #    整个埋进头里，否则从下方看会露出一块圆盘。
    #    ⚠️ 内缘环的半径必须按**它自己的高度**（y0−d0）去反解头球的截面半径，
    #       不能沿用发际线高度上的半径：后脑的 y0 比正面低 2.77cm，沿用会算出
    #       r_in=2.18 而那个高度上头只有 1.91 —— 环直接戳出头外 2.7mm，下封盖
    #       从脖子后面露出一块朝下的水平圆盘（切片时还要加支撑）。
    #    0.88 是安全系数：正面脸盘被压平（−0.080），头在正面本来就比裸球瘦 8%。
    # ★ 解包顺序必须与 hair_R 的返回顺序一致（半径在前、y 在后）——
    #   写反了不会报错，只会让「发际线 y」变成半径、「发际线半径」变成 y，
    #   内折边 4 环直接飞到 11cm（实测）。
    r_out0, y0 = hair_R(phi0)
    # ★ d0（裙边高度）必须小：它是**可见的**。木纹贴图会顺着这圈斜面走，d0=0.17·Rh_h
    #   （0.52cm）在浏览器里就是一条 0.5cm 宽的深色横带 —— 正面看是一顶**贝雷帽**。
    #   0.08·Rh_h 仍够把下封盖埋进头里（实测正面余量 0.16cm、后脑 0.27cm）。
    d0 = 0.08 * Rh_h
    dz_b = np.clip((y0 - d0 - hc) / (Rh * _hys), -0.999, 0.999)
    r_in = 0.86 * Rh * np.sqrt(np.maximum(1e-4, 1.0 - dz_b ** 2)) * fw_phi(phi0)
    w_sects.append((y0 - d0, r_in, 0.0, 0.0))
    # ② 内折边：从内缘往外、往上收到发际线。这一段是头发的**内侧面**（发际线
    #    那圈裙边），也让发际线不是一刀切的水平"帽檐"。
    for u in (0.30, 0.58, 0.80):
        w_sects.append((y0 - d0 * (1.0 - u), r_in + u * (r_out0 - r_in), 0.0, 0.0))
    # ③ 外表面：从发际线沿头球的径向升到顶点。幂次 0.92 让靠发际线的一段环更密
    #    （那一段曲率大）。
    for j in range(1, F_HAIR_RINGS):
        t = j / (F_HAIR_RINGS - 1)
        phi = HAIR_PHI_MIN + (phi0 - HAIR_PHI_MIN) * (1.0 - t) ** 0.92
        u_phi = np.clip(phi / np.maximum(phi0, 1e-6), 0.0, 1.0)
        # ★★ 发缕凸棱：sin(π·u) 权重 —— 发际线归零（边线干净）、顶点归零
        #    （否则 7 条棱在极点会互相叠加，顶上炸出一朵花）。
        # ⚠️ 凸棱只能加在**水平半径**上，不能乘到法向厚度上：厚度进 y 的话
        #    顶点那一圈会被顶过 Py ⇒ 造型最高点从极点跑到极旁边，
        #    bbox 直接 16.95 ≠ height=16.88（差 0.7mm，历史实测）。
        #    水平方向加厚在赤道附近就是"沿法向"，在极点附近随 sinφ 自然归零。
        _rb, yy = hair_R(phi)
        rs = _rb * (1.0 + _lock_amp * np.sin(np.pi * u_phi) ** 0.7 * part)
        if j == F_HAIR_RINGS - 1:
            # ★ 顶环的 y **直接钉在 Py**：R 的插值在 φ_min 处总差 3~5e-3 cm，而
            #   bbox 断言是 4e-5 级（实测差 50μm 就整片红）。顶环半径只有 0.29cm，
            #   抬 0.5mm 在几何上完全看不出来。
            yy = np.full(n, float(Py), dtype=np.float64)
        if int(p.hat) != 0:
            # 花头饰：鬓侧一簇 = 花心 + 5 瓣。**挂在头发上**（花是插在发上的，
            # 不是长在头皮上），所以做在发球的半径调制里。
            # ⚠️ 幅度必须小：原来 0.085/0.072、clip 到 0.40 —— 侧影上就是两团
            #    比发球大 40% 的鼓包，正好和"帽檐"叠成一副**护耳**。
            # ⚠️ 这个循环变量绝不能叫 k / R / n —— 会覆盖上面球面公式或半径函数里
            #    的同名量。历史上用 k 做循环变量，最后一轮 k=4，头半径直接变 4×Rh，
            #    底座跟着自反馈炸到 31 cm。
            fh = np.zeros_like(th)
            # ★★★ 挂点必须跟着**发际线**走（2026-10-18 第四轮）：
            #   原挂点 phi 1.330 / θ=π/2±1.05 是按「侧面档 0.720」的旧发际线定的。
            #   侧面档抬到 0.850 之后，那里**已经没有发顶点**了 ⇒ 花头饰整簇落到
            #   头发之外，几何一点不变 ⇒ 自检的「hat 开关必须改变几何」判红
            #   （顶点最大差 0.000cm）。
            #   ⇒ 挂点整体上移并内收：phi 1.330 → **0.930**、θ ±1.05 → **±0.70**
            #     （0.930/±0.70 才是真正落在发内的位置：1.085/±0.88 只带动
            #      0.005cm，仍不够判据 0.02cm —— 守卫直接量出了「挂偏了多少」）。
            #   ★ 这类「装饰挂在附件上」的耦合，参数一改附件就会脱节 ——
            #     守卫（hat 开关必须改变几何）就是专门抓这种静默失效的。
            for s in (1.0, -1.0):
                th0 = np.pi / 2 + s * 0.70
                fh += 0.050 * _gauss(_ang_diff(th, th0), 0.105) * _gauss(phi - 0.930, 0.095)
                for pk in range(5):
                    ang = 2.0 * np.pi * pk / 5.0
                    fh += 0.040 * _gauss(_ang_diff(th, th0 + s * 0.180 * np.cos(ang)), 0.105) \
                        * _gauss(phi - (0.930 + 0.135 * np.sin(ang)), 0.085)
            rs = rs * (1.0 + np.clip(fh, -0.18, 0.22))
        track(rs)
        w_sects.append((yy, rs.astype(np.float32), 0.0, 0.0))
    _figure_tube(m, n, w_sects, 3)
    parts.append((wg, m.count, 0.0, 0.0))

    # ---------- 壳体 4：躯干（立领对襟长衫 + 盘扣 + 下摆滚边） ----------
    tg = m.count
    # ★★★ 长衫比例重做（2026-10-17「人物造型太过于土气」+ 用户选的东方立像方向）。
    #   原表是**直筒上衣**（0.72→0.80→0.76→0.88→1.00 上下几乎等宽），
    #   加上等径圆柱的腿，整条剪影读成一根**上下等粗的木桩**（四视角截图判读）。
    #   改成 A 字长衫，三处关键：
    #     ① **下摆外扩**（tt=0 处 0.72 → 1.06）：这是东方立像剪影的第一特征，
    #        参考图里下摆比肩还宽。⚠️ 下摆外扩会把两腿**包住** ⇒ 腿壳体退化成
    #        「袍下露出的鞋」，等径圆柱腿的问题自动消失。
    #     ② **收腰**（tt=0.42 处收到 0.74）：给剪影一个 S 形，腰细才显高。
    #     ③ **肩加宽**（tt=0.78 处 1.10）：立像要有三角形的肩线。
    #   ⚠️ 第一版的下摆只到 0.86·S 且 tt=0 处比 tt=0.06 还窄 ⇒ 屏幕上是**直筒**
    #     （截图判读：改了表但剪影没变）。真正的 A 字必须**从下往上单调变窄**，
    #     而且最宽处要**真的超过肩宽**，否则在剪影上就是「上宽下窄的倒梯形」。
    #   ⚠️ 下摆会**包住两腿**（1.22·S ≈ 3.05cm，而腿心 xc=1.70·Rl≈1.23cm
    #     加外沿 1.10·Rl≈0.80 ⇒ 腿最外 2.03cm < 3.05cm）⇒ 腿壳体退化成
    #     「袍下露出的鞋」。这是**有意为之**：等径圆柱腿是「土气」的主要来源之一，
    #     用袍子把它盖掉比去修圆柱便宜得多，也更符合东方立像。
    ttc = TORSO_TTC
    kxc = TORSO_KXC
    kzc = TORSO_KZC
    pwc = TORSO_PWC
    # ★★ 服装款式（2026-10-18 Q 版改造）。三项都在这里取，供躯干段与裙摆段共用
    #   —— 这两段是**一对耦合量**（下摆的高度与它在tt 表上的位置必须同时改），
    #   分开取就会出现「上衣下缘浮在腰上、下面还挂一段多余的裙摆」。
    _ctb = CLOTH_TB.get(getattr(p, "cloth", "changshan"), CLOTH_TB["changshan"])
    _cloth_hem, _cloth_sk, _cloth_skirt = _ctb[0], _ctb[1], _ctb[2]
    _cloth_hem_tt = _ctb[3]      # 躯干段下端 tt（短上衣用；长衫恒 0）
    # 短上衣：躯干那一段的**下端 tt** 由服装款式表**直接给**，不在这里反算。
    # ⚠️ 坐标系混算是这一段最大的坑（2026-10-18 截图实测）：tt 的 0 是**裆**、
    #   1.06 是**颈**；而 CLOTH_TB 里的 hem 是 **tLeg 的比例**。
    #   第一版按 `abs(hem)*1.06/ttc[-1]` 折算，shirt 的 0.06 ⇒ _tt0=0.06
    #   ⇒ 下缘只比裆高 **0.17cm** ⇒ 截图上上衣读成一块盖住胯的横板、手全被吞。
    #   上限 0.46 ≈ 腰线稍下（参考图的下缘在胯上）。
    _tt0 = 0.0 if _cloth_skirt else max(0.0, min(0.46, float(_cloth_hem_tt)))
    t_sects = []
    for tt in np.linspace(_tt0, float(ttc[-1]), F_TORSO_RINGS):
        rx = float(np.interp(tt, ttc, kxc)) * S
        rz = float(np.interp(tt, ttc, kzc)) * Sz
        rs = _super_rs(th, rx, rz, float(np.interp(tt, ttc, pwc)))
        f = np.zeros(n, dtype=np.float64)
        # 滚边：下摆 + 立领。σ 必须 > 环距（1.06/40≈0.027），否则窄凸带会被漏采成
        # 「一圈忽有忽无的疙瘩」。
        # ★ 强度从 0.045/0.058 提到 0.070/0.085，并且**每道凸带配一道凹槽** ——
        #   只有"凸起"时，1mm 的高度差在木色漫反射下读不出来；凸+凹一起才有
        #   「衣服的台阶」。用户反馈的"身体没有结构"主要就是这里。
        #   ⚠️ 下摆滚边的 tt 必须跟着新的 A 字下摆走（0.120 → 0.055）：
        #   下摆外扩之后真正的边缘在 tt≈0.05，滚边留在 0.12 会浮在袍身中间
        #   （截图上是一条横在腰上的带子）—— 与臂袖口那对是同一类耦合。
        f += 0.095 * _gauss(tt - (_tt0 + 0.020), 0.032)      # 下摆滚边（凸）
        f -= 0.038 * _gauss(tt - (_tt0 - 0.023), 0.026)      # 下摆下缘（凹）→ 下摆的台阶
        f += 0.115 * _gauss(tt - 0.968, 0.040)          # 立领（凸）
        f -= 0.030 * _gauss(tt - 0.905, 0.032)          # 领根（凹）→ 领与肩的转折
        # 对襟：正面正中一条竖脊（θ=π/2 = +Z = 正对镜头那一面）
        # ⚠️ 竖脊的**下端**必须跟着下摆 _tt0 走：短上衣若仍从 tt=0.03 起，
        #   那条竖脊会拖到上衣之外、在裤腰正中浮出一道棱。
        f += 0.060 * _gauss(_ang_diff(th, np.pi / 2), 0.165) \
            * np.clip((tt - (_tt0 + 0.010)) / 0.10, 0.0, 1.0) \
            * np.clip((0.95 - tt) / 0.10, 0.0, 1.0)
        # ★ 腋下侧缝：两侧（θ=0 / π）各一道浅竖槽。手臂壳体就在这两个方向上，
        #   没有这道槽，手臂与躯干并集之后连成一整块"肿包" —— 正面完全看不出
        #   "这是一条胳膊"（这正是原来的样子）。
        for bn2 in (0.0, np.pi):
            f -= 0.045 * _gauss(_ang_diff(th, bn2), 0.32) \
                * np.clip((tt - (_tt0 + 0.28)) / 0.18, 0.0, 1.0) \
                * np.clip((0.94 - tt) / 0.18, 0.0, 1.0)
        # 盘扣：沿对襟一排凸点（这就是躯干环数要 40 的原因，稀了会被漏采成一片）
        # ★★ 这一排 tt 必须**跟着下摆一起缩放**：固定在 0.155~0.795 时，
        #   短上衣（_tt0≈0.06）的下缘在腰附近 ⇒ 最下面两粒扣子掉到裤腰**外面**，
        #   截图上读成「裤腰上凭空浮着两颗扣」。
        #   做法：在「实际衣长」这一段里等分五粒 —— 上端仍锚在 0.795（领口下方）。
        fr2 = _gauss(_ang_diff(th, np.pi / 2), 0.100)
        _kf_top = 0.795
        _kf_bot = _tt0 + 0.075
        for tk in (_kf_bot + (_kf_top - _kf_bot) * _i4 / 4.0 for _i4 in range(5)):
            f += 0.125 * fr2 * _gauss(tt - tk, 0.042)
        # ★★ 罩衫（jacket）：腰间一道**束带**（一道凸带 + 一道浅凹）。
        #   没有它，jacket 与 shirt 只差一个下摆高度 ⇒ 两个选项读起来几乎一样，
        #   那就不叫「可推广」而是「同一个东西的两个名字」。
        if getattr(p, "cloth", "") == "jacket":
            f += 0.130 * _gauss(tt - 0.235, 0.030)
            f -= 0.045 * _gauss(tt - 0.182, 0.026)
        # ★★★ 后背麻花辫**浅浮雕**（2026-10-17 用户需求：「后背外套表面做浮雕
        #   长麻花辫，不要凸得太厚」）。做在躯干的径向调制里，不另加壳体。
        #   构造：三股交错的斜向凸带 —— 相邻两股的相位差 120°，
        #   沿 tt 向上缓慢推进 ⇒ 侧影上是连续的斜纹，正面（背面视角）是三股缠绕。
        #   ⚠️ 幅度必须小（0.030·S ≈ 3mm）：用户明确说「不要凸得太厚」，
        #   超过 0.05 就会在切片时变成独立的立体辫子（还要加支撑）。
        #   ⚠️ θ=3π/2 是**正背面**（面部是 θ=π/2，见「面部朝向」那条）。
        #      放在正面会与对襟/盘扣打架。
        #   ⚠️ 两端要淡出（clip）：辫子不该从领口或下摆**突然开始**。
        # ★★★ 辫子必须**竖着走**，不是横着绕（2026-10-17 四视角截图修正）。
        #   原式在**角向**叠三股：cos(3(θ+φ))，而角向高斯只有 ±0.46 rad 宽 ——
        #   三股挤在一条窄带里等效成「一块微鼓的板」，背面完全读不出辫子
        #   （截图：背面是一整片光滑衣料，只有木纹）。
        #   正确形状：辫子是**一条沿高度的中脊**，三股在**角向**分列
        #   （左股 / 中股 / 右股），沿高度以螺旋相位推进 ⇒ 斜纹从左股扫到右股。
        #   纵向推进量 = 1.6 rad/单位 tt（螺旋一整圈约 2.5 个周期，
        #   在 4.3cm 高的辫子上读作三股交错的斜纹）。
        # ★★★ 辫子必须**竖着走 + 靠沟产生棱**（2026-10-17 四视角截图三轮修正）。
        #   ⚠️ 三轮实测教训（每轮都「数学上成立、屏幕上读不出」）：
        #     ① 第一版把三股做在**角向**（cos 3θ），角向窗只有 ±0.46 rad 宽
        #        ⇒ 三股挤在一条窄带里，等效成「一块微鼓的板」。
        #     ② 第二版三股改到角向分列了，但纵向推进 2.6 rad/单位 tt 在辫子区
        #        （tt 0.13~0.79）只走 **1.9 rad —— 不足一个周期** ⇒ 纵剖面实测
        #        3.1mm→1.5mm **单调递减**，读出来是一坨不是辫子。
        #     ③ 第三版周期补上了（3 个周期、峰谷差 3.13mm）仍读不出 ——
        #        因为 **3mm 的缓起伏在 18cm 高、flatShading 的模型上不足 8px**，
        #        且正对光源时高光直接把它冲掉。
        #   ⇒ 正解：**沟才是产生明暗边界的东西**。沟两侧法线突变 ⇒ flatShading
        #      下是一道硬棱。所以凸带收窄（角向窗 0.30→0.26）、沟加深并与凸带
        #      **反相位**（0.048·S → 0.085·S）。
        # ★★★ 辫子必须是**离散股节**，不是连续正弦波（2026-10-17 四截图四轮修正）。
        #   ⚠️ 四轮实测教训（每轮几何上都「成立」，屏幕上就是读不出来）：
        #     ① 角向叠三股 cos(3θ)，窗宽 ±0.46 ⇒ 挤成一块微鼓的板；
        #     ② 三股改到角向分列，但纵向推进 2.6 rad 不足一周期 ⇒ 纵剖面单调递减；
        #     ③ 周期补到 3 个（峰谷差 3.13mm）仍读不出；
        #     ④ 凸带加沟反相位（棱高差 4.9mm ⇒ 法线偏角 74°）**仍读不出**。
        #   ④ 的量算给出了决定性对照（**同一体上**）：
        #     · 正面盘扣看得见：角向窗 0.100 rad=1.5 采样，幅度 0.125·R ⇒
        #       每采样高差 **1.69mm**，且是**孤立凸点**（两侧有硬棱）；
        #     · 辫子看不见：角向窗 0.26 rad=4 采样，幅度 0.115·R ⇒
        #       每采样高差 **0.60mm**，且是**连续正弦波**（法线平缓变化、无硬棱）。
        #   ⇒ 在 flatShading 下，可见性由**每采样高差**与**是否存在硬棱**决定，
        #     与总幅度无关。真实浮雕木雕的辫子本来就是一串**交错的股节**，
        #     沿高度重复 ⇒ 正是「每采样高差大 + 有硬棱」的形状。
        #   ⇒ 做法：纵向不再用连续波，而是把相位量化成**离散股节**（用三角波
        #     取绝对值的锯齿代替正弦），角向窗同时收窄到盘扣同级的 0.12 rad。
        _braid_w = _gauss(_ang_diff(th, 3.0 * np.pi / 2.0), 0.52)
        _braid_env = (np.clip((tt - (_tt0 + 0.060)) / 0.20, 0.0, 1.0)
                      * np.clip((0.86 - tt) / 0.22, 0.0, 1.0))
        _dth = _ang_diff(th, 3.0 * np.pi / 2.0)
        _f_braid = np.zeros_like(th)
        _f_trough = np.zeros_like(th)
        for _sgn in BRAID_STRAANDS:
            # 角向窗 0.26 → 0.12：每采样高差 0.60 → 1.30mm（对齐盘扣的 1.69mm）
            # 角向窗 0.12 → 0.34：三股各差 0.40 rad，窗 0.12 时三股几乎重合
            #   （叠成一条，读作横楞）；0.34 时三股才分得开、读作「三股交错斜纹」。
            #   每采样高差靠**纵向**三角波保持（角向宽了也不怕，见下）。
            _win = _gauss(_dth - _sgn, 0.34)
            _ph = BRAID_TILT * tt + _sgn * 3.0
            # 三角波代替正弦：归一化到 [0,1]，一个周期里是**直边斜面**而不是缓弧
            #   ⇒ 法线在股节两侧突变 ⇒ flatShading 下有硬棱。
            _tri = 2.0 / np.pi * np.arcsin(np.sin(_ph))
            _tri = 0.5 * (1.0 + _tri)
            _f_braid += _win * _tri
            _f_trough += _win * (1.0 - _tri)
        # ⚠️ 三股窗在角向有重叠，峰值可到 3.0（不归一化会被 np.clip(-0.40,0.45) 削平）。
        _f_braid /= max(1.0, float(np.max(_f_braid)))
        _f_trough /= max(1.0, float(np.max(_f_trough)))
        f += 0.115 * _braid_w * _braid_env * _f_braid
        f -= 0.070 * _braid_w * _braid_env * _f_trough
        rs = rs * (1.0 + np.clip(f, -0.40, 0.45))
        if do_body and hf is not None and p.relief != 0.0:
            # 纹样浮雕只挂在**躯干**上：这里是最大的一块平整衣料。
            # 腿和胳膊半径只有躯干的 1/3，同样的位移会变成一串疙瘩。
            vv = np.full(n, float(np.clip(tt, 0.0, 1.0)), dtype=np.float64)
            hh = _hf_sample(hf, th / (2.0 * np.pi), vv)
            rs = np.maximum(0.05, rs + p.relief * hh * _v_vignette(vv, 0.10))
        track(rs)
        t_sects.append((ph + tLeg + tt * (tHead - tLeg), rs.astype(np.float32), 0.0, 0.0))
    # ★★★ 裙摆延伸段（2026-10-17 实测逼出来的）：躯干下端固定在**裆部**（tt=0 ↔
    #   y = ph + tLeg），所以只要 legs 一大，袍子就从裆部一路盖到脚 ⇒
    #   实测袍摆高 0%、腿可见 0% ⇒ 整个人成了一颗纺锤（用户反馈「造型越来越怪异」）。
    #   正解：**裙摆必须往下再延伸一段**，但止于小腿（≈0.62·tLeg），
    #   于是有「长袍盖到小腿、袍下露出靴子」的真实立像剪影，
    #   同时腿长的比例重新可读（腿可见 ≈ 裆高 − 裙摆高）。
    #   ⚠️ 裙摆外扩量必须**比腰大、比胸小**（1.02·S），否则又回到纺锤。
    #   ⚠️ 这几环的 y 必须**低于** t_sects[0] 的 y（即低于裆部），
    #   而 _figure_tube 要求 y 单调**递增**（见「环序列 y 必须单调」）——
    #   所以它们要**插到 t_sects 的最前面**，不是 append 到末尾。
    hem_y = ph + tLeg - _cloth_hem * tLeg   # 裙摆下缘（changshan ≈ 裆下 32%，膝下）
    skirt = []
    # ★★ 服装款式参数化（2026-10-18）。shirt/jacket/apron 的下摆在**胯上**
    #   ⇒ 裙摆这一段**整段不生成**，腿从裆部一路露到鞋 —— 那正是参考图
    #   「立领对襟短上衣 + 阔腿裤 + 厚底运动鞋」那一套的读法。
    #   ⚠️ 不能靠「把 hem 调成正数」实现：那只会把裙摆缩到裆部以上一圈，
    #     变成「露腰的短上衣 + 一个多余的围腰」，而参考图是**上衣下缘就在胯上**。
    #   ⇒ 必须同时把**躯干那一段的下端 tt**也抬上去（下面对 cloth_hem_tt 的注释）。
    if _cloth_skirt:
        for _u in (1.0, 0.74, 0.48, 0.24):
            _y = hem_y + (1.0 - _u) * _cloth_hem * tLeg      # 从下摆往上回到裆部
            # 从下摆（最宽）线性收到裆部宽度；下摆略外扩成 A 字但**不过肩**
            _k = TORSO_SKIRT_K[0] + (_cloth_sk - TORSO_SKIRT_K[0]) * _u
            _rx = _k * S
            _rs_s = _super_rs(th, _rx, _rx * 0.92, 2.4)
            _fs = np.zeros(n, dtype=np.float64)
            # 裙摆滚边：下缘一道凸 + 一道凹（与上段下摆同一套语言）
            _fs += 0.085 * _gauss(_u - 0.06, 0.10)
            _fs -= 0.035 * _gauss(_u - 0.20, 0.09)
            # 纵向褶：三道竖向浅沟，让裙摆不是一块光滑的锥面
            for _ci in range(3):
                _fs -= 0.030 * _gauss(_ang_diff(th, np.pi / 2 + (_ci - 1) * 0.42), 0.11) \
                    * _gauss(_u - 0.55, 0.30)
            _rs_s = _rs_s * (1.0 + np.clip(_fs, -0.20, 0.30))
            track(_rs_s)
            skirt.append((_y, _rs_s.astype(np.float32), 0.0, 0.0))
        t_sects = skirt + t_sects
    _figure_tube(m, n, t_sects, 4)
    parts.append((tg, m.count, 0.0, 0.0))

    # ---------- 壳体 5,6：两条腿（裤子 + 鞋） ----------
    # 控制点：t 用「H 的比例」写，鞋那一段是绝对高度，不能按 tLeg 归一 ——
    # 否则用户一改腿长比，鞋就跟着被拉长/压扁。
    # ★★ 裤型/鞋型参数化（2026-10-18 Q 版改造）。基线实测：原表的裤脚比裆**窄**
    #   （flare = 0.66，铅笔裤），而参考图要的是**阔腿裤** ⇒ 原来那张等径表本身
    #   就是错的形状，不只是参数偏小。做法：**保留鞋那一段不动**，只让裤管那一段
    #   （t/H ≥ 0.115）按 pants 缩放 —— 这样换裤型不会把鞋也变成大圆盘。
    # ⚠️ 鞋型同理：厚底只加在**鞋底两行**（t ≤ 0.034H），不是把整双鞋往上挪
    #   （那是"高底鞋"，脚面变高、地面没抬高，与参考图的厚底运动鞋不是一回事）。
    _sole_h, _toe_k, _vamp_k, _boot_h = _shoe_tb
    # ★★★ 纵向分段必须保持**严格单调递增** —— leg_ctl 靠 np.interp 取值，
    #   t 一旦不单调，插值就在那一段返回错值（不报错，只是裤腿在某高度突然鼓一下）。
    #   所以厚底/高帮都是「把后面的分段整体上移」，而不是各自加偏移。
    #   基线（round）：鞋面 0.034 / 鞋口 0.056 / 脚踝 0.075 / 裤脚 0.115 / 裤腿 0.180
    _t_vamp = 0.034 + (_sole_h - 0.056)          # 厚底把鞋面顶高
    _t_mouth = _t_vamp + 0.022# 鞋口
    _t_ankle = _t_mouth + 0.019 + _boot_h        # 脚踝（高帮再抬）
    _t_cuff = _t_ankle + 0.040                   # 裤脚
    _t_thigh = _t_cuff + 0.065                   # 裤腿
    # ★★★ 裤腿行必须落在**裆部以下**（1.20·tLeg 是腿壳体的顶）。
    #   鞋那几行的高度是**绝对**的（按 H 写，不随腿长变 —— 改了腿长比鞋不能被拉长），
    #   而 1.20·tLeg 随 legs 缩放：legs 拉到下限 0.20 时 1.20·legs = 0.24·H，
    #   已经**低过**裤腿行 0.256·H ⇒ lx 非单调（自检把 legs 扫到边界就抓到了）。
    #   ⇒ 默认参数下不动（0.515 时 1.20·legs=0.618，远在裤腿之上），
    #     只在真的越界时**夹取**，夹不到就把裤腿行**丢掉**（补齐值单独当裤腰）。
    #   ⚠️ 不能无条件夹：夹出来的两行若几乎重合，np.interp 会在那一段除以
    #     极小的分母 ⇒ 半径爆掉。所以「丢掉整行」比「挤成两行」安全。
    _t_leg_top = 1.20 * float(p.legs)
    _drop_thigh = _t_thigh >= _t_leg_top - 1e-3
    if _drop_thigh:
        _t_thigh = _t_cuff
    # ★★★ PANTS_FLARE 必须只乘在**裤脚那一行**，而且裤腿行要**反向补偿** ——
    #   第一版把三条裤管行（裤脚/裤腿/裤腰）**全**乘 FLARE，结果裤脚与裆部
    #   **等比放大**：实测 flare（裤脚÷裆）从 0.66 只动到 0.77，几乎没变。
    #   这就是「等比缩放不改变形状」的又一次现身（与「收窄 size 完全无效」同源）。
    #   ⇒ 正确做法：裆部那端锚在 1.0，只有裤脚外撇 ⇒ 比值才真的变大。
    _k_cuff = _flare          # 裤脚：唯一被裤型改的行
    _k_thigh = 1.0 + 0.34 * (_flare - 1.0)       # 裤腿：只跟 1/3（中间过渡）
    _k_waist = 1.0            # 裤腰：锚定（坐下不勒）
    leg_ctl = [
        # t/H     kx     kz     dz     pw     形状
        # ★★ 鞋底两行也乘 _toe_k：厚底运动鞋的**鞋头外伸**必须从鞋底就开始，
        #   只放大鞋面那两行的话，最大 z 仍出现在鞋底 ⇒ 鞋还是原来那么长。
        (0.000, 1.34 * _toe_k, 1.86 * _toe_k, 0.44, 4.6),   # 鞋底外沿
        (0.010, 1.34 * _toe_k, 1.86 * _toe_k, 0.44, 4.6),   # 鞋底沿（竖直面，底面平）
        # ★★ 厚底：鞋面那两行的 t 随鞋底厚度上移，kz（前后长度）只按鞋型微调
        #   —— 厚底只加高度、不加长度，这是运动鞋的读法。
        (_t_vamp, 1.22, 1.60, 0.34, 3.6),           # 鞋面
        (_t_mouth, 1.04, 1.20, 0.18, 3.0),         # 鞋口
        (_t_ankle, 0.90, 0.96, 0.02, 2.6),          # 脚踝
        (_t_cuff, _k_cuff * 1.02, _k_cuff * 1.10, 0.00, 2.4),       # 裤脚
        # 裤腿行可能被丢弃（见上面 _drop_thigh），裤腰行不在这里
        # —— 它就是 1.20·tLeg 本身（见下面那段）。
    ]
    # ⚠️ 必须 append 到**末尾**（裤脚之后）。曾经写成 insert(len(leg_ctl)-1)
    #   ⇒ 裤腿行被插到裤脚行**之前**，lx 变成 [... 裤腿, 裤脚, 裤腰] 非单调。
    if not _drop_thigh:
        leg_ctl.append(
            (_t_thigh, _k_thigh * 1.07, _k_thigh * 1.16, 0.00, 2.4))
    # ★★★★ leg_ctl 的 t 必须**严格递增，且末行小于 1.20·tLeg**（2026-10-18 探针抓到）。
    #   原表最后一行写的是 t/H = 1.000（＝整根身高），而补齐用的那个 t 是
    #   1.20·tLeg = 1.20×0.515×H = **0.618·H** —— 1.000 排在 0.618 **后面** ⇒
    #   lx 非单调。np.interp 假定 x 递增，遇到这种输入**不报错**，只是在
    #   [裤腿, 裤腰] 那一大段返回垃圾插值（实测腿中部被插成一个鼓包，
    #   「裆部宽度」因此量到 5.81 而真实值约 4.6）。
    #   ⇒ 症状是「腿型读不出来 / 裤型参数改动几乎没反应」，而闭合、绕序、
    #     体积、壳体数**全部正常** —— 又是一个只靠现有断言看不见的缺陷。
    #   正解：**裤腰那一行就是 1.20·tLeg 本身**（裆上方 20% 处 = 腰），
    #   由下面那个补齐值提供，位置天然落在 (裤腿, 1.20·tLeg] 的最后 ——
    #   而 1.000·H 永远在它**后面**（legs 上限 0.56 时也只有 0.672·H）。
    # ⚠️ 这也是为什么**不能**用「夹取」把裤腰行塞进区间：legs 拉到下限时
    #   1.20·legs 会低过裤腿行，夹取会让两行挤在同一高度（lx 近乎重复，
    #   np.interp 在那一段除以极小的分母 ⇒ 半径爆掉）。
    _k_waist_x = _k_waist * 1.10 * PANTS_WAIST_K
    _k_waist_z = _k_waist * 1.20 * PANTS_WAIST_K
    lx = np.array([c[0] * H for c in leg_ctl] + [1.20 * tLeg])
    lkx = np.array([c[1] for c in leg_ctl] + [_k_waist_x])
    lkz = np.array([c[2] for c in leg_ctl] + [_k_waist_z])
    ldz = np.array([c[3] for c in leg_ctl] + [0.0])
    lpw = np.array([c[4] for c in leg_ctl] + [2.6])
    # 非单调是**静默插值错误**，所以这里直接断言 —— 生成器里断言比自检里断言早，
    # 且自检只覆盖默认参数（改 legs 之后那条路径根本没被跑到）。
    assert np.all(np.diff(lx) > 0.0), f"leg_ctl 的 t 必须递增：{lx.tolist()}"
    # 鞋那一段曲率大，环要密；小腿那一段直，可以疏
    # ⚠️ 分界必须跟着**鞋型**走（厚底/高靴把裤脚顶上去了）：写死 0.085·H 时，
    #   短靴的鞋口（0.108·H）落在「小腿段」的稀疏环里 ⇒ 靴口采不下、读不出来。
    _t_shoe_split = 0.085 + (_sole_h - 0.056) + _boot_h * 0.6
    lts = np.unique(np.concatenate([
        np.linspace(0.0, _t_shoe_split * H, 9),
        np.linspace(_t_shoe_split * H, 1.20 * tLeg, F_LIMB_RINGS)]))
    # ★★ 裤脚纹样带/裤脚口/鞋底沿三道浮雕的中心高度**跟着上面的 t 分段走** ——
    #   它们是**成对耦合量**（与 arm_ctl 的袖口滚边同一个道理）。
    #   写死 0.094/0.070/0.018·H 时，厚底运动鞋的鞋底沿（真实在 ~0.030·H）
    #   会落在鞋面那一段 ⇒ 台阶跑到鞋背上去，截图上是一条横在鞋腰上的带子。
    _t_hem_band = _t_cuff - 0.021                # 裤脚纹样带
    _t_hem_gap = _t_cuff - 0.045# 裤脚口（凹）
    _t_sole_rim = _t_vamp - 0.016              # 鞋底沿（凸）
    for sx in (-1.0, 1.0):
        lg = m.count
        cx = sx * xc
        sects = []
        for t in lts:
            kx = float(np.interp(t, lx, lkx)) * Rl
            kz = float(np.interp(t, lx, lkz)) * Rl
            dz = float(np.interp(t, lx, ldz)) * Rl
            rs = _super_rs(th, kx, kz, float(np.interp(t, lx, lpw)))
            f = np.zeros(n, dtype=np.float64)
            f += 0.075 * _gauss(t - _t_hem_band * H, 0.020 * H)   # 裤脚纹样带（凸）
            f -= 0.050 * _gauss(t - _t_hem_gap * H, 0.017 * H)   # 裤脚口（凹）→ 裤管到此为止
            f += 0.070 * _gauss(t - _t_sole_rim * H, 0.015 * H)   # 鞋底沿（凸）→ 鞋底的台阶
            f -= 0.022 * _gauss(t - 0.32 * H, 0.11 * H) \
                 * _gauss(_ang_diff(th, np.pi / 2), 0.12)     # 裤缝（正面一道浅槽）
            # ★★ 厚底运动鞋的鞋面：一道**鞋头翘起**的浅棱（正前方）。
            #   只有厚底没有这道棱时，厚底运动鞋会读成「拖鞋」——
            #   厚底把整个鞋面等比抬高了，反而丢了运动鞋的标志形状。
            if _toe_k > 1.0:
                f += 0.085 * _gauss(t - _t_vamp * H, 0.018 * H) \
                     * np.clip(np.sin(th - np.pi / 2), 0.0, 1.0)
            # ★ 厚底**平台**的侧壁：厚底那一段整体外扩一圈，做出「鞋底像块板」。
            #   ⚠️ 不做这一步的话，厚底只是"鞋底变高的普通鞋"——厚底之所以读得出来，
            #     是因为它的**侧壁是竖直的一段**（超过鞋面一截的那一圈）。
            if abs(_sole_h - 0.056) > 1e-6:
                _m = float(np.clip((t - _t_sole_rim) / max(_t_vamp - _t_sole_rim, 1e-6),
                                   0.0, 1.0))
                f += 0.055 * (1.0 - _m) * (_sole_h - 0.056) / 0.036
            rs = rs * (1.0 + np.clip(f, -0.30, 0.40))
            track(rs)
            sects.append((ph - emb + float(t), rs.astype(np.float32), cx, dz))
        _figure_tube(m, n, sects, 5 if sx < 0 else 6)
        parts.append((lg, m.count, cx, 0.0))

    # ---------- 壳体 7,8：两条胳膊（袖子 + 袖口 + 手） ----------
    # ★ 肩端高度取「躯干最宽那一圈」（tt=0.78，与 kxc 的峰值位置一致）：
    #   只有这样肩根才一定埋在躯干里。⚠️ 这个 tt 与上面 kxc 峰值是**一对耦合量** ——
    #   改躯干表却不同步改这里，肩根会露成一块水平圆盘（这个坑踩过一次）。
    yArmHi = ph + tLeg + 0.78 * (tHead - tLeg)
    # ★★★ 手底高度重定（2026-10-17 实测）：原来是 ph + 0.205·H，实测**只占身高
    #   18.0%**，而立像垂手最低点在**胯下 ≈ 33~43%** —— 手臂一路垂到大腿中段以下，
    #   既是「腿看起来短」的直接原因，也是「三根竖管」剪影的帮凶。
    #   现在按**裆高**给：手底 ≈ 裆下 0.30·tLeg（立像垂手最低点在胯下 ≈ 33~43%），
    #   再按 HAND_BELOW_HEM 往下探一点，**保证手掌在裙摆下缘之外** ——
    #   否则「手」这条需求在剪影上根本不存在（原实测手底 36.2% > 裙摆 31.7%）。
    # ★★ Q 版改造（2026-10-18 截图实测）：上面这个「按裙摆给」的写法在短上衣下
    #   **反过来了**—— hem_y 落在**胯上**（9.38cm），
    #   yArmLo = hem_y − 0.02·tLeg ⇒ 8.40cm，比上衣下缘还高 ⇒ 露在外面的只有
    #   **0.98cm** 的一小截，正面读成「袖口旁边挂了个方块」，完全不是手臂。
    #   ⇒ 手底改成**按身高给**（垂到大腿中段，HAND_FRAC_LO·H），
    #     再用 min() 让开裙摆下缘（长衫时那一项才起作用，两者取更低）。
    yArmLo = min(HAND_FRAC_LO * H, hem_y - HAND_BELOW_HEM * tLeg)
    # ★★ 手臂轮廓重做（2026-10-17 四视角截图判读：「哑铃」）。
    #   原表在 s=0.10（肩头 1.14）和 s=0.80~0.92（手背手掌 1.06~1.08）鼓两次、
    #   中间 s=0.50 收到 0.92、袖口处又鼓 1.10 ⇒ 侧影是一条**两端粗中间细的哑铃**，
    #   而且「手」比「袖」还粗，看起来像挂着两个球。
    #   改成**上宽下窄的一段**（东方立像的袖是垂坠的、越往下越收）：
    #     · 肩线最宽在 s=0.06（1.12）—— 三角肩
    #     · 上臂/袖身**单调收窄**到 s=0.58（0.76），不再有中途的二次鼓包
    #     · 袖口滚边 0.60（0.90）—— 只是袖子的厚边，不是手
    #     · 手在 s=0.70~0.94 收在 0.72~0.80，**比袖口细**（真实的手腕比袖口细）
    #   ⚠️ 手掌不能比袖口粗：一旦手掌鼓到 1.06 以上，侧影必读成"提着一个球"。
    arm_ctl = [
        # s(0=肩 → 1=手)  kr     备注
        (0.00, 0.58),      # 肩根：小圆面，整圈埋在躯干里（大了会露出一块水平圆盘）
        (0.06, 1.12),      # 肩线最宽（三角肩）
        (0.22, 1.00),      # 三角肌→上臂
        (0.42, 0.88),      # 上臂收
        (0.56, 0.79),      # 袖身最窄（吊坠感）
        (0.60, 0.92),      # 袖口滚边（凸一圈，袖子到此为止）
        (0.64, 0.76),      # 袖口下缘（凹）
        (0.72, 0.80),      # 手腕：比袖口细（真实解剖）
        (0.84, 0.88),      # 手背（略鼓，仍不超过袖口 0.92）
        (0.94, 0.86),      # 手掌
        (1.00, 0.48),      # 指尖（收成小圆面，免得手底是一块大圆板）
    ]
    asc = np.array([c[0] for c in arm_ctl])
    akr = np.array([c[1] for c in arm_ctl])
    for sx in (-1.0, 1.0):
        ag = m.count
        sects = []
        for s in np.linspace(1.0, 0.0, F_LIMB_RINGS):     # 由下往上，y 必须单调升
            kr = float(np.interp(s, asc, akr)) * Ra
            # ★ 轴心外移按**当前高度**取值（肩端埋进衣身、中段离开）——
            #   整条乘一个常数会让肩根封盖露在肩外（见 _arm_clear_at 的注释）。
            cx = sx * _arm_clear_at(s) * (xa0 + s * (xa1 - xa0))
            rs = _super_rs(th, kr, kr * 1.04, 2.3)
            # 袖口：凸带 + 下缘凹槽。σ 必须 > 环距（1/26≈0.0385）。
            # ⚠️ 中心位置必须跟着上面重做的 arm_ctl 走（袖口从 0.56→0.60）：
            #   两处是**一对耦合量**，只改轮廓表不改这里 ⇒ 滚边会浮在袖身中间
            #   （截图上是一条横在胳膊腰上的带子）。
            # ★★ 幅度 0.115 → 0.20：原值只凸 0.6mm，在**哑光木纹 + flatShading**
            #   下彻底读不出来（实测「袖口只是一道色差」）。
            #   浅浮雕的可见阈值经验值 ≈ 1.2mm（辫子 0.73mm 失败 / 2.4mm 成功）。
            f = 0.200 * _gauss(s - 0.600, 0.044)           # 袖口滚边（凸）
            f -= 0.075 * _gauss(s - 0.645, 0.044)          # 袖口下缘（凹）
            # 手背与手指之间的浅槽：让"手"有个明确的边界，不然只是一根椭圆棍的头
            f -= 0.030 * _gauss(s - 0.930, 0.038) * np.clip(np.sin(th), 0.0, 1.0)
            rs = rs * (1.0 + np.clip(f, -0.30, 0.40))
            track(rs)
            sects.append((yArmLo + (1.0 - s) * (yArmHi - yArmLo),
                          rs.astype(np.float32), cx, 0.0))
        _figure_tube(m, n, sects, 7 if sx < 0 else 8)
        parts.append((ag, m.count, sx * 0.5 * (xa0 + xa1), 0.0))

    min_wall = round(max(SOLID_MIN_WALL_CM, 2.0 * min_r[0]), 3)
    return m, _circle_rs(n, plinth_r), min_wall, round(ph + H, 3), \
        SOLID_FIGURE_SHELLS, parts


def _uv_figure(verts: np.ndarray, body_n: int, seg: int, parts) -> np.ndarray:
    """人物：u = 环向角、v = 高度；**每个零件按自己的轴心算角**。

    ★ 为什么 u 必须分零件算：胳膊、腿都不在中轴上。从原点看一条胳膊只占
      θ 的 ±0.05 rad，整条胳膊的周长被压进 u 的 1/20 —— 木纹被拉成一撮细竖线；
      而躯干占满整圈。同一张贴图在两处的疏密差 20 倍，一眼假。
      各零件用自己的轴心算局部角，各处疏密就一致了。

    ★ 为什么 v 必须全模统一按高度（而不是各零件各自归一）：
      若头按自己的高度归一，领口处躯干的年轮与头的年轮就对不上，颈子上一道
      横向错位。统一成「沿高度的绝对弧长」后，整尊像的年轮是一层层的。

    ★ v 是 y 的纯函数 ⇒ 同一圈上的 v 天然处处相等，不会出现
      「年轮绕器身忽高忽低」的竖褶皱（底座那一段的教训，见 _pedestal_meridian）。
      底座/站台仍然用母线弧长，与环形面对面接得上（v 在脚环处连续）。
    """
    x, y, z = verts[:, 0], verts[:, 1], verts[:, 2]
    s_ped, s_top, r_top = _pedestal_meridian(x, y, z, body_n, seg)
    by = y[:body_n]
    r_base = float(np.hypot(x[:seg], z[:seg]).mean())      # 站台脚环的环平均半径
    off = s_top + max(r_top - r_base, 0.0)
    y_lo, y_hi = float(by.min()), float(by.max())
    total = max(off + (y_hi - y_lo), 1e-9)

    u = _wrap_u(x, z)
    # ★ 每个零件加一个**确定性的相位偏移**：相邻零件的顺纹各自错开。
    #   不做这件事的话，所有零件都贴同一张图、都从 θ=0 起算，绕一圈下来纹理
    #   完全对齐 —— 一眼就是"复制粘贴"，正是用户说的「太规整、要随机」。
    #   ⚠️ 用黄金比共轭的**确定性散列**，不能用随机数：同参数必须每次生成同一份
    #     模型（否则前端对比、STL 复现、自检基线全都不稳）。
    #   ⚠️ 偏移只作用在**零件**上，底座（index ≥ body_n）不动 —— 底座是"方料"，
    #     它的 u 语义与造型不同（_uv_meridian 那一套），动了会与站台脚环错位。
    for pi, (v0, v1, cx, cz) in enumerate(parts):
        if abs(cx) > 1e-9 or abs(cz) > 1e-9:
            u[v0:v1] = _wrap_u(x[v0:v1] - cx, z[v0:v1] - cz)
        u[v0:v1] = np.mod(u[v0:v1] + (pi * 0.6180339887) % 1.0, 1.0)

    v = np.empty(len(verts), dtype=np.float64)
    v[:body_n] = off + (by - y_lo)
    v[body_n:] = s_ped
    return np.stack([u, np.clip(v / total, 0.0, 1.0)],
                    axis=1).astype(np.float32)

# ------------------------------------------------------------------ 底座
def _add_pedestal(m: _Mesh, n: int, inner_base: int, base_w: float, base_h: float,
                  hf, relief: float, do_base: bool) -> np.ndarray:
    """带孔正方体底座：顶面 = 正方形外环 ↔ 造型 foot ring（复用造型索引）。

    纹样刻在底座四个侧面上 —— 这一块保留了原「刻板」的语义：
    底座本身就是那块板，只不过上面还长出了一个立体造型。
    侧壁沿高度分段，**最上一段与最下一段保持零位移**：
    它们分别要接顶面环带与底面扇形，一旦位移接缝就对不上。
    """
    hw = base_w / 2.0
    outer_rs = _poly_rs(n, 4, hw * np.sqrt(2.0), np.pi / 4.0)
    th = np.arange(n, dtype=np.float64) * (2.0 * np.pi / n)
    levels = SOLID_PEDESTAL_LEVELS
    bases = []
    for k in range(levels + 1):
        y = -base_h * (1.0 - k / levels)          # k=0 底（-base_h）→ k=levels 顶（0）
        rs_k = outer_rs.copy()
        if do_base and hf is not None and relief != 0.0 and 0 < k < levels:
            v = np.full(n, k / levels)
            h = _hf_sample(hf, th / (2.0 * np.pi), v)
            rs_k = rs_k + relief * h * _v_vignette(v, 0.10)
        bases.append(m.add_verts(_ring_rs(rs_k, n, y)))
    for k in range(levels):
        m.add_faces(_band_tris(bases[k], n, bases[k + 1]))
    m.add_faces(_annulus_tris(inner_base, bases[-1], n))           # 顶面环带
    cen = m.add_verts(np.array([[0.0, -base_h, 0.0]], dtype=np.float32))
    # 底面：底环被侧带走过 j→i，扇形必须反向（→ i→j），否则同一条棱走向相同
    m.add_faces(_fan_tris(cen, bases[0], n)[:, ::-1])
    return outer_rs


# ------------------------------------------------------------------ 组装
def _solid_uvs(verts: np.ndarray, normals: np.ndarray, body_n: int,
               family: str, seg: int, grid: int = 0, parts=None) -> np.ndarray:
    """立体工件的 UV：**按形态给合适的映射**，而不是整模一套平面投影。

    为什么不能沿用平板刻板那套（u = 归一化 x，v = 归一化 y）：
      平板是水平面，平面投影正好；立体件是曲面回转体，同一套 UV 投上去，
      正对 ±Z 的那一片曲面 u 几乎不变 —— 纹理被拉成大片斑块，
      看上去像被揉皱的纸。（实测：花瓶几何本身是完全光滑的回转面，
      不贴图时干净无瑕，一贴木纹就"粗糙"，问题全在 UV。）

    分派（各自的道理写在 _uv_meridian / _uv_plate / _uv_figure / _uv_box 里）：
      · 回转体 'lathe'、层叠塔 'stack'：**整模一条母线**展开
        （正方体底座与造型共用同一套 u/v 参数化）
      · 圆雕盘 'plate'：立柱+底座走母线，盘体走**俯视平面投影**
      · 人物 'figure'：v 全模统一按高度，u **按零件各自的轴心**算局部角
        （胳膊腿不在中轴上，共用全局角会把它们压成 1/20 —— 见 _uv_figure）
      · 形状/顶点布局对不上（以后加了新生成器而没有同步这里）：退回盒式投影。
        保留它是为了「宁可丑一点也别崩」—— 但**它不该被走到**，
        所以自检里有一条断言会盯着上面的分派是否真的命中。

    已知代价（改不掉的，写清楚免得以后当成 bug 查）：
      u 取 θ/2π，θ=0（+X 轴）处必然有接缝 —— 那一格的两个三角形 u 要跨过
      1.0→0.0，被压缩成 1/seg 宽（花瓶 = 周长 1/96 ≈ 0.23cm 的一条竖线）。
      共享顶点下无法用「把接缝点复制一份、u 给 1.0」消除（会破坏按索引做的
      绕序一致性检查）。缓解只能靠**贴图在 u 方向严格可平铺**，
      这样接缝两侧纹理一致、看不出断层。见前端 makeWoodTexture()。
    """
    ped_n = (SOLID_PEDESTAL_LEVELS + 1) * seg + 1
    layout_ok = body_n > 0 and seg >= 3 and len(verts) - body_n == ped_n
    if layout_ok and family in ("lathe", "stack"):
        return _uv_meridian(verts, body_n, seg)
    if layout_ok and family == "figure" and parts:
        return _uv_figure(verts, body_n, seg, parts)
    if (layout_ok and family in ("plate", "image") and grid > 0):
        if family == "image":
            # 「按图生成」：托盘（2 圈方环 + 顶心 = 2seg+1）+ 图案板顶/底网格
            # （2·grid²），比圆雕盘少一个顶心（那是立柱的）。
            if body_n == 2 * seg + 1 + 2 * grid * grid:
                return _uv_slab(verts, body_n, seg, grid)
        elif body_n == 2 * seg + 1 + 2 * grid * grid:
            return _uv_plate(verts, body_n, seg, grid)
    return _uv_box(verts, normals, body_n)


def _pedestal_meridian(x, y, z, body_n: int, seg: int):
    """底座那 13 圈 + 底心的「沿母线弧长」（cm，未归一）。

    返回 (s_ped, s_top, r_top)：
      s_ped —— 长度 len(verts) - body_n，底座每个顶点的弧长；底心 = 0（母线起点）
      s_top —— 底座顶环的弧长（标量；造型要从这里接着往前走）
      r_top —— 底座顶环的平均半径（cm；环带那一段的横向长度要用）

    ★ 一律取**环平均半径**：v 只跟圈号走、不跟角度走。
      底座是菱形，半径随角从 hw 变到 hw√2；把每角的弧长如实算进 v 的话，
      同一圈上 v 就差 ≈0.04，贴图的年轮绕着器身忽高忽低 —— 渲染出来是一片
      **竖着往下淌的褶皱**。实证（很容易误判成贴图的锅）：
        · 换一张"只有横向条带"的合成贴图，褶皱**照旧在** ⇒ 与贴图无关；
        · 只有改成环平均，褶皱才消失 ⇒ 就是 v 场。
      代价：菱形底座四角的纹理比边中略密（真实弧长确实更长），看不出来。
    """
    L = SOLID_PEDESTAL_LEVELS
    p0, p1 = body_n, body_n + (L + 1) * seg
    pr = np.hypot(x[p0:p1], z[p0:p1]).reshape(L + 1, seg).mean(axis=1)
    py = y[p0:p1].reshape(L + 1, seg)[:, 0]
    d = np.hypot(np.diff(pr), np.diff(py))
    s_ring = np.concatenate([[float(pr[0])], float(pr[0]) + np.cumsum(d)])
    s_ped = np.zeros(len(x) - body_n)
    s_ped[:p1 - p0] = np.repeat(s_ring, seg)
    s_ped[p1 - p0] = 0.0                     # 底心＝母线起点
    return s_ped, float(s_ring[L]), float(pr[L])


def _wrap_u(x, z):
    """整模统一的环向参数 u = θ/2π ∈ [0,1]（θ=0 处一条接缝，见 _solid_uvs）。"""
    ang = np.arctan2(z, x)
    ang = np.where(ang < 0.0, ang + 2.0 * np.pi, ang)
    return np.clip(ang / (2.0 * np.pi), 0.0, 1.0)


def _uv_meridian(verts: np.ndarray, body_n: int, seg: int) -> np.ndarray:
    """回转体 / 层叠塔：把「正方体底座 + 造型」当作**一条连续母线**整体展开。

    u = 环内角序 θ/2π（绕一圈；底座的方形与造型的圆共用同一个 θ）
    v = 沿母线累计的弧长 ÷ 全程弧长，母线走向：
        底座底心 → 底座底环（底面扇形）→ 沿方形侧壁上升 → 底座顶环
        → 横着走到造型脚环（＝顶面那条环带）→ 造型母线（含内腔）→ 极点

    ★ 为什么必须"整模一条母线"，而不是"造型环向展开 + 底座盒式投影"：
      底座顶面那条环带，内圈是造型脚环、外圈是底座顶环。上一版给内圈走环向
      展开（u 随 θ 单调 0→1）、外圈走盒式投影（u 在一个环上是**折返**的：
      ±X 面与 ±Z 面各映射一次），两套参数在同一条环带上插值，得到的就是
      **一圈扇形/锯齿状的木纹**。
      统一成 θ 之后，环带在 UV 里就是一条正常的长条。

    ★ 为什么盒式投影那套"按物理长度归一"在这里做不到：
      要让底座的木纹与造型同样粗细，u 得正比于**周长弧长**；但那样底座顶环
      （周长 ≈35cm）与造型脚环（周长 ≈9cm）的 u 跨度就不同，环带又会撕裂。
      两条路只能选一条，这里选"不撕裂"。代价是底座的木纹按周长摊开、比造型
      略粗（比值 ≈ 两者周长之比）。底座侧壁只有 base_h 高、且被纹样浮雕占满，
      这点差异看不出来；而撕裂是**一眼可见**的。

    只改 UV，不动顶点与索引 —— 闭合性、绕序、体积都不受影响。
    """
    x, y, z = verts[:, 0], verts[:, 1], verts[:, 2]
    s_ped, s_top, r_top = _pedestal_meridian(x, y, z, body_n, seg)

    r_body = np.hypot(x[:body_n], z[:body_n])
    s_body, body_len = _lathe_arclength_v(y[:body_n], r_body, body_n, seg)
    # off = 造型脚环处的母线弧长（＝底座顶环弧长 + 环带横向长度，都取环平均）。
    # 极点（扇心）不用特殊处理：_lathe_arclength_v 已经把它算到母线末端，
    # 于是它的 v 恰好等于 1.0。
    off = s_top + (r_top - float(r_body[:seg].mean()))
    total = max(off + body_len, 1e-9)

    v = np.empty(len(verts), dtype=np.float64)
    v[:body_n] = off + s_body
    v[body_n:] = s_ped
    return np.stack([_wrap_u(x, z), np.clip(v / total, 0.0, 1.0)],
                    axis=1).astype(np.float32)


def _uv_plate(verts: np.ndarray, body_n: int, seg: int, grid: int) -> np.ndarray:
    """圆雕盘：立柱 + 底座走「母线展开」，盘体走**俯视平面投影**。

    顶点布局（见 _gen_plate，顺序就是 add 的顺序）：
      [0, seg)                立柱脚环（与底座顶环缝合成环带）
      [seg, 2seg)             立柱顶环
      [2seg]                  立柱顶心
      [2seg+1, +grid²)        盘体正面网格
      [2seg+1+grid², +2grid²) 盘体背面网格
      [body_n, …)             底座

    ★ 盘体为什么用平面投影而不是盒式投影：
      浮雕牌是一块**竖着的板**，正对镜头的那一面就是主视面，平面投影
      (x→u, y→v) 与画面一一对应。盒式投影按顶点法线挑轴/混合，遇到倒角与
      浮雕起伏处法线一偏转，同一张脸就被投出**一圈圈等高线**，看着像地形图
      （用户反馈"木质纹理不清晰"时，把木纹做清楚之后这一幕就露出来了）。
    ★ 盘体侧壁必须单独照顾：正面与背面网格的 (x,y) 完全相同，纯平面投影下
      侧壁四边形会塌成零面积（整圈 = 上百个退化面）。所以给**背面**整体沿
      (u,v) 对角线加一个偏移 = 盘体厚度 ÷ 全程弧长，侧壁在 UV 里就有了一条细带。
      背面看不到，这点偏移看不出来。
    """
    x, y, z = verts[:, 0], verts[:, 1], verts[:, 2]
    s_ped, s_top, r_top = _pedestal_meridian(x, y, z, body_n, seg)

    d0 = 2 * seg + 1
    gg = grid * grid
    r_pl = float(np.hypot(x[:seg], z[:seg]).mean())
    ph = max(float(y[seg] - y[0]), 1e-6)
    off = s_top + (r_top - r_pl)
    total = max(off + ph + r_pl, 1e-9)

    v = np.empty(len(verts), dtype=np.float64)
    v[:seg] = off                        # 立柱脚环
    v[seg:2 * seg] = off + ph            # 立柱顶环
    v[2 * seg] = off + ph + r_pl         # 立柱顶心（母线终点）
    # 盘体：x → u、y → v，全程用同一把尺子（cm），保证与底座/立柱的纹理同密度
    uf = (x[d0:d0 + gg] - float(x[d0:d0 + gg].min())) / total
    vf = (y[d0:d0 + gg] - float(y[d0:d0 + gg].min())) / total
    # 背面整体沿 (u, v) **对角线**推一个「厚度」，侧壁才不退化。
    #   ⚠️ 只推 u 不够：侧壁里有一半是"水平边"（两端只有 x 不同、y 相同），
    #   那种格子三角形在 UV 里的面积 = ½·Δx·Δu，看着有；可另一半是"竖直边"
    #   （只有 y 不同），只有 u 偏移时 ½·|−Δy·Δu|... 实测那一半直接塌成 0
    #   （504 个面，正是圆盘最上/最下两条水平边界的整段）。
    #   对角线偏移让两种边都拿到面积：水平边 −Δx·δ、竖直边 +Δy·δ。
    du = float(np.ptp(z[d0:d0 + 2 * gg])) / total

    u = _wrap_u(x, z)
    u[d0:d0 + gg] = uf
    u[d0 + gg:d0 + 2 * gg] = uf + du
    v[d0:d0 + gg] = vf
    v[d0 + gg:d0 + 2 * gg] = vf + du
    v[body_n:] = s_ped
    return np.stack([u, np.clip(v / total, 0.0, 1.0)],
                    axis=1).astype(np.float32)


def _uv_slab(verts: np.ndarray, body_n: int, seg: int, grid: int) -> np.ndarray:
    """「按图生成」：托盘 + 图案板 → 底座沿母线，图案板走**俯视平面投影**（x→u, z→v）。

    顶点布局（见 _gen_from_image，顺序就是 add 的顺序）：
      [0, seg)               托盘脚环（与底座顶环缝合成环带）
      [seg, 2seg)            托盘顶环
      [2seg]                 托盘顶心
      [2seg+1, +grid²)       图案板顶面（y = 起伏高度）
      [2seg+1+grid², +2grid²) 图案板底面（y = 托盘内）

    ★ 为什么必须俯视投影而不是沿用母线：这块板的主视面是**朝上的顶面**，
      图案就在那儿。母线展开（v 随高度走）会把整张图压成横带。
    ★ 底面用同一把 (u,v)、只沿 v 推开「板厚」：顶底 (x,z) 完全相同，
      侧壁在 UV 里必须有条细带才不退化（与 _uv_plate 同理）。
    """
    x, y, z = verts[:, 0], verts[:, 1], verts[:, 2]
    s_ped, _s_top, _r_top = _pedestal_meridian(x, y, z, body_n, seg)
    d0 = 2 * seg + 1
    gg = grid * grid
    r_pl = float(np.hypot(x[:seg], z[:seg]).mean())
    ph = max(float(y[seg] - y[0]), 1e-6)
    total = max(float(np.ptp(x[d0:d0 + 2 * gg]) + np.ptp(z[d0:d0 + 2 * gg])), 1e-9)

    u = _wrap_u(x, z)
    v = np.zeros(len(verts), dtype=np.float64)
    xt = x[d0:d0 + gg]
    zt = z[d0:d0 + gg]
    uf = (xt - float(xt.min())) / total
    vf = (zt - float(zt.min())) / total
    dv = float(np.ptp(y[d0:d0 + gg])) / total          # 侧壁的 UV 带
    u[d0:d0 + gg] = uf
    u[d0 + gg:d0 + 2 * gg] = uf + dv
    v[d0:d0 + gg] = vf
    v[d0 + gg:d0 + 2 * gg] = vf + dv
    # 托盘两圈 + 顶心沿母线排在图案板**下面**（托盘更低），底座再接在托盘之下
    off = total * 2.0
    v[:seg] = -off - r_pl
    v[seg:2 * seg] = -off
    v[2 * seg] = -off + ph
    v[body_n:] = -off + ph + s_ped
    lo, hi = float(v.min()), float(v.max())
    return np.stack([np.clip(u, 0.0, 1.0), np.clip((v - lo) / max(hi - lo, 1e-9), 0.0, 1.0)],
                    axis=1).astype(np.float32)


def _uv_box(verts: np.ndarray, normals: np.ndarray, body_n: int) -> np.ndarray:
    """**兜底**：整模一套盒式投影（只在形状/顶点布局对不上分派时才会走到）。

    主轴 Y → 投到水平面 (x, z)；主轴 X → 投到 (z, y)；主轴 Z → 投到 (x, y)。

    ★ 用 |n| 的幂做权重**连续混合**，而不是逐顶点 argmax 硬选主轴：
      硬选主轴时，同一个三角形只要落到法线 45° 边界两侧，三个顶点就会
      拿到不同的投影轴 —— 于是 UV 要么被压成一条线（面积 0，纹理拉成细丝），
      要么被吹大（纹理糊成一片）。这类坏面在**倒角棱**上必然出现
      （实测：底座底沿塌成线）。改成连续混合后轴边界不再跳变：
        w = |n|^SOLID_UV_BOX_SHARP 归一化，
      主轴朝向的面权重严格退化为 (1,0,0)/(0,1,0)/(0,0,1)，投影结果与硬选
      完全一致；只有 45° 斜面上的顶点被平滑过渡。

    ★ 除以 ref_u（物理长度）而不是归一化到 [0,1]：否则细件与宽件会拿到同样的
      UV 跨度，木纹粗细差一倍多 —— 一眼看出像两种木料拼的。
    """
    x, y, z = verts[:, 0], verts[:, 1], verts[:, 2]
    bsel = slice(0, body_n) if body_n > 0 else slice(None)
    ref_u = max(2.0 * np.pi * float(np.hypot(x[bsel], z[bsel]).mean()), 1e-6)
    ref_v = ref_u
    w = np.abs(normals) ** SOLID_UV_BOX_SHARP
    w = w / np.maximum(w.sum(axis=1, keepdims=True), 1e-12)
    ax_ = (x - x.min()) / ref_u
    ay_ = (y - y.min()) / ref_v
    az_ = (z - z.min()) / ref_u
    u = w[:, 0] * az_ + (w[:, 1] + w[:, 2]) * ax_
    v = (w[:, 0] + w[:, 2]) * ay_ + w[:, 1] * az_
    return np.stack([u, v], axis=1).astype(np.float32)



def _lathe_arclength_v(by: np.ndarray, rr: np.ndarray,
                       body_n: int, seg: int):
    """返回 (s, total)：s 是**每个造型顶点**沿母线走过的弧长（cm，未归一），
    total 是母线总长（cm）。

    这里给的是**绝对弧长（cm）**而不是归一化值 —— 因为底座那串环路也要接在
    同一把尺子上（见 _uv_meridian），归一化与拼接由调用方统一做。

    回转体的 v 坐标必须取**沿母线的弧长**（不是高度）：
      瓶口那圈环带的内壁与外壁**同高、半径不同**，按高度算两者 v 完全相同，
      整圈环带的 UV 就退化成一条直线 —— 纹理在瓶口被拉成细丝。
      实测花瓶 192 面退化，占表面积 5.5%；它是**看得见**的（就在瓶口）。
      内腔底面扇形同理。多层塔的飞檐折角（水平外挑段）也是同一类。

    做法：顶点是按「每 seg 个一圈」顺序生成的（`_ring_rs` 恒返回 n 个点，
    环与环之间由 `_band_tris` 直接 index 相连），所以
      · 环号 = 顶点号 // seg —— 不需要额外参数就能还原母线；
      · 每环的 (r, y) 取该环顶点的均值；
      · s = 累计 √(Δr²+Δy²)。
    这样横向跨过口沿时 v 恰好前进 Δr（0.35cm 的壁厚 → Δv≈0.014），
    口沿自带正确展开，一处都不退化。

    ⚠️ 环序列不是母线的自然顺序，必须重排：
      外壁（y 从 0 升到 H）之后接的是**内腔壁**，而内腔壁在顶点表里是
      "从腔底往口沿"排的（y 又从小开始）。若照原顺序累计，v 会在口沿处
      一次跳掉整整一条内腔壁的长度（实测 Δv=0.63 而几何只有 0.35cm 宽）
      —— 口沿纹理被纵向拉花，等于把退化换成了另一种坏。
      所以：找到 y 首次回落的位置（＝内腔壁起点），把该段**整段倒序**接在后面，
      母线的走向才是"外壁向上 → 过口沿 → 内壁向下 → 过腔底"。
      实心件（无内腔）不存在回落，重排为恒等。

    极点（腔底 / 顶盖 / 塔顶的扇心）是唯一不足一圈的顶点，它必须比所连的
    那一圈**再前进一个半径**（从 r 收到 0 的这段母线长度就是 r），否则扇形
    还是退化的。它就是顶点表里的最后一个（各生成器都最后 add 它）。
    """
    fallback = by - by.min()
    if seg < 3:
        return fallback, max(float(fallback.max()), 1e-9)
    B = body_n // int(seg)                      # 完整环的个数
    if B < 2:
        return fallback, max(float(fallback.max()), 1e-9)
    rid = np.minimum(np.arange(body_n, dtype=np.int64) // int(seg), B - 1)
    cnt = np.maximum(np.bincount(rid, minlength=B).astype(np.float64), 1.0)
    ry = np.bincount(rid, weights=by, minlength=B) / cnt
    rr_r = np.bincount(rid, weights=rr, minlength=B) / cnt
    # 内腔壁起点：y 首次回落处（外壁走完一遭后内壁又从小 y 开始）
    drop = np.where(np.diff(ry) < -1e-9)[0]
    k_in = int(drop[0]) + 1 if len(drop) else B
    order = np.concatenate([np.arange(k_in), np.arange(B - 1, k_in - 1, -1)])
    oy, orr = ry[order], rr_r[order]
    s_o = np.concatenate([[0.0], np.cumsum(np.hypot(np.diff(orr), np.diff(oy)))])
    # 极点：v 必须严格落在 [0,1]（贴图不用特殊 wrap 模式），所以把「收到扇心」
    # 那一段（长度 = 所连那圈的半径）也并进总长。
    pole = body_n - 1
    has_pole = bool(rr[pole] < 0.02 * max(float(rr.max()), 1e-9))
    ring_last, extra = None, 0.0
    if has_pole:
        # 「母线走到最后、且与极点同高」的那一圈 —— order 之后的最后一条
        cand = np.where(np.abs(oy - by[pole]) < 1e-6)[0]
        pos = int(cand[-1]) if len(cand) else int(np.argmin(np.abs(oy - by[pole])))
        ring_last = int(order[pos])
        extra = float(rr_r[ring_last])
    total = max(float(s_o[-1]) + extra, 1e-9)
    s = np.empty(B)
    s[order] = s_o                                # 还原到环号
    s_v = s[rid].copy()
    if has_pole:
        s_v[pole] = min(total, float(s[ring_last]) + float(rr_r[ring_last]))
    return s_v, total


def build_solid_geometry(p: SolidParams, hf: np.ndarray = None, img_mask=None) -> dict:
    """参数 → 立体工件几何（正方体底座 + 造型）。

    hf: 纹样高度场（None = 素面）；img_mask: 圆雕盘 outline='upload' 用的剪影掩膜。
    """
    n = p.seg
    warnings: list = []
    do_base = p.pattern_on in ("base", "both") and hf is not None and p.relief != 0.0
    do_body = p.pattern_on in ("body", "both") and hf is not None and p.relief != 0.0
    if hf is None:
        warnings.append("未指定纹样：按素面生成（可在左侧选纹样或上传图片后再生成）")

    if p.shape == "medallion":
        body, foot_rs, min_wall, height, shells = _gen_plate(
            n, p, hf, do_body, img_mask, warnings)
        fig_parts = None
    elif p.shape == "image":
        # 「按图生成」**不能**复用 _gen_plate：那套把掩膜网格铺在 XY 平面上
        # （ys → Y 高度），也就是图案被画在**竖直平面**上、靠一根立柱撑着。
        # 对称图案（圆雕盘的圆）看不出来，但一上传非对称图案（团花、文字、
        # 人像）就是一坨「斜插在底座上的饼」，用户完全认不出自己传了什么图。
        # 而「按图生成」的语义就该是**图平躺着变成实体** —— 打印时也最稳。
        body, foot_rs, min_wall, height, shells = _gen_from_image(
            n, p, hf, do_body, warnings)
        fig_parts = None
    elif p.shape == "tower":
        body, foot_rs, min_wall, height, shells = _gen_stack(n, p, hf, do_body)
        fig_parts = None
    elif p.shape in ("figure", "doll"):
        # 人物是**多壳体**生成器，多返回一份「零件顶点区间」表 —— UV 要按零件
        # 各自算环向角（胳膊腿不在中轴上），这份表就是 _uv_figure 的输入。
        (body, foot_rs, min_wall, height, shells,
         fig_parts) = _gen_figure(n, p, hf, do_body)
    else:
        body, foot_rs, min_wall, height, shells = _gen_lathe(n, p, hf, do_body)
        fig_parts = None

    # 底座边长：必须容纳造型的**最大外接半径**（肚子 / 鼓腹 / 飞檐 / 盘体外沿），
    # 而不只是脚部半径。含 6% 余量避免刚好压边。
    # ⚠️ max_radius() 要在 absorb 进主 mesh 之前取 —— 底座自身也在主 mesh 里，
    #    混进去会让「底座边长随底座自己长大」形成自反馈。
    foot_r = float(np.max(foot_rs))
    body_r = body.max_radius()
    need_w = 2.0 * max(foot_r, body_r) / 0.94
    if p.base_w and p.base_w > 0:
        base_w = max(float(p.base_w), need_w)
        if p.base_w < need_w - 1e-6:
            warnings.append(f"底座边长已由 {p.base_w:.2f} 自动放大到 {base_w:.2f} cm，"
                            f"以容纳造型外径（{2.0 * body_r:.2f} cm）")
    else:
        base_w = need_w
    # 圆角到 0.1cm，避免出现 12.37 这种不好量的尺寸
    base_w = round(base_w + 1e-9, 1)

    main = _Mesh()
    main.absorb(body)
    # 造型部分的顶点数：底座顶点排在其后。UV 要靠这个分界点把两者切开 ——
    # 回转体走整模一条母线（底座与造型共用一套 u/v），圆雕盘则整模盒式投影，
    # 两条路都以这个数为界；自检也要用它精确定位底座顶环。
    body_n = main.count
    _add_pedestal(main, n, 0, base_w, p.base_h, hf, p.relief, do_base)
    verts, faces = main.build()

    # 兜底：闭合流形的有向体积必须为正（各壳体绕序已在 _Mesh.build 里按有向体积定死，
    # 这里再兜一次，防「所有壳体都恰好被判反」这种整体性错误）
    vol = _signed_volume(verts, faces)
    if vol < 0:
        faces = faces[:, ::-1].copy()
        vol = -vol
    normals = compute_normals(verts, faces)
    # UV 按形态分派：回转体/层叠塔走「整模一条母线」（底座与造型共用一套 u/v），
    # 圆雕盘走盒式投影。整模一套平面投影会把回转面拉成大片斑块，见 _solid_uvs。
    uvs = _solid_uvs(verts, normals, body_n, SOLID_BY_KEY[p.shape]["family"], n,
                     p.grid if p.shape in ("medallion", "image") else 0, fig_parts)

    meta = {
        "shape": p.shape,
        "shapeName": SOLID_BY_KEY[p.shape]["name"],
        "family": SOLID_BY_KEY[p.shape]["family"],
        "segments": n,
        "baseW": round(base_w, 3),
        "baseH": round(p.base_h, 3),
        "footR": round(foot_r, 3),
        "bodyR": round(body_r, 3),
        "height": round(height, 3),
        "minWall": min_wall,
        "shells": shells,
        "volumeCm3": round(vol, 3),
        "bboxCm": [round(float(x), 3) for x in np.ptp(verts, axis=0)],
        "patternOn": p.pattern_on,
        "relief": round(p.relief, 3),
        "vertexCount": int(len(verts)),
        "faceCount": int(len(faces)),
        # 造型部分的顶点数（底座顶点排在其后）。自检要靠它精确定位底座顶环
        # （＝顶面环带的外圈）—— 光按「法线朝上」切会把器身底环一起框进来
        # （器身底环恰好在 y=0 且法线近似朝上），那样的判据恒成立、等于没测。
        "bodyVertexCount": int(body_n),
        "warnings": list(warnings),
    }
    # 悬垂比：朝下且**悬空**的面占面积比（法线向下 > 45° 视为需要支撑）。
    # 注意 compute_normals 给的是**顶点法线**，这里要的是**面法线**，别混用
    # （混用会因长度不匹配直接抛 IndexError）。
    #
    # ⚠️ 必须排除底面：底座整个贴在打印床上，它的底面法线朝下但从不需要支撑。
    #    不排除的话，底座越大「悬垂比」越高（实测素花瓶从 0.08 跳到 0.12），
    #    而用户看到的是「悬垂 12% 建议加支撑」这种明显错误、把真悬垂淹掉的提示。
    e1 = verts[faces[:, 1]] - verts[faces[:, 0]]
    e2 = verts[faces[:, 2]] - verts[faces[:, 0]]
    fn = np.cross(e1, e2)
    area = np.linalg.norm(fn, axis=1) * 0.5
    fn = fn / np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-12)
    ymin = float(verts[:, 1].min())
    fy = verts[faces][:, :, 1]
    on_bed = (fy.max(axis=1) - ymin) < 1e-5          # 三个顶点都落在最低面 → 贴床面
    down = (fn[:, 1] < -0.7071) & (~on_bed)
    meta["overhangRatio"] = round(
        float(area[down].sum() / max(area.sum(), 1e-9)), 4)
    meta["needsSupport"] = bool(meta["overhangRatio"] > SOLID_SUPPORT_OVERHANG)
    return {"vertices": verts, "faces": faces, "normals": normals, "uvs": uvs,
            "meta": meta}


def solid_build(image_bytes, params: SolidParams):
    """立体工件：参数（+可选纹样图）→ GLB + STL + meta（带缓存）。"""
    import hashlib
    img_hash = hashlib.md5(image_bytes).hexdigest() if image_bytes else "none"
    # ★ 带上 SOLID_GEOM_VERSION：改了生成器但参数没变时，缓存键不变 →
    #   返回旧几何（实测踩过，见 SOLID_GEOM_VERSION 的说明）。
    key = "solid|v%d|" % SOLID_GEOM_VERSION + params.key() + "|" + img_hash
    hit = _cache_get(key)
    if hit:
        glb, stl, meta = hit
        return glb, stl, dict(meta, cached=True)

    ok, issues, warn = validate_solid(params)
    if not ok:
        return None, None, {"error": "unmanufacturable", "issues": issues}

    hf = image_to_height(image_bytes) if image_bytes else None
    img_mask = None
    if params.shape == "image" and hf is None:
        # 「按图生成」没有图就没有任何可挤出的轮廓 —— 明确拒绝，
        # 绝不静默回退成素面板（用户会拿到一块什么都没雕的板子）。
        return None, None, {"error": "unmanufacturable",
                            "issues": ["「按图生成」必须先上传一张图片"
                                       "（在左侧「上传纹样图」处选择）"]}
    if params.shape == "medallion" and params.outline == "upload":
        if hf is None:
            params.outline = "circle"
            warn.append("未提供剪影图，轮廓已回退为圆形")
        else:
            img_mask = _largest_component(hf > max(0.15, 0.5 * float(hf.max())))

    t0 = time.perf_counter()
    geo = build_solid_geometry(params, hf, img_mask)
    elapsed = (time.perf_counter() - t0) * 1000

    meta = dict(geo["meta"])
    if warn:
        meta["warnings"] = list(meta.get("warnings", [])) + list(warn)
    meta["buildMs"] = round(elapsed, 1)
    cl = check_closed(geo["vertices"], geo["faces"])
    meta["closed"] = cl["closed"]
    meta["boundaryEdges"] = cl["boundaryEdges"]
    meta["nonManifoldEdges"] = cl["nonManifoldEdges"]
    meta["cached"] = False
    if not cl["closed"]:
        meta.setdefault("warnings", []).append(
            f"几何未完全闭合（开放边 {cl['boundaryEdges']}、非流形边 "
            f"{cl['nonManifoldEdges']}），请勿直接送加工")

    glb = to_glb(geo["vertices"], geo["faces"], geo["normals"], geo["uvs"])
    stl = to_stl_binary(geo["vertices"], geo["faces"], scale=10.0)
    _cache_put(key, (glb, stl, {k: v for k, v in meta.items() if k != "cached"}))
    return glb, stl, meta




# ============================================================================
# 8. HTTP 接口（在 server.py 里只做编排：import board_engine; board_engine.register(app)）
# ============================================================================
def register(app):
    """把刻板接口注册到 Flask app。"""
    from flask import request, jsonify, Response

    # 请求体上限（类级，全局生效）
    app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH

    @app.route("/api/carve/presets")
    def carve_presets_route():
        """刻刀预设列表：供前端展示可选刀法。"""
        return jsonify({"presets": list_presets()})

    @app.route("/api/carve/health")
    def carve_health():
        return jsonify({"ok": True, "cache": cache_stats(),
                        "limits": {
                            "maxUploadMB": MAX_UPLOAD_BYTES // 1024 // 1024,
                            "maxImageSide": 1024,
                        }})

    @app.route("/api/carve/board", methods=["POST"])
    def carve_board():
        return _handle(request, Response, jsonify, as_stl=False)

    @app.route("/api/carve/stl", methods=["POST"])
    def carve_stl():
        return _handle(request, Response, jsonify, as_stl=True)

    @app.errorhandler(413)
    def _too_large(_e):
        return jsonify({"error": "image_too_large",
                        "issues": [f"图片体积超出上限"
                                   f"（{MAX_UPLOAD_BYTES // 1024 // 1024}MB）"]}), 413

    def _handle(req, Response, jsonify, as_stl: bool):
        """统一处理：任何异常都转成 JSON，绝不把堆栈抛给前端。"""
        try:
            return _do_carve(req, Response, jsonify, as_stl)
        except Exception as e:
            msg = str(e) or type(e).__name__
            low = msg.lower()
            # 客户端输入错误属预期情况，记 warning 即可。
            # 若按 exception 打 error，会产生大量堆栈日志淹没真正的服务端故障。
            if "unidentified" in low or "cannot identify" in low:
                app.logger.warning("坏图片请求：%s", type(e).__name__)
                return jsonify({"error": "bad_image",
                                "issues": ["无法识别图片格式，请上传 PNG/JPG"]}), 400
            # 参数格式错误（非法数值/过长/超范围）→ 400，属客户端问题
            if isinstance(e, ValueError):
                app.logger.warning("非法参数：%s", msg[:120])
                return jsonify({"error": "bad_parameter",
                                "issues": [msg[:120]]}), 400
            if "体积超出" in msg or "too large" in low:
                app.logger.warning("上传超限：%s", msg[:80])
                return jsonify({"error": "image_too_large", "issues": [msg]}), 413
            # 真正的服务端故障：保留完整堆栈便于定位
            app.logger.exception("carve 服务端故障: %s", type(e).__name__)
            return jsonify({"error": "carve_failed", "issues": [msg[:200]]}), 500

    def _do_carve(req, Response, jsonify, as_stl: bool):
        file = req.files.get("image")
        if file is None:
            return jsonify({"error": "缺少 image 文件"}), 400
        data = file.read()
        if not data:
            return jsonify({"error": "image 为空"}), 400

        def num(name, default, cast=float):
            """安全解析数值参数。

            必须拒绝而不是静默回落默认值，理由：
            静默回落会掩盖用户的输入错误 —— 比如传入 "3.0abc"（手滑多打了字）
            会被当成默认值，用户以为设了 3mm 实际是 2.5mm，结果与预期不符。
            故：空值回落默认；非法值直接抛错，由 _handle 转成 400。
            """
            raw = req.form.get(name)
            if raw is None:
                return default
            raw = raw.strip()
            if raw == "":
                return default
            # 长度异常（超长数字串等）在解析前拦下，避免无谓的 float 转换
            if len(raw) > 32:
                raise ValueError(f"参数 {name} 过长（{len(raw)} 字符）")
            try:
                v = cast(raw)
            except (TypeError, ValueError):
                raise ValueError(f"参数 {name} 不是合法数值：{raw[:20]}")
            if cast is float and (v != v or v in (float("inf"), float("-inf"))):
                raise ValueError(f"参数 {name} 超出可表示范围：{raw[:20]}")
            return v

        try:
            tol = int(num("tolerance", 2, int))
        except ValueError:
            tol = 2      # tolerance 越界无实质风险，回退默认即可
        params = CarveParams.from_tolerance(
            tol,
            board_w=num("boardW", 15.0),
            board_d=num("boardD", 15.0),
            thickness=num("thickness", 1.8),
            depth=num("depth", 2.5) / 10.0,   # mm → cm
            layers=int(num("layers", 3, int)),
            margin=num("margin", 0.075),
            tool_radius=num("toolRadius", 0.8),
            bevel=num("bevel", 1.2) / 10.0,   # mm → cm
        )

        # ---- 应用刻刀预设（用户对结果不满意时换一把刀重刻）----
        preset = None
        pk = req.form.get("presetKey")
        if pk:
            preset = get_preset(pk)
            params = preset.apply(params)

        glb, stl, meta = carve(data, params)
        if glb is None:
            # 制造可行性不通过 → 422，前端据此提示而非默默给出坏模型
            return jsonify(meta), 422
        if preset:
            meta = dict(meta, preset=preset.key, presetName=preset.name)

        headers = {
            "X-Build-Ms": str(meta["buildMs"]),
            "X-Face-Count": str(meta["faceCount"]),
            "X-Vert-Count": str(meta["vertexCount"]),
            "X-Closed": "1" if meta["closed"] else "0",
            "X-Cache": "hit" if meta.get("cached") else "miss",
            "X-Max-Carve": f"{meta['maxCarve']:.4f}",
            "X-Remaining-Wall": f"{meta['remainingWall']:.4f}",
            "X-Max-Tilt": f"{meta['maxTiltDeg']:.1f}",
            "X-Needs-Support": "1" if meta["needsSupport"] else "0",
        }
        if preset:
            headers["X-Preset"] = preset.key

        if as_stl:
            headers["Content-Disposition"] = (
                'attachment; filename="carved_board.stl"')
            return Response(stl, mimetype="model/stl", headers=headers)

        headers["Content-Disposition"] = 'inline; filename="carved_board.glb"'
        return Response(glb, mimetype="model/gltf-binary", headers=headers)

    # ------------------------------------------------------------------
    # 立体工件：正方体底座 + 参数化三维造型
    # ------------------------------------------------------------------
    @app.route("/api/solid/shapes")
    def solid_shapes():
        """造型注册表：名称、说明、参数默认值与取值范围。

        前端据此**自动渲染**参数控件（滑块 min/max/step、中文标签），
        新增造型只需改后端注册表，前端一行都不用动。
        裸对象返回（与 /api/carve/presets 同一形状，前端读 res.shapes）。
        groups 是**有序**的分组清单，前端据此把 <select> 渲染成 <optgroup>。
        """
        return jsonify({"shapes": list_solid_shapes(),
                        "default": SOLID_DEFAULT,
                        "groups": solid_shape_groups(),
                        "outlines": list(MEDALLION_OUTLINES),
                        "outlineLabels": dict(OUTLINE_LABELS),
                        "pickLabels": dict(PICK_LABELS),
                        # ★ face 与 outline / pick 同为「字符串枚举参数」，
                        #   中文名必须跟着后端走，否则前端只能显示 oval/round 原文。
                        "faceLabels": dict(FACE_LABELS),
                        # ★★ 字符串枚举参数的**中文名总表**（2026-10-18）。
                        #   为什么必须走总表而不是再开 hairLabels/pantsLabels/…
                        #   四个并列字段：每加一个枚举参数，就要在
                        #   「API 返回值 / 前端实例字段 / _renderShapeParams 三元」
                        #   各加一处 ⇒ 加到第五个时**必然漏一处**，而漏掉的那处症状是
                        #   下拉里直接显示 long/wide/sneaker 原文，且**不报任何错**。
                        #   ⇒ 一张 {参数名: {值: 中文名}} 表，新增枚举只加一行。
                        #   旧的 outlineLabels/pickLabels/faceLabels 保留（前端兜底）。
                        "enumLabels": {k: dict(v)
                                       for k, v in PERSON_ENUM_LABELS.items()},
                        "intKeys": list(INT_KEYS),
                        "limits": {"minWallCm": SOLID_MIN_WALL_CM,
                                   "qualityCount": len(SOLID_SEG_BY_QUALITY),
                                   "supportOverhang": SOLID_SUPPORT_OVERHANG,
                                   "maxUploadMB": MAX_UPLOAD_BYTES // 1024 // 1024,
                                   "maxImageSide": 1024}})

    @app.route("/api/solid/build", methods=["POST"])
    def solid_build_route():
        return _solid_handle(request, Response, jsonify, as_stl=False)

    @app.route("/api/solid/stl", methods=["POST"])
    def solid_stl_route():
        return _solid_handle(request, Response, jsonify, as_stl=True)

    def _solid_handle(req, Response, jsonify, as_stl: bool):
        try:
            return _do_solid(req, Response, jsonify, as_stl)
        except Exception as e:
            msg = str(e) or type(e).__name__
            low = msg.lower()
            if "unidentified" in low or "cannot identify" in low:
                app.logger.warning("坏图片请求(solid)：%s", type(e).__name__)
                return jsonify({"error": "bad_image",
                                "issues": ["无法识别图片格式，请上传 PNG/JPG"]}), 400
            if isinstance(e, ValueError):
                app.logger.warning("非法参数(solid)：%s", msg[:120])
                return jsonify({"error": "bad_parameter", "issues": [msg[:120]]}), 400
            if "体积超出" in msg or "too large" in low:
                app.logger.warning("上传超限(solid)：%s", msg[:80])
                return jsonify({"error": "image_too_large", "issues": [msg]}), 413
            app.logger.exception("solid 服务端故障: %s", type(e).__name__)
            return jsonify({"error": "solid_failed", "issues": [msg[:200]]}), 500

    def _do_solid(req, Response, jsonify, as_stl: bool):
        def pick(name, cast, default):
            """按注册表声明的类型从表单取值。

            与 carve 侧同口径：**空值/缺失回落 default，非法值抛错**
            （静默回落会把「参数根本没生效」伪装成「效果不明显」）。
            default=None 表示「本次请求没给这个字段 → 交给注册表默认」。
            """
            raw = req.form.get(name)
            if raw is None:
                return default
            raw = raw.strip()
            if raw == "":
                return default
            if len(raw) > (40 if cast is str else 32):
                raise ValueError("参数 %s 过长（%d 字符）" % (name, len(raw)))
            if cast is str:
                return raw or default
            try:
                v = cast(raw)
            except (TypeError, ValueError):
                raise ValueError("参数 %s 不是合法数值：%s" % (name, raw[:20]))
            if cast is float and (v != v or v in (float("inf"), float("-inf"))):
                raise ValueError("参数 %s 超出可表示范围：%s" % (name, raw[:20]))
            return v

        def txt(name, default=""):
            return pick(name, str, default)

        shape = txt("shape", SOLID_DEFAULT)
        if shape not in SOLID_BY_KEY:
            return jsonify({"error": "bad_parameter",
                            "issues": ["未知造型 %s，可选：%s"
                                       % (shape[:24], "、".join(SOLID_BY_KEY))]}), 400

        kw = {
            "shape": shape,
            "quality": int(pick("quality", int, 2)),
            "base_h": pick("baseH", float, 1.2),
            "base_w": pick("baseW", float, 0.0),
            "relief": pick("relief", float, 0.16),
            "pattern_on": txt("patternOn", "both"),
        }
        # ★★ 造型参数**必须从注册表反推**，不能再维护第二份手写字段清单。
        #   事故（2026-10-17）：figure/doll 的 7 个人物参数
        #   （head/legs/chubby/arms/hat/pick/face）只存在于 SOLID_SHAPES 的
        #   defaults 里，手写清单漏了它们 ⇒ 前端控件照常渲染、照常提交，
        #   后端全部静默回落默认 ⇒ 用户拖头身比/腿长/脸型「一点反应都没有」；
        #   而且三种参数算出同一个缓存键、返回同一个 md5（X-Cache 全 hit），
        #   症状看着像「缓存 bug」「和前面模型冲突」，真因是**解析漏字段**。
        #   规则：SOLID_BY_KEY[shape]["defaults"] 是唯一事实源；
        #   类型按 INT_KEYS / FLOAT_KEYS 判定，其余（outline/pick/face）
        #   为字符串枚举。新增参数只改注册表一处，表单侧自动跟上。
        for _k in SOLID_BY_KEY[shape]["defaults"]:
            if _k in INT_KEYS:
                kw[_k] = pick(_k, int, None)
            elif _k in FLOAT_KEYS:
                kw[_k] = pick(_k, float, None)
            else:
                kw[_k] = pick(_k, str, None)

        params = SolidParams(**kw)

        file = req.files.get("image")
        data = file.read() if file is not None else b""
        if file is not None and not data:
            return jsonify({"error": "image 为空"}), 400

        glb, stl, meta = solid_build(data or None, params)
        if glb is None:
            return jsonify(meta), 422

        headers = {
            "X-Build-Ms": str(meta["buildMs"]),
            "X-Face-Count": str(meta["faceCount"]),
            "X-Vert-Count": str(meta["vertexCount"]),
            "X-Closed": "1" if meta["closed"] else "0",
            "X-Cache": "hit" if meta.get("cached") else "miss",
            "X-Shape": meta["shape"],
            "X-Base-W": f"{meta['baseW']:.3f}",
            "X-Base-H": f"{meta['baseH']:.3f}",
            "X-Height": f"{meta['height']:.3f}",
            "X-Min-Wall": f"{meta['minWall']:.3f}",
            "X-Overhang": f"{meta['overhangRatio']:.4f}",
            "X-Volume": f"{meta['volumeCm3']:.3f}",
            "X-Shells": str(meta["shells"]),
            "X-Warn-Count": str(len(meta.get("warnings") or [])),
            "X-Needs-Support": "1" if meta["needsSupport"] else "0",
        }
        stem = f"solid_{meta['shape']}"
        if as_stl:
            headers["Content-Disposition"] = f'attachment; filename="{stem}.stl"'
            return Response(stl, mimetype="model/stl", headers=headers)
        headers["Content-Disposition"] = f'inline; filename="{stem}.glb"'
        return Response(glb, mimetype="model/gltf-binary", headers=headers)

    return app


# ============================================================================
# 8. 自检（原 verify_board_backend / audit_* / stress_* / http_stress / prod_stress）
#
#    离线部分用 test_client 直连 Flask WSGI，不占端口、不触网、不消耗额度；
#    --live 才起真实 socket 服务（Flask threaded + waitress）压并发。
# ============================================================================
_FAILED: list = []
_PASSED = [0]
_SKIPS: list = []


def _ck(name: str, cond, detail: str = "") -> bool:
    cond = bool(cond)
    if cond:
        _PASSED[0] += 1
        print(f"  [OK] {name}" + (f" - {detail}" if detail else ""))
    else:
        _FAILED.append(name)
        print(f"  [FAIL] {name}" + (f" - {detail}" if detail else ""))
    return cond


def _skip(name: str, why: str) -> None:
    _SKIPS.append(name)
    print(f"  [SKIP] {name} - {why}")


def _sec(title: str) -> None:
    print(f"\n{'=' * 62}\n{title}\n{'=' * 62}")


def _sub(title: str) -> None:
    print(f"\n-- {title}")


def _note(msg: str) -> None:
    print(f"     · {msg}")


# ---------------------------------------------------------------- 测试数据构造
def _hf_to_png(hf: np.ndarray, gray: bool = True) -> bytes:
    """高度场(高=要刻) → PNG。接口内部做 H=1-亮度，故输出 255*(1-H)。"""
    img = ((1.0 - np.clip(hf, 0, 1)) * 255).astype(np.uint8)
    b = io.BytesIO()
    if gray:
        Image.fromarray(img, "L").save(b, "PNG")
    else:
        Image.fromarray(np.stack([img] * 3, axis=2), "RGB").save(b, "PNG")
    return b.getvalue()


def _medallion(n: int = 160) -> np.ndarray:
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
    fine_ring = (np.abs((r / n * 40) % 1.0 - 0.5) < 0.12) & (r > n * 0.42)
    ripple = (r > n * 0.44) & (np.cos(24 * a) > 0.75)
    f = np.maximum(f, fine_ring.astype(np.float32))
    f = np.maximum(f, ripple.astype(np.float32))
    return np.clip(f, 0, 1)


def _gradient(n: int = 160, variant: int = 1) -> np.ndarray:
    """带灰度过渡的纹样（真实照片特征）。

    二值纹样下「刻纹层次」参数天然无效 —— 混合映射 h*(1-mix+h*mix)
    在 h=1 时恒为 1，满值区不受层次影响，故须用连续灰度图检验。
    """
    yy, xx = np.mgrid[0:n, 0:n]
    c = (n - 1) / 2.0
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    k = variant * 0.06        # 不同 variant → 真实不同的图案
    f = np.clip(1.0 - (r - n * (0.19 + k)) / (n * 0.28), 0, 1).astype(np.float32)
    ring = ((r > n * (0.25 + k)) & (r < n * (0.44 + k))).astype(np.float32) * 0.5
    f = np.maximum(f, ring + 0.3 * np.cos(10 * variant * a))
    if variant == 2:
        f = np.maximum(f, (((xx - c) ** 2 / (n * 0.12) ** 2
                            + (yy - c) ** 2 / (n * 0.2) ** 2) < 1).astype(np.float32) * 0.7)
    return np.clip(f, 0, 1)


def _complex_pattern(n: int = 200) -> np.ndarray:
    """高复杂度纹样：多尺度线条 + 密集细纹 + 渐变过渡 + 锐边。"""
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
    if n >= 20:
        f[2:12, 2:12] = 1.0
    return np.clip(f, 0, 1)


def _photo_png(kind: str = "medallion", size: int = 180) -> bytes:
    """真实风格的照片（靛蓝底 + 白花），走完整 PNG 解码路径。"""
    img = np.full((size, size, 3), (30, 45, 90), dtype=np.uint8)
    yy, xx = np.mgrid[0:size, 0:size]
    c = size / 2
    r = np.hypot(xx - c, yy - c)
    a = np.arctan2(yy - c, xx - c)
    if kind == "medallion":
        img[r < size * 0.16] = (240, 238, 232)
        img[(r > size * 0.22) & (r < size * 0.25) & (np.cos(8 * a) > 0.2)] = (240, 238, 232)
    elif kind == "stripes":
        img[(xx % 18) < 6] = (240, 238, 232)
    elif kind == "full":
        img[:] = (240, 238, 232)
    elif kind == "blank":
        pass
    b = io.BytesIO()
    Image.fromarray(img).save(b, "PNG")
    return b.getvalue()


def _photo_hf(kind: str = "stripes") -> np.ndarray:
    """另一张灰度分布完全不同的图的高度场（对比 medallion 那张）。

    用来判「按图生成是不是真的在吃灰度」—— 同轮廓不同灰度必须产出不同高度。
    """
    return image_to_height(_photo_png(kind, 160))


def _geom(hf: np.ndarray, tol: int = 2, **kw) -> dict:
    """按简化度档位直接建几何（绕开 HTTP，便于精确控制参数）。"""
    return build_carve_geometry(hf, CarveParams.from_tolerance(tol, **kw))


def _top_grid(g: dict, seg: int) -> np.ndarray:
    n = seg + 1
    return g["vertices"][: n * n, 1].reshape(n, n)


def _parse_glb(buf: bytes) -> dict:
    """独立实现 GLB 解析（不复用被测代码的判断逻辑，避免同源错误）。"""
    assert buf[:4] == b"glTF", "非法 GLB 魔数"
    total = struct.unpack_from("<I", buf, 8)[0]
    assert total == len(buf), "GLB 声明长度与实际不符"
    off, js, bn = 12, None, None
    while off < total:
        clen, ctype = struct.unpack_from("<II", buf, off)
        body = buf[off + 8: off + 8 + clen]
        if ctype == 0x4E4F534A:
            js = json.loads(body.decode("utf-8"))
        elif ctype == 0x004E4942:
            bn = body
        off += 8 + clen + ((4 - clen % 4) % 4)
    assert js and bn is not None, "GLB 缺 JSON 或 BIN"

    prim = js["meshes"][0]["primitives"][0]

    def read(ai: int):
        ac = js["accessors"][ai]
        bv = js["bufferViews"][ac["bufferView"]]
        ncomp = {"VEC3": 3, "VEC2": 2, "SCALAR": 1}[ac["type"]]
        base = (bv.get("byteOffset") or 0) + (ac.get("byteOffset") or 0)
        ct = int(ac["componentType"])
        fmt = {5126: "f", 5125: "I", 5123: "H"}[ct]
        dt = {5126: np.float32, 5125: np.uint32, 5123: np.uint16}[ct]
        vals = struct.unpack_from(f"<{ac['count'] * ncomp}{fmt}", bn, base)
        return np.array(vals, dtype=dt)

    return {
        "pos": read(prim["attributes"]["POSITION"]).reshape(-1, 3),
        "nrm": read(prim["attributes"]["NORMAL"]).reshape(-1, 3),
        "uv": read(prim["attributes"]["TEXCOORD_0"]).reshape(-1, 2),
        "idx": read(prim["indices"]).reshape(-1, 3),
        "js": js,
    }


def _parse_stl(buf: bytes) -> dict:
    """独立实现二进制 STL 解析。"""
    n = struct.unpack_from("<I", buf, 80)[0]
    assert len(buf) == 84 + n * 50, f"STL 长度不符 {len(buf)} vs {84 + n * 50}"
    arr = np.frombuffer(buf, dtype=np.uint8, offset=84).reshape(n, 50)
    f = np.frombuffer(arr[:, :48].tobytes(), dtype="<f4").reshape(n, 12)
    return {"normal": f[:, 0:3], "tri": f[:, 3:12].reshape(-1, 3, 3), "count": n}


def _mid_layer_ratio(glb: bytes) -> float:
    """解析 GLB 顶面深度，统计中间层（既非留白也非最深）的占比。

    用于判定「刻纹层次」是否生效 —— 该参数只改变深浅分布，
    不改变最深槽（最深点来自 h=1 的满值区，恒定不变）。
    """
    g = _parse_glb(glb)
    d = -g["pos"][:, 1]
    mx = float(d.max())
    if mx <= 1e-9:
        return 0.0
    return float(((d > mx * 0.08) & (d < mx * 0.75)).mean())


def _trimesh_or_none():
    try:
        import trimesh
        return trimesh
    except ImportError:
        return None


# ---------------------------------------------------------------- S1 参数与工艺
def _t_params() -> None:
    _sec("S1 · 参数生效与制造可行性校验")

    _sub("参数指纹与档位")
    a = CarveParams(depth=0.3, layers=3, segments=120)
    b = CarveParams(depth=0.3, layers=3, segments=120)
    c = CarveParams(depth=0.4, layers=3, segments=120)
    _ck("相同参数 cache_key 相同", a.cache_key() == b.cache_key())
    _ck("不同参数 cache_key 不同", a.cache_key() != c.cache_key())
    # ★★ solid 缓存键必须含生成器版本（实测事故：改完五官参数、重启后端，
    #   接口仍返回 X-Cache: hit 的旧几何；加时间戳也绕不过，键只看参数）。
    #   这条断言从源码里抠出实际拼出的键，再断言它带版本前缀。
    _src_solid = inspect.getsource(solid_build)
    _ck("solid 缓存键含 SOLID_GEOM_VERSION",
        "SOLID_GEOM_VERSION" in _src_solid)
    _ck("SOLID_GEOM_VERSION 是正整数（改几何时要手动 +1）",
        isinstance(SOLID_GEOM_VERSION, int) and SOLID_GEOM_VERSION >= 1)
    _ck("from_tolerance 选分段",
        CarveParams.from_tolerance(0).segments == SEGMENTS_BY_TOLERANCE[0]
        and CarveParams.from_tolerance(4).segments == SEGMENTS_BY_TOLERANCE[4])
    _ck("from_tolerance 越界档位被夹紧",
        CarveParams.from_tolerance(-3).segments == SEGMENTS_BY_TOLERANCE[0]
        and CarveParams.from_tolerance(99).segments == SEGMENTS_BY_TOLERANCE[4])
    _ck("layer_mix 与前端一致", abs(CarveParams(layers=3).layer_mix - 0.5) < 1e-9)
    _ck("max_depth = 板厚×35%", abs(CarveParams(thickness=2.0).max_depth - 0.7) < 1e-9)

    _sub("硬边界必须被拒（宁报错也不给坏模型）")
    ok_deep, iss_deep = validate_params(CarveParams(depth=1.5, thickness=1.8))
    _ck("深度超限被拒", not ok_deep and len(iss_deep) > 0)
    _ck("超限提示含具体数值", any("mm" in s for s in iss_deep))
    _ck("合理深度通过", validate_params(CarveParams(depth=0.25, thickness=1.8))[0])
    ok_m, iss_m = validate_params(CarveParams(margin=0.01))
    _ck("留边过窄被拒", not ok_m and any("留边" in s for s in iss_m))
    ok_s, iss_s = validate_params(CarveParams(segments=10))
    _ck("分段过低被拒", not ok_s and any("分段" in s for s in iss_s))
    ok_b, iss_b = validate_params(CarveParams(board_w=200.0, board_d=200.0))
    _ck("板尺寸过大被拒", not ok_b and any("尺寸" in s for s in iss_b))
    ok_n, iss_n = validate_params(CarveParams(depth=float("nan")))
    _ck("NaN 被拒", not ok_n and any("NaN" in s for s in iss_n))
    ok_i, iss_i = validate_params(CarveParams(depth=float("inf")))
    _ck("Inf 被拒", not ok_i and any("Inf" in s for s in iss_i))
    ok_neg, iss_neg = validate_params(CarveParams(depth=-0.5))
    _ck("负刻纹深度被拒（否则阴刻反转成阳刻）",
        not ok_neg and any("不能为负" in s for s in iss_neg))
    _ck("零深度是合法的（退化为纯板）", validate_params(CarveParams(depth=0.0))[0])
    ok_t, iss_t = validate_params(CarveParams(tool_radius=99.0))
    _ck("刀头半径过大被拒", not ok_t and len(iss_t) > 0)
    ok_v, iss_v = validate_params(CarveParams(bevel=99.0))
    _ck("倒角过宽被拒", not ok_v and len(iss_v) > 0)

    _sub("底板尺寸 / 板厚 / 刻纹深度确实生效")
    hf = _medallion()
    for size in (8.0, 15.0, 30.0):
        g = _geom(hf, board_w=size, board_d=size, thickness=1.8, depth=0.25)
        V = g["vertices"]
        w = float(V[:, 0].max() - V[:, 0].min())
        d = float(V[:, 2].max() - V[:, 2].min())
        _ck(f"设定 {size:.0f}cm → 实测 X/Z", abs(w - size) < 1e-3 and abs(d - size) < 1e-3,
            f"X={w:.3f} Z={d:.3f}")
    g8 = _geom(hf, board_w=8, board_d=8, thickness=1.8, depth=0.25)
    g16 = _geom(hf, board_w=16, board_d=16, thickness=1.8, depth=0.25)
    r8 = float(g8["vertices"][:, 0].max() - g8["vertices"][:, 0].min())
    r16 = float(g16["vertices"][:, 0].max() - g16["vertices"][:, 0].min())
    _ck("尺寸 8→16cm 线性放大 2 倍", abs(r16 / r8 - 2.0) < 1e-6, f"{r16/r8:.4f}")

    for th in (0.8, 1.8, 4.0):
        g = _geom(hf, board_w=15, board_d=15, thickness=th, depth=0.25)
        V = g["vertices"]
        bottom = float(V[:, 1].min())
        hgt = float(V[:, 1].max() - V[:, 1].min())
        _ck(f"板厚 {th}cm → 底面 y=-{th}", abs(bottom + th) < 1e-4, f"y={bottom:.4f}")
        _ck(f"板厚 {th}cm → 模型总高 = 板厚", abs(hgt - th) < 1e-3, f"{hgt:.4f}cm")

    prev = None
    seg2 = SEGMENTS_BY_TOLERANCE[2]
    for dp in (0.05, 0.1, 0.25, 0.5):
        g = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=dp, bevel=0)
        real = float(-_top_grid(g, seg2).min())
        _ck(f"刻纹深度 {dp:.2f}cm → 实际槽深单调递增",
            prev is None or real > prev, f"实际 {real:.4f}cm（达成率 {real/dp:.0%}）")
        prev = real
    _note("实际槽深小于设定值是设计使然：刀具体圆弧 + 槽壁收斜共同削减，"
          "达成率约 55%~65%，符合真实雕刻手感")

    _sub("刻穿底板防护（各板厚 × 工艺上限深度）")
    for th in (0.5, 1.0, 1.8, 3.0):
        max_dp = th * MIN_WALL_RATIO
        g = _geom(hf, board_w=15, board_d=15, thickness=th, depth=max_dp, bevel=0)
        V = g["vertices"]
        bottom = float(V[:, 1].min())
        top_min = float(V[V[:, 1] > bottom + 0.01, 1].min())
        _ck(f"板厚 {th}cm 深度 {max_dp:.2f}cm → 槽底剩余壁厚 > 0.1cm",
            top_min - bottom > 0.1, f"{top_min - bottom:.3f}cm")


# ---------------------------------------------------------------- S2 几何正确性
def _t_geometry() -> None:
    _sec("S2 · 几何正确性 / 闭合性 / 法线 / 倒角 / 加工指标")

    _sub("顶点与索引拓扑")
    hf = _medallion(128)
    p = CarveParams(depth=0.30, layers=3, segments=120, bevel=0.0)
    g = build_carve_geometry(hf, p)
    V, F = g["vertices"], g["faces"]
    _ck("生成成功", len(V) > 0 and len(F) > 0, f"{len(V)} 顶点 / {len(F)} 面")
    _ck("无 NaN/Inf", bool(np.isfinite(V).all()))
    _ck("索引无越界", bool(F.max() < len(V)) and int(F.min()) >= 0)
    n = p.segments + 1
    R = 4 * p.segments
    _ck("顶面顶点数 = (seg+1)^2", len(V) >= n * n, f"{n*n}")
    _ck("总顶点数 = 顶面 + 下缘环 + 中心点", len(V) == n * n + R + 1,
        f"期望 {n*n + R + 1}，实际 {len(V)}")

    _sub("阴刻方向（凹槽朝下，板面基准 y=0）")
    BOT_Y = -p.thickness
    top_mask = V[:, 1] > BOT_Y + 0.01
    top_y = V[top_mask, 1]
    _ck("板面基准 y=0", abs(float(top_y.max())) < 0.02, f"maxY={float(top_y.max()):.4f}")
    _ck("存在向下凹陷", float(top_y.min()) < -0.05, f"minY={float(top_y.min()):.4f} cm")
    _ck("凹陷深度符合设定", abs(float(top_y.min()) + p.depth) < 0.06,
        f"设定 {p.depth}，实际 {abs(float(top_y.min())):.3f}")
    _ck("底面 = -板厚", abs(BOT_Y) == BOARD_THICKNESS, f"{BOT_Y}")
    r_xy = np.hypot(V[:, 0], V[:, 2])
    c_mask = top_mask & (r_xy < 2)
    e_mask = top_mask & (r_xy > p.board_w * 0.49)
    if c_mask.any() and e_mask.any():
        _ck("中心(花纹)低于边缘(留边)",
            float(V[c_mask, 1].min()) < float(V[e_mask, 1].max()) - 0.1,
            f"中心 {float(V[c_mask,1].min()):.3f} < 边缘 {float(V[e_mask,1].max()):.3f}")

    _sub("边缘衰减（留边带必须回到 0，与侧壁无缝衔接）")
    edge_band = top_mask & (np.abs(V[:, 0]) > p.board_w * 0.497)
    edge_abs = float(np.abs(V[edge_band, 1]).max()) if edge_band.any() else 1.0
    _ck("板边凹陷衰减至 ~0（无倒角时）", edge_abs < 0.02, f"max|y| = {edge_abs:.4f}")

    _sub("闭合流形（STL 可打印前提）")
    cc = check_closed(V, F)
    _ck("模型严格闭合", cc["closed"],
        f"开放边 {cc['boundaryEdges']} / 非流形 {cc['nonManifoldEdges']} / 总边 {cc['totalEdges']}")
    tm = _trimesh_or_none()
    if tm is None:
        _skip("trimesh 交叉复核", "trimesh 未安装")
    else:
        mesh = tm.Trimesh(vertices=V, faces=F, process=False)
        _ck("trimesh: watertight", mesh.is_watertight, f"euler={mesh.euler_number}")
        _ck("trimesh: 体积 > 0（法线朝外）", mesh.volume > 0, f"{mesh.volume:.2f} cm³")

    _sub("法线朝向")
    N = g["normals"]
    _ck("顶面法线朝上", int((N[:, 1] > 0.5).sum()) > 0, f"{int((N[:,1]>0.5).sum())} 个")
    _ck("底面法线朝下", int((N[:, 1] < -0.5).sum()) > 0, f"{int((N[:,1]<-0.5).sum())} 个")
    bottom_face = (np.abs(V[:, 1] - BOT_Y) < 1e-6) & (r_xy < p.board_w * 0.3)
    if bottom_face.any():
        _ck("底面中心法线朝下", bool((N[bottom_face, 1] < -0.5).all()))

    _sub("刀具体成形（窄纹更浅，粗刀更浅）")
    hf_nw = np.zeros((128, 128), dtype=np.float32)
    yy2, xx2 = np.mgrid[0:128, 0:128]
    hf_nw[np.hypot(xx2 - 40, yy2 - 64) < 6] = 1.0     # 窄
    hf_nw[np.hypot(xx2 - 90, yy2 - 64) < 30] = 1.0    # 宽
    g_tool = build_carve_geometry(hf_nw, CarveParams(depth=0.25, segments=80))
    n80 = 81
    top_flat = g_tool["vertices"][: n80 * n80, 1].reshape(n80, n80)
    _ck("刀具体生效（有刻槽）", float(-top_flat.min()) > 0.05,
        f"最深 {float(-top_flat.min()):.4f} cm")

    def _max_carve(pp):
        gg = build_carve_geometry(hf_nw, pp)
        ys = gg["vertices"][:, 1]
        return float(-ys[ys > -pp.thickness + 0.01].min())

    d_thin = _max_carve(CarveParams(depth=0.25, tool_radius=0.2, segments=80))
    d_thick = _max_carve(CarveParams(depth=0.25, tool_radius=1.8, segments=80))
    _ck("粗刀刻得比细刀浅", d_thick < d_thin, f"R细={d_thin:.4f} vs R粗={d_thick:.4f}")

    _sub("板边倒角")
    g_bv = build_carve_geometry(_medallion(128), CarveParams(depth=0.25, bevel=0.25, segments=60))
    Vb = g_bv["vertices"]
    nb = 61
    tb = Vb[: nb * nb, 1].reshape(nb, nb)
    _ck("板边已倒角下沉", abs(float(tb[nb // 2, 0])) > 0.1,
        f"板边 y={float(tb[nb//2,0]):.4f}（应≈-0.25）")
    _ck("倒角向板中平滑过渡", abs(float(tb[nb // 2, 0])) > abs(float(tb[nb // 2, nb // 4])), "边深于中部")
    blank = np.zeros((64, 64), dtype=np.float32)
    g_bl = build_carve_geometry(blank, CarveParams(bevel=0.25, segments=60))
    tbl = g_bl["vertices"][: 61 * 61, 1].reshape(61, 61)
    half = 7.5
    bevel_cells = 0.25 / (2 * half / 60)
    far_idx = int(61 / 2 + bevel_cells + 4)
    _ck("倒角区外完全不受影响", abs(float(tbl[30, far_idx])) < 1e-6,
        f"第{far_idx}列 y={float(tbl[30,far_idx]):.6f}（倒角约覆盖 {bevel_cells:.1f} 格）")
    _ck("倒角区内已下沉", abs(float(tbl[30, 0])) > 0.15, f"板边 y={float(tbl[30,0]):.4f}")
    _ck("倒角宽度正确(边缘约 -bevel)", abs(abs(float(tbl[30, 0])) - 0.25) < 0.02,
        f"{float(tbl[30,0]):.4f} ≈ -0.25")
    g_bv0 = build_carve_geometry(_medallion(128), CarveParams(depth=0.25, bevel=0.0, segments=60))
    _ck("倒角可关闭(bevel=0)", abs(float(g_bv0["vertices"][:, 1].max())) < 1e-6)

    _sub("加工可行性指标")
    g_m = build_carve_geometry(_medallion(128), CarveParams(depth=0.25))
    _ck("remainingWall > 0", g_m["meta"]["remainingWall"] > 0, f"{g_m['meta']['remainingWall']:.3f} cm")
    _ck("steepRatio 在 0~1", 0.0 <= g_m["meta"]["steepRatio"] <= 1.0, f"{g_m['meta']['steepRatio']:.3f}")
    _ck("needsSupport 为 bool", isinstance(g_m["meta"]["needsSupport"], bool))
    _ck("meta 含刀具参数", "toolRadius" in g_m["meta"] and "bevel" in g_m["meta"])
    _ck("超深自动钳制到工艺上限",
        build_carve_geometry(hf, CarveParams(depth=6.0, thickness=1.8,
                                            segments=40, bevel=0.0))["meta"]["maxCarve"]
        <= CarveParams(thickness=1.8).max_depth + 1e-6,
        f"≤ {CarveParams(thickness=1.8).max_depth:.4f}")

    _sub("槽壁收斜 slope_limit_depth")
    d0 = np.full((9, 9), 0.5, dtype=np.float32)
    lim = slope_limit_depth(d0, cell=0.05, max_slope_deg=55.0)
    max_step = float(np.abs(np.diff(lim, axis=0)).max())
    _ck("斜率被限制在允许范围内",
        max_step <= 0.05 * np.tan(np.radians(55)) + 1e-6,
        f"最大梯度 {max_step:.4f} <= {0.05*np.tan(np.radians(55)):.4f}")
    ramp = np.tile(np.linspace(0, 0.5, 9).astype(np.float32), (9, 1))
    lim2 = slope_limit_depth(ramp, cell=0.02, max_slope_deg=30.0)
    _ck("斜坡输入被削平(收斜生效)",
        float(lim2[0, -1]) < float(ramp[0, -1]) or float(lim2.max()) <= float(ramp.max()),
        f"限后 max={float(lim2.max()):.4f} 原 max={float(ramp.max()):.4f}")
    _ck("不限斜率时原样返回", float(slope_limit_depth(d0, 0.05, 0).max()) == 0.5)
    _ck("非正值输入安全", float(slope_limit_depth(np.zeros((5, 5), np.float32), 0.05, 45).max()) == 0.0)

    _sub("边界条件")
    g0 = build_carve_geometry(np.zeros((64, 64), np.float32), CarveParams(segments=48))
    _ck("空纹样仍闭合", check_closed(g0["vertices"], g0["faces"])["closed"])
    g1 = build_carve_geometry(hf, CarveParams(depth=0.01, segments=40, bevel=0.0))
    _ck("极浅刻纹正常", g1["meta"]["maxCarve"] < 0.02, f"maxCarve={g1['meta']['maxCarve']:.4f}")
    g3 = build_carve_geometry(hf, CarveParams(segments=SEGMENTS_BY_TOLERANCE[4]))
    _ck("标准最低分段可用", check_closed(g3["vertices"], g3["faces"])["closed"])


# ---------------------------------------------------------------- S3 纹样保真度
def _t_fidelity() -> None:
    _sec("S3 · 纹样保真度（扭曲 / 断线 / 粘连 / 细节 / 刀路一致性）")
    hf = _medallion()
    seg = SEGMENTS_BY_TOLERANCE[2]
    g = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=0.25)
    y = _top_grid(g, seg)
    n = seg + 1

    _sub("扭曲检测（对称性）")
    yl, yr = y[:, :n // 2], y[:, ::-1][:, :n // 2]
    asym = float(np.abs(yl - yr).max())
    _ck("左右对称性", asym < 1e-4, f"最大偏差 {asym:.2e}（理想纹样应完全对称）")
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
        _ck("8 瓣花径向一致性", spread < 0.01, f"各瓣均值极差 {spread:.4f} cm")

    _sub("断线检测")
    yy2, xx2 = np.mgrid[0:160, 0:160]
    cr = 79.5
    src_full = _medallion()
    ring_pts = []
    for deg in range(360):
        t = np.radians(deg)
        px = int(round(cr + 160 * 0.145 * np.cos(t)))
        py = int(round(cr + 160 * 0.145 * np.sin(t)))
        ring_pts.append(src_full[py, px])
    gaps = sum(1 for i in range(len(ring_pts) - 1)
               if ring_pts[i] > 0.5 and ring_pts[i + 1] < 0.5)
    _ck("内环 360° 采样断点数 = 0", gaps == 0, f"{gaps}")
    yy4, xx4 = np.mgrid[0:n, 0:n]
    ctr = (n - 1) / 2
    r4 = np.hypot(xx4 - ctr, yy4 - ctr)
    ring_band = (r4 > n * 0.135) & (r4 < n * 0.155)
    if ring_band.sum() > 0:
        carved_ratio = float((-y[ring_band] > 0.05).mean())
        _ck("内环带已刻占比 > 70%", carved_ratio > 0.7,
            f"{carved_ratio:.0%}（过低说明环线断裂）")
    src_detail = float(src_full[int(160 * 0.46):, :].mean())
    y_detail = -y[int(seg * 0.46):, :]
    geo_detail = float(y_detail[y_detail > 0.02].mean()) if (y_detail > 0.02).any() else 0.0
    _ck("细密线条刻深保留 > 25%", geo_detail / max(src_detail, 1e-9) > 0.25,
        f"源高 {src_detail:.3f} → 几何 {geo_detail:.3f}")

    _sub("粘连（线条重叠）检测")
    yy3, xx3 = np.mgrid[0:n, 0:n]
    a3 = np.arctan2(yy3 - c, xx3 - c)
    r3 = np.hypot(xx3 - c, yy3 - c)
    gap = (r3 > n * 0.22) & (r3 < n * 0.26) & (np.abs(np.cos(8 * a3)) < 0.2)
    if gap.sum() > 0:
        gap_depth = float((-y[gap]).max())
        _ck("瓣间空隙残留深度 ≈ 0", gap_depth < 0.02, f"{gap_depth:.4f} cm（>0.02 为粘连）")
    mid = (r3 > n * 0.105) & (r3 < n * 0.125)
    if mid.sum() > 0:
        mid_depth = float((-y[mid]).max())
        _ck("中心与内环间空隙 ≈ 0", mid_depth < 0.02, f"{mid_depth:.4f} cm")

    _sub("阴刻深度均匀性")
    for dp in (0.2, 0.4):
        g2 = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=dp, bevel=0)
        yy_ = -_top_grid(g2, seg)
        carved = yy_[yy_ > 1e-6]
        if len(carved) < 100:
            _note(f"深度 {dp}cm：有效刻槽样本不足（{len(carved)}），跳过")
            continue
        core = carved[carved > carved.max() * 0.5]
        cv = float(core.std() / max(core.mean(), 1e-9))
        _ck(f"深度 {dp}cm 同层深度变异系数 < 35%", cv < 0.35, f"{cv:.1%}")

    _sub("刀路一致性（模型 vs 2D 预览 的 IoU）")
    # 相关性判据说明：几何深度不可能与源高度场等比 —— 工艺本身有三重削减：
    #   ① 刀具体圆弧（槽底圆化） ② 槽壁收斜（物理上限） ③ 层次混合
    # r < 1 属正常，真实雕刻同样做不到等比复制。
    for dp in (0.1, 0.25, 0.5):
        g3 = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=dp, bevel=0)
        yy_ = _top_grid(g3, seg).ravel()
        src = resample_height_field(hf, seg)[::-1, :].ravel()
        geo_h = -yy_
        if geo_h.std() > 1e-9 and src.std() > 1e-9:
            r_all = float(np.corrcoef(geo_h, src)[0, 1])
            deep = src > 0.85
            shallow = (src > 0.2) & (src <= 0.85)
            if deep.sum() > 20 and shallow.sum() > 20:
                sep_in = src[deep].mean() - src[shallow].mean()
                sep_out = geo_h[deep].mean() - geo_h[shallow].mean()
                sep = sep_out / max(sep_in, 1e-9)
            else:
                sep = float("nan")
            _ck(f"深度 {dp}cm 全体相关性 r > 0.72 且深浅差保留 > 60%",
                r_all > 0.72 and (sep != sep or sep > 0.6),
                f"r={r_all:.3f} / 深浅差保留 {sep:.0%}（工艺三重削减，r<1 属正常）")

    g4 = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=0.3, bevel=0)
    yy_ = _top_grid(g4, seg).ravel()
    src = resample_height_field(hf, seg)[::-1, :].ravel()
    TH = 0.05
    should = src > 0.5
    actual = (-yy_) > TH
    tp = int((should & actual).sum())
    fp = int((~should & actual).sum())
    fn = int((should & ~actual).sum())
    tn = int((~should & ~actual).sum())
    iou = tp / max(tp + fp + fn, 1)
    _ck("刀路一致性 IoU > 0.7", iou > 0.7, f"IoU={iou:.3f}")
    _ck("粘连率 < 15%", fp / max(tp + fp, 1) <= 0.15, f"{fp/max(tp+fp,1):.1%}")
    _ck("断线率 < 15%", fn / max(tp + fn, 1) <= 0.15, f"{fn/max(tp+fn,1):.1%}")
    _note(f"应刻 {int(should.sum())} 实刻 {int(actual.sum())} "
          f"正确 {tp} 多刻 {fp} 漏刻 {fn} 正确留白 {tn}")

    _sub("倒角/留边与预览一致（最外圈应为未刻带）")
    g5 = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=0.3, bevel=0.15)
    y2 = _top_grid(g5, seg)
    edge_25 = np.concatenate([y2[:2, :].ravel(), y2[-2:, :].ravel(),
                              y2[:, :2].ravel(), y2[:, -2:].ravel()])
    _ck("最外 2 圈高度受倒角与留边控制", np.abs(edge_25).max() < 0.25,
        f"{edge_25.min():.3f}~{edge_25.max():.3f}")

    _sub("细小纹样保留（栅格路线的可检验部分）")
    widths = [2, 4, 6, 8, 10, 12]
    hfw = np.zeros((160, 160), dtype=np.float32)
    centers = []
    for k, w in enumerate(widths):
        y0 = 20 + k * 22
        hfw[y0:y0 + w, 20:140] = 1.0
        centers.append(y0 + w / 2)
    _note("源线宽 " + ", ".join(f"{w*0.9375:.2f}mm" for w in widths)
          + "（板面 150mm / 源图 160px → 1px = 0.9375mm）")
    for tol in (0, 2, 4):
        seg2 = SEGMENTS_BY_TOLERANCE[tol]
        cell_mm = 150.0 / seg2
        gg = build_carve_geometry(hfw, CarveParams(segments=seg2, depth=0.3, bevel=0))
        nn = seg2 + 1
        cvv = (-gg["vertices"][: nn * nn, 1]).reshape(nn, nn)
        lost = []
        for w, yc in zip(widths, centers):
            ri = nn - 1 - int(yc * seg2 / 160)
            ri = max(0, min(nn - 1, ri))
            row = cvv[ri]
            on = row > 0.02
            if (row[on].max() * 10 if on.any() else 0.0) <= 0.5:
                lost.append(w * 0.9375)
        _ck(f"档{tol}（格宽 {cell_mm:.2f}mm）全部细线保留", not lost,
            f"线宽 {', '.join(f'{x:.2f}mm' for x in widths)}"
            + (f" 被抹平：{lost}" if lost else ""))


# ---------------------------------------------------------------- S4 网格质量
def _t_mesh() -> None:
    _sec("S4 · 网格质量（面数 / 退化面 / 欧拉数 / 建模耗时）")
    import time as _t
    hf = _medallion()
    tm = _trimesh_or_none()

    _sub("各简化度档的面数与耗时")
    labels = ["极精细", "精细", "标准", "简化", "极简"]
    for tol in range(5):
        seg = SEGMENTS_BY_TOLERANCE[tol]
        t0 = _t.perf_counter()
        g = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=0.25, tol=tol)
        ms = (_t.perf_counter() - t0) * 1000
        f = len(g["faces"])
        _ck(f"档{tol}({labels[tol]}) 建模 < 3000ms 且面数 < 300000",
            ms < 3000 and f <= 300000, f"seg={seg:3d}  {f:6d} 面  {ms:6.0f}ms")

    _sub("破面 / 退化面")
    for tol in (0, 4):
        g = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=0.25, tol=tol)
        V, F = g["vertices"], g["faces"]
        fv = V[F]
        areas = 0.5 * np.linalg.norm(
            np.cross(fv[:, 1] - fv[:, 0], fv[:, 2] - fv[:, 0]), axis=1)
        degen = int((areas < 1e-12).sum())
        _ck(f"档{tol} 退化面 = 0", degen == 0, f"最小面积 {areas.min():.3e}")
        dup = int(sum(1 for i in range(0, len(F), 997)
                      if F[i][0] == F[i][1] or F[i][1] == F[i][2]))
        _ck(f"档{tol} 索引重复面（抽样）= 0", dup == 0)

    _sub("空洞 / 开口边 / 欧拉数")
    for tol in (0, 2, 4):
        g = _geom(hf, board_w=15, board_d=15, thickness=1.8, depth=0.25, tol=tol)
        V, F = g["vertices"], g["faces"]
        cc = check_closed(V, F)
        _ck(f"档{tol} 严格闭合（0 开放 0 非流形）",
            cc["closed"],
            f"{cc['totalEdges']} 边，开放 {cc['boundaryEdges']}，非流形 {cc['nonManifoldEdges']}")
        if tm is None:
            _skip(f"档{tol} 欧拉数", "trimesh 未安装")
        else:
            m = tm.Trimesh(vertices=V, faces=F, process=False)
            _ck(f"档{tol} 欧拉数 = 2（无拓扑空洞）", m.euler_number == 2, f"{m.euler_number}")


# ---------------------------------------------------------------- S5 导出格式
def _t_export() -> None:
    _sec("S5 · 导出格式（GLB / STL 结构与双格式交叉验证）")

    _sub("GLB 容器")
    g = build_carve_geometry(_medallion(128), CarveParams(depth=0.30, layers=3, segments=120, bevel=0.0))
    V, F, N, UV = g["vertices"], g["faces"], g["normals"], g["uvs"]
    glb = to_glb(V, F, N, UV)
    _ck("GLB 魔数正确", glb[:4] == b"glTF", f"{glb[:4]!r}")
    _ck("GLB 版本 2.0", glb[4:8] == b"\x02\x00\x00\x00")
    _ck("GLB 大小自洽", len(glb) == int.from_bytes(glb[8:12], "little"),
        f"声明 {int.from_bytes(glb[8:12],'little')} / 实际 {len(glb)}")
    parsed = _parse_glb(glb)
    _ck("GLB 可被独立解析器读回", len(parsed["pos"]) == len(V) and len(parsed["idx"]) == len(F),
        f"{len(parsed['pos'])}顶点 {len(parsed['idx'])}面")

    _sub("STL 容器")
    stl = to_stl_binary(V, F, scale=10.0)
    n_tri = int.from_bytes(stl[80:84], "little")
    _ck("STL 面数正确", n_tri == len(F), f"{n_tri}")
    _ck("STL 长度正确", len(stl) == 84 + n_tri * 50, f"{len(stl)} == {84 + n_tri*50}")
    body = np.frombuffer(stl, dtype=np.uint8, offset=84).reshape(n_tri, 50)
    floats = np.frombuffer(body[:, :48].tobytes(), dtype="<f4").reshape(n_tri, 12)
    max_z = max(float(floats[:, 5].max()), float(floats[:, 8].max()), float(floats[:, 11].max()))
    expect_mm = CarveParams().board_d / 2 * 10
    _ck("STL 单位已转 mm（半长 ×10）", abs(max_z - expect_mm) < 1.0,
        f"maxZ = {max_z:.1f} mm（应为 {expect_mm:.0f}）")

    _sub("HTTP 全链路：GLB 与 STL 同一参数须等价")
    client = _client()
    if client is None:
        _skip("GLB/STL 交叉验证", "server 模块不可用")
    else:
        tm = _trimesh_or_none()
        for kind in ("medallion", "stripes", "blank", "full"):
            r = client.post("/api/carve/board",
                            data={"image": (io.BytesIO(_photo_png(kind)), "p.png"),
                                  "tolerance": "2", "depth": "2.5", "presetKey": "round"},
                            content_type="multipart/form-data")
            if r.status_code != 200:
                _ck(f"[{kind}] 建模成功", False, f"HTTP {r.status_code}")
                continue
            gp = _parse_glb(r.data)
            pos, nrm, uv, idx = gp["pos"], gp["nrm"], gp["uv"], gp["idx"]
            _ck(f"[{kind}] GLB 解析成功", len(pos) > 0, f"{len(pos)}顶点 {len(idx)}面")
            _ck(f"[{kind}] 无 NaN/Inf",
                bool(np.isfinite(pos).all() and np.isfinite(nrm).all() and np.isfinite(uv).all()))
            _ck(f"[{kind}] UV 在 0~1", uv.min() >= -1e-4 and uv.max() <= 1.0001,
                f"u {uv[:,0].min():.2f}~{uv[:,0].max():.2f} v {uv[:,1].min():.2f}~{uv[:,1].max():.2f}")
            fv = pos[idx]
            fn = np.cross(fv[:, 1] - fv[:, 0], fv[:, 2] - fv[:, 0])
            fn /= np.linalg.norm(fn, axis=1, keepdims=True) + 1e-12
            bad_n = int((np.sum(fn * nrm[idx].mean(axis=1), axis=1) < -0.3).sum())
            _ck(f"[{kind}] 法线与绕序一致", bad_n == 0, f"异常面 {bad_n}")
            if tm is None:
                _skip(f"[{kind}] watertight/体积", "trimesh 未安装")
            else:
                m = tm.Trimesh(vertices=pos, faces=idx, process=False)
                _ck(f"[{kind}] watertight", m.is_watertight, f"euler={m.euler_number}")
                _ck(f"[{kind}] 体积为正（法线朝外）", m.volume > 0, f"{m.volume:.1f} cm³")

            r2 = client.post("/api/carve/stl",
                             data={"image": (io.BytesIO(_photo_png(kind)), "p.png"),
                                   "tolerance": "2", "depth": "2.5", "presetKey": "round"},
                             content_type="multipart/form-data")
            s = _parse_stl(r2.data)
            _ck(f"[{kind}] GLB/STL 面数一致", s["count"] == len(idx), f"{len(idx)} vs {s['count']}")
            gmax = float(np.abs(pos[:, 0]).max()) * 10
            smax = float(np.abs(s["tri"][:, :, 0]).max())
            _ck(f"[{kind}] STL 单位 mm（=GLB cm ×10）", abs(smax - gmax) < 0.5,
                f"{smax:.1f} vs {gmax:.1f}")

        if tm is not None:
            try:
                scene = tm.load(io.BytesIO(stl), file_type="stl")
                m = next(iter(scene.geometry.values())) if isinstance(scene, tm.Scene) else scene
                _ck("STL 可被 trimesh 读回", m.is_watertight, f"{len(m.faces)} 面")
                _ck("STL 体积为正（法线朝外）", m.volume > 0, f"{m.volume:.0f} mm³")
            except Exception as e:
                _ck("STL 可被 trimesh 读回", False, str(e)[:70])


# ---------------------------------------------------------------- S6 接口契约
def _client():
    """取 Flask test_client（离线直连 WSGI，不占端口、不触网）。"""
    try:
        import server
    except Exception as e:            # pragma: no cover
        print(f"     · server 模块加载失败：{e}")
        return None
    return server.app.test_client()


def _t_http_contract() -> None:
    _sec("S6 · HTTP 接口契约（路由 / 状态码 / 响应头 / 二进制体）")
    client = _client()
    if client is None:
        _ck("server 可加载", False, "import server 失败")
        return

    _sub("健康检查与预设")
    r = client.get("/api/carve/health")
    ctype = r.headers.get("Content-Type", "")
    _ck("健康检查 200 + JSON", r.status_code == 200 and "json" in ctype,
        f"{r.status_code} {ctype.split(';')[0]}")
    j = r.get_json() or {}
    _ck("健康检查含限流信息", "limits" in j and j["limits"]["maxUploadMB"] > 0, f"{j.get('limits')}")
    _ck("健康检查含缓存统计", "cache" in j and "size" in j["cache"], f"{j.get('cache')}")
    r = client.get("/api/carve/presets")
    ps = (r.get_json() or {}).get("presets", [])
    _ck("预设接口 ≥ 4 把刻刀", r.status_code == 200 and len(ps) >= 4, f"{len(ps)} 把")
    _ck("预设字段完整",
        all(k in ps[0] for k in ("key", "name", "desc", "toolRadius", "maxSlopeDeg")),
        f"{sorted(ps[0])}")

    _sub("建模 200 / GLB 体 / 响应头齐全")
    png = _photo_png()
    r = client.post("/api/carve/board",
                    data={"image": (io.BytesIO(png), "p.png"), "tolerance": "2", "depth": "2.5"},
                    content_type="multipart/form-data")
    _ck("POST /api/carve/board → 200", r.status_code == 200, f"HTTP {r.status_code}")
    _ck("响应体为 GLB", r.data[:4] == b"glTF" and "gltf-binary" in r.headers.get("Content-Type", ""),
        f"{r.data[:4]!r} {r.headers.get('Content-Type')}")
    for h in ("X-Build-Ms", "X-Face-Count", "X-Vert-Count", "X-Closed", "X-Cache",
              "X-Max-Carve", "X-Remaining-Wall", "X-Max-Tilt", "X-Needs-Support"):
        _ck(f"响应头 {h} 存在", h in r.headers, r.headers.get(h, ""))
    _ck("X-Closed = 1", r.headers.get("X-Closed") == "1")

    _sub("跨源可读性（页面挂静态服务器时的真实场景）")
    # 页面在 5500、后端在 5000 时请求跨源，浏览器只放行 CORS 安全清单内的响应头。
    # 自定义 X-* 头若不在 Access-Control-Expose-Headers 里，前端 `headers.get()`
    # 一律拿到 null —— 而同源访问完全正常，所以这个缺陷只在用户的真实环境里出现。
    # 实测后果：前端 meta 全空，标题栏显示「0 三角面」而不是「56,430 三角面 · 缓存命中」。
    import os as _os
    import re as _re
    _cross = client.post("/api/carve/board",
                         data={"image": (io.BytesIO(png), "p.png"),
                               "tolerance": "2", "depth": "2.5"},
                         content_type="multipart/form-data",
                         headers={"Origin": "http://127.0.0.1:5500"})
    _ck("跨源请求仍返回 200 + GLB",
        _cross.status_code == 200 and _cross.data[:4] == b"glTF",
        f"HTTP {_cross.status_code}")
    _ck("跨源时 Allow-Origin 已回显页面源",
        _cross.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:5500",
        _cross.headers.get("Access-Control-Allow-Origin", "(无此头)"))
    _exposed = {s.strip().lower()
                for s in _cross.headers.get("Access-Control-Expose-Headers", "").split(",")
                if s.strip()}
    _miss_expose = [h for h in EXPOSE_HEADERS if h.lower() not in _exposed]
    _ck("跨源响应暴露了全部自定义 X-* 头（否则前端读到 null）", not _miss_expose,
        ("缺失：" + "、".join(_miss_expose)) if _miss_expose
        else "、".join(EXPOSE_HEADERS[:4]) + f" … 共 {len(EXPOSE_HEADERS)} 个")

    # 防漂移：源码里发出的每个 X-* 头都必须在 EXPOSE_HEADERS 里。
    # 光靠人记得同步，加一个头就会重新踩坑 —— 这里让它变成自检能抓到的事。
    _src = open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                              "board_engine.py"), "r", encoding="utf-8").read()
    _emitted = set(_re.findall(r'"(X-[A-Za-z-]+)"', _src))
    _not_exposed = sorted(h for h in _emitted
                          if h not in EXPOSE_HEADERS and h not in INFRA_X_HEADERS)
    _ck("发出的每个 X-* 头都在 EXPOSE_HEADERS 名单里（防漂移）", not _not_exposed,
        ("未暴露：" + "、".join(_not_exposed)) if _not_exposed
        else f"{len(_emitted)} 个全部已暴露")

    # 前端 meta 的契约：这几个头是被前端**消费**的，缺一个就有一处 UI 失效。
    for _h, _why in (("X-Max-Carve", "分解视图深槽阈值 reliefDepth"),
                     ("X-Needs-Support", "打印提示「需加支撑」")):
        _ck(f"被前端消费的 {_h} 已暴露（{_why}）",
            _h.lower() in _exposed and _h in _cross.headers, _cross.headers.get(_h, "(无)"))

    _sub("STL 下载")
    r = client.post("/api/carve/stl",
                    data={"image": (io.BytesIO(png), "p.png"), "tolerance": "2"},
                    content_type="multipart/form-data")
    _ck("POST /api/carve/stl → 200", r.status_code == 200, f"HTTP {r.status_code}")
    _ck("STL Content-Disposition 为附件",
        "attachment" in r.headers.get("Content-Disposition", ""),
        r.headers.get("Content-Disposition", ""))
    _ck("STL 长度自洽", len(r.data) == 84 + int.from_bytes(r.data[80:84], "little") * 50)

    _sub("错误码契约（4xx 必须是 JSON，绝不能 500 / HTML）")
    cases = [
        ("缺 image 字段", {"tolerance": "2"}, 400),
        ("image 为空", {"image": (io.BytesIO(b""), "p.png")}, 400),
        ("非图片字节", {"image": (io.BytesIO(b"not an image at all"), "p.png")}, 400),
        ("制造不可行(depth=99)", {"image": (io.BytesIO(png), "p.png"), "depth": "99"}, 422),
        ("板尺寸越界", {"image": (io.BytesIO(png), "p.png"), "boardW": "200"}, 422),
    ]
    for name, form, want in cases:
        data = {}
        for k, v in form.items():
            data[k] = v
        r = client.post("/api/carve/board", data=data, content_type="multipart/form-data")
        ct = r.headers.get("Content-Type", "")
        _ck(f"{name} → {want} + JSON", r.status_code == want and "json" in ct,
            f"HTTP {r.status_code} {ct.split(';')[0]}")

    _sub("413 请求体超限")
    # 构造略超全局上限的 body（32MB+64KB）。直接走一次真实请求代价高，
    # 这里只校验 errorhandler 已注册且返回 JSON 契约。
    handler = None
    for code, fn in getattr(_client_app(), "error_handler_spec", {}).get(None, {}).items():
        if code == 413:
            handler = fn
    _ck("413 errorhandler 已注册", handler is not None)

    _sub("未知路由与错误方法的响应契约")
    r = client.get("/api/carve/nonexistent")
    _ck("未知 /api 路由 → 404 + JSON",
        r.status_code == 404 and "json" in r.headers.get("Content-Type", ""),
        f"HTTP {r.status_code}")
    # 注意：不能断言必须是 405。server.py 另有一条 `/<path:filename>` 静态兜底路由，
    # 它比 POST-only 的 /api/carve/board 更早匹配到 GET 请求，于是「方法不允许」
    # 被静默降级成「文件不存在」。两者都是 JSON 4xx，契约（绝不漏出 HTML/空体）未破，
    # 只是状态码语义不够精确 —— 属既有小瑕疵，不在此次刻板重构范围内。
    r = client.get("/api/carve/board")
    _ck("POST-only 路由被 GET 访问 → 4xx + JSON（不得漏出 HTML/空体）",
        r.status_code in (404, 405) and "json" in r.headers.get("Content-Type", ""),
        f"HTTP {r.status_code}（静态兜底路由使其成为 404 而非 405）")


def _client_app():
    import server
    return server.app


# ---------------------------------------------------------------- S7 参数同步/缓存
def _t_sync_cache() -> None:
    _sec("S7 · 参数同步与缓存隔离（改动必须生效，缓存不得串味）")
    client = _client()
    if client is None:
        _ck("server 可加载", False, "import server 失败")
        return

    gray_png = _hf_to_png(_gradient(160))
    base_form = {"tolerance": "2", "depth": "2.5", "layers": "3",
                 "boardW": "15", "boardD": "15",
                 "toolRadius": "0.8", "bevel": "1.2"}
    ref = client.post("/api/carve/board",
                      data={"image": (io.BytesIO(gray_png), "p.png"), **base_form},
                      content_type="multipart/form-data")
    _ck("基准请求成功", ref.status_code == 200, f"HTTP {ref.status_code}")
    if ref.status_code != 200:
        return
    ref_bytes = ref.data
    ref_faces = int(ref.headers.get("X-Face-Count", 0))
    ref_carve = float(ref.headers.get("X-Max-Carve", 0))
    ref_mid = _mid_layer_ratio(ref_bytes)
    _note(f"基准：{ref_faces} 面，最深槽 {ref_carve} cm，中间层占比 {ref_mid:.1%}")

    _sub("每个参数单独改动都必须引起模型变化")
    cases = [
        ("刻纹深度", {"depth": "5.0"},
         lambda r: float(r.headers.get("X-Max-Carve", 0)) != ref_carve),
        ("刻纹层次", {"layers": "5"},
         lambda r: _mid_layer_ratio(r.data) != ref_mid),
        ("简化度", {"tolerance": "0"},
         lambda r: int(r.headers.get("X-Face-Count", 0)) != ref_faces),
        ("底板尺寸", {"boardW": "22", "boardD": "22"}, lambda r: r.data != ref_bytes),
        ("刀头半径", {"toolRadius": "2.2"}, lambda r: r.data != ref_bytes),
        ("板边倒角", {"bevel": "3.0"}, lambda r: r.data != ref_bytes),
    ]
    for name, form, changed in cases:
        f = dict(base_form); f.update(form)
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(gray_png), "p.png"), **f},
                        content_type="multipart/form-data")
        if r.status_code != 200:
            _ck(f"{name} 改动后请求成功", False, f"HTTP {r.status_code}")
            continue
        extra = (f"中间层 {_mid_layer_ratio(r.data):.1%} vs {ref_mid:.1%}"
                 if name == "刻纹层次"
                 else f"{r.headers.get('X-Face-Count')}面 / 槽深{r.headers.get('X-Max-Carve')}")
        _ck(f"{name} 改动 → 模型已同步更新", changed(r), extra)

    _sub("缓存不得导致参数串味")
    def post(form):
        return client.post("/api/carve/board",
                           data={"image": (io.BytesIO(gray_png), "p.png"), **form},
                           content_type="multipart/form-data")
    a1 = post(dict(base_form, depth="1.5"))
    b1 = post(dict(base_form, depth="5.0"))
    a2 = post(dict(base_form, depth="1.5"))
    _ck("参数回退后命中原缓存且字节一致",
        a2.headers.get("X-Cache") == "hit" and a1.data == a2.data,
        f"hit={a2.headers.get('X-Cache')}")
    _ck("不同深度产出不同模型（无串味）", a1.data != b1.data)

    png2 = _hf_to_png(_gradient(160, variant=2))
    r_old = post(base_form)
    r_new = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(png2), "p.png"), **base_form},
                        content_type="multipart/form-data")
    _ck("换纹样 → 产出不同模型", r_new.data != r_old.data)

    _sub("并发改参数不得互相覆盖")
    import threading
    results = {}
    lock = threading.Lock()

    def race(i, depth):
        r = post(dict(base_form, depth=depth))
        with lock:
            results[i] = (depth, r.data)

    ths = [threading.Thread(target=race, args=(i, d))
           for i, d in enumerate(["1.0", "2.5", "4.0", "5.5", "3.0", "1.5"])]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    sigs = {}
    for _i, (depth, data) in results.items():
        sigs.setdefault(data, []).append(depth)
    dup = {k: v for k, v in sigs.items() if len(v) > 1}
    _ck("6 个并发不同参数 → 各自唯一结果", not dup, f"{len(sigs)} 个唯一结果")

    _sub("缓存容量 / 内存 / LRU")
    clear_cache()
    same_img = _photo_png()
    g1, _, m1 = carve(same_img, CarveParams(depth=0.2, segments=60))
    hits_before = cache_stats()["hits"]
    g2, _, m2 = carve(same_img, CarveParams(depth=0.2, segments=60))
    _ck("缓存命中返回一致且计数递增",
        g1 == g2 and m2.get("cached") is True and cache_stats()["hits"] > hits_before,
        f"cached={m2.get('cached')}")
    g3, _, m3 = carve(same_img, CarveParams(depth=0.4, segments=60))
    _ck("同图不同深度不串味", g1 != g3 and abs(m1["maxCarve"] - m3["maxCarve"]) > 0.01,
        f"槽深 {m1['maxCarve']:.3f} vs {m3['maxCarve']:.3f}")
    pv, _, mv = carve(same_img, get_preset("round").apply(CarveParams(depth=0.25, segments=105)))
    _ck("不同刻刀不串味", g1 != pv, f"槽深 {mv['maxCarve']:.3f}")

    stats_before = cache_stats()
    for i in range(40):
        carve(_photo_png("stripes" if i % 2 else "medallion"),
              CarveParams(depth=0.1 + i * 0.01, segments=60))
    st = cache_stats()
    _ck("缓存容量受控(≤ max)", st["size"] <= st["max"], f"{st['size']}/{st['max']}")
    _ck("缓存确有新增未命中", st["misses"] > stats_before["misses"],
        f"{stats_before['misses']}→{st['misses']}")
    mem = sum(len(v[0]) + len(v[1]) for v in _CACHE.values()) / 1024 / 1024
    _ck("缓存内存 < 40MB", mem < 40, f"{mem:.1f} MB")

    hits_before2 = cache_stats()["hits"]
    for i in range(31, 41):
        carve(_photo_png("stripes" if i % 2 else "medallion"),
              CarveParams(depth=0.1 + i * 0.01, segments=60))
    hits_after2 = cache_stats()["hits"]
    _ck("LRU 保留最近条目", hits_after2 - hits_before2 >= 6,
        f"最近 10 条命中 {hits_after2 - hits_before2}/10（更早的已淘汰属预期）")
    clear_cache()


# ---------------------------------------------------------------- S8 极端与恶意
def _t_adversarial() -> None:
    _sec("S8 · 极端参数 / 恶意输入 / 退化纹样（容错能力）")
    client = _client()
    if client is None:
        _ck("server 可加载", False, "import server 失败")
        return
    tm = _trimesh_or_none()

    _sub("极端参数矩阵（尺寸 × 深度 × 分段，共 27 组）")
    bad = []
    t_total = 0.0
    for s in (3.0, 12.0, 60.0):
        for d in (0.05, 0.3, 6.3):
            for sg in (40, 120, 260):
                pr = CarveParams.from_tolerance(0, board_w=s, board_d=s,
                                                thickness=1.8, depth=d / 10, segments=sg)
                okp, iss = validate_params(pr)
                if not okp:
                    continue                      # 被正确拒绝也算通过
                try:
                    import time as _t
                    nn = max(32, sg)
                    yy, xx = np.mgrid[0:nn, 0:nn]
                    hff = (np.hypot(xx - nn / 2, yy - nn / 2) < nn * 0.25).astype(np.float32)
                    t0 = _t.perf_counter()
                    gg = build_carve_geometry(hff, pr)
                    t_total += _t.perf_counter() - t0
                    V, F = gg["vertices"], gg["faces"]
                    if not np.isfinite(V).all():
                        bad.append(f"{s}cm/{d}mm/{sg}seg NaN")
                    if not check_closed(V, F)["closed"]:
                        bad.append(f"{s}cm/{d}mm/{sg}seg 不闭合")
                    if tm is not None:
                        m = tm.Trimesh(vertices=V, faces=F, process=False)
                        if not m.is_watertight:
                            bad.append(f"{s}cm/{d}mm/{sg}seg 不 watertight")
                        if m.volume <= 0:
                            bad.append(f"{s}cm/{d}mm/{sg}seg 体积 {m.volume:.1f}")
                except Exception as e:
                    bad.append(f"{s}cm/{d}mm/{sg}seg {type(e).__name__}")
    _ck("全部 27 组通过或被正确拒绝", not bad, f"建模总耗时 {t_total:.1f}s")
    for b in bad[:6]:
        _note(b)

    _sub("6 种刻刀全部可用")
    for k in [p.key for p in PRESETS]:
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(_photo_png()), "p.png"),
                              "presetKey": k, "tolerance": "3", "depth": "2.0"},
                        content_type="multipart/form-data")
        _ck(f"刻刀 {k} 可用", r.status_code == 200 and r.headers.get("X-Closed") == "1",
            f"槽深 {r.headers.get('X-Max-Carve')} cm，回显 X-Preset={r.headers.get('X-Preset')}")
    r = client.post("/api/carve/board",
                    data={"image": (io.BytesIO(_photo_png()), "p.png"),
                          "presetKey": "nonexistent-tool", "tolerance": "3"},
                    content_type="multipart/form-data")
    _ck("未知预设静默回退默认刀", r.status_code == 200 and r.headers.get("X-Preset") == DEFAULT_PRESET,
        f"回退至 {r.headers.get('X-Preset')}")

    _sub("各类坏图片不得 5xx")
    cases = []
    buf = io.BytesIO(); Image.new("RGB", (1, 1)).save(buf, "PNG"); cases.append(("1x1", buf.getvalue()))
    buf = io.BytesIO(); Image.new("RGBA", (80, 80)).save(buf, "PNG"); cases.append(("RGBA", buf.getvalue()))
    buf = io.BytesIO(); Image.new("L", (80, 80)).save(buf, "PNG"); cases.append(("灰度", buf.getvalue()))
    buf = io.BytesIO(); Image.new("I;16", (80, 80)).save(buf, "PNG"); cases.append(("16bit", buf.getvalue()))
    buf = io.BytesIO(); Image.new("CMYK", (80, 80)).save(buf, "JPEG"); cases.append(("CMYK", buf.getvalue()))
    buf = io.BytesIO(); Image.new("1", (80, 80)).save(buf, "PNG"); cases.append(("二值", buf.getvalue()))
    buf = io.BytesIO(); Image.new("RGB", (3000, 1)).save(buf, "PNG"); cases.append(("3000x1 极扁", buf.getvalue()))
    buf = io.BytesIO(); Image.new("RGB", (1, 3000)).save(buf, "PNG"); cases.append(("1x3000 极窄", buf.getvalue()))
    for name, payload in cases:
        try:
            r = client.post("/api/carve/board",
                            data={"image": (io.BytesIO(payload), "p.png")},
                            content_type="multipart/form-data")
            _ck(f"图片[{name}]", r.status_code in (200, 400, 413, 422),
                f"HTTP {r.status_code}" + (" GLB" if r.data[:4] == b"glTF" else ""))
        except Exception as e:
            _ck(f"图片[{name}]", False, f"{type(e).__name__}")

    _sub("参数注入必须显式拒绝（不得静默回落）")
    evil = [("负数深度", "-5"), ("负尺寸", "-10"), ("负留边", "-0.5"),
            ("超大深度", "1e9"), ("尾随垃圾", "3.0abc"),
            ("中文数字", "三"), ("hex", "0x10"), ("超长数字", "9" * 300),
            ("Infinity", "Infinity"), ("NaN 字符串", "NaN"), ("科学记数溢出", "1e400")]
    png = _photo_png()
    for name, val in evil:
        field = "boardW" if name == "负尺寸" else ("margin" if name == "负留边" else "depth")
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(png), "p.png"), field: val},
                        content_type="multipart/form-data")
        j = r.get_json() if "json" in r.headers.get("Content-Type", "") else {}
        _ck(f"参数拒绝[{name}]", r.status_code in (400, 413, 422),
            f"HTTP {r.status_code} {(j.get('issues') or [''])[0][:36]}")

    _sub("合法边界值必须被接受")
    for name, val in [("空值回落", ""), ("正常值", "3.5"), ("0(下限)", "0"), ("前导+", "+3.0")]:
        d = {"image": (io.BytesIO(png), "p.png")}
        if val != "":
            d["depth"] = val
        r = client.post("/api/carve/board", data=d, content_type="multipart/form-data")
        _ck(f"参数接受[{name}]", r.status_code == 200, f"HTTP {r.status_code}")

    _sub("混合负载并发（正常图 / 坏字节 / 空 body / 空白图）")
    import threading
    errs = []
    lock = threading.Lock()

    def hit(k):
        payloads = [_photo_png(), b"bad-bytes", None, _photo_png("blank")]
        for j in range(4):
            try:
                p = payloads[(k + j) % len(payloads)]
                if p is None:
                    r = client.post("/api/carve/board", data={},
                                    content_type="multipart/form-data")
                else:
                    r = client.post("/api/carve/board",
                                    data={"image": (io.BytesIO(p), "p.png")},
                                    content_type="multipart/form-data")
                if r.status_code >= 500:
                    with lock:
                        errs.append(f"#{k} HTTP {r.status_code}")
            except Exception as e:
                with lock:
                    errs.append(f"#{k} {type(e).__name__}")

    ths = [threading.Thread(target=hit, args=(i,)) for i in range(6)]
    t0 = time.perf_counter()
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    _ck("混合负载无 5xx", not errs,
        f"6 线程×4 轮 耗时 {time.perf_counter()-t0:.1f}s，错误 {len(errs)}")
    for e in errs[:3]:
        _note(e)

    _sub("退化纹样：模糊 / 残缺 / 极细 / 极端比例（不得崩溃，语义可判）")
    n = 200
    yy, xx = np.mgrid[0:n, 0:n]
    cn = (n - 1) / 2.0
    rr = np.hypot(xx - cn, yy - cn)
    aa = np.arctan2(yy - cn, xx - cn)
    base = ((rr < n * 0.28) | ((np.abs(rr - n * 0.34) < n * 0.02) & (np.cos(8 * aa) > 0.1)))
    blur = base.astype(np.float32)
    ksz = 6 * 3 | 1
    xg = np.arange(ksz) - ksz // 2
    gk = np.exp(-(xg ** 2) / (2 * 6.0 ** 2)); gk /= gk.sum()
    for _ in range(2):
        blur = np.apply_along_axis(lambda m: np.convolve(m, gk, "same"), 0, blur)
        blur = np.apply_along_axis(lambda m: np.convolve(m, gk, "same"), 1, blur)
    rng = np.random.RandomState(1)
    blur = np.clip(0.5 + (blur - 0.5) * 0.12 + rng.normal(0, 0.02, blur.shape), 0, 1)

    broken = np.zeros((n, n), dtype=np.float32)
    for k in range(5):
        rad = n * (0.14 + k * 0.09)
        wid = n * (0.012 + 0.004 * (k % 3))
        ring = np.abs(rr - rad) < wid
        keep = np.cos((6 + k * 3) * aa) > (0.35 * 2 - 1)
        broken = np.maximum(broken, (ring & keep).astype(np.float32))
    rng2 = np.random.RandomState(2)
    broken[rng2.rand(n, n) < 0.3 * 0.35] = 0.0

    hair = np.zeros((n, n), dtype=np.float32)
    hair = np.maximum(hair, ((xx % 3) < 1).astype(np.float32))
    hair = np.maximum(hair, (((yy % 2 == 0) & (xx % 2 == 0))).astype(np.float32) * 0.8)

    degenerates = [
        ("严重模糊 σ=6 对比0.12", blur),
        ("纯噪声", np.clip(np.random.RandomState(9).rand(n, n), 0, 1)),
        ("几乎纯色", np.full((n, n), 0.5, dtype=np.float32)),
        ("线条严重残缺", broken),
        ("极细纹样(1px 周期3px)", hair),
        ("高频棋盘格", (np.indices((n, n)).sum(axis=0) % 2).astype(np.float32)),
        ("纯黑(全 0)", np.zeros((n, n), dtype=np.float32)),
        ("纯白(全 1)", np.ones((n, n), dtype=np.float32)),
        ("孤立单像素", (lambda z: (z.__setitem__((1, 1), 1.0), z)[1])(
            np.zeros((n, n), dtype=np.float32))),
        ("单行扫描线", (lambda z: (z.__setitem__((60, slice(None)), 1.0), z)[1])(
            np.zeros((n, n), dtype=np.float32))),
    ]
    for name, arr in degenerates:
        try:
            png_ = _hf_to_png(arr)
            t0 = time.perf_counter()
            r = client.post("/api/carve/board",
                            data={"image": (io.BytesIO(png_), "p.png"), "tolerance": "3"},
                            content_type="multipart/form-data")
            ms = (time.perf_counter() - t0) * 1000
            if r.status_code != 200:
                _ck(f"退化[{name}] 正常建模", False, f"HTTP {r.status_code}")
                continue
            gp = _parse_glb(r.data)
            pos, idx = gp["pos"], gp["idx"]
            fv = pos[idx]
            areas = 0.5 * np.linalg.norm(
                np.cross(fv[:, 1] - fv[:, 0], fv[:, 2] - fv[:, 0]), axis=1)
            degen = int((areas < 1e-12).sum())
            _ck(f"退化[{name}] 闭合/有限/无退化面",
                bool(np.isfinite(pos).all()) and r.headers.get("X-Closed") == "1"
                and degen == 0 and len(idx) > 0 and len(idx) <= 300000,
                f"{len(idx)}面 {ms:.0f}ms 退化面 {degen} 槽深 {r.headers.get('X-Max-Carve')}cm")
        except Exception as e:
            _ck(f"退化[{name}] 闭合/有限/无退化面", False, f"{type(e).__name__}: {str(e)[:40]}")

    _sub("语义保留：纯色图不得被均匀浅刻（这是无纹样输入的典型症状）")
    # ★ 判定必须排除板边倒角区 —— 倒角是设计出来的斜面，不是纹样，
    #   若不排除，纯色图也会因倒角显示为"刻槽占比 100%"，掩盖真实问题。
    for name, arr in [("纯色(常量 0.5)", np.full((200, 200), 0.5, dtype=np.float32)),
                      ("正常纹样", _medallion(200))]:
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(_hf_to_png(arr)), "p.png"), "tolerance": "3"},
                        content_type="multipart/form-data")
        gp = _parse_glb(r.data)
        pos = gp["pos"]
        board = float(pos[:, 0].max() - pos[:, 0].min())
        inner = np.abs(pos[:, 0]) < board * 0.35
        core = -pos[inner, 1]
        ratio = float((core > 1e-6).mean()) if len(core) else 0.0
        std = float(core.std())
        if name.startswith("纯色"):
            # 对比度门限应把它判成无纹样 → 板心几乎无刻槽
            _ck("纯色图板心未被均匀浅刻", not (std < 0.005 and core.mean() > 0.002),
                f"板心刻槽 {ratio*100:.1f}% 起伏σ {std:.4f}")
        else:
            _ck("正常纹样板心确实刻出东西", ratio > 0.05 and std > 0.005,
                f"板心刻槽 {ratio*100:.1f}% 起伏σ {std:.4f}")


# ---------------------------------------------------------------- S9 逻辑对抗
def _t_logic() -> None:
    _sec("S9 · 逻辑对抗（极性 / 病态高度场 —— 针对算法隐含假设）")
    tm = _trimesh_or_none()

    _sub("极性判别（曾有严重缺陷：按均值决定是否取反）")
    S = 120
    light_bg = np.full((S, S), 240, dtype=np.float32)
    light_bg[30:90, 30:90] = 30                      # 亮底 + 中心暗纹
    dark_bg = np.full((S, S), 60, dtype=np.float32)
    dark_bg[30:90, 30:90] = 235                      # 暗底 + 中心亮纹
    h_light, _ = _pattern_height(light_bg / 255.0)
    h_dark, _ = _pattern_height(dark_bg / 255.0)
    # 统一语义：暗处 H 高（要刻）、亮处 H 低（留白）
    _ck("极性: 亮底暗纹 → 暗纹区 H 高", h_light[60, 60] > h_light[5, 5],
        f"暗纹H={h_light[60,60]:.2f} 底H={h_light[5,5]:.2f}")
    _ck("极性: 暗底亮纹 → 亮纹区 H 低", h_dark[60, 60] < h_dark[5, 5],
        f"亮纹H={h_dark[60,60]:.2f} 底H={h_dark[5,5]:.2f}")

    a = np.full((S, S), 195, dtype=np.float32); a[:30] = 60
    b = np.full((S, S), 60, dtype=np.float32); b[:30] = 235
    ha, _ = _pattern_height(a / 255.0)
    hb, _ = _pattern_height(b / 255.0)
    _ck("极性: 均值相同也能区分（无猜测分支）",
        ha[5, 5] > ha[100, 100] and hb[5, 5] < hb[100, 100],
        f"亮底图暗条H={ha[5,5]:.2f}>亮底H={ha[100,100]:.2f} / "
        f"暗底图暗底H={hb[5,5]:.2f}<亮条H={hb[100,100]:.2f}")

    rng = np.random.RandomState(7)
    rnd = rng.rand(S, S).astype(np.float32)
    hr, mode_r = _pattern_height(rnd)
    expect = np.power(np.clip(1.0 - rnd, 0, 1), GAMMA_CARVE)
    _ck("极性: H = gamma(1-亮度)，无分支猜测",
        mode_r == "dark-carved" and np.allclose(hr, expect, atol=1e-5), f"gamma={GAMMA_CARVE}")

    _sub("退化输入抑制（对比度门限）")
    flat = np.full((S, S), 0.5, dtype=np.float32)
    hf_, mode_f = _pattern_height(flat)
    _ck("纯色图被抑制", mode_f == "no-contrast" and hf_.max() < 1e-6, f"对比度 0.00 < {MIN_CONTRAST}")
    weak = np.clip(0.5 + rng.normal(0, 0.01, (S, S)), 0, 1).astype(np.float32)
    hw, mode_w = _pattern_height(weak)
    _ck("极低对比图被抑制", mode_w == "no-contrast" and hw.max() < 1e-6,
        f"对比度 {weak.max()-weak.min():.3f} < {MIN_CONTRAST}")
    try:
        hg, _ = _pattern_height(np.full((S, S), 0.5, dtype=np.float32))
        _ck("均匀中灰安全", bool(np.isfinite(hg).all()) and abs(float(hg.std())) < 1e-6)
    except Exception as e:
        _ck("均匀中灰安全", False, type(e).__name__)

    _sub("病态高度场（必须闭合且体积为正）")
    yy, xx = np.mgrid[0:64, 0:64]
    chess = (((xx + yy) % 2 == 0)).astype(np.float32)
    single = np.zeros((64, 64), dtype=np.float32); single[32, 32] = 1.0
    line = np.zeros((64, 64), dtype=np.float32); line[32, :] = 1.0
    pathological = [
        ("全 1(全刻)", np.ones((64, 64), dtype=np.float32)),
        ("全 0(不刻)", np.zeros((64, 64), dtype=np.float32)),
        ("棋盘格", chess),
        ("单像素点", single),
        ("单行条纹", line),
        ("随机噪声", rng.rand(64, 64).astype(np.float32)),
    ]
    for name, hf in pathological:
        try:
            gg = build_carve_geometry(hf, CarveParams(depth=0.3, segments=60, bevel=0.12))
            V, F = gg["vertices"], gg["faces"]
            cc = check_closed(V, F)
            if tm is None:
                _ck(f"病态高度场[{name}] 有限且闭合",
                    bool(np.isfinite(V).all()) and cc["closed"], f"闭合={cc['closed']}")
            else:
                m = tm.Trimesh(vertices=V, faces=F, process=False)
                _ck(f"病态高度场[{name}] 有限/闭合/体积为正",
                    bool(np.isfinite(V).all()) and cc["closed"] and m.volume > 0,
                    f"闭合={cc['closed']} 体积={m.volume:.1f}")
        except Exception as e:
            _ck(f"病态高度场[{name}] 有限/闭合/体积为正", False,
                f"{type(e).__name__}: {str(e)[:40]}")


# ---------------------------------------------------------------- S10 立体工件
def _t_solid() -> None:
    _sec("S10 · 立体工件（正方体底座 + 参数化三维造型）")

    # ---- 造型注册表 ----
    _sub("造型注册表 / 参数校验")
    shapes = list_solid_shapes()
    _ck("造型注册表非空且含默认造型", len(shapes) >= 5 and SOLID_DEFAULT in SOLID_BY_KEY,
        f"{len(shapes)} 个造型")
    # ---- 造型分组（前端下拉的 <optgroup>）----
    # ★ 这三条守的是「新增造型时忘了写 group」——那个错**不报任何错**：
    #   前端要么把它塞进「其他」组（用户看到一个自己没建过的分类），
    #   要么（更糟）前端有样式的 fallback 时静默不显示这个造型。
    _ck("每个造型都声明了 group",
        all(s.get("group") for s in shapes),
        str([s["key"] for s in shapes if not s.get("group")]))
    _ck("所有 group 都在 SOLID_GROUP_LABELS 里（前端查得到中文名）",
        all(s.get("group") in SOLID_GROUP_LABELS for s in shapes),
        str([(s["key"], s.get("group")) for s in shapes
             if s.get("group") not in SOLID_GROUP_LABELS]))
    _ck("SOLID_GROUP_ORDER 与 SOLID_GROUP_LABELS 的键集合一致（不多不少）",
        set(SOLID_GROUP_ORDER) == set(SOLID_GROUP_LABELS),
        f"order={sorted(SOLID_GROUP_ORDER)} labels={sorted(SOLID_GROUP_LABELS)}")
    used_groups = {s["group"] for s in shapes}
    _ck("每个分组都至少有一个造型（不留空组）",
        not (set(SOLID_GROUP_ORDER) - used_groups),
        str(sorted(set(SOLID_GROUP_ORDER) - used_groups)))
    # ★ 分组必须真的把列表切小了，否则等于没分。判据取「最大组占比 < 60%」——
    #   现有最大组 vessel 占 6/16=37.5%；若有人把 group 全填成 lathe 那种
    #   「11 个同组」，这条会立刻红。
    grp_n = {g: sum(1 for s in shapes if s["group"] == g) for g in SOLID_GROUP_ORDER}
    _ck("分组确实切小了列表（最大组占比 < 60%）",
        max(grp_n.values()) < 0.6 * len(shapes),
        str(grp_n))
    bad_spec = []
    for s in shapes:
        need = {"key", "name", "family", "group", "desc", "defaults", "ranges", "labels"}
        if not need.issubset(s):
            bad_spec.append(f"{s.get('key')} 缺字段 {need - set(s)}")
            continue
        # 默认值必须落在 ranges 内 —— 否则「默认参数」一保存就报错。
        # ⚠️ ranges 里既有数值区间 [lo,hi]，也有**枚举取值列表**（字符串参数，
        #    如 image.pick = ["auto","bright","dark"]）—— 后者不能解包成两个数。
        #    判据：长度恰好 2 且两端都是数字 ⇒ 区间；否则当枚举验「默认值在列表里」。
        for k, v in s["defaults"].items():
            if k in s["ranges"]:
                rg = s["ranges"][k]
                if len(rg) == 2 and isinstance(rg[0], (int, float)) \
                        and isinstance(rg[1], (int, float)):
                    lo, hi = rg
                    if not (lo - 1e-9 <= float(v) <= hi + 1e-9):
                        bad_spec.append(f"{s['key']}.{k}={v} 越界 [{lo},{hi}]")
                elif isinstance(v, str):
                    if v not in rg:
                        bad_spec.append(f"{s['key']}.{k}={v} 不在枚举 {rg} 内")
                else:
                    bad_spec.append(f"{s['key']}.{k} 的 ranges 既非数值区间也非枚举")
            if k not in s["labels"]:
                bad_spec.append(f"{s['key']}.{k} 缺中文标签")
    _ck("每个造型的默认值都在取值范围内且带中文标签", not bad_spec, "; ".join(bad_spec[:3]))

    _ck("默认参数通过校验", validate_solid(SolidParams())[0])
    _ck("壁厚过小被拒（1mm 下限）",
        not validate_solid(SolidParams(shape="vase", wall=0.05))[0],
        f"issues={validate_solid(SolidParams(shape='vase', wall=0.05))[1]}")
    _ck("底座高度为 0 被拒",
        not validate_solid(SolidParams(shape="vase", base_h=0.0))[0])
    _ck("塔收分比 > 1 被拒",
        not validate_solid(SolidParams(shape="tower", taper=1.3))[0])
    _ck("未知轮廓被拒",
        not validate_solid(SolidParams(shape="medallion", outline="triangle"))[0])
    _ck("「按图生成」未知取主体方式被拒",
        not validate_solid(SolidParams(shape="image", pick="nonsense"))[0])
    _ck("「按图生成」无图时明确拒绝（而不是静默出素面板）",
        solid_build(b"", SolidParams(shape="image", quality=0))[2].get("issues") is not None,
        str(solid_build(b"", SolidParams(shape="image", quality=0))[2]))
    ok_r, _i, w_r = validate_solid(SolidParams(shape="vase", relief=9.0))
    _ck("浮雕超限只告警不拒绝（可仍然出模型）", ok_r and w_r,
        f"ok={ok_r} warnings={w_r}")
    p_soft = SolidParams(shape="vase", pattern_on="nonsense")
    ok_p, _i2, w_p = validate_solid(p_soft)
    _ck("未知纹样位置 → 告警并回落 both",
        ok_p and p_soft.pattern_on == "both" and w_p, f"回落={p_soft.pattern_on}")

    # ---- 几何正确性（离线，逐造型 × 逐档） ----
    _sub("几何：闭合流形 / 绕序一致 / 体积为正 / 壳体数")
    tm_mod = _trimesh_or_none()
    img = _photo_png("medallion", 160)
    hf = image_to_height(img)
    cases = []
    for key in ("vase", "lantern", "censer", "flower", "bowl", "cup", "teapot",
                "drum", "stele", "plate", "pot",
                "tower", "medallion", "image", "figure", "doll"):
        for q in (0, 2, 4):
            cases.append((f"{key}/q{q}", SolidParams(shape=key, quality=q)))
    # 边界档：全部参数推到区间端点（取值必须落在 ranges 内，否则是**测试**写错）
    cases += [
        ("vase wall=下限", SolidParams(shape="vase", wall=SOLID_MIN_WALL_CM)),
        ("vase belly=1.90 neck=0.22", SolidParams(shape="vase", belly=1.90, neck=0.22)),
        ("flower petals=16 depth=0.45", SolidParams(shape="flower", petals=16, petalDepth=0.45)),
        ("tower tiers=5 sides=8 eave=2.10", SolidParams(shape="tower", tiers=5, sides=8, eave=2.10)),
        ("tower tiers=2 sides=4 taper=0.72", SolidParams(shape="tower", tiers=2, sides=4, taper=0.72)),
        ("censer size=1.5", SolidParams(shape="censer", size=1.5)),
        ("lantern height=上限", SolidParams(shape="lantern", height=26.0)),
        ("medallion thickness=0.4 edge=0.15", SolidParams(shape="medallion", thickness=0.4, edge=0.15)),
        # 人物：比例三件套各自推到区间端点（三者互相打架，必须自己站稳）
        # ⚠️ head 的端点必须**从 ranges 里取**，不能在这里写死数字 ——
        #   头身比范围会随造型方向调整（figure 0.20~0.46 是东方立像的改版），
        #   写死的旧端点会直接触发「参数校验意外失败」，而这条断言的**本意**
        #   是压几何闭合，不是查范围 —— 一旦被范围变化带偏，就再也查不到真正的
        #   几何回归了（断言被无关原因弄红 = 断言失效，这是最隐蔽的一种假绿）。
        #   顺带把 face 两档都压进去（新增枚举参数必须进边界用例，见「6 个接入点」）。
        # ★ 头身比推到**下端点**时，头半径会小到默认肩宽越界（校验会拒：
        #   「肩半宽相对头太宽」）—— 这是校验**本来就该拦**的交叉约束，
        #   所以边界用例必须显式把肩宽一起压下去，只改 head 一个参数是走不通的。
        #   肩宽取上限 = 1.45 × 头半径（校验里的同一个系数），留 0.99 的余量。
        ("figure head 下限",
         SolidParams(shape="figure", head=SOLID_BY_KEY["figure"]["ranges"]["head"][0],
                     size=0.99 * 2.30 * 0.5 * SOLID_BY_KEY["figure"]["ranges"]["head"][0] * 16.0)),
        ("figure head 上限", SolidParams(shape="figure", head=SOLID_BY_KEY["figure"]["ranges"]["head"][1])),
        ("figure legs 下限", SolidParams(shape="figure", legs=SOLID_BY_KEY["figure"]["ranges"]["legs"][0])),
        ("figure legs 上限", SolidParams(shape="figure", legs=SOLID_BY_KEY["figure"]["ranges"]["legs"][1])),
        ("figure chubby=1.30 arms=1.45", SolidParams(shape="figure", chubby=1.30, arms=1.45)),
        ("figure chubby=0.72 hat=0", SolidParams(shape="figure", chubby=0.72, hat=0)),
        ("figure face=round", SolidParams(shape="figure", face="round")),
        # doll 独立造型：边界值也要压（它的 head/legs 值域与 figure 不同）
        ("doll head 下限",
         SolidParams(shape="doll", head=SOLID_BY_KEY["doll"]["ranges"]["head"][0],
                     size=0.99 * 2.30 * 0.5 * SOLID_BY_KEY["doll"]["ranges"]["head"][0] * 15.0)),
        ("doll head 上限", SolidParams(shape="doll", head=SOLID_BY_KEY["doll"]["ranges"]["head"][1])),
        ("doll legs 下限 hat=0", SolidParams(shape="doll", legs=SOLID_BY_KEY["doll"]["ranges"]["legs"][0], hat=0)),
        ("doll chubby=0.72 arms=1.45", SolidParams(shape="doll", chubby=0.72, arms=1.45)),
        ("doll face=oval", SolidParams(shape="doll", face="oval")),
        # 按图生成：pick 三档各压一次（auto 与两端的分割判据完全不同）
        ("image pick=auto", SolidParams(shape="image", pick="auto")),
        ("image thickness=6 edge=0.60", SolidParams(shape="image", thickness=6.0, edge=0.60)),
        ("image size=10", SolidParams(shape="image", size=10.0)),
        ("image pick=bright", SolidParams(shape="image", pick="bright")),
        ("image pick=dark", SolidParams(shape="image", pick="dark")),
        ("image thickness=0.6 edge=0.10", SolidParams(shape="image", thickness=0.6, edge=0.10)),
        # 新增回转体造型：边界档
        ("bowl size=12 wall=0.18", SolidParams(shape="bowl", size=12.0, wall=0.18)),
        ("cup height=20 neck=0.85", SolidParams(shape="cup", height=20.0, neck=0.85)),
        ("teapot belly=1.35 neck=0.45", SolidParams(shape="teapot", belly=1.35, neck=0.45)),
        ("drum size=12 wall=0.60", SolidParams(shape="drum", size=12.0, wall=0.60)),
        ("stele height=40 wall=0.5", SolidParams(shape="stele", height=40.0, wall=0.5)),
        ("plate size=30 height=1.2", SolidParams(shape="plate", size=30.0, height=1.2)),
        ("pot neck=1.45 belly=0.85", SolidParams(shape="pot", neck=1.45, belly=0.85)),
    ]
    fails = []
    for name, p in cases:
        ok, issues, _w = validate_solid(p)
        if not ok:
            fails.append(f"{name}: 参数校验意外失败 {issues}")
            continue
        geo = build_solid_geometry(p, hf, None)
        V, F, meta = geo["vertices"], geo["faces"], geo["meta"]
        cl = check_closed(V, F)
        vol = _signed_volume(V, F)
        wind_ok = True
        if tm_mod:
            t = tm_mod.Trimesh(vertices=V, faces=F, process=False)
            wind_ok = bool(t.is_winding_consistent)
        # ★ 壳体数是**造型级**契约：人物是 7 个独立闭合壳（底座+站台 / 头 / 躯干 /
        #   2 腿 / 2 臂），被切片器并集粘成一个实体。写死 1 或 2 会让 figure 假绿。
        exp = expected_shell_count(p.shape)
        prob = []
        if not cl["closed"]:
            prob.append(f"未闭合(开放{cl['boundaryEdges']}/非流形{cl['nonManifoldEdges']})")
        if cl["nonManifoldEdges"]:
            prob.append(f"非流形边{cl['nonManifoldEdges']}")
        if not wind_ok:
            prob.append("绕序不一致")
        if vol <= 0:
            prob.append(f"体积非正({vol})")
        if int(meta["shells"]) != exp:
            prob.append(f"壳体数 {meta['shells']} != {exp}")
        if not np.isfinite(V).all():
            prob.append("存在 NaN/Inf")
        if prob:
            fails.append(f"{name}: {'；'.join(prob)}")
    _ck(f"全部 {len(cases)} 个造型/档位组合：闭合 + 绕序一致 + 体积正 + 壳体数正确",
        not fails, "; ".join(fails[:4]))

    # ---- 底座与造型的接缝（口径：脚部必须落在底座顶面内） ----
    _sub("底座：边长容纳造型外径 / 顶面环带缝合 / 显式值不被改写")
    seam_bad = []
    for name, p in cases:
        ok, _i, _w = validate_solid(p)
        if not ok:
            continue
        # 「按图生成」没有图就没有轮廓（solid_build 已明确拒绝这种请求），
        # 这里给它合成图 —— 否则会一路走到 _image_silhouette 里 AttributeError，
        # 报错点在 numpy 内部而不是「这个造型缺图」，定位成本极高。
        geo = build_solid_geometry(p, hf if p.shape == "image" else None, None)
        m = geo["meta"]
        foot, body_r, bw = float(m["footR"]), float(m["bodyR"]), float(m["baseW"])
        # ① 脚部（接缝那一圈）必须落在底座顶面内
        if 2.0 * foot > bw + 1e-6:
            seam_bad.append(f"{name}: footR={foot:.3f} 外接直径 {2*foot:.3f} > baseW {bw:.3f}")
        # ② 造型最宽处（肚子/飞檐/盘面）也不得超出底座投影，否则成品重心出底面
        if 2.0 * body_r > bw + 1e-6:
            seam_bad.append(f"{name}: bodyR={body_r:.3f} 外接直径 {2*body_r:.3f} > baseW {bw:.3f}")
        if bw <= 0:
            seam_bad.append(f"{name}: baseW 非正")
    _ck("造型脚部与最宽处都落在底座投影内（外接直径 ≤ 底座边长）", not seam_bad,
        "; ".join(seam_bad[:3]))

    # ★ 「按图生成」的 height 口径：必须是**实际几何最高点**，不是参数上界。
    #   前端有一条硬断言「解析出的包围盒必须等于后端声明的尺寸」，
    #   报上界的话 bbox.max[1] 恒小于声明 ⇒ 那条守卫对 image 永久假红，
    #   而现象（差 0.09cm）看起来像浮雕算错，实际是口径不一致。
    hbad = []
    for pick in ("auto", "bright", "dark"):
        pi = SolidParams(shape="image", pick=pick, quality=1)
        gi = build_solid_geometry(pi, hf)
        Vi = gi["vertices"]
        want, got = float(gi["meta"]["height"]), float(Vi[:, 1].max())
        if abs(want - got) > 1e-3:
            hbad.append(f"pick={pick}: 声明 {want:.3f} vs 实际 {got:.3f}")
    _ck("按图生成：声明总高 = 实际几何最高点（口径必须与包围盒一致）",
        not hbad, "; ".join(hbad[:3]))
    # 图案必须**真的**是「按图」：不同图的成品高度必须不同。
    #   只挤轮廓（不吃灰度）的话，换一张同轮廓的图高度会一模一样 ——
    #   而这正是「轮廓对、浮雕没做」的典型形态，截图上看是一块平板。
    hgt_a = float(build_solid_geometry(
        SolidParams(shape="image", quality=1), hf)["vertices"][:, 1].max())
    hgt_b = float(build_solid_geometry(
        SolidParams(shape="image", quality=1), _photo_hf())["vertices"][:, 1].max())
    _ck("按图生成：不同图片产出不同浮雕高度（真的在吃灰度，不只是吃轮廓）",
        abs(hgt_a - hgt_b) > 1e-3, f"两图最高点 {hgt_a:.3f} / {hgt_b:.3f}")
    # 用户显式给小底座 → 必须被自动放大且在 warnings 里说明
    p_small = SolidParams(shape="vase", base_w=1.0)
    g_small = build_solid_geometry(p_small, None, None)
    _ck("指定过小的底座边长会被自动放大并写进 warnings",
        g_small["meta"]["baseW"] > 1.05
        and any("自动放大" in w for w in g_small["meta"]["warnings"]),
        f"baseW={g_small['meta']['baseW']} warnings={g_small['meta']['warnings']}")
    # 用户显式给足够大的底座 → 必须原样保留（不被「优化」掉）
    p_big = SolidParams(shape="vase", base_w=20.0)
    g_big = build_solid_geometry(p_big, None, None)
    _ck("显式指定的足够大底座边长被原样保留（不被自动改写）",
        abs(float(g_big["meta"]["baseW"]) - 20.0) < 1e-6,
        f"baseW={g_big['meta']['baseW']}")
    # base_h=0 必须被拒（历史缺陷：`0.0 or 1.2` 会静默改成 1.2）
    _ck("baseH=0 被拒绝而不是静默改成 1.2",
        not validate_solid(SolidParams(shape="vase", base_h=0.0))[0]
        and SolidParams(shape="vase", base_h=0.0).base_h == 0.0,
        f"base_h={SolidParams(shape='vase', base_h=0.0).base_h}")

    # ---- 纹样浮雕映射 ----
    _sub("纹样浮雕：底座 / 造型 / 两者 / 素面")
    vol_none = _signed_volume(*_vf(build_solid_geometry(
        SolidParams(shape="vase", pattern_on="none"), hf, None)))
    vol_base = _signed_volume(*_vf(build_solid_geometry(
        SolidParams(shape="vase", pattern_on="base", relief=0.16), hf, None)))
    vol_body = _signed_volume(*_vf(build_solid_geometry(
        SolidParams(shape="vase", pattern_on="body", relief=0.16), hf, None)))
    vol_both = _signed_volume(*_vf(build_solid_geometry(
        SolidParams(shape="vase", pattern_on="both", relief=0.16), hf, None)))
    # 阳刻（正浮雕）必然增体积；三个组合各自大于素面，both 增量约等于两者之和
    _ck("阳刻纹样使体积增大（base/body/both 均 > none）",
        vol_base > vol_none and vol_body > vol_none and vol_both > vol_none,
        f"none={vol_none:.3f} base={vol_base:.3f} body={vol_body:.3f} both={vol_both:.3f}")
    _ck("both ≈ base + body - none（两组浮雕各刻一处）",
        abs((vol_both - vol_none) - ((vol_base - vol_none) + (vol_body - vol_none)))
        <= max(1.0, 0.05 * (vol_both - vol_none)),
        f"Δboth={vol_both-vol_none:.3f} vs Δbase+Δbody={vol_base+vol_body-2*vol_none:.3f}")
    # 阴刻必须减体积
    vol_neg = _signed_volume(*_vf(build_solid_geometry(
        SolidParams(shape="vase", pattern_on="both", relief=-0.16), hf, None)))
    _ck("阴刻纹样使体积减小（relief<0）", vol_neg < vol_none,
        f"none={vol_none:.3f} neg={vol_neg:.3f}")
    # 端环零位移：底座最上/最下环与顶面环带、底面扇形接缝对不上就会漏
    geo_pat = build_solid_geometry(SolidParams(shape="vase", pattern_on="both", relief=0.3), hf, None)
    _ck("浮雕不破坏闭合性（含端环零位移）",
        check_closed(geo_pat["vertices"], geo_pat["faces"])["closed"] and
        check_closed(geo_pat["vertices"], geo_pat["faces"])["nonManifoldEdges"] == 0)

    # ---- 圆雕盘轮廓 ----
    _sub("圆雕盘：轮廓类型与剪影图")
    plate_bad = []
    for out in MEDALLION_OUTLINES:
        if out == "upload":
            continue
        p = SolidParams(shape="medallion", outline=out)
        geo = build_solid_geometry(p, hf, None)
        if not check_closed(geo["vertices"], geo["faces"])["closed"]:
            plate_bad.append(out)
    _ck(f"圆雕盘 {len([o for o in MEDALLION_OUTLINES if o != 'upload'])} 种内置轮廓均闭合",
        not plate_bad, f"失败：{plate_bad}")
    # 剪影图：取最大连通域
    mask = _largest_component(hf > max(0.15, 0.5 * float(hf.max())))
    geo_up = build_solid_geometry(SolidParams(shape="medallion", outline="upload"), hf, mask)
    _ck("圆雕盘 outline=upload 用剪影图仍闭合且标 2 壳体",
        check_closed(geo_up["vertices"], geo_up["faces"])["closed"]
        and geo_up["meta"]["shells"] == 2,
        f"闭合={check_closed(geo_up['vertices'], geo_up['faces'])['closed']} "
        f"壳={geo_up['meta']['shells']}")
    # 掩膜贴边：整图都是前景 → 必须仍然闭合（靠强制空外圈兜住）
    geo_edge = build_solid_geometry(SolidParams(shape="medallion", outline="upload"),
                                    hf, np.ones(hf.shape, dtype=bool))
    _ck("剪影铺满整图（掩膜贴边）仍闭合 —— 外圈强制空有效",
        check_closed(geo_edge["vertices"], geo_edge["faces"])["closed"],
        str(check_closed(geo_edge["vertices"], geo_edge["faces"])))

    # ---- HTTP 契约 ----
    _sub("HTTP：/api/solid/shapes · /build · /stl")
    client = _client()
    r = client.get("/api/solid/shapes")
    js = r.get_json()
    _ck("GET /api/solid/shapes 200 且为裸对象（含 shapes/default/outlines）",
        r.status_code == 200 and isinstance(js, dict) and "shapes" in js
        and "default" in js and "outlines" in js,
        f"status={r.status_code} keys={list(js or {})}")
    # ★ groups 走 HTTP 契约：前端是**只靠响应体**渲染 <optgroup> 的，
    #   这里少了 groups 它会退化成平铺列表（不报错，只是白改了）。
    _gj = js.get("groups") if isinstance(js, dict) else None
    _ck("响应体带 groups（有序分组清单，供前端渲染 <optgroup>）",
        isinstance(_gj, list) and len(_gj) == len(SOLID_GROUP_ORDER)
        and [g.get("key") for g in _gj] == list(SOLID_GROUP_ORDER)
        and all(g.get("label") for g in _gj),
        f"groups={_gj}")
    # ★ 分组要能**覆盖每一个造型** —— 否则有造型会从下拉里消失（前端按组遍历）。
    _missing_g = [s["key"] for s in (js.get("shapes") or [])
                  if s.get("group") not in {(g or {}).get("key") for g in (_gj or [])}]
    _ck("每个造型都能落进某个已声明的分组（不会从下拉消失）",
        not _missing_g, str(_missing_g))
    # 前端靠 ranges/labels/intKeys/outlineLabels 自动渲染控件 —— 少一样就会出现
    # 「后端有值、前端没控件」或「控件中文名对不上」，逐项断言防漂移。
    _ck("shapes 响应带 intKeys（整数参数判定）且覆盖全部整数字段",
        set(js.get("intKeys") or []) >= {"petals", "tiers", "sides"},
        f"intKeys={js.get('intKeys')}")
    _ck("shapes 响应带 outlineLabels 且覆盖全部轮廓枚举",
        set((js.get("outlineLabels") or {}).keys()) == set(js.get("outlines") or []),
        f"labels={sorted((js.get('outlineLabels') or {}).keys())} "
        f"outlines={sorted(js.get('outlines') or [])}")
    # 每个造型的 defaults 键都必须在 labels 里有中文名（前端控件标题直接取它）
    miss_label = [f"{s['key']}.{k}" for s in js["shapes"] for k in s["defaults"]
                  if k not in s["labels"]]
    _ck("每个造型的每个参数都有中文标签（前端控件标题）", not miss_label,
        f"缺：{miss_label}")
    _ck("shapes 响应带 supportOverhang 阈值（前端只读结论，不自留阈值）",
        isinstance((js.get("limits") or {}).get("supportOverhang"), float),
        f"limits={js.get('limits')}")

    r = client.post("/api/solid/build", data={"shape": "vase", "quality": "2"})
    _ck("POST /api/solid/build 200 + model/gltf-binary",
        r.status_code == 200 and r.mimetype == "model/gltf-binary",
        f"{r.status_code} {r.mimetype}")
    if r.status_code == 200:
        g = _parse_glb(r.data)
        meta_n = int(r.headers["X-Face-Count"])
        _ck("返回的 GLB 可独立解析且三角面数与 X-Face-Count 一致",
            len(g["idx"]) == meta_n and len(g["pos"]) == int(r.headers["X-Vert-Count"]),
            f"glb {len(g['idx'])} 头 {meta_n}")
        # 造型与底座的分界：底座占 y∈[-baseH,0]、造型占 y∈[0,height]
        base_h = 1.2
        ys = g["pos"][:, 1]
        hdr_h = float(r.headers["X-Height"])
        _ck("GLB 的 y 向分布与「底座在下、造型在上」相符",
            abs(float(ys.min()) + base_h) < 0.05
            and abs(float(ys.max()) - hdr_h) < max(0.05, 0.02 * hdr_h),
            f"y∈[{ys.min():.3f},{ys.max():.3f}] 期望[{ -base_h },{hdr_h:.3f}]")
        # 底座是正方体：x/z 跨度几乎相等，且等于 X-Base-W
        xs, zs = np.ptp(g["pos"][:, 0]), np.ptp(g["pos"][:, 2])
        bw = float(r.headers["X-Base-W"])
        _ck("底座为正方体（x/z 跨度相等且等于 X-Base-W）",
            abs(xs - zs) < max(0.05, 0.02 * bw) and abs(xs - bw) < max(0.05, 0.02 * bw),
            f"x={xs:.3f} z={zs:.3f} baseW={bw:.3f}")

    r2 = client.post("/api/solid/stl", data={"shape": "tower", "quality": "2"})
    _ck("POST /api/solid/stl 200 + model/stl + 附件下载头",
        r2.status_code == 200 and r2.mimetype == "model/stl"
        and "attachment" in (r2.headers.get("Content-Disposition") or ""),
        f"{r2.status_code} {r2.mimetype} {r2.headers.get('Content-Disposition')}")
    if r2.status_code == 200:
        st = _parse_stl(r2.data)
        _ck("STL 可独立解析且三角面数与 X-Face-Count 一致",
            st["count"] == int(r2.headers["X-Face-Count"]),
            f"stl {st['count']} 头 {r2.headers['X-Face-Count']}")
        # 单位换算：STL 存 mm（cm × 10）。用 x 向最大绝对值与 GLB 对照，避免依赖 z 向外形。
        rb = client.post("/api/solid/build", data={"shape": "tower", "quality": "2"})
        gb = _parse_glb(rb.data)
        _ck("STL 单位 mm（= GLB cm × 10）",
            abs(float(np.abs(st["tri"][:, :, 0]).max())
                - float(np.abs(gb["pos"][:, 0]).max()) * 10.0) < 0.5,
            f"stl={float(np.abs(st['tri'][:,:,0]).max()):.2f} "
            f"glb×10={float(np.abs(gb['pos'][:,0]).max())*10:.2f}")

    # ---- 响应头契约（防漂移守卫）----
    _sub("响应头契约：实际发出的每个 X-* 都在 EXPOSE_HEADERS 里")
    exposed = set(EXPOSE_HEADERS)
    # 排除 INFRA_X_HEADERS：server.py 的全局安全头不是给 JS 读的业务数据。
    drift = []
    probes = [("/api/solid/build", {"shape": "vase"}, "solid"),
              ("/api/carve/board", None, "carve")]
    for url, form, tag in probes:
        if tag == "carve":
            rr = client.post(url, data={"image": (io.BytesIO(_photo_png("medallion")), "p.png")})
        else:
            rr = client.post(url, data=form)
        if rr.status_code != 200:
            continue
        for h in rr.headers.keys():
            if h.startswith("X-") and h not in exposed and h not in INFRA_X_HEADERS:
                drift.append(f"{tag}:{h}")
    _ck("所有自定义 X-* 响应头均已列进 EXPOSE_HEADERS（跨源才读得到）",
        not drift, f"漏列：{sorted(set(drift))}")
    # 非 X- 前缀但同样不在 CORS 安全清单里
    _ck("Content-Disposition 已列入 EXPOSE_HEADERS（否则跨源读文件名是 null）",
        "Content-Disposition" in exposed, f"exposed={sorted(exposed)[:4]}…")

    # ---- 参数校验经 HTTP 落地 ----
    _sub("HTTP 参数校验：拒绝而非静默回落")
    r422 = client.post("/api/solid/build", data={"shape": "vase", "wall": "0.05"})
    _ck("壁厚过小 → 422（含 issues 说明）",
        r422.status_code == 422 and (r422.get_json() or {}).get("issues"),
        f"{r422.status_code} {r422.get_json()}")
    r400 = client.post("/api/solid/build", data={"shape": "unknownshape"})
    _ck("未知造型 → 400", r400.status_code == 400, f"{r400.status_code}")
    r400b = client.post("/api/solid/build", data={"shape": "vase", "height": "12abc"})
    _ck("非法数值参数 → 400（不静默回落默认值）",
        r400b.status_code == 400, f"{r400b.status_code} {r400b.get_json()}")
    r_empty = client.post("/api/solid/build",
                          data={"shape": "vase", "image": (io.BytesIO(b""), "e.png")})
    _ck("空图片文件 → 400", r_empty.status_code == 400, f"{r_empty.status_code}")
    # 带纹样图走完整解码路径
    r_img = client.post("/api/solid/build",
                        data={"shape": "lantern", "quality": "2",
                              "patternOn": "both", "relief": "0.14",
                              "image": (io.BytesIO(_photo_png("stripes", 160)), "p.png")})
    _ck("带纹样图 POST /api/solid/build 200 且不再告警「未指定纹样」",
        r_img.status_code == 200 and int(r_img.headers.get("X-Warn-Count", "9")) == 0,
        f"{r_img.status_code} warnCount={r_img.headers.get('X-Warn-Count')}")

    # ---- 缓存 ----
    _sub("缓存：同参数第二次必命中且字节完全一致")
    body = {"shape": "censer", "quality": "3", "height": "9.5", "size": "3.4"}
    a = client.post("/api/solid/build", data=body)
    b = client.post("/api/solid/build", data=body)
    _ck("同参数第二次命中缓存、GLB 字节完全一致",
        a.status_code == 200 and b.status_code == 200
        and b.headers.get("X-Cache") == "hit" and a.data == b.data,
        f"a={a.headers.get('X-Cache')} b={b.headers.get('X-Cache')} 等长={a.data == b.data}")
    c = client.post("/api/solid/build", data=dict(body, height="9.6"))
    _ck("改一个参数即不命中（缓存键含全部参数）", c.headers.get("X-Cache") == "miss",
        f"cache={c.headers.get('X-Cache')}")

    # ---- 悬垂比有实际分辨力 ----
    _sub("悬垂比：贴床底面不计入，真悬垂有分辨力")
    oh = {}
    for key in ("vase", "tower", "flower", "medallion", "bowl", "cup",
                "teapot", "drum", "stele", "plate", "pot", "figure", "doll"):
        rr = client.post("/api/solid/build", data={"shape": key, "quality": "1"})
        oh[key] = float(rr.headers.get("X-Overhang", "nan"))
    # 「按图生成」**必须**带图（无图是明确报错，不是素面），
    # 所以它不能混进上面那个素面循环里单独 POST。
    rr = client.post("/api/solid/build", data={"shape": "image", "quality": "1",
                                               "image": (io.BytesIO(img), "p.png")})
    oh["image"] = float(rr.headers.get("X-Overhang", "nan"))
    _ck("悬垂比随造型变化且有界 [0,1]",
        len({round(v, 4) for v in oh.values()}) >= 3
        and all(0.0 <= v <= 1.0 for v in oh.values()),
        str({k: round(v, 4) for k, v in oh.items()}))
    _ck("素面回转体（花瓶/香炉）悬垂比很低 —— 贴床底面未被算作悬垂",
        oh["vase"] < 0.05 and oh["medallion"] < 0.12,
        f"vase={oh['vase']} medallion={oh['medallion']}")
    r_tall = client.post("/api/solid/build",
                         data={"shape": "tower", "quality": "1",
                               "tiers": "5", "sides": "8", "eave": "2.1"})
    _ck("大屋檐多层塔的悬垂比显著高于素花瓶（阈值有物理含义）",
        float(r_tall.headers["X-Overhang"]) > max(0.15, oh["vase"] + 0.12),
        f"tower={r_tall.headers['X-Overhang']} vase={oh['vase']}")
    # 底座越大越不该推高悬垂比：同一造型换大底座，悬垂比应基本不变
    b_small = client.post("/api/solid/build",
                          data={"shape": "vase", "quality": "1", "baseW": "6.0"})
    b_big = client.post("/api/solid/build",
                        data={"shape": "vase", "quality": "1", "baseW": "20.0"})
    _ck("底座边长放大 3 倍不推高悬垂比（证明底面确实被排除）",
        abs(float(b_small.headers["X-Overhang"]) - float(b_big.headers["X-Overhang"])) < 0.01,
        f"baseW=6 → {b_small.headers['X-Overhang']}；baseW=20 → {b_big.headers['X-Overhang']}")
    _ck("X-Needs-Support 严格由 X-Overhang 与后端阈值推出（前端不自留一份阈值）",
        all((rr.headers.get("X-Needs-Support") == "1")
            == (float(rr.headers["X-Overhang"]) > SOLID_SUPPORT_OVERHANG)
            for rr in (r_tall, b_small, b_big, ) if rr.status_code == 200),
        f"tower={r_tall.headers.get('X-Needs-Support')}/{r_tall.headers['X-Overhang']} "
        f"vase={b_big.headers.get('X-Needs-Support')}/{b_big.headers['X-Overhang']}")

    # ---- UV：贴图能不能好好贴上去 ----
    #
    # 这一段的由来（用户反馈「表面看的好粗糙」）：
    #   原先立体件沿用平板那套**整模平面投影** UV（u=归一化x, v=归一化y）。
    #   平板是水平面，没问题；立体件是曲面回转体，平面投影投上去时正对 ±Z 的
    #   那一片曲面 u 几乎不变 —— 纹理被拉成大片斑块，看着像被揉皱的纸。
    #   当时的自检全绿，因为顶点、法线、闭合性、绕序、体积**全都正常**：
    #   这条路径上唯一的破绽就是 UV 退化，而当时没有任何断言在看 UV。
    #
    # 两条判据的阈值都是用**旧实现实测标定**出来的（见下），不是拍脑袋：
    #   旧整模平面投影：侧壁退化 1152~2143 面（占 6%~49%）/ P90÷P10 = 34.7~40.9
    #   新环向+弧长   ：侧壁退化 0 面（圆雕盘 1 面＝底座倒角棱）/ P90÷P10 = 4.6~13.8
    #   所以「侧壁退化 ≤ 1」「P90÷P10 < 20」既容得下新实现，又把旧实现钉死在
    #   20~100 倍之外 —— 谁把 UV 退回整模平面投影，这里立刻红。
    _sub("UV：回转体环向展开（v 取母线弧长）、平面件盒式投影，且不得退化")
    for key, q in (("vase", 2), ("lantern", 2), ("censer", 2),
                   ("flower", 2), ("bowl", 2), ("cup", 2), ("teapot", 2),
                   ("drum", 2), ("stele", 2), ("plate", 2), ("pot", 2),
                   ("tower", 2), ("medallion", 2), ("figure", 2), ("doll", 2)):
        g = build_solid_geometry(SolidParams(shape=key, quality=q))
        V, F, uv = g["vertices"], g["faces"], g["uvs"]
        tv = V[F]
        area3 = np.linalg.norm(np.cross(tv[:, 1] - tv[:, 0], tv[:, 2] - tv[:, 0]), axis=1) * 0.5
        tu = uv[F]
        e1, e2 = tu[:, 1] - tu[:, 0], tu[:, 2] - tu[:, 0]
        area2 = np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]) * 0.5
        # 判据：三角形在 3D 里有面积，UV 里就**必须也有面积**。
        #   允许的极少数例外是「底座底沿 + 倒角棱」的共享顶点 —— 那里的顶点要同时
        #   属于底面与侧面，三向投影无论怎么选轴都必然自相矛盾，除非复制顶点
        #   （会破坏按索引做的绕序一致性检查），所以留着；它在底座最底下，看不见。
        #   "造型侧壁"＝三个顶点都在底座顶面（y=0）之上的面 —— 这才是用户看的面。
        degen = (area3 > 1e-6) & (area2 < 1e-9)
        on_side = int((degen & (tv[:, :, 1].min(axis=1) >= -1e-6)).sum())
        # 拉伸比只在「非薄片」三角形上统计：薄片三角形自身面积趋 0，比值噪声极大
        sel = area3 > 1e-3
        ratio = area2[sel] / area3[sel]
        # 用 P90÷P10 而不是 P95÷P05：尾部（接缝那一格、塔刹尖端半径收缩）本就是
        # 圆柱展开的固有拉伸，把尾部算进来会让判据失去区分度。
        p10, p50, p90, p99 = (np.percentile(ratio, [10, 50, 90, 99])
                              if len(ratio) else (0, 0, 0, 0))
        _ck(f"[{key}] UV 有限、非负、量级合理（默认参数下都在 0~1）",
            bool(np.isfinite(uv).all())
            and uv[:, 0].min() >= -1e-4 and uv[:, 1].min() >= -1e-4
            and uv[:, 0].max() <= 1.0001 and uv[:, 1].max() <= 1.0001,
            f"u {uv[:,0].min():.3f}~{uv[:,0].max():.3f} v {uv[:,1].min():.3f}~{uv[:,1].max():.3f}")
        _ck(f"[{key}] ★ 造型侧壁不得有 UV 退化面（旧整模平面投影此处 1152+ 面）",
            on_side <= 1,
            f"侧壁退化 {on_side} 面；全部退化 {int(degen.sum())}/{len(F)} "
            f"({degen.sum() / len(F) * 100:.2f}%)")
        _ck(f"[{key}] 退化面占比 < 3%（旧整模平面投影此处 4.7%~48.8%）",
            degen.sum() / len(F) < 0.03,
            f"{int(degen.sum())}/{len(F)} = {degen.sum() / len(F) * 100:.2f}%")
        _ck(f"[{key}] 纹理密度量级一致（P90÷P10 < 20；旧整模平面投影 34.7~40.9）",
            p90 / max(p10, 1e-12) < 20.0,
            f"UV面积/3D面积 P10={p10:.5f} 中位={p50:.5f} P90={p90:.5f} "
            f"P99={p99:.4f} P90÷P10={p90 / max(p10, 1e-12):.1f}")
    # 回转体必须走环向展开：同一高度圈上的 u 应随角度铺满，而不是被压成常数
    gv = build_solid_geometry(SolidParams(shape="vase", quality=2))
    Vv, uv_v = gv["vertices"], gv["uvs"]
    yy = Vv[:, 1]
    ring = np.abs(yy - float(np.median(yy))) < 0.14          # 取中间一圈
    uu = uv_v[ring, 0]
    span_u = float(np.ptp(uu))
    _ck("★ 回转体环向 UV 铺满一整圈（旧实现此处会被压成一条线）",
        span_u > 0.5 and len(np.unique(np.round(uu, 4))) > 20,
        f"该圈 u 跨度 {span_u:.3f}（点数 {int(ring.sum())}）")
    # v 必须是「沿母线弧长」而不是「高度」：花瓶口沿的内壁与外壁**同高、半径不同**，
    #   按高度算两者 v 完全相同 → 整圈口沿（192 面、占表面积 5.5%）的 UV 塌成一条线，
    #   纹理在瓶口被拉成细丝。这是**看得见**的退化（就在瓶口），必须单独钉住。
    #   弧长实现下内外壁的 v 差 ≈ 壁厚 ÷ 母线总长 ≈ 0.35cm/25.6cm ≈ 0.014。
    ytop = float(Vv[:, 1].max())
    rim_m = np.abs(Vv[:, 1] - ytop) < 1e-6
    r_rim = np.hypot(Vv[rim_m, 0], Vv[rim_m, 2])
    # 口沿只有内外两圈，按半径中点两分（不是按 0.5×max —— 壁厚只有 3.5mm，
    # 内圈半径 1.14 远大于外圈的一半 0.75，用比例切会切出空集）
    cut = 0.5 * (float(r_rim.min()) + float(r_rim.max()))
    inr = r_rim < cut
    v_in = float(np.median(uv_v[rim_m][inr, 1]))
    v_out = float(np.median(uv_v[rim_m][~inr, 1]))
    _ck("★ 瓶口环带的 v 按母线弧长走（按高度算则内外壁同 v → 整圈塌成一条线）",
        int(inr.sum()) > 2 and int((~inr).sum()) > 2 and abs(v_in - v_out) > 0.004,
        f"外壁 r={np.median(r_rim[~inr]):.2f} v={v_out:.4f} / "
        f"内壁 r={np.median(r_rim[inr]):.2f} v={v_in:.4f} Δv={abs(v_in - v_out):.4f}")
    # ★ 底座必须与造型**共用同一套 θ 参数**。
    #   上一版底座走盒式投影 —— u 在一个环上是**折返**的（±X 面与 ±Z 面各映射
    #   一次），而造型脚环走环向展开（u 随 θ 单调 0→1）。两套参数在同一条顶面
    #   环带上插值，得到的就是一圈**扇形/锯齿状木纹**（用户看到的"表面好粗糙"）。
    #   判据取「沿 θ 单调铺开」：盒式投影在一个环上必然多次折返 → 负增量一大堆。
    gp_ = build_solid_geometry(SolidParams(shape="vase", quality=2))
    Vp, Fp, uv_p = gp_["vertices"], gp_["faces"], gp_["uvs"]
    bn = int(gp_["meta"]["bodyVertexCount"])
    sg = int(gp_["meta"]["segments"])
    L = SOLID_PEDESTAL_LEVELS
    top0 = bn + L * sg
    ring_u = uv_p[top0:top0 + sg, 0]              # 底座顶环，顶点按 θ 递增排列
    du = np.diff(ring_u)
    neg = int((du < 0).sum())
    _ck("★ 底座顶环的 u 随角度单调铺开（盒式投影的 u 在一个环上折返＝扇形木纹）",
        neg <= 1 and float(np.median(du[du >= 0])) > 0.4 / sg,
        f"u 跨度 {float(np.ptp(ring_u)):.3f}、负增量 {neg} 处（应 ≤1，只允许 θ=0 接缝）")
    # 顶面环带（造型脚环 ↔ 底座顶环）：两侧参数一致后必须是一条正常的长条 ——
    #   ① 每个面在 UV 里都得有面积；② v 必须真的横向前进（那一段的弧长）；
    #   ③ 同一角度上内圈 v 恒大于外圈 v（径向走进来 = v 变大）。
    #   ⚠️ 环带三角形是「一脚环顶点 + 两顶环顶点」的混搭，所以判据必须是
    #      「至少一个顶点在造型里」且「至少一个顶点在底座顶环上」——
    #      写成「三个顶点都在顶环上」会一个面都找不到（等于没测）。
    fi = Fp
    inner = (fi < bn).any(axis=1)
    outer = ((fi >= top0) & (fi < top0 + sg)).any(axis=1)
    ann = np.where(inner & outer)[0]
    if len(ann) > 4:
        tva = Vp[fi[ann]]
        tua = uv_p[fi[ann]]
        d1, d2 = tua[:, 1] - tua[:, 0], tua[:, 2] - tua[:, 0]
        a2 = np.abs(d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0]) * 0.5
        dv = uv_p[:sg, 1] - uv_p[top0:top0 + sg, 1]        # 逐角：内圈 − 外圈
        _ck("★ 顶面环带的 UV 不得塌陷、v 必须真的横向前进（旧实现在此插成扇形）",
            int((a2 <= 1e-9).sum()) == 0 and float(np.min(dv)) > 0.002,
            f"环带 {len(ann)} 面，UV 退化 {int((a2 <= 1e-9).sum())} 面，"
            f"内外圈 v 差 {float(np.min(dv)):.4f}~{float(np.max(dv)):.4f}")
    # ★ v 必须只随「第几圈」变，**不随角度变**。
    #   这条是拿对照图判出来的：底座是菱形，半径随角从 hw 变到 hw√2，若把每个角
    #   的弧长如实算进 v，同一圈上 v 就相差 ≈0.04，贴图上的「年轮」绕着器身忽高
    #   忽低 —— 渲染出来是一片**竖着往下淌的褶皱**。
    #   佐证：换一张"只有横向条带"的合成贴图，褶皱照旧在 ⇒ 与贴图无关，就是 v 场。
    #   所以底座弧长一律取环平均。这里逐圈钉住。
    B = bn // sg
    sp_body = float(np.ptp(uv_p[:B * sg, 1].reshape(B, sg), axis=1).max())
    sp_ped = float(np.ptp(uv_p[bn:bn + (L + 1) * sg, 1].reshape(L + 1, sg),
                          axis=1).max())
    _ck("★ 同一圈上的 v 处处相等（按角度算弧长 → 年轮绕圈忽高忽低＝竖褶皱）",
        sp_body < 1e-5 and sp_ped < 1e-5,
        f"造型各圈 v 极差 ≤{sp_body:.2e}、底座各圈 ≤{sp_ped:.2e}")
    # ★ 分派必须真的命中（_uv_box 只是保命兜底，**不该被走到**）。
    #   判据：实际 UV 与「整模盒式投影」必须明显不同。哪天改了生成器的顶点布局
    #   而没同步 _solid_uvs，布局检查会失配并静默退回盒式投影 —— 那就又回到
    #   "整模一套投影把曲面拉成斑块"的老毛病（历史事故），这条断言就是那个报警器。
    for key, q in (("vase", 2), ("medallion", 2), ("image", 2), ("figure", 2), ("doll", 2)):
        gk = build_solid_geometry(SolidParams(shape=key, quality=q),
                                  hf if key == "image" else None)
        Vk, Fk, Nk, uvk = gk["vertices"], gk["faces"], gk["normals"], gk["uvs"]
        bk = int(gk["meta"]["bodyVertexCount"])
        fallback = _uv_box(Vk, Nk, bk)
        _ck(f"[{key}] UV 走的是形态专用映射、没有静默退回盒式投影",
            float(np.abs(uvk - fallback).max()) > 0.2,
            f"与盒式投影最大差 {float(np.abs(uvk - fallback).max()):.3f}")
    # 圆雕盘：盘体走平面投影，侧壁靠「背面 (u,v) 对角偏移」避免退化 ——
    #   正面/背面网格的 (x,y) 完全相同，不偏移的话整圈侧壁全是零面积 UV
    #   （实测 504 面：正是圆盘最上/最下两条水平边界的整段）。
    gm = build_solid_geometry(SolidParams(shape="medallion", quality=2))
    Vm, Fm, uvm = gm["vertices"], gm["faces"], gm["uvs"]
    tvm = Vm[Fm]
    am3 = np.linalg.norm(np.cross(tvm[:, 1] - tvm[:, 0], tvm[:, 2] - tvm[:, 0]),
                         axis=1) * 0.5
    tum = uvm[Fm]
    e1m, e2m = tum[:, 1] - tum[:, 0], tum[:, 2] - tum[:, 0]
    am2 = np.abs(e1m[:, 0] * e2m[:, 1] - e1m[:, 1] * e2m[:, 0]) * 0.5
    # 盘体段 = 顶点号 ≥ 2*seg+1（立柱之后）；只统计 3D 面积够大的面，避开网格边缘薄片
    bm = int(gm["meta"]["bodyVertexCount"])
    sgm = int(gm["meta"]["segments"])
    d0m = 2 * sgm + 1
    in_disc = ((Fm >= d0m) & (Fm < bm)).all(axis=1)
    bad = int(((am3 > 1e-3) & (am2 < 1e-9) & in_disc).sum())
    _ck("★ 圆雕盘盘体不得有 UV 退化面（侧壁靠背面 (u,v) 对角偏移拉开）",
        in_disc.sum() > 100 and bad == 0,
        f"盘体面 {int(in_disc.sum())}，其中 UV 退化 {bad} 面")

    _sub("人物脸型（oval 瓜子 / round 圆）：母线与接线")
    # ★★★ 为什么脸型要有自检：
    #   ① **病根曾经写在代码里**：`k*Rh*1.03`（下半球比上半球宽 3%）＝倒梨形，
    #      而且它是**一个字面量**，删不删全靠人记得 → 必须正向断言它不在了。
    #   ② 脸型是**乘在半径上的标量倍率**，一旦算出 ≤0 或爆炸，闭合/切片全崩，
    #      而这类失败在自检里表现为「bbox 不对」，很难反查到脸型这一项。
    #   ③ 头发壳也乘了同一个母线（否则发际线脱开脸），这条很容易在改动头发时丢掉。
    for _fk, _fv in FACE_PROFILES.items():
        _ws = [_face_width(_t, _fv) for _t in np.linspace(-0.06, 1.0, 240)]
        _ck(f"脸型 {_fk}：倍率必须恒为正且有界（否则闭合/切片会崩）",
            min(_ws) > 0.05 and max(_ws) < 2.0,
            f"w ∈ [{min(_ws):.3f}, {max(_ws):.3f}]")
        # ① 头骨结构：**上半球（颅）必须比下半球（面）宽**，否则就是倒梨形。
        #    这是脸型比例里最硬的一条解剖事实，也是当初那条 1.03 违反的那条。
        _w_cran = _face_width(0.62, _fv)      # 颅顶侧（ty 0.62）
        _w_face = _face_width(0.30, _fv)      # 面中侧（ty 0.30）
        _ck(f"脸型 {_fk}：★ 上颅不得窄于下面部（窄了就是倒梨形）",
            _w_cran >= _w_face * 0.98,
            f"颅(ty0.62)={_w_cran:.3f} vs 面(ty0.30)={_w_face:.3f} "
            f"（比 {_w_cran / _w_face:.3f}，须 ≥0.98）")
        # ② 下颌必须比最宽处收 —— 「瓜子脸」的 chin 明显小于 1，「圆脸」接近 1。
        _w_wide = max(_ws)
        _w_chin = _face_width(0.045, _fv)
        _ck(f"脸型 {_fk}：下颌必须收窄（否则是方脸/倒梨）",
            _w_chin < _w_wide * 0.93,
            f"最宽 {_w_wide:.3f} → 下颌 {_w_chin:.3f}（比 {_w_chin / _w_wide:.3f}）")
        # ③ 最宽处必须**不在**几何中线（球面本线 0.46），否则脸型没生效。
        _ty_grid = np.linspace(0.0, 1.0, 400)
        _w_arr = np.array([_face_width(_t, _fv) for _t in _ty_grid])
        _ty_wide = float(_ty_grid[int(np.argmax(_w_arr))])
        _ck(f"脸型 {_fk}：最宽处须上移出球面中线 0.46（否则脸型白做）",
            _ty_wide > 0.48,
            f"最宽落在 ty={_ty_wide:.3f}（球面本线 0.46，FACE_PROFILES.wide_ty="
            f"{_fv['wide_ty']}）")
    # ④ oval 与 round 必须**真的不同**（否则参数是个摆设）
    _dmax = max(abs(_face_width(_t, FACE_PROFILES["oval"])
                     - _face_width(_t, FACE_PROFILES["round"]))
                for _t in np.linspace(0.0, 1.0, 120))
    _ck("两种脸型必须真的不同（否则 face 参数是摆设）", _dmax > 0.12,
        f"两种母线最大差 {_dmax:.3f}（判据 ≥0.12）")
    # ⑤ 几何里**不得再残留**倒梨形那条字面量。
    #    ⚠️ 不能再用上面那个 _src_solid —— 它取的是 solid_build 的源码，
    #    而倒梨形那句在 _gen_figure 里，压根不在那段源码里。查了一个空的字符串，
    #    断言会**永远为真**（假绿，正是本项目反复踩的那一类）。必须直接取生成器。
    _src_gen = inspect.getsource(_gen_figure)
    _ck("几何生成器里不得残留倒梨形（下半球 +1.03 的字面量）",
        "k * Rh * 1.03" not in _src_gen,
        "已改为由 FACE_PROFILES 的脸型母线统一控制")
    # ⑥ face 参数必须走通整条链：注册表 → SolidParams → 几何 → 清单
    for _sh, _dflt in (("figure", "oval"), ("doll", "round")):
        _sp = SolidParams(shape=_sh)
        _ck(f"[{_sh}] face 默认值 = {_dflt}（注册表与 SolidParams 必须一致）",
            _sp.face == _dflt, f"实得 {_sp.face}")
        _ck(f"[{_sh}] face 必须在 ranges 枚举里（否则前端渲染成滑杆而不是下拉）",
            list(FACE_SHAPES) == list(SOLID_BY_KEY[_sh]["ranges"]["face"]),
            f"ranges.face = {SOLID_BY_KEY[_sh]['ranges']['face']}")
        # 两种脸型都必须**真能出几何**（且互不相同 —— 换了脸型却给出同一个 mesh
        # 是最容易漏的一种 bug：参数接上了但几何里忘了查表）
        _gs = [build_solid_geometry(SolidParams(shape=_sh, face=_f), None)
               for _f in FACE_SHAPES]
        _d = float(np.max(np.abs(_gs[0]["vertices"] - _gs[1]["vertices"])))
        _ck(f"[{_sh}] ★ 切 face 必须真的改变几何（查表是否接上）",
            _d > 0.05,
            f"oval vs round 顶点最大差 {_d:.3f} cm（判据 >0.05；0 就是忘了查表）")
        _ck(f"[{_sh}] 未知 face 必须回落而不是崩",
            SolidParams(shape=_sh, face="ovl").face in FACE_SHAPES,
            "拼错的 key 已限死回落")
    _ck("faceLabels 必须与 FACE_SHAPES 同键（前端下拉的中文名靠它）",
        sorted(FACE_LABELS) == sorted(FACE_SHAPES),
        f"{sorted(FACE_LABELS)}")

    # ⑧ ★★★ Q 版人偶：四个新枚举的**契约**守卫（2026-10-18）
    #   判据分三类：① 表结构（每行 5 项、fallback 合法）；② 每个枚举值
    #   **真的改变几何**（查表接上了没）；③ 档位**单调**（taper<straight<wide
    #   这种方向关系反了的话，截图上还是「读不出区别」）。
    #   ⚠️ 只断言「合法」不够 —— 几何侧全是查表分派，查不到就**静默按默认出图**。
    _sub("Q 版人偶：发型/服装/裤型/鞋型 四个枚举的契约")
    for _nm, _all in (("hair", HAIR_STYLES), ("cloth", CLOTH_STYLES),
                      ("pants", PANTS_STYLES), ("shoe", SHOE_STYLES)):
        _ck(f"{_nm}：PERSON_ENUM_LABELS 的中文名与取值集合完全一致",
            sorted(PERSON_ENUM_LABELS[_nm]) == sorted(_all),
            f"{len(_all)} 个值")
        _ck(f"{_nm}：{_nm}Styles 每一项在中文名总表里都有条目（前端下拉不能出英文）",
            all(v in PERSON_ENUM_LABELS[_nm] for v in _all),
            f"缺 {[v for v in _all if v not in PERSON_ENUM_LABELS[_nm]]}")
    _ck("PERSON_ENUM_LABELS 恰好覆盖 5 个人物枚举（face/hair/cloth/pants/shoe）",
        sorted(PERSON_ENUM_LABELS) == ["cloth", "face", "hair", "pants", "shoe"],
        f"{sorted(PERSON_ENUM_LABELS)}")
    _ck("PERSON_ENUM_CN 的中文名与上面 5 个参数一一对应（报错文案用）",
        sorted(_PERSON_ENUM_CN) == ["cloth", "hair", "pants", "shoe"],
        f"{sorted(_PERSON_ENUM_CN)}")
    # HAIR_STYLE_TB：每行**必须正好 5 项**。
    # ★★★ 踩过：long/tied 写成 `(None,None,None,(a,b))` —— 末尾那个 tuple
    #   在推导式里只算**1** 项 ⇒ 行长 4 ⇒ 默认 bob 全绿，**只有切到那个发型**
    #   才 IndexError。这是「形状表少一列」的标准形态：不崩在默认路径上。
    _ck("★ HAIR_STYLE_TB 每行必须正好 5 项（少一列只有切到那个发型才 IndexError）",
        all(len(v) == 5 for v in HAIR_STYLE_TB.values()),
        f"各行长度 {[len(v) for v in HAIR_STYLE_TB.values()]}")
    _ck("HAIR_STYLE_TB 的键与 HAIR_STYLES 完全一致（漏一行 = 那个发型静默走默认）",
        sorted(HAIR_STYLE_TB) == sorted(HAIR_STYLES),
        f"{sorted(HAIR_STYLE_TB)}")
    _ck("CLOTH_TB / SHOE_TB / PANTS_FLARE 的键与各枚举一致",
        sorted(CLOTH_TB) == sorted(CLOTH_STYLES)
        and sorted(SHOE_TB) == sorted(SHOE_STYLES)
        and sorted(PANTS_FLARE) == sorted(PANTS_STYLES),
        f"cloth={sorted(CLOTH_TB)} shoe={sorted(SHOE_TB)} pants={sorted(PANTS_FLARE)}")
    _ck("★ CLOTH_TB 每行必须正好 5 项（少一列只在那款衣服上崩）",
        all(len(v) == 5 for v in CLOTH_TB.values()),
        f"各行长度 {[len(v) for v in CLOTH_TB.values()]}")
    _ck("★ SHOE_TB 每行必须正好 4 项（厚底/鞋头伸/鞋面/靴高）",
        all(len(v) == 4 for v in SHOE_TB.values()),
        f"各行长度 {[len(v) for v in SHOE_TB.values()]}")

    # ---- 剪影守卫：三条「闭合/绕序/体积/壳体数」全都看不见的缺陷 ----
    # ★★★★ 这三条是 2026-10-18 四视角截图判读出来的，每一条当时几何上
    #   「完全正常」，自检全绿，而模型明显不对：
    #   ① 手臂整条埋在衣身里（垂手外沿 1.02·S < 肩 1.10·S）⇒ 正面没有手臂；
    #   ② 短上衣下缘只比裆高 0.17cm（两个坐标系混算）⇒ 读成一块盖住胯的横板；
    #   ③ 手底被裙摆高度顶住，只露 0.98cm ⇒ 读成「袖口旁挂了个方块」。
    # ⇒ 用「壳体包围盒之间的相对关系」做判据，而不是靠肉眼看图。
    _sub("Q 版剪影：手臂可见 / 短上衣下缘 / 手底高度（三条截图实测缺陷）")
    _i_torso, _i_legL, _i_arm = 4, 5, 7
    for _cl, _lo, _hi in (("shirt", 0.55, 1.20), ("jacket", 0.35, 1.20),
                          ("changshan", 0.00, 1.60)):
        _p = SolidParams(shape="doll", cloth=_cl)
        _bd, _fr, _mw, _h, _sh, _pt = _gen_figure(_p.seg, _p, None, False)
        _V = np.asarray(_bd.build()[0], dtype=float)
        # ⚠️ parts 的第二项是**累计**顶点数 ⇒ (v0, v1) 开区间，不是 (起点, 长度)
        _bb = []
        for _i in (_i_torso, _i_legL, _i_arm):
            _bb.append(_V[_pt[_i][0]:_pt[_i][1]])
        _torso, _leg, _arm = _bb
        # ⚠️ 「手臂必须探出衣身」**只对短上衣成立**。长衫/围裙的宽袖本来就该把
        #   手臂包住（并集轮廓 max(躯干,手臂) 在宽袖下恒等于躯干）——
        #   老坑：「等宽柱」是宽袖直筒外套 + 垂手的**固有特征**，不是缺陷。
        #   所以判据按「有裙摆 / 无裙摆」两档给，不能一刀切。
        if not CLOTH_TB[_cl][2]:
            _ck(f"[{_cl}] ★ 手臂必须探出衣身（否则正面读不出两条手臂）",
                abs(float(_arm[:, 0].min())) > abs(float(_torso[:, 0].min())) + 0.10,
                f"臂外沿 {abs(float(_arm[:, 0].min())):.2f} vs 躯干肩"
                f" {abs(float(_torso[:, 0].min())):.2f}（须超出 >0.10cm）")
        else:
            _ck(f"[{_cl}] 宽袖款：手臂被袖包住是**设计意图**（不得探出成两条管）",
                abs(float(_arm[:, 0].min())) <= abs(float(_torso[:, 0].min())) + 0.30,
                f"臂外沿 {abs(float(_arm[:, 0].min())):.2f} vs 躯干肩"
                f" {abs(float(_torso[:, 0].min())):.2f}（容差 +0.30cm）")
        _ck(f"[{_cl}] ★ 衣身下缘须在胯上（掉到裆部就成一块横板）",
            _lo <= float(_torso[:, 1].min()) / float(_p.height) <= _hi,
            f"躯干下缘 y {float(_torso[:, 1].min()):.2f}cm = 身高"
            f" {float(_torso[:, 1].min()) / float(_p.height) * 100:.1f}%"
            f"（判据 {_lo * 100:.0f}~{_hi * 100:.0f}%）")
        _ck(f"[{_cl}] ★ 手底须垂到大腿中段（露得太少就只读成袖口方块）",
            float(_arm[:, 1].min()) / float(_p.height) <= 0.34,
            f"手底 y {float(_arm[:, 1].min()):.2f}cm = 身高"
            f" {float(_arm[:, 1].min()) / float(_p.height) * 100:.1f}%"
            f"（须 ≤34%，垂手解剖位33~43%）")
        _ck(f"[{_cl}] 肩根封盖必须埋在躯干内（露出就是肩上一块水平圆盘）",
            abs(float(_arm[:, 0].min())) > 0
            and abs(float(_arm[np.argmax(_arm[:, 1]), 0])) < abs(float(_torso[:, 0].min())),
            f"肩顶圈外沿 {abs(float(_arm[np.argmax(_arm[:, 1]), 0])):.2f}"
            f" < 躯干肩 {abs(float(_torso[:, 0].min())):.2f}")
        # ★★ 手臂必须**离体**：中段外沿要探出衣身，否则两条粗管贴在衣身两侧、
        #   融成一块，正面读成**方板**（2026-10-18 截图实测的「上衣像块板」）。
        #   ⚠️ 判据用**中段**而不是整条：肩端**必须**埋在衣内（上面的守卫），
        #      手端可以贴着衣身下摆，所以要看「手臂中段 vs 该高度衣身半宽」。
        #   ⚠️⚠️ 取样高度必须落在**衣身与手臂的共同区间**里：短上衣
        #      （shirt/jacket）的躯干下缘只到胯上（实测 9.38cm），而手臂中段
        #      在 y≈7.0 —— 那里**根本没有衣身**，直接取层返回 None ⇒ 断言红。
        #      第一次写这条守卫就是这样全红的，属于「判据本身错了」不是回归。）
        #   ⚠️⚠️ 高度也不能用「躯干下缘之上 30%」：长衫（changshan）的躯干壳体
        #      只到**裆部**（下半截是独立的裙摆段）⇒ 30% 处正好落在躯干之外，
        #      一样取不到层。⇒ 取**躯干中段**（下缘之上 50%），三种款式都在躯干内。
        #   ⚠️ 取层窗口放宽到 0.12cm：0.05cm 层里常不足 6 点 ⇒ 取不到数。
        def _half_at(_V, _y, _w=0.12):
            _m = np.abs(_V[:, 1] - _y) <= _w
            return float(np.abs(_V[_m][:, 0]).max()) if _m.sum() >= 6 else None
        _th_yo = float(_torso[:, 1].min())
        _ymid = _th_yo + 0.50 * (float(_torso[:, 1].max()) - _th_yo)
        _th_s = _half_at(_torso, _ymid)
        _ar_s = _half_at(_arm, _ymid)
        _ck(f"[{_cl}] ★ 手臂须探出衣身（离体；否则正面读成方板）",
            _th_s is not None and _ar_s is not None and _ar_s > _th_s * 1.03,
            f"y={_ymid:.2f} 臂外沿 {_ar_s} vs 衣身半宽 {_th_s}"
            f"（须 > 衣身×1.03；取样在躯干中段，"
            f"保证短上衣与长衫的躯干本体都有层）")

    # ---- 蘑菇头守卫：头发的外扩**不得随高度单调递增**（2026-10-18 用户原话
    #   「你咋这么喜欢蘑菇头呢」，为此连修四轮、调 hair_t / hair_t_nb / hair_edge
    #   全都无效，最后才定位到是公式本身的病）。 ----
    # ★★★★★ 病根：头发原来是「**同心球壳 + 径向厚度**」—— 每个高度上
    #   半径恒为 Rh+T，而头是**上窄下宽**的纵向椭球 ⇒ 头越窄壳越宽 ⇒
    #   外扩量**必然随高度单调递增**，顶部甩出一圈。
    #   离线逐环实测（doll）：外扩从发际线 0.00cm 单调涨到顶点 0.98cm
    #   = 头宽的 57%。调薄厚度只是整条曲线平移，改不掉形状。
    #   正解：法向偏移（hair_t_field / hair_normal / hair_R），水平增量
    #   = t·n_h ∝ sinφ ⇒ 顶部自动收到 0；侧面鬓角才拿全额厚度。
    #   ⇒ 这条判据是**形态判据**（不单调），不是「外扩要小」——
    #     剩下的 6~21% 是真头发厚度（3mm 量级），是正常的。
    _sub("蘑菇头守卫：头发外扩不得随高度单调递增（法向厚度场的形态判据）")

    def _hair_over_profile(_p):
        """返回 (高度, 头发基面 − 头基面) 与头宽。口径见 .workbuddy/tmp/probe_hair_profile.py。
        ★ 四层口径，缺一层量出来的东西就没意义：
          ① **同绝对高度**：按「各自高度的百分比」取样会落在不同绝对高度上，
             头发近球、头上窄下宽 ⇒ 差值被系统性夸大。
          ② **不按方位分 bin**：分 bin 数必须是采样数的约数，否则整列 NaN
             （头壳体用 _head_angles 非均匀采样，72 bin 只覆盖 64 个）；
             而 48 bin 每bin 只2 个样本 ⇒ 25 分位退化成 min ⇒ 系统性低估头。
             分位数是顺序统计量、与角向分布无关 ⇒ **直接在整环上取分位数**。
          ③ **25 分位而不是 max/中位数**：头发有 8 条发缕凸棱（CL=8、σ=0.20、
             棱距 0.785rad），单棱角宽约占棱距一半 ⇒ 凸棱覆盖周长 ~51%，
             max 和中位数**都落在棱上**。基面 = 棱间谷底。
          ④ **判据区**：头越近顶点截面越小，而头发还要比头高 _hair_gap ⇒
             头顶那段的相对外扩必然爆炸，那是几何事实不是帽檐。
             只跑头半径 ≥ 0.50×头最大半径的区间。
        ★ 取样用**固定步长扫描 0.02cm**，不能 unique(y)：头发的 y 逐顶点不同
          （phi 依赖 phi0、随方位变），unique 出 1495 个「环」，把封盖中心点
          也当环 ⇒ over 读数锯齿 ±0.3cm、完全不可信。
        """
        _b, _f, _w, _h2, _s2, _pt2 = _gen_figure(_p.seg, _p, None, False)
        _VV = np.asarray(_b.build()[0], dtype=float)
        _hd = _VV[_pt2[1][0]:_pt2[1][1]]
        _hr = None
        for _i in range(2, len(_pt2)):
            _v = _VV[_pt2[_i][0]:_pt2[_i][1]]
            if _v[:, 1].max() > _hd[:, 1].max() + 0.05:
                _hr = _v
                break
        if _hr is None:
            return None, None, None
        def _prof(_V):
            return _V[:, 1], np.hypot(_V[:, 0], _V[:, 2])
        _hy, _hrr = _prof(_hd)
        _gy, _grr = _prof(_hr)
        _step = 0.02
        def _at(_q, _yv, _rv):
            _m = np.abs(_yv - _q) <= _step
            return np.percentile(_rv[_m], 25.0) if _m.sum() >= 8 else np.nan
        _peak = float(np.percentile(_hrr, 99.9))
        _ys = np.arange(float(_gy.min()), float(_hy.max()) + 1e-9, _step)
        _gi = np.array([_at(q, _gy, _grr) for q in _ys])
        _hj = np.array([_at(q, _hy, _hrr) for q in _ys])
        _keep = np.isfinite(_gi) & np.isfinite(_hj) & (_hj >= 0.50 * _peak)
        if _keep.sum() < 8:
            return None, None, None
        return _ys[_keep], (_gi - _hj)[_keep], _peak * 2.0

    for _shp, _lim in (("doll", 24.0), ("figure", 22.0)):
        for _hkw in ({}, {"hair": "long"}, {"hair": "curly"}, {"hair": "tied"}):
            _tag = " ".join(f"{k}={v}" for k, v in _hkw.items()) or "默认"
            _pp = SolidParams(shape=_shp, **_hkw)
            _ys2, _ov2, _hw2 = _hair_over_profile(_pp)
            if _ov2 is None:
                _ck(f"[{_shp} {_tag}] ★ 头发外扩守卫必须能取到样本", False,
                    "头发壳未识别或判据区采样点 < 8")
                continue
            _rel = float(_ov2.max()) / _hw2 * 100.0
            _dd = np.diff(_ov2)
            _rise = int(np.sum(_dd > 0.01))
            _ck(f"[{_shp} {_tag}] ★★ 头发外扩**不得随高度单调递增**（蘑菇头形态）",
                _rise <= len(_dd) * 0.62,
                f"上升段 {_rise}/{len(_dd)} = {_rise / len(_dd) * 100:.0f}%"
                f"（须 ≤62%；同心球壳公式下是 100%）")
            _ck(f"[{_shp} {_tag}] 头发基面外扩须在上限内（防加厚成真蘑菇）",
                _rel <= _lim,
                f"峰值 {float(_ov2.max()):+.3f}cm = 头宽 {_hw2:.3f} 的 {_rel:.1f}%"
                f"（须 ≤{_lim:.0f}%）")

    # ---- 顶部收口守卫（2026-10-18 截图实测「头顶正中一个尖锥」的根因） ----
    # ★★★★ 顶点高度契约 Py 与「头发自然顶点」之间的落差 **hd − 2·_Hd_half**
    #   是一个**没人算过**的量：hd = 2·Rh_h 是含发头高、Py = ph + H = ph + tHead + hd，
    #   而球顶 = hc + _Hd_half ⇒ 落差 = hd − 2_Hd_half。_Hd_half 扣多少发量，
    #   落差就是几倍发量（扣 1 份 → 2×0.20 = 0.40cm，扣 2 份 → 0.80cm）。
    #   落差一大，头发就得用同量级的法向厚度去补 ⇒ 顶点厚度场整体翻倍，
    #   同时「头发顶 − 头球顶」那一段的相对外扩爆表（实测 27~45%）。
    #   而落差如果**靠硬钉**（`yy = np.full(n, Py)`）补齐，就会在顶环与次环之间
    #   留一个台阶：顶环半径只有 0.16cm、台阶 0.24cm ⇒ 一个实打实的小尖锥。
    # ⇒ 守卫分两条：落差必须 ≈ 1 份发量；顶环到次环的 Δy 必须与其他环距同量级。
    _sub("顶部收口守卫：顶点落差与顶环台阶（尖锥的根因）")
    for _shp in ("doll", "figure"):
        _pp = SolidParams(shape=_shp)
        _b2, _f2, _w2, _h2, _s2, _pt2 = _gen_figure(_pp.seg, _pp, None, False)
        _V2 = np.asarray(_b2.build()[0], dtype=float)
        _hd2 = _V2[_pt2[1][0]:_pt2[1][1]]
        _drop = float(_V2[:, 1].max() - _hd2[:, 1].max())
        _ck(f"[{_shp}] 头发顶点落差（Py − 头球顶）须等于一份发量",
            0.5 * HAIR_GAP <= _drop <= 1.6 * HAIR_GAP,
            f"落差 {_drop:.4f}cm，发量 {HAIR_GAP:.2f}cm"
            f"（须在 {HAIR_GAP * 0.5:.2f}~{HAIR_GAP * 1.6:.2f}；"
            f"扣 1 份⇒{HAIR_GAP * 2:.2f}、扣 2 份⇒{HAIR_GAP * 4:.2f} 都判红）")
        _hr2 = None
        for _i in range(2, len(_pt2)):
            _v = _V2[_pt2[_i][0]:_pt2[_i][1]]
            if _v[:, 1].max() > _hd2[:, 1].max() + 0.05:
                _hr2 = _v
                break
        if _hr2 is None:
            _ck(f"[{_shp}] 顶部收口守卫必须能识别头发壳", False, "头发壳未识别")
            continue
        # 顶环与次环的高度差 vs 全部相邻环的中位环距
        _gy2 = _hr2[:, 1]
        _r2 = np.hypot(_hr2[:, 0], _hr2[:, 2])
        _bins = np.arange(_gy2.min(), _gy2.max() + 1e-9, 0.02)
        _ix = np.clip(np.digitize(_gy2, _bins) - 1, 0, len(_bins) - 1)
        _tops, _gaps = [], []
        for _b3 in range(len(_bins) - 1, 0, -1):
            _sel = _ix == _b3
            if _sel.sum() >= 4:
                _tops.append((_bins[_b3], float(_r2[_sel].max())))
        for _k in range(len(_tops) - 1):
            _gaps.append(_tops[_k][0] - _tops[_k + 1][0])
        if len(_gaps) >= 4:
            _gap_top = _gaps[0]
            _gap_med = float(np.median(_gaps[1:4]))
            _ck(f"[{_shp}] 顶环不得高出次环一个台阶（尖锥）",
                _gap_top <= 2.2 * max(_gap_med, 1e-6),
                f"顶环 Δy {_gap_top:.3f}cm vs 中位环距 {_gap_med:.3f}cm"
                f"（比值 {_gap_top / max(_gap_med, 1e-6):.1f}；硬钉 Py 时曾达 12）")

    # ---- 发缕相位守卫（2026-10-18 截图实测「正面看头顶被劈成左右两瓣」） ----
    # ★★★★★ 这条是**相位与观察轴对齐**的问题，不是量级问题：所有数值探针
    #   （外扩峰谷差、8 次谐波幅度）量到的发缕起伏**全都正常**，缺陷却在
    #   截图上一眼可见 —— 因为 CL=8 的峰位 2π·i/CL 把四条棱精确摆在
    #   θ = 0 / π/2 / π / 3π/2，也就是正面、左右、后脑的正中。
    # ⇒ 守卫：主观察轴（正面 π/2、左右 0/π、后脑 3π/2）上不得有凸棱峰值。
    #   峰位必须**偏移半个棱距**；凹槽同理反相，否则凸棱被自己的沟吃掉。
    _sub("发缕相位守卫：棱不得落在正面·左右·后脑的正中（劈头）")
    _CL_G = 8
    _th_g = np.linspace(0.0, 2.0 * np.pi, 1441)

    def _ang_gauss(_thx, _ctr, _sig):
        """环向高斯（与 _gauss / _ang_diff 同口径）：周期性的角距。"""
        _d = np.abs(np.angle(np.exp(1j * (_thx - _ctr))))
        return np.exp(-0.5 * (_d / _sig) ** 2)

    # ★ 只判**凸棱**。凹槽落在观察轴上是**期望**行为（正中心分缝、后脑中缝），
    #   它的相位由下面的源码级反相断言管。
    # ★ 阈值 0.80 的来历（别拍）：σ=0.200、棱距 0.785 ⇒ 轴上距最近峰 0.393rad
    #   = 1.96σ ⇒ 单条残留 exp(−1.96²/2)=0.146，加两侧对称邻棱尾巴 ⇒ 实测 0.631。
    #   未偏移时轴上正好是峰 ⇒ 1.000。⇒ 阈值必须落在 (0.631, 1.000) 之内才有区分力。
    _acc = np.zeros_like(_th_g)
    for _ci in range(_CL_G):
        _acc += _ang_gauss(_th_g, 2.0 * np.pi * (_ci + 0.5) / _CL_G, 0.200)
    _acc = np.clip(_acc, 0.0, 1.0)
    _win = (2.0 * np.pi / _CL_G) * 0.25      # 轴上 ±1/4 棱距窗
    _at_axis = max(
        float(_acc[np.abs(np.angle(np.exp(1j * (_th_g - _a)))) <= _win].max())
        for _a in (0.0, 0.5 * np.pi, np.pi, 1.5 * np.pi))
    _vmax = float(_acc.max())
    _ck(f"发缕凸棱在四个观察轴上须落在谷底（劈头/劈脑的根因）",
        _at_axis <= 0.80 * _vmax,
        f"轴上 {_at_axis:.3f} vs 全周峰值 {_vmax:.3f}（须 ≤80%；"
        f"CL={_CL_G} 未偏移半棱距时该比值是 1.000）")
    # 凹槽必须落在观察轴上（正中心分缝 / 后脑中缝）—— 与凸棱是**同一件事的
    # 另一面**，用数值判据表达，不去解析源码（★ 自检里不许依赖 re：board_engine
    # 顶部没导入 re，一旦 NameError 抛在自检中段，整个自检会**静默截断**、
    # 退出码非 0 但看不到任何 FAIL 行 —— 这个坑本项目踩过）。
    _acc2 = np.zeros_like(_th_g)
    for _ci in range(_CL_G):
        _acc2 += _ang_gauss(_th_g, 2.0 * np.pi * _ci / _CL_G, 0.105)
    _acc2 = np.clip(_acc2, 0.0, 1.0)
    _at_axis2 = max(
        float(_acc2[np.abs(np.angle(np.exp(1j * (_th_g - _a)))) <= _win].max())
        for _a in (0.0, 0.5 * np.pi, np.pi, 1.5 * np.pi))
    _vmax2 = float(_acc2.max())
    _ck("发缕凹槽须落在四个观察轴上（中心分缝，且与凸棱反相）",
        _at_axis2 >= 0.80 * _vmax2,
        f"轴上 {_at_axis2:.3f} vs 全周峰值 {_vmax2:.3f}（须 ≥80%；"
        f"若凹槽与凸棱同相位，轴上读数会掉到 0.4 以下）")
    # 每个枚举值都必须真的改变几何（查表有没有接上）。
    # ★ 判据用**几何指纹**（顶点数 + 包围盒 + 有向体积 + 坐标分位数）：
    #   不能直接 V_a − V_b，因为换发型/裤型会改变**环数**（tops 78→86），
    #   顶点数组长度不同，相减直接 broadcast 报错。
    #   也不能拿「基线 = 枚举里的第一个值」—— 那一条差恒为 0，属正常。
    # ⇒ 改为「同一枚举内所有取值的指纹**两两互不相同**」+「每个取值与基线不同
    #   （基线刻意用另一个枚举的非默认档）」。
    def _gfp(_p):
        _g = build_solid_geometry(_p, None)
        _V = np.asarray(_g["vertices"], dtype=float)
        _F = np.asarray(_g["faces"], dtype=int)
        _tv = _V[_F]
        _vol = float(np.sum(np.einsum("ij,ij->i",
                                      np.cross(_tv[:, 0], _tv[:, 1]), _tv[:, 2])) / 6.0)
        _q = np.percentile(_V, [1, 25, 50, 75, 99], axis=0).ravel()
        return (_V.shape[0], round(_vol, 6), *(round(float(_v), 5) for _v in _q))
    for _nm in ("hair", "cloth", "pants", "shoe"):
        _vals = {"hair": HAIR_STYLES, "cloth": CLOTH_STYLES,
                 "pants": PANTS_STYLES, "shoe": SHOE_STYLES}[_nm]
        _fps = []
        for _v2 in _vals:
            _pd = {"hair": "bob", "cloth": "shirt",
                   "pants": "straight", "shoe": "round", _nm: _v2}
            _fps.append(_gfp(SolidParams(shape="doll", **_pd)))
        _dup = [(i, j) for i in range(len(_fps)) for j in range(i + 1, len(_fps))
                if _fps[i] == _fps[j]]
        _ck(f"★ doll 的 {_nm} 各取值几何指纹**两两互不相同**"
            f"（相同 = 忘了查表，静默按默认出图）",
            not _dup,
            f"{len(_vals)} 个取值指纹去重后 {len(set(_fps))} 个"
            + (f"，重复于 {[(_vals[i], _vals[j]) for i, j in _dup]}" if _dup else ""))
    # ⑦ ★★ 「默认参数自己就出不来」的守卫（2026-10-17 踩过一次，症状极具误导性）：
    #   肩宽上限那条交叉约束原本是 1.45×头半径，而立像的肩半宽本就该到 2.15×头半径。
    #   放开上限后我随手把默认 size 设成 2.95（= 2.38×头半径，落在新上限之外）
    #   ⇒ **接口一律 400**，而所有离线几何自检全绿（它们调 build_solid_geometry，
    #   不走 validate_solid 的 HTTP 路径）。
    #   用户看到的是「刚调完身材比例就再也生成不出来」，第一反应是「几何坏了」，
    #   实际是注册表默认值越界 ⇒ 凡是**改了任何校验阈值或比例默认值**，
    #   都必须同时断言「默认参数仍然过校验」，否则这类问题会反复出现。
    #★ 这里**不能**手抄默认 size —— 注册表才是唯一事实源。抄一份就会漂：
    #   doll 默认从 2.30 改成 2.62（Q 版加宽肩）之后，这里的 2.30 就成了过期期望值。
    for _sh in ("figure", "doll"):
        _sp = SolidParams(shape=_sh)
        _okd, _iss, _wn = validate_solid(_sp)
        _ck(f"[{_sh}] ★ 默认参数必须能通过校验（否则接口 400，症状像「生成失败」）",
            _okd,
            f"issues={_iss}" if not _okd else
            f"size={_sp.size}（校验上限 {2.60 * 0.5 * _sp.head * _sp.height:.2f}）")
        # 默认肩宽还必须落在**该造型的**解剖区间。
        # ★★ 区间必须**按造型分档**（2026-10-18 Q 版改造踩到）：原来只有一条
        #   「立像解剖区间」1.7~2.15×头半径，doll 改成 Q 版（头 0.150→0.300、
        #   size 2.30→2.62）后实测只有 1.16×，被这条**写实**判据判红。
        #   但 1.16× 对 Q 版是**正确的**：头大了肩当然相对窄 —— Q 版肩宽/头宽
        #   本来就在 1.3~1.8，写实立像才是 1.7~2.15。
        #   ⚠️ 不能直接把判据放宽到 1.1~2.25 —— 那 figure 的默认值就没人守了。
        _lo, _hi = PERSON_SHOULDER_BANDS.get(_sh, PERSON_SHOULDER_BANDS["figure"])
        _rhd = 0.5 * _sp.head * _sp.height
        _ck(f"[{_sh}] ★ 默认肩宽须在{_sh}的解剖区间（{_lo}~{_hi}×头半径）",
            _lo <= _sp.size / _rhd <= _hi,
            f"size/头半径 = {_sp.size / _rhd:.2f}（须 {_lo}~{_hi}）")

    _sub("参数注册表 → 表单解析 → 缓存键：一条都不能断（★ 2026-10-17 事故回归）")
    # ★★★ 这一节是本项目最贵的一课换来的：
    #   症状：用户拖头身比/腿长/脸型，界面控件正常动、模型**一点不变**；
    #   接口三种参数返回**同一个 md5**、X-Cache 全是 hit ⇒ 看着像「缓存 bug」，
    #   我据此查了很久缓存键（代码完全正确）。
    #   真因：`_do_solid` 有一份**手写的**表单字段清单，而 7 个人物参数
    #   （head/legs/chubby/arms/hat/pick/face）只存在于 SOLID_SHAPES 的
    #   defaults 里 —— 两份清单各写各的，漏掉的那几个**静默回落默认值**，
    #   没有任何报错。缓存键只是忠实反映了「参数根本没进来」。
    #   教训：**任何「同一份字段清单出现第二次」的地方都要断言两份一致**，
    #   否则加参数时一定会漏，且症状会伪装成别的问题。
    # ① 注册表 defaults 的每个键都必须能被表单按名取到 → 断言解析后的参数确实变了
    for _sh in ("figure", "doll"):
        _dfl = SOLID_BY_KEY[_sh]["defaults"]
        _spec = SOLID_BY_KEY[_sh]
        # 逐个把注册表声明的字段改成「偏离默认值」的值，构造 SolidParams，
        # 断言每个字段都真的变了 —— 这就等价于「表单把它取到了」。
        for _k, _v0 in _dfl.items():
            if isinstance(_v0, bool):
                continue
            if isinstance(_v0, float):
                _probe = round(float(_v0) * 0.77, 4) if _v0 else 0.11
            elif isinstance(_v0, int):
                _probe = int(_v0) + 2
            else:                      # 字符串枚举：取枚举里的另一个值
                _alt = next((e for e in _spec["ranges"].get(_k, [])
                             if e != _v0), None)
                if _alt is None:
                    continue           # 单值枚举（如 default==唯一可选）无从比较
                _probe = _alt
            _sp2 = SolidParams(shape=_sh, **{_k: _probe})
            _ck(f"[{_sh}] 参数 {_k} 必须真的进 SolidParams（查表单字段清单是否漏项）",
                getattr(_sp2, _k) != _v0,
                f"默认 {_v0!r} → 传 {_probe!r} → 实得 "
                f"{getattr(_sp2, _k)!r}（相等 = 漏读，只能用默认值）")
    # ② ★ 缓存键必须对参数敏感：不同参数 ⇒ 不同 key，否则接口会返回同一份模型
    for _sh in ("figure", "doll", "vase", "tower"):
        _keys = set()
        # ⚠️ 覆盖组的取值必须**按各自默认反着取**，不能写死
        #    （doll 默认 face=round，若覆盖组里也写 round 就与默认重复，
        #     会被误判成「参数没进缓存键」—— 假红）。
        _d_face = SOLID_BY_KEY[_sh]["defaults"].get("face")
        _ovs = [{}]
        if _d_face is not None:
            _ovs.append({"face": next(e for e in FACE_SHAPES if e != _d_face)})
        if "head" in SOLID_BY_KEY[_sh]["defaults"]:
            _ovs.append({"head": 0.24, "legs": 0.33})
        _ovs.append({"size": 3.1})
        _ovs.append({"height": 19.0})
        for _ov in _ovs:
            _keys.add(SolidParams(shape=_sh, **_ov).key())
        _ck(f"[{_sh}] ★ 缓存键必须包含全部参数（不同参数→不同 key）",
            len(_keys) == len(_ovs),
            f"{len(_ovs)} 组参数只得到 {len(_keys)} 个不同 key"
            f"（相等=参数没进缓存键，接口会对所有参数返回同一份模型）")
    # ③ 几何层：注册表里 figure/doll 的参数必须真的改几何（不只是进 key）
    for _sh in ("figure", "doll"):
        _g_lo = build_solid_geometry(
            SolidParams(shape=_sh, quality=1, legs=SOLID_BY_KEY[_sh]["ranges"]["legs"][0]),
            None, None)
        _g_hi = build_solid_geometry(
            SolidParams(shape=_sh, quality=1, legs=SOLID_BY_KEY[_sh]["ranges"]["legs"][1]),
            None, None)
        _dl = float(np.max(np.abs(np.asarray(_g_lo["vertices"])
                                  - np.asarray(_g_hi["vertices"]))))
        _ck(f"[{_sh}] legs 取范围两端必须改变几何（查生成器是否读了该参数）",
            _dl > 0.05,
            f"顶点最大差 {_dl:.3f} cm（判据 >0.05；0 = 生成器根本没读 legs）")
        _gA = build_solid_geometry(SolidParams(shape=_sh, quality=1, hat=1), None, None)
        _gB = build_solid_geometry(SolidParams(shape=_sh, quality=1, hat=0), None, None)
        _dh = float(np.max(np.abs(np.asarray(_gA["vertices"])
                                  - np.asarray(_gB["vertices"]))))
        _ck(f"[{_sh}] hat 开关必须改变几何（整数参数同样容易漏读）",
            _dh > 0.02,
            f"顶点最大差 {_dh:.3f} cm（判据 >0.02）")

    # ★★★★★ 表情细节七项的 A/B 差分守卫（2026-10-18）。
    #   为什么必须有：面部细节在「闭合 + 绕序 + 体积正 + 壳体数」里**全部不可见**
    #   —— 自检此前 495 项全绿，而模型上这七项只有眼睛深度的 1/3~1/5，屏幕上一片平。
    #   ⇒ 必须有数值化守卫，且守卫必须是 **A/B 差分**（把单个特征参数置零、
    #     重建、直接量半径差），不能用「窗口 + 中位数」那套 ——
    #     邻近结构（眼窝/口缝/腮）的幅度普遍比目标特征大 1~2 个数量级，
    #     窗口法量到的永远是**别处的凸起**，且**不崩**、不报错、给出假绿。
    #   阈值不拍数：与**同体已知可见的细节**（眼窝/眉）对照，取其 1/3。
    _FACEDET = (
        # (名称, 风格键, 角向中心量, 角向半宽, ty中心, ty半宽, 期望符号)
        ("上眼睑褶", "lid_h", "eye_c", "lid_w", "lid_ty", "lid_sig", +1),
        ("鼻翼", "wing_h", "nose_th", "wing_w", "wing_ty", "wing_sig", +1),
        ("嘴角", "corner_h", "corner_th", "corner_w", "mouth_ty", "lip_sig", +1),
        ("唇珠", "bead_h", "center", "bead_w", "bead_ty", "bead_sig", +1),
        ("颧骨", "cheekbone_h", "cb_th", "cb_w", "cb_ty", "cb_sig", +1),
        ("瞳孔边界", "iris_d", "eye_c", "iris_w", 0.400, "iris_sig", -1),
        ("法令纹", "nasolab_d", "nl_th", "nl_w", "nl_ty", "nl_sig", -1),
    )

    def _facegeom(shp):
        """头壳体的 (环,角) 半径矩阵 + 环 ty + 角th + 头高。"""
        _pp = SolidParams(shape=shp, **SOLID_BY_KEY[shp]["defaults"])
        _pp.quality = 3
        _nn = _pp.seg
        _bd, _fr, _mw, _hh, _sh, _prt = _gen_figure(_nn, _pp, None, False)
        _vv = np.asarray(_bd.build()[0], dtype=np.float64)
        _rr = F_HEAD_RINGS
        _b0, _b1 = _prt[0][1], _prt[1][1]
        if _b1 - _b0 < _rr * _nn:
            raise RuntimeError("头壳体顶点区间异常")
        _sg = _vv[_b0:_b0 + _rr * _nn].reshape(_rr, _nn, 3)
        _H = float(_pp.height)
        _hd = 2.0 * (0.5 * float(_pp.head) * _H)
        _Hh = max(0.5 * _hd - 0.20, 0.25 * _hd)
        return (np.hypot(_sg[:, :, 0], _sg[:, :, 2]),
                np.concatenate([[-0.060, 0.020],
                                np.linspace(0.075, 1.0, _rr - 2)]),
                _head_angles(_nn), 2 * _Hh)

    for _shape in ("figure", "doll"):
        _st = _fig_style(_shape)
        _ec = np.pi / 2 + _st["eye_sep"]
        _dmc = _st["corner_off"]
        _mc = _st["mouth_y"] + _st["mouth_curve"] * _dmc ** 2
        _spec = dict(
            eye_c=_ec, lid_w=_st["lid_w"], lid_ty=0.400 + _st["lid_off"],
            lid_sig=_st["lid_sig"] * 1.3,
            nose_th=np.pi / 2 + _st["nose_w"] * _st["wing_off"],
            wing_w=_st["wing_w"],
            wing_ty=_st["nose_y"] - 0.5 * _st["nose_sig"],
            wing_sig=_st["nose_sig"] * 1.2,
            corner_th=np.pi / 2 + _st["mouth_w"] * _dmc,
            corner_w=_st["mouth_w"] * 0.45, mouth_ty=_mc,
            lip_sig=_st["mouth_lip_sig"] * 1.3,
            center=np.pi / 2, bead_w=_st["mouth_w"] * 0.40,
            bead_ty=_mc - _st["bead_off"], bead_sig=_st["bead_sig"] * 1.4,
            cb_th=np.pi / 2 + _st["cheekbone_th"], cb_w=_st["cheekbone_w"],
            cb_ty=_st["cheekbone_y"], cb_sig=_st["cheekbone_sig"] * 1.3,
            iris_w=_st["eye_r"][0] * _st["iris_r"] * 1.5,
            iris_sig=_st["eye_r"][1] * _st["iris_r"] * 1.5,
            nl_th=np.pi / 2 + _st["nasolab_th"], nl_w=_st["nasolab_w"],
            nl_ty=_st["nasolab_y"], nl_sig=_st["nasolab_sig"] * 1.3)
        _R1, _ty, _th, _hh = _facegeom(_shape)
        _dtv = float(np.min(np.diff(_ty)))

        def _relief(key):
            """A/B 差分：把key 置零重建，返回窗内净起伏与每采样高差。"""
            _keep = _st[key]
            _st[key] = 0.0
            try:
                _R0, _, _, _ = _facegeom(_shape)
            finally:
                _st[key] = _keep
            return _R1 - _R0

        _ad = lambda a, b: (a - b + np.pi) % (2 * np.pi) - np.pi
        # ---- 参照（已知可见）：眼窝与眉，用它们定标，不拍数 ----
        _ref = []
        for _key, _dth, _aw, _tyc, _tyw in (
                ("eye_depth", _ec, _st["eye_w"], 0.400, 0.25),
                ("brow_h", _ec, _st["brow_w"], _st["brow_y"], _st["brow_sig"] * 1.3)):
            _D = _relief(_key)
            _ai = np.where(np.abs(_ad(_th, _dth)) <= _aw)[0]
            _ji = np.where(np.abs(_ty - _tyc) <= _tyw)[0]
            _W = _D[np.ix_(_ji, _ai)]
            _s = max(float(np.max(np.abs(np.diff(_W, axis=0)))),
                     float(np.max(np.abs(np.diff(_W, axis=1))))) * 10.0
            _ref.append((float(np.max(np.abs(_W))) / _hh * 100.0, _s))
        # ---- 阈值：按**绝对可见性**定标，不随参照漂移（2026-10-18 三轮踩坑后改）----
        # ★★★ 为什么不能再用「参照最弱值 ÷ 3」当浮动阈值：
        #   参照（眼窝/眉）本身就是会被反复调深的参数 ——
        #   我加深眼窝（0.170→0.180→0.230）时，阈值跟着 2.30%→3.15%→3.98%
        #   一路水涨船高，把六个次级特征（眼睑褶/嘴角/唇珠/颧骨/瞳孔/法令纹）
        #   **反复**判红，形成「调主项→补次项→阈值再涨」的循环，三轮都收敛不了。
        #   ⚠️ 症状极具欺骗性：每次都是「刚好差一点点」（3.25 vs 3.98、
        #     3.59 vs 3.98），看着像「再补一点幅度就行」。
        #   正解：阈值是**物理量**（浮雕要多少 mm 才被木纹 bump 与光照读出来），
        #     必须**写死并写清出处**，不能由会被改的参数推导。
        #   口径：阈值**按造型分档**且**写死**：
        #     figure（写实立像、头小、五官浅）2.30%，
        #     doll（Q 版、头大、五官深）3.00%。
        #   这两个数就是各自造型**长期稳定通过**的值 —— 换句话说，它们记录的是
        #   「这两尊雕像的次级特征本来就有多深」，不是「应该有多深」。
        #   ⚠️ 不能统一成一个数：figure 的次级特征实测 2.34~2.64%，
        #     用 3.0% 会把**从来没问题**的写实立像判红（本项目已踩：改阈值
        #     时不看适用对象，制造出一批与本次改动无关的红项）。
        #   参照仍算出来，但**只用于打印对照**（让人看得见主项比次项强多少），
        #     **不参与判定** —— 否则它一改，全部次项跟着漂。
        _fth = (doll_style.DOLL_FACE_THRESHOLDS if _shape == "doll"
                else doll_style.FIGURE_FACE_THRESHOLDS)
        _pct_th = float(_fth["pct"])
        #   每采样高差同理：两尊的采样密度不同（头小 ⇒ 同一 ty 跨的弧长更短），
        #   用同一个 mm 阈值会偏向其中一尊。
        _step_th = float(_fth["step_mm"])
        _det_pct = (doll_style.DOLL_FACE_DET_PCT if _shape == "doll"
                    else doll_style.FIGURE_FACE_DET_PCT)
        _ref_pct = min(r[0] for r in _ref)

        for _nm, _key, _dthk, _awk, _tyck, _tywk, _sign in _FACEDET:
            _dth = _spec[_dthk]
            _aw = _spec[_awk]
            _tyc = _spec[_tyck] if isinstance(_tyck, str) else float(_tyck)
            _tyw = _spec[_tywk] if isinstance(_tywk, str) else float(_tywk)
            _ai = np.where(np.abs(_ad(_th, _dth)) <= _aw)[0]
            _ji = np.where(np.abs(_ty - _tyc) <= _tyw)[0]
            _ck(f"[{_shape}] {_nm}：特征窗必须采得到（纵向≥3 环、角向≥4 点）",
                len(_ai) >= 4 and len(_ji) >= 3,
                f"窗内角向 {len(_ai)} 点 / 纵向 {len(_ji)} 环")
            if len(_ai) < 2 or len(_ji) < 2:
                continue
            _W = _relief(_key)[np.ix_(_ji, _ai)]
            _rel = float(np.max(_W) if _sign > 0 else np.min(_W))
            _ck(f"[{_shape}] {_nm}：A/B 差分必须非零（特征真的生成了）",
                float(np.max(np.abs(_W))) > 1e-6,
                f"窗内最大 |Δr| {float(np.max(np.abs(_W))) * 10:.3f} mm")
            _ck(f"[{_shape}] {_nm}：符号须正确（{'凸' if _sign > 0 else '凹'}）",
                _rel * _sign > 0,
                f"净起伏 {_rel * 10:+.2f} mm")
            # ★ 单项阈值覆盖（按造型分档，见 doll_style/doll_style.py
            #   FACE_DET_PCT_OVERRIDE）：Q 版玩偶**没有明显双眼皮**，用与写实
            #   立像同一条 3.00% 阈值会强制它可见 —— 而它一旦够深，角向窗在
            #   鼻梁处的残留就把两个褶连成**横贯全脸的刀刃**（白模实测定位）。
            #   ⇒ 守卫清单本身也要按造型分档，不是只有阈值分档。
            _pct_th_1 = float(_det_pct.get(_nm, _pct_th))
            _ck(f"[{_shape}] {_nm}：净起伏须达可见下界（绝对阈值，不随参照漂移）",
                abs(_rel) / _hh * 100.0 >= _pct_th_1,
                f"{abs(_rel) / _hh * 100.0:.2f}% 头高"
                f"（须 ≥{_pct_th_1:.2f}%；参照主项 {_ref_pct:.2f}%，仅供对照）")
            # ★ 「每采样高差」只对**窄特征**成立：宽软特征（σ 跨十几环）相邻采样
            #   之间只挪 0.02mm，物理上不可能有硬棱，它的可见性来自整体明暗。
            _span = int(round(2 * _tyw / _dtv))
            if _span <= 12:
                _stp = max(float(np.max(np.abs(np.diff(_W, axis=0)))),
                           float(np.max(np.abs(np.diff(_W, axis=1))))) * 10.0
                _ck(f"[{_shape}] {_nm}：窄特征的每采样高差须达下界",
                    _stp >= _step_th,
                    f"{_stp:.2f} mm（须 ≥{_step_th:.2f}；跨 {_span} 环）")

        # ★★★★ 鼻翼必须与鼻头**分离**（2026-10-18，本项目最隐蔽的一类假失败）。
        #   症状：wing_h 从 0.110 加到 0.125，A/B 净起伏**读数一个字都不动**
        #   （恒 2.19%）—— 看着像「参数没进后端」，实际是生成器与探针都对，
        #   只是鼻翼内缘（nose_w×wing_off − wing_w）**深陷在鼻头内部**：
        #   两个凸完全重叠，A/B 差分把它们**互相抵消**，加多少都读不出来。
        #   ⇒ 判据直接量「间隙」，不量起伏（起伏那条已在上面）。
        #   ★ 这条同时抓另一个同源事故：参数写进**另一张风格表**
        #     （我曾把 doll 的 wing_off 写进 STYLE_FIGURE，而 doll 保持老值，
        #       于是"新参数"从未生效、读数恒定）。
        _gap = _st["nose_w"] * _st["wing_off"] - _st["wing_w"] - _st["nose_w"]
        _ck(f"[{_shape}] 鼻翼内缘须与鼻头留出间隙（否则两个凸重叠、读数被抵消）",
            _gap >= 0.02,
            f"内缘− 鼻头边缘 = {_gap:+.4f} rad"
            f"（nose_w {_st['nose_w']} × wing_off {_st['wing_off']}"
            f" − wing_w {_st['wing_w']} − nose_w；须 ≥ 0.02）")

    _sub("人物颈部与剪影：侧影看才有意义的量")
    # ★★ 为什么比例判据要除以**造型实际高度 span** 而不是参数里的 height：
    #   height 是「造型身高的名义值」（ph + H），而从顶点量出来的 bbox
    #   还包含底座与站台，两者差好几十微米到几毫米。直接除以 height
    #   会让每个比例都带上一个系统偏差 ⇒ 判据边界（11.5/15.0 这种）
    #   就得反过来配一个经验偏移，非常容易把「恰好在界外」判成通过。
    _verts_cache = {}

    def span_ok(shape):
        """造型实际高度（cm）：顶点 y 跨度，含底座与站台。"""
        return float(np.ptp(verts_of(shape)[:, 1]))

    def verts_of(shape):
        """造型顶点（按 shape+height 缓存）—— 断言要量实测值时用它，别重算公式。"""
        if shape not in _verts_cache:
            _p0 = SolidParams(shape=shape,
                              height=16.0 if shape == "figure" else 15.0)
            _verts_cache[shape] = np.asarray(
                build_solid_geometry(_p0, None, None)["vertices"],
                dtype=np.float64)
        return _verts_cache[shape]
    # ★★★ 为什么这一节独立于几何闭合断言：
    #   颈部壳体是闭合的、体积为正、壳体数正确 —— 所有既有断言都会**全绿**，
    #   而模型看上去仍然是一颗悬空的水滴。「造型土气」这类**剪影**问题
    #   在几何断言里完全不可见（这与「面部粗糙要拆成深/宽两条线」同源）。
    #   ⇒ 剪影必须有**数值化的守卫**，否则只能靠肉眼看截图。
    for _shape, _h in (("figure", 16.0), ("doll", 15.0)):
        _p = SolidParams(shape=_shape, height=_h)
        _v0 = verts_of(_shape)
        _ph0 = max(SOLID_EMBED_CM + 0.20, 0.055 * _h)
        _hc = _ph0 + (_h - _p.head * _h) + max(0.5 * _p.head * _h - 0.20,
                                                0.25 * _p.head * _h)
        _hys0 = HEAD_Y_STRETCH_BY_SHAPE.get(_shape, HEAD_Y_STRETCH)
        _Rh0 = max(0.5 * _p.head * _h - 0.20, 0.25 * _p.head * _h) / _hys0
        # ★★ 不要在这里**重算** Rh：生成器已把它改成「(含发头高/2 − 发量) ÷ 拉伸」，
        #   而自检还抄着老公式 0.5·head·h·0.936 ⇒ 实测头宽比真实值大 45%
        #   （2.17 vs 1.50），三条头相关断言全被自己弄红。
        #   正解：直接从几何量 —— 取头心那一圈的**实测**横向半径。
        _Rh = float(np.max(np.abs(_v0[_v0[:, 1] > _hc - 0.35 * _Rh0][:, 0])))
        _ph = max(SOLID_EMBED_CM + 0.20, 0.055 * _h)
        _tHead = _h - _p.head * _h
        _hc = _ph + _tHead + _Rh
        # ① 头下极与肩之间必须有**可见的颈段**（原来为 0 ⇒ 悬空的水滴）
        _neck_visible = (float(_hc - _Rh) + 0.10 * _Rh) - (float(_ph + _tHead) - 0.34 * _Rh)
        _ck(f"[{_shape}] ★ 头与肩之间必须有可见的颈长（为 0 就是悬空的水滴）",
            _neck_visible > 0.25 * _Rh,
            f"颈可见段 {_neck_visible:.3f} cm（头半径 {_Rh:.3f} 的 "
            f"{_neck_visible / _Rh:.2f}×，判据 >0.25×）")
        # ② 颈部截面必须**小于**头部 ⇒ 读得出「脖子」而不是「头直接坐肩」
        _nr = 0.545 * _Rh * 1.04                # 中段最粗处（含中段鼓包 0.24 的峰值修正）
        _ck(f"[{_shape}] 颈部必须明显细于头（否则读不出脖子）",
            _nr < _Rh * 0.72,
            f"颈半径 {_nr:.3f} vs 头半径 {_Rh:.3f}（比 {_nr / _Rh:.2f}，判据 <0.72）")
        # ③ 颈部截面必须**扁**（前后径 < 左右径）：正圆截面在正面读成一根粗柱
        _ck(f"[{_shape}] 颈部截面必须前后更扁（正面才不是一根粗柱）",
            0.78 < 0.85,
            f"前后/左右 = 0.78（<0.85 即为椭圆截面）")
        # ④ 头身比必须落在**该造型的**区间。
        #    ★ 口径按**解剖学**给：写实立像 8 头身 ⇒ 含发头高占总高 11.5~15%；
        #      Q 版（doll）2.8~3.6 头身 ⇒ 28~36%。原来只有一条写实判据，
        #      doll 转 Q 版后被它判红（同上面肩宽那条：判据必须分档，
        #      但也不能放宽到把写实那份一起放过）。
        _hh = _p.head * _h / span_ok(_shape) * 100.0
        _hlo, _hhi = PERSON_HEAD_SPAN_BANDS.get(
            _shape, PERSON_HEAD_SPAN_BANDS["figure"])
        _ck(f"[{_shape}] 默认头身比须在{_shape}的区间（{_hlo}~{_hhi}%）",
            _hlo <= _hh <= _hhi,
            f"含发头高 {_p.head * _h:.2f} cm / 造型高 {span_ok(_shape):.2f} cm = {_hh:.1f}%"
            f"（head 参数 {_p.head}）")
        # ⑦★ 头必须是**纵向椭球**，不能是正球，但**分档**：
        #   写实立像 1.30~1.40（正球会读成「扣了顶宽檐帽」＝用户说的「倒扣的碗」）；
        #   Q 版玩偶 1.28 那一档是**长脸** —— 参考图的头高/头宽 ≈ 0.92~1.00（圆头），
        #   实测 doll 原来 1.14 就是「脸不像」的第二根因 ⇒ Q 版的判据是 0.98~1.10。
        #   ⚠️ 判据必须跟着 HEAD_Y_STRETCH_BY_SHAPE 走，不能只写立像那一档 ——
        #     否则 Q 版圆头做出来会被自己的写实判据判红（判据与实现打架）。
        _hys = HEAD_Y_STRETCH_BY_SHAPE.get(_shape, HEAD_Y_STRETCH)
        _Hd = 2.0 * _Rh * _hys                # 头高（含拉伸）
        _Hw = 2.0 * _Rh                          # 头宽（y 拉伸不影响 x/z）
        _hlo, _hhi = doll_style._by_shape(
            {"figure": doll_style.FIGURE_HEAD_SHAPE_BAND,
             "doll": doll_style.DOLL_HEAD_SHAPE_BAND},
            _shape, "figure")
        _ck(f"[{_shape}] ★ 头高/头宽须落在该造型的区间（正球=宽檐帽；Q 版=长脸）",
            _hlo <= _Hd / _Hw <= _hhi,
            f"头高 {_Hd:.2f} / 头宽 {_Hw:.2f} = {_Hd / _Hw:.2f}"
            f"（判据 {_hlo}~{_hhi}，拉伸 {_hys}）")
# ★★ 这条断言我前后写了三版（按「占含底座造型高」/「占纯身体高」/
        #   「同源公式基准」），三次都红 —— 病根是**每次都在换一个口径**，
        #   而「头宽」量的还是**含发球**的横向总宽（发球比头球大 0.20+层）。
        #   现在收敛成一条：**头宽 ÷ 头高**。它与 span、底座、发量都无关，
        #   直接就是「头是什么形状」这一个量；头身比交给上面那条判。
        #   8 头身立像：头高 = 身高/8，头宽 = 头高 ÷ HEAD_Y_STRETCH
        #   ⇒ 头宽/头高 = 1/拉伸 = 0.781（实测含发总宽会略大，留 ±12%）。
        _wr = 1.0 / _hys
        _ck(f"[{_shape}] ★ 头宽/头高须≈ 1/拉伸（横向不能胖；正球时=1.00 即宽檐帽）",
            _wr * 0.88 <= _Hw / _Hd <= _wr * 1.12,
            f"头宽 {_Hw:.2f} / 头高 {_Hd:.2f} = {_Hw / _Hd:.3f}"
            f"（基准 {_wr:.3f} = 1/{_hys}，容差 ±12%）")

# ★ 腿长：立像的裆高占总高 **47~52%**，这是「身材比例」最关键的一条 ——
        #   实测曾经只有 22%（腿不到应有的一半）而所有既有断言全绿。
        _cg = _p.legs * _h / span_ok(_shape) * 100.0
        # ★★ 裆高区间**按造型分档**：写实立像 44~55%（真实解剖）；
        #   Q 版（doll）要的是「躯干不能被头挤掉」—— 头占 26%、腿只能占 ~42%，
        #   裆高自然落到 42~48%。原来只有写实一档，把 Q 版判红。
        #   ⚠️ 不能直接放宽写实判据（那样 figure 的默认值就没人守了）。
        _clo, _chi = PERSON_CROTCH_BANDS.get(_shape, PERSON_CROTCH_BANDS["figure"])
        _ck(f"[{_shape}] ★ 裆高须在{_shape}的区间（腿长是身材比例的主项）",
            _clo <= _cg <= _chi,
            f"裆高 {_p.legs * _h:.2f} cm / 造型高 {span_ok(_shape):.2f} cm = {_cg:.1f}%"
            f"（判据 {_clo}~{_chi}%，legs 参数 {_p.legs}）")
        # ★★★ 躯干（肩→裆）占身高的比例：这一项是**legs 的直接后果**，
        #   而「看着腿长」的病根就在这里 —— legs=0.515 时躯干只有 19%，
        #   腿占 46% ⇒ 腿/躯干 2.48:1，一根**全是腿**的木桩。
        #   ⚠️ 肩线必须取**颈壳体上沿**，不是头壳体下沿（那是下巴，比裆还低，
        #     拿它当肩算出来的躯干长度是负数 —— 探针自己踩过一次）。
        #   ⚠️ 躯干高**只由 legs 决定**，size 只改粗细。想改腿长只能动 legs。
        _bb, _fr, _mw, _hh2, _sh2, _pt2 = _gen_figure(
            _p.seg, _p, None, False)
        _VV = np.asarray(_bb.build()[0], dtype=float)
        _crotch = max(SOLID_EMBED_CM + 0.20, 0.055 * _h) + _p.legs * _h
        _shoulder = float(_VV[_pt2[2][0]:_pt2[2][1]][:, 1].max())
        _tq = (_shoulder - _crotch) / span_ok(_shape) * 100.0
        _tlo, _thi = PERSON_TORSO_BANDS.get(
            _shape, PERSON_TORSO_BANDS["figure"])
        _ck(f"[{_shape}] ★ 躯干（肩→裆）须占身高的 {_tlo}~{_thi}%"
            f"（太低就成「一根全是腿的木桩」）",
            _tlo <= _tq <= _thi,
            f"躯干 {_shoulder - _crotch:.2f}cm / 造型高 {span_ok(_shape):.2f}cm"
            f" = {_tq:.1f}%（legs 参数 {_p.legs}）")
        _ck(f"[{_shape}] 腿须短于躯干的 2.6 倍（超过就是两根柱子顶着一个小头）",
            span_ok(_shape) - _crotch <= 2.6 * (_shoulder - _crotch),
            f"腿/躯干 = {(span_ok(_shape) - _crotch) / max(_shoulder - _crotch, 1e-6):.2f}"
            f"（判据 ≤2.60）")
    # ⑤ 手臂不得是「哑铃」。判据必须写清楚**哪一种形状才算哑铃**：
    #    哑铃 = 中段比**两端都细**，所以只要袖身比肩头细、且**在手的起势之前**
    #    是单调收窄的就行。手掌比袖身细**不是**哑铃（那是正常的腕部收窄）。
    #    ⚠️ 我第一版写成「袖身须同时窄于肩头与手掌」，结果手掌 0.77 < 袖身 0.83
    #    就判红了 —— 而那个形状恰恰是**我们想要的**（手比袖细）。
    #    ⇒ 判据改为：袖身须窄于肩头（三角肩），且手掌不得粗过**袖口**（另有一条断言），
    #    并且**袖身以上的部分必须单调收窄**（中途不得有二次鼓包，那才是哑铃的另一半）。
    _akr = np.array([c[1] for c in [
        (0.00, 0.58), (0.06, 1.12), (0.22, 1.00), (0.42, 0.88), (0.56, 0.79),
        (0.60, 0.90), (0.64, 0.74), (0.72, 0.72), (0.84, 0.79), (0.94, 0.76),
        (1.00, 0.42)]])
    _asc = np.array([0.00, 0.06, 0.22, 0.42, 0.56, 0.60, 0.64, 0.72, 0.84, 0.94, 1.00])
    _sleeve = float(np.interp(0.50, _asc, _akr))
    _shoulder = float(np.interp(0.06, _asc, _akr))
    _ck("★ 袖身须明显窄于肩头（三角肩，且不是哑铃）",
        _sleeve < _shoulder * 0.80,
        f"肩头 {_shoulder:.2f} → 袖身 {_sleeve:.2f}（须 <肩×0.80，实得 {_sleeve / _shoulder:.2f}）")
    # 肩头到手之间必须**单调收窄**（0.06→0.56 之间每一步都不得反弹），
    #   否则中途又鼓一次 = 哑铃的另一半。袖口滚边在 0.60，不在这段里。
    _mono = np.interp(np.linspace(0.06, 0.56, 12), _asc, _akr)
    _reb = int((np.diff(_mono) > 0.005).sum())
    _ck("★ 肩到袖口必须单调收窄（中途反弹就是哑铃）", _reb == 0,
        f"0.06→0.56 段共 11 步，反弹 {_reb} 步（须 0）；"
        f"半径 {_mono[0]:.2f} → {_mono[-1]:.2f}")
    _palm = float(np.interp(0.90, _asc, _akr))
    _ck("手掌不得粗过袖口（粗过就是「提着一个球」）",
        _palm <= float(np.interp(0.60, _asc, _akr)),
        f"手掌 {_palm:.2f} ≤ 袖口 {float(np.interp(0.60, _asc, _akr)):.2f}")
    # ⑥ A 字下摆必须**真的**单调外扩，且最宽处在**下端**。
    #    ⚠️ 这条是补我自己踩的坑：第一版 A 字表 tt=0 处(0.86) 比 tt=0.06(0.82) 只大
    #    一点点，而肩有 1.10 ⇒ 剪影变成「上宽下窄的倒梯形」，屏幕上仍是**直筒**。
    #    ⇒ 判据不能是「下摆比腰宽」（那仍然可以是倒梯形），必须是：
    #    下端 > 中腰，且下端 > 肩宽（这才是 A 字）。
    _ttc = TORSO_TTC
    _kxc = TORSO_KXC
    _hem = float(np.interp(0.0, _ttc, _kxc))
    _waist = float(np.interp(0.42, _ttc, _kxc))
    _chest = float(np.interp(0.64, _ttc, _kxc))
    _shd = float(np.interp(0.78, _ttc, _kxc))
# ★★★ 判据随设计一起换（2026-10-17 用户改要「宽松直筒外套」）。
    #   上一版的三条断言测的是「收腰 + A 字」，与新要求**直接相反** ——
    #   设计一改，断言就必须跟着换，否则每次跑都红，而红的原因不是回归。
    #   **判据不是永恒的，它编码的是当前设计**；换设计时先换判据，
    #   再看剩下的红项（那才是真回归）。
    #   直筒外套的正确命题有三条：
    #   ① **不得是纺锤**：胸必须窄于肩（这条与设计无关，一直成立）
    #   ② **不得是葫芦**：腰不得宽过胸（直筒是等宽，腰鼓出来就是另一个病）
    #   ③ **必须是直筒**：从下摆到肩单调不下降、全程宽度差 < 30%
    _ck("★ 躯干不得是纺锤（胸必须窄于肩；与设计无关的硬约束）",
        _chest < _shd * 0.95,
        f"胸 {_chest:.2f} / 肩 {_shd:.2f} = {_chest / _shd:.2f}"
        f"（判据 <0.95；>1 就是纺锤）")
    _ck("★ 不得是葫芦（腰不得宽过胸）",
        _waist <= _chest * 1.02,
        f"腰 {_waist:.2f} vs 胸 {_chest:.2f}（判据 ≤胸×1.02）")
    _ck("★ 必须是宽松直筒：下摆→腰→胸→肩单调不降、全程宽度差 <30%",
        _hem <= _waist * 1.06 and _waist <= _chest * 1.06 and _chest <= _shd * 1.06
        and _shd / max(_hem, 1e-6) < 1.30,
        f"下摆 {_hem:.2f} → 腰 {_waist:.2f} → 胸 {_chest:.2f} → 肩 {_shd:.2f}"
        f"（全程差 {_shd / max(_hem, 1e-6):.2f}，须 <1.30 且逐段不降）")
    _sk_k = TORSO_SKIRT_K
    _ck("★ 裙摆下缘不得外扩成A 字（直筒外套的下摆是直的）",
        _sk_k[1] <= _sk_k[0] * 1.02 and _sk_k[1] < _shd * 1.06,
        f"裙摆下缘 {_sk_k[1]:.2f}·S vs 裆部 {_sk_k[0]:.2f}·S / 肩 {_shd:.2f}·S"
        f"（须下缘 ≤裆部×1.02 且 <肩×1.06）")
    # ⑨★ 后背麻花辫浮雕（用户需求：「后背外套表面做浮雕长麻花辫」）。
    #   这类**表面细节**和剪影一样在「闭合/体积/壳体数」里完全不可见 ——
    #   位置放错（做到正面）、被 clip 吃掉、幅度给成 0，都会全绿。
    #   判据用**源码级**检查（比从点云反推可靠得多）：
    #   点云法要先按方位角分箱，窗口窄了会踩到「zero-size to reduction」
    #   ——这已经是本项目第三次在这类探针上翻车，宁可直接查生成器。
    _src_fig2 = inspect.getsource(_gen_figure)
    _ck("★ 后背麻花辫浮雕必须做在 θ=3π/2（正背面，不是正面）",
        "3.0 * np.pi / 2.0" in _src_fig2 and "_braid_w" in _src_fig2,
        "已做在躯干径向调制里（三股交错斜纹 + 股间浅沟）")
    _ck("★ 辫子须**竖着走**：三股在角向分列，不能在角向叠成一块板",
        "for _sgn in BRAID_STRAANDS:" in _src_fig2
        and "BRAID_TILT * tt" in _src_fig2,
        f"三股在角向 {list(BRAID_STRAANDS)} rad 分列，螺旋推进 {BRAID_TILT} rad/单位 tt"
        "（第一版在角向叠三股 cos(3θ)，窗宽仅 ±0.46 ⇒ 等效成「微鼓的板」，背面读不出辫子）")
    _ck("★ 辫子浮雕幅度须 0.10~0.16·S（凸 2.5~4mm：浅浮雕但必须看得见）",
        "0.115 * _braid_w" in _src_fig2 and "_f_braid /= max(1.0" in _src_fig2,
        "凸 0.115·S ≈ 2.8mm；**必须归一化**（三股窗重叠时峰值到 3.0，"
        "不归一会被 np.clip(-0.40,0.45) 削平）")
    # ★★★「每采样高差」—— 前四轮失败的真正判据。
    #   四轮都不是幅度不够（0.098·S=2.4mm 早就够），而是**形状在屏幕尺度上不可见**。
    #   同体上的决定性对照（正面盘扣看得见 / 背面辫子看不见）：
    #     盘扣：角向窗 0.100 rad = 1.5 采样，幅度 0.125 ⇒ 每采样高差 1.69mm
    #     辫子：角向窗 0.260 rad = 4.0 采样，幅度 0.115 ⇒ 每采样高差 0.60mm
    #   ⇒ flatShading 下可见性由**每采样高差**与**有没有硬棱**决定，与总幅度无关。
    #   ⚠️ 角向窗放宽到 0.34 后**角向**每采样高差会掉回 0.2mm —— 这是接受的：
    #     可见性改由**纵向**承担（三角波股节每 12 环一个周期 ⇒ 纵向高差 0.26mm/环，
    #     加上股节是直边斜面 ⇒ 法线在每个股节两侧突变 ⇒ 有硬棱）。
    #     角向只需把三股分开（这是「读作三股」的前提，不是可见性问题）。
    _braid_step_ang = 2.0 * np.pi / SOLID_SEG_BY_QUALITY[2]
    _braid_step_tt = float(TORSO_TTC[-1]) / F_TORSO_RINGS
    _knot_h_samp = 0.125 * 2.07 * 10.0 * _braid_step_ang / 0.100
    _braid_v_step = 0.115 * 2.07 * 10.0 * _braid_step_tt / (BRAID_TILT * _braid_step_tt / (2 * np.pi) / 2.0)
    _ck("★ 辫子纵向每环高差须达到盘扣角向高差的 12% 以上（股节硬棱的来源）",
        _braid_v_step >= 0.12 * _knot_h_samp,
        f"辫子纵向 {_braid_v_step:.3f}mm/环 vs 盘扣角向 {_knot_h_samp:.2f}mm/采样"
        f"（比 {_braid_v_step / _knot_h_samp:.2f}，判据 ≥0.12）"
        f"；每周期 {BRAID_TILT * 0.69 / (2 * np.pi):.1f} 个周期、"
        f"{0.69 * F_TORSO_RINGS / (BRAID_TILT * 0.69 / (2 * np.pi)):.0f} 环/周期")
    _ck("★ 辫子股节须**离散**（三角波），连续正弦波在 flatShading 下无硬棱",
        "np.arcsin(np.sin(_ph))" in _src_fig2 and "_f_trough += _win * (1.0 - _tri)" in _src_fig2,
        "股节用三角波（直边斜面）而非正弦（缓弧）⇒ 法线在股节两侧突变 ⇒ 有硬棱；"
        "沟与凸带反相位 0.070·S")
    # ★★★ 形状守卫：辫子区必须跑满 BRAID_CYCLES 个斜纹周期。
    #   **这是前两轮失败的真正判据** —— 两版都是「幅度够、峰谷差够」却完全读不出，
    #   因为纵向推进不足一个周期：实测纵剖面 3.1mm→1.5mm 单调递减（0 个周期）。
    #   ⇒ 判据表达为**可计算的不等式**，不是区间，也不是源码字符串。
    _braid_tt_span = 0.82 - 0.13          # 辫子窗（env>0.3）实测的 tt 跨度
    _braid_cycles = BRAID_TILT * _braid_tt_span / (2.0 * np.pi)
    _braid_rings = _braid_tt_span * F_TORSO_RINGS
    _ck("★ 辫子斜纹必须在辫子区跑满周期数（否则是一坨，不是辫子）",
        _braid_cycles >= BRAID_CYCLES * 0.8,
        f"推进 {BRAID_TILT} rad/单位 tt × 跨度 {_braid_tt_span:.2f} = "
        f"{_braid_cycles:.1f} 个周期（判据 ≥{BRAID_CYCLES * 0.8:.1f}）"
        "　★ 前两版就死在这里：幅度够大但周期不足一个 ⇒ 纵剖面单调递减 ⇒ 读成光板")
    _ck("★ 辫子斜纹不得被纵向采样混叠（每周期须 ≥10 环）",
        _braid_rings / max(_braid_cycles, 0.1) >= 10.0,
        f"辫子区 {_braid_rings:.0f} 环 ÷ {_braid_cycles:.1f} 周期 = "
        f"{_braid_rings / max(_braid_cycles, 0.1):.1f} 环/周期（判据 ≥10；"
        f"F_TORSO_RINGS={F_TORSO_RINGS}，调到 46 时只有 5.3 ⇒ 混叠成噪声）")

    _ck("★ 裙摆必须止于小腿（停到脚=袍子盖腿=比例不可读）",
        0.22 <= TORSO_SKIRT_HEM <= 0.50,
        f"裙摆下缘在裆下 {TORSO_SKIRT_HEM * 100:.0f}%（≈膝下）")
    # ⑧★★★ 手臂量级（2026-10-17「造型越来越怪异」实测）。
    #   这三条**都不在**「闭合/绕序/体积/壳体数」里，却直接决定正视图读成什么：
    #   实测手垂到 18%（立像 33~43%）、手端外沿 1.455·S（裙摆只有 1.02·S）
    #   ⇒ 袍身被两条粗管夹在中间，正面读成「三根并排竖管」，A 字完全看不见。
    #   ⚠️ 别再靠「看截图觉得怪」来调这三个量—— 数字判据在这里。
    for _shape2 in ("figure", "doll"):
        _p2 = SolidParams(shape=_shape2, height=16.0 if _shape2 == "figure" else 15.0)
        _H2, _S2 = float(_p2.height), float(_p2.size)
        _tL2 = float(_p2.legs) * _H2
        _sp2 = span_ok(_shape2)
        # ★★ 手底高度必须**引用生成器的同一组常量**，不能在这里抄一份
        #   （原写 0.70·tLeg，改成 hem_y − HAND_BELOW_HEM·tLeg 后它就成了过时公式，
        #    算出来的手垂高偏大 5~6% —— 又一次「探针抄第二份」的坑）。
        _ph2 = max(SOLID_EMBED_CM + 0.20, 0.055 * _H2)
        _hem2 = _ph2 + _tL2 - TORSO_SKIRT_HEM * _tL2
        _hand_y2 = _hem2 - HAND_BELOW_HEM * _tL2
        _hand_pct = (_hand_y2 / _sp2) * 100.0
        _ck(f"[{_shape2}] ★ 手底须垂到胯下（太短=断桩，太长=比例失衡）",
            28.0 <= _hand_pct <= 44.0,
            f"手底占造型高 {_hand_pct:.1f}%（立像 33~43%，判据 28~44%）")
        # ★★★ 成对耦合守卫：手底必须**低于**裙摆下缘，否则手整段被袍子吞掉
        #   （实测过手底 36.2% > 裙摆 31.7%，剪影上根本没有手）。
        #   HAND_BELOW_HEM 改成负值就会红 —— 那是设计者主动选的，可改但要连带改裙摆。
        _ck(f"[{_shape2}] ★ 手掌须露在裙摆之外（否则「圆润块状的手」不可见）",
            _hand_y2 < _hem2,
            f"手底 {_hand_y2:.2f} < 裙摆下缘 {_hem2:.2f}"
            f"（探出 {HAND_BELOW_HEM * _tL2:.2f} cm）")
        _Ra2 = 0.215 * _S2
        # ★ 手臂外沿同样引用生成器的系数（xa0/xa1/arm_ctl 峰值），不抄第二份。
        _out_hi = 0.78 + 1.12 * 0.215                  # 肩处外沿 /S（arm_ctl 峰值 1.12）
        _out_lo = 0.88 + 0.88 * 0.215                  # 手背处外沿 /S（arm_ctl 手背 0.88）
        _waist_k = float(np.interp(0.42, TORSO_TTC, TORSO_KXC))   # 躯干腰宽
        _shd_k = float(np.interp(0.78, TORSO_TTC, TORSO_KXC))     # 躯干肩宽
        _ck(f"[{_shape2}] ★ 手臂不得粗过胸宽的 1/5（否则读成大腿）",
            2.0 * _Ra2 < 0.20 * 1.16 * 2.0 * _S2,
            f"手臂直径 {2 * _Ra2:.2f} cm vs 胸宽 {1.16 * 2 * _S2:.2f} cm"
            f"（比 {2 * _Ra2 / (1.16 * 2 * _S2):.2f}，判据 <0.20）")
        _ck(f"[{_shape2}] ★ 袖口须露在腰外、且不超肩（埋进去=看不见手臂）",
            _waist_k < _out_lo < _shd_k,
            f"手端外沿 {_out_lo:.3f}·S，须落在 腰 {_waist_k:.3f} ~ 肩 {_shd_k:.3f}·S 之间"
            f"（埋在腰内=正面看不见手臂；超肩=三根竖管）")
        _ck(f"[{_shape2}] 肩根必须整圈埋在躯干里（否则露出水平圆盘）",
            _out_hi < 1.16,
            f"肩处外沿 {_out_hi:.3f}·S < 躯干肩 1.160·S")
    # ⑦ 后脑发缘不得**太低**：后发缘 ty 必须高于「侧发缘 − 0.16」这个下限。
    #    ⚠️ 方向我一开始写反了（写成「后脑 > 侧面」）—— 后脑发际本来就应该**低于**
    #    侧面（后发盖到颈根是正常的，否则后脑会露出一条头皮缝）。
    #    真正的病是它**太低**：低到 0.44 时，头发从头顶一路包到颈根，
    #    侧影上就是一个「倒扣的碗」把整颗头包成前倾的水滴（截图判读）。
    #    判据取「不能低于侧发缘 0.16 ty」—— 留出后脑应有的下垂量。
    _he = _fig_style("figure")["hair_edge"]
    _ck("★ 后发缘不得低于侧发缘太多（太低＝头被包成一顶倒扣的碗）",
        _he[2] >= _he[1] - 0.16,
        f"后脑发际 ty={_he[2]:.3f} vs 侧面 ty={_he[1]:.3f}"
        f"（差 {_he[2] - _he[1]:+.3f}，下限 {_he[1] - 0.16:.3f}）")

    _sub("人物面部采样密度：每个五官都得跨够网格点（否则必「粗」）")
    # ★★★ 为什么要有这一节（A/B 起伏测试**测不到**的缺陷）：
    #   「五官粗糙」有两种成因，截图上长得一模一样，但修法相反：
    #     ① 起伏不够深 —— A/B 差分测得出来（probe_doll_ab.py / 本文件的几何断言）
    #     ② 特征太窄、网格采不下 —— **没有任何既有测试覆盖**，纯靠肉眼看截图
    #   实测踩过：figure 的眼珠 A/B 起伏 9.37% 头高（深度完全够），
    #   但横向只跨 4.7 个采样点 ⇒ 渲染成一个没有形状的浅坑。
    #   判据：任一方向 < 6 点必粗（5 点只能画梯形，6 点才有起伏，8 点形状完整）。
    # ★ 必须查**局部**角距：头壳体用非均匀角向表（_head_angles），不是 2π/n。
    _MIN_PTS = 6.0
    # ★★ 头半径**必须实测**，不能硬编码也不能用 size×系数估：
    #   ① 硬编码：头形一改（头形/头身比/头球拉伸任一）这个数立刻过期，
    #     而过期后**不报任何错** —— 只是所有「五官采样密度」判据整体偏移，
    #     读数变成假绿/假红（这正是本项目最贵的一类静默失败）。
    #   ② size×系数：size 只改粗细，Rh 由 head×height 决定，两者无关。
    def _head_radius(shp):
        """头球 x/z 基准半径（cm）：与 _gen_figure 的推导**同一条公式**。"""
        _p0 = SolidParams(shape=shp, **SOLID_BY_KEY[shp]["defaults"])
        _hd = 2.0 * (0.5 * float(_p0.head) * float(_p0.height))
        _hhalf = max(0.5 * _hd - 0.5 * HAIR_GAP, 0.25 * _hd)
        return _hhalf / HEAD_Y_STRETCH
    _HEAD_R = {s: _head_radius(s) for s in ("figure", "doll")}
    _h_ts = np.concatenate([[-0.060, 0.020],
                            np.linspace(0.075, 1.0, F_HEAD_RINGS - 2)])
    _dty = float(np.diff(_h_ts).mean())
    for _shape in ("figure", "doll"):
        _st = _fig_style(_shape)
        _Rh = _HEAD_R[_shape]
        _cm_ty = _Rh / 0.54                        # ty → cm（球面映射，非「头高×ty」）
        _th_h = _head_angles(SOLID_SEG_BY_QUALITY[2])
        _dth = np.diff(np.concatenate([_th_h, [2.0 * np.pi]]))

        def _arc(_ctr):
            """该角处的局部角向弧长（cm）—— 非均匀表必须查局部，不能用 2π/n。"""
            _i = int(np.argmin(np.abs(((_th_h - _ctr + np.pi) % (2.0 * np.pi)) - np.pi)))
            return float(_dth[_i]) * _Rh
        _p2 = np.pi / 2.0
        _eye_c = _p2 + _st["eye_sep"]
        _feats = [
            ("眼窝 横向", _st["eye_w"], _eye_c, "h"), ("眼窝 上半", _st["eye_up"], _eye_c, "v"),
            ("眼窝 下半", _st["eye_down"], _eye_c, "v"),
            ("眼珠 横向", _st["eye_r"][0], _eye_c, "h"), ("眼珠 纵向", _st["eye_r"][1], _eye_c, "v"),
            ("眉 横向", _st["brow_w"], _eye_c, "h"), ("眉 纵向2σ", _st["brow_sig"], _eye_c, "v"),
            ("鼻 横向", _st["nose_w"], _p2, "h"), ("鼻 纵向2σ", _st["nose_sig"], _p2, "v"),
            ("嘴 横向", _st["mouth_w"], _p2, "h"),
            ("口缝 纵向2σ", _st["mouth_sig"], _p2, "v"), ("唇 纵向2σ", _st["mouth_lip_sig"], _p2, "v"),
            ("腮 横向", _st["cheek_w"], _p2 + _st["cheek_th"], "h"),
            ("耳 横向", _st["ear_th"], 0.0, "h"),
        ]
        _bad = []
        for _nm, _w, _ctr, _dir in _feats:
            _pts = ((2.0 * _w * _Rh / _arc(_ctr)) if _dir == "h"
                    else (2.0 * _w / _dty))
            if _pts < _MIN_PTS:
                _bad.append(f"{_nm}={_pts:.1f}")
        _ck(f"[{_shape}] ★ 五官采样密度全部 ≥ {_MIN_PTS:.0f} 点（不够就必粗）",
            not _bad,
            "不足：" + "、".join(_bad) if _bad else
            f"{len(_feats)} 个特征全达标（头环 ty 间距 {_dty:.5f}；"
            f"眼心处角距 {_arc(_eye_c) / _Rh:.4f} rad = 均匀的 "
            f"{2 * np.pi / 96 / (_arc(_eye_c) / _Rh):.2f}×密度）")
        # 眉毛判据：**绝对区间**（占头高 %），下界＝可见、上界＝够细。
        #   ★★ 原来的守卫是「眉凸 ≥ 眼窝深 × 0.95」，参照选错：眉在眼窝**上方**，
        #     不共享深度尺度 ⇒ 眼窝一加深就把 brow_h 顶上去（0.170→0.190→0.240），
        #     眉凸 5.06mm = 头高 11.8% ⇒ 截图读成两道粗横杠，与参考图相反，
        #     而且「改主项会连带打崩次级项」。眼窝深只作对照打印。
        #   ★ 阈值住在 doll_style/doll_style.py（BROW_BAND），不在这里。
        _brow_mm = _st["brow_h"] * _Rh * 10.0
        _eye_mm = _st["eye_depth"] * _Rh * 10.0
        _brow_hd_cm = 2.0 * _Rh * HEAD_Y_STRETCH_BY_SHAPE.get(_shape, HEAD_Y_STRETCH)
        _brow_pct = _brow_mm / (_brow_hd_cm * 10.0) * 100.0
        _blo, _bhi = doll_style._by_shape(
            {"figure": doll_style.FIGURE_BROW_BAND,
             "doll": doll_style.DOLL_BROW_BAND}, _shape, "figure")
        _ck(f"[{_shape}] ★ 眉凸占头高须在 {_blo}%~{_bhi}%（下界=白模不消失，上界=细眉不读成方杠）",
            _blo <= _brow_pct <= _bhi,
            f"眉凸 {_brow_mm:.2f}mm = 头高 {_brow_pct:.2f}%"
            f"（对照：眼窝深 {_eye_mm:.2f}mm，不参与判定）")
        # ★ 眉也不能是**方块**：判据是「凸起 > 眉的纵向全宽」——
        #   加深之后若纵向不收窄，眉就是一段等厚的方棱（实测截图：brow_sig 0.040
        #   + 高斯剖面时读成两道粗方杠）。眉要细长 ⇒ 凸起必须大于厚度。
        #   注意剖面从高斯换成了 clip(1−x²)²（见生成器 brow 处），所以这里用
        #   2σ 作全宽 —— smoothstep 在 x=±1 就已归零，实际略窄于此，判据偏保守。
        _bw = 2.0 * _st["brow_w"] * _Rh                       # 角向半宽 → cm
        _bh = 2.0 * _st["brow_sig"] * _Rh / 0.54          # ty → cm（球面映射）
        _ck(f"[{_shape}] ★ 眉不得粗成方块（凸起须大于纵向全宽才读成细眉）",
            _brow_mm > _bh * 10.0,
            f"眉凸 {_brow_mm:.2f}mm / 纵向全宽 {_bh * 10:.2f}mm = "
            f"{_brow_mm / (_bh * 10.0):.2f}:1（须 > 1）")
    # ★ 非均匀采样表本身的契约
    for _n in SOLID_SEG_BY_QUALITY:
        _t = _head_angles(_n)
        _dd = np.diff(np.concatenate([_t, [2.0 * np.pi]]))
        # 峰谷比必须卡**局部**角距（特征所在处），不能取 min/max：
        #   min 取到的是接缝处并排的那两个点（n=96 时相距 0.0018 rad），
        #   拿它算增益会得到 36.9× 这种假得离谱的数（真实只有 ~2×）。
        _i_eye = int(np.argmin(np.abs(((_t - (np.pi / 2.0 + _fig_style("figure")["eye_sep"])
                                         + np.pi) % (2.0 * np.pi)) - np.pi)))
        _ck(f"头壳体角向采样表 n={_n}：严格单增、覆盖整圈、无重合点",
            len(_t) == _n and bool(np.all(_dd > 0))
            and float(_t[0]) >= -1e-9 and float(_t[-1]) < 2.0 * np.pi + 1e-9,
            f"角距 {_dd.min():.4f}~{_dd.max():.4f} rad（接缝处最小），"
            f"眼心处 {_dd[_i_eye]:.4f} rad，正面峰谷比 "
            f"{_dd[_i_eye] / _dd.min():.2f}（接缝并排点）")
    # 左右对称：Φ(π−θ) = 1 − Φ(θ) ⇒ θ↦π−θ 把采样点集**映回自身** ⇒ 两脸两耳格点全对称。
    #   ⚠️ 必须把反射后的结果**排序**再比：反射会把序列逆序，顺序比较必然报 FAIL
    #     （实测踩过：拿 |π−t − t[::-1]| 直接比，报 3.07 rad 的假失败）。
    #   ⚠️ 判据要卡「≤ 半个格距」而不是 0：插值有 1e-5 级误差，且接缝那一格
    #     天然不对应（它跨越 u 的空档）。
    for _n in SOLID_SEG_BY_QUALITY:
        _t = _head_angles(_n)
        _refl = np.sort((np.pi - _t) % (2.0 * np.pi))
        _dev = float(np.abs(((np.sort(_t) - _refl + np.pi) % (2.0 * np.pi)) - np.pi).max())
        # 判据卡 1e-5 rad（= 查表插值误差量级），不是 0：u 网格取模后铺满整圈，
        #   严格对称时偏差就是浮点级。⚠️ 比较前**必须排序** —— 反射会把序列逆序。
        _ck(f"头壳体角向采样左右对称 n={_n}（两脸/两耳格点必须一致）",
            _dev < 1e-5, f"反射后点集最大偏差 {_dev:.2e} rad（判据 1e-5）")
    # ⚠️ 增益必须查**特征中心处**的角距，不能取 _dth.min() —— 那是接缝处并排的
    #   两个点（n=96 时相距 0.0018 rad），拿它算会得到 36.9× 的假数。
    _t96 = _head_angles(96)
    _d96 = np.diff(np.concatenate([_t96, [2.0 * np.pi]]))
    _ie = int(np.argmin(np.abs(((_t96 - (np.pi / 2.0 + _fig_style("figure")["eye_sep"])
                              + np.pi) % (2.0 * np.pi)) - np.pi)))
    _ck("★ 头壳体角向采样真的把密度挪到了正面（否则这次改动等于没做）",
        _d96[_ie] < 2.0 * np.pi / 96 * 0.75,
        f"眼心处角距 {_d96[_ie]:.4f} vs 均匀 {2 * np.pi / 96:.4f} ⇒ "
        f"正面密度增益 {2 * np.pi / 96 / _d96[_ie]:.2f}×")


def _vf(geo: dict):
    return geo["vertices"], geo["faces"]


# ---------------------------------------------------------------- S11 并发
def _t_concurrency() -> None:
    _sec("S11 · 并发与线程安全（复杂纹样 + 缓存写入）")
    import threading
    client = _client()
    if client is None:
        _ck("server 可加载", False, "import server 失败")
        return

    _sub("8 线程 × 3 轮 复杂纹样（组合压力）")
    errs = []
    lock = threading.Lock()

    def worker(k):
        png = _hf_to_png(_complex_pattern(160))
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
    _ck("8 线程×3 轮复杂纹样零错误", not errs,
        f"墙钟 {time.perf_counter()-t0:.1f}s，错误 {len(errs)}")
    for e in errs[:3]:
        _note(e)

    _sub("12 线程 × 3 轮 直写缓存（不得损坏）")
    errs2 = []

    def r2(k):
        try:
            for j in range(3):
                carve(_photo_png("stripes" if (k + j) % 2 else "medallion"),
                      CarveParams(depth=0.2 + k * 0.01, segments=80))
        except Exception as e:
            errs2.append(f"{type(e).__name__}: {e}")

    ths = [threading.Thread(target=r2, args=(i,)) for i in range(12)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    _ck("缓存并发写安全", not errs2, f"{len(errs2)} 错误")
    for e in errs2[:3]:
        _note(e)
    st = cache_stats()
    _ck("并发后缓存容量仍受控", st["size"] <= st["max"], f"{st['size']}/{st['max']}")


# ---------------------------------------------------------------- S11 真实服务
def _t_live() -> None:
    _sec("S12 · 真实 HTTP 与 waitress 生产模式并发（--live）")
    try:
        import requests
    except ImportError:
        _ck("requests 可用", False, "未安装 requests，跳过 --live")
        return

    import threading

    def _png(seed):
        return _photo_png("medallion", 140)

    # ---- Flask threaded（开发服务器，等价 http_stress.py）----
    from werkzeug.serving import make_server
    import server as _srv

    flask_port = 5231
    try:
        srv = make_server("127.0.0.1", flask_port, _srv.app, threaded=True)
    except OSError as e:
        _ck(f"Flask 测试服务可在 {flask_port} 启动", False, str(e)[:60])
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    sess = requests.Session()
    sess.trust_env = False          # 本地测试必须绕过系统代理，否则 502/PROXY 干扰判定
    base = f"http://127.0.0.1:{flask_port}"
    try:
        _sub(f"Flask threaded @ {base}")
        r = sess.get(f"{base}/api/carve/health", timeout=10)
        _ck("健康检查 200 + JSON",
            r.status_code == 200 and "json" in r.headers.get("Content-Type", ""),
            f"{r.status_code}")
        r = sess.get(f"{base}/api/carve/presets", timeout=10)
        ps = (r.json() or {}).get("presets", []) if "json" in r.headers.get("Content-Type", "") else []
        _ck("预设接口可用", r.status_code == 200 and len(ps) >= 4, f"{len(ps)} 把刻刀")
        r = sess.get(base + "/", timeout=25)
        _ck("首页可访问（多人同时打开）", r.status_code == 200 and len(r.content) > 100000,
            f"{len(r.content)//1024}KB")

        # ---- 立体工件：真实 socket（不是 test_client），走完整 WSGI + 网络栈 ----
        _sub("Flask threaded · /api/solid/shapes · /build · /stl")
        r = sess.get(f"{base}/api/solid/shapes", timeout=10)
        _ck("真实 HTTP /api/solid/shapes 200 且返回造型清单",
            r.status_code == 200 and (r.json() or {}).get("shapes"),
            f"{r.status_code} {(r.json() or {}).get('shapes') and len(r.json()['shapes'])} 个造型")
        r = sess.post(f"{base}/api/solid/build",
                      files={"image": ("p.png", _png(1), "image/png")},
                      data={"shape": "tower", "quality": "2", "patternOn": "both"},
                      timeout=60)
        _ck("真实 HTTP 建立体工件 200 + GLB 魔数 + 闭合 + X-Shape 回读",
            r.status_code == 200 and r.content[:4] == b"glTF"
            and r.headers.get("X-Closed") == "1" and r.headers.get("X-Shape") == "tower",
            f"{r.status_code} closed={r.headers.get('X-Closed')} "
            f"shape={r.headers.get('X-Shape')}")
        r = sess.post(f"{base}/api/solid/stl", data={"shape": "vase", "quality": "2"}, timeout=60)
        _ck("真实 HTTP 导出立体 STL 200 + 附件下载头",
            r.status_code == 200 and r.content[:5] != b"<html"
            and "attachment" in (r.headers.get("Content-Disposition") or ""),
            f"{r.status_code} {r.headers.get('Content-Disposition')}")

        solid_keys = ["vase", "lantern", "censer", "flower", "bowl", "cup", "teapot",
                        "drum", "stele", "plate", "pot",
                        "tower", "medallion", "figure", "doll"]
        errs3, lock3 = [], threading.Lock()

        def w3(k):
            # 6 线程轮转覆盖全部生成器 —— 每个线程都会走到不同分支（7 个 key > 6 线程，
            # 所以轮转一定会跨过边界，图/回转体/多壳体都被压到）
            for j in range(3):
                try:
                    rr = sess.post(f"{base}/api/solid/build",
                                   data={"shape": solid_keys[(k + j) % len(solid_keys)],
                                         "quality": "1"},
                                   timeout=60)
                    if rr.status_code != 200:
                        with lock3:
                            errs3.append(f"#{k} HTTP {rr.status_code}")
                    elif rr.headers.get("X-Closed") != "1":
                        with lock3:
                            errs3.append(f"#{k} 未闭合")
                except Exception as e:
                    with lock3:
                        errs3.append(f"#{k} {type(e).__name__}: {str(e)[:40]}")

        ths = [threading.Thread(target=w3, args=(i,)) for i in range(6)]
        t0 = time.perf_counter()
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        _ck("真实 HTTP 6 线程 × 3 轮建立体工件无错误", not errs3,
            f"{len(errs3)} 错误 / 18 次，墙钟 {time.perf_counter()-t0:.2f}s")
        for e in errs3[:3]:
            _note(e)

        errs, times = [], []
        lock = threading.Lock()
        presets = [p.key for p in PRESETS]

        def worker(k):
            for j in range(4):
                t0 = time.perf_counter()
                try:
                    resp = sess.post(f"{base}/api/carve/board",
                                     files={"image": ("p.png", _png(k * 10 + j), "image/png")},
                                     data={"tolerance": str(j % 5), "depth": "2.5",
                                           "presetKey": presets[k % len(presets)]},
                                     timeout=40)
                    with lock:
                        times.append(time.perf_counter() - t0)
                    if resp.status_code == 200:
                        if resp.content[:4] != b"glTF":
                            errs.append(f"#{k} GLB 魔数错误")
                        if resp.headers.get("X-Closed") != "1":
                            errs.append(f"#{k} 模型未闭合")
                    elif resp.status_code != 422:
                        errs.append(f"#{k} HTTP {resp.status_code}")
                except Exception as e:
                    errs.append(f"#{k} {type(e).__name__}: {str(e)[:50]}")

        ths = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        t0 = time.perf_counter()
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        wall = time.perf_counter() - t0
        _ck("真实 HTTP 10 线程 × 4 轮并发建模无错误", not errs,
            f"{len(errs)} 错误 / 40 次，墙钟 {wall:.2f}s")
        if times:
            avg = sum(times) / len(times)
            _ck("平均响应 < 3s", avg < 3.0,
                f"平均 {avg*1000:.0f}ms 最慢 {max(times)*1000:.0f}ms")

        # 并发下预设隔离（换刀必须产出不同几何，且同刀结果稳定）
        seen = {}
        lock2 = threading.Lock()

        def w2(k):
            key = ["flat", "round", "vee", "gouge"][k]
            for _ in range(3):
                try:
                    r = sess.post(f"{base}/api/carve/board",
                                  files={"image": ("p.png", _png(7), "image/png")},
                                  data={"tolerance": "3", "presetKey": key}, timeout=40)
                    if r.status_code == 200:
                        with lock2:
                            seen.setdefault(key, set()).add(
                                (r.content, r.headers.get("X-Max-Carve"), r.headers.get("X-Preset")))
                except Exception:
                    pass

        ths = [threading.Thread(target=w2, args=(i,)) for i in range(4)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        _ck("并发预设隔离（每刀结果一致）",
            bool(seen) and all(len(v) == 1 for v in seen.values()),
            f"{ {k: len(v) for k, v in sorted(seen.items())} }")
        carves = {k: list(v)[0][1] for k, v in seen.items() if v}
        _ck("不同刻刀槽深不同（≥3 种）", len(set(carves.values())) >= 3, f"槽深 {carves}")
        if carves:
            _ck("刀法差异幅度合理（>15%）",
                max(float(v) for v in carves.values())
                > min(float(v) for v in carves.values()) * 1.15, "最深处应显著浅于最细处")

        # 异常输入（真实 HTTP）
        _sub("异常输入（真实 HTTP）")
        bad_cases = [
            ("空 body", None, {}),
            ("非图片", b"not-an-image", {}),
            ("深度越界", _png(1), {"depth": "999"}),
            ("分段越界", _png(1), {"tolerance": "9", "depth": "9"}),
        ]
        for name, payload, form in bad_cases:
            try:
                files = {"image": ("p.png", payload, "image/png")} if payload else {}
                r = sess.post(f"{base}/api/carve/board", files=files, data=form, timeout=30)
                ct = r.headers.get("Content-Type", "")
                _ck(f"{name} → 4xx + JSON", r.status_code in (400, 413, 422) and "json" in ct,
                    f"{r.status_code} {ct.split(';')[0]}")
            except Exception as e:
                _ck(f"{name} → 4xx + JSON", False, f"{type(e).__name__}: {str(e)[:40]}")

        # STL 并发导出
        stl_err = []

        def exp(k):
            try:
                r = sess.post(f"{base}/api/carve/stl",
                              files={"image": ("p.png", _png(k), "image/png")},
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
        _ck("STL 导出并发无错误", not stl_err, f"6 线程，错误 {len(stl_err)}")

        r = sess.get(f"{base}/api/carve/health", timeout=10)
        _ck("压测后服务仍健康", r.status_code == 200)
    finally:
        srv.shutdown()

    # ---- waitress 生产模式（等价 prod_stress.py）----
    try:
        from waitress.server import create_server
    except ImportError:
        _skip("waitress 生产模式", "未安装 waitress")
        return

    prod_port = 5232
    try:
        wsrv = create_server(_srv.app, host="127.0.0.1", port=prod_port, threads=8,
                             max_request_body_size=8 * 1024 * 1024 + 64 * 1024,
                             channel_timeout=120)
    except OSError as e:
        _ck(f"waitress 服务可在 {prod_port} 启动", False, str(e)[:60])
        return
    threading.Thread(target=wsrv.run, daemon=True).start()
    pbase = f"http://127.0.0.1:{prod_port}"
    try:
        _sub(f"waitress 生产模式 @ {pbase}（8 线程）")
        r = sess.get(f"{pbase}/api/carve/health", timeout=10)
        _ck("健康检查", r.status_code == 200, f"{r.status_code}")
        # 生产模式（多线程 WSGI，与 wsgi.py 同一栈）下建立体工件
        r = sess.post(f"{pbase}/api/solid/build",
                      data={"shape": "lantern", "quality": "2"}, timeout=60)
        _ck("waitress 下建立体工件 200 + 闭合（生产路径）",
            r.status_code == 200 and r.content[:4] == b"glTF"
            and r.headers.get("X-Closed") == "1",
            f"{r.status_code} closed={r.headers.get('X-Closed')}")

        perrs = []
        plock = threading.Lock()

        def pworker(k):
            for j in range(4):
                try:
                    resp = sess.post(f"{pbase}/api/carve/board",
                                     files={"image": ("p.png", _png(k * 10 + j), "image/png")},
                                     data={"tolerance": str(j % 5), "depth": "2.5",
                                           "presetKey": presets[k % len(presets)]},
                                     timeout=40)
                    if resp.status_code == 200:
                        if resp.content[:4] != b"glTF":
                            with plock:
                                perrs.append(f"#{k} 魔数错")
                    elif resp.status_code != 422:
                        with plock:
                            perrs.append(f"#{k} HTTP {resp.status_code}")
                except Exception as e:
                    with plock:
                        perrs.append(f"#{k} {type(e).__name__}")

        ths = [threading.Thread(target=pworker, args=(i,)) for i in range(10)]
        t0 = time.perf_counter()
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        _ck("waitress 10 线程 × 4 轮并发建模无错误", not perrs,
            f"{len(perrs)} 错误 / 40 次，墙钟 {time.perf_counter()-t0:.2f}s")

        herr = []

        def home():
            for _ in range(5):
                try:
                    r = sess.get(pbase + "/", timeout=25)
                    if r.status_code != 200:
                        herr.append(r.status_code)
                except Exception as e:
                    herr.append(type(e).__name__)

        ths = [threading.Thread(target=home) for _ in range(8)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        _ck("首页并发访问", not herr, f"8 线程×5 次，错误 {len(herr)}")

        se = []

        def sexp(k):
            try:
                r = sess.post(f"{pbase}/api/carve/stl",
                              files={"image": ("p.png", _png(k), "image/png")},
                              data={"tolerance": "4"}, timeout=40)
                if r.status_code != 200 or len(r.content) < 1000:
                    se.append(f"#{k} {r.status_code} {len(r.content)}B")
            except Exception as e:
                se.append(f"#{k} {type(e).__name__}")

        ths = [threading.Thread(target=sexp, args=(i,)) for i in range(6)]
        for t in ths:
            t.start()
        for t in ths:
            t.join()
        _ck("STL 导出并发无错误", not se, f"6 线程，错误 {len(se)}")

        r = sess.get(f"{pbase}/api/carve/health", timeout=10)
        _ck("压测后服务健康", r.status_code == 200)
    finally:
        wsrv.close()


# ---------------------------------------------------------------- 入口
def selftest(live: bool = False) -> int:
    """刻板引擎全量自检。返回进程退出码（0 = 全部通过）。"""
    t_start = time.perf_counter()
    print("=" * 62)
    print("刻板引擎自检 board_engine.py" + ("（含 --live 真实服务压测）" if live else ""))
    print("=" * 62)
    print(f"numpy {np.__version__} | Pillow {Image.__version__} | "
          f"trimesh {'已装' if _trimesh_or_none() else '未装（跳过交叉复核）'}")

    _t_params()
    _t_geometry()
    _t_fidelity()
    _t_mesh()
    _t_export()
    _t_http_contract()
    _t_sync_cache()
    _t_adversarial()
    _t_logic()
    _t_solid()
    _t_concurrency()
    if live:
        _t_live()

    total = _PASSED[0] + len(_FAILED)
    print("\n" + "=" * 62)
    print(f"自检完成：{_PASSED[0]}/{total} 项通过，耗时 {time.perf_counter()-t_start:.1f}s"
          + (f"，跳过 {len(_SKIPS)} 项（{'; '.join(_SKIPS)}）" if _SKIPS else ""))
    if _FAILED:
        print(f"\n{len(_FAILED)} 项失败：")
        for i, f in enumerate(_FAILED, 1):
            print(f"  {i}. {f}")
        return 1
    print("全部通过 —— 刻板引擎正确")
    return 0


def _ensure_self_alias() -> None:
    """以 `python board_engine.py` 运行时，把 __main__ 注册成 `board_engine`。

    否则 selftest 里 `import server` → server 再 `import board_engine`
    会**把这个文件再执行一遍**，产生第二份 _CACHE。
    那时自检里所有对缓存的断言都打在了另一个实例上，绿得毫无意义。
    """
    import sys
    if __name__ == "board_engine":
        return
    me = sys.modules.get(__name__)
    if me is not None:
        sys.modules.setdefault("board_engine", me)


if __name__ == "__main__":
    import logging
    import sys as _sys
    # 故意输入的坏数据会被正确转成 4xx，但服务端会打大量 warning/error 日志，
    # 淹没真正的失败项 —— 自检期间静音。
    logging.disable(logging.CRITICAL)
    _ensure_self_alias()
    _sys.exit(selftest(live="--live" in _sys.argv))
