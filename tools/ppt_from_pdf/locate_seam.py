# -*- coding: utf-8 -*-
"""定位第5页白缝的归属：遍历该页所有图片，判断哪个 shape 覆盖了白缝区域坐标。"""
import sys, io, os
from pptx import Presentation
from pptx.oxml.ns import qn
from PIL import Image
sys.stdout.reconfigure(encoding='utf-8')

prs = Presentation(r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\素染新章_高清final_nobg.pptx')
sl = prs.slides[4]

# 白缝在 1920x1080 导出图的 (54..870, 90..600) 附近（3倍放大坐标 -> /3）
# 原 crop box = (30,120,320,320)，白缝在放大图 y≈95..115 -> 原图 y≈ 120+32=152, x≈ 30+18=48
# 用更保守的点：原图 (60, 155)
PX, PY = 62, 156
print('探测点 PPT导出坐标 (1920x1080):', PX, PY)
xin = PX / 1920.0 * 13.3333
yin = PY / 1080.0 * 7.5
print('对应英寸坐标: %.3f, %.3f' % (xin, yin))

found = []
for sh in sl.shapes:
    if sh.__class__.__name__ != 'Picture':
        continue
    L = sh.left/914400.0; T = sh.top/914400.0
    W = sh.width/914400.0; H = sh.height/914400.0
    if L <= xin <= L+W and T <= yin <= T+H:
        blip = sh._element.find('.//'+qn('a:blip'))
        rid = blip.get(qn('r:embed'))
        part = sl.part.related_part(rid)
        im = Image.open(io.BytesIO(part.blob))
        found.append((sh.shape_id, sh.name, im.size, L, T, W, H))
for f in found:
    print('  命中 shape id=%s name=%s px=%s  pos=(%.2f,%.2f) size=(%.2fx%.2f)' % f)

# 该 shape 是否在 crop_plan 中被回填
import json
plan = json.load(open('crop_plan.json', encoding='utf-8'))
ids = {f[0] for f in found}
for p in plan:
    if p['page']==5 and p['shape_id'] in ids:
        print('  -> 在回填计划中: txt=%.1f%% dpi %.0f->%.0f' % (p['txt_ratio']*100, p['cur_dpi'], p['new_dpi']))
