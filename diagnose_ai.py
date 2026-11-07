# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_FAILED = 0


def ok(name: str, passed: bool = True, detail: str = "") -> None:
    """打印一条检查结果，并累计失败数。"""
    global _FAILED
    if not passed:
        _FAILED += 1
    flag = "  [OK]   " if passed else "  [FAIL] "
    print(flag + name + ((" - " + detail) if detail else ""))


def head(title: str) -> None:
    print("\n" + title)


# ==================== 1. 依赖与配置 ====================
head("=== 1. 依赖与配置 ===")
try:
    import server
    ok("server.py 可导入")
except Exception as exc:                     # noqa: BLE001
    ok("server.py 导入失败", False, str(exc)[:160])
    sys.exit(1)

try:
    import requests  # noqa: F401
    ok("requests 可用")
except Exception as exc:                     # noqa: BLE001
    ok("requests 缺失", False, str(exc))
    sys.exit(1)

key = os.getenv("ARK_API_KEY") or os.getenv("VOLC_SK") or os.getenv("VOLC_AK")
ok("方舟密钥已配置", bool(key), (key[:12] + "...") if key else "缺失（生图必然失败）")
if key:
    ok("密钥为 ark- 开头", key.startswith("ark-"),
       "" if key.startswith("ark-") else "AK:SK 拼接会直接 401")
ok("DeepSeek 语义增强",
   server._deepseek_enhancer is not None,
   "已启用" if server._deepseek_enhancer is not None else "未启用（规则模板打底，不影响出图）")


# ==================== 2. 超时口径是否自洽 ====================
head("=== 2. 超时口径（事故 ② 的直接原因）===")
worst = server.worst_case_seconds()
rec = server.recommended_channel_timeout()
print("  语义增强       : %.0fs" % (server.PROMPT_LLM_TIMEOUT if server._deepseek_enhancer else 0))
print("  单次生图 POST  : %.0fs" % server.SEEDREAM_TIMEOUT)
print("  图片下载       : %.0fs" % server.IMAGE_DOWNLOAD_TIMEOUT)
print("  质检重试        : %d 次（共 %d 次尝试）"
      % (server.IMAGE_QUALITY_RETRY, 1 + max(0, server.IMAGE_QUALITY_RETRY)))
print("  → 最坏业务耗时 : %.0fs" % worst)
print("  → 建议 channel_timeout : %ds" % rec)

# 前端 fetch 超时：直接读 index.html，确保它大于后端最坏耗时
try:
    _html = os.path.join(server.PUBLIC_DIR, "index.html")
    with open(_html, "r", encoding="utf-8") as fp:
        _src = fp.read()
    _m = re.search(r"let FETCH_TIMEOUT_MS\s*=\s*(\d+)", _src)
    if _m:
        _fe = int(_m.group(1)) / 1000.0
        ok("前端 fetch 超时 > 后端最坏耗时", _fe > worst,
           "前端 %.0fs vs 后端 %.0fs%s" % (_fe, worst,
                                           "" if _fe > worst else "  ← 前端会先掐断请求"))
        # 探活上调逻辑：前端会按后端上报值上调，这里确认代码里确实有
        ok("前端探活后按后端口径上调超时",
           "worstCaseSeconds" in _src and "need > FETCH_TIMEOUT_MS" in _src)
        ok("前端探活校验服务标识",
           "srxz-ai" in _src and "/api/ai/health" in _src)
        ok("前端不再直接用 r.json()", "r.json()" not in _src.split("function readJsonResponse")[1][:200],
           "必须 r.text() 后手动解析，否则报错永远是同一句天书")
    else:
        ok("在 index.html 中找到 FETCH_TIMEOUT_MS", False, "正则未匹配，请人工确认")
except Exception as exc:                     # noqa: BLE001
    ok("读取 index.html 检查前端超时", False, str(exc)[:120])

# WSGI 层通道超时是否已对齐（生产路径才生效）
try:
    import wsgi
    _ct = getattr(wsgi, "_CHANNEL_TIMEOUT", None)
    ok("wsgi.py channel_timeout > 最坏耗时", bool(_ct and _ct > worst),
       "wsgi=%ss vs 后端最坏 %.0fs" % (_ct, worst))
except Exception as exc:                     # noqa: BLE001
    ok("导入 wsgi.py 检查 channel_timeout", False, str(exc)[:120])


