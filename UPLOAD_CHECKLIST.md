# 上传 GitHub 前的检查清单

## ✅ 已完成的整理（2026-10-14）

### 1. 密钥安全
- [x] 新增 `.gitignore`，`.env` / `srxz.db` / `__pycache__` 等不再入库
- [x] `.env` 已从 Git 索引移除（**本地文件保留，可正常运行**）
- [x] 新增 `.env.example` 配置模板
- [x] 扫描全部入库文件，无明文密钥

> ⚠️ **待你处理**：旧提交 `cf9e039` 里仍含 DeepSeek 密钥与旧方舟密钥。
> 上传前请去 [DeepSeek](https://platform.deepseek.com) 与
> [火山方舟](https://console.volcengine.com/ark) 控制台**重新生成密钥**，
> 并更新本地 `.env`。旧密钥已泄漏，即使清理历史也应视为失效。

### 2. 命名规范化（227 项）
- [x] `chroma_konwledge` → `chroma_knowledge`（修正拼写）
- [x] `Batikpattern` → `batik-pattern`，`CulturalProduct` → `cultural-product`
- [x] `pattern-img/` 民族目录：布依族→buyizu、侗族→dongzu 等
- [x] 所有纹样图名统一拼音：`diehu-hualing.jpg` 等
- [x] HTML 零中文文件名

### 3. 引用同步
- [x] `index.html` 新增 `ETHNIC_DIR` 映射表 + `ethnicDir()`，3 处路径拼接统一走映射
- [x] `Untitled-1.html` 21 处中文图片路径改为实际存在的拼音目录
- [x] 清理 `index.html` 中 56 处失效的 `assets/纹样图/` 路径
- [x] 修正 `shishi.html` 死路径 `file:///D:/...` → 相对路径
- [x] **HTML 本地图片引用 23/23 全部有效**

### 4. 服务端
- [x] 新增 `/database/` 与 `/chroma_knowledge/` 路由（此前这两个目录无法通过 HTTP 访问）
- [x] 关键路由 7/7 返回 200

### 5. 编码与规范
- [x] 全部 8 个 `.py` 补UTF-8 编码声明，语法校验通过
- [x] `.gitattributes` 统一换行符（`.bat` 用 CRLF，其余 LF）
- [x] `README.md` 快速开始 / 结构说明 / FAQ
- [x] `start_server.sh` 跨平台启动脚本（macOS/Linux）
- [x] `verify_deploy.py` 部署完整性自检工具

---

## 上传步骤

```bash
cd D:/webui/SRXZ

# 1. 先自检（应该全部通过）
C:/Users/yueyue/.workbuddy/binaries/python/envs/default/Scripts/python.exe verify_deploy.py

# 2. 本地验证启动正常
start_server.bat
# 浏览器打开 http://127.0.0.1:5000 逐页检查

# 3. 提交（远程仓库地址已配置好）
git add -A
git commit -m "chore: 部署规范化"
git push origin main
```

---

## 上传后仍需注意

1. **密钥务必更换** —— 见上方第 1 条，仓库地址已公开过
2. **仓库体积约 680MB**（database 376M / pages 184M / chroma_knowledge 121M），
   但**无单个超过 50MB 的文件**（最大约 12MB），符合 GitHub 限制，可直接推送。
   若后续素材继续增长，建议用 Git LFS 或改为外链素材
3. **旧目录 `chroma_konwledge` 可能仍在本机**（被进程占用未删），
   关闭占用进程后删掉即可，不影响上传（它未被 Git 跟踪）

---

## 自检工具

| 脚本 | 用途 |
|---|---|
| `verify_deploy.py` | 部署完整性自检（命名/编码/密钥/引用/路由 7 组） |
| `diagnose_ai.py` | AI 生图链路分层诊断 |
