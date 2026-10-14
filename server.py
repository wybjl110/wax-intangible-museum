# -*- coding: utf-8 -*-
import os
import sys
import json
import base64
import sqlite3
import hashlib
import secrets
from datetime import datetime
import requests
from flask import Flask, request, send_from_directory, jsonify
from flask_cors import CORS
from openai import OpenAI

# ==================== 配置加载 ====================
# 本地开发：自动读取同目录 .env 文件（需 pip install python-dotenv）
# Vercel 部署：.env 不会上传，请在 Vercel 后台 Settings -> Environment Variables 配置同名变量
try:
    from dotenv import load_dotenv
    load_dotenv()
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

app = Flask(__name__, static_folder=PUBLIC_DIR)
CORS(app)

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


# 生图接口：完全走豆包 Seedream（多模型自动降级）
@app.route("/api/generate-image", methods=["POST"])
def generate_image():
    try:
        data = json.loads(request.data or "{}")
        prompt = (data.get("prompt") or "").strip()
        size = data.get("size") or IMAGE_SIZE
        if not prompt:
            return jsonify({"code": 400, "msg": "提示词不能为空"}), 400

        # 安全红线：拦截违规提示词
        safe, word = check_prompt_safe(prompt)
        if not safe:
            return jsonify({"code": 400, "msg": "内容涉及违规，已被安全策略拦截"}), 400

        # 确定要用的模型：优先缓存的可用模型 -> 配置主模型 -> 候选列表逐个探测
        model_list = []
        if _IMAGE_MODEL_READY.get("model"):
            model_list = [_IMAGE_MODEL_READY["model"]]
        else:
            model_list = [IMAGE_MODEL_NAME] + [m for m in IMAGE_MODEL_CANDIDATES if m != IMAGE_MODEL_NAME]

        img_b64 = None
        last_error = None
        not_open = False

        # 原生方舟生图接口（与官方 curl 参数一一对应，含 watermark 等）
        api_key = os.getenv("ARK_API_KEY") or VOLC_SK or VOLC_AK
        gen_url = ARK_BASE_URL.rstrip("/") + "/images/generations"
        gen_headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        }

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
                resp = requests.post(gen_url, headers=gen_headers, json=body, timeout=90)
                resp_json = resp.json() if resp.text else {}

                if resp.status_code != 200:
                    err = resp_json.get("error", {})
                    err_code = err.get("code", "")
                    err_msg = err.get("message", resp.text[:200])
                    if any(k in err_msg for k in ("敏感", "违规", "审核", "risk", "moderation", "reject", "safety")):
                        return jsonify({"code": 400, "msg": "内容未通过安全审核，请调整描述后重试"}), 400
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
                    r = requests.get(img_url, timeout=60)
                    r.raise_for_status()
                    img_b64 = base64.b64encode(r.content).decode("ascii")

                if img_b64:
                    _IMAGE_MODEL_READY["model"] = model
                    _IMAGE_MODEL_READY["tested"] = True
                    break
                else:
                    last_error = "模型 %s 未返回图片数据" % model
            except requests.exceptions.RequestException as e:
                last_error = str(e)
                continue
            except Exception as e:
                last_error = str(e)
                if any(k in last_error for k in ("敏感", "违规", "审核", "risk", "moderation", "reject", "safety")):
                    return jsonify({"code": 400, "msg": "内容未通过安全审核，请调整描述后重试"}), 400
                continue

        if img_b64:
            raw_bytes = base64.b64decode(img_b64)
            mime = detect_image_mime(raw_bytes)
            return jsonify({"code": 200, "data": {"b64": img_b64, "mime": mime}})

        # 全部候选都失败：给出清晰、可操作的提示
        if not_open:
            return jsonify({
                "code": 500,
                "msg": "豆包生图模型尚未开通。请前往火山方舟控制台（console.volcengine.com/ark）-> 模型广场，"
                       "开通任一「Seedream」生图模型（开通免费并赠送体验额度），开通后即可使用，无需改代码。",
            }), 500
        return jsonify({"code": 500, "msg": "生图服务暂不可用：" + (last_error or "未知错误")}), 500
    except Exception as err:
        msg = str(err)
        if any(k in msg for k in ("敏感", "违规", "审核", "risk", "moderation", "reject", "safety")):
            return jsonify({"code": 400, "msg": "内容未通过安全审核，请调整描述后重试"}), 400
        return jsonify({"code": 500, "msg": msg}), 500


