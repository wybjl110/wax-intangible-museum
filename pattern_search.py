# -*- coding: utf-8 -*-
"""
纹样检索 HTTP 接口
============================================================
按项目既有约定做成独立模块，由 server.py 一行挂载：

    import pattern_search
    pattern_search.register(app)

★ 与 board_engine.py 同构：模块自带全量自检，不另开 verify_*.py。

接口清单
------------------------------------------------------------
    GET  /api/search/facets      过滤维度（民族/分类/工艺）+ 计数
    GET  /api/search/patterns     列表浏览（分页 + 结构化过滤）
    GET  /api/search/detail/<id>  纹样详情
    POST /api/search/text         文字检索（向量优先，失败降级关键词）
    POST /api/search/image        图片检索（向量优先，失败降级关键词）
    GET  /api/search/health       检索能力与向量覆盖率
    GET  /api/search/tags         标签云

统一响应格式（与项目现有接口一致）
------------------------------------------------------------
    成功：{"code": 200, "data": {...}}
    失败：{"code": 400, "msg": "原因"}  + 对应 HTTP 状态码

★ 降级透明：引擎从 faiss → numpy → like 自动切换，
  响应里的 engine 字段如实告知前端走了哪条路，不假装。
"""
import os
import sys
import time
import json
import secrets
import threading

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# ★ 只退一层：pattern_search.py 在**项目根**，dirname(__file__) 就是根目录。
#   写成 dirname(dirname(__file__)) 会多退一层 → 变成 D:\webui，
#   于是 UPLOAD_TMP 指向 D:\webui\static\upload_temp（项目外），
#   静态资源挂载也全部指空。实测踩过：/preview、/svg、/glb 三个前缀
#   在 server.py 里用的是自己的 BASE_DIR（正确），但这里的上传目录是错的。
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import request, jsonify

import db.store as store
import db.search as search
import db.embed as embed
import db.binding as binding
import security
import security.upload as security_upload

# 上传目录（临时，定期清理）
UPLOAD_TMP = os.path.join(BASE_DIR, "static", "upload_temp")
MAX_UPLOAD_BYTES = 12 * 1024 * 1024        # 12MB
ALLOWED_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
MAX_TOP_K = 100

# 分面（民族/分类/工艺/授权状态）是全表 GROUP BY，数据只在导入或编辑时变化。
# 按「库内容指纹 + TTL」缓存，既避免每个页面打开都做 4 次聚合，
# 也不会因为缓存让刚导入的纹样在筛选下拉里迟迟不出现。
_FACETS_TTL = max(5.0, float(os.getenv("FACETS_TTL", "60")))
_FACETS_CACHE = {}
_FACETS_CACHE_MAX = 48
_FACETS_LOCK = threading.Lock()


def _facets_data(filters=None):
    """分面数据（按当前筛选条件联动），命中缓存时零 SQL。

    ★ 缓存键必须包含筛选条件：不同条件的计数不同，共用一个 key 会让
      切筛选后看到上一次的数字。同时限制条目数，避免任意 query 把内存撑爆。
    """
    filters = {k: v for k, v in (filters or {}).items() if v}
    key = tuple(sorted(filters.items()))
    try:
        sig = binding.payload_signature()
    except Exception:  # noqa: BLE001
        sig = None
    now = time.monotonic()
    with _FACETS_LOCK:
        c = _FACETS_CACHE.get(key)
        if (c and now - c["at"] < _FACETS_TTL
                and (sig is None or c["sig"] == sig)):
            return c["data"]
        data = search.facets(filters)
        if len(_FACETS_CACHE) >= _FACETS_CACHE_MAX:
            # 简单淘汰：清掉过期项，仍然满就整体清空（分面重算很便宜）。
            for k, v in list(_FACETS_CACHE.items()):
                if now - v["at"] >= _FACETS_TTL:
                    _FACETS_CACHE.pop(k, None)
            if len(_FACETS_CACHE) >= _FACETS_CACHE_MAX:
                _FACETS_CACHE.clear()
        _FACETS_CACHE[key] = {"sig": sig, "at": now, "data": data}
        return data


def _cleanup_authorized():
    """清理接口鉴权。

    生产：配置 SEARCH_CLEANUP_TOKEN，cron / systemd timer 带 X-Cleanup-Token 调用。
    未配置令牌时只允许本机回环地址（本地开发的典型形态），公网访问一律 403。
    令牌比较用 compare_digest，避免定时攻击。
    """
    token = (os.getenv("SEARCH_CLEANUP_TOKEN") or "").strip()
    if token:
        return secrets.compare_digest(
            str(request.headers.get("X-Cleanup-Token", "")), token)
    return request.remote_addr in ("127.0.0.1", "::1", "localhost")


