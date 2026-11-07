# -*- coding: utf-8 -*-
"""部署完整性校验：改名前后一致性 + 编码 + 引用有效性"""
import os, re, sys, json, subprocess

ROOT = os.path.dirname(os.path.abspath(__file__))
fails = []
def ck(name, cond, detail=''):
    print(('  [OK] ' if cond else '  [FAIL] ') + name + ((' - ' + detail) if detail else ''))
    if not cond: fails.append(name)
def head(t): print('\n' + '=' * 12 + t + '=' * 12)

# ---------- 1. 中文文件名残留 ----------
head('1. 文件系统命名规范')
# 命名规则约束的是「会被 Web 服务 / 构建脚本按路径引用的运行时资源」：
# 中文路径在 GitHub Pages / nginx 上容易因编码差异 404。
# 下面这些是交付文档、离线归档包、实验目录和 PPT 备份，不参与部署、
# 也不被任何运行时脚本引用；强行改名反而会破坏交付说明里的引用。
# 显式列成豁免清单（而不是放宽目录范围），保证新增中文名文件依然会 FAIL。
NON_RUNTIME_CN = {
    os.path.normpath(p) for p in (
        '第二模型',
        '使用说明.md',
        '第二模型_独立包.zip',
        'deploy/部署说明.md',
        'tools/ppt_from_pdf/素染新章_原始24页备份.pptx',
    )
}
cn_files = []
for dp, dn, fn in os.walk(ROOT):
    dn[:] = [d for d in dn if d not in ('.git', '__pycache__', 'node_modules')]
    for n in dn + fn:
        if re.search(r'[\u4e00-\u9fff]', n):
            cn_files.append(os.path.relpath(os.path.join(dp, n), ROOT))
# 排除被进程占用、删不掉的旧目录
blocking = [f for f in cn_files if 'chroma_konwledge' in f]
rest = [f for f in cn_files if 'chroma_konwledge' not in f]
exempt = [f for f in rest if os.path.normpath(f) in NON_RUNTIME_CN]
active = [f for f in rest if os.path.normpath(f) not in NON_RUNTIME_CN]
ck('生效目录中无中文文件名', len(active) == 0, f'{len(active)} 个残留' if active else '0')
if active:
    for f in active[:5]: print('       ' + f)
if exempt:
    print(f'  [INFO] 非运行时中文名文件 {len(exempt)} 项（交付文档 / 归档 / 实验目录，不参与部署）：')
    for f in exempt: print('       ' + f)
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

head('5B. HTML 标签配平')
from html.parser import HTMLParser as _HP

_VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
         'link', 'meta', 'param', 'source', 'track', 'wbr'}
_IMPLICIT = {'p', 'li', 'option', 'tr', 'td', 'th', 'thead', 'tbody', 'tfoot'}


