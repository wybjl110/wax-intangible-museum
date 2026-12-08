# -*- coding: utf-8 -*-
"""
采集器服务（合规核心）
============================================================
0 分红线全部内建为代码约束，不是文档口号：
  · robots 先取先存：抓取任何页面前先取 robots.txt 并存证；Disallow 即禁用源站
  · 真实 UA：只用 config.USER_AGENT，不轮换、不伪装
  · 单站串行 + 分级限速（interval_min/max 随机）
  · 全局日配额硬上限 4200，超限排队
  · 熔断：连续 N 次 403/429 → 暂停 24h，期间不换 IP/UA 绕过
  · Retry-After 优先于我们的间隔：站点说多久再来就等多久，冷却期内一个请求都不发
    （短冷却在限速里等完，长冷却由入口硬闸拒发并暂停任务保留游标；不算失败、不熔断）
  · 不携带 Cookie、不处理登录态；401/402 直接 skip
  · 快照原文 + SHA-256，90 天留存
  · 幂等：以 (source_id, url_hash, version) 为唯一键
source_mode=sample 时用本地样本驱动（可通过 URL 配置入口），不实际联网；
source_mode=live 时走 requests，但同样受上述全部约束。
"""
import hashlib
import json
import random
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse, urljoin, urlencode, urlsplit, urlunsplit, parse_qsl

from .. import config, models, repo, oplog
from . import parser, desensitize, robots, discovery, listfeed, state
from ..errors import ComplianceError, ValidationError

try:
    import requests
except ImportError:
    requests = None


