# -*- coding: utf-8 -*-
"""部署完整性校验：改名前后一致性 + 编码 + 引用有效性"""
import os, re, sys, json, subprocess

ROOT = r'D:\webui\SRXZ'
fails = []
def ck(name, cond, detail=''):
    print(('  [OK] ' if cond else '  [FAIL] ') + name + ((' - ' + detail) if detail else ''))
    if not cond: fails.append(name)
def head(t): print('\n' + '=' * 12 + t + '=' * 12)

# ---------- 1. 中文文件名残留 ----------
head('1. 文件系统命名规范')
cn_files = []
for dp, dn, fn in os.walk(ROOT):
    dn[:] = [d for d in dn if d not in ('.git', '__pycache__', 'node_modules')]
    for n in dn + fn:
        if re.search(r'[\u4e00-\u9fff]', n):
            cn_files.append(os.path.relpath(os.path.join(dp, n), ROOT))
# 排除被进程占用、删不掉的旧目录
blocking = [f for f in cn_files if 'chroma_konwledge' in f]
active = [f for f in cn_files if 'chroma_konwledge' not in f]
ck('生效目录中无中文文件名', len(active) == 0, f'{len(active)} 个残留' if active else '0')
if active:
    for f in active[:5]: print('       ' + f)
if blocking:
    print(f'  [WARN] 旧目录 chroma_konwledge 仍被进程占用未删（{len(blocking)} 项），')
    print('         其内容已完整复制到 chroma_knowledge，关闭占用进程后删掉即可')

# ---------- 2. 编码规范 ----------
head('2. 编码规范')
py_bad = []
for dp, dn, fn in os.walk(ROOT):
    dn[:] = [d for d in dn if d not in ('.git', '__pycache__', 'node_modules')]
    for f in fn:
        if not f.endswith('.py'): continue
        p = os.path.join(dp, f)
        raw = open(p, 'rb').read()
        try:
            raw.decode('utf-8')
        except UnicodeDecodeError as e:
            py_bad.append(f + ' (非UTF-8)')
            continue
        try:
            compile(raw, p, 'exec')
        except SyntaxError as e:
            py_bad.append(f + ' (语法错误)')
            continue
        if b'coding' not in raw.split(b'\n')[0] + raw.split(b'\n')[1]:
            py_bad.append(f + ' (缺 coding 声明)')
ck('全部 .py 为 UTF-8 + 语法正确 + 有编码声明', len(py_bad) == 0, f'{len(py_bad)} 个问题')
for f in py_bad[:5]: print('       ' + f)

# ---------- 3. Git 部署规范文件 ----------
head('3. GitHub 部署规范')
for f in ['.gitignore', '.env.example', '.gitattributes', 'README.md', 'requirements.txt']:
    ck(f'{f} 存在', os.path.isfile(os.path.join(ROOT, f)))
ck('.env 未被 Git 跟踪',
   subprocess.run(['git', '-C', ROOT, 'ls-files', '--error-unmatch', '.env'],
                  capture_output=True).returncode != 0)
gi = open(os.path.join(ROOT, '.gitignore'), encoding='utf-8').read()
ck('.gitignore 忽略 .env', '.env' in gi)
ck('.gitignore 忽略 *.db', '*.db' in gi)
ck('.gitignore 忽略 __pycache__', '__pycache__' in gi)
ga = open(os.path.join(ROOT, '.gitattributes'), encoding='utf-8').read()
ck('.gitattributes 无行内注释语法错误', 'eol=crlf #' not in ga)
ck('.gitattributes 覆盖 bat/图片/PDF', all(x in ga for x in ['*.bat', '*.jpg', '*.pdf', '*.mp4']))

# ---------- 4. 密钥扫描 ----------
head('4. 密钥安全')
# 只扫入库文件（.env 已忽略）
tracked = subprocess.run(['git', '-C', ROOT, 'ls-files'], capture_output=True, text=True).stdout.split('\n')
leaks = []
for rel in tracked:
    if not rel.strip(): continue
    p = os.path.join(ROOT, rel)
    if not os.path.isfile(p): continue
    if os.path.getsize(p) > 3 * 1024 * 1024: continue
    try:
        txt = open(p, encoding='utf-8', errors='ignore').read()
    except Exception:
        continue
    for pat, label in [(r'ark-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-\w{5}', '方舟密钥'),
                       (r'sk-[0-9a-f]{32}', 'DeepSeek密钥')]:
        for m in re.findall(pat, txt):
            leaks.append(f'{rel} 含{label}')
