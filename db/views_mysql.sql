-- ============================================================
-- 素染新章 · MySQL 可视化视图（只读展示层，不改任何表数据）
-- ------------------------------------------------------------
-- v_pattern_archive：纹样档案总览 —— 在 Database Client / Navicat
-- 等外部工具里直接点开就能按「纹样名称/民族/采集时间/采集地/寓意」
-- 阅读的档案清单。列名用中文，空缺字段如实标注「待补录」，不编造。
-- 「网络参考资料」列来自 pattern_web_ref 表（按民族挂接的权威公开
-- 资料链接），仅作阅读参考，明确标注未经传承人核验，不是采集档案。
--
-- 重建库后重新执行本文件即可恢复表与视图：
--   mysql -uroot -p srxz_search < db/views_mysql.sql
-- 提醒：需执行 SET GLOBAL group_concat_max_len=16384（或更大），
--       否则参考资料列会被默认 1024 字节截断（my.ini 已配置）。
-- ============================================================

-- 网络参考资料表（可视化专用，应用不读写；sqlite 真源库无此表）
CREATE TABLE IF NOT EXISTS pattern_web_ref (
    id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    scope       VARCHAR(32)  NOT NULL COMMENT '匹配层级：ethnicity=全民族通用',
    scope_value VARCHAR(64)  NOT NULL COMMENT '该层级的取值，如 民族名',
    pattern_id  BIGINT UNSIGNED NOT NULL,
    ref_title   VARCHAR(255) NOT NULL,
    ref_url     VARCHAR(512) NOT NULL,
    source_name VARCHAR(128) NOT NULL DEFAULT '',
    note        VARCHAR(255) NOT NULL DEFAULT '公开资料参考，未经传承人核验，非本纹样采集档案',
    created_at  VARCHAR(32)  NOT NULL,
    PRIMARY KEY (id),
    KEY ix_ref_pid (pattern_id),
    KEY ix_ref_scope (scope, scope_value)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE OR REPLACE VIEW v_pattern_archive AS
SELECT
    p.id                        AS `编号`,
    p.data_collection_code      AS `采集编号`,
    p.name                      AS `纹样名称`,
    p.ethnicity                 AS `民族`,
    p.category                  AS `类别`,
    p.craft                     AS `工艺`,
    CASE WHEN p.collect_date IS NULL OR p.collect_date = ''
         THEN '待补录' ELSE p.collect_date END          AS `采集时间`,
    CASE WHEN p.village IS NULL OR p.village = '' OR p.village LIKE '%待补%'
         THEN p.region ELSE p.village END               AS `采集地`,
    CASE WHEN p.village IS NOT NULL AND p.village != '' AND p.village NOT LIKE '%待补%'
         THEN p.village ELSE '待补录' END               AS `村寨明细`,
    CASE WHEN p.meaning IS NULL OR p.meaning = ''
         THEN '待补录' ELSE p.meaning END               AS `寓意`,
    p.description               AS `简要描述`,
    p.copyright                 AS `确权状态`,
    CASE WHEN p.copywrite_status = 'completed'
         THEN '三段式已完成' ELSE '采集中' END          AS `档案状态`,
    r.refs                      AS `网络参考资料`,
    p.display                   AS `对外可见`
FROM pattern p
LEFT JOIN (
    SELECT pattern_id,
           GROUP_CONCAT(CONCAT(ref_title, ' [', source_name, '] ', ref_url)
                        ORDER BY id SEPARATOR ' ｜ ') AS refs
    FROM pattern_web_ref
    GROUP BY pattern_id
) r ON r.pattern_id = p.id;
