# 素染新章 · 民族纹样数字基因库

> 以数字基因守护民族纹样千年记忆 —— 贵州人文科技学院非遗数字化项目

一个面向豆染（非遗蜡染）纹样的数字化保护与活化平台：纹样建档与确权、AI 纹样生成、
纹样授权商城、3D 刻板工坊、传承课程与数据大屏。

---

## 快速开始

### 1. 环境要求

- Python 3.9+
- 现代浏览器（Chrome / Edge / Firefox，需支持 WebGL）

### 2. 安装依赖

```bash
pip install -r requirements.txt
```

### 3. 配置密钥

复制配置模板并填入真实密钥：

```bash
cp .env.example .env      # Windows: copy .env.example .env
```

编辑 `.env`，至少需要填写：

| 变量 | 用途 | 必填 |
|---|---|---|
| `ARK_API_KEY` | 火山方舟豆包生图（AI 工坊） | 是 |
| `DEEPSEEK_API_KEY` | DeepSeek 文本问答 | 建议 |

密钥获取地址：
- 火山方舟：<https://console.volcengine.com/ark>
- DeepSeek：<https://platform.deepseek.com>

> ⚠️ **安全提示**：`.env` 已被 `.gitignore` 忽略，**切勿提交**。仓库中只保留 `.env.example` 模板。

### 4. 启动

```bash
# 生产推荐（多人并发）
python wsgi.py                              # 内置 waitress，8 线程
waitress-serve --port=5000 --threads=8 wsgi:app
gunicorn -w 4 -b 0.0.0.0:5000 wsgi:app# Linux

# 本机开发（单进程多线程）
start_server.bat                # Windows
python server.py --local              # 仅监听 127.0.0.1
python server.py                       # 监听 0.0.0.0，局域网可访问
./start_server.sh                     # macOS / Linux
```

打开 <http://127.0.0.1:5000>

> 必须通过 http 服务访问。直接双击 `index.html` 会因 `file://` 协议无法调用后端接口。

> ⚠️ **不要用 `app.run()` 上生产**：Flask 内置开发服务器无进程守护、不抗高并发。
> 部署请用 `wsgi.py`（waitress）或 gunicorn。

---

## 多人并发与稳定性

### 已验证的并发能力

| 场景 | 实测结果 |
|---|---|
| 进程内并发（10 线程 × 5 轮） | 50 次建模零错误 |
| 真实 HTTP（Flask，10 线程 × 4 轮） | 40 次零错误，平均 339ms |
| 生产 waitress（12 线程 × 5 轮） | 60 次零错误 + 首页并发 + STL 导出全通过 |

### 防护措施

**参数边界（`validate_params`）** — 非法组合直接 422，绝不产出坏模型：

| 参数 | 允许范围 | 超限后果 |
|---|---|---|
| 成品尺寸 | 3~60 cm | 过大耗内存 |
| 板厚 | 2~100 mm | 过薄刻穿 |
| 网格分段 | 40~260 | 超高生成数十万面 |
| 留边比例 | 3%~45% | 过窄易崩边 |
| 刻纹深度 | ≤ 板厚×35% | 刻穿底面 |
| 刀头半径 | 0~50 mm | 与板面不匹配 |
| 板边倒角 | 0~20 mm | 吃掉整个板面 |
| 数值 | 有限（非 NaN/Inf） | 静默污染整片几何 |

**上传限制**：单图 ≤ **32MB**，超出返回 413；解码后最长边压到 1024px（JPEG 用 `draft` 快速缩放）。

> 32MB 这个数字来自实测：项目内 64 张真实纹样素材中有 6 张是 20~25MB 的
> 4080x3072 原图（`621.jpg` 24.7MB 等）。前端路径本身安全（`imageToCanvas`
> 已压到最长边 420px，到达后端通常 < 1MB），此上限是为接口被直连调用时兜底。

**异常处理**：所有异常统一转 JSON 返回（400/413/422/500），绝不把堆栈或内部路径泄露给前端。

**缓存**：参数指纹 + 图像 md5 → LRU 24 条，约 3 万面模型约 1.5MB/条，上限约 36MB。
字典读写由 `_CACHE_LOCK` 显式串行化（**只锁字典操作、不锁建几何**，否则高并发会被
串行化）；12 线程 × 3 轮并发写已压测验证。

### 部署前压测（本地自检工具，不随仓库分发）

> ℹ️ 本节涉及的 `auxiliary/scripts/*.py` 与 `governance/checks/*.py` 均为**开发过程脚本，只保留在作者本机**，
> 已从 GitHub 仓库及其全部历史中剔除。仓库中**不存在**这些文件；以下命令仅供本机复现，收到仓库后勿直接照跑。
> 站点本身的运行与自检入口（`board_engine.py`、`server.py` 等）不受影响，均随仓库提供。

**第一关（最重要）：真实纹样素材验证**

```bash
python auxiliary/scripts/verify_real.py        # 用项目内 64 张真实纹样图跑全链路
```

>⚠️ **任何涉及图像处理的改动，必须先跑这一关。**
> 其余测试全部基于合成图（二值、对称、无噪声、对比度 1.0），
> 而真实照片偏灰暗、有阴影与噪点、对比度约 0.85、部分是 20MB+ 原图。
> **合成图通过 ≠ 真实可用** —— 历史上 upload 上限拍脑袋定为 8MB，
> 就是因为只用合成图验证，直到跑真实素材才发现 64 张里有 6 张超限。

**其余关卡**

```bash
python board_engine.py              # 刻板引擎离线全量自检（254 项断言，含几何/导出/
                                    #  参数同步/缓存隔离/极端与恶意输入/逻辑对抗/并发）
python board_engine.py --live       # 追加真实 HTTP + waitress 生产模式并发压测（+19 项）
python auxiliary/scripts/verify_deploy.py     # 部署完整性
python auxiliary/scripts/verify_html_links.py # HTML 引用有效性 + 服务端可访问性
python auxiliary/scripts/verify_gene_bank.py  # 建库阶段数据模型 + 治理接口
```

> 刻板相关自检已全部并入 `board_engine.py` 的 `selftest()`（按项目约定：
> 同一能力域不拆成多个 `.py`，自检也不再单开 verify_*.py）。
> 原先的 `verify_board_backend` / `audit_params` / `audit_sync` / `audit_fault` /
> `audit_deep` / `stress_test` / `http_stress` / `prod_stress` 八个脚本
> 已合并为上述两条命令。

全部全绿才能上线。

---

## 项目结构

