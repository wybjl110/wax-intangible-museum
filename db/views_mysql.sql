-- ============================================================
-- 素染新章 · MySQL 可视化视图（只读展示层，不改任何表数据）
-- ------------------------------------------------------------
-- v_pattern_archive：纹样档案总览 —— 在 Database Client / Navicat
-- 等外部工具里直接点开就能按「纹样名称/民族/采集时间/采集地/寓意」
-- 阅读的档案清单。列名用中文，空缺字段如实标注「待补录」，不编造。
--
-- 重建库后重新执行本文件即可恢复视图：
--   mysql -usrxz -p srxz_search < db/views_mysql.sql
-- ============================================================

CREATE OR REPLACE VIEW v_pattern_archive AS
SELECT
    id                        AS `编号`,
    data_collection_code      AS `采集编号`,
    name                      AS `纹样名称`,
    ethnicity                 AS `民族`,
    category                  AS `类别`,
    craft                     AS `工艺`,
    CASE WHEN collect_date IS NULL OR collect_date = ''
         THEN '待补录' ELSE collect_date END          AS `采集时间`,
    CASE WHEN village IS NULL OR village = '' OR village LIKE '%待补%'
         THEN region ELSE village END                 AS `采集地`,
    CASE WHEN village IS NOT NULL AND village != '' AND village NOT LIKE '%待补%'
         THEN village ELSE '待补录' END               AS `村寨明细`,
    CASE WHEN meaning IS NULL OR meaning = ''
         THEN '待补录' ELSE meaning END               AS `寓意`,
    description               AS `简要描述`,
    copyright                 AS `确权状态`,
    CASE WHEN copywrite_status = 'completed'
         THEN '三段式已完成' ELSE '采集中' END        AS `档案状态`,
    display                   AS `对外可见`
FROM pattern;
