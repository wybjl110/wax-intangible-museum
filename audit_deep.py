# -*- coding: utf-8 -*-
"""
audit_deep.py —— 深度审查：几何/导出/一致性全链路校验

比verify_board_backend.py 更严格：
  · 用 trimesh 独立复核（不复用被测代码的判断逻辑）
  · GLB 与 STL 双格式交叉验证（同一参数须产出等价几何）
  · UV 正确性、材质可用性、法线一致性
  · 极端参数组合的矩阵遍历

运行：<venv>/Scripts/python.py audit_deep.py
"""
from __future__ import annotations

import io
import json
import os
import struct
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FAILED: list = []
ROUNDS = {"n": 0}


def ck(name: str, cond: bool, detail: str = "") -> None:
    print(("  [OK] " if cond else "  [FAIL] ") + name + (f" - {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def section(title: str) -> None:
    ROUNDS["n"] += 1
    print(f"\n{'=' * 54}\n第 {ROUNDS['n']} 轮 · {title}\n{'=' * 54}")


# ---------------------------------------------------------------- GLB 解析
def parse_glb(buf: bytes) -> dict:
    """独立实现 GLB 解析（不复用前端逻辑，避免同源错误）"""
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
        ct = ac["componentType"]
        fmt = {5126: "f", 5125: "I", 5123: "H"}[int(ct)]
        vals = struct.unpack_from(f"<{ac['count'] * ncomp}{fmt}", bn, base)
        dt = {5126: np.float32, 5125: np.uint32, 5123: np.uint16}[int(ct)]
        return np.array(vals, dtype=dt)

    return {
        "pos": read(prim["attributes"]["POSITION"]).reshape(-1, 3),
        "nrm": read(prim["attributes"]["NORMAL"]).reshape(-1, 3),
        "uv": read(prim["attributes"]["TEXCOORD_0"]).reshape(-1, 2),
        "idx": read(prim["indices"]).reshape(-1, 3),
        "js": js,
    }


def parse_stl(buf: bytes) -> dict:
    """独立实现二进制 STL 解析"""
    n = struct.unpack_from("<I", buf, 80)[0]
    assert len(buf) == 84 + n * 50, f"STL 长度不符 {len(buf)} vs {84 + n * 50}"
    arr = np.frombuffer(buf, dtype=np.uint8, offset=84).reshape(n, 50)
    f = np.frombuffer(arr[:, :48].tobytes(), dtype="<f4").reshape(n, 12)
    return {"normal": f[:, 0:3], "tri": f[:, 3:12].reshape(-1, 3, 3), "count": n}


def make_png(kind: str = "medallion", size: int = 180) -> bytes:
    from PIL import Image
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
    elif kind == "blank":
        pass
    elif kind == "full":
        img[:] = (240, 238, 232)
    b = io.BytesIO()
    Image.fromarray(img).save(b, "PNG")
    return b.getvalue()


# ================================================================ 轮次 1
def round1_integration(client) -> None:
    section("全链路集成（GLB 解析 + STL 交叉验证）")
    import trimesh

    for kind in ("medallion", "stripes", "blank", "full"):
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(make_png(kind)), "p.png"), "tolerance": "2",
                              "depth": "2.5", "presetKey": "round"},
                        content_type="multipart/form-data")
        if r.status_code != 200:
            ck(f"[{kind}] 建模成功", False, f"HTTP {r.status_code}")
            continue
        g = parse_glb(r.data)
        pos, nrm, uv, idx = g["pos"], g["nrm"], g["uv"], g["idx"]

        ck(f"[{kind}] GLB 解析成功", len(pos) > 0, f"{len(pos)}顶点 {len(idx)}面")
        ck(f"[{kind}] 无 NaN/Inf", bool(np.isfinite(pos).all() and np.isfinite(nrm).all()
                                  and np.isfinite(uv).all()))
        m = trimesh.Trimesh(vertices=pos, faces=idx, process=False)
        ck(f"[{kind}] watertight", m.is_watertight, f"euler={m.euler_number}")
        ck(f"[{kind}] 体积为正（法线朝外）", m.volume > 0, f"{m.volume:.1f} cm³")
        ck(f"[{kind}] UV 在 0~1", uv.min() >= -1e-4 and uv.max() <= 1.0001,
           f"u {uv[:,0].min():.2f}~{uv[:,0].max():.2f} v {uv[:,1].min():.2f}~{uv[:,1].max():.2f}")

        # 法线与绕序一致性
        fv = pos[idx]
        fn = np.cross(fv[:, 1] - fv[:, 0], fv[:, 2] - fv[:, 0])
        fn /= np.linalg.norm(fn, axis=1, keepdims=True) + 1e-12
        bad = int((np.sum(fn * nrm[idx].mean(axis=1), axis=1) < -0.3).sum())
        ck(f"[{kind}] 法线与绕序一致", bad == 0, f"异常面 {bad}")

        # GLB ↔ STL 交叉验证
        r2 = client.post("/api/carve/stl",
                         data={"image": (io.BytesIO(make_png(kind)), "p.png"), "tolerance": "2",
                               "depth": "2.5", "presetKey": "round"},
                         content_type="multipart/form-data")
        s = parse_stl(r2.data)
        ck(f"[{kind}] GLB/STL 面数一致", s["count"] == len(idx),
           f"{len(idx)} vs {s['count']}")
        # STL 单位应为 mm（GLB 为 cm）
        gmax = float(np.abs(pos[:, 0]).max()) * 10
        smax = float(np.abs(s["tri"][:, :, 0]).max())
        ck(f"[{kind}] STL 单位 mm（=GLB cm ×10）", abs(smax - gmax) < 0.5,
           f"{smax:.1f} vs {gmax:.1f}")


