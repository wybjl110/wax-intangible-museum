# -*- coding: utf-8 -*-
"""
管理员令牌：独立 JWT + Refresh Token 轮换
============================================================
★ 与普通用户令牌**完全隔离**，三重隔离：
    1. 独立签名密钥（ADMIN_JWT_SECRET ≠ JWT_SECRET）
    2. 独立 typ（admin_access / admin_refresh），普通令牌 typ 不匹配直接拒
    3. 独立 aud（"admin"），签发时写死，校验时必须匹配
    → 就算普通用户的 Access Token 泄露，攻击者也拿不到管理端权限。
      反之亦然。两侧令牌互不通用。

★ Access Token   JWT / HS256 / 15 分钟
    无状态，校验快，载荷里带 role 与 permission 快照。

★ Refresh Token  256 位随机串 / 7 天 / HttpOnly Cookie
    存服务端（只存哈希）才有「可吊销」能力 —— 禁用账号/强制下线立刻生效。

★ 轮换式刷新
    每次刷新都换新令牌、旧令牌立即作废。
    若检测到「已作废的 refresh 又被使用」→ 令牌被盗 → 吊销该管理员全部会话。
    （OAuth 2.0 Security BCP 的标准做法）
"""
import os
import json
import time
import hmac
import base64
import hashlib
import secrets
import threading
from datetime import datetime, timedelta

from admin import schema

# ============================================================
# 独立密钥
# ============================================================
_SECRET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".admin_jwt_secret")


