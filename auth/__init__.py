# -*- coding: utf-8 -*-
"""
鉴权子系统
============================================================
    auth.jwt        JWT 编解码（HS256，零依赖）
    auth.store      Refresh Token 持久化与吊销
    auth.passwords  密码哈希（PBKDF2-HMAC-SHA256）
    auth.routes     Flask 接口层
    auth.auth_test  自检（按项目约定：与实现同目录成对命名）

挂载：server.py 里
    import auth
    auth.register(app)
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from auth import jwt          # noqa: E402
from auth import store        # noqa: E402
from auth import passwords    # noqa: E402
from auth import routes       # noqa: E402


def register(app):
    """把鉴权接口挂到 Flask app。"""
    routes.register(app)


__all__ = ["jwt", "store", "passwords", "routes", "register"]
