# -*- coding: utf-8 -*-
"""标定回写：对比 PDF 原页与 PPT 导出图的文字墨迹位置，算出每个 (字体,字号) 的垂直微调量。

原理：
  ref 文字墨迹 = PDF带文字渲染 - PDF无文字渲染
  ppt 文字墨迹 = PPT导出图   - PPT图层拼回的无文字底图
  对每个文字块，在两者中分别求墨迹 bbox，比较 dy，取该 (字体,字号) 的中位数。
"""
import os
import json
import numpy as np
from PIL import Image
import pymupdf

WORK = r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\v5'
PDF = r'D:\ppt\素染新章国创8.28.pdf'
EXPORT = r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\ppt_verify5\v4.png'

REGIONS = [('layer_top', (0, 0, 960, 70)), ('layer_left', (0, 70, 462, 455)),
           ('layer_card1', (462, 70, 714, 268)), ('layer_card2', (714, 70, 960, 268)),
           ('layer_card3', (462, 268, 714, 452)), ('layer_card4', (714, 268, 960, 452)),
           ('layer_bottom', (0, 452, 960, 540))]

# --- PDF 无文字底图 ---
d2 = pymupdf.open(PDF)
pg2 = d2[21]
for b in pg2.get_text('dict')['blocks']:
    if b['type'] != 0:
        continue
    for l in b['lines']:
        pg2.add_redact_annot(pymupdf.Rect(l['bbox']), fill=None)
pg2.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
pg2.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False).save(os.path.join(WORK, 'pdf_base.png'))

# --- PPT 无文字底图（把图层拼回） ---
canvas = np.zeros((1080, 1920, 3), dtype=np.uint8)
for nm, (x0, y0, x1, y1) in REGIONS:
    im = Image.open(os.path.join(WORK, nm + '.png')).convert('RGB')
    im = im.resize((int((x1 - x0) * 2), int((y1 - y0) * 2)), Image.LANCZOS)
    canvas[int(y0 * 2):int(y1 * 2), int(x0 * 2):int(x1 * 2)] = np.asarray(im)

doc = pymupdf.open(PDF)
doc[21].get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False).save(os.path.join(WORK, 'pdf_full.png'))

ref = np.asarray(Image.open(os.path.join(WORK, 'pdf_full.png')).convert('RGB')).astype(int)
out = np.asarray(Image.open(EXPORT).convert('RGB')).astype(int)
pb = np.asarray(Image.open(os.path.join(WORK, 'pdf_base.png')).convert('RGB')).astype(int)
cb = canvas.astype(int)


def mask(a, b):
    return (np.abs(a - b).sum(axis=2) > 40)


refm = mask(ref, pb)
outm = mask(out, cb)


def inkbox(m, x0, y0, x1, y1):
    sub = m[y0:y1, x0:x1]
    ys, xs = np.where(sub)
    if len(xs) == 0:
        return None
    return (x0 + xs.min(), y0 + ys.min(), x0 + xs.max(), y0 + ys.max())


chunks = json.load(open(os.path.join(WORK, 'chunks.json'), encoding='utf-8'))
stats = {}
rows = []
for i, c in enumerate(chunks):
    x0, y0, x1, y1 = [int(v * 2) for v in c['bbox']]
    X0, Y0, X1, Y1 = max(0, x0 - 6), max(0, y0 - 6), min(1920, x1 + 6), min(1080, y1 + 6)
    r = inkbox(refm, X0, Y0, X1, Y1)
    o = inkbox(outm, X0, Y0, X1, Y1)
    if not r or not o:
        continue
    key = '%s|%.1f' % (c['font'], c['size'])
    d = (o[0] - r[0], o[1] - r[1], o[2] - r[2], o[3] - r[3])
    stats.setdefault(key, []).append(d)
    rows.append((i, key, c['text'][:14], d))

# --- 计算修正量：PPT 文字需要下移 -dy（2x 像素 -> EMU） ---
# 1 px @1920 宽 = 12192000/1920 EMU = 6350 EMU
EMU_PER_PX = 12192000 / 1920.0
corr = {}
print('%-22s %-4s %8s %8s %8s' % ('key', 'n', 'dx0', 'dy0', 'dx1'))
for key in sorted(stats):
    arr = np.array(stats[key])
    dx0 = float(np.median(arr[:, 0]))
    dy0 = float(np.median(arr[:, 1]))
    dx1 = float(np.median(arr[:, 2]))
    # 目标：PPT 墨迹顶部与 PDF 对齐 -> 需要下移 -dy0 像素
    emu = int(round(-dy0 * EMU_PER_PX))
    corr[key] = emu
    print('%-22s %-4d %+8.1f %+8.1f %+8.1f   -> 修正 %+d EMU (%.2f pt)' % (
        key, len(arr), dx0, dy0, dx1, emu, emu / 12700.0))

json.dump(corr, open(os.path.join(WORK, 'corrections.json'), 'w'), ensure_ascii=False, indent=1)
print('\n已写入 corrections.json')
