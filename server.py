# -*- coding: utf-8 -*-
import os
import re
import time
from urllib.parse import urlparse
import sys
import json
import base64
import sqlite3
import hashlib
import secrets
import threading
import gzip
from datetime import datetime
import requests
from flask import Flask, request, send_from_directory, jsonify, abort
from flask_cors import CORS
from openai import OpenAI

# ==================== 配置加载 ====================
# 本地开发：自动读取同目录 .env 文件（需 pip install python-dotenv）
# Vercel 部署：.env 不会上传，请在 Vercel 后台 Settings -> Environment Variables 配置同名变量
# ⚠️ 路径必须锚定到本文件所在目录：计划任务/看门狗可能用 System32 等 cwd 启动本进程，
#    load_dotenv() 默认从工作目录找 .env，找不到就会静默降级 SQLite（2026-12-09 事故）。
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass  # 未安装 python-dotenv 时，退回使用系统环境变量

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_DIR = os.path.join(BASE_DIR, "frontend", "public", "pages")

# ---------- SQLite 业务数据存储（用户 / 留言） ----------
DB_FILE = os.path.join(BASE_DIR, "srxz.db")


def _get_db():
    """获取 SQLite 连接（行工厂返回 dict，便于 jsonify）"""
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def _init_db():
    """建表：users / messages（幂等，可重复调用）"""
    conn = _get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            phone TEXT DEFAULT '',
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            type TEXT DEFAULT '',
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()


def _hash_password(pwd):
    """密码哈希：salt + sha256（无需额外依赖，防明文存储）"""
    salt = secrets.token_hex(16)
    return salt + "$" + hashlib.sha256((salt + pwd).encode("utf-8")).hexdigest()


def _verify_password(pwd, stored):
    """校验密码：stored 形如 salt$hash"""
    try:
        salt, h = stored.split("$", 1)
    except ValueError:
        return False
    return secrets.compare_digest(h, hashlib.sha256((salt + pwd).encode("utf-8")).hexdigest())


_init_db()

# ========== 3D 刻板引擎（可选依赖：缺 trimesh 只影响其自检，不影响服务） ==========
# 必须在 CORS(app) 之前导入：CORS 要取其响应头名单配 expose_headers。
try:
    import board_engine
except Exception as _be_err:      # noqa: BLE001
    board_engine = None
    print(f"[warn] 刻板引擎未加载: {_be_err}")

# ========== 纹样检索（可选模块：缺依赖时只剩 /api/search/health 可用） ==========
# 模块内部对 chinese-clip / faiss / pymysql 都是软依赖：
# 缺任何一个都只降级对应能力（向量检索 → 关键词匹配），服务不会挂。
try:
    import pattern_search
except Exception as _ps_err:      # noqa: BLE001
    pattern_search = None
    print(f"[warn] 纹样检索模块未加载: {_ps_err}")

# ========== 非遗数据治理流水线（采集→核验→归档，可选模块）==========
# 三区表建在 db/srxz_search.db（或 DB_URL 指向的 MySQL），与检索层共用存储。
# 缺依赖/配置错误只告警不阻塞主服务；路由在下面 register(app) 挂载。
try:
    import governance as governance_module
except Exception as _gov_err:     # noqa: BLE001
    governance_module = None
    print(f"[warn] 治理流水线模块未加载: {_gov_err}")

# ========== 安全子系统（限流 / CSRF / 校验 / 签名 / 上传）============
# 全部是**软依赖**：导入失败只是少了这些防护，服务照常启动
# （但会在日志里明确告警，不静默）。
try:
    import security as security_module
except Exception as _sec_err:      # noqa: BLE001
    security_module = None
    print(f"[warn] 安全子系统未加载: {_sec_err}")

# ========== 鉴权（JWT + Refresh Token）============
# ★ 必须在下面那两条旧的 /api/auth/* 路由**之前**挂载？
#   不 —— Flask 同一路径（相同 method）后注册的路由生效，
#   所以本模块的 register() 要放在**旧路由定义之后**，
#   才会覆盖它们（Flask 用 url_map 匹配，第一个匹配到的赢，
#   但同 method 同 path 时 werkzeug 取**最后**注册的）。
#   实测确认：Flask 2.3 同 rule 同 endpoint 不同视图时，后者优先。
try:
    import auth as auth_module
except Exception as _auth_err:     # noqa: BLE001
    auth_module = None
    print(f"[warn] 鉴权模块未加载: {_auth_err}")

app = Flask(__name__, static_folder=PUBLIC_DIR)

# ========== CORS ==========
# ★ 为什么不用默认的 CORS(app)：
#   1. 鉴权要用 Refresh Token（HttpOnly Cookie）→ 必须 supports_credentials=True
#   2. ★ 浏览器规定：Allow-Origin 为 "*" 时**不允许**带凭据的跨域请求，
#      必须回显具体的 origin。所以要按请求的 Origin 动态回显。
#   3. 跨域 + 凭据 = 允许攻击者从任意站点发带 Cookie 的请求 → 必须做白名单。
#
# 白名单来源：CORS_ORIGINS 环境变量（逗号分隔）+ 内置的本地开发地址。
# 未配置 CORS_ORIGINS 时**只允许同源**（不反射任何 Origin）—— 安全默认值。
_CORS_ALLOW_LIST = [
    o.strip().rstrip("/")
    for o in (os.getenv("CORS_ORIGINS") or "").split(",")
    if o.strip()
]
# 本地开发常见来源（file:// 打开时 origin 为 null，用 localhost 兜底）
_LOCAL_ORIGINS = ("http://127.0.0.1:5000", "http://localhost:5000",
                  "http://127.0.0.1", "http://localhost")


def _cors_origin_receiver(origin, req_method=None):
    """按请求 Origin 决定回显哪个值。返回 None = 不加 CORS 头（浏览器会拦）。"""
    if not origin:
        return None                      # 同源请求，不需要 CORS 头
    o = origin.rstrip("/")
    if o in _CORS_ALLOW_LIST or o in _LOCAL_ORIGINS:
        return o
    # ★ 未在白名单里 → 不反射。
    #   同源部署（页面与后端同域名）时 Origin 就是自己的域名，
    #   这种情况其实走的是同源请求，不会带 Origin 头，也不受影响。
    return None


