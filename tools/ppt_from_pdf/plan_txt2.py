# -*- coding: utf-8 -*-
"""对含PDF文字的64张：检查该 shape 区域内是否有 PPT 文本框覆盖文字。
若 PPT 文本框已覆盖 PDF 文字位置 -> 说明 PPT 里文字是独立可编辑层，
   则用「擦除PDF文字后的300dpi裁剪」替换是安全的（文字会由文本框重新提供）。
若 PPT 里该区域没有对应文本框（PDF文字是烤进图的）-> 直接替换会丢字，跳过。
"""
import sys, io, os, json
import numpy as np
import pymupdf
from pptx import Presentation
from pptx.oxml.ns import qn
from PIL import Image
sys.stdout.reconfigure(encoding='utf-8')

PDF = 'src.pdf'
DPI = 300
SCALE = DPI / 72.0
doc = pymupdf.open(PDF)
prs = Presentation(r'D:\ppt\素染新章.pptx')

plan = json.load(open('crop_plan.json', encoding='utf-8'))
bad = [r for r in plan if r['txt_ratio'] >= 0.02]

# 缓存：每页的 PPT 文本框掩膜 + PDF 文字掩膜
cache = {}

def ppt_text_mask(si):
    """PPT 该页所有文本框的并集掩膜（白=有文字），坐标系 300dpi PDF 像素。"""
    key = ('ppt', si)
    if key in cache: return cache[key]
    sl = prs.slides[si - 1]
    BW = int(960 * SCALE); BH = int(540 * SCALE)
    m = np.zeros((BH, BW), np.float32)
    for sh in sl.shapes:
        if not sh.has_text_frame: continue
        if not sh.text_frame.text.strip(): continue
        x0 = sh.left / 12700.0 * SCALE
        y0 = sh.top / 12700.0 * SCALE
        x1 = (sh.left + sh.width) / 12700.0 * SCALE
        y1 = (sh.top + sh.height) / 12700.0 * SCALE
        a = max(0, int(y0)); b = max(0, int(x0))
        c = min(BH, int(y1)); d = min(BW, int(x1))
        if c > a and d > b:
            m[a:c, b:d] = 1.0
    cache[key] = m
    return m

def pdf_text_mask(si):
    key = ('pdf', si)
    if key in cache: return cache[key]
    doc2 = pymupdf.open(PDF)
    pg = doc2[si - 1]
    for w in pg.get_text('words'):
        pg.draw_rect(pymupdf.Rect(w[:4]), color=None, fill=(1, 0, 0))
    pix = pg.get_pixmap(dpi=DPI)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
    doc2.close()
    red = (a[:, :, 0].astype(np.int16) > 200) & (a[:, :, 1].astype(np.int16) < 90) & (a[:, :, 2].astype(np.int16) < 90)
    cache[key] = red.astype(np.float32)
    return cache[key]

safe, risky, skip = [], [], []
for r in bad:
    si = r['page']
    sl = prs.slides[si - 1]
    sh = [s for s in sl.shapes if s.shape_id == r['shape_id']]
    if not sh:
        skip.append(r); continue
    sh = sh[0]
    px0 = max(0, int(sh.left / 12700.0 * SCALE))
    py0 = max(0, int(sh.top / 12700.0 * SCALE))
    px1 = min(int(960 * SCALE), int((sh.left + sh.width) / 12700.0 * SCALE))
    py1 = min(int(540 * SCALE), int((sh.top + sh.height) / 12700.0 * SCALE))
    pm = pdf_text_mask(si)[py0:py1, px0:px1]
    tm = ppt_text_mask(si)[py0:py1, px0:px1]
    if pm.size == 0:
        skip.append(r); continue
    # PDF文字像素中，被PPT文本框覆盖的比例
    ptxt = pm > 0.5
    if ptxt.sum() == 0:
        skip.append(r); continue
    covered = float(((ptxt) & (tm > 0.5)).sum()) / float(ptxt.sum())
    rec = dict(r); rec['covered'] = round(covered, 4)
    if covered >= 0.55:
        safe.append(rec)
    elif covered >= 0.25:
        risky.append(rec)
    else:
        skip.append(rec)

print('含PDF文字 64 张的分类：')
print('  安全(PPT文本框覆盖>=55%%，可回填): %d 张' % len(safe))
print('  谨慎(25%%~55%%):                    %d 张' % len(risky))
print('  跳过(<25%%，文字只存在于PDF):      %d 张' % len(skip))
print()
print('跳过清单（这些图内的文字是烤进图的，PPT无对应文本框，替换会丢字）:')
for r in sorted(skip, key=lambda x: -x['txt_ratio'])[:20]:
    print('   p%-3d id=%-6s txt=%3.0f%% crop=%s' % (r['page'], r['shape_id'], r['txt_ratio']*100, r['crop']))
json.dump({'safe': safe, 'risky': risky, 'skip': skip},
          open('txt_plan.json','w',encoding='utf-8'), ensure_ascii=False, indent=1)