# ==================== 2.5 前端脚本语法 + 通道调用方式 ====================
# index.html 是超大单文件 SPA：一个未声明的变量、一处多余的大括号，
# 就能让整个 AI 生成功能静默失效，而浏览器只会在控制台报一行错。
# 这里把被改动的两个函数切出来交给 node 做真实语法解析。
head("=== 2.5 前端脚本语法（index.html）===")


def _extract_js_function(src: str, name: str) -> str:
    """从 HTML 里按大括号配平切出整个函数体（字符串/模板串/注释感知）。"""
    start = src.index("function " + name + "(")
    i, depth, n = src.index("{", start), 0, len(src)
    in_str, quote, esc, in_lc, in_bc = False, "", False, False, False
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if in_lc:
            if ch == "\n":
                in_lc = False
        elif in_bc:
            if ch == "*" and nxt == "/":
                in_bc = False
                i += 1
        elif in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
        elif ch == "/" and nxt == "/":
            in_lc = True
            i += 1
        elif ch == "/" and nxt == "*":
            in_bc = True
            i += 1
        elif ch in ('"', "'", "`"):
            in_str, quote = True, ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1
    raise ValueError("大括号未配平，函数可能被截断")


_js_src = ""          # 供后续各节复用；读取失败时保持为空串，避免 NameError
try:
    with open(os.path.join(server.PUBLIC_DIR, "index.html"), "r", encoding="utf-8") as fp:
        _js_src = fp.read()

    _chunks = []
    for _fn in ("generateAi", "tryCloudAiFallback"):
        try:
            _chunks.append(_extract_js_function(_js_src, _fn))
            ok("切出前端函数 %s" % _fn)
        except ValueError as exc:
            ok("切出前端函数 %s" % _fn, False, str(exc))

    if _chunks:
        _out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            ".workbuddy", "tmp", "syntax_check.js")
        os.makedirs(os.path.dirname(_out), exist_ok=True)
        with open(_out, "w", encoding="utf-8") as fp:
            fp.write("\n".join(_chunks) + "\n")

        _node = os.getenv("NODE_BIN") or (
            r"C:\Users\yueyue\.workbuddy\binaries\node\versions\22.22.2-6\node.exe")
        if os.path.isfile(_node) or shutil.which(_node):
            import subprocess
            _r = subprocess.run([_node, "--check", _out], capture_output=True, text=True)
            ok("node --check 语法通过", _r.returncode == 0,
               (_r.stderr or "").strip()[:200] if _r.returncode else "%d 个函数" % len(_chunks))
        else:
            print("  [SKIP] 未找到 node，跳过语法解析（不影响结论）")

    _bare = re.findall(r"fetch\(\s*'/api/", _js_src)
    _uses = len(re.findall(r"fetch\(\s*apiUrl\(", _js_src))
    ok("接口调用统一走 apiUrl()", not _bare and _uses >= 5,
       "裸同源 %d 处；走 apiUrl() %d 处" % (len(_bare), _uses))
    ok("页面级多后端候选探测",
       "BACKEND_ORIGINS" in _js_src or "resolveApiBase" in _js_src)
    ok("找不到后端时给出可操作指引", "showBackendHelp" in _js_src)

    _js_dir = os.path.join(server.PUBLIC_DIR, "js")
    _js_files = []
    if os.path.isdir(_js_dir):
        for _root, _dirs, _files in os.walk(_js_dir):
            for _f in sorted(_files):
                if _f.endswith((".js", ".mjs")):
                    _js_files.append(os.path.join(_root, _f))
    _js_bare = []
    for _p in _js_files:
        try:
            with open(_p, "r", encoding="utf-8", errors="ignore") as fp:
                for _i, _line in enumerate(fp, 1):
                    if re.search(r"""fetch\s*\(\s*['"`]/api/""", _line):
                        _js_bare.append("%s:%d"
                                        % (os.path.relpath(_p, server.PUBLIC_DIR), _i))
        except OSError:
            continue
    ok("js/ 下的接口调用也统一走 apiUrl()", not _js_bare,
       "扫描 %d 个模块，裸同源 %d 处"
       % (len(_js_files), len(_js_bare))
       + ("：" + "、".join(_js_bare[:5]) if _js_bare else ""))

    # 光有「裸同源 0 处」还不够。若模块里定义了 api() 薄封装却**根本没接上**，
    # 而接口地址又被拼成了不含 '/api/' 字面量的形式（例如 fetch(base + P)），
    # 上面那条扫描就会漏掉、永远显示绿 —— 正是「定义了没接上」的假绿。
    # 故再加一条正向断言：模块里必须真的出现「经 api() 调接口」。
    # 实测 print3d-studio.js 有 3 处：/api/carve/presets、/board、/stl。
    _js_api_calls = 0
    for _p in _js_files:
        try:
            with open(_p, "r", encoding="utf-8", errors="ignore") as fp:
                _js_api_calls += len(
                    re.findall(r"""\bapi\s*\(\s*['"`]/api/""", fp.read()))
        except OSError:
            continue
    ok("js/ 模块确实经 api() 调接口（而非只定义不接）", _js_api_calls >= 3,
       "经 api() 的接口调用 %d 处（3D 刻板模块应为 3：presets / board / stl）"
       % _js_api_calls)