# flask-cors 6.x 的 origins 只接受列表/正则/字符串（不支持回调），
# 而跨域 + 凭据必须「按请求 Origin 精确回显」（不能回 *），
# 所以这里：正则匹配放行常见来源，其余交给下面的 after_request 精确处理。
CORS(app,
     expose_headers=list(getattr(board_engine, "EXPOSE_HEADERS", ())),
     supports_credentials=True,          # ★ 让浏览器带上 Refresh Cookie
     origins=re.compile(r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|null)$"))

# ★ CORS 白名单共享给 CSRF 模块 —— 两处必须是同一份，
#   否则会出现「CORS 放行但 CSRF 拒绝」或反过来的诡异不一致。
app._srxz_cors_origins = sorted(set(_CORS_ALLOW_LIST) | set(_LOCAL_ORIGINS))

# ★ 精确的跨域白名单（flask-cors 的正则只是粗筛，这里才是最终裁决）
_CORS_EXACT = {
    o.rstrip("/") for o in _CORS_ALLOW_LIST
}


def _append_vary(resp, value):
    """往 Vary 里追加一项，而不是覆盖。

    ★ 两个 after_request 都要改 Vary（CORS 加 Origin、压缩加 Accept-Encoding），
      早先 CORS 钩子直接赋值 `Vary: Origin` 会把另一个抹掉，导致缓存
      把 gzip / 明文响应混在一起。统一走追加，顺序无关。
    """
    parts = [p.strip() for p in resp.headers.get("Vary", "").split(",") if p.strip()]
    if value not in parts:
        parts.append(value)
        resp.headers["Vary"] = ", ".join(parts)


@app.after_request
def _apply_cors_credentials(resp):
    """
    按请求 Origin 精确设置 CORS 凭据相关响应头。

    ★ 为什么需要它：
      · 浏览器规定 Allow-Origin 不能是 "*"（当请求带凭据时）
      · 跨域 + 凭据意味着任意站点都能用用户的 Cookie 发请求 → 必须白名单
      · 白名单里的 origin → 回显它 + Allow-Credentials: true
      · 不在白名单 → **不设** Allow-Origin（浏览器自会拦掉）
    """
    origin = request.headers.get("Origin")
    if not origin:
        return resp
    o = origin.rstrip("/")
    # 命中白名单才回显
    if o in _CORS_EXACT or o in _LOCAL_ORIGINS or _is_same_host(o):
        resp.headers["Access-Control-Allow-Origin"] = o
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        _append_vary(resp, "Origin")
    return resp


# ==================== 响应压缩（内容协商）====================
# 实测：首页注入后 3.79MB 明文；nginx 配置里没有 gzip，Flask 也没压缩，
# 公网首屏等于要传 3.8MB 文本。gzip -6 → 410KB（10.3%），
# brotli q5 → 299KB（7.5%）。压缩一次约 45ms，所以按 (内容哈希, 编码)
# 缓存压缩结果，命中后接近 0ms；配合已有的 HTML 缓存只会在数据变更时重压。
#
# ★ 与 nginx 的配合：若部署时改由 nginx 开 gzip，设 FLASK_COMPRESS=0 关掉
#   这里，避免双重压缩。默认开启，因为随项目提供的两份 nginx 配置都没开 gzip。
_COMPRESS_MIN_BYTES = 8 * 1024
_COMPRESS_CACHE_MAX = 12
_COMPRESS_CACHE = {}
_COMPRESS_LOCK = threading.Lock()
try:
    import brotli as _brotli            # 可选依赖：没装就只用 gzip
except ImportError:                     # pragma: no cover
    _brotli = None


def _negotiate_encoding():
    ae = request.headers.get("Accept-Encoding", "").lower()
    # 简单 token 匹配即可；不解析 q=0 的边界情况（浏览器不会只发 br;q=0）
    if _brotli is not None and "br" in ae:
        return "br"
    if "gzip" in ae:
        return "gzip"
    return ""


def _compress_bytes(body, enc):
    if enc == "br":
        return _brotli.compress(body, quality=5)
    return gzip.compress(body, compresslevel=6)


@app.after_request
def _compress_response(resp):
    if os.getenv("FLASK_COMPRESS", "1") == "0":
        return resp
    # 304 不带正文；已经编码过的（例如上游 nginx）不能二次压缩。
    if resp.status_code != 200 or resp.headers.get("Content-Encoding"):
        return resp
    # send_from_directory 的静态文件是流式响应，读进内存会吃掉几十 MB 图片。
    if getattr(resp, "direct_passthrough", False):
        return resp
    ctype = (resp.content_type or "").split(";")[0].strip().lower()
    if ctype not in ("text/html", "text/css", "text/plain", "image/svg+xml",
                     "application/json", "application/javascript", "text/javascript"):
        return resp
    body = resp.get_data()
    if len(body) < _COMPRESS_MIN_BYTES:
        return resp
    enc = _negotiate_encoding()
    if not enc:
        return resp
    key = (hashlib.sha1(body).hexdigest()[:20], enc)
    with _COMPRESS_LOCK:
        packed = _COMPRESS_CACHE.get(key)
    if packed is None:
        try:
            packed = _compress_bytes(body, enc)
        except Exception:  # noqa: BLE001
            return resp
        with _COMPRESS_LOCK:
            if len(_COMPRESS_CACHE) >= _COMPRESS_CACHE_MAX:
                _COMPRESS_CACHE.clear()
            _COMPRESS_CACHE[key] = packed
    resp.set_data(packed)
    resp.headers["Content-Encoding"] = enc
    _append_vary(resp, "Accept-Encoding")
    # ETag 仍基于**未压缩内容**，保持不变；Vary 让中间缓存按编码分桶。
    return resp


@app.after_request
def _security_headers(resp):
    """
    基础安全响应头。原先一个都没有——实测首页只回了 `Server: Werkzeug/3.1.8`。

    为什么必须有（不是"加了更规范"）：
      · nosniff —— 少了它，浏览器会对 `/database/**` 等目录下的文件做类型嗅探，
        一个改扩展名的 HTML/JS 就能在站点同源下执行（存储型 XSS）。
      · X-Frame-Options + frame-ancestors —— 治理后台要输 Gate Key 与管理员口令，
        没有这条就能被外部页面套 iframe 做点击劫持。
      · Referrer-Policy —— 默认策略会把完整 URL（含 `?pattern=ID` 之类）带给外链。

    刻意**不**加的东西：CSP 的 script-src/unsafe-inline 收紧。页面目前依赖
    `cdn.tailwindcss.com` 与 8 段内联脚本，收紧会直接白屏；等 Tailwind 改成
    构建期产物后再单独收紧。这里只加 `frame-ancestors`，不触碰脚本与样式。
    也不加 Permissions-Policy —— 尚未盘点 3D 工坊是否用摄像头/传感器。
    """
    if not resp.headers.get("X-Content-Type-Options"):
        resp.headers["X-Content-Type-Options"] = "nosniff"
    if not resp.headers.get("X-Frame-Options"):
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
    if not resp.headers.get("Referrer-Policy"):
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if not resp.headers.get("Content-Security-Policy"):
        # 只声明 frame-ancestors：不限制资源加载，不会影响现有 CDN 与内联脚本。
        resp.headers["Content-Security-Policy"] = "frame-ancestors 'self'"
    return resp


def _is_same_host(origin):
    """origin 的主机名是否就是本服务自己的主机名（同源部署的常见情形）。

    ★ 为什么需要：生产环境页面与后端同域名部署时，
      某些场景（如 fetch 的 mode='cors'）浏览器**仍会**带 Origin 头。
      若不自动放行自己的域名，同源请求会被自己的白名单拦掉。
      用主机名比对而不是完整 URL，是因为协议/端口可能不同
      （反代把 443 转 8080，但域名是同一个）。
    """
    try:
        host = request.host.split(":")[0].lower()
        ohost = urlparse(origin).hostname or ""
        ohost = ohost.lower()
    except Exception:                            # noqa: BLE001
        return False
    if not ohost:
        return False
    # 允许子域（www.example.com 与 example.com 视为同源域）
    return ohost == host or ohost.endswith("." + host) or host.endswith("." + ohost)

# 检索模块自己注册路由（与 board_engine.register(app) 同一约定）
if pattern_search is not None:
    try:
        pattern_search.register(app)
    except Exception as _ps_reg_err:   # noqa: BLE001
        print(f"[warn] 纹样检索路由注册失败: {_ps_reg_err}")

# ========== 纹样修复（母题识别 → 同母题变体，修复阶段第一段）==========
# 与检索模块同构：只读、自带自检、缺 CLIP 时如实降级（返回 503 而不是空结果）
try:
    import pattern_repair
except Exception as _pr_err:          # noqa: BLE001
    pattern_repair = None
    print(f"[warn] 修复链模块未加载: {_pr_err}")

if pattern_repair is not None:
    try:
        pattern_repair.register(app)
    except Exception as _pr_reg_err:  # noqa: BLE001
        print(f"[warn] 修复链路由注册失败: {_pr_reg_err}")

# ========== 文化合规检查（应用阶段：对外表述有没有据）==========
# 与治理流水线的 R1–R7 不是一回事：R1–R7 管采集入库，这套管对外说话。
try:
    import culture_compliance
except Exception as _cc_err:          # noqa: BLE001
    culture_compliance = None
    print(f"[warn] 文化合规模块未加载: {_cc_err}")

if culture_compliance is not None:
    try:
        culture_compliance.register(app)
    except Exception as _cc_reg_err:  # noqa: BLE001
        print(f"[warn] 合规路由注册失败: {_cc_reg_err}")

# 治理流水线路由（采集源配置 / 采集任务 / 核验队列 / 归档回滚 / 质量看板）
if governance_module is not None:
    try:
        governance_module.register(app)
    except Exception as _gov_reg_err:  # noqa: BLE001
        print(f"[warn] 治理流水线路由注册失败: {_gov_reg_err}")

# ---------- 火山方舟 豆包（文本） ----------
VOLC_AK = os.getenv("VOLC_AK", "")
VOLC_SK = os.getenv("VOLC_SK", "")
# Seed 2.0 均衡版：指令遵循远强于已下线的 doubao-lite-32k
# 需要更严格的提示词遵循可换 doubao-seed-2-0-pro-260215（价格更高）
MODEL_NAME = os.getenv("MODEL_NAME", "doubao-seed-2-0-lite-260215")
ARK_BASE_URL = os.getenv("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")

# ---------- 火山方舟 豆包 Seedream（生图） ----------
IMAGE_MODEL_NAME = os.getenv("IMAGE_MODEL_NAME", "doubao-seedream-4-5-251128")
IMAGE_SIZE = os.getenv("IMAGE_SIZE", "2K")   # Seedream 支持 1K / 2K / 4K

# 生图候选模型：按性价比/能力排序。主模型不可用（未开通等）时自动降级探测下一个，
# 命中第一个账号已开通的模型即缓存，避免每次请求都逐个重试。
IMAGE_MODEL_CANDIDATES = [
    "doubao-seedream-4-5-251128",   # 4.5：性价比与效果均衡（默认）
    "doubao-seedream-4-0-250828",   # 4.0：低价版
    "doubao-seedream-4-0-20260415", # 4.0：新版
    "doubao-seedream-5-0-pro-260628", # 5.0 Pro：效果最好（贵）
    "doubao-seedream-5-0-260128",   # 5.0
    "doubao-seedream-3-0-t2i-250415", # 3.0：最老（部分账号仍可用）
]
# 进程级缓存：已确认可用的生图模型名；None=尚未探测
_IMAGE_MODEL_READY = {"model": None, "tested": False}

# ---------- DeepSeek（文本问答/文案：中文指令遵循强、价格低） ----------
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
TEXT_MODEL_NAME = os.getenv("TEXT_MODEL_NAME", "deepseek-chat")

# ---------- 本地端口 ----------
PORT = int(os.getenv("PORT", "5000"))


# ==================== 提示词工程 / 出图质检 ====================
# 「用户只输一句话，接口负责把提示词做到位」—— 两个能力同属「生图质量保障」，
# 合并放在 ai_studio.py 一个模块里，server.py 只做编排，业务规则不落在路由里。
import ai_studio  # 提示词工程（民族库/工艺/构图/媒介锁/融合度）+ 出图质检 + 自检


def _env_num(name: str, default, cast=float):
    """数值环境变量解析。

    历史事故：.env 里写成 `SEEDREAM_TIMEOUT=90   # 单次生图 POST 超时（秒）`，
    python-dotenv 只对「# 在行首」才当注释，行内 # 会被一起读进值，
    于是 float('90   # ...') 直接 ValueError，服务起不来。
    这里统一剥掉行内注释并做容错，任何脏值都退回默认值而不是崩服务。
    """
    raw = os.getenv(name)
    if raw is None:
        return cast(default)
    raw = raw.split("#", 1)[0].strip().strip('"').strip("'")
    if raw == "":
        return cast(default)
    try:
        return cast(raw)
    except (TypeError, ValueError):
        print("[warn] 环境变量 %s=%r 无法解析为 %s，使用默认值 %r"
              % (name, raw, cast.__name__, default))
        return cast(default)


def _env_flag(name: str, default: bool = True) -> bool:
    """布尔环境变量解析：''/1/true/yes/on 视为真。"""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


# 是否允许 DeepSeek 对简略主体做语义增强（失败自动回退规则模板，不影响出图）
PROMPT_LLM_ENHANCE = _env_flag("PROMPT_LLM_ENHANCE", True)
# 增强调用的超时（秒）：故意远小于生图超时，避免拖慢整体响应
PROMPT_LLM_TIMEOUT = _env_num("PROMPT_LLM_TIMEOUT", 8)
# 质检不合格时的追加重试次数（0 = 只质检不重试）
IMAGE_QUALITY_RETRY = _env_num("IMAGE_QUALITY_RETRY", 1, int)
# 允许的出图尺寸（Seedream 仅接受档位字符串，传 "2048x2048" 会参数错误）
VALID_IMAGE_SIZES = ("1K", "2K", "4K")

# ---------- 生图链路耗时口径 ----------
# 这三个数字是「前端 fetch 超时」和「WSGI channel_timeout」的唯一依据，
# 必须集中在此，并由 /api/ai/health 如实上报，不允许前端各写各的魔法数字。
# 历史事故：前端超时 120s < 后端最坏耗时，请求被前端主动 abort，
#          浏览器读响应体失败后抛出含义不明的 JSON 解析错误。
SEEDREAM_TIMEOUT = _env_num("SEEDREAM_TIMEOUT", 90)              # 单次生图 POST
IMAGE_DOWNLOAD_TIMEOUT = _env_num("IMAGE_DOWNLOAD_TIMEOUT", 60)  # 出图 URL 下载
# WSGI 层通道超时下限：必须大于「最坏业务耗时」，否则响应会在传输中被服务端掐断
CHANNEL_TIMEOUT_MIN = 300


def worst_case_seconds() -> float:
    """生图接口最坏业务耗时（秒）——供前端超时与 WSGI channel_timeout 对齐。

    路径：语义增强(PROMPT_LLM_TIMEOUT) + 尝试次数 × (生图 POST + 图片下载)。
    说明：模型降级链会在此基础上进一步放大，但「全部候选模型同时超时」属极端故障，
    不纳入常规口径；这里给的是正常业务路径的上界，用于保证「不会被自己人掐断」。
    """
    attempts = 1 + max(0, IMAGE_QUALITY_RETRY)
    enhance = PROMPT_LLM_TIMEOUT if _deepseek_enhancer is not None else 0.0
    return round(enhance + attempts * (SEEDREAM_TIMEOUT + IMAGE_DOWNLOAD_TIMEOUT), 1)


def recommended_channel_timeout() -> int:
    """建议的 WSGI channel_timeout（秒）：最坏耗时 + 60s 余量，且不低于下限。"""
    return max(CHANNEL_TIMEOUT_MIN, int(worst_case_seconds()) + 60)

# 语义增强器：无密钥/显式关闭时为 None，引擎据此跳过增强层
_deepseek_enhancer = None
if PROMPT_LLM_ENHANCE and DEEPSEEK_API_KEY:
    _deepseek_enhancer = ai_studio.make_deepseek_enhancer(
        api_key=DEEPSEEK_API_KEY,
        base_url=DEEPSEEK_BASE_URL,
        model=TEXT_MODEL_NAME,
        timeout=PROMPT_LLM_TIMEOUT,
    )


# ==================== 内容安全红线 ====================
# 生图/问答统一拦截低俗、色情、暴力、毒品、赌博、恐怖主义及政治敏感内容
FORBIDDEN_WORDS = [
    # 色情 / 裸露 / 性
    "色情", "淫秽", "裸体", "裸露", "全裸", "露点", "性交", "做爱", "性爱", "性器官",
    "阴茎", "阴道", "乳房", "色情片", "成人影片", "嫖娼", "卖淫", "艳照",
    "porn", "nude", "naked", "sex", "explicit", "xxx", "nsfw", "hentai",
    "pornographic", "erotica", "breasts", "penis", "vagina", "masturbat",
    # 儿童色情 / 未成年
    "儿童色情", "未成年", "幼女", "幼童", "童妓", "child porn", "lolita", "underage",
    "pedophil", "幼奸",
    # 暴力 / 血腥
    "血腥", "暴力", "分尸", "屠杀", "虐杀", "肢解", "血淋淋", "砍头", "碎尸",
    "gore", "violence", "blood", "murder", "decapitat", "mutilat", "massacre",
    # 恐怖主义 / 武器袭击
    "恐怖分子", "恐怖袭击", "爆炸袭击", "自杀式", "圣战", "极端组织",
    "terrorist", "terrorism", "bomb attack", "jihad",
    # 毒品
    "毒品", "吸毒", "冰毒", "海洛因", "大麻", "可卡因", "摇头丸", "制毒",
    "drug", "meth", "heroin", "cocaine", "marijuana", "ketamine",
    # 赌博
    "赌博", "赌场", "六合彩", "博彩", "gambling", "casino", "betting",
    # 政治敏感 / 分裂 / 辱华
    "台独", "藏独", "疆独", "港独", "法轮功", "六四", "天安门事件", "辱华",
    "分裂国家", "颠覆国家", "反党", "反共", "反华",
]


def check_prompt_safe(prompt):
    """返回 (是否安全, 命中的违规词)"""
    p = (prompt or "").lower()
    for w in FORBIDDEN_WORDS:
        if w.lower() in p:
            return False, w
    return True, ""


def detect_image_mime(raw_bytes):
    """根据文件头识别图片 MIME 类型"""
    if raw_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw_bytes[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw_bytes[:2] == b"BM":
        return "image/bmp"
    if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"  # 默认按 jpeg 处理


# 初始化豆包客户端
def get_doubao_client():
    # 方舟鉴权只认单个 API Key（ark- 开头）；VOLC_AK:VOLC_SK 拼接会直接 401
    api_key = os.getenv("ARK_API_KEY") or VOLC_SK or VOLC_AK
    if not api_key:
        raise RuntimeError(
            "缺少火山方舟密钥：请在 .env 或环境变量中配置 ARK_API_KEY，或 VOLC_SK"
        )
    client = OpenAI(
        api_key=api_key,
        base_url=ARK_BASE_URL,
        timeout=90,       # 生图较慢，放宽超时
        max_retries=2,    # 网络抖动自动重试
    )
    return client


# 初始化 DeepSeek 客户端（文本问答用）
def get_deepseek_client():
    if not DEEPSEEK_API_KEY:
        raise RuntimeError(
            "缺少 DeepSeek 密钥：请在 .env 或环境变量中配置 DEEPSEEK_API_KEY"
        )
    return OpenAI(
        api_key=DEEPSEEK_API_KEY,
        base_url=DEEPSEEK_BASE_URL,
        timeout=60,
        max_retries=2,
    )


def do_chat(system_prompt, user_msg):
    """文本生成：优先 DeepSeek（文归文），失败自动回退豆包文本，保证问答不断线"""
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_msg},
    ]
    errors = []
    # 1) DeepSeek：中文指令遵循强、价格低
    if DEEPSEEK_API_KEY:
        try:
            resp = get_deepseek_client().chat.completions.create(
                model=TEXT_MODEL_NAME, messages=messages,
                max_tokens=1500, temperature=0.2,
            )
            return resp.choices[0].message.content
        except Exception as e:
            errors.append(f"DeepSeek({TEXT_MODEL_NAME}): {e}")
    # 2) 豆包文本（回退兜底）
    try:
        resp = get_doubao_client().chat.completions.create(
            model=MODEL_NAME, messages=messages,
            max_tokens=1500, temperature=0.2,
        )
        return resp.choices[0].message.content
    except Exception as e:
        errors.append(f"Doubao({MODEL_NAME}): {e}")
        raise RuntimeError("文本服务均不可用：" + " | ".join(errors))


