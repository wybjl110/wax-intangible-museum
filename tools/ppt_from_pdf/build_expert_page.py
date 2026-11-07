# -*- coding: utf-8 -*-
"""专家顾问页 -> 完全可编辑 PPTX（第五版：按字体分块定位 + 自动标定回写）

核心改进（相对第四版）：
  1. 文字按「连续同字体 span」分块，每块独立文本框、各自锚定到 PDF span 自身的 bbox 左上角。
     → 彻底消除行内字宽累积漂移（弹头 Ø 的宽度差异不再传导到正文）。
  2. 引入标定表 corrections.json：按 (字体, 字号) 记录垂直微调量（EMU）。
     首次构建 -> PowerPoint 导出 -> 差分标定 -> 回写 -> 重建，循环收敛。
  3. 底图仍为「删除文字层后的整页图」按区域切层，零文字重影。
"""
import os
import json
import pymupdf
from PIL import Image
from pptx import Presentation
from pptx.util import Emu, Pt
from pptx.dml.color import RGBColor
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.oxml.ns import qn

PDF = r'D:\ppt\素染新章国创8.28.pdf'
DST = r'D:\ppt\素染新章.pptx'
WORK = r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\v5'
os.makedirs(WORK, exist_ok=True)

PW, PH = 960.0, 540.0
SW, SH = 12192000, 6858000
RENDER = 3.0
CORR = os.path.join(WORK, 'corrections.json')

REGIONS = [
    ('layer_top',    (0,   0,   960, 70)),
    ('layer_left',   (0,   70,  462, 455)),
    ('layer_card1',  (462, 70,  714, 268)),
    ('layer_card2',  (714, 70,  960, 268)),
    ('layer_card3',  (462, 268, 714, 452)),
    ('layer_card4',  (714, 268, 960, 452)),
    ('layer_bottom', (0,   452, 960, 540)),
]
FONTMAP = {
    'MicrosoftYaHei': '微软雅黑',
    'MicrosoftYaHei-Bold': '微软雅黑',
    'SimSun': '宋体',
    'Wingdings-Regular': 'Wingdings',
}


def P(x, y):
    return (Emu(int(round(x / PW * SW))), Emu(int(round(y / PH * SH))))


# ---------- 1. 无文字底图 ----------
doc = pymupdf.open(PDF)
pg = doc[21]

doc2 = pymupdf.open(PDF)
pg2 = doc2[21]
for b in pg2.get_text('dict')['blocks']:
    if b['type'] != 0:
        continue
    for l in b['lines']:
        pg2.add_redact_annot(pymupdf.Rect(l['bbox']), fill=None)
pg2.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE)
NOTEXT = os.path.join(WORK, '_notext.png')
pg2.get_pixmap(matrix=pymupdf.Matrix(RENDER, RENDER), alpha=False).save(NOTEXT)
full = Image.open(NOTEXT).convert('RGB')

for nm, (x0, y0, x1, y1) in REGIONS:
    box = (int(x0 * RENDER), int(y0 * RENDER), int(x1 * RENDER), int(y1 * RENDER))
    full.crop(box).save(os.path.join(WORK, nm + '.png'))

# ---------- 2. 文字分块 ----------
chunks = []
for b in pg.get_text('dict')['blocks']:
    if b['type'] != 0:
        continue
    for l in b['lines']:
        cur = None
        for s in l['spans']:
            if not s['text']:
                continue
            fn = FONTMAP.get(s['font'], s['font'])
            if cur is None or cur['font'] != fn:
                if cur:
                    chunks.append(cur)
                cur = {'font': fn, 'size': round(s['size'], 1),
                       'color': s['color'], 'bold': ('Bold' in s['font']),
                       'text': s['text'], 'bbox': [round(v, 2) for v in s['bbox']]}
            else:
                cur['text'] += s['text']
                bb = cur['bbox']
                cur['bbox'] = [min(bb[0], s['bbox'][0]), min(bb[1], s['bbox'][1]),
                               max(bb[2], s['bbox'][2]), max(bb[3], s['bbox'][3])]
        if cur:
            chunks.append(cur)
print('文字块', len(chunks), flush=True)
json.dump(chunks, open(os.path.join(WORK, 'chunks.json'), 'w'), ensure_ascii=False)

# ---------- 3. 标定表 ----------
corr = {}
if os.path.exists(CORR):
    corr = json.load(open(CORR, encoding='utf-8'))

# ---------- 4. 组装 ----------
prs = Presentation(DST)
if len(prs.slides) > 24:
    sld = prs.slides[-1]
    txt = ' '.join(sh.text_frame.text for sh in sld.shapes if sh.has_text_frame)
    if '研究领域' in txt or '专家' in txt:
        sldIdLst = prs.slides._sldIdLst
        target = list(sldIdLst)[-1]
        prs.part.drop_rel(target.rId)
        sldIdLst.remove(target)
        print('已移除旧专家顾问页', flush=True)

layout = min(prs.slide_layouts, key=lambda l: len(l.placeholders))
slide = prs.slides.add_slide(layout)
for ph in list(slide.placeholders):
    ph._element.getparent().remove(ph._element)


def add_pic(path, x, y, w, h):
    L, T = P(x, y)
    Wd, Ht = P(w, h)
    slide.shapes.add_picture(path, L, T, Wd, Ht)


for nm, (x0, y0, x1, y1) in REGIONS:
    add_pic(os.path.join(WORK, nm + '.png'), x0, y0, x1 - x0, y1 - y0)


def add_text(bbox, c):
    x0, y0, x1, y1 = bbox
    key = '%s|%.1f' % (c['font'], c['size'])
    dy = corr.get(key, 0)          # 单位：EMU
    L, T = P(x0, y0)
    T = Emu(int(T) + int(dy))
    Wd, Ht = P(x1 - x0, max(y1 - y0, 1) + 10)
    tb = slide.shapes.add_textbox(L, T, Wd, Ht)
    tf = tb.text_frame
    tf.word_wrap = False
    tf.vertical_anchor = MSO_ANCHOR.TOP
    tf.margin_left = tf.margin_right = Emu(0)
    tf.margin_top = tf.margin_bottom = Emu(0)
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.LEFT
    p.line_spacing = 1.0
    run = p.add_run()
    run.text = c['text']
    run.font.name = c['font']
    run.font.size = Pt(c['size'])
    run.font.bold = c['bold']
    run.font.color.rgb = RGBColor((c['color'] >> 16) & 255,
                                  (c['color'] >> 8) & 255,
                                  c['color'] & 255)
    rPr = run._r.get_or_add_rPr()
    for tag in ('a:ea', 'a:cs'):
        e = rPr.find(qn(tag))
        if e is None:
            e = rPr.makeelement(qn(tag), {})
            rPr.append(e)
        e.set('typeface', c['font'])
    return tb


for c in chunks:
    add_text(c['bbox'], c)

prs.save(DST)
chk = Presentation(DST)
print('保存完成  总页数 =', len(chk.slides), '  末页形状数 =', len(chk.slides[-1].shapes))