except Exception as exc:                     # noqa: BLE001
    ok("前端脚本语法检查", False, str(exc)[:160])


# ==================== 3. 路由与方法是否如前端所期 ====================
head("=== 3. 路由契约（事故 ③ 的直接原因）===")
_rules = {}
for _r in server.app.url_map.iter_rules():
    _rules[str(_r)] = sorted(_r.methods - {"HEAD", "OPTIONS"})
for _path, _methods in (
    ("/api/ai/health", ["GET"]),
    ("/api/generate-image", ["POST"]),
    ("/api/ai/prompt-options", ["GET"]),
    ("/api/ai/prompt-preview", ["POST"]),
    ("/api/ai/patterns", ["GET"]),
):
    _got = _rules.get(_path)
    ok("路由 %s %s" % (_path, "/".join(_methods)),
       bool(_got) and set(_methods) <= set(_got), "实际 %s" % (_got or "不存在"))


# ==================== 4. 离线接口实测（不触网） ====================
head("=== 4. 离线接口实测（不触网、不消耗额度）===")
_client = server.app.test_client()

_r = _client.get("/api/ai/health")
_d = _r.get_json() or {}
ok("GET /api/ai/health → 200", _r.status_code == 200 and _d.get("service") == "srxz-ai",
   "HTTP %s service=%s" % (_r.status_code, _d.get("service")))
print("       上报口径：worstCaseSeconds=%s，recommendedChannelTimeout=%s"
      % (_d.get("worstCaseSeconds"), _d.get("recommendedChannelTimeout")))

# 关键：未知 /api/* 必须返回 JSON，而不是 Flask 默认的 HTML 或空体
_r = _client.get("/api/ai/definitely-not-exist")
_ctype = _r.headers.get("Content-Type", "")
_d = _r.get_json(silent=True)
ok("未知 /api/* 返回 JSON 404（而非 HTML/空体）",
   _r.status_code == 404 and isinstance(_d, dict) and "json" in _ctype.lower(),
   "HTTP %s type=%s body=%s" % (_r.status_code, _ctype, (_r.get_data(as_text=True) or "")[:60]))

_r = _client.post("/api/ai/health")
_d = _r.get_json(silent=True)
ok("方法错误返回 JSON 405", _r.status_code == 405 and isinstance(_d, dict),
   "HTTP %s body=%s" % (_r.status_code, (_r.get_data(as_text=True) or "")[:60]))

_r = _client.post("/api/generate-image", json={"prompt": "", "size": "2K"})
_d = _r.get_json(silent=True)
ok("空提示词 → 400 JSON（不浪费生图额度）",
   _r.status_code == 400 and isinstance(_d, dict) and _d.get("msg"),
   "code=%s msg=%s" % ((_d or {}).get("code"), (_d or {}).get("msg")))

