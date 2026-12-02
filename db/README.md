# 纹样检索库 · 部署与运维手册

> 素染新章 · 民族纹样数字基因库 · 数据库子系统
> 版本 1 · 建库日期 2026-10-23

---

## 一、这套库是怎么设计的（先看这个，再看命令）

### 1.1 唯一真源原则

```
                    ┌──────────────────────────────────────┐
   纹样元数据 ───► │  pattern 表（26 字段，对齐前端源数据）  │
                    │  pattern_tag（标签）                    │
                    │  pattern_asset（png/svg/glb 路径）       │
                    │  pattern_embedding（★ 向量 BLOB）      │
                    └──────────────────────────────────────┘
                                      │
                        ┌─────────────┴─────────────┐
                        ▼                           ▼
                 FAISS 索引（派生缓存）        LIKE 兜底检索
                 可从库重建，坏了就重建         不依赖任何模型
```

**向量存在数据库里，不只存在 FAISS 里。**

传统做法是「FAISS 存向量 + 单独一个 `faiss_map.json` 存 `emb_id ↔ pattern_id` 映射」。
那是**三份状态**（FAISS 内部行序 / json 映射文件 / 数据库记录），
任何一次增删向量都可能三者不一致，而且**没有真源可以校验**。

本设计改成：

| 事项 | 本设计 | 传统做法 |
|---|---|---|
| 向量存放 | `pattern_embedding.embedding` BLOB（float32×512） | 只在 `index.faiss` 里 |
| 映射关系 | `emb_index` 列，由 `ORDER BY id` 派生 | 额外一个 json 文件 |
| 索引损坏 | 从库重建，**秒级** | 需重新跑向量化，或靠 json 兜底 |
| 增删一条向量 | 只改库一行 | 改库 + 改 faiss + 改 json |
| 备份 | 一个 .db 文件 | .db + .faiss + .json 三个文件 |

实测：709 条 × 512 维 × 4 字节 = **1.38 MB**，入库毫无压力。

### 1.2 ★ 数据库与纹样库的绑定（2026-10-24）

绑定前是**两份数据**：

```
index.html 内嵌 `const patternData = [...]`（709 条 / 670KB）  ← 数据源
db/srxz_search.db 的 pattern 表（709 条）                     ← 副本
```

「前端补一条，后端不知道；库里改一条，页面不变」—— 这是必然漂移的结构。

绑定后数据库是**唯一真源**：

```
db/srxz_search.db 的 pattern 表                    ← ★ 唯一真源
   ├─→ 前端：服务端响应页面时注入 patternData（全局变量名不变）
   └─→ 后端：ai_studio.py 直接查库
```

实现要点：

| 项 | 做法 | 为什么 |
|---|---|---|
| 注入方式 | 服务端替换 `__PATTERN_DATA_JSON__` 占位符 | 前端有 12 处 `patternData.xxx` 的**同步**访问，改成 fetch 异步会打乱渲染顺序 |
| 前端调用点 | **一行没改** | `const patternData` 仍是全局变量 |
| 页面体积 | 源文件 1.18MB → 506KB（瘦身 431KB） | 数据不再内嵌 |
| 后端版样库 | `ai_studio.py` 改查库 | 不再解析 HTML |
| 导入器定位 | 降级为**一次性迁移工具** | 日常维护直接改库 |
| 一致性校验 | `db/binding_test.py` 28 项 + `auxiliary/scripts/verify_deploy.py` 5 项 | 逐字段比对注入数据与库内容 |

**降级链**：数据库 → HTML 内联数据（旧版兼容）→ 空列表。
库不可用时页面仍能打开（纹样库为空），并在前端控制台明确告警。

### 1.3 三级降级链

| 级别 | 引擎 | 触发条件 | 依赖 |
|---|---|---|---|
| 1 | `faiss` | 向量数 > 10000 | faiss + 模型 |
| 2 | `numpy` | 向量数 ≤ 10000（**当前默认**） | numpy + 模型 |
| 3 | `like` | 模型缺失 / 编码失败 / 无向量 | **无**（纯 SQL） |

三级返回的 JSON 结构**完全一致**，前端不需要分支。
响应里的 `engine` 字段如实告知走了哪条路 —— 不假装。

> 为什么 709 条不用 FAISS：512 维 × 709 条是 36 万个浮点数，
> numpy 一次矩阵乘是微秒级。FAISS 的价值在百万级向量 + 需要 ANN 近似检索时。
> 但**接口层先做对**：后端可插拔，超过阈值自动切 FAISS，库表结构一行不用改。

### 1.4 ★ display 口径：全库 vs 可见集

初版 `pattern` 表有 709 条，其中 48 条是「深度录入」的可见纹样。
2026-11-07 接入外部 Pattern Library 后，全库为 2,889 条、可见集为 2,228 条；
以下数字是初版实测，口径规则仍然有效：

| 口径 | 条数 | 含义 | 用在哪 |
|---|---|---|---|
| 全库 | 709 | 全部田野采集记录，含 661 条 `display=0` | **AI 版样库**（`ai_studio` 版样锚点要全量，已显式固定为 `full` 口径） |
| 可见 | 48 | `display != 0`，进了纹样库展示、有详情页 | **检索接口 / 筛选面板 / 覆盖率** |

