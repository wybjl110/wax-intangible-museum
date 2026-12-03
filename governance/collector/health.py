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

from .. import ethnic_dict, repo

# 必备字段：缺任意一个，这条记录基本无法进正式区
KEY_FIELDS = ("name", "ethnicity", "region")
# 参考字段：缺失只影响质量，不影响入库
SOFT_FIELDS = ("description", "craft", "meaning", "features", "image")

LEVEL_CRITICAL, LEVEL_WARN, LEVEL_INFO = "critical", "warn", "info"

# 「不是故障，但需要人去做一件事」的告警：声明 __not_applicable__、补快照、人工确认推断。
# ★ 这些不能因为「结构正常」就在问题视图里消失——那正是运维最需要看到的一条。
ACTIONABLE_CODES = ("field_absent", "field_inferable", "field_unknown")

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
# 「页面上到底有没有这个字段」——把「改版」和「源站本来就没写」分开
# ============================================================
# 为什么必须分：字段缺失有两种完全相反的成因，
#   · 页面有「民族：」但值抽空了 → 解析/选择器问题，改选择器有用；
#   · 页面通篇没有民族字样（博物馆藏品条目常见）→ 源站业务就不提供，
#     改选择器永远改不出来，正确做法是声明 `__not_applicable__` 让 R3 跳过必填。
# 若两种情况都报「解析规则对不上现页面」，运维会去改一个根本不需要改的选择器，
# 改完依旧缺失，从此不再相信告警——这比不报更糟。

# ★ 线索必须「像字段标签」而不是「随便出现这个词」：
#   中国丝绸博物馆全站导航里有「民族学」这个部门名，若只匹配 `民族` 二字，
#   每一页都会被判成「页面有民族字段却没抽到」，反过来误导运维去改选择器。
#   因此要求标签后面紧跟分隔符（：/为/是）并带上一小段值，才算真的写了这个字段。
_FIELD_HINTS = {
    "ethnicity": r"(?:民\s*族|族\s*别|族\s*名|民族成分)\s*(?:[：:]|为|是)\s*\S{1,12}",
    "region": r"(?:省|自治区|自治州|地区|产地|出自|收藏地|所在地)\s*(?:[：:]|为|是)\s*\S{1,12}",
    "craft": r"(?:工\s*艺|技\s*法|制作工艺)\s*(?:[：:]|为|是)\s*\S{1,16}",
    "meaning": r"(?:寓\s*意|象\s*征|含\s*义)\s*(?:[：:]|为|是)\s*\S{1,20}",
    "description": r"(?:简\s*介|描\s*述|说\s*明|概\s*述)\s*(?:[：:])",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _ethnic_names():
    """民族名词表（用于判断「页面里提没提民族」，不是用来抽值）。"""
    try:
        names = [str(k) for k in (ethnic_dict.ETHNIC_REGION or {}) if str(k).strip()]
    except Exception:       # noqa: BLE001
        names = []
    names = sorted(set(names), key=len, reverse=True)
    return re.compile("|".join(re.escape(n) for n in names)) if names else None


_ETHNIC_RE = _ethnic_names()


def _plain_text(html):
    """去标签取正文（顺带丢掉 script/style，避免脚本里的字段名造成假阳性）。"""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html or "")
    text = _TAG_RE.sub(" ", text)
    try:
        import html as _html
        text = _html.unescape(text)
    except Exception:       # noqa: BLE001
        pass
    return re.sub(r"\s+", " ", text).strip()


def _snapshot_texts(item_ids):
    """批量取每条记录最新一份快照的正文。一次查询，避免 N+1。"""
    ids = [int(i) for i in item_ids]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    try:
        rows = repo.q(
            "SELECT item_id, raw_html FROM crawl_snapshot "
            "WHERE item_id IN (%s) AND raw_html IS NOT NULL AND raw_html<>'' "
            "ORDER BY item_id, snapshot_id DESC" % marks, tuple(ids))
    except Exception:       # noqa: BLE001
        return {}
    out = {}
    for r in rows or []:
        iid = int(r.get("item_id") or 0)
        if iid not in out:                  # 已按 snapshot_id 倒序，第一条即最新
            out[iid] = _plain_text(r.get("raw_html"))
    return out


