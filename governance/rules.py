# -*- coding: utf-8 -*-
"""
规则引擎 R1-R7（确定性判断层）
============================================================
设计：零漏判、零主观。每条规则输出 {rule, hit, detail}，
hit=True 表示该规则被触发（命中拒绝/挂标签/降级）。
每条规则独立可单测，判据写在 detail 里供事后举证。
"""
import re
from urllib.parse import urlparse

from . import config, models
from .errors import ComplianceError

# R7 组合式正则：姓名+电话 / 身份证 / 详细住址
RE_PHONE = re.compile(r"1[3-9]\d{9}")
RE_IDCARD = re.compile(r"\b\d{17}[\dXx]\b")
RE_NAME_PHONE = re.compile(r"联系人[:：]?\s*[\u4e00-\u9fa5]{2,4}[^。]{0,12}(?:电话|手机)[:：]?\s*1[3-9]\d{9}")
RE_ADDRESS = re.compile(r"(?:住址|地址)[:：]?\s*[\u4e00-\u9fa5]{2,8}(?:省|市|县|区)[\u4e00-\u9fa5\d]{4,}")


def _norm_url(url):
    """R1：URL 规范化指纹（剥 utm 参数与锚点，SHA-1）。

    ★ 委托 models.url_fingerprint：与 `models.raw_url_hash` 一起构成 R1 的两种比对口径。
      曾经这里自己实现一份、review 又用 sha256 去比，两边永远对不上 → R1 从不命中。
    """
    return models.url_fingerprint(url)


def _phash_stub(image_path):
    """R2 图片感知哈希占位。
    ★ 不虚构结果：无图像解码依赖时返回 None，判据只走文本哈希，
      pHash 需安装 Pillow 后由 db/层复用（见 ai_scoring.A1 的降级说明）。
    """
    return None


