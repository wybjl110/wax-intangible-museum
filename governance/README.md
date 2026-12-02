# 非遗数据治理流水线（governance/）

把纹样库从「人工搜集入库」升级为「**采集 → 合规审查 → 归档入库 → 网页端检索**」的全链路治理。
对应《素染新章_项目计划书_V2》的 MVP 闭环落地：可切换存储后端、框架先行、示例数据驱动、不实际联网。

---

## 1. 目录结构（按功能分层）

```
governance/
├── __init__.py          register(app) 入口：校验配置 → 建三区表 → 挂路由
├── config.py            集中配置（环境变量，启动校验，快速失败）
├── errors.py            类型化错误 + 统一 JSON 错误包装
├── models.py            状态机 / 决策矩阵枚举 / 字段映射（纯数据）
├── schema.sqlite.sql    三区表 DDL（SQLite）
├── schema.mysql.sql     三区表 DDL（MySQL 8.0，utf8mb4）
├── repo.py              仓储层：复用 db.store 双后端，归档原子事务
├── collector/           ★ 采集器子包：采集链路全部模块集中在此
│   ├── __init__.py      兼容导出（`governance.collector.*` 调用方式不变）
│   ├── collector.py     采集服务（合规硬约束全内建）
│   ├── collector_api.py 采集门面：业务层只依赖这里，不直接碰 collector 内部
│   ├── parser.py        自适应解析 adaptive-v2（结构化信号 → 中文标签启发式）
│   ├── desensitize.py   入库前脱敏（盐化指纹，PII 原文不落库）
│   ├── robots.py        robots.txt 解析（RFC 9309：最长匹配/通配/Crawl-delay/Sitemap）
│   ├── discovery.py     分页与入口发现（rel=next → 文字词表 → 页码；sitemap；栏目聚类）
│   ├── listfeed.py      索引展开：列表/索引页 → 一批详情 URL（json / html 两种形态）
│   ├── health.py        站点改版感知（选择器失效 / 字段缺失 / 解析成功率下滑）
│   ├── manual_intake.py 人工采集素材补采（按需加载，支持 `python -m`）
│   ├── sources/         示例源站配置（YAML，新增源只写配置）
│   └── samples/         演示样本（明确 sample:true，非真实采集）
├── rules.py             规则引擎 R1-R7（确定性判断）
├── ai_scoring.py        AI 评分 A1-A5（依赖缺失如实降级，不虚构分数）
├── ethnic_dict.py       民族词典（可配置 + pypinyin 拼音兜底）
├── review.py            核验编排 + 三层漏斗决策矩阵
├── archiver.py          归档器（正式区唯一写入者，批次台账/回滚）
├── routes.py            HTTP 控制器（13 个 REST 端点）
├── admin_api.py         管理端隐形路径下的治理接口
└── checks/              自检脚本（全部只打本地模拟站点，可重复跑）
```

> **采集器归拢（2026-12-02）**：原散落在 `governance/` 根目录的 8 个采集模块与
> `samples/`、`sources/` 已集中到 `governance/collector/`。对外调用保持不变：
> `from governance import collector` / `from governance import desensitize, health` /
> `from governance.collector import CollectorAPI, api` 全部继续可用。
> 内部依赖方向单向：`collector/` → 治理基座（`config`/`models`/`repo`/`errors`），
> 不反向依赖 `routes` / `admin_api`。

## 2. 与现有系统的衔接（零侵入）

- **存储**：复用 `db/store.py` 的 `q/q1/execute`，`DB_URL` 非空走 MySQL、否则 SQLite（`STORE_BACKEND` 通过同一开关实现）。三区表建在**同一个库** `db/srxz_search.db`。
- **正式区**：新增独立 `pattern_provenance` 表承载 9 个可回溯字段，**不改 pattern 表 26 字段语义** → `db/binding.py` 注入层、`pattern_search.py` 检索层、前端全部零回归。
- **注册**：`server.py` 软导入 + `governance.register(app)`，缺依赖只告警不阻塞主服务。
- **认证**：默认演示模式（开放）；生产设 `GOV_REQUIRE_AUTH=1` 走 admin 权限快照 `pattern.govern`。

## 3. 三区数据模型

| 区 | 表 | 写入者 | 可变性 | 保留期 |
|---|---|---|---|---|
| 采集区 | `crawl_source` / `crawl_task` / `crawl_item` / `crawl_snapshot` | 采集器 | 只追加 | 快照 90 天 |
| 核验区 | `review_queue` / `review_record` / `review_rule_hit` / `review_ai_score` | 规则/AI/人工 | 追加+状态流转 | 永久不删 |
| 正式区 | `pattern` / `pattern_source`（既有）+ `pattern_provenance`（新） | 归档器 | 受控更新，软删除 | 永久 |

## 4. 合规硬约束（内建为代码，不是文档口号）

| 约束 | 实现位置 |
|---|---|
| robots 先取先存，Disallow 即禁用 | `collector.check_and_store_robots` |
| 真实 UA 不伪装、不轮换 | `config.USER_AGENT` + `validate()` |
| 单站串行 + 分级限速 | `collector.respect_rate_limit` + `models.LEVEL_POLICY` |
| 全局日配额 4200 硬上限 | `collector.check_global_quota` |
| 配额只算**实际发出的请求**（robots/URL 守卫拦下的不占配额） | `repo.count_requests_since` |
| 连续 403/429 熔断 24h，不换 IP/UA 绕过 | `collector.record_throttle` |
| 不携带 Cookie / 不处理登录态，401/402 skip | `collector.fetch_html` |
| limited 无授权凭据降级 forbidden 拒绝 | `rules.check_all` R5 |
| 个人信息组合式正则拦截 | `rules.check_all` R7 |
| 快照原文 + SHA-256，90 天留存 | `collector.save_snapshot` |
| 幂等重跑（source_id,url_hash,version 唯一键） | 三区 schema UNIQUE |

## 5. 核验决策（三层漏斗）

