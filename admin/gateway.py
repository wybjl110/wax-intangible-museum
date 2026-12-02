# -*- coding: utf-8 -*-
"""
访问隔离层：隐形入口 + 二次密钥 + IP 白名单
============================================================
★ 这一层是整个管理员体系的「门」。普通用户看到的前台路由里，
    根本不存在管理后台的地址 —— 不知道路径 = 无法访问。

★ 三道闸门（依次通过才能进入业务逻辑）
    ┌──────────────────────────────────────────────────┐
    │ 闸门1  隐形路径    随机前缀，如 /_adm_7f3a9c2e/... │
    │   ↓ 路径不对 → 404（和普通不存在的路由一样，不暴露）│
    │ 闸门2  二次密钥    X-Admin-Gate 头，服务端比对     │
    │   ↓ 密钥不对 → 403（不区分「路径错」和「密钥错」）│
    │ 闸门3  IP 白名单   可选，只放行指定网段            │
    │   ↓ 不在名单 → 403                               │
    │ ─────────────────────────────────────────────────│
    │ 之后才进入 JWT 鉴权 → RBAC 鉴权 → 业务逻辑        │
    └──────────────────────────────────────────────────┘

★ 为什么「隐形路径」只能算**降低攻击面**，不能算安全边界：
    路径可能通过 Referer 泄漏、浏览器历史、截图、前端源码残留
    泄露出去。所以后面必须叠密钥 + 令牌 + 权限三重校验。
    —— 这是设计上的诚实取舍，不是把它当唯一防线。

★ 三层的取舍
    · 隐形路径   成本最低（一个随机串），挡住 99% 的扫描器
    · 二次密钥   挡住「路径已泄露但没有密钥」的情况
    · IP 白名单  最强，但只适合固定办公网 —— 运维出差/在家就进不去了
    → 默认开启前两层，IP 白名单**默认关闭**，按需在后台开启。
"""
import os
import hmac
import ipaddress
import secrets
import threading

from admin import schema