# 只编译不出图：把「真正送给模型的提示词」打出来，便于人工判断质量
# ★ enhance=False 是刻意的：本节承诺「不触网、不消耗额度」，
#   而语义增强会真的调 DeepSeek。要验证增强效果请用 --live 或手工调接口。
_r = _client.post("/api/ai/prompt-preview", json={
    "prompt": "苗族蝴蝶纹",
    "ethnic": "苗族",
    "color": "#1B3A5C",
    "strength": 70,
    "size": "2K",
    "enhance": False,
})
_d = (_r.get_json() or {}).get("data") or {}
if _r.status_code == 200 and _d.get("prompt"):
    print("  --- 编译后的提示词（%d 字符，模式=%s，民族=%s，增强=%s）---"
          % (len(_d["prompt"]), _d.get("mode"), _d.get("ethnic"), _d.get("enhanced")))
    print("  " + _d["prompt"])
    print("  九层块：%s" % " / ".join(_d.get("blocks", {}).keys()))
    print("  引擎提示：%s" % ("；".join(_d.get("warnings") or []) or "无"))
    ok("提示词编译成功且含九层结构", len(_d.get("blocks", {})) >= 6)
else:
    ok("提示词编译", False, "HTTP %s %s" % (_r.status_code, (_r.get_data(as_text=True) or "")[:120]))


# ==================== 4.5 传统版样库（各民族的真实纹样） ====================
head("=== 4.5 传统版样库：民族覆盖 / 匹配 / 注入 ===")

_st = server.ai_studio.pattern_stats()
ok("版样库可加载（源：%s）" % os.path.basename(_st.get("source") or "?"),
   _st.get("loaded") and not _st.get("error"),
   "%d 条 / %d 民族%s" % (_st.get("count", 0), _st.get("ethnicCount", 0),
                          ("（错误：%s）" % _st["error"]) if _st.get("error") else ""))
ok("版样库覆盖 >=40 个民族（「各个民族配置好相应传统纹样」的底线）",
   _st.get("ethnicCount", 0) >= 40, "%d" % _st.get("ethnicCount", 0))
_missing = [k for k, v in (_st.get("byEthnic") or {}).items() if not v]
ok("没有配到纹样的民族", not _missing, ",".join(_missing) or "无")

# 「用户输入简单描述 → 确定版样」这条链路必须真的能跑通
_hits = server.ai_studio.match_pattern("蝴蝶纹的手帕", "布依族")
ok("简短描述能确定到具体版样",
   bool(_hits) and bool(_hits[0]["record"].get("name")),
   (_hits[0]["record"]["name"] + "（匹配度 %s）" % _hits[0]["score"]) if _hits else "无命中")

_r = _client.post("/api/ai/prompt-preview", json={"prompt": "太阳纹", "ethnic": "侗族",
                                                  "enhance": False})
_d = (_r.get_json() or {}).get("data") or {}
_pat = _d.get("pattern") or {}
ok("已确定版样随响应返回（前端据此展示）",
   bool(_pat.get("name")), "民族·版样 = %s · %s（%s·%s）"
   % (_pat.get("ethnicity"), _pat.get("name"), _pat.get("category"), _pat.get("craft")))
print("  版样锚点块：%s" % (_d.get("blocks", {}).get("pattern", "")[:150] or "（未命中）"))

_r = _client.get("/api/ai/patterns?ethnic=%E4%BE%97%E6%97%8F&limit=5")
_d = (_r.get_json() or {}).get("data") or {}
ok("GET /api/ai/patterns 可用",
   _r.status_code == 200 and len(_d.get("patterns") or []) == 5,
   "该民族共 %s 条，返回 %s 条" % (_d.get("total"), _d.get("count")))
for _p in (_d.get("patterns") or [])[:3]:
    print("   · %-14s %-4s %-6s %s" % (_p.get("name"), _p.get("category"),
                                       _p.get("craft"), "、".join(_p.get("features") or [])[:40]))

# 前端拿不到后端时也必须能优雅降级：接口不可达 → 保留静态民族选项 + 版样区给提示
_js_ok = all(k in _js_src for k in ("loadAiOptions", "loadAiPatterns", "selectAiPatternAt",
                                    "renderAiPatternResult", "aiPatternPicked"))
ok("前端已接入版样选择器（加载/自动匹配/手动指定/结果展示）", _js_ok,
   "缺少：" + ",".join(k for k in ("loadAiOptions", "loadAiPatterns", "selectAiPatternAt",
                                   "renderAiPatternResult", "aiPatternPicked") if k not in _js_src)
   if not _js_ok else "")
ok("前端版样请求统一走 apiUrl()（不写死同源路径）",
   "apiUrl('/api/ai/patterns" in _js_src)