页面文案「浏览 48 个深度录入豆染纹样（共 458 种授权）」印证了这个口径。

**所有检索相关的查询默认 `display_only=True`**，否则会把用户引到
`display=0` 的纹样上 —— 那些在页面上没有详情页。

```python
store.count_patterns()                      # 初版 709 → 现 2,889（全库）
store.count_patterns(display_only=True)      # 初版 48  → 现 2,228（可见）
store.count_patterns_filtered(ethnicity="苗族")   # 按当前库实时统计，勿写死 26
```

> ★ 这个口径曾经踩过坑：前端民族筛选按钮硬编码 20 个，其中 **17 个是死按钮**
> （点下去 0 结果），而纹样最多的**苗族（26 条）根本没有按钮**。
> 根因就是按钮按「全库有数据」列，而页面按「可见集」过滤。
> 已改成数据驱动生成（`buildEthnicFilters()`），彻底消除这类漂移。

### 1.4.1 ★ 外部 Pattern Library 接入 / 原网页纹样库升级（2026-11-07）

- 一次性接入 2,180 张图片 / 8 个民族；原文件只读，项目内生成统一拼音命名的 WebP 全图与缩略图。
- 全图 `/database/pattern-library/assets/<民族拼音>/<序号>-<名称拼音>.webp`，
  缩略图同结构落在 `/database/pattern-library/thumbs/`；`(kind, path)` 写入 `pattern_asset`。
- 新增 `pattern_source`：原文件名、相对路径、原始字节与 SHA-256、网络来源 URL、关键词、尺寸。
  本地绝对路径不入库、不经详情接口返回。
- 名称、分类、工艺仅从目录/文件名/来源清单推断；无法核实的产地、寓意、权利人保持待补。
  哈希文件名、时间戳和 `mmexport` 流水号不会直接当展示名，一律回退为「<民族>纹样 NNNN」，
  原始文件名仍完整保留在 `pattern_source.original_name` 供授权溯源；
  `--fix-names` 可幂等修复早期漏网的记录并同步重建这些记录的文本向量。
  新素材统一标记 `copyright='待确权'`、`price=0`，前端显示「商务询价」而非「免费开放授权」。
- `/api/search/patterns` 支持 `q / ethnicity / category / craft / copyright / sort / limit / offset`；
  详情接口增加完整前端字段、tags、assets 与公开来源信息。
- **网页端接入方式**：不新增独立页面。`frontend/public/pages/index.html` 中原有的
  「纹样基因库」页头与全站导航保持不变，`js/pattern-library.js` 在挂载时保留
  `page-patterns` 的第一个子元素（原页头），只替换页头下方的内容区；
  原「创新纹样」标签与详情弹窗继续复用。`js/pattern-library.js` 作为最后一个脚本加载，
  覆盖旧版 `handleSearch()` / `goBaiduSearch()`，避免回车跳百度并统一走数据库检索。
- 重复导入按 `pattern_source.original_path` 幂等；截断但可见像素完整的 JPEG 可恢复重建。

```bash
python db/import_pattern_library.py                 # 只盘点
python db/import_pattern_library.py --apply         # 生成 WebP + 写库
python db/import_pattern_library.py --vectors-only # 只补文本/图像向量
python db/import_pattern_library.py --fix-names   # 规范化哈希/流水号展示名（幂等）
python db/import_pattern_library.py --verify       # 对账
```

> ★ **补完向量不再需要重启服务**（2026-11-07 第四轮）：`db.search.INDEX`
> 会按 `VECTOR_WATCH_TTL`（默认 2 秒）对 `pattern_embedding` 做一次轻量指纹校验
> （count / max(id) / sum(id) / max(emb_index)，覆盖索引，实测 0.29ms），
> 发现增删就整体换槽位，旧请求仍持有完整旧快照。导入脚本、
> `--vectors-only`、`--fix-names` 这类「删后重插」都会在 2 秒内自动生效。
>
> 例外：**同一 id 原地 UPDATE 向量内容**不改变这四个值，仍需显式调用
> `search.INDEX.rebuild()` / `rebuild(search.IMAGE_MODEL)` 或重启。
> 指纹只盯 `pattern_embedding`，刻意不用 `PRAGMA data_version` ——
> 每次检索都写 `search_log`，用它会把「写日志」误判成「向量变了」，
> 造成每 2 秒重载一次全库向量的抖动。
> 纹样库的组合筛选与关键词检索走 SQL，不受索引缓存影响。
>
> 2026-11-07 全量补齐后：文本向量 2,889/2,889（100%），图像向量覆盖全部
> 2,180 张接入素材；分面与列表接口仍以 `display != 0` 的 2,228 条为准。

### 1.4.2 ★ 运行时优化与隐藏记录注入策略（2026-11-07 第三轮）

