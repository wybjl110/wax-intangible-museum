# -*- coding: utf-8 -*-
"""
核验编排服务
============================================================
三层漏斗：规则兜底(确定性) → AI 评分(概率性) → 人工终裁(价值性)。
决策矩阵严格对齐计划书表 4-4；AI ≥85 只通过"智能核验"，
不等于自动入库 —— 归档动作仍由归档器按批次统一执行。
"""
import json

from . import config, models, repo, rules, ai_scoring
from .errors import ComplianceError, InvalidStateError, NotFoundError, ValidationError
from .models import STATUS, REASON_CODES


def _load_norm(item):
    try:
        return json.loads(item.get("normalized_json") or "{}")
    except (ValueError, TypeError):
        return {}


def _existing_hashes(exclude_item_id=None):
    """采集区已有的 URL 指纹（供 R1 去重）。

    ★ **必须排除正在核验的这条**：否则每条记录都会命中自己的 url_hash，
      全库记录一律被判「重复」——这类自引用错误最难发现，因为日志看起来"合理"。
    ★ 收两种口径：`crawl_item.url_hash`（原始 URL 的 sha256）与规范化 sha1
      （剥 utm/锚点）。只收一种，换种写法的同一页就漏判了。
    ★ 不收 `content_hash`：那是整页 HTML 的哈希，与 R2 的内容指纹不是一回事，
      放进来只会制造假命中。R2 判「已入库」靠查 `pattern_source.original_checksum`。
    """
    sql = "SELECT item_id, url, url_hash FROM crawl_item"
    args = ()
    if exclude_item_id:
        sql += " WHERE item_id != ?"
        args = (int(exclude_item_id),)
    s = set()
    for r in repo.q(sql, args):
        if r.get("url_hash"):
            s.add(r["url_hash"])
        if r.get("url"):
            s.add(models.url_fingerprint(r["url"]))
    return s


def run_review(item_id):
    """对单条已解析记录跑规则+AI，落留痕，返回决策。"""
    item = repo.get_item_by_id(item_id)
    if not item:
        raise NotFoundError("采集记录不存在：%s" % item_id)
    if item["status"] not in (STATUS["PARSED"], STATUS["FAILED"]):
        raise InvalidStateError("仅 parsed 状态可核验，当前=%s" % item["status"])

    source = repo.get_source(source_id=item["source_id"]) or {}
    norm = _load_norm(item)
    norm["source_url"] = norm.get("source_url") or item["url"]
    enriched = dict(item)
    enriched["normalized"] = norm

    # 第一层：规则
    rule_result = rules.check_all(
        enriched, source, existing_hashes=_existing_hashes(item_id),
        checksum_exists=repo.content_hash_exists)
    from .models import now
    repo.add_rule_hits(item_id, rule_result["hits"], now())
    repo.add_record({
        "item_id": item_id, "stage": "rule",
        "decision": "reject" if rule_result["hard_reject"] else ("needs_human" if rule_result["force_human"] else "pass"),
        "score": 0, "detail_json": json.dumps(rule_result, ensure_ascii=False),
        "operator": "auto", "created_at": now(),
    })

    # 命中硬拒（R1/R3/R6/R7 或 forbidden）→ 直接拒绝，不进正式区
    if rule_result["hard_reject"] or rule_result["forbidden"]:
        repo.update_item(item_id, {"status": STATUS["RULE_REJECTED"],
                                   "fail_reason": "rule:" + json.dumps(
                                       [h["rule"] for h in rule_result["hits"] if h["hit"]],
                                       ensure_ascii=False)})
        # ★ 规则硬拒回流为负样本（真实标签，非编造）
        try:
            from . import active_learning as al
            al.record_feedback(item_id, 0, "rule", "auto")
        except Exception as exc:  # noqa: BLE001
            print("[gov][al] 规则负样本回流失败：%s" % exc)
        return {"item_id": item_id, "decision": "rule_rejected",
                "reason": "命中硬拒规则或授权禁止", "rule": rule_result}

    # 第二层：AI 评分
    ai = ai_scoring.score_all(norm, item.get("content_hash", ""))
    repo.add_ai_scores(item_id, ai["scores"], now())
    repo.add_record({
        "item_id": item_id, "stage": "ai", "decision": "scored",
        "score": ai["total"], "detail_json": json.dumps(ai, ensure_ascii=False),
        "operator": "auto", "created_at": now(),
    })
    repo.update_item(item_id, {"status": STATUS["AI_SCORED"]})

    # 第三层：决策矩阵
    score = ai["total"]
    coverage = float(ai.get("coverage") or 0.0)
    min_cov = float(config.AI_MIN_COVERAGE)
    missing = ai.get("missing") or []
    force_human = rule_result["force_human"]  # R2 疑似重复 / R5 授权
    if force_human:
        priority, decision, status = "high", "manual_required", STATUS["MANUAL_REQUIRED"]
        reason = "命中 R2/R5，强制人工判断"
    elif coverage < min_cov:
        # ★ 覆盖不足不直通：分数只代表「算出来的那几项」的意见，
        #   拿它决定免人工不成立。理由里写清缺哪几项，人才知道该补什么。
        priority, decision, status = "high", "manual_required", STATUS["MANUAL_REQUIRED"]
        reason = ("智能核验覆盖不足（%.0f%% < %.0f%%）：%s 未参与计算，"
                  "不据此免人工" % (coverage * 100, min_cov * 100,
                                    "/".join(missing) if missing else "部分指标"))
    elif score >= config.AI_AUTO_PASS:
        # ★ AI ≥85 只通过智能核验 -> 待归档，不自动入库
        priority, decision, status = "normal", "auto_passed", STATUS["AUTO_PASSED"]
        reason = ("规则全过且 AI=%.1f≥%.0f（覆盖 %.0f%%），通过智能核验，"
                  "待归档器按批次归档" % (score, config.AI_AUTO_PASS, coverage * 100))
    elif score >= config.AI_LOW:
        priority, decision, status = "low", "manual_required", STATUS["MANUAL_REQUIRED"]
        reason = "AI %.1f 落在 %.0f–%.0f 区间，低优先抽查" % (
            score, config.AI_LOW, config.AI_AUTO_PASS)
    else:
        priority, decision, status = "high", "manual_required", STATUS["MANUAL_REQUIRED"]
        reason = "AI %.1f<%.0f，高优先人工并附疑点" % (score, config.AI_LOW)

    repo.update_item(item_id, {"status": status})
    qid = repo.enqueue({
        "item_id": item_id, "priority": priority, "ai_score": score,
        "source_id": item["source_id"], "status": "pending",
        "created_at": now(), "updated_at": now(),
    })
    # ★ 主动学习：入队即计算不确定性，决定人工先看谁
    try:
        from . import active_learning as al
        u, mode, p = al.uncertainty_for(item_id)
        repo.update_queue(qid, {"uncertainty": round(u, 4), "model_mode": mode,
                                "model_pass": round(p, 4)})
    except Exception as exc:  # noqa: BLE001
        print("[gov][al] 不确定性计算失败：%s" % exc)
    return {"item_id": item_id, "decision": decision, "priority": priority,
            "ai_score": score, "coverage": coverage, "reason": reason,
            "rule": rule_result, "ai": ai,
            "ai_doubts": [s for s in ai["scores"] if s["engine"] == "unavailable"]}