# ============================================================
# 配置
# ============================================================
def _env_bool(name, default=False):
    v = (os.getenv(name) or "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def _env_int(name, default):
    try:
        return int(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


# ---- 隐形路径 ----
# 路径前缀存本地文件（不进版本库），生产环境建议用环境变量 ADMIN_PATH_PREFIX
_PATH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".admin_path")


def _read_or_create_path():
    """
    取（或首次生成）隐形路径前缀。

    生成规则：'_adm_' + 16 位十六进制随机数 —— 足够长且不引入特殊字符，
    避免 URL 编码问题。
    """
    env = (os.getenv("ADMIN_PATH_PREFIX") or "").strip()
    if env:
        return "/" + env.strip("/")
    try:
        if os.path.exists(_PATH_FILE):
            with open(_PATH_FILE, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return "/" + v.strip("/")
        v = "_adm_" + secrets.token_hex(8)
        with open(_PATH_FILE, "w", encoding="utf-8") as fp:
            fp.write(v)
        try:
            os.chmod(_PATH_FILE, 0o600)
        except OSError:
            pass
        return "/" + v
    except OSError:
        # 连文件都写不了 → 用进程内临时值（重启会变，安全性不降但不便）
        return "/_adm_" + secrets.token_hex(8)


# ---- 二次密钥 ----
_GATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".admin_gate")


def _read_or_create_gate():
    """
    取（或首次生成）前置访问密钥。

    ★ 密钥本体只在服务端保存，**不通过任何接口下发**。
      运维通过配置渠道（环境变量 / 部署平台密钥管理）交给管理员。
    """
    env = (os.getenv("ADMIN_GATE_KEY") or "").strip()
    if env:
        return env
    try:
        if os.path.exists(_GATE_FILE):
            with open(_GATE_FILE, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return v
        v = secrets.token_urlsafe(32)
        with open(_GATE_FILE, "w", encoding="utf-8") as fp:
            fp.write(v)
        try:
            os.chmod(_GATE_FILE, 0o600)
        except OSError:
            pass
        return v
    except OSError:
        return secrets.token_urlsafe(32)


PATH_PREFIX = _read_or_create_path()
GATE_KEY = _read_or_create_gate()
GATE_HEADER = "X-Admin-Gate"


def _warn_source_conflicts():
    """
    环境变量（.env）与本地文件的取值不一致时告警。

    ★ 为什么要告警而不是静默取环境变量：
      两者都「存在且不同」意味着有人改了 .env 却没同步文件，或反过来。
      此时真正生效的是 .env，但运维看 `admin/.admin_path` 会以为入口是另一个——
      排查时会一头雾水（「明明文件里是这个路径，怎么 404」）。
      只在启动时说一句，不打印密钥本体。
    """
    def _read(path):
        try:
            with open(path, "r", encoding="utf-8") as fp:
                return fp.read().strip()
        except OSError:
            return ""

    if (os.getenv("ADMIN_PATH_PREFIX") or "").strip():
        f = _read(_PATH_FILE)
        if f and f.strip("/") != PATH_PREFIX.strip("/"):
            print("[warn] ADMIN_PATH_PREFIX 与 admin/.admin_path 不一致，"
                  "以 .env 为准；当前入口：%s" % PATH_PREFIX)
    if (os.getenv("ADMIN_GATE_KEY") or "").strip():
        if _read(_GATE_FILE) not in ("", GATE_KEY):
            print("[warn] ADMIN_GATE_KEY 与 admin/.admin_gate 不一致，以 .env 为准")


_warn_source_conflicts()

# ---- IP 白名单 ----
IP_WHITELIST_ENABLED = _env_bool("ADMIN_IP_WHITELIST", False)

# ---- 失败计数 ----
# 同一 IP 连续 gate 校验失败多少次后临时封禁（防暴力猜密钥）
GATE_MAX_FAILS = _env_int("ADMIN_GATE_MAX_FAILS", 10)
GATE_LOCK_SECONDS = _env_int("ADMIN_GATE_LOCK_SECONDS", 300)

_gate_fail_lock = threading.Lock()
_gate_failures = {}       # ip -> [失败次数, 锁定截止时间戳]


# ============================================================
# 状态查询
# ============================================================
def status():
    """网关状态（供后台「系统信息」展示）。★ 绝不返回密钥本体。"""
    return {
        "pathPrefix": PATH_PREFIX,
        "gateHeader": GATE_HEADER,
        "gateConfigured": bool(GATE_KEY),
        "ipWhitelistEnabled": IP_WHITELIST_ENABLED,
        "gateMaxFails": GATE_MAX_FAILS,
        "gateLockSeconds": GATE_LOCK_SECONDS,
        "whitelistCount": schema.table_count("admin_ip_whitelist"),
    }


def reset_gate_failures(ip):
    """校验通过后清零该 IP 的失败计数。"""
    with _gate_fail_lock:
        _gate_failures.pop(ip, None)


def _register_failure(ip):
    """记录一次失败，返回是否因此被封禁。"""
    with _gate_fail_lock:
        rec = _gate_failures.get(ip)
        now = int(__import__("time").time())
        if not rec or rec[1] <= now:
            rec = [0, 0]
        rec[0] += 1
        if rec[0] >= GATE_MAX_FAILS:
            rec[1] = now + GATE_LOCK_SECONDS
        _gate_failures[ip] = rec
        return rec[1] > now


# ============================================================
# 校验
# ============================================================
def _client_ip(req):
    """
    取客户端 IP。

    ★ 信任 X-Forwarded-For 的**前提**是前面有可信反代（Nginx）。
      若直接暴露到公网，攻击者可以伪造 XFF 绕过 IP 白名单。
      只有配置了 TRUST_PROXY 才读 XFF，否则一律用 remote_addr。
    """
    if _env_bool("TRUST_PROXY", False):
        xff = req.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
    return req.remote_addr or "unknown"


def check_gate(req):
    """
    闸门2+3 校验：二次密钥 + IP 白名单。

    返回 (是否通过, 失败原因)。失败原因不区分「密钥错」和「IP 不在名单」，
    避免给攻击者提供探测反馈。
    """
    ip = _client_ip(req)

    # ---- IP 是否已被临时封禁 ----
    with _gate_fail_lock:
        rec = _gate_failures.get(ip)
        if rec and rec[1] > int(__import__("time").time()):
            return False, "rate_limited"

    # ---- IP 白名单（可选）----
    if IP_WHITELIST_ENABLED and not ip_in_whitelist(ip):
        _register_failure(ip)
        return False, "ip_not_allowed"

    # ---- 二次密钥 ----
    provided = req.headers.get(GATE_HEADER, "") or ""
    if not GATE_KEY:
        # 服务端没配密钥 → 直接拒绝，不放行（fail closed）
        return False, "gate_not_configured"
    if not hmac.compare_digest(provided, GATE_KEY):
        _register_failure(ip)
        return False, "invalid_gate"

    reset_gate_failures(ip)
    return True, ""


def ip_in_whitelist(ip):
    """
    判断 IP 是否在白名单内。

    支持三种来源（任一命中即放行）：
      1. 环境变量 ADMIN_IP_ALLOW（逗号分隔，支持 CIDR）
      2. 数据库 admin_ip_whitelist 表（后台可动态维护）
      3. 开关 ADMIN_IP_ALLOW_PRIVATE=1 时，允许私有网段（内网开发用）
    """
    if not ip or ip == "unknown":
        return False

    # ① 环境变量
    env_list = (os.getenv("ADMIN_IP_ALLOW") or "").split(",")
    for raw in env_list:
        raw = raw.strip()
        if raw and _ip_match(ip, raw):
            return True

    # ② 数据库
    try:
        rows = schema.get_conn().execute(
            "SELECT cidr FROM admin_ip_whitelist WHERE enabled=1").fetchall()
        for r in rows:
            if _ip_match(ip, r["cidr"]):
                return True
    except Exception:      # noqa: BLE001
        pass

    # ③ 私有网段兜底
    if _env_bool("ADMIN_IP_ALLOW_PRIVATE", False):
        try:
            addr = ipaddress.ip_address(ip)
            if addr.is_private or addr.is_loopback:
                return True
        except ValueError:
            pass
    return False


def _ip_match(ip, rule):
    """IP 是否命中单条规则（单 IP 或 CIDR）。"""
    rule = (rule or "").strip()
    if not rule:
        return False
    try:
        if "/" in rule:
            net = ipaddress.ip_network(rule, strict=False)
            return ipaddress.ip_address(ip) in net
        return ipaddress.ip_address(ip) == ipaddress.ip_address(rule)
    except ValueError:
        # 不是合法 IP/CIDR → 退化为字符串比较（兼容内网主机名）
        return ip == rule


# ============================================================
# 装饰器
# ============================================================
def require_gate(fn):
    """
    装饰器：所有 /admin/* 接口的第一道闸门。

    ★ 失败时返回 **404** 而非 403 ——
      对「路径不对」和「密钥不对」返回同一种结果，
      攻击者无法通过状态码区分这两种情况，进一步收敛信息。
    """
    from functools import wraps
    from flask import jsonify, request

    @wraps(fn)
    def wrapper(*args, **kwargs):
        ok, reason = check_gate(request)
        if not ok:
            return jsonify({
                "code": 404,
                "msg": "资源不存在",
            }), 404
        return fn(*args, **kwargs)

    return wrapper
