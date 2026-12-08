# -*- coding: utf-8 -*-
"""
采集数据脱敏
============================================================
原则：
1. **入库前脱敏**，不是页面展示时才遮罩；快照、normalized_json、审计 detail 都不留原文。
2. 脱敏后仍保留合规信号：把命中的类型与盐化指纹写回 normalized_json，
   让 R7 继续硬拒/转人工，不会因为看不到原文而漏判。
3. 只存指纹不存原文：SHA-256(GOV_PII_SALT + 原始命中值)，盐不入库。
4. 规则可解释：每个命中项都有 type 与 hash 前缀，便于事后举证与去重。

覆盖：手机号、固定电话、身份证、银行卡、邮箱、QQ、微信、详细地址、
联系人姓名、经纬度、URL 敏感查询参数（token/key/password/phone 等）。
"""
import datetime
import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .. import config

# URL 查询参数中需要抹除的敏感键（大小写不敏感）
SENSITIVE_QUERY_KEYS = {
    "token", "access_token", "refresh_token", "key", "apikey", "api_key",
    "sig", "signature", "password", "pwd", "secret", "phone", "mobile",
    "email", "idcard", "id_card", "contact", "code", "ticket",
}

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def _coord_repl(m):
    """坐标降精度到 2 位（约公里级），保留地域大意但不暴露精确点位。"""
    lat = round(float(m.group(1)), 2)
    lon = round(float(m.group(2)), 2)
    return "%s, %s" % (lat, lon)


def _luhn_ok(digits):
    """银行卡号校验位（Luhn）。"""
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if i % 2:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _card_repl(m):
    """16-19 位连续数字：只有过 Luhn 校验才当卡号。

    ★ 真卡号必然满足 Luhn；而项目编号、备案号、资产号这类长数字只有约 1/10 通过，
      用校验位把误伤压下去。代价是刻意伪造的假卡号会漏 —— 对「原文不落库」的目标
      可以接受，因为漏判的是本来就不算 PII 的伪造值。
    返回 None 表示「不算命中」，调用方不会记 finding、也不做替换。
    """
    raw = m.group(0)
    return "[卡号已脱敏]" if _luhn_ok(raw) else None


# 顺序敏感：身份证/手机号要排在银行卡前；QQ/微信要排在通用长数字前。
def _idcard_ok(raw):
    """18 位身份证：校验位 + 出生日期双重判定。

    ★ 只凭「18 位数字」就判身份证会大面积误伤：站点里的图片文件名
      （201711141339253925.png）、资源版本号、备案编号全是 18 位数字，
      结果是每条记录都被 R7 判成「含身份证」直接硬拒。
    ★ 真身份证满足 GB 11643 的 mod 11-2 校验位，且第 7-14 位是合法出生日期；
      两条同时成立才认。代价是刻意编造的假证号会漏 —— 与银行卡 Luhn 同一取舍：
      漏掉的本来就是不指向真实个人的值。
    """
    digits = str(raw or "").strip().upper()
    if len(digits) != 18:
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    total = sum(int(ch) * w for ch, w in zip(digits[:17], weights) if ch.isdigit())
    if not digits[:17].isdigit():
        return False
    if "10X98765432"[total % 11] != digits[17]:
        return False
    try:
        birth = datetime.datetime.strptime(digits[6:14], "%Y%m%d")
    except ValueError:
        return False
    return datetime.datetime(1900, 1, 1) <= birth <= datetime.datetime.now()


def _idcard_repl(m):
    """返回 None 表示「不算命中」：正则命中但校验不过，原样保留。"""
    return "[身份证已脱敏]" if _idcard_ok(m.group(0)) else None


