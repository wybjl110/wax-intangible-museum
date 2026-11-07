# -*- coding: utf-8 -*-
"""把已生成的「专家顾问」页移动到指定位置（1-based）。

原 PDF 页序：p21 财务/营收 -> p22 专家顾问 -> p23 团队分工 -> p24 未来展望
目标 PPT 页序：p21 空白 -> p22 团队介绍 -> p23 未来展望
=> 专家顾问插到「团队介绍」之前（第 22 页位），与原叙事一致。
"""
import sys
from pptx import Presentation

DST = r'D:\ppt\素染新章.pptx'
TARGET = int(sys.argv[1]) if len(sys.argv) > 1 else 22

prs = Presentation(DST)
sldIdLst = prs.slides._sldIdLst
ids = list(sldIdLst)
last = ids[-1]
sld = prs.slides[-1]
txt = ' '.join(sh.text_frame.text for sh in sld.shapes if sh.has_text_frame)
assert '研究领域' in txt, '末页不是专家顾问页: %r' % txt[:60]

sldIdLst.remove(last)
ids = list(sldIdLst)
idx = TARGET - 1
if idx < 0:
    idx = 0
ids.insert(idx, last)
for el in list(sldIdLst):
    sldIdLst.remove(el)
for el in ids:
    sldIdLst.append(el)

prs.save(DST)
chk = Presentation(DST)
print('移动完成 -> 目标第 %d 页；总页数 %d' % (TARGET, len(chk.slides)))
for i, s in enumerate(chk.slides, 1):
    if i in (TARGET - 1, TARGET, TARGET + 1):
        t = ' '.join(sh.text_frame.text.replace('\n', ' ') for sh in s.shapes if sh.has_text_frame)
        print('  p%-3d %s' % (i, t[:70]))
