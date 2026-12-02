# -*- coding: utf-8 -*-
"""统一的 HTTP 错误响应契约。

★ 为什么单独成文件（而不是 server / admin 各写一份）：
  404 需要同时满足两条**互相冲突**的要求：

    1) 管理入口前缀内的任何 404，必须和「Gate Key 错误」返回**完全相同**的 JSON。
       否则攻击者能靠响应格式/文案的差异，区分「路径不存在」和「路径对但密钥错」，
       隐形入口就被枚举出来了。

    2) 前缀之外的 /api/* 404，必须**说得清楚**——是路径拼错了，还是根本没连上本项目后端。
       否则排障只能靠猜。项目里已经因为「拿到 HTML/空响应体，只报 Unexpected end of
       JSON input」踩过一次事故，当时的修复就是给 /api 加可诊断文案。

  Flask 对同一个异常类只保留**最后注册**的那个 handler。server.py 与
  admin/routes.py 都会注册 404，两边各写一套判定，必然有一份静默失效——
  历史事实：admin 那份把 server 那份盖掉了，「接口不存在」的文案上线后从未生效过。
  所以判定逻辑只能有一份。
"""
from flask import jsonify

# 隐姓埋名时统一用的文案。网关鉴权失败用的是同一句，改这里必须同步 admin/gateway.py。
ANON_MSG = "资源不存在"


def admin_prefix():
    """当前生效的管理入口前缀；取不到返回空串（退化为只按 /api/ 判断）。"""
    try:
        from admin import gateway
        return gateway.PATH_PREFIX or ""
    except Exception:                # noqa: BLE001  管理端未启用不应影响普通 404
        return ""


def is_admin_path(path, prefix=None):
    """路径是否落在管理入口前缀内（隐形入口的「洞内」）。"""
    pre = admin_prefix() if prefix is None else prefix
    return bool(pre) and (path or "").startswith(pre)


def payload(path, prefix=None):
    p = path or ""
    pre = admin_prefix() if prefix is None else prefix

    # 1) 隐形入口优先：前缀内一律隐姓埋名，与网关失败完全一致
    if pre and p.startswith(pre):
        return {"code": 404, "msg": ANON_MSG}

    # 2) 前缀之外的 /api/*：给可诊断信息。这不泄露任何关于前缀的信息
    #    （/api/ 是公开路径，攻击者本来就知道），但能让排障一眼看出病因。
    if p.startswith("/api/"):
        return {"code": 404,
                "msg": "接口不存在：%s（请确认当前访问的是本项目后端）" % p}

    # 3) 其余路径同样隐姓埋名：保持「任何非 /api 的 404 都长一个样」，
    #    不给「这个前缀存在/不存在」留下任何可观测差异。
    return {"code": 404, "msg": ANON_MSG}


def response(path, prefix=None):
    return jsonify(payload(path, prefix)), 404