_PATTERNS = [
    # ★ 数字类规则的边界必须排除「路径/文件名」上下文，且 `\w` 不能直接用：
    #   Python 的 `\w` 含中文，「卡号4111…」前面是「号」也会被判成边界内而漏脱敏。
    #   这里显式写 ASCII 字母数字下划线 + 路径分隔符：
    #   · `20210918093517727.png` 这类时间戳文件名不再被当身份证/银行卡
    #     （后者约 1/10 概率过 Luhn），否则图片地址被改成 `/[卡号已脱敏].png`；
    #   · `卡号4111111111111111` 这种紧贴中文的仍能正常脱敏。
    ("身份证", re.compile(r"(?<![0-9A-Za-z_/.-])\d{17}[\dXx](?![0-9A-Za-z_/.])"), _idcard_repl),
    ("手机号", re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d{9}(?!\d)"), "[手机号已脱敏]"),
    ("银行卡", re.compile(r"(?<![0-9A-Za-z_/.-])\d{16,19}(?![0-9A-Za-z_/.])"), _card_repl),
    ("固定电话", re.compile(r"(?<!\d)0\d{2,3}-?\d{7,8}(?!\d)"), "[电话已脱敏]"),
    ("邮箱", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[邮箱已脱敏]"),
    ("QQ", re.compile(r"(?:QQ|qq|Qq|扣扣)[:：]?\s*\d{5,11}"), "[QQ已脱敏]"),
    ("微信", re.compile(r"(?:微信|weixin|WEIXIN|Weixin|wx|WX)[:：]?\s*[A-Za-z0-9_-]{5,20}"), "[微信已脱敏]"),
    ("详细地址", re.compile(
        r"(?:详细地址|住址|地址)[:：]?\s*[\u4e00-\u9fa5]{2,8}(?:省|市|县|区)[\u4e00-\u9fa5\d]{4,}"),
     "[详细地址已脱敏]"),
    ("联系人", re.compile(r"联系人[:：]?\s*[\u4e00-\u9fa5]{2,4}"), "联系人：[姓名已脱敏]"),
    ("坐标", re.compile(r"(?<!\d)(\d{2,3}\.\d{4,})(?:\s*[,，]\s*)(\d{2,3}\.\d{4,})(?!\d)"),
     _coord_repl),
]


def pii_hash(value):
    """盐化指纹；只用于判等/举证，不用于还原。"""
    raw = "%s|%s" % (config.PII_SALT, value or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# 占位符 → PII 类型。用于「脱敏之后」反查某个字段原本有没有 PII。
# ★ 这条链路不能少：采集顺序是 先 sanitize_html(整页) → 再 parse → 再 sanitize_mapping，
#   走到逐字段脱敏时原文早被替换成占位符了，再扫一遍正则必然什么都扫不到。
#   于是「记录字段里到底有没有个人信息」这件事只能靠占位符反推 ——
#   否则 R7 会把整页模板 PII 与记录字段 PII 一起放过，合规闸门形同虚设。
_PLACEHOLDERS = (
    ("[身份证已脱敏]", "身份证"),
    ("[手机号已脱敏]", "手机号"),
    ("[卡号已脱敏]", "银行卡"),
    ("[电话已脱敏]", "固定电话"),
    ("[邮箱已脱敏]", "邮箱"),
    ("[QQ已脱敏]", "QQ"),
    ("[微信已脱敏]", "微信"),
    ("[详细地址已脱敏]", "详细地址"),
    ("[姓名已脱敏]", "联系人"),
)


def pii_types_in(text):
    """字段值里残留的脱敏占位符 → 原本命中的 PII 类型集合。

    ★ 必须排除「占位符 + 文件扩展名」这种形态（`[卡号已脱敏].png`）：
      那是**图片文件名被旧版正则改坏**留下的残骸，不是个人信息。
      旧版银行卡/身份证边界没排除路径上下文，把
      `uploadfiles/2021/09/2021091814301234.png` 这类时间戳文件名会按 Luhn
      命中（约 1/10）打成卡号 —— 一旦把它反查成记录级「银行卡」，
      R7 就会拿一个不存在的卡号硬拒整条记录，而图片地址本身早被改坏了。
      实测中国丝绸博物馆 3 条（1399 竹制扇套 / 1402 白底花卉纹花边 /
      1406 民国纸制月份广告画）就是这样被拒的。
    """
    raw = str(text or "")
    if not raw:
        return set()
    raw = _MASKED_FILENAME.sub("", raw)
    return {t for mark, t in _PLACEHOLDERS if mark in raw}


# 「占位符 + 扩展名」= 被改坏的文件名，不是 PII
_MASKED_FILENAME = re.compile(r"\[[^\]]{1,8}已脱敏\]\.[A-Za-z]{2,5}")


def _record(findings, pii_type, raw):
    if not raw:
        return
    findings.append({"type": pii_type, "hash": pii_hash(raw)})


def redact_urls(text, findings):
    """抹除 URL 中的敏感查询参数，保留 host/path 作为来源举证。"""
    def repl(m):
        raw = m.group(0)
        try:
            u = urlparse(raw)
            pairs = parse_qsl(u.query, keep_blank_values=True)
            changed = False
            cleaned = []
            for k, v in pairs:
                if k.lower() in SENSITIVE_QUERY_KEYS:
                    _record(findings, "URL参数", v)
                    cleaned.append((k, "[已脱敏]"))
                    changed = True
                else:
                    cleaned.append((k, v))
            if not changed:
                return raw
            return urlunparse((u.scheme, u.netloc, u.path, u.params,
                               urlencode(cleaned), u.fragment))
        except Exception:       # noqa: BLE001
            return "[URL已脱敏]"

    return _URL_RE.sub(repl, text)


def redact_text(value):
    """返回 {"text": 脱敏后文本, "findings": [{type, hash}, ...]}。

    ★ URL 先整体摘出来再扫 PII，扫完原样放回（只脱敏查询参数里的敏感键）：
      图片地址里的文件名常常是一串 16~19 位数字时间戳（实测丝绸馆
      `.../2021/09/2021091814301234.png`），按银行卡正则命中 Luhn 的概率约 1/10，
      一旦命中就会把 URL 改成 `.../[卡号已脱敏].png` —— 图片直接失效，
      而且这条「含银行卡」会跟着记录进 R7 被硬拒。
      真实卡号出现在 URL 路径里的概率远低于这种误伤，所以路径不参与 PII 扫描；
      查询参数里的 token/phone 等由 redact_urls 单独处理。
    """
    findings = []
    text = "" if value is None else str(value)
    stash = []

    def _hold(m):
        token = "@@SRXZ-URL-%d@@" % len(stash)
        # 只处理查询参数，路径与文件名保持原样
        stash.append((token, redact_urls(m.group(0), findings)))
        return token

    text = _URL_RE.sub(_hold, text)
    for pii_type, pattern, repl in _PATTERNS:
        def _one(m, type_name=pii_type, replacement=repl):
            raw = m.group(0)
            if callable(replacement):
                new = replacement(m)
                if new is None:
                    # 规则自带校验未通过（如 Luhn 不符）→ 不算命中，原样保留
                    return raw
            else:
                new = replacement
            _record(findings, type_name, raw)
            return new
        text = pattern.sub(_one, text)
    for token, url in stash:
        text = text.replace(token, url)
    return {"text": text, "findings": findings}


def sanitize_mapping(data, extra_findings=None, page_findings=None):
    """对 normalized_json 全字段做脱敏，并回写脱敏标记与指纹。

    ★ 不修改调用方传入的原对象；字符串字段逐个脱敏，嵌套 dict 保持原样
      （parser 置信度等元数据不含 PII）。
    ★ extra_findings：调用方已知属于**记录字段**的 PII，计入 pii_types。
    ★ page_findings：整页扫描命中的 PII，**只**计入 page_pii_types。
      为什么要分开：整页 findings 里绝大多数是站点模板页脚（CMS 服务商电话、
      公众号二维码旁的手机号、主办单位邮箱）。这些不属于这条记录的个人信息，
      但混进 pii_types 后 R7 会逐条硬拒 —— 实测中国丝绸博物馆 20 条记录
      共用同一个固话指纹、贵州非遗网 6 条共用同一批 5 个指纹，
      铁证是「模板级」而非「记录级」。不拆，则任何带 CMS 页脚的站点
      整站不可入库，规则层等于把「站点评分」当成了「记录评分」。
      记录字段的 PII 不受影响：逐字段 redact_text 会各自产出 findings。
    """
    out = dict(data or {})
    findings = list(extra_findings or [])
    page = [f for f in (page_findings or []) if isinstance(f, dict)]
    existing = out.get("pii_fingerprints") or {}
    if isinstance(existing, dict):
        for pii_type, hashes in existing.items():
            if isinstance(hashes, str):
                findings.append({"type": pii_type, "hash": hashes})
            elif isinstance(hashes, list):
                findings += [{"type": pii_type, "hash": h}
                             for h in hashes if isinstance(h, str)]
    elif isinstance(existing, list):
        findings += existing

    marked = set()          # 字段里残留占位符 → 该字段原本含 PII
    for key, value in list(out.items()):
        if not isinstance(value, str) or key in ("source_hash", "snapshot_hash", "content_hash"):
            continue
        result = redact_text(value)
        out[key] = result["text"]
        findings.extend(result["findings"])
        marked |= pii_types_in(result["text"])

    seen, unique = set(), []
    for f in findings:
        if not isinstance(f, dict):
            continue
        k = (f.get("type"), f.get("hash"))
        if k in seen:
            continue
        seen.add(k)
        unique.append(f)

    by_type = {}
    for f in unique:
        by_type.setdefault(f["type"], []).append(f["hash"])

    page_by_type = {}
    seen_page = set()
    for f in page:
        k = (f.get("type"), f.get("hash"))
        if k in seen_page:
            continue
        seen_page.add(k)
        page_by_type.setdefault(f["type"], []).append(f["hash"])

    out["desensitized"] = True
    # ★ pii_types = 记录**字段**里命中过的类型，两种来源合并：
    #   ① 本次逐字段脱敏新命中的（字段还是原文时）；
    #   ② 字段值里残留的占位符反查出来的（字段在更早的整页脱敏里已被替换）。
    #   ② 只补类型、不留指纹 —— 原文早已抹除，没有可哈希的值，这属于预期，
    #   不要为了「指纹与类型一一对应」再去存一份原文。
    out["pii_types"] = sorted(set(out.get("pii_types") or []) | set(by_type) | marked)
    out["pii_fingerprints"] = by_type
    # 模板级 PII 单独留痕：不进 R7 判定，但要能回答「这页里有联系方式，清了吗」
    out["page_pii_types"] = sorted(page_by_type)
    out["page_pii_fingerprints"] = page_by_type
    return out


_STYLE_BLOCK = re.compile(r"(<style\b[^>]*>)([\s\S]*?)(</style\s*>)", re.I)
_SCRIPT_BLOCK = re.compile(r"(<script\b[^>]*>)([\s\S]*?)(</script\s*>)", re.I)
# 属性里的地址：绝对/相对都要保护。相对路径（/upload/20210918....jpg）不匹配
# `https?://`，数字串会被当成卡号，把整条图片地址改坏。
_ATTR_URL = re.compile(
    r"(\b(?:src|href|data-src|data-original|data-original-src|poster|action|srcset)"
    r"\s*=\s*[\"'])([^\"']+)([\"'])", re.I)


def sanitize_html(html):
    """快照脱敏：原文不入库，只留脱敏后的 HTML 与命中类型/指纹。

    ★ 扫描 PII 时跳过 `<script>` / `<style>` 块（JSON-LD 脚本除外）：
      内联统计脚本里成串的数字（时间戳、埋点 id、样式里的 hash）会被正则
      当成身份证/银行卡/电话，结果是「任何带百度统计的站，每条记录都被
      R7 打成含敏感信息 → 硬拒」，一条也进不了正式区。
      但 `<script type="application/ld+json">` 里可能真的写着联系电话，
      所以那类脚本照扫不误。
    """
    html = "" if html is None else str(html)
    stash = []
    url_stash = []
    url_findings = []

    def _mask(match):
        attrs, body = match.group(1), match.group(2)
        if "ld+json" in attrs.lower():
            return match.group(0)
        token = "@@SRXZ-BLOCK-%d@@" % len(stash)
        stash.append((token, attrs + body + match.group(3)))
        return token

    masked = _STYLE_BLOCK.sub(_mask, html)
    masked = _SCRIPT_BLOCK.sub(_mask, masked)

    def _mask_url(match):
        """地址整体摘出来：相对路径不匹配 http(s)，数字串会被当卡号改坏。"""
        token = "@@SRXZ-URL-%d@@" % len(url_stash)
        url_stash.append((token, redact_urls(match.group(2), url_findings)))
        return match.group(1) + token + match.group(3)

    masked = _ATTR_URL.sub(_mask_url, masked)
    result = redact_text(masked)
    text = result["text"]
    for token, original in url_stash:            # 还原地址（只保留了查询参数脱敏）
        text = text.replace(token, original)
    for token, original in stash:      # 还原脚本/样式原文（它们本来就不含可判定的 PII）
        text = text.replace(token, original)
    return {"text": text, "findings": result["findings"] + url_findings}


def sanitize_detail(detail):
    """审计 detail 脱敏：避免管理员把含 PII 的修改前后值写进审计日志。"""
    if detail is None:
        return ""
    if isinstance(detail, (dict, list)):
        import json
        findings = []

        def walk(value):
            if isinstance(value, dict):
                return {k: walk(v) for k, v in value.items()}
            if isinstance(value, list):
                return [walk(v) for v in value]
            if isinstance(value, str):
                result = redact_text(value)
                findings.extend(result["findings"])
                return result["text"]
            return value

        text = json.dumps(walk(detail), ensure_ascii=False)
    else:
        result = redact_text(str(detail))
        findings = result["findings"]
        text = result["text"]
    if findings:
        # 保持 JSON 可解析：类型信息放在顶层字符串之外会破坏结构，
        # 因此 dict/list 只脱敏叶子值，不追加后缀。
        if not isinstance(detail, (dict, list)):
            text += "｜脱敏类型：%s" % ",".join(
                sorted({f["type"] for f in findings}))
    return text


def backfill(dry_run=True, limit=200):
    """存量脱敏：扫描历史快照与采集区 normalized_json。

    ★ 只处理采集区数据，不改正式区 pattern 的策展字段（避免误伤业务文案）。
    ★ 默认 dry_run=True；显式 apply 才写库。返回统计不含任何原文/PII。
    """
    import json
    from db import store

    limit = max(1, min(int(limit or 200), 1000))
    summary = {
        "dry_run": bool(dry_run), "limit": limit,
        "snapshots_scanned": 0, "snapshots_changed": 0,
        "items_scanned": 0, "items_changed": 0,
        "pii_types": {},
    }

    snaps = store.q(
        "SELECT snapshot_id, raw_html FROM crawl_snapshot "
        "WHERE desensitized=0 ORDER BY snapshot_id LIMIT ?", (limit,))
    for row in snaps:
        summary["snapshots_scanned"] += 1
        old = row.get("raw_html") or ""
        result = redact_text(old)
        if result["findings"]:
            for f in result["findings"]:
                summary["pii_types"][f["type"]] = summary["pii_types"].get(f["type"], 0) + 1
        if result["text"] != old:
            summary["snapshots_changed"] += 1
            if not dry_run:
                store.execute(
                    "UPDATE crawl_snapshot SET raw_html=?, content_sha256=?, desensitized=1 "
                    "WHERE snapshot_id=?",
                    (result["text"], hashlib.sha256(
                        result["text"].encode("utf-8")).hexdigest(),
                     int(row["snapshot_id"])))

    items = store.q(
        "SELECT item_id, normalized_json FROM crawl_item "
        "WHERE normalized_json!='' ORDER BY item_id LIMIT ?", (limit,))
    for row in items:
        summary["items_scanned"] += 1
        old = row.get("normalized_json") or ""
        try:
            data = json.loads(old)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        new = sanitize_mapping(data)
        new_text = json.dumps(new, ensure_ascii=False)
        if new_text != old:
            summary["items_changed"] += 1
            for pii_type in (new.get("pii_types") or []):
                summary["pii_types"][pii_type] = summary["pii_types"].get(pii_type, 0) + 1
            if not dry_run:
                store.execute(
                    "UPDATE crawl_item SET normalized_json=? WHERE item_id=?",
                    (new_text, int(row["item_id"])))

    return summary
