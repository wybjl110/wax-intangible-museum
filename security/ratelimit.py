# -*- coding: utf-8 -*-
"""
请求限流
============================================================
★ 为什么自己实现而不是装 flask-limiter：
    限流逻辑需要和项目自己的鉴权/降级策略耦合（哪些接口严、哪些松、
    按 IP 还是按用户、按什么维度分组），现成库反而要写一堆适配。
    滑动窗口 + 固定窗口计数用标准库就能做，零依赖、可控、可测。

★ 算法选择
    固定窗口计数（每个窗口一个计数器）：
        实现简单、内存恒定（用「当前窗口 + 上个窗口」两个计数即可）
        缺点：窗口边界可能放过 2 倍流量（临界点）
    滑动窗口（记录每个请求的时间戳）：
        精确无边界漏洞，但每个 key 要保存时间戳列表，内存随流量涨
    ★ 本实现用**固定窗口 + 上个窗口加权**（滑动窗口的近似）：
        估算值 = 当前窗口计数 + 上个窗口计数 × (1 - 已过比例)
        内存恒定（每 key 两个整数），边界处平滑过渡，精度足够。

★ 维度
    · IP        —— 防单 IP 刷接口
    · 用户      —— 登录后按用户限（防止换 IP 绕过）
    · 接口分组   —— 登录/注册这类敏感接口单独更严

★ 状态存储
    内存 + 定期清理。单进程够用（waitress 单进程多线程）。
    ★ 多实例部署需要换成 Redis —— 换的时候只改 _Backend 这一层。
"""
import os
import time
import threading
from collections import defaultdict