def _err(msg, code=400):
    return jsonify({"code": code, "msg": msg}), code


def _err_500(err):
    """内部错误只记日志，不把原始异常回显给客户端。

    异常字符串可能带完整 SQL、数据库绝对路径、表结构或驱动信息，
    直接回给客户端等于给探测后端的人递地图。
    """
    try:
        from flask import current_app
        current_app.logger.exception("检索接口内部错误：%s", err)
    except Exception:  # noqa: BLE001
        pass
    return _err("服务内部错误，请稍后重试", 500)


def _req_args():
    """
    取请求参数，统一处理 JSON / form / query 三种来源。

    ★ 别直接用 request.json：multipart/form-data 请求（图片上传）访问它
      会抛 415 Unsupported Media Type —— Flask 认为「你要 JSON 但我没给」。
      实测踩过：图片检索接口因此 500。
    """
    args = {}
    args.update(request.args.to_dict())
    if request.mimetype == "application/json":
        try:
            body = request.get_json(silent=True) or {}
            if isinstance(body, dict):
                args.update(body)
        except Exception:
            pass
    elif request.form:
        args.update(request.form.to_dict())
    return args


def _filters():
    """从请求参数取结构化过滤条件。"""
    args = _req_args()
    out = {}
    for k in ("ethnicity", "category", "craft"):
        v = str(args.get(k) or "").strip()
        if v:
            out[k] = v
    return out


def _top_k():
    try:
        k = int(_req_args().get("top_k") or 20)
    except (TypeError, ValueError):
        k = 20
    return max(1, min(k, MAX_TOP_K))


def _pack(items):
    """把检索结果打包成前端要的形状。"""
    out = []
    for it in items:
        p = it["pattern"]
        out.append({
            "id": p["id"],
            "name": p["name"],
            "category": p["category"],
            "ethnicity": p["ethnicity"],
            "craft": p["craft"],
            "region": p["region"],
            "code": p["data_collection_code"] or ("SQN-%04d" % int(p["id"])),
            "price": p["price"],
            "image": p["image"],
            "imageStatus": p["image_status"],
            "copyright": p["copyright"],
            "description": p["description"],
            "meaning": p["meaning"],
            "features": p["features"],
            # 拼音：前端要判断「为什么这条出现在结果里」——
            # 敲 taiyangwen 命中「芒纹（太阳纹）」时字面上没有拉丁字符，
            # 没有这个字段就无法给出任何命中提示。
            "pinyin": p.get("name_pinyin") or "",
            "score": it.get("score", 0.0),
        })
    return out


