# -*- coding: utf-8 -*-
"""
治理流水线 HTTP 控制器
============================================================
只做：解析请求 → 调服务 → 格式化响应，不写业务逻辑。
统一响应 {"code":200,"data":...}；错误经 errors.wrap 规范化。

鉴权：GOV_REQUIRE_AUTH=1 时要求 admin 权限快照（pattern.govern）；
默认 0（开发/答辩演示）开放，但所有写接口仍记录 operator。
"""
import os
from functools import wraps
from flask import request, jsonify, g

from . import config, repo, collector, review, archiver
from .errors import wrap, ValidationError
from .models import now

_REQUIRE_AUTH = os.getenv("GOV_REQUIRE_AUTH", "0").strip() == "1"


def _auth(fn):
    """可选 admin 鉴权：生产开启，演示默认关闭。"""
    @wraps(fn)
    def inner(*args, **kwargs):
        if not _REQUIRE_AUTH:
            g.setdefault("gov_operator", request.headers.get("X-Operator", "demo"))
            return fn(*args, **kwargs)
        ctx = getattr(g, "admin_ctx", None)
        if not ctx:
            return jsonify({"code": 401, "msg": "治理接口需管理员认证"}), 401
        perms = ctx.get("permissions") or []
        if "*" not in perms and "pattern.govern" not in perms:
            return jsonify({"code": 403, "msg": "权限不足：需要 pattern.govern"}), 403
        g.gov_operator = request.headers.get("X-Operator") or ctx.get("username") or "admin"
        return fn(*args, **kwargs)
    return inner


def _body():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        raise ValidationError("请求体必须是 JSON 对象")
    return data