def check_all(item, source, existing_hashes=None, checksum_exists=None):
    """跑全部 7 条规则。item 为 crawl_item 行（normalized_json 已解析）。"""
    norm = item["normalized"]
    url = norm.get("source_url", "")
    text = " ".join(str(norm.get(k, "")) for k in
                    ("name", "description", "meaning", "features", "cultural_origin"))
    hits = []

    # R1 URL 去重：两种口径都要比
    #   a) 原始 URL 的 sha256 —— 与 crawl_item.url_hash 同算法（同页重复采集）
    #   b) 规范化 URL 的 sha1（剥 utm/锚点）—— 跟踪参数不同的同一页
    uhash = models.url_fingerprint(url)
    raw_hash = models.raw_url_hash(url)
    url_dup = bool(existing_hashes and
                   (uhash in existing_hashes or raw_hash in existing_hashes))
    hits.append({"rule": "R1", "hit": url_dup,
                 "detail": "url_sha1=%s，raw_sha256=%s%s" % (
                     uhash[:16], raw_hash[:16],
                     "，采集区已存在同 URL" if url_dup else "，未见重复")})

    # R2 内容指纹去重：与归档器 source_hash 用同一个函数
    #   · existing_hashes 里放的是采集区的 URL 指纹，内容重复只能靠「已入库」判定
    #   · archived_dup 查 pattern_source.original_checksum（真正的入库去重）
    content_sha = models.content_fingerprint(norm)
    phash = _phash_stub(norm.get("image", ""))
    phash_dup = phash is not None and phash in (existing_hashes or set())
    archived_dup = bool(checksum_exists and checksum_exists(content_sha))
    hits.append({"rule": "R2", "hit": archived_dup or phash_dup,
                 "detail": "content_sha=%s%s；pHash=%s（未装解码依赖时跳过）"
                           % (content_sha[:16],
                              "，已入库过同内容" if archived_dup else "，库内未见同内容",
                              phash or "N/A")})

    # ★ 人工采集素材（intake=manual）走专用判据：
    #   这类素材来自本地已采集目录，只有民族/关键词/来源URL，往往没有精确地区，
    #   来源域名也不受爬虫白名单约束。按计划书「人工兜底不可取消」，
    #   R3 的地区缺失、R6 的域名不匹配只标记进人工补录，不硬拒；
    #   R1/R2/R5/R7 等硬约束不变。历史人工采集数据得以保留并补充入库。
    is_manual = str(norm.get("intake", "")).strip() == "manual"

    # R3 字段完整性：名称/民族/地区/来源URL 四项必填
    # ★ 源站可声明「字段不适用」（normalized.not_applicable）：
    #   中国丝绸博物馆的中国历代/西方文物没有民族与产地概念，硬填就是编数据。
    #   声明过的字段不计入缺失；**没声明的仍按原口径硬拒** —— 放宽走的是
    #   逐站显式声明 + 留痕，不是全局调阈值，所以不构成对任何源站的默认放行。
    na = {str(x).strip() for x in (norm.get("not_applicable") or []) if str(x).strip()}
    required = ("name", "ethnicity") if is_manual else ("name", "ethnicity", "region")
    required = tuple(f for f in required if f not in na)
    missing = [k for k in required if not str(norm.get(k, "")).strip()]
    if not url.strip() and not is_manual:
        missing.append("source_url")
    parser_meta_r3 = norm.get("parser") if isinstance(norm.get("parser"), dict) else {}
    low_conf_r3 = [str(x) for x in (parser_meta_r3.get("low_confidence") or [])]
    na_note = "；源站声明字段不适用：%s" % "、".join(sorted(na)) if na else ""
    hits.append({"rule": "R3", "hit": bool(missing),
                 "detail": "%s缺少必填字段：%s%s%s%s" % (
                     "人工素材(地区/来源可后补)" if is_manual else "",
                     "、".join(missing) if missing else "无",
                     na_note,
                     "；地区缺失转人工补录" if (is_manual and not str(norm.get("region", "")).strip()) else "",
                     "；低置信度字段：%s，转人工核验" % "、".join(low_conf_r3) if low_conf_r3 else "")})

    # R4 图文可交付性：图片可解码/宽度≥阈值/非纯色（无依赖时按"有 image 路径"粗判）
    image = str(norm.get("image", "")).strip()
    img_ok = bool(image)
    hits.append({"rule": "R4", "hit": not img_ok,
                 "detail": "image=%s；宽度≥%dpx 需 Pillow 校验（未装时仅判有无）"
                           % (image or "(空)", config.IMG_MIN_WIDTH)})

    # R5 授权标签校验：forbidden 直接拒；limited 需授权凭据
    # ★ 记录自身声明优先：若候选已给出 license_type，授权凭据也只认记录自身的，
    #   不回退到源站配置，否则 limited 记录会被源站的 public 凭据错误放行。
    #   ★ 例外：采集器按源站兜底贴上去的标签（license_type_from_source）不算
    #     「记录自身声明」—— 否则源站 license_note 永远读不到，limited 全被
    #     降级成 forbidden，等于把所有非 public 源站一票否决。
    own_license = "" if norm.get("license_type_from_source") else \
        str(norm.get("license_type", "")).strip()
    license_type = (own_license or str(source.get("license_type", "limited"))).lower()
    if own_license:
        license_note = str(norm.get("license_note", "")).strip()
    else:
        license_note = str(norm.get("license_note") or source.get("license_note") or "").strip()
    lic_bad = license_type == "forbidden"
    lic_downgrade = license_type == "limited" and not license_note
    hits.append({"rule": "R5", "hit": lic_bad or lic_downgrade,
                 "detail": "license=%s；授权凭据=%s%s"
                           % (license_type, "有" if license_note else "无",
                              "；limited 无凭据%s" % (
                                  "转人工核授权" if (lic_downgrade and is_manual)
                                  else "降级 forbidden") if lic_downgrade else "")})

    # R6 白名单域名匹配：完全匹配，不做子串/通配。
    # ★ 唯一放宽：`www.` 前缀视为同一主机。站点自身导出的链接经常带 www，
    #   而配置里常写成裸域；不放宽的话每条记录都会被判「跨域来源」硬拒
    #   （gzf_wzx 实测 4 条全被这条打掉）。只剥一层 www，不做后缀/子串匹配。
    # 人工素材不受爬虫白名单约束——来源可信度交给人工核验判断，规则层只留痕不硬拒。
    domain = urlparse(url).netloc.lower()
    base_domain = urlparse(source.get("base_url", "")).netloc.lower()
    allowed = (domain == base_domain
               or (domain and base_domain and
                   (domain == "www." + base_domain or "www." + domain == base_domain)))
    r6_hit = (not allowed) and not is_manual
    hits.append({"rule": "R6", "hit": r6_hit,
                 "detail": "source_domain=%s；源站配置域名=%s%s"
                           % (domain or "(空)", urlparse(source.get("base_url", "")).netloc,
                              "；人工素材跳过域名校验，转人工判断" if is_manual else "")})

    # R7 敏感信息与合规词
    # ★ 采集层已在入库前脱敏，原文里的手机号/身份证不会再出现在 text 中；
    #   因此必须同时读取 normalized_json 里的 pii_types，否则会因“看不见”而漏判。
    # ★ 只认**记录字段**命中：页面级（页脚/侧栏模板）的联系方式记在
    #   page_pii_types 里单独留痕，不参与本规则判定。二者混为一谈的后果是
    #   「任何带 CMS 页脚的站点，全站记录逐条硬拒」，而页脚电话本来就不是
    #   这条记录的个人信息（实测同一固话指纹在丝绸馆 20 条记录上完全一致）。
    sensitive = [str(x) for x in (norm.get("pii_types") or []) if str(x).strip()]
    if RE_NAME_PHONE.search(text) or RE_PHONE.search(text):
        sensitive.append("电话")
    if RE_IDCARD.search(text):
        sensitive.append("身份证")
    if RE_ADDRESS.search(text):
        sensitive.append("详细住址")
    sensitive = sorted(set(sensitive))
    page_pii = [str(x) for x in (norm.get("page_pii_types") or []) if str(x).strip()]
    hits.append({"rule": "R7", "hit": bool(sensitive),
                 "detail": "命中敏感类型：%s%s%s" % (
                     "、".join(sensitive) if sensitive else "无",
                     "（采集层已脱敏，标记仍保留）" if sensitive else "",
                     "；页面模板含 %s（已脱敏，不计入本条记录）" % "、".join(sorted(set(page_pii)))
                     if page_pii else "")})

    # 结构化结果
    by_code = {h["rule"]: h for h in hits}
    hard_reject = any(by_code[r]["hit"] for r in ("R3", "R6", "R7"))
    parser_meta = norm.get("parser") if isinstance(norm.get("parser"), dict) else {}
    dynamic_shell = bool(parser_meta.get("dynamic_shell") or norm.get("dynamic_shell"))
    low_conf = [str(x) for x in (parser_meta.get("low_confidence") or [])]
    # ★ R1/R2 组合判定——「两条同时命中」才算确定重复：
    #     R1 ∧ R2   同 URL 且内容指纹已在库 → 确定重复，硬拒
    #     R1 ⊕ R2   只有一边命中 → 可疑（同页内容已更新 / 他处转载同内容），
    #               交人工判断，不直接判死。直接硬拒会把「页面更新的新版本」误杀。
    r1_hit, r2_hit = by_code["R1"]["hit"], by_code["R2"]["hit"]
    dup_confirmed = r1_hit and r2_hit
    if dup_confirmed:
        hard_reject = True
    # 动态渲染页、或民族/地区等关键文化字段低置信度 → 必须人工核验，
    # 不因“抽到了字”就当作可靠数据。
    force_human = (((r1_hit or r2_hit) and not dup_confirmed)
                   or dynamic_shell
                   or any(f in low_conf for f in ("ethnicity", "region")))
    # ★ 合规先于效率（计划书 5.3）：limited 无授权凭据降级 forbidden，不入库。
    #   例外：人工采集素材的授权本就"待核"，转人工判断而非直接拒（人工兜底）。
    forbidden = license_type == "forbidden" or (lic_downgrade and not is_manual)
    if lic_downgrade and not is_manual:
        hard_reject = True
    if lic_downgrade and is_manual:
        force_human = True
    return {
        "hits": hits,
        "hard_reject": hard_reject,
        "force_human": force_human,
        "forbidden": forbidden,
        "license_type": license_type,
    }
