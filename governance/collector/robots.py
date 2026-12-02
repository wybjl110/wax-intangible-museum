# -*- coding: utf-8 -*-
"""
robots.txt 解析与策略（按 RFC 9309）
============================================================
为什么不用标准库 `urllib.robotparser`：
  1. **不认 Crawl-delay** —— 站点明确写「请间隔 10 秒」时，标准库直接忽略，
     我们就会以 1.5 秒硬上，这是实打实的失礼，也让「遵守站点意愿」的举证站不住。
  2. 规则匹配只做「首个匹配」，不是 **最长匹配优先**；`Allow: /a/b` 与
     `Disallow: /a` 并存时结论会反。
  3. 只支持纯前缀，不支持 `*` 通配与 `$` 结尾（这两者在大站 robots 里很常见）。

本模块提供：
  · `RobotsPolicy.parse(text)`  纯函数解析，无网络、可离线断言
  · `policy.can_fetch(url)`     最长匹配；同长时 Allow 优先（RFC 9309 §2.2.2）
  · `policy.crawl_delay`        取本 UA 组，缺失则回退 `*` 组
  · `policy.sitemaps`           收集 `Sitemap:` 指令，供发现器使用
  · `load_or_fetch(source, ttl)` 带 TTL 的取用：新鲜就复用库里的快照，不重复请求

★ 合规红线不变：
  · 403/429 永不重试、不换 UA/IP；
  · robots 取不到 ≠ 站点同意，只按「保守允许 + 留痕」处理，措辞不许含糊；
  · Crawl-delay 只能**放大**间隔，不会缩小配置里的 interval_min。
"""
from __future__ import annotations

import re
import time
from datetime import datetime
from urllib.parse import urljoin, urlsplit

try:
    import requests
except Exception:       # noqa: BLE001
    requests = None

from .. import config

# 组内「指令」的合法名（顺序无关）
_UA_LINE = re.compile(r"^user-agent\s*:\s*(.*)$", re.I)
_RULE_LINE = re.compile(r"^(allow|disallow)\s*:\s*(.*)$", re.I)
_DELAY_LINE = re.compile(r"^crawl-delay\s*:\s*([0-9.]+)\s*$", re.I)
_SITEMAP_LINE = re.compile(r"^sitemap\s*:\s*(\S+)\s*$", re.I)


def _glob_to_regex(pattern):
    """
    robots 路径 → 正则。

    支持 `*`（任意串）与结尾 `$`（锚定结束），其余字符按字面量转义。
    RFC 9309 只要求这两种，但真实站点两者都爱用。
    """
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    out = []
    for ch in body:
        if ch == "*":
            out.append(".*")
        else:
            out.append(re.escape(ch))
    expr = "".join(out)
    return re.compile("^" + expr + ("$" if anchored else ""))


