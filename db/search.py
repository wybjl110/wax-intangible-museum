# -*- coding: utf-8 -*-
"""
纹样检索引擎（向量 + 兜底）
============================================================
三条检索路径，自动降级，**返回结构完全一致**：

    1. faiss   —— 向量检索（FAISS 索引，>FAISS_THRESHOLD 条时启用）
    2. numpy   —— 向量检索（暴力余弦，≤FAISS_THRESHOLD 条时启用）
    3. like    —— 关键词模糊匹配（向量不可用时的兜底，不依赖任何模型）

★ 为什么 709 条不用 FAISS：
    512 维 × 709 条 = 36 万个浮点数，numpy 一次矩阵乘是微秒级。
    FAISS 的价值在百万级向量 + 需要 ANN 近似检索时。
    但**接口层先做对**：这里把后端做成可插拔的，超过阈值自动切 FAISS，
    库表结构一行不用改。

★ FAISS 索引是派生缓存，不是真源：
    pattern_embedding 表存全部向量 BLOB，索引随时能从它重建。
    启动时校验 count + model + dim + 内容哈希，任一不符就重建。
    → 不需要 faiss_map.json 这类第二份映射备份（那是有三份状态才会出问题的设计）
"""
import os
import sys
import time
import json
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db.store as store  # noqa: E402
import db.embed as embed  # noqa: E402

# 向量条数超过这个阈值就切换到 FAISS
FAISS_THRESHOLD = 10000

# 编码模型标识：**唯一来源是 db.embed.MODEL_NAME**。
# ★ 别在这里再写一遍字面量 —— 两处定义同一常量必然漂移：
#   实测踩过：embed.py 用 "ViT-B-16"（cn_clip 的模型名），
#   search.py 却写成 "chinese-clip-vit-base-patch16"，
#   结果索引永远查不到向量（模型标识对不上），检索静默退化成 0 结果。
DEFAULT_MODEL = embed.MODEL_NAME

FAISS_INDEX_PATH = os.path.join(BASE_DIR, "db", "index.faiss")

# 图像向量的模型标识（与文本向量不同语义空间，单独一套）
IMAGE_MODEL = embed.MODEL_NAME + "-image"

# ★ 向量变化自动感知：补完向量后不再强制重启服务。
#   指纹必须是「轻」查询：embedding_meta() 要读 ~10MB BLOB 算 SHA-256，
#   每次请求跑一遍比不缓存还慢。这里只查 count / max(id) / sum(id) /
#   max(emb_index)，走 ix_emb_index 覆盖索引，实测 0.29ms，再用 TTL 节流。
#   ★ 不用 SQLite 的 PRAGMA data_version：它反映**整个库文件**的其它连接
#     写入，而每次检索都会写 search_log，会导致「日志一写就误判向量变了」，
#     每 2 秒重载一次全库向量（约 50ms 抖动）。指纹只盯 pattern_embedding。
VECTOR_WATCH_TTL = max(0.5, float(os.getenv("VECTOR_WATCH_TTL", "2")))


def _vector_signature(model):
    """该模型向量集合的轻量指纹；异常返回 None = 本次跳过校验，绝不阻断检索。

    能捕获 INSERT / DELETE / 重建（导入脚本、--vectors-only、--fix-names
    都是删后重插）。★ 同一 id 原地 UPDATE 向量内容不改这四个值，
    那种场景仍需显式 rebuild() 或重启，文档已注明。
    """
    try:
        row = store.q1(
            "SELECT COUNT(*) AS n, COALESCE(MAX(id),0) AS m, "
            "COALESCE(SUM(id),0) AS s, COALESCE(MAX(emb_index),0) AS e "
            "FROM pattern_embedding WHERE model=?", (model,)) or {}
        return (int(row.get("n") or 0), int(row.get("m") or 0),
                int(row.get("s") or 0), int(row.get("e") or 0))
    except Exception:  # noqa: BLE001
        return None


def _index_path_for(model):
    """按模型名给 FAISS 缓存文件分名，避免两套语义空间互相覆盖。"""
    if model == DEFAULT_MODEL:
        return FAISS_INDEX_PATH
    safe = "".join(ch for ch in model if ch.isalnum() or ch in "-_")
    return os.path.join(BASE_DIR, "db", "index.%s.faiss" % safe)