# ================================================================ 轮次 2
def round2_extremes(client) -> None:
    section("极端参数矩阵遍历")
    import trimesh
    from board_carver import CarveParams, validate_params

    sizes = [3.0, 12.0, 60.0]
    depths = [0.05, 0.3, 6.3]
    segs = [40, 120, 260]
    presets = ["flat", "round", "vee", "chisel", "gouge", "needle"]

    bad = []
    t0_total = 0.0
    for s in sizes:
        for d in depths:
            for sg in segs:
                pr = CarveParams.from_tolerance(0, board_w=s, board_d=s,
                                               thickness=1.8, depth=d / 10, segments=sg)
                ok, iss = validate_params(pr)
                if not ok:
                    bad.append(f"{s}cm/{d}mm/{sg}seg 拒绝:{iss[0][:24]}")
                    continue
                try:
                    import board_carver
                    import time
                    t0 = time.perf_counter()
                    g = board_carver.build_carve_geometry(make_height(sg), pr)
                    t0_total += time.perf_counter() - t0
                    V, F = g["vertices"], g["faces"]
                    if not np.isfinite(V).all():
                        bad.append(f"{s}cm/{d}mm/{sg}seg NaN")
                    m = trimesh.Trimesh(vertices=V, faces=F, process=False)
                    if not m.is_watertight:
                        bad.append(f"{s}cm/{d}mm/{sg}seg 不闭合")
                    if m.volume <= 0:
                        bad.append(f"{s}cm/{d}mm/{sg}seg 体积{m.volume:.1f}")
                except Exception as e:
                    bad.append(f"{s}cm/{d}mm/{sg}seg {type(e).__name__}")

    ck("全部组合通过（或被正确拒绝）", not bad,
       f"{len(sizes)*len(depths)*len(segs)} 组合，总耗时 {t0_total:.1f}s")
    for b in bad[:6]:
        print(f"       {b}")

    # 每种刻刀都要能跑通
    for k in presets:
        r = client.post("/api/carve/board",
                        data={"image": (io.BytesIO(make_png()), "p.png"), "presetKey": k,
                              "tolerance": "3", "depth": "2.0"},
                        content_type="multipart/form-data")
        closed = r.headers.get("X-Closed") == "1"
        ck(f"刻刀 {k} 可用", r.status_code == 200 and closed,
           f"槽深 {r.headers.get('X-Max-Carve')} cm")


def make_height(seg: int) -> np.ndarray:
    n = max(32, seg)
    yy, xx = np.mgrid[0:n, 0:n]
    return (np.hypot(xx - n / 2, yy - n / 2) < n * 0.25).astype(np.float32)