1. **规则兜底 R1-R7**：R1 URL去重 / R2 内容指纹 / R3 字段完整 / R4 图文可交付 / R5 授权 / R6 白名单域名 / R7 敏感信息。
2. **AI 评分 A1-A5**：图文一致性、类目归属、民族地区一致、描述充实度、语义重复。
   **缺失项不参与总分**（有效权重归一），并输出 `coverage` 供决策矩阵判断信息是否足够；
   详见 §5.1。绝不把"没算"伪装成"算了 85 分"。
3. **决策矩阵**：规则全过 + AI≥85 **且** 覆盖度达标 → 智能直通（**≠自动入库**，仍待归档器按批次执行）；
   70-85 低优先人工；<70 高优先；覆盖度 < `GOV_AI_MIN_COVERAGE`（默认 0.60）→ 人工并注明缺哪几项；
   命中 R2/R5 强制人工；命中 R1/R3/R6/R7 或 forbidden 直接拒。

### 5.1 AI 分数的两个坑（都踩过，别再踩回去）

**坑一：缺失项记"中性分 50"照常加权，等于把阈值变成摆设。**
A1/A2/A5 权重合计 0.65，三项恒为 50 分时，总分被锁死在 43–58 区间 ——
`AI_AUTO_PASS=85` 数学上永远不可能达成，看起来在打分，其实是常数函数。
现在 `total = Σ(score·w) / Σ(仅算出来的项的 w)`，同一份候选从 75.16 变成 85.94。

**坑二：只调阈值、不补覆盖度，等于用半个指标下免人工结论。**
`coverage = Σ(有效权重)`，无视觉编码器时上限 0.70（A2 .20 + A3 .15 + A4 .20 + A5 .15）。
阈值调到 0 也不能绕过它 —— 闸门的作用就是防止"把线放低"代替"把指标补全"。
装上 cn_clip 后 A1 并入，coverage 到 1.00。

**A2/A5 是怎么算的（不引入外部依赖）**
| 项 | 实现 | engine 标注 |
|---|---|---|
| A2 类目归属 | 库内全文近邻 top-5 的同类目比例 → `30+70×一致率`；证据含 top-5 的 id/类目/相似度 | `lexical-neighbor` |
| A5 语义重复 | **只看名称**近邻（完全同名 / 包含关系 / bigram Jaccard）<br>≥0.999→5 分，≥0.90→35，≥0.75→55，其余 90 | `lexical-name` |

★ A5 为什么不用全文相似度：库内描述高度模板化，实测记录间全文余弦 **p50=0.949**，
用绝对阈值会把大量正常记录判成重复；名称的区分度才够（p50=0.87 / p99=0.92 / 真重名=1.00）。
★ A1 没有视觉编码器就**保持 unavailable**，不拿图片尺寸/文件名冒充语义一致性。

**阈值标定依据**（正式库 2,889 条人工确认记录回算）：p50=82.1 / p95=85.3 / ≥85 占 6.1%。
也就是说 85 是「资料最完整的前 6%」才能过的线，不是虚高也不是没人能过。
改 `GOV_AI_AUTO_PASS` 前先跑 `checks/ai_calibration.py` 看分布。

## 6. REST 端点（13 个）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/gov/health` | 健康检查 / 配置概览 |
| GET/POST | `/api/gov/sources` | 源站配置列表 / 新增 |
| POST | `/api/gov/collect` | 运行采集任务 |
| GET | `/api/gov/items` | 采集记录（按状态/源站筛选） |
| POST | `/api/gov/review/run` | 规则+AI 核验（单条/批量） |
| GET | `/api/gov/review/queue` | 人工核验队列 |
| GET | `/api/gov/review/detail/<id>` | 单条详情（规则命中/AI分/留痕） |
| POST | `/api/gov/review/decide` | 人工终裁（通过/修正/驳回/转疑难） |
| POST | `/api/gov/archive` | 按批次归档入库 |
| GET | `/api/gov/batches` | 归档批次台账 |
| POST | `/api/gov/rollback` | 批次级软删除回滚 |
| GET | `/api/gov/stats` | 数据质量看板 |

## 7. 启动与使用

```bash
# 1. 配置（可选，演示模式默认值即可运行）
copy .env.example .env        # Windows

# 2. 启动服务（治理模块随 server 一起加载）
python server.py

# 3. 打开工作台
浏览器访问 http://127.0.0.1:5000/governance.html
   （主站导航「数据治理」入口也可进入）

# 4. 演示流程（页面内点按钮即可）
采集任务 → 开始采集（内置样本，不联网）
        → 规则+AI核验
人工核验 → 查看 → 通过/驳回
归档与回滚 → 按批次归档 → 主站纹样库可检索到新记录
```

## 8. 验证结果（真实运行，非预期）

- 编译：`py_compile governance/*.py server.py` 通过。
- 建表 + 配置校验：通过，13 路由全部注册。
- 端到端样本 5 条：3 条被规则拒绝（敏感信息 R7 / 授权缺失 R5降级 / 缺字段 R3），2 条经人工通过后归档入库；去重 0、失败 0；空图标 real 不一致 0 条。
- HTTP 层 test_client 全链路：采集→核验→人工→归档 通过。
- 测试数据已清理，库恢复为原始 2,889 条。

## 9. 生产接入真实站点前的待办

1. `.env` 设 `GOV_REQUIRE_AUTH=1`，并给管理员角色配 `pattern.govern` 权限点。
2. 在 `governance/collector/sources/` 写真实源站 YAML（确认 robots 允许、版权授权凭据齐全）。
3. live 模式抓取：确认 `requests` 已安装、`GOV_ENFORCE_ROBOTS=1`、如实填写 `GOV_CONTACT_EMAIL`。
4. 图片落对象存储 + Pillow 解码校验（R4 宽度/纯色判定、R2 pHash），当前 MVP 只判有无。
5. A1 现场编码接入 cn_clip：接入后 `coverage` 由 0.70 升到 1.00，
   `AI_AUTO_PASS` 可以按 §5.1 的分布重新标定（当前 A2/A5 已用文本近邻真算）。
