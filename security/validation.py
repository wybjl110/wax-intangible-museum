# -*- coding: utf-8 -*-
"""
输入校验
============================================================
★ 为什么要有这一层
    改造前各处都是手写 if：
        if not name: return _err("昵称不能为空")
        if not email or "@" not in email: ...
        if len(password) < 6: ...
    问题：
        · 各接口口径不一致（有的查长度、有的不查）
        · 类型没管（int("abc") 会抛 500 而不是 400）
        · 超长输入没人拦（几百 MB 的字符串直接进库）

★ 本模块提供
    · 字段级校验器：str / int / bool / email / enum / array
    · 长度、范围、字符集、正则
    · 「转义」与「净化」分开：
        转义（escape）—— 存进数据库前（防存储型 XSS）
        净化（sanitize）—— 渲染进 HTML 前（防输出型 XSS）
    · 统一的错误格式：{"code":400, "msg": "...", "field": "..."}

★ 存储型 XSS 的现实风险
    纹样数据里 description / meaning 等字段会渲染进 HTML（详情弹窗）。
    现在入库时是原样存的，前端用 textContent 还是 innerHTML 决定是否出事。
    后端这层做转义是**兜底**（万一前端某处用了 innerHTML 也不会炸）。
"""
import re
import html


class ValidationError(Exception):
    """字段校验失败。"""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


# ============================================================
# 字符类
# ============================================================
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 路径穿越、命令注入的常见危险片段
_DANGEROUS_PATTERNS = (
    ("../", "路径穿越"),
    ("..\\", "路径穿越"),
    ("<script", "脚本注入"),
    ("javascript:", "脚本注入"),
    ("vbscript:", "脚本注入"),
    ("data:text/html", "脚本注入"),
    ("onerror=", "事件注入"),
    ("onload=", "事件注入"),
    ("onclick=", "事件注入"),
    ("\x00", "空字节"),
)


def strip_control(s):
    """去掉控制字符（保留 \n \r \t）。"""
    if not isinstance(s, str):
        return s
    return _CONTROL_RE.sub("", s)


def escape(s):
    """HTML 转义（存库前用）。防存储型 XSS。"""
    if s is None:
        return ""
    return html.escape(str(s), quote=True)


def contains_dangerous(s):
    """检查是否含常见危险片段。返回 (是否危险, 原因)。"""
    if not isinstance(s, str):
        return False, ""
    low = s.lower()
    for pat, why in _DANGEROUS_PATTERNS:
        if pat in low:
            return True, why
    return False, ""


def check_dangerous(s):
    """含危险片段就抛异常。"""
    bad, why = contains_dangerous(s)
    if bad:
        raise ValidationError("", "输入包含不允许的内容（%s）" % why)


# ============================================================
# 字段校验器
# ============================================================
def v_str(value, field="", required=True, min_len=0, max_len=1000,
          strip=True, escape_out=False, allow_dangerous=False):
    """
    字符串校验。

    required    —— 必填（空串视为未填）
    min_len     —— 最小长度
    max_len     —— 最大长度（超长直接拒绝，不截断 —— 截断会静默丢数据）
    escape_out  —— 返回前做 HTML 转义
    """
    if value is None:
        value = ""
    if not isinstance(value, str):
        # 数字等类型不隐式转字符串（避免把 int 当 str 混进业务字段）
        raise ValidationError(field, "字段 %s 类型错误" % (field or "参数"))
    if strip:
        value = value.strip()
    if not value:
        if required:
            raise ValidationError(field, "字段 %s 不能为空" % (field or "参数"))
        return ""
    value = strip_control(value)
    if len(value) < min_len:
        raise ValidationError(field, "字段 %s 至少 %d 个字符" % (field or "参数", min_len))
    if len(value) > max_len:
        raise ValidationError(field, "字段 %s 超过 %d 个字符"
                             % (field or "参数", max_len))
    if not allow_dangerous:
        check_dangerous(value)
    return escape(value) if escape_out else value


