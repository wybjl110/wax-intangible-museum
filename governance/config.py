# -*- coding: utf-8 -*-
"""
治理流水线集中配置
============================================================
全部来自环境变量，validate() 在注册阶段集中校验、快速失败。
密钥不入库、不硬编码；这里只有运行时参数，无敏感值。
"""
import os
import secrets


def _env(name, default=""):
    """读环境变量，空值回退到 default（与调用方传入默认值的写法配套）。"""
    return (os.getenv(name) or "").strip() or default


def _int(name, default):
    try:
        return int(_env(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float(name, default):
    try:
        return float(_env(name, str(default)))
    except (TypeError, ValueError):
        return default


# ---------------- 采集器身份（0 分红线：真实 UA，不伪造）----------------
USER_AGENT = _env(
    "GOV_USER_AGENT",
    "SRXZ-Collector/1.0 (+https://suranova.local/contact; mailto:contact@suranova.local)",
)
CONTACT_EMAIL = _env("GOV_CONTACT_EMAIL", "contact@suranova.local")

# ---------------- 合规硬约束 ----------------
GLOBAL_DAILY_QUOTA = _int("GOV_DAILY_QUOTA", 4200)          # 规则上限 5000，留 16% 余量
CONNECT_TIMEOUT = _float("GOV_CONNECT_TIMEOUT", 5.0)         # 连接超时（秒）
READ_TIMEOUT = _float("GOV_READ_TIMEOUT", 10.0)              # 读取超时（秒，考核 ≤10）
MAX_RETRIES = _int("GOV_MAX_RETRIES", 2)                     # 失败重试次数（共 3 次尝试）
CIRCUIT_FAIL_THRESHOLD = _int("GOV_CIRCUIT_FAILS", 3)        # 连续 403/429 熔断阈值
CIRCUIT_PAUSE_SECONDS = _int("GOV_CIRCUIT_PAUSE", 86400)     # 熔断暂停 24 小时
SNAPSHOT_RETENTION_DAYS = _int("GOV_SNAPSHOT_RETENTION_DAYS", 90)
CROSS_SITE_CONCURRENCY = _int("GOV_CROSS_SITE_CONCURRENCY", 3)
ENFORCE_ROBOTS = _int("GOV_ENFORCE_ROBOTS", 1) == 1          # 强校验 robots（默认开，关闭仅限本地测试）

# ---------------- 采集脱敏指纹盐 ----------------
# 用于盐化 SHA-256：只存指纹，不存原始手机号/身份证/邮箱。
# 生产用 GOV_PII_SALT 注入；未配置时本地生成随机盐，文件不入库。
_PII_SALT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pii_salt")


def _read_or_create_salt():
    env = _env("GOV_PII_SALT")
    if env:
        return env
    try:
        if os.path.exists(_PII_SALT_FILE):
            with open(_PII_SALT_FILE, "r", encoding="utf-8") as fp:
                v = fp.read().strip()
                if v:
                    return v
        v = secrets.token_hex(16)
        with open(_PII_SALT_FILE, "w", encoding="utf-8") as fp:
            fp.write(v)
        try:
            os.chmod(_PII_SALT_FILE, 0o600)
        except OSError:
            pass
        return v
    except OSError:
        return secrets.token_hex(16)


PII_SALT = _read_or_create_salt()

# ---------------- 核验阈值 ----------------
AI_AUTO_PASS = _float("GOV_AI_AUTO_PASS", 85.0)              # ≥85 通过智能核验（≠自动入库）
AI_LOW = _float("GOV_AI_LOW", 70.0)                          # <70 高优先人工
# ★ 智能核验覆盖度下限（0–1）：Σ(真正算出来的项权重) / Σ(全部权重)。
#   覆盖度不足时不做直通判断 —— 分数再高也只是一部分指标的意见，
#   拿它决定「免人工」是不成立的。当前无视觉编码器时覆盖度上限 0.70
#   （A2 0.20 + A3 0.15 + A4 0.20 + A5 0.15），装上 A1 后可达 1.00。
AI_MIN_COVERAGE = _float("GOV_AI_MIN_COVERAGE", 0.60)
# ★ A1（图文一致性）运行模式，三档：
#   off    —— 不计算，engine=unavailable（旧行为）
#   shadow —— **计算并记录真实分数，但不计入总分**（默认）。用于先用真实数据
#             观察它对通过率的影响，再决定是否给权重；影子期 coverage 不含 A1，
#             所以决策口径与接入前完全一致，不会悄悄改变线上判定。
#   active —— 计算并计入总分（此时 A1 权重 0.30 生效，coverage 上限升到 1.00）
# 为什么默认 shadow 而不是直接 active：A1 分离度 0.830 只证明「排序有效」，
# 绝对阈值区分度有限（阈值 0.44 时错配仍误放行 25%）。直接给 0.30 权重会把
# 大量正常记录的分数往下拉，必须先用真实数据量化影响。
AI_A1_MODE = (_env("GOV_A1_MODE") or "shadow").strip().lower()
# 决策矩阵权重（A1..A5），合计应为 1.0
AI_WEIGHTS = {
    "A1": _float("GOV_W_A1", 0.30),
    "A2": _float("GOV_W_A2", 0.20),
    "A3": _float("GOV_W_A3", 0.15),
    "A4": _float("GOV_W_A4", 0.20),
    "A5": _float("GOV_W_A5", 0.15),
}

# ---------------- 图片门槛（R4）----------------
IMG_MIN_WIDTH = _int("GOV_IMG_MIN_WIDTH", 600)

# ---------------- 归档阀门 ----------------
ARCHIVE_MAX_PER_BATCH = _int("GOV_ARCHIVE_MAX", 500)         # 单批次最多归档条数


def validate():
    """启动时集中校验；不满足直接抛错，快速失败。"""
    errs = []
    if GLOBAL_DAILY_QUOTA <= 0 or GLOBAL_DAILY_QUOTA > 5000:
        errs.append("GOV_DAILY_QUOTA 必须在 1..5000（考核上限 5000）")
    if CONNECT_TIMEOUT <= 0 or CONNECT_TIMEOUT > 10:
        errs.append("GOV_CONNECT_TIMEOUT 必须 ≤10 秒")
    if READ_TIMEOUT <= 0 or READ_TIMEOUT > 10:
        errs.append("GOV_READ_TIMEOUT 必须 ≤10 秒（考核要求超时 ≤10）")
    if MAX_RETRIES < 2:
        errs.append("GOV_MAX_RETRIES 应 ≥2（考核要求重试 ≥2 次）")
    if CIRCUIT_FAIL_THRESHOLD < 1:
        errs.append("GOV_CIRCUIT_FAILS 必须 ≥1")
    wsum = round(sum(AI_WEIGHTS.values()), 6)
    if abs(wsum - 1.0) > 0.001:
        errs.append("AI 评分权重 A1..A5 合计必须为 1.0，当前为 %s" % wsum)
    if AI_A1_MODE not in ("off", "shadow", "active"):
        errs.append("GOV_A1_MODE 必须是 off/shadow/active 之一，当前为 %r" % AI_A1_MODE)
    if not (0.0 < AI_MIN_COVERAGE <= 1.0):
        errs.append("GOV_AI_MIN_COVERAGE 必须在 (0,1]，当前为 %s" % AI_MIN_COVERAGE)
    if AI_LOW >= AI_AUTO_PASS:
        errs.append("GOV_AI_LOW 必须小于 GOV_AI_AUTO_PASS（否则档位重叠）")
    if not CONTACT_EMAIL or "@" not in CONTACT_EMAIL:
        errs.append("GOV_CONTACT_EMAIL 必须是可联系邮箱（0 分红线：真实身份声明）")
    if "SRXZ-Collector" not in USER_AGENT:
        errs.append("GOV_USER_AGENT 必须含项目标识 SRXZ-Collector（禁止伪装 UA）")
    if errs:
        raise RuntimeError("治理配置校验失败：" + "；".join(errs))
    return True
