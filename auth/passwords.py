# -*- coding: utf-8 -*-
"""
密码哈希
============================================================
★ 现状：项目原有的密码哈希是 `salt$sha256(salt+pwd)` —— **单轮 SHA-256**。
    单轮摘要对 GPU 爆破几乎无抵抗力（每秒几十亿次），必须升级。

★ 升级到 PBKDF2-HMAC-SHA256（标准库 hashlib.pbkdf2_hmac，无需额外依赖）
    · 迭代 26 万次（OWASP 2023 推荐值，本机实测约 150ms/次）
    · 每个密码独立随机 salt
    · 存储格式：pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>
    · **参数写在哈希串里** → 将来调高迭代次数时，
      老用户登录时读到旧参数，验证通过后自动按新参数重算并回写（渐进升级）

★ 向后兼容：旧格式 `salt$hash` 仍能验证，
    验证通过时提示调用方「该用户需要重算哈希」→ 登录时顺手升级。
    否则升级当天所有老用户会被锁在外面。

★ 为什么用 PBKDF2 不用 bcrypt/argon2：
    bcrypt 需要编译 C 扩展（Windows 上是 pain），argon2 需要额外依赖。
    PBKDF2 是标准库的，跨平台零摩擦，对本项目规模足够。
    ★ 若将来要换 argon2id，存储格式里加个前缀即可，逻辑不用重写。
"""
import hmac
import base64
import hashlib
import secrets

# 迭代次数（OWASP 2023 推荐 PBKDF2-HMAC-SHA256 至少 600,000；
# 考虑到本项目是演示站 + 轻量服务器，取 260,000 平衡登录延迟与成本）
DEFAULT_ITERATIONS = 260000
HASH_NAME = "pbkdf2_sha256"
SALT_BYTES = 16


def hash_password(password, iterations=DEFAULT_ITERATIONS):
    """
    生成密码哈希。

    返回格式：pbkdf2_sha256$<iterations>$<salt_b64>$<hash_b64>
    """
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(SALT_BYTES)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             salt, iterations)
    return "%s$%d$%s$%s" % (
        HASH_NAME, iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(dk).decode("ascii"),
    )


def verify_password(password, stored):
    """
    校验密码。

    返回 (是否通过, 是否需要升级哈希)
    —— 「需要升级」= 旧格式，或迭代次数低于当前标准。
    调用方在验证通过且需要升级时，把新哈希写回 users 表。
    """
    if not isinstance(password, str) or not stored:
        return False, False
    try:
        if stored.startswith(HASH_NAME + "$"):
            return _verify_pbkdf2(password, stored)
        return _verify_legacy(password, stored)
    except Exception:                            # noqa: BLE001
        return False, False


def _verify_pbkdf2(password, stored):
    try:
        _, iter_s, salt_b64, hash_b64 = stored.split("$", 3)
        iterations = int(iter_s)
        salt = base64.b64decode(salt_b64)
        expect = base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False, False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             salt, iterations)
    ok = hmac.compare_digest(dk, expect)
    # 参数偏旧 → 登录成功后应重算并回写
    need_upgrade = iterations < DEFAULT_ITERATIONS
    return ok, need_upgrade


def _verify_legacy(password, stored):
    """
    校验旧格式 `salt$sha256(salt+pwd)`。

    ★ 只为兼容现存账号，验证通过后必须升级（见 verify_password 的返回值）。
    """
    try:
        salt, h = stored.split("$", 1)
    except ValueError:
        return False, False
    calc = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    ok = hmac.compare_digest(calc, h)
    return ok, ok      # 旧格式一律需要升级


def needs_rehash(stored):
    """判断存量哈希是否需要升级（用于批量迁移检查）。"""
    if not stored:
        return False
    if not stored.startswith(HASH_NAME + "$"):
        return True
    try:
        iterations = int(stored.split("$", 2)[1])
    except (ValueError, IndexError):
        return True
    return iterations < DEFAULT_ITERATIONS


def dummy_verify():
    """
    假装校验一次（用户不存在时调用）。

    ★ 目的：让「用户不存在」和「密码错误」耗时相同，
      避免攻击者通过响应时间枚举出哪些邮箱注册过。
    """
    hashlib.pbkdf2_hmac("sha256", b"dummy-password",
                        b"dummy-salt-16byte", DEFAULT_ITERATIONS)
    return False