class _Slot:
    """单个模型的向量索引快照。

    ★ 槽位一旦发布到 _Index._slots 就不再修改。rebuild 时整体换成新槽位，
      正在跑的旧请求仍持有旧槽位，既不会读到半成品，也绝不会串到
      另一个语义空间。读者因此完全不需要加锁。
    """
    def __init__(self, model):
        self.model = model
        self.ids = []
        self.mat = None
        self.meta = {"count": 0, "dim": 0, "hash": ""}
        self.engine = "none"
        self.faiss = None
        self.index_file = _index_path_for(model)


class _Index:
    """向量索引持有者：按 model 分槽常驻。

    ★ 早期版本只有一组单例状态（ids/mat/model），文本检索与以图搜图
      交替时每次都要重新读全库向量（实测文本 50ms / 图像 37ms，
      交替 8 次 351ms）；更严重的是 ensure_loaded 在锁外判 model，
      并发下 A 的文本请求可能拿到 B 刚重载的图像矩阵 —— 跨语义空间
      静默错检，无异常无日志。现在每模型一个不可变槽位，两类问题一起消除。
    """
    def __init__(self):
        self._load_lock = threading.RLock()
        self._slots = {}
        # 校验状态放在 Index 上而不是 Slot 上：Slot 一旦发布就完全不可变，
        # 正在跑的旧请求持有旧 Slot 不会因时间戳写入而被改动。
        self._sigs = {}          # model -> 最近一次见到的向量指纹
        self._last_check = {}    # model -> 上次校验时刻（monotonic）

    # ---------- 加载 / 重建 ----------
    def ensure_loaded(self, force=False, model=None):
        """取指定模型槽位；首次加载或库内向量变了才重建。返回槽位（不是 self）。"""
        want = model or DEFAULT_MODEL
        with self._load_lock:
            slot = self._slots.get(want)
            if slot is None or force:
                slot = self._load(want)
                self._slots[want] = slot
                self._sigs[want] = _vector_signature(want)
                self._last_check[want] = time.monotonic()
                return slot
            now = time.monotonic()
            if now - self._last_check.get(want, 0.0) >= VECTOR_WATCH_TTL:
                self._last_check[want] = now
                sig = _vector_signature(want)
                if (sig is not None and self._sigs.get(want) is not None
                        and sig != self._sigs[want]):
                    # 另一个进程刚导入/补齐了向量：整体换槽位。
                    # 旧请求仍持有旧槽位，读到的是完整一致的一份快照。
                    slot = self._load(want)
                    self._slots[want] = slot
                if sig is not None:
                    self._sigs[want] = sig
        return slot

    def _load(self, model):
        """从库构造一个完整槽位；构造完成前不会发布给任何读者。"""
        ids, _idxs, mat = store.load_all_embeddings(model)
        slot = _Slot(model)
        slot.ids = ids
        slot.mat = mat
        slot.meta = store.embedding_meta(model)
        slot.engine = "none" if not ids else (
            "faiss" if len(ids) > FAISS_THRESHOLD else "numpy")
        if slot.engine == "faiss":
            self._build_faiss(slot)
        return slot

    def _build_faiss(self, slot):
        """构建/加载 FAISS 索引。缓存有效就复用，失效就重建。"""
        try:
            import faiss
            import numpy as np
        except ImportError:
            slot.engine = "numpy"   # 没装 faiss 就退回 numpy，不影响功能
            return None

        want = slot.meta.get("hash", "")
        idx_path = slot.index_file
        cache_ok = False
        if os.path.exists(idx_path):
            try:
                index = faiss.read_index(idx_path)
                # 校验缓存是否与库一致：条数 + 指纹写进 sidecar
                side = idx_path + ".meta"
                if os.path.exists(side):
                    with open(side, "r", encoding="utf-8") as fp:
                        info = json.loads(fp.read())
                    cache_ok = (info.get("hash") == want
                                and info.get("count") == slot.meta.get("count")
                                and info.get("dim") == slot.meta.get("dim")
                                and info.get("model") == slot.model
                                and index.ntotal == slot.meta.get("count"))
            except Exception:
                cache_ok = False

        if cache_ok:
            slot.faiss = index
            return index

        # 重建：IndexFlatIP（内积）配合归一化向量 = 余弦相似度
        d = int(slot.mat.shape[1])
        index = faiss.IndexFlatIP(d)
        index.add(np.ascontiguousarray(slot.mat.astype("float32")))
        try:
            faiss.write_index(index, idx_path)
            with open(idx_path + ".meta", "w", encoding="utf-8") as fp:
                json.dump({"hash": want, "count": slot.meta.get("count"),
                           "dim": slot.meta.get("dim"), "model": slot.model},
                          fp, ensure_ascii=False)
        except Exception:
            pass   # 写不进去（只读文件系统）也不影响本次运行
        slot.faiss = index
        return index

    def rebuild(self, model=None):
        """强制从库重建指定模型（原地 UPDATE 向量内容等非增删场景仍需要）。"""
        want = model or DEFAULT_MODEL
        with self._load_lock:
            self._slots[want] = self._load(want)
            self._sigs[want] = _vector_signature(want)
            self._last_check[want] = time.monotonic()
        return self

    # ---------- 检索 ----------
    def search(self, vec, top_k=20, model=None, filters=None):
        """
        向量检索。返回 [(pattern_id, score), ...]，score 为余弦相似度。
        索引不可用时返回空列表（调用方降级到 like）。

        model=None → 默认文本模型；传 IMAGE_MODEL 则在图像向量集合里检索。
        filters 非空时**过滤条件下推**：先缩到候选子集再排序。
        """
        import numpy as np
        slot = self.ensure_loaded(model=model)
        # 槽位不可变：mat/ids 一定属于本次请求的语义空间，其它线程
        # 重建别的模型不会影响这里，读路径不需要加锁。
        mat = slot.mat
        ids = list(slot.ids)
        engine = slot.engine
        faiss_index = slot.faiss
        if mat is None or not ids:
            return []

        v = np.asarray(vec, dtype="float32").ravel()
        n = float(np.linalg.norm(v))
        if n > 0:
            v = v / n

        # ★ 过滤条件下推：先在候选 id 集合上缩小矩阵，再排序。
        #   不做这一步，「花 + 布依族」会因为 top10 里恰好没有布依族
        #   而召回 0 条 —— 条件越窄越容易空（实测过）。
        #   子集小的时候直接对子集算矩阵乘，反而更快。
        # 无论是否传了结构化过滤条件，都必须先限定 display != 0。
        # 否则无过滤的向量检索会把只供 AI 版样库使用的隐藏记录返回到公开页面。
        if filters is not None:
            cand = store.q("SELECT id FROM pattern WHERE display != 0"
                           + _filter_sql(filters) + " ORDER BY id",
                           _filter_args(filters))
            allow = {int(r["id"]) for r in cand}
            if not allow:
                return []
            sel = [i for i, pid in enumerate(ids) if pid in allow]
            if not sel:
                return []
            sub = mat[sel]
            sub_ids = [ids[i] for i in sel]
            k = min(int(top_k), len(sub_ids))
            if k <= 0:
                return []
            scores = sub @ v
            idx = np.argpartition(-scores, k - 1)[:k]
            idx = idx[np.argsort(-scores[idx])]
            return [(sub_ids[int(i)], float(scores[int(i)])) for i in idx]

        if engine == "faiss" and faiss_index is not None:
            try:
                D, I = faiss_index.search(np.ascontiguousarray(v.reshape(1, -1)), int(top_k))
                out = []
                for score, idx in zip(D[0], I[0]):
                    if idx < 0 or idx >= len(ids):
                        continue
                    out.append((ids[idx], float(score)))
                return out
            except Exception:
                pass   # FAISS 出错则退回 numpy

        # numpy 暴力：一次矩阵乘
        scores = mat @ v
        k = min(int(top_k), len(ids))
        if k <= 0:
            return []
        idx = np.argpartition(-scores, k - 1)[:k]
        idx = idx[np.argsort(-scores[idx])]
        return [(ids[int(i)], float(scores[int(i)])) for i in idx]

    def status(self, model=None):
        slot = self.ensure_loaded(model=model)
        return {
            "engine": slot.engine,
            "model": slot.model,
            "count": len(slot.ids),
            "dim": int(slot.mat.shape[1]) if slot.mat is not None and len(slot.mat) else 0,
            "threshold": FAISS_THRESHOLD,
            "metaHash": slot.meta.get("hash", "")[:16],
            "indexFile": os.path.exists(slot.index_file),
        }


