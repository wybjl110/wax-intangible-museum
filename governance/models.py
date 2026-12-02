# -*- coding: utf-8 -*-
"""
纯数据模型：状态机、决策矩阵、字段映射、指纹（不依赖 HTTP / Flask）。
"""
import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qsl, urlencode, urlunparse

# 内容指纹参与字段：改这里 = 改全部历史去重口径，必须同步迁移 pattern_source
CONTENT_SHA_FIELDS = ("name", "category", "ethnicity", "description", "image")


def content_fingerprint(norm):
    """内容指纹（去重 + 入库溯源共用）。

    ★ 这是**唯一真源**：规则层 R2 与归档器 `source_hash` 必须用同一个函数。
      曾经两边各写一份（字段集合与拼接方式都不同），结果 R1/R2 永远不命中，
      审计日志里还写着「未见重复」——去重形同虚设且证据是假的。
    """
    payload = json.dumps(
        {k: norm.get(k, "") for k in CONTENT_SHA_FIELDS},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def url_fingerprint(url):
    """URL 指纹：剥掉 utm_* 参数与锚点后取 SHA-1（R1 用）。"""
    p = urlparse(url or "")
    q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_")]
    clean = urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(q), ""))
    return hashlib.sha1(clean.encode("utf-8")).hexdigest()


def raw_url_hash(url):
    """原始 URL 的 SHA-256 —— 与 `crawl_item.url_hash` 同算法（R1 用）。"""
    return hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()


def now():
    return datetime.now(timezone.utc).astimezone().replace(tzinfo=None).isoformat(timespec="seconds")


# ---------------- 采集流水线状态机 ----------------
# pending → fetched → parsed → rule_checked → ai_scored
#        → auto_passed / manual_required
#        → human_approved / human_rejected → archived
STATUS = {
    "PENDING": "pending",
    "FETCHED": "fetched",
    "PARSED": "parsed",
    "RULE_CHECKED": "rule_checked",
    "AI_SCORED": "ai_scored",
    "AUTO_PASSED": "auto_passed",
    "MANUAL_REQUIRED": "manual_required",
    "HUMAN_APPROVED": "human_approved",
    "HUMAN_REJECTED": "human_rejected",
    "ARCHIVED": "archived",
    "RULE_REJECTED": "rule_rejected",
    "FAILED": "failed",
}
# 允许的流转（终态不可再流转，archive 由归档器执行）
TRANSITIONS = {
    "pending": {"fetched", "failed"},
    "fetched": {"parsed", "failed"},
    "parsed": {"rule_checked", "failed"},
    "rule_checked": {"ai_scored", "rule_rejected"},
    "ai_scored": {"auto_passed", "manual_required"},
    "auto_passed": {"archived"},
    "manual_required": {"human_approved", "human_rejected"},
    "human_approved": {"archived"},
    "human_rejected": set(),
    "rule_rejected": set(),
    "archived": set(),
    "failed": {"pending"},  # 重试
}

# ---------------- 合规枚举 ----------------
LICENSE_TYPES = ("public", "limited", "forbidden")
LEVELS = ("L1", "L2", "L3", "L4", "L5")
# 白名单级别默认采集参数（请求间隔区间 / 单站日配额 / 字段深度 / 图片处理）
LEVEL_POLICY = {
    "L1": {"interval": (3.0, 5.0), "quota": 800, "depth": "full", "image": "original"},
    "L2": {"interval": (2.0, 4.0), "quota": 800, "depth": "full", "image": "original"},
    "L3": {"interval": (3.0, 5.0), "quota": 500, "depth": "full+cite", "image": "thumb"},
    "L4": {"interval": (1.5, 3.0), "quota": 800, "depth": "body+main", "image": "thumb"},
    "L5": {"interval": (10.0, 15.0), "quota": 200, "depth": "basic", "image": "url_only"},
}

# ---------------- 驳回理由码（人工核验）----------------
REASON_CODES = ("duplicate", "image_text_mismatch", "source_untrusted",
                "license_unknown", "info_incomplete")

# ---------------- 字段映射：normalized_json → pattern 的 26 字段 ----------------
# 映射规则数据驱动（配置化），新增字段无需改归档器代码。
FIELD_MAP = {
    "name": "name",
    "category": "category",
    "ethnicity": "ethnicity",
    "village": "village",
    "craft": "craft",
    "color": "color",
    "difficulty": "difficulty",
    "price": "price",
    "description": "description",
    "meaning": "meaning",
    "features": "features",
    "blockchain": "blockchain",
    "copyright": "copyright",
    "endangered": "endangered",
    "collect_date": "collect_date",
    "image": "image",
    "image_status": "image_status",
    "region": "region",
    "completeness": "completeness",
    "display": "display",
    "copywrite_status": "copywrite_status",
    "cultural_origin": "cultural_origin",
    "modern_application": "modern_application",
    "consumer_vision": "consumer_vision",
    "data_collection_code": "data_collection_code",
}
# 可迁移的 26 字段中，id / 拼音列 / source_hash / created_at / updated_at 由归档器生成，不在映射内。
