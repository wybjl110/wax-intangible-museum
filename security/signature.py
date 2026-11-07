# -*- coding: utf-8 -*-
"""
接口签名（HMAC-SHA256）
============================================================
★ 解决什么问题
    Bearer Token 保护的是「你是谁」，但防不住：
    · **重放** —— 抓到一个合法请求，原样再发 1000 次
    · **篡改** —— 抓到一个请求，把 body 里的价格改成 0.01 再发
    签名机制给每个请求加上「不可伪造的凭证」，服务端验签：
    · 签名对不上 → 请求被改过
    · timestamp 超期 → 请求是旧的
    · nonce 重复 → 请求被重放

★ 签名内容（canonical string）
    METHOD \n PATH \n TIMESTAMP \n NONCE \n SHA256(body)

    ★ body 要算哈希而不是直接拼进去：
      JSON 的键序、空白、编码都可能变，直接拼会导致同样的请求
      算出不同签名。用 body 的 SHA-256 则字节级稳定。
    ★ 用 \n 分隔各段：防止「参数拼接歧义」
      （a=1&b=2 与 b=2&a=1 拼起来不一样，签名才有效）

★ 时间窗口
    默认 ±300 秒。太短会因网络延迟误杀，太长则重放窗口变大。

★ nonce 防重放
    服务端记住最近 N 秒用过的 nonce，重复即拒。
    ★ 单机内存实现；多实例需要 Redis。
    ★ 内存条目有上限（防内存涨），超了按时间淘汰最旧的。

★ 什么时候需要签名
    不是所有接口都要 —— 签名会增加前后端复杂度。
    适合的：金额/权益相关的写操作、对外开放的 API。
    内部接口用 Bearer Token + 限流 + 校验就够了。
    ★ 本模块提供「可选启用」：默认不强制，按接口逐个开。
"""
import os
import time
import hmac
import hashlib
import json
import threading

# 签名密钥：与 JWT 密钥分开（不同用途、不同泄露影响面）
def _get_secret():
    env = (os.getenv("API_SIGN_SECRET") or "").strip()
    if env:
        return env
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".api_sign_secret")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return v
        v = hashlib.sha256(os.urandom(32)).hexdigest()
        with open(path, "w", encoding="utf-8") as fp:
            fp.write(v)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return v
    except OSError:
        return ""


# ============================================================
# Nonce 防重放
# ============================================================
class _NonceCache:
    """记录最近用过的 nonce（按过期时间清理）。"""

    def __init__(self, ttl=300, max_entries=20000):
        self.ttl = ttl
        self.max_entries = max_entries
        self._seen = {}          # nonce → 过期时间戳
        self._lock = threading.Lock()

    def seen_before(self, nonce, now=None):
        """nonce 是否已用过（用过就返回 True）。同时记录本次。"""
        now = now or time.time()
        with self._lock:
            self._cleanup(now)
            if nonce in self._seen:
                return True
            self._seen[nonce] = now + self.ttl
            if len(self._seen) > self.max_entries:
                # 超上限 → 丢最早过期的
                for k in sorted(self._seen, key=lambda x: self._seen[x])[:1000]:
                    self._seen.pop(k, None)
            return False

    def _cleanup(self, now):
        expired = [k for k, exp in self._seen.items() if exp < now]
        for k in expired:
            self._seen.pop(k, None)


NONCES = _NonceCache()


# ============================================================
# 签名计算
# ============================================================
def canonical_string(method, path, timestamp, nonce, body=b""):
    """构造待签名的规范化字符串。"""
    body_hash = hashlib.sha256(body or b"").hexdigest()
    return "\n".join([
        (method or "GET").upper(),
        path or "/",
        str(timestamp or ""),
        str(nonce or ""),
        body_hash,
    ])


def sign(method, path, timestamp, nonce, body=b"", secret=None):
    """计算签名（hex）。"""
    secret = secret or _get_secret()
    if not secret:
        return ""
    msg = canonical_string(method, path, timestamp, nonce, body)
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def sign_headers(method, path, body=b"", secret=None, timestamp=None, nonce=None):
    """
    生成请求头（含签名）。

    返回 dict：
        X-Sign-Timestamp  时间戳（秒）
        X-Sign-Nonce      随机串
        X-Sign-Signature  签名
    """
    ts = int(timestamp if timestamp is not None else time.time())
    nc = nonce or os.urandom(12).hex()
    sig = sign(method, path, ts, nc, body, secret)
    return {
        "X-Sign-Timestamp": str(ts),
        "X-Sign-Nonce": nc,
        "X-Sign-Signature": sig,
    }


# ============================================================
# 校验
# ============================================================
class SignError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def verify(method, path, body=b"", headers=None, secret=None,
           window=300, check_nonce=True):
    """
    校验请求签名。

    返回 (是否通过, 错误说明)

    ★ 校验顺序（先便宜后昂贵）：
        1. 头是否齐全
        2. 时间戳是否在窗口内
        3. 签名是否匹配（常量时间比较）
        4. nonce 是否重复
    """
    headers = headers or {}
    ts = headers.get("X-Sign-Timestamp") or headers.get("x-sign-timestamp")
    nc = headers.get("X-Sign-Nonce") or headers.get("x-sign-nonce")
    sig = headers.get("X-Sign-Signature") or headers.get("x-sign-signature")
    if not (ts and nc and sig):
        return False, "缺少签名头（X-Sign-Timestamp / X-Sign-Nonce / X-Sign-Signature）"

    try:
        ts_i = int(ts)
    except (TypeError, ValueError):
        return False, "签名时间戳格式错误"

    now = int(time.time())
    if abs(now - ts_i) > window:
        return False, "请求时间戳超出允许窗口（%d 秒）" % window

    secret = secret or _get_secret()
    if not secret:
        return False, "服务端未配置签名密钥"

    expect = sign(method, path, ts_i, nc, body, secret)
    # ★ 用常量时间比较，避免时序侧信道
    if not hmac.compare_digest(expect, str(sig)):
        return False, "签名校验失败"

    if check_nonce and NONCES.seen_before(nc, now):
        return False, "请求已被重放（nonce 重复）"

    return True, ""


def verify_request(secret=None, window=300, check_nonce=True):
    """
    从当前 Flask 请求里取头并校验。

    返回 (是否通过, 错误说明)
    """
    from flask import request
    ok, msg = verify(request.method, request.path,
                      body=request.get_data() or b"",
                      headers=request.headers, secret=secret,
                      window=window, check_nonce=check_nonce)
    return ok, msg


def require_sign(fn):
    """装饰器：要求请求带有效签名。"""
    from functools import wraps
    from flask import jsonify, request

    @wraps(fn)
    def wrapper(*args, **kwargs):
        ok, msg = verify_request()
        if not ok:
            return jsonify({"code": 401, "msg": "签名校验失败：%s" % msg,
                            "reason": "sign_invalid"}), 401
        return fn(*args, **kwargs)
    return wrapper


def secret_configured():
    return bool(_get_secret())
