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
线程安全已压测验证（`OrderedDict` 原子操作）。

### 部署前压测

**第一关（最重要）：真实纹样素材验证**

```bash
python verify_real.py               # 用项目内 64 张真实纹样图跑全链路
```

>⚠️ **任何涉及图像处理的改动，必须先跑这一关。**
> 其余测试全部基于合成图（二值、对称、无噪声、对比度 1.0），
> 而真实照片偏灰暗、有阴影与噪点、对比度约 0.85、部分是 20MB+ 原图。
> **合成图通过 ≠ 真实可用** —— 历史上 upload 上限拍脑袋定为 8MB，
> 就是因为只用合成图验证，直到跑真实素材才发现 64 张里有 6 张超限。

**其余关卡**

```bash
python verify_board_backend.py      # 几何自检（63 项断言）
python audit_deep.py                # 深度审查 4 轮（集成/极端/恶意/逻辑对抗）
python audit_params.py              # 五维参数与几何核查
python audit_sync.py                # 参数同步 + 复杂纹样稳定性
python audit_fault.py               # 退化输入压测（29 项）
python stress_test.py 8 4           # 进程内并发 + 边界输入 + 参数越界（28 项）
python http_stress.py 10 4          # 真实 HTTP 端到端（真实 socket）
python prod_stress.py 12 5          # 生产 waitress 模式并发
python verify_deploy.py             # 部署完整性
```

全部全绿才能上线。

---

## 项目结构

```
.
├── server.py                  # Flask 主服务（API + 静态资源）
├── wsgi.py                    # 生产 WSGI 入口（waitress / gunicorn）
├── board_carver.py            # 刻板建模核心（高度场 → 一体式闭合几何）
├── board_export.py            # 刻板导出（glTF 2.0 / 二进制 STL）
├── carve_api.py               # 刻板 HTTP 接口 + 参数哈希缓存
├── carve_presets.py           # 刻刀预设（6 种真实刀法）
├── requirements.txt           # Python 依赖
├── diagnose_ai.py             # AI 生图链路分层诊断工具
├── verify_deploy.py           # 部署完整性自检
├── verify_real.py             # 真实纹样素材全链路验证（64 张真实图）★ 第一关
├── verify_board_backend.py    # 刻板后端自检（63 项断言）
├── audit_deep.py              # 深度审查（4 轮：集成/极端/恶意/逻辑对抗）
├── audit_params.py            # 五维参数与几何核查
├── audit_sync.py              # 参数同步 + 复杂纹样稳定性
├── audit_fault.py             # 退化输入压测（29 项）
├── stress_test.py             # 并发/边界压测（进程内）
├── http_stress.py             # 真实 HTTP 端到端压测
├── prod_stress.py             # 生产 waitress 模式压测
├── .env.example               # 配置模板（复制为 .env 使用）
├── vercel.json                # Vercel 部署配置
│
├── frontend/public/
│   ├── pages/
│   │   ├── index.html         # 主站（单文件 SPA）
│   │   ├── js/
│   │   │   ├── print3d-studio.js      # 3D 刻板引擎（渲染 + 交互 + GLB 解析）
│   │   │   ├── verify_board_geometry.mjs  # 前端几何自检
│   │   │   ├── three.module.js
│   │   │   └── OrbitControls.module.js
│   │   ├── pattern-img/       # 纹样实拍图（按民族拼音分目录）
│   │   ├── jpg/               # Logo 等素材
│   │   └── resource/          # 视频等媒体资源
│   │
│   ├── database/              # 素材数据库
│   │   ├── batik-pattern/     # 纹样图库（assets 按拼音分民族）
│   │   ├── cultural-product/  # 衍生产品
│   │   ├── team-member/       # 团队成员
│   │   └── diao-yan-slides/   # 调研图片
│   │
│   ├── chroma_knowledge/      # 知识库（纹样 PDF / 视频）
│   │   ├── batik-pattern-library/   # 按纹样分类
│   │   ├── kaili-research/          # 凯里纹样调研
│   │   └── batik/                   # 工艺视频
│   │
│   └── build_rag_db.py/       # RAG 知识库构建脚本（独立工具）
│
└── srxz.db                    # SQLite 数据库（运行时生成，不入库）
```

> **命名规范**：所有目录与文件名统一使用 ASCII（英文/拼音/数字/连字符），
> 确保在 Windows / macOS / Linux 及 GitHub 上均不会乱码或链接失效。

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

---

## 核心功能

| 模块 | 说明 |
|---|---|
| **纹样库** | 458 种独家授权纹样，按民族/工艺/分类检索，含确权状态与详情 |
| **AI 工坊** | 豆包 Seedream 文生图（2K），失败时降级本地纹样渲染 |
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
python diagnose_ai.py
```

若后端正常，说明是浏览器侧问题 —— 确认是用 `http://127.0.0.1:5000` 访问而非双击 HTML。
打开 F12 控制台查看 `[AI工坊]` 日志能看到具体原因。

**Q：生图报"模型尚未开通"？**
A：API Key 本身不自动开通模型，需去火山方舟控制台 →模型广场开通 Seedream 生图模型。

**Q：3D 刻板页面空白？**
A：需支持 WebGL 的浏览器。若控制台报 THREE 未加载，检查 `pages/js/` 下三个 js 文件是否完整。

---

## 技术栈

- **后端**：Flask
- **前端**：原生 JS + Tailwind CSS（CDN）+ Three.js（本地 ES Module）
- **AI**：火山方舟豆包 Seedream（生图）、DeepSeek（文本）
- **3D**：Three.js + 位移浮雕 + 程序化木纹材质 + STL 导出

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

响应头 `X-Build-Ms` / `X-Face-Count` / `X-Closed` / `X-Cache` / `X-Needs-Support` 便于排查。
**HTTP 422** 表示参数超出可制造范围，响应体含具体原因。

**后端不可用时自动回退前端本地建模**（静态部署场景），功能不中断。
参数哈希缓存（LRU 24 条）避免重复计算。

---

## 部署前自检

上传 GitHub 前建议跑一次完整校验：

```bash
python verify_deploy.py
```

覆盖 7 组检查：文件系统命名、Python 编码、GitHub 规范文件、密钥扫描、
HTML 资源引用有效性、代码路径引用、服务路由可用性。

刻板相关另有三套自检：

```bash
# 后端几何与导出（闭合流形 / 法线朝向 / GLB / STL）
python verify_board_backend.py

# 前端几何算法等价性
node frontend/public/pages/js/verify_board_geometry.mjs

# HTML 链接与资源可达性
python verify_html_links.py
```

---

## 许可

项目素材中纹样图片均经传承人授权，版权归原权利人所有。
代码部分遵循 MIT 协议。