6. MySQL 迁移：设 `DB_URL`，执行两套 schema，跑计划书 6.3 的 200 次双跑比对。

---

## 10. 主动学习飞轮（active_learning.py）

把「AI 静态打分、人工被动排队」升级为「模型主动挑最值得看的样本 + 标注回流训练」。

**机制**
- 特征：16 维确定性数值特征（规则命中、AI 分项、字段完整度、授权类型等），全部来自真实字段。
- 冷启动：无人工标签时，用现有 2,889 条已策展纹样算**单类质心**，以归一化距离当不确定性（离质心越远越不确定 → 优先人工）。如实标注 `mode=centroid`。
- 切换：真实回流 ≥ 8 条且**正负样本齐全**时，用 numpy 手写带类别权重的逻辑回归替代质心，`mode=logistic`，不确定性改用预测熵 H(p)。负样本只来自真实规则拒绝/人工驳回——**不会为凑数而编造标签**。
- 队列：按不确定性降序（模型最拿不准的排最前），替换原「按分数升序」。
- 学习曲线：每次真实训练记一个点（样本数, 留出准确率），来自 80/20 留出验证；样本不足时不训练、不画曲线。

**诚实性约束**：sklearn 未安装 → 纯 numpy 实现，无新依赖；样本只有单一类别时不训练分类器；所有指标来自真实回流数据。

**API**
| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/gov/al/status` | 飞轮状态 / 学习曲线 / 反馈统计 |
| POST | `/api/gov/al/train` | 用真实回流训练并重排队列 |
| GET | `/api/gov/al/uncertainty/<id>` | 单条不确定性/通过概率 |
| GET | `/api/gov/al/feedback` | 回流标注明细 |

**验证**：13 条真实回流（8 正 5 负）→ 自动切换 logistic v1，留出准确率 100%（真实计算）；纯正样本 10 条时保持 centroid 模式，不伪造模型。测试数据已清理。

---

## 11. 人工采集素材保留与补充入库（manual_intake.py）

历史人工采集数据（前 709 条，2024-12-15，SQN-0001 起；及全部 2,889 条）**完整保留、零改动**。
新增素材走治理流水线补充入库，而不是绕过审查直写正式区。

### 历史数据保护（三重幂等）
1. 原图相对路径 `pattern_source.original_path` 已存在 → 跳过
2. 内容 SHA-256 `pattern_source.original_checksum` 已存在 → 跳过
3. 已在采集区 `crawl_item`(source_id, url_hash) → 跳过
实测：扫描 `D:/新建文件夹/Pattern Library` 白族 840 张，全部识别为已入库跳过、零重复建。

### 素材形态与流程
```
<根目录>/<民族>/<图片文件>
<根目录>/<民族>/素材来源清单.tsv   列：序号 民族 关键词 图片文件名 图片URL 来源URL  (可选)
```
- 目录名识别民族，清单补充来源URL/关键词；无清单也能导入（来源留空 → 转人工核实）
- 送入采集区(status=parsed, intake=manual) → 规则+AI核验 → 人工终裁 → 归档入库
- 归档仍是 `MAX(id)+1` 只追加，`display=0` 软删除，历史 ID 不复用不位移

### 人工素材专用规则判据（rules.py 识别 intake=manual）
按计划书「人工兜底不可取消」，人工素材与爬虫素材判据分开：
- R3 地区缺失、R6 来源域名不匹配 → 只标记、转人工补录，不硬拒（人工素材本就没有精确产地、来源域名不受爬虫白名单约束）
- R1/R2/R5/R7 硬约束不变；limited 无授权凭据 → 转人工核授权（非直接拒）
- 不编造文化寓意/产地/权属，只从目录名与清单取真实字段

### CLI
```bash
python -m governance.collector.manual_intake --source "D:/新建文件夹/Pattern Library" --plan
python -m governance.collector.manual_intake --source "D:/新建文件夹/Pattern Library" --apply --ethnics 白族 瑶族 --limit 50 --operator 张三
python -m governance.collector.manual_intake --summary
```
### API（3 个）
| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/gov/intake/status` | 通道状态 |
| POST | `/api/gov/intake/scan` | 预演扫描（只读，看可导入/跳过多少） |
| POST | `/api/gov/intake/apply` | 送入采集区（幂等，已入库自动跳过） |

前端「采集任务」页新增「人工采集素材补充入库」区：填目录 → 预演 → 送入采集区 → 走核验/人工/归档。

**验证**：临时 3 张测试素材全链路跑通（3→采集区→3待人工→人工通过→归档3），库 2889→2892 只追加；测试数据已清理回 2889。

---

## 12. 统一图片素材索引（asset_registry.py）

把分散在多个目录的图片**统一登记到一张索引表、按民族归一分类**。
★ 文件留在原地：不搬动、不删除、不重复存二进制（沿用项目"大图不入库、只存路径"原则）。

### 覆盖范围与分类
| 来源组 | 数量 | 入库状态 | 民族归类 |
|---|---|---|---|
| pattern-library (assets+thumbs) | 4,360 | 已入库 | 按拼音目录归一（baizu→白族…） |
| batik-pattern (assets+kaili-research) | 75 | 未入库 | 按目录归一；调研图无民族信息→未分类 |
| cultural-product | 35 | 未入库 | 产品图无民族信息→如实归「未分类」，不臆造 |

民族归一词典 `ETHNIC_MAP` 同时支持中文名与拼音/英文目录键；未识别归「未分类」不丢失。

### 索引表字段
`rel_path`(唯一) / `url` / `ethnicity`(归一中文) / `ethnic_key` / `source_group` / `category_hint` /
`in_formal` / `pattern_id` / `checksum` / `bytes` / `kind`

