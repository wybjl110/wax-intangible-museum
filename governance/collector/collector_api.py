# -*- coding: utf-8 -*-
"""
合规采集器对外门面（CollectorAPI）
============================================================
本模块是**采集能力的唯一对外入口**。业务层（管理端 API、未来的定时任务/CLI）
只允许依赖这里，不直接碰 `collector.py` 的内部细节，更不允许自己写 `requests.get`。

★ 为什么要包一层
    1. **契约稳定**：对外 13 个方法，返回结构固定；内部换实现（换 HTTP 库、
       换解析器、加代理池——红线内不换 UA/IP）不影响调用方。
       源站与配额：`sources` / `quotas` / `metrics` / `preflight` / `ensure_robots`
       采集与任务：`collect` / `collect_batch` / `resume` / `tasks` / `task`
       在线发现：`discover_sitemaps` / `discover_lists` / `discover_next`
    2. **约束不可绕过**：出站请求只能经 `transport`（默认内置 fetch_html，
       自带 robots → 限速 → 熔断 → 配额四级闸门）。调用方无法传自定义 headers、
       UA、Cookie，也就无法"顺手"绕开合规约束。
    3. **预检前置**：`preflight()` 把"能不能采、为什么不能采"一次性算清楚，
       避免调用方各写一套判断，也避免跑到一半才发现配额用尽。
    4. **脱敏不外泄**：所有返回值与错误文案都过一遍 `desensitize`，
       审计与前端都拿不到 PII 原文。
    5. **可测**：`transport` 可注入，自检脚本用它替换成本地模拟站点，
       不需要为了测试去关闭任何合规开关。

★ 红线（不因封装而放宽）
    · robots 先取先存；Disallow 即禁源站
    · 真实 UA、不轮换、不伪装、不带 Cookie/登录态
    · 单站串行 + 分级限速（只放大间隔，不低于 interval_min）
    · 单站日配额 + 全局日配额（默认 4200）双上限
    · 连续 403/429 熔断 24h，期间不做任何绕过尝试
    · 快照 90 天留存；采集数据入库前脱敏

★ 术语
    对外统一称「合规采集」/「采集器」，不叫"爬虫对抗"；
    403/429 的处理原则是**退避与停止**，不是"伪装"。
"""
import json

from .. import repo
from . import collector, desensitize, discovery, robots, state
from ..errors import GovernanceError, NotFoundError, ValidationError

# 可采集状态：只有这两种任务状态允许续采（与 collector 保持一致）
RESUMABLE_STATUSES = collector.PAUSE_STATUSES


