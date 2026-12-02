# -*- coding: utf-8 -*-
"""
归档器服务 —— 正式区唯一写入者
============================================================
· 字段映射：normalized_json → pattern 26 字段，规则放在 models.FIELD_MAP（配置化）
· 序号策略：只追加不位移（next_pattern_id = MAX(id)+1）
· 去重双保险：入库前 SHA-256 校验（R2 防图级重复，SHA-256 防文本级重复）
· 批次台账：每次归档生成 import_batch，批次是最小回滚单位
· 图片处理：image 与 image_status 同事务写入并校验（杜绝"空图却标 real"）
· 回滚：批次级软删除（置 display=0），不物理删除
"""
import hashlib
import json
from datetime import datetime

from . import config, models, repo
from .errors import InvalidStateError, NotFoundError, ValidationError
from .models import STATUS, FIELD_MAP

# 归档允许的源状态：智能核验直通 / 人工通过 / 修正后通过
ARCHIVABLE = (STATUS["AUTO_PASSED"], STATUS["HUMAN_APPROVED"])

# 完整度计分（上限 85，与既有数据的 0-85 标度对齐）：
#   既有库里 20 分 ≈ 只有基础字段，60 分 ≈ 主体齐全。
# ★ 原来归档器把 completeness 写死 0，前端详情页按 `completeness/85` 画进度条，
#   于是流水线入库的纹样全部显示红条「0/85」——明明有名称/民族/地区/图片。
_COMPLETENESS_ITEMS = (
    ("name", 8), ("ethnicity", 6), ("region", 6),        # 身份三项（R3 必填）
    ("category", 5), ("craft", 5), ("color", 4),
    ("description", 12), ("meaning", 10), ("features", 8),
    ("cultural_origin", 8), ("image", 6),
    ("village", 3), ("collect_date", 2), ("modern_application", 2),
)   # 权重合计 = 85


def _completeness(rec):
    """按实际填充的字段算完整度；只数有内容的字段，不为凑分虚高。"""
    score = sum(weight for field, weight in _COMPLETENESS_ITEMS
                if str(rec.get(field) or "").strip())
    return min(85, score)


def _batch_no():
    """批次号：秒级 + 毫秒。

    ★ 原来只用 `%Y%m%d-%H%M%S`（秒级），同一秒内连续归档两次就会
      `UNIQUE constraint failed: import_batch.batch_no` 直接抛异常 ——
      运维连点两下「归档」或批量编排连续跑就能触发。
      加毫秒后，人工操作不可能撞；真撞了说明是程序化高频调用，也该在调用方排队。
    """
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]


def _content_sha(norm):
    """内容指纹 —— 委托给 models.content_fingerprint（唯一真源）。

    ★ 不要在这里另写一份：规则层 R2 用的是同一个函数，
      两边各写一份会导致「入库判重复、审核判不重复」的矛盾。
    """
    return models.content_fingerprint(norm)


def _build_pattern(norm, pid, sha):
    """按 FIELD_MAP 组装 pattern 行；未映射字段用安全默认值。"""
    now = models.now()
    rec = {
        "id": pid,
        "name": str(norm.get("name", "")).strip(),
        "category": "", "ethnicity": "", "village": "", "craft": "", "color": "",
        "difficulty": "", "price": 0, "description": "", "meaning": "", "features": "",
        "blockchain": "", "copyright": "待确权", "endangered": 0, "collect_date": "",
        "image": "", "image_status": "", "region": "", "completeness": 0, "display": 1,
        "copywrite_status": "", "cultural_origin": "", "modern_application": "",
        "consumer_vision": "", "data_collection_code": "", "name_pinyin": "",
        "name_initials": "", "source_hash": sha, "created_at": now, "updated_at": now,
    }
    for src, dst in FIELD_MAP.items():
        if src in norm and norm[src] is not None:
            v = norm[src]
            if dst in ("endangered", "display", "completeness", "price"):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    v = 0
            rec[dst] = v

    # ★ image 与 image_status 强一致：有 image 才允许 real/web，否则空
    image = str(rec.get("image", "")).strip()
    status = str(rec.get("image_status", "")).strip()
    if not image:
        rec["image_status"] = ""
    elif status not in ("web", "real"):
        rec["image_status"] = "web"  # 默认标为网络图，人工可改 real

    # ★ 完整度：采集方不会给这个值（FIELD_MAP 里即便有也是 0），
    #   必须按实际填充情况算，否则前端会显示「0/85」的红条。
    if not int(rec.get("completeness") or 0):
        rec["completeness"] = _completeness(rec)
    return rec, image


