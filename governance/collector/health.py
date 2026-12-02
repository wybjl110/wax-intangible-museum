# -*- coding: utf-8 -*-
"""
采集健康度 / 站点改版感知
============================================================
解决的问题：站点改版后，采集器**不会报错**——它照样 200、照样入库，
只是正文变空、字段错位。等人工在后台翻记录才发现，往往已经攒了几百条垃圾。

本模块只做只读统计，从已落库的 `crawl_item.normalized_json` 里读三样东西：
  1. `parser.missing`       —— 关键字段没解析出来的条数
  2. `parser.strategies`     —— 每个字段是「显式选择器」取到的，还是「自适应兜底」取到的
  3. `parser.dynamic_shell`  —— 是不是动态壳页（正文靠 JS 渲染，静态抓不到）

由此给出可执行的告警，而不是一个模糊的「健康分」：

  selector_dead   显式选择器配置了却一次都没命中 → 站点标题/正文结构变了
  field_missing   关键字段缺失率过高            → 解析规则该修了
  adaptive_only   全部靠自适应兜底              → 选择器已完全失效，只是兜底掩盖了问题
  parse_rate_low  parsed / (parsed+failed) 过低 → 不是改版就是被限流，先看失败原因分布
  dynamic_shell   动态壳页占比过高              → 静态抓不到，改采集方式或转人工
  quality_drop    窗口后半比前半明显变差        → 改版大概率就发生在最近

★ 边界：只出结论与建议，**不自动改选择器**。选择器是人工确认过的契约，
  自动改写会造成「解析看着正常、字段其实全错」的静默污染。
"""
import json
import re

from .. import repo

# 必备字段：缺任意一个，这条记录基本无法进正式区
KEY_FIELDS = ("name", "ethnicity", "region")
# 参考字段：缺失只影响质量，不影响入库
SOFT_FIELDS = ("description", "craft", "meaning", "features", "image")

LEVEL_CRITICAL, LEVEL_WARN, LEVEL_INFO = "critical", "warn", "info"

_SELECTOR_PREFIX = "selector:"


# ============================================================
# 基础读取
# ============================================================
def _load(text, default):
    try:
        val = json.loads(text or "")
    except (ValueError, TypeError):
        return default
    return val if isinstance(val, type(default)) else default


def _filled(value):
    return bool(str(value or "").strip())


def _fields_spec(source):
    """显式配置的字段（老版 {字段: 选择器} 与新版 {profile, fields:{}} 都认）。"""
    fm = _load(source.get("field_map_json"), {})
    raw = fm.get("fields")
    if isinstance(raw, dict):
        return raw
    return {k: v for k, v in fm.items()
            if not str(k).startswith("_") and k not in ("profile", "fields")}


_REASON_SPLIT = re.compile(r"[：:]")


def _reason_key(reason):
    """失败原因归一：`cross_host:evil.com` → `cross_host`，便于分组统计。

    `http_4xx_403` 这类没有冒号的原样保留——4xx 的具体码是判断
    「改版」还是「被限流」的关键，不能抹平。
    """
    text = str(reason or "").strip()
    if not text:
        return "(未标注)"
    return _REASON_SPLIT.split(text, 1)[0].strip() or "(未标注)"


def _recent_items(source_id, window):
    rows = repo.q(
        "SELECT item_id, status, fail_reason, normalized_json, collected_at "
        "FROM crawl_item WHERE source_id=? ORDER BY item_id DESC LIMIT ?",
        (source_id, int(window)))
    return list(reversed(rows or []))       # 时间正序，便于对半比较趋势


