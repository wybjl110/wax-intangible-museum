# -*- coding: utf-8 -*-
"""
索引展开（list feed）
============================================================
问题：`_ingest_one` 是「1 个 URL = 1 条记录」。官方站的真实结构却是
「1 个列表/索引页 → N 个详情页」，于是手工往 `list_urls_json` 里贴详情 URL
成为唯一途径，几百条就封顶。

本模块只做一件事：**把索引页解析成一批详情 URL**。
  · 不抓网、不落库、不脱敏 —— 纯函数，便于离线自检。
  · 产出的仍是普通详情 URL，后续照样走 `_ingest_one` 的
    脱敏 / 快照 / 内容哈希 / 配额链路，口径与手工贴 URL 完全一致。

两种形态（站点差异全部在 `crawl_source.list_json` 里）：
  json  —— 索引是接口：`items_path` 取数组，`id_field` 取主键，
           `item_url` 模板拼详情地址（如 ihchina 的 /project_details/{id}.html）。
           列表项自带正文也别指望，仍要抓详情页。
  html  —— 索引是静态列表页：`link_pattern` 对绝对 href 做正则筛选。

★ 页码配置是「索引页自己的翻页」，与 `paging_json`（详情地址翻页）互不干扰：
  开启 list_json 后，`list_urls_json` 里的每个入口都按索引处理，
  不再走 expand_pages，否则会把索引页当成一条记录来解析。

配置示例（ihchina）：
  {"kind": "json", "items_path": "list", "id_field": "id",
   "item_url": "https://www.ihchina.cn/project_details/{id}.html",
   "page_param": "p", "page_from": 1, "page_to": "auto", "max_items": 500}
"""
import json
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

DEFAULT_MAX_ITEMS = 500
KINDS = ("none", "json", "html")

# 「末页」锚文本：静态列表页唯一天然携带总页数的地方
_LAST_TEXTS = ("末页", "尾页", "最后一页", "last", "lastpage")
# 没有「末页」锚点时看页码条文案：`共 87 条信息……共 10 页`
_TOTAL_PAGES_RE = re.compile(r"共\s*(\d+)\s*页")


def _load(raw):
    """list_json 可能已是 dict（repo 层解析过）或 JSON 字符串。"""
    if isinstance(raw, dict):
        return raw
    try:
        val = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return val if isinstance(val, dict) else {}


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def config(source):
    """归一 list 配置；kind=none 表示不启用索引展开。"""
    raw = _load((source or {}).get("list_json"))
    kind = str(raw.get("kind") or "none").strip().lower()
    if kind not in KINDS:
        kind = "none"
    page_to = raw.get("page_to")
    if str(page_to).strip().lower() in ("auto", "none", ""):
        page_to = None            # 交给发现：抓到 total_pages 再定
    else:
        page_to = _int(page_to, None)
    return {
        "kind": kind,
        "items_path": str(raw.get("items_path") or "list").strip(),
        "id_field": str(raw.get("id_field") or "id").strip(),
        "url_field": str(raw.get("url_field") or "").strip(),
        "item_url": str(raw.get("item_url") or "").strip(),
        "link_pattern": str(raw.get("link_pattern") or "").strip(),
        "page_url": str(raw.get("page_url") or "").strip(),
        "page_param": str(raw.get("page_param") or "").strip(),
        "page_from": max(0, _int(raw.get("page_from"), 1)),
        "page_to": page_to,
        "max_items": max(1, _int(raw.get("max_items"), DEFAULT_MAX_ITEMS)),
    }


def enabled(source):
    return config(source)["kind"] != "none"


