# -*- coding: utf-8 -*-
"""
HTML 链接与资源全面校验
覆盖：本地文件存在性 / 目录内相对路径 / 服务端可访问性 / 中文路径残留
"""
import os, re, sys, json

ROOT = r'D:\webui\SRXZ'
PAGES = os.path.join(ROOT, 'frontend', 'public', 'pages')

# 这些是 Flask 已挂载的 URL 前缀（server.py 里的路由）
URL_PREFIXES = ('/', '/pattern-img/', '/js/', '/jpg/', '/resource/',
                '/database/', '/chroma_knowledge/', '/ai-img/')

fails, warns = [], []

def head(t): print('\n' + '=' * 14 + t + '=' * 14)

# ---------- 1. 收集所有 HTML ----------
htmls = sorted(f for f in os.listdir(PAGES) if f.lower().endswith('.html'))
print(f'发现 {len(htmls)} 个 HTML 文件: {", ".join(htmls)}')

# ---------- 2. 逐文件校验 ----------
ATTR_RE = re.compile(r'(?:src|href|data-poster|data-video|data-image|data-thumbnail)\s*=\s*["\']([^"\']+)["\']', re.I)
CSS_URL_RE = re.compile(r'url\(\s*[\'\"]?([^\'")]+)[\'\"]?\s*\)')
EXT_RE = r'\.(jpg|jpeg|png|gif|webp|svg|mp4|webm|pdf|ico|woff2?|ttf|js|css)'

results = {}
for fname in htmls:
    path = os.path.join(PAGES, fname)
    txt = open(path, encoding='utf-8', errors='ignore').read()
    local_ok, local_bad, remote, dynamic = [], [], 0, 0

    refs = set()
    for m in ATTR_RE.finditer(txt):
        refs.add(m.group(1))
    for m in CSS_URL_RE.finditer(txt):
        refs.add(m.group(1))

    for u in refs:
        u = u.strip()
        if not u or u.startswith('#'):
            continue
        # 外链 / 内联 / 模板变量
        if re.match(r'^(https?:|data:|mailto:|javascript:|//|\{\{|%\{\$)', u, re.I):
            remote += 1
            continue
        # JS 动态拼接（含 ${} 或字符串变量）
        if '${' in u or "'+" in u:
            dynamic += 1
            continue
        # 判定本地路径是否存在（相对 pages/ 解析）
        # 判定本地路径是否存在（相对 pages/ 解析）
        # 先过滤明显非资源：含 CSS calc/颜色函数/占位符
        if re.search(r'(avatar|\bcalc\(|#[0-9a-fA-F]{3,6}\b|%[0-9a-fA-F]{2})', u) and not re.search(EXT_RE, u, re.I):
            continue
        # 路径里带 ${ } / + 拼接 / %23锚点 视为动态
        if '${' in u or '%23' in u or re.search(r"['\"]\s*\+\s*", u):
            dynamic += 1
            continue
        # 剥离查询串(?v=缓存击穿)与片段(#)，它们不属于文件路径
        u_path = u.split('?', 1)[0].split('#', 1)[0]
        real = os.path.normpath(os.path.join(PAGES, u_path.replace('/', os.sep)))
        if os.path.exists(real):
            local_ok.append(u)
        else:
            local_bad.append(u)

    results[fname] = dict(ok=local_ok, bad=local_bad, remote=remote, dynamic=dynamic)

# ---------- 3. 报告 ----------
head('逐文件校验结果')
total_ok = total_bad = 0
for f, r in results.items():
    flag = 'OK ' if not r['bad'] else 'BAD'
    print(f"  [{flag}] {f:<26} 有效 {len(r['ok']):>3} | 失效 {len(r['bad']):>3} "
          f"| 外链 {r['remote']:>3} | 动态 {r['dynamic']:>3}")
    total_ok += len(r['ok'])
    total_bad += len(r['bad'])
    for b in r['bad']:
        fails.append(f'{f} → {b}')

print(f'\n  本地资源引用: 有效 {total_ok} / 失效 {total_bad}')