# ================================================================ 轮次 3
def round3_robustness(client) -> None:
    section("恶意输入与资源安全")
    import threading
    import time

    # 1. 各类坏图片
    from PIL import Image
    cases = []
    b = io.BytesIO(); Image.new("RGB", (1, 1)).save(b, "PNG"); cases.append(("1x1", b.getvalue()))
    b = io.BytesIO(); Image.new("RGBA", (80, 80)).save(b, "PNG"); cases.append(("RGBA", b.getvalue()))
    b = io.BytesIO(); Image.new("L", (80, 80)).save(b, "PNG"); cases.append(("灰度", b.getvalue()))
    b = io.BytesIO(); Image.new("I;16", (80, 80)).save(b, "PNG"); cases.append(("16bit", b.getvalue()))
    b = io.BytesIO(); Image.new("CMYK", (80, 80)).save(b, "JPEG"); cases.append(("CMYK", b.getvalue()))
    b = io.BytesIO(); Image.new("1", (80, 80)).save(b, "PNG"); cases.append(("二值", b.getvalue()))
    b = io.BytesIO(); Image.new("RGB", (3000, 1)).save(b, "PNG"); cases.append(("3000x1 极扁", b.getvalue()))
    b = io.BytesIO(); Image.new("RGB", (1, 3000)).save(b, "PNG"); cases.append(("1x3000 极窄", b.getvalue()))

    for name, payload in cases:
        try:
            r = client.post("/api/carve/board",
                            data={"image": (io.BytesIO(payload), "p.png")},
                            content_type="multipart/form-data")
            ok = r.status_code == 200 and r.data[:4] == b"glTF"
            ck(f"图片[{name}]", ok, f"HTTP {r.status_code}")
        except Exception as e:
            ck(f"图片[{name}]", False, f"{type(e).__name__}")

    # 2. 参数注入（尝试传字符串/负数/超长）
    evil = [
        ("负数深度", {"depth": "-5"}),
        ("超大深度", {"depth": "1e9"}),
        ("科学计数", {"depth": "1e-3"}),
        ("非数字", {"depth": "abc"}),
        ("负尺寸", {"boardW": "-10"}),
        ("超大尺寸", {"boardW": "1e6"}),
        ("负分段", {"tolerance": "-5"}),
        ("超长字符串", {"presetKey": "A" * 5000}),
    ]
    for name, form in evil:
        try:
            d = {"image": (io.BytesIO(make_png()), "p.png")}; d.update(form)
            r = client.post("/api/carve/board", data=d, content_type="multipart/form-data")
            ok = r.status_code in (200, 400, 413, 422)
            ck(f"注入[{name}]", ok, f"HTTP {r.status_code}")
        except Exception as e:
            ck(f"注入[{name}]", False, f"{type(e).__name__}")

    # 3. 并发混合负载
    errs: list = []
    lock = threading.Lock()

    def hit(k: int) -> None:
        # 混合负载：正常图 / 坏字节 / 空 body / 空白图
        payloads: list = [make_png(), b"bad-bytes", None, make_png("blank")]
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
    ck("混合负载无 5xx", not errs,
       f"6线程×4轮 耗时{time.perf_counter()-t0:.1f}s，错误 {len(errs)}")
    for e in errs[:3]:
        print(f"       {e}")

    # 4. 缓存正确性
    r1 = client.post("/api/carve/board",
                     data={"image": (io.BytesIO(make_png()), "p.png"), "tolerance": "2"},
                     content_type="multipart/form-data")
    r2 = client.post("/api/carve/board",
                     data={"image": (io.BytesIO(make_png()), "p.png"), "tolerance": "2"},
                     content_type="multipart/form-data")
    ck("缓存命中返回字节一致", r1.data == r2.data and r2.headers.get("X-Cache") == "hit")
    r3 = client.post("/api/carve/board",
                     data={"image": (io.BytesIO(make_png("stripes")), "p.png"), "tolerance": "2"},
                     content_type="multipart/form-data")
    ck("不同纹样不串味", r1.data != r3.data)