ck('入库文件无明文密钥', len(leaks) == 0, f'{len(leaks)} 处泄漏' if leaks else '干净')
for l in leaks[:3]: print('       ' + l)

# ---------- 5. HTML 资源引用有效性 ----------
head('5. HTML 资源引用')
pages = os.path.join(ROOT, 'frontend', 'public', 'pages')
total = okc = 0
miss = []
for f in os.listdir(pages):
    if not f.endswith('.html'): continue
    s = open(os.path.join(pages, f), encoding='utf-8', errors='ignore').read()
    for m in re.finditer(r'(?:src|href|data-poster)\s*=\s*["\']([^"\']+)["\']', s):
        u = m.group(1)
        if re.match(r'^(https?:|data:|#|javascript:|\{\{)', u): continue
        if not re.search(r'\.(jpg|jpeg|png|gif|webp|svg|mp4|webm|ico)$', u, re.I): continue
        total += 1
        # ../ 上跳需相对 pages 解析
        real = os.path.normpath(os.path.join(pages, u))
        if os.path.exists(real): okc += 1
        else: miss.append(f'{f} → {u}')
ck('HTML 本地图片引用全部有效', len(miss) == 0, f'{okc}/{total} 有效')
for x in miss[:6]: print('       ' + x)

# ---------- 6. 代码中无中文路径 ----------
head('6. 代码路径引用')
bad = []
for dp, dn, fn in os.walk(ROOT):
    dn[:] = [d for d in dn if d not in ('.git', '__pycache__', 'node_modules', 'database', 'chroma_knowledge', 'chroma_konwledge')]
    for f in fn:
        if not f.endswith(('.html', '.js', '.py')): continue
        p = os.path.join(dp, f)
        try:
            txt = open(p, encoding='utf-8', errors='ignore').read()
        except Exception:
            continue
        for m in re.finditer(r'["\'`](\.?/?[A-Za-z0-9_\-./]*[\u4e00-\u9fff][^"\'`\s]*[/\\][^"\'`\s]*)["\'`]', txt):
            v = m.group(1)
            if any(k in v for k in ('assets/纹样图', 'chroma_konwledge/豆', 'Batikpattern')):
                bad.append(f'{os.path.relpath(p, ROOT)} → {v}')
ck('代码中无失效的中文目录路径', len(bad) == 0, f'{len(bad)} 处' if bad else '干净')
for b in bad[:5]: print('       ' + b)

# ---------- 7. 服务可启动 + 路由 ----------
head('7. 服务与路由')
try:
    sys.path.insert(0, ROOT)
    import server as S
    c = S.app.test_client()
    routes = ['/', '/pattern-img/buyizu/1.jpg',
              '/database/cultural-product/product-library/ri-yong-xi-lie/1.jpg',
              '/database/batik-pattern/assets/buyizu/diehu-hualing.jpg',
              '/chroma_knowledge/kaili-research/IMG_20260617_103813.jpg',
              '/js/three.module.js', '/jpg/logo.jpg']
    r_ok = 0
    for p in routes:
        r = c.get(p)
        if r.status_code == 200: r_ok += 1
        else: print(f'       [FAIL] {r.status_code} {p}')
    ck(f'关键路由全部 200', r_ok == len(routes), f'{r_ok}/{len(routes)}')
except Exception as e:
    ck('服务可加载', False, str(e)[:120])

# ---------- 汇总 ----------
head('汇总')
print(f'  通过 {len(fails) == 0 and "全部检查" or ""}'.strip())
if fails:
    print(f'  失败项{len(fails)} 个:')
    for f in fails: print('    - ' + f)
else:
    print('  ✅ 全部检查通过，项目可安全上传 GitHub')