# 兼容旧路径（原有 /generate-image）
# 注意：前端已统一走 /api/generate-image，此别名保留仅为兼容历史外链
@app.route("/generate-image", methods=["POST"])
def generate_image_legacy():
    return generate_image()


# ==================== 用户注册 ====================
@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    try:
        data = json.loads(request.data or "{}")
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip().lower()
        phone = (data.get("phone") or "").strip()
        password = data.get("password") or ""

        if not name:
            return jsonify({"code": 400, "msg": "昵称不能为空"}), 400
        if not email or "@" not in email:
            return jsonify({"code": 400, "msg": "邮箱格式不正确"}), 400
        if len(password) < 6:
            return jsonify({"code": 400, "msg": "密码至少6位"}), 400

        conn = _get_db()
        cur = conn.cursor()
        exists = cur.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if exists:
            conn.close()
            return jsonify({"code": 409, "msg": "该邮箱已注册"}), 409

        cur.execute(
            "INSERT INTO users (name, email, phone, password_hash, created_at) VALUES (?,?,?,?,?)",
            (name, email, phone, _hash_password(password), datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        conn.close()
        return jsonify({"code": 200, "data": {"name": name, "email": email}})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


# ==================== 用户登录 ====================
@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    try:
        data = json.loads(request.data or "{}")
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""

        if not email or not password:
            return jsonify({"code": 400, "msg": "邮箱和密码不能为空"}), 400

        conn = _get_db()
        cur = conn.cursor()
        row = cur.execute("SELECT name, email, password_hash FROM users WHERE email=?", (email,)).fetchone()
        conn.close()

        if not row:
            return jsonify({"code": 404, "msg": "该账号尚未注册"}), 404
        if not _verify_password(password, row["password_hash"]):
            return jsonify({"code": 401, "msg": "密码错误"}), 401

        return jsonify({"code": 200, "data": {"name": row["name"], "email": row["email"]}})
    except Exception as err:
        return jsonify({"code": 500, "msg": str(err)}), 500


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

# 首页静态页面
@app.route('/')
def index():
    return send_from_directory(PUBLIC_DIR, "index.html")


# 其余静态资源（pattern-img / js / ai-img 等），根目录为 pages/
@app.route('/<path:filename>')
def serve_static(filename):
    return send_from_directory(PUBLIC_DIR, filename)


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
)

for _prefix, _root in _ASSET_MOUNTS:
    if not os.path.isdir(_root):
        continue

    def _make_asset_view(root):
        def view(filename):
            return send_from_directory(root, filename)
        return view

    app.add_url_rule(
        f'/{_prefix}/<path:filename>',
        endpoint=f'asset_{_prefix}',
        view_func=_make_asset_view(_root),
    )


# ========== 3D 刻板建模接口 ==========
# 纹样图→ 高度场 → 一体式闭合刻板几何 → glTF / STL
# 渲染与交互在前端（Three.js），重计算在本侧完成，避免主线程卡顿。
try:
    import carve_api
    carve_api.register(app)
except Exception as _carve_err:  # 缺依赖时不阻塞主服务
    print(f"[warn] 刻板接口未启用: {_carve_err}")


# 本地启动：python server.py（Vercel 部署时不执行此块）
if __name__ == '__main__':
    # debug=False 避免 reloader 双进程导致端口占用/启动慢的困惑；需要热重载时手动改为 True
    # threaded=True 允许多请求并发（多人同时使用必须开；Flask 默认单线程会串行阻塞）
    # host 默认 0.0.0.0 供局域网/容器访问；仅本地调试可传 --local 改回 127.0.0.1
    _host = "127.0.0.1" if "--local" in sys.argv else "0.0.0.0"
    print(f"启动服务：http://{_host}:{PORT}  (Ctrl+C 停止)")
    app.run(host=_host, port=PORT, debug=False, threaded=True)