def _sha(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _url_hash(url):
    return _sha(url)


# 站点级自适应限速状态放在共享后端（内存/Redis），键见 _factor_key / _slot_key。
# ★ 早先放进程内字典，多 worker 时等于每个进程各限各的 = 没有限速。
def _factor_key(sid):
    return "gov:collector:factor:%d" % int(sid)


def _slot_key(sid):
    return "gov:collector:slot:%d" % int(sid)


def _cooldown_key(sid):
    """站点「冷却截止时间」戳（epoch 秒），来自服务器 Retry-After。"""
    return "gov:collector:cooldown:%d" % int(sid)


# ★ Retry-After 上限：即使站点要求等更久，也只记到这个上限，
#   由下一轮/熔断机制接手。不无限记录导致状态永不过期。
_RETRY_AFTER_CAP = 3600
# ★ 单次阻塞等待上限：冷却期超过它就**不在限速里干等**，改由 fetch_html
#   入口硬闸直接拒发请求（上报 cooldown，交给主循环暂停任务并保留游标）。
#   为什么不硬睡：Retry-After 可能是 3600s，同步 sleep 会把采集线程挂死一小时，
#   还会被 watchdog 误判为失去响应。合规要求的是「不发请求」，不是「必须阻塞线程」。
_COOLDOWN_INLINE_MAX = 60


def parse_retry_after(value, now=None):
    """解析 Retry-After 头，返回「还需等待的秒数」。

    支持 RFC 9110 的两种合法形式：
      · 秒数（delta-seconds）：`Retry-After: 120`
      · HTTP-date（GMT 日期）：`Retry-After: Wed, 21 Oct 2026 07:28:00 GMT`
    非法/缺失/已过期 → 0（表示「无额外约束」，按常规限速走）。
    ★ 绝不因解析失败就放行更快：解析不出来只是不加额外等待，常规 interval 仍生效。
    """
    if value is None:
        return 0
    raw = str(value).strip()
    if not raw:
        return 0
    # 纯数字：delta-seconds（允许前面有 + 号）
    if re.fullmatch(r"[+]?\d+(?:\.\d+)?", raw):
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            return 0
    # HTTP-date：RFC 1123（最常见）/ RFC 850 / asctime
    from email.utils import parsedate_to_datetime
    from datetime import timezone
    try:
        dt = parsedate_to_datetime(raw)
        if dt is None:
            return 0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        base = now or datetime.now(timezone.utc)
        return max(0, int((dt - base).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return 0


def note_retry_after(source_id, seconds):
    """把 Retry-After 记成站点冷却截止时间（取「更晚者」，绝不被更短的覆盖）。

    为什么要取更晚者：连续两次响应里后到的那条可能因缓存/重试而更短，
    若直接覆盖就会提前解冻，等于绕过了站点明确表达的意愿。
    返回最终冷却截止的 epoch 秒。
    """
    sid = int(source_id)
    secs = max(0, int(seconds or 0))
    if secs <= 0:
        return 0
    secs = min(secs, _RETRY_AFTER_CAP)
    until = int(time.time()) + secs
    try:
        store = state.backend()
        prev = int(float(store.get(_cooldown_key(sid)) or 0))
        if until > prev:
            store.set(_cooldown_key(sid), str(until), ttl=secs + 60)
            return until
        return prev
    except Exception:      # noqa: BLE001
        return until


def cooldown_remaining(source_id):
    """站点还需冷却多少秒（0 = 无需额外等待）。读失败一律 0，不阻塞主流程。"""
    try:
        until = int(float(state.backend().get(_cooldown_key(int(source_id))) or 0))
    except (TypeError, ValueError):
        return 0
    except Exception:      # noqa: BLE001
        return 0
    return max(0, until - int(time.time()))


def adaptive_factor(source_id):
    """当前退避系数（只读，供调试/看板展示）。失败一律回 1.0，不因状态读取影响抓取。"""
    try:
        raw = state.backend().get(_factor_key(source_id))
        return round(float(raw), 3) if raw else 1.0
    except Exception:      # noqa: BLE001
        return 1.0


def check_and_store_robots(source):
    """先取先存 robots.txt。Disallow 命中则禁用源站并抛合规错误。

    ★ 解析走 governance.robots（RFC 9309）：支持最长匹配、`*`/`$` 通配、
      以及 **Crawl-delay**。取到的策略会放进进程缓存，供逐 URL 的
      `robots_allows()` 复用，避免每条 URL 都重取一次 robots.txt。
    """
    base = source["base_url"].rstrip("/")
    robots_url = source.get("robots_url") or urljoin(base + "/", "robots.txt")
    text, status, note = robots.fetch_text(robots_url)
    policy = robots.RobotsPolicy.parse(text, status, robots_url)
    policy.note = note
    robots._CACHE[int(source["source_id"])] = {"policy": policy, "at": time.time()}

    allowed = True
    if text and config.ENFORCE_ROBOTS:
        allowed = policy.can_fetch(base + "/")

    repo.set_source_state(source["source_id"],
                          robots_snapshot=text, robots_hash=_sha(text),
                          robots_url=robots_url, robots_checked_at=models.now(),
                          robots_status=int(status or 0),
                          robots_allowed=1 if allowed else 0,
                          enabled=1 if allowed else 0,
                          disabled_reason="" if allowed else "robots Disallow",
                          updated_at=models.now())
    if not allowed and config.ENFORCE_ROBOTS:
        raise ComplianceError("源站 %s 的 robots.txt Disallow，已禁用该源站" % source["code"])
    # 404/空内容 = 「未找到」，按保守允许但留痕处理；
    # 绝不能把它表述成「站点允许抓取」——合规举证必须如实区分这两种情况。
    return {"url": robots_url, "status": status, "allowed": allowed,
            "found": bool(text), "hash": _sha(text),
            "crawlDelay": policy.crawl_delay,
            "sitemaps": list(policy.sitemaps),
            "ruleCount": len(policy.rules),
            "note": note}


def robots_allows(source, url):
    """
    逐 URL 的 robots 判定。

    ★ 为什么必须在**每条 URL 上**判，而不是只判一次基址：
      `Disallow: /search/` 这类规则不会命中基址，但会命中具体页面。
      只在入口判一次，等于放行所有被禁子路径——合规上是硬伤。

    ★ 为什么要有「从库内快照兜底」这一层：
      robots 只在快照超过 24h 时才重取，此时进程缓存可能为空（服务重启、
      或本轮走的是「快照仍新鲜」分支）。若缓存空了就直接放行，
      逐 URL 判定等于形同虚设。所以缓存缺失时**解析库里的快照**，
      仍然是纯离线操作，不会产生额外网络请求。
    """
    sid = int(source["source_id"])
    cached = robots._CACHE.get(sid)
    if cached:
        pol = cached["policy"]
    else:
        snapshot = source.get("robots_snapshot") or ""
        if not snapshot:
            return True, "no_robots_record"
        pol = robots.RobotsPolicy.parse(
            snapshot, source.get("robots_status") or 200,
            source.get("robots_url") or "")
        robots._CACHE[sid] = {"policy": pol, "at": time.time()}
    if not pol.found or not config.ENFORCE_ROBOTS:
        return True, "robots_missing_allowed" if not pol.found else "robots_check_disabled"
    allowed = pol.can_fetch(url)
    return (allowed, "robots_allow" if allowed else "robots_disallow")


def crawl_delay_of(source):
    """站点在 robots 里声明的 Crawl-delay（秒），没有则 None。"""
    policy = robots._CACHE.get(int(source["source_id"]))
    if not policy:
        return None
    return policy["policy"].crawl_delay


# 带登录态/凭证语义的查询参数：出现在 URL 里说明这页不是公开内容
_SENSITIVE_PARAM = re.compile(
    r"(^|&)(token|access_token|sessionid|session_id|sid|jwt|auth|"
    r"password|passwd|pwd|secret|sign|signature)=", re.I)


def _host_of(url):
    try:
        return (urlsplit(url).hostname or "").lower()
    except Exception:       # noqa: BLE001
        return ""


def _strip_www(host):
    """去掉 www. 前缀。

    ★ 必须用前缀判断而不是 `lstrip("www.")`：后者按字符集剥离，
      会把 `w3.org` 削成 `3.org`、`wwf.com` 削成 `f.com`，
      进而把两个不相干的主机判成同一站点（跨站守卫直接失效）。
    """
    return host[4:] if host.startswith("www.") else host


def _host_related(a, b):
    """两个主机是否同一站点（含 www 变体与子域）。

    ★ 只认「同一注册域下的子域」，不认「同一个 IP / 别名」。
      `localhost` 与 `127.0.0.1` 指向同一台机器，但它们是两个不同主机名，
      站点在两者之间跳转时按跨站处理——宁可少采，不可越界。
    """
    if not a or not b:
        return False
    if a == b:
        return True
    if _strip_www(a) == _strip_www(b):
        return True
    return a.endswith("." + b) or b.endswith("." + a)


def _source_hosts(source):
    """源站允许的主机集合：base_url + list_urls_json 里出现过的域名。

    ★ 有的站点正文放在独立域名/CDN 子站（如 `www.x.com` 列表跳 `news.x.com`），
      只盯 base_url 会把正常分页全判成跨站。允许集合仍以「配置里显式声明过」为准，
      不认识的域名一律拦。
    """
    hosts = []
    for u in [source.get("base_url") or ""] + [
            x for x in _load_json(source.get("list_urls_json"), []) if isinstance(x, str)]:
        h = _host_of(u)
        if h and h not in hosts:
            hosts.append(h)
    return hosts


def url_guard(source, url):
    """
    抓取前的 URL 守卫。返回 (ok, reason)。

    拦四类情况：
      1. 非 http/https（`javascript:`、`file:`、`ftp:` 等）
      2. **跨站**：主机不在源站范围内。站点改版或跳到第三方域名时，
         跟着抓会变成「采集范围外内容」，也容易踩到别人的服务条款。
      3. URL 里带账号密码（`user:pass@host`）
      4. 查询串带 token/session/password 等凭证语义参数 —— 那不是公开内容
    """
    raw = (url or "").strip()
    if not raw:
        return False, "empty_url"
    try:
        parts = urlsplit(raw)
    except Exception:       # noqa: BLE001
        return False, "unparsable_url"
    if parts.scheme.lower() not in ("http", "https"):
        return False, "scheme_%s" % (parts.scheme or "none")
    if parts.username or parts.password:
        return False, "credentials_in_url"
    if _SENSITIVE_PARAM.search("&" + (parts.query or "")):
        return False, "credential_param"

    base_host = _host_of(source.get("base_url") or "")
    if base_host:
        hosts = _source_hosts(source) or [base_host]
        got = _host_of(raw)
        if not any(_host_related(got, h) for h in hosts):
            return False, "cross_host_%s" % (got or "none")
    return True, "ok"


def check_global_quota():
    """全局日配额硬上限；当日已用 ≥ 上限则拒绝（排队到次日）。

    ★ 口径 = **实际发出的请求数**，不含 robots / URL 守卫在发请求前就拒掉的条目
      （见 repo.count_requests_since）。配额保护的是对方站点，不是自己的计数美观。
    """
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    used = repo.count_requests_since(None, today)
    if used >= config.GLOBAL_DAILY_QUOTA:
        raise ComplianceError("全局日配额已用尽（%d/%d），任务排队至次日"
                              % (used, config.GLOBAL_DAILY_QUOTA))
    return {"used": used, "limit": config.GLOBAL_DAILY_QUOTA}


def quota_limit(source):
    """单站日配额读取：0 是合法值（显式停采），不能被 `or` 兜底成默认 500。"""
    raw = source.get("daily_quota")
    if raw is None or str(raw).strip() == "":
        return 500
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 500


def check_source_quota(source):
    """单站日配额：当日该源**实际请求数**达上限则拒绝（排队至次日）。

    ★ 只统计对外请求产生的 crawl_item，不因重跑而放宽；
      robots / URL 守卫在发请求前拒掉的条目不计入（见 repo.count_requests_since）。
    """
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    used = repo.count_requests_since(source.get("source_id"), today)
    limit = quota_limit(source)
    if used >= limit:
        raise ComplianceError("源站 %s 日配额已用尽（%d/%d），任务排队至次日"
                              % (source.get("code"), used, limit))
    return {"used": used, "limit": limit}


def check_circuit(source):
    """连续 N 次 403/429 熔断；熔断期内不做任何绕过尝试。"""
    if source.get("enabled") == 0:
        raise ComplianceError("源站已禁用：%s" % (source.get("disabled_reason") or "未知原因"))
    if source.get("disabled_reason", "").startswith("circuit:"):
        until = source["disabled_reason"].split("circuit:", 1)[1]
        if until > models.now():
            raise ComplianceError("源站处于熔断期，暂停至 %s，不做绕过" % until)
        repo.set_source_state(source["source_id"], enabled=1, disabled_reason="", updated_at=models.now())
    return True


def respect_rate_limit(source, status=None, latency=None):
    """单站串行 + 自适应限速。

    ★ 只根据站点响应「放大」间隔：429/5xx、慢响应会提高退避系数；
      成功后逐步回落。系数下限恒为 1.0，因此永远不会突破配置的 interval_min，
      合规红线不因适配性优化而放宽。
    ★ 状态在共享后端（`state.backend()`），多 worker 共用同一个时间槽 ——
      这是「单站串行」在分布式下仍然成立的前提。
    """
    sid = int(source["source_id"])
    store = state.backend()
    try:
        factor = float(store.get(_factor_key(sid)) or 1.0)
    except (TypeError, ValueError):
        factor = 1.0
    if status is not None:
        if status in (429, 500, 502, 503, 504):
            factor = min(3.0, factor * 1.5)
        elif 200 <= status < 400:
            factor = max(1.0, factor * 0.9)
    if latency is not None and latency > config.READ_TIMEOUT * 0.7:
        factor = min(3.0, factor * 1.2)
    factor = round(factor, 3)
    store.set(_factor_key(sid), str(factor), ttl=86400)

    lo = float(source.get("interval_min") or 1.5)
    # ★ 站点在 robots.txt 里写的 Crawl-delay 是**明确意愿**，必须尊重。
    #   这里只取 max：Crawl-delay 只能把间隔放大，永远不会让间隔小于 interval_min。
    delay = crawl_delay_of(source)
    if delay and delay > lo:
        lo = float(delay)
    hi = float(source.get("interval_max") or max(lo, 3.0))
    if hi < lo:
        hi = lo
    gap = max(lo, random.uniform(lo, hi) * factor)
    # ★ Retry-After 与常规间隔是**两套机制，不能合并进同一个时间槽**：
    #   若把冷却塞进 gap 去 acquire_slot，槽位会被钉在 now+冷却 上，
    #   冷却被清除/提前结束后下一次请求仍要干等（实测 120s），等于把
    #   「站点要求」重复计费。这里只按 interval 占槽，冷却单独加在等待上。
    wait = store.acquire_slot(_slot_key(sid), gap)
    # ★ Retry-After 是「从现在起至少等 N 秒」的绝对意愿。短冷却在这里平滑等完；
    #   长冷却不在限速里干等（会挂死线程），由 fetch_html 入口硬闸拒发请求。
    cool = cooldown_remaining(sid)
    if 0 < cool <= _COOLDOWN_INLINE_MAX:
        wait = max(wait, cool)
    if wait > 0:
        time.sleep(wait)
    return gap


def _decode_response(resp):
    """编码自适应：优先 HTTP charset，其次 meta charset，再退到 apparent_encoding。"""
    raw = getattr(resp, "content", None)
    if raw is None:
        return resp.text, "auto"
    ctype = resp.headers.get("Content-Type", "") or ""
    enc = ""
    m = re.search(r"charset\s*=\s*([\w-]+)", ctype, re.I)
    if m:
        enc = m.group(1)
    if not enc or enc.lower() == "iso-8859-1":
        head = raw[:2048].decode("ascii", errors="ignore")
        m = re.search(r"<meta[^>]+charset\s*=\s*[\"']?([\w-]+)", head, re.I)
        if m:
            enc = m.group(1)
    if not enc:
        enc = getattr(resp, "apparent_encoding", None) or "utf-8"
    try:
        return raw.decode(enc, errors="replace"), enc
    except LookupError:
        return raw.decode("utf-8", errors="replace"), "utf-8"


def fetch_html(url, source):
    """真实抓取（live）。不携带 Cookie、不处理登录态；401/402/403/429 特殊处置。

    ★ 只对超时/5xx 做有限重试，不重试 403/429（那是站点明确限流信号）。
    ★ 重试仍走同一真实 UA 与自适应限速，不换 IP、不换 UA。
    ★ **首次请求的间隔不由本函数负责**：调用方必须先 `respect_rate_limit`
      （`_ingest_one` / `expand_pages` / `expand_index` 均已内置，CollectorAPI 预览亦显式调用）。
      为什么不在这里补一次：`acquire_slot` 每调用一次都会预占下一个槽，补在这里会把
      间隔叠成两倍（实测 1.0s 变 2.0s）。新增调用路径请照 `_ingest_one` 的顺序来。
    """
    if requests is None:
        raise RuntimeError("未安装 requests，无法 live 抓取")
    if source.get("level") == "L5":
        # L5 商业工坊：只记录 URL，不下载原图/正文（版权最不确定、承受力最弱）
        return {"url": url, "status": 200, "html": "", "skip_download": True}

    # ★ 入口硬闸：站点 Retry-After 冷却期未过就**一个请求都不发**。
    #   这是「服务器说多久后再来」的最终保障 —— 无论调用方从哪条路径进来
    #   （单源/批量/分页/索引展开/预览），都绕不过这里。
    #   ★ 用独立的 `cooldown` 标记而不是普通 throttled：冷却期是我们**主动不发**，
    #     不是站点拒绝了这个 URL。若混进 throttled 链路，会（1）往 crawl_item 写
    #     一条并不存在的失败记录、（2）触发 record_throttle 熔断 24 小时 ——
    #     而 Retry-After 可能只有 45 秒，等于过度惩罚。正确处置是「暂停任务、留游标」。
    cool = cooldown_remaining(source["source_id"])
    if cool > 0:
        return {"url": url, "status": 0, "cooldown": True,
                "retry_after": cool, "cooldown_until": int(time.time()) + cool,
                "error": "站点冷却中（Retry-After 剩余 %ds），本轮不请求" % cool}

    attempts = max(1, config.MAX_RETRIES + 1)
    last_status = None
    for attempt in range(attempts):
        if attempt:
            respect_rate_limit(source, status=last_status)
            # ★ 5xx 也可能带 Retry-After：等过一次后仍在冷却期就立刻收手。
            #   否则「重试」等于无视站点说的「多久之后再来」——短冷却在
            #   respect_rate_limit 里已经等完，这里只剩长冷却需要中止。
            cool = cooldown_remaining(source["source_id"])
            if cool > _COOLDOWN_INLINE_MAX:
                return {"url": url, "status": 0, "cooldown": True,
                        "retry_after": cool,
                        "cooldown_until": int(time.time()) + cool,
                        "error": "站点冷却中（Retry-After 剩余 %ds），不重试" % cool}
        started = time.time()
        try:
            resp = requests.get(
                url, headers={"User-Agent": config.USER_AGENT},
                timeout=(config.CONNECT_TIMEOUT, config.READ_TIMEOUT),
                allow_redirects=True)
            status = resp.status_code
            latency = round(time.time() - started, 3)
            # ★ 跨站重定向：允许跟随，但落在别的域名上就**不采内容**。
            #   常见于「专题页外包给第三方」「短链跳转」；跟过去采等于越界抓取，
            #   而且对方的 robots/条款我们并没有评估过。
            final_url = getattr(resp, "url", "") or url
            fh, rh = _host_of(final_url), _host_of(url)
            if fh and rh and not _host_related(fh, rh):
                return {"url": url, "status": status, "final_url": final_url,
                        "error": "跨站重定向到 %s，已拒绝抓取" % fh,
                        "cross_host": True, "latency": latency}
        except Exception as exc:      # noqa: BLE001
            last_status = None
            if attempt + 1 >= attempts:
                return {"url": url, "status": 0, "error": "请求失败：%s" % exc,
                        "latency": round(time.time() - started, 3)}
            continue

        if status in (401, 402):
            return {"url": url, "status": status, "skip": True,
                    "reason": "付费墙/登录墙，标记 skip", "latency": latency}
        if status in (403, 429):
            # ★ 429（以及 503）常带 Retry-After，那是服务器明确的「多久后再来」。
            #   记成站点冷却期，下一轮 respect_rate_limit 会等到点才放行；
            #   403 一般不带，带了也照记（站点意愿优先于我们的固定间隔）。
            ra = parse_retry_after(resp.headers.get("Retry-After"))
            until = note_retry_after(source["source_id"], ra) if ra else 0
            return {"url": url, "status": status, "throttled": True,
                    "retry_after": ra, "cooldown_until": until,
                    "latency": latency}
        if 500 <= status < 600 and attempt + 1 < attempts:
            # 503 常带 Retry-After；先记下冷却期，再按既有策略重试
            # （重试前 respect_rate_limit 会因此等到点，不会被立刻撞回去）。
            ra = parse_retry_after(resp.headers.get("Retry-After"))
            if ra:
                note_retry_after(source["source_id"], ra)
            last_status = status
            continue
        if status >= 400:
            return {"url": url, "status": status, "error": "HTTP %d" % status,
                    "latency": latency}
        html, enc = _decode_response(resp)
        return {"url": url, "status": status, "html": html,
                "encoding": enc, "latency": latency,
                "adaptive_factor": adaptive_factor(source["source_id"])}

    return {"url": url, "status": 0, "error": "重试耗尽"}


def record_throttle(source_id):
    """连续 403/429 达阈值 → 熔断 24h（不换 IP/UA）。"""
    # ★ 必须取 fail_reason（此前误取 status 列，导致熔断永远判不出来）
    recent = repo.q(
        "SELECT fail_reason FROM crawl_item WHERE source_id=? AND fail_reason LIKE 'http_4xx%' "
        "ORDER BY item_id DESC LIMIT ?", (source_id, config.CIRCUIT_FAIL_THRESHOLD))
    codes = [str(r.get("fail_reason") or "") for r in recent]
    if len(codes) >= config.CIRCUIT_FAIL_THRESHOLD and all(
            "403" in c or "429" in c for c in codes):
        until = (datetime.now() + timedelta(seconds=config.CIRCUIT_PAUSE_SECONDS)).isoformat(timespec="seconds")
        repo.set_source_state(source_id, enabled=0,
                              disabled_reason="circuit:%s" % until, updated_at=models.now())
        return True
    return False


def save_snapshot(item_id, url, html, status, desensitized=False):
    """存快照。html 必须已脱敏；原文不落库。"""
    expire = (datetime.now() + timedelta(days=config.SNAPSHOT_RETENTION_DAYS)).isoformat(timespec="seconds")
    sid = repo.insert_snapshot({
        "item_id": item_id, "url": desensitize.redact_text(url)["text"], "content_sha256": _sha(html),
        "raw_html": html, "http_status": status,
        "fetched_at": models.now(), "expire_at": expire, "cleaned": 0,
        "desensitized": 1 if desensitized else 0,
    })
    return sid


# ============================================================
# W2：分页 / 增量 / 断点续采 / 多源编排
# ============================================================
STATUS_PAUSED = "paused"
MAX_PAGES_HARD_CAP = 200        # 单轮最多翻 200 页（防止配置错误放大请求量）
ITEM_HARD_CAP = 500             # 单轮最多 500 条（配合全局日配额 4200）
PAUSE_STATUSES = ("paused", "running", "failed")


def _load_json(text, default):
    """安全读取 JSON 列：类型不符或解析失败一律回退默认值。"""
    try:
        val = json.loads(text or "")
    except (ValueError, TypeError):
        return default
    return val if isinstance(val, type(default)) else default


def paging_config(source):
    """分页配置归一。kind: none/query/path/next/auto。

    `auto` = 不写选择器，靠 discovery 的启发式（rel=next → 中文文字 → 页码递增）
    链式找下一页；适合第一次接入、还不知道页面结构长什么样的时候试采。
    """
    cfg = _load_json(source.get("paging_json"), {})
    kind = str(cfg.get("kind") or "none").strip().lower()
    if kind not in ("none", "query", "path", "next", "auto"):
        kind = "none"
    try:
        start = int(cfg.get("start") or 1)
    except (TypeError, ValueError):
        start = 1
    try:
        max_pages = int(cfg.get("max_pages") or 1)
    except (TypeError, ValueError):
        max_pages = 1
    return {
        "kind": kind,
        "param": str(cfg.get("param") or "page").strip() or "page",
        "start": max(0, start),
        "max_pages": max(1, min(max_pages, MAX_PAGES_HARD_CAP)),
        "url_template": str(cfg.get("url_template") or "").strip(),
        "next_selector": str(cfg.get("next_selector") or "").strip(),
    }


def incremental_config(source, override=None):
    """增量策略归一。mode: skip_existing（默认，已采过不再请求）/ recheck（重取比对哈希）。"""
    cfg = _load_json(source.get("incremental_json"), {})
    if isinstance(override, dict):
        for key, val in override.items():
            if val not in (None, ""):
                cfg[key] = val
    mode = str(cfg.get("mode") or "skip_existing").strip().lower()
    if mode not in ("skip_existing", "recheck"):
        mode = "skip_existing"
    return {
        "mode": mode,
        "since_param": str(cfg.get("since_param") or "").strip(),
        "since_value": str(cfg.get("since_value") or "").strip(),
    }


def source_watermark(source):
    """源站级采集水位（上次采集时间/页码/末条 URL），供 since 型增量与审计追溯。"""
    cur = _load_json(source.get("cursor_json"), {})
    try:
        last_page = int(cur.get("last_page") or 0)
    except (TypeError, ValueError):
        last_page = 0
    return {
        "last_since": str(cur.get("last_since") or ""),
        "last_page": last_page,
        "last_url": str(cur.get("last_url") or ""),
    }


def _with_since(url, param, value):
    """给入口 URL 补增量参数（如 updated_after=...），去掉同名旧参数保证幂等。"""
    if not param or not value:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    query.append((param, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def expand_pages(source, entry_url, max_pages=None, inc=None):
    """按分页配置把单个入口 URL 展开成页码列表。

    next 模式只返回入口页——后续页在抓取时用 next_selector 链式发现，
    避免在没有真实分页规律的站点上凭空猜 URL、制造无效请求。
    """
    cfg = paging_config(source)
    cap = cfg["max_pages"]
    if max_pages:
        try:
            cap = max(1, min(cap, int(max_pages)))
        except (TypeError, ValueError):
            pass
    if cfg["kind"] == "none":
        urls = [entry_url]
    elif cfg["kind"] in ("next", "auto"):
        # next/auto 都只返回入口页——后续页在抓取时链式发现，
        # 避免在没有真实分页规律的站点上凭空猜 URL、制造无效请求。
        urls = [entry_url]
    else:
        urls = []
        for i in range(cap):
            page_no = cfg["start"] + i
            if cfg["url_template"]:
                u = cfg["url_template"].replace("{page}", str(page_no))
            elif cfg["kind"] == "path":
                u = entry_url.rstrip("/") + "/page/%d" % page_no
            else:
                # 查询参数：先摘掉同名旧参数，避免 ?page=1&page=2 这类重复参数
                u = _with_since(entry_url, cfg["param"], str(page_no))
            urls.append(u)
    inc = inc if isinstance(inc, dict) else incremental_config(source)
    if inc.get("since_param") and inc.get("since_value"):
        urls = [_with_since(u, inc["since_param"], inc["since_value"]) for u in urls]
    return urls


def build_plan(source, urls=None, sample_file=None, max_pages=None, inc=None):
    """生成本轮 URL 计划：样本 > 显式 urls > 源站入口列表 > 起始 URL。"""
    if sample_file:
        return [str(it.get("url") or "") for it in parser.load_sample(sample_file)]
    entries = [str(u).strip() for u in (urls or []) if str(u).strip()]
    if not entries:
        entries = [str(u).strip()
                   for u in _load_json(source.get("list_urls_json"), []) if str(u).strip()]
    if not entries:
        entries = [source.get("base_url") or ""]
    plan = []
    for entry in entries:
        if entry:
            plan.extend(expand_pages(source, entry, max_pages, inc))
    return plan


def expand_index(source, entry_url, transport=None, cap=None):
    """抓索引页 → 详情 URL 列表（列表页 → 详情页 的那一层）。

    ★ 索引请求**不落 crawl_item、不产记录、不占日配额**（配额只数入库条目），
      但仍逐页过 url_guard / robots / 单站限速 —— 礼貌性约束一视同仁。
    ★ 只产出 URL；详情仍走 `_ingest_one`，脱敏/快照/哈希/配额一行不改。
    返回 {"ok", "urls", "pages", "failed", "blocked", "reason"}。
    """
    cfg = listfeed.config(source)
    out = {"ok": False, "urls": [], "pages": 0, "failed": 0,
           "blocked": "", "reason": ""}
    entry_url = (entry_url or "").strip()
    if cfg["kind"] == "none" or not entry_url:
        return out
    fetch = transport or fetch_html
    try:
        cap = max(1, int(cap or cfg["max_items"]))
    except (TypeError, ValueError):
        cap = cfg["max_items"]

    pages = listfeed.page_urls(cfg, entry_url)
    i = 0
    while i < len(pages):
        purl = pages[i]
        i += 1
        ok, why = url_guard(source, purl)
        if not ok:
            out.update(blocked="url_guard:%s" % why, reason="url_guard:%s" % why)
            out["failed"] += 1
            continue
        ok, why = robots_allows(source, purl)
        if not ok:
            out.update(blocked="robots_disallow", reason="robots_disallow")
            out["failed"] += 1
            continue
        respect_rate_limit(source)
        res = fetch(purl, source) or {}
        status = int(res.get("status") or 0)
        html = res.get("html") or ""
        if res.get("cooldown"):
            # ★ 冷却期入口硬闸拒发：这不是失败，是「站点要求我们先别来」。
            #   立即停手并上报 cooldown，由主循环暂停任务（不触发 24h 熔断）。
            out.update(blocked="cooldown", reason="cooldown")
            break
        if res.get("throttled") or status in (403, 429):
            # 索引页就吃到 403/429，继续抓只会把站点惹毛：立即上报，交给熔断
            out.update(blocked="http_%d" % status, reason="throttled")
            out["failed"] += 1
            break
        if res.get("cross_host"):
            out.update(blocked="cross_host", reason="cross_host")
            out["failed"] += 1
            continue
        if status == 0 or status >= 400 or res.get("error") or not html:
            out["failed"] += 1
            out["reason"] = res.get("error") or ("HTTP %d" % status)
            # 5xx 立刻收手：索引页是静态页，正常站点不会对它返 500/502/552。
            # 实测 chinasilkmuseum 在连续请求后返回 552（WAF 拦截码），
            # 这时继续翻下一页只是把封禁坐实 —— 不重试、不换 UA、不换 IP。
            if 500 <= status < 600:
                out.update(blocked="http_%d" % status, reason="http_5xx")
                break
            continue

        out["pages"] += 1
        base = res.get("final_url") or purl
        out["urls"].extend(listfeed.items(html, cfg, base_url=base))
        if len(out["urls"]) >= cap:
            out["urls"] = out["urls"][:cap]
            break
        # page_to=auto：总页数只信第一页给的总数（json 读 links，html 读末页锚点），
        # 凭空猜页码只会造 404
        if cfg["page_to"] is None and out["pages"] == 1:
            total = listfeed.total_pages(html, cfg, base_url=base)
            if total and total > 1:
                pages = listfeed.page_urls(
                    cfg, entry_url, page_to=min(total, MAX_PAGES_HARD_CAP))
                i = 1
    out["ok"] = bool(out["urls"]) or out["pages"] > 0
    return out


def _save_cursor(task_id, plan, next_index, pages, last_url, extra=None):
    """持久化断点游标：进程中断/配额暂停后可按 plan + next_index 原样续采。"""
    payload = {
        "plan": list(plan),
        "next_index": int(next_index),
        "page": int(pages),
        "last_url": last_url or "",
        "saved_at": models.now(),
    }
    if isinstance(extra, dict):
        payload.update(extra)
    repo.update_task(task_id, {"cursor_json": json.dumps(payload, ensure_ascii=False)})


def _record_failure(source, task_id, url_clean, url_hash, reason):
    """记录失败条目；同一 URL 已失败过则更新原因，不重复插入（唯一键幂等）。"""
    existing = repo.get_item(source["source_id"], url_hash, 1)
    if existing:
        repo.update_item(existing["item_id"], {
            "fail_reason": reason, "collected_at": models.now(), "task_id": task_id})
        return int(existing["item_id"])
    return int(repo.insert_item({
        "source_id": source["source_id"], "task_id": task_id, "url": url_clean,
        "url_hash": url_hash, "version": 1, "content_hash": "",
        "status": models.STATUS["FAILED"], "fail_reason": reason,
        "normalized_json": "", "collected_at": models.now(),
        "created_at": models.now(),
    }))


def _parse_and_finalize(source, html, url, content_hash, inc, prev_version,
                        page_findings=None, sample=None, cfg_hash=""):
    """解析 + 统一收尾（来源、授权兜底、内容指纹、脱敏）。

    ★ 新采与「就地重解析」共用这一段：两边各写一份必然走偏 ——
      一边补了授权兜底另一边忘了，同一条目两次解析就长出两种形状。
    """
    if sample is not None:
        normalized = dict(sample)
        normalized.pop("html", None)
        normalized.pop("http_status", None)
    else:
        field_map = _load_json(source.get("field_map_json"), {})
        normalized = parser.parse_html(html, field_map, url=url)
    normalized["source_url"] = url
    normalized["source_id"] = source["source_id"]
    if cfg_hash:
        # 解析配置指纹：内容没变也能识别「抽取规则换过了」
        normalized["parse_cfg"] = cfg_hash
    # ★ 授权标签：页面自己声明优先，源站配置只作兜底。
    #   绝不能用源站 public 覆盖单条记录更严格的 limited/forbidden。
    #   但必须**标明这是兜底值**：规则层 R5 把 normalized.license_type 当作
    #   「记录自身声明」，一旦采集器把源站标签贴上去而不留痕，R5 就会拒绝
    #   回退去读源站 license_note，所有 limited 源站的记录统一被判
    #   「无授权凭据 → 降级 forbidden」，一条都过不了规则层。
    if not str(normalized.get("license_type", "")).strip():
        normalized["license_type"] = source["license_type"]
        normalized["license_type_from_source"] = True
    normalized["snapshot_hash"] = content_hash
    if prev_version:
        normalized["incremental"] = {"mode": inc.get("mode"),
                                     "prev_version": prev_version}
    # 最后统一脱敏：连源站兜底的 license_note 与来源 URL 查询参数一起处理。
    # ★ 整页 findings 走 page_findings 而非 extra_findings：那是页脚模板里的
    #   联系方式，不属于这条记录，混进 pii_types 会让 R7 逐条硬拒整站记录。
    return desensitize.sanitize_mapping(normalized, page_findings=page_findings or [])


# 允许就地重写的状态：还没走到**人工结论**的条目。
# ★ 加入 rule_rejected / rule_checked 的理由：这两个都是**机器判定**，且完全由
#   解析结果推导。换 field_map 后旧判定必然过期；不就地改写的话，同一个 URL
#   会同时留下 v1(rule_rejected) 与 v2(parsed) 两版活数据（实测贵州民博 10 条
#   全部翻倍），状态筛选里看着像还有一批待处理的拒绝，实际是旧规则的化石。
# ★ 人工/模型审过的状态（ai_scored / auto_passed / manual_required / archived /
#   human_*）一律不动 —— 那可能是别人正在看的判定依据，不能在背后被换掉。
REPARSE_STATUSES = (models.STATUS["FETCHED"], models.STATUS["PARSED"],
                    models.STATUS["RULE_CHECKED"], models.STATUS["RULE_REJECTED"])

# 不参与内容指纹的键：这些是解析过程/来源的元数据，不是「这条记录的内容」
_HASH_EXCLUDED = ("parser", "source_url", "source_id", "snapshot_hash",
                  "incremental", "parse_cfg", "pii_types", "pii_fingerprints",
                  "page_pii_types", "page_pii_fingerprints", "not_applicable",
                  "license_type", "license_type_from_source", "license_note",
                  "license_evidence", "license_guess")


def _content_hash_of(normalized):
    """内容指纹 = 抽取出的业务字段，而不是整页 HTML。

    ★ 整页哈希不可用：页脚访问计数、年份、埋点脚本每次请求都在变
      （实测贵州民博同一条记录两次抓取只差浏览量 52→64），
      会让「重取比对」每次都判定内容变化，同一条目无限堆版本。
    ★ 只对业务字段取指纹还有个附带好处：「内容变没变」这件事与源站模板
      改版解耦了 —— 换了个页脚样式不该算内容更新。
    """
    payload = {k: v for k, v in normalized.items() if k not in _HASH_EXCLUDED}
    return _sha(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def _parse_cfg_of(item):
    try:
        norm = json.loads(item.get("normalized_json") or "{}")
    except (TypeError, ValueError):
        return ""
    return str(norm.get("parse_cfg") or "") if isinstance(norm, dict) else ""


def _pipeline_fingerprint():
    """抽取/脱敏**代码**的指纹，与 field_map 一起构成 parse_cfg。

    ★ 只看 field_map 不够：改的是 parser 的取值逻辑或 desensitize 的脱敏规则时，
      field_map 一个字没变，parse_cfg 就不变，于是「内容指纹变了」被误判成
      「源站内容真的改了」→ 同一 URL 多出一个版本，旧版本还带着错误字段
      （实测：修好 URL 内数字被当卡号的问题后，3 条记录的 image 已损，
      重取却被判成「源站改版」而新增版本，旧坏版本一直留在库里）。
    ★ 取源码哈希而不是手写版本号：手写的会忘记 bump，忘了就等于没改。
    """
    global _PIPELINE_HASH
    if _PIPELINE_HASH is not None:
        return _PIPELINE_HASH
    parts = []
    for mod in (parser, desensitize):
        path = getattr(mod, "__file__", "")
        try:
            with open(path, "rb") as fp:
                parts.append(hashlib.sha256(fp.read()).hexdigest())
        except OSError:
            parts.append("0")
    _PIPELINE_HASH = _sha("|".join(parts))[:8]
    return _PIPELINE_HASH


_PIPELINE_HASH = None


def _should_reparse(item, cfg_hash):
    """解析配置换过、且这条还没走完审核闸 → 允许就地改写（不新增版本）。"""
    if not cfg_hash or not item:
        return False
    if str(item.get("status") or "") not in REPARSE_STATUSES:
        return False
    return _parse_cfg_of(item) != cfg_hash


def _ingest_one(source, task_id, url, sample_by_url, inc, transport=None):
    """处理单个 URL：抓取 → 入库前脱敏 → 快照 → 解析 → 落采集区。

    ★ 脱敏是唯一入口，任何采集路径（单源/批量/分页/续采）都经过这里，
      因此「入库前脱敏」不可能被新路径绕过。
    ★ transport 可注入：默认走模块内 fetch_html（robots/限速/熔断/配额全内置），
      换成别的实现时也必须满足同一套约束，不允许外部传入任意 headers/UA。
    返回结构化结果，业务异常由调用方决定暂停或继续。
    """
    fetch = transport or fetch_html
    url_hash = _url_hash(url)
    url_clean = desensitize.redact_text(url)["text"]
    out = {"url": url, "status": 0, "parsed": False, "unchanged": False,
           "failed": False, "throttled": False, "skip": False, "page_miss": False,
           "cooldown": False, "retry_after": 0,
           "reason": "", "html": ""}

    payload = {}
    if sample_by_url:
        payload = sample_by_url.get(url, {}) or {}
        html = payload.get("html", "")
        status = int(payload.get("http_status", 200) or 200)
        out["status"] = status
    else:
        # ① URL 守卫：跨站 / 带凭证 / 非 http 一律不抓（留失败记录，不污染「翻完」口径）
        ok_url, why = url_guard(source, url)
        if not ok_url:
            reason = "url_guard:%s" % why
            _record_failure(source, task_id, url_clean, url_hash, reason)
            out.update(skip=True, failed=True, reason=reason)
            return out
        # ② 逐 URL 的 robots 判定（基址允许 ≠ 子路径允许）
        ok_robots, rwhy = robots_allows(source, url)
        if not ok_robots:
            _record_failure(source, task_id, url_clean, url_hash, "robots_disallow")
            out.update(skip=True, failed=True, reason="robots_disallow")
            return out
        check_global_quota()
        respect_rate_limit(source)
        result = fetch(url, source)
        status = int(result.get("status") or 0)
        out["status"] = status
        # ★ 冷却中：我们主动没发请求。不写失败记录（那不是这条 URL 的错），
        #   只上报 cooldown，由主循环暂停任务并保留游标，冷却过后原地续采。
        if result.get("cooldown"):
            out.update(cooldown=True, reason=result.get("error") or "cooldown",
                       retry_after=int(result.get("retry_after") or 0))
            return out
        if result.get("throttled"):
            reason = "http_4xx_%d" % status
            _record_failure(source, task_id, url_clean, url_hash, reason)
            out.update(throttled=True, failed=True, reason=reason)
            return out
        if result.get("skip"):
            reason = result.get("reason") or "skip"
            _record_failure(source, task_id, url_clean, url_hash, reason)
            out.update(skip=True, failed=True, reason=reason)
            return out
        if status in (404, 410):
            # 页码越界：属于「翻完了」而不是采集失败，不落失败条目污染统计。
            out.update(page_miss=True, reason="HTTP %d" % status)
            return out
        if result.get("cross_host"):
            # ★ 跨站重定向必须单独判：对方站点回的是 200，走不到下面的状态码分支，
            #   否则会拿空 HTML 当正常页解析，落一个「空壳条目」还以为采到了。
            reason = "cross_host:%s" % (_host_of(result.get("final_url") or "") or "none")
            _record_failure(source, task_id, url_clean, url_hash, reason)
            out.update(failed=True, reason=reason, final_url=result.get("final_url"))
            return out
        if status == 0 or status >= 400 or result.get("error"):
            # 带 error 的结果（重定向被拒、内容类型不符、传输层报错）一律记失败，不落内容
            reason = result.get("error") or ("HTTP %d" % status)
            _record_failure(source, task_id, url_clean, url_hash, reason)
            out.update(failed=True, reason=reason)
            return out
        html = result.get("html", "")

    # ★ 入库前脱敏：快照与后续解析都基于脱敏后的 HTML，原文不落库。
    html_red = desensitize.sanitize_html(html)
    html = html_red["text"]
    out["html"] = html
    page_hash = _sha(html)          # 整页指纹：只用于溯源，不用于判「内容变没变」

    prev = repo.q1("SELECT MAX(version) AS v FROM crawl_item "
                   "WHERE source_id=? AND url_hash=?",
                   (source["source_id"], url_hash))
    last_version = int((prev or {}).get("v") or 0)
    last = repo.get_item(source["source_id"], url_hash, last_version) if last_version else None
    raw_field_map = source.get("field_map_json") or ""
    # parse_cfg = 抽取规则 + 抽取/脱敏代码指纹：任一变化都算「换了抽取方式」，
    # 让已采条目就地重解析，而不是误判成源站内容变化去新增版本。
    cfg_hash = _sha("%s|%s" % (raw_field_map, _pipeline_fingerprint()))[:16]

    # ★ 先解析、再用「业务字段指纹」比对，不能用整页 HTML 哈希：
    #   页脚的访问计数、年份、埋点脚本每次请求都不一样（实测贵州民博同一条
    #   记录两次抓取只差浏览量 52→64），整页哈希必然每次都判定「内容变了」，
    #   于是每跑一次 recheck 就多一个版本，条目无限膨胀。
    normalized = _parse_and_finalize(
        source, html, url, page_hash, inc, last_version,
        page_findings=html_red["findings"],
        sample=payload if sample_by_url else None,
        cfg_hash=cfg_hash)
    content_hash = _content_hash_of(normalized)

    if last and last.get("content_hash") == content_hash:
        # 内容未变：不新增版本，只刷新采集时间（增量的「无变化」口径）。
        # ★ 但「内容没变」不等于「抽取结果还对」：改了 field_map 之后，
        #   老条目会因为指纹相同而永远停在旧 shape 上 ——
        #   表现为「配置明明修好了，库里描述还是空的」。
        #   所以比一次解析配置指纹，只在**还没过审核闸**的状态上就地重写
        #   （同一条目、同版本；已进入规则/人工环节的不动，避免把别人
        #   正在看的判定依据悄悄换掉）。
        if _should_reparse(last, cfg_hash):
            repo.update_item(last["item_id"], {
                "normalized_json": json.dumps(normalized, ensure_ascii=False),
                # ★ 解析结果变了，旧结论（rule_checked / rule_rejected）就过期了，
                #   状态退回 parsed 让它重新过一遍规则/评分闸 —— 否则条目会带着
                #   新内容停在旧状态上，既不在待核验队列里，也不再被任何环节处理。
                "status": models.STATUS["PARSED"],
                "fail_reason": "",
                "task_id": task_id, "collected_at": models.now()})
            out["reparsed"] = True
            return out
        repo.update_item(last["item_id"], {"collected_at": models.now(),
                                          "task_id": task_id})
        out["unchanged"] = True
        return out

    # ★ 指纹变了有两种可能：源站真的改了内容，或者只是我们换了抽取规则。
    #   后者的处理方式完全不同 —— 换规则不该让同一页数据在库里多出一个版本，
    #   否则一次 field_map 调整就会把整批条目翻一倍。
    if _should_reparse(last, cfg_hash):
        repo.update_item(last["item_id"], {
            "normalized_json": json.dumps(normalized, ensure_ascii=False),
            "content_hash": content_hash,
            "status": models.STATUS["PARSED"], "fail_reason": "",
            "task_id": task_id, "collected_at": models.now()})
        out["reparsed"] = True
        return out

    version = last_version + 1
    item_id = repo.insert_item({
        "source_id": source["source_id"], "task_id": task_id, "url": url_clean,
        "url_hash": url_hash, "version": version, "content_hash": content_hash,
        "status": models.STATUS["FETCHED"], "fail_reason": "",
        "normalized_json": "", "collected_at": models.now(),
        "created_at": models.now(),
    })
    sid = save_snapshot(item_id, url_clean, html, status, desensitized=True)
    repo.update_item(item_id, {"raw_snapshot_id": sid})
    repo.update_item(item_id, {
        "status": models.STATUS["PARSED"],
        "normalized_json": json.dumps(normalized, ensure_ascii=False),
    })
    out["parsed"] = True
    out["version"] = version
    return out


def run_collection(source_code, urls=None, sample_file=None, operator="system",
                   item_limit=None, max_pages=None, incremental=None,
                   resume_task_id=None, batch_group="", transport=None):
    """跑一次采集任务：分页展开 → fetch → 脱敏 → 快照 → 解析 → 落采集区。

    新增能力（W2）：
      · 分页：query / path / next 三种策略，按源站 paging_json 配置生效
      · 增量：skip_existing（默认）/ recheck（重取比对内容哈希，变化才升版本）
      · 断点续采：游标写入 crawl_task.cursor_json，配额/熔断暂停后可原样继续
    所有路径仍受 robots、单站限速、单站日配额、全局日配额、熔断约束。
    """
    source = repo.get_source(code=source_code)
    if not source:
        raise ValidationError("源站不存在：%s" % source_code)
    check_circuit(source)
    quota = check_global_quota()

    # ---- 断点续采：先带上上次的游标（含样本文件/页数，保证模式不被篡改）----
    resume_plan, start_index, resumed_from = [], 0, 0
    if resume_task_id:
        prev_task = repo.get_task(resume_task_id)
        if not prev_task:
            raise ValidationError("续采来源任务不存在：%s" % resume_task_id)
        if int(prev_task.get("source_id") or 0) != int(source["source_id"]):
            raise ValidationError("续采任务与源站不匹配，拒绝跨源续采")
        cur = _load_json(prev_task.get("cursor_json"), {})
        resume_plan = [str(u) for u in (cur.get("plan") or []) if str(u).strip()]
        start_index = int(cur.get("next_index") or 0)
        resumed_from = int(resume_task_id)
        if not resume_plan:
            raise ValidationError("任务 #%s 没有游标，无法续采；请重新发起采集"
                                  % resume_task_id)
        # 恢复原任务的数据来源与页数上限，避免样本任务续采时误走真实抓取
        sample_file = sample_file or (cur.get("sample_file") or "")
        if max_pages is None and cur.get("max_pages"):
            max_pages = int(cur["max_pages"])

    inc = incremental_config(source, incremental)
    src_quota = {"used": 0, "limit": quota_limit(source)}
    if not sample_file:
        src_quota = check_source_quota(source)

    # robots 首次或过期（>24h）才重取
    checked = source.get("robots_checked_at") or ""
    stale = True
    if checked:
        try:
            stale = (datetime.now() - datetime.fromisoformat(checked)) > timedelta(hours=24)
        except ValueError:
            stale = True
    # 样本模式不联网：不取 robots，避免为了本地演示产生任何网络请求。
    if stale and not sample_file:
        check_and_store_robots(source)
        source = repo.get_source(code=source_code)

    limit_total = max(1, min(int(item_limit or 20), ITEM_HARD_CAP))
    lcfg = listfeed.config(source)
    index_hashes = set()
    if lcfg["kind"] != "none" and not resume_plan and not sample_file:
        # 索引模式：list_urls_json 里的每个入口都是「索引页」，不是记录。
        # 因此不走 expand_pages（那是详情地址翻页），页码交给 listfeed 自己管。
        entries = [str(u).strip() for u in (urls or []) if str(u).strip()]
        if not entries:
            entries = [str(u).strip()
                       for u in _load_json(source.get("list_urls_json"), []) if str(u).strip()]
        if not entries:
            entries = [str(source.get("base_url") or "").strip()]
        # ★ 显式给出的 URL 若是详情页（命中 link_pattern），必须当**记录**采，
        #   不能当索引入口去展开：管理员对已知条目重取 / 改完 field_map 重解析时
        #   给的就是详情地址，当索引用会 index_failed 全灭（实测 12 条全失败、
        #   0 产出，而且失败被记进 task 却不报错，看着像「跑了但没数据」）。
        details = [u for u in entries if listfeed.is_item_url(u, lcfg)]
        entries = [u for u in entries if u not in details]
        plan = details + [e for e in entries if e]
        index_hashes = {_url_hash(u) for u in entries}
    else:
        plan = resume_plan if resume_plan else build_plan(
            source, urls, sample_file, max_pages, inc)
    if not index_hashes:
        plan = plan[:limit_total]
    # ★ 索引模式下 limit_total 约束的是**产出记录数**，不是入口页数：
    #   索引页不产记录、不占配额，把入口页也截到 limit_total 会让覆盖凭空变小
    #   （6 个栏目 + item_limit=4 → 只剩 4 个栏目被展开）。
    if not plan:
        raise ValidationError("没有可采集的 URL（检查起始 URL / 分页配置 / 样本文件）")

    mode = "sample" if sample_file else "live"
    task_id = repo.create_task({
        "source_id": source["source_id"], "status": "running",
        "item_limit": limit_total, "requested": 0, "fetched": 0,
        "parsed": 0, "failed": 0, "started_at": models.now(),
        "operator": operator, "mode": mode, "batch_group": batch_group,
        "pages": 0, "cursor_json": "", "resume_of": resumed_from,
        "created_at": models.now(),
    })

    sample_by_url = {}
    if sample_file:
        for it in parser.load_sample(sample_file):
            sample_by_url[it.get("url")] = it

    # 原子任务一旦被续采即归档，避免同一个暂停任务被反复续采做重复工作。
    if resumed_from:
        try:
            repo.update_task(resumed_from, {"status": "resumed",
                                            "finished_at": models.now()})
        except Exception as exc:      # noqa: BLE001
            oplog.event("collect_resume_mark_failed", level="warn",
                        error=desensitize.redact_text(str(exc))["text"])

    oplog.event("collect_task_start", task_id=task_id, source=source_code,
                mode=mode, plan_size=len(plan), item_limit=limit_total,
                incremental=inc["mode"], resumed_from=resumed_from or None)

    pcfg = paging_config(source)
    chain_cap = max_pages if max_pages else pcfg["max_pages"]
    try:
        chain_cap = max(1, min(int(chain_cap), MAX_PAGES_HARD_CAP))
    except (TypeError, ValueError):
        chain_cap = 1
    cursor_extra = {"sample_file": sample_file or "",
                    "max_pages": chain_cap, "incremental": inc["mode"]}
    _save_cursor(task_id, plan, start_index, 0, "", cursor_extra)

    fetched = parsed = failed = unchanged = page_miss = skipped_existing = 0
    reparsed = 0
    index_pages = index_items = index_blocked = index_failed = 0
    cooldown_hits = 0
    paused_reason = ""
    idx = start_index
    seen = {_url_hash(u) for u in plan}
    next_stats = {}     # 下一页发现策略命中统计，写进任务汇总便于排查

    def _prior_item(url):
        """该 URL 最近一次采集的条目（含失败状态），供增量判定。"""
        row = repo.q1("SELECT item_id, version, status FROM crawl_item "
                      "WHERE source_id=? AND url_hash=? "
                      "ORDER BY version DESC LIMIT 1",
                      (source["source_id"], _url_hash(url)))
        return row

    try:
        while idx < len(plan):
            url = plan[idx]

            # ★ skip_existing：已成功采过的 URL 直接跳过，不发请求、不占配额。
            #   失败条目仍会重试，避免一次偶发错误把页面永久拉黑。
            if inc["mode"] == "skip_existing":
                prior = _prior_item(url)
                if prior and str(prior.get("status")) != models.STATUS["FAILED"]:
                    skipped_existing += 1
                    idx += 1
                    _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
                    continue

            # ★ 索引页（list_json 启用时的入口）：展开成详情 URL 后原地插入计划，
            #   本身不产记录、不占配额；展开结果进游标，续采不会重复展开。
            if _url_hash(url) in index_hashes:
                # room 按「已有多少条**详情**待采」算，不能按 len(plan)：
                # plan 里混着不产记录的索引页，用 len(plan) 会让 room 提前归零，
                # 结果一条详情都展开不出来（6 个栏目 + item_limit=4 时就是这个坑）。
                room = max(0, limit_total - sum(
                    1 for u in plan if _url_hash(u) not in index_hashes))
                exp = expand_index(source, url, transport=transport,
                                   cap=max(1, room))
                index_pages += exp["pages"]
                if exp.get("reason") == "cooldown":
                    # 索引页命中冷却：与详情页同口径 —— 暂停保留游标，不记失败/不熔断
                    cooldown_hits += 1
                    paused_reason = ("站点要求冷却（索引页 Retry-After 未到期），"
                                     "暂停任务并保留游标，冷却结束后可原地续采")
                    break
                if exp.get("reason") == "throttled" \
                        and record_throttle(source["source_id"]):
                    paused_reason = ("索引页连续 403/429 触发熔断，"
                                     "暂停 24 小时（不换 IP/UA 绕过）")
                    break
                if not exp["ok"]:
                    index_failed += 1
                picked = []
                for item_url in exp["urls"]:
                    if len(picked) >= room:
                        break
                    h = _url_hash(item_url)
                    if h in seen:
                        continue
                    ok_url, _w = url_guard(source, item_url)
                    ok_robots, _r = robots_allows(source, item_url)
                    if not (ok_url and ok_robots):
                        index_blocked += 1
                        continue
                    seen.add(h)
                    picked.append(item_url)
                plan[idx + 1:idx + 1] = picked
                index_items += len(picked)
                idx += 1
                _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
                continue

            try:
                res = _ingest_one(source, task_id, url, sample_by_url, inc,
                                  transport=transport)
            except ComplianceError as exc:
                # 配额/熔断等合规拒绝：保存游标后暂停，次日可原地续采
                paused_reason = desensitize.redact_text(str(exc))["text"]
                break
            except Exception as exc:      # noqa: BLE001
                failed += 1
                safe_url = desensitize.redact_text(url)["text"]
                safe_err = desensitize.redact_text(str(exc))["text"]
                oplog.event("collect_fetch_failed", level="error",
                            task_id=task_id, url=safe_url, error=safe_err)
                idx += 1
                _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
                continue

            if res.get("cooldown"):
                # ★ 站点 Retry-After 冷却：我们主动不发，**不算失败、不写 crawl_item、
                #   不进 record_throttle**。只暂停任务并把游标停在本 URL 上，
                #   冷却结束后续采从这里原地继续（同一 URL 不重复计入配额）。
                cooldown_hits += 1
                paused_reason = ("站点要求冷却（Retry-After 剩余 %ss），"
                                 "暂停任务并保留游标，冷却结束后可原地续采"
                                 % int(res.get("retry_after") or 0))
                oplog.event("collect_cooldown_pause", level="warn",
                            task_id=task_id, retry_after=int(res.get("retry_after") or 0),
                            next_index=idx, source=source_code)
                break
            if res.get("throttled"):
                failed += 1
                if record_throttle(source["source_id"]):
                    paused_reason = "连续 403/429 触发熔断，暂停 24 小时（不换 IP/UA 绕过）"
                    oplog.event("collect_circuit_break", level="error",
                                task_id=task_id, source=source_code, next_index=idx)
                    break
                idx += 1
                _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
                continue
            if res.get("failed"):
                failed += 1
                idx += 1
                _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
                continue
            if res.get("page_miss"):
                page_miss += 1
                if pcfg["kind"] in ("query", "path") and not sample_file:
                    # 页码越界 → 该入口已翻完，结束本轮（不再制造更多 404）
                    idx = len(plan)
                    break
                idx += 1
                _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
                continue

            fetched += 1
            if res.get("parsed"):
                parsed += 1
            if res.get("unchanged"):
                unchanged += 1
            if res.get("reparsed"):
                # 内容没变、但按新 field_map 重解过一次：算解析成功，不算变更
                reparsed += 1
                parsed += 1

            # next/auto 模式：链式发现下一页，仍受 item 上限与页数上限约束
            if pcfg["kind"] in ("next", "auto") and res.get("html"):
                nxt, how = "", ""
                if pcfg["next_selector"]:
                    nxt = parser.find_link(res["html"], pcfg["next_selector"], url)
                    how = "selector" if nxt else ""
                if not nxt:
                    # ★ 选择器没配或失效时走启发式兜底（rel=next → 中文文字 → 页码递增）。
                    #   站点改版导致选择器失效时，链路不会立刻断掉，而是降级继续翻。
                    found = discovery.next_page(res["html"], url, url)
                    nxt, how = found.get("url", ""), found.get("strategy", "")
                if nxt and _url_hash(nxt) not in seen \
                        and len(plan) < limit_total and fetched < chain_cap:
                    # 下一页同样要过守卫与 robots，否则等于绕过前两道闸
                    ok_url, why = url_guard(source, nxt)
                    ok_robots, rwhy = robots_allows(source, nxt)
                    if ok_url and ok_robots:
                        plan.append(nxt)
                        seen.add(_url_hash(nxt))
                        next_stats[how or "unknown"] = next_stats.get(how or "unknown", 0) + 1
                    else:
                        blocked = why if not ok_url else rwhy
                        next_stats["blocked"] = next_stats.get("blocked", 0) + 1
                        oplog.event("collect_next_blocked", level="warn",
                                    task_id=task_id, why=blocked,
                                    url=desensitize.redact_text(nxt)["text"])

            idx += 1
            _save_cursor(task_id, plan, idx, fetched, url, cursor_extra)
    finally:
        status = STATUS_PAUSED if paused_reason or idx < len(plan) else "done"
        repo.update_task(task_id, {
            "status": status, "requested": idx, "fetched": fetched,
            "parsed": parsed, "failed": failed, "pages": fetched,
            "finished_at": models.now(),
        })
        oplog.event("collect_task_end",
                    level="info" if status != STATUS_PAUSED else "warn",
                    task_id=task_id, source=source_code, status=status,
                    fetched=fetched, parsed=parsed, failed=failed,
                    unchanged=unchanged, skipped=skipped_existing,
                    cooldown=cooldown_hits, next_index=idx, plan_size=len(plan),
                    reason=desensitize.redact_text(paused_reason)["text"]
                    if paused_reason else None)

    last_url = plan[min(idx, len(plan)) - 1] if plan else ""
    if not sample_file:
        # 更新源站水位：供 since 型增量与「上次采到哪」的可视化追溯
        watermark = source_watermark(source)
        watermark.update({
            "last_since": models.now(),
            "last_page": fetched,
            "last_url": desensitize.redact_text(last_url)["text"],
        })
        try:
            repo.set_source_state(source["source_id"],
                                  cursor_json=json.dumps(watermark, ensure_ascii=False),
                                  updated_at=models.now())
        except Exception as exc:      # noqa: BLE001
            oplog.event("collect_watermark_failed", level="warn",
                        error=desensitize.redact_text(str(exc))["text"])

    time.sleep(0)  # 保持线程调度点；限速等待已在 respect_rate_limit 内完成
    return {
        "task_id": task_id, "source": source_code, "mode": mode,
        "batch_group": batch_group, "resumed_from": resumed_from,
        "status": status, "paused": status == STATUS_PAUSED,
        "reason": paused_reason,
        "plan_size": len(plan), "next_index": idx,
        "fetched": fetched, "parsed": parsed, "failed": failed,
        "unchanged": unchanged, "page_miss": page_miss, "pages": fetched,
        "skipped_existing": skipped_existing, "reparsed": reparsed,
        "cooldown": cooldown_hits,
        "list_mode": lcfg["kind"],
        "index_pages": index_pages, "index_items": index_items,
        "index_blocked": index_blocked, "index_failed": index_failed,
        "incremental": inc["mode"], "paging": pcfg["kind"],
        "next_discovery": dict(next_stats),
        "quota": quota, "source_quota": src_quota,
        "watermark": source_watermark(source),
    }


def run_batch(source_codes, item_limit=None, max_pages=None, incremental=None,
              operator="system", sample_file=None, urls=None, transport=None):
    """多源批量采集编排。

    ★ 顺序执行（不并发打同一站点），单源失败只跳过该源，不中断整批；
    ★ 全局日配额用尽 / 熔断 / 单站配额用尽 → 该源跳过，其余照常；
    ★ 每个源仍走 run_collection，脱敏与合规约束完全一致。
    """
    codes = [str(c).strip() for c in (source_codes or []) if str(c).strip()]
    if not codes:
        raise ValidationError("批量采集需要至少 1 个源站编码")
    group = "batch-%s" % datetime.now().strftime("%Y%m%d%H%M%S")
    results, skipped = [], []
    tot_fetched = tot_parsed = tot_failed = 0

    for code in codes:
        source = repo.get_source(code=code)
        if not source:
            skipped.append({"source": code, "reason": "源站不存在"})
            continue
        try:
            res = run_collection(code, urls=urls, sample_file=sample_file,
                                 operator=operator, item_limit=item_limit,
                                 max_pages=max_pages, incremental=incremental,
                                 batch_group=group, transport=transport)
            results.append(res)
            tot_fetched += int(res.get("fetched") or 0)
            tot_parsed += int(res.get("parsed") or 0)
            tot_failed += int(res.get("failed") or 0)
        except ComplianceError as exc:
            skipped.append({"source": code,
                            "reason": desensitize.redact_text(str(exc))["text"]})
        except Exception as exc:          # noqa: BLE001
            skipped.append({"source": code,
                            "reason": desensitize.redact_text(str(exc))["text"]})
    return {
        "batch_group": group,
        "sources": codes,
        "results": results,
        "skipped": skipped,
        "total": {"fetched": tot_fetched, "parsed": tot_parsed,
                  "failed": tot_failed, "sources_ok": len(results),
                  "sources_skipped": len(skipped)},
    }


def resume_task(task_id, operator="system", transport=None):
    """断点续采：按任务游标原样继续，不重采已完成的 URL。"""
    task = repo.get_task(task_id)
    if not task:
        raise ValidationError("任务不存在：%s" % task_id)
    status = str(task.get("status") or "")
    if status not in PAUSE_STATUSES:
        raise ValidationError("任务状态为 %s，无需续采（仅 %s 可续采）"
                              % (status or "未知", "/".join(PAUSE_STATUSES)))
    cur = _load_json(task.get("cursor_json"), {})
    if not cur.get("plan"):
        raise ValidationError("任务 #%s 没有游标，无法续采" % task_id)
    source = repo.get_source(source_id=task["source_id"])
    if not source:
        raise ValidationError("源站已删除，无法续采")
    return run_collection(source["code"], operator=operator,
                          item_limit=int(task.get("item_limit") or 20),
                          resume_task_id=int(task_id),
                          batch_group=str(task.get("batch_group") or ""),
                          transport=transport)


def task_progress(task):
    """任务进度视图：游标位置 / 计划总数 / 完成百分比。"""
    cur = _load_json((task or {}).get("cursor_json"), {})
    total = len(cur.get("plan") or [])
    done = int(cur.get("next_index") or 0)
    pct = round(done * 100.0 / total, 1) if total else 0.0
    return {
        "plan_total": total, "next_index": done, "percent": pct,
        "last_url": desensitize.redact_text(str(cur.get("last_url") or ""))["text"],
        "sample_file": str(cur.get("sample_file") or ""),
        "resumable": bool(total and done < total),
    }


def cleanup_snapshots():
    """清理到期快照（原始采集数据 90 天留存）。"""
    return repo.mark_snapshots_clean(models.now())


# ---------------- 孤儿任务回收 ----------------
# 任务状态机把 running 也算「可续采」（PAUSE_STATUSES），但如果源站被删除，
# resume_task 永远抛「源站已删除」，这条任务就永久挂在 running：
#   · 任务视图永远显示「有 N 个运行中」
#   · 游标明明已跑完（next_index >= plan），状态却回不来
# 这类任务没有任何自动回收路径，是真实存在的堵塞。这里补一个显式、保守的回收：
#   ★ 只认「源站不存在」这一种情况，绝不碰源站还在的任务（哪怕是老任务）；
#   ★ 默认 dry-run，调用方确认后才 --apply；
#   ★ 不删记录，只把状态置 failed 并写 finished_at（历史可追溯）。
ORPHAN_TASK_STATUSES = ("running", "paused")


def find_orphan_tasks():
    """列出源站已删除、但仍挂在可续采状态的任务。只读，不修改任何数据。"""
    out = []
    for t in repo.list_tasks(limit=1000):
        if str(t.get("status") or "") not in ORPHAN_TASK_STATUSES:
            continue
        if repo.get_source(source_id=t.get("source_id")):
            continue
        progress = task_progress(t)
        out.append({
            "task_id": int(t["task_id"]),
            "source_id": int(t.get("source_id") or 0),
            "status": t["status"],
            "started_at": str(t.get("started_at") or ""),
            "next_index": progress.get("next_index", 0),
            "plan_total": progress.get("plan_total", 0),
            "last_url": progress.get("last_url", ""),
            "reason": "源站已删除，任务无法续采也无人回收",
        })
    return out


def reconcile_orphan_tasks(apply=False, operator="system"):
    """回收孤儿任务。默认只预览；apply=True 才回写状态。

    返回 {"found": [...], "reconciled": [...], "applied": bool}。
    只改 status=failed + finished_at，不删任务、不碰 crawl_item / snapshot。
    """
    found = find_orphan_tasks()
    reconciled = []
    if apply:
        now = models.now()
        for t in found:
            repo.update_task(t["task_id"], {"status": "failed", "finished_at": now})
            reconciled.append(dict(t, operator=operator, finished_at=now))
    return {"found": found, "reconciled": reconciled, "applied": bool(apply)}
