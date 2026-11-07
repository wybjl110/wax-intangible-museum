-- ============================================================
-- 素染新章 · 纹样检索库 · SQLite DDL
-- ------------------------------------------------------------
-- 设计原则（与检索层架构一致）：
--   1. 数据库是唯一真源。向量存在 pattern_embedding.embedding BLOB 里，
--      FAISS 索引是从本库派生的可重建缓存，不需要 faiss_map.json。
--   2. 大文件不入库。png / svg / glb 只存路径。
--   3. 兼容 MySQL：见 schema_mysql.sql，字段名与语义逐字对应。
--
-- 幂等：全部 CREATE TABLE IF NOT EXISTS，可反复执行。
-- 字符集：SQLite 内部统一 UTF-8；MySQL 版显式 utf8mb4。
-- ============================================================

-- ------------------------------------------------------------
-- 1. pattern —— 纹样主表（元数据唯一真源）
--    字段严格对齐前端 index.html 内嵌 patternData 的 26 个 key，
--    驼峰列名改为 snake_case，映射关系见 db/store.py 的 _COLS。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pattern (
    id                   INTEGER PRIMARY KEY,          -- 与前端 patternData.id 一致（1..709）
    name                 TEXT    NOT NULL,              -- 纹样名称
    category             TEXT    NOT NULL DEFAULT '',   -- 分类（9 类：动物纹/图腾纹/植物纹…）
    ethnicity            TEXT    NOT NULL DEFAULT '',   -- 民族（47 个）
    village              TEXT    NOT NULL DEFAULT '',   -- 具体村寨
    craft                TEXT    NOT NULL DEFAULT '',   -- 工艺（48 种）
    color                TEXT    NOT NULL DEFAULT '',   -- 配色
    difficulty           TEXT    NOT NULL DEFAULT '',   -- 制作难度（简单/中等/困难/极难）
    price                INTEGER NOT NULL DEFAULT 0,   -- 授权价（元，200~8000）
    description          TEXT    NOT NULL DEFAULT '',   -- 构图描述
    meaning              TEXT    NOT NULL DEFAULT '',   -- 寓意解读
    features             TEXT    NOT NULL DEFAULT '',   -- 特征标签，逗号分隔原文
    blockchain           TEXT    NOT NULL DEFAULT '',   -- 确权存证哈希
    copyright            TEXT    NOT NULL DEFAULT '',   -- 确权状态（待确权/确权中/已确权）
    endangered           INTEGER NOT NULL DEFAULT 0,   -- 是否濒危（0/1）
    collect_date         TEXT    NOT NULL DEFAULT '',   -- 采集日期
    image                TEXT    NOT NULL DEFAULT '',   -- 实拍图路径（相对静态根）
    image_status         TEXT    NOT NULL DEFAULT '',   -- 图片状态（web/real）
    region               TEXT    NOT NULL DEFAULT '',   -- 产地
    completeness         INTEGER NOT NULL DEFAULT 0,   -- 资料完整度 0~100
    display              INTEGER NOT NULL DEFAULT 1,   -- 是否对外展示
    copywrite_status     TEXT    NOT NULL DEFAULT '',   -- 著作权状态
    cultural_origin      TEXT    NOT NULL DEFAULT '',   -- 文化溯源
    modern_application   TEXT    NOT NULL DEFAULT '',   -- 现代演绎
    consumer_vision      TEXT    NOT NULL DEFAULT '',   -- 消费联想
    data_collection_code TEXT    NOT NULL DEFAULT '',   -- 采集编号（SQN-xxxx）
    -- 拼音检索（2026-11-07 第五轮）：全拼连写 + 首字母。
    -- 只存 [a-z0-9]，供 LIKE '%xxx%' 匹配；由 db/phonetic.py 生成。
    name_pinyin          TEXT    NOT NULL DEFAULT '',
    name_initials        TEXT    NOT NULL DEFAULT '',
    source_hash          TEXT    NOT NULL DEFAULT '',   -- 源记录内容哈希，用于增量同步判重
    created_at           TEXT    NOT NULL,              -- 建档时间 ISO8601
    updated_at           TEXT    NOT NULL               -- 更新时间 ISO8601
);

-- 检索主路径的过滤维度，全部建索引
CREATE INDEX IF NOT EXISTS ix_pattern_ethnicity ON pattern (ethnicity);
CREATE INDEX IF NOT EXISTS ix_pattern_category  ON pattern (category);
CREATE INDEX IF NOT EXISTS ix_pattern_craft     ON pattern (craft);
CREATE INDEX IF NOT EXISTS ix_pattern_display   ON pattern (display);
CREATE INDEX IF NOT EXISTS ix_pattern_code      ON pattern (data_collection_code);