```
.
├── server.py                  # Flask 主服务（API + 静态资源）
├── wsgi.py                    # 生产 WSGI 入口（waitress / gunicorn）
├── watchdog.py                # 进程守护（崩溃拉起 / 6s 自愈），由 start_server.bat 调用
├── ai_studio.py               # AI 工坊「生图质量」模块：传统版样库 + 提示词工程 + 出图质检 + 离线自检
├── board_engine.py            # 3D 刻板引擎（工艺常量 + 几何建模 + 刻刀预设 + GLB/STL 导出
│                              #   + HTTP 接口 + 全量自检）；原先由 4 个模块 + 8 个自检脚本合并而来
├── pattern_search.py          # 双向量检索（文本 / 图像），numpy 与 FAISS 自适应
├── pattern_repair.py          # 修复链第 1 段：残片 → 母题判定 → 同母题变体（三档标定来自留一法）
├── culture_compliance.py      # 对外文案合规闸 G1-G7（G1-G4 block，G5-G7 只提示；不拦出图）
├── http_errors.py             # HTTP 错误响应契约单一来源（404/405 的 server 与 admin 共用判定）
├── requirements.txt           # Python 依赖
├── start_server.bat / .sh     # 本地启动（Windows 双击 / macOS·Linux 执行）
├── stop_server.bat            # 停止服务
├── .env.example               # 配置模板（复制为 .env 使用）
├── vercel.json                # Vercel 部署配置
├── index.html                 # ★ 部署版首页（INDEX_STYLE=deploy 时使用，勿删）
│
├── admin/                     # 管理员子系统（独立密钥 / JWT / RBAC / 审计，与 auth 完全隔离）
├── auth/                      # 普通用户鉴权（JWT + Refresh Token）
├── security/                  # 限流 / CSRF / 校验 / 签名 / 上传防护
├── governance/                # 非遗数据治理流水线（采集→合规→核验→归档→脱敏）
│   ├── collector/             # ★ 采集器子包：采集链路全部模块集中在此
│   │   ├── collector.py       # 采集编排（分页/增量/断点续采/配额/熔断）
│   │   ├── collector_api.py   # 采集门面（业务层唯一入口）
│   │   ├── parser.py          # 自适应解析 adaptive-v2（结构化→元信息→中文标签启发式）
│   │   ├── desensitize.py     # 入库前脱敏（盐化指纹，PII 原文不落库）
│   │   ├── robots.py          # RFC 9309 robots 判定（path+query）
│   │   ├── discovery.py       # 候选 URL 发现（只出候选，不自动开抓）
│   │   ├── health.py          # 改版感知（只告警，不改选择器）
│   │   ├── manual_intake.py   # 人工采集素材补采
│   │   ├── samples/           # 离线样本 JSON（自检用）
│   │   └── sources/           # 采集源配置样例（YAML）
│   ├── admin_api.py           # 治理后台接口（挂在管理端隐形路径下）
│   └── checks/                # 离线自检（本地模拟站点，不联网）
│
├── db/                        # 数据层
│   ├── srxz_search.db         # ★ 纹样库真源（2889 条 + 采集区三表 crawl_*）
│   ├── binding.py             # 首页数据注入（patternData）
│   ├── search.py              # 检索索引与向量
│   ├── gene_bank.py           # ★ 建库阶段：三维标注 / 结构单元 / 语义 / 知识图谱
│   ├── schema_gene_bank.sql   #   建库表结构（SQLite）
│   ├── schema_gene_bank_mysql.sql  # 建库表结构（MySQL 8）
│   ├── import_pattern_library.py  # 扩库导入（批次台账 / SHA-256 去重 / 序号只追加）
│   └── backups/               # 迁移前备份
│
├── deploy/                    # 部署脚本与 nginx / systemd 配置
│   └── sync_index.py          # 生成根目录部署版 index.html（路径加前缀）
│
├── auxiliary/                 # ★【仅本地】辅助代码区，不随仓库分发（见下方说明）
│   ├── scripts/               # 自检与诊断（原先散在根目录 scripts/）
│   │   ├── verify_real.py     #   真实素材全链路验证（64 张真实图）★ 第一关
│   │   ├── verify_deploy.py   #   部署完整性（命名/密钥/引用/路由/注入）
│   │   ├── verify_html_links.py     # HTML 引用有效性 + 服务端可访问性
│   │   ├── verify_carve_baseline.py # 刻板基线对照实验
│   │   ├── verify_retrieval_baseline.py # 检索基线对照实验
│   │   ├── verify_board_geometry.mjs    # 前端「本地回退」三维几何自检
│   │   ├── verify_gene_bank.py  # 建库阶段数据模型 + 治理接口自检（临时库副本）
│   │   └── diagnose_ai.py     #   AI 生图链路分层诊断
│   ├── tools/                 # 一次性离线工具（不进任何请求链路）
│   │   ├── ppt_from_pdf/      #   PPT 拆页与版面处理
│   │   └── rag_builder/       #   RAG 知识库构建（原挂在 public/ 下，可被公网下载源码）
│   ├── figures/               # 架构图/示意图生成器（PowerPoint 形状绘制）
│   └── archive/               # 归档区：历史孤立页面 / 旧打包，仅备回溯
│
├── frontend/public/
│   ├── pages/
│   │   ├── index.html         # 主站（单文件 SPA，本地开发用）
│   │   ├── governance.html    # 管理员治理后台（需隐形路径 + Gate Key + 账号）
│   │   ├── user-agreement.html
│   │   ├── js/
│   │   │   ├── print3d-studio.js      # 3D 刻板引擎（渲染 + 交互 + GLB 解析 + 接口寻址薄封装）
│   │   │   ├── chart.umd.min.js       # Chart.js 本地副本（原先走 jsDelivr CDN，部分网络被重置）
│   │   │   ├── three.module.js
│   │   │   └── OrbitControls.module.js
│   │   ├── pattern-img/       # 纹样实拍图（按民族拼音分目录）
│   │   ├── jpg/               # Logo 等素材
│   │   └── resource/          # 视频等媒体资源
│   │
│   ├── database/              # 素材数据库
│   │   ├── batik-pattern/     # 纹样图库（assets 按拼音分民族）
│   │   ├── cultural-product/  # 衍生产品
│   │   └── pattern-library/   # 外部接入纹样库（thumbs 为 WebP 缩略图，Git LFS）
│   │
│   ├── chroma_knowledge/      # 知识库（纹样 PDF / 视频）
│   │   ├── batik-pattern-library/   # 按纹样分类
│   │   ├── kaili-research/          # 凯里纹样调研
│   │   └── batik/                   # 工艺视频
│
├── doll_style/                # Q 版玩偶（doll）参数层，由 board_engine 按路径加载（原「第二模型」）
├── static/                    # 运行时目录（上传临时/预览/svg/glb），内容不入库
├── logs/                      # 运行日志（不入库）
├── docs/                      # 交付文档（不参与部署；设计/计划类文档仅本地保留）
│   └── 使用说明.md            #   接收方先读这一页
│
├── srxz.db                    # SQLite：用户 / 管理员 / 角色权限 / 审计（运行时生成）
└── db/srxz_search.db          # SQLite：纹样库 + 采集治理三区（★ 唯一真源，勿手改）
```

