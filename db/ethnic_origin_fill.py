# -*- coding: utf-8 -*-
"""
批量填充 db/srxz_search.db 中为空的 region / cultural_origin 字段。
- 仅填充当前为空的字段，绝覆盖已有值。
- region 取省级主要分布区；cultural_origin 取 ethnicity_archive_mapping 定义的事实基底+占位语。
- 支持 dry_run：dry_run=True 时只统计不写入。

用法：
    python db/ethnic_origin_fill.py            # 实际写入
    python db/ethnic_origin_fill.py --dry-run  # 仅预览
"""
import sqlite3
import sys
import os
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ethnicity_archive_mapping as M

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'srxz_search.db')


def main():
    dry = '--dry-run' in sys.argv
    ts = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    con = sqlite3.connect(DB)
    cur = con.cursor()

    total_region = 0
    total_co = 0

    cur.execute('SELECT DISTINCT ethnicity FROM pattern')
    ethnicities = [r[0] for r in cur.fetchall()]

    for eth in ethnicities:
        region_val = M.region_for(eth)
        co_val = M.cultural_origin_for(eth)

        # region：仅填空
        if region_val:
            if dry:
                cur.execute(
                    "SELECT COUNT(*) FROM pattern WHERE ethnicity=? AND (region IS NULL OR TRIM(region)='')",
                    (eth,))
                cnt = cur.fetchone()[0]
            else:
                cur.execute(
                    "UPDATE pattern SET region=?, updated_at=? WHERE ethnicity=? AND (region IS NULL OR TRIM(region)='')",
                    (region_val, ts, eth))
                cnt = cur.rowcount
            total_region += cnt

        # cultural_origin：仅填空
        if co_val:
            if dry:
                cur.execute(
                    "SELECT COUNT(*) FROM pattern WHERE ethnicity=? AND (cultural_origin IS NULL OR TRIM(cultural_origin)='')",
                    (eth,))
                cnt = cur.fetchone()[0]
            else:
                cur.execute(
                    "UPDATE pattern SET cultural_origin=?, updated_at=? WHERE ethnicity=? AND (cultural_origin IS NULL OR TRIM(cultural_origin)='')",
                    (co_val, ts, eth))
                cnt = cur.rowcount
            total_co += cnt

    if dry:
        print('[DRY-RUN] 将填充 region 行数:', total_region)
        print('[DRY-RUN] 将填充 cultural_origin 行数:', total_co)
    else:
        con.commit()
        print('已提交。填充 region 行数:', total_region)
        print('已提交。填充 cultural_origin 行数:', total_co)

        # 校验：填充后剩余空字段
        cur.execute("SELECT COUNT(*) FROM pattern WHERE region IS NULL OR TRIM(region)=''")
        print('填充后 region 仍为空:', cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM pattern WHERE cultural_origin IS NULL OR TRIM(cultural_origin)=''")
        print('填充后 cultural_origin 仍为空:', cur.fetchone()[0])

    con.close()


if __name__ == '__main__':
    main()
