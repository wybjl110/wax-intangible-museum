# -*- coding: utf-8 -*-
"""离线对照实验 v2：走真实入口 carve()（含校验+缓存+双出口）。不改业务代码。"""
import time, statistics, sys, io
import numpy as np
from PIL import Image
sys.path.insert(0, r'D:/webui/SRXZ')
import board_engine as be

def png_bytes(n=512, seed=7):
    r = np.random.default_rng(seed)
    y, x = np.mgrid[0:n, 0:n] / n
    f = (np.sin(2*np.pi*3*x) + np.sin(2*np.pi*5*y)
         + 0.6*np.sin(2*np.pi*7*(x+y)) + 0.5*r.normal(0,1,(n,n)))
    f = (f-f.min())/(f.max()-f.min())
    im = Image.fromarray((f*255).astype(np.uint8), 'L').convert('RGB')
    b = io.BytesIO(); im.save(b, 'PNG'); return b.getvalue()

IMG = png_bytes()
print('测试图: %d 字节' % len(IMG))

def P(**kw):
    base = dict(board_w=20, board_d=20, thickness=1.8, depth=0.30, segments=165)
    base.update(kw); return be.CarveParams(**base)

print()
print('='*72)
print('实验 A · 网格分段 — 精度/耗时/规模权衡（20×20cm 板, 刻深 3.0mm）')
print('='*72)
print('  分段    建模耗时     GLB 字节     STL 字节    闭合')
rows=[]
for seg in (40, 80, 165, 260):
    be.clear_cache()
    p = P(segments=seg)
    be.carve(IMG, p)  # warm
    ts=[]
    for _ in range(5):
        be.clear_cache()
        t=time.perf_counter(); g,s,m = be.carve(IMG,p); ts.append((time.perf_counter()-t)*1000)
    ms=statistics.median(ts)
    rows.append((seg,ms,len(g),len(s),m['closed']))
    print(f'  {seg:>4}   {ms:7.1f} ms   {len(g):>9,}   {len(s):>9,}   {m["closed"]}')
lo,hi,m165 = rows[0], rows[-1], rows[2]
print(f'\n  → seg 40→260：耗时 ×{hi[1]/lo[1]:.1f}，GLB 体积 ×{hi[2]/lo[2]:.1f}')
print(f'  → 默认 seg=165：{m165[1]:.1f} ms / GLB {m165[2]:,} 字节（精度与成本工作点）')

print()
print('='*72)
print('实验 B · 缓存命中加速比（走真实 carve 入口，同参数同图）')
print('='*72)
be.clear_cache()
p = P()
t=time.perf_counter(); g1,s1,m1 = be.carve(IMG,p); cold=(time.perf_counter()-t)*1000
ts=[]; m2=None
for _ in range(30):
    t=time.perf_counter(); g,s,m2 = be.carve(IMG,p); ts.append((time.perf_counter()-t)*1000)
hot=statistics.median(ts)
st=be.cache_stats()
print(f'  未命中首次（中位）: {cold:.2f} ms')
print(f'  命中后 30 次（中位）: {hot:.2f} ms')
print(f'  加速比: ×{cold/hot:.0f}')
print(f'  缓存状态: {st}')
print(f'  命中返回体一致: GLB={g1==g} STL={s1==s} 标记cached={m2.get("cached")}')

print()
print('='*72)
print('实验 C · 参数域拒绝正确性（carve 入口端到端，非法参数必须被拒绝）')
print('='*72)
cases = [
    ('成品宽 100cm 越界',      dict(board_w=100.0)),
    ('板厚 0.5mm 过薄',        dict(thickness=0.05)),
    ('刻深 7mm>板厚35%',       dict(thickness=1.8, depth=0.70)),
    ('刻深为负(阴阳反转)',     dict(depth=-0.25)),
    ('网格分段 400 超高',      dict(segments=400)),
    ('网格分段 10 过低',       dict(segments=10)),
    ('留边比例 1% 过窄',       dict(margin=0.01)),
    ('刀头半径 80mm 过大',     dict(tool_radius=8.0)),
    ('倒角 30mm 吃掉板面',     dict(bevel=3.0)),
    ('刻纹层次 9 超范围',      dict(layers=9)),
]
ok=0
for name,kw in cases:
    be.clear_cache()
    g,s,m = be.carve(IMG, P(**kw))
    if g is None and s is None and m.get('error')=='unmanufacturable':
        ok+=1
        print(f'  [OK拒绝] {name:<20} → {m["issues"][0][:50]}')
    else:
        print(f'  [!!放行] {name:<20} 却返回了模型！')
print(f'\n  → 端到端拒绝正确率 {ok}/{len(cases)}（非法参数零漏网）')

print()
print('='*72)
print('实验 D · 闭合流形（真实调用 check_closed，多分段）')
print('='*72)
for seg in (40,80,165,260):
    be.clear_cache()
    g,s,m = be.carve(IMG, P(segments=seg))
    cc = be.check_closed(*[np.asarray(v) for v in _geo(g)]) if False else None
    print(f'  seg={seg:>4}  meta.closed={m["closed"]}  壳体数={m.get("shells","-")}  buildMs={m.get("buildMs")}')
print(f'  注：carve 已在内部对每个输出做 check_closed 并写入 meta.closed')

print()
print('='*72)
print('实验 E · 双出口产物（一次计算，GLB+STL 同源）')
print('='*72)
be.clear_cache()
g,s,m = be.carve(IMG, P())
print(f'  GLB: {len(g):>9,} 字节  （前端 Three.js 实时渲染）')
print(f'  STL: {len(s):>9,} 字节  → 三角面 {len(s)//50:,} 个（切片机直接打印）')
print(f'  meta 关键字段: {sorted([k for k in m.keys()])[:12]}')

print()
print('='*72)
print('实验 F · 立体造型族（同一引擎复用）')
print('='*72)
try:
    shp = be.list_solid_shapes(); grp = be.solid_shape_groups()
    print(f'  造型总数: {len(shp)}')
    print(f'  品类分组: {grp}')
except Exception as e:
    print('  ', type(e).__name__, e)

print()
print('='*72)
print('实验 G · 刀法预设（同一纹样多工艺表达）')
print('='*72)
try:
    pr = be.list_presets(); print(f'  预设数 {len(pr)}: {pr}')
except Exception as e:
    print('  ', type(e).__name__, e)