### API（3 个）
| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/gov/assets/stats` | 按民族/来源组/状态/用途汇总 |
| GET | `/api/gov/assets/list` | 多条件筛选（ethnicity/source_group/in_formal/kind）+ 分页 |
| POST | `/api/gov/assets/rescan` | 重新扫描索引（幂等，同路径更新不重复建） |

前端「统一素材库」Tab：分类统计卡 + 民族/来源/状态筛选 + 图片墙（直连 `/database/...` 展示）。

### 验证
真实扫描 4,470 张全部登记；民族分布 瑶族1763/白族1680/苗族448/侗族218/壮族102/回族100/水族63/土家族31/布依族11/未分类54；4,360 已入库、110 未入库；三类来源图片 URL 均返回 200。

---

## 13. 采集数据脱敏（desensitize.py）

### 原则
- **入库前脱敏**：快照、`normalized_json`、人工修正值、管理员审计 detail 都先脱敏再落库。
- **不丢合规信号**：命中类型（手机号/身份证/邮箱/地址/联系人/QQ/微信/坐标/URL敏感参数）与盐化 SHA-256 指纹写回 `pii_types` / `pii_fingerprints`；R7 读该标记继续硬拒或转人工，避免“脱敏后漏判”。
- **只存指纹不存原文**：盐来自 `GOV_PII_SALT`，未配置时用 `governance/.pii_salt`（自动生成、已加入 `.gitignore`）。

### 覆盖位置
| 位置 | 处理 |
|---|---|
| `crawl_snapshot.raw_html` | 存脱敏后 HTML，`desensitized=1`；原文不落库 |
| `crawl_item.normalized_json` | 所有字符串字段脱敏；URL 的 token/key/phone 等参数替换 |
| `review.human_decide(corrected)` | 人工修正值先脱敏再写回 |
| 管理员审计 `admin_audit_log.detail` | 修改前后值、理由先脱敏 |
| R7 | 同时读正则与 `pii_types`，脱敏后仍触发 |

### 存量脱敏
管理员接口（需 `pattern.govern.desensitize`）：
```http
POST {管理端隐形前缀}/api/governance/desensitize/backfill
{"dry_run": true, "limit": 200}
```
- `dry_run=true` 只统计，不写库；确认后 `dry_run=false` 才更新。
- 只处理采集区快照与 `crawl_item.normalized_json`，不动正式区 `pattern` 的策展字段。
- 前端「概览看板」有「存量脱敏预演 / 确认执行脱敏」入口。

---

## 14. 自适应解析与采集韧性（parser.py / collector.py）

### 字段映射 v2（配置与代码分离）
```json
{
  "profile": "museum",
  "fields": {
    "name":  {"selector": "h1"},
    "image": {"selector": "meta[property='og:image']", "attr": "content"},
    "description": {"selector": "meta[name='description']", "attr": "content"}
  }
}
```
兼容旧版 `{"name":"h1","image":"img@src"}`。选择器支持 `tag` / `.class` / `#id` / `[attr=value]` / 后代选择器；只做字段映射，不执行脚本。

### 三层抽取
1. 显式选择器（置信度 0.95）
2. JSON-LD / OpenGraph / meta / title / h1（0.62–0.85）
3. 中文标签与首段正文启发式（民族/地区/工艺/寓意/特征，0.52–0.68）
4. 图片回退：`og:image` → `img[data-src]` → `img[src]`，统一转绝对 URL

`parser` 元数据会写回：
`engine / profile / field_confidence / missing / low_confidence / strategies / dynamic_shell / text_length / script_count`。
- 动态渲染页（短正文 + 多脚本）标记 `dynamic_shell=true`，强制人工核验。
- 民族/地区低置信度字段强制人工，不因“抽到字”就自动通过。
- 授权只认显式 meta/JSON-LD 作为 `license_type`；正文关键词只做 `license_evidence` 线索，不替代授权凭据。

### 采集韧性
- HTTP `Content-Type` → meta charset → `apparent_encoding` 三级编码识别。
- 仅对超时/5xx 做有限重试（默认共 3 次尝试）；403/429 不重试，直接进入熔断逻辑。
- 自适应限速只放大间隔（慢响应/429/5xx → 退避系数最高 3.0），**永不低于配置的 `interval_min`**。
- 示例源站由 `repo.init_schema()` 幂等自举（`demo_src`），sample 模式跳过 robots 网络请求，离线可演示。
- 管理员「采集与补充」页可直接维护源站：起始 URL、级别、授权、限速、日配额、`field_map_json`，并内置通用/博物馆/画廊/文章四种模板。

### 验证
- 构造 5 类页面：JSON-LD 博物馆页、OpenGraph 页、中文标签页、懒加载图片页、动态壳页；均能按预期抽取或标记低置信/动态页面。
- 样本采集 5 条：`normalized_json` 与快照均无 `13800138000` 原文，`pii_types` 保留手机号/身份证/联系人，R7 仍硬拒。
- 存量脱敏 dry-run/apply 均通过；正式区仍为 2,889 条，历史数据零改动。

---

## 15. 多源采集编排：分页 / 增量 / 断点续采（collector.py）

W2 采集阶段把「单源、单页、跑一次」补齐为可长期运营的采集编排，合规红线全部保留。

### 源站级配置（管理员后台「采集与补充」页可直接维护）

| 列 | 作用 | 示例 |
| --- | --- | --- |
| `list_urls_json` | 多个入口列表页（空则用 `base_url`） | `["https://x.org/list","https://x.org/list2"]` |
| `paging_json` | 分页策略 | `{"kind":"query","param":"page","start":1,"max_pages":20}` |
| `incremental_json` | 增量策略 | `{"mode":"skip_existing","since_param":"updated_after"}` |
| `cursor_json` | 源站水位（上次采集时间/页数/末条 URL） | 系统自动维护，用于 `since` 型增量与追溯 |

分页 `kind` 四种：
- `none`：只抓入口页；
- `query`：`?page=N`（自动摘掉同名旧参数，避免 `?page=1&page=2`）；
- `path`：`/page/N`；
- `next`：按 `next_selector`（如 `a.next`、`a[rel=next]`）链式发现下一页。
  该模式**不在没有真实分页规律的站点上凭空猜 URL**，只跟随页面给出的链接。

`max_pages` 上限 200（`MAX_PAGES_HARD_CAP`），单轮条数上限 500（`ITEM_HARD_CAP`），
防止配置写错把请求量放大。

