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
# Windows
start_server.bat

# 任意平台
python server.py
```

打开 <http://127.0.0.1:5000>

> 必须通过 http 服务访问。直接双击 `index.html` 会因 `file://` 协议无法调用后端接口。

---

## 项目结构

```
.
├── server.py                  # Flask 主服务（API + 静态资源）
├── requirements.txt           # Python 依赖
├── diagnose_ai.py             # AI 生图链路分层诊断工具
├── verify_deploy.py           # 部署完整性自检（命名/编码/密钥/引用/路由）
├── .env.example               # 配置模板（复制为 .env 使用）
├── vercel.json                # Vercel 部署配置
│
├── frontend/public/
│   ├── pages/
│   │   ├── index.html         # 主站（单文件 SPA：首页/纹样库/AI工坊/商城/3D刻板/账户）
│   │   ├── js/               # three.module.js、OrbitControls、print3d-studio
│   │   ├── pattern-img/       # 纹样实拍图（buyizu / miaozu / dongzu…拼音目录）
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
└── srxz.db# SQLite 数据库（运行时生成，不入库）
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
| **3D 刻板** | 纹样图 → 位移浮雕网格 → 木纹材质实时渲染，可导出 STL 直接 3D 打印 |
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

## 部署前自检

上传 GitHub 前建议跑一次完整校验：

```bash
python verify_deploy.py
```

覆盖 7 组检查：文件系统命名、Python 编码、GitHub 规范文件、密钥扫描、
HTML 资源引用有效性、代码路径引用、服务路由可用性。

---

## 许可

项目素材中纹样图片均经传承人授权，版权归原权利人所有。
代码部分遵循 MIT 协议。