def register(app):
    """把接口挂到 Flask app 上。"""
    # 建表 / 索引属于启动期一次性工作。早期 7 个接口里各调一次 init_db()，
    # 导致每个只读请求都解析全量 DDL + 2 次写事务 + 抢全局写锁，
    # 还每请求改写 initialized_at。移到注册阶段只做一次。
    store.init_db()
    # Werkzeug 在读取请求体阶段就拦截超大上传，避免图片检索里
    # f.read() 把整个文件读进内存之后才校验 12MB 上限。
    app.config.setdefault("MAX_CONTENT_LENGTH", 13 * 1024 * 1024)

    # ---------- 过滤维度 ----------
    @app.route("/api/search/facets", methods=["GET"])
    @security.rate_limit("default")
    def search_facets():
        try:
            # 分面联动：带上当前筛选条件，各维度按「除自己以外」的条件计数。
            f = _filters()
            filters = {
                "ethnicity": f.get("ethnicity"),
                "category": f.get("category"),
                "craft": f.get("craft"),
                "copyright": (request.args.get("copyright") or "").strip()[:32],
                "keyword": (request.args.get("q") or request.args.get("query") or "").strip()[:80],
            }
            return jsonify({"code": 200, "data": _facets_data(filters)})
        except Exception as err:
            return _err_500(err)

    # ---------- 列表浏览 ----------
    @app.route("/api/search/patterns", methods=["GET"])
    # 列表是轻量 SQL（部分索引 + LIMIT），与 320ms 防抖匹配用 browse 组；
    # /api/search/text 的向量编码仍走更严的 search 组。
    @security.rate_limit("browse")
    def search_patterns():
        try:
            f = _filters()
            try:
                limit = int(request.args.get("limit") or 20)
                offset = int(request.args.get("offset") or 0)
            except (TypeError, ValueError):
                limit, offset = 20, 0
            limit = max(1, min(limit, MAX_TOP_K))
            offset = min(100000, max(0, offset))
            keyword = (request.args.get("q") or request.args.get("query") or "").strip()[:80]
            copyright = (request.args.get("copyright") or "").strip()[:32]
            sort = (request.args.get("sort") or "default").strip()
            if sort not in ("default", "newest", "oldest", "name"):
                sort = "default"
            rows = store.list_patterns(
                ethnicity=f.get("ethnicity"), category=f.get("category"),
                craft=f.get("craft"), limit=limit, offset=offset,
                keyword=keyword, sort=sort, copyright=copyright)
            return jsonify({
                "code": 200,
                "data": {
                    "total": store.count_patterns_filtered(
                        ethnicity=f.get("ethnicity"), category=f.get("category"),
                        craft=f.get("craft"), keyword=keyword, copyright=copyright),
                    "limit": limit,
                    "offset": offset,
                    "query": keyword,
                    "sort": sort,
                    "items": _pack([{"pattern": r, "score": 0.0} for r in rows]),
                },
            })
        except Exception as err:
            return _err_500(err)

    # ---------- 详情 ----------
    @app.route("/api/search/detail/<int:pid>", methods=["GET"])
    @security.rate_limit("default")
    def search_detail(pid):
        try:
            row = store.get_pattern(pid)
            if not row or not row.get("display"):
                return _err("纹样不存在或未公开", 404)
            tags = store.q("SELECT tag FROM pattern_tag WHERE pattern_id=?", (pid,))
            assets = store.q("SELECT kind, path, bytes, checksum FROM pattern_asset "
                             "WHERE pattern_id=? ORDER BY id", (pid,))
            source = store.q1("SELECT original_name, source_url, source_image_url, "
                              "source_keyword, width, height, imported_at "
                              "FROM pattern_source WHERE pattern_id=?", (pid,)) or {}
            full = binding.row_to_front(row)
            # 完整详情与列表摘要同时提供：新页面用 pattern，旧调用方仍可用 brief。
            full["assets"] = assets
            return jsonify({"code": 200, "data": {
                "pattern": full,
                "brief": _pack([{"pattern": row, "score": 1.0}])[0],
                "tags": [t["tag"] for t in tags],
                "assets": assets,
                "source": source,
            }})
        except Exception as err:
            return _err_500(err)

    # ---------- 文字检索 ----------
    @app.route("/api/search/text", methods=["POST"])
    @security.rate_limit("search")
    def search_text():
        try:
            data = request.get_json(silent=True) or {}
            keyword = (data.get("query") or data.get("q") or "").strip()[:80]
            if not keyword:
                return _err("检索词不能为空")
            top_k = _top_k()
            filters = _filters()

            vec = None
            engine_note = ""
            try:
                vec = embed.ENCODER.encode_text(keyword)
                if vec is None:
                    engine_note = embed.ENCODER.reason
            except Exception as exc:               # noqa: BLE001
                engine_note = str(exc)

            # 文字检索走**文本向量空间**（与图像向量空间严格分开）
            items, engine, dt = search.search(
                keyword=keyword, vec=vec, top_k=top_k,
                filters=filters, mode="text", model=search.DEFAULT_MODEL)
            if engine == "like" and engine_note:
                # 降级原因只进日志，不把模型加载异常 / 路径回显给客户端。
                try:
                    from flask import current_app
                    current_app.logger.warning("向量检索降级：%s", engine_note[:200])
                except Exception:  # noqa: BLE001
                    pass
                engine = "like（向量服务暂不可用）"
            return jsonify({"code": 200, "data": {
                "engine": engine,
                "latencyMs": dt,
                "total": len(items),
                "items": _pack(items),
            }})
        except Exception as err:
            return _err_500(err)

    # ---------- 图片检索 ----------
    @app.route("/api/search/image", methods=["POST"])
    @security.rate_limit("upload")
    # ★ 公开检索接口，鉴权不依赖 Cookie（谁都能传图检索）→ 免疫 CSRF
    @security.csrf_protect(cookie_auth=False)
    def search_image():
        try:
            if "image" not in request.files:
                return _err("缺少上传文件（字段名 image）")
            f = request.files["image"]
            if not f or not f.filename:
                return _err("上传文件为空")

            # ★ 文件上传安全（security/upload.py）：
            #   大小 → 扩展名白名单 → 魔数嗅探 → 真实解码 → 尺寸检查
            #   → 重编码成 PNG 落盘（原始字节里的任何附加内容全部消失）
            blob = f.read()
            try:
                path, meta = security_upload.safe_save(
                    blob, f.filename, UPLOAD_TMP,
                    max_bytes=MAX_UPLOAD_BYTES, keep_png=True)
            except security_upload.UploadError as err:
                return _err(err.message, err.code)

            top_k = _top_k()
            filters = _filters()

            vec = None
            engine_note = ""
            try:
                vec = embed.ENCODER.encode_image(path)
                if vec is None:
                    engine_note = embed.ENCODER.reason or "图像编码返回空"
            except Exception as exc:               # noqa: BLE001
                engine_note = str(exc)

            # ★ 图像检索必须在**图像向量空间**里做：
            #   图像塔与文本塔的向量不在同一语义空间，混检会得到完全错误的结果。
            img_n = store.embedding_count(search.IMAGE_MODEL)
            items, engine, dt = search.search_by_vector(
                vec, top_k=top_k, filters=filters, mode="image",
                model=search.IMAGE_MODEL)
            if not items:
                # 没有图像向量可用 → 如实告知，不静默返回空
                reason = engine_note or (
                    "图像向量库为空（%d 条）—— 需要先跑 build_image_vectors" % img_n
                    if img_n == 0 else "图像向量库无匹配")
                engine = "none（%s）" % reason[:100]
            return jsonify({"code": 200, "data": {
                "engine": engine,
                "latencyMs": dt,
                "total": len(items),
                "items": _pack(items),
                "note": engine_note[:200],
                "imageVectors": img_n,
            }})
        except Exception as err:
            return _err_500(err)

    # ---------- 上传临时文件清理（供 cron 调用）----------
    @app.route("/api/search/cleanup-uploads", methods=["POST"])
    @security.rate_limit("default")
    @security.csrf_protect(cookie_auth=False)
    def search_cleanup_uploads():
        """清理过期的上传临时文件。

        ★ 这些是用户上传的检索图片（含用户上传内容），
          不该长期留在服务器上 —— 既是磁盘问题也是隐私问题。
        ★ 这是一个有副作用的写操作，不能像早期版本那样完全公开：
          · 配置了 SEARCH_CLEANUP_TOKEN → 校验 X-Cleanup-Token（定时任务用）
          · 未配置 → 只允许 127.0.0.1 / ::1（本地 cron 的典型形态）
          公网直接 POST 一律 403，避免被当成免费的「删文件」接口反复调用。
        """
        if not _cleanup_authorized():
            return _err("清理接口仅限本机调用或提供有效令牌", 403)
        try:
            max_age = int(os.getenv("UPLOAD_MAX_AGE", "21600"))
            max_files = int(os.getenv("UPLOAD_MAX_FILES", "200"))
            n = security_upload.cleanup_dir(UPLOAD_TMP, max_age, max_files)
            return jsonify({"code": 200, "data": {
                "removed": n,
                "scan": security_upload.scan_upload_dir(UPLOAD_TMP),
            }})
        except Exception as err:
            return _err_500(err)

    # ---------- 标签云 ----------
    @app.route("/api/search/tags", methods=["GET"])
    @security.rate_limit("default")
    def search_tags():
        try:
            try:
                limit = int(request.args.get("limit") or 60)
            except (TypeError, ValueError):
                limit = 60
            limit = max(1, min(limit, 300))
            return jsonify({"code": 200, "data": store.all_tags()[:limit]})
        except Exception as err:
            return _err_500(err)

    # ---------- 健康检查 ----------
    @app.route("/api/search/health", methods=["GET"])
    def search_health():
        try:
            return jsonify({"code": 200, "data": {
                "db": {
                    "backend": "mysql" if store.is_mysql() else "sqlite",
                    "file": os.path.basename(store.DB_FILE) if not store.is_mysql() else "",
                    "patterns": store.count_patterns(),
                    "patternsVisible": store.count_patterns(display_only=True),
                },
                # 文本向量索引（以文搜纹）
                "index": search.INDEX.status(search.DEFAULT_MODEL),
                # 图像向量索引（以图搜图）—— 独立的一套，不与文本混检
                "imageIndex": search.INDEX.status(search.IMAGE_MODEL),
                "encoder": embed.ENCODER.status(),
                "coverage": embed.coverage_report(),
                "notes": [
                    "图像向量与文本向量分属不同语义空间，不可混检",
                    "向量检索不可用时自动降级为 LIKE 关键词匹配",
                    "图像检索需要先跑 build_image_vectors 才有语料",
                ],
            }})
        except Exception as err:
            return _err_500(err)