### 增量策略
- `skip_existing`（默认）：已成功采过的 URL 直接跳过，**不发请求、不占配额**；
  失败条目仍会重试，避免一次偶发错误把页面永久拉黑。
- `recheck`：重取并比对内容 SHA-256，只有内容变化才升 `version`；
  内容未变只刷新 `collected_at` 并计入 `unchanged`，不产生冗余版本。

### 断点续采
- 每个 URL 处理完即把 `{plan, next_index, page, last_url, sample_file, max_pages}` 写入 `crawl_task.cursor_json`。
- 触发暂停的两种情形：全局/单站日配额用尽、连续 403/429 熔断。任务状态置 `paused`，**游标保留**。
- `POST /api/governance/collect/tasks/<id>/resume` 按游标原样继续，不重采已完成 URL；
  续采会新建任务（`resume_of` 指向原子任务），原子任务置 `resumed`，避免被反复续采。
- 续采会恢复原任务的 `sample_file`，**样本任务不会被误升级成真实抓取**。

### 多源批量编排
`collector.run_batch(codes, ...)`：顺序逐源执行（不并发压同一站点），单源失败/配额用尽/熔断
只跳过该源，其余照常；批次标识写入 `crawl_task.batch_group`，汇总 `sources_ok / sources_skipped`。

### 接口（均在管理端隐形前缀下，权限 `pattern.govern.collect`）
- `POST /collect`：单源采集，新增 `max_pages`、`incremental`；
- `POST /collect/batch`：`{source_codes, item_limit, max_pages, incremental, sample_file}`；
- `GET /collect/tasks`：任务列表 + 进度（回传 `percent/next_index/plan_total`，不回传游标全文）；
- `POST /collect/tasks/<id>/resume`：断点续采；
- `GET /collect/quota`：全局日配额、各源日配额与熔断/robots 状态、限速与超时参数。

### 修复的两个既有缺陷
1. `record_throttle()` 查 `status` 列却读 `fail_reason`，导致熔断阈值永远判不出来 → 已改为读 `fail_reason`。
2. 失败条目重试时重复 `INSERT` 撞 `UNIQUE(source_id,url_hash,version)` → 改为「已存在则更新原因」。
3. 单站配额 `int(x or 500)` 会把 `daily_quota=0`（显式停采）吞成 500 → 改为 `quota_limit()` 显式处理 0。

### 验证（全部通过）
- 分页：`query` 3 页含增量参数、`path` `/page/N`、`next` 链式 2 页、`max_pages` 覆盖且不重复 `page` 参数。
- 404 自然停止：query 分页抓到第 3 页 404 时结束本轮，`page_miss` 计入但不落失败条目。
- 断点续采：`next_index=1` 的任务续采后从第 2 条继续（`next_index=3`），已完成任务拒绝续采。
- 熔断：连续 3 次 403 → `disabled_reason=circuit:<时间>`、`enabled=0`、任务 `paused`。
- 脱敏不回归：批量/续采/live 三条路径下 `normalized_json` 与快照均无手机号原文，
  `pii_types` 仍回流 R7，快照 `desensitized=1`。
- 正式区仍为 **2,889 条**；迁移只新增列与索引，历史数据零改动。
- 自检脚本（本地模拟站点，不访问任何真实网站）：28 + 14 + 19 项断言全部通过。

---

## 16. 采集门面：把采集能力包装成一个入口（collector_api.py）

业务层（管理端 API、定时任务、将来的 CLI）**只依赖 `governance.collector.api`**，
不再直接调用 `collector.py` 的内部函数，更不自己写 HTTP 请求。

### 包装了什么

| 层 | 职责 | 外部可见性 |
| --- | --- | --- |
| `collector_api.CollectorAPI` | 唯一门面：预检、采集、批量、续采、任务、配额 | 对外公开 |
| `collector.py` | 传输与流水线：robots → 限速 → 熔断 → 配额 → 脱敏 → 解析 → 落库 | 内部实现 |
| `parser.py` | 结构抽取（显式选择器 / JSON-LD / OG / 中文标签） | 内部实现 |

门面只有 8 个方法：
`preflight` / `ensure_robots` / `collect` / `collect_batch` / `resume` /
`tasks` / `task` / `quotas`（另加 `sources`）。

### 四条不可绕过的设计约束

1. **出站请求只能走 transport**：默认内置 `fetch_html`（自带四级闸门）；
   可注入替换（自检/未来换库），但签名固定为 `(url, source)`，
   **调用方无法传自定义 headers / UA / Cookie**，从接口层面堵死"顺手绕过"。
2. **预检前置**：`preflight(code)` 不抛异常，返回 `ok + blockers + warnings`，
   把"能不能采、为什么不能采"一次说清；前端批量采集会先体检再发请求。
3. **返回值契约稳定**：除原有字段外统一挂 `summary`
   （`kind=single/batch`、`counts`、`progress`、`incremental`、`paging`、`status`）。
4. **脱敏不外泄**：返回值里的 `reason`/`skipped`/`last_url` 都过 `desensitize`，
   审计与前端都拿不到 PII 原文。

### 新增接口
- `GET /collect/preflight?source_code=`：体检（阻塞项/提示/配额/robots/分页/增量/水位）；
- `POST /collect/robots`：核查并留存 robots.txt（合规截图与举证材料），写审计。

### 术语与话术
对外统一称「合规采集器」，不叫"爬虫对抗"；403/429 的处理原则是**退避与停止**
（熔断 24h、不换 IP/UA），不是"伪装"。代码注释里出现的"不绕过/不伪装"是红线声明，保留。

### 五源接入实测（《附表1-选题与合规评估表》）
登记 5 个源站并逐个取 robots.txt，结果：

| 源站 | 级别 | robots.txt | 结论 |
| --- | --- | --- | --- |
| www.ihchina.cn（中国非物质文化遗产网） | L1 | HTTP 404 | 未找到，保守允许并留痕 |
| www.mct.gov.cn（文化和旅游部） | L1 | HTTP 404 | 同上 |
| whhly.guizhou.gov.cn（贵州省文旅厅） | L2 | HTTP 404 | 同上 |
| gz.people.com.cn（人民网贵州） | L4 | HTTP 404 | 同上 |
| www.gzmuseum.com（贵州省博物馆） | L2 | HTTP 404 | 同上 |