> **命名规范**：所有目录与文件名统一使用 ASCII（英文/拼音/数字/连字符），
> 确保在 Windows / macOS / Linux 及 GitHub 上均不会乱码或链接失效。
> 唯一的例外是交付文档（`docs/使用说明.md`、`deploy/部署说明.md`）与 PPT 备份，
> 它们不参与部署。（原先由 `auxiliary/scripts/verify_deploy.py` 的 `NON_RUNTIME_CN` 清单豁免，
> 该脚本现为本地工具，不随仓库分发。）
>
> ⚠️ **另有一条硬约束：不得使用 Windows 保留设备名**——`aux`、`con`、`prn`、`nul`、
> `com1`~`com9`、`lpt1`~`lpt9`（含带扩展名的 `aux.py` 之类）。这不是风格问题：
> 实测在 Git Bash 下 `mkdir aux` **能建成功**，但之后 `git status` 报
> `could not open directory 'aux/'`、`PowerShell` 与 Python 原生 API 都把它解析成
> AUX 字符设备（`os.path.exists('aux')` 返回 `False`，而 `os.path.exists('aux/scripts')`
> 返回 `True`），只有 MSYS 的 `ls` 看得见。本目录原名 `aux/` 已因此改为
> **`auxiliary/`**，不要再改回去。
>
> **`auxiliary/` 与 `governance/checks/` 现均为本地专属目录，不随仓库分发**——前者是开发辅助脚本，
> 后者守模块契约（改后端需同步改断言）。两者都不参与站点运行，本地保留供开发复现使用。

### HTML ↔ 后端对应关系（查关联先看这张表）

| HTML | 后端模块 | 接口前缀 | 说明 |
|---|---|---|---|
| `pages/index.html`（+ 根部署版 `index.html`，由 `deploy/sync_index.py` 生成） | `pattern_search.py` / `ai_studio.py` / `db/binding.py` | `/api/search/*` `/api/ai/*` | 主站单文件 SPA；数据两条通道：构建期注入 `patternData` + 运行期接口分页 |
| `pages/governance.html` | `governance/admin_api.py` / `pattern_repair.py` / `culture_compliance.py` | `/api/governance/*`（管理前缀下）/ **`/api/repair/*` `/api/compliance/*`（应用根）** | 管理面板走带 Gate/Bearer 的 `api()`；修复与合规是公开接口，必须走不带前缀的 `pub()`——混用即 404，有静态断言钉着 |
| `pages/user-agreement.html` | 无后端（纯静态） | — | 注册页勾选的《用户协议》 |
| `js/print3d-studio.js` + `three.module.js` + `OrbitControls.module.js` | `board_engine.py` | `/api/board/*` | 三维刻板；js 与 py 是两套实现（py 为真源，js 为本地回退），几何由 `verify_board_geometry.mjs` 守 |
| `js/chart.umd.min.js` | `governance/admin_api.py`（主动学习曲线） | `/api/governance/al/*` | 本地副本，原走 CDN 部分网络被重置 |
| `js/pattern-library.js` | `pattern_search.py` | `/api/search/*` | 首页交互层，`?v=20261107` 缓存戳 |

> 唯一没有 HTML 的后端模块：`watchdog.py`（独立守护进程，靠 6s 打 `/api/ai/health` 探活）与 `wsgi.py`（生产入口）。

### 管理员后台入口（固定值）

管理后台不在导航里直接暴露，需要三样东西同时正确才能登录：

| 要素 | 说明 |
|---|---|
| 管理入口路径 | 固定值，形如 `/_adm_srxz_xxxxxx`，由 `.env` 的 `ADMIN_PATH_PREFIX` 决定 |
| 二次密钥 Gate Key | 固定值，所有管理接口都要带 `X-Admin-Gate` 头 |
| 管理员账号 | 由 `python -m admin.cli init` / `create-admin` 创建 |
| 允许登录账号 | 可选单账号锁定，`.env` 的 `ADMIN_ALLOWED_USERS`（逗号分隔，留空=不限制） |

> **单账号锁定**：设了 `ADMIN_ALLOWED_USERS` 后，名单外的账号**即使密码正确**也返回
> 「账号或密码错误」，且响应耗时与真实校验对齐，不能被用来枚举账号。
> 与「库里只有一个账号」不同——这是**约束**，后来新增的账号同样进不来。
> 注意：自检脚本会自建测试账号，已在 `governance/checks/*.py` 里把测试账号并入白名单，
> 否则会被这条约束挡成 401。

```bash
python -m admin.cli show-entry     # 打印入口路径 + Gate Key（含明文，勿贴公开渠道）
```

- 值存在 `.env`（不入库），并同步到 `admin/.admin_path`、`admin/.admin_gate` 作为兜底；
  台账另存 `admin/admin-entry.csv`（**同样不入库**，已在 `.gitignore` 白名单外）。
- **改值后必须重启服务**，旧入口会立刻失效（返回 404，与「路径不存在」不可区分）。
- 缺 Gate 头或密钥错误时，接口一律返回 `{"code":404,"msg":"资源不存在"}` —— 这是
  `admin` 侧 `errorhandler(404)` 的**防路径枚举**设计，不是路由没挂载。
  判别方法：带上正确 Gate 后若变 401（缺管理员令牌），说明路由与网关都正常。
- 安全取向：本机/内网用「分组可读」的固定串便于反复输入；公网部署请换成
  `secrets.token_urlsafe(48)` 的高熵串（见 `.env.example` 的说明与失败锁定参数）。

### 素材访问路径

`server.py` 的静态根是 `frontend/public/pages/`，`database/` 与 `chroma_knowledge/`
位于其之外，已通过 URL 前缀映射，HTML 中可直接引用：

| URL 前缀 | 实际目录 |
|---|---|
| `/` 、`/pattern-img/`、`/js/`、`/jpg/`、`/resource/` | `frontend/public/pages/` |
| `/database/...` | `frontend/public/database/` |
| `/chroma_knowledge/...` | `frontend/public/chroma_knowledge/` |

纹样图按民族拼音分目录（如 `buyizu/1.jpg`）。`index.html` 内通过 `ETHNIC_DIR`
映射表 + `ethnicDir()` 把数据中的中文民族名转成目录名，改目录时只需维护该表。

> **`pattern-img/` 的实拍覆盖率是不完整的（已知）**：目录内现有 41 张实拍图，
> 而初版纹样库有 709 条记录、跨 9 个民族目录（2026-11-07 接入外部
> Pattern Library 后全库为 2,889 条，新素材使用独立的
> `/database/pattern-library/thumbs/` WebP，不依赖 `pattern-img/`）。
> 缺失的图片**不会显示为破图** ——
> 卡片上的 `<img onerror>` 会隐藏自己并激活同位置的 `<canvas>`，由
> `renderPatternCanvas()` 按「民族配色 + 纹样名」程序化绘出占位图，并挂上
> 「图待补」徽标。代价是浏览器仍会为缺失文件发出 404（控制台可见，属预期噪声）。

---

## 核心功能