**性能**：`db/binding.py` 的 `cached_payload()` 按 `(COUNT(*), MAX(updated_at))`
数据指纹缓存注入载荷；`server.py` 按 `(页面路径, mtime_ns, size, meta.hash)`
缓存注入后的 HTML，并给正常首页返回 `ETag` + `Cache-Control: no-cache`，
条件请求直接 `304`。降级页面强制 `no-store`，避免故障期被长期缓存。
`deploy/nginx-srxz*.conf` 的根路径与 SPA fallback 不再叠加 `no-store`（会抵消 304）。

**`db.search.INDEX` 按模型分槽**：文本 / 图像两套语义空间各自常驻一个 `_Slot`，
交替检索不再重复 `_reload()`，并发也不会跨空间错检。
第四轮补上向量指纹自动感知后，增删向量已在 `VECTOR_WATCH_TTL` 内自动生效
（细节见 1.4.1 的引用块）。

**隐藏记录注入策略**（见 `db/binding.py` 的 `HIDDEN_MODE`）：
公开列表、详情、向量检索始终只认 `display != 0`；但首页为了让 12 处
同步读 `patternData` 的老代码零改动，历史上把全量 26 字段注入 HTML。
`PATTERN_HIDDEN_MODE` 提供三档，**2026-11-18 起默认 `strict`**：

| 值 | 行为 | 影响 |
|---|---|---|
| `strict`（**默认**） | 完全不注入隐藏记录 | 后台「隐藏」= 首页下架。条数 2889 → 2228；濒危区 4 → 3 条；民族下拉 47 → 9；产地 28 → 12 |
| `compact` | 隐藏记录只保留检索/展示必需字段，长文本与溯源细节清空 | 条数不变、可见记录逐字段不变、前端不缺键（下架仍不可用） |
| `full` | 隐藏记录 26 字段全量注入 | 历史口径；草稿档案长文本会出现在页面源码，下架在首页不生效 |

**为什么改默认值**：管理员在后台把纹样设为「隐藏」(display=0) 之后，旧口径
（`full`）仍把它完整注入首页 —— 下架操作在公开页面不生效，且未确权档案的
全文暴露在页面源码里。这在产品语义上是错的，所以默认改为 `strict`。

**AI 版样库不受影响**：`ai_studio._records_from_db()` 显式传
`hidden_mode="full"`。版样锚点的 `min_score` 阈值是在全量上标定的，
跟着首页口径缩水会让生图匹配质量静默下降（且不报错），因此两者必须解耦。

**缓存指纹已加固**：`payload_signature()` 现在是
`(总条数, 最大 updated_at, 可见条数)`。加「可见条数」是因为运维用 SQL 直接
`UPDATE pattern SET display=0` 时通常不碰 `updated_at` —— 少了这一维，
首页缓存不会失效，下架要等到下一次任意改动才「突然」生效。

`meta.hiddenMode` 会如实上报当前档位，`db/binding_test.py` 对三档逐项断言。

**筛选状态进 URL**：`js/pattern-library.js` 用 `pl_q / pl_eth / pl_cat /
pl_craft / pl_rights / pl_sort / pl_page / pl_size` 同步筛选状态，
刷新、分享、前进后退都能还原；键名加 `pl_` 前缀是为了避开 SPA 已占用的
`page`（`?page=patterns` 直达路由），其他无关参数原样保留。

**安全加固**：`/api/search/facets` 增加「数据指纹 + TTL」缓存与限流；
`detail` / `tags` 补限流；`cleanup-uploads` 由完全公开改为
「配置 `SEARCH_CLEANUP_TOKEN` 时校验 `X-Cleanup-Token`，否则仅允许回环地址」；
`server.py` 的 `_ASSET_MOUNTS` 增加按挂载点的静态后缀白名单，
隐藏文件、无后缀、`.py` / `.db` / `.env` 等一律 404；
纹样详情弹窗补 `role="dialog"` / `aria-modal` / 焦点循环 / 焦点归还。

### 1.4.3 ★ 首屏体积、索引与限流（2026-11-07 第四轮）

**先实测再改**：2889 行规模下 SQL 层已经很快（列表 <1ms、关键词计数 3ms），
堆单列索引收益有限；FTS5 的 trigram tokenizer 至少需要 3 字符，
对「花」「蝶」这类**中文单字查询无法命中**，因此没有为做而做地引入 FTS5。
真正的大头是首页 3.79MB 明文完全不压缩。