import json  # noqa: E402  （放在这里是为了 _build_faiss 里用到）


INDEX = _Index()


def _filter_sql(filters):
    """把过滤条件变成 SQL 片段（不含 WHERE）。"""
    parts, _args = _filter_parts(filters)
    return (" AND " + " AND ".join(parts)) if parts else ""


def _filter_args(filters):
    """过滤条件的 SQL 参数（顺序必须与 _filter_sql 一致）。"""
    _parts, args = _filter_parts(filters)
    return args


def _filter_parts(filters):
    """过滤条件 → (SQL 片段列表, 参数列表)。"""
    parts, args = [], []
    for key, col in (("ethnicity", "ethnicity"), ("category", "category"),
                     ("craft", "craft")):
        v = (filters.get(key) or "").strip()
        if v:
            parts.append("%s=?" % col)
            args.append(v)
    return parts, args



# ============================================================
# 统一检索入口
# ============================================================
def search_by_vector(vec, top_k=20, filters=None, mode="text", query="",
                     model=None):
    """
    向量检索。返回 (results, engine, latency_ms)。
    results: [{pattern, score}, ...]

    ★ model 决定在哪个语义空间里检索：
        None / DEFAULT_MODEL → 文本向量（以文搜纹）
        IMAGE_MODEL          → 图像向量（以图搜图）
      两者**不可混检** —— 图像塔与文本塔的向量不在同一空间。

    ★ 过滤条件**下推**到候选集（不是「先召回 top_k 再过滤」）：
      先按民族/分类/工艺把候选缩到该子集，再在这个子集里做向量排序。
      否则「花 + 布依族」会因为 top10 里恰好没有布依族而召回 0 条 ——
      条件越窄越容易空（实测：花+布依族 → 空 → 降级到 LIKE）。
      子集小的时候直接在子集上暴力算，反而更快。
    """
    t0 = time.perf_counter()
    filters = filters or {}
    try:
        pairs = INDEX.search(vec, top_k=top_k, model=model, filters=filters)
    except Exception:
        pairs = []
    if not pairs:
        return [], "none", int((time.perf_counter() - t0) * 1000)

    pid_list = [p for p, _ in pairs]
    rows = store.get_patterns_by_ids(pid_list)
    by_id = {r["id"]: r for r in rows}
    out = []
    for pid, score in pairs:
        row = by_id.get(pid)
        if not row:
            continue
        if not _pass_filters(row, filters):
            continue
        out.append({"pattern": row, "score": round(float(score), 6)})
        if len(out) >= top_k:
            break

    # 从本次检索所用模型的槽位取引擎名，别再用全局单例的 engine
    # （分槽后它已不存在，且图像检索应记图像槽位的引擎）。
    engine = INDEX.status(model=model)["engine"]
    dt = int((time.perf_counter() - t0) * 1000)
    try:
        store.log_search(mode, query, engine, filters, top_k, dt, len(out))
    except Exception:
        pass
    return out, engine, dt


