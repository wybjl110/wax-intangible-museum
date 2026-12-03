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
    GOV_STATE_BACKEND=auto|memory|redis|file   # auto：配了 URL 用 redis；声明多 worker 用 file
    GOV_REDIS_URL=redis://127.0.0.1:6379/0
    GOV_WORKERS=1                              # 声明的进程数；>1 且无 Redis 时 auto 选 file
    GOV_STATE_DIR=                             # file 后端的目录（默认系统临时目录）
    GOV_REQUIRE_SHARED_STATE=1                 # 多机部署时置 1：后端不共享则启动失败
"""
import contextlib
import hashlib
import io
import json
import os
import tempfile
import threading
import time

_BACKEND = None
_LOCK = threading.Lock()


def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def _workers():
    """声明的 worker 进程数（`GOV_WORKERS`）。只用于选后端与告警，不做限流计算。"""
    try:
        return max(1, int(_env("GOV_WORKERS", "1") or 1))
    except (TypeError, ValueError):
        return 1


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


class FileBackend(StateBackend):
    """同机多进程共享状态（没有 Redis 时的兜底）。

    解决的是既知不足里最危险的一条：**多 worker 下限速失效**。
    内存后端每个进程各存一份时间槽，两个 worker 等于把「同一站点串行」
    变成「两倍速度打扰对方」，而且不会报错，只会安静地违约。

    边界（写在前面，避免误当 Redis 用）：
      · 只解决**同一台机器**的多个进程（Flask 多进程 / gunicorn -w N / 多服务实例）；
        跨机器必须上 Redis —— 文件锁跨不了主机。
      · 只适合采集器这种「每秒几次」的稀疏写入；不做高频计数。
      · 掉电/崩溃可能留下过期文件，读时按过期时间自动回收，不会永久占用。

    实现要点：
      · 一个键 = 一个 JSON 文件，文件名取键的 SHA-1（键里有 `/`、`:`、空格也不会坏）；
      · 写入用「临时文件 + os.replace」原子替换，读到的永远是完整 JSON；
      · 需要原子性的操作（incr / acquire_slot）走**目录级互斥锁**：`O_CREAT|O_EXCL`
        建 `.lock`，这是 POSIX 与 Windows 上语义都一致的原子创建；
      · 持锁进程若被强杀，`.lock` 会残留 —— 超过 3 秒视为僵尸锁直接清理，
        拿不到锁则超时后无锁继续（宁可略微放宽间隔，也不把采集线程卡死）。
    """

    name = "file"

    def __init__(self, directory=None):
        self._dir = directory or _env("GOV_STATE_DIR") or os.path.join(
            tempfile.gettempdir(), "srxz_gov_state")
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError:
            pass
        self._lock_path = os.path.join(self._dir, ".lock")
        self._file_lock = threading.RLock()      # 进程内先互斥，减少跨进程抢锁

    # ---- 内部：路径与读写 ----
    def _path(self, key):
        name = hashlib.sha1(str(key).encode("utf-8")).hexdigest() + ".json"
        return os.path.join(self._dir, name)

    @contextlib.contextmanager
    def _guard(self):
        """跨进程互斥。拿不到锁不抛错：记一行告警后无锁继续。"""
        with self._file_lock:
            fd = None
            deadline = time.time() + 1.0
            while True:
                try:
                    fd = os.open(self._lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                    break
                except FileExistsError:
                    try:
                        if time.time() - os.path.getmtime(self._lock_path) > 3.0:
                            os.unlink(self._lock_path)      # 僵尸锁
                            continue
                    except OSError:
                        pass
                    if time.time() > deadline:
                        print("[gov][state] 文件后端取锁超时，本次无锁继续（间隔可能略小）")
                        break
                    time.sleep(0.002)
                except OSError:
                    break                                   # 目录不可写：退化为无锁
            try:
                yield
            finally:
                if fd is not None:
                    os.close(fd)
                    try:
                        os.unlink(self._lock_path)
                    except OSError:
                        pass

    def _read(self, key):
        """读一条记录；过期即删并返回 None。损坏文件按不存在处理（不让脏文件毒死采集）。"""
        path = self._path(key)
        try:
            with io.open(path, "r", encoding="utf-8") as fp:
                rec = json.load(fp)
        except (OSError, ValueError):
            return None
        if not isinstance(rec, dict):
            return None
        try:
            expire = float(rec.get("e") or 0)
        except (TypeError, ValueError):
            expire = 0.0
        if expire and expire <= time.time():
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        return rec

    def _write(self, key, value, expire=None):
        path = self._path(key)
        tmp = "%s.tmp.%d" % (path, os.getpid())
        rec = {"k": str(key), "v": str(value), "e": float(expire or 0)}
        with io.open(tmp, "w", encoding="utf-8") as fp:
            json.dump(rec, fp, ensure_ascii=False)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)

    # ---- 接口实现 ----
    def get(self, key):
        rec = self._read(key)
        return rec.get("v") if rec else None

    def set(self, key, value, ttl=None):
        expire = time.time() + max(0.001, float(ttl)) if ttl else 0
        with self._guard():
            self._write(key, value, expire)

    def delete(self, key):
        with self._guard():
            try:
                os.unlink(self._path(key))
            except OSError:
                pass

    def incr(self, key, amount=1, ttl=None):
        with self._guard():
            rec = self._read(key)
            try:
                current = int(rec.get("v")) if rec else 0
            except (TypeError, ValueError):
                current = 0
            current += int(amount)
            try:
                expire = float(rec.get("e") or 0) if rec else 0.0
            except (TypeError, ValueError):
                expire = 0.0
            if ttl and not expire:
                # 第一次写才设 TTL：后续 incr 不刷新窗口，否则滑动窗口永不过期
                expire = time.time() + max(0.001, float(ttl))
            self._write(key, current, expire)
            return current

    def acquire_slot(self, key, ttl):
        ttl = max(0.0, float(ttl))
        with self._guard():
            now = time.time()
            rec = self._read(key)
            if rec:
                try:
                    expire = float(rec.get("e") or 0)
                except (TypeError, ValueError):
                    expire = 0.0
                if expire > now:
                    return expire - now
            # ttl=0 也占一个极短槽，避免退化成无锁
            self._write(key, "1", now + (ttl if ttl > 0 else 1e-6))
            return 0.0

    def keys(self, prefix):
        out = []
        try:
            names = os.listdir(self._dir)
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with io.open(os.path.join(self._dir, name), "r", encoding="utf-8") as fp:
                    rec = json.load(fp)
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict):
                continue
            key = str(rec.get("k") or "")
            try:
                expire = float(rec.get("e") or 0)
            except (TypeError, ValueError):
                expire = 0.0
            if expire and expire <= time.time():
                continue
            if key.startswith(prefix):
                out.append(key)
        return out

    def clear(self, prefix=""):
        for key in self.keys(prefix):
            self.delete(key)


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
    workers = _workers()
    if want in ("file", "fs", "local-file", "local_file"):
        print("[gov][state] 共享状态后端 = file（同机多进程共享限速/时间槽）")
        return FileBackend()
    if want in ("memory", "mem", "local"):
        if workers > 1:
            print("[gov][state][warn] 显式选择 memory 且声明 GOV_WORKERS=%d："
                  "限速/时间槽不跨进程共享，同一站点会被 N 个 worker 各自计数" % workers)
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
    if want == "auto" and workers > 1:
        # 没有 Redis 但声明了多 worker：用同机文件后端，避免「每个进程各限各的」
        print("[gov][state] 未配 Redis 且 GOV_WORKERS=%d，启用文件后端"
              "（同机多进程共享限速；跨机器仍需 Redis）" % workers)
        return FileBackend()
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
    """运维视图：当前后端 + 是否跨进程共享 + 不共享时的后果说明。

    ★ `warning` 不是装饰：多 worker 用内存后端时，限速与时间槽会变成
      「每个进程各算一份」，站点会收到成倍的请求，而且系统不会有任何报错。
    """
    b = backend()
    shared = b.name in ("redis", "file")
    info = {"backend": b.name, "shared": shared, "workers": _workers()}
    if not shared:
        info["warning"] = ("内存后端不跨进程共享：多 worker 部署时同一站点会被各自限速，"
                           "请配 GOV_REDIS_URL 或 GOV_STATE_BACKEND=file")
    elif b.name == "file":
        info["scope"] = "同机多进程"
    return info