def review_batch(item_limit=200):
    """批量核验 parsed 记录，返回汇总统计。"""
    items = repo.list_items(status=STATUS["PARSED"], limit=item_limit)
    summary = {"total": len(items), "auto_passed": 0, "manual_required": 0,
               "rule_rejected": 0, "failed": 0, "items": []}
    for it in items:
        try:
            r = run_review(it["item_id"])
            key = r["decision"]
            if key in summary:
                summary[key] += 1
            summary["items"].append({"item_id": it["item_id"], "decision": key})
        except Exception as exc:  # noqa: BLE001
            summary["failed"] += 1
            summary["items"].append({"item_id": it["item_id"], "decision": "error",
                                     "error": str(exc)})
    # 直通率 = 智能核验通过 / 核验总数
    denom = max(1, summary["total"])
    summary["pass_rate"] = round(summary["auto_passed"] / float(denom) * 100, 1)
    summary["manual_rate"] = round(summary["manual_required"] / float(denom) * 100, 1)
    return summary


def human_decide(queue_id, action, operator, reason_code="", corrected=None):
    """人工核验：通过 / 修正后通过 / 驳回 / 转疑难。"""
    if action not in ("approve", "revise_approve", "reject", "escalate"):
        raise ValidationError("未知的人工核验动作：%s" % action)
    if action == "reject" and reason_code not in REASON_CODES:
        raise ValidationError("驳回必须选择合法理由码：%s" % "/".join(REASON_CODES))
    qrow = repo.get_queue(queue_id)
    if not qrow:
        raise NotFoundError("核验队列项不存在：%s" % queue_id)
    if qrow["status"] == "done":
        raise InvalidStateError("该项已核验完成")
    from .models import now
    item_id = qrow["item_id"]
    item = repo.get_item_by_id(item_id)

    if action in ("approve", "revise_approve"):
        new_status, decision = STATUS["HUMAN_APPROVED"], ("approve" if action == "approve" else "revise")
        if corrected:
            from . import desensitize
            corrected = desensitize.sanitize_mapping(corrected)
            norm = _load_norm(item)
            norm.update(corrected)
            repo.update_item(item_id, {"normalized_json": json.dumps(norm, ensure_ascii=False)})
    elif action == "reject":
        new_status, decision = STATUS["HUMAN_REJECTED"], "reject_final"
    else:  # escalate 转疑难：挂起，不改 item 终态
        repo.update_queue(queue_id, {"status": "pending", "priority": "high",
                                     "assigned_to": "dispute", "updated_at": now()})
        repo.add_record({"item_id": item_id, "stage": "human", "decision": "escalate",
                         "operator": operator, "reason_code": reason_code,
                         "detail_json": "[]", "created_at": now()})
        return {"item_id": item_id, "decision": "escalate", "queue_id": queue_id}

    repo.update_item(item_id, {"status": new_status})
    repo.update_queue(queue_id, {"status": "done", "assigned_to": operator, "updated_at": now()})
    repo.add_record({
        "item_id": item_id, "stage": "human", "decision": decision,
        "score": qrow["ai_score"], "operator": operator, "reason_code": reason_code,
        "detail_json": json.dumps({"corrected": corrected or {}}, ensure_ascii=False),
        "diff_json": json.dumps(corrected or {}, ensure_ascii=False),
        "created_at": now(),
    })
    # ★ 主动学习飞轮：人工终裁回流为训练标签（通过=1，驳回=0）
    try:
        from . import active_learning as al
        al.record_feedback(item_id, 1 if new_status == STATUS["HUMAN_APPROVED"] else 0,
                           "human", operator)
    except Exception as exc:  # noqa: BLE001 - 回流失败不影响主核验流程
        print("[gov][al] 人工标注回流失败：%s" % exc)
    return {"item_id": item_id, "decision": decision, "queue_id": queue_id}
