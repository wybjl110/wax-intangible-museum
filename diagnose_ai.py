# -*- coding: utf-8 -*-
"""AI工坊生图链路诊断：分层定位问题出在前端还是后端

用法： cd D:/webui/SRXZ && <venv>/Scripts/python.exe diagnose_ai.py
"""
import sys, os, time, json
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def ok(name, passed=True, detail=''):
    """ok('名称') / ok('名称', True, '详情')"""
    flag = '  [OK] ' if passed else '  [FAIL] '
    print(flag + name + ((' - ' + detail) if detail else ''))
def head(t): print('\n' + t)

head('=== 1. 依赖检查 ===')
try:
    import server
    ok('server.py 可导入')
except Exception as e:
    ok('server.py 导入失败', False, str(e)[:120])
    sys.exit(1)

try:
    import requests, base64
    ok('requests 可用')
except Exception as e:
    ok('requests 缺失', False, str(e))
    sys.exit(1)

head('=== 2. 密钥配置 ===')
key = os.getenv('ARK_API_KEY') or os.getenv('VOLC_SK') or os.getenv('VOLC_AK')
ok('密钥已配置', bool(key), key[:12] + '...' if key else '缺失')
ok('密钥为 ark- 开头', bool(key and key.startswith('ark-')))
ok('模型配置', bool(os.getenv('IMAGE_MODEL_NAME')), os.getenv('IMAGE_MODEL_NAME', '(未配)'))
ok('尺寸配置', bool(os.getenv('IMAGE_SIZE')), os.getenv('IMAGE_SIZE', '(未配)'))

head('=== 3. 后端接口实测（3 次）===')
c = server.app.test_client()
results = []
for i, p in enumerate(['苗族蝴蝶纹', '侗族鼓楼纹', '藏族唐卡纹']):
    t = time.time()
    try:
        r = c.post('/api/generate-image', json={'prompt': p, 'size': os.getenv('IMAGE_SIZE', '2K')})
        el = time.time() - t
        d = r.get_json() or {}
        code = d.get('code')
        b64 = (d.get('data') or {}).get('b64', '') or ''
        results.append((el, code, len(b64)))
        print('  第%d次 %-8s %5.1fs  HTTP %s  code=%s  图片 %.2fMB'
              % (i + 1, p, el, r.status_code, code, len(b64) * 0.75 / 1024 / 1024))
    except Exception as e:
        print('  第%d次 %-8s 异常: %s' % (i + 1, p, str(e)[:100]))
        results.append((0, 'EXC', 0))

success = [x for x in results if x[1] == 200 and x[2] > 0]
ok('至少 1 次成功', bool(success), '%d/3 成功' % len(success))
avg = sum(x[0] for x in success) / len(success) if success else 0
ok('平均耗时 < 60s', avg < 60, '%.1fs' % avg)
max_mb = max([x[2] for x in success]) * 0.75 / 1024 / 1024 if success else 0
ok('响应体 < 5MB', max_mb < 5, '%.2fMB' % max_mb)

head('=== 4. 结论 ===')
if success:
    print('  ✔ 后端豆包生图完全正常。')
    print('    若页面仍失败，问题在浏览器侧，请按以下顺序排查：')
    print('    1) 必须用 http://127.0.0.1:5000 访问，不能双击打开 index.html（file:// 协议无法访问后端）')
    print('    2) 生成过程中不要切换页面/民族/颜色，那些操作会改变并发令牌导致结果被丢弃')
    print('    3) 打开 F12 控制台看 [AI工坊] 开头的日志，里面是真实错误原因')
    print('    4) 若提示「云端通道不可达」，说明已降级到 pollinations，该域名在当前网络不通，')
    print('       请确认后端可用以走豆包通道')
else:
    print('  ✘ 后端生图失败，请按以下顺序处理：')
    for i, (el, code, n) in enumerate(results):
        if code != 200:
            print('    第%d次 code=%s（%.1fs）' % (i + 1, code, el))
    print('    - 若 code=500 且提示 ModelNotOpen：去 console.volcengine.com/ark 模型广场开通 Seedream 生图')
    print('    - 若超时：方舟侧排队过久，可把 .env 的 IMAGE_SIZE 改成 1K 提速')
    print('    - 若 code=400：提示词触发内容安全策略，换描述再试')

print('')
