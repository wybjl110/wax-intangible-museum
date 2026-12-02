-- ============================================================
-- 素染新章 · 非遗数据治理流水线 · 三区数据模型（SQLite DDL）
-- ------------------------------------------------------------
-- 数据按生命周期分三区，单向流动：
--   采集区 crawl_*    只追加，保留原始举证，快照 90 天
--   核验区 review_*   追加 + 状态流转，留痕永久不可删
--   正式区 pattern*   受控更新，归档器是唯一写入者
--
-- 与现有库同库（db/srxz_search.db），由 db/store.py 的双后端访问层读写。
-- 幂等：全部 CREATE TABLE IF NOT EXISTS，可反复执行。
-- MySQL 等价版见 governance/schema.mysql.sql。
-- ============================================================

-- ---------------- 采集区 ----------------

-- 源站配置 + 白名单 + robots 举证
CREATE TABLE IF NOT EXISTS crawl_source (
    source_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    code              TEXT NOT NULL UNIQUE,        -- 站点代码，如 national_ich
    name              TEXT NOT NULL DEFAULT '',
    base_url          TEXT NOT NULL DEFAULT '',
    level             TEXT NOT NULL DEFAULT 'L3',  -- L1..L5 五级白名单
    license_type      TEXT NOT NULL DEFAULT 'limited', -- public/limited/forbidden
    license_note      TEXT NOT NULL DEFAULT '',     -- 授权依据三项（声明原文/robots范围/使用方式）
    robots_url        TEXT NOT NULL DEFAULT '',
    robots_snapshot   TEXT NOT NULL DEFAULT '',     -- robots.txt 原文
    robots_hash       TEXT NOT NULL DEFAULT '',     -- SHA-256
    robots_checked_at TEXT NOT NULL DEFAULT '',
    robots_allowed    INTEGER NOT NULL DEFAULT 1,   -- Disallow -> 0 并禁用该源
    robots_status     INTEGER NOT NULL DEFAULT 0,   -- robots.txt 的 HTTP 状态：200=存在，404=未找到
    interval_min      REAL NOT NULL DEFAULT 1.5,    -- 按级别的请求间隔下限（秒）
    interval_max      REAL NOT NULL DEFAULT 3.0,
    daily_quota       INTEGER NOT NULL DEFAULT 500, -- 单站日上限
    field_map_json    TEXT NOT NULL DEFAULT '{}',   -- live 模式选择器映射（配置与代码分离）
    list_urls_json    TEXT NOT NULL DEFAULT '[]',   -- 入口列表 URL（可选，多列表页）
    list_json         TEXT NOT NULL DEFAULT '{}',   -- 索引展开 kind=json/html + 详情 URL 模板
    paging_json       TEXT NOT NULL DEFAULT '{}',   -- 分页策略 query/path/next + max_pages
    incremental_json  TEXT NOT NULL DEFAULT '{}',   -- 增量策略 skip_existing/recheck + since
    cursor_json       TEXT NOT NULL DEFAULT '{}',   -- 源站级水位（last_since/last_page）
    enabled           INTEGER NOT NULL DEFAULT 1,
    disabled_reason   TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- 一次采集任务
CREATE TABLE IF NOT EXISTS crawl_task (
    task_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id   INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending/running/done/cancelled/failed
    item_limit  INTEGER NOT NULL DEFAULT 10,
    requested   INTEGER NOT NULL DEFAULT 0,
    fetched     INTEGER NOT NULL DEFAULT 0,
    parsed      INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    started_at  TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    operator    TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT '',            -- sample/live
    batch_group TEXT NOT NULL DEFAULT '',            -- 多源编排批次标识
    pages       INTEGER NOT NULL DEFAULT 0,          -- 本轮翻了多少页
    cursor_json TEXT NOT NULL DEFAULT '',            -- 断点游标 {plan,next_index,page,last_url}
    resume_of   INTEGER NOT NULL DEFAULT 0,          -- 由哪个 task 续采而来
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_task_source ON crawl_task (source_id, created_at);
-- 注意：ix_task_group（batch_group,status）由 repo._ensure_indexes() 在补列之后创建，
-- 否则老库升级时 CREATE TABLE 被跳过、列还不存在会导致建索引失败。

-- 抓取单元：唯一键 (source_id, url_hash, version)，重跑幂等、支持多版本
CREATE TABLE IF NOT EXISTS crawl_item (
    item_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id       INTEGER NOT NULL,
    task_id         INTEGER NOT NULL DEFAULT 0,
    url             TEXT NOT NULL,
    url_hash        CHAR(64) NOT NULL,              -- SHA-256(url)
    version         INTEGER NOT NULL DEFAULT 1,     -- 内容变化 -> 新版本
    content_hash    CHAR(64) NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending',
    fail_reason     TEXT NOT NULL DEFAULT '',
    normalized_json TEXT NOT NULL DEFAULT '',       -- 解析后结构化字段（JSON）
    raw_snapshot_id INTEGER NOT NULL DEFAULT 0,
    collected_at    TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    UNIQUE (source_id, url_hash, version)
);
CREATE INDEX IF NOT EXISTS ix_item_status ON crawl_item (status, source_id);
CREATE INDEX IF NOT EXISTS ix_item_task   ON crawl_item (task_id);

-- 页面快照（原文 + SHA-256，90 天留存）
CREATE TABLE IF NOT EXISTS crawl_snapshot (
    snapshot_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id        INTEGER NOT NULL,
    url            TEXT NOT NULL DEFAULT '',
    content_sha256 CHAR(64) NOT NULL DEFAULT '',
    raw_html       TEXT NOT NULL DEFAULT '',
    http_status    INTEGER NOT NULL DEFAULT 0,
    fetched_at     TEXT NOT NULL DEFAULT '',
    expire_at      TEXT NOT NULL DEFAULT '',
    cleaned        INTEGER NOT NULL DEFAULT 0,
    desensitized   INTEGER NOT NULL DEFAULT 0  -- 1=快照已脱敏，原文不落库
);
CREATE INDEX IF NOT EXISTS ix_snapshot_expire ON crawl_snapshot (expire_at, cleaned);

-- ---------------- 核验区 ----------------

-- 待核验队列
CREATE TABLE IF NOT EXISTS review_queue (
    queue_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id     INTEGER NOT NULL UNIQUE,
    priority    TEXT NOT NULL DEFAULT 'normal',     -- high/normal/low
    ai_score    REAL NOT NULL DEFAULT 0,
    source_id   INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending',    -- pending/in_review/done
    assigned_to TEXT NOT NULL DEFAULT '',
    uncertainty REAL NOT NULL DEFAULT 0.5,          -- 主动学习不确定性（越高越优先）
    model_mode  TEXT NOT NULL DEFAULT '',
    model_pass  REAL NOT NULL DEFAULT 0.5,          -- 模型预测通过概率
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_queue_priority ON review_queue (status, priority, ai_score);

-- 核验留痕（规则/AI/人工各阶段写入，永久不删）
CREATE TABLE IF NOT EXISTS review_record (
    record_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id     INTEGER NOT NULL,
    stage       TEXT NOT NULL,                      -- rule/ai/human
    decision    TEXT NOT NULL,                      -- pass/reject/needs_human/approve/reject_final/revise
    score       REAL NOT NULL DEFAULT 0,
    detail_json TEXT NOT NULL DEFAULT '',
    operator    TEXT NOT NULL DEFAULT '',           -- auto / 核验人用户名
    reason_code TEXT NOT NULL DEFAULT '',
    diff_json   TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_record_item ON review_record (item_id, created_at);

-- 规则命中明细 R1..R7
CREATE TABLE IF NOT EXISTS review_rule_hit (
    hit_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id    INTEGER NOT NULL,
    rule_code  TEXT NOT NULL,
    hit        INTEGER NOT NULL DEFAULT 0,
    detail     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_rulehit_item ON review_rule_hit (item_id);

-- AI 评分明细 A1..A5
CREATE TABLE IF NOT EXISTS review_ai_score (
    score_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id    INTEGER NOT NULL,
    item_code  TEXT NOT NULL,                       -- A1..A5
    score      REAL NOT NULL DEFAULT 0,
    weight     REAL NOT NULL DEFAULT 0,
    engine     TEXT NOT NULL DEFAULT '',            -- clip / keyword / heuristic / unavailable
    detail     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_aiscore_item ON review_ai_score (item_id);

-- ---------------- 正式区溯源扩展 ----------------
-- 独立表承载计划书 6.2 的九个可回溯字段，关联 pattern.id。
-- 不改动 pattern 表 26 字段语义 -> 注入层/检索层/前端零回归。
CREATE TABLE IF NOT EXISTS pattern_provenance (
    pattern_id    INTEGER PRIMARY KEY,
    source_id     INTEGER NOT NULL DEFAULT 0,
    source_url    TEXT NOT NULL DEFAULT '',
    snapshot_hash CHAR(64) NOT NULL DEFAULT '',
    license_type  TEXT NOT NULL DEFAULT '',
    collected_at  TEXT NOT NULL DEFAULT '',
    reviewed_by   TEXT NOT NULL DEFAULT '',
    reviewed_at   TEXT NOT NULL DEFAULT '',
    confidence    REAL NOT NULL DEFAULT 0,
    batch_id      INTEGER NOT NULL DEFAULT 0,
    item_id       INTEGER NOT NULL DEFAULT 0,
    archived_at   TEXT NOT NULL DEFAULT ''
);

-- ---------------- 主动学习飞轮 ----------------

-- 人工/规则真实回流标注（训练标签的唯一来源）
CREATE TABLE IF NOT EXISTS al_feedback (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id       INTEGER NOT NULL,
    features_json TEXT NOT NULL DEFAULT '[]',
    label         INTEGER NOT NULL,              -- 1 通过 / 0 拒绝
    source        TEXT NOT NULL DEFAULT '',      -- rule / human
    operator      TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_al_feedback_label ON al_feedback (label, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_al_feedback_item ON al_feedback (item_id, source);

-- 模型版本台账（学习曲线的点来自这里的每次真实训练）
CREATE TABLE IF NOT EXISTS al_model (
    version      INTEGER PRIMARY KEY,
    mode         TEXT NOT NULL DEFAULT 'centroid',
    n_samples    INTEGER NOT NULL DEFAULT 0,
    n_pos        INTEGER NOT NULL DEFAULT 0,
    n_neg        INTEGER NOT NULL DEFAULT 0,
    train_acc    REAL NOT NULL DEFAULT 0,
    holdout_acc  REAL NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    active       INTEGER NOT NULL DEFAULT 0
);

-- ---------------- 统一图片素材索引（文件留原地，只索引）----------------

-- 所有分散图片的统一登记：路径归一、民族分类、来源组、入库状态
CREATE TABLE IF NOT EXISTS asset_registry (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    rel_path      TEXT NOT NULL UNIQUE,        -- 相对 database/ 根的路径（URL = /database/<rel_path>）
    url           TEXT NOT NULL DEFAULT '',    -- 展示 URL
    ethnicity     TEXT NOT NULL DEFAULT '',    -- 归一后的民族名（中文）
    ethnic_key    TEXT NOT NULL DEFAULT '',    -- 归一键（拼音/英文目录名）
    source_group  TEXT NOT NULL DEFAULT '',    -- pattern-library / batik-pattern / cultural-product
    category_hint TEXT NOT NULL DEFAULT '',    -- assets/thumbs/products 等层级提示
    in_formal     INTEGER NOT NULL DEFAULT 0,  -- 是否已入库正式区(1)
    pattern_id    INTEGER NOT NULL DEFAULT 0,  -- 已入库对应的 pattern id
    checksum      TEXT NOT NULL DEFAULT '',    -- 内容 SHA-256（可选）
    bytes         INTEGER NOT NULL DEFAULT 0,
    kind          TEXT NOT NULL DEFAULT '',    -- photo/thumb/product/research
    scanned_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_reg_eth    ON asset_registry (ethnicity, source_group);
CREATE INDEX IF NOT EXISTS ix_reg_group  ON asset_registry (source_group, in_formal);
CREATE INDEX IF NOT EXISTS ix_reg_pattern ON asset_registry (pattern_id);
