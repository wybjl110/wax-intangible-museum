# -*- coding: utf-8 -*-
"""诊断 PPTX 中每张图片的有效 DPI = 像素宽 / 显示宽度(inch)。"""
import sys, io, zipfile, re
from pptx import Presentation
from pptx.util import Emu
from PIL import Image
import os

PATH = sys.argv[1] if len(sys.argv) > 1 else r'D:\ppt\素染新章.pptx'
prs = Presentation(PATH)
SW, SH = prs.slide_width, prs.slide_height
print('file      :', PATH)
print('slide size: %.2f x %.2f in  (%d x %d EMU)' % (SW/914400, SH/914400, SW, SH))
print('=' * 100)

rows = []
for si, sl in enumerate(prs.slides, 1):
    for sh in sl.shapes:
        if sh.__class__.__name__ != 'Picture':
            continue
        try:
            im = sh.image
        except Exception as e:
            rows.append((si, sh.shape_id, sh.name, 0, 0, 0, 0, 0, 'ERR %s' % e))
            continue
        blob = im.blob
        import io as _io
        try:
            p = Image.open(_io.BytesIO(blob))
            px, py = p.size
            mode = p.mode
        except Exception as e:
            px = py = 0; mode = 'n/a'
        win = sh.width / 914400.0
        hin = sh.height / 914400.0
        # 裁剪后的实际显示区
        try:
            cl = sh.crop_left; cr = sh.crop_right
            ct = sh.crop_top;  cb = sh.crop_bottom
        except Exception:
            cl = cr = ct = cb = 0
        fw = win * (1 - cl - cr)
        fh = hin * (1 - ct - cb)
        dpi_x = px / fw if fw > 0 else 0
        dpi_y = py / fh if fh > 0 else 0
        dpi = min(dpi_x, dpi_y)
        rows.append((si, sh.shape_id, sh.name, px, py, win, hin, dpi, mode))

rows.sort(key=lambda r: r[7])
print('%-4s %-7s %-22s %-11s %-11s %-7s %-7s %-9s %s' % (
    'page', 'id', 'name', 'px', 'py', 'W(in)', 'H(in)', 'DPI', 'mode'))
for r in rows:
    si, sid, name, px, py, win, hin, dpi, mode = r
    flag = ''
    if dpi < 72: flag = '<< 严重模糊'
    elif dpi < 120: flag = '<< 偏糊'
    elif dpi < 150: flag = '< 略糊'
    print('p%-3d %-7s %-22s %-11s %-11s %-7.2f %-7.2f %-9.1f %-5s %s' % (
        si, sid, str(name)[:22], '%dx%d' % (px, py), '', win, hin, dpi, mode, flag))

# 统计
tot = len(rows)
bad = [r for r in rows if r[7] < 120]
print('=' * 100)
print('图片总数 %d,其中有效DPI<120 的有 %d 张' % (tot, len(bad)))