| 模块 | 说明 |
|---|---|
| **纹样库** | 在原网站「纹样基因库」页面内升级的数据库驱动纹样档案，保留原页头与导航。支持组合筛选、拼音/首字母与多关键词检索、分面联动计数、命中高亮、排序分页、选样篮与并排对比、授权状态核验与授权咨询 |
| **扩库导入** | `db/import_pattern_library.py` 支持批次台账、内容级去重、序号只追加不位移、新民族目录自动拼音兜底；`--plan` 可先看计划再落库 |
| **AI 工坊** | 豆包 Seedream 文生图（2K）。用户只输一句话，**接口侧完成完整提示词工程 + 出图质检自动重试**；失败时降级本地纹样渲染 |
| **授权商城** | 单纹样 / 企业定制 / 年度订阅 / 数据 API 四档授权 |
| **3D 刻板** | 纹样图 → 高度场 → **一体式闭合刻板实体**（Python 后端建模）。阴刻工艺，导出 STL 可直接 3D 打印 |
| **传承课程** | 豆染技艺系统课程 |
| **数据大屏** | 纹样数字化进程与授权运营可视化 |
| **个人账户** | 订单、收藏、资料、头像、账号安全（登录态存localStorage） |

---

## 常见问题

**Q：AI 工坊提示"云端生图不可用"？**
A：先跑诊断脚本确认问题层级：

```bash
python auxiliary/scripts/diagnose_ai.py
```

若后端正常，说明是浏览器侧问题 —— 确认是用 `http://127.0.0.1:5000` 访问而非双击 HTML。
打开 F12 控制台查看 `[AI工坊]` 日志能看到具体原因。

**Q：控制台报 `Unexpected end of JSON input`？**
A：这不是"生成失败"，而是"通道没通"或"响应被截断"。最常见的成因是
**用 VS Code Live Server / 任意静态服务器打开了 index.html** ——
静态服务器只发文件、没有 `/api` 接口，接口请求一律 404。前端现在会自动
改连本机后端，并在报错里写出 HTTP 状态、响应类型与实收字节数。

**Q：用 VS Code Live Server 打开时页面能显示，但登录 / 生图 / 问答全失效？**
A：同上。Live Server（默认 5500 端口）只是静态文件服务器，所有 `/api/*`
调用都会打在它身上拿 404。两个选择：

- 直接用后端伺服页面：`start_server.bat` → 访问 `http://127.0.0.1:5000`（推荐）；
- 继续用 Live Server：**先把后端跑起来**（`start_server.bat`），页面加载时会
  自动探测 `http://127.0.0.1:5000` 并改连它（后端已开 CORS，跨源可用）。

> 前端所有接口调用统一走页面级 `apiUrl()`，基址由 `resolveApiBase()` 在页面加载时
> 探测一次（同源 → `127.0.0.1:5000` → `localhost:5000`），命中即缓存；
> 全部失败则保持同源行为，无副作用。控制台会打印
> `[接口] 后端已定位：…（页面本体在 …）` 便于确认。

**Q：AI 工坊提示"云端免费通道不可达"？**
A：pollinations.ai 的免费通道现已加付费墙（返回 402），基本不可用。它只是
最后一道兜底，正常路径应走本机豆包后端。前端确认该通道失效后不会再空等 90 秒。

**Q：生图报"模型尚未开通"？**
A：API Key 本身不自动开通模型，需去火山方舟控制台 →模型广场开通 Seedream 生图模型。

**Q：各民族的"传统版样"是从哪来的？为什么有些民族没有？**
A：全部来自项目自己的田野采集数据（`index.html` 内嵌的 `patternData`，
709 条真实纹样 / **47 个民族**），不是模型编造的。民族下拉框由
`GET /api/ai/patterns` 驱动，列表里的每个民族都至少有一件真实版样；
`prompt-options.patterns.byEthnic` 可查到各民族的确切条数。
若接口不可达，下拉框会退回静态的 13 个贵州优先民族，版样区提示"按民族风格锚点生成"。

**Q：输入很短的描述，怎么知道最后用的是哪件版样？**
A：预览区会明确写出：**「已确定版样：民族 · 版样名（分类·工艺）+ 产地」**；
若没匹配上，会写「未匹配到具体传统版样，已按 XX 的风格锚点生成」。
版样区（输入框下方）会实时高亮**自动匹配**到的那一枚，也可以手动点选任意一枚
（此时显示"已手动指定"）；切换民族会清空手动选择，回到自动匹配。
判定结果以**后端响应里的 `engine.pattern` 为准**，前端只负责展示。

**Q：3D 刻板页面一直提示"3D 引擎加载中"？**
A：说明 `js/print3d-studio.js` 模块加载失败（控制台会有明确报错）。
需支持 WebGL 的浏览器；若报 `Export 'xxx' is not defined in module`，属模块
顶层 `export` 引用了 IIFE 内部变量（链接期错误，整个模块会被丢弃），
按控制台提示修正导出写法即可。

**Q：某个页面顶部的主视觉背景图是一片纯色渐变？**
A：检查 `style` 属性里的 CSS 是不是写成了 `url(\'https://…\')` ——
**HTML 属性里不接受 JS 风格的反斜杠转义**，`\'` 会被当成 URL 的一部分，
浏览器于是去请求 `http://…/\'https://…\'/` 并 404，背景静默失效。
应当写 `url('https://…')` 或 `url(https://…)`。

**Q：数据大屏图表空白 / 控制台报 `Chart is not defined`？**
A：Chart.js 已从 jsdelivr CDN 改到本地 `pages/js/chart.umd.min.js`
（部分网络下 jsdelivr 会被重置）。若该文件缺失，页面不会崩，只在画布位置
提示"图表组件未加载"。

---

## 技术栈

- **后端**：Flask
- **前端**：原生 JS + Tailwind CSS（CDN）+ Chart.js（本地）+ Three.js（本地 ES Module）
  > 除 Tailwind / Font Awesome / Google Fonts 外一律本地化（不依赖 CDN）：
  > jsdelivr 在部分网络下会被重置，曾导致数据大屏 4 个图表 + 3D 刻板同时失效。
- **AI**：火山方舟豆包 Seedream（生图）、DeepSeek（文本 + 提示词语义增强）
- **3D**：Three.js + 位移浮雕 + 程序化木纹材质 + STL 导出

---

## AI 工坊：接口级提示词工程

**设计目标：用户只输一句朴素描述，生成质量由接口兜底。**

页面上的「输入描述」只承担创意输入，民族/配色/融合度三个控件只负责给维度；
真正决定出图质量的提示词拼装、约束与质检，全部在 `/api/generate-image` 内部完成，
前端不做任何提示词工程（这样做的好处是：规则集中一处、可测试、可被脚本与外部集成复用）。

```
用户一句描述 + 控件
        ↓
  边界归一化（白名单 / 防注入 / 截断）
        ↓
  ★ 版样匹配  ai_studio.match_pattern()
    简短描述 → 落到**一件真实存在的传统版样**（该民族的田野采集纹样）
        ↓
  结构化分层编译  ai_studio.compile_prompt()
    主体 → 版样锚点 → 民族锚点 → 工艺 → 配色 → 融合度 → 构图 → 画质 → 负面约束
        ↓（主体过简时可叠加 DeepSeek 语义增强，失败静默回退）
  Seedream 生图（多模型降级链）
        ↓
  出图质检  ai_studio.inspect_image()
        ↓ 不合格 → 强化提示词重试（默认 1 次）
  返回 图片 + 最终提示词 + 引擎元信息 + 质检报告
```

