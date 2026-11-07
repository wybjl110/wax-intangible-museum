-- ============================================================
-- 素染新章 · 纹样检索库 · MySQL 8.0 DDL
-- ------------------------------------------------------------
-- 与 db/schema_sqlite.sql 逐表逐字段等价，只做方言适配：
--   SQLite                          →  MySQL 8.0
--   INTEGER PRIMARY KEY             →  BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY
--   TEXT                            →  VARCHAR(n) / LONGTEXT（按用途定宽）
--   BLOB                            →  LONGBLOB
--   REAL                            →  DOUBLE
--   0/1 布尔                        →  TINYINT(1)
--   —— 无 AUTOINCREMENT 关键字，MySQL 用 AUTO_INCREMENT
--
-- 字符集：全库 utf8mb4 / utf8mb4_unicode_ci
--   ⚠️ 必须是 utf8mb4：纹样名含「苗族·蝴蝶妈妈」等中文与少数民族文字，
--      utf8（3 字节）在 emoji 与部分扩展汉字上会截断。
--   ⚠️ InnoDB + DYNAMIC 行格式 + utf8mb4：单索引键上限 3072 字节，
--      VARCHAR(255) × 4 = 1020 字节，安全。
--
-- 建库：
--   CREATE DATABASE srxz_search DEFAULT CHARACTER SET utf8mb4
--     DEFAULT COLLATE utf8mb4_unicode_ci;
--   mysql -uroot -p srxz_search < db/schema_mysql.sql
-- ============================================================