# ---------- 4. 失效项分类诊断 ----------
if fails:
    head('失效引用诊断')
    for x in fails:
        u = x.split('→ ')[-1].strip()
        u_path = u.split('?', 1)[0].split('#', 1)[0]
        real = os.path.normpath(os.path.join(PAGES, u_path.replace('/', os.sep)))
        tip = ''
        if re.search(r'[\u4e00-\u9fff]', u):
            tip = '← 含中文路径（改名后未同步）'
        elif '../database/' in u or '../chroma_' in u:
            tip = '← 跨目录引用，需确认对应路由已挂载'
        else:
            tip = '← 文件不存在'
        print(f'  {x}')
        print(f'     解析为: {real}')
        print(f'     {tip}')

# ---------- 5. 中文路径残留（只认真正的资源路径：含扩展名且有目录分隔）----------
head('HTML 中的中文路径残留')
cn_hits = []
EXT = r'\.(jpg|jpeg|png|gif|webp|svg|mp4|webm|pdf|ico|woff2?|ttf|js|css)'
# 必须同时满足：有中文 + 有 / 或 \ + 有已知扩展名
CN_PATH_RE = re.compile(r'["\'`]([^"\'`\s]{0,200}?[\u4e00-\u9fff][^"\'`\s]{0,200}?[/\\][^"\'`\s]{0,200}?' + EXT + r')["\'`]', re.I)
for fname in htmls:
    txt = open(os.path.join(PAGES, fname), encoding='utf-8', errors='ignore').read()
    for m in CN_PATH_RE.finditer(txt):
        v = m.group(1)
        # 排除含空格的整句（那是正文，不是路径）
        if ' ' in v and len(v) > 60:
            continue
        cn_hits.append((fname, v))

print(f'  含中文的资源路径: {len(cn_hits)} 处')
known_bad = 0
seen = set()
for f, v in cn_hits:
    if (f, v) in seen: continue
    seen.add((f, v))
    if 'assets/纹样图' in v or 'chroma_konwledge/' in v:
        print(f'  [失效] {f} → {v}'); known_bad += 1
    else:
        print(f'  [待改] {f} → {v}'); warns.append(f'{f} → {v}')
if not cn_hits:
    print('  ✅ 无中文资源路径残留')

# ---------- 6. 服务端实际可访问性 ----------
head('服务端实际可访问性（Flask test client）')
try:
    sys.path.insert(0, ROOT)
    import server as S
    cli = S.app.test_client()
    # 抽样：每个前缀取一个真实文件
    samples = ['/']
    for pfx in ('pattern-img', 'js', 'jpg', 'resource', 'database', 'chroma_knowledge'):
        d = os.path.join(PAGES, pfx) if os.path.isdir(os.path.join(PAGES, pfx)) \
            else os.path.join(ROOT, 'frontend', 'public', pfx)
        got = None
        for dp, dn, fn in os.walk(d):
            for f in fn:
                if re.search(r'\.(jpg|png|pdf|mp4|js)$', f, re.I):
                    got = '/' + pfx + '/' + os.path.relpath(os.path.join(dp, f), d).replace('\\', '/')
                    break
            if got: break
        if got: samples.append(got)
    ok = 0
    for u in samples:
        r = cli.get(u)
        good = r.status_code == 200
        ok += good
        print(('  [OK] ' if good else '  [FAIL] ') + f'{r.status_code} {len(r.data):>9,}B  {u}')
    print(f'\n  {ok}/{len(samples)} 可访问')
except Exception as e:
    print('  [FAIL] 服务加载失败:', str(e)[:150])

# ---------- 7. 汇总 ----------
head('汇总')
print(f'  有效本地引用: {total_ok}')
print(f'  失效引用    : {total_bad}')
print(f'  中文路径残留: {len(cn_hits)}')
if not fails and not warns:
    print('\n  ✅ 所有 HTML 链接正确，无失效引用')
else:
    if fails:
        print(f'\n  失效 {len(fails)} 项（详见上文诊断）')
    if warns:
        print(f'  待确认 {len(warns)} 项')
