# -*- coding: utf-8 -*-
"""实验 H/I/J（v2）：字段名用 ethnicity；量化 n-gram 相对朴素基线的增益。"""
import sys, time, statistics
sys.path.insert(0, r'D:/webui/SRXZ')
import ai_studio as ai

pool = ai._pool('')
eth = sorted({str(r.get('ethnicity') or '') for r in pool})
print(f'全库版样 {len(pool)} 条；民族字段 {len(eth)} 个；品类 {len({r.get("category") for r in pool})} 个')

def naive_substring(q):
    out=[]
    for r in pool:
        name=str(r.get('name') or ''); desc=str(r.get('description') or '')
        s=0.0
        if q and q in name: s+=10
        if q and q in desc: s+=4
        if s: out.append((s,r))
    out.sort(key=lambda x:-x[0]); return out[:3]

def naive_char_overlap(q):
    qs=set(q); out=[]
    for r in pool:
        ns=set(str(r.get('name') or ''))
        if not ns: continue
        jac=len(qs&ns)/len(qs|ns)
        if jac>0: out.append((jac*10,r))
    out.sort(key=lambda x:-x[0]); return out[:3]

def nm(res):
    if not res: return '—'
    it=res[0]; r=it['record'] if isinstance(it,dict) and 'record' in it else it[1]
    return str(r.get('name') or '')[:16]

QUERIES=['蝴蝶纹的手帕','蝴蝶','鸟','蝶','花','geometric','鱼','太阳纹','苗族蝴蝶','侗族鼓楼',
         '回族','彝族火焰','壮锦','傣族孔雀','菱形','涡旋','花鸟','几何纹','极简','苗族']
print()
print('='*76)
print('实验 H · 三种检索方案对比（查询 %d 条 / 库 %d 条）' % (len(QUERIES), len(pool)))
print('='*76)
print('  %-16s %18s %18s %18s' % ('查询','n-gram 加权','整串子串','字面重合'))
ng=[];sb=[];cs=[];nh=sh=ch=0
for q in QUERIES:
    t=time.perf_counter(); r1=ai.match_pattern(q); ng.append((time.perf_counter()-t)*1000)
    t=time.perf_counter(); r2=naive_substring(q); sb.append((time.perf_counter()-t)*1000)
    t=time.perf_counter(); r3=naive_char_overlap(q); cs.append((time.perf_counter()-t)*1000)
    nh+= bool(r1); sh+= bool(r2); ch+= bool(r3)
    print('  %-16s %18s %18s %18s' % (q[:15], nm(r1), nm(r2), nm(r3)))
print()
print(f'  有结果率  n-gram {nh}/{len(QUERIES)} | 子串 {sh}/{len(QUERIES)} | 字面 {ch}/{len(QUERIES)}')
print(f'  单次中位  n-gram {statistics.median(ng):.2f} ms | 子串 {statistics.median(sb):.2f} ms | 字面 {statistics.median(cs):.2f} ms')

print()
print('='*76)
print('实验 I · 噪声鲁棒性（无关输入下"拒绝匹配"才是正确行为）')
print('='*76)
noise=['随便什么都可以','帮我生成一个','不知道','随便来一个','测试测试','xyzabc','换个风格','asdfghjkl']
print('  %-18s %-24s %-24s' % ('无关输入','n-gram 加权','字面重合'))
for q in noise:
    print('  %-18s %-24s %-24s' % (q[:17], nm(ai.match_pattern(q)) or '(拒绝匹配·正确)', nm(naive_char_overlap(q))))

print()
print('='*76)
print('实验 J · 民族池限定（字段 ethnicity）')
print('='*76)
for e in ['苗族','侗族','回族','彝族']:
    r=ai.match_pattern('纹样', e)
    es={str(x['record'].get('ethnicity')) for x in r}
    print(f'  指定{e:<4}: 命中{len(r)}条  民族集合={es}  越界={"是" if e not in es else "否"}')
r=ai.match_pattern('蝴蝶','')
print(f'  未指定民族: 命中{len(r)}条，跨族={len({str(x["record"].get("ethnicity")) for x in r})}个民族')

print()
print('='*76)
print('实验 K · 已知边界：单字查询（实测缺口，不得在文档中夸大）')
print('='*76)
for q in ['蝶','花','鸟','鱼','龙']:
    print(f'  单字 {q!r}: grams={ai._subject_grams(q)} → 命中 {len(ai.match_pattern(q))} 条  ← 单字不产生二元组，当前不召回')
