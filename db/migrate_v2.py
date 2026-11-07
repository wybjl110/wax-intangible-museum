# -*- coding: utf-8 -*-
"""v1 → v2 迁移：pattern_embedding 唯一键从 pattern_id 改为 (pattern_id, model)

背景：v1 里 pattern_id 是唯一键，导致存图像向量时覆盖了同一条纹样的文本向量
      （文本 709 → 644，正好少了那 65 条有图的纹样）。
      两个语义空间必须并存，故唯一键改为复合键。

做法：删表重建 + 从源文件重放（数据可完全重放，无信息损失）。
"""
import os, sys
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import db.store as store

def main():
    store.init_db()
    print("迁移前：")
    for r in store.q("SELECT model, COUNT(*) n FROM pattern_embedding GROUP BY model"):
        print("  %-22s %d" % (r["model"], r["n"]))
    store.execute("DROP TABLE IF EXISTS pattern_embedding")
    print("已删除旧表，按新 DDL 重建")
    store.init_db()
    cols = [r["name"] for r in store.q("PRAGMA table_info(pattern_embedding)")] \
        if not store.is_mysql() else []
    print("新表列：", cols)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
