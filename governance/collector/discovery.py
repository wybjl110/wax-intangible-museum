# -*- coding: utf-8 -*-
"""
URL 发现（分页 / sitemap / 栏目候选）
============================================================
解决三个过去必须靠人工配置的点：

1. **下一页**：以前 `paging.kind=next` 必须写死 `next_selector`，站点略改版就断。
   现在按 `rel=next` → 链接文字（含中文词表）→ 页码递增 三级降级，
   全都不中才返回空（调用方按「翻完了」收尾，不猜 URL）。

2. **sitemap**：站点主动发布的清单，是**最合规**的发现方式。
   优先用 robots.txt 里的 `Sitemap:` 指令，退到根目录 `/sitemap.xml`，
   支持一层 `<sitemapindex>` 子图。

3. **栏目列表页**：从首页/栏目页的链接做路径聚类，找出「同一前缀下挂了很多子链接」
   的候选，交人工确认。

★ 重要边界：本模块**只产出候选，不自己开抓**。
  发现结果必须经人工确认写进 `list_urls_json` 之后才会被采集任务使用。
  自动跟随发现结果会造成「采集范围失控」——那正是合规评审要问的第一个问题。
"""
from __future__ import annotations

import re
from collections import defaultdict
from urllib.parse import urlsplit, urljoin, parse_qsl

try:
    import requests
except Exception:       # noqa: BLE001
    requests = None

from .. import config
from . import parser

# 中文站点的「下一页」写法比英文多得多，且常配各种箭头
NEXT_WORDS = (
    "下一页", "下页", "后一页", "下一頁", "下頁", "后頁",
    "下一张", "下一張", "继续", "繼續",
    "next", "nextpage", "next page", "more", "older",
    "›", "»", ">", "＞", "→",
)

# 明显的「非列表」后缀：图片/文档/压缩包/音视频
_NON_LIST_EXT = re.compile(
    r"\.(jpe?g|png|gif|webp|svg|bmp|ico|pdf|docx?|xlsx?|pptx?|zip|rar|7z|"
    r"mp4|mp3|wav|avi|mov|css|js|json|xml|txt|exe|apk)$", re.I)

# 列表页常见的路径/查询关键词（只作为加分项，不作为必要条件）
_LIST_HINT = re.compile(
    r"(list|column|category|channel|news|article|index|page|"
    r"liebiao|lanmu|zixun|more)", re.I)


def _norm(url):
    return (url or "").strip().rstrip("/")


def _same_host(a, b):
    try:
        return urlsplit(a).netloc.lower() == urlsplit(b).netloc.lower()
    except Exception:       # noqa: BLE001
        return False


def _visible_text(text):
    return re.sub(r"\s+", "", (text or "")).lower()


# ============================================================
# 1. 下一页
# ============================================================
def _page_no(url):
    """从 URL 里读页码：(参数名, 当前值) 或 (None, None)。"""
    try:
        parts = urlsplit(url or "")
    except Exception:       # noqa: BLE001
        return None, None
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if re.fullmatch(r"\d+", value or "") and re.search(
                r"(page|p|pn|pageno|pageindex|offset|start)$", key, re.I):
            return key, int(value)
    m = re.search(r"/(?:page|p)/(\d+)(?:/|$)", parts.path, re.I)
    if m:
        return "path", int(m.group(1))
    return None, None


def next_page(html, base_url="", current_url="", extra_words=None):
    """
    找下一页。返回 {"url", "strategy", "confidence"}，找不到返回 {}。

    置信度仅用于展示与排序，不参与「是否可信」的判断——
    只要找到就交给调用方，由 `seen` 集合防环、`chain_cap` 防无限翻页。
    """
    cands = parser.anchors(html, base_url or current_url)
    if not cands:
        return {}

    words = tuple(NEXT_WORDS) + tuple(extra_words or ())

    # ① rel=next（a 或 head 里的 link），语义最明确
    for href, _text, rel in cands:
        if rel and "next" in rel.lower().split():
            if href and _norm(href) != _norm(current_url):
                return {"url": href, "strategy": "rel_next", "confidence": 0.95}

    # ② 链接文字命中词表（要求文字很短，避免「下一页的说明」这类正文链接误判）
    best = None
    for href, text, rel in cands:
        if not href or _norm(href) == _norm(current_url):
            continue
        t = _visible_text(text)
        if not t or len(t) > 12:
            continue
        if any(t == w or (len(w) > 1 and t.startswith(w)) for w in words):
            if "nofollow" in (rel or "").lower():
                # nofollow 只表示「别传递权重」，不禁止我们作为分页入口；
                # 但优先级降到②里最低，仍保留，避免死胡同。
                if best is None:
                    best = {"url": href, "strategy": "text_next_nofollow", "confidence": 0.5}
                continue
            return {"url": href, "strategy": "text_next", "confidence": 0.8}
    if best:
        return best

    # ③ 页码递增：当前 URL 有 page=N，页面上存在指向 N+1 的链接
    key, cur = _page_no(current_url)
    if key and cur:
        for href, text, _rel in cands:
            if not href:
                continue
            k2, v2 = _page_no(href)
            if k2 and v2 == cur + 1 and (_visible_text(text) in ("", str(cur + 1))):
                return {"url": href, "strategy": "page_incr", "confidence": 0.6}
    return {}


# ============================================================
# 2. sitemap
# ============================================================
_LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I | re.S)