**核查中发现附表1 的两处问题**（建议在提交前修正）：
1. 表中 L2 省级写作 `whhlyt.guizhou.gov.cn`，**域名不解析**（多一个 `t`），
   官方域名为 `whhly.guizhou.gov.cn`；按原写法采集会直接失败，也拿不出 robots 截图。
2. 表中「robots.txt 核查情况」勾的是「☑ 允许」，但五个站实际都是 **404 未找到**。
   规范表述应为「□ 未找到」，并附 `curl -I` 或浏览器截图说明；
   同时要写清依据：无 robots.txt 时按「保守允许 + 合理使用 + 逐条核验授权」处理，
   不能表述成"站点允许抓取"。

源站表为此新增 `robots_status` 列，把「200 存在」与「404 未找到」分开留痕，
`/collect/quota` 会回传 `robots_status` / `robots_found`，后台可直接看到真实状态。

### 自检
`governance/checks/collect_facade.py`（20 项）：预检契约、禁用源站给阻塞项而非抛错、
transport 注入跑通完整链路（不联网）、门面采集仍强制脱敏、任务/续采契约、五源登记校验。

---

## 17. 智能化升级：合规更严谨、适配更灵活、改版能自察

这一轮针对的是三个具体痛点，不是"加功能"：
**robots 解析用错了库**、**分页/入口只能靠人工配置**、**站点改版后静默产出垃圾**。

### 17.1 robots：换掉 stdlib `robotparser`

Python 标准库的 `robotparser` 有三处不能满足合规要求：

| 问题 | 后果 | 现在 |
|---|---|---|
| 不认 `Crawl-delay` | 站点声明的间隔被忽略，等于超频抓取 | 解析并强制生效（只放大，不缩小） |
| 只做前缀匹配，不认 `*` / `$` | `Disallow: /*?page=` 这类规则被完全无视 | `_glob_to_regex` 支持通配与结尾锚 |
| 不做最长匹配、同长不判 Allow | `Allow: /blocked/open` 覆盖不了上级 `Disallow: /blocked` | 最长匹配 + 等长 Allow 优先（RFC 9309） |
| 只匹配 path | 带 token 的查询串规则失效 | 匹配 **path + query** |

`robots.py` 另外支持 `<sitemapindex>` 里的 `Sitemap:` 指令，作为入口发现的合规来源。
robots 快照缺失时会从 `crawl_source.robots_snapshot` **离线兜底解析**，
保证第二次采集仍有逐 URL 拦截（不依赖进程缓存是否还在）。

### 17.2 抓取前的 URL 守卫（`collector.url_guard`）

四类 URL 直接拒采，并写进 `crawl_item.fail_reason` 留痕：

| 拒绝原因 | 说明 |
|---|---|
| `scheme_*` | 非 http/https（`javascript:`、`file:`、`ftp:`） |
| `cross_host_*` | 主机不在源站范围内（`base_url` + `list_urls_json` 声明的域名） |
| `credentials_in_url` | URL 内嵌 `user:pass@host` |
| `credential_param` | 查询串含 `token/session/password/sign/...` —— 那不是公开内容 |

**跨站重定向**单独处理：允许 HTTP 跟随（否则拿不到真实页面），但落到别的域名就
`cross_host` 记失败、不采内容。原因是对方站点的 robots 与条款我们并未评估过。

> 踩过的坑（已修）：`_host_related` 原本用 `lstrip("www.")`，那是**按字符集剥离**，
> 会把 `w3.org` 削成 `3.org`、`wwf.com` 削成 `f.com`，两个不相干主机被判成同站。
> 已改为前缀判断；`localhost` 与 `127.0.0.1` 明确按**不同主机**处理（宁可少采，不可越界）。

### 17.3 分页：新增 `auto` 模式

`paging_json.kind` 现在支持 `none` / `query` / `path` / `next` / **`auto`**。

`auto` 不写选择器，靠 `discovery.next_page` 三级降级找下一页：
`rel=next`（0.95）→ 链接文字词表（含 中文「下一页/下页/后一页」及 `› » →`，0.8）→
页码递增（0.6）。`nofollow` 只降权不排除（它约束的是权重传递，不是抓取许可）。
找不到就按「翻完了」收尾，**不猜 URL**，所以不会制造 404 噪音（`page_miss` 为 0）。

采集结果多回一个 `next_discovery`，统计每种策略命中次数，便于判断站点给的是哪种信号。

### 17.4 入口发现：sitemap 与栏目聚类

`discovery.sitemap_candidates` 读 robots 的 `Sitemap:` 指令，退到 `/sitemap.xml`，
支持一层 `<sitemapindex>` 子图，上限可配（默认 200 条，防止巨型 sitemap 撑爆计划）。
`list_candidates` 从页面链接按路径前缀聚类，挑出「同一前缀下挂了多条子链接」的候选。

> **边界（重要）**：发现只产出候选，**不自动开抓、不自动写配置**。
> 采集范围必须由人确认后写进 `list_urls_json` —— 自动跟随发现结果是合规评审
> 第一个会问的问题，也会让采集范围失控。

sitemap 的取页同样过 url_guard / robots / 限速 / 跨站守卫：
不能因为"只是个 xml"就绕过约束。

### 17.5 预览取页：`_preview_page`（不落库、不占配额）

后台点「发现」时会真实取页，但**不写 `crawl_item`、不存快照、不占日配额**
（配额按 `crawl_item` 计数）。这样运维可以反复试，不会把当天配额刷没、也不污染条目统计。
闸门与正式采集完全一致：url_guard → robots → 限速 → 抓取。

### 17.6 站点改版感知（`health.py`）

改版是最危险的一类故障：**采集器不报错**，照样 200、照样入库，只是字段全空或错位。
等人工发现时已攒了几百条垃圾。`health.py` 从已落库的 `normalized_json` 里读
`parser.strategies` / `parser.dynamic_shell` 做只读统计，给出可执行的告警：

