# -*- coding: utf-8 -*-
"""
治理后台管理员接口
============================================================
把 `governance.html` 升级为管理员账户后台时使用的专用 API。

★ 设计边界
    1. 全部路由挂在管理端隐形前缀 `{ADMIN_PATH_PREFIX}/api/governance/...` 下；
       不复用 `/api/gov/...` 演示接口，避免演示模式绕过管理员鉴权。
    2. 三层鉴权完全复用现有 admin 子系统：
       gateway.require_gate → routes.require_admin_auth → rbac.require_permission。
    3. 正式区 `pattern` 表的修改只允许白名单字段；
       id / source_hash / created_at / name_pinyin / name_initials 由系统维护。
    4. 每次修改、核验、归档、回滚都写 admin_audit_log，审计链只增不删。
    5. 权限点采用细粒度 `pattern.govern.*`，后续扩展权限不用改前端骨架。

注册时机：server.py 在 `admin.register(app)` 之后调用
          `governance.register_admin_api(app)`。
"""
import json
from datetime import datetime
from functools import wraps

from flask import request, jsonify, g

from admin import gateway as admin_gateway
from admin import routes as admin_routes
from admin import rbac as admin_rbac
from admin import audit as admin_audit

from db import store
from db.gene_bank import GeneBankError
from . import repo, review, archiver, desensitize, health
from .collector import api as collector_api
from .errors import GovernanceError

# ============================================================
# 常量
# ============================================================
PATTERN_LIST_COLUMNS = (
    "id", "name", "category", "ethnicity", "region", "village", "craft",
    "image", "image_status", "display", "endangered", "completeness",
    "copywrite_status", "cultural_origin", "updated_at",
)

# 允许管理员在后台修改的正式区字段（均来自现有 31 列，不新增列）
EDITABLE_TEXT_FIELDS = (
    "name", "category", "ethnicity", "village", "craft", "color",
    "difficulty", "description", "meaning", "features", "blockchain",
    "copyright", "collect_date", "image", "image_status", "region",
    "copywrite_status", "cultural_origin", "modern_application",
    "consumer_vision", "data_collection_code",
)
EDITABLE_INT_FIELDS = ("price", "endangered", "completeness", "display")
EDITABLE_FIELDS = set(EDITABLE_TEXT_FIELDS) | set(EDITABLE_INT_FIELDS)

IMMUTABLE_FIELDS = {
    "id", "source_hash", "created_at", "name_pinyin", "name_initials",
}

# 修改这些字段后，网页端检索结果可能需要重建向量/重启服务
REINDEX_HINT_FIELDS = {"image", "name", "description", "features", "meaning"}


# ============================================================
# 工具
# ============================================================
def _ok(data=None, **extra):
    payload = {"code": 200, "data": data if data is not None else {}}
    payload.update(extra)
    return jsonify(payload)


def _err(msg, code=400, **extra):
    payload = {"code": code, "msg": msg}
    payload.update(extra)
    return jsonify(payload), code