def sitemap_locs(xml_text):
    """解析 sitemap / sitemapindex，返回 (kind, [loc])。kind ∈ index|urlset|unknown。"""
    text = xml_text or ""
    kind = "unknown"
    if re.search(r"<sitemapindex", text, re.I):
        kind = "index"
    elif re.search(r"<urlset", text, re.I):
        kind = "urlset"
    locs = [re.sub(r"\s+", "", m.group(1)) for m in _LOC_RE.finditer(text)]
    locs = [u for u in locs if u.startswith(("http://", "https://"))]
    return kind, locs


def fetch_text(url, limit_bytes=2_000_000):
    """取文本（sitemap 用）。失败返回 ("", 原因)，不抛异常、不重试。"""
    if requests is None:
        return "", "未安装 requests"
    try:
        resp = requests.get(
            url, headers={"User-Agent": config.USER_AGENT},
            timeout=(config.CONNECT_TIMEOUT, config.READ_TIMEOUT),
            allow_redirects=True, stream=True)
        if resp.status_code != 200:
            return "", "HTTP %d" % resp.status_code
        chunks, total = [], 0
        for chunk in resp.iter_content(65536):
            if not chunk:
                continue
            chunks.append(chunk)
            total += len(chunk)
            if total >= limit_bytes:
                break
        return b"".join(chunks).decode("utf-8", errors="replace"), ""
    except Exception as exc:        # noqa: BLE001
        return "", "获取失败：%s" % exc


def sitemap_candidates(source, robots_policy=None, max_index=5, max_urls=200,
                       fetcher=None):
    """
    从 sitemap 收集候选 URL。返回 {"urls", "sources", "notes"}。

    ★ 只读 sitemap，不抓内容；数量上限防止一个巨型 sitemap 把计划撑爆。
    ★ fetcher 可注入：`(url) -> (text, err)`。走 CollectorAPI 时传的是
      「经 robots/限速/熔断/跨站守卫」的取页函数，sitemap 也不例外；
      不传才退回本模块自带的 fetch_text（仅供离线/测试用）。
    """
    take = fetcher or fetch_text
    base = (source.get("base_url") or "").rstrip("/")
    notes, seen, urls, used = [], set(), [], []

    seeds = []
    if robots_policy is not None:
        seeds.extend(robots_policy.sitemaps or [])
    if not seeds:
        seeds = [urljoin(base + "/", "sitemap.xml")]
    for seed in seeds[:2]:
        text, err = take(seed)
        if err:
            notes.append("%s：%s" % (seed, err))
            continue
        kind, locs = sitemap_locs(text)
        used.append(seed)
        if kind == "index":
            for child in locs[:max_index]:
                ctext, cerr = take(child)
                if cerr:
                    notes.append("%s：%s" % (child, cerr))
                    continue
                used.append(child)
                _ck, clocs = sitemap_locs(ctext)
                for u in clocs:
                    if u not in seen:
                        seen.add(u)
                        urls.append(u)
                if len(urls) >= max_urls:
                    break
        else:
            for u in locs:
                if u not in seen:
                    seen.add(u)
                    urls.append(u)
        if len(urls) >= max_urls:
            break

    return {"urls": urls[:max_urls], "sources": used, "notes": notes,
            "truncated": len(urls) >= max_urls}


# ============================================================
# 3. 栏目候选聚类
# ============================================================
def _prefix_key(url, depth=2):
    try:
        path = urlsplit(url).path or "/"
    except Exception:       # noqa: BLE001
        return ""
    segs = [s for s in path.split("/") if s]
    if len(segs) < depth:
        return ""
    return "/" + "/".join(segs[:depth])


def _parent_path(url):
    try:
        path = urlsplit(url).path or "/"
    except Exception:       # noqa: BLE001
        return ""
    segs = [s for s in path.split("/") if s]
    if not segs:
        return "/"
    return "/" + "/".join(segs[:-1]) + ("/" if len(segs) > 1 else "")


def list_candidates(html, base_url="", current_url="", limit=10, min_cluster=3):
    """
    从页面链接里找「像列表页」的候选：同一路径前缀下挂了多个子链接。

    返回 [{url, score, childCount, hinted, sample}]，按 score 降序。
    ★ 这不是「自动采集范围」——只是给运维一份待确认清单。
    """
    hrefs = parser.anchors(html, base_url or current_url, include_link=False)
    own_host = urlsplit(base_url or current_url).netloc.lower()

    buckets = defaultdict(set)      # prefix -> {url}
    text_hint = defaultdict(bool)
    for href, text, _rel in hrefs:
        if not href or not href.startswith(("http://", "https://")):
            continue
        if urlsplit(href).netloc.lower() != own_host:
            continue
        if _NON_LIST_EXT.search(href):
            continue
        key = _prefix_key(href)
        if not key:
            continue
        buckets[key].add(href)
        if _LIST_HINT.search(href) or re.search(r"(更多|列表|全部|栏目|more|list)", text or "", re.I):
            text_hint[key] = True

    out = []
    for key, urls in buckets.items():
        if len(urls) < min_cluster:
            continue
        # 父路径往往就是列表页本身；没有父路径时退用前缀
        parent = _parent_path(next(iter(urls))) or key
        url = urljoin((base_url or current_url).rstrip("/") + "/", parent.lstrip("/"))
        score = len(urls) + (5 if text_hint.get(key) else 0)
        out.append({
            "url": url,
            "score": score,
            "childCount": len(urls),
            "hinted": bool(text_hint.get(key)),
            "sample": sorted(urls)[:3],
        })
    out.sort(key=lambda x: (-x["score"], x["url"]))
    return out[:limit]


def summarize(cands):
    """给前端/命令行用的一句话摘要。"""
    if not cands:
        return "未发现候选"
    return "发现 %d 个候选（最高分 %d，子链接 %d 条）" % (
        len(cands), cands[0]["score"], cands[0]["childCount"])
