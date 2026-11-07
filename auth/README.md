# 鉴权子系统 · JWT + Refresh Token

> 素染新章 · 用户账号鉴权
> 版本 1 · 2026-10-28

---

## 一、为什么是这套设计

### 1.1 改造前的问题

原实现只有注册/登录两个接口，**登录后不返回任何凭证**：

```
前端：localStorage / sessionStorage 存 { name, email }   ← 客户端状态
后端：无任何受保护接口（47 处 ACCT.* 全在前端）
```

后果：
- **改一下浏览器存储就能伪造任意昵称/邮箱** —— 服务端无从校验
- 没有任何接口能区分「登录用户」和「游客」
- 密码用 `salt$sha256(salt+pwd)` —— **单轮摘要**，GPU 爆破每秒几十亿次

### 1.2 改造后

```
                     ┌─────────────────────────────┐
   登录/注册 ──────→ │ Access Token (JWT, 15 分钟)  │ → 请求头 Bearer
                     │ Refresh Token (7 天)         │ → HttpOnly Cookie
                     └─────────────────────────────┘
                                  ↓
                      服务端持久化（只存哈希）+ 可吊销
```

| 项 | 设计 | 理由 |
|---|---|---|
| Access Token | JWT / HS256 / 15 分钟 | 无状态，校验快 |
| Refresh Token | 256 位随机串 / 7 天 / HttpOnly Cookie | **存服务端才可吊销**；JS 读不到 → XSS 偷不走 |
| 传输方式 | Access 走请求头，Refresh 走 Cookie | 避免 CSRF；便于跨域调用 |
| 刷新策略 | **轮换式**（每次换新，旧 immediately 失效） | 检测到旧令牌被重放 → 吊销全部会话 |
| 密码哈希 | PBKDF2-HMAC-SHA256 / 26 万次 | 单轮 SHA-256 太弱 |
| 旧账号 | 登录时**自动升级**哈希 | 升级当天不会把老用户锁在外面 |
| JWT 库 | **零依赖**（标准库实现） | 轻量服务器少装东西；HS256 实现只有几十行且可完整自测 |

---

## 二、目录与文件

```
auth/
├── __init__.py      模块入口（register(app)）
├── jwt.py           JWT 编解码（HS256，零依赖）
├── store.py         Refresh Token 持久化与吊销
├── passwords.py     密码哈希（PBKDF2 + 旧格式兼容）
├── routes.py        Flask 接口层
├── auth_test.py     自检（64 项断言）
└── .jwt_secret      本地自动生成的密钥（★ 不入库）
```

数据库（在 `srxz.db`，与 users/messages 同库）：

```sql
CREATE TABLE IF NOT EXISTS refresh_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    jti         TEXT    NOT NULL UNIQUE,   -- 令牌唯一 id
    token_hash  TEXT    NOT NULL,          -- ★ 只存 SHA-256 哈希
    expires_at  TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    revoked_at  TEXT,                      -- NULL = 未吊销
    user_agent  TEXT DEFAULT '',
    ip          TEXT DEFAULT ''
);
```

> ★ 为什么只存哈希：拿到库也换不出可用的 Refresh Token。
> Refresh Token 本身已是 256 位随机数（熵足够高），存哈希是 defense in depth。

---

## 三、接口

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| POST | `/api/auth/register` | — | 注册，返回 token 对 |
| POST | `/api/auth/login` | — | 登录，返回 token 对 |
| POST | `/api/auth/refresh` | Cookie | 轮换式刷新 |
| POST | `/api/auth/logout` | Cookie | 登出（吊销当前 Refresh） |
| POST | `/api/auth/logout-all` | Bearer | 登出全部设备 |
| GET | `/api/auth/me` | Bearer | 当前用户信息 |
| GET | `/api/auth/sessions` | Bearer | 登录设备列表 |
| POST | `/api/auth/cleanup` | — | 清理过期记录（供 cron） |
| GET | `/api/auth/health` | — | 模块状态 |

### 登录响应

```jsonc
{
  "code": 200,
  "data": {
    "id": 12, "name": "张三", "email": "a@b.com",
    "accessToken": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
    "expiresIn": 900,
    "tokenType": "Bearer"
  }
}
```
响应同时带 `Set-Cookie: srxz_refresh=...; HttpOnly; SameSite=Lax; Path=/`

> ★ 响应体在原有 `name`/`email` 基础上**增加** token 字段 ——
> 旧前端代码只读 name/email，不受影响。

### 客户端用法

```js
// 带鉴权调后端（401 会自动刷新并重试一次）
const r = await AuthClient.request('/api/auth/me');
// 或手动
fetch('/api/xxx', { headers: { 'Authorization': 'Bearer ' + AuthClient.getToken() } });
```

---

## 四、前端接入

新增 `AuthClient`（index.html 内）：

| 方法 | 说明 |
|---|---|
| `getToken()` / `isAuthenticated()` | 读当前状态 |
| `setSession(data)` | 登录/注册/刷新后设置 |
| `refresh()` | 用 Refresh Cookie 换新令牌（并发调用复用同一 Promise） |
| `request(path, opts)` | 带鉴权请求，**401 自动刷新并重试一次** |
| `restore()` | 页面加载时静默恢复会话 |
| `logout()` | 通知服务端吊销 + 清本地状态 |
| `onChange(fn)` | 令牌状态变化回调 |