def search_by_keyword(keyword, top_k=20, filters=None, mode="text"):
    """
    ★ 兜底路径：LIKE 模糊匹配 + 结构化过滤。
    返回结构与向量检索完全一致（score 为 0，因为没有语义分）。
    """
    t0 = time.perf_counter()
    filters = filters or {}
    # 结构化条件下推到 SQL：LIKE 的 LIMIT 必须在过滤之后，
    # 否则「花 + 白族」这类组合会因前 N 条命中里没有该民族而返回 0 条。
    # _pass_filters 保留做二次校验（含 display 口径），不影响性能。
    rows = store.search_like(keyword, limit=max(top_k * 5, 50), filters=filters)
    out = []
    for row in rows:
        if not _pass_filters(row, filters):
            continue
        out.append({"pattern": row, "score": 0.0})
        if len(out) >= top_k:
            break
    dt = int((time.perf_counter() - t0) * 1000)
    try:
        store.log_search(mode, keyword, "like", filters, top_k, dt, len(out))
    except Exception:
        pass
    return out, "like", dt


def _pass_filters(row, filters):
    """结构化过滤：民族 / 分类 / 工艺，并统一拦截未公开记录。"""
    if not row.get("display"):
        return False
    if filters.get("ethnicity") and row.get("ethnicity") != filters["ethnicity"]:
        return False
    if filters.get("category") and row.get("category") != filters["category"]:
        return False
    if filters.get("craft") and row.get("craft") != filters["craft"]:
        return False
    return True


