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

# 分段数档位（对应前端「简化度」0~4），值越大越精细
SEGMENTS_BY_TOLERANCE = [220, 190, 165, 135, 105]
# 各档位对应的高度场容差阈值（像素），与前端 TOLERANCE_PX 对齐
TOLERANCE_PX = [0.8, 1.4, 2.1, 3.2, 4.8]


class CarveParams:
    """一次刻板请求的参数集合。"""

    __slots__ = ("board_w", "board_d", "thickness", "depth", "layers", "segments", "margin")

    def __init__(self, board_w=15.0, board_d=15.0, thickness=BOARD_THICKNESS,
                 depth=0.25, layers=3, segments=165, margin=0.075):
        self.board_w = float(board_w)
        self.board_d = float(board_d)
        self.thickness = float(thickness)
        self.depth = float(depth)
        self.layers = int(layers)
        self.segments = int(segments)
        self.margin = float(margin)

    @property
    def layer_mix(self) -> float:
        """层次混合系数，与前端 (layers-1)/4 一致。"""
        return (self.layers - 1) / 4.0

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
                      self.depth, self.layers, self.segments, self.margin)
        )

    def to_dict(self) -> dict:
        return {
            "boardW": self.board_w, "boardD": self.board_d,
            "thickness": self.thickness, "depth": self.depth,
            "layers": self.layers, "segments": self.segments,
            "margin": self.margin, "layerMix": self.layer_mix,
        }


def resample_height_field(height: np.ndarray, seg: int) -> np.ndarray:
    """把原始灰度高度场重采样到 (seg+1) × (seg+1)。

    采用最近邻（与前端 Math.floor(y * h / seg) 完全一致），
    保证前后端几何逐顶点相同，便于交叉验证。
    """
    h, w = height.shape
    ys = np.minimum(h - 1, (np.arange(seg + 1) * h // seg))
    xs = np.minimum(w - 1, (np.arange(seg + 1) * w // seg))
    return height[np.ix_(ys, xs)].astype(np.float32)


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
    # PlaneGeometry 的 y 分量是 1 - v（v=1 在 -Z 端），这里直接构造等价网格
    us = (np.arange(n) / seg).astype(np.float32)
    xs = (us - 0.5) * bw                       # -w/2 .. +w/2
    zs = (0.5 - us) * bd                       # +d/2 .. -d/2（与 PlaneGeometry 一致）
    gx, gz = np.meshgrid(xs, zs)               # (n, n)
    gu, gv = np.meshgrid(us, us)               # 用于查衰减

    # 采样高度场（hs 的行索引对应 v 从1→0，需翻转以对齐 z 从 -d/2 起）
    hv = hs[::-1, :]

    # 边缘衰减：距板边越近凹陷越浅，边界回到 y=0 与侧壁无缝衔接
    ex = np.minimum(gu, 1.0 - gu) / margin
    ez = np.minimum(gv, 1.0 - gv) / margin
    edge = np.clip(np.minimum(ex, ez), 0.0, 1.0)
    falloff = edge * edge * (3.0 - 2.0 * edge)   # smoothstep，一阶导为 0

    # 阴刻：向下凹陷；层次混合让深浅错落更自然
    carve = hv * depth * (1.0 - layer_mix + hv * layer_mix) * falloff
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
    bot_ring_uv = np.stack(
        [np.arange(R) / R, np.zeros(R)], axis=1
    ).astype(np.float32)

    # ---- 底面中心点 ----
    center_vert = np.array([[0.0, -th, 0.0]], dtype=np.float32)
    center_uv = np.array([[0.5, 0.5]], dtype=np.float32)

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

    meta = {
        "segments": seg,
        "boardW": bw,
        "boardD": bd,
        "thickness": th,
        "reliefDepth": depth,
        "margin": margin,
        "maxCarve": float(-top_y.min()),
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