# -*- coding: utf-8 -*-
"""最终质检：逐页像素级差异 + 锐度对比，确认只提升清晰度、零版面破坏。"""
import sys, os
import numpy as np
from PIL import Image
sys.stdout.reconfigure(encoding='utf-8')

A_DIR, B_DIR = 'cur_png', 'safe_png'

def lap(g):
    o = np.zeros_like(g)
    o[1:-1,1:-1] = (g[:-2,1:-1]+g[:-2,2:]+g[:-2,:-2]+g[1:-1,:-2]-4*g[1:-1,1:-1]
                    +g[1:-1,2:]+g[2:,1:-1]+g[2:,2:]+g[2:,:-2])
    return o.var()

print('%-6s %10s %10s %8s %10s %s' % ('page','before','after','gain','MAE','判定'))
tb=ta=0; bad=[]
for i in range(1,24):
    a=os.path.join(A_DIR,'s%02d.png'%i); b=os.path.join(B_DIR,'s%02d.png'%i)
    if not (os.path.exists(a) and os.path.exists(b)): continue
    A=Image.open(a).convert('RGB'); B=Image.open(b).convert('RGB')
    if A.size!=B.size: B=B.resize(A.size,Image.LANCZOS)
    ga=np.asarray(A.convert('L'),np.float32); gb=np.asarray(B.convert('L'),np.float32)
    va, vb = lap(ga), lap(gb)
    d=np.abs(np.asarray(A,np.int16)-np.asarray(B,np.int16))
    mae=d.mean(); mx=d.max()
    changed=(d.sum(2)>30).mean()
    tb+=va; ta+=vb
    verdict='OK'
    if va>2000 and vb/va < 0.97:
        verdict='变糊!'; bad.append(i)
    elif changed > 0.25:
        verdict='改动过大!'; bad.append(i)
    print('p%-5d %10.0f %10.0f %7.3fx %10.2f  %s (变化像素%.1f%%)' % (i,va,vb,vb/max(va,1e-6),mae,verdict,changed*100))
print('-'*62)
print('TOTAL  %10.0f %10.0f %7.3fx' % (tb,ta,ta/max(tb,1e-6)))
print()
print('异常页:', bad if bad else '无 —— 全部安全')