### 传统版样库：各民族的相应传统纹样

「像哪个民族」曾经只靠一句泛泛的母题词（`butterfly-mother totem, ...`），
模型收到的是**风格提示**，不是**具体纹样**。现在这条链路补上了一层：
用户的简短描述会被匹配到**一件真实存在、有出处可查的传统版样**。

* **唯一数据源**：项目自己的田野采集数据 —— `frontend/public/pages/index.html` 里内嵌的
  `const patternData = [...]`，**709 条纹样 / 47 个民族**，每条含
  `name 名称 / category 分类 / ethnicity 民族 / craft 工艺 / features 特征标签 /
  description 构图描述 / meaning 寓意 / region 产地`。
  后端只读这一份源文件（按 mtime+size 缓存），**不复制成字面量** —— 否则前端补一条、
  后端不知道，两份数据必然漂移。
* **匹配算法**（`match_pattern()`，全在 `ai_studio.py` 内，前端不做任何匹配）：

  | 信号 | 权重 | 说明 |
  |---|---|---|
  | 名称命中 | +4.0 / 词 | 用户描述的中文 2-gram 出现在版样名里 |
  | 特征命中 | +4.0 / 词 | 出现在 `features` 标签里（如「蝴蝶元素」） |
  | 构图提及 | +1.0 / 词 | 出现在 `description` 里 |
  | 用户点名版样 | +8.0 | 描述里直接写了版样名 |
  | 分类同义词 | +3.0 | 「菱形」→ 几何纹 这类跨词表映射 |
  | 工艺命中 | +2.0 | 描述里提到蜡染/刺绣等 |
  | 资料完整度 | ≤ +1.0 | 描述越充分越值得当参照 |

  民族是**硬过滤**：选了布依族就只在布依族的 20 件里选；选「不限」则全库检索。
  低于 `min_score=4.0` 一律返回空 —— **宁可没匹配上，也不硬塞一件不相干的版样**。
  含虚词的 2-gram（「纹的」「上的」）会被丢弃，避免在所有版样上等分加噪声。

* **注入提示词的形态**（`pattern_anchor_block()`）：
  `field-recorded heritage pattern plate "<名称>" (<分类>, <工艺>), composition: <描述首句>, key elements: <视觉标签>`
  * **寓意（`meaning`）不进提示词** —— 它是文化解读，画不出来，写了只会稀释画面权重；
    `features` 里的文化类标签（祖先崇拜/竹王传说/稻耕文化…）同理被剔除。
  * **占位文案被清洗**：源数据里有 36 条 `description/meaning` 是「（待补：…）」，
    加载时统一抹成空串，否则会被当成「构图描述」写进提示词。
  * 版样锚点与主体、民族锚点、构图、负面约束同列 **永不裁剪** 的块。
* **降级不阻塞**：版样库读不到、匹配不上、指定的版样不存在 —— 都只是少一层锚点，
  自动退回该民族的风格锚点，并在 `engine.warnings` / `pattern: null` 里**如实告知**。
* **接口只回项目内相对路径**：`stats.source` 形如 `frontend/public/pages/index.html`，
  不回部署机的绝对路径（`D:\webui\...`）—— 该字段会随响应发给客户端，
  暴露目录结构对调用方毫无价值。跨盘/项目外路径会自动退化为文件名。
* **冷启动并发安全**：页面加载会同时打 health / prompt-options / patterns 三个接口，
  三者都会触发版样库首次加载（要解析 431KB 的那一行）。加载走 `_PATTERN_LOCK`
  + 双重检查，实测 8 线程并发只解析 1 次。
* **非精修民族的风格锚点由真实数据推导**：`ETHNIC_KB` 只有 13 个精修民族，
  其余 34 个的 `style/motifs/craft` 由 `ethnic_profile()` 从该民族版样的
  高频 `features` 与主导 `craft` 推导（标记 `_derived: true`），
  **不凭空编造**「藏族的风格是……」。

### 提示词的九个层

| 层 | 作用 | 说明 |
|---|---|---|
| 主体 subject | 保留用户原创意图 | 原句置顶；启用增强时叠加英文/中文扩写与关键词 |
| ★ 版样锚点 pattern | 锁死「像**哪一件真实版样**」 | 匹配到的传统版样的名称 / 分类 / 工艺 / 构图 / 视觉元素；未命中则无此层 |
| 民族锚点 ethnic | 锁死「像哪个民族」 | 版样库里的 **47 个民族**（13 个精修 + 34 个数据推导）+ 通用 |
| 工艺 craft | 锁死「像非遗工艺」 | 防染冰裂、植物靛蓝、手织布纹、手工边缘不齐 |
| 配色 palette | 由颜色控件映射 | hex / 中文色名 / 自由色名三态；白名单外 hex 也带兜底描述 |
| 融合度 fusion | 滑块 0~100 | ≥80 传统工艺术语；40~79 平衡；<40 现代极简 |
| 构图 composition | 三种构图模板 | `pattern` 平铺装饰纹样 / `product` 产品平铺 / `scene` 室内空间 |
| 画质 technical | 印刷可用性 | 线条锐利、对比充足、绣花级清晰度、可印染 |
| 负面 negative | 媒介锁 + 排除项 | 纹样模式锁「二维装饰插画、非照片、非 3D」；场景/产品模式锁「非卡通」 |

> **负面约束只能写进自然语言 prompt**：Seedream 的 `/images/generations` 可传参数仅
> `prompt / image / size / watermark / response_format / sequential_image_generation /
> output_format / background / tools / optimize_prompt_options`，**没有 `negative_prompt`**。
>
> 由此派生三条必须遵守的写法（均为实测教训）：
>
> 1. **绝不点名「可以被画出来的物体」**。自然语言的 `no/avoid` 会被模型当成内容线索：
>    实测写入 `avoid photograph of silver jewelry, metallic 3D render` 后，画面正中直接
>    长出一顶写实的 3D 银色牛角冠。负面只描述**媒介与风格**，不描述**物体**。
> 2. **媒介锁按模式分化**。纹样要「非照片」，场景/产品要「非卡通」；一条通用负面
>    写在 `scene` 模式下会直接和 `photorealistic interior photography` 打架。
> 3. **不写 `no watermark`**。接口侧 `watermark=true` 会按《人工智能生成合成内容标识办法》
>    叠加平台水印，提示词里禁水印既与平台标识要求冲突，又白占额度。

### 三条质量保障机制

1. **风格锁 + 媒介锁**：无论用户怎么写，最终提示词一定带「二维装饰性平铺纹样 /
   印刷可用 / 非照片 / 非 3D 渲染」等约束，避免模型把纹样画成照片、场景或带字海报。
