# -*- coding: utf-8 -*-
"""治理流水线类型化错误 + 统一错误结构（客户端只见规范化信息）。"""


class GovernanceError(Exception):
    code = 500
    msg = "治理流水线内部错误"

    def __init__(self, msg=None, detail=None):
        super().__init__(msg or self.msg)
        self.msg = msg or self.msg
        self.detail = detail

    def to_dict(self):
        out = {"code": self.code, "msg": self.msg}
        if self.detail is not None:
            out["detail"] = self.detail
        return out


class ComplianceError(GovernanceError):
    """违反合规约束（robots/授权/白名单/敏感信息）。"""
    code = 403
    msg = "合规校验未通过"


class NotFoundError(GovernanceError):
    code = 404
    msg = "资源不存在"


class InvalidStateError(GovernanceError):
    """状态机不允许的流转。"""
    code = 409
    msg = "当前状态不允许该操作"


class ValidationError(GovernanceError):
    """输入校验失败。"""
    code = 400
    msg = "参数校验失败"


class ConfigError(GovernanceError):
    code = 500
    msg = "治理配置错误"


def wrap(fn):
    """控制器装饰器：把类型化异常/未知异常包成统一 JSON，不泄露堆栈。"""
    from functools import wraps
    from flask import jsonify
    import traceback

    @wraps(fn)
    def _inner(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except GovernanceError as e:
            return jsonify(e.to_dict()), e.code
        except Exception as e:  # noqa: BLE001 - 客户端只见泛化信息
            print("[governance] 未处理异常: %s\n%s" % (e, traceback.format_exc()))
            return jsonify({"code": 500, "msg": "治理服务内部错误"}), 500
    return _inner
