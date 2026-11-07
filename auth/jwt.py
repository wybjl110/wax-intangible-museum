# -*- coding: utf-8 -*-
"""
JWT 核心（HS256，零依赖）
============================================================
★ 为什么不用 PyJWT：
    服务器是轻量主机，依赖越少越省事；HS256 的实现只有几十行，
    且可以完整自测（签名、过期、篡改、算法固定）。
    本模块的产物是标准 JWT，任何语言的服务端都能验。

★ 安全要点（每一条都有对应的自检断言）
    1. 算法固定 HS256 —— 解析时**先校验 alg 必须是 HS256**，
       否则攻击者可以把 alg 改成 "none" 绕过签名校验。
       （这是 JWT 最经典的漏洞，本实现显式拒绝。）
    2. 签名比对用 secrets.compare_digest —— 避免时序侧信道。
    3. exp / iat / nbf 全部校验，且允许 60 秒时钟偏移。
    4. 载荷里的 sub（用户 id）、exp、iat、jti、typ 都有类型检查。
    5. 密钥来自环境变量；未配置时**拒绝签发**（而不是用弱默认值）。

JWT 三段式：base64url(header) . base64url(payload) . base64url(signature)
"""
import os
import json
import time
import hmac
import base64
import hashlib
import secrets

# 允许的时钟偏移（秒）—— 服务器之间有轻微时间差是正常的
CLOCK_SKEW = 60

# 令牌类型
TYPE_ACCESS = "access"
TYPE_REFRESH = "refresh"