def search(keyword=None, vec=None, top_k=20, filters=None, mode="text",
           model=None):
    """
    ★ 统一入口：优先向量，失败/无向量降级关键词。

    降级触发条件（任一）：
        · 库里没有向量（还没跑向量化）
        · 向量检索抛异常
        · 编码器不可用（调用方拿不到 vec，keyword 兜底）

    model=None → 文本向量空间；传 IMAGE_MODEL → 图像向量空间。
    ★ 图像检索**不降级到关键词** —— 图像查询没有关键词可用，
      硬降级会返回一堆不相关的纹样，比返回空更糟。
    """
    if vec is not None:
        results, engine, dt = search_by_vector(
            vec, top_k, filters, mode, keyword or "", model=model)
        if results or engine == "none":
            return results, engine, dt
    if keyword:
        return search_by_keyword(keyword, top_k, filters, mode)
    return [], "none", 0


def facets(filters=None):
    """
    过滤面板用的维度取值 + 计数。

    ★ 统计口径 = display != 0 的可见集（初版 48 条深度录入纹样，
      接入 Pattern Library 后 2,228 条），与纹样库列表接口一致。
      初版若按全库 709 条统计，会列出 47 个民族 —— 其中 43 个在页面上
      点了是 0 结果，这正是原硬编码筛选器的问题（20 个按钮里 17 个是死的）。
      现在分面一律从可见集实时聚合，新增素材自动出现在筛选项中。

    ★ 分面联动（2026-11-07 第五轮）：传 filters 时，每个维度按「除自己以外
      的其他条件」计数 —— 这是分面检索的标准语义。否则选了「白族」之后，
      民族下拉里其他民族仍显示全局数字，点进去却是 0 条，用户会以为坏了。
      维度自身被排除，才能看到「换成苗族有多少条」。
    """
    filters = {k: v for k, v in (filters or {}).items() if v}
    dims = ("ethnicity", "category", "craft", "copyright")
    data = {}
    for dim in dims:
        sub = {k: v for k, v in filters.items() if k != dim}
        where, args = store._browse_filters(display_only=True, **sub)
        where = list(where) + ["p.%s != ''" % dim]
        sql = ("SELECT p.%s AS v, COUNT(*) AS n FROM pattern p WHERE %s "
               "GROUP BY p.%s ORDER BY n DESC, v ASC"
               % (dim, " AND ".join(where), dim))
        data[dim] = store.q(sql, args)
    # 顶部「共 N 件」按当前全部条件；与列表接口的 total 同源，不会打架。
    try:
        data["matched"] = store.count_patterns_filtered(**filters)
    except Exception:  # noqa: BLE001
        pass
    return data