def _with_page(url, param, value):
    """给 URL 换页码参数，去掉同名旧参数保证幂等。"""
    if not param:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    query.append((param, str(value)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def page_urls(cfg, entry, page_to=None):
    """索引页自己的页码列表。

    `page_to` 为 None 且未配置 end 时**只返回入口页**——
    绝大多数站的总页数要等第一页的 total 才知道，凭空猜页码只会制造 404。
    """
    entry = (entry or "").strip()
    if not entry or cfg["kind"] == "none":
        return [entry] if entry else []
    start = max(0, cfg["page_from"])
    end = page_to if page_to is not None else cfg["page_to"]
    if end is None:
        end = start
    if end < start:
        return [entry]
    urls = []
    for page_no in range(start, end + 1):
        if cfg["page_url"]:
            urls.append(_fill_page_url(cfg["page_url"], page_no, entry))
        elif cfg["page_param"]:
            urls.append(_with_page(entry, cfg["page_param"], page_no))
        else:
            urls.append(entry)
            break                     # 没有模板也没有页码参数 = 单页索引
    return urls


def _entry_stem(entry):
    """`/appreciation-1.html` → `/appreciation-1`。

    路径式分页（`appreciation-1-2.html`）的栏目名里已经带了页码位置，
    只靠 `{page}` 拼不出来，必须把入口自身的「去掉扩展名的路径」喂进模板。
    """
    path = urlsplit(entry or "").path or ""
    head, _, tail = path.rpartition("/")
    if "." in tail:
        tail = tail.rsplit(".", 1)[0]
    return head + "/" + tail


def _fill_page_url(template, page_no, entry):
    """填 `{page}` / `{stem}`；相对结果按入口地址补全主机。"""
    url = (str(template)
           .replace("{page}", str(page_no))
           .replace("{stem}", _entry_stem(entry)))
    if url.startswith(("http://", "https://", "//")):
        return url
    return urljoin(entry, url)


def _page_no_of(href, cfg):
    """从一个「末页」链接里反解出页码；解不出返回 0。"""
    if cfg["page_url"] and "{page}" in cfg["page_url"]:
        rx = re.escape(cfg["page_url"]).replace(re.escape("{page}"), r"(\d+)")
        rx = rx.replace(re.escape("{stem}"), r"[^?\s#]+")
        try:
            m = re.search(rx, href)
        except re.error:
            m = None
        return _int(m.group(1), 0) if m else 0
    if cfg["page_param"]:
        try:
            query = dict(parse_qsl(urlsplit(href).query))
        except ValueError:
            return 0
        return _int(query.get(cfg["page_param"]), 0)
    return 0


def total_pages(text, cfg, base_url=""):
    """读总页数；读不到就返回 None（调用方只采当前页）。

    json —— 接口自己的 `links.total_pages`，最可靠。
    html —— 只能靠页脚的「末页」锚点。**只认末页**：
            页码条里还有「下一页」，那是当前页+1，当成总页数会少采一大截。
    """
    if cfg["kind"] == "json":
        try:
            data = json.loads(text or "")
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        links = data.get("links")
        if isinstance(links, dict):
            for key in ("total_pages", "totalPages"):
                n = _int(links.get(key), 0)
                if n > 0:
                    return n
        for key in ("total_pages", "totalPages", "pages"):
            n = _int(data.get(key), 0)
            if n > 0:
                return n
        return None
    if cfg["kind"] != "html":
        return None
    from . import parser           # 延迟导入：parser 不认识 listfeed，无环
    for href, label, _rel in parser.anchors(text, base_url=base_url):
        if re.sub(r"\s+", "", label or "").lower() not in _LAST_TEXTS:
            continue
        n = _page_no_of(href, cfg)
        if n > 0:
            return n
    # 很多老站在页码条里只写「共 10 页」，不提供「末页」链接
    m = _TOTAL_PAGES_RE.search(text or "")
    if not m:
        return None
    return _int(m.group(1), 0) or None


def _dig(node, path):
    """按 a.b.c 取嵌套字段；数组用数字下标。"""
    for part in [p for p in str(path or "").split(".") if p]:
        if isinstance(node, list):
            idx = _int(part, -1)
            if idx < 0 or idx >= len(node):
                return None
            node = node[idx]
        elif isinstance(node, dict):
            node = node.get(part)
        else:
            return None
    return node


def items(text, cfg, base_url=""):
    """把索引响应解析成详情 URL 列表（去重、保序）。"""
    if cfg["kind"] == "json":
        return _items_json(text, cfg)
    if cfg["kind"] == "html":
        return _items_html(text, cfg, base_url)
    return []


def _items_json(text, cfg):
    try:
        data = json.loads(text or "")
    except (TypeError, ValueError):
        return []
    rows = _dig(data, cfg["items_path"])
    if not isinstance(rows, list):
        return []
    urls, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = ""
        if cfg["url_field"]:
            url = str(row.get(cfg["url_field"]) or "").strip()
        if not url and cfg["item_url"]:
            key = row.get(cfg["id_field"])
            if key in (None, ""):
                continue
            url = cfg["item_url"].replace("{id}", str(key).strip())
        if not url or url in seen:
            continue
        seen.add(url)
        urls.append(url)
        if len(urls) >= cfg["max_items"]:
            break
    return urls


def is_item_url(url, cfg):
    """这条 URL 是不是**详情页**（而不是索引页）。

    判据按配置形态取：
      · html 索引 → 命中 `link_pattern`
      · json 索引 → 命中 `item_url` 模板（`{id}` 按「一段路径」处理）
    用途是把「管理员显式给出的详情 URL」和「入口索引页」分开 —— 索引模式下
    两者混在同一个 urls 参数里，全部当索引入口展开会让详情页 100% 抽不到链接
    （实测 12 条 index_failed、0 产出，且只在 task 里记失败，看着像「跑了但没数据」）。
    判不出来就返回 False：宁可当索引页（会被 index_failed 记下来），
    也不能把栏目首页当成一条记录入库。
    """
    if not url:
        return False
    cfg = cfg or {}
    pattern = str(cfg.get("link_pattern") or "").strip()
    if pattern:
        try:
            return bool(re.search(pattern, str(url)))
        except re.error:
            return False
    tmpl = str(cfg.get("item_url") or "").strip()
    if tmpl:
        parts = re.split(r"\{[A-Za-z_]\w*\}", tmpl)
        if len(parts) > 1:
            rx = "[^/?#]+".join(re.escape(p) for p in parts)
            try:
                return bool(re.fullmatch(rx, str(url)))
            except re.error:
                return False
    return False


def _items_html(text, cfg, base_url):
    from . import parser           # 延迟导入：parser 不认识 listfeed，无环
    try:
        rx = re.compile(cfg["link_pattern"]) if cfg["link_pattern"] else None
    except re.error:
        return []
    if not rx:
        return []
    urls, seen = [], set()
    for href, _text, _rel in parser.anchors(text, base_url=base_url):
        if not rx.search(href) or href in seen:
            continue
        seen.add(href)
        urls.append(href)
        if len(urls) >= cfg["max_items"]:
            break
    return urls