def get_secret():
    """
    取管理员专用签名密钥。

    ★ 绝不复用 JWT_SECRET —— 一旦普通用户侧密钥泄露，
      攻击者仍无法伪造管理员令牌。这是隔离的关键一环。
    """
    env = (os.getenv("ADMIN_JWT_SECRET") or "").strip()
    if env:
        return env
    try:
        if os.path.exists(_SECRET_FILE):
            with open(_SECRET_FILE, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return v
        v = secrets.token_urlsafe(48)
        with open(_SECRET_FILE, "w", encoding="utf-8") as fp:
            fp.write(v)
        try:
            os.chmod(_SECRET_FILE, 0o600)
        except OSError:
            pass
        return v
    except OSError:
        return ""


def secret_is_configured():
    return bool(get_secret())


# ============================================================
# 配置
# ============================================================
ACCESS_TTL = int(os.getenv("ADMIN_ACCESS_TTL", "900"))            # 15 分钟
REFRESH_TTL = int(os.getenv("ADMIN_REFRESH_TTL", "604800"))       # 7 天
REFRESH_TTL_REMEMBER = int(os.getenv("ADMIN_REFRESH_TTL_REMEMBER", "2419200"))  # 28 天
COOKIE_NAME = os.getenv("ADMIN_COOKIE_NAME", "srxz_admin_refresh")
COOKIE_SECURE = (os.getenv("ADMIN_COOKIE_SECURE", "0") or "0").strip() in ("1", "true", "True")
COOKIE_SAMESITE = (os.getenv("ADMIN_COOKIE_SAMESITE", "Strict") or "Strict").strip()
AUDIENCE = "admin"

TYPE_ACCESS = "admin_access"
TYPE_REFRESH = "admin_refresh"

CLOCK_SKEW = 60


class TokenError(Exception):
    """令牌解析/校验失败。"""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ============================================================
# base64url / JSON
# ============================================================
def _b64e(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(s):
    if isinstance(s, str):
        s = s.encode("ascii")
    try:
        return base64.urlsafe_b64decode(s + b"=" * (-len(s) % 4))
    except Exception as exc:        # noqa: BLE001
        raise TokenError("malformed", "base64 解码失败") from exc


def _jenc(obj):
    return _b64e(json.dumps(obj, ensure_ascii=False,
                            separators=(",", ":")).encode("utf-8"))


def _jdec(seg):
    try:
        obj = json.loads(_b64d(seg).decode("utf-8"))
    except Exception as exc:        # noqa: BLE001
        raise TokenError("malformed", "JWT 段解析失败") from exc
    if not isinstance(obj, dict):
        raise TokenError("malformed", "JWT 段不是 JSON 对象")
    return obj


# ============================================================
# 编解码
# ============================================================
def encode(payload, secret=None):
    """签发 HS256 JWT。"""
    secret = secret or get_secret()
    if not secret:
        raise TokenError("no_secret", "未配置管理员 JWT 密钥")
    header = {"alg": "HS256", "typ": "JWT"}
    signing_input = "%s.%s" % (_jenc(header), _jenc(payload))
    sig = hmac.new(secret.encode("utf-8"),
                   signing_input.encode("ascii"), hashlib.sha256).digest()
    return "%s.%s" % (signing_input, _b64e(sig))


def decode(token, secret=None, expected_type=None, verify_aud=True):
    """
    解析并校验管理员 JWT。

    ★ 校验顺序（顺序本身就是防御）：
        1. 结构三段
        2. header.alg 必须 HS256  ← alg=none 攻击在这里被挡
        3. 签名
        4. aud 必须等于 "admin"  ← 普通用户令牌在这里被挡
        5. exp / nbf / iat
        6. typ
    """
    secret = secret or get_secret()
    if not secret:
        raise TokenError("no_secret", "未配置管理员 JWT 密钥")
    if not token or not isinstance(token, str):
        raise TokenError("missing", "缺少令牌")
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("malformed", "令牌格式错误")
    h_seg, p_seg, s_seg = parts

    header = _jdec(h_seg)
    if header.get("alg") != "HS256":
        raise TokenError("bad_alg", "不支持的签名算法")
    if header.get("typ") not in (None, "JWT"):
        raise TokenError("bad_alg", "非 JWT 类型头")

    signing_input = "%s.%s" % (h_seg, p_seg)
    expect = hmac.new(secret.encode("utf-8"),
                      signing_input.encode("ascii"), hashlib.sha256).digest()
    try:
        got = _b64d(s_seg)
    except TokenError:
        raise TokenError("bad_signature", "签名段无法解码")
    if not hmac.compare_digest(expect, got):
        raise TokenError("bad_signature", "签名校验失败")

    payload = _jdec(p_seg)

    if verify_aud and payload.get("aud") != AUDIENCE:
        raise TokenError("wrong_aud", "令牌受众不匹配（非管理端令牌）")

    now = int(time.time())
    exp = payload.get("exp")
    if not isinstance(exp, int):
        raise TokenError("bad_payload", "缺少 exp")
    if now > exp + CLOCK_SKEW:
        raise TokenError("expired", "令牌已过期")
    nbf = payload.get("nbf")
    if isinstance(nbf, int) and now + CLOCK_SKEW < nbf:
        raise TokenError("not_yet_valid", "令牌尚未生效")
    iat = payload.get("iat")
    if isinstance(iat, int) and iat - CLOCK_SKEW > now:
        raise TokenError("bad_iat", "签发时间在未来")

    if expected_type is not None and payload.get("typ") != expected_type:
        raise TokenError("wrong_type", "令牌类型不符")

    if not isinstance(payload.get("sub"), (str, int)) or not payload.get("sub"):
        raise TokenError("bad_payload", "缺少 sub")

    return payload


def make_access_token(admin_id, username, role_code, permissions,
                      ttl_seconds=None, extra=None, token_version=1):
    """
    签发管理员 Access Token。载荷里带权限快照与令牌版本号。

    ★ token_version 的作用：
      Access Token 是无状态的，改密码/禁用账号后**无法**靠删记录让它失效。
      所以把「令牌版本号」写进载荷 —— 账号的版本号一涨，
      旧令牌对不上号就自动作废（等价于「让所有旧令牌过期」，
      但是立即生效，不需要等 15 分钟自然过期）。
    """
    now = int(time.time())
    ttl = int(ttl_seconds or ACCESS_TTL)
    payload = {
        "sub": str(admin_id),
        "typ": TYPE_ACCESS,
        "aud": AUDIENCE,
        "iat": now,
        "nbf": now,
        "exp": now + ttl,
        "jti": secrets.token_urlsafe(16),
        "username": username,
        "role": role_code,
        "perms": list(permissions or []),
        "tv": int(token_version or 1),
    }
    if extra:
        payload.update(extra)
    return encode(payload)


def make_refresh_token():
    """Refresh Token 本体：256 位随机串（不透明，不做 JWT）。"""
    return secrets.token_urlsafe(32)


def hash_token(token):
    """Refresh Token → SHA-256 哈希（库中只存这个）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ============================================================
# Refresh Token 持久化
# ============================================================
def issue_refresh_token(admin_id, token, device_id="", ttl_seconds=None,
                        user_agent="", ip=""):
    """登记 Refresh Token。返回记录 id。"""
    schema.init_db()
    ttl = int(ttl_seconds or REFRESH_TTL)
    expires_at = (datetime.now() + timedelta(seconds=ttl)).isoformat(
        timespec="seconds")
    conn = schema.get_conn()
    with schema._write_lock:
        cur = conn.execute(
            "INSERT INTO admin_refresh_token "
            "(admin_id, jti, token_hash, device_id, expires_at, created_at, "
            " user_agent, ip) VALUES (?,?,?,?,?,?,?,?)",
            (int(admin_id), secrets.token_urlsafe(16), hash_token(token),
             device_id or "", expires_at, schema._now(),
             (user_agent or "")[:200], (ip or "")[:60]))
        conn.commit()
        return cur.lastrowid


def find_by_token(token):
    """按明文查记录（含已吊销的 —— 用于检测令牌复用）。"""
    schema.init_db()
    row = schema.get_conn().execute(
        "SELECT * FROM admin_refresh_token WHERE token_hash=?",
        (hash_token(token),)).fetchone()
    return dict(row) if row else None


def revoke_by_token(token, admin_id=None, reason="logout"):
    """吊销一个 Refresh Token。"""
    schema.init_db()
    conn = schema.get_conn()
    with schema._write_lock:
        cur = conn.execute(
            "UPDATE admin_refresh_token SET revoked_at=?, revoked_by=?, "
            "revoked_reason=? WHERE token_hash=? AND revoked_at IS NULL",
            (schema._now(), admin_id, reason, hash_token(token)))
        conn.commit()
        return cur.rowcount > 0


def revoke_all_for_admin(admin_id, reason="logout_all", by=None):
    """吊销某管理员的全部会话（强制下线 / 离职 / 检测到令牌被盗）。"""
    schema.init_db()
    conn = schema.get_conn()
    with schema._write_lock:
        cur = conn.execute(
            "UPDATE admin_refresh_token SET revoked_at=?, revoked_by=?, "
            "revoked_reason=? WHERE admin_id=? AND revoked_at IS NULL",
            (schema._now(), by, reason, int(admin_id)))
        conn.commit()
        return cur.rowcount


def list_active_sessions(admin_id=None):
    """列出有效会话（管理员「登录设备管理」用）。"""
    schema.init_db()
    if admin_id is None:
        rows = schema.get_conn().execute(
            "SELECT r.*, a.username, a.real_name FROM admin_refresh_token r "
            "LEFT JOIN admin a ON a.id = r.admin_id "
            "WHERE r.revoked_at IS NULL AND r.expires_at > ? "
            "ORDER BY r.created_at DESC", (schema._now(),)).fetchall()
    else:
        rows = schema.get_conn().execute(
            "SELECT r.*, a.username, a.real_name FROM admin_refresh_token r "
            "LEFT JOIN admin a ON a.id = r.admin_id "
            "WHERE r.admin_id=? AND r.revoked_at IS NULL AND r.expires_at > ? "
            "ORDER BY r.created_at DESC",
            (int(admin_id), schema._now())).fetchall()
    return [dict(r) for r in rows]


def count_active(admin_id=None):
    schema.init_db()
    if admin_id is None:
        row = schema.get_conn().execute(
            "SELECT COUNT(*) AS n FROM admin_refresh_token "
            "WHERE revoked_at IS NULL AND expires_at > ?",
            (schema._now(),)).fetchone()
    else:
        row = schema.get_conn().execute(
            "SELECT COUNT(*) AS n FROM admin_refresh_token "
            "WHERE admin_id=? AND revoked_at IS NULL AND expires_at > ?",
            (int(admin_id), schema._now())).fetchone()
    return int(row["n"])


def purge_expired(days=7):
    """清理过期且已吊销的记录（定时任务调用）。"""
    schema.init_db()
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    conn = schema.get_conn()
    with schema._write_lock:
        cur = conn.execute(
            "DELETE FROM admin_refresh_token WHERE expires_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount


# ============================================================
# Cookie 辅助
# ============================================================
def set_refresh_cookie(resp, token, max_age=None):
    """把 Refresh Token 写进 HttpOnly Cookie。"""
    resp.set_cookie(
        COOKIE_NAME, token,
        max_age=int(max_age or REFRESH_TTL),
        httponly=True,              # ★ JS 读不到 → XSS 偷不走
        secure=COOKIE_SECURE,       # ★ 生产环境必须 True（只走 HTTPS）
        samesite=COOKIE_SAMESITE,   # ★ Strict：管理端不该有跨站场景
        path="/",
    )


def clear_refresh_cookie(resp):
    resp.set_cookie(COOKIE_NAME, "", max_age=0, httponly=True,
                    secure=COOKIE_SECURE, samesite=COOKIE_SAMESITE, path="/")