class CollectorAPI:
    """采集门面。默认无状态，可安全地在多处复用（内部限速状态在 collector 里按源站维护）。"""

    def __init__(self, transport=None):
        # transport 签名：(url, source) -> {status, html, throttled, cooldown, skip, error, ...}
        #   throttled = 站点明确拒绝（403/429）且已重试到位；cooldown = Retry-After 冷却期，
        #   我们主动没发请求（不是失败，调用方应暂停并保留游标，而不是熔断）。
        self._transport = transport

    # ---------------- 只读：源站与配额 ----------------
    def sources(self, only_enabled=False):
        """列出源站（已脱敏：license_note 入库时已处理）。"""
        return repo.list_sources(only_enabled=only_enabled)

    def quotas(self):
        """配额与限速视图：全局 + 分源（含 robots 状态），供看板直接渲染。"""
        from .. import config as gov_config
        from datetime import datetime

        today = datetime.now().replace(hour=0, minute=0, second=0,
                                       microsecond=0).isoformat(timespec="seconds")
        global_used = repo.count_requests_since(None, today)
        limit_global = gov_config.GLOBAL_DAILY_QUOTA
        items = []
        for s in repo.list_sources():
            used = repo.count_requests_since(s["source_id"], today)
            limit = collector.quota_limit(s)
            reason = s.get("disabled_reason") or ""
            items.append({
                "code": s["code"], "name": s.get("name") or "",
                "level": s.get("level"), "enabled": s.get("enabled"),
                "used": used, "limit": limit,
                "percent": round(used * 100.0 / limit, 1) if limit else 0.0,
                "circuit": reason.startswith("circuit:"),
                "disabled_reason": reason,
                "robots_allowed": s.get("robots_allowed"),
                "robots_status": s.get("robots_status"),
                "robots_found": bool(s.get("robots_snapshot")),
                "robots_checked_at": s.get("robots_checked_at") or "",
            })
        return {
            "global": {"used": global_used, "limit": limit_global,
                       "percent": round(global_used * 100.0 / limit_global, 1)
                       if limit_global else 0.0},
            "sources": items,
            "policies": {
                "read_timeout": gov_config.READ_TIMEOUT,
                "connect_timeout": gov_config.CONNECT_TIMEOUT,
                "max_retries": gov_config.MAX_RETRIES,
                "circuit_fail_threshold": gov_config.CIRCUIT_FAIL_THRESHOLD,
                "circuit_pause_seconds": gov_config.CIRCUIT_PAUSE_SECONDS,
                "snapshot_retention_days": gov_config.SNAPSHOT_RETENTION_DAYS,
            },
        }

    # ---------------- 度量：谁在产出、谁在空转 ----------------
    def metrics(self, window=60, days=7):
        """采集度量视图：按源的产出/失败/字段缺口 + 全局核验水位。

        ★ 只报算得出来的数字：没有样本的源 `sample=0`、`parseRate=null`，
          不给 0 分也不给假分数 —— 「没有数据」和「数据很差」必须能区分。
        ★ 不新建表：全部从 crawl_item / crawl_task / review_queue 现算，
          口径与 `health.source_report` 共用（字段缺口与改版告警不重复实现）。
        """
        from datetime import datetime, timedelta
        from .. import config as gov_config
        from . import health
        from .. import models

        try:
            window = max(1, min(int(window), 500))
        except (TypeError, ValueError):
            window = 60
        try:
            days = max(1, min(int(days), 90))
        except (TypeError, ValueError):
            days = 7

        now = datetime.now()
        today = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
        since = (now - timedelta(days=days)).replace(microsecond=0).isoformat(timespec="seconds")

        requests_today = repo.count_requests_since(None, today)
        limit_global = gov_config.GLOBAL_DAILY_QUOTA

        # ---- 漏斗：从采集区状态直接数，别用 limit 截断 ----
        funnel = {}
        for row in repo.q("SELECT status, COUNT(*) AS n FROM crawl_item GROUP BY status"):
            funnel[str(row.get("status") or "unknown")] = int(row.get("n") or 0)
        # ★ rule_rejected 必须算「解析成功」：这类条目是**抓下来并解析出内容之后**
        #   才被规则层拒掉的，采集本身没失败。漏掉它会让一个健康源站
        #   在 metrics 里显示 parsed=0 / successRate=0，看着像「一条都采不到」，
        #   实际是「采到了、审核没过」——两个问题的处置方式完全不同。
        parsed_statuses = (models.STATUS["PARSED"], models.STATUS["RULE_CHECKED"],
                           models.STATUS["AI_SCORED"], models.STATUS["AUTO_PASSED"],
                           models.STATUS["MANUAL_REQUIRED"], models.STATUS["HUMAN_APPROVED"],
                           models.STATUS["HUMAN_REJECTED"], models.STATUS["ARCHIVED"],
                           models.STATUS["RULE_REJECTED"])
        pending_review = int(funnel.get(models.STATUS["MANUAL_REQUIRED"], 0))
        archived = int(funnel.get(models.STATUS["ARCHIVED"], 0))

        # ---- 按源的近 days 天产出 ----
        rows = repo.q(
            "SELECT source_id, COUNT(*) AS n, MAX(collected_at) AS last_at, "
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed, "
            "SUM(CASE WHEN status IN (%s) THEN 1 ELSE 0 END) AS parsed "
            "FROM crawl_item WHERE collected_at>=? GROUP BY source_id"
            % ",".join("?" * len(parsed_statuses)),
            tuple(parsed_statuses) + (since,))
        by_source = {int(r["source_id"]): r for r in rows}

        items = []
        needs_attention = []
        idle = []
        overall = {}     # 字段缺口汇总：一次遍历同时累加，别重复扫库
        for s in repo.list_sources():
            sid = int(s["source_id"])
            row = by_source.get(sid) or {}
            total = int(row.get("n") or 0)
            failed = int(row.get("failed") or 0)
            parsed = int(row.get("parsed") or 0)
            report = health.source_report(s, window=window)
            fields = report.get("fields") or {}
            sample = int(report.get("sample") or 0)
            for f, v in fields.items():
                slot = overall.setdefault(f, {"filled": 0, "sample": 0})
                slot["filled"] += int(v.get("filled") or 0)
                slot["sample"] += sample
            # 字段缺口只报关键字段，按缺失率降序取前 3
            gaps = sorted(
                [{"field": f, "emptyRate": fields[f]["emptyRate"],
                  "filled": fields[f]["filled"]}
                 for f in health.KEY_FIELDS
                 if f in fields and fields[f]["filled"] < sample],
                key=lambda x: -x["emptyRate"])[:3]
            errors = [a for a in (report.get("alerts") or [])
                      if a.get("level") == "critical"]
            entry = {
                "code": s["code"], "name": s.get("name") or "",
                "enabled": int(s.get("enabled") or 0),
                "level": s.get("level"),
                "items": total, "parsed": parsed, "failed": failed,
                "successRate": round(parsed * 100.0 / total, 1) if total else None,
                "itemsPerDay": round(parsed * 1.0 / days, 2),
                "lastCollectedAt": (row.get("last_at") or ""),
                "sample": sample,
                "parseRate": report.get("parseRate"),
                "fieldGaps": gaps,
                "failReasons": (report.get("failReasons") or [])[:3],
                "criticalAlerts": [a.get("msg") for a in errors],
                "state": ("blocked" if not int(s.get("enabled") or 0) else
                          "idle" if not total else
                          "attention" if errors else "ok"),
            }
            items.append(entry)
            if entry["state"] == "attention":
                needs_attention.append(s["code"])
            elif entry["state"] == "idle":
                idle.append(s["code"])

        # ---- 全局字段缺口（分母是各源样本之和，不混口径）----
        gaps_overall = []
        for f, v in overall.items():
            if v["sample"] <= 0:
                continue
            gaps_overall.append({
                "field": f,
                "emptyRate": round((v["sample"] - v["filled"]) * 100.0 / v["sample"], 1),
            })
        gaps_overall.sort(key=lambda x: -x["emptyRate"])

        return {
            "generatedAt": models.now(),
            "window": {"items": window, "days": days},
            "global": {
                "quota": {"used": requests_today, "limit": limit_global,
                          "percent": round(requests_today * 100.0 / limit_global, 1)
                          if limit_global else 0.0},
                "sources": {"total": len(items),
                            "enabled": sum(1 for i in items if i["enabled"]),
                            "producing": sum(1 for i in items if i["parsed"] > 0),
                            "idle": len(idle),
                            "attention": len(needs_attention)},
                "funnel": {"parsed": sum(funnel.get(st, 0) for st in parsed_statuses),
                           "pendingReview": pending_review,
                           "archived": archived,
                           "failed": int(funnel.get(models.STATUS["FAILED"], 0)),
                           "byStatus": funnel},
                "stateBackend": state.describe(),
            },
            "sources": items,
            "fieldGaps": gaps_overall[:8],
            "summary": {"needsAttention": needs_attention, "idle": idle,
                        "hint": "idle = 近 %d 天没有任何产出；"
                                "attention = 有 critical 告警" % days},
        }

    # ---------------- 预检：能不能采，为什么不能采 ----------------
    def preflight(self, source_code):
        """采集前体检，**不抛异常**：返回 ok + blockers/warnings，供 UI 直接展示。

        检查项：源站存在、是否启用/熔断、robots 是否核查与是否过期、
                全局与单站配额、分页与增量配置自洽性。
        """
        source = repo.get_source(code=source_code)
        if not source:
            raise NotFoundError("源站不存在：%s" % source_code)

        blockers, warnings = [], []
        # 1) 启用/熔断
        reason = source.get("disabled_reason") or ""
        if int(source.get("enabled") or 0) == 0:
            if reason.startswith("circuit:"):
                blockers.append("源站处于熔断期，暂停至 %s（不换 IP/UA 绕过）"
                                % reason.split("circuit:", 1)[1])
            else:
                blockers.append("源站已禁用：%s" % (reason or "未说明原因"))
        # 2) robots
        robots_status = int(source.get("robots_status") or 0)
        checked_at = source.get("robots_checked_at") or ""
        if not checked_at:
            warnings.append("尚未核查 robots.txt，首次采集会自动核查并留痕")
        elif robots_status and robots_status >= 400:
            warnings.append("robots.txt 返回 HTTP %d（未找到），按保守允许处理但需留痕说明"
                            % robots_status)
        # 3) 配额
        try:
            quota = collector.check_global_quota()
        except GovernanceError as exc:
            quota = None
            blockers.append(exc.msg)
        try:
            src_quota = collector.check_source_quota(source)
        except GovernanceError as exc:
            src_quota = None
            blockers.append(exc.msg)
        # 4) 配置自洽
        paging = collector.paging_config(source)
        inc = collector.incremental_config(source)
        if paging["kind"] == "next" and not paging["next_selector"]:
            blockers.append("分页方式为 next 但未配置 next_selector，会只抓入口页")
        if paging["kind"] in ("query", "path") and paging["max_pages"] > 1:
            warnings.append("分页 %s 会预生成 %d 个页码 URL；站点无该规律时会产生 404（已计入 page_miss）"
                            % (paging["kind"], paging["max_pages"]))
        if inc["since_param"] and not inc["since_value"]:
            warnings.append("配置了增量参数 %s 但无水位值，本轮不会附加该参数"
                            % inc["since_param"])

        watermark = collector.source_watermark(source)
        return {
            "ok": not blockers,
            "source": source.get("code"),
            "name": source.get("name") or "",
            "level": source.get("level"),
            "license_type": source.get("license_type"),
            "blockers": blockers,
            "warnings": warnings,
            "quota": {"global": quota, "source": src_quota},
            "robots": {"status": robots_status,
                       "found": bool(source.get("robots_snapshot")),
                       "allowed": source.get("robots_allowed"),
                       "checked_at": checked_at},
            "paging": paging,
            "incremental": inc,
            "watermark": watermark,
        }

    def ensure_robots(self, source_code):
        """核查并留存 robots.txt（24h 内不重复取）。返回核查结论。"""
        source = repo.get_source(code=source_code)
        if not source:
            raise NotFoundError("源站不存在：%s" % source_code)
        return collector.check_and_store_robots(dict(source))

    # ---------------- 写：采集 ----------------
    def collect(self, source_code, urls=None, sample_file=None, operator="system",
                item_limit=20, max_pages=None, incremental=None):
        """单源采集。返回内部结果 + 统一 summary。"""
        raw = collector.run_collection(
            source_code, urls=urls, sample_file=sample_file, operator=operator,
            item_limit=item_limit, max_pages=max_pages, incremental=incremental,
            transport=self._transport)
        return self._with_summary(raw)

    def collect_batch(self, source_codes, item_limit=None, max_pages=None,
                      incremental=None, operator="system", sample_file=None,
                      urls=None):
        """多源批量采集：顺序逐源，单源失败只跳过。"""
        raw = collector.run_batch(
            source_codes, item_limit=item_limit, max_pages=max_pages,
            incremental=incremental, operator=operator, sample_file=sample_file,
            urls=urls, transport=self._transport)
        return self._with_summary(raw)

    def resume(self, task_id, operator="system"):
        """断点续采：按任务游标继续，不重采已完成 URL。"""
        raw = collector.resume_task(task_id, operator=operator,
                                    transport=self._transport)
        return self._with_summary(raw)

    # ---------------- 只读：任务 ----------------
    def tasks(self, limit=20, batch_group=None):
        """任务列表 + 进度；不回传游标全文（可能含大量 URL）。"""
        rows = repo.list_tasks(limit=min(int(limit or 20), 100),
                               batch_group=batch_group or None)
        out = []
        for t in rows:
            item = dict(t)
            progress = collector.task_progress(t)
            progress["resumable"] = bool(
                progress.get("resumable")
                and str(item.get("status")) in RESUMABLE_STATUSES)
            item["progress"] = progress
            cur = item.pop("cursor_json", "") or ""
            item["cursor_size"] = len(cur)
            out.append(item)
        return out

    def task(self, task_id):
        task = repo.get_task(task_id)
        if not task:
            raise NotFoundError("任务不存在：%s" % task_id)
        return task

    # ---------------- 运维：孤儿任务回收 ----------------
    def orphan_tasks(self):
        """列出源站已删除、仍挂在可续采状态的僵尸任务（只读）。"""
        return collector.find_orphan_tasks()

    def reconcile_orphans(self, apply=False, operator="system"):
        """回收僵尸任务；默认只预览，apply=True 才置 failed。"""
        return collector.reconcile_orphan_tasks(apply=apply, operator=operator)

    # ---------------- 智能发现：只出候选，不自动扩大采集范围 ----------------
    def discover_sitemaps(self, source_code, max_urls=200, max_index=5):
        """读站点 sitemap 拿候选 URL（最合规的发现方式）。

        ★ 只读不抓：返回的是"候选清单"，要不要采由人写进 `list_urls_json`。
        ★ sitemap 的取页同样过 url_guard / robots / 限速 / 跨站守卫，
          不能因为"只是个 xml"就绕过约束。
        """
        source = self._require_web_source(source_code)
        blocked = self._disabled_reason(source)
        if blocked:
            return {"ok": False, "source": source_code, "blocked": blocked,
                    "urls": [], "sources": [], "notes": []}
        source = self._refresh_robots_snapshot(source)
        policy = robots.RobotsPolicy.parse(
            source.get("robots_snapshot") or "", int(source.get("robots_status") or 200),
            source.get("robots_url") or "")

        def take(u):
            page = self._preview_page(source, u)
            if not page["ok"]:
                return "", page["blocked"] or page["error"] or "取页失败"
            return page["html"], ""

        res = discovery.sitemap_candidates(dict(source), policy, max_index=max_index,
                                           max_urls=max_urls, fetcher=take)
        in_scope, out_scope = [], []
        for u in res["urls"]:
            ok, _why = collector.url_guard(source, u)
            (in_scope if ok else out_scope).append(u)
        return {
            "ok": True, "source": source_code,
            "urls": in_scope, "outOfScope": out_scope[:20],
            "outOfScopeCount": len(out_scope),
            "sitemaps": res["sources"], "notes": res["notes"],
            "truncated": res["truncated"],
            "robotsSitemaps": list(policy.sitemaps or []),
            "hint": "确认后把要采的 URL 写进源站「列表入口」，采集任务才会使用",
        }

    def discover_lists(self, source_code, url=None, limit=10, min_cluster=3):
        """从一个页面聚类「像列表页」的栏目候选（给运维一份待确认清单）。"""
        source = self._require_web_source(source_code)
        blocked = self._disabled_reason(source)
        if blocked:
            return {"ok": False, "source": source_code, "blocked": blocked,
                    "candidates": []}
        entry = (url or source.get("base_url") or "").strip()
        page = self._preview_page(source, entry)
        if not page["ok"]:
            return {"ok": False, "source": source_code, "entry": entry,
                    "blocked": page["blocked"], "error": page["error"],
                    "candidates": []}
        cands = discovery.list_candidates(page["html"], base_url=entry,
                                          current_url=page["final_url"] or entry,
                                          limit=limit, min_cluster=min_cluster)
        for c in cands:
            c["inScope"] = collector.url_guard(source, c["url"])[0]
        return {"ok": True, "source": source_code, "entry": entry,
                "finalUrl": page["final_url"], "candidates": cands,
                "summary": discovery.summarize(cands),
                "hint": "候选只是线索；写进「列表入口」并经 robots 核查后才会采集"}

    def discover_next(self, source_code, url=None):
        """预览 auto 分页在某一页会怎么走（调 auto 模式时用它定位断点）。"""
        source = self._require_web_source(source_code)
        blocked = self._disabled_reason(source)
        if blocked:
            return {"ok": False, "source": source_code, "blocked": blocked}
        entry = (url or source.get("base_url") or "").strip()
        page = self._preview_page(source, entry)
        if not page["ok"]:
            return {"ok": False, "source": source_code, "entry": entry,
                    "blocked": page["blocked"], "error": page["error"]}
        nxt = discovery.next_page(page["html"], base_url=entry,
                                  current_url=page["final_url"] or entry)
        if nxt:
            nxt["inScope"] = collector.url_guard(source, nxt["url"])[0]
            nxt["robotsAllowed"] = collector.robots_allows(source, nxt["url"])[0]
        return {"ok": True, "source": source_code, "entry": entry,
                "finalUrl": page["final_url"], "next": nxt or {},
                "found": bool(nxt)}

    # ---------------- 内部：预览取页（同一套闸门，不落库不占配额） ----------------
    def _require_source(self, source_code):
        source = repo.get_source(code=source_code)
        if not source:
            raise NotFoundError("源站不存在：%s" % source_code)
        return dict(source)

    def _require_web_source(self, source_code):
        """在线发现只对 http/https 源站有意义；本地人工导入源站直接说清楚。"""
        source = self._require_source(source_code)
        base = (source.get("base_url") or "").strip()
        if not base.lower().startswith(("http://", "https://")):
            raise ValidationError(
                "源站「%s」的 base_url 不是 http/https（%s），无法做在线发现；"
                "人工导入类源站请直接走上传/补录" % (source_code, base or "空"))
        return source

    def _disabled_reason(self, source):
        """停用/熔断时返回原因；预览阶段同样**不允许**越线取页。"""
        reason = source.get("disabled_reason") or ""
        if int(source.get("enabled") or 0) == 0:
            if reason.startswith("circuit:"):
                return "源站处于熔断期，暂停至 %s（不换 IP/UA 绕过）" % reason.split("circuit:", 1)[1]
            return "源站已禁用：%s" % (reason or "未说明原因")
        return ""

    def _refresh_robots_snapshot(self, source):
        """robots 快照缺失时补取一次（24h 内有缓存，不会反复打站点）。"""
        if source.get("robots_snapshot"):
            return source
        try:
            collector.check_and_store_robots(dict(source))
        except GovernanceError:
            return source
        return dict(repo.get_source(code=source["code"]) or source)

    def _preview_page(self, source, url, transport=None):
        """预览场景取一页：url_guard → robots → 限速 → 抓取。

        ★ 与正式采集共用闸门，但**不写 crawl_item / 不存快照 / 不占日配额**，
          所以随便点几次预览不会把配额刷没，也不会污染条目统计。
        """
        ok, why = collector.url_guard(source, url)
        if not ok:
            return {"ok": False, "url": url, "blocked": "url_guard:%s" % why,
                    "html": "", "status": 0, "error": "", "final_url": ""}
        allowed, rwhy = collector.robots_allows(source, url)
        if not allowed:
            return {"ok": False, "url": url, "blocked": "robots_disallow",
                    "html": "", "status": 0, "error": "", "final_url": ""}
        collector.respect_rate_limit(source)
        fetch = transport or self._transport or collector.fetch_html
        res = fetch(url, source) or {}
        status = int(res.get("status") or 0)
        html = res.get("html") or ""
        blocked = ""
        if res.get("cross_host"):
            blocked = "cross_host:%s" % (res.get("final_url") or "")
        if not html and not blocked:
            return {"ok": False, "url": url, "html": "",
                    "blocked": "", "status": status,
                    "error": res.get("error") or res.get("reason") or ("HTTP %d" % status),
                    "final_url": res.get("final_url") or ""}
        return {"ok": not blocked, "url": url, "html": html, "blocked": blocked,
                "status": status, "error": res.get("error") or "",
                "final_url": res.get("final_url") or url}

    # ---------------- 内部：统一摘要 ----------------
    def _with_summary(self, raw):
        """给采集结果挂一个稳定摘要；原字段全部保留，保证已有前端不回归。

        summary 的键是契约：改这里就要同步改文档与调用方。
        """
        if not isinstance(raw, dict):
            return raw
        out = dict(raw)
        is_batch = "results" in raw

        if is_batch:
            total = raw.get("total") or {}
            out["summary"] = {
                "kind": "batch",
                "batch_group": raw.get("batch_group") or "",
                "sources_ok": total.get("sources_ok", 0),
                "sources_skipped": total.get("sources_skipped", 0),
                "fetched": total.get("fetched", 0),
                "parsed": total.get("parsed", 0),
                "failed": total.get("failed", 0),
                "paused": any(bool(r.get("paused")) for r in raw.get("results") or []),
                "skipped": [{"source": s.get("source"),
                             "reason": desensitize.redact_text(str(s.get("reason") or ""))["text"]}
                            for s in raw.get("skipped") or []],
            }
        else:
            counts = {
                "fetched": int(raw.get("fetched") or 0),
                "parsed": int(raw.get("parsed") or 0),
                "failed": int(raw.get("failed") or 0),
                "unchanged": int(raw.get("unchanged") or 0),
                "skipped_existing": int(raw.get("skipped_existing") or 0),
                "page_miss": int(raw.get("page_miss") or 0),
            }
            plan_total = int(raw.get("plan_size") or 0)
            done = int(raw.get("next_index") or 0)
            out["summary"] = {
                "kind": "single",
                "task_id": raw.get("task_id"),
                "source": raw.get("source"),
                "mode": raw.get("mode"),
                "status": raw.get("status"),
                "paused": bool(raw.get("paused")),
                "reason": desensitize.redact_text(str(raw.get("reason") or ""))["text"],
                "counts": counts,
                "progress": {"plan_total": plan_total, "next_index": done,
                             "percent": round(done * 100.0 / plan_total, 1)
                             if plan_total else 0.0},
                "incremental": raw.get("incremental"),
                "paging": raw.get("paging"),
                "resumed_from": raw.get("resumed_from") or 0,
            }
        return out


# 进程内默认门面：业务层统一 `from governance.collector import api`
api = CollectorAPI()

__all__ = ["CollectorAPI", "api", "RESUMABLE_STATUSES"]
