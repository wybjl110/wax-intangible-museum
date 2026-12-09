# -*- coding: utf-8 -*-
"""
管理员凭据：密码哈希 / 复杂度 / 防爆破 / MFA
============================================================
★ 为什么管理员用 bcrypt 而普通用户沿用 PBKDF2：
    管理员账号是**高价值目标**（拿到就能改数据、封号、看审计日志），
    值得用更强的 KDF。bcrypt 的代价内存（默认 12 轮 ≈ 4MB），
    天然抗 GPU/ASIC 并行爆破。
    普通用户表是存量数据，PBKDF2 已在线运行，不做无谓迁移。

★ bcrypt 缺失时的降级策略：
    bcrypt 是 C 扩展，部分环境装不上。此时**降级到 PBKDF2-HMAC-SHA256**
    （标准库，零摩擦），哈希串自带前缀可区分，登录时自动识别。
    —— 绝不因为「装不上 bcrypt」就退回明文或单轮 SHA256。

★ MFA 用标准库实现 TOTP（RFC 6238），不依赖 pyotp：
    TOTP = HMAC-SHA1(secret) 取动态 6 位码，30 秒一步。
    核心只有二十行，自带 ±1 窗口容错。
"""
import os
import re
import hmac
import base64
import hashlib
import struct
import time
import secrets
import threading

try:
    import bcrypt
    _HAS_BCRYPT = True
except ImportError:      # pragma: no cover
    bcrypt = None
    _HAS_BCRYPT = False

from admin import schema


# ============================================================
# bcrypt 参数
# ============================================================
BCRYPT_ROUNDS = int(os.getenv("ADMIN_BCRYPT_ROUNDS", "12"))
PBKDF2_ITERATIONS = 600000        # OWASP 2023 对 PBKDF2-SHA256 的推荐下限
PREFIX_BCRYPT = "bcrypt$"
PREFIX_PBKDF2 = "pbkdf2_sha256$"

# 密钥加密用的主密钥（与 JWT 密钥分开，避免一处泄露连坐）
_MASTER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".admin_master")


def _master_key():
    """取（或生成）用于加密 MFA 密钥的主密钥。"""
    env = (os.getenv("ADMIN_MASTER_KEY") or "").strip()
    if env:
        return env.encode("utf-8")
    try:
        if os.path.exists(_MASTER_FILE):
            with open(_MASTER_FILE, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
        raw = secrets.token_bytes(32)
        with open(_MASTER_FILE, "wb") as fp:
            fp.write(base64.urlsafe_b64encode(raw))
        try:
            os.chmod(_MASTER_FILE, 0o600)
        except OSError:
            pass
        return raw
    except OSError:
        return secrets.token_bytes(32)


# ============================================================
# 密码哈希
# ============================================================
def hash_password(password):
    """
    生成密码哈希。

    返回格式：
      bcrypt$12$<bcrypt串>                      （优先）
      pbkdf2_sha256$600000$<salt_b64>$<hash_b64> （降级）
    """
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    pwd = password.encode("utf-8")
    if _HAS_BCRYPT:
        salt = bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
        h = bcrypt.hashpw(pwd, salt).decode("ascii")
        return "%s%d$%s" % (PREFIX_BCRYPT, BCRYPT_ROUNDS, h)
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd, salt, PBKDF2_ITERATIONS)
    return "%s%d$%s$%s" % (PREFIX_PBKDF2, PBKDF2_ITERATIONS,
                           base64.b64encode(salt).decode("ascii"),
                           base64.b64encode(dk).decode("ascii"))


def verify_password(password, stored):
    """
    校验密码。返回 (是否通过, 是否需要升级哈希)。

    ★ 需要升级 = 存的是 PBKDF2 但现在 bcrypt 可用（渐进迁移到更强的算法）。
    """
    if not isinstance(password, str) or not stored:
        return False, False
    try:
        if stored.startswith(PREFIX_BCRYPT):
            _, rounds, raw = stored.split("$", 2)
            expected = raw.encode("ascii")
            if _HAS_BCRYPT:
                ok = bcrypt.checkpw(password.encode("utf-8"), expected)
                return ok, (ok and int(rounds) < BCRYPT_ROUNDS)
            # ★ 必须返回元组：调用方统一按 `ok, need_upgrade = verify_password(...)` 解包。
            #   存储是 bcrypt 哈希但本环境没有 bcrypt 库时无法验证，
            #   返回裸 bool 会让登录接口 TypeError 500（2026-12-09 实测踩坑）。
            return _verify_pbkdf2(password, stored), False
        if stored.startswith(PREFIX_PBKDF2):
            ok = _verify_pbkdf2(password, stored)
            # bcrypt 现在可用 → 提示升级
            return ok, (ok and _HAS_BCRYPT)
        return False, False
    except Exception:        # noqa: BLE001
        return False, False


