# -*- coding: utf-8 -*-
"""安全回填 v2：加入逐图视觉回归校验。

流程：
  1) 对每个候选 shape，先算出「回填后预览」与「原图预览」的结构相似度
  2) 只有相似度 >= 阈值 才真正替换，否则跳过（记入 rejected）
  3) 相似度计算：把原图和 PDF 裁剪都缩到同一尺寸，比较灰度 NCC + 边缘 NCC

这样保证：回填只提升分辨率，不改变画面内容与版面。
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
SRC = r'D:\ppt\素染新章.pptx'
OUT = sys.argv[1] if len(sys.argv) > 1 else r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\素染新章_高清safe.pptx'
SIM_MIN = float(sys.argv[2]) if len(sys.argv) > 2 else 0.90

doc = pymupdf.open(PDF)
prs = Presentation(SRC)

def ncc(a, b):
    a = a - a.mean(); b = b - b.mean()
    return float((a * b).mean() / ((a.std() * b.std()) + 1e-6))
def sobel(g):
    gx = np.zeros_like(g); gy = np.zeros_like(g)
    gx[:, 1:-1] = g[:, 2:] - g[:, :-2]; gy[1:-1, :] = g[2:, :] - g[:-2, :]
    return np.sqrt(gx*gx + gy*gy)
def gz(im, s=(96, 96)):
    return np.asarray(im.convert('L').resize(s, Image.LANCZOS), np.float32)

cache_clean, cache_raw = {}, {}
def render(pno, clean):
    k = (pno, clean)
    if k in cache_clean: return cache_clean[k]
    d2 = pymupdf.open(PDF)
    pg = d2[pno - 1]
    if clean:
        for w in pg.get_text('words'):
            pg.add_redact_annot(pymupdf.Rect(w[:4]), fill=None)
        pg.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
    pix = pg.get_pixmap(dpi=DPI)
    im = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
    d2.close()
    cache_clean[k] = im
    return im

plan = [r for r in json.load(open('crop_plan.json', encoding='utf-8'))
        if r['txt_ratio'] < 0.02]
tp = json.load(open('txt_plan.json', encoding='utf-8'))
SAFE_TXT = {r['shape_id']: r for r in tp['safe']}

print('候选 %d 张（安全组）+ %d 张（含文字，PPT文本框覆盖）' % (len(plan), len(SAFE_TXT)))

ok_list, rej_list = [], []
for r in plan:
    si = r['page']
    use_clean = r['shape_id'] in SAFE_TXT
    base = render(si, use_clean)
    BW, BH = base.size
    sl = prs.slides[si - 1]
    cands = [s for s in sl.shapes if s.shape_id == r['shape_id']]
    if not cands:
        rej_list.append((r, 0, 'no shape')); continue
    sh = cands[0]
    px0 = max(0, int(round(sh.left / 12700.0 * SCALE)))
    py0 = max(0, int(round(sh.top / 12700.0 * SCALE)))
    px1 = min(BW, int(round((sh.left + sh.width) / 12700.0 * SCALE)))
    py1 = min(BH, int(round((sh.top + sh.height) / 12700.0 * SCALE)))
    if px1 - px0 < 8 or py1 - py0 < 8:
        rej_list.append((r, 0, 'too small')); continue
    region = base.crop((px0, py0, px1, py1))
    # 原始图
    blip = sh._element.find('.//' + qn('a:blip'))
    part = sl.part.related_part(blip.get(qn('r:embed')))
    cur = Image.open(io.BytesIO(part.blob)).convert('RGBA')
    # 合成到白底再比（PPT 图可能有 alpha）
    bg = Image.new('RGBA', cur.size, (255, 255, 255, 255))
    cur_flat = Image.alpha_composite(bg, cur).convert('RGB')
    a = gz(cur_flat); b = gz(region)
    sim = 0.5 * ncc(a, b) + 0.5 * ncc(sobel(a), sobel(b))
    if sim >= SIM_MIN:
        ok_list.append((r, sim))
    else:
        rej_list.append((r, sim, 'low sim'))

print('\n通过校验 %d 张，拒绝 %d 张 (阈值 %.2f)' % (len(ok_list), len(rej_list), SIM_MIN))
rej_by_page = {}
for r, s, why in rej_list:
    rej_by_page.setdefault(r['page'], []).append((r['shape_id'], round(s, 3)))
if rej_by_page:
    print('\n被拒绝的页:')
    for p in sorted(rej_by_page):
        print('  p%-3d %s' % (p, rej_by_page[p][:12]))

# 执行替换
done = 0
for r, sim in ok_list:
    si = r['page']; use_clean = r['shape_id'] in SAFE_TXT
    base = render(si, use_clean); BW, BH = base.size
    sl = prs.slides[si - 1]
    sh = [s for s in sl.shapes if s.shape_id == r['shape_id']][0]
    px0 = max(0, int(round(sh.left / 12700.0 * SCALE))); py0 = max(0, int(round(sh.top / 12700.0 * SCALE)))
    px1 = min(BW, int(round((sh.left + sh.width) / 12700.0 * SCALE))); py1 = min(BH, int(round((sh.top + sh.height) / 12700.0 * SCALE)))
    region = base.crop((px0, py0, px1, py1))
    blip = sh._element.find('.//' + qn('a:blip'))
    part = sl.part.related_part(blip.get(qn('r:embed')))
    buf = io.BytesIO(); region.save(buf, 'PNG'); part._blob = buf.getvalue()
    done += 1

prs.save(OUT)
print('\n已替换 %d 张 -> %s (%d bytes)' % (done, OUT, os.path.getsize(OUT)))
json.dump([{'page': r['page'], 'shape_id': r['shape_id'], 'sim': round(s, 4)} for r, s in ok_list],
          open('applied_safe.json', 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
