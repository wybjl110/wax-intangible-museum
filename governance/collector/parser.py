# -*- coding: utf-8 -*-
"""
自适应解析器
============================================================
目标：新增源站尽量只写配置，不写代码；配置缺失时也能从通用网页信号里
抽取可用字段，并如实标出置信度与缺口。

三层抽取顺序：
  1. 显式配置  field_map_json 里的 CSS 选择器 / 属性 / 正则
  2. 结构化信号 JSON-LD、OpenGraph、meta、title/h1
  3. 启发式   中文标签（民族/地区/工艺/寓意）、首段正文、图片回退

输出约定：
  normalized_json 除业务字段外，带 parser 元数据：
    engine / profile / field_confidence / missing / low_confidence /
    strategies / dynamic_shell / text_length / script_count
  —— 不虚构结果：没抽到就是空，低置信度明确标出，交给规则层与人工核验。

兼容旧配置：
  {"name": "h1", "image": "img@src"}
以及新配置：
  {"profile": "museum",
   "fields": {
      "name": {"selector": "h1", "required": true},
      "image": {"selector": "meta[property='og:image']", "attr": "content"}
   }}
字段值写 `false` 表示**禁止自适应回退**（页面只有站徽这类装饰图时用它留空，
别把错图写进库）；该清单记在 parser.disabled_fields 里，便于事后核查。
写 `{"no_fallback": true}` 则是「显式选择器抽到就用、抽不到就空」，同样禁回退。

字段级修饰（`_extract_explicit`）：
  join: true       多个节点文本拼起来 —— 正文常被拆成 N 个 <p>，
                   只取第一个 <p> 往往拿到的是图片段落的空文本
  from: "url"      对页面地址做 pattern 提取 —— 栏目/编号只存在于 URL 里，
                   页面上没有任何元素能选（如丝绸博物馆的 /mzx/info_24.aspx）
  map: {原值: 译名}  提取结果做字典翻译（/zf/ → 服饰），未命中保留原值
"""
import json
import os
import re
from html.parser import HTMLParser
from urllib.parse import urljoin

_HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLES_DIR = os.path.join(_HERE, "samples")

_RESERVED = {"profile", "fields", "patterns", "license_keywords", "version", "engine"}
_LABEL_FIELDS = ("ethnicity", "region", "category", "craft", "meaning", "features")

ETHNIC_RE = re.compile(r"(?:民族|族属|所属民族)\s*[:：]\s*([\u4e00-\u9fa5]{1,8}族)")
REGION_RE = re.compile(
    r"(?:地区|地域|产地|流传地区|分布地区)\s*[:：]\s*([\u4e00-\u9fa5]{2,24}(?:省|市|县|区|州|旗)?)")
CATEGORY_RE = re.compile(r"(?:类别|分类|品类)\s*[:：]\s*([^\s，。；;]{2,20})")
CRAFT_RE = re.compile(r"(?:工艺|技法|绣法|织法|技艺)\s*[:：]\s*([^\s，。；;]{2,20})")
MEANING_RE = re.compile(r"(?:寓意|象征|纹样寓意)\s*[:：]\s*([^。\n]{4,300})")
FEATURES_RE = re.compile(r"(?:特征|纹样特征|元素)\s*[:：]\s*([^。\n]{3,300})")
ANY_ETHNIC_RE = re.compile(r"([\u4e00-\u9fa5]{1,8}族)")
LICENSE_PUBLIC_RE = re.compile(
    r"(CC0|公有领域|公共领域|public\s*domain|creativecommons\.org/publicdomain)", re.I)
LICENSE_LIMITED_RE = re.compile(
    r"(CC\s*BY|creativecommons\.org/licenses/|署名|授权|许可|使用许可|已获授权)", re.I)
LICENSE_FORBIDDEN_RE = re.compile(r"(版权所有|all\s*rights\s*reserved|禁止转载|未经许可)", re.I)
DYNAMIC_HINT_RE = re.compile(
    r"(enable\s+javascript|requires\s+javascript|请开启\s*javascript|启用\s*javascript|需要\s*javascript)",
    re.I)