def _mention_kind(field, text):
    """页面里「有没有这个字段」，分三档而不是布尔：

    label = 以字段形式给了值（`民族：苗族`）→ 没抽到就是选择器/规则的问题，改选择器有用
    name  = 没给字段，但正文/标题出现了具体族名（`苗族古歌`）→ 改选择器没用，
            只能考虑「从名称推断」，而推断必须人工确认，不得自动填
    ""    = 一个字都没有 → 源站本就不提供，应声明 __not_applicable__

    为什么不能只回布尔：把 `name` 当成 `label` 会让运维去改一个改不好的选择器；
    把 `label` 当成 `name` 又会让他们放弃本可以修好的解析规则。
    """
    if not text:
        return ""
    hint = _FIELD_HINTS.get(field)
    if hint and re.search(hint, text):
        return "label"
    if field == "ethnicity" and _ETHNIC_RE is not None and _ETHNIC_RE.search(text):
        return "name"
    return ""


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
    missing_ids = {f: [] for f in KEY_FIELDS}   # 缺该字段的记录，供快照比对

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
                missing_ids[f].append(int(r.get("item_id") or 0))
        per_item_missing.append(miss_here)

    fields = {}
    for f in KEY_FIELDS + SOFT_FIELDS:
        fields[f] = {
            "filled": hits[f], "empty": total - hits[f],
            "emptyRate": round((total - hits[f]) * 100.0 / total, 1),
            "explicitHits": explicit_hits[f],
        }

    # ---- 缺失归因：页面没写（absent）还是写了没抽到（parseGap）----
    # 只对关键字段做，且只查真正缺失的那些记录的快照（一条 SQL，不做 N+1）。
    _need = sorted({iid for f in KEY_FIELDS for iid in missing_ids[f] if iid})
    texts = _snapshot_texts(_need) if _need else {}
    for f in KEY_FIELDS:
        absent = labeled = name_only = unknown = 0
        for iid in missing_ids[f]:
            text = texts.get(iid)
            if text is None:
                unknown += 1            # 快照过期/未存：不猜
                continue
            kind = _mention_kind(f, text)
            if kind == "label":
                labeled += 1
            elif kind == "name":
                name_only += 1
            else:
                absent += 1
        fields[f]["absent"] = absent
        fields[f]["labeled"] = labeled
        fields[f]["nameOnly"] = name_only
        fields[f]["parseGap"] = labeled      # 兼容旧字段名：只有标签命中才算解析缺口
        fields[f]["unknown"] = unknown

    # ---- 告警 1：关键字段缺失（先归因，再决定报什么）----
    for f in KEY_FIELDS:
        rate = (total - hits[f]) * 1.0 / total
        if rate < 0.25:
            continue
        info = fields[f]
        miss = info["empty"]
        if miss and info["absent"] >= max(1, int(miss * 0.8)):
            # 绝大多数缺失记录里，页面根本没有这个字段 —— 改选择器永远改不出来
            alerts.append({
                "level": LEVEL_INFO, "code": "field_absent", "field": f,
                "absent": info["absent"], "total": miss,
                "msg": "「%s」缺失 %d/%d，其中 %d 条页面里没有任何该字段线索（源站本就不提供）；"
                       "应在 field_map 的 __not_applicable__ 声明后重解析，不要改选择器"
                       % (f, miss, total, info["absent"]),
            })
        elif info["nameOnly"] >= max(1, int(miss * 0.8)) and not info["labeled"]:
            # 页面上没有字段，只有正文/标题里的族名 —— 改选择器改不出来，
            # 能做的只有「从名称推断」，而推断结果必须人工确认，不能自动写入。
            alerts.append({
                "level": LEVEL_INFO, "code": "field_inferable", "field": f,
                "nameOnly": info["nameOnly"], "total": miss,
                "msg": "「%s」缺失 %d/%d：页面没有该字段，但其中 %d 条的正文/标题出现了"
                       "具体名称（如「苗族古歌」）；改选择器无效，如需补录只能从名称"
                       "推断并人工确认（不得自动填）"
                       % (f, miss, miss, info["nameOnly"]),
            })
        elif info["unknown"] >= max(1, int(miss * 0.8)):
            # 快照缺失/过期时**不能**下「选择器对不上」的结论：没看到原文就下判断，
            # 等于把「没查」说成「查了是坏的」。
            alerts.append({
                "level": LEVEL_INFO, "code": "field_unknown", "field": f,
                "unknown": info["unknown"], "total": miss,
                "msg": "「%s」缺失 %d/%d，但其中 %d 条没有可用快照，无法判断是页面没写"
                       "还是解析漏了；先重采 1~2 条拿到快照再看"
                       % (f, miss, miss, info["unknown"]),
            })
        elif rate >= 0.5:
            alerts.append({
                "level": LEVEL_CRITICAL, "code": "field_missing", "field": f,
                "parseGap": info["parseGap"], "absent": info["absent"],
                "msg": "关键字段「%s」缺失 %d/%d（%.0f%%），其中 %d 条页面里确有该字段"
                       "却没抽到 → 解析规则或选择器对不上现页面"
                       % (f, miss, total, rate * 100, info["parseGap"]),
            })
        else:
            alerts.append({
                "level": LEVEL_WARN, "code": "field_missing", "field": f,
                "parseGap": info["parseGap"], "absent": info["absent"],
                "msg": "关键字段「%s」缺失 %.0f%%（页面有线索 %d 条、页面无此字段 %d 条），"
                       "建议抽查最近几条的原文快照"
                       % (f, rate * 100, info["parseGap"], info["absent"]),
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
    if "field_unknown" in codes:
        return "先重采 1~2 条拿到原文快照，再判断是页面没写还是解析漏了（没看到原文不下结论）"
    if "field_absent" in codes:
        return ("缺失字段在页面上根本没有（源站业务不提供）：在 field_map 的 "
                "__not_applicable__ 里声明后重解析，R3 会跳过该必填项；不要改选择器")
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
def _alert_rank(alert):
    """告警排序：故障类在前，其次待办，最后其它提示（供概览只展示前几条时不丢重点）。"""
    lv = {"critical": 0, "warn": 1}.get(alert.get("level"), 2)
    act = 0 if alert.get("code") in ACTIONABLE_CODES else 1
    return (lv, act)


def _actionable(alerts):
    return [a for a in alerts if a.get("code") in ACTIONABLE_CODES]


def report_all(window=60, only_problem=False):
    """所有在线源站的健康度；只返回汇总态，不给前端塞几百条明细。"""
    items, summary = [], {"critical": 0, "warn": 0, "healthy": 0,
                          "noSample": 0, "actionable": 0}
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
        elif _actionable(rep["alerts"]):
            # 结构没问题，但有需要人去做的动作（声明字段不适用/补快照/确认推断）
            summary["actionable"] += 1
        else:
            summary["healthy"] += 1
        act = _actionable(rep["alerts"])
        if only_problem and rep["ok"] and not act and not any(
                a["level"] == LEVEL_WARN for a in rep["alerts"]):
            continue
        items.append({
            "source": rep["source"], "name": s.get("name") or "",
            "enabled": s.get("enabled"),
            "sample": rep["sample"], "parsed": rep["parsed"],
            "failed": rep["failed"], "parseRate": rep["parseRate"],
            "ok": rep["ok"], "actionable": bool(act),
            "alerts": sorted(rep["alerts"], key=_alert_rank)[:4],
        })
    return {"window": window, "summary": summary, "sources": items}


__all__ = ["source_report", "report_all", "KEY_FIELDS", "SOFT_FIELDS"]