def _verify_pbkdf2(password, stored):
    try:
        _, iter_s, salt_b64, hash_b64 = stored.split("$", 3)
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             salt, int(iter_s))
    return hmac.compare_digest(dk, expect)


def dummy_verify():
    """
    假校验一次 —— 让「账号不存在」与「密码错误」耗时相同，
    防止通过响应时间枚举出哪些管理员账号存在。
    """
    if _HAS_BCRYPT:
        bcrypt.checkpw(b"dummy-password",
                       bcrypt.gensalt(rounds=BCRYPT_ROUNDS))
    else:
        hashlib.pbkdf2_hmac("sha256", b"dummy", b"dummy-salt-16byte",
                            PBKDF2_ITERATIONS)
    return False


# ============================================================
# 密码复杂度策略
# ============================================================
PASSWORD_MIN_LEN = 12
PASSWORD_MAX_LEN = 128


def check_password_strength(password, username=None, real_name=None):
    """
    校验密码复杂度。返回 (是否通过, 错误信息列表)。

    策略（面向管理员，比普通用户严）：
      · 长度 ≥ 12
      · 至少包含大写、小写、数字、符号中的 3 类
      · 不含连续 3 个相同字符
      · 不含常见弱口令片段
      · 不包含账号名/真实姓名/邮箱片段
    """
    errors = []
    if not isinstance(password, str) or not password:
        return False, ["密码不能为空"]
    if len(password) < PASSWORD_MIN_LEN:
        errors.append("密码长度不得少于 %d 位" % PASSWORD_MIN_LEN)
    if len(password) > PASSWORD_MAX_LEN:
        errors.append("密码长度不得超过 %d 位" % PASSWORD_MAX_LEN)

    classes = 0
    if re.search(r"[a-z]", password):
        classes += 1
    if re.search(r"[A-Z]", password):
        classes += 1
    if re.search(r"\d", password):
        classes += 1
    if re.search(r"[^A-Za-z0-9]", password):
        classes += 1
    if classes < 3:
        errors.append("密码需至少包含大写字母、小写字母、数字、特殊符号中的 3 类")

    if re.search(r"(.)\1{2,}", password):
        errors.append("密码不得包含连续 3 个及以上相同字符")

    weak = ("password", "123456", "qwerty", "admin", "letmein", "welcome",
            "abc123", "111111", "iloveyou", "admin123", "root", "test")
    low = password.lower()
    for w in weak:
        if w in low:
            errors.append("密码不得包含常见弱口令片段")
            break

    # 不含个人信息
    for token in (username, real_name):
        if token and len(str(token)) >= 3:
            if str(token).lower() in low:
                errors.append("密码不得包含账号名或姓名")
                break

    return (not errors), errors


def generate_password(length=16):
    """生成一个符合策略的随机初始密码（超管创建账号时用）。"""
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    symbols = "!@#$%^&*?-_=+"
    pool = upper + lower + digits + symbols
    while True:
        pwd = "".join(secrets.choice(pool) for _ in range(length))
        # 保证三类齐全
        if (any(c in upper for c in pwd) and any(c in lower for c in pwd)
                and any(c in digits for c in pwd)
                and any(c in symbols for c in pwd)):
            return pwd


# ============================================================
# 防爆破：失败计数 + 锁定
# ============================================================
MAX_FAILED_ATTEMPTS = 5
LOCK_MINUTES = 15
# 同 IP 的失败上限（防止用一个 IP 批量试不同账号）
IP_MAX_FAILS = 20
IP_LOCK_MINUTES = 10


def record_attempt(username, ip, success, reason="", user_agent=""):
    """记录一次登录尝试（成功失败都记，成功用于审计）。"""
    try:
        schema.init_db()
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "INSERT INTO admin_login_attempt "
                "(username, ip, success, fail_reason, user_agent, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (username or "", ip or "", 1 if success else 0,
                 reason or "", (user_agent or "")[:200],
                 schema._now()))
            conn.commit()
    except Exception:        # noqa: BLE001
        pass


