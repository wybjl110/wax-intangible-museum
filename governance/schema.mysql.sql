-- ============================================================
-- 素染新章 · 非遗数据治理流水线 · 三区数据模型（MySQL 8.0 DDL）
-- 与 governance/schema.sqlite.sql 逐表逐字段等价，仅做方言适配。
-- 字符集 utf8mb4 / utf8mb4_unicode_ci。
-- ============================================================

CREATE TABLE IF NOT EXISTS crawl_source (
    source_id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    code              VARCHAR(64)     NOT NULL,
    name              VARCHAR(255)    NOT NULL DEFAULT '',
    base_url          VARCHAR(512)    NOT NULL DEFAULT '',
    level             VARCHAR(8)      NOT NULL DEFAULT 'L3',
    license_type      VARCHAR(16)     NOT NULL DEFAULT 'limited',
    license_note      TEXT            NULL,
    robots_url        VARCHAR(512)    NOT NULL DEFAULT '',
    robots_snapshot   LONGTEXT        NULL,
    robots_hash       CHAR(64)        NOT NULL DEFAULT '',
    robots_checked_at VARCHAR(32)     NOT NULL DEFAULT '',
    robots_allowed    TINYINT(1)      NOT NULL DEFAULT 1,
    robots_status     INT             NOT NULL DEFAULT 0,
    interval_min      DOUBLE          NOT NULL DEFAULT 1.5,
    interval_max      DOUBLE          NOT NULL DEFAULT 3.0,
    daily_quota       INT             NOT NULL DEFAULT 500,
    field_map_json    MEDIUMTEXT      NULL,
    list_urls_json    MEDIUMTEXT      NULL,
    list_json         MEDIUMTEXT      NULL,
    paging_json       MEDIUMTEXT      NULL,
    incremental_json  MEDIUMTEXT      NULL,
    cursor_json       MEDIUMTEXT      NULL,
    enabled           TINYINT(1)      NOT NULL DEFAULT 1,
    disabled_reason   VARCHAR(512)    NOT NULL DEFAULT '',
    created_at        VARCHAR(32)     NOT NULL,
    updated_at        VARCHAR(32)     NOT NULL,
    PRIMARY KEY (source_id),
    UNIQUE KEY uq_source_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS crawl_task (
    task_id     BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    source_id   BIGINT UNSIGNED NOT NULL,
    status      VARCHAR(24)     NOT NULL DEFAULT 'pending',
    item_limit  INT             NOT NULL DEFAULT 10,
    requested   INT             NOT NULL DEFAULT 0,
    fetched     INT             NOT NULL DEFAULT 0,
    parsed      INT             NOT NULL DEFAULT 0,
    failed      INT             NOT NULL DEFAULT 0,
    started_at  VARCHAR(32)     NOT NULL DEFAULT '',
    finished_at VARCHAR(32)     NOT NULL DEFAULT '',
    operator    VARCHAR(64)     NOT NULL DEFAULT '',
    mode        VARCHAR(16)     NOT NULL DEFAULT '',
    batch_group VARCHAR(64)     NOT NULL DEFAULT '',
    pages       INT             NOT NULL DEFAULT 0,
    cursor_json MEDIUMTEXT      NULL,
    resume_of   BIGINT UNSIGNED NOT NULL DEFAULT 0,
    created_at  VARCHAR(32)     NOT NULL,
    PRIMARY KEY (task_id),
    KEY ix_task_source (source_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS crawl_item (
    item_id         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    source_id       BIGINT UNSIGNED NOT NULL,
    task_id         BIGINT UNSIGNED NOT NULL DEFAULT 0,
    url             VARCHAR(1024)   NOT NULL,
    url_hash        CHAR(64)        NOT NULL,
    version         INT             NOT NULL DEFAULT 1,
    content_hash    CHAR(64)        NOT NULL DEFAULT '',
    status          VARCHAR(32)     NOT NULL DEFAULT 'pending',
    fail_reason     VARCHAR(512)    NOT NULL DEFAULT '',
    normalized_json LONGTEXT        NULL,
    raw_snapshot_id BIGINT UNSIGNED NOT NULL DEFAULT 0,
    collected_at    VARCHAR(32)     NOT NULL DEFAULT '',
    created_at      VARCHAR(32)     NOT NULL,
    PRIMARY KEY (item_id),
    UNIQUE KEY uq_item (source_id, url_hash, version),
    KEY ix_item_status (status, source_id),
    KEY ix_item_task (task_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS crawl_snapshot (
    snapshot_id    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_id        BIGINT UNSIGNED NOT NULL,
    url            VARCHAR(1024)   NOT NULL DEFAULT '',
    content_sha256 CHAR(64)        NOT NULL DEFAULT '',
    raw_html       LONGTEXT        NULL,
    http_status    INT             NOT NULL DEFAULT 0,
    fetched_at     VARCHAR(32)     NOT NULL DEFAULT '',
    expire_at      VARCHAR(32)     NOT NULL DEFAULT '',
    cleaned        TINYINT(1)      NOT NULL DEFAULT 0,
    desensitized   TINYINT(1)      NOT NULL DEFAULT 0,
    PRIMARY KEY (snapshot_id),
    KEY ix_snapshot_expire (expire_at, cleaned)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS review_queue (
    queue_id    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_id     BIGINT UNSIGNED NOT NULL,
    priority    VARCHAR(16)     NOT NULL DEFAULT 'normal',
    ai_score    DOUBLE          NOT NULL DEFAULT 0,
    source_id   BIGINT UNSIGNED NOT NULL DEFAULT 0,
    status      VARCHAR(16)     NOT NULL DEFAULT 'pending',
    assigned_to VARCHAR(64)     NOT NULL DEFAULT '',
    uncertainty DOUBLE          NOT NULL DEFAULT 0.5,
    model_mode  VARCHAR(16)     NOT NULL DEFAULT '',
    model_pass  DOUBLE          NOT NULL DEFAULT 0.5,
    created_at  VARCHAR(32)     NOT NULL,
    updated_at  VARCHAR(32)     NOT NULL,
    PRIMARY KEY (queue_id),
    UNIQUE KEY uq_queue_item (item_id),
    KEY ix_queue_priority (status, priority, ai_score)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS review_record (
    record_id   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_id     BIGINT UNSIGNED NOT NULL,
    stage       VARCHAR(16)     NOT NULL,
    decision    VARCHAR(24)     NOT NULL,
    score       DOUBLE          NOT NULL DEFAULT 0,
    detail_json LONGTEXT        NULL,
    operator    VARCHAR(64)     NOT NULL DEFAULT '',
    reason_code VARCHAR(32)     NOT NULL DEFAULT '',
    diff_json   LONGTEXT        NULL,
    created_at  VARCHAR(32)     NOT NULL,
    PRIMARY KEY (record_id),
    KEY ix_record_item (item_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS review_rule_hit (
    hit_id     BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_id    BIGINT UNSIGNED NOT NULL,
    rule_code  VARCHAR(8)      NOT NULL,
    hit        TINYINT(1)      NOT NULL DEFAULT 0,
    detail     VARCHAR(512)    NOT NULL DEFAULT '',
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (hit_id),
    KEY ix_rulehit_item (item_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS review_ai_score (
    score_id   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_id    BIGINT UNSIGNED NOT NULL,
    item_code  VARCHAR(8)      NOT NULL,
    score      DOUBLE          NOT NULL DEFAULT 0,
    weight     DOUBLE          NOT NULL DEFAULT 0,
    engine     VARCHAR(24)     NOT NULL DEFAULT '',
    detail     VARCHAR(512)    NOT NULL DEFAULT '',
    created_at VARCHAR(32)     NOT NULL,
    PRIMARY KEY (score_id),
    KEY ix_aiscore_item (item_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS pattern_provenance (
    pattern_id    BIGINT UNSIGNED NOT NULL,
    source_id     BIGINT UNSIGNED NOT NULL DEFAULT 0,
    source_url    VARCHAR(1024)   NOT NULL DEFAULT '',
    snapshot_hash CHAR(64)        NOT NULL DEFAULT '',
    license_type  VARCHAR(16)     NOT NULL DEFAULT '',
    collected_at  VARCHAR(32)     NOT NULL DEFAULT '',
    reviewed_by   VARCHAR(64)     NOT NULL DEFAULT '',
    reviewed_at   VARCHAR(32)     NOT NULL DEFAULT '',
    confidence    DOUBLE          NOT NULL DEFAULT 0,
    batch_id      BIGINT UNSIGNED NOT NULL DEFAULT 0,
    item_id       BIGINT UNSIGNED NOT NULL DEFAULT 0,
    archived_at   VARCHAR(32)     NOT NULL DEFAULT '',
    PRIMARY KEY (pattern_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------- 主动学习飞轮 ----------------
CREATE TABLE IF NOT EXISTS al_feedback (
    id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    item_id       BIGINT UNSIGNED NOT NULL,
    features_json LONGTEXT NULL,
    label         TINYINT(1)      NOT NULL,
    source        VARCHAR(24)     NOT NULL DEFAULT '',
    operator      VARCHAR(64)     NOT NULL DEFAULT '',
    created_at    VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    KEY ix_al_feedback_label (label, created_at),
    UNIQUE KEY ux_al_feedback_item (item_id, source)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS al_model (
    version      INT             NOT NULL,
    mode         VARCHAR(16)     NOT NULL DEFAULT 'centroid',
    n_samples    INT             NOT NULL DEFAULT 0,
    n_pos        INT             NOT NULL DEFAULT 0,
    n_neg        INT             NOT NULL DEFAULT 0,
    train_acc    DOUBLE          NOT NULL DEFAULT 0,
    holdout_acc  DOUBLE          NOT NULL DEFAULT 0,
    payload_json LONGTEXT        NULL,
    created_at   VARCHAR(32)     NOT NULL,
    active       TINYINT(1)      NOT NULL DEFAULT 0,
    PRIMARY KEY (version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------- 统一图片素材索引 ----------------
CREATE TABLE IF NOT EXISTS asset_registry (
    id            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    -- ⚠️ VARCHAR(1024) × utf8mb4 = 4096 字节，作为 UNIQUE KEY 超出 InnoDB
    --    3072 字节上限（ERROR 1071）。实测库内 rel_path 最长 98 字符，
    --    收紧到 512（512×4=2048，安全）并保留整列唯一，不用前缀索引。
    rel_path      VARCHAR(512)    NOT NULL,
    url           VARCHAR(1024)   NOT NULL DEFAULT '',
    ethnicity     VARCHAR(64)     NOT NULL DEFAULT '',
    ethnic_key    VARCHAR(64)     NOT NULL DEFAULT '',
    source_group  VARCHAR(48)     NOT NULL DEFAULT '',
    category_hint VARCHAR(48)     NOT NULL DEFAULT '',
    in_formal     TINYINT(1)      NOT NULL DEFAULT 0,
    pattern_id    BIGINT UNSIGNED NOT NULL DEFAULT 0,
    checksum      CHAR(64)        NOT NULL DEFAULT '',
    bytes         INT             NOT NULL DEFAULT 0,
    kind          VARCHAR(32)     NOT NULL DEFAULT '',
    scanned_at    VARCHAR(32)     NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_reg_path (rel_path),
    KEY ix_reg_eth (ethnicity, source_group),
    KEY ix_reg_group (source_group, in_formal),
    KEY ix_reg_pattern (pattern_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