def selftest():
    """检索层自检：向量检索 + 兜底 + 降级。"""
    import numpy as np
    ok, fail = 0, 0

    def ck(label, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s" % label)

    store.init_db()

    # ★ 防漂移：模型标识必须在 search / embed / 库三处一致。
    #   实测踩过：embed.py 用 "ViT-B-16"，search.py 写成 "chinese-clip-vit-base-patch16"，
    #   结果索引查不到任何向量、检索静默返回 0 结果 —— 不报错，看不出来。
    ck("模型标识与 embed 模块一致", DEFAULT_MODEL == embed.MODEL_NAME)
    ck("图像模型标识是文本模型 + '-image'",
       IMAGE_MODEL == embed.MODEL_NAME + "-image")
    ck("文本与图像模型不同（不可混检）", IMAGE_MODEL != DEFAULT_MODEL)
    models_in_db = [r["model"] for r in store.q(
        "SELECT DISTINCT model FROM pattern_embedding")]
    ck("库中向量模型与当前模型一致（或库为空）",
       (not models_in_db) or (DEFAULT_MODEL in models_in_db))
    if models_in_db and DEFAULT_MODEL not in models_in_db:
        print("  库中模型=%s 当前=%s（不匹配，向量检索会静默返回 0 结果）"
              % (models_in_db, DEFAULT_MODEL))

    # 造 3 条带向量的测试纹样
    test_ids = []
    for i in range(3):
        rec = {"id": 999800 + i, "name": "检索自检%d" % i, "category": "几何纹",
               "ethnicity": "苗族", "craft": "蜡染", "features": "自检",
               "description": "自检描述", "meaning": "", "price": 100,
               # display=1：检索层默认只搜「深度录入」的可见纹样（display!=0），
               # 自检数据不设这个标记会被可见集过滤掉，导致断言假失败
               "display": True}
        store.upsert_pattern(rec)
        v = np.zeros(512, dtype=np.float32)
        v[i] = 1.0
        store.save_embedding(999800 + i, DEFAULT_MODEL, v)
        test_ids.append(999800 + i)

    INDEX.rebuild()
    ck("索引重建后有条目", INDEX.status()["count"] >= 3)

    probe = np.zeros(512, dtype=np.float32)
    probe[0] = 1.0
    res, engine, dt = search_by_vector(probe, top_k=5)
    ck("向量检索有结果", len(res) >= 1)
    ck("最近邻命中第 0 条", res and res[0]["pattern"]["id"] == 999800)
    ck("分数接近 1.0", res and res[0]["score"] > 0.99)

    # ★ 过滤条件下推后，返回结果必须**全部**符合过滤条件
    #   （旧行为是「先召回 top_k 再过滤」，侗族子集恰好为空 → 0 条；
    #    现在是「先缩子集再排序」，侗族子集有内容 → 返回侗族纹样）
    res2, engine2, _ = search_by_vector(probe, top_k=5, filters={"ethnicity": "苗族"})
    ck("过滤后仍有结果", len(res2) >= 1)
    ck("过滤结果民族全部符合条件",
       res2 and all(r["pattern"]["ethnicity"] == "苗族" for r in res2))
    res3, _, _ = search_by_vector(probe, top_k=5, filters={"ethnicity": "侗族"})
    ck("换民族过滤结果全变", all(r["pattern"]["ethnicity"] == "侗族" for r in res3))
    ck("过滤下推不返回越权结果",
       not (res2 and res3 and
            {r["pattern"]["id"] for r in res2} & {r["pattern"]["id"] for r in res3}))

    # 兜底：关键词
    kw, eng_kw, _ = search_by_keyword("检索自检", top_k=5)
    ck("关键词兜底命中", len(kw) >= 1 and eng_kw == "like")
    ck("兜底结果结构一致", kw and "pattern" in kw[0] and "score" in kw[0])

    # 统一入口：给了 vec 走向量
    res_u, eng_u, _ = search(keyword="检索自检", vec=probe, top_k=5)
    ck("统一入口优先向量", eng_u in ("numpy", "faiss"))

    # 统一入口：只给关键词走 like
    res_k, eng_k, _ = search(keyword="检索自检", vec=None, top_k=5)
    ck("统一入口无向量走兜底", eng_k == "like")

    st = INDEX.status()
    ck("状态含 engine/model/count", all(k in st for k in ("engine", "model", "count")))

    fa = facets()
    ck("facets 三维度齐全", all(len(fa[k]) > 0 for k in ("ethnicity", "category", "craft")))

    # 清理
    for pid in test_ids:
        store.execute("DELETE FROM pattern_embedding WHERE pattern_id=?", (pid,))
        store.execute("DELETE FROM pattern_tag WHERE pattern_id=?", (pid,))
        store.execute("DELETE FROM pattern WHERE id=?", (pid,))
    INDEX.rebuild()

    print("检索层自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
