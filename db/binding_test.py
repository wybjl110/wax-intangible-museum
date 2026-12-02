# -*- coding: utf-8 -*-
"""
绑定一致性自检：数据库 ↔ 前端 ↔ 后端
============================================================
★ 这个模块专门验证「数据库是唯一真源」这件事真的成立：

    1. 注入数据与库内容**逐字段**一致（不是只比条数）
    2. 后端版样库（ai_studio）读的也是同一份数据
    3. 库不可用时降级链路有效（页面不白屏）
    4. 占位符在页面里**唯一**（否则 replace 会打错位置）

按项目约定（见 doll_style/README.md 第 4 节）：同一能力域的自检不另开散落的
verify_*.py，而是与实现同目录成对命名。

运行：python db/binding_test.py
"""
import os
import sys
import json
import re

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import db.binding as binding   # noqa: E402
import db.store as store       # noqa: E402

PAGE = os.path.join(BASE_DIR, "frontend", "public", "pages", "index.html")
TOKENS = binding.TOKENS


def selftest():
    ok, fail = 0, 0

    def ck(label, cond, detail=""):
        nonlocal ok, fail
        if cond:
            ok += 1
        else:
            fail += 1
            print("  FAIL: %s%s" % (label, (" - " + detail) if detail else ""))

    store.init_db()

    # ---------- 1. 占位符唯一性 ----------
    with open(PAGE, "r", encoding="utf-8") as fp:
        page = fp.read()
    for tok in TOKENS:
        n = page.count(tok)
        ck("占位符 %s 唯一出现（实际 %d 次）" % (tok, n), n == 1)

    # ---------- 2. 注入数据与库逐字段一致 ----------
    payload = binding.build_payload()
    records = payload["records"]
    meta = payload["meta"]
    # 2026-11-18 起默认 strict：注入的是**可见集**（display != 0），
    # 与公开列表/详情/检索同口径。含隐藏记录的全量只用于 full/compact 对照。
    db_rows = store.q("SELECT * FROM pattern WHERE display != 0 ORDER BY id")
    db_all = store.q("SELECT * FROM pattern ORDER BY id")
    ck("注入条数 = 可见集条数（strict 默认口径）", len(records) == len(db_rows),
       "注入 %d / 可见 %d / 全库 %d" % (len(records), len(db_rows), len(db_all)))
    ck("可见集少于全库（说明隐藏记录确实被排除）",
       len(db_rows) < len(db_all) or len(db_all) == 0,
       "全库 %d / 可见 %d" % (len(db_all), len(db_rows)))

    # 逐条逐字段比对（只比前端实际使用的字段）
    diffs = []
    for rec, row in zip(records, db_rows):
        for front, col in binding.FRONT_FIELDS:
            a, b = rec.get(front), row.get(col)
            if front in binding.BOOL_FIELDS:
                a, b = bool(a), bool(b)
            elif front in binding.INT_FIELDS:
                try:
                    a, b = int(a or 0), int(b or 0)
                except (TypeError, ValueError):
                    a, b = 0, 0
            else:
                a, b = str(a or ""), str(b or "")
            if a != b:
                diffs.append("id=%s %s: 注入=%r 库=%r" % (rec.get("id"), front, a, b))
    ck("注入数据与库逐字段一致（%d 处差异）" % len(diffs), not diffs)
    for d in diffs[:5]:
        print("       %s" % d)

    # ---------- 3. 元信息自洽 ----------
    ck("meta.count = 实际条数", meta["count"] == len(records))
    ck("meta.visibleCount 正确",
       meta["visibleCount"] == sum(1 for r in records if r.get("display")))
    ck("meta.ethnicCount 正确",
       meta["ethnicCount"] == len({r["ethnicity"] for r in records if r.get("ethnicity")}))
    ck("meta.source = db", meta["source"] == "db")
    ck("meta.hash 长度正确", len(meta["hash"]) == 64)
    ck("hash 稳定（两次一致）",
       meta["hash"] == binding.build_payload()["meta"]["hash"])

    # ---------- 4. 快照是完整数据的子集 ----------
    snap = payload["snapshot"]
    ck("快照条数与完整数据一致", len(snap) == len(records))
    by_id = {r["id"]: r for r in records}
    snap_ok = True
    for s in snap:
        full = by_id.get(s.get("id"))
        if not full:
            snap_ok = False
            break
        for k, v in s.items():
            if full.get(k) != v:
                snap_ok = False
                break
    ck("快照字段与完整数据一致", snap_ok)
    ck("快照不含长文本（体积控制）",
       all("description" not in s and "meaning" not in s for s in snap))

    # ---------- 5. 后端版样库读的是同一份 ----------
    try:
        import ai_studio
        ai_records = ai_studio.load_pattern_records(force=True)
        # AI 工坊是内部匹配用途，显式走 full（含隐藏记录）：
        # 版样锚点阈值在全量上标定，不能跟着首页的 strict 口径缩水。
        ck("ai_studio 版样数 = 全库（内部匹配用全量）",
           len(ai_records) == len(db_all),
           "ai_studio %d / 全库 %d / 可见 %d"
           % (len(ai_records), len(db_all), len(db_rows)))
        ck("ai_studio 数据源是 db",
           (ai_studio.pattern_stats().get("sourceType") or "") == "db")
        if ai_records and db_rows:
            first = ai_records[0]
            row = store.get_pattern(db_rows[0]["id"]) or {}
            ck("ai_studio 首条名称与库一致", first.get("name") == row.get("name"))
    except Exception as exc:               # noqa: BLE001
        print("       [ai_studio 校验异常] %s" % exc)
        ck("ai_studio 可用", False)

    # ---------- 6. 注入脚本可渲染 ----------
    js = binding.render_js(payload)
    ck("注入脚本含 patternData 赋值", "window.patternData" in js)
    ck("注入脚本含元信息", "__PATTERN_META__" in js)
    ck("注入脚本无未替换占位符", not any(t in js for t in TOKENS))

    # ---------- 7. 降级链路 ----------
    # 库不可用时不能白屏：注入失败要给空数组 + 告警标记
    degraded = (page.replace("__PATTERN_DATA_JSON__", "[]")
                    .replace("__PATTERN_META_JSON__", '{"count":0,"source":"unavailable"}')
                    .replace("__PATTERN_SNAPSHOT_JSON__", "[]")
                    .replace("__PATTERN_SOURCE_VALUE__", "unavailable"))
    ck("降级后无残留占位符", not any(t in degraded for t in TOKENS))
    ck("降级后 source 标记为 unavailable",
       "window.__PATTERN_SOURCE__ = 'unavailable'" in degraded)
    # 降级页面里 patternData 是合法空数组
    m = re.search(r"const patternData = (\[.*?\]);\n", degraded, re.S)
    ck("降级后 patternData 是合法空数组", bool(m) and m.group(1) == "[]")

    # ---------- 8. 服务端真实响应 ----------
    try:
        import server as S
        c = S.app.test_client()
        resp = c.get("/")
        html = resp.get_data(as_text=True)
        ck("首页 200", resp.status_code == 200)
        ck("响应里无未替换占位符", not any(t in html for t in TOKENS))
        ck("响应标记数据来自 db", "window.__PATTERN_SOURCE__ = 'db'" in html)
        m2 = re.search(r"const patternData = (\[.*?\]);\n", html, re.S)
        ck("响应内 patternData 条数 = 可见集条数",
           bool(m2) and len(json.loads(m2.group(1))) == len(db_rows))
    except Exception as exc:               # noqa: BLE001
        print("       [服务端校验异常] %s" % exc)
        ck("服务端注入可用", False)

    # ---------- 9. 隐藏记录注入策略（PATTERN_HIDDEN_MODE）----------
    full = binding.build_payload(hidden_mode="full")
    compact = binding.build_payload(hidden_mode="compact")
    strict = binding.build_payload(hidden_mode="strict")
    # 2026-11-18 口径变更：默认由 full 改为 strict —— 后台「隐藏」必须在首页生效
    ck("默认策略为 strict（后台隐藏 = 首页下架）", binding.HIDDEN_MODE == "strict")
    ck("环境变量可回退到 full/compact",
       binding.HIDDEN_MODES == ("full", "compact", "strict"))
    ck("full 条数 = 全库条数", len(full["records"]) == len(db_all),
       "full %d / 全库 %d" % (len(full["records"]), len(db_all)))
    ck("compact 条数与 full 一致",
       len(compact["records"]) == len(full["records"]))
    ck("strict 条数 = 可见集",
       len(strict["records"]) == sum(1 for r in full["records"] if r.get("display")))
    ck("compact 不改动可见记录", all(
        a == b for a, b in zip(full["records"], compact["records"])
        if a.get("display")))
    hidden = [r for r in compact["records"] if not r.get("display")]
    ck("compact 隐藏记录长文本已清空", bool(hidden) and all(
        r.get("description") == "" and r.get("meaning") == ""
        and r.get("cultural_origin") == "" for r in hidden))
    ck("compact 保留前端字段结构（不缺键）", bool(hidden) and all(
        set(r) == set(full["records"][0]) for r in hidden))
    ck("compact 保留展示必需字段", bool(hidden) and all(
        r.get("name") is not None and r.get("image") is not None for r in hidden))
    ck("三种模式 hash 可区分", len({p["meta"]["hash"] for p in
                                    (full, compact, strict)}) == 3)
    ck("meta.hiddenMode 如实上报", all(
        p["meta"]["hiddenMode"] == m for p, m in
        ((full, "full"), (compact, "compact"), (strict, "strict"))))

    print("绑定一致性自检：%d 通过 / %d 失败" % (ok, fail))
    return ok, fail


if __name__ == "__main__":
    ok, fail = selftest()
    raise SystemExit(1 if fail else 0)