2. **出图质检 + 自动重试**：对返回图做客观体检（分辨率、灰度标准差、Laplacian
   清晰度、主色占比、灰度熵），不合格则追加「增强清晰度/对比度」后缀重新出图。
   重试后仍不合格时**仍交付图片**（好过报错），但在响应里如实标注 `quality.passed=false`
   与具体原因，前端提示用户。
3. **冲突与降级都不阻塞出图**：增强服务超时/异常、字段非法、描述过长、空描述
   —— 全部走确定性回退，最差也能产出一条结构完整的提示词。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/generate-image` | 生图主接口：描述 + 控件 → 图片 + 提示词 + 质检报告 |
| POST | `/api/ai/prompt-preview` | **只编译不出图**，用于调试提示词质量、前端即时预览（不消耗额度） |
| GET | `/api/ai/prompt-options` | 引擎能力清单：可选民族（47）/配色/模式/字段说明/质检阈值/版样库概况 |
| GET | `/api/ai/patterns` | **传统版样库**：按民族取真实纹样清单；带 `q` 时顺带返回自动匹配结果 |
| GET | `/api/ai/health` | **后端探活 + 超时口径上报**：前端生图前先打它，确认当前地址确实是本项目后端 |

`GET /api/ai/patterns` 参数与响应：

| 参数 | 默认 | 说明 |
|---|---|---|
| `ethnic` | 空 | 民族名；为空或不在库中时，检索范围为**全库**（47 个民族 / 709 条） |
| `q` | 空 | 描述关键词，用于过滤清单，并触发自动匹配 |
| `limit` | 0（全部） | 返回条数；`>0` 时被夹到 `PATTERN_PAGE_MAX = 200`，`<=0` 表示不限 |

```jsonc
{
  "code": 200,
  "data": {
    "ethnic": "侗族", "keyword": "太阳纹", "count": 6, "total": 32,
    "patterns": [{ "name": "太阳花纹（侗族）", "category": "自然纹", "craft": "织锦",
                   "ethnicity": "侗族", "region": "...", "features": ["八角放射"],
                   "composition": "八角星形或放射状圆形纹样..." }],
    "matched": { "name": "太阳花纹（侗族）", "score": 8.17, ... },   // 自动匹配结果，无则 null
    "stats": { "loaded": true, "count": 709, "ethnicCount": 47,
               "source": "frontend/public/pages/index.html", "error": "" }
  }
}
```

请求体（JSON，全部可选，仅 `prompt` 必填）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `prompt` | 必填 | 用户描述，一句朴素创意即可 |
| `ethnic` | 通用 | 参考民族，版样库内的 47 个民族均可用；白名单外回退「通用」 |
| `pattern` | 空 | **可选**：指定版样名（前端点选版样时传）。不传则按 `prompt` 自动匹配 |
| `color` | `#1B2A4A` | 颜色偏好，支持 hex / 中文色名 / 自由色名 |
| `strength` | 70 | 传统融合度 0~100，越界自动夹取 |
| `mode` | auto | `pattern` / `product` / `scene` / `auto`（auto 按关键词识别） |
| `enhance` | true | 是否允许 DeepSeek 语义增强；描述已足够具体时自动跳过 |
| `raw` | false | true 时跳过结构化拼装、仅做安全清洗后原样使用 `prompt` |
| `size` | 2K | `1K` / `2K` / `4K`，非法值回退默认 |

响应：

```jsonc
{
  "code": 200,
  "data": {
    "b64": "...",              // 图片 base64
    "mime": "image/jpeg",
    "size": "2K",
    "prompt": "...",           // 最终真正送给模型的提示词（前端展示这一条）
    "engine": { "mode": "pattern", "ethnic": "苗族", "color": "靛蓝",
                "strength": 70, "enhanced": true, "attempts": 1,
                "model": "...", "finalPrompt": "...", "warnings": [],
                "pattern": { "name": "蝶护花菱", "category": "动物纹",
                             "craft": "蜡染", "ethnicity": "布依族",
                             "region": "...", "score": 8.4 } },  // null = 未匹配到具体版样
    "quality": { "passed": true, "issues": [], "metrics": { ... } }
  }
}
```

HTTP 语义：`400` 空描述 / 非法 JSON / 命中安全红线 / 触发内容审核；
`500` 模型未开通（带开通指引）或生图服务不可用。

### 可调参数

| 变量 | 默认 | 说明 |
|---|---|---|
| `PROMPT_LLM_ENHANCE` | 1 | 是否允许 DeepSeek 语义增强（0 则纯规则模板） |
| `PROMPT_LLM_TIMEOUT` | 8 | 增强调用超时（秒），超时自动回退规则模板 |
| `PROMPT_MAX_CHARS` | 1600 | 最终提示词长度上限。超长时**只裁**关键词/画质/工艺/融合度/配色等可选项，主体、**版样锚点**、民族锚点、构图、负面约束永不裁剪 |
| `PROMPT_ENHANCE_MAX_LEN` | 40 | 主体**加权信息量**低于此值才触发增强（CJK 字按 2 计） |
| `IMAGE_QUALITY_RETRY` | 1 | 质检不合格时的追加重试次数（0 = 只质检不重试） |
| `IMAGE_QUALITY_MIN_SIDE` | 512 | 最短边下限（px） |
| `IMAGE_QUALITY_MIN_STD` | 6.0 | 灰度标准差下限（纯色判定） |
| `IMAGE_QUALITY_MIN_LAP` | 12.0 | Laplacian 方差下限（清晰度判定） |
| `IMAGE_QUALITY_MIN_CONTENT` | 0.03 | 非主色像素占比下限 |
| `IMAGE_QUALITY_MIN_ENTROPY` | 2.0 | 灰度熵下限 |
| `SEEDREAM_TIMEOUT` | 90 | 单次生图 POST 超时（秒） |
| `IMAGE_DOWNLOAD_TIMEOUT` | 60 | 出图 URL 下载超时（秒） |
| `CHANNEL_TIMEOUT` | 自动 | 生产 WSGI 连接通道超时（秒）。不配则自动取「最坏耗时 + 60s」，**必须大于最坏业务耗时** |

### 超时口径：为什么必须由后端说了算

生图是「慢请求」：一次完整链路最坏要
`语义增强 8s + 尝试次数 × (生图 90s + 下载 60s) = 308s`。前端 fetch 超时、
生产 WSGI 的 `channel_timeout` 只要有一个小于它，就会在自己人这一侧把响应掐断 ——
而浏览器此时的报错是

```
Failed to execute 'json' on 'Response': Unexpected end of JSON input
```

这句话不含任何病因信息，是本次事故里最难排查的一环。因此：

1. 三个超时值集中在 `server.py`，由 `worst_case_seconds()` 汇总，`/api/ai/health` 如实上报；
2. 前端**不写死**魔法数字：生图前先打 `/api/ai/health`，拿到 `worstCaseSeconds`
   后把本地超时上调到「最坏耗时 + 30s」（只增不减）；
3. `wsgi.py` 的 `channel_timeout` 也不再写死，直接取 `recommended_channel_timeout()`。