def _safe(fn):
    """统一异常出口；业务异常按 400，其余按 500，不把堆栈暴露给前端。"""
    @wraps(fn)
    def inner(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (GovernanceError, GeneBankError) as exc:
            return _err(str(exc), 400)
        except Exception as exc:      # noqa: BLE001
            safe = desensitize.sanitize_detail(str(exc))
            print("[gov-admin] %s: %s" % (type(exc).__name__, safe))
            return _err("操作失败：%s" % safe, 500)
    return inner


def _body():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        raise GovernanceError("请求体必须是 JSON 对象")
    return data


def _s_kind(value, allowed):
    """请求里的 kind 分发字段；白名单校验后进入对应服务函数。"""
    v = "" if value is None else str(value).strip()
    if v not in allowed:
        raise GovernanceError("kind 必须是 %s 之一" % "/".join(allowed))
    return v


def _ctx():
    return getattr(g, "admin_ctx", {}) or {}


def _operator():
    ctx = _ctx()
    username = ctx.get("username") or "admin"
    admin_id = ctx.get("id")
    return "%s#%s" % (username, admin_id) if admin_id else username


def _has_perm(code):
    """当前令牌里是否有某个权限点（与 rbac.require_permission 同口径）。"""
    perms = _ctx().get("permissions") or []
    return "*" in perms or code in perms


def _audit(action, target_type="", target_id="", target_name="",
           detail=None, severity=None, result=admin_audit.RESULT_SUCCESS,
           error_code=""):
    ctx = _ctx()
    detail = desensitize.sanitize_detail(detail) if detail else detail
    admin_audit.log(
        action,
        actor_id=ctx.get("id"),
        actor_name=ctx.get("real_name") or ctx.get("username") or "",
        actor_role=ctx.get("role") or "",
        target_type=target_type,
        target_id=str(target_id or ""),
        target_name=str(target_name or "")[:120],
        result=result,
        error_code=error_code,
        detail=detail,
        ip=admin_gateway._client_ip(request),
        user_agent=(request.headers.get("User-Agent") or "")[:200],
        request_id=(request.headers.get("X-Request-Id") or "")[:64],
        severity=severity,
    )


def _coerce_field(field, value):
    if field in EDITABLE_INT_FIELDS:
        if value is None or value == "":
            return 0
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise GovernanceError("%s 必须是整数" % field)
        if field == "display" and n not in (0, 1):
            raise GovernanceError("display 只能是 0（隐藏）或 1（公开）")
        if field == "endangered" and n not in (0, 1):
            raise GovernanceError("endangered 只能是 0 或 1")
        if field in ("completeness", "price") and n < 0:
            raise GovernanceError("%s 不能为负数" % field)
        return n
    return "" if value is None else str(value)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _sync_phonetic(pid, name):
    """改名后同步拼音检索列；依赖缺失时用空串，不改变原有降级策略。"""
    try:
        from db.phonetic import pinyin_of, initials_of
        py, ini = pinyin_of(name), initials_of(name)
    except Exception:      # noqa: BLE001
        py, ini = "", ""
    store.execute(
        "UPDATE pattern SET name_pinyin=?, name_initials=? WHERE id=?",
        (py, ini, int(pid)))


def _sync_tags(pid, features):
    """features 变更后同步 pattern_tag，避免标签检索与正式字段不一致。"""
    tags = sorted({t.strip() for t in str(features or "").split(",") if t.strip()})
    store.execute("DELETE FROM pattern_tag WHERE pattern_id=?", (int(pid),))
    if tags:
        now = _now()
        store.executemany(
            "INSERT INTO pattern_tag (pattern_id, tag, created_at) VALUES (?,?,?)",
            [(int(pid), t, now) for t in tags])


# ============================================================
# 注册
# ============================================================
def register(app):
    p = admin_gateway.PATH_PREFIX
    base = p + "/api/governance"

    def route(rule, methods=("GET",), perm="pattern.govern.view"):
        """统一装饰器：隐形路径 → Gate Key → 管理员令牌 → RBAC → 异常包装。"""
        def decorator(fn):
            view = _safe(fn)
            view = admin_rbac.require_permission(perm)(view)
            view = admin_routes.require_admin_auth(view)
            view = admin_gateway.require_gate(view)
            app.add_url_rule(base + rule, view_func=view, methods=list(methods),
                             endpoint="gov_admin_" + fn.__name__)
            return fn
        return decorator

    # ---------------- 会话 / 概览 ----------------
    @route("/session")
    def session():
        ctx = _ctx()
        return _ok({
            "id": ctx.get("id"),
            "username": ctx.get("username"),
            "realName": ctx.get("real_name"),
            "role": ctx.get("role"),
            "roles": ctx.get("roles"),
            "permissions": ctx.get("permissions"),
            "isSuper": bool(ctx.get("is_super")),
            "pathPrefix": p,
            "backend": "mysql" if store.is_mysql() else "sqlite",
            "serverTime": _now(),
        })

    @route("/overview")
    def overview():
        formal_total = store.q1("SELECT COUNT(*) AS n FROM pattern") or {}
        visible = store.q1("SELECT COUNT(*) AS n FROM pattern WHERE display!=0") or {}
        hidden = store.q1("SELECT COUNT(*) AS n FROM pattern WHERE display=0") or {}
        by_status = {r["status"]: r["n"] for r in repo.q(
            "SELECT status, COUNT(*) AS n FROM crawl_item GROUP BY status")}
        pending = store.q1(
            "SELECT COUNT(*) AS n FROM review_queue WHERE status='pending'") or {}
        batches = store.q1("SELECT COUNT(*) AS n FROM import_batch") or {}
        return _ok({
            "formal": {
                "total": int(formal_total.get("n") or 0),
                "visible": int(visible.get("n") or 0),
                "hidden": int(hidden.get("n") or 0),
            },
            "items_by_status": by_status,
            "pending_review": int(pending.get("n") or 0),
            "batch_count": int(batches.get("n") or 0),
            "backend": "mysql" if store.is_mysql() else "sqlite",
        })

    @route("/desensitize/backfill", methods=("POST",),
           perm="pattern.govern.desensitize")
    def desensitize_backfill():
        b = _body()
        result = desensitize.backfill(
            dry_run=bool(b.get("dry_run", True)),
            limit=int(b.get("limit", 200) or 200))
        _audit("governance.desensitize", target_type="crawl_data",
               detail={"operator": _operator(), "result": result},
               severity=admin_audit.SEVERITY_HIGH)
        return _ok(result)

    # ---------------- 修改纹样任务 ----------------
    @route("/patterns")
    def patterns():
        b = request.args
        where, args = ["1=1"], []
        kw = (b.get("keyword") or "").strip()
        if kw:
            where.append("(name LIKE ? OR ethnicity LIKE ? OR category LIKE ? "
                         "OR region LIKE ? OR description LIKE ?)")
            like = "%" + kw + "%"
            args.extend([like] * 5)
        for key, col in (("ethnicity", "ethnicity"), ("category", "category"),
                         ("region", "region")):
            val = (b.get(key) or "").strip()
            if val:
                where.append("%s=?" % col)
                args.append(val)
        display = (b.get("display") or "").strip()
        if display in ("0", "1"):
            where.append("display=?")
            args.append(int(display))
        limit = min(100, max(1, b.get("limit", default=30, type=int) or 30))
        offset = max(0, b.get("offset", default=0, type=int) or 0)

        clause = " AND ".join(where)
        cols = ", ".join(PATTERN_LIST_COLUMNS)
        rows = store.q(
            "SELECT %s FROM pattern WHERE %s ORDER BY id LIMIT ? OFFSET ?"
            % (cols, clause), args + [limit, offset])
        total = store.q1("SELECT COUNT(*) AS n FROM pattern WHERE %s" % clause, args) or {}
        return _ok({"patterns": rows, "total": int(total.get("n") or 0),
                    "limit": limit, "offset": offset})

    @route("/patterns/<int:pid>")
    def pattern_detail(pid):
        row = store.q1("SELECT * FROM pattern WHERE id=?", (int(pid),))
        if not row:
            return _err("纹样不存在", 404)
        prov = store.q1("SELECT * FROM pattern_provenance WHERE pattern_id=?", (int(pid),))
        source = store.q1("SELECT * FROM pattern_source WHERE pattern_id=?", (int(pid),))
        audits = [x for x in admin_audit.query(
            target_type="pattern", limit=500)["items"]
            if str(x.get("target_id")) == str(pid)][:20]
        return _ok({
            "pattern": row,
            "provenance": prov,
            "source": source,
            "history": audits,
            "editable_fields": sorted(EDITABLE_FIELDS),
            "immutable_fields": sorted(IMMUTABLE_FIELDS),
        })

    @route("/patterns/<int:pid>", methods=("PUT",), perm="pattern.govern.edit")
    def pattern_update(pid):
        pid = int(pid)
        before = store.q1("SELECT * FROM pattern WHERE id=?", (pid,))
        if not before:
            return _err("纹样不存在", 404)
        b = _body()
        changes = b.get("changes")
        if not isinstance(changes, dict) or not changes:
            return _err("缺少 changes 对象")
        reason = (b.get("reason") or "").strip()
        if not reason:
            return _err("请填写修改理由，便于审计追溯")

        unknown = set(changes) - EDITABLE_FIELDS
        if unknown:
            return _err("不允许修改字段：%s" % ", ".join(sorted(unknown)), 403)
        immutable = set(changes) & IMMUTABLE_FIELDS
        if immutable:
            return _err("系统字段不可修改：%s" % ", ".join(sorted(immutable)), 403)

        values = {}
        for field, raw in changes.items():
            value = _coerce_field(field, raw)
            if before.get(field) != value:
                values[field] = value
        if not values:
            return _ok({"updated": 0, "message": "没有实际变更"})

        if "name" in values and not str(values["name"]).strip():
            return _err("纹样名称不能为空")

        sets = ["%s=?" % k for k in values]
        sql_args = list(values.values())
        sets.append("updated_at=?")
        sql_args.append(_now())
        sql_args.append(pid)
        store.execute("UPDATE pattern SET %s WHERE id=?" % ", ".join(sets), sql_args)

        if "name" in values:
            _sync_phonetic(pid, values["name"])
        if "features" in values:
            _sync_tags(pid, values["features"])

        after = store.q1("SELECT * FROM pattern WHERE id=?", (pid,))
        diff = {
            field: {"before": before.get(field), "after": after.get(field)}
            for field in values
        }
        _audit("pattern.update", target_type="pattern", target_id=pid,
               target_name=after.get("name") or before.get("name") or "",
               detail={"reason": reason, "diff": diff,
                       "operator": _operator(),
                       "reindex_hint": bool(set(values) & REINDEX_HINT_FIELDS)},
               severity=admin_audit.SEVERITY_HIGH)
        return _ok({
            "updated": len(values),
            "pattern": after,
            "reindex_hint": bool(set(values) & REINDEX_HINT_FIELDS),
            "message": "已保存 %d 个字段，审计已留痕" % len(values),
        })

    # ---------------- 人工核验任务 ----------------
    @route("/review/queue", perm="pattern.govern.review")
    def review_queue():
        status = (request.args.get("status") or "pending").strip()
        limit = min(100, max(1, request.args.get("limit", default=50, type=int) or 50))
        offset = max(0, request.args.get("offset", default=0, type=int) or 0)
        rows = store.q(
            "SELECT q.queue_id, q.item_id, q.priority, q.ai_score, q.status, "
            "q.uncertainty, q.model_mode, q.model_pass, q.created_at, "
            "i.url, i.status AS item_status, "
            "pp.pattern_id AS archived_pattern_id "
            "FROM review_queue q "
            "LEFT JOIN crawl_item i ON i.item_id=q.item_id "
            "LEFT JOIN pattern_provenance pp ON pp.item_id=q.item_id "
            "WHERE q.status=? "
            "ORDER BY q.uncertainty DESC, "
            "CASE q.priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, "
            "q.ai_score ASC, q.queue_id ASC LIMIT ? OFFSET ?",
            (status, limit, offset))
        return _ok({"queue": rows, "limit": limit, "offset": offset})

    @route("/review/run", methods=("POST",), perm="pattern.govern.review")
    def review_run():
        b = _body()
        if b.get("item_id"):
            result = review.run_review(int(b["item_id"]))
        else:
            result = review.review_batch(item_limit=int(b.get("item_limit", 200)))
        _audit("governance.review.run", target_type="review_item",
               target_id=b.get("item_id") or "",
               detail={"operator": _operator(), "result": result})
        return _ok(result)

    @route("/review/detail/<int:item_id>", perm="pattern.govern.review")
    def review_detail(item_id):
        item = repo.get_item_by_id(item_id)
        if not item:
            return _err("记录不存在", 404)
        norm = json.loads(item.get("normalized_json") or "{}")
        prov = store.q1(
            "SELECT pattern_id, batch_id, reviewed_by, reviewed_at "
            "FROM pattern_provenance WHERE item_id=?", (int(item_id),))
        return _ok({
            "item": item,
            "normalized": norm,
            "rule_hits": repo.list_rule_hits(item_id),
            "ai_scores": repo.list_ai_scores(item_id),
            "records": repo.list_records(item_id),
            "archived_pattern_id": (prov or {}).get("pattern_id"),
        })

    @route("/review/decide", methods=("POST",), perm="pattern.govern.review")
    def review_decide():
        b = _body()
        if not b.get("queue_id") or not b.get("action"):
            return _err("需要 queue_id 与 action")
        qid = int(b["queue_id"])
        result = review.human_decide(
            qid, b["action"], _operator(),
            reason_code=b.get("reason_code", ""),
            corrected=b.get("corrected"))
        _audit("governance.review.decide", target_type="review_queue",
               target_id=qid,
               detail={"operator": _operator(), "action": b["action"],
                       "reason_code": b.get("reason_code", ""),
                       "result": result})
        return _ok(result)

    # ---------------- 采集记录与主动学习 ----------------
    @route("/items", perm="pattern.govern.collect")
    def items():
        status = request.args.get("status")
        source_id = request.args.get("source_id", type=int)
        limit = min(200, request.args.get("limit", default=100, type=int) or 100)
        offset = max(0, request.args.get("offset", default=0, type=int) or 0)
        rows = repo.list_items(status=status, source_id=source_id,
                               limit=limit, offset=offset)
        return _ok({"items": rows, "limit": limit, "offset": offset})

    @route("/al/status")
    def al_status():
        from . import active_learning as al
        return _ok(al.status())

    @route("/al/feedback")
    def al_feedback():
        return _ok({"feedback": repo.list_al_feedback()})

    @route("/al/train", methods=("POST",), perm="pattern.govern.review")
    def al_train():
        from . import active_learning as al
        result = al.train()
        _audit("governance.review.run", target_type="al_model",
               detail={"operator": _operator(), "result": result})
        return _ok(result)

    # ---------------- 归档 / 回滚 ----------------
    @route("/archive", methods=("POST",), perm="pattern.govern.archive")
    def archive():
        b = _body()
        result = archiver.archive(
            item_ids=b.get("item_ids"), operator=_operator(),
            batch_note=b.get("note", ""), max_items=b.get("max_items"))
        _audit("governance.archive", target_type="import_batch",
               target_id=(result or {}).get("batch_no") or "",
               detail={"operator": _operator(), "result": result},
               severity=admin_audit.SEVERITY_HIGH)
        return _ok(result)

    @route("/batches", perm="pattern.govern.archive")
    def batches():
        return _ok(repo.list_batches())

    @route("/rollback", methods=("POST",), perm="pattern.govern.archive")
    def rollback():
        b = _body()
        if not b.get("batch_id") and not b.get("batch_no"):
            return _err("需要 batch_id 或 batch_no")
        result = archiver.rollback_batch(
            batch_id=b.get("batch_id"), batch_no=b.get("batch_no"))
        _audit("governance.rollback", target_type="import_batch",
               target_id=b.get("batch_id") or b.get("batch_no") or "",
               detail={"operator": _operator(), "result": result},
               severity=admin_audit.SEVERITY_CRITICAL)
        return _ok(result)

    # ---------------- 采集 / 人工素材补充 ----------------
    @route("/collect", methods=("POST",), perm="pattern.govern.collect")
    def collect():
        b = _body()
        code = b.get("source_code")
        if not code:
            return _err("缺少 source_code")
        incremental = b.get("incremental")
        if isinstance(incremental, str):
            incremental = {"mode": incremental}
        result = collector_api.collect(
            code, urls=b.get("urls"), sample_file=b.get("sample_file"),
            operator=_operator(), item_limit=int(b.get("item_limit", 20)),
            max_pages=b.get("max_pages"), incremental=incremental)
        _audit("governance.collect", target_type="crawl_source",
               target_name=str(code),
               detail={"operator": _operator(), "result": result})
        return _ok(result)

    @route("/collect/batch", methods=("POST",), perm="pattern.govern.collect")
    def collect_batch():
        """多源批量采集：按顺序逐源执行，单源失败只跳过不中断整批。"""
        b = _body()
        codes = b.get("source_codes") or b.get("sources") or []
        if isinstance(codes, str):
            codes = [x.strip() for x in codes.split(",") if x.strip()]
        if not codes:
            return _err("缺少 source_codes（源站编码数组）")
        incremental = b.get("incremental")
        if isinstance(incremental, str):
            incremental = {"mode": incremental}
        result = collector_api.collect_batch(
            codes, item_limit=b.get("item_limit"), max_pages=b.get("max_pages"),
            incremental=incremental, operator=_operator(),
            sample_file=b.get("sample_file"), urls=b.get("urls"))
        _audit("governance.collect", target_type="crawl_batch",
               target_id=result.get("batch_group"),
               target_name=",".join(codes),
               detail={"operator": _operator(),
                       "sources": codes,
                       "total": result.get("total"),
                       "skipped": result.get("skipped")})
        return _ok(result)

    @route("/collect/tasks", perm="pattern.govern.collect")
    def collect_tasks():
        """采集任务列表 + 断点进度（用于暂停后续采与翻页可视化）。"""
        limit = min(100, request.args.get("limit", default=20, type=int) or 20)
        group = request.args.get("batch_group") or None
        return _ok({"tasks": collector_api.tasks(limit=limit, batch_group=group),
                    "limit": limit})

    @route("/collect/tasks/<int:task_id>/resume", methods=("POST",), perm="pattern.govern.collect")
    def collect_resume(task_id):
        """断点续采：按任务游标继续，不重采已完成的 URL。"""
        result = collector_api.resume(task_id, operator=_operator())
        _audit("governance.collect", target_type="crawl_task", target_id=task_id,
               detail={"operator": _operator(), "action": "resume",
                       "result": result})
        return _ok(result)

    @route("/collect/quota", perm="pattern.govern.collect")
    def collect_quota():
        """配额与限速视图：全局日配额、各源日配额、熔断与 robots 状态。"""
        return _ok(collector_api.quotas())

    @route("/collect/metrics", perm="pattern.govern.collect")
    def collect_metrics():
        """采集度量：谁在产出、谁在空转、哪个字段在丢、核验排到哪一步。

        参数：window=按条数取样窗口（默认 60，用于字段缺口与改版告警），
              days=按天统计窗口（默认 7，用于产出速率与成功率）。
        """
        window = request.args.get("window", default=60, type=int) or 60
        days = request.args.get("days", default=7, type=int) or 7
        return _ok(collector_api.metrics(window=window, days=days))

    @route("/collect/preflight", perm="pattern.govern.collect")
    def collect_preflight():
        """采集前体检：能不能采、为什么不能采（返回 blockers/warnings，不抛异常）。"""
        code = (request.args.get("source_code") or "").strip()
        if not code:
            return _err("缺少 source_code")
        return _ok(collector_api.preflight(code))

    @route("/collect/robots", methods=("POST",), perm="pattern.govern.collect")
    def collect_robots():
        """核查并留存 robots.txt（合规截图与举证的基础材料）。"""
        b = _body()
        code = (b.get("source_code") or "").strip()
        if not code:
            return _err("缺少 source_code")
        result = collector_api.ensure_robots(code)
        safe = dict(result)
        safe.pop("hash", None)
        _audit("governance.source.upsert", target_type="crawl_source",
               target_name=code,
               detail={"operator": _operator(), "action": "check_robots",
                       "result": {k: v for k, v in safe.items() if k != "url"},
                       "robots_url": safe.get("url")})
        return _ok(result)

    @route("/collect/discover/sitemap", perm="pattern.govern.collect")
    def collect_discover_sitemap():
        """sitemap 候选发现：只出清单不建任务，避免采集范围被自动放大。"""
        code = (request.args.get("source_code") or "").strip()
        if not code:
            return _err("缺少 source_code")
        max_urls = request.args.get("max_urls", default=200, type=int) or 200
        max_index = request.args.get("max_index", default=5, type=int) or 5
        return _ok(collector_api.discover_sitemaps(
            code, max_urls=max(1, min(1000, max_urls)),
            max_index=max(1, min(20, max_index))))

    @route("/collect/discover/lists", perm="pattern.govern.collect")
    def collect_discover_lists():
        """栏目候选聚类：从入口页链接里找「像列表页」的前缀，交人工确认。"""
        code = (request.args.get("source_code") or "").strip()
        if not code:
            return _err("缺少 source_code")
        url = (request.args.get("url") or "").strip() or None
        limit = request.args.get("limit", default=10, type=int) or 10
        return _ok(collector_api.discover_lists(
            code, url=url, limit=max(1, min(50, limit))))

    @route("/collect/discover/next", perm="pattern.govern.collect")
    def collect_discover_next():
        """下一页预览：调 auto 分页时用它确认「这一页会往哪儿走」。"""
        code = (request.args.get("source_code") or "").strip()
        if not code:
            return _err("缺少 source_code")
        url = (request.args.get("url") or "").strip() or None
        return _ok(collector_api.discover_next(code, url=url))

    @route("/collect/pipeline", methods=("POST",), perm="pattern.govern.collect")
    def collect_pipeline():
        """一键跑通：采集 → 智能核验 →（可选）归档。

        把"跑完采集忘了去核验"「核验完忘了去归档」这类断点收进一次调用。

        ★ `auto_archive` 默认 **False**：AI≥85 只代表「通过智能核验」，
          不等于可以自动进正式区（计划书 5.3）。默认停在「待归档」，由人确认。
        ★ 开自动归档需要额外的 `pattern.govern.archive` 权限 ——
          不能因为给了采集权限就顺手把数据写进正式区。
        ★ 只核验**本次采集产生的**条目（按 task_id 过滤），
          不会顺手把历史遗留的 parsed 记录一起处理掉。
        """
        b = _body()
        codes = b.get("source_codes") or b.get("sources") or []
        if isinstance(codes, str):
            codes = [x.strip() for x in codes.split(",") if x.strip()]
        if b.get("source_code"):
            codes = [str(b["source_code"]).strip()]
        if not codes:
            return _err("缺少 source_code 或 source_codes")

        auto_archive = bool(b.get("auto_archive"))
        if auto_archive and not _has_perm("pattern.govern.archive"):
            return _err("开启自动归档需要 pattern.govern.archive 权限；"
                        "当前账号只能跑到「待归档」", 403)

        item_limit = int(b.get("item_limit") or 20)
        incremental = b.get("incremental")
        if isinstance(incremental, str):
            incremental = {"mode": incremental}
        # ① 采集（参数口径与 /collect、/collect/batch 保持一致：
        #    sample_file 只走本地演示样本，自检用它跑离线全链路，不联网）
        if len(codes) == 1:
            col = collector_api.collect(codes[0], urls=b.get("urls"),
                                        sample_file=b.get("sample_file"),
                                        operator=_operator(),
                                        item_limit=item_limit,
                                        max_pages=b.get("max_pages"),
                                        incremental=incremental)
            task_ids = [col.get("task_id")] if col.get("task_id") else []
        else:
            col = collector_api.collect_batch(codes, item_limit=b.get("item_limit"),
                                              max_pages=b.get("max_pages"),
                                              incremental=incremental,
                                              operator=_operator(), urls=b.get("urls"),
                                              sample_file=b.get("sample_file"))
            task_ids = [r.get("task_id") for r in (col.get("results") or [])
                        if r.get("task_id")]
        stages = {"collect": col.get("summary") or col}

        # ② 核验：只处理本次任务的条目
        counts = {"total": 0, "auto_passed": 0, "manual_required": 0,
                  "rule_rejected": 0, "failed": 0}
        for tid in task_ids:
            for it in repo.q("SELECT item_id FROM crawl_item "
                             "WHERE task_id=? AND status=?", (tid, "parsed")):
                counts["total"] += 1
                try:
                    d = review.run_review(int(it["item_id"]))["decision"]
                    counts[d] = counts.get(d, 0) + 1
                except Exception as exc:               # noqa: BLE001
                    counts["failed"] += 1
                    print("[gov][pipeline] 核验失败 item=%s：%s" % (it["item_id"], exc))
        denom = max(1, counts["total"])
        counts["pass_rate"] = round(counts["auto_passed"] * 100.0 / denom, 1)
        counts["manual_rate"] = round(counts["manual_required"] * 100.0 / denom, 1)
        stages["review"] = counts

        # ③ 归档（可选）
        if auto_archive:
            stages["archive"] = archiver.archive(
                operator=_operator(),
                max_items=int(b.get("archive_limit") or 200))
        else:
            # 全库可归档条数（不是本次任务的）：归档接口本身就是全库扫，
            # 只报本次任务的条数会让人以为「没东西可归档」。用 COUNT 而不是
            # list_items(limit=1000)，否则上千条时数字会被截断。
            pending = 0
            for st in archiver.ARCHIVABLE:
                pending += store.q1(
                    "SELECT COUNT(*) AS n FROM crawl_item WHERE status=?", (st,))["n"]
            stages["archive"] = {"skipped": True, "pending": pending,
                                 "reason": "未开启自动归档；需人工确认后调用归档"}

        _audit("governance.collect.pipeline", target_type="crawl_batch",
               target_name=",".join(codes),
               detail={"operator": _operator(), "auto_archive": auto_archive,
                       "collect": stages["collect"], "review": counts,
                       "archive": stages["archive"]},
               severity=admin_audit.SEVERITY_HIGH if auto_archive else None)
        return _ok({"sources": codes, "auto_archive": auto_archive, "stages": stages})

    @route("/collect/health", perm="pattern.govern.collect")
    def collect_health():
        """站点改版感知：选择器失效 / 关键字段缺失 / 解析成功率下滑。

        `source_code` 传了就出单源报告（含每条告警与建议），
        不传出全站概览（只给计数与每条前 4 条告警，不塞明细）。
        """
        code = (request.args.get("source_code") or "").strip()
        window = request.args.get("window", default=60, type=int) or 60
        window = max(10, min(500, window))
        if code:
            src = repo.get_source(code=code)
            if not src:
                return _err("源站不存在：%s" % code, 404)
            return _ok(health.source_report(src, window=window))
        only_problem = str(request.args.get("only_problem") or "").lower() in (
            "1", "true", "yes")
        return _ok(health.report_all(window=window, only_problem=only_problem))

    @route("/sources", perm="pattern.govern.collect")
    def sources():
        return _ok(repo.list_sources())

    @route("/sources", methods=("POST",), perm="pattern.govern.collect")
    def source_upsert():
        b = _body()
        for key in ("code", "base_url", "level"):
            if not str(b.get(key) or "").strip():
                return _err("缺少必填字段：%s" % key)
        if b["level"] not in ("L1", "L2", "L3", "L4", "L5"):
            return _err("level 必须为 L1..L5")

        field_map = b.get("field_map_json", {})
        if isinstance(field_map, str):
            try:
                field_map = json.loads(field_map or "{}")
            except ValueError:
                return _err("field_map_json 不是合法 JSON")
        if not isinstance(field_map, dict):
            return _err("field_map_json 必须是 JSON 对象")
        # 只允许声明式映射，拒绝可执行内容；字段值仅支持字符串/对象/数组
        for key, spec in field_map.items():
            if str(key).startswith("_") or key in ("profile", "fields", "patterns", "version"):
                continue
            if not isinstance(spec, (str, dict, list)):
                return _err("field_map_json.%s 类型不支持" % key)

        now = _now()
        data = {
            "code": str(b["code"]).strip(),
            "name": str(b.get("name") or b["code"]).strip(),
            "base_url": str(b["base_url"]).strip(),
            "level": b["level"],
            "license_type": str(b.get("license_type") or "limited").strip(),
            "license_note": desensitize.redact_text(
                str(b.get("license_note") or "").strip())["text"],
            "robots_url": str(b.get("robots_url") or "").strip(),
            "interval_min": float(b.get("interval_min", 1.5) or 1.5),
            "interval_max": float(b.get("interval_max", 3.0) or 3.0),
            "daily_quota": int(b.get("daily_quota", 500) or 500),
            "field_map_json": json.dumps(field_map, ensure_ascii=False),
            "enabled": int(b.get("enabled", 1)),
            "created_at": now,
            "updated_at": now,
        }
        if data["license_type"] not in ("public", "limited", "forbidden"):
            return _err("license_type 必须是 public/limited/forbidden")
        if data["interval_max"] < data["interval_min"]:
            return _err("interval_max 不能小于 interval_min")

        # ---- 分页 / 增量 / 入口列表：只在显式传入时覆盖，避免旧表单抹掉已有配置 ----
        if "list_urls" in b or "list_urls_json" in b:
            raw = b.get("list_urls", b.get("list_urls_json"))
            if isinstance(raw, str):
                raw = [x.strip() for x in raw.replace("\n", ",").split(",") if x.strip()]
            if not isinstance(raw, list):
                return _err("list_urls 必须是 URL 数组或逗号分隔字符串")
            data["list_urls_json"] = json.dumps(
                [desensitize.redact_text(str(u))["text"] for u in raw],
                ensure_ascii=False)

        if "paging" in b or "paging_json" in b:
            raw = b.get("paging", b.get("paging_json"))
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw or "{}")
                except ValueError:
                    return _err("paging_json 不是合法 JSON")
            if not isinstance(raw, dict):
                return _err("paging_json 必须是 JSON 对象")
            kind = str(raw.get("kind") or "none").strip().lower()
            if kind not in ("none", "query", "path", "next", "auto"):
                return _err("paging.kind 只支持 none/query/path/next/auto")
            if kind in ("query", "path") and raw.get("url_template"):
                if "{page}" not in str(raw["url_template"]):
                    return _err("paging.url_template 必须含 {page} 占位符")
            try:
                mp = int(raw.get("max_pages") or 1)
            except (TypeError, ValueError):
                return _err("paging.max_pages 必须是整数")
            if mp < 1 or mp > 200:
                return _err("paging.max_pages 必须在 1..200（防止配置错误放大请求量）")
            data["paging_json"] = json.dumps(raw, ensure_ascii=False)

        if "incremental" in b or "incremental_json" in b:
            raw = b.get("incremental", b.get("incremental_json"))
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw or "{}")
                except ValueError:
                    return _err("incremental_json 不是合法 JSON")
            if not isinstance(raw, dict):
                return _err("incremental_json 必须是 JSON 对象")
            mode = str(raw.get("mode") or "skip_existing").strip().lower()
            if mode not in ("skip_existing", "recheck"):
                return _err("incremental.mode 只支持 skip_existing/recheck")
            data["incremental_json"] = json.dumps(raw, ensure_ascii=False)

        sid = repo.upsert_source(data)
        _audit("governance.source.upsert", target_type="crawl_source",
               target_id=sid, target_name=data["code"],
               detail={"operator": _operator(), "action": "upsert_source",
                       "base_url": data["base_url"],
                       "profile": field_map.get("profile", "adaptive"),
                       "paging": data.get("paging_json", ""),
                       "incremental": data.get("incremental_json", "")})
        return _ok({"source_id": sid, "code": data["code"]})

    @route("/intake/scan", methods=("POST",), perm="pattern.govern.collect")
    def intake_scan():
        from . import manual_intake
        b = _body()
        if not b.get("source_root"):
            return _err("缺少 source_root（本地素材目录）")
        result = manual_intake.scan(
            b["source_root"], b.get("ethnics"), b.get("limit"))
        return _ok({
            "root": result["root"],
            "candidate_count": len(result["candidates"]),
            "skipped_count": len(result["skipped"]),
            "skipped_reason_sample": result["skipped"][:5],
            "candidate_sample": result["candidates"][:10],
        })

    @route("/intake/apply", methods=("POST",), perm="pattern.govern.collect")
    def intake_apply():
        from . import manual_intake
        b = _body()
        if not b.get("source_root"):
            return _err("缺少 source_root（本地素材目录）")
        result = manual_intake.intake(
            b["source_root"], b.get("ethnics"), b.get("limit"),
            operator=_operator(), apply=True)
        _audit("governance.collect", target_type="manual_intake",
               target_name=str(b["source_root"]),
               detail={"operator": _operator(), "intaked": result["intaked"]})
        return _ok({"intaked": result["intaked"],
                    "skipped": result["skipped_count"],
                    "failed": result["failed"]})

    # ---------------- 统一素材库 ----------------
    @route("/assets/stats")
    def assets_stats():
        from . import asset_registry
        return _ok(asset_registry.stats())

    @route("/assets/list")
    def assets_list():
        from . import asset_registry
        formal = request.args.get("in_formal")
        rows = asset_registry.list_assets(
            ethnicity=request.args.get("ethnicity"),
            source_group=request.args.get("source_group"),
            in_formal=(None if formal is None else formal == "1"),
            kind=request.args.get("kind"),
            limit=min(200, request.args.get("limit", default=60, type=int) or 60),
            offset=max(0, request.args.get("offset", default=0, type=int) or 0))
        return _ok({"assets": rows, "ethnicities": asset_registry.ethnic_options()})

    @route("/assets/rescan", methods=("POST",), perm="pattern.govern.assets")
    def assets_rescan():
        from . import asset_registry
        b = _body()
        result = asset_registry.scan_and_index(
            hash_files=bool(b.get("hash_files", False)))
        _audit("governance.assets.rescan", target_type="asset_registry",
               detail={"operator": _operator(), "result": result})
        return _ok(result)

    # ---------------- 建库阶段：纹样基因库 ----------------
    # 数据模型在 db/gene_bank.py；这里只做「解析参数 → 调服务 → 组装响应」，
    # 不写任何业务判断（Controller 不含业务逻辑）。
    @route("/gene/stats")
    def gene_stats():
        from db import gene_bank
        return _ok(gene_bank.stats())

    @route("/gene/dictionaries")
    def gene_dictionaries():
        from db import gene_bank
        return _ok({
            "motifs": gene_bank.list_motifs(
                keyword=request.args.get("keyword", "")),
            "branches": gene_bank.list_branches(
                ethnicity=request.args.get("ethnicity", "")),
            "units": gene_bank.list_structure_units(
                motif_code=request.args.get("motif_code", "")),
            # 结构单元标准 v1 的封闭词表随接口下发，前端不自己抄一份：
            # 抄一份的结果就是后端改了、前端还按旧词表渲染。
            "standards": {
                "symmetry": list(gene_bank.SYMMETRY_VALUES),
                "symmetryLabels": dict(gene_bank.SYMMETRY_LABELS),
                "unitKinds": list(gene_bank.UNIT_KINDS),
                "unitKindLabels": dict(gene_bank.UNIT_KIND_LABELS),
                "unitCodePrefix": gene_bank.UNIT_CODE_PREFIX,
            },
        })

    @route("/gene/dictionaries", methods=("POST",), perm="pattern.govern.edit")
    def gene_dictionary_upsert():
        from db import gene_bank
        b = _body()
        kind = _s_kind(b.get("kind"), ("motif", "branch", "unit"))
        actor = _operator()
        if kind == "motif":
            row = gene_bank.upsert_motif(
                b.get("code"), b.get("name"), b.get("parent_code", ""),
                b.get("aliases", ()), b.get("note", ""), actor)
        elif kind == "branch":
            row = gene_bank.upsert_branch(
                b.get("code"), b.get("name"), b.get("ethnicity", ""),
                b.get("region", ""), b.get("note", ""), actor)
        else:
            row = gene_bank.upsert_structure_unit(
                b.get("code"), b.get("motif_code"), b.get("name"),
                b.get("definition"), b.get("symmetry", ""), b.get("geometry"),
                b.get("example_image", ""), b.get("status", "draft"), actor)
        _audit("governance.gene.dictionary", target_type=kind,
               target_id=str(row.get("code") or row.get("id") or ""),
               detail={"operator": actor, "kind": kind})
        return _ok(row)

    @route("/gene/pattern/<int:pid>")
    def gene_pattern_detail(pid):
        from db import gene_bank
        return _ok({
            "taxonomy": gene_bank.list_taxonomy(pattern_id=pid),
            "structure": gene_bank.list_structure(pattern_id=pid),
            "semantic": gene_bank.list_semantic(pattern_id=pid),
        })

    @route("/gene/annotate", methods=("POST",), perm="pattern.govern.edit")
    def gene_annotate():
        from db import gene_bank
        b = _body()
        kind = _s_kind(b.get("kind"), ("taxonomy", "structure", "semantic"))
        actor = _operator()
        if kind == "taxonomy":
            row = gene_bank.add_taxonomy(
                b.get("pattern_id"), b.get("craft"), b.get("motif_code"),
                b.get("branch_code"), b.get("source_type", "field"),
                b.get("source_ref", ""), b.get("confidence", 1.0),
                b.get("status", "draft"), actor, b.get("note", ""))
        elif kind == "structure":
            row = gene_bank.add_structure(
                b.get("pattern_id"), b.get("unit_code"), b.get("unit_no", 0),
                b.get("position"), b.get("params"), actor,
                b.get("status", "draft"), b.get("note", ""))
        else:
            row = gene_bank.add_semantic(
                b.get("pattern_id"), b.get("source_type"), b.get("statement"),
                b.get("source_ref", ""), b.get("citation", ""),
                b.get("speaker_code", ""), b.get("confidence", 1.0),
                b.get("status", "draft"), b.get("reviewer", ""))
        _audit("governance.gene.annotate", target_type=kind,
               target_id=str(row.get("id") or ""),
               detail={"operator": actor, "kind": kind,
                       "pattern_id": b.get("pattern_id")})
        return _ok(row)

    @route("/gene/graph/rebuild", methods=("POST",), perm="pattern.govern.edit")
    def gene_graph_rebuild():
        from db import gene_bank
        result = gene_bank.rebuild_graph()
        _audit("governance.gene.graph_rebuild", target_type="knowledge_edge",
               detail={"operator": _operator(), "result": result})
        return _ok(result)

    @route("/gene/graph")
    def gene_graph():
        from db import gene_bank
        return _ok(gene_bank.export_graph(
            limit=min(2000, request.args.get("limit", default=500, type=int) or 500)))

    return app