# ============================================================
# 单源报告
# ============================================================
def source_report(source, window=60):
    """算一个源站最近 window 条的健康度，返回报告 dict（不抛异常）。"""
    code = source.get("code") or ""
    rows = _recent_items(source.get("source_id"), window)
    spec = _fields_spec(source)

    parsed, failed, other = [], 0, 0
    fail_reasons = {}
    for r in rows:
        st = str(r.get("status") or "")
        if st == "failed":
            failed += 1
            rk = _reason_key(r.get("fail_reason"))
            fail_reasons[rk] = fail_reasons.get(rk, 0) + 1
        elif st == "parsed" or (r.get("normalized_json") or "").strip():
            parsed.append(r)
        else:
            other += 1

    # 失败原因 Top 5：改版与限流的区分全靠这个分布
    top_fail = sorted(fail_reasons.items(), key=lambda kv: -kv[1])[:5]
    fail_dist = [{"reason": k, "count": v} for k, v in top_fail]

    alerts = []
    total = len(parsed)
    if not total:
        alerts.append({
            "level": LEVEL_INFO, "code": "no_sample",
            "msg": "还没有已解析样本，无法判断站点结构是否变化；先跑一次小量采集",
        })
        return {
            "source": code, "ok": True, "window": window,
            "sample": 0, "parsed": 0, "failed": failed, "other": other,
            "parseRate": 0.0, "fields": {}, "alerts": alerts,
            "failReasons": fail_dist,
            "suggest": "先采集 10~20 条再来看健康度",
        }

    # ---- 逐条拆 parser 元数据 ----
    hits = {f: 0 for f in KEY_FIELDS + SOFT_FIELDS}
    explicit_hits = {f: 0 for f in KEY_FIELDS + SOFT_FIELDS}
    missing_cnt = {f: 0 for f in KEY_FIELDS}
    shell_cnt = 0
    meta_cnt = 0                 # 带 parser.strategies 的条目数
    per_item_missing = []        # 每条缺失的关键字段数，用于趋势对比

    for r in parsed:
        norm = _load(r.get("normalized_json"), {})
        meta = norm.get("parser") if isinstance(norm.get("parser"), dict) else {}
        strategies = meta.get("strategies") if isinstance(meta.get("strategies"), dict) else {}
        if strategies:
            meta_cnt += 1
        if meta.get("dynamic_shell"):
            shell_cnt += 1
        miss_here = 0
        for f in KEY_FIELDS + SOFT_FIELDS:
            if _filled(norm.get(f)):
                hits[f] += 1
                if str(strategies.get(f) or "").startswith(_SELECTOR_PREFIX):
                    explicit_hits[f] += 1
        for f in KEY_FIELDS:
            # 以「内容是否为空」为准，不用 parser.missing：
            # 那个字段可能来自不同版本的解析器，口径不统一反而会误判。
            if not _filled(norm.get(f)):
                missing_cnt[f] += 1
                miss_here += 1
        per_item_missing.append(miss_here)

    fields = {}
    for f in KEY_FIELDS + SOFT_FIELDS:
        fields[f] = {
            "filled": hits[f], "empty": total - hits[f],
            "emptyRate": round((total - hits[f]) * 100.0 / total, 1),
            "explicitHits": explicit_hits[f],
        }

    # ---- 告警 1：关键字段缺失 ----
    for f in KEY_FIELDS:
        rate = (total - hits[f]) * 1.0 / total
        if rate >= 0.5:
            alerts.append({
                "level": LEVEL_CRITICAL, "code": "field_missing", "field": f,
                "msg": "关键字段「%s」缺失 %d/%d（%.0f%%），解析规则大概率已对不上现页面"
                       % (f, total - hits[f], total, rate * 100),
            })
        elif rate >= 0.25:
            alerts.append({
                "level": LEVEL_WARN, "code": "field_missing", "field": f,
                "msg": "关键字段「%s」缺失 %.0f%%，建议抽查最近几条的原文快照"
                       % (f, rate * 100),
            })

    # ---- 告警 2：显式选择器整体/单字段失效（改版最典型的信号）----
    configured = [f for f in spec if f in fields]
    dead = [f for f in configured if fields[f]["filled"] and not fields[f]["explicitHits"]]
    if configured and meta_cnt == 0:
        # ★ 没有解析元数据（内置样本、旧版数据）时**不能**判选择器失效：
        #   strategies 缺省会让 explicitHits 恒为 0，必然误报 critical。
        #   误报比不报更糟——运维会从此不再相信这套告警。
        alerts.append({
            "level": LEVEL_INFO, "code": "no_parser_meta",
            "msg": "这批记录没有解析元数据（多为内置样本或旧版数据），"
                   "无法判断选择器是否失效；跑一次真实采集后再看",
        })
    elif configured and not any(fields[f]["explicitHits"] for f in configured):
        alerts.append({
            "level": LEVEL_CRITICAL, "code": "adaptive_only",
            "msg": "配置的 %d 个选择器一次都没命中，内容全靠自适应兜底——"
                   "说明页面结构已变，选择器需要重新确认" % len(configured),
        })
    elif dead:
        alerts.append({
            "level": LEVEL_CRITICAL, "code": "selector_dead",
            "fields": dead,
            "msg": "字段 %s 有内容但不是选择器取到的，选择器可能已失效"
                   % "、".join(dead),
        })

    # ---- 告警 3：整体成功率 ----
    tried = total + failed
    parse_rate = round(total * 100.0 / tried, 1) if tried else 0.0
    if tried >= 10 and parse_rate < 60:
        alerts.append({
            "level": LEVEL_WARN, "code": "parse_rate_low",
            "msg": "解析成功率 %.0f%%（%d 成功 / %d 失败），先看失败原因分布："
                   "若集中在某类页面是改版，若集中在 403/429 是被限流"
                   % (parse_rate, total, failed),
        })

    # ---- 告警 4：动态壳页 ----
    if shell_cnt * 1.0 / total >= 0.5:
        alerts.append({
            "level": LEVEL_WARN, "code": "dynamic_shell",
            "msg": "%d/%d 条是动态壳页（正文靠 JS 渲染），静态抓取拿不到正文；"
                   "这类站点应转人工或换合规采集方式" % (shell_cnt, total),
        })

    # ---- 告警 5：趋势下滑（窗口对半比较）----
    half = len(per_item_missing) // 2
    if half >= 5:
        early = sum(per_item_missing[:half]) / float(half)
        late = sum(per_item_missing[half:]) / float(len(per_item_missing) - half)
        if late - early >= 1.0:
            alerts.append({
                "level": LEVEL_WARN, "code": "quality_drop",
                "msg": "后半段的关键字段缺失明显增多（平均 %.1f → %.1f 个/条），"
                       "改版大概率发生在最近这段时间" % (early, late),
            })

    ok = not any(a["level"] == LEVEL_CRITICAL for a in alerts)
    return {
        "source": code, "ok": ok, "window": window,
        "sample": len(rows), "parsed": total, "failed": failed, "other": other,
        "parseRate": parse_rate, "failReasons": fail_dist,
        "fields": fields,
        "configuredFields": configured,
        "alerts": alerts,
        "suggest": _suggest(alerts, configured),
    }