| 告警 | 判定 | 含义 |
|---|---|---|
| `selector_dead` | 配置了选择器、字段有内容但**不是**选择器取到的 | 该字段选择器已失效 |
| `adaptive_only` | 配置的选择器**一次都没命中** | 结构全变，只是自适应兜底掩盖了问题 |
| `field_missing` | 关键字段（name/ethnicity/region）缺失率 ≥25% / ≥50% | warn / critical |
| `parse_rate_low` | `parsed/(parsed+failed) < 60%` | 先看失败分布：改版 or 限流 |
| `dynamic_shell` | 动态壳页占比 ≥50% | 静态抓不到正文，转人工或谈授权 |
| `quality_drop` | 窗口对半，后半缺失数比前半多 ≥1 个/条 | 改版就发生在最近 |

**不自动改选择器**：选择器是人工确认过的契约，自动改写会造成「看着正常、字段全错」
的静默污染。系统只告诉你该去看哪一条快照。

### 17.7 新增接口（均在管理端隐形前缀下，权限 `pattern.govern.collect`）

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/collect/discover/sitemap?source_code=&max_urls=&max_index=` | sitemap 候选清单（含范围外 URL 单独列出） |
| GET | `/collect/discover/lists?source_code=&url=&limit=` | 栏目候选聚类（每条标注 `inScope`） |
| GET | `/collect/discover/next?source_code=&url=` | 预览 auto 分页这一页会往哪走 |
| GET | `/collect/health?source_code=&window=` | 单源健康度；不传 `source_code` 出全站概览 |

`source_code` 指向 `local://` 人工导入类源站时返回 **400 + 明确原因**，
而不是 500 —— 那类源站没有网页结构，本来就不该做在线发现。

### 17.8 自检

`governance/checks/collect_smart.py`（**44 项**）在本地模拟站点上覆盖：
robots RFC 9309 各条规则、URL 守卫五类拒绝、auto 分页三级策略与自然终止、
逐 URL robots 拦截（只留失败台账、不落正文/快照）、跨站重定向拒绝、
sitemap/栏目发现、三个发现接口（含范围外过滤、预览不落条目）、
改版感知六类告警与健康源站不误报。

**踩过的坑（已修）**：
- 跨站重定向返回的是 `200 + error`，而 `_ingest_one` 只认 `status==0 或 ≥400`，
  于是把空 HTML 当正常页解析出一个"空壳条目"。已加 `cross_host` 独立分支 +
  `result.get("error")` 兜底分支。
- 预览取页在 url_guard 拦下时返回的 dict 缺 `error` 键，调用方直接索引 → 500。已补齐字段。

合计自检：28（unit）+ 14（live）+ 22（api）+ 20（facade）+ 44（smart）
+ 39（pipeline_e2e）+ 23（pipeline_http）+ 21（ai_calibration）
+ 43（frontend_claims）= **251 项全部通过**，正式区仍 2,889 条。

### 17.9 后台 UI 接入（`governance.html` 采集页）

接口有了但界面没入口，等于只有 curl 能用。本轮把能力全部接到管理后台：

| 位置 | 新增/修正 | 解决什么 |
|---|---|---|
| 源站适配配置 · 分页方式 | 增加 `auto` 选项 | 之前下拉只有 none/query/path/next：**编辑一个 auto 源站时 `select.value='auto'` 赋不进去，静默变成空值，一保存就把分页配置写回 none**（真 bug） |
| 已配置源站 · 操作列 | 新增「robots」按钮 | `/collect/robots` 接口早就有，但界面只能通过「体检」间接看状态，不能主动核查留痕 |
| 站点智能发现（新卡片） | sitemap / 栏目 / 下一页 三个按钮 + 候选表格 | 候选只「填入入口列表」而不自动保存，人来点「保存源站」才生效 —— 守住「采集范围不被自动放大」的边界 |
| 改版感知（新卡片） | 全站概览 / 单源深查 + 字段空值率表 + 失败原因分布 + 建议 | 解析成功率低时，必须能一眼看到失败原因分布，否则「先看失败分布」的建议是空话 |

配套：`health.source_report()` 新增 `failReasons` 字段（按 `cross_host:` /
`url_guard:` 等前缀归一后统计 Top 5），失败原因分布才有数据可看。

切到采集页签时会自动跑一次全站健康度（`loadHealth()`），问题源站直接顶到眼前。

### 17.10 一键跑通：采集 → 核验 → 归档

`POST /collect/pipeline`（权限 `pattern.govern.collect`；`auto_archive=true` 另需
`pattern.govern.archive`，否则 **403**）把「采完忘了核验」「核验完忘了归档」收进一次调用。

```jsonc
// 请求
{ "source_code": "gsmz_gz", "item_limit": 20, "auto_archive": false }
// 响应
{ "sources": ["gsmz_gz"], "auto_archive": false,
  "stages": {
    "collect": { "kind": "single", "task_id": 12, "counts": {"fetched":5,"parsed":5,"failed":0},
                 "progress": {...}, "paused": false },
    "review":  { "total": 5, "auto_passed": 0, "manual_required": 2, "rule_rejected": 3,
                 "pass_rate": 0.0, "manual_rate": 40.0 },
    "archive": { "skipped": true, "pending": 0, "reason": "未开启自动归档；需人工确认后调用归档" } } }
```

四条边界（都是有意为之，改之前先读这段）：

1. **`auto_archive` 默认 `false`。**「AI 打分过线」只代表通过智能核验，不等于可以写进正式区
   （计划书 5.3）。默认停在「待归档」，由人确认。
2. **开自动归档要额外权限。** 不能因为给了采集权限就顺手把数据写进正式区 ——
   拿 `pattern.govern.collect` 调 `auto_archive:true` 会得到 403 + 明确原因。
3. **只核验本次任务的条目。** 按 `task_id` 过滤 `status='parsed'`，
   不会顺手把历史遗留的 `parsed` 记录一起处理掉（否则一次点击就把几百条老数据推给人工）。