`waitress` 的 `channel_timeout` 语义是「**inactive** 连接的最长保留秒数」，而 inactive
的定义是「既没从客户端收到数据、也没向客户端发出数据」—— 后端等方舟出图的这段时间
正好符合，所以它必须大于业务耗时。

### 排障：`Unexpected end of JSON input`

先跑诊断脚本，它会按「依赖配置 → 超时口径 → 前端脚本语法 → 路由契约 → 离线接口
→ 端口归属」逐层给证据：

```bash
python auxiliary/scripts/diagnose_ai.py          # 离线，不消耗生图额度
python auxiliary/scripts/diagnose_ai.py --live   # 追加一次真实出图（消耗 1 次额度）
```

成因与对应处理：

| 现象 | 成因 | 处理 |
|---|---|---|
| 页面能开，但 `/api/ai/health` 报 404 | **页面由静态服务器伺服**（VS Code Live Server 5500、`python -m http.server`、IDE 预览等），它没有接口 | 前端已自动改连 `127.0.0.1:5000`；只要后端在跑就能直接用。根治则改用 `http://127.0.0.1:5000` |
| `/api/ai/health` 正常，但生成到一半报错 | 服务端通道超时小于业务耗时 | 已自动对齐；手动设 `CHANNEL_TIMEOUT` 时务必 > 最坏耗时 |
| 三个候选地址全部连不上 | 后端未启动或端口被占用 | 启动 `start_server.bat`，或用 `.env` 的 `PORT` 换端口 |
| 提示词被裁剪 / 增强失效 | 提示词超过 `PROMPT_MAX_CHARS` | 属既定降级，引擎会在 `engine.warnings` 里如实说明 |

排查时打开 F12 → Network，点开出错的请求，**响应内容比状态码更重要**。
另外 `/api/*` 下的 404 / 405 已统一返回 JSON（而不是 Flask 默认的 HTML 页或空响应体），
地址写错时能一眼看出来；前端控制台还会打印后端解析结果与超时口径。

自检（不触网、不消耗生图额度）：

```bash
python ai_studio.py
```

覆盖 60 项断言：引擎边界归一化、意图识别、增强与回退两条路径、跨块去重、
长度收敛、质检判定，以及接口的四类出口（成功/重试/审核拦截/未开通）。

---

## 3D 刻板架构

**重计算在后端，渲染与交互在前端。** 拖动参数不再阻塞主线程。

```
用户选纹样 / 调参数
      ↓
POST /api/carve/board← Python(numpy) 重采样→建网格→导出 glTF
      ↓ X-Build-Ms 响应头告知构建耗时
前端 parseGLB() 解析二进制 → Three.js 渲染（旋转/缩放/俯视刻纹/全屏）
      ↓
POST /api/carve/stl        ← 同一份几何导出二进制 STL（cm→mm）
```

**模块边界**：后端实现全部集中在 `board_engine.py`（工艺常量 → 参数校验 → 几何建模 →
刻刀预设 → GLB/STL 导出 → HTTP 接口 → 全量自检），`server.py` 只做一行编排
（`import board_engine; board_engine.register(app)`）。

前端 `js/print3d-studio.js` 负责渲染与交互。它是 ES Module，页面上那几个接口寻址
helper（`apiUrl` / `resolveApiBase` / `readJsonResponse`）是 `index.html` 经典脚本的顶层
函数声明、挂在全局，模块里可直接复用；模块内只做「有则复用、无则退回同源」的薄封装
（`api()` / `resolveApi()` / `httpError()`），**不另写一套寻址逻辑**。
⚠️ 写死 `fetch('/api/carve/...')` 会让整个 3D 刻板模块在静态服务器伺服下（Live Server 等）
全部打偏到静态服务器上拿 404 —— `auxiliary/scripts/diagnose_ai.py` 现在会连 `js/*.js` 一起检查这一点，
并且会**正向断言 `api()` 确实被调用**（防止「定义了薄封装却没接上」的假绿）。

**前端与后端的图像/参数契约**（三处曾经不一致，已修）：

- **上传分辨率对齐后端上限**。后端 `image_to_height(max_side=1024)` 收到更大的图也只会
  缩到 1024。前端现统一传 `UPLOAD_MAX_SIDE = 1024` 归一后的 PNG（复用 `imageToCanvas()`），
  不再把原图（实测 3466×3466）整幅编码上传 —— 后者编码要 168ms / 5.1MB，且后端收到 **PNG**
  时用不上 `im.draft()` 的 JPEG 快速缩放，得先把整幅解码进内存再缩。归一回测：面数 / 顶点数 /
  STL 字节数完全一致，体积偏差 0.08%、表面积 0.36%（`X-Max-Carve` 反升 11%，因为少经一次
  有损重采样，峰值保留更忠实）。
- **建模与导出必须同一套字段**。`exportSTL()` 的 FormData 曾漏传 `presetKey`，而后端在
  `presetKey` 缺省时**不应用任何刻刀预设** —— 于是屏幕上是用当前刀法算的那块，导出的却是
  默认刀法那块（实测 `X-Max-Carve` 0.2644(chisel) vs 0.1946(无预设)，刻纹深度差 36%），
  3D 打印出来与预览不符。
- **重建请求要防竞态**。换刀 / 拖滑杆会连续触发重建，而后端耗时随参数波动（未命中缓存时
  要重采样 + 建网格），先发的慢请求完全可能后返回。`_rebuildRemote()` 现在每次领一个自增
  序号，过期响应连同它的报错与 loading 收尾一起丢弃，避免「换刀后闪回上一把刀」。
- **自定义响应头必须进 `Access-Control-Expose-Headers`**。页面挂静态服务器时请求是跨源的，
  浏览器只放行 CORS 安全清单内的响应头；`X-Face-Count` 这类自定义头若不显式列名，前端
  `headers.get()` 拿到的是 **null**（同源访问却一切正常，所以只在用户的真实环境里暴露）。
  实测后果：标题栏显示「**0 三角面**」而不是「56,430 三角面 · 缓存命中」，导出提示也丢了
  「闭合流形」。名单的权威来源是 `board_engine.EXPOSE_HEADERS`，`server.py` 取用后交给
  `flask_cors`；自检里有一条防漂移断言（发出的头必须都在名单里）和一条跨源可达性断言。

### 刻板几何构成（单一闭合流形）

1. **顶面** boardW×boardD，纹样处向下凹陷 `-depth × h`
2. **侧壁** 顶面边界环 → 底面（四周留边，smoothstep 衰减到 0 保证无缝）
3. **底面** 扇形三角化（中心点 + 下缘环）

关键约束：侧壁上缘与底面**复用相邻区域的边界顶点**。若新建同位置顶点，
索引不同即拓扑断开 → STL 切片出现开放边、模型不可打印。

### 工艺真实感（区别于简单的方槽浮雕）

| 特征 | 说明 |
|---|---|
| **刀具体成形** | 槽底按刀尖半径作圆弧过渡；窄花纹自动变浅（刀头开不进窄缝），宽花纹才刻得深 |
| **板边倒角** | 板缘倒角下沉，防搬运崩边、便于脱模 |
| **槽壁收斜** | 按允许倾角做斜率限制（`slope_limit_depth`），杜绝近垂直壁，利于 FDM 免支撑 |

