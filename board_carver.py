# -*- coding: utf-8 -*-
"""
board_carver.py —— 蜡染刻板建模核心（后端）

把用户选中的纹样图片转为「底板 + 阴刻纹样」的一体式三维刻板模型。

工艺原理
    蜡染刻板是**阴刻**：纹样处向下凹槽。凹槽不上蜡 → 布料染成靛蓝；
    凸起的未刻部分蘸蜡 → 保持白花。这与阳刻(凸起)恰好相反。

几何构成（单一闭合流形）
    1. 顶面 boardW×boardD，纹样处向下凹陷 -depth ×h
    2. 侧壁 顶面边界环 → 底面（四周留 margin，用 smoothstep 衰减到 0）
    3. 底面 扇形三角化（中心点 + 下缘环），复用下缘顶点

关键约束
    侧壁上缘与底面必须**复用相邻区域的边界顶点**。
    若新建同位置顶点，索引不同 → 拓扑断开 → STL 切片出现开放边、模型不可打印。
    本模块用统一的顶点区间分配（top / botRing / center）保证严格闭合。

单位约定
    输入纹样图为灰度图，输出长度单位 cm，与前端 print3d-studio.js 完全一致。
"""
from __future__ import annotations

import numpy as np

# 与前端保持一致
BOARD_THICKNESS = 1.8  # 木板厚度 cm

# ---- 工艺约束（可在建模型前校验，避免产出不可制造的几何）----
# 木刻/蜡染刻板由刀具下刻，槽底必然是尖V 形而非方槽
DEFAULT_TOOL_RADIUS = 0.8   # 刻刀刀尖半径 cm（≈φ1.6 圆刀）
MIN_WALL_RATIO = 0.35        # 槽底剩余壁厚 ≥ 板厚 ×此比例，否则底面被刻穿
MAX_SLOPE_DEG = 55.0         # 槽壁最大倾角，超出需支撑材料，FDM 不利

# 分段数档位（对应前端「简化度」0~4），值越大越精细
SEGMENTS_BY_TOLERANCE = [220, 190, 165, 135, 105]
# 各档位对应的高度场容差阈值（像素），与前端 TOLERANCE_PX 对齐
TOLERANCE_PX = [0.8, 1.4, 2.1, 3.2, 4.8]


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

    # ---- 制造可行性 ----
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
    """按刻刀几何修正槽形 —— 这是真实木刻/蜡染刻板的核心特征。

    刀具下刻出来的槽并非方槽，而是：
      · 槽底为刀尖半径决定的**圆弧**过渡
      · 窄处刻不深 —— 刀具开不进窄缝，深槽需要足够宽的入口

    两重修正：
      1. 圆弧 sqrt(1-hv²·k)  —— 槽底圆弧化，k 随刀头半径增大
      2. 可达性非线性      —— 窄纹（低 hv）显著变浅

    ★ 关键：可达性变换必须保持零值
    曾用 hv^0.35 提升"窄纹变浅"的效果，但它会把 hv=0.001 放大到 0.089 ——
    本该完全留白的区域被"抬"起来变成浅槽，表现为**纹样粘连**（实测粘连率 22%）。
    正确做法是只在 hv > 0 的区域做变换，并对低于阈值的区域直接归零：
        reach = (hv / hv_ref)^p· hv_ref,  当 hv > eps
              = 0,                        当 hv ≤ eps
    其中 eps 取「值得雕刻的最小深度比例」，低于此视为留白。
    """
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
    """按允许倾角钳制槽深，使槽壁自板面自然收斜。

    网格步长 cell = 每格实际长度（cm）。相邻格高差 Δh 对应倾角
        tan(θ) = Δh / cell
    要保证 θ ≤ max_slope_deg，即 Δh ≤ cell · tan(θ)。

    实现：各向同性限制器（isotropic limiter）。
    简单做法是沿 X/Y 各做一次前后向扫描再取min，
    但两遍扫描会互相干扰 —— 对角梯度下实测仍超限 2.7 倍。
    正确做法是迭代松弛：每轮取四个方向（前/后/左/右）约束的最小值，
    反复迭代直至收敛，得到真正各向同性的锥形限制。
    """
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
    #取max 让刻槽优先于倒角（刻槽处不受倒角影响），避免板角两侧叠加出过深坑。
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
        np.arange(n),# 前边 v=0（z 最大侧）
        (np.arange(1, n) * n + (n - 1)),        # 右边
        ((n - 1) * n + np.arange(n - 2, -1, -1)),  # 后边
        (np.arange(n - 2, 0, -1) * n),          # 左边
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
    boundary = int((counts == 1).sum())   # 开放边：只被 1 个三角形用
    nonmanifold = int((counts > 2).sum())  # 非流形边：被 3 个以上共用
    return {
        "closed": boundary == 0 and nonmanifold == 0,
        "boundaryEdges": boundary,
        "nonManifoldEdges": nonmanifold,
        "totalEdges": int(len(counts)),
    }