class _Counter:
    """单个限流键的状态：当前窗口计数 + 上个窗口计数 + 窗口起点。"""
    __slots__ = ("cur", "prev", "window_start", "window")

    def __init__(self, now, window):
        self.cur = 0
        self.prev = 0
        self.window = window
        self.window_start = now // window

    def hit(self, now, window):
        """记一次请求，返回估算的滑动窗口计数。

        ★ 窗口长度变了要**重建**状态，不能拿旧窗口的状态继续算 ——
          早先没有记录窗口长度，导致「用 60 秒窗口建的计数器
          被拿去算 1 秒窗口」→ 窗口错乱，限流提前放行或永不恢复。
          同一个 key 用不同窗口调用（自检里就有）时必须能正确切换。
        """
        if window != self.window:
            # 窗口变了 → 重新开始计（保守：把当前计数清零）
            self.window = window
            self.prev = 0
            self.cur = 0
            self.window_start = now // window
        w = now // window
        if w == self.window_start:
            self.cur += 1
        elif w == self.window_start + 1:
            # 进了新窗口：上窗口的计数降级为「历史」
            self.prev = self.cur
            self.cur = 1
            self.window_start = w
        else:
            # 跳过了一个以上的窗口（长期没请求）→ 全部重置
            self.prev = 0
            self.cur = 1
            self.window_start = w
        return self._estimate(now, window)

    def _estimate(self, now, window):
        """滑动窗口估算值。

        ★ 权重公式（这里容易写反）：
            典型滑动窗口里，「当前窗口已过去 elapsed 比例」意味着
            **上个窗口还剩 (1 - elapsed) 的时间没被覆盖**，
            所以上个窗口的计数应按 (1 - elapsed) 计入。

            早先写成 `prev * (1 - elapsed)`，看起来对，实测却不对：
            窗口 1 秒、上一窗口计数 5 时，切换瞬间算出的估算值是
            1 + 5 × 1.0 = 6 —— 上个窗口明明已经**完全过去**了，
            却被按 100% 计入 → 请求被继续拒绝，窗口形同不失效。
            正确应为 `prev * elapsed`：窗口刚切换时 elapsed≈0，
            上个窗口的计数几乎不计入 → 立即恢复放行；
            窗口接近结束时 elapsed→1，上个窗口的计数全额计入（正确，
            因为这时上个窗口的数据还基本在窗口内）。
        """
        elapsed = (now % window) / float(window)     # 当前窗口已过去的比例
        return self.cur + self.prev * elapsed

    def to_dict(self):
        return {"cur": self.cur, "prev": self.prev,
                "window_start": self.window_start, "window": self.window}

    @classmethod
    def from_dict(cls, data, now, window):
        """从共享状态还原；字段坏掉就按新窗口重建，不让脏状态卡死限流。"""
        counter = cls(now, window)
        if not isinstance(data, dict):
            return counter
        try:
            counter.cur = int(data.get("cur") or 0)
            counter.prev = int(data.get("prev") or 0)
            counter.window_start = int(data.get("window_start") or (now // window))
            counter.window = float(data.get("window") or window)
        except (TypeError, ValueError):
            return cls(now, window)
        return counter


class RateLimiter:
    """
    限流器。

    用法：
        limiter = RateLimiter()
        ok, retry_after = limiter.allow("ip:1.2.3.4", limit=60, window=60)
        if not ok:
            return jsonify(...), 429

    ★ 计数放在共享状态后端（`governance.collector.state`）：
      单实例走内存，多实例配了 `GOV_REDIS_URL` 就走 Redis。
      否则 N 个实例 = 限额被放大 N 倍，这类问题不会报错，只会静默失效。
    """

    PREFIX = "gov:rl:"

    def __init__(self, cleanup_interval=300):
        # cleanup_interval 保留参数只为兼容旧调用；过期改由后端 TTL 负责
        self._cleanup_interval = cleanup_interval

    def _store(self):
        from governance.collector import state
        return state.backend()

    def allow(self, key, limit, window, cost=1):
        """
        判断是否放行。

        返回 (是否放行, 建议的 Retry-After 秒数)
        """
        now = time.time()
        store = self._store()
        ckey = self.PREFIX + str(key)
        raw = store.get_json(ckey)
        # ★ 显式用本次的 window 建计数器 ——
        #   defaultdict 的工厂拿不到 window 参数，只能写死 60，
        #   会造成「60 秒窗口的状态被拿去算 1 秒窗口」的错乱。
        counter = (_Counter.from_dict(raw, now, window) if raw
                   else _Counter(now, window))
        est = 0.0
        for _ in range(max(1, int(cost))):
            # 窗口长度可能变（不同接口不同），换窗口时 _hit 内部会重建计数
            est = counter.hit(now, window)
        # TTL 取两个窗口，够覆盖 prev 的衰减期，又不会让键永久堆积
        store.set_json(ckey, counter.to_dict(), ttl=max(2 * window, 60))
        if est > limit:
            # 超出 → 估算还需多久能降到 limit 以下
            over = est - limit
            retry = max(1, int(window * over / max(est, 1)))
            return False, retry
        return True, 0

    def reset(self, key=None):
        """清空计数（测试用，或登出时重置用户维度）。"""
        store = self._store()
        if key is None:
            store.clear(self.PREFIX)
        else:
            store.delete(self.PREFIX + str(key))

    def stats(self):
        """当前各键的计数（监控用）。Redis 后端走 SCAN，量小才用。"""
        store = self._store()
        out = {}
        for full in store.keys(self.PREFIX):
            data = store.get_json(full)
            if isinstance(data, dict):
                out[full[len(self.PREFIX):]] = data.get("cur", 0)
        return out


# ============================================================
# 全局限流器 + 预设规则
# ============================================================
LIMITER = RateLimiter()

# 接口分组 → (限制数, 窗口秒数)
# ★ 数值是「每窗口最多请求数」。按项目的实际使用频率定的：
#   · 登录/注册要严（防撞库）
#   · 检索类要松（正常使用会连续请求）
#   · 生图类中等（本身就慢，且消耗额度）
POLICIES = {
    # ★ 登录/注册要严（防撞库）—— 10 次/分钟
    "auth":     (10,  60),
    # ★ 刷新令牌要**松**一些：它是前端自动触发的
    #   （token 过期时每个 401 都会触发一次，多标签页还会各调一次）。
    #   早先跟 auth 一起限 10 次/分钟，实测自检与真实使用都会被误伤
    #   （出现 429 导致会话刷新失败）。
    #   刷新本身不校验密码，暴力猜的价值低，靠 Refresh 的随机性 + 复用检测兜底。
    "refresh":  (60,  60),
    "password": (5,   60),      # 密码相关：每分钟 5 次
    # ★ 轻量浏览（列表 / 分页 / 组合筛选）与重检索必须分开设额。
    #   前端搜索框是 320ms 防抖，理论上限约 187 次/分钟；共用 120 次/分钟的
    #   search 组时，连续输入 40 秒就会撞 429（共享出口 IP 下更快）。
    #   列表只是一次带 LIMIT 的 SQL 查询，放宽到 300 次/分钟不影响安全；
    #   真正吃 CPU 的向量编码仍留在 search 组。
    "browse":   (300, 60),      # 列表浏览：每分钟 300 次
    # ★ 详情接口单独设额（防按自增 id 全库枚举）——
    #   /api/search/detail/<id> 可按 id 顺序枚举，若挂在 default 的
    #   300 次/分钟下，整库（2889 条）约 10 分钟就能被脚本拉完；
    #   60 次/分钟对正常浏览（点卡片看详情）毫无影响。
    "detail":   (60,  60),      # 详情页：每分钟 60 次
    "search":   (120, 60),      # 向量检索（文字/图像编码）：每分钟 120 次
    "upload":   (20,  60),      # 上传：每分钟 20 次
    "generate": (30,  60),      # 生图：每分钟 30 次
    # ★ 文案合规自检：单次要扫全文（上限 2 万字）并对每个「X纹」做库内名比对，
    #   比普通查询重得多，所以**不能**留在 default 的 300 次/分钟。
    #   它是人工写文案时的低频动作（一人一分钟查几次就到顶了），30 次足够。
    "compliance": (30, 60),     # 合规自检：每分钟 30 次
    "default":  (300, 60),      # 其余接口
}

# 全局兜底：单 IP 每分钟总请求数
GLOBAL_IP_LIMIT = (600, 60)


def get_client_ip():
    """取客户端 IP（信任反代的 X-Forwarded-For 第一段）。"""
    from flask import request
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()[:60]
    return (request.remote_addr or "unknown")[:60]


def check_limit(group="default", user_id=None, cost=1):
    """
    检查限流。

    返回 (是否放行, 提示信息, Retry-After 秒数)

    ★ 同时检查两个维度：
        1. 接口分组（按 IP）
        2. 全局总量（按 IP）—— 防止换接口绕过
       登录后额外加「按用户」的维度 —— 防止换 IP 绕过。
    """
    limit, window = POLICIES.get(group, POLICIES["default"])
    ip = get_client_ip()

    ok, retry = LIMITER.allow("g:%s:%s" % (group, ip), limit, window, cost)
    if not ok:
        return False, "操作过于频繁，请 %d 秒后再试" % retry, retry

    glimit, gwindow = GLOBAL_IP_LIMIT
    ok, retry = LIMITER.allow("all:%s" % ip, glimit, gwindow, cost)
    if not ok:
        return False, "请求过于频繁，请 %d 秒后再试" % retry, retry

    if user_id:
        ok, retry = LIMITER.allow("u:%s:%s" % (group, user_id), limit, window, cost)
        if not ok:
            return False, "操作过于频繁，请 %d 秒后再试" % retry, retry

    return True, "", 0


def reset_user(user_id):
    """登出/改密码时清掉该用户的限流计数。"""
    LIMITER.reset("u:auth:%s" % user_id)
    LIMITER.reset("u:search:%s" % user_id)


def stats():
    return {
        "trackedKeys": len(LIMITER.stats()),
        "policies": {k: {"limit": v[0], "window": v[1]} for k, v in POLICIES.items()},
        "globalIp": {"limit": GLOBAL_IP_LIMIT[0], "window": GLOBAL_IP_LIMIT[1]},
    }