### 制造可行性校验（`validate_params`）

不可制造的参数组合直接返回 **HTTP 422** 并给出具体原因，
而不是产出一个"看似成功实则刻不出/切不断"的模型：

- 刻纹深度 > 板厚 × 35%（刻穿底面）
- 板边留边 < 3%（易崩边）
- 网格分段 < 40（细节失真）

响应头附加工指标：`X-Max-Carve` / `X-Remaining-Wall` / `X-Max-Tilt` / `X-Needs-Support`。

### 刻刀预设（不满意就换一把刀重刻）

用户对生成结果不满意时，无需从零调参 —— 提供 6 种真实刀法直接换刀重刻，
**保留纹样与当前参数，只改刀法特性**：

| 刻刀 | 刀头半径 | 槽壁倾角 | 深度系数 | 适合 |
|---|---|---|---|---|
| 平口刀 | 6.0 mm | 55° | ×1.00 | 通用 / 粗犷纹样 |
| 圆口刀 | 10.0 mm | 50° | ×0.95 | 花卉 / 团花 |
| 三角刀 | 3.5 mm | 45° | ×1.15 | 几何 / 锯齿纹 |
| 錾刀 | 2.5 mm | 60° | ×1.25 | 细密 / 冰裂纹 |
| 大扁刀 | 18.0 mm | 45° | ×0.70 | 大面积色块 |
| 錾空刀 | 1.2 mm | 65° | ×1.35 | 细节勾线 |

接口：`GET /api/carve/presets`；建模时传 `presetKey`。
未知预设静默回退默认刀，不报错。

### 撤销 / 重做

工具栏提供撤回与重做按钮，容量 20 步。

实现要点：记录的是**几何来源快照**（参数 + 刻刀），撤回时重新向后端请求，
而非缓存几何体 —— 这样跨会话可靠、内存占用恒定。
换纹样 / 上传新图 / `clear()` 都会重置历史栈。

### 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/carve/board` | 纹样图 + 参数 → glTF 2.0 二进制 |
| POST | `/api/carve/stl` | 同参数 → 二进制 STL（3D 打印） |
| GET | `/api/carve/presets` | 刻刀预设列表 |
| GET | `/api/carve/health` | 健康检查 + 缓存统计 + 限流信息 |

请求参数（multipart form）：

| 字段 | 默认 | 说明 |
|---|---|---|
| `image` | 必填 | 纹样图文件 |
| `tolerance` | 2 | 简化度 0~4，决定网格分段 220~105 |
| `depth` | 2.5 | 刻纹深度 mm（上限 6.3） |
| `layers` | 3 | 刻纹层次 1~5 |
| `boardW` / `boardD` | 15 | 成品尺寸 cm |
| `toolRadius` | 0.8 | 刻刀刀头半径 cm（越大细纹越浅） |
| `bevel` | 1.2 | 板边倒角 mm |
| `presetKey` | — | 刻刀预设（flat/round/vee/chisel/gouge/needle），传入后覆盖 toolRadius 等 |

> ⚠️ **`/board` 与 `/stl` 必须传同一套字段**。`/api/carve/stl` 曾漏传 `presetKey`，而后端在
> `presetKey` 缺省时**不应用任何刻刀预设** —— 屏幕上是用当前刀法算的那块，导出的却是默认
> 刀法那块（实测 `X-Max-Carve` 0.2644 vs 0.1946，刻纹深度差 36%）。改任一侧都要两边对齐。

响应头（自定义 `X-*`，前端读取，**必须列入 `Access-Control-Expose-Headers`**，名单见
`board_engine.EXPOSE_HEADERS`）：

| 响应头 | 前端用途 |
|---|---|
| `X-Face-Count` / `X-Vert-Count` | 标题栏面数 |
| `X-Build-Ms` / `X-Cache` | 标题栏「31ms / 缓存命中」 |
| `X-Closed` | 导出提示「闭合流形，可直接打印」 |
| `X-Preset` | 回验后端实际用的刀法 |
| `X-Max-Carve` | 分解视图的深槽阈值（`userData.reliefDepth`） |
| `X-Remaining-Wall` / `X-Max-Tilt` | 加工可行性指标 |
| `X-Needs-Support` | 打印提示「槽壁较陡，需加支撑」 |

> ⚠️ `X-Needs-Support` 目前**在真实素材上从未置 1**：后端判据是
> `(tilt > 70°).mean() > 0.02`，而六把刀的 `max_slope_deg` 只有 45~65°。
> 实测 56 张真实纹样 × flat/chisel/needle = **168 次全为 0**，最大倾角 64.9°（距阈值 5.1°）。
> 故前端那句提示实为不可达分支 —— 重新标定阈值还是删掉提示属工艺决策，尚未改动。

**HTTP 422** 表示参数超出可制造范围，响应体含具体原因。

**后端不可用时自动回退前端本地建模**（静态部署场景），功能不中断。
参数哈希缓存（LRU 24 条）避免重复计算。

---

## 部署前自检

上传 GitHub 前建议跑一次完整校验：

```bash
python auxiliary/scripts/verify_deploy.py
```

覆盖 7 组检查：文件系统命名、Python 编码、GitHub 规范文件、密钥扫描、
HTML 资源引用有效性、代码路径引用、服务路由可用性。

刻板相关另有三套自检：

```bash
# AI 工坊提示词工程 + 传统版样库 + 出图质检（89 项，全程不触网、不消耗生图额度）
python ai_studio.py

# 3D 刻板引擎全量自检（254 项：几何/导出/参数同步/缓存隔离/极端与恶意输入/逻辑对抗/并发）
#     加 --live 追加真实 HTTP + waitress 生产模式并发压测（+19 项）
python board_engine.py

# 前端「本地回退」几何（后端不可用时走的 buildReliefGeometry，
#     是后端自检够不到的唯一代码路径；需与本文件同级存在 three.module.js）
node auxiliary/scripts/verify_board_geometry.mjs

# HTML 链接与资源可达性
python auxiliary/scripts/verify_html_links.py
```

3D 刻板的**真实浏览器端到端**（需先起好后端与静态服务器；两种伺服方式各 17 项，
覆盖：后端定位 / 引擎加载 / 刻刀预设来自后端 / 上传建模 / 换刀重刻且 `X-Preset` 与所选一致 /
改参数重刻 / 导出 STL 与建模同刀法同面数 / 请求全落真后端）：

```bash
NODE_PATH=<node-workspace>/node_modules node .workbuddy/tmp/e2e_carve.js both
```

链路级排障（超时口径 / 前端语法 / 路由契约 / 版样库 / 端口归属，全程不触网）：

```bash
python auxiliary/scripts/diagnose_ai.py          # 加 --live 才真的出一次图
```

---

## 许可

项目素材中纹样图片均经传承人授权，版权归原权利人所有。
代码部分遵循 MIT 协议。