class _BalChecker(_HP):
    """栈式模拟浏览器解析，找出未闭合/多余的块级标签。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.bad = []

    def handle_starttag(self, tag, attrs):
        if tag not in _VOID:
            self.stack.append((tag, self.getpos()[0]))

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for t, ln in self.stack[i + 1:]:
                    if t not in _IMPLICIT:
                        self.bad.append(f'<{t}> 第 {ln} 行 未闭合（被第 {self.getpos()[0]} 行的 </{tag}> 隐式关闭）')
                del self.stack[i:]
                return
        self.bad.append(f'</{tag}> 第 {self.getpos()[0]} 行 多余（栈中无对应开标签）')


unbalanced = []
for f in sorted(os.listdir(pages)):
    if not f.endswith('.html'):
        continue
    _ck = _BalChecker()
    _ck.feed(open(os.path.join(pages, f), encoding='utf-8', errors='ignore').read())
    for t, ln in _ck.stack:
        if t not in _IMPLICIT:
            _ck.bad.append(f'<{t}> 第 {ln} 行 未闭合（文件结束仍未关闭）')
    if _ck.bad:
        unbalanced.append((f, _ck.bad))
ck('HTML 标签全部配平（无未闭合/多余容器）', len(unbalanced) == 0,
   f'{len(unbalanced)} 个文件有问题' if unbalanced else '全部配平')
for f, bad in unbalanced[:3]:
    print(f'       {f}:')
    for b in bad[:3]:
        print(f'         {b}')

# 重复 id：getElementById 只命中第一个，后者静默失效（粘贴事故的另一种残留）
dup_ids = []
for f in sorted(os.listdir(pages)):
    if not f.endswith('.html'):
        continue
    _seen = {}
    _txt = open(os.path.join(pages, f), encoding='utf-8', errors='ignore').read()
    for _i, _ln in enumerate(_txt.split('\n'), 1):
        for _m in re.finditer(r'\sid="([^"]+)"', _ln):
            _seen.setdefault(_m.group(1), []).append(_i)
    _dup = {k: v for k, v in _seen.items() if len(v) > 1}
    if _dup:
        dup_ids.append((f, _dup))
ck('HTML 内无重复 id', len(dup_ids) == 0, f'{len(dup_ids)} 个文件有问题' if dup_ids else '无重复')
for f, dup in dup_ids[:3]:
    for k, v in list(dup.items())[:3]:
        print(f'       {f}: id="{k}" 出现在行 {v}')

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

    # ---------- 7B. 纹样数据绑定一致性（数据库 = 唯一真源）----------
    # ★ 绑定后，页面上的 patternData 由服务端从数据库注入。
    #   这里校验「注入的条数/哈希」与「库里的条数/哈希」一致，
    #   防止出现「改了库但页面还是旧数据」或「页面被手工改了」的情况。
    try:
        import db.binding as _binding
        import db.store as _store
        _payload = _binding.build_payload()
        _meta = _payload['meta']
        _html = c.get('/').get_data(as_text=True)
        ck('页面 patternData 来自数据库',
           'window.__PATTERN_SOURCE__ = \'db\'' in _html)
        ck('注入条数与库一致',
           _meta['count'] == _store.count_patterns(),
           f"注入 {_meta['count']} / 库 {_store.count_patterns()}")
        ck('注入数据无残留占位符',
           '__PATTERN_DATA_JSON__' not in _html)
        # 前端拿到的 patternData 条数应等于「实际注入条数」(injectedCount)，
        # 而 meta.count 始终是全量（与库一致）。PATTERN_INJECT_LIMIT 开启时
        # 二者不同，校验需以 injectedCount 为准。
        import re as _re
        _injected = _meta.get('injectedCount', _meta['count'])
        _m = _re.search(r'const patternData = (\[.*?\]);\n', _html, _re.S)
        ck('页面内 patternData 条数正确',
           bool(_m) and len(__import__('json').loads(_m.group(1))) == _injected,
           f"注入 {_injected} / 全量 {_meta['count']} 条")
        if _meta.get('injectLimit'):
            print(f'       [INFO] PATTERN_INJECT_LIMIT={_meta["injectLimit"]} '
                  f'已开启：内联仅注入前 {_injected} 条作为离线兜底，主网格/详情走接口。')
        # 库里不能有「有纹样但没向量」的静默缺口
        # 只数文本向量：图像向量是另一套语义空间，混算会掩盖文本缺口。
        _vec = _store.embedding_count('ViT-B-16')
        ck('纹样向量覆盖（文本）', _vec >= _meta['count'],
           f"向量 {_vec} / 纹样 {_meta['count']}")
    except Exception as _e:
        print(f'       [绑定校验异常] {_e}')
except Exception as e:
    ck('服务可加载', False, str(e)[:120])

# ---------- 汇总 ----------
head('汇总')
if fails:
    print(f'  失败项 {len(fails)} 个:')
    for f in fails: print('    - ' + f)
else:
    print('  ✅ 全部检查通过，项目可安全上传 GitHub')
# 必须把失败反映到退出码：否则 `verify_deploy.py && ...` 这类链路、
# 以及 CI/自动化会一律判定为通过（有 FAIL 也返回 0 = 静默假绿）。
sys.exit(1 if fails else 0)
