# -*- coding: utf-8 -*-
"""全量分类：真正需要高清替换的图 vs 不需要动的图。

判据（有效 DPI = 原生px / 显示英寸）：
  - 装饰背景(>=12in宽) 且 DPI>=90  -> 背景平滑，96DPI 视觉可接受 -> 不动（可选轻超分）
  - DPI >= 150                     -> 本身高清，只是显示小 -> 不动
  - DPI 100~150                   -> 轻微不足 -> 优先从PDF回填，回填失败则超分
  - DPI < 100 且 显示面积较小(证书/截图类) -> 严重糊 -> 必须回填
"""
import sys, io
from pptx import Presentation
from PIL import Image
import collections

sys.stdout.reconfigure(encoding='utf-8')
PPT = sys.argv[1] if len(sys.argv) > 1 else r'D:\ppt\素染新章.pptx'
prs = Presentation(PPT)

cats = collections.defaultdict(list)
for si, sl in enumerate(prs.slides, 1):
    for sh in sl.shapes:
        if sh.__class__.__name__ != 'Picture':
            continue
        try:
            p = Image.open(io.BytesIO(sh.image.blob))
        except Exception:
            continue
        px, py = p.size
        win, hin = sh.width / 914400.0, sh.height / 914400.0
        try:
            fw = win * (1 - sh.crop_left - sh.crop_right)
            fh = hin * (1 - sh.crop_top - sh.crop_bottom)
        except Exception:
            fw, fh = win, hin
        if fw <= 0: fw = win
        if fh <= 0: fh = hin
        dpi = min(px / fw, py / fh)
        is_bg = (win >= 12 and hin >= 6)
        rec = (si, sh.shape_id, sh.name, px, py, win, hin, dpi, is_bg)
        if is_bg:
            cats['A_全屏背景'].append(rec)
        elif dpi >= 150:
            cats['D_高清但显示小'].append(rec)
        elif dpi >= 100:
            cats['C_轻微不足'].append(rec)
        else:
            cats['B_严重糊(<100DPI)'].append(rec)

order = ['A_全屏背景', 'B_严重糊(<100DPI)', 'C_轻微不足', 'D_高清但显示小']
for k in order:
    v = cats[k]
    print('=' * 92)
    print('%s : %d 张' % (k, len(v)))
    if k == 'D_高清但显示小':
        v2 = sorted(v, key=lambda r: r[7])[:8]
        for r in v2:
            print('   p%-3d id=%-6s %-15s %5dx%-5d %-13s DPI=%.0f' % (
                r[0], r[1], str(r[2])[:15], r[3], r[4], '%.2fx%.2f' % (r[5], r[6]), r[7]))
        print('   (仅显示前8，共%d张)' % len(v))
    elif k == 'A_全屏背景':
        print('   全部为平滑装饰底图；DPI范围 %.0f~%.0f' % (min(r[7] for r in v), max(r[7] for r in v)))
    else:
        for r in sorted(v, key=lambda r: -r[5] * r[6])[:12]:
            print('   p%-3d id=%-6s %-15s %5dx%-5d %-13s DPI=%.0f' % (
                r[0], r[1], str(r[2])[:15], r[3], r[4], '%.2fx%.2f' % (r[5], r[6]), r[7]))
        if len(v) > 12:
            print('   ... 共%d张' % len(v))
print('=' * 92)
print('总计 %d 张图' % sum(len(v) for v in cats.values()))
