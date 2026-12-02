# -*- coding: utf-8 -*-
"""
共享状态后端（内存 / Redis 可插拔）
============================================================
为什么需要它：采集器的「单站串行 + 自适应限速」和「请求限流」原来都放在
进程内字典里（`collector._ADAPTIVE`、`robots._CACHE`、`security.ratelimit._counters`）。
单进程没事，一开多 worker 就变成「每个进程各自限速」——等于没有限速，
这是既知不足里最危险的一条：它不会报错，只会安静地加倍打扰对方站点。

设计口径：
  · 只做**少量、短命**的状态（限速倍数、时间槽、滑动窗口计数），不做数据缓存。
    纹样检索是向量检索（`pattern_search.py`），不是 Redis KV 能替代的东西。
  · Redis 不可用时**降级到内存并打印一行**，不抛异常 —— 答辩/演示环境
    没装 Redis 也不能把采集整条链路带崩，代价只是退回单进程语义。
  · `acquire_slot()` 是跨进程「时间槽」原语：抢到返回 0，抢不到返回还需等待秒数。
    多进程共享同一个槽键，才真正实现「同一站点串行」。

配置（.env）：
    GOV_STATE_BACKEND=auto|memory|redis    # 默认 auto：配了 URL 就用 redis
    GOV_REDIS_URL=redis://127.0.0.1:6379/0
"""
import json
import os
import threading
import time

_BACKEND = None
_LOCK = threading.Lock()


def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


class StateBackend(object):
    """极简状态接口：字符串存取 + 计数 + 时间槽。"""

    name = "base"

    def get(self, key):
        raise NotImplementedError

    def set(self, key, value, ttl=None):
        raise NotImplementedError

    def delete(self, key):
        raise NotImplementedError

    def incr(self, key, amount=1, ttl=None):
        raise NotImplementedError

    def acquire_slot(self, key, ttl):
        """抢一个时长为 ttl 秒的槽。

        返回 0 = 抢到（可以立刻发请求）；>0 = 别人刚发过，需要等这么多秒。
        """
        raise NotImplementedError

    def keys(self, prefix):
        """按前缀列键。仅供运维视图（stats）用，量小；不要拿它做业务判定。"""
        raise NotImplementedError

    def clear(self, prefix=""):
        """按前缀清空（测试/登出重置）。"""
        raise NotImplementedError

    # ---- JSON 便捷封装（子类不用各写一遍）----
    def get_json(self, key, default=None):
        raw = self.get(key)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return default

    def set_json(self, key, value, ttl=None):
        self.set(key, json.dumps(value, ensure_ascii=False), ttl=ttl)


class MemoryBackend(StateBackend):
    """进程内实现：单进程/自检用，语义与 Redis 对齐（含 TTL 与 NX 槽）。"""

    name = "memory"

    def __init__(self):
        self._data = {}          # key -> [value, expire_at or None]
        self._lock = threading.RLock()

    def _live(self, key):
        item = self._data.get(key)
        if not item:
            return None
        expire = item[1]
        if expire is not None and expire <= time.time():
            self._data.pop(key, None)
            return None
        return item

    def get(self, key):
        with self._lock:
            item = self._live(key)
            return item[0] if item else None

    def set(self, key, value, ttl=None):
        expire = None
        if ttl:
            expire = time.time() + max(0.001, float(ttl))
        with self._lock:
            self._data[key] = [str(value), expire]

    def delete(self, key):
        with self._lock:
            self._data.pop(key, None)

    def incr(self, key, amount=1, ttl=None):
        with self._lock:
            item = self._live(key)
            try:
                current = int(item[0]) if item else 0
            except (TypeError, ValueError):
                current = 0
            current += int(amount)
            expire = item[1] if item else None
            if ttl and (expire is None or expire <= time.time()):
                # 第一次写才设 TTL：后续 incr 不刷新窗口，否则窗口永不过期
                expire = time.time() + max(0.001, float(ttl))
            self._data[key] = [str(current), expire]
            return current

    def acquire_slot(self, key, ttl):
        ttl = max(0.0, float(ttl))
        with self._lock:
            now = time.time()
            item = self._live(key)
            if item and item[1] is not None and item[1] > now:
                return item[1] - now
            # ttl=0（interval_min=0 的自检源站）也要占一个极短槽，避免退化成无锁
            self._data[key] = ["1", now + ttl if ttl > 0 else now + 1e-6]
            return 0.0

    def keys(self, prefix):
        with self._lock:
            return [k for k in list(self._data) if k.startswith(prefix) and self._live(k)]

    def clear(self, prefix=""):
        with self._lock:
            for k in [k for k in self._data if k.startswith(prefix)]:
                self._data.pop(k, None)


class RedisBackend(StateBackend):
    """多进程/多实例实现。构造即 ping，失败由 _build() 兜住并降级。"""

    name = "redis"

    def __init__(self, url):
        import redis                      # 延迟导入：没装 redis 包也不影响导入本模块
        self._client = redis.Redis.from_url(
            url, decode_responses=True,
            socket_timeout=2.0, socket_connect_timeout=2.0)
        self._client.ping()

    def get(self, key):
        return self._client.get(key)

    def set(self, key, value, ttl=None):
        if ttl:
            self._client.set(key, value, px=max(1, int(float(ttl) * 1000)))
        else:
            self._client.set(key, value)

    def delete(self, key):
        self._client.delete(key)

    def incr(self, key, amount=1, ttl=None):
        pipe = self._client.pipeline()
        pipe.incrby(key, int(amount))
        if ttl:
            pipe.pexpire(key, max(1, int(float(ttl) * 1000)), nx=True)
        return int(pipe.execute()[0])

    def acquire_slot(self, key, ttl):
        ttl_ms = max(1, int(max(0.0, float(ttl)) * 1000))
        if self._client.set(key, "1", nx=True, px=ttl_ms):
            return 0.0
        pttl = self._client.pttl(key)
        return max(0.0, (pttl if pttl and pttl > 0 else 0) / 1000.0)

    def keys(self, prefix):
        # SCAN 是增量式的，不会像 KEYS 那样阻塞实例
        return list(self._client.scan_iter(match=prefix + "*", count=200))

    def clear(self, prefix=""):
        batch = [k for k in self.keys(prefix)]
        if batch:
            self._client.delete(*batch)


def _build():
    want = (_env("GOV_STATE_BACKEND", "auto") or "auto").lower()
    url = _env("GOV_REDIS_URL") or _env("REDIS_URL")
    if want in ("memory", "mem", "local"):
        return MemoryBackend()
    if want == "redis" or (want == "auto" and url):
        if not url:
            print("[gov][state] 指定了 redis 后端但没配 GOV_REDIS_URL，降级内存")
            return MemoryBackend()
        try:
            backend = RedisBackend(url)
            print("[gov][state] 共享状态后端 = redis（多进程限速/限流生效）")
            return backend
        except Exception as exc:              # noqa: BLE001
            print("[gov][state] Redis 不可用（%s），降级内存后端；"
                  "多进程下限速不共享，仅适合单 worker" % exc)
            return MemoryBackend()
    return MemoryBackend()


def backend():
    """进程内单例。首次调用决定后端，之后不再变（避免中途换后端丢状态）。"""
    global _BACKEND
    if _BACKEND is not None:
        return _BACKEND
    with _LOCK:
        if _BACKEND is None:
            _BACKEND = _build()
    return _BACKEND


def reset_backend():
    """自检用：换环境变量后重新选后端。"""
    global _BACKEND
    with _LOCK:
        _BACKEND = None


def describe():
    b = backend()
    return {"backend": b.name, "shared": b.name == "redis"}