# ================================================================ 轮次 4
def round4_logic_adversary(client) -> None:
    section("逻辑缺陷对抗（针对算法隐含假设）")
    from carve_api import _pattern_height, image_to_height

    # ---- 4.1 极性判别（曾有严重缺陷）----
    # 旧实现按均值决定是否取反 → 「亮底暗纹」会得到"暗纹反而更低"的错误结果
    S = 120
    light_bg = np.full((S, S), 240, dtype=np.float32)
    light_bg[30:90, 30:90] = 30                      # 亮底 + 中心暗纹
    dark_bg = np.full((S, S), 60, dtype=np.float32)
    dark_bg[30:90, 30:90] = 235                      # 暗底 + 中心亮纹

    h_light, _ = _pattern_height(light_bg / 255.0)
    h_dark, _ = _pattern_height(dark_bg / 255.0)
    # 统一语义：暗处 H 高（要刻）、亮处 H 低（留白）
    ck("极性: 亮底暗纹 → 暗纹区H高", h_light[60, 60] > h_light[5, 5],
       f"暗纹H={h_light[60,60]:.2f} 底H={h_light[5,5]:.2f}")
    ck("极性: 暗底亮纹 → 亮纹区H低", h_dark[60, 60] < h_dark[5, 5],
       f"亮纹H={h_dark[60,60]:.2f} 底H={h_dark[5,5]:.2f}")

    # 同均值的两种图（旧判据会混淆）
    #a: 亮底(195) + 顶部30行暗条(60)
    a = np.full((S, S), 195, dtype=np.float32); a[:30] = 60
    # b: 暗底(60) + 顶部30行亮条(235)
    b = np.full((S, S), 60, dtype=np.float32); b[:30] = 235
    ha, _ = _pattern_height(a / 255.0)
    hb, _ = _pattern_height(b / 255.0)
    # 统一语义：暗处H高。a 的暗条(顶30行)应高于其亮底；b 的暗底应低于其亮条。
    ck("极性: 均值不可靠也能区分",
       ha[5, 5] > ha[100, 100] and hb[5, 5] < hb[100, 100],
       f"亮底图暗条H={ha[5,5]:.2f}>亮底H={ha[100,100]:.2f} / "
       f"暗底图暗底H={hb[5,5]:.2f}<亮条H={hb[100,100]:.2f}")

    # 随机图：H 应等于 gamma(1-gray)，无任何猜测分支
    rng = np.random.RandomState(7)
    r = rng.rand(S, S).astype(np.float32)
    hr, mode_r = _pattern_height(r)
    from carve_api import GAMMA_CARVE
    expect = np.power(np.clip(1.0 - r, 0, 1), GAMMA_CARVE)
    ck("极性: H = gamma(1-亮度)，无分支猜测",
       mode_r == "dark-carved" and np.allclose(hr, expect, atol=1e-5),
       f"gamma={GAMMA_CARVE}")

    # 退化输入：低对比度应被抑制为无纹样
    from carve_api import MIN_CONTRAST
    flat = np.full((S, S), 0.5, dtype=np.float32)
    hf_, mode_f = _pattern_height(flat)
    ck("退化: 纯色图被抑制", mode_f == "no-contrast" and hf_.max() < 1e-6,
       f"对比度0.00 < {MIN_CONTRAST}")
    weak = np.clip(0.5 + rng.normal(0, 0.01, (S, S)), 0, 1).astype(np.float32)
    hw, mode_w = _pattern_height(weak)
    ck("退化: 极低对比图被抑制", mode_w == "no-contrast" and hw.max() < 1e-6,
       f"对比度{weak.max()-weak.min():.3f} < {MIN_CONTRAST}")

    # 均匀中灰不应崩
    try:
        hg, _ = _pattern_height(np.full((S, S), 0.5, dtype=np.float32))
        ck("极性: 均匀中灰安全", np.isfinite(hg).all() and abs(hg.std()) < 1e-6)
    except Exception as e:
        ck("极性: 均匀中灰安全", False, type(e).__name__)

    # ---- 4.2 高度场病态输入 ----
    import trimesh
    from board_carver import CarveParams, build_carve_geometry, check_closed

    yy, xx = np.mgrid[0:64, 0:64]
    chess = (((xx + yy) % 2 == 0)).astype(np.float32)
    single = np.zeros((64, 64), dtype=np.float32); single[32, 32] = 1.0
    line = np.zeros((64, 64), dtype=np.float32); line[32, :] = 1.0
    pathological = [
        ("全1(全刻)", np.ones((64, 64), dtype=np.float32)),
        ("全0(不刻)", np.zeros((64, 64), dtype=np.float32)),
        ("棋盘格", chess),
        ("单像素点", single),
        ("单行条纹", line),
        ("随机噪声", rng.rand(64, 64).astype(np.float32)),
    ]
    for name, hf in pathological:
        try:
            g = build_carve_geometry(hf, CarveParams(depth=0.3, segments=60, bevel=0.12))
            V, F = g["vertices"], g["faces"]
            m = trimesh.Trimesh(vertices=V, faces=F, process=False)
            ok = (np.isfinite(V).all() and check_closed(V, F)["closed"]
                  and m.volume > 0)
            ck(f"病态高度场[{name}]", ok,
               f"闭合={check_closed(V,F)['closed']} 体积={m.volume:.1f}")
        except Exception as e:
            ck(f"病态高度场[{name}]", False, f"{type(e).__name__}: {str(e)[:40]}")

    # ---- 4.3 参数解析必须显式报错而非静默回落 ----
    evil = [
        ("尾随垃圾", "3.0abc"), ("中文数字", "三"), ("hex", "0x10"),
        ("超长数字", "9" * 300), ("Infinity", "Infinity"),
        ("NaN字符串", "NaN"), ("科学记数溢出", "1e400"),
    ]
    png = make_png()
    for name, val in evil:
        try:
            r = client.post("/api/carve/board",
                            data={"image": (io.BytesIO(png), "p.png"), "depth": val},
                            content_type="multipart/form-data")
            ok = r.status_code == 400
            j = r.get_json() if "json" in r.headers.get("Content-Type", "") else {}
            note = (j.get("issues") or [""])[0][:36]
            ck(f"参数拒绝[{name}]", ok, f"{r.status_code} {note}")
        except Exception as e:
            ck(f"参数拒绝[{name}]", False, type(e).__name__)

    # 合法边界值须被接受
    good = [("空值回落", "", 200), ("正常值", "3.5", 200),
            ("0(下限)", "0", 200), ("前导+", "+3.0", 200)]
    for name, val, want in good:
        d = {"image": (io.BytesIO(png), "p.png")}
        if val != "":
            d["depth"] = val
        r = client.post("/api/carve/board", data=d, content_type="multipart/form-data")
        ck(f"参数接受[{name}]", r.status_code == want, f"HTTP {r.status_code}")

    # ---- 4.4 缓存隔离 ----
    import carve_api
    from board_carver import CarveParams

    def mk(seed: int) -> bytes:
        from PIL import Image
        rng = np.random.RandomState(seed)
        img = np.full((80, 80, 3), (30, 45, 90), dtype=np.uint8)
        y2, x2 = np.mgrid[0:80, 0:80]
        img[np.hypot(x2 - 40, y2 - 40) < 12 + rng.randint(0, 8)] = (240, 238, 232)
        b = io.BytesIO(); Image.fromarray(img).save(b, "PNG")
        return b.getvalue()

    same_img = mk(1)
    g1, _, m1 = carve_api.carve(same_img, CarveParams(depth=0.2, segments=60))
    g2, _, m2 = carve_api.carve(same_img, CarveParams(depth=0.4, segments=60))
    ck("缓存: 同图不同深度不串味", g1 != g2 and abs(m1["maxCarve"] - m2["maxCarve"]) > 0.01,
       f"槽深 {m1['maxCarve']:.3f} vs {m2['maxCarve']:.3f}")
    g3, _, _ = carve_api.carve(mk(2), CarveParams(depth=0.2, segments=60))
    ck("缓存: 不同图不串味", g1 != g3)

    # 容量与内存
    for i in range(40):
        carve_api.carve(mk(i % 8), CarveParams(depth=0.1 + i * 0.01, segments=60))
    st = carve_api.cache_stats()
    ck("缓存: 容量受控", st["size"] <= st["max"], f"{st['size']}/{st['max']}")
    mem = sum(len(v[0]) + len(v[1]) for v in carve_api._CACHE.values()) / 1024 / 1024
    ck("缓存: 内存 < 40MB", mem < 40, f"{mem:.1f} MB")
    carve_api.clear_cache()


def main() -> int:
    import server
    client = server.app.test_client()
    round1_integration(client)
    round2_extremes(client)
    round3_robustness(client)
    round4_logic_adversary(client)

    print("\n" + "=" * 54)
    if FAILED:
        print(f"{len(FAILED)} 项失败:")
        for f in dict.fromkeys(FAILED):
            print("  - " + f)
        return 1
    print(f"三轮深度审查全部通过（{ROUNDS['n']} 轮）")
    return 0


if __name__ == "__main__":
    # 坏输入会被正确转成 4xx，但服务端日志会打印大量堆栈，掩盖真正的失败项
    import logging
    logging.disable(logging.CRITICAL)
    sys.exit(main())
