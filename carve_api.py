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
from carve_presets import get_preset, list_presets

# ---------------------------------------------------------------- 上传限制
# 前端已在浏览器内把图压到最长边420px 再上传（imageToCanvas），
# 实际到达后端的通常 < 1MB。上限按"直传原图"的场景兜底。
#
# 依据：项目内真实纹样素材（frontend/public/database/batik-pattern）
# 实测 64 张中有 6 张是 20~25MB 的 4080x3072 原图，
# 若接口被直连调用（如脚本、外部集成）会超限。故上限取 32MB，
# 兼顾「拒掉异常巨物」与「接受真实原图」两端。
MAX_UPLOAD_BYTES = 32 * 1024 * 1024
# Flask 全局请求体上限（防止超大 body 占内存）
MAX_CONTENT_LENGTH = MAX_UPLOAD_BYTES + 64 * 1024

# ---- 退化输入防护阈值 ----
# 灰度动态范围下限：低于此值判定为"无有效纹样"（纯色图/曝光失败废片）
MIN_CONTRAST = 0.12
# 中间灰抑制曲线指数：>1 压暗中间调、拉开明暗两端
GAMMA_CARVE = 1.35

# ---------------------------------------------------------------- 缓存
# 参数指纹+图像哈希 → (GLB, STL, 元信息)。拖动滑块时参数变化频繁，
# 命中缓存可省去重采样 + 建网格 + 导出（3万面约需数十毫秒）。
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
        t0 = time.perf_counter()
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
            #长度异常（超长数字串等）在解析前拦下，避免无谓的 float 转换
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

    return app