| 改动 | 位置 | 实测 |
|---|---|---|
| 响应内容协商压缩（br / gzip），压缩结果按内容哈希缓存 | `server.py` `_compress_response` | 3,975,117B → **298,716B (br, 7.5%)** / 409,940B (gzip, 10.3%)；缓存命中后 20 次平均 8ms/次 |
| `Vary` 改为追加而非覆盖 | `server.py` `_append_vary` | CORS 的 `Origin` 与压缩的 `Accept-Encoding` 可以共存，缓存不串味 |
| nginx 只压**静态文本**（css/js/svg/json），动态 HTML 仍由 Flask 压 | `deploy/nginx-srxz*.conf` | 作用范围不重叠，不会双重压缩；改由 nginx 全权压缩时设 `FLASK_COMPRESS=0` |
| 可见集**部分索引** `ix_vis_*` | `db/schema_sqlite.sql` | `白族+按名称` 0.52 → 0.21ms，消除 `USE TEMP B-TREE FOR ORDER BY`；组合计数 0.125 → 0.043ms |
| MySQL 等价复合索引（`display` 前导，MySQL 无 partial index） | `db/schema_mysql.sql` | 不做含 `name` 的长键，避免逼近 InnoDB 索引长度上限 |
| 向量索引自动感知增删 | `db/search.py` `_vector_signature` | 详见 1.4.1；指纹查询 0.29ms + TTL 2s |
| 列表区事件委托 + 翻页滚动 | `js/pattern-library.js` | 页面生命周期只绑 4 个监听器，不再每页最多 96 次重绑；翻页自动把视线带回结果区 |
| 轻量浏览与向量检索分开设额 + 429 自动退避重试 | `security/ratelimit.py` / `pattern_search.py` / 前端 | `browse` 300 次/分（匹配 320ms 防抖上限约 187 次/分），`search` 保持 120 次/分；实测第 301 次才 429，前端按 `retryAfter` 重试一次且不误显示离线 |

> ★ 压缩相关 HTTP 语义：304 不带正文、不压缩；`identity` 与静态文件
> （`direct_passthrough`）跳过；ETag 仍基于**未压缩内容**保持不变，
> 配合 `Vary: Accept-Encoding` 让中间缓存按编码分桶。
>
> ★ 向量指纹刻意**不用** `PRAGMA data_version`：每次检索都会写 `search_log`，
> 用它会把「写日志」误判成「向量变了」，每 2 秒重载一次全库向量造成抖动。
> 指纹只查 `pattern_embedding` 的 count / max(id) / sum(id) / max(emb_index)。

### 1.4.4 ★ 扩库准备与检索增强（2026-11-07 第五轮）

**扩库的真实障碍不是「加表」，而是三处会让旧数据出错的地方**，本轮逐一修掉：

| 问题 | 旧行为 | 现在 |
|---|---|---|
| 素材序号 | 序号 = 该民族在**全量字典序里的第几位**，新增一张图会让该民族后续所有 WebP 路径整体位移，旧文件残留、`pattern_asset` 行悬空 | 历史记录**锁定旧目录/旧文件名/旧序号**，新记录一律 `max(已用序号)+1` 追加；实测新增一张图得到 `0841`，历史 0001–0840 不动 |
| 民族目录 | `ETHNIC_DIR` 硬编码 8 个，`image_files()` 用它过滤 —— 来源根下另有 16 个空目录（东乡族、彝族、傣族…）是预留扩库位，放进去的图会被**静默丢弃** | 改为按**一级目录**识别民族，未登记民族由 `pypinyin` 自动生成目录名（`布朗族 → bu-lang-zu`）并打印告警；子目录（`白族/精选/`）仍归属白族 |
| 内容重复 | 只按 `original_path` 判重，同一张图改个名/换目录会变成两条档案 | 按原始文件 **SHA-256** 判重（`ix_source_checksum`），命中则跳过并记录 `sameAs` |
| 批次台账 | 无 | 新增 `import_batch` 表 + `pattern_source.batch_no`，每次导入可统计/可追溯；历史记录留空串表示「首批次之前」 |

新增命令：

```bash
python db/import_pattern_library.py --plan        # 只出计划：新增/更新/重复/失败，不写库不备份
python db/import_pattern_library.py --quality     # 数据质量体检（缺失缩略图、重复校验值、机器名、无来源）
python db/import_pattern_library.py --increment-only --apply   # 只处理新增文件
python db/import_pattern_library.py --apply --batch-note "第六批：彝族"  # 带批次备注
```

> ★ 补列顺序坑：`_ensure_columns()` 必须在 `executescript(DDL)` **之前**跑。
> DDL 里 `CREATE INDEX ... (batch_no)` 在旧库上会因缺列直接抛错，
> 而 `CREATE TABLE IF NOT EXISTS` 不会给已存在的表加列 —— 整个 `init_db()`
> 会失败、服务起不来。现在先补列再建表，且单列失败只告警不中断。

**检索能力**（`db/phonetic.py` + `db/store.py` + `pattern_search.py`）：

| 能力 | 实现 | 实测 |
|---|---|---|
| 拼音全拼检索 | `pattern.name_pinyin`（连写，如 `taiyangwen`），写入时由 `upsert_pattern` 自动生成 | `q=taiyangwen` → 60 条 |
| 首字母检索 | `pattern.name_initials`（`tyw`） | `q=tyw` → 60 条 |
| 多关键词 | 空格分隔，**词间 AND、词内跨字段 OR**，上限 6 词（防长文本拼出上百个 LIKE） | `白族 花` → 261 条（旧实现把整串当一个子串 LIKE，返回 0） |
| 分面联动 | `/api/search/facets` 接受当前条件，各维度按「除自己以外」的条件计数 | 选中白族后 `matched=840`，民族维度仍显示全局（可切苗族 246），分类维度 9 → 8 |
| 命中高亮 | 前端 `mark()`：**先转义再替换**，正则特殊字符转义 | 中文命中 23 处高亮；纯拼音命中显示「拼音」小标记（字面没有拉丁串可标） |

