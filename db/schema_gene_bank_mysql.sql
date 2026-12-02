-- 素染新章 · 建库阶段数据模型（MySQL 8）
-- 与 schema_gene_bank.sql 字段一一对应；由 db/gene_bank.py 幂等执行。

CREATE TABLE IF NOT EXISTS motif (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  code VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL,
  parent_code VARCHAR(64) DEFAULT '',
  aliases TEXT,
  note TEXT,
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  KEY idx_motif_parent (parent_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS branch (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  code VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL,
  ethnicity VARCHAR(40) DEFAULT '',
  region VARCHAR(80) DEFAULT '',
  note TEXT,
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  KEY idx_branch_ethnic (ethnicity)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS pattern_taxonomy (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  pattern_id BIGINT NOT NULL,
  craft VARCHAR(60) NOT NULL,
  motif_code VARCHAR(64) NOT NULL,
  branch_code VARCHAR(64) NOT NULL,
  source_type VARCHAR(24) NOT NULL DEFAULT 'field',
  source_ref VARCHAR(200) DEFAULT '',
  confidence DOUBLE NOT NULL DEFAULT 1.0,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  annotator VARCHAR(80) DEFAULT '',
  note TEXT,
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  UNIQUE KEY uk_tax (pattern_id, craft, motif_code, branch_code),
  KEY idx_tax_motif (motif_code),
  KEY idx_tax_branch (branch_code),
  KEY idx_tax_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS structure_unit (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  code VARCHAR(64) NOT NULL UNIQUE,
  motif_code VARCHAR(64) NOT NULL,
  name VARCHAR(120) NOT NULL,
  definition TEXT NOT NULL,
  symmetry VARCHAR(40) DEFAULT '',
  geometry_json TEXT,
  example_image VARCHAR(300) DEFAULT '',
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  created_by VARCHAR(80) DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  KEY idx_unit_motif (motif_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS pattern_structure (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  pattern_id BIGINT NOT NULL,
  unit_code VARCHAR(64) NOT NULL,
  unit_no INT NOT NULL DEFAULT 0,
  position_json TEXT,
  params_json TEXT,
  annotator VARCHAR(80) DEFAULT '',
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  note TEXT,
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  UNIQUE KEY uk_struct (pattern_id, unit_code, unit_no),
  KEY idx_struct_pattern (pattern_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS semantic_annotation (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  pattern_id BIGINT NOT NULL,
  source_type VARCHAR(24) NOT NULL,
  statement TEXT NOT NULL,
  source_ref VARCHAR(200) DEFAULT '',
  citation TEXT,
  speaker_code VARCHAR(40) DEFAULT '',
  confidence DOUBLE NOT NULL DEFAULT 1.0,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  reviewer VARCHAR(80) DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  KEY idx_sem_pattern (pattern_id),
  KEY idx_sem_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS knowledge_edge (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  src_type VARCHAR(24) NOT NULL,
  src_id VARCHAR(64) NOT NULL,
  relation VARCHAR(40) NOT NULL,
  dst_type VARCHAR(24) NOT NULL,
  dst_id VARCHAR(64) NOT NULL,
  evidence TEXT,
  weight DOUBLE NOT NULL DEFAULT 1.0,
  origin VARCHAR(16) NOT NULL DEFAULT 'manual',
  status VARCHAR(16) NOT NULL DEFAULT 'active',
  created_at VARCHAR(32) NOT NULL,
  UNIQUE KEY uk_edge (src_type, src_id, relation, dst_type, dst_id),
  KEY idx_edge_src (src_type, src_id),
  KEY idx_edge_dst (dst_type, dst_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