# 豆染AI问答接口（文本走 DeepSeek，豆包兜底）
@app.route("/api/douran", methods=["POST"])
def douran_chat():
    try:
        data = json.loads(request.data or "{}")
        user_msg = (data.get("message") or "").strip()
        if not user_msg:
            return jsonify({"code": 400, "msg": "提问内容不能为空"}), 400

        safe, word = check_prompt_safe(user_msg)
        if not safe:
            return jsonify({"code": 400, "msg": "内容涉及违规，已被安全策略拦截"}), 400

        # 豆染专属角色设定
        system_prompt = """
你是【素染新章-布依族豆染】非遗数字化专业顾问，仅回答豆染相关问题。
知识边界：
1. 布依族豆染历史、地域文化，区分豆染与苗族蜡染工艺差异；
2. 完整黄豆浆防染工序：泡豆、磨浆、过滤、描花、蓝靛染色、脱浆、漂洗；
3. 传统豆染图腾寓意：水波纹、稻穗纹、回纹、几何花草纹样解析；
4. 可根据需求生成豆染纹样描述、展馆介绍文案、科普短文；
5. 文风清雅国风，分段展示，无markdown格式；
非豆染相关提问统一回复：我仅能为你讲解非遗豆染相关知识~
        """

        answer = do_chat(system_prompt, user_msg)
        return jsonify({"code": 200, "data": answer})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


# ==================== AI 工坊：提示词工程 + 生图 ====================
# 接口契约：用户只需给一句朴素描述（可选带「参考民族 / 颜色偏好 / 传统融合度」控件），
# 提示词的结构化、约束与负面项全部在本接口内部完成 —— 前端不做任何提示词工程。
#
# 处理链路：
#   原始描述 → 边界归一化 → 结构化分层编译（ai_studio.compile_prompt）
#            → Seedream 生图（多模型降级）→ 出图质检（ai_studio.inspect_image）
#            → 不合格则强化重试（默认 1 次）→ 返回 图片 + 最终提示词 + 引擎与质检元信息

_MODERATION_KEYS = ("敏感", "违规", "审核", "risk", "moderation", "reject", "safety")
# 质检不合格后的重试强化后缀：只强化「清晰度/对比度/完整度」，不改用户主体意图
_QUALITY_BOOST = (", clearer motif definition, stronger contrast between pattern and "
                  "background, more distinct and complete shapes, no blank empty areas")


def _is_moderation_error(msg: str) -> bool:
    """判断错误是否为内容审核拦截（应直接 400，不再降级重试）。"""
    low = (msg or "").lower()
    return any(k in low for k in _MODERATION_KEYS)


def _normalize_size(value) -> str:
    """出图尺寸归一化：只接受 1K/2K/4K，其余回退默认。"""
    v = str(value or "").strip().upper()
    return v if v in VALID_IMAGE_SIZES else IMAGE_SIZE


def _resolve_model_list() -> list:
    """候选模型链：优先已探测可用的模型，否则从主模型开始逐个降级。"""
    if _IMAGE_MODEL_READY.get("model"):
        return [_IMAGE_MODEL_READY["model"]]
    return [IMAGE_MODEL_NAME] + [m for m in IMAGE_MODEL_CANDIDATES if m != IMAGE_MODEL_NAME]


def _call_seedream(prompt: str, size: str, model_list: list):
    """单次生图调用（内部含模型降级链）。

    返回 (b64, model, kind, msg)，kind 取值：
      ok         成功，b64 为图片 base64
      moderation 内容审核拦截（调用方应直接 400，不再降级）
      not_open   模型未开通（提示用户去方舟控制台开通）
      fail       其他失败（网络 / 服务端 / 空响应）
    原生方舟生图接口，参数与官方 curl 一一对应（含 watermark 等）。
    """
    api_key = os.getenv("ARK_API_KEY") or VOLC_SK or VOLC_AK
    gen_url = ARK_BASE_URL.rstrip("/") + "/images/generations"
    gen_headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + api_key,
    }
    last_error = ""
    not_open = False

    for model in model_list:
        try:
            body = {
                "model": model,
                "prompt": prompt,
                "sequential_image_generation": "disabled",
                "response_format": "url",
                "size": size,
                "stream": False,
                "watermark": True,
            }
            resp = requests.post(gen_url, headers=gen_headers, json=body,
                                 timeout=SEEDREAM_TIMEOUT)
            resp_json = resp.json() if resp.text else {}

            if resp.status_code != 200:
                err = resp_json.get("error", {})
                err_code = err.get("code", "")
                err_msg = err.get("message", resp.text[:200])
                if _is_moderation_error(err_msg):
                    return None, model, "moderation", err_msg
                if "ModelNotOpen" in err_code or "ModelNotOpen" in err_msg or "not activated" in err_msg:
                    not_open = True
                    last_error = err_msg
                    continue
                last_error = err_msg or ("HTTP %s" % resp.status_code)
                continue

            # 取图片：优先 url 下载，其次 b64_json
            data_list = resp_json.get("data", [])
            if not data_list:
                last_error = "模型 %s 未返回图片数据" % model
                continue
            item = data_list[0]
            img_b64 = item.get("b64_json")
            img_url = item.get("url")
            if not img_b64 and img_url:
                r = requests.get(img_url, timeout=IMAGE_DOWNLOAD_TIMEOUT)
                r.raise_for_status()
                img_b64 = base64.b64encode(r.content).decode("ascii")

            if img_b64:
                _IMAGE_MODEL_READY["model"] = model
                _IMAGE_MODEL_READY["tested"] = True
                return img_b64, model, "ok", ""
            last_error = "模型 %s 未返回图片数据" % model
        except requests.exceptions.RequestException as e:
            last_error = str(e)
            continue
        except Exception as e:
            last_error = str(e)
            if _is_moderation_error(last_error):
                return None, model, "moderation", last_error
            continue

    return None, "", ("not_open" if not_open else "fail"), last_error


def _build_image_payload(img_b64: str, raw_bytes: bytes, size: str, prompt: str,
                         engine_meta: dict, quality: dict):
    """统一组装成功响应体（图片 + 最终提示词 + 引擎/质检元信息）。"""
    return {"code": 200, "data": {
        "b64": img_b64,
        "mime": detect_image_mime(raw_bytes),
        "size": size,
        "prompt": prompt,
        "engine": engine_meta,
        "quality": quality,
    }}