# ============================================================
# 上传临时文件清理
# ============================================================
def cleanup_uploads(max_age_hours=6):
    """
    清理 upload_temp 里过期文件。

    ★ 这些是用户上传的检索图，含用户上传内容，
      不该长期留在服务器上 —— 这是上线必须处理的一项。
    调用方：定时任务（cron / systemd timer），或每次启动时跑一次。
    """
    if not os.path.isdir(UPLOAD_TMP):
        return 0
    now = time.time()
    removed = 0
    for name in os.listdir(UPLOAD_TMP):
        p = os.path.join(UPLOAD_TMP, name)
        try:
            if not os.path.isfile(p):
                continue
            if now - os.path.getmtime(p) > max_age_hours * 3600:
                os.remove(p)
                removed += 1
        except OSError:
            continue
    return removed


# ============================================================
# 自检
# ============================================================
def selftest():
    """接口层自检：用 Flask test_client 打真实 HTTP。"""
    ok, fail = 0, 0

    def ck(label, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s" % label)

    from flask import Flask
    test_app = Flask(__name__)
    register(test_app)
    client = test_app.test_client()

    store.init_db()

    # ★ BASE_DIR 必须指向项目根 —— 写错一层会让上传目录跑到项目外。
    ck("BASE_DIR 指向项目根", os.path.isdir(os.path.join(BASE_DIR, "db")))
    ck("BASE_DIR 下有 frontend 目录",
       os.path.isdir(os.path.join(BASE_DIR, "frontend", "public")))
    ck("UPLOAD_TMP 在项目内", UPLOAD_TMP.startswith(BASE_DIR))

    r = client.get("/api/search/facets")
    ck("facets 200", r.status_code == 200)
    ck("facets 含三维度", r.status_code == 200 and all(
        k in r.get_json()["data"] for k in ("ethnicity", "category", "craft")))

    r = client.get("/api/search/patterns?limit=5")
    d = r.get_json()["data"]
    ck("列表 200 且有数据", r.status_code == 200 and len(d["items"]) == 5)
    ck("列表项字段完整", d["items"] and all(
        k in d["items"][0] for k in ("id", "name", "ethnicity", "category", "score")))

    probe = d["items"][0]["name"][:2]
    r = client.get("/api/search/patterns",
                   query_string={"q": probe, "sort": "name", "limit": 5})
    ck("关键词与排序组合查询 200", r.status_code == 200)
    ck("关键词查询有结果", r.status_code == 200 and r.get_json()["data"]["total"] >= 1)
    r = client.get("/api/search/facets")
    ck("facets 含授权状态", "copyright" in r.get_json()["data"])

    r = client.get("/api/search/patterns?ethnicity=苗族&limit=3")
    items = r.get_json()["data"]["items"]
    ck("民族过滤生效", all(i["ethnicity"] == "苗族" for i in items))

    r = client.post("/api/search/text", json={"query": "蝴蝶", "top_k": 5})
    ck("文字检索 200", r.status_code == 200)
    d = r.get_json()["data"]
    ck("文字检索返回 engine 字段", "engine" in d)
    ck("文字检索返回 items", isinstance(d.get("items"), list))

    r = client.post("/api/search/text", json={"query": ""})
    ck("空检索词 400", r.status_code == 400)

    r = client.post("/api/search/image", data={})
    ck("缺文件 400", r.status_code == 400)

    # ★ multipart 请求不得触碰 request.json
    #   实测踩过：_filters() 里直接读 request.json，
    #   图片上传（multipart/form-data）会抛 415 → 接口 500。
    import io as _io
    import os as _os
    # ⚠️ 必须挑**小文件**做测试：pattern-img/121.jpg 是 24.7MB 的原图，
    #   用它会撞上 12MB 上限返 413，测的就不是「能不能传」而是「会不会被拒」。
    _img, _img_size = None, 0
    for _root, _dirs, _files in _os.walk(
            _os.path.join(BASE_DIR, "frontend", "public", "pages", "pattern-img")):
        for _f in _files:
            if not _f.lower().endswith((".jpg", ".jpeg", ".png")):
                continue
            _p = _os.path.join(_root, _f)
            _sz = _os.path.getsize(_p)
            if _sz < 512 * 1024:          # 取一张 512KB 以内的
                _img, _img_size = _p, _sz
                break
        if _img:
            break          # ★ 找到就停，外层也要 break
    if _img:
        with open(_img, "rb") as _fp:
            _raw = _fp.read()
        r = client.post("/api/search/image",
                        data={"image": (_io.BytesIO(_raw), "t.jpg")},
                        content_type="multipart/form-data")
        ck("图片上传不 500（multipart 不碰 request.json）", r.status_code == 200)
        if r.status_code == 200:
            _d = r.get_json()["data"]
            ck("图片检索返回 engine 字段", "engine" in _d)
            ck("图片检索带 imageVectors 计数", "imageVectors" in _d)
        else:
            print("  上传返回 %s：%s" % (r.status_code, r.get_json()))
    else:
        print("  （未找到小尺寸测试图片，跳过图片上传断言）")

    # 大文件应被拒绝（用现成的 24MB 原图验证上限真的会拦）
    _big = _os.path.join(BASE_DIR, "frontend", "public", "pages", "pattern-img",
                         "121.jpg")
    if _os.path.exists(_big) and _os.path.getsize(_big) > MAX_UPLOAD_BYTES:
        with open(_big, "rb") as _fp:
            _raw = _fp.read()
        r = client.post("/api/search/image",
                        data={"image": (_io.BytesIO(_raw), "big.jpg")},
                        content_type="multipart/form-data")
        ck("超大文件被拒（413）", r.status_code == 413)

    r = client.get("/api/search/health")
    ck("health 200", r.status_code == 200)
    ck("health 含 db/index/encoder",
       all(k in r.get_json()["data"] for k in ("db", "index", "encoder", "coverage")))

    r = client.get("/api/search/detail/1")
    ck("详情 200", r.status_code == 200)
    ck("详情含 tags 与 assets",
       all(k in r.get_json()["data"] for k in ("tags", "assets", "source")))
    ck("详情返回完整前端字段",
       all(k in r.get_json()["data"]["pattern"] for k in ("collectDate", "cultural_origin", "image")))
    r = client.get("/api/search/detail/999999")
    ck("不存在的详情 404", r.status_code == 404)

    r = client.get("/api/search/tags?limit=10")
    ck("标签云 200 且限长", r.status_code == 200 and len(r.get_json()["data"]) <= 10)

    # 分面缓存与清理接口鉴权（安全加固回归）
    r1 = client.get("/api/search/facets")
    r2 = client.get("/api/search/facets")
    ck("facets 连续两次结果一致",
       r1.status_code == 200 and r1.get_json()["data"] == r2.get_json()["data"])

    r = client.post("/api/search/cleanup-uploads")
    ck("本机清理接口可用", r.status_code == 200)
    r = client.post("/api/search/cleanup-uploads",
                    environ_base={"REMOTE_ADDR": "203.0.113.9"})
    ck("非回环地址清理被拒（403）", r.status_code == 403)
    os.environ["SEARCH_CLEANUP_TOKEN"] = "selftest-token"
    try:
        r = client.post("/api/search/cleanup-uploads",
                        environ_base={"REMOTE_ADDR": "203.0.113.9"})
        ck("配置令牌后无令牌仍 403", r.status_code == 403)
        r = client.post("/api/search/cleanup-uploads",
                        headers={"X-Cleanup-Token": "selftest-token"},
                        environ_base={"REMOTE_ADDR": "203.0.113.9"})
        ck("有效令牌放行清理", r.status_code == 200)
    finally:
        os.environ.pop("SEARCH_CLEANUP_TOKEN", None)

    # 清理上传目录
    # ★ 只删目录**里的文件**，不要 rmtree 整个目录 ——
    #   rmtree 会把目录本身删掉，后续 safe_save 虽然会重建，
    #   但 nginx 的 deny 规则、监控脚本等可能假设它存在。
    import shutil
    if os.path.isdir(UPLOAD_TMP):
        for _f in os.listdir(UPLOAD_TMP):
            try:
                os.remove(os.path.join(UPLOAD_TMP, _f))
            except OSError:
                pass
    else:
        os.makedirs(UPLOAD_TMP, exist_ok=True)

    print("接口层自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
