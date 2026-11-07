# -*- coding: utf-8 -*-
"""
管理员子系统
============================================================
    admin.schema       数据表结构与迁移
    admin.gateway      访问隔离层（隐形路径 + 二次密钥 + IP 白名单）
    admin.credentials  密码哈希 / 复杂度 / 防爆破 / MFA(TOTP)
    admin.tokens       独立 JWT + Refresh Token 轮换
    admin.rbac         RBAC 角色权限模型
    admin.audit        审计日志（只增不删）
    admin.routes       Flask 接口层
    admin.cli          命令行工具（初始化超管 / 查看状态 / 清理）

挂载：server.py 里
    import admin
    admin.register(app)

★ 与普通用户体系（auth/）**完全隔离**：
    独立密钥、独立 token 类型、独立 aud、独立表前缀、独立路由前缀。
    任何一侧被攻破都不会波及另一侧。
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from admin import schema        # noqa: E402
from admin import gateway       # noqa: E402
from admin import credentials   # noqa: E402
from admin import tokens        # noqa: E402
from admin import rbac          # noqa: E402
from admin import audit         # noqa: E402
from admin import routes        # noqa: E402


def register(app):
    """把管理端接口挂到 Flask app。"""
    schema.bootstrap()
    routes.register(app)


def get_path_prefix():
    """取当前隐形路径前缀（供运维查看）。"""
    return gateway.PATH_PREFIX


__all__ = ["schema", "gateway", "credentials", "tokens", "rbac", "audit",
           "routes", "register", "get_path_prefix"]