# 生图接口：用户一句话 → 接口内部完成提示词工程 → 豆包 Seedream（多模型降级）→ 质检重试
@app.route("/api/generate-image", methods=["POST"])
def generate_image():
    try:
        try:
            data = json.loads(request.data or "{}")
        except Exception:
            return jsonify({"code": 400, "msg": "请求体不是合法 JSON"}), 400
        if not isinstance(data, dict):
            return jsonify({"code": 400, "msg": "请求体必须是 JSON 对象"}), 400

        raw_prompt = str(data.get("prompt") or data.get("subject") or "").strip()
        if not raw_prompt:
            return jsonify({"code": 400, "msg": "提示词不能为空"}), 400

        # 安全红线：用户原始输入先拦一次（拼装结果随后再校验一次）
        safe, _word = check_prompt_safe(raw_prompt)
        if not safe:
            return jsonify({"code": 400, "msg": "内容涉及违规，已被安全策略拦截"}), 400

        size = _normalize_size(data.get("size"))

        # ---- 提示词工程：规则模板打底 + 可选 LLM 增强（失败静默回退）----
        compiled = ai_studio.compile_prompt(data, _deepseek_enhancer)
        prompt = compiled["prompt"]
        safe2, _w2 = check_prompt_safe(prompt)
        if not safe2:
            # 拼装结果异常（理论上不该发生）：回退原始描述，绝不误伤用户
            compiled["warnings"].append("拼装结果未通过安全校验，已回退为原始描述")
            prompt = raw_prompt

        engine_meta = {
            "mode": compiled["mode"],
            "ethnic": compiled["ethnic"],
            "color": compiled["color"],
            "strength": compiled["strength"],
            "enhanced": compiled["enhanced"],
            "raw": compiled["raw"],
            # 命中的传统版样（民族·版样名·分类·工艺）。null = 未匹配到具体版样，
            # 此时用的是该民族的风格锚点兜底。前端据此显示「已确定版样：…」。
            "pattern": compiled["pattern"],
            "warnings": compiled["warnings"],
        }

        # 文化合规检查：只**提示**，不拦出图。
        # ★ 用户要的是一张图；因为他描述里写了句「独家授权」就不给图，是过度执法。
        #   真正要拦的是对外发布的**方案文案**，那走 /api/compliance/check。
        #   这里把结论摆在 engine_meta 里，等于在他写描述的那一刻就把问题指出来。
        if culture_compliance is not None:
            try:
                _pat = compiled.get("pattern") or {}
                engine_meta["compliance"] = culture_compliance.check(
                    raw_prompt, ethnic=compiled.get("ethnic") or "",
                    pattern_id=_pat.get("id"))
            except Exception as _cc_err:      # noqa: BLE001
                # 合规检查失败不能影响出图
                engine_meta["compliance"] = {"error": str(_cc_err)[:120]}

        model_list = _resolve_model_list()
        max_attempts = 1 + max(0, IMAGE_QUALITY_RETRY)
        last_ok = None          # 最近一次成功出图（即使质检未过也留作兜底交付）
        last_error = ""
        not_open = False
        attempt_used = 0

        for attempt in range(1, max_attempts + 1):
            attempt_used = attempt
            used_prompt = prompt if attempt == 1 else (prompt + _QUALITY_BOOST)
            img_b64, model, kind, msg = _call_seedream(used_prompt, size, model_list)

            if kind == "moderation":
                return jsonify({"code": 400, "msg": "内容未通过安全审核，请调整描述后重试"}), 400

            if kind == "ok":
                raw_bytes = base64.b64decode(img_b64)
                q = ai_studio.inspect_image(raw_bytes, compiled["mode"])
                last_ok = (img_b64, raw_bytes, model, used_prompt, q)
                if q["passed"] or attempt >= max_attempts:
                    break
                # 质检不合格且仍有重试额度：记录后强化重来
                app.logger.warning("出图质检未通过（第 %d/%d 次）：%s",
                                   attempt, max_attempts, "；".join(q["issues"]))
                continue

            if kind == "not_open":
                not_open = True
            last_error = msg

        # ---- 出口 1：有图（含质检未过但仍有图可交付的情形）----
        if last_ok:
            img_b64, raw_bytes, model, used_prompt, q = last_ok
            engine_meta.update({"model": model, "attempts": attempt_used,
                                "finalPrompt": used_prompt})
            if not q["passed"]:
                app.logger.warning("出图质检最终未通过：%s", "；".join(q["issues"]))
            return jsonify(_build_image_payload(img_b64, raw_bytes, size,
                                                used_prompt, engine_meta, q))

        # ---- 出口 2：模型未开通（给可操作指引）----
        if not_open:
            return jsonify({
                "code": 500,
                "msg": "豆包生图模型尚未开通。请前往火山方舟控制台（console.volcengine.com/ark）-> 模型广场，"
                       "开通任一「Seedream」生图模型（开通免费并赠送体验额度），开通后即可使用，无需改代码。",
            }), 500

        # ---- 出口 3：彻底失败 ----
        return jsonify({"code": 500,
                        "msg": "生图服务暂不可用：" + (last_error or "未知错误")}), 500
    except Exception as err:
        msg = str(err)
        if _is_moderation_error(msg):
            return jsonify({"code": 400, "msg": "内容未通过安全审核，请调整描述后重试"}), 400
        app.logger.exception("生图服务端故障: %s", type(err).__name__)
        return jsonify({"code": 500, "msg": msg}), 500


# 后端探活：前端在生图前先打这个接口，用来确认「当前地址确实是本项目后端」。
# 存在的意义（真实事故）：用户把页面从别的 localhost 端口 / 别的项目打开时，
# /api/generate-image 会返回那个项目的 404 HTML 页，前端 r.json() 抛出的
# "Unexpected end of JSON input" 完全指不出病因。先探活就能立刻说清楚。
# 本接口轻量、不触网、不消耗生图额度；同时如实上报超时口径供前端对齐。
@app.route("/api/ai/health", methods=["GET"])
def ai_health():
    return jsonify({
        "ok": True,
        "service": "srxz-ai",
        "port": PORT,
        # 最坏业务耗时（秒）：前端 fetch 超时应大于它
        "worstCaseSeconds": worst_case_seconds(),
        # 建议的 WSGI channel_timeout（秒）：服务端自身的通道保持时间
        "recommendedChannelTimeout": recommended_channel_timeout(),
        "qualityRetry": IMAGE_QUALITY_RETRY,
        "maxAttempts": 1 + max(0, IMAGE_QUALITY_RETRY),
        "timing": {
            "enhanceSec": PROMPT_LLM_TIMEOUT,
            "generateSec": SEEDREAM_TIMEOUT,
            "downloadSec": IMAGE_DOWNLOAD_TIMEOUT,
            "modelChain": len(_resolve_model_list()),
        },
        "enhanceEnabled": _deepseek_enhancer is not None,
        "seedreamKeyConfigured": bool(os.getenv("ARK_API_KEY") or VOLC_SK or VOLC_AK),
        "imageModel": IMAGE_MODEL_NAME,
        # 传统版样库加载情况：loadPatternRecords 失败只会降级（少一层版样锚点），
        # 所以这里必须如实上报，否则「民族没有纹样」会被误判为数据不存在。
        "patternLibrary": {k: v for k, v in ai_studio.pattern_stats().items() if k != "byEthnic"},
    })


# /api/* 的 404 / 405 也返回 JSON，而不是 Flask 默认的 HTML 页 或 空响应体。
# 原因：前端 fetch 拿到「HTML 页」或「空响应体」时只会抛
# "Unexpected end of JSON input"，完全指不出「地址写错了 / 方法用错了」。
# 返回 JSON 就能一眼看出病因——这是本次事故最难排查的地方，直接堵掉。
#
# ★ /health、/ready 也算「机器端点」：探针脚本按 JSON 解析，
#   让它们在同一份代码里吐 HTML、换个端点吐 JSON，等于给运维埋一个哑弹。
_JSON_PATHS = ("/health", "/ready")


def _wants_json():
    p = request.path or ""
    return p.startswith("/api/") or p.rstrip("/") in _JSON_PATHS


@app.errorhandler(404)
def _api_404(err):
    # ★ 判定逻辑只有一份，见 http_errors.py 顶部说明。
    #   admin/routes.py 也注册了 404，Flask 后注册者胜出；两边各写一套必然有一份失效
    #   （历史事实：可诊断文案上线后从未生效，一直被 admin 那份盖着）。
    #   这里保留 handler 是为了「管理端未加载时仍有 404 契约」，逻辑与 admin 完全同源。
    from http_errors import response as _404_response
    return _404_response(request.path)


@app.errorhandler(405)
def _api_405(err):
    # ★ 管理入口前缀内的 405 必须伪装成 404。
    #   否则攻击者换一个 method 就能让「路径存在」变成 405、「路径不存在」变成 404，
    #   光靠翻 method 就能把隐形入口下的子路径枚举出来 —— 隐形入口白做。
    #   这里连状态码一起改成 404，让「方法对不对」在外部完全不可观测。
    from http_errors import ANON_MSG, is_admin_path
    if is_admin_path(request.path):
        return jsonify({"code": 404, "msg": ANON_MSG}), 404
    if _wants_json():
        return jsonify({
            "code": 405,
            "msg": "请求方法不被允许：%s %s" % (request.method, request.path),
        }), 405
    return err


# ========== 未捕获异常统一收口成 JSON ==========
# 上面只给 404/405 加了 JSON，**500 一直是 Flask 默认的 HTML 页**：
# 前端 r.json() 解析失败 → 只显示「HTTP 500」，病因完全看不出来。
# 这里把冒到框架层的异常全部收成规范结构；堆栈只进服务端日志，绝不回给客户端。
_HTTP_MSG = {
    400: "请求格式不正确",
    401: "未认证或凭证已失效",
    403: "没有权限",
    404: "接口不存在",
    405: "请求方法不被允许",
    413: "上传内容过大",
    415: "不支持的媒体类型",
    429: "请求过于频繁",
}