class RobotsPolicy:
    """一次解析、多次判定。线程内只读，可安全复用。"""

    __slots__ = ("rules", "crawl_delay", "sitemaps", "status", "url", "found", "note")

    def __init__(self):
        self.rules = []          # [(is_allow, regex, raw_pattern)]
        self.crawl_delay = None  # float 或 None
        self.sitemaps = []
        self.status = 0
        self.url = ""
        self.found = False
        self.note = ""

    # ---------------- 解析 ----------------
    @classmethod
    def parse(cls, text, status=0, url=""):
        policy = cls()
        policy.status = int(status or 0)
        policy.url = url or ""
        policy.found = bool((text or "").strip())
        if not policy.found:
            # 未找到 robots.txt：不做任何限制，但 found=False 供上层如实措辞
            return policy

        # 先按「用户代理组」切块。RFC：连续多条 User-agent 共享其后的规则。
        groups = []          # [{"agents": [...], "rules": [...], "delay": None}]
        current = None
        pending_agents = []

        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue

            m = _UA_LINE.match(line)
            if m:
                agent = (m.group(1) or "").strip()
                # 新的 User-agent 起头：如果上一组已经开始收规则，另起一组
                if current is not None and current["rules"]:
                    groups.append(current)
                    current = None
                pending_agents.append(agent)
                continue

            m = _RULE_LINE.match(line)
            if m:
                if current is None:
                    current = {"agents": list(pending_agents) or ["*"],
                               "rules": [], "delay": None}
                    pending_agents = []
                is_allow = m.group(1).lower() == "allow"
                pattern = (m.group(2) or "").strip()
                # 空 Disallow 明确表示「不限制」；空 Allow 无意义，都跳过
                if pattern:
                    current["rules"].append((is_allow, pattern))
                continue

            m = _DELAY_LINE.match(line)
            if m:
                if current is None:
                    current = {"agents": list(pending_agents) or ["*"],
                               "rules": [], "delay": None}
                    pending_agents = []
                try:
                    current["delay"] = max(0.0, float(m.group(1)))
                except ValueError:
                    pass
                continue

            m = _SITEMAP_LINE.match(line)
            if m:
                # Sitemap 是全局指令，不属于任何组
                policy.sitemaps.append(m.group(1))

        if current is not None:
            groups.append(current)

        # 选出适用于我们的组：本 UA 匹配优先，否则 `*`
        ua = (config.USER_AGENT or "").lower()
        ours, star = [], []
        for g in groups:
            for agent in g["agents"]:
                a = (agent or "").lower()
                if not a:
                    continue
                if a == "*":
                    star.extend(g["rules"])
                    if policy.crawl_delay is None and g["delay"] is not None:
                        policy.crawl_delay = g["delay"]
                elif a in ua or ua.startswith(a):
                    ours.extend(g["rules"])
                    if g["delay"] is not None:
                        policy.crawl_delay = g["delay"]

        rules = ours if ours else star
        for is_allow, pattern in rules:
            policy.rules.append((is_allow, _glob_to_regex(pattern), pattern))
        return policy

    # ---------------- 判定 ----------------
    def can_fetch(self, url):
        """最长匹配优先；等长时 Allow 胜出。无规则 → 允许。"""
        if not self.rules:
            return True
        try:
            parts = urlsplit(url or "")
        except Exception:      # noqa: BLE001
            return True
        # ★ RFC 9309：匹配对象是「路径 + 查询串」，不能只取 path。
        #   否则 `Disallow: /*?page=` 这类按查询参数限流的规则会全部失效。
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        best_len, best_allow = -1, True
        for is_allow, regex, pattern in self.rules:
            if regex.search(target):
                # 用原始模式长度衡量具体程度（与 RFC 的「最长匹配」一致）
                length = len(pattern)
                if length > best_len or (length == best_len and is_allow):
                    best_len, best_allow = length, is_allow
        return True if best_len < 0 else best_allow

    def info(self):
        """对外陈述用（不返回规则细节，只给结论性字段）。"""
        return {
            "found": self.found,
            "status": self.status,
            "url": self.url,
            "ruleCount": len(self.rules),
            "crawlDelay": self.crawl_delay,
            "sitemaps": list(self.sitemaps),
        }


# ============================================================
# 带 TTL 的取用（避免每轮都重取 robots.txt）
# ============================================================
_CACHE = {}          # source_id -> {"policy": RobotsPolicy, "at": ts}


def ttl_hours():
    raw = (config.__dict__.get("ROBOTS_TTL_HOURS") if hasattr(config, "ROBOTS_TTL_HOURS") else None)
    if raw is None:
        raw = 24
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 24.0


def fetch_text(robots_url):
    """取 robots.txt 原文。失败不抛，返回 (text, status, note)。"""
    if requests is None:
        return "", 0, "未安装 requests，跳过 robots 获取"
    try:
        resp = requests.get(
            robots_url, headers={"User-Agent": config.USER_AGENT},
            timeout=(config.CONNECT_TIMEOUT, config.READ_TIMEOUT),
            allow_redirects=True)
        status = int(resp.status_code)
        if status == 200:
            return resp.text or "", status, "已获取 robots.txt"
        return "", status, "robots.txt 返回 HTTP %d（未找到，保守允许并留痕）" % status
    except Exception as exc:      # noqa: BLE001
        return "", 0, "robots.txt 获取失败：%s（保守允许并留痕）" % exc


def policy_for(source, force=False):
    """
    取源站策略：进程缓存 → 库内快照（未过 TTL）→ 重新请求。

    ★ 「未过 TTL 就用快照」是为了减少对站点的无谓请求；
      但**每次真正采集前**仍会按 url 逐条 can_fetch，不会因为缓存而放过 Disallow。
    """
    sid = int(source["source_id"])
    now = time.time()
    cached = _CACHE.get(sid)
    ttl = ttl_hours() * 3600

    if cached and not force and (now - cached["at"]) < ttl:
        return cached["policy"]

    checked_at = source.get("robots_checked_at")
    snapshot = source.get("robots_snapshot") or ""
    if not force and snapshot and checked_at:
        try:
            age = (datetime.now() - datetime.fromisoformat(str(checked_at))).total_seconds()
        except (TypeError, ValueError):
            age = ttl + 1
        if 0 <= age < ttl:
            policy = RobotsPolicy.parse(snapshot, source.get("robots_status") or 200,
                                        source.get("robots_url") or "")
            _CACHE[sid] = {"policy": policy, "at": now}
            return policy

    base = (source.get("base_url") or "").rstrip("/")
    robots_url = source.get("robots_url") or urljoin(base + "/", "robots.txt")
    text, status, note = fetch_text(robots_url)
    policy = RobotsPolicy.parse(text, status, robots_url)
    policy.note = note
    _CACHE[sid] = {"policy": policy, "at": now}
    return policy


def invalidate(source_id):
    _CACHE.pop(int(source_id), None)
