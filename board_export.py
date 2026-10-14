# -*- coding: utf-8 -*-
"""
board_export.py —— 刻板模型导出（glTF 2.0 / STL 二进制）

glTF 供前端 Three.js 直接加载渲染（含法线/UV，材质由前端指定木纹）；
STL 供用户下载后直接 3D 打印。
"""
from __future__ import annotations

import io
import json
import struct
import numpy as np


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
    out.write(struct.pack("<III", 0x46546C67, 2, total))   # 'glTF'
    out.write(struct.pack("<II", len(json_bytes), 0x4E4F534A))  # 'JSON'
    out.write(json_bytes)
    out.write(struct.pack("<II", len(bin_data), 0x004E4942))     # 'BIN'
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