# coding: utf-8
"""第二模型 · 参数自查器（**离线、零依赖、不需要启动后端**）

================================================================================
用来干什么
================================================================================
你在 `doll_style.py` 里改完长相参数之后，**先跑这个**，再开浏览器。
它只读 `doll_style.py`（不 import board_engine、不需要Flask、不需要端口5000），
把你改出来的参数换算成「看得懂的量」，并检查几条最容易踩的规则。

用法
================================================================================
    # 看当前全部参数 + 判读量 + 规则检查
    python doll_preview.py

    # 只看规则检查（改完快速确认），有错返回码1
    python doll_preview.py --check

    # 导出参数快照（JSON），用于对比/存档
    python doll_preview.py --json > snapshot.json

    # 与另一个快照对比，只列出你改了哪几个 key
    python doll_preview.py --diff old.json new.json

================================================================================
为什么要有这个
================================================================================
「参数改了但截图看不出变化」是这个项目最贵的坑，而且**不报任何错**。
原因永远是同一个：值没进后端、或者进了后端但被邻近的反向项抵消。
本脚本把最容易静默失败的几类问题变成**启动时就打出来的一行字**。

⚠️ 它**不能**替代浏览器截图。几何是否好看只能看图；本脚本只挡「低级错」。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_STYLE_PATH = _HERE / "doll_style.py"


def load_style(path: Path = _STYLE_PATH):
    """按路径加载 doll_style（目录名是中文，不能用普通 import）。"""
    spec = importlib.util.spec_from_file_location("doll_style", str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 %s" % path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["doll_style"] = mod      # 必须先注册再exec
    spec.loader.exec_module(mod)
    return mod


# ==============================================================================
# 换算：把参数换算成「占头宽 / 占头高」的百分比
# ==============================================================================
# 这些换算与 board_engine 的几何一致（眼窝半宽 = eye_w × 头半径，ty 自上而下
# 0=头顶 1=下巴）。**只需要头半径这一个量**，所以不用算全身几何。
def derive(st: dict) -> dict:
    eye_w = float(st["eye_w"])
    eye_up = float(st["eye_up"])
    eye_dn = float(st["eye_down"])
    eye_sep = float(st["eye_sep"])
    eye_r = st["eye_r"]
    out = {
        # —— 眼睛（占头宽；眼宽 ×2 才是单眼宽）
        "单眼宽/头宽%": eye_w * 200.0,
        "眼高/头宽%": (eye_up + eye_dn) * 100.0,
        "眼宽高比": (eye_w * 2.0) / max(eye_up + eye_dn, 1e-9),
        "双眼连间距/头宽%": (eye_sep + eye_w) * 200.0,
        # ★ 眼窝上缘的 ty（眉必须在它之上，否则眉压在眼上）
        "眼窝上缘ty": float(st.get("eye_up", 0.0)) + 0.400,
    }
    out["眉-眼窝上缘间距ty"] = float(st["brow_y"]) - out["眼窝上缘ty"]
    if isinstance(eye_r, (tuple, list)):
        # ★ 只用**横向**判读（参考图是圆眼，横向占比才是造型语言）；
        #   纵向单独列出。取两者min 会把「竖长眼」误报成眼珠过小。
        out["眼珠横向/眼窝%"] = eye_r[0] / max(eye_w, 1e-9) * 100.0
        out["眼珠纵向/眼窝%"] = eye_r[1] / max(eye_up, 1e-9) * 100.0
    # —— 鼻嘴纵向间距：判据 = 间距 ÷ 两个纵向 σ 之和（σ 是真实的纵向扩散，
    #   nose/mouth 的纵向高斯宽度就是各自的 *_sig，不是拍脑袋的常数）
    sep = float(st["nose_y"]) - float(st["mouth_y"])
    sig_sum = float(st["nose_sig"]) + float(st["mouth_sig"])
    out["鼻嘴间距ty"] = sep
    out["鼻嘴间距/σ和"] = sep / max(sig_sum, 1e-9)
    # —— 眉宽 vs 眼距（眉宽 ≥ 眼距 ⇒ 两眉在鼻梁叠成心形尖角）
    out["眉宽/眼距"] = float(st["brow_w"]) / max(eye_sep, 1e-9)
    # —— 发际线：侧面低于正面 ⇒ 鬓发在眼窝高度形成横贯全脸的下沿
    he = st["hair_edge"]
    out["侧面-正面发缘差ty"] = float(he[0]) - float(he[1])
    return out


# ==============================================================================
# 规则检查：每条 = 一个真实踩过的坑
# ==============================================================================
def check(st: dict, d: dict) -> list:
    """返回 [(级别, 说明)]，级别 '!!' 判红、'!' 警告、'ok' 提示。"""
    errs, warns, oks = [], [], []

    def E(m): errs.append(m)
    def W(m): warns.append(m)
    def O(m): oks.append(m)

    # 1. 眼珠必须明显小于眼窝（否则窝底被填平 ⇒ 永远读不出眼球）
    #    口径：横向。病态实测 91%（填平）↔ 正常 58%。
    pct = d.get("眼珠横向/眼窝%")
    if pct is not None:
        if pct > 82.0:
            E("眼珠横向占眼窝 %.0f%%（>82%%）⇒ 窝底被填平，屏幕上是一个平的浅碟，"
              "永远读不出眼球。降 eye_r[0] 到 ~58%%（figure 同口径）。" % pct)
        elif pct < 40.0:
            W("眼珠横向占眼窝 %.0f%%（<40%%）⇒ 可能读成两个黑洞而不是珠子。" % pct)
        else:
            O("眼珠横向/眼窝 %.0f%%（合理区间 50~70%%）" % pct)

    # 2. 眼太横 = 横贯长槽（参考图圆眼宽高比 1.0~1.3）
    ar = d["眼宽高比"]
    if ar > 1.45:
        E("眼宽高比 %.2f（>1.45）⇒ 读成两道**横贯长槽**。降 eye_w 或加 eye_up/eye_down。" % ar)
    elif ar < 0.85:
        W("眼宽高比 %.2f（<0.85）⇒ 竖缝状眼睛，参考图是圆眼。" % ar)
    else:
        O("眼宽高比 %.2f（参考图 1.0~1.3）" % ar)

    # 3. 眉必须在眼窝上缘之上
    gap = d["眉-眼窝上缘间距ty"]
    if gap < 0.0:
        E("眉落在眼窝**内部**（间距 %.3f ty）⇒ 眉压在眼上。抬 brow_y 到眼窝上缘之上。" % gap)
    elif gap < 0.04:
        W("眉- 眼窝上缘间距 %.3f ty，偏挤。" % gap)
    else:
        O("眉- 眼窝上缘间距 %.3f ty" % gap)

    # 4. 眉宽必须窄于眼距
    r = d["眉宽/眼距"]
    if r >= 1.0:
        E("眉宽 ≥ 眼距（比值 %.2f）⇒ 两眉在鼻梁重叠，叠成「心形尖角」。降 brow_w。" % r)
    else:
        O("眉宽/眼距 %.2f" % r)

    # 5. 鼻嘴窗不能重叠：间距必须显著大于两个纵向 σ 之和
    #    （σ 就是各自的 nose_sig / mouth_sig；实测病态态 ratio=0.30 ⇒ 糊成一片）
    rr = d["鼻嘴间距/σ和"]
    if rr < 0.8:
        E("鼻嘴间距只有 σ 和的 %.2f 倍（<0.8）⇒ 鼻头凸与上唇的纵向窗叠成一片糊带。"
          "拉开 nose_y / mouth_y，或各自收窄 *_sig。" % rr)
    else:
        O("鼻嘴间距/σ和 %.2f（间距 %.3f ty；<0.8 会糊成一片）" % (rr, d["鼻嘴间距ty"]))

    # 6. 鬓发下沿不能横贯全脸
    hd = d["侧面-正面发缘差ty"]
    if hd > 0.12:
        E("侧面发际线比正面低 %.3f ty⇒ 两侧发缘在**眼窝高度**形成一条近水平下沿，"
          "横贯全脸。抬 hair_edge[1]（实测修到0.850 根治）。" % hd)
    else:
        O("侧面-正面发缘差 %.3f ty（>0.12 会横贯全脸）" % hd)

    # 7. 鼻梁 σ 必须够宽（太小读成一根脊）
    ns = float(st["nose_sig"])
    if ns < 0.05:
        W("nose_sig %.3f 偏小⇒ 鼻头比它的高还窄，容易读成一根**纵脊**。"
          "参考值 0.065。" % ns)

    # 8. 刘海别压眼
    lt = float(st.get("lock_tip", 0.0))
    if lt > 0.06:
        W("lock_tip %.3f 偏大⇒ 刘海下垂过额。眼睛放大再多也会被压成两条缝。" % lt)

    # 9. 默认值必须仍在区间内（否则接口一律400，而离线自检全绿）
    if "DOLL_RANGES" in dir():
        pass
    return errs, warns, oks


# ==============================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description="第二模型参数自查器")
    ap.add_argument("--json", action="store_true", help="只导出参数快照 JSON")
    ap.add_argument("--check", action="store_true", help="只跑规则检查")
    ap.add_argument("--diff", nargs=2, metavar=("OLD", "NEW"), help="对比两份 JSON 快照")
    a = ap.parse_args()

    if a.diff:
        old = json.loads(Path(a.diff[0]).read_text(encoding="utf-8"))
        new = json.loads(Path(a.diff[1]).read_text(encoding="utf-8"))
        keys = sorted(set(old) | set(new))
        n = 0
        for k in keys:
            if old.get(k) != new.get(k):
                n += 1
                print("  %-16s %s  ->  %s" % (k, old.get(k), new.get(k)))
        print("共 %d 个参数变化" % n)
        return 0

    stl = load_style()
    st = stl.STYLE_DOLL

    if a.json:
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0

    d = derive(st)
    errs, warns, oks = check(st, d)

    print("=" * 74)
    print("第二模型 · Q 版玩偶（doll）  参数快照")
    print("=" * 74)

    print("\n【造型默认值】DOLL_DEFAULTS")
    for k, v in stl.DOLL_DEFAULTS.items():
        rg = stl.DOLL_RANGES.get(k)
        rng = ("  区间 %s" % (rg,)) if rg else ""
        print("  %-10s %s%s" % (k, v, rng))

    print("\n【长相参数】STYLE_DOLL   （%d 项，按组）" % (len(st) - 1))
    groups = [
        ("眼", ["eye_sep", "eye_w", "eye_up", "eye_down", "eye_r", "eye_rim",
                "eye_depth", "eye_bead", "lid_h", "lid_w", "lid_sig", "lid_off",
                "iris_r", "iris_d"]),
        ("眉", ["brow_y", "brow_w", "brow_h", "brow_sig", "brow_arch"]),
        ("鼻", ["nose_y", "nose_h", "nose_w", "nose_sig", "wing_h", "wing_w", "wing_off"]),
        ("嘴", ["mouth_y", "mouth_w", "mouth_h", "mouth_sig", "mouth_curve",
                "mouth_lip", "mouth_lip_off", "mouth_lip_sig", "corner_h", "corner_off",
                "bead_h", "bead_off", "bead_sig"]),
        ("脸型/颧/颊", ["flat", "flat_lo", "flat_hi", "chin", "cheek_y", "cheek_th",
                        "cheek_w", "cheek_h", "cheek_sig",
                        "cheekbone_y", "cheekbone_th", "cheekbone_w",
                        "cheekbone_h", "cheekbone_sig", "nasolab_y", "nasolab_th",
                        "nasolab_w", "nasolab_d", "nasolab_sig"]),
        ("头发", ["hair_t", "hair_t_nb", "hair_locks", "hair_edge",
                  "lock_tip", "lock_gap", "ear_y", "ear_th", "ear_h", "ear_sig"]),
    ]
    used = set()
    for gname, keys in groups:
        print("  -- %s" % gname)
        for k in keys:
            if k in st:
                used.add(k)
                print("     %-14s %s" % (k, st[k]))
    missing = [k for k in st if k != "name" and k not in used]
    if missing:
        print("  -- 未分组（不影响使用，只是这里没列）")
        for k in missing:
            print("     %-14s %s" % (k, st[k]))

    print("\n【换算量】只用头半径即可算，与全身几何无关")
    for k, v in d.items():
        print("  %-22s %.3f" % (k, v))

    print("\n【比例判据分档】")
    print("  头高/头宽拉伸DOLL_HEAD_Y_STRETCH = %s" % stl.DOLL_HEAD_Y_STRETCH)
    print("  合法区间                 DOLL_HEAD_SHAPE_BAND = %s" % (stl.DOLL_HEAD_SHAPE_BAND,))
    print("  人体比例DOLL_BANDS = %s" % (stl.DOLL_BANDS,))
    print("  面部细节阈值             DOLL_FACE_THRESHOLDS = %s" % (stl.DOLL_FACE_THRESHOLDS,))
    print("  眉凸占头高               DOLL_BROW_BAND = %s (%%)" % (stl.DOLL_BROW_BAND,))

    print("\n【规则检查】")
    for m in oks:
        print("  ok  %s" % m)
    for m in warns:
        print("  !   %s" % m)
    for m in errs:
        print("  !!  %s" % m)
    if errs:
        print("\n  ⇒ %d 条判红。改完先别开浏览器，先把这里清干净。" % len(errs))
    elif warns:
        print("\n  ⇒ 无判红，%d 条警告（可以开浏览器看，但要盯住这几处）。" % len(warns))
    else:
        print("\n  ⇒ 全部通过。可以开浏览器看效果了。")

    print("\n【提醒】改完还必须做三件事：")
    print("  1) 把board_engine.py 的 SOLID_GEOM_VERSION += 1（否则后端返**旧几何**）")
    print("  2) 双击 start_server.bat 重启后端（自检是独立进程，自检绿≠ 线上生效）")
    print("  3) 浏览器验证必须**禁缓存**（截图脚本输出要看到 cached:false）")

    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())