> ★ 拼音列是**新增列**，老库补列后全为空 —— 已在 `init_db()` 里自动回填
> （2,889 条耗时 0.67s，日常启动只是一次 COUNT）。回填缺失时拼音检索会**静默失效**，
> 这是「加列不加数据」的典型坑。
>
> ★ `name_pinyin` 只覆盖**名称**，不覆盖描述。所以 `太阳纹`（61）与
> `taiyangwen`（60）会差 1 条 —— 那条是靠描述命中的，属预期行为。

### 1.5 两个语义空间不可混检

| 向量类型 | model 标识 | 用途 |
|---|---|---|
| 文本向量 | `ViT-B-16` | 以文搜纹（搜「蝴蝶」找「蝶护花菱」） |
| 图像向量 | `ViT-B-16-image` | 以图搜图 |

**图像向量和文本向量不在同一个语义空间**，混在一个 FAISS 索引里检索是错的。
所以用 `model` 字段分开存、分开检。

---

## 二、目录与文件

```
SRXZ/
├── db/                          ★ 数据库子系统
│   ├── __init__.py
│   ├── schema_sqlite.sql        SQLite 建表 DDL（幂等）
│   ├── schema_mysql.sql         MySQL 8.0 建表 DDL（等价）
│   ├── store.py                 数据访问层（建库/CRUD/向量存取/LIKE 兜底）
│   ├── search.py                检索层（向量检索 + 关键词降级）
│   ├── embed.py                 向量化（CLIP 编码器，惰性加载，失败降级）
│   ├── import_patterns.py       纹样导入器（index.html → 库）
│   ├── build_image_vectors.py   图像向量构建（素材接入入口）
│   ├── migrate_v2.py            v1→v2 迁移（向量表唯一键改复合键）
│   ├── srxz_search.db           SQLite 库文件（运行时生成）
│   ├── models/                  CLIP 权重（753MB，运行时下载）
│   └── index*.faiss             FAISS 索引（可选，派生缓存）
│
├── static/                      ★ 静态产物目录
│   ├── preview/                 纹样预览 png
│   ├── svg/                     矢量雕刻文件
│   ├── glb/                     three.js 3D 浮雕模型
│   └── upload_temp/             用户上传的检索图片（临时，定期清理）
│
├── pattern_search.py            ★ HTTP 接口层（register(app) 挂载）
└── server.py                    主服务（已集成 pattern_search）
```

> **数据库不存二进制大文件。** png / svg / glb 只在 `pattern_asset.path`
> 里存路径，实际文件在 `static/` 下，通过 `/preview/xxx`、`/svg/xxx`、`/glb/xxx` 访问。

---

## 三、快速开始（本地）

```bash
# ① 建库 + 建表（幂等，重复跑无害）
python db/store.py              # 跑自检，顺带建表

# ② 导入 709 条纹样（从 frontend/public/pages/index.html）
python db/import_patterns.py --dry-run    # 先看统计
python db/import_patterns.py              # 实际导入

# ③ 对账：库与源文件是否有差异
python db/import_patterns.py --check

# ④ 启动服务
python server.py
```

### 已验证结果（2026-10-23）

```
源文件：frontend/public/pages/index.html
  条数 709 / 民族 47 / 分类 9 / 工艺 48
  有构图描述 709 条（100.0%）

导入完成：处理 709 条，库中现有 709 条
对账抽样 id=1 name=蝶护花菱 → 布依族
标签总数 1869，前 10：对称构图(58) / 蜡染(56) / 刺绣(52) / 动物(43) / ...

重复导入（幂等验证）：仍为 709 条，差异 0 条
```

### 自检

```bash
python db/store.py         # 数据层      22 项断言
python db/search.py        # 检索层      18 项断言
python db/embed.py         # 向量层       6 项断言
python pattern_search.py   # 接口层      23 项断言
python db/binding_test.py  # 绑定一致性  28 项断言（★ 防止数据漂移）
python db/deploy_sim.py    # 部署形态模拟（本地/部署两种形态各跑一遍）
```

---

## 四、启用向量检索（可选，装不装都能上线）

### 4.1 装依赖（★ 包名踩过坑）

```bash
# ① torch 用 CPU 版即可（纹样库只有 709 条，CPU 编码 40 秒跑完全量）
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu

# ② transformers（cn_clip 的文本塔 RoBERTa-wwm-ext 依赖）
pip install transformers

# ③ modelscope（cn_clip 下载权重的国内镜像源，HuggingFace 常年被重置）
pip install modelscope

# ④ cn_clip —— ★ PyPI 上的包名是 cn_clip，不是 chinese-clip（后者根本不存在）
#    Windows 上会卡在 lmdb 源码编译，必须先装预编译 wheel：
pip install lmdb --only-binary=:all:
pip install cn_clip --no-deps --no-build-isolation
```

**Linux 服务器**（无 lmdb 坑，可直接装）：

```bash
pip install cn_clip
pip install faiss-cpu      # 可选：>1 万条时才用得上，Windows 无 wheel
```

