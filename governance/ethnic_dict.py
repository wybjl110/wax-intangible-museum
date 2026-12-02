# -*- coding: utf-8 -*-
"""
民族词典（可配置 + 拼音兜底）
============================================================
A3「民族与地区一致性」与术语归一的领域知识来源。
值是可接受的地区关键词列表（命中任一即认为一致）。
可通过 GOV_ETHNIC_DICT_JSON 环境变量覆盖，便于新增民族不改代码。
"""
import json
import os

DEFAULT = {
    "苗族": ["贵州", "黔东南", "黔南", "湘西", "云南"],
    "布依族": ["贵州", "黔南", "黔西南"],
    "侗族": ["贵州", "黔东南", "湖南", "广西"],
    "水族": ["贵州", "黔南", "三都"],
    "壮族": ["广西", "云南", "贵州"],
    "白族": ["云南", "大理"],
    "彝族": ["云南", "四川", "贵州", "凉山"],
    "藏族": ["西藏", "青海", "四川", "云南", "甘肃"],
    "维吾尔族": ["新疆"],
    "蒙古族": ["内蒙古", "新疆", "青海"],
    "回族": ["宁夏", "甘肃", "青海", "云南"],
    "瑶族": ["广西", "湖南", "云南", "广东"],
    "土家族": ["湖南", "湖北", "贵州", "重庆"],
    "哈尼族": ["云南", "红河"],
    "傣族": ["云南", "西双版纳", "德宏"],
    "黎族": ["海南"],
    "傈僳族": ["云南", "怒江"],
    "佤族": ["云南", "临沧"],
    "畲族": ["福建", "浙江", "江西"],
    "高山族": ["中国台湾"],
}


def _load():
    raw = (os.getenv("GOV_ETHNIC_DICT_JSON") or "").strip()
    if not raw:
        return dict(DEFAULT)
    try:
        override = json.loads(raw)
        merged = dict(DEFAULT)
        merged.update(override)
        return merged
    except (ValueError, TypeError) as exc:
        print("[gov] 民族词典环境变量解析失败，使用默认：%s" % exc)
        return dict(DEFAULT)


ETHNIC_REGION = _load()


def pinyin_fallback(name):
    """拼音兜底：依赖项目已有 pypinyin 时用全拼/首字母归一。"""
    try:
        from pypinyin import lazy_pinyin
        full = "".join(lazy_pinyin(name))
        initials = "".join(p[0] for p in lazy_pinyin(name) if p)
        return {"full": full, "initials": initials}
    except Exception:
        return {"full": "", "initials": ""}