def _suggest(alerts, configured):
    codes = {a["code"] for a in alerts}
    if not codes:
        return "结构稳定，无需处理"
    if "no_parser_meta" in codes:
        return "先跑一次真实采集拿到解析元数据，再判断选择器是否需要调整"
    if "selector_dead" in codes or "adaptive_only" in codes:
        return ("先抓 1~2 条最新快照，对着页面重新确认 %s 的选择器；"
                "确认前不要大批量采——现在采进去的都是兜底字段"
                % ("、".join(configured) if configured else "关键字段"))
    if "field_missing" in codes:
        return "抽查最近 3 条快照的正文，确认是「页面没这些信息」还是「选择器对不上」"
    if "dynamic_shell" in codes:
        return "该站点正文由 JS 渲染，静态抓取不可用；建议转人工补录或与站点沟通授权数据"
    if "parse_rate_low" in codes:
        return "按 fail_reason 分组看失败分布，再决定是修解析还是降速"
    return "按告警逐条核对"


# ============================================================
# 全站概览
# ============================================================
def report_all(window=60, only_problem=False):
    """所有在线源站的健康度；只返回汇总态，不给前端塞几百条明细。"""
    items, summary = [], {"critical": 0, "warn": 0, "healthy": 0, "noSample": 0}
    for s in repo.list_sources():
        if str(s.get("base_url") or "").startswith("local://"):
            continue        # 人工导入类源站没有网页结构，不参与改版判断
        rep = source_report(s, window=window)
        codes = {a["code"] for a in rep["alerts"]}
        if "no_sample" in codes:
            summary["noSample"] += 1
        elif not rep["ok"]:
            summary["critical"] += 1
        elif any(a["level"] == LEVEL_WARN for a in rep["alerts"]):
            summary["warn"] += 1
        else:
            summary["healthy"] += 1
        if only_problem and rep["ok"] and not any(
                a["level"] == LEVEL_WARN for a in rep["alerts"]):
            continue
        items.append({
            "source": rep["source"], "name": s.get("name") or "",
            "enabled": s.get("enabled"),
            "sample": rep["sample"], "parsed": rep["parsed"],
            "failed": rep["failed"], "parseRate": rep["parseRate"],
            "ok": rep["ok"], "alerts": rep["alerts"][:4],
        })
    return {"window": window, "summary": summary, "sources": items}


__all__ = ["source_report", "report_all", "KEY_FIELDS", "SOFT_FIELDS"]