def v_int(value, field="", required=True, default=0, min_value=None, max_value=None):
    """整数校验。"""
    if value is None or value == "":
        if required:
            raise ValidationError(field, "字段 %s 不能为空" % (field or "参数"))
        return default
    if isinstance(value, bool):
        raise ValidationError(field, "字段 %s 类型错误" % (field or "参数"))
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValidationError(field, "字段 %s 必须是整数" % (field or "参数"))
    if min_value is not None and n < min_value:
        raise ValidationError(field, "字段 %s 不能小于 %d" % (field or "参数", min_value))
    if max_value is not None and n > max_value:
        raise ValidationError(field, "字段 %s 不能大于 %d" % (field or "参数", max_value))
    return n


def v_bool(value, field="", default=False):
    """布尔校验（接受 true/false/1/0/"true"/"1"）。"""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValidationError(field, "字段 %s 必须是布尔值" % (field or "参数"))


_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def v_email(value, field="email", required=True, max_len=254):
    """邮箱校验。"""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValidationError(field, "邮箱格式不正确")
    value = value.strip().lower()
    if not value:
        if required:
            raise ValidationError(field, "邮箱不能为空")
        return ""
    if len(value) > max_len:
        raise ValidationError(field, "邮箱过长")
    if not _EMAIL_RE.match(value):
        raise ValidationError(field, "邮箱格式不正确")
    return value


def v_enum(value, field="", allowed=None, required=True, default=""):
    """枚举校验（值必须在白名单内）。"""
    if value is None or value == "":
        if required:
            raise ValidationError(field, "字段 %s 不能为空" % (field or "参数"))
        return default
    value = str(value).strip()
    if allowed and value not in allowed:
        raise ValidationError(field, "字段 %s 取值不合法" % (field or "参数"))
    return value


def v_array(value, field="", max_len=100, item_max_len=1000):
    """数组校验（限长 + 逐项限长）。"""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValidationError(field, "字段 %s 必须是数组" % (field or "参数"))
    if len(value) > max_len:
        raise ValidationError(field, "字段 %s 最多 %d 项" % (field or "参数", max_len))
    out = []
    for item in value:
        if not isinstance(item, str):
            raise ValidationError(field, "字段 %s 的元素必须是字符串" % (field or "参数"))
        item = strip_control(item).strip()
        if len(item) > item_max_len:
            raise ValidationError(field, "字段 %s 的元素过长" % (field or "参数"))
        out.append(item)
    return out


# ============================================================
# 组合校验
# ============================================================
class Validator:
    """
    一次校验多个字段。

    用法：
        v = Validator()
        email = v.str(data.get("email"), "email", max_len=254)
        email = v.email(data.get("email"))
        n = v.int(data.get("limit"), "limit", default=20, min_value=1, max_value=100)
        v.raise_if_failed()
    """

    def __init__(self):
        self.errors = []

    def _add(self, field, message):
        self.errors.append((field, message))

    def str(self, value, field, **kw):
        try:
            return v_str(value, field, **kw)
        except ValidationError as e:
            self._add(e.field, e.message)
            return ""

    def int(self, value, field, **kw):
        try:
            return v_int(value, field, **kw)
        except ValidationError as e:
            self._add(e.field, e.message)
            return kw.get("default", 0)

    def bool(self, value, field, **kw):
        try:
            return v_bool(value, field, **kw)
        except ValidationError as e:
            self._add(e.field, e.message)
            return kw.get("default", False)

    def email(self, value, field="email", **kw):
        try:
            return v_email(value, field, **kw)
        except ValidationError as e:
            self._add(e.field, e.message)
            return ""

    def enum(self, value, field, **kw):
        try:
            return v_enum(value, field, **kw)
        except ValidationError as e:
            self._add(e.field, e.message)
            return kw.get("default", "")

    def array(self, value, field, **kw):
        try:
            return v_array(value, field, **kw)
        except ValidationError as e:
            self._add(e.field, e.message)
            return []

    @property
    def failed(self):
        return bool(self.errors)

    def first_error(self):
        return self.errors[0] if self.errors else None

    def raise_if_failed(self):
        """有错就抛 ValidationError（带第一个错误）。"""
        if self.errors:
            field, message = self.errors[0]
            raise ValidationError(field, message)