★ **Access Token 只存在内存变量里**，不写任何持久化存储。
刷新页面后靠 Refresh Token（HttpOnly Cookie，JS 读不到）静默换回来。

旧的 `srxz_session`（localStorage）**降级为纯展示用**（记住我 = 跨会话保持昵称显示），
不再是身份凭证 —— 后端一律以 Access Token 为准。

### ★ 两个必须注意的时序问题

1. **`API_BASE` 是异步探测出来的**（要打一次 `/api/ai/health`）。
   `AuthClient` 的所有请求都先 `whenReady()` 等它就绪，
   否则会出现「刷新页面后静默恢复失败」这种难查的问题。
2. **刷新页面后要等够时间**。`restore()` = 探测 + refresh 往返，
   实测需要 3~4 秒才稳定。测试脚本的 `waitForTimeout` 别给太少。

---

## 五、配置

```bash
# .env
JWT_SECRET=                 # ★ 生产环境必须显式设置
JWT_ACCESS_TTL=900          # Access Token 15 分钟
JWT_REFRESH_TTL=604800      # Refresh Token 7 天
JWT_REFRESH_TTL_REMEMBER=2419200
JWT_COOKIE_SECURE=0         # ★ 生产环境设 1（只走 HTTPS）
JWT_COOKIE_SAMESITE=Lax
CORS_ORIGINS=               # 跨域白名单，逗号分隔
```

生成密钥：

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

不设 `JWT_SECRET` 时会退回到 `auth/.jwt_secret`（本地自动生成，权限 600）。
**生产环境务必用环境变量** —— 容器重建时本地文件会丢，所有人会被登出。

---

## 六、上线检查清单

### 6.1 必须做

- [ ] **生产环境设置 `JWT_SECRET`**（64 位以上随机串），并确认 `auth/.jwt_secret` 没进版本库
- [ ] **生产环境设置 `JWT_COOKIE_SECURE=1`** —— 否则 Cookie 会走 HTTP 明文
- [ ] **Nginx 透传 https**：`proxy_set_header X-Forwarded-Proto $scheme;`（已有）
- [ ] **配置 CORS_ORIGINS**（如果前后端不同域名）
- [ ] **定期清理过期 token**：
      ```bash
      # crontab -e
      23 4 * * * curl -s -X POST http://127.0.0.1:5000/api/auth/cleanup > /dev/null
      ```
- [ ] **`srxz.db` 在备份范围内**（含 refresh_tokens 表）

### 6.2 建议做

- [ ] 部署后验证：
      ```bash
      curl -s http://127.0.0.1:5000/api/auth/health | python3 -m json.tool
      # 期望 secretConfigured=true, activeTokens>=0
      ```
- [ ] 在「个人账户中心」加上「登录设备管理」（`/api/auth/sessions` 已经能用了）
- [ ] 加「修改密码」接口：改密码后必须 `revoke_all_for_user` 吊销全部会话
- [ ] 监控 `activeTokens` 数量，异常增长说明有人在暴力试 refresh

---

## 七、自检

```bash
python auth/auth_test.py     # 64 项断言
```

覆盖的重点（都是真实的安全边界，不是走过场）：

| 类别 | 断言 |
|---|---|
| JWT | 过期被拒 / 篡改载荷被拒 / 错密钥被拒 / 缺 exp 被拒 / 畸形令牌被拒 |
| ★ JWT | **alg=none 攻击被拒** / **算法混淆（HS512）被拒** |
| 密码 | 正确通过 / 错误拒绝 / 旧格式可登录 / 旧格式标记需升级 / needs_rehash 判定 |
| Refresh | 签发可查 / 库里只存哈希 / 吊销生效 / 重复吊销返回 False / 过期失效 |
| ★ Refresh | **已吊销令牌仍可查（用于复用检测）** |
| 接口 | 注册 / 登录 / me 带令牌 / me 无令牌 / me 错令牌 / 刷新轮换 / 登出 / sessions |
| ★ 接口 | **已吊销 refresh 被拒 + reason=token_reuse_detected** |
| CORS | 白名单内回显 / 回显 Allow-Credentials / 拒绝陌生站点 / 自动放行同主机 |

---

## 八、已知边界

| 项 | 说明 |
|---|---|
| 后端无「修改密码」接口 | 需要时再加；实现时必须吊销该用户全部会话 |
| 前端 47 处 `ACCT.*` 仍在浏览器存储 | 那些是**个人偏好**（收藏/订单草稿/资料），不是身份凭证。真正的身份已由 Access Token 承载 |
| 无「验证码 / 登录失败锁定」 | 防暴力破解需要另加（按 IP+邮箱计数） |
| Refresh Token 无设备指纹绑定 | 靠轮换式 + 复用检测兜底 |
| 单机 SQLite | 多实例部署需要换 MySQL（auth/store.py 是标准 SQL，改动不大） |