-- ★ 可见集组合筛选的**部分索引**（2026-11-07 实测加的）
--   公开列表 / 详情 / 计数一律带 `display != 0`，单列索引只能定位民族，
--   之后还要 USE TEMP B-TREE FOR ORDER BY 对 840 行排序。
--   部分索引让 WHERE 与 ORDER BY 在同一棵 B-tree 里完成：
--     列表 白族+按名称 0.52ms → 0.21ms，组合计数 0.125ms → 0.043ms。
--   ★ 只覆盖可见记录，索引体积也更小；不影响任何写入语义。
CREATE INDEX IF NOT EXISTS ix_vis_eth_name   ON pattern (ethnicity, name, id) WHERE display != 0;
CREATE INDEX IF NOT EXISTS ix_vis_cat_name   ON pattern (category,  name, id) WHERE display != 0;
CREATE INDEX IF NOT EXISTS ix_vis_craft_name ON pattern (craft,     name, id) WHERE display != 0;
CREATE INDEX IF NOT EXISTS ix_vis_rights     ON pattern (copyright, id)       WHERE display != 0;
CREATE INDEX IF NOT EXISTS ix_vis_eth_rights ON pattern (ethnicity, copyright) WHERE display != 0;
CREATE INDEX IF NOT EXISTS ix_vis_id         ON pattern (id)                  WHERE display != 0;