> `faiss-cpu` 在 Windows 上**没有 wheel**，装不上是正常的 ——
> 709 条用 numpy 暴力检索完全够（微秒级）。服务器是 Linux，装了会自动启用。

### 4.2 模型权重

`cn_clip` 的模型名是 **`ViT-B-16`**（不是 `chinese-clip-vit-base-patch16`），
输出 **512 维** —— 与本项目的 512 维设计正好对上。

首次 `encode` 时自动从 ModelScope 下载（753MB），落到 `db/models/`：

```bash
# 只想提前下好（部署时推荐，避免线上首次请求去下载）
python -c "
import sys; sys.path.insert(0,'.')
import db.embed as e
e.ENCODER.ensure()
print(e.ENCODER.status())
"
```

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `EMBED_MODEL` | `ViT-B-16` | cn_clip 模型名 |
| `CLIP_DOWNLOAD_ROOT` | `db/models` | 权重存放目录 |
| `CLIP_USE_MODELSCOPE` | `0` | 默认直接读取 `db/models/clip_cn_vit-b-16.pt`；首次下载权重时设 `1` 走 ModelScope |
| `EMBED_DEVICE` | `cpu` | `cpu` / `cuda` |
| `EMBED_BATCH` | `16` | 批量编码大小 |
| `PATTERN_HIDDEN_MODE` | `strict` | 首页注入载荷里隐藏记录的策略：`full` / `compact` / `strict`，见 1.4.2 |
| `FACETS_TTL` | `60` | 分面缓存秒数；数据指纹变化会立即失效，不用等 TTL |
| `SEARCH_CLEANUP_TOKEN` | 空 | `cleanup-uploads` 的调用令牌；未配置时只允许 `127.0.0.1` / `::1` |

### 4.3 生成向量

```bash
# 文本向量（覆盖全部 709 条，约 40 秒）
python -c "
import sys; sys.path.insert(0,'.')
import db.embed as e
ok, fail = e.build_text_vectors(rebuild=True)
print('文本向量：成功 %d / 失败 %d' % (ok, fail))
print(e.coverage_report())
"

# 图像向量（素材有多少覆盖多少）
python db/build_image_vectors.py --scan      # 先看能匹配到哪些
python db/build_image_vectors.py --rebuild   # 实际编码入库
```

### 4.4 实测结果与覆盖率

| 指标 | 实测 | 说明 |
|---|---|---|
| 纹样总数 | 709 | 全库 |
| 可见纹样（深度录入） | 48 | `display != 0`，进纹样库展示的那批 |
| **文本向量** | **709 / 709（100%）** | name+features+category+ethnicity+craft+color+description+meaning |
| **图像向量** | **65 / 709（9.2%）** | 全库口径 |
| 图像向量（可见集） | **30 / 48（62.5%）** | 用户在纹样库里能用图片搜到的比例 |

> ⚠️ **图像素材是硬约束**：709 条纹样里只有 46 张实拍图 + 75 个 batik 素材。
> 「以图搜纹」在素材补齐前只能覆盖少数样本。
> 这不是技术问题，是**素材问题** —— 补图比写算法重要。

### 4.5 检索效果实测

```
【蝴蝶】      0.730 西兰卡普蝴蝶纹(土家族)   0.711 蝶绕花团(水族)
              0.693 蝴蝶妈妈纹(3)(苗族·图腾纹)
【太阳】      0.672 马尾绣太阳纹(水族)
【保护神鸟】  0.705 鹰纹(达斡尔族)   0.704 鸟纹(赫哲族)
【苗族蜡染】  0.839 鱼花绮韵(蜡染)
```

以图搜图（用纹样自身实拍图当查询）：

```
10.jpg → 1.000 四鱼簇花锦(本人)  0.946 四鱼缠锦  0.890 灵禽四合纹
```

近邻是**同族同工艺的相似纹样**，语义排序正确。

> ★ 注意「蝴蝶」同时命中了**图腾纹**「蝴蝶妈妈纹」——
> 这是因为文本向量包含了 `meaning` 字段（寓意）。
> 只用名称+描述会漏掉这类跨分类的相关纹样。

### 4.6 ★ 两个语义空间不可混检

| 向量类型 | model 标识 | 用途 |
|---|---|---|
| 文本向量 | `ViT-B-16` | 以文搜纹 |
| 图像向量 | `ViT-B-16-image` | 以图搜图 |

**图像塔与文本塔的向量不在同一空间**，混检会得到完全错误的结果。
实现上做了三重隔离：

1. 库表唯一键是 `(pattern_id, model)` —— 同一条纹样可同时拥有两套向量
2. `emb_index` 在**每个 model 内独立递增** —— 两套行号空间不打架
3. FAISS 缓存文件按模型分名（`index.faiss` / `index.ViT-B-16-image.faiss`）

> ⚠️ 实测踩过：早先 `pattern_embedding` 的唯一键只有 `pattern_id`，
> 存图像向量时把同一条纹样的**文本向量覆盖掉了**
> （文本 709 → 644，正好少了那 65 条有图的纹样）。
> `db/store.py` 现有 4 项断言专门防这个回归。