4. **参数口径与 `/collect`、`/collect/batch` 完全一致**（含 `sample_file` 离线样本），
   前端才能拿同一套源站配置跑全链路。

`governance/checks/pipeline_http.py`（**23 项**）用临时库副本 + `test_client` 覆盖接口层：
三条账号路径（collect-only / biz_admin / auditor）的闸门、参数校验、返回结构契约、
「采集 5 条 → 人工通过 2 条 → 归档 2 条进正式区」的端到端、
重复跑不二次入库（幂等）、新记录 `display!=0` + 拼音 + 完整度 + 批次可回滚、
审计留痕（开自动归档时提级 `high`）。全程离线样本，不联网。

**界面**：采集页「一键跑通」卡片（源站 + 条数上限 + 「采完自动归档」勾选框）→
结果按三段渲染，`archive.skipped` 时显示「已停在待归档」并给出下一步建议；
无归档权限的账号勾选框直接禁用，不让它点出一个必然 403 的按钮。

### 17.11 首页对外数字与「授权」表述（2026-11-18 变更）

首屏三个数字原来硬编码（458 种 / 47 民族 / 34% 濒危），与库漂移了三轮且**互相矛盾**
（458 无任何来源；47 用全库口径；34% 疑似 227/661 的过期分母）。现改为库内实时计算：

| 位置 | 口径 | 值 |
|---|---|---|
| 首屏「收录」 | `pattern` 全库条数 | 2,889 |
| 首屏小字 | 其中 `display!=0` | 2,228 已开放浏览 |
| 首屏「覆盖民族」 | 全库去重 `ethnicity` | 47（小字：可见集 9） |
| 首屏「濒危率」 | `endangered=1 / 全库` | 7.9%（227 条） |
| 数据大屏「版权登记」 | `copywrite_status='completed'` | 3（原写 15，无依据） |

实现：`db/binding.build_stats()` 出 `meta.stats` → 前端 `applyPatternStats()` 写
`[data-stat]`（大数字）与 `[data-stat-text]`（文案里的数字），HTML 只留静态兜底值。
**为什么 stats 单独查 SQL**：strict 模式下 `records` 只有可见集，从它算会把 2889 算成 2228、
47 民族算成 9 —— 口径混用正是原来的病根。

**「独家授权」全部下线**（除商城套餐名）：库内 `copywrite_status` 2225 条 pending / 3 条 completed，
这是拿不出凭据的法律陈述。改为「可溯源 / 来源可溯 / 实地采集」，
依据是 `pattern_source` 2,180 条来源记录 + 全量 `source_hash`。
顺带修掉一处编造：「京族、花瑶、白裤瑶濒危率 100%」—— 库内 100% 濒危的是
赫哲族(12/12)、鄂伦春族(5/5)、畲族(5/5)、京族(3/3)，而花瑶/白裤瑶是瑶族支系、不是民族。

**守卫**：`checks/frontend_claims.py`（43 项）断言
① 每个 `data-stat` 键在 `build_stats()` 里真实存在（否则前端静默不生效、页面还是旧值）；
② 静态兜底值 = 库内真值；③ 过期数字与授权数据陈述不得回潮；④ 注入后的 meta 带 stats。

---

## 18. 索引展开：列表页 → 一批详情页（listfeed.py）

**解决什么问题**：`_ingest_one` 是「1 个 URL = 1 条记录」。官方站的真实结构却是
「1 个列表/索引页 → N 个详情页」。没有这一层，`list_urls_json` 只能手工贴详情 URL，
几百条就是上限 —— 这不是源站不够，是缺一层展开。

**做法**：站点差异全部塞进 `crawl_source.list_json`，代码只认两种形态。

```json
// json 索引：接口返回列表，id 拼详情地址（ihchina 就是这种）
{"kind": "json", "items_path": "list", "id_field": "id",
 "item_url": "https://www.ihchina.cn/project_details/{id}.html",
 "page_param": "p", "page_from": 1, "page_to": "auto", "max_items": 500}

// html 索引：静态列表页，按正则筛详情链接
{"kind": "html", "link_pattern": "info_24\\.aspx\\?itemid=\\d+",
 "page_url": "https://www.chinasilkmuseum.com/mzx/list_24.aspx?page={page}",
 "page_from": 1, "page_to": 5, "max_items": 200}
```

**几条不能改的口径**
- **索引页不产记录、不占配额**：配额只数 `crawl_item` 条数，索引请求不该挤掉真实条目；
  但它照样过 `url_guard` / robots / 单站限速，礼貌性约束一视同仁。
- **`page_to: "auto"`**：总页数只信第一页返回的 `total_pages`，读不到就只采当前页。
  凭空猜页码只会制造一串 404（`path` 分页早已按此原则实现，这里保持一致）。
- **展开结果进游标**：`plan` 里插入的是普通详情 URL，续采按 `next_index` 原样继续，
  不会重复展开；二次运行靠 `skip_existing` 跳过已采详情。
- **开启 list_json 后不走 `expand_pages`**：索引页自己翻页，详情地址不再做分页展开，
  否则会把索引页当成一条记录去解析。
- **详情 URL 仍逐条过守卫**：跨站/robots 不允许的条目直接丢弃并计数 `index_blocked`，
  不因为「来自索引」就免检。

**解析器的配套开关**（parser.py）：字段写 `false` = 整字段不参与自适应；
写 `{"selector": ..., "no_fallback": true}` = 抽到就用、抽不到就空。
用途很实际：ihchina 详情页上的图全是站徽与装饰图，让 `img:src` 回退只会把 logo 写进库；
正文抽不到时也不许落回 `meta description`（那是站点模板文案）。
两者分别记在 `parser.disabled_fields` / `parser.no_fallback_fields` 里，事后可查。

**自检**：`checks/collect_listfeed.py`（33 项，全离线假站点），覆盖
json/html 两种索引、去重、`max_items` 截断、坏响应不抛异常、`page_to=auto` 不造页码、
空值页不串字段、索引页不占配额、二次运行不重复入库。