@app.errorhandler(Exception)
def _api_unhandled(err):
    from werkzeug.exceptions import HTTPException

    # HTTPException 是「有意抛的」（abort(401) 等），按各自状态码规范化，不记 error 日志
    if isinstance(err, HTTPException):
        code = err.code or 500
        if _wants_json():
            return jsonify({"code": code,
                            "msg": _HTTP_MSG.get(code) or err.name}), code
        return err

    # ★ 真正未捕获的异常：给一个追踪号，前端显示它，日志里用它定位。
    #   否则用户只会说「点了一下就白了」，而服务端日志里全是并发交错的堆栈。
    rid = (request.headers.get("X-Request-Id") or secrets.token_hex(8))[:32]
    try:
        app.logger.exception("unhandled rid=%s path=%s", rid, request.path)
    except Exception:                    # noqa: BLE001  日志失败不能反过来打断响应
        pass
    if _wants_json():
        return jsonify({
            "code": 500,
            "msg": "服务端内部错误，请把追踪号 %s 提供给管理员" % rid,
            "requestId": rid,
        }), 500
    return ("Internal Server Error", 500)


# ========== 生产加固：/health 轻探针 与 /ready 依赖探针 ==========
# ★ 两个端点必须分开，不要做成「一个端点带 ?deep=1」：
#   /health 只证明「进程活着、能响应」，**绝不碰数据库和模型**。
#   容器/负载均衡每 2~5 秒打一次，一旦它触发模型加载，探活就变成了压测。
#   /ready 才查依赖，用于判断「能不能接流量」——依赖挂了返回 503 而不是 200。
BOOT_TS = time.time()


@app.route("/health")
def _health():
    return jsonify({"code": 200, "status": "ok",
                    "uptimeSec": int(time.time() - BOOT_TS),
                    "pid": os.getpid()})


@app.route("/ready")
def _ready():
    checks, degraded, ok = {}, [], True

    # 1) 主库可读 —— 这条决定 ok：读不了库就真的不能接流量
    n = None
    try:
        import db.store as _store
        n = int(_store.q1("SELECT COUNT(*) AS n FROM pattern")["n"])
        checks["patternDb"] = {"ok": True, "patterns": n}
    except Exception as err:                    # noqa: BLE001
        ok = False
        checks["patternDb"] = {"ok": False, "error": str(err)[:160]}

    # 2) 向量索引：只数条数，**不加载模型、不建索引**（那要 10 秒以上，不能进探针）
    try:
        # 模型名只在 db.search 里拼一次（"<MODEL_NAME>-image"），这里不自己拼字符串：
        # 换底模时若两处各拼一份，探针会去数一个永远不存在的模型名，报 0 条降级。
        from db.search import IMAGE_MODEL as _IMG_MODEL
        img_n = int(_store.embedding_count(_IMG_MODEL))
        checks["imageVectors"] = {"ok": img_n > 0, "count": img_n, "model": _IMG_MODEL}
        if not img_n:
            degraded.append("imageVectors")     # 识别不可用，但服务仍可接流量
    except Exception as err:                    # noqa: BLE001
        checks["imageVectors"] = {"ok": False, "error": str(err)[:160]}
        degraded.append("imageVectors")

    # 3) 上传临时目录可写 —— 残片/图片上传都落这里，不可写就是「看着正常、一传就崩」
    try:
        import tempfile as _tempfile
        with _tempfile.NamedTemporaryFile(dir=os.path.dirname(
                os.path.abspath(__file__)), prefix=".ready_", delete=True):
            pass
        checks["writable"] = {"ok": True}
    except Exception as err:                    # noqa: BLE001
        ok = False
        checks["writable"] = {"ok": False, "error": str(err)[:160]}

    # 4) 限速状态是否跨进程共享 —— 多 worker + 内存后端时不会报错，
    #    只会把「单站串行」变成「N 个进程各自限速」，属沉默违约，必须能看见。
    try:
        from governance.collector import state as _gstate
        _sinfo = _gstate.describe()
        _sworkers = int(_sinfo.get("workers") or 1)
        _sshared = bool(_sinfo.get("shared"))
        # ok 的口径是「当前部署方式下这条检查过没过」：
        # 单进程用内存后端是正常配置（不是故障），多进程还不共享才是问题。
        checks["stateBackend"] = {
            "ok": _sshared or _sworkers <= 1,
            "backend": _sinfo.get("backend"),
            "shared": _sshared,
            "workers": _sworkers,
        }
        if _sinfo.get("warning"):
            checks["stateBackend"]["warning"] = _sinfo["warning"]
        if _sworkers > 1 and not _sshared:
            degraded.append("stateBackend")     # 限速不跨进程，站点会被加倍打扰
    except Exception as err:                    # noqa: BLE001
        checks["stateBackend"] = {"ok": False, "error": str(err)[:160]}

    return jsonify({
        "code": 200 if ok else 503,
        "status": "ready" if ok else "not_ready",
        "degraded": degraded,       # 非致命降级项：服务能跑，但这些能力不可用
        "checks": checks,
    }), (200 if ok else 503)


# 提示词引擎能力清单：可选民族 / 配色 / 模式 / 字段说明与阈值，供前端联动与排障
@app.route("/api/ai/prompt-options", methods=["GET"])
def ai_prompt_options():
    try:
        opts = ai_studio.prompt_options()
        opts["sizes"] = list(VALID_IMAGE_SIZES)
        opts["engine"] = {
            "llmEnhance": _deepseek_enhancer is not None,
            "llmTimeoutSec": PROMPT_LLM_TIMEOUT,
            "qualityRetry": IMAGE_QUALITY_RETRY,
            "qualityThresholds": ai_studio.quality_thresholds(),
        }
        return jsonify({"code": 200, "data": opts})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


# 只编译不出图：便于调试提示词质量、前端即时预览（不消耗生图额度）
@app.route("/api/ai/prompt-preview", methods=["POST"])
def ai_prompt_preview():
    try:
        try:
            data = json.loads(request.data or "{}")
        except Exception:
            return jsonify({"code": 400, "msg": "请求体不是合法 JSON"}), 400
        if not isinstance(data, dict):
            return jsonify({"code": 400, "msg": "请求体必须是 JSON 对象"}), 400

        raw_prompt = str(data.get("prompt") or data.get("subject") or "").strip()
        if not raw_prompt:
            return jsonify({"code": 400, "msg": "提示词不能为空"}), 400
        safe, _w = check_prompt_safe(raw_prompt)
        if not safe:
            return jsonify({"code": 400, "msg": "内容涉及违规，已被安全策略拦截"}), 400

        compiled = ai_studio.compile_prompt(data, _deepseek_enhancer)
        return jsonify({"code": 200, "data": {
            "prompt": compiled["prompt"],
            "blocks": compiled["blocks"],
            "mode": compiled["mode"],
            "ethnic": compiled["ethnic"],
            "color": compiled["color"],
            "strength": compiled["strength"],
            "enhanced": compiled["enhanced"],
            "raw": compiled["raw"],
            "pattern": compiled["pattern"],
            "warnings": compiled["warnings"],
            "size": _normalize_size(data.get("size")),
        }})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


# 传统版样库：各民族的真实纹样清单（供前端按民族联动展示与点选）。
# 数据来自项目自己的田野采集数据（index.html 内嵌的 patternData，709 条 / 47 民族），
# 不是模型编造的描述。传 q 时额外返回该关键词**自动匹配**到的版样。
@app.route("/api/ai/patterns", methods=["GET"])
def ai_patterns():
    try:
        ethnic = (request.args.get("ethnic") or request.args.get("ethnicity") or "").strip()
        keyword = (request.args.get("q") or request.args.get("keyword") or "").strip()
        try:
            limit = int(request.args.get("limit") or 0)
        except (TypeError, ValueError):
            limit = 0
        limit = 0 if limit <= 0 else min(limit, ai_studio.PATTERN_PAGE_MAX)
        return jsonify({"code": 200, "data": ai_studio.pattern_cards(ethnic, keyword, limit)})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


# 兼容旧路径（原有 /generate-image）
# 注意：前端已统一走 /api/generate-image，此别名保留仅为兼容历史外链
@app.route("/generate-image", methods=["POST"])
def generate_image_legacy():
    return generate_image()


# ==================== 用户注册 / 登录 ====================
# ★ 已迁移到 auth/ 模块（JWT + Refresh Token）：
#   · auth/routes.py 的 /api/auth/register 与 /api/auth/login
#     在本文件**之后**通过 auth.register(app) 注册，会覆盖这里。
#   · 新实现返回体在原基础上**增加** accessToken / expiresIn 字段，
#     原有前端代码（只读 name/email）不受影响。
#   · 密码哈希从单轮 sha256 升级为 PBKDF2-HMAC-SHA256（auth/passwords.py），
#     旧账号仍能登录，登录时自动升级哈希。
#   · 新增 /api/auth/refresh、/logout、/logout-all、/me、/sessions、/health。