---

## 五、MySQL 切换（可选）

### 5.1 何时需要 MySQL

| 场景 | 建议 |
|---|---|
| 单机部署（当前阿里云 ECS） | **SQLite 足够**，不必换 |
| 多实例 / 多进程并发写 | MySQL |
| 需要远程访问 / 独立备份 | MySQL |
| 只是「看着专业」 | 不必 —— 换 MySQL 要改部署脚本、加运维面 |

### 5.2 切换步骤

```bash
# ① 建库
mysql -uroot -p -e "CREATE DATABASE srxz_search DEFAULT CHARACTER SET utf8mb4
                     COLLATE utf8mb4_unicode_ci;"
mysql -uroot -p srxz_search < db/schema_mysql.sql

# ② 装驱动
pip install pymysql

# ③ 配置（写进 .env）
DB_URL=mysql://srxz:密码@127.0.0.1:3306/srxz_search

# ④ 导入
python db/import_patterns.py

# ⑤ 验证
curl http://127.0.0.1:5000/api/search/health
```

> ⚠️ **字符集必须是 utf8mb4**。utf8（3 字节）在少数民族文字与 emoji 上会截断。
> ⚠️ **驱动缺失会自动降级回 SQLite** 并在日志打印 `[db] MySQL 不可用，降级到 SQLite`。
> 上线时要看这条日志，别让它悄悄降级了还不知道。

---

## 六、上线检查清单

### 6.1 必须做

- [ ] **上传临时文件要定期清理**。`static/upload_temp/` 存的是用户上传的检索图，
      含用户上传内容，不能长期留在服务器上。
      已有 `pattern_search.cleanup_uploads(max_age_hours=6)`，
      挂个 cron 或 systemd timer：
      ```bash
      # crontab -e
      17 */6 * * * cd /www/wwwroot/srxz && /www/wwwroot/srxz/venv/bin/python -c \
        "import pattern_search; print(pattern_search.cleanup_uploads(6))"
      ```
- [ ] **上传文件不能通过公开 URL 访问**。`upload_temp` 刻意**没有**挂到
      `/upload_temp/` 路由上（见 server.py 的 `_ASSET_MOUNTS`），
      别为了"方便"把它加上。
- [ ] **`srxz_search.db` 要在备份范围内**，且**不要**被 `scp` 覆盖。
      部署时用 `rsync --exclude` 或部署后单独同步库文件。
- [ ] **Nginx 限制上传大小**：`client_max_body_size 12m;`
      （与后端 `MAX_UPLOAD_BYTES` 对齐）
- [ ] **Nginx 代理超时**：检索接口正常是毫秒级，但图像编码在 CPU 上可能要几秒，
      `/api/` 现有的 `proxy_read_timeout 600s` 已经够。

### 6.1.1 ★★ 绑库后 nginx 必须改的两处（不改 → 线上纹样库全空）

纹样数据已绑定数据库，首页**不能**再由 nginx 直接伺服静态文件 ——
静态文件里的 `__PATTERN_DATA_JSON__` 占位符没人替换，页面会拿到**空的纹样库**。

`deploy/nginx-srxz-baota.conf` 与 `deploy/nginx-srxz.conf` 已改好，部署时照用：

```nginx
# ① 根路径：反代给后端（由后端注入数据后返回）
location = / {
    proxy_pass http://127.0.0.1:5000;
    ...
}

# ② SPA 兜底：同样反代，不能 try_files /index.html
location / {
    try_files $uri $uri/ @spa_index;
}
location @spa_index {
    proxy_pass http://127.0.0.1:5000;
    ...
}
```

**验证方法**（部署后必做）：

```bash
# 首页应返回注入后的数据，且不含占位符
curl -s http://你的域名/ | grep -c "__PATTERN_DATA_JSON__"   # 期望 0
curl -s http://你的域名/ | grep -o "window.__PATTERN_SOURCE__ = '[^']*'"  # 期望 'db'
curl -s http://你的域名/ | grep -o 'const patternData = \[{"id":1[^,]*' # 期望有数据
```

### 6.1.2 ★ 服务器要用「部署版」index.html

本地与部署伺服**不同**的 index.html（资源路径前缀不同，用错会全 404）：

| 环境 | 伺服的文件 | 资源路径 | 开关 |
|---|---|---|---|
| 本地开发 | `frontend/public/pages/index.html` | `/js/xxx`（无前缀） | 默认 |
| 服务器 | 根目录 `index.html` | `/frontend/public/pages/js/xxx`（带前缀） | `INDEX_STYLE=deploy` |

- `deploy/srxz-backend.service` 与 `deploy/deploy_acloud.sh` 已写入 `Environment="INDEX_STYLE=deploy"`
- 部署后确认：`systemctl show srxz-backend | grep INDEX_STYLE`
- 部署前记得跑 `python deploy/sync_index.py` 生成根目录的部署版

**本地跑部署形态模拟**：`python db/deploy_sim.py`（两种形态各验一遍）

### 6.2 建议做