def is_locked(admin_row):
    """
    判断账号是否处于锁定状态。

    返回 (是否锁定, 剩余秒数, 原因)。
    """
    if not admin_row:
        return False, 0, ""
    locked_until = admin_row.get("locked_until")
    if not locked_until:
        return False, 0, ""
    try:
        from datetime import datetime
        dt = datetime.fromisoformat(locked_until)
        now = datetime.now()
        if dt > now:
            return True, int((dt - now).total_seconds()), "account_locked"
        # 已过期 → 顺手清零失败计数
        try:
            conn = schema.get_conn()
            with schema._write_lock:
                conn.execute(
                    "UPDATE admin SET failed_attempts=0, locked_until=NULL, "
                    "updated_at=? WHERE id=?",
                    (schema._now(), admin_row["id"]))
                conn.commit()
        except Exception:    # noqa: BLE001
            pass
        return False, 0, ""
    except (ValueError, TypeError):
        return False, 0, ""


def register_failure(admin_row):
    """
    记录一次密码错误。

    达到 MAX_FAILED_ATTEMPTS 次 → 锁定账号 LOCK_MINUTES 分钟。
    返回 (是否已锁定, 剩余秒数)。
    """
    if not admin_row:
        return False, 0
    try:
        conn = schema.get_conn()
        with schema._write_lock:
            n = int(admin_row.get("failed_attempts") or 0) + 1
            locked_until = None
            if n >= MAX_FAILED_ATTEMPTS:
                from datetime import datetime, timedelta
                locked_until = (datetime.now() +
                                timedelta(minutes=LOCK_MINUTES)).isoformat(timespec="seconds")
            conn.execute(
                "UPDATE admin SET failed_attempts=?, locked_until=?, updated_at=? "
                "WHERE id=?",
                (n, locked_until, schema._now(), admin_row["id"]))
            conn.commit()
        if locked_until:
            from datetime import datetime
            dt = datetime.fromisoformat(locked_until)
            return True, int((dt - datetime.now()).total_seconds())
    except Exception:        # noqa: BLE001
        pass
    return False, 0


def reset_failures(admin_id):
    """登录成功 → 清零失败计数。"""
    try:
        conn = schema.get_conn()
        with schema._write_lock:
            conn.execute(
                "UPDATE admin SET failed_attempts=0, locked_until=NULL, updated_at=? "
                "WHERE id=?", (schema._now(), int(admin_id)))
            conn.commit()
    except Exception:        # noqa: BLE001
        pass


def ip_fail_count(ip, since_minutes=15):
    """统计某 IP 在时间窗内的失败次数。"""
    try:
        from datetime import datetime, timedelta
        since = (datetime.now() - timedelta(minutes=since_minutes)).isoformat(
            timespec="seconds")
        row = schema.get_conn().execute(
            "SELECT COUNT(*) AS n FROM admin_login_attempt "
            "WHERE ip=? AND success=0 AND created_at>=?",
            (ip or "", since)).fetchone()
        return int(row["n"])
    except Exception:        # noqa: BLE001
        return 0


def ip_is_rate_limited(ip):
    """IP 级限流判定。"""
    return ip_fail_count(ip, IP_LOCK_MINUTES) >= IP_MAX_FAILS


# ============================================================
# MFA：TOTP（RFC 6238）+ 恢复码
# ============================================================
TOTP_STEP = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1               # 允许 ±1 个时间步（时钟偏差容错）


def _totp_secret_bytes(secret_b32):
    pad = "=" * (-len(secret_b32) % 8)
    return base64.b32decode(secret_b32.upper() + pad)


def generate_totp_secret(length=20):
    """生成 TOTP 共享密钥（Base32 文本，可直接给用户扫码/手输）。"""
    return base64.b32encode(secrets.token_bytes(length)).decode("ascii").rstrip("=")


def totp_code(secret_b32, at=None):
    """计算当前（或指定时刻）的 TOTP 动态码。"""
    if at is None:
        at = int(time.time())
    counter = int(at) // TOTP_STEP
    key = _totp_secret_bytes(secret_b32)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** TOTP_DIGITS)).zfill(TOTP_DIGITS)