# ==================== 联系表单 ====================
@app.route("/api/contact", methods=["POST"])
def contact_submit():
    try:
        data = json.loads(request.data or "{}")
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip()
        mtype = (data.get("type") or "").strip()
        message = (data.get("message") or "").strip()

        if not name or not email or not message:
            return jsonify({"code": 400, "msg": "姓名、邮箱和留言内容不能为空"}), 400

        conn = _get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO messages (name, email, type, message, created_at) VALUES (?,?,?,?,?)",
            (name, email, mtype, message, datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        conn.close()
        return jsonify({"code": 200, "msg": "感谢您的留言！我们会尽快回复您。"})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


# 生图能力自检：探测各 Seedream 模型开通状态，便于定位「未开通」问题
# 注意：改用 models.retrieve（仅查询模型是否开通，不真正生图、不消耗额度），
#       避免逐个真实生图导致接口响应极慢/超时。
@app.route("/api/image-status", methods=["GET"])
def image_status():
    try:
        client = get_doubao_client()
        result = {}
        candidates = list(dict.fromkeys([IMAGE_MODEL_NAME] + IMAGE_MODEL_CANDIDATES))
        for m in candidates:
            try:
                client.models.retrieve(m)
                result[m] = "可用"
            except Exception as e:
                msg = str(e)
                if "ModelNotOpen" in msg or "not activated" in msg or "not found" in msg.lower():
                    result[m] = "未开通"
                else:
                    result[m] = "不可用"
        return jsonify({"code": 200, "data": result})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500

# ========== 首页：注入纹样数据 ==========
# ★ 纹样数据已绑定到数据库 —— 数据库是唯一真源。
#   index.html 里只有 `const patternData = __PATTERN_DATA_JSON__;` 占位符，
#   真实数据在响应时替换进去（见 db/binding.py）。
#   这样前端 12 处 `patternData.xxx` 的同步访问全部照旧，
#   而「前端一份 + 库里一份」的双份数据问题从根上消失。
#
# ★ 为什么首页必须走后端、不能由 nginx 直接伺服静态文件：
#   静态文件里的占位符没人替换 → 纹样库全空。
#   deploy/nginx-srxz-baota.conf 的 `location = /` 已改为反代到这里。
#
# ★ 本地与部署伺服**不同的** index.html：
#   本地：frontend/public/pages/index.html —— 资源路径无前缀（/js/xxx）
#   部署：根目录 index.html —— 资源路径带前缀（/frontend/public/pages/js/xxx）
#   用错会导致静态资源全 404，所以这里按内容特征自动判定，
#   也可用 INDEX_FILE 环境变量显式指定。
def _pick_index_file():
    """
    选一个要伺服的 index.html。

    ★ 本地开发与部署必须用**不同**的那一份，否则静态资源全 404：
        本地：frontend/public/pages/index.html —— 引用 /js/xxx（无前缀）
              后端的静态路由恰好伺服 /js/xxx ✓
        部署：根目录 index.html —— 引用 /frontend/public/pages/js/xxx（带前缀）
              由 nginx 从 web root（项目根）伺服 ✓

    ★ 判定必须用**显式开关**，不能靠猜：
        早先按「文件内容是否含 frontend/public/pages/ 前缀」判定，
        结果本地仓库里那份带前缀的根目录 index.html（sync_index.py 生成的）
        也被选中 → 页面引用 /frontend/public/pages/js/xxx
        而本地后端只伺服 /js/xxx → 静态资源全 404。

    开关：INDEX_STYLE = local（默认）| deploy
        · local  → 用 frontend/public/pages/index.html
        · deploy → 用根目录 index.html
    服务器上的 systemd 服务已设 INDEX_STYLE=deploy（见 deploy/srxz-backend.service）。
    也可用 INDEX_FILE 直接指定绝对路径。
    """
    explicit = (os.getenv("INDEX_FILE") or "").strip()
    if explicit:
        return explicit
    style = (os.getenv("INDEX_STYLE") or "local").strip().lower()
    if style == "deploy":
        root_index = os.path.join(BASE_DIR, "index.html")
        if os.path.exists(root_index):
            return root_index
        print("[warn] INDEX_STYLE=deploy 但根目录 index.html 不存在，"
              "回退到本地版")
    return os.path.join(PUBLIC_DIR, "index.html")


# 注入后首页约 3.8MB；每次请求重读盘 + 全量查库 + 3 次 json.dumps 是纯浪费。
# 按「页面文件版本 + 数据内容哈希」缓存注入后的 HTML，并给正常响应加 ETag，
# 重复访问直接 304（零传输）。两种部署形态（local / deploy 的 HTML 文件不同）
# 由缓存 key 里的实际路径区分，不会串味。
_INDEX_HTML_CACHE = {"key": None, "html": None, "etag": None}
_INDEX_HTML_LOCK = threading.Lock()


@app.route('/')
def index():
    ok = False
    etag = None
    try:
        path = _pick_index_file()
        st = os.stat(path)
        import db.binding as binding
        payload = binding.cached_payload()
        key = (path, st.st_mtime_ns, st.st_size, payload["meta"]["hash"])
        with _INDEX_HTML_LOCK:
            if _INDEX_HTML_CACHE["key"] == key:
                html = _INDEX_HTML_CACHE["html"]
                etag = _INDEX_HTML_CACHE["etag"]
            else:
                with open(path, "r", encoding="utf-8") as fp:
                    html = inject_pattern_data(fp.read(), payload)
                etag = '"' + hashlib.sha256(
                    repr(key).encode("utf-8")).hexdigest()[:32] + '"'
                _INDEX_HTML_CACHE.update({"key": key, "html": html, "etag": etag})
        ok = True
    except Exception as err:
        print("[warn] 纹样数据注入失败，回退到无数据页面：%s" % err)
        html = _read_index_fallback()

    if not ok:
        # 降级页面绝不能带可缓存的 200 + ETag，否则故障期间用户会长期
        # 卡在「空纹样库」。强制 no-store。
        resp = app.response_class(html, mimetype="text/html; charset=utf-8")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    if request.headers.get("If-None-Match") == etag:
        resp = app.response_class("", status=304)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    resp = app.response_class(html, mimetype="text/html; charset=utf-8")
    resp.headers["ETag"] = etag
    # no-cache = 允许存储但每次必须 revalidate（配合 ETag 走 304）。
    # 原来的 no-store 让浏览器完全不缓存，3.8MB 每次都要重传。
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def _read_index_fallback():
    """注入失败时的兜底：四个占位符全部替换，避免残留占位符导致 JS 语法错误。"""
    try:
        with open(_pick_index_file(), "r", encoding="utf-8") as fp:
            html = fp.read()
        return (html.replace("__PATTERN_DATA_JSON__", "[]", 1)
                    .replace("__PATTERN_META_JSON__",
                             '{"count":0,"source":"unavailable"}', 1)
                    .replace("__PATTERN_SNAPSHOT_JSON__", "[]", 1)
                    .replace("__PATTERN_SOURCE_VALUE__", "unavailable", 1))
    except Exception:
        return "<!doctype html><meta charset='utf-8'><h1>服务暂时不可用</h1>"


def inject_pattern_data(html, payload=None):
    """
    把数据库里的纹样数据注入页面的 __PATTERN_DATA__ 占位符。

    ★ 为什么放在响应时注入而不是生成静态文件：
      · 前端有 12 处 `patternData.xxx` 的**同步**访问，
        改成 fetch 异步会打乱渲染顺序；
      · 响应时注入保证「页面拿到的数据」与「库里的数据」是同一版本的，
        不存在生成文件与库不同步的窗口期。

    ★ payload 由调用方传入（index() 已按数据指纹缓存），避免每个请求
      都全表读 + 逐条哈希 + 三次序列化；不传时退回 cached_payload()。

    失败时注入空数组 + 告警，页面不会因数据问题整个打不开。
    """
    # ★ 占位符名必须**在页面里唯一**：
    #   早先用 __PATTERN_META__ 时，`const __PATTERN_META__ = __PATTERN_META__;`
    #   让同一个串出现两次，replace(..., 1) 会替换掉左边那个 →
    #   变成 `const {"count":709} = __PATTERN_META__;` 直接语法错误。
    #   所以 JSON 占位符一律用独立的 __*_JSON__ 名字。
    try:
        import db.binding as binding
        payload = payload or binding.cached_payload()
        data_json = json.dumps(payload["records"], ensure_ascii=False,
                               separators=(",", ":"))
        meta_json = json.dumps(payload["meta"], ensure_ascii=False)
        snap_json = json.dumps(payload["snapshot"], ensure_ascii=False,
                               separators=(",", ":"))
        html = html.replace("__PATTERN_DATA_JSON__", data_json, 1)
        html = html.replace("__PATTERN_META_JSON__", meta_json, 1)
        html = html.replace("__PATTERN_SNAPSHOT_JSON__", snap_json, 1)
        html = html.replace("__PATTERN_SOURCE_VALUE__", "db", 1)
        return html
    except Exception as err:      # noqa: BLE001
        print("[warn] 注入纹样数据失败：%s" % err)
        html = html.replace("__PATTERN_DATA_JSON__", "[]", 1)
        html = html.replace("__PATTERN_META_JSON__",
                            '{"count":0,"source":"unavailable"}', 1)
        html = html.replace("__PATTERN_SNAPSHOT_JSON__", "[]", 1)
        html = html.replace("__PATTERN_SOURCE_VALUE__", "unavailable", 1)
        return html


# 其余静态资源（pattern-img / js / ai-img 等），根目录为 pages/
# HTML/JS/CSS 强制 no-cache；图片视频等大文件仍走默认缓存
@app.route('/<path:filename>')
def serve_static(filename):
    resp = send_from_directory(PUBLIC_DIR, filename)
    if filename.endswith((".html", ".js", ".mjs", ".css")):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    return resp


# 首页 hero 视频引用 resource/doubao.mp4（实际位于 frontend/public/pages/resource/ 下）
# 单独开一条路由，避免 send_from_directory 的路径穿越保护拦截
@app.route('/resource/<path:filename>')
def serve_resource(filename):
    return send_from_directory(os.path.join(PUBLIC_DIR, "resource"), filename)


# 素材库路由：database/ 与 chroma_knowledge/ 位于静态根（pages/）之外，
# 通过 URL 前缀映射出去，供页面以 /database/... 、/chroma_knowledge/... 引用。
# 说明：目录名已按 GitHub 部署规范改为 ASCII，避免跨平台乱码。
_ASSET_MOUNTS = (
    ("database", os.path.join(BASE_DIR, "frontend", "public", "database")),
    ("chroma_knowledge", os.path.join(BASE_DIR, "frontend", "public", "chroma_knowledge")),
    # 纹样检索的静态产物：预览 png / 矢量 svg / 三维 glb
    # ★ upload_temp 刻意不挂出去 —— 那是用户上传的临时文件，
    #   不该通过公开 URL 可访问（隐私 + 安全），只由后端内部读取。
    ("preview", os.path.join(BASE_DIR, "static", "preview")),
    ("svg", os.path.join(BASE_DIR, "static", "svg")),
    ("glb", os.path.join(BASE_DIR, "static", "glb")),
)

# ★ 每个挂载点只允许「实际会用到的静态后缀」。
#   send_from_directory 自带路径穿越保护，但它对 .env / .db / .py / .sqlite
#   这类误放进公开目录的敏感文件照发不误 —— 整目录挂载等于把目录里的
#   任何东西都变成公开 URL。这里补一道白名单：无后缀、隐藏文件、
#   非白名单后缀一律 404（不回显原因，避免目录探测）。
_ASSET_EXTS = {
    "database": frozenset((".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".svg")),
    "chroma_knowledge": frozenset((".pdf", ".jpg", ".jpeg", ".png", ".webp",
                                   ".mp4", ".txt", ".md")),
    "preview": frozenset((".jpg", ".jpeg", ".png", ".webp", ".gif")),
    "svg": frozenset((".svg", ".png")),
    "glb": frozenset((".glb", ".gltf", ".bin", ".jpg", ".jpeg", ".png", ".webp")),
}


def _asset_allowed(filename, allowed):
    parts = filename.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return False
    return os.path.splitext(parts[-1])[1].lower() in allowed


for _prefix, _root in _ASSET_MOUNTS:
    if not os.path.isdir(_root):
        continue

    def _make_asset_view(root, allowed):
        def view(filename):
            if not _asset_allowed(filename, allowed):
                abort(404)
            return send_from_directory(root, filename)
        return view

    app.add_url_rule(
        f'/{_prefix}/<path:filename>',
        endpoint=f'asset_{_prefix}',
        view_func=_make_asset_view(_root, _ASSET_EXTS[_prefix]),
    )


# ========== 3D 刻板建模接口 ==========
# 纹样图→ 高度场 → 一体式闭合刻板几何 → glTF / STL
# 渲染与交互在前端（Three.js），重计算在本侧完成，避免主线程卡顿。
# 模块本身已在文件顶部导入（CORS 需要它的响应头名单），这里只做注册。
try:
    if board_engine is not None:
        board_engine.register(app)
except Exception as _carve_err:  # 缺依赖时不阻塞主服务
    print(f"[warn] 刻板接口未启用: {_carve_err}")


# ========== 鉴权接口（JWT + Refresh Token）============
# ★ 必须放在**最后**注册：
#   auth 模块提供 /api/auth/register 与 /api/auth/login，
#   与本文件里原先的两个路由同路径。Flask/werkzeug 对
#   「同 rule + 同 method」的多个视图，**最后注册的那个生效** ——
#   所以放在文件末尾即可覆盖旧实现，无需删除旧代码。
#   （旧的注册/登录路由已在本文件中移除，此处仅为说明保留。）
try:
    if auth_module is not None:
        auth_module.register(app)
except Exception as _auth_reg_err:   # 缺依赖时不阻塞主服务
    print(f"[warn] 鉴权接口未启用: {_auth_reg_err}")


# ========== 管理员子系统（隐形入口 + 二次密钥 + RBAC）============
# ★ 与普通用户体系**完全隔离**：
#     独立 JWT 密钥 / 独立 token 类型 / 独立 aud / 独立表前缀 /
#     独立路由前缀（随机隐形路径）。普通用户的令牌无法访问管理端。
#   挂载路径由 ADMIN_PATH_PREFIX 决定，默认为随机生成的 /_adm_<16位hex>。
#   查看当前路径：python -m admin.cli status
try:
    import admin as admin_module
except Exception as _admin_imp_err:  # 缺依赖时不阻塞主服务
    admin_module = None
    print(f"[warn] 管理员子系统未加载: {_admin_imp_err}")

try:
    if admin_module is not None:
        admin_module.register(app)
        print(f"[admin] 管理后台已启用，入口: {admin_module.get_path_prefix()}/login")
except Exception as _admin_reg_err:  # 缺依赖时不阻塞主服务
    print(f"[warn] 管理端接口未启用: {_admin_reg_err}")

# ★ 管理员专用治理接口必须晚于 admin.register(app)：
#   路径前缀、Gate Key、JWT 与 RBAC 都由管理端子系统提供。
try:
    if governance_module is not None and hasattr(governance_module, "register_admin_api"):
        governance_module.register_admin_api(app)
except Exception as _gov_admin_reg_err:  # noqa: BLE001
    print(f"[warn] 管理员治理后台接口未启用: {_gov_admin_reg_err}")


# ========== 安全子系统注册 ==========
# ★ 放在最后：security 模块会读 app._srxz_cors_origins（CORS 上面刚设的）
try:
    if security_module is not None:
        security_module.register(app)
except Exception as _sec_reg_err:    # 缺依赖时不阻塞主服务
    print(f"[warn] 安全子系统未启用: {_sec_reg_err}")


# 本地启动：python server.py（Vercel 部署时不执行此块）
if __name__ == '__main__':
    # debug=False 避免 reloader 双进程导致端口占用/启动慢的困惑；需要热重载时手动改为 True
    # threaded=True 允许多请求并发（多人同时使用必须开；Flask 默认单线程会串行阻塞）
    # host 默认 0.0.0.0 供局域网/容器访问；仅本地调试可传 --local 改回 127.0.0.1
    _host = "127.0.0.1" if "--local" in sys.argv else "0.0.0.0"

    # ★ 静音健康探测的访问日志。
    #   watchdog.py 每 6s 打一次 /api/ai/health 探活，实测 server.log 171,283 行里
    #   169,725 行（99.1%）都是这一条，真实报错被彻底淹没，且该文件只 append 不轮转。
    #   这里只过滤这一条路径（含查询串），其余访问日志与错误照常记录。
    from werkzeug.serving import WSGIRequestHandler as _WSGIHandler

    class _QuietHealthHandler(_WSGIHandler):
        def log_request(self, code='-', size='-'):
            if (self.path or '').startswith('/api/ai/health'):
                return
            super().log_request(code, size)

    print(f"启动服务：http://{_host}:{PORT}  (Ctrl+C 停止)")
    app.run(host=_host, port=PORT, debug=False, threaded=True,
            request_handler=_QuietHealthHandler)
