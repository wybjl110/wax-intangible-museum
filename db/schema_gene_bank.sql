-- 素染新章 · 建库阶段数据模型（SQLite）
-- 对应流程：完整纹样导入 → 三维分类标注 → 结构拆解 → 语义标注 → 知识图谱
-- 由 db/gene_bank.py::init_gene_bank() 幂等执行；不要手工改库。

-- 母题词典（声明式，运营可配；层级用 parent_code 自引用）
CREATE TABLE IF NOT EXISTS motif (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL,
  parent_code VARCHAR(64) DEFAULT '',
  aliases TEXT DEFAULT '',
  note TEXT DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_motif_parent ON motif(parent_code);

-- 支系词典（与民族/地区关联，但独立于民族：一个民族可有多个支系）
CREATE TABLE IF NOT EXISTS branch (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code VARCHAR(64) NOT NULL UNIQUE,
  name VARCHAR(120) NOT NULL,
  ethnicity VARCHAR(40) DEFAULT '',
  region VARCHAR(80) DEFAULT '',
  note TEXT DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_branch_ethnic ON branch(ethnicity);

-- 三维分类标注：工艺 × 母题 × 支系
-- 一条纹样可有多个母题；同一 (纹样,工艺,母题,支系) 只允许一条，保证幂等。
CREATE TABLE IF NOT EXISTS pattern_taxonomy (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pattern_id INTEGER NOT NULL,
  craft VARCHAR(60) NOT NULL,
  motif_code VARCHAR(64) NOT NULL,
  branch_code VARCHAR(64) NOT NULL,
  source_type VARCHAR(24) NOT NULL DEFAULT 'field',
  source_ref VARCHAR(200) DEFAULT '',
  confidence REAL NOT NULL DEFAULT 1.0,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  annotator VARCHAR(80) DEFAULT '',
  note TEXT DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  UNIQUE(pattern_id, craft, motif_code, branch_code)
);
CREATE INDEX IF NOT EXISTS idx_tax_motif ON pattern_taxonomy(motif_code);
CREATE INDEX IF NOT EXISTS idx_tax_branch ON pattern_taxonomy(branch_code);
CREATE INDEX IF NOT EXISTS idx_tax_status ON pattern_taxonomy(status);

-- 结构单元标准（人工定义，不是 AI 自动切分）
CREATE TABLE IF NOT EXISTS structure_unit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code VARCHAR(64) NOT NULL UNIQUE,
  motif_code VARCHAR(64) NOT NULL,
  name VARCHAR(120) NOT NULL,
  definition TEXT NOT NULL,
  symmetry VARCHAR(40) DEFAULT '',
  geometry_json TEXT DEFAULT '{}',
  example_image VARCHAR(300) DEFAULT '',
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  created_by VARCHAR(80) DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_unit_motif ON structure_unit(motif_code);

-- 结构拆解结果：某条纹样由哪些单元、以什么位置/参数构成
CREATE TABLE IF NOT EXISTS pattern_structure (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pattern_id INTEGER NOT NULL,
  unit_code VARCHAR(64) NOT NULL,
  unit_no INTEGER NOT NULL DEFAULT 0,
  position_json TEXT DEFAULT '{}',
  params_json TEXT DEFAULT '{}',
  annotator VARCHAR(80) DEFAULT '',
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  note TEXT DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL,
  UNIQUE(pattern_id, unit_code, unit_no)
);
CREATE INDEX IF NOT EXISTS idx_struct_pattern ON pattern_structure(pattern_id);

-- 语义标注：文献 + 传承人，人工主导
-- speaker_code 是脱敏代号（只允许 ASCII 编码），绝不存传承人真名。
CREATE TABLE IF NOT EXISTS semantic_annotation (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  pattern_id INTEGER NOT NULL,
  source_type VARCHAR(24) NOT NULL,
  statement TEXT NOT NULL,
  source_ref VARCHAR(200) DEFAULT '',
  citation TEXT DEFAULT '',
  speaker_code VARCHAR(40) DEFAULT '',
  confidence REAL NOT NULL DEFAULT 1.0,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  reviewer VARCHAR(80) DEFAULT '',
  created_at VARCHAR(32) NOT NULL,
  updated_at VARCHAR(32) NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sem_pattern ON semantic_annotation(pattern_id);
CREATE INDEX IF NOT EXISTS idx_sem_status ON semantic_annotation(status);

-- 知识图谱边：节点用 (type, id) 二元组，关系用受控词表
-- origin=auto 的边由 rebuild_graph() 从标注表派生，可整体重建；manual 边不动。
CREATE TABLE IF NOT EXISTS knowledge_edge (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  src_type VARCHAR(24) NOT NULL,
  src_id VARCHAR(64) NOT NULL,
  relation VARCHAR(40) NOT NULL,
  dst_type VARCHAR(24) NOT NULL,
  dst_id VARCHAR(64) NOT NULL,
  evidence TEXT DEFAULT '',
  weight REAL NOT NULL DEFAULT 1.0,
  origin VARCHAR(16) NOT NULL DEFAULT 'manual',
  status VARCHAR(16) NOT NULL DEFAULT 'active',
  created_at VARCHAR(32) NOT NULL,
  UNIQUE(src_type, src_id, relation, dst_type, dst_id)
);
CREATE INDEX IF NOT EXISTS idx_edge_src ON knowledge_edge(src_type, src_id);
CREATE INDEX IF NOT EXISTS idx_edge_dst ON knowledge_edge(dst_type, dst_id);