- [ ] 库文件权限：`chmod 640 db/srxz_search.db`，属主与 web 服务一致
- [ ] `.gitignore` 加 `db/*.db`、`db/*.db-wal`、`db/*.db-shm`、`db/index.faiss*`
- [ ] `/api/search/health` 挂到监控：关注 `encoder.available` 与 `coverage`
- [ ] `/api/search/health` 的 `db.patterns` 与线上页面注入的条数应一致
      （两者不一致 = 数据漂移，`db/binding_test.py` 会当场报出来）
- [ ] 定期跑 `python db/binding_test.py`（可加到部署后检查里）

---

## 七、接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/search/facets` | 过滤维度（民族 47 / 分类 9 / 工艺 48）+ 计数 |
| GET | `/api/search/patterns` | 列表浏览，`?limit=&offset=&ethnicity=&category=&craft=` |
| GET | `/api/search/detail/<id>` | 纹样详情（含 tags、assets） |
| POST | `/api/search/text` | 文字检索，`{"query":"蝴蝶","top_k":20}` |
| POST | `/api/search/image` | 图片检索，`multipart/form-data`，字段名 `image` |
| GET | `/api/search/tags` | 标签云，`?limit=60` |
| GET | `/api/search/health` | 检索能力 + 向量覆盖率 + 降级状态 |

统一响应：成功 `{"code":200,"data":{...}}`，失败 `{"code":4xx,"msg":"原因"}`。

### 文字检索响应示例

```jsonc
{
  "code": 200,
  "data": {
    "engine": "like（向量不可用：...）",   // 实际走的路径
    "latencyMs": 3,
    "total": 20,
    "items": [
      { "id": 79, "name": "蝴蝶纹", "category": "动物纹", "ethnicity": "仡佬族",
        "craft": "刺绣", "region": "...", "price": 600,
        "image": "...", "imageStatus": "web", "copyright": "待确权",
        "description": "...", "meaning": "...", "features": "...",
        "score": 0.0 }                      // 关键词匹配无语义分
    ]
  }
}
```

---

## 八、已知边界（实测，不是推测）

| 项 | 事实 | 处置 |
|---|---|---|
| 图像检索语料 | 709 条只有 46 张实拍图 | 素材补齐前，该入口覆盖 <10% |
| 纹样真源 | 现在仍在 `index.html` 的 JS 里 | **双轨期**：库已导入，前端暂不动。切库时机见下 |
| `ai_studio.py` | 仍读 `index.html`，不读库 | 与库是两份数据，**会漂移** |
| 中文向量 | 原版 CLIP 中文语义近零 | 必须用 `chinese-clip` |
| 单字查询 | n-gram 检索对「蝶」「花」不召回 | 已知边界，写在策划书里了 |

### ★ 双轨期的收口计划

现在 `index.html`（前端）与 `srxz_search.db`（库）**各有一份纹样数据**。
这正是 README 里警告过的「两份数据必然漂移」。**必须在切库前收口**，两条路选一条：

- **A（推荐）**：`index.html` 的 `patternData` 改为**从库生成**，
  库成为唯一真源，前端只渲染生成结果。
  → 改 `deploy/sync_index.py` 的思路，加一步「库 → JS」生成。
  → 成本：前端数据段改成运行时注入。
- **B**：`ai_studio.py` 改读库，前端仍用内嵌数据。
  → 成本小，但前端那份仍是死的，后台改了前端不变。

> 建议 **A**。但这是**独立的一次改动**，不要和数据库建库混在一起做 ——
> 混在一起出问题时分不清是库的问题还是生成的问题。

### ★ 前端筛选器已改为数据驱动（2026-10-23）

民族/分类筛选按钮原来**硬编码在 HTML 里**（20 个民族、8 个分类），
与数据必然漂移。实测后果：

| 问题 | 数据 |
|---|---|
| 有数据但没按钮 | **27 个民族**，含**苗族（26 条可见）**、藏族、土家族… |
| 有按钮但没数据 | **17 个是死按钮**（点下去 0 结果） |
| 分类缺失 | 「图案纹」（1 条） |

**已改为**从 `patternData` 现场生成：

```js
buildEthnicFilters()    // 按 display !== false 统计，与 renderPatterns() 同口径
buildCategoryFilters()
```

- 排序：贵州世居优先，其余按纹样数降序（与后端 `ethnic_options()` 同口径）
- 带数量角标（苗族 26 / 布依族 11 …）
- `filterByEthnic(ethnic, btn)` **显式接收按钮引用** ——
  动态生成的按钮没有 inline onclick，隐式全局 `event.target` 不可靠
- `window.onload` 里**先建筛选器再 `renderPatterns()`**

> **通用教训**：任何「从数据生成的列表」都不该手写进 HTML。
> 手写的那份一定会漏 —— 漏的时候还看不出来（按钮照常显示，点了是 0 结果）。

---

## 九、相关文档

- 项目总览与部署：`README.md`、`deploy/部署说明.md`
- 3D 刻板引擎架构（GLB/STL 导出）：`README.md` 的「3D 刻板架构」章节
- AI 工坊提示词工程：`README.md` 的「AI 工坊：接口级提示词工程」章节