-- ------------------------------------------------------------
-- 2. pattern_tag —— 特征标签（从 features 逗号串拆出的规整标签）
--    一纹样多标签，标签表独立后可做「标签 → 纹样」反查与标签云。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pattern_tag (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_id INTEGER NOT NULL,
    tag        TEXT    NOT NULL,
    created_at TEXT    NOT NULL,
    FOREIGN KEY (pattern_id) REFERENCES pattern (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_tag_pattern ON pattern_tag (pattern_id);
CREATE INDEX IF NOT EXISTS ix_tag_tag     ON pattern_tag (tag);

-- ------------------------------------------------------------
-- 3. pattern_asset —— 静态资源路径表
--    png 预览 / svg 矢量雕刻 / glb 三维浮雕，只存路径与元信息，
--    二进制一律落 static/ 目录，数据库不存大文件。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pattern_asset (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_id INTEGER NOT NULL,
    kind       TEXT    NOT NULL,              -- preview_png / vector_svg / model_glb / photo
    path       TEXT    NOT NULL,              -- 相对静态根的 URL 路径
    bytes      INTEGER NOT NULL DEFAULT 0,   -- 文件大小
    checksum   TEXT    NOT NULL DEFAULT '',   -- 文件 sha256
    created_at TEXT    NOT NULL,
    FOREIGN KEY (pattern_id) REFERENCES pattern (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_asset_pattern ON pattern_asset (pattern_id);
CREATE INDEX IF NOT EXISTS ix_asset_kind    ON pattern_asset (kind);
CREATE UNIQUE INDEX IF NOT EXISTS ux_asset_path ON pattern_asset (kind, path);

-- 素材溯源：原文件名与网络来源独立于展示元数据，供商业化授权核查。
CREATE TABLE IF NOT EXISTS pattern_source (
    pattern_id       INTEGER PRIMARY KEY,
    original_name    TEXT    NOT NULL DEFAULT '',
    original_path    TEXT    NOT NULL DEFAULT '',
    original_bytes   INTEGER NOT NULL DEFAULT 0,
    original_checksum TEXT  NOT NULL DEFAULT '',
    source_url       TEXT    NOT NULL DEFAULT '',
    source_image_url TEXT    NOT NULL DEFAULT '',
    source_keyword   TEXT    NOT NULL DEFAULT '',
    width            INTEGER NOT NULL DEFAULT 0,
    height           INTEGER NOT NULL DEFAULT 0,
    imported_at      TEXT    NOT NULL,
    -- ★ 导入批次（扩库用，2026-11-07 第五轮）：按批次可统计、可回滚、可追溯。
    --   历史记录为空串，代表「接入首批次之前」。
    batch_no         TEXT    NOT NULL DEFAULT '',
    FOREIGN KEY (pattern_id) REFERENCES pattern (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ix_source_url ON pattern_source (source_url);
CREATE INDEX IF NOT EXISTS ix_source_batch ON pattern_source (batch_no);
-- 内容去重：同一张图换文件名/目录再导入时应被识别，而不是产生两条档案。
CREATE INDEX IF NOT EXISTS ix_source_checksum ON pattern_source (original_checksum);

-- ------------------------------------------------------------
-- 3b. import_batch —— 每次导入的批次台账（扩库准备）
--     ★ 只在导入时写，网页端不读；不影响任何在线检索路径。
--     batch_no 形如 20261107-193200，由导入器生成并保证唯一。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS import_batch (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_no      TEXT NOT NULL UNIQUE,
    source_root   TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    scanned       INTEGER NOT NULL DEFAULT 0,
    new_records   INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    duplicates    INTEGER NOT NULL DEFAULT 0,
    failed        INTEGER NOT NULL DEFAULT 0,
    report_path   TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    finished_at   TEXT NOT NULL DEFAULT ''
);

-- ------------------------------------------------------------
-- 4. pattern_embedding —— 向量表（★ 本库是向量的唯一真源）
--    embedding 存 float32 小端数组的 BLOB，dim 一并落库。
--    emb_index 是 FAISS 内部的行号，仅作加速映射；它由本表
--    ORDER BY id 派生，任何时候都能从本表重建，因此不需要
--    faiss_map.json 这类第二份映射备份。
--    709 条 × 512 维 × 4B ≈ 1.38 MB，直接入库毫无压力。
--
--    ★ 唯一键是 (pattern_id, model)，不是单独的 pattern_id：
--      文本向量（model=ViT-B-16）与图像向量（model=ViT-B-16-image）
--      是**两个不同语义空间**，同一条纹样可以同时拥有两者，必须并存。
--      （早先按 pattern_id 单键设计 → 存图像向量时把文本向量覆盖了，
--        文本 709 条掉到 644 条，正好少了那 65 条有图的纹样。）
--    ★ emb_index 在同一 model 内递增，不同模型各有一套行号空间。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pattern_embedding (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern_id INTEGER NOT NULL,              -- 一纹样一条向量
    model      TEXT    NOT NULL,              -- 编码模型标识
    dim        INTEGER NOT NULL,              -- 向量维度（512）
    emb_index  INTEGER NOT NULL,              -- FAISS 行号（派生，可重建）
    embedding  BLOB    NOT NULL,              -- float32 小端，dim 个
    norm       REAL    NOT NULL DEFAULT 0,   -- 向量模长（余弦检索归一化用）
    created_at TEXT    NOT NULL,
    FOREIGN KEY (pattern_id) REFERENCES pattern (id) ON DELETE CASCADE,
    UNIQUE (pattern_id, model)
);
CREATE INDEX IF NOT EXISTS ix_emb_index  ON pattern_embedding (model, emb_index);
CREATE INDEX IF NOT EXISTS ix_emb_model  ON pattern_embedding (model);
CREATE INDEX IF NOT EXISTS ix_emb_pid    ON pattern_embedding (pattern_id);

-- ------------------------------------------------------------
-- 5. search_log —— 检索日志（降级分析、命中率复盘）
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS search_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mode        TEXT    NOT NULL,              -- text / image
    query       TEXT    NOT NULL DEFAULT '',   -- 文本查询词
    engine      TEXT    NOT NULL,              -- faiss / numpy / like（实际走的路径）
    filters     TEXT    NOT NULL DEFAULT '',   -- 过滤条件 JSON
    top_k       INTEGER NOT NULL DEFAULT 0,
    latency_ms  INTEGER NOT NULL DEFAULT 0,
    hit_count   INTEGER NOT NULL DEFAULT 0,   -- 返回条数
    created_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_log_created ON search_log (created_at);

-- ------------------------------------------------------------
-- 6. users —— 用户（沿用现有 srxz.db 结构，字段语义不变）
--    现有 server.py 的 users/messages 两表保持兼容，本库建全量表。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    email         TEXT    NOT NULL UNIQUE,
    phone         TEXT    NOT NULL DEFAULT '',
    password_hash TEXT    NOT NULL,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL,
    email      TEXT    NOT NULL,
    type       TEXT    NOT NULL DEFAULT '',
    message    TEXT    NOT NULL,
    created_at TEXT    NOT NULL
);

-- ------------------------------------------------------------
-- 7. schema_meta —— 库结构版本
--    迁移脚本按 version 幂等执行；向量模型换了也在这里记一笔。
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
