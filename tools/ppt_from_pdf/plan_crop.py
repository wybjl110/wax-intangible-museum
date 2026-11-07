# -*- coding: utf-8 -*-
"""最终方案：以「几何对齐 + PDF 整页300dpi渲染 + 区域裁剪」回填。

原理：
  PPT shape 的 (left,top,width,height) 与 PDF 中该图的 bbox 是同一套版式坐标。
  PDF 页 960x540pt，PPT 13.333x7.5in=960x540pt(×72pt/in)。
  => shape EMU / 12700 = PDF pt 坐标。完全无需内容匹配，零错配风险。

  渲染 300dpi (4000x2250px, 1pt = 4.1667px) -> 按 pt 坐标裁剪即为原生高清。

注意：渲染含 PDF 文字层，但 PPT 里这些文字是独立文本框，会叠在图上；
     为避免重影，只在「该区域 PDF 无文字」时回填，或先擦除 PDF 文字层。
     策略：擦除该 shape bbox 内的 PDF 文字后再渲染裁剪。
"""
import sys, io, os
import numpy as np
from pptx import Presentation
from pptx.oxml.ns import qn
from PIL import Image
sys.stdout.reconfigure(encoding='utf-8')

PPTX = sys.argv[1] if len(sys.argv) > 1 else r'D:\ppt\素染新章.pptx'
PDF = 'src.pdf'
DPI = 300
OUT = 'hires_crop'
os.makedirs(OUT, exist_ok=True)
os.makedirs('hires_mask', exist_ok=True)

import pymupdf
doc = pymupdf.open(PDF)
prs = Presentation(PPTX)
SCALE = DPI / 72.0        # pt -> px

def render_page_clean(pno, dpi=DPI):
    """渲染该页，擦除所有文字层，返回 RGB 图。"""
    doc2 = pymupdf.open(PDF)
    pg = doc2[pno - 1]
    words = pg.get_text('words')
    for w in words:
        pg.add_redact_annot(pymupdf.Rect(w[:4]), fill=None)
    pg.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
    pix = pg.get_pixmap(dpi=dpi)
    img = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
    doc2.close()
    return img

def render_page_textmask(pno, dpi=DPI):
    """渲染该页文字层为黑白掩膜（白=有文字）。"""
    doc2 = pymupdf.open(PDF)
    pg = doc2[pno - 1]
    # 用红色半透明填充绘制所有文字块 -> 提取红色区域
    for w in pg.get_text('words'):
        r = pymupdf.Rect(w[:4])
        pg.draw_rect(r, color=None, fill=(1, 0, 0))
    pix = pg.get_pixmap(dpi=dpi)
    a = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
    doc2.close()
    if pix.n >= 3:
        red = (a[:, :, 0].astype(np.int16) > 200) & (a[:, :, 1].astype(np.int16) < 90) & (a[:, :, 2].astype(np.int16) < 90)
    else:
        red = np.zeros(a.shape[:2], bool)
    return red

# 只处理非背景、且 DPI 不足的图
TARGET_DPI = 130     # 低于此值才回填；回填后至少达到 150
MIN_GAIN = 1.3

report = []
cache = {}
for si, sl in enumerate(prs.slides, 1):
    if si > doc.page_count: break
    todo = []
    for sh in sl.shapes:
        if sh.__class__.__name__ != 'Picture': continue
        win, hin = sh.width/914400.0, sh.height/914400.0
        if win >= 12 and hin >= 6:      # 全屏背景
            continue
        try:
            cur = Image.open(io.BytesIO(sh.image.blob))
        except Exception:
            continue
        cw, ch = cur.size
        cur_dpi = min(cw/win, ch/hin)
        if cur_dpi >= TARGET_DPI:
            continue
        todo.append((sh, cw, ch, win, hin, cur_dpi))
    if not todo: continue

    base = cache.get(('b', si)) or cache.get(('b', si,))
    if si not in [k[1] for k in cache if isinstance(k, tuple)]:
        cache[('b', si)] = render_page_clean(si)
    mask = cache.get(('m', si))
    if mask is None:
        mask = render_page_textmask(si); cache[('m', si)] = mask
    base = cache[('b', si)]
    BW, BH = base.size

    print('p%-3d 待处理 %d 张' % (si, len(todo)))
    for sh, cw, ch, win, hin, cur_dpi in todo:
        # shape -> PDF pt
        x0pt = sh.left / 12700.0
        y0pt = sh.top / 12700.0
        x1pt = (sh.left + sh.width) / 12700.0
        y1pt = (sh.top + sh.height) / 12700.0
        # -> px
        px0 = int(round(x0pt * SCALE)); py0 = int(round(y0pt * SCALE))
        px1 = int(round(x1pt * SCALE)); py1 = int(round(y1pt * SCALE))
        px0 = max(0, px0); py0 = max(0, py0)
        px1 = min(BW, px1); py1 = min(BH, py1)
        if px1 - px0 < 8 or py1 - py0 < 8:
            continue
        region = base.crop((px0, py0, px1, py1))
        # 检查该区域 PDF 文字覆盖率
        sub_mask = mask[py0:py1, px0:px1]
        txt_ratio = float(sub_mask.mean()) if sub_mask.size else 0.0
        rw, rh = px1-px0, py1-py0
        new_dpi = min(rw/win, rh/hin)
        if new_dpi < cur_dpi * MIN_GAIN:
            continue
        fn = 'hires_crop/p%02d_%d.png' % (si, sh.shape_id)
        region.save(fn)
        report.append(dict(page=si, shape_id=sh.shape_id,
                           rid=sh._element.find('.//'+qn('a:blip')).get(qn('r:embed')),
                           file=fn, cur_dpi=round(cur_dpi,1), new_dpi=round(new_dpi,1),
                           gain=round(new_dpi/cur_dpi,2), txt_ratio=round(txt_ratio,4),
                           crop=[rw,rh], disp_in=[round(win,3),round(hin,3)]))
        print('   id=%-6s %dx%d %.0f->%.0fDPI (x%.2f) 文字占比=%.1f%% %s' % (
            sh.shape_id, cw, ch, cur_dpi, new_dpi, new_dpi/cur_dpi, txt_ratio*100,
            'OK' if txt_ratio < 0.02 else 'HAS_TEXT'))

import json
json.dump(report, open('crop_plan.json','w',encoding='utf-8'), ensure_ascii=False, indent=1)
print()
print('可回填 %d 张' % len(report))
clean = [r for r in report if r['txt_ratio'] < 0.02]
print('其中区域无PDF文字(可安全直接替换) %d 张' % len(clean))
