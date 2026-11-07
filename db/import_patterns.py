# -*- coding: utf-8 -*-
"""
纹样数据导入器（**一次性迁移工具**）
============================================================
★ 数据源已变更（2026-10-24）：数据库现在是纹样库的**唯一真源**。

    绑定前：index.html 内嵌 patternData ← 数据源
            数据库 ← 副本（要靠本脚本同步，必然漂移）

    绑定后：数据库 ← **唯一真源**
            index.html 的 patternData 由服务端从库里注入（server.inject_pattern_data）
            ai_studio.py 直接查库

本脚本的定位因此变了：
    · 它是**迁移工具**，不是日常同步工具 ——
      把「旧版 index.html 里的内联数据」一次性搬进库，搬完就不再需要它。
    · 日常的数据维护直接改数据库即可（用 db/store.py 的 API 或直接写 SQL）。
    · 保留它是为了：① 迁移旧环境 ② 从旧版 index.html 抢救数据 ③ 核对两份数据的差异。

★ 幂等：同一 id 重复导入 → 覆盖更新（upsert），不会产生重复行。
★ 不删数据：库里多出来的行保留不动；全量重建请显式 --rebuild。

用法
------------------------------------------------------------
    python db/import_patterns.py              # 增量导入（默认）
    python db/import_patterns.py --rebuild    # 清空重建
    python db/import_patterns.py --dry-run    # 只看统计，不写库
    python db/import_patterns.py --check      # 对比库与源文件差异

源文件解析
------------------------------------------------------------
刻意复用 ai_studio.py 的解析口径（同一段 marker 逻辑），
避免两个模块对「哪些字段有效」的判断不一致 —— 那正是数据漂移的源头。
"""
import os
import sys
import json
import argparse

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import db.store as store  # noqa: E402

SOURCE = os.path.join(BASE_DIR, "frontend", "public", "pages", "index.html")
MARKER = "const patternData = "


def parse_source(path=SOURCE):
    """
    从 index.html 解析 patternData。

    ★ 与 ai_studio.load_pattern_records() 保持同一口径：
      · 同样的 marker
      · 同样的 '];' 结束定位
      · 同样的「跳过无 name 的记录」
    差异：本函数保留**全部 26 个字段**（含前端只写不读的
    cultural_origin / modern_application / consumer_vision），
    因为入库要全，提示词只用子集。
    """
    with open(path, "r", encoding="utf-8") as fp:
        raw = fp.read()
    i = raw.find(MARKER)
    if i < 0:
        raise RuntimeError("未找到 %s 标记，源文件结构可能已变：%s" % (MARKER, path))
    start = i + len(MARKER)
    end = raw.find("];", start)
    if end < 0:
        raise RuntimeError("未找到 patternData 的结束位置 '];'")
    blob = raw[start:end + 1].strip().rstrip(";")
    data = json.loads(blob)
    return [r for r in data if isinstance(r, dict) and r.get("name")]


def stats(records):
    """源数据的分布统计（导入后与库里对账用）。"""
    import collections
    return {
        "total": len(records),
        "ethnicity": len({r.get("ethnicity", "") for r in records if r.get("ethnicity")}),
        "category": len({r.get("category", "") for r in records if r.get("category")}),
        "craft": len({r.get("craft", "") for r in records if r.get("craft")}),
        "top_category": collections.Counter(
            r.get("category", "") for r in records).most_common(5),
        "with_description": sum(1 for r in records if r.get("description")),
    }


def do_import(rebuild=False, dry_run=False):
    records = parse_source()
    st = stats(records)
    print("源文件：%s" % os.path.relpath(SOURCE, BASE_DIR).replace("\\", "/"))
    print("  条数 %d / 民族 %d / 分类 %d / 工艺 %d"
          % (st["total"], st["ethnicity"], st["category"], st["craft"]))
    print("  有构图描述 %d 条（%.1f%%）"
          % (st["with_description"], 100.0 * st["with_description"] / max(st["total"], 1)))
    print("  分类 Top5：%s" % " / ".join("%s %d" % (k, v) for k, v in st["top_category"]))

    if dry_run:
        print("\n[dry-run] 未写库")
        return 0

    store.init_db()
    if rebuild:
        print("\n--rebuild：清空 pattern 表后重建")
        store.execute("DELETE FROM pattern_embedding")
        store.execute("DELETE FROM pattern_tag")
        store.execute("DELETE FROM pattern_asset")
        store.execute("DELETE FROM pattern")

    n = 0
    for rec in records:
        store.upsert_pattern(rec)
        n += 1

    db_total = store.count_patterns()
    print("\n导入完成：处理 %d 条，库中现有 %d 条" % (n, db_total))

    # 对账：库里应能查到每一条
    sample = records[0]
    got = store.get_pattern(int(sample["id"]))
    if not got:
        print("!! 对账失败：id=%s 读不回来" % sample["id"])
        return 1
    print("对账抽样 id=%s name=%s → %s" % (got["id"], got["name"], got["ethnicity"]))

    tags = store.all_tags()
    print("标签总数 %d，前 10：%s"
          % (len(tags), " / ".join("%s(%d)" % (t["tag"], t["n"]) for t in tags[:10])))
    return 0


def do_check():
    """对比库与源文件的差异（id 集合 + 字段哈希）。"""
    records = parse_source()
    src_ids = {int(r["id"]) for r in records}
    db_rows = store.q("SELECT id, source_hash FROM pattern")
    db_ids = {int(r["id"]) for r in db_rows}

    only_src = sorted(src_ids - db_ids)
    only_db = sorted(db_ids - src_ids)
    print("源 %d 条 / 库 %d 条" % (len(src_ids), len(db_ids)))
    print("  库中缺失 %d 条%s" % (len(only_src),
          ("：%s" % only_src[:20]) if only_src else ""))
    print("  库中多出 %d 条%s" % (len(only_db),
          ("：%s" % only_db[:20]) if only_db else ""))

    db_hash = {int(r["id"]): r["source_hash"] for r in db_rows}
    changed = []
    for rec in records:
        pid = int(rec["id"])
        row = store._norm(rec)
        if pid in db_hash and db_hash[pid] != row["source_hash"]:
            changed.append(pid)
    print("  内容已变更 %d 条%s" % (len(changed),
          ("：%s" % changed[:20]) if changed else ""))
    return 0 if not only_src and not changed else 1


def main():
    ap = argparse.ArgumentParser(description="纹样数据导入器")
    ap.add_argument("--rebuild", action="store_true", help="清空 pattern 表后全量重建")
    ap.add_argument("--dry-run", action="store_true", help="只统计不写库")
    ap.add_argument("--check", action="store_true", help="对比库与源文件差异")
    args = ap.parse_args()

    if args.check:
        store.init_db()
        return do_check()
    return do_import(rebuild=args.rebuild, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
