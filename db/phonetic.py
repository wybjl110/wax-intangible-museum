# -*- coding: utf-8 -*-
"""纹样名的拼音索引（检索用）。

为什么单独抽一个模块：
  · 导入器、store 写入、历史数据回填三处都要用，逻辑必须完全一致；
  · 用户最初的需求就是「用拼音的形式作为参照」，只把拼音写进文件名不够，
    检索框里敲 `taiyangwen` / `tyw` 也应该命中「太阳纹」。

两种形态：
  pinyin_of("太阳纹 10") -> "taiyangwen10"   全拼连写，适合「敲一半就匹配」
  initials_of("太阳纹")   -> "tyw"            首字母，适合老用户速查

实现约束：
  · 只保留 [a-z0-9]，去掉空格/声调/标点，避免 `%` `_` 混进 LIKE 通配符；
  · pypinyin 缺失时返回空串而不是抛错 —— 检索退化为原来的中文 LIKE，
    不能因为一个可选依赖没装就让整个服务起不来。
"""
import re

_CLEAN = re.compile(r"[^a-z0-9]")

try:  # 可选依赖：venv 没装也能跑，只是拼音检索失效
    from pypinyin import Style, lazy_pinyin
except Exception:  # noqa: BLE001
    Style = None
    lazy_pinyin = None


def available():
    return lazy_pinyin is not None


def _join(parts):
    return "".join(_CLEAN.sub("", str(p).lower()) for p in parts)


def pinyin_of(text):
    """全拼连写：'蝶护花菱' -> 'diehuhualing'。"""
    if not lazy_pinyin:
        return ""
    try:
        return _join(lazy_pinyin(str(text or "")))
    except Exception:  # noqa: BLE001
        return ""


def initials_of(text):
    """首字母：'蝶护花菱' -> 'dhhl'。非汉字（数字/字母）原样保留。"""
    if not lazy_pinyin:
        return ""
    try:
        return _join(lazy_pinyin(str(text or ""), style=Style.FIRST_LETTER))
    except Exception:  # noqa: BLE001
        return ""