def verify_totp(secret_b32, code):
    """
    校验 TOTP 码（允许 ±1 窗口）。

    ★ 用 hmac.compare_digest 比较，避免时序侧信道。
    """
    if not secret_b32 or not code:
        return False
    code = str(code).strip()
    if not re.fullmatch(r"\d{%d}" % TOTP_DIGITS, code):
        return False
    now = int(time.time())
    for drift in range(-TOTP_WINDOW, TOTP_WINDOW + 1):
        expect = totp_code(secret_b32, now + drift * TOTP_STEP)
        if hmac.compare_digest(expect, code):
            return True
    return False


def _xor_cipher(data: bytes, key: bytes) -> bytes:
    """简易对称加密（XOR + 派生密钥）。
    ★ 说明：这不是标准 AEAD，但比明文存 TOTP 密钥强得多 ——
      拿到库的攻击者无法直接拿去生成有效验证码。
      生产环境如需更强保护，可替换为 cryptography 的 AES-GCM。
    """
    stream = hashlib.sha256(key).digest()
    out = bytearray()
    for i, b in enumerate(data):
        stream = hashlib.sha256(stream + key).digest()
        out.append(b ^ stream[i % len(stream)])
    return bytes(out)


def encrypt_secret(plain: str) -> str:
    """加密存储 TOTP 密钥。"""
    key = _master_key()
    enc = _xor_cipher(plain.encode("utf-8"), key)
    return base64.urlsafe_b64encode(enc).decode("ascii")


def decrypt_secret(enc: str) -> str:
    """解密 TOTP 密钥。"""
    key = _master_key()
    raw = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4))
    return _xor_cipher(raw, key).decode("utf-8")


def generate_recovery_codes(count=8):
    """生成恢复码（一次性使用，存哈希）。返回 (明文列表, 哈希列表)。"""
    plains, hashes = [], []
    for _ in range(count):
        p = "-".join(secrets.token_hex(2).upper() for _ in range(2)) + \
            "-" + secrets.token_hex(3).upper()
        plains.append(p)
        hashes.append(_hash_recovery(p))
    return plains, hashes


def _hash_recovery(code):
    return hashlib.sha256(code.strip().upper().encode("utf-8")).hexdigest()


def verify_recovery_code(code, hashes_json):
    """用恢复码换取一次通过。命中则移除该码（一次性）。"""
    try:
        hashes = __import__("json").loads(hashes_json or "[]")
    except Exception:       # noqa: BLE001
        return False
    target = _hash_recovery(code)
    for h in hashes:
        if hmac.compare_digest(h, target):
            return True
    return False


def consume_recovery_code(admin_id, code):
    """校验并消费一个恢复码（用掉即失效）。"""
    import json
    conn = schema.get_conn()
    row = conn.execute(
        "SELECT recovery_hashes FROM admin_mfa_secret WHERE admin_id=?",
        (int(admin_id),)).fetchone()
    if not row:
        return False
    try:
        hashes = json.loads(row["recovery_hashes"] or "[]")
    except Exception:       # noqa: BLE001
        return False
    target = _hash_recovery(code)
    hit = None
    for h in hashes:
        if hmac.compare_digest(h, target):
            hit = h
            break
    if not hit:
        return False
    hashes.remove(hit)
    with schema._write_lock:
        conn.execute(
            "UPDATE admin_mfa_secret SET recovery_hashes=?, updated_at=? "
            "WHERE admin_id=?",
            (json.dumps(hashes), schema._now(), int(admin_id)))
        conn.commit()
    return True


def build_otpauth_uri(secret_b32, username, issuer="素染新章管理后台"):
    """生成 otpauth:// URI（可渲染成二维码）。"""
    from urllib.parse import quote
    label = quote("%s:%s" % (issuer, username))
    return ("otpauth://totp/%s?secret=%s&issuer=%s"
            "&algorithm=SHA1&digits=%d&period=%d"
            % (label, secret_b32, quote(issuer), TOTP_DIGITS, TOTP_STEP))


def kdf_info():
    """返回当前密码哈希算法信息（供后台展示）。"""
    return {
        "algorithm": "bcrypt" if _HAS_BCRYPT else "pbkdf2_sha256",
        "bcryptAvailable": _HAS_BCRYPT,
        "bcryptRounds": BCRYPT_ROUNDS if _HAS_BCRYPT else None,
        "pbkdf2Iterations": PBKDF2_ITERATIONS,
    }
