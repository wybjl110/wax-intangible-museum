# -*- coding: utf-8 -*-
"""
素染新章 · 非遗数据治理流水线
============================================================
从「人工建库」升级为「采集 → 核验 → 归档」全链路治理。

server.py 一行挂载：
    import governance
    governance.register(app)

模块分层：
    routes.py       HTTP 控制器（只解析/编排/格式化）
    collector.py    采集服务（合规硬约束）
    rules.py        规则引擎 R1-R7
    ai_scoring.py   AI 评分 A1-A5（依赖缺失如实降级）
    review.py       核验编排 + 决策矩阵
    archiver.py     归档器（正式区唯一写入者）
    repo.py         仓储层（复用 db.store 双后端）
    models/config/errors/parser/ethnic_dict  支撑
"""
import os

from . import config, repo

# 采集器子包：原治理根目录下散落的采集模块已集中到 collector/。
# 显式导出子模块，保持 `from governance import desensitize/health/...` 的既有调用方式不变。
from . import collector
from .collector import (
    collector_api, desensitize, discovery, health, parser, robots,
)


def __getattr__(name):
    """人工补采模块按需加载，避免 `python -m` 入口被包初始化重复执行。"""
    if name == "manual_intake":
        import importlib
        module = importlib.import_module(".collector.manual_intake", __name__)
        globals()[name] = module
        return module
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def _check_state_sharing():
    """启动时确认「限速状态是否跨进程共享」。

    ★ 为什么要在启动阶段管这件事：多 worker + 内存后端时，采集器不会报错，
      只是把「同一站点串行」悄悄变成「N 个进程各自限速」——站点收到的请求
      成倍增加，我们在后台看不出任何异常。这类沉默违约必须在启动时就暴露。
    ★ 三种处置：后端共享 → 静默通过；声明了多 worker 但没共享 → 告警；
      GOV_REQUIRE_SHARED_STATE=1（跨机器部署的强约束）→ 直接启动失败。
    """
    from .collector import state
    info = state.describe()
    if info.get("shared"):
        return True
    workers = int(info.get("workers") or 1)
    require = os.getenv("GOV_REQUIRE_SHARED_STATE", "0").strip() == "1"
    msg = ("%s；当前后端=%s、GOV_WORKERS=%d。请配 GOV_REDIS_URL（跨机器）"
           "或 GOV_STATE_BACKEND=file（同机多进程）"
           % (info.get("warning") or "状态后端不共享", info.get("backend"), workers))
    if require:
        raise RuntimeError("共享状态校验失败：" + msg)
    if workers > 1:
        print("[gov][state][warn] " + msg)
    return False


def register(app):
    """注册治理流水线：校验配置 → 建三区表 → 挂路由。"""
    config.validate()
    _check_state_sharing()
    repo.init_schema()
    from .routes import register as register_routes
    register_routes(app)
    print("[gov] 非遗数据治理流水线已启用（后端=%s，鉴权=%s）" % (
        "mysql" if repo.store.is_mysql() else "sqlite",
        "on" if os.getenv("GOV_REQUIRE_AUTH", "0").strip() == "1" else "off(demo)"))
    return True


def register_admin_api(app):
    """注册管理员专用治理 API。

    ★ 必须由 server.py 在 `admin.register(app)` 之后调用：
      这些接口挂在管理端隐形路径下，并复用 Gate Key / Admin JWT / RBAC。
    """
    from .admin_api import register as register_admin_routes
    register_admin_routes(app)
    print("[gov] 管理员治理后台接口已挂载到管理端隐形路径")
    return True