# ==================== 5. 真实监听进程身份（事故 ① 的直接原因） ====================
head("=== 5. 端口 %d 上跑的到底是谁 ===" % server.PORT)
_addr = ("127.0.0.1", server.PORT)
_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
_sock.settimeout(1.5)
_listening = _sock.connect_ex(_addr) == 0
_sock.close()
ok("端口 %d 有服务在监听" % server.PORT, _listening,
   "未监听：请先运行 start_server.bat" if not _listening else "")
if _listening:
    try:
        _resp = requests.get("http://127.0.0.1:%d/api/ai/health" % server.PORT, timeout=5)
        _body = _resp.text or ""
        try:
            _json = json.loads(_body)
        except Exception:                    # noqa: BLE001
            _json = {}
        _is_ours = _json.get("service") == "srxz-ai"
        ok("端口上的服务是本项目后端", _is_ours,
           "service=%s" % _json.get("service") if _is_ours
           else "HTTP %s，响应前 80 字：%s  ← 地址不是本项目，前端必然报 JSON 解析错"
                % (_resp.status_code, _body[:80]))
    except Exception as exc:                 # noqa: BLE001
        ok("端口上的服务是本项目后端", False, "请求失败：%s" % str(exc)[:100])
else:
    print("  （未监听，跳过身份校验；浏览器此时访问 /api/* 只会拿到连接失败）")


# ==================== 6. 可选：真实出图 ====================
_live = "--live" in sys.argv
head("=== 6. 端到端真实出图 ===")
if not _live:
    print("  已跳过（会消耗 1 次生图额度）。需要时加 --live：")
    print("    %s diagnose_ai.py --live" % os.path.basename(sys.executable))
elif not key:
    ok("真实出图", False, "未配置方舟密钥，无法出图")
else:
    _t0 = time.time()
    _r = _client.post("/api/generate-image", json={
        "prompt": "苗族蝴蝶纹", "ethnic": "苗族",
        "color": "#1B3A5C", "strength": 70, "size": "2K",
    })
    _el = time.time() - _t0
    _d = _r.get_json(silent=True) or {}
    _b64 = ((_d.get("data") or {}).get("b64") or "")
    _mb = len(_b64) * 0.75 / 1024 / 1024
    _q = (_d.get("data") or {}).get("quality") or {}
    _eng = (_d.get("data") or {}).get("engine") or {}
    print("  HTTP %s  code=%s  %.1fs  图片 %.2fMB  模型=%s  尝试=%s  质检=%s"
          % (_r.status_code, _d.get("code"), _el, _mb, _eng.get("model"),
             _eng.get("attempts"), _q.get("passed")))
    ok("真实出图成功", _r.status_code == 200 and bool(_b64), _d.get("msg") or "")
    if _b64:
        ok("出图耗时在口径内（< %.0fs）" % worst, _el < worst, "%.1fs" % _el)
        ok("质检通过", bool(_q.get("passed")),
           "问题：%s" % "；".join(_q.get("issues") or []) if not _q.get("passed") else "")


# ==================== 7. 结论 ====================
head("=== 7. 结论 ===")
if _FAILED == 0:
    print("  ✔ 全部检查通过，后端链路自洽。")
    print("    若浏览器仍报 \"Unexpected end of JSON input\"，按顺序确认：")
    print("      1) 地址栏必须是 http://127.0.0.1:%d（或本机局域网 IP + 该端口），" % server.PORT)
    print("         不要用静态预览服务器 / 别的项目端口打开 index.html；")
    print("      2) F12 网络面板点开 /api/ai/health，看响应里有没有 \"service\":\"srxz-ai\"；")
    print("      3) 生图过程中别切民族/颜色，并发令牌变更会丢弃已完成的图。")
else:
    print("  ✘ 有 %d 项未通过，按上面的 [FAIL] 逐条处理即可。" % _FAILED)
    print("    常见对应关系：")
    print("      · 端口未监听            → 先跑 start_server.bat")
    print("      · 端口服务不是本项目    → 换端口（.env 里 PORT）或关掉占用进程")
    print("      · 前端超时 < 后端最坏耗时 → 前端会先掐断，必须以后端口径为准")
    print("      · 密钥缺失 / ModelNotOpen → 到 console.volcengine.com/ark 开通 Seedream")

print("")
sys.exit(1 if _FAILED else 0)
