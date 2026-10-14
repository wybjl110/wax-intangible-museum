# -*- coding: utf-8 -*-
"""
carve_api.py —— 刻板建模 HTTP 接口

职责：接收纹样图 + 参数 → 调用 board_carver 计算闭合几何 → 返回 glTF/STL
前端（print3d-studio.js）负责渲染与交互，重计算在本侧完成。

接口
  POST /api/carve/board      表单:image(文件) + 参数 → 返回 GLB 二进制
  POST /api/carve/stl        同上 → 返回 STL 二进制（3D 打印用）
  GET  /api/carve/health     健康检查
"""
from __future__ import annotations

import io
import time
from collections import OrderedDict

import numpy as np
from PIL import Image

from board_carver import CarveParams, build_carve_geometry, check_closed, validate_params
from board_export import to_glb, to_stl_binary

# ---------------------------------------------------------------- 缓存
# 参数指纹+图像哈希 → (GLB, STL, 元信息)。拖动滑块时参数变化频繁，
# 命中缓存可省去重采样 + 建网格 + 导出（30240 面约需数十毫秒）。
_CACHE: "OrderedDict[str, tuple[bytes, bytes, dict]]" = OrderedDict()
_CACHE_MAX = 24
_cache_hits = 0
_cache_misses = 0


def _cache_get(key: str):
    global _cache_hits, _cache_misses
    if key in _CACHE:
        _CACHE.move_to_end(key)
        _cache_hits += 1
        return _CACHE[key]
    _cache_misses += 1
    return None


def _cache_put(key: str, value: tuple[bytes, dict]) -> None:
    _CACHE[key] = value
    _CACHE.move_to_end(key)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)


def cache_stats() -> dict:
    return {"size": len(_CACHE), "max": _CACHE_MAX,
            "hits": _cache_hits, "misses": _cache_misses}


def clear_cache() -> None:
    _CACHE.clear()


# ---------------------------------------------------------------- 图→高度场
def image_to_height(image: bytes, max_side: int = 1024) -> np.ndarray:
    """上传的纹样图 → 归一化灰度高度场（0~1，白=高=凸起）。

    纹样图来自纹样原图，通常蓝底白花；白色区域是要留白（未刻）的部分，
    暗色是要染靛蓝的凹槽。故取反：白 → 低（不刻），暗 → 高（刻得深）。
    """
    im = Image.open(io.BytesIO(image)).convert("L")
    #限制最大边，控制服务端计算量
    if max(im.size) > max_side:
        scale = max_side / max(im.size)
        im = im.resize((max(1, int(im.width * scale)),
                        max(1, int(im.height * scale))), Image.BILINEAR)
    arr = np.asarray(im, dtype=np.float32) / 255.0
    # 自动判别极性：
    # 若图像整体偏暗（典型靛蓝底照片），取反让白花=不刻
    if arr.mean() < 0.55:
        arr = 1.0 - arr
    return np.clip(arr, 0.0, 1.0)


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


# ---------------------------------------------------------------- Flask 蓝图
def register(app):
    """把刻板接口注册到 Flask app。"""
    from flask import request, jsonify, Response

    @app.route("/api/carve/health")
    def carve_health():
        return jsonify({"ok": True, "cache": cache_stats()})

    @app.route("/api/carve/board", methods=["POST"])
    def carve_board():
        return _handle(request, Response, jsonify, as_stl=False)

    @app.route("/api/carve/stl", methods=["POST"])
    def carve_stl():
        return _handle(request, Response, jsonify, as_stl=True)

    def _handle(req, Response, jsonify, as_stl: bool):
        t0 = time.perf_counter()
        file = req.files.get("image")
        if file is None:
            return jsonify({"error": "缺少 image 文件"}), 400
        data = file.read()
        if not data:
            return jsonify({"error": "image 为空"}), 400

        def num(name, default, cast=float):
            raw = req.form.get(name)
            if raw is None or raw == "":
                return default
            try:
                return cast(raw)
            except (TypeError, ValueError):
                return default

        try:
            tol = int(num("tolerance", 2, int))
        except Exception:
            tol = 2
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

        glb, stl, meta = carve(data, params)
        if glb is None:
            # 制造可行性不通过 → 422，前端据此提示而非默默给出坏模型
            return jsonify(meta), 422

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

        if as_stl:
            headers["Content-Disposition"] = (
                'attachment; filename="carved_board.stl"')
            return Response(stl, mimetype="model/stl", headers=headers)

        headers["Content-Disposition"] = 'inline; filename="carved_board.glb"'
        return Response(glb, mimetype="model/gltf-binary", headers=headers)

    return app