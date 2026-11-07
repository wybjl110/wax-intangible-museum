# -*- coding: utf-8 -*-
"""人像背板统一换色 v5 —— 径向轮廓法 + 角度平滑

思路（几何 + 颜色双重约束，缺一不可）：
  1) 用外圈环带 k-means 可靠地估计「背板主色」base（v4 已验证可靠）。
  2) 沿每条从圆心出发的射线由外向内扫描：找到**连续 N 个采样点都明显偏离 base** 的位置
     —— 那就是人像轮廓。之所以要求「连续」，是为了让发丝缝隙里露出的一点点背板
     不会把边界误判到外侧。
  3) 对逐角度得到的边界半径做中位数滤波（去发丝造成的离群值）→ 平滑轮廓。
  4) 轮廓之外 = 背板，按径向位置重绘为统一目标蓝渐变（保留明暗层次，只统一色相）。
     轮廓之内 = 原人像，一个像素都不动。
"""
import os
import numpy as np
from PIL import Image

SRC = {'shape20_png': '杨凡', 'shape22_png': '汪乔伦', 'shape23_png': '王宇'}
TARGET_DARK = np.array([0x1E, 0x51, 0x9C], np.float32)
TARGET_LIGHT = np.array([0x6E, 0xA3, 0xE0], np.float32)
RATIO = 0.803         # 照片圆半径 / alpha 外圆半径（实测白环内边界 d=249, R=310 -> 0.803）
DEV = 90              # 偏离背板色的判定阈值（3通道绝对差之和）
RUN = 4               # 需要连续偏离的采样点数
NA = 1440             # 角度采样数
SMOOTH = 41           # 角度中位数滤波窗口


def circle(a):
    alpha = a[..., 3]
    ys, xs = np.where(alpha > 10)
    cx, cy = float(xs.mean()), float(ys.mean())
    R = np.sqrt(((xs - cx) ** 2 + (ys - cy) ** 2)).max()
    return cx, cy, R * RATIO


def backplate_color(a, cx, cy, rmax):
    """外圈环带 k-means，取占比最大且最靠外缘的簇作为背板主色。"""
    h, w = a.shape[:2]
    rgb = a[..., :3].astype(np.float32)
    yy, xx = np.mgrid[0:h, 0:w]
    d = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    ring = (d < rmax) & (d > rmax * 0.82) & (a[..., 3] > 200)
    px = rgb[ring]
    np.random.seed(0)
    K = 4
    C = px[np.random.choice(len(px), K, replace=False)]
    for _ in range(30):
        lab = ((px[:, None, :] - C[None, :, :]) ** 2).sum(axis=2).argmin(axis=1)
        for k in range(K):
            if (lab == k).any():
                C[k] = px[lab == k].mean(axis=0)
    cnt = np.bincount(lab, minlength=K).astype(np.float64)
    ring_d = d[ring]
    best, bs = 0, -1.0
    for k in range(K):
        if cnt[k] < len(px) * 0.03:
            continue
        sc = cnt[k] / len(px) * 2.0 + float(ring_d[lab == k].mean()) / rmax
        if sc > bs:
            bs, best = sc, k
    return np.asarray(C[best]).ravel(), float(cnt[best] / len(px))


def median_filter_cyclic(v, w):
    n = len(v)
    half = w // 2
    out = np.empty(n)
    for i in range(n):
        idx = (np.arange(i - half, i + half + 1) % n)
        out[i] = np.median(v[idx])
    return out


def build(a):
    h, w = a.shape[:2]
    rgb = a[..., :3].astype(np.float32)
    cx, cy, rmax = circle(a)
    base, ratio = backplate_color(a, cx, cy, rmax)

    ang = np.linspace(0, 2 * np.pi, NA, endpoint=False)
    radii = np.arange(rmax, rmax * 0.05, -1.0)
    edges = np.full(NA, rmax)
    for i, th in enumerate(ang):
        xi = (cx + radii * np.cos(th)).astype(int)
        yi = (cy + radii * np.sin(th)).astype(int)
        ok = (xi >= 0) & (xi < w) & (yi >= 0) & (yi < h)
        if ok.sum() < 30:
            continue
        xi, yi, rr = xi[ok], yi[ok], radii[ok]
        cols = rgb[yi, xi]
        dev = np.abs(cols - base[None, :]).sum(axis=1)
        off = dev > DEV
        # 连续 RUN 个偏离才算进入人像
        run = 0
        hit = -1
        for k in range(len(off)):
            run = run + 1 if off[k] else 0
            if run >= RUN:
                hit = k - RUN + 1
                break
        if hit >= 0:
            edges[i] = rr[hit]

    # 角度中位数滤波：消除发丝造成的离群
    sm = median_filter_cyclic(edges, SMOOTH)
    # 再做一次轻度平滑，得到连续轮廓
    sm = median_filter_cyclic(sm, 15)
    sm = np.clip(sm, rmax * 0.10, rmax)

    # 生成掩膜：d > sm(angle) 的为背板
    yy, xx = np.mgrid[0:h, 0:w]
    d = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    th_of = np.arctan2(yy - cy, xx - cx) % (2 * np.pi)
    pos = (th_of / (2 * np.pi) * NA).astype(int) % NA
    boundary = sm[pos]
    # 只在照片圆内部换色：d > boundary（背板）且 d < rmax（不碰外圈装饰环）
    mask = (d > boundary) & (d < rmax)
    return mask, base, ratio, (cx, cy), rmax, edges, sm


def render(a, mask, cx, cy, rmax):
    h, w = a.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    d = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    r = np.clip(d / rmax, 0, 1)
    shade = np.clip(0.15 + 0.85 * r ** 1.6, 0, 1)
    newcol = TARGET_DARK[None, None, :] + (TARGET_LIGHT - TARGET_DARK)[None, None, :] * shade[..., None]
    out = a.copy()
    o = out[..., :3].astype(np.float32)
    o[mask] = newcol[mask]
    out[..., :3] = np.clip(o, 0, 255).astype(np.uint8)
    return out


def main():
    outdir = 'recolored5'
    os.makedirs(outdir, exist_ok=True)
    for f, name in SRC.items():
        a = np.asarray(Image.open(f).convert('RGBA')).copy()
        mask, base, ratio, c, rmax, raw, sm = build(a)
        out = render(a, mask, c[0], c[1], rmax)
        Image.fromarray(out, 'RGBA').save(os.path.join(outdir, f.replace('_png', '.png')))
        hexs = '#%02X%02X%02X' % (int(base[0]), int(base[1]), int(base[2]))
        print('%-14s %-8s 背板 %s  边界原始 med=%.0f  平滑后 med=%.0f min=%.0f max=%.0f  rmax=%.0f' % (
            f, name, hexs, float(np.median(raw)), float(np.median(sm)), float(sm.min()), float(sm.max()), rmax))

    order = ['shape20', 'shape22', 'shape23']
    canvas = Image.new('RGB', (600 * 3, 600), (255, 255, 255))
    for i, n in enumerate(order):
        im = Image.open(os.path.join(outdir, n + '.png')).convert('RGBA')
        b = Image.new('RGBA', im.size, (255, 255, 255, 255))
        b.alpha_composite(im)
        canvas.paste(b.convert('RGB'), (i * 600, 0))
    canvas.save('faces_recolored5.png')
    print('\n预览 faces_recolored5.png')


main()
