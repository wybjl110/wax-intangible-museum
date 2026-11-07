# -*- coding: utf-8 -*-
"""把统一换色后的三张头像写回 PPTX（替换原图片 blob，保持位置/尺寸/裁剪不变）。

做法：直接替换图片 part 的二进制内容（_blob），不新建 shape，
     这样所有动画/裁剪/层级关系完全保留。
"""
import os
import shutil
from pptx import Presentation
from pptx.oxml.ns import qn

DST = r'D:\ppt\素染新章.pptx'
TMP = r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\素染新章_新.pptx'
FACES = r'C:\Users\yueyue\AppData\Local\Temp\srxz_deploy\faces\recolored5'
TARGET_PAGE = 23          # 1-based 团队介绍页（专家顾问页已插在其前，占第 22 页）

# 原 shape 序号 -> 换色后的文件名
MAPPING = {
    20: 'shape20.png',     # 杨凡（中）
    22: 'shape22.png',     # 汪乔伦（左）
    23: 'shape23.png',     # 王宇（右）
}

prs = Presentation(DST)
s = prs.slides[TARGET_PAGE - 1]

shapes = list(s.shapes)
done = 0
for idx, fname in MAPPING.items():
    sh = shapes[idx - 1]
    path = os.path.join(FACES, fname)
    if not os.path.exists(path):
        print('缺文件', path)
        continue
    # 找到该 shape 的 blip -> rId -> image part
    blip = sh._element.find('.//' + qn('a:blip'))
    if blip is None:
        print('shape %d 无 blip，跳过' % idx)
        continue
    rId = blip.get(qn('r:embed'))
    part = s.part.related_part(rId)
    with open(path, 'rb') as f:
        data = f.read()
    part._blob = data
    done += 1
    print('shape %-3d -> %-14s %6d bytes  rId=%s' % (idx, fname, len(data), rId))

prs.save(TMP)
print('\n已写回 %d 张头像 -> %s ; 总页数 %d' % (done, TMP, len(Presentation(TMP).slides)))
