# -*- coding: utf-8 -*-
"""
合规采集器子包
============================================================
采集链路的全部实现集中在此，对外保持 `governance.collector.*` 的既有调用方式：

    from governance import collector
    collector.run_collection(...)                 # re-export 自 collector.py

    from governance.collector import collector_api
    from governance import desensitize, health    # 治理基座层做了兼容导出

依赖方向：本子包只向下依赖治理基座（config / models / repo / errors），
不反向依赖 routes / admin_api 等业务层。samples/ 与 sources/ 随解析器一起归拢。

内部加载顺序即依赖顺序，勿随意调整：
    parser → desensitize → robots → discovery → collector → collector_api → health → manual_intake
"""
# 支撑模块（无业务依赖）
from . import parser, desensitize, robots, discovery, listfeed

# 编排模块（manual_intake 走懒加载，避免 `python -m` 时被包初始化重复执行）
from . import collector
from . import collector_api, health

# CollectorAPI 是对外门面，与核心服务符号一并提到子包层级
from .collector_api import CollectorAPI, api, RESUMABLE_STATUSES

# 把核心服务符号提到子包层级：原 `governance.collector.xxx()` 调用无需改动
from .collector import (
    STATUS_PAUSED, MAX_PAGES_HARD_CAP, ITEM_HARD_CAP, PAUSE_STATUSES,
    check_and_store_robots, robots_allows, crawl_delay_of, url_guard,
    check_global_quota, quota_limit, check_source_quota, check_circuit,
    respect_rate_limit, fetch_html, record_throttle, save_snapshot,
    parse_retry_after, note_retry_after, cooldown_remaining,
    paging_config, incremental_config, source_watermark, expand_pages,
    build_plan, expand_index, run_collection, run_batch, resume_task, task_progress,
    cleanup_snapshots, find_orphan_tasks, reconcile_orphan_tasks,
)

def __getattr__(name):
    """按需加载人工补采模块：既能 `from governance.collector import manual_intake`，
    又不会在 `python -m governance.collector.manual_intake` 时提前执行两遍。"""
    if name == "manual_intake":
        import importlib
        module = importlib.import_module(".manual_intake", __name__)
        globals()[name] = module
        return module
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


__all__ = [
    "parser", "desensitize", "robots", "discovery", "listfeed", "collector",
    "collector_api", "health", "manual_intake",
    "CollectorAPI", "api", "RESUMABLE_STATUSES",
    "STATUS_PAUSED", "MAX_PAGES_HARD_CAP", "ITEM_HARD_CAP", "PAUSE_STATUSES",
    "check_and_store_robots", "robots_allows", "crawl_delay_of", "url_guard",
    "check_global_quota", "quota_limit", "check_source_quota", "check_circuit",
    "respect_rate_limit", "fetch_html", "record_throttle", "save_snapshot",
    "parse_retry_after", "note_retry_after", "cooldown_remaining",
    "paging_config", "incremental_config", "source_watermark", "expand_pages",
    "build_plan", "expand_index", "run_collection", "run_batch", "resume_task",
    "task_progress", "cleanup_snapshots", "find_orphan_tasks",
    "reconcile_orphan_tasks",
]