def register(app):
    # ---------- 健康检查 ----------
    @app.route("/api/gov/health", methods=["GET"])
    @wrap
    def gov_health():
        return jsonify({"code": 200, "data": {
            "ok": True, "require_auth": _REQUIRE_AUTH,
            "daily_quota": config.GLOBAL_DAILY_QUOTA,
            "thresholds": {"auto_pass": config.AI_AUTO_PASS, "low": config.AI_LOW},
            "weights": config.AI_WEIGHTS,
            "tables_ready": bool(repo.q1("SELECT 1 FROM crawl_source LIMIT 1") is not None),
        }})

    # ---------- 源站配置 ----------
    @app.route("/api/gov/sources", methods=["GET"])
    @wrap
    def gov_sources():
        return jsonify({"code": 200, "data": repo.list_sources()})

    @app.route("/api/gov/sources", methods=["POST"])
    @_auth
    @wrap
    def gov_source_upsert():
        b = _body()
        for k in ("code", "base_url", "level"):
            if not b.get(k):
                raise ValidationError("缺少必填字段：%s" % k)
        if b["level"] not in ("L1", "L2", "L3", "L4", "L5"):
            raise ValidationError("level 必须为 L1..L5")
        data = {
            "code": b["code"], "name": b.get("name", b["code"]),
            "base_url": b["base_url"], "level": b["level"],
            "license_type": b.get("license_type", "limited"),
            "license_note": b.get("license_note", ""),
            "robots_url": b.get("robots_url", ""),
            "interval_min": float(b.get("interval_min", 1.5)),
            "interval_max": float(b.get("interval_max", 3.0)),
            "daily_quota": int(b.get("daily_quota", 500)),
            "field_map_json": b.get("field_map_json", "{}"),
            "enabled": int(b.get("enabled", 1)),
            "created_at": now(), "updated_at": now(),
        }
        sid = repo.upsert_source(data)
        return jsonify({"code": 200, "data": {"source_id": sid}})

    # ---------- 采集 ----------
    @app.route("/api/gov/collect", methods=["POST"])
    @_auth
    @wrap
    def gov_collect():
        b = _body()
        code = b.get("source_code")
        if not code:
            raise ValidationError("缺少 source_code")
        result = collector.run_collection(
            code, urls=b.get("urls"), sample_file=b.get("sample_file"),
            operator=getattr(g, "gov_operator", "demo"),
            item_limit=int(b.get("item_limit", 20)))
        return jsonify({"code": 200, "data": result})

    @app.route("/api/gov/items", methods=["GET"])
    @wrap
    def gov_items():
        status = request.args.get("status")
        source_id = request.args.get("source_id", type=int)
        limit = min(200, request.args.get("limit", 100, type=int) or 100)
        offset = request.args.get("offset", 0, type=int) or 0
        rows = repo.list_items(status=status, source_id=source_id, limit=limit, offset=offset)
        return jsonify({"code": 200, "data": {"items": rows, "limit": limit, "offset": offset}})

    # ---------- 核验 ----------
    @app.route("/api/gov/review/run", methods=["POST"])
    @_auth
    @wrap
    def gov_review_run():
        b = _body()
        item_id = b.get("item_id")
        if item_id:
            result = review.run_review(int(item_id))
        else:
            result = review.review_batch(item_limit=int(b.get("item_limit", 200)))
        return jsonify({"code": 200, "data": result})

    @app.route("/api/gov/review/queue", methods=["GET"])
    @wrap
    def gov_review_queue():
        rows = repo.list_queue(
            status=request.args.get("status", "pending"),
            priority=request.args.get("priority"),
            limit=min(100, request.args.get("limit", 50, type=int) or 50),
            offset=request.args.get("offset", 0, type=int) or 0)
        return jsonify({"code": 200, "data": {"queue": rows}})

    @app.route("/api/gov/review/detail/<int:item_id>", methods=["GET"])
    @wrap
    def gov_review_detail(item_id):
        item = repo.get_item_by_id(item_id)
        if not item:
            raise ValidationError("记录不存在")
        import json as _json
        return jsonify({"code": 200, "data": {
            "item": item,
            "normalized": _json.loads(item.get("normalized_json") or "{}"),
            "rule_hits": repo.list_rule_hits(item_id),
            "ai_scores": repo.list_ai_scores(item_id),
            "records": repo.list_records(item_id),
        }})

    @app.route("/api/gov/review/decide", methods=["POST"])
    @_auth
    @wrap
    def gov_review_decide():
        b = _body()
        if not b.get("queue_id") or not b.get("action"):
            raise ValidationError("需要 queue_id 与 action")
        result = review.human_decide(
            int(b["queue_id"]), b["action"],
            getattr(g, "gov_operator", "demo"),
            reason_code=b.get("reason_code", ""), corrected=b.get("corrected"))
        return jsonify({"code": 200, "data": result})

    # ---------- 归档/回滚 ----------
    @app.route("/api/gov/archive", methods=["POST"])
    @_auth
    @wrap
    def gov_archive():
        b = _body()
        result = archiver.archive(
            item_ids=b.get("item_ids"), operator=getattr(g, "gov_operator", "demo"),
            batch_note=b.get("note", ""), max_items=b.get("max_items"))
        return jsonify({"code": 200, "data": result})

    @app.route("/api/gov/batches", methods=["GET"])
    @wrap
    def gov_batches():
        return jsonify({"code": 200, "data": repo.list_batches()})

    @app.route("/api/gov/rollback", methods=["POST"])
    @_auth
    @wrap
    def gov_rollback():
        b = _body()
        if not b.get("batch_id") and not b.get("batch_no"):
            raise ValidationError("需要 batch_id 或 batch_no")
        result = archiver.rollback_batch(batch_id=b.get("batch_id"), batch_no=b.get("batch_no"))
        return jsonify({"code": 200, "data": result})

    # ---------- 数据质量看板（加分项候选一）----------
    @app.route("/api/gov/stats", methods=["GET"])
    @wrap
    def gov_stats():
        by_status = {r["status"]: r["n"] for r in repo.q(
            "SELECT status, COUNT(*) AS n FROM crawl_item GROUP BY status")}
        rule_hits = {r["rule_code"]: r["n"] for r in repo.q(
            "SELECT rule_code, COUNT(*) AS n FROM review_rule_hit WHERE hit=1 GROUP BY rule_code")}
        reason_dist = {r["reason_code"]: r["n"] for r in repo.q(
            "SELECT reason_code, COUNT(*) AS n FROM review_record "
            "WHERE stage='human' AND reason_code!='' GROUP BY reason_code")}
        batch = repo.q1("SELECT COUNT(*) AS n FROM import_batch") or {}
        return jsonify({"code": 200, "data": {
            "items_by_status": by_status, "rule_hit_distribution": rule_hits,
            "reject_reason_distribution": reason_dist,
            "batch_count": int(batch.get("n") or 0),
        }})

    # ---------- 主动学习飞轮 ----------
    @app.route("/api/gov/al/status", methods=["GET"])
    @wrap
    def gov_al_status():
        from . import active_learning as al
        return jsonify({"code": 200, "data": al.status()})

    @app.route("/api/gov/al/train", methods=["POST"])
    @_auth
    @wrap
    def gov_al_train():
        from . import active_learning as al
        return jsonify({"code": 200, "data": al.train()})

    @app.route("/api/gov/al/uncertainty/<int:item_id>", methods=["GET"])
    @wrap
    def gov_al_uncertainty(item_id):
        from . import active_learning as al
        u, mode, p = al.uncertainty_for(item_id)
        return jsonify({"code": 200, "data": {
            "item_id": item_id, "uncertainty": round(u, 4),
            "model_mode": mode, "model_pass": round(p, 4),
        }})

    @app.route("/api/gov/al/feedback", methods=["GET"])
    @wrap
    def gov_al_feedback():
        return jsonify({"code": 200, "data": {"feedback": repo.list_al_feedback()}})

    # ---------- 人工采集补充入库 ----------
    @app.route("/api/gov/intake/status", methods=["GET"])
    @wrap
    def gov_intake_status():
        from . import manual_intake
        return jsonify({"code": 200, "data": manual_intake.summary()})

    @app.route("/api/gov/intake/scan", methods=["POST"])
    @wrap
    def gov_intake_scan():
        from . import manual_intake
        b = _body()
        if not b.get("source_root"):
            raise ValidationError("缺少 source_root（本地素材目录）")
        result = manual_intake.scan(
            b["source_root"], b.get("ethnics"), b.get("limit"))
        # 只回传摘要与少样本例，避免把几千条路径全塞给前端
        return jsonify({"code": 200, "data": {
            "root": result["root"], "candidate_count": len(result["candidates"]),
            "skipped_count": len(result["skipped"]),
            "skipped_reason_sample": result["skipped"][:5],
            "candidate_sample": result["candidates"][:10],
        }})

    @app.route("/api/gov/intake/apply", methods=["POST"])
    @_auth
    @wrap
    def gov_intake_apply():
        from . import manual_intake
        b = _body()
        if not b.get("source_root"):
            raise ValidationError("缺少 source_root（本地素材目录）")
        result = manual_intake.intake(
            b["source_root"], b.get("ethnics"), b.get("limit"),
            getattr(g, "gov_operator", "manual"), apply=True)
        return jsonify({"code": 200, "data": {
            "intaked": result["intaked"], "skipped": result["skipped_count"],
            "failed": result["failed"],
        }})

    # ---------- 统一图片素材索引 ----------
    @app.route("/api/gov/assets/stats", methods=["GET"])
    @wrap
    def gov_assets_stats():
        from . import asset_registry
        return jsonify({"code": 200, "data": asset_registry.stats()})

    @app.route("/api/gov/assets/list", methods=["GET"])
    @wrap
    def gov_assets_list():
        from . import asset_registry
        formal = request.args.get("in_formal")
        rows = asset_registry.list_assets(
            ethnicity=request.args.get("ethnicity"),
            source_group=request.args.get("source_group"),
            in_formal=(None if formal is None else formal == "1"),
            kind=request.args.get("kind"),
            limit=min(200, request.args.get("limit", 60, type=int) or 60),
            offset=request.args.get("offset", 0, type=int) or 0)
        return jsonify({"code": 200, "data": {
            "assets": rows, "ethnicities": asset_registry.ethnic_options()}})

    @app.route("/api/gov/assets/rescan", methods=["POST"])
    @_auth
    @wrap
    def gov_assets_rescan():
        from . import asset_registry
        b = _body()
        return jsonify({"code": 200, "data": asset_registry.scan_and_index(
            hash_files=bool(b.get("hash_files", False)))})