class _DOM(HTMLParser):
    """极简 DOM：支持 tag / .class / #id / [attr=value] / 后代选择器。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = {"tag": "#root", "attrs": {}, "children": [], "text": [], "parent": None}
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": dict(attrs), "children": [], "text": [],
                "parent": self.stack[-1]}
        self.stack[-1]["children"].append(node)
        if tag not in ("img", "br", "hr", "meta", "link", "input", "source"):
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        self.stack[-1]["text"].append(data)

    def text_of(self, node):
        parts = list(node["text"])
        for c in node["children"]:
            parts.append(self.text_of(c))
        return _clean(" ".join(parts))

    def all_text(self):
        return self.text_of(self.root)


_MATCH_RE = re.compile(
    r"""^([a-zA-Z0-9]+)?
        (?:\#([\w-]+))?
        (?:\.([\w-]+))?
        (?:\[([\w:-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\])?$""",
    re.X)


def _clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _match_simple(node, token):
    m = _MATCH_RE.match((token or "").strip())
    if not m:
        return False
    tag, cid, cls, attr_name, qv1, qv2, bare = m.groups()
    if tag and node["tag"] != tag:
        return False
    attrs = node["attrs"]
    if cid and attrs.get("id") != cid:
        return False
    if cls and cls not in (attrs.get("class") or "").split():
        return False
    if attr_name:
        if attr_name not in attrs:
            return False
        expected = qv1 if qv1 is not None else (qv2 if qv2 is not None else bare)
        if expected is not None and expected != "" and attrs.get(attr_name) != expected:
            return False
    return True


def _walk(node):
    """迭代深度优先，避免超深 DOM 触发递归上限。"""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current["children"]))


def _select_nodes(dom, selector):
    tokens = (selector or "").strip().split()
    if not tokens:
        return []
    candidates = [dom.root]
    for tok in tokens:
        nxt = []
        for c in candidates:
            for d in _walk(c):
                if d is not c and _match_simple(d, tok):
                    nxt.append(d)
        candidates = nxt
        if not candidates:
            return []
    return candidates


def select(dom, selector):
    """返回首个匹配节点的文本。"""
    nodes = _select_nodes(dom, selector)
    return dom.text_of(nodes[0]) if nodes else ""


def select_attr(dom, selector, attr):
    nodes = _select_nodes(dom, selector)
    return (nodes[0]["attrs"].get(attr, "") if nodes else "")


def find_link(html, selector, base_url=""):
    """按选择器取「下一页」等超链接的绝对地址。

    分页发现专用：只读 href，不执行脚本；解析失败返回空串由调用方停止翻页。
    """
    selector = (selector or "").strip()
    if not selector or not html:
        return ""
    dom = _DOM()
    try:
        dom.feed(html)
    except Exception:      # noqa: BLE001
        return ""
    href = select_attr(dom, selector, "href").strip()
    if not href or href.startswith("#") or href.lower().startswith("javascript:"):
        return ""
    return _ensure_url(base_url, href)


def anchors(html, base_url="", include_link=True):
    """
    提取页面里的超链接：[(href_绝对地址, 可见文本, rel)]。

    供「下一页」启发式与「栏目候选聚类」使用。
    ★ 只解析静态 HTML，不执行任何脚本 —— 和 find_link 同一条底线：
      能用 CSS 选择器精确指定的场景优先走 find_link，这里只做**兜底发现**。
    """
    if not html:
        return []
    dom = _DOM()
    try:
        dom.feed(html)
    except Exception:      # noqa: BLE001
        return []
    out = []
    for node in _walk(dom.root):
        tag = node["tag"]
        if tag == "a":
            pass
        elif tag == "link" and include_link:
            pass
        else:
            continue
        href = (node["attrs"].get("href") or "").strip()
        if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:")):
            continue
        text = dom.text_of(node) if tag == "a" else ""
        out.append((_ensure_url(base_url, href), text, (node["attrs"].get("rel") or "").strip()))
    return out


def _meta(dom, key):
    """按 property/name/itemprop 读 meta content。"""
    for attr in ("property", "name", "itemprop"):
        value = select_attr(dom, 'meta[%s="%s"]' % (attr, key), "content")
        if value:
            return _clean(value)
    return ""


def _first(candidates):
    """candidates: [(value, confidence, strategy), ...]；返回首个非空。"""
    for value, conf, strategy in candidates:
        if str(value or "").strip():
            return _clean(value), float(conf), strategy
    return "", 0.0, ""


def _ensure_url(base, value):
    value = _clean(value)
    if not value or value.startswith(("data:", "blob:")):
        return ""
    if value.startswith("//"):
        return "https:" + value
    try:
        return urljoin(base or "", value)
    except Exception:       # noqa: BLE001
        return value


def _jsonld_objects(dom):
    for node in _walk(dom.root):
        if node["tag"] != "script":
            continue
        if "ld+json" not in (node["attrs"].get("type") or "").lower():
            continue
        raw = dom.text_of(node)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:       # noqa: BLE001
            continue
        yield from _flatten_jsonld(data)


def _flatten_jsonld(obj):
    if isinstance(obj, list):
        for item in obj:
            yield from _flatten_jsonld(item)
    elif isinstance(obj, dict):
        yield obj
        graph = obj.get("@graph")
        if isinstance(graph, list):
            for item in graph:
                yield from _flatten_jsonld(item)


def _jsonld_text(value):
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, list):
        for item in value:
            text = _jsonld_text(item)
            if text:
                return text
    if isinstance(value, dict):
        for key in ("name", "@value", "url", "contentUrl", "text"):
            text = _jsonld_text(value.get(key))
            if text:
                return text
    return ""


def _jsonld_image(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        for item in value:
            got = _jsonld_image(item)
            if got:
                return got
    if isinstance(value, dict):
        for key in ("url", "contentUrl", "thumbnailUrl", "@id"):
            got = _jsonld_image(value.get(key))
            if got:
                return got
    return ""


def _license_from_text(text):
    """只做类型识别，不替代授权凭据；返回值同时带证据片段。"""
    text = _clean(text)
    if not text:
        return "", ""
    if LICENSE_FORBIDDEN_RE.search(text):
        return "forbidden", text[:160]
    if LICENSE_PUBLIC_RE.search(text):
        return "public", text[:160]
    if LICENSE_LIMITED_RE.search(text):
        return "limited", text[:160]
    return "", ""


def _dynamic_shell(dom, html, text):
    scripts = sum(1 for n in _walk(dom.root) if n["tag"] == "script")
    hint = bool(DYNAMIC_HINT_RE.search(html or ""))
    return bool(hint or (len(text) < 200 and scripts >= 3)), scripts


def _extract_explicit(dom, spec, base_url):
    """执行一条显式配置；返回 (value, confidence, strategy)。

    三种取值来源：
      selector        —— 元素文本（默认）
      selector@attr   —— 元素属性
      from: "url"     —— **对页面地址**做 pattern 提取（栏目/编号这类
                         只存在于 URL 里的信息，页面上根本没有可选的元素）
    通用修饰：
      join: true      —— 把匹配到的**所有**节点文本拼起来（正文常被拆成多个 <p>）
      map: {原值: 译名} —— 提取结果做字典翻译，未命中保留原值
    """
    if isinstance(spec, list):
        for item in spec:
            value, conf, strategy = _extract_explicit(dom, item, base_url)
            if value:
                return value, conf, strategy
        return "", 0.0, ""

    if isinstance(spec, str):
        selector, attr, pattern = spec, "", ""
        join, mapping, source = False, {}, ""
    elif isinstance(spec, dict):
        selector = spec.get("selector") or ""
        attr = spec.get("attr") or ""
        pattern = spec.get("pattern") or ""
        join = bool(spec.get("join"))
        mapping = spec.get("map") if isinstance(spec.get("map"), dict) else {}
        source = str(spec.get("from") or "").strip().lower()
        if not selector and spec.get("selectors"):
            return _extract_explicit(dom, spec.get("selectors"), base_url)
    else:
        return "", 0.0, ""

    if source == "url":
        value = _clean(base_url)
        if pattern and value:
            try:
                m = re.search(pattern, value, re.S)
                value = (m.group(1) if m and m.groups() else (m.group(0) if m else ""))
            except re.error:
                pass
        if value and mapping:
            value = str(mapping.get(value, value))
        return value, (0.95 if value else 0.0), ("url:" + pattern if pattern else "url")

    if not selector:
        return "", 0.0, ""
    if "@" in selector and not attr:
        selector, attr = selector.rsplit("@", 1)
    if join:
        parts = []
        for node in _select_nodes(dom, selector):
            text = _clean(node["attrs"].get(attr, "") if attr else dom.text_of(node))
            if text:
                parts.append(text)
        value = _clean(" ".join(parts))
    else:
        value = select_attr(dom, selector, attr) if attr else select(dom, selector)
    value = _clean(value)
    if pattern and value:
        try:
            m = re.search(pattern, value, re.S)
            value = (m.group(1) if m and m.groups() else (m.group(0) if m else ""))
        except re.error:
            pass
    if value and mapping:
        value = str(mapping.get(value, value))
    if value and attr in ("src", "href", "content", "data-src", "data-original"):
        value = _ensure_url(base_url, value)
    return value, (0.95 if value else 0.0), ("selector:" + selector + (("@" + attr) if attr else ""))


def _adaptive_extract(dom, html, base_url):
    """通用网页信号抽取；返回 {field: (value, confidence, strategy)}。"""
    text = dom.all_text()
    out = {}

    # JSON-LD 先取一份，字段最稳定
    ld_name = ld_desc = ld_image = ld_license = ld_region = ""
    ld_keywords = ""
    for obj in _jsonld_objects(dom):
        if not ld_name:
            ld_name = _jsonld_text(obj.get("name") or obj.get("headline"))
        if not ld_desc:
            ld_desc = _jsonld_text(obj.get("description"))
        if not ld_image:
            ld_image = _jsonld_image(obj.get("image") or obj.get("thumbnailUrl"))
        if not ld_license:
            ld_license = _jsonld_text(obj.get("license") or obj.get("usageTerms")
                                      or obj.get("copyrightNotice"))
        if not ld_region:
            ld_region = _jsonld_text(obj.get("spatialCoverage")
                                     or obj.get("contentLocation")
                                     or obj.get("locationCreated"))
        if not ld_keywords:
            ld_keywords = _jsonld_text(obj.get("keywords"))

    out["name"] = _first([
        (ld_name, 0.85, "jsonld:name"),
        (select(dom, "h1"), 0.78, "h1"),
        (_meta(dom, "og:title"), 0.76, "meta:og:title"),
        (select(dom, "title"), 0.62, "title"),
    ])
    out["description"] = _first([
        (ld_desc, 0.82, "jsonld:description"),
        (_meta(dom, "description"), 0.78, "meta:description"),
        (_meta(dom, "og:description"), 0.76, "meta:og:description"),
        (select(dom, "p"), 0.52, "first:p"),
    ])
    image, img_conf, img_src = _first([
        (_meta(dom, "og:image"), 0.84, "meta:og:image"),
        (_meta(dom, "twitter:image"), 0.82, "meta:twitter:image"),
        (ld_image, 0.80, "jsonld:image"),
        (select_attr(dom, "img", "data-src"), 0.55, "img:data-src"),
        (select_attr(dom, "img", "src"), 0.50, "img:src"),
    ])
    if image:
        out["image"] = (_ensure_url(base_url, image), img_conf, img_src)

    ethnic = _first([
        (ETHNIC_RE.search(text).group(1) if ETHNIC_RE.search(text) else "", 0.68, "label:ethnicity"),
        (ANY_ETHNIC_RE.search(ld_keywords).group(1) if ANY_ETHNIC_RE.search(ld_keywords) else "", 0.55,
         "jsonld:keywords"),
    ])
    if ethnic[0]:
        out["ethnicity"] = ethnic

    region = _first([
        (REGION_RE.search(text).group(1) if REGION_RE.search(text) else "", 0.66, "label:region"),
        (ld_region, 0.58, "jsonld:location"),
    ])
    if region[0]:
        out["region"] = region

    category = _first([
        (CATEGORY_RE.search(text).group(1) if CATEGORY_RE.search(text) else "", 0.58, "label:category"),
    ])
    if category[0]:
        out["category"] = category

    craft = _first([
        (CRAFT_RE.search(text).group(1) if CRAFT_RE.search(text) else "", 0.58, "label:craft"),
    ])
    if craft[0]:
        out["craft"] = craft

    meaning = _first([
        (MEANING_RE.search(text).group(1) if MEANING_RE.search(text) else "", 0.56, "label:meaning"),
    ])
    if meaning[0]:
        out["meaning"] = meaning

    features = _first([
        (FEATURES_RE.search(text).group(1) if FEATURES_RE.search(text) else "", 0.54, "label:features"),
    ])
    if features[0]:
        out["features"] = features

    # 授权：只认显式 meta/JSON-LD 作为 license_type；正文关键词只做证据提示。
    license_value = _first([
        (ld_license, 0.80, "jsonld:license"),
        (_meta(dom, "license"), 0.78, "meta:license"),
        (_meta(dom, "copyright"), 0.64, "meta:copyright"),
    ])
    if license_value[0]:
        lic_type, evidence = _license_from_text(license_value[0])
        if lic_type:
            out["license_type"] = (lic_type, license_value[1], license_value[2])
            out["license_note"] = ("页面授权声明：%s" % evidence, license_value[1], license_value[2])
        out["license_evidence"] = (license_value[0][:160], license_value[1], license_value[2])
    else:
        lic_type, evidence = _license_from_text(text[:4000])
        if lic_type:
            # 不直接当授权结论，只作为人工核验线索
            out["license_evidence"] = (evidence, 0.40, "text:license-hint")
            out["license_guess"] = (lic_type, 0.40, "text:license-hint")

    return out


def parse_html(html, field_map, url=""):
    """解析 HTML；返回业务字段 + parser 元数据。

    field_map 支持旧版 {字段: 选择器} 与新版 {profile, fields:{...}}。
    """
    dom = _DOM()
    try:
        dom.feed(html or "")
    except Exception:       # noqa: BLE001
        # 极端畸形 HTML 不应让整条采集失败；保留空 DOM 并交给人工
        dom = _DOM()

    field_map = field_map if isinstance(field_map, dict) else {}
    profile = str(field_map.get("profile") or "adaptive")
    raw_fields = field_map.get("fields")
    if isinstance(raw_fields, dict):
        fields_spec = raw_fields
    else:
        fields_spec = {k: v for k, v in field_map.items()
                       if not str(k).startswith("_") and k not in _RESERVED}

    # 禁用自适应回退的两种写法：
    #   "image": false                          —— 整字段交给显式配置（此处等于留空）
    #   "description": {..., "no_fallback": true} —— 显式选择器抽到就用，抽不到就空
    # 用途：源站页面根本没有可用图（只有站徽/装饰图），或自适应只会抽到站点模板
    # 文案时，与其把错数据写进库，不如明确留空交给人工。
    disabled = set()
    no_fallback = set()
    for key, spec in fields_spec.items():
        if spec is False:
            disabled.add(key)
        elif isinstance(spec, dict) and spec.get("no_fallback"):
            no_fallback.add(key)

    # ★ 字段「不适用」声明：源站业务上根本没有这个字段，不是我们没抽到。
    #   例：中国丝绸博物馆的中国历代/西方丝绸文物，没有「民族」「产地」概念；
    #   硬要它填就是编数据，判它「必填缺失」则是拿质量闸门当站点否决器。
    #   声明后：① 不进 parser.missing / low_confidence；② 不交自适应回退
    #   （避免页脚文案被塞进这个字段）；③ 规则层 R3 跳过该字段的必填校验。
    #   字段选择器照常运行 —— 能抽到就填上（民族学栏目确实有民族）。
    na_spec = field_map.get("__not_applicable__")
    if na_spec is None and isinstance(raw_fields, dict):
        na_spec = raw_fields.get("__not_applicable__")
    na = set()
    if isinstance(na_spec, (list, tuple, set)):
        na = {str(x).strip() for x in na_spec if str(x).strip()}

    skip_adaptive = disabled | no_fallback | na

    out = {}
    confidence = {}
    strategies = {}
    for field, spec in fields_spec.items():
        value, conf, strategy = _extract_explicit(dom, spec, url)
        if value:
            out[field] = value
            confidence[field] = conf
            strategies[field] = strategy

    adaptive = _adaptive_extract(dom, html or "", url)
    for field, triple in adaptive.items():
        if field in skip_adaptive:
            continue
        value, conf, strategy = triple
        if value and not str(out.get(field, "")).strip():
            out[field] = value
            confidence[field] = conf
            strategies[field] = strategy

    # 图片字段统一转绝对地址（显式配置可能给相对路径）
    if out.get("image"):
        out["image"] = _ensure_url(url, out["image"])

    text = dom.all_text()
    dynamic, script_count = _dynamic_shell(dom, html or "", text)
    required = tuple(f for f in ("name", "ethnicity", "region") if f not in na)
    missing = [f for f in required if not str(out.get(f, "")).strip()]
    low_confidence = [f for f in required
                      if f not in missing and confidence.get(f, 0) < 0.55]

    out["parser"] = {
        "engine": "adaptive-v2",
        "profile": profile,
        "url": url,
        "dynamic_shell": dynamic,
        "text_length": len(text),
        "script_count": script_count,
        "field_confidence": {k: round(v, 3) for k, v in confidence.items()},
        "strategies": strategies,
        "disabled_fields": sorted(disabled),
        "no_fallback_fields": sorted(no_fallback),
        "not_applicable_fields": sorted(na),
        "missing": missing,
        "low_confidence": low_confidence,
    }
    # 顶层也留一份：规则层直接读 normalized.not_applicable，不必再翻 parser 元数据
    if na:
        out["not_applicable"] = sorted(na)
    return out


def load_sample(sample_file):
    """读取演示样本 JSON（必须显式标注 sample:true，防止被当成真实采集）。"""
    path = sample_file if os.path.isabs(sample_file) else os.path.join(SAMPLES_DIR, sample_file)
    with open(path, "r", encoding="utf-8") as fp:
        data = json.load(fp)
    if data.get("sample") is not True:
        raise ValueError("样本文件必须含 \"sample\": true 标记，禁止伪装为真实采集数据")
    return data.get("items", [])