def archive(item_ids=None, operator="system", batch_note="", max_items=None):
    """按批次归档。item_ids 为空时归档所有可归档状态记录。"""
    limit = max_items or config.ARCHIVE_MAX_PER_BATCH
    if item_ids:
        items = [repo.get_item_by_id(i) for i in item_ids]
    else:
        cand = []
        for st in ARCHIVABLE:
            cand += repo.list_items(status=st, limit=limit)
        items = cand[:limit]
    items = [i for i in items if i]
    if not items:
        return {"archived": 0, "message": "无可归档记录"}

    batch_no = _batch_no()
    batch_id = repo.create_batch({
        "batch_no": batch_no, "source_root": "governance",
        "note": "合规流水线归档 | 操作人=%s | %s" % (operator, batch_note),
        "scanned": len(items), "created_at": models.now(),
    })
    archived, duplicates, failed, skipped = 0, 0, 0, []
    for item in items:
        if item["status"] not in ARCHIVABLE:
            skipped.append({"item_id": item["item_id"], "reason": "状态不可归档"})
            continue
        try:
            norm = json.loads(item.get("normalized_json") or "{}")
            norm["source_url"] = norm.get("source_url") or item["url"]
            sha = _content_sha(norm)
            if repo.content_hash_exists(sha):
                duplicates += 1
                repo.add_record({"item_id": item["item_id"], "stage": "archive",
                                 "decision": "duplicate", "detail_json": sha,
                                 "operator": "auto", "created_at": models.now()})
                continue
            pid = repo.next_pattern_id()
            pattern, image = _build_pattern(norm, pid, sha)
            # 拼音：`name_pinyin` / `name_initials` 是系统维护列（后台不可改），
            # 归档器不写就永远是空串 —— 拼音检索对这批数据直接失效。
            # ★ 原来这里 import 的是 `pinyin_fields`，db.phonetic 里压根没有这个函数，
            #   异常被 `except: pass` 吞掉，于是**所有归档记录的拼音一直是空**且无任何告警。
            try:
                from db.phonetic import pinyin_of, initials_of
                pattern["name_pinyin"] = pinyin_of(pattern["name"])
                pattern["name_initials"] = initials_of(pattern["name"])
            except Exception as exc:                       # noqa: BLE001
                # 降级但不静默：缺 pypinyin 只影响拼音检索，不该挡住入库，
                # 但必须留痕，否则又是一次「静默少字段」。
                print("[gov][archive] 拼音生成失败，该条 name_pinyin 为空：%s" % exc)
            source = {
                "pattern_id": pid,
                "original_name": pattern["name"],
                "original_path": image,
                "original_bytes": 0,
                "original_checksum": sha,
                "source_url": norm.get("source_url", ""),
                "source_image_url": norm.get("source_image_url", image),
                "source_keyword": norm.get("source_keyword", ""),
                "width": int(norm.get("width") or 0),
                "height": int(norm.get("height") or 0),
                "imported_at": models.now(),
                "batch_no": batch_no,
            }
            review_by = "auto" if item["status"] == STATUS["AUTO_PASSED"] else operator
            confidence = 0.0
            ai_scores = repo.list_ai_scores(item["item_id"])
            if ai_scores:
                row = repo.q1("SELECT score FROM review_record WHERE item_id=? AND stage='ai' "
                              "ORDER BY record_id DESC LIMIT 1", (item["item_id"],))
                confidence = float(row["score"]) if row else 0.0
            provenance = {
                "pattern_id": pid,
                "source_id": item["source_id"],
                "source_url": norm.get("source_url", ""),
                "snapshot_hash": norm.get("snapshot_hash", ""),
                "license_type": norm.get("license_type", ""),
                "collected_at": item["collected_at"],
                "reviewed_by": review_by,
                "reviewed_at": models.now(),
                "confidence": confidence,
                "batch_id": batch_id,
                "item_id": item["item_id"],
                "archived_at": models.now(),
            }
            repo.archive_bundle(
                pattern, source, provenance,
                {"id": batch_id, "add_new": 1})
            repo.update_item(item["item_id"], {"status": STATUS["ARCHIVED"]})
            repo.add_record({"item_id": item["item_id"], "stage": "archive",
                             "decision": "archived", "detail_json": json.dumps(
                                 {"pattern_id": pid, "batch_no": batch_no}, ensure_ascii=False),
                             "operator": operator, "created_at": models.now()})
            archived += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            repo.add_record({"item_id": item["item_id"], "stage": "archive",
                             "decision": "failed", "detail_json": str(exc),
                             "operator": operator, "created_at": models.now()})

    repo._update("import_batch", {
        "new_records": archived, "duplicates": duplicates, "failed": failed,
        "finished_at": models.now(),
    }, "id=?", (batch_id,))
    return {"batch_id": batch_id, "batch_no": batch_no, "archived": archived,
            "duplicates": duplicates, "failed": failed, "skipped": skipped}


def rollback_batch(batch_id=None, batch_no=None):
    """批次级软删除：把该批次归档的 pattern 置 display=0，不物理删除。"""
    if batch_no is None:
        b = repo.get_batch(batch_id)
        if not b:
            raise NotFoundError("批次不存在：%s" % batch_id)
        batch_no = b["batch_no"]
    pids = repo.list_batch_patterns(batch_no)
    for r in pids:
        repo.set_pattern_display(r["pattern_id"], 0)
    if batch_id is not None:
        repo._update("import_batch", {"note": "已回滚(软删除 display=0)"}, "id=?", (batch_id,))
    return {"batch_no": batch_no, "rolled_back": len(pids), "type": "soft_delete"}