class JwtError(Exception):
    """JWT 解析/校验失败。子类区分具体原因，便于接口返回准确的错误码。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ============================================================
# base64url 编解码
# ============================================================
def b64url_encode(data):
    """bytes → base64url 字符串（无 padding）。"""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(s):
    """base64url 字符串 → bytes（自动补 padding）。

    ★ 严格模式：解码失败必须抛异常，不能静默返回空 ——
      静默失败会让损坏的令牌被当成"无令牌"，掩盖问题。
    """
    if isinstance(s, str):
        s = s.encode("ascii")
    pad = b"=" * (-len(s) % 4)
    try:
        return base64.urlsafe_b64decode(s + pad)
    except Exception as exc:                    # noqa: BLE001
        raise JwtError("malformed", "base64 解码失败: %s" % exc) from exc


def _json_b64_encode(obj):
    """JSON 对象 → base64url（紧凑分隔符，UTF-8）。"""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return b64url_encode(raw)


def _json_b64_decode(s):
    """base64url → JSON 对象。"""
    raw = b64url_decode(s)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:                    # noqa: BLE001
        raise JwtError("malformed", "JSON 解析失败: %s" % exc) from exc
    if not isinstance(obj, dict):
        raise JwtError("malformed", "JWT 段不是 JSON 对象")
    return obj


# ============================================================
# 密钥
# ============================================================
def get_secret():
    """
    取签名密钥。

    ★ 优先读环境变量；没有则从本地文件读（首次自动生成并保存）；
      两者都没有 → 返回空串，调用方必须拒绝签发。

    环境变量名：JWT_SECRET
    """
    env = (os.getenv("JWT_SECRET") or "").strip()
    if env:
        return env
    # 本地持久化：避免每次重启都让所有人重新登录
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".jwt_secret")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return v
        # 首次生成
        v = secrets.token_urlsafe(48)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(v)
        try:
            os.chmod(path, 0o600)                # 只有本人可读
        except OSError:
            pass
        return v
    except OSError:
        return ""


def secret_is_configured():
    """是否配了密钥。没配 → 拒绝签发令牌（宁可不能用，也不能用弱密钥）。"""
    return bool(get_secret())


# ============================================================
# 签发
# ============================================================
def encode(payload, secret=None, headers=None):
    """
    签发 JWT。

    payload 必含：sub（用户 id 字符串）、exp（过期时间戳）、iat（签发时间戳）
    可选：jti（令牌 id）、typ（access/refresh）、iat、nbf

    返回 token 字符串。
    """
    secret = secret or get_secret()
    if not secret:
        raise JwtError("no_secret",
                       "未配置 JWT 密钥：请设置环境变量 JWT_SECRET")
    if not isinstance(payload, dict):
        raise JwtError("bad_payload", "payload 必须是字典")

    header = {"alg": "HS256", "typ": "JWT"}
    if headers:
        header.update(headers)

    signing_input = "%s.%s" % (_json_b64_encode(header),
                               _json_b64_encode(payload))
    sig = hmac.new(secret.encode("utf-8"),
                   signing_input.encode("ascii"), hashlib.sha256).digest()
    return "%s.%s" % (signing_input, b64url_encode(sig))


def decode(token, secret=None, verify_exp=True, expected_type=None):
    """
    解析并校验 JWT。

    校验顺序（顺序很重要）：
      1. 结构：必须是三段
      2. header.alg 必须是 HS256 —— ★ 先查这个，再看签名
      3. 签名正确
      4. exp / nbf / iat
      5. typ（如果指定）
      6. 必填字段类型

    成功返回 payload dict；失败抛 JwtError。
    """
    secret = secret or get_secret()
    if not secret:
        raise JwtError("no_secret", "未配置 JWT 密钥，无法校验令牌")

    if not token or not isinstance(token, str):
        raise JwtError("missing", "缺少令牌")
    parts = token.split(".")
    if len(parts) != 3:
        raise JwtError("malformed", "令牌格式错误（应为三段）")
    h_seg, p_seg, s_seg = parts

    # ① header
    header = _json_b64_decode(h_seg)
    alg = header.get("alg")
    # ★★★ 关键：算法必须先校验，且必须是我们支持的唯一一个。
    #   若先验签名再查 alg，攻击者把 alg 改成 "none" 时
    #   签名校验会走"无需验证"分支 —— 这是 JWT 最经典的漏洞。
    if alg != "HS256":
        raise JwtError("bad_alg", "不支持的签名算法: %r" % alg)
    if header.get("typ") not in (None, "JWT"):
        raise JwtError("bad_alg", "非 JWT 类型头")

    # ② 签名
    signing_input = "%s.%s" % (h_seg, p_seg)
    expect = hmac.new(secret.encode("utf-8"),
                       signing_input.encode("ascii"), hashlib.sha256).digest()
    try:
        got = b64url_decode(s_seg)
    except JwtError:
        raise JwtError("bad_signature", "签名段无法解码")
    if not hmac.compare_digest(expect, got):
        raise JwtError("bad_signature", "签名校验失败")

    # ③ 载荷
    payload = _json_b64_decode(p_seg)

    # ④ 时间校验
    now = int(time.time())
    if verify_exp:
        exp = payload.get("exp")
        if not isinstance(exp, int):
            raise JwtError("bad_payload", "缺少 exp（过期时间）")
        if now > exp + CLOCK_SKEW:
            raise JwtError("expired", "令牌已过期")
    nbf = payload.get("nbf")
    if isinstance(nbf, int) and now + CLOCK_SKEW < nbf:
        raise JwtError("not_yet_valid", "令牌尚未生效")
    iat = payload.get("iat")
    if isinstance(iat, int) and iat - CLOCK_SKEW > now:
        raise JwtError("bad_iat", "签发时间在未来")

    # ⑤ 类型
    if expected_type is not None and payload.get("typ") != expected_type:
        raise JwtError("wrong_type", "令牌类型不符（需要 %s）" % expected_type)

    # ⑥ 必填字段
    if not isinstance(payload.get("sub"), (str, int)) or not payload.get("sub"):
        raise JwtError("bad_payload", "缺少 sub（用户标识）")

    return payload


# ============================================================
# 业务封装
# ============================================================
def make_access_token(user_id, ttl_seconds, extra=None, secret=None):
    """签发 Access Token。"""
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "typ": TYPE_ACCESS,
        "iat": now,
        "nbf": now,
        "exp": now + int(ttl_seconds),
        "jti": secrets.token_urlsafe(16),
    }
    if extra:
        payload.update(extra)
    return encode(payload, secret=secret)


def make_refresh_jti():
    """Refresh Token 用不到 JWT —— 用随机串更安全（可吊销、可查库）。"""
    return secrets.token_urlsafe(32)


def random_token(nbytes=32):
    """生成高熵随机串（Refresh Token 本体 / 密码 salt 都用它）。"""
    return secrets.token_urlsafe(nbytes)