CREATE TABLE IF NOT EXISTS pattern (
    id                   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    name                 VARCHAR(255)    NOT NULL,          -- 纹样名称
    category             VARCHAR(64)     NOT NULL DEFAULT '',
    ethnicity            VARCHAR(64)     NOT NULL DEFAULT '',
    village              VARCHAR(255)    NOT NULL DEFAULT '',
    craft                VARCHAR(128)    NOT NULL DEFAULT '',
    color                VARCHAR(255)    NOT NULL DEFAULT '',
    difficulty           VARCHAR(32)     NOT NULL DEFAULT '',
    price                INT             NOT NULL DEFAULT 0,
    description          LONGTEXT        NULL,
    meaning              LONGTEXT        NULL,
    features             TEXT            NULL,
    blockchain           VARCHAR(128)    NOT NULL DEFAULT '',
    copyright            VARCHAR(32)     NOT NULL DEFAULT '',
    endangered           TINYINT(1)      NOT NULL DEFAULT 0,
    collect_date         VARCHAR(32)     NOT NULL DEFAULT '',
    image                VARCHAR(512)    NOT NULL DEFAULT '',
    image_status         VARCHAR(32)     NOT NULL DEFAULT '',
    region               VARCHAR(255)    NOT NULL DEFAULT '',
    completeness         INT             NOT NULL DEFAULT 0,
    display              TINYINT(1)      NOT NULL DEFAULT 1,
    copywrite_status     VARCHAR(32)     NOT NULL DEFAULT '',
    cultural_origin      LONGTEXT        NULL,
    modern_application   LONGTEXT        NULL,
    consumer_vision      LONGTEXT        NULL,
    data_collection_code VARCHAR(64)     NOT NULL DEFAULT '',
    -- 拼音检索（2026-11-07 第五轮）：全拼连写 + 首字母，由 db/phonetic.py 生成。
    name_pinyin          VARCHAR(255)    NOT NULL DEFAULT '',
    name_initials        VARCHAR(64)     NOT NULL DEFAULT '',
    source_hash          CHAR(64)        NOT NULL DEFAULT '',
    created_at           VARCHAR(32)     NOT NULL,
    updated_at           VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    KEY ix_pattern_ethnicity (ethnicity),
    KEY ix_pattern_category  (category),
    KEY ix_pattern_craft     (craft),
    KEY ix_pattern_display   (display),
    KEY ix_pattern_code      (data_collection_code),
    -- ★ 可见集组合筛选（对应 SQLite 版的部分索引 ix_vis_*，2026-11-07）
    --   MySQL 没有 partial index，所以把 display 放在前导列做等价收窄。
    --   这里**不**把 name 拼进索引：name 是 utf8mb4 VARCHAR(255)，
    --   拼接会让键长逼近 InnoDB 上限；且前缀索引反而无法消除 filesort。
    --   若生产确实用 MySQL，请按 EXPLAIN 结果再决定是否为 ORDER BY name
    --   单独加 (display, name) 索引。
    KEY ix_vis_eth_rights (display, ethnicity, copyright),
    KEY ix_vis_cat        (display, category),
    KEY ix_vis_craft      (display, craft),
    KEY ix_vis_rights     (display, copyright)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS pattern_tag (
    id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    pattern_id BIGINT UNSIGNED NOT NULL,
    tag        VARCHAR(128)    NOT NULL,
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    KEY ix_tag_pattern (pattern_id),
    KEY ix_tag_tag     (tag),
    CONSTRAINT fk_tag_pattern FOREIGN KEY (pattern_id)
        REFERENCES pattern (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS pattern_asset (
    id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    pattern_id BIGINT UNSIGNED NOT NULL,
    kind       VARCHAR(32)     NOT NULL,          -- preview_png / vector_svg / model_glb / photo
    path       VARCHAR(512)    NOT NULL,
    bytes      BIGINT UNSIGNED NOT NULL DEFAULT 0,
    checksum   CHAR(64)        NOT NULL DEFAULT '',
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    KEY ix_asset_pattern (pattern_id),
    KEY ix_asset_kind    (kind),
    UNIQUE KEY ux_asset_path (kind, path),
    CONSTRAINT fk_asset_pattern FOREIGN KEY (pattern_id)
        REFERENCES pattern (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS pattern_source (
    pattern_id       BIGINT UNSIGNED NOT NULL,
    original_name    VARCHAR(512)   NOT NULL DEFAULT '',
    original_path    VARCHAR(1024)  NOT NULL DEFAULT '',
    original_bytes   BIGINT UNSIGNED NOT NULL DEFAULT 0,
    original_checksum CHAR(64)     NOT NULL DEFAULT '',
    source_url       TEXT           NULL,
    source_image_url TEXT           NULL,
    source_keyword   VARCHAR(255)   NOT NULL DEFAULT '',
    width            INT UNSIGNED   NOT NULL DEFAULT 0,
    height           INT UNSIGNED   NOT NULL DEFAULT 0,
    imported_at      VARCHAR(32)    NOT NULL,
    -- ★ 导入批次（扩库用，2026-11-07 第五轮）；历史记录为空串。
    batch_no         VARCHAR(40)    NOT NULL DEFAULT '',
    PRIMARY KEY (pattern_id),
    KEY ix_source_url (source_url(255)),
    KEY ix_source_batch (batch_no),
    KEY ix_source_checksum (original_checksum),
    CONSTRAINT fk_source_pattern FOREIGN KEY (pattern_id)
        REFERENCES pattern (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- 批次台账（扩库准备）：只在导入时写，网页端不读。
CREATE TABLE IF NOT EXISTS import_batch (
    id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    batch_no      VARCHAR(40)    NOT NULL,
    source_root   VARCHAR(1024)  NOT NULL DEFAULT '',
    note          VARCHAR(512)   NOT NULL DEFAULT '',
    scanned       INT UNSIGNED   NOT NULL DEFAULT 0,
    new_records   INT UNSIGNED   NOT NULL DEFAULT 0,
    updated       INT UNSIGNED   NOT NULL DEFAULT 0,
    duplicates    INT UNSIGNED   NOT NULL DEFAULT 0,
    failed        INT UNSIGNED   NOT NULL DEFAULT 0,
    report_path   VARCHAR(1024)  NOT NULL DEFAULT '',
    created_at    VARCHAR(32)    NOT NULL,
    finished_at   VARCHAR(32)    NOT NULL DEFAULT '',
    PRIMARY KEY (id),
    UNIQUE KEY ux_batch_no (batch_no)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ★ 向量表：embedding 为 float32 小端 BLOB，长度 = dim × 4
-- ★ 唯一键是 (pattern_id, model)：文本向量与图像向量是两个不同语义空间，
--   同一条纹样可同时拥有两者，必须并存。
CREATE TABLE IF NOT EXISTS pattern_embedding (
    id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    pattern_id BIGINT UNSIGNED NOT NULL,
    model      VARCHAR(128)    NOT NULL,
    dim        INT             NOT NULL,
    emb_index  INT             NOT NULL,
    embedding  LONGBLOB        NOT NULL,
    norm       DOUBLE          NOT NULL DEFAULT 0,
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY ux_emb_pattern_model (pattern_id, model),
    KEY ix_emb_index (model, emb_index),
    KEY ix_emb_model (model),
    CONSTRAINT fk_emb_pattern FOREIGN KEY (pattern_id)
        REFERENCES pattern (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS search_log (
    id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    mode       VARCHAR(16)     NOT NULL,
    query      VARCHAR(512)    NOT NULL DEFAULT '',
    engine     VARCHAR(32)     NOT NULL,
    filters    TEXT            NULL,
    top_k      INT             NOT NULL DEFAULT 0,
    latency_ms INT             NOT NULL DEFAULT 0,
    hit_count  INT             NOT NULL DEFAULT 0,
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    KEY ix_log_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS users (
    id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    name          VARCHAR(128)    NOT NULL,
    email         VARCHAR(255)    NOT NULL,
    phone         VARCHAR(32)     NOT NULL DEFAULT '',
    password_hash VARCHAR(255)    NOT NULL,
    created_at    VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY ux_users_email (email)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS messages (
    id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    name       VARCHAR(128)    NOT NULL,
    email      VARCHAR(255)    NOT NULL,
    type       VARCHAR(64)     NOT NULL DEFAULT '',
    message    TEXT            NOT NULL,
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS schema_meta (
    `key`   VARCHAR(64)  NOT NULL,
    value  VARCHAR(512) NOT NULL,
    PRIMARY KEY (`key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
