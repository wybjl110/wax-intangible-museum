# 管理员子系统 · 访问隔离与 RBAC

> 素染新章 · 管理员后台（Admin Console）
> 版本 1 · 2026-10-28

---

## 一、总体设计思路与安全目标

### 1.1 为什么需要独立的管理员体系

原系统只有一套身份：普通用户（`users` 表），注册即用、登录即用，没有「谁能改数据」的区分。
非遗数字化平台一旦有纹样授权、传承人信息、商业合同，这些数据的修改权必须与普通用户**彻底分开**。

因此本模块不是「给普通用户加个 is_admin 字段」，而是**另起一套**：

```
   普通用户域（auth/）              管理员域（admin/）
   ─────────────────────           ──────────────────────
   表前缀  users/messages           表前缀  admin_* / role / permission
   密钥    JWT_SECRET              密钥    ADMIN_JWT_SECRET（独立）
   令牌    typ=access              令牌    typ=admin_access
   受众    无 aud 校验             受众    aud=admin（强校验）
   路由    /api/auth/*             路由    /<隐形前缀>/api/*
   Cookie  srxz_refresh            Cookie  srxz_admin_refresh
   注册    开放自助注册            注册    ✗ 无自助注册，仅超管创建
   MFA    无                      MFA    超管强制，普通管理员可选
```

> ★ **隔离是双向的**：普通用户令牌进不了管理端（`aud` 校验拦），
> 管理端令牌也用不到普通用户接口（`typ` 不匹配）。
> 任何一侧被攻破，都不会横向波及另一侧。

### 1.2 安全设计目标（可验证的）

| # | 目标 | 实现手段 | 验证方式 |
|---|---|---|---|
| G1 | 攻击者无法「发现」管理后台 | 随机隐形路径 + 统一 404 | 自检 `TestGateway` |
| G2 | 路径泄露也无法直接访问 | 前置二次密钥校验 | 自检 `TestGateway` |
| G3 | 普通用户无法越权到管理端 | 独立密钥 + `aud` + `typ` | 自检 `TestTokens` |
| G4 | 令牌泄露可被立即作废 | 令牌版本号 + 服务端吊销 | 自检 `TestAdminCRUD` |
| G5 | 密码不可被撞库 | bcrypt + 复杂度 + 锁定 + 限流 | 自检 `TestPassword` / `TestBruteForce` |
| G6 | 最高权限需双因素 | 超管强制 TOTP MFA | 自检 `TestMFA` |
| G7 | 所有高危操作可追溯 | 审计日志（只增不删） | 自检 `TestAudit` |
| G8 | 离职人员立即失去权限 | 离职一键流程 | 自检 `TestAdminCRUD` |

### 1.3 分层架构

```
   浏览器
     │  ① 隐形路径        ② X-Admin-Gate 头
     │  ③ Access Token    ④ 权限点
     ▼
┌──────────────────────────────────────────────────┐
│ gateway.py    隐形路径 + 二次密钥 + IP 白名单      │  隔离层
├──────────────────────────────────────────────────┤
│ routes.py     require_admin_auth（令牌+状态）      │  鉴权层
│               require_permission / require_super  │  授权层
├──────────────────────────────────────────────────┤
│ rbac.py       角色 → 权限解析                       │  业务层
│ audit.py      操作留痕                             │
│ schema.py     数据持久化                           │
├──────────────────────────────────────────────────┤
│ credentials.py  bcrypt / TOTP / 防爆破             │  能力层
│ tokens.py       JWT / Refresh 轮换                 │
└──────────────────────────────────────────────────┘
```

---

## 二、访问隔离层设计

### 2.1 三道闸门

```
   ① 隐形路径         ② 二次密钥         ③ IP 白名单（可选）
   ─────────         ───────────         ──────────────────
   /_adm_a1b2c3...   X-Admin-Gate: xxx   10.0.0.0/8
        │                  │                    │
   路径不对 → 404    密钥不对 → 404      不在名单 → 404
        └──────────────────┴────────────────────┘
                           ↓
                    ④ Access Token 校验
                    ⑤ 账号状态检查（禁用/锁定立即拒）
                    ⑥ RBAC 权限判定
```

### 2.2 隐形路径（第一道）

- **生成**：`"_adm_" + secrets.token_hex(8)` → 16 位十六进制随机
- **存储**：`admin/.admin_path`（权限 600，**不入库**）；生产建议用 `ADMIN_PATH_PREFIX` 环境变量
- **作用**：管理后台的 URL 在前台完全不可见，通用扫描器与爬虫不会命中

> ★ **诚实说明**：隐形路径**不是安全边界**，只是降低攻击面。
> 路径可能通过 Referer 泄漏、浏览器历史、截图、前端源码残留泄露出去。
> 所以后面必须叠密钥 + 令牌 + 权限三重校验。

### 2.3 二次访问密钥（第二道）

| 项 | 设计 |
|---|---|
| 传递方式 | HTTP 头 `X-Admin-Gate` |
| 存储 | `admin/.admin_gate` 或环境变量 `ADMIN_GATE_KEY`，**绝不入库** |
| 比对方式 | `hmac.compare_digest`（防时序侧信道） |
| 失败响应 | **404**（不是 403） |
| 失败限流 | 同 IP 连续失败 10 次 → 封禁 300 秒 |

> ★ 为什么失败返回 404 而不是 403：
> 403 =「资源存在但你不能看」，404 =「资源不存在」。
> 返回 403 等于告诉攻击者「你猜对路径了，只是缺密钥」—— 这是有效信息。
> 返回 404 让「路径错」与「密钥错」**完全无法区分**。

**★ 统一 404 处理**（关键实现细节）：

Flask 对不存在的路由默认返回 HTML 错误页，而网关失败返回 JSON。
攻击者能靠**响应格式差异**枚举出真实路径 —— 隐形入口就白做了。
所以 `admin/routes.py` 注册了全局 404 处理器，让所有 404 都返回同样的 JSON：

```python
@app.errorhandler(404)
def _admin_404(_e):
    return jsonify({"code": 404, "msg": "资源不存在"}), 404
```

### 2.4 IP 白名单（第三道，可选）

**支持三种来源（任一命中即放行）**：

| 来源 | 用途 |
|---|---|
| `ADMIN_IP_ALLOW` 环境变量 | 运维手动配置，逗号分隔，支持 CIDR |
| `admin_ip_whitelist` 数据表 | 后台动态维护，即时生效 |
| `ADMIN_IP_ALLOW_PRIVATE=1` | 允许私有网段（内网开发用） |

**★ 取舍说明**：

| 方案 | 强度 | 运维成本 | 适用场景 |
|---|---|---|---|
| 仅隐形路径 | ★☆☆ | 极低 | 内网原型 |
| 隐形路径 + 二次密钥 | ★★☆ | 低 | **默认推荐** |
| 再加 IP 白名单 | ★★★ | 高 | 固定办公网、涉密项目 |

> ★ **为什么默认关闭 IP 白名单**：
> 运维人员出差、在家、换网络都会被挡在外面，管理后台的可用性会大幅下降。
> 对本项目（学生团队、成员分布在不同地方）不划算。
> 若未来要上生产涉密版本，评估后可通过环境变量一键开启。
>
> ★ **IP 白名单的绕过风险**：只有在 Nginx 等可信反代后面才能信任 `X-Forwarded-For`。
> 直连公网时若信任该头，攻击者可随意伪造 IP 绕过白名单。
> 因此代码里由 `TRUST_PROXY` 开关控制，默认**不信任**。

### 2.5 接口清单（全部挂在 `/{隐形前缀}/api/` 下）

| 方法 | 路径 | 鉴权 | 说明 |
|---|---|---|---|
| GET | `{p}/api/health` | gate | 健康检查 |
| POST | `{p}/api/login` | gate | 登录（账号密码 → MFA 挑战） |
| POST | `{p}/api/login/mfa` | gate | 提交 MFA 码，换令牌 |
| POST | `{p}/api/refresh` | gate + Cookie | 刷新令牌（轮换式） |
| POST | `{p}/api/logout` | gate | 注销当前会话 |
| POST | `{p}/api/logout-all` | gate + Bearer | 下线全部会话 |
| GET | `{p}/api/me` | gate + Bearer | 当前管理员信息 |
| GET | `{p}/api/sessions` | gate + Bearer | 登录会话列表 |
| POST | `{p}/api/change-password` | gate + Bearer | 修改本人密码 |
| GET | `{p}/api/mfa/setup` | gate + Bearer | 获取 MFA 绑定信息 |
| POST | `{p}/api/mfa/enable` | gate + Bearer | 启用 MFA |
| POST | `{p}/api/mfa/disable` | gate + Bearer | 关闭 MFA（超管禁止） |
| GET | `{p}/api/admins` | + `admin:read` | 管理员列表 |
| POST | `{p}/api/admins` | + 超管 | 创建管理员 |
| GET | `{p}/api/admins/{id}` | + `admin:read` | 管理员详情 |
| PUT | `{p}/api/admins/{id}` | + 超管 | 修改管理员 |
| POST | `{p}/api/admins/{id}/password` | + 超管 | 重置密码 |
| POST | `{p}/api/admins/{id}/disable` | + 超管 | 禁用（离职） |
| POST | `{p}/api/admins/{id}/enable` | + 超管 | 启用 |
| POST | `{p}/api/admins/{id}/force-logout` | + `admin:force_logout` | 强制下线 |
| POST | `{p}/api/admins/{id}/roles` | + 超管 | 分配角色 |
| POST | `{p}/api/admins/{id}/offboard` | + 超管 | **离职一键流程** |
| GET | `{p}/api/roles` | + `role:read` | 角色与权限矩阵 |
| POST | `{p}/api/roles/{id}/permissions` | + 超管 | 配置角色权限 |
| GET | `{p}/api/audit/logs` | + `audit:read` | 审计日志查询 |
| GET | `{p}/api/audit/stats` | + `audit:read` | 审计统计 |
| GET | `{p}/api/audit/high-risk` | + `audit:read` | 高危操作 |
| GET | `{p}/api/audit/export` | + `audit:export` | 导出 CSV |
| GET | `{p}/api/system/gateway` | + `system:config` | 网关状态 |
| GET/POST | `{p}/api/system/ip-whitelist` | + 超管 | IP 白名单 |

---

## 三、账号体系设计（RBAC）

### 3.1 角色模型

| 角色码 | 名称 | 权限范围 | 关键限制 |
|---|---|---|---|
| `super_admin` | 超级管理员 | 全部权限（隐式 `*`） | **不可被删除/降级**（系统须保留至少一名） |
| `biz_admin` | 内部业务管理员 | 纹样维护、留言处理、用户查看 | **不能**管理管理员账号与角色权限 |
| `auditor` | 只读审计员 | 只读 + 审计导出 | 不可做任何写操作 |

**超管的「隐式全权限」**：`get_effective_permissions()` 对超管直接返回 `["*"]`，
不依赖权限表 —— 即使权限表被误删某些行，超管仍能操作系统。

### 3.2 权限点清单（19 个）

| 模块 | 权限码 | 说明 |
|---|---|---|
| admin | `admin:read` | 查看管理员列表 |
| admin | `admin:create` | 创建管理员（仅超管） |
| admin | `admin:update` | 修改管理员 |
| admin | `admin:delete` | 删除管理员 |
| admin | `admin:reset_pwd` | 重置他人密码 |
| admin | `admin:force_logout` | 强制下线 |
| role | `role:read` | 查看角色 |
| role | `role:write` | 配置角色权限 |
| pattern | `pattern:read` / `pattern:write` / `pattern:delete` | 纹样维护 |
| user | `user:read` / `user:manage` | 普通用户管理 |
| message | `message:read` / `message:reply` | 留言处理 |
| audit | `audit:read` / `audit:export` | 审计日志 |
| system | `system:config` / `system:cache` | 系统配置与运维 |

### 3.3 无自助注册

- `POST {p}/api/admins` **仅超管可调用**（`require_super_admin` 装饰器）
- 普通用户的 `/api/auth/register` **不产生任何管理员记录** —— 两套表完全分离
- 创建时**一人一号**：username / email / employee_no 三重查重
- 初始密码由系统随机生成（或超管指定），**只返回一次**，需安全渠道交付

### 3.4 数据表完整字段设计

#### admin —— 管理员账号

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | 自增主键 |
| username | TEXT UNIQUE NOT NULL | 登录名（字母开头，4-32 位） |
| real_name | TEXT NOT NULL | **实名**（真实姓名） |
| email | TEXT UNIQUE NOT NULL | 邮箱 |
| phone | TEXT | 手机号 |
| employee_no | TEXT | 工号/学号（可空，逻辑唯一） |
| password_hash | TEXT NOT NULL | bcrypt 加盐哈希 |
| **token_version** | INTEGER DEFAULT 1 | **令牌版本号**，改密/禁用时 +1 |
| status | TEXT NOT NULL | active / disabled / locked / pending |
| mfa_enabled | INTEGER DEFAULT 0 | 是否已绑定 MFA |
| mfa_required | INTEGER DEFAULT 0 | 是否强制 MFA（超管恒为 1） |
| failed_attempts | INTEGER DEFAULT 0 | 连续密码错误次数 |
| locked_until | TEXT | 锁定截止时间 |
| last_login_at | TEXT | 最后登录时间 |
| last_login_ip | TEXT | 最后登录 IP |
| password_changed_at | TEXT | 最后改密时间 |
| created_by | INTEGER | 创建者 admin.id |
| created_at / updated_at | TEXT NOT NULL | 时间戳 |
| remark | TEXT | 备注 |
| version | INTEGER DEFAULT 1 | 乐观锁 |

#### role —— 角色

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | 主键 |
| code | TEXT UNIQUE NOT NULL | 角色码（super_admin / biz_admin / auditor） |
| name | TEXT NOT NULL | 角色名 |
| description | TEXT | 描述 |
| is_system | INTEGER DEFAULT 0 | 内置角色（不可删除） |
| created_at / updated_at | TEXT NOT NULL | 时间戳 |

#### permission —— 权限点

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | 主键 |
| code | TEXT UNIQUE NOT NULL | 权限码（pattern:write） |
| name | TEXT NOT NULL | 中文名 |
| module | TEXT NOT NULL | 所属模块 |
| action | TEXT NOT NULL | 动作（read/write/delete/manage） |
| description | TEXT | 描述 |
| created_at | TEXT NOT NULL | 时间戳 |

#### admin_role —— 管理员↔角色

| 字段 | 类型 | 说明 |
|---|---|---|
| admin_id | INTEGER FK→admin(id) ON DELETE CASCADE | 管理员 |
| role_id | INTEGER FK→role(id) ON DELETE CASCADE | 角色 |
| granted_by | INTEGER | 授权人 |
| granted_at | TEXT NOT NULL | 授权时间 |
| PK | (admin_id, role_id) | 联合主键 |

#### role_permission —— 角色↔权限

| 字段 | 类型 | 说明 |
|---|---|---|
| role_id | INTEGER FK→role(id) ON DELETE CASCADE | 角色 |
| permission_id | INTEGER FK→permission(id) ON DELETE CASCADE | 权限点 |
| granted_at | TEXT NOT NULL | 授权时间 |
| PK | (role_id, permission_id) | 联合主键 |

#### admin_audit_log —— 审计日志（★ 只增不删）

| 字段 | 类型 | 说明 |
|---|---|---|
| id | INTEGER PK | 主键 |
| actor_id | INTEGER | 操作者 admin.id（系统操作为 NULL） |
| **actor_name** | TEXT NOT NULL | **冗余存名字 —— 人走了也要留痕** |
| actor_role | TEXT | 操作时角色（快照） |
| action | TEXT NOT NULL | 操作码 |
| target_type | TEXT | 目标对象类型 |
| target_id | TEXT | 目标 id |
| target_name | TEXT | 目标名称（快照） |
| result | TEXT NOT NULL | success / failure / denied |
| error_code | TEXT | 失败原因码 |
| detail | TEXT | JSON 明细 |
| ip | TEXT | 来源 IP |
| user_agent | TEXT | 客户端 UA |
| request_id | TEXT | 请求追踪 id |
| **severity** | TEXT | normal / high / **critical** |
| created_at | TEXT NOT NULL | 时间戳 |

#### 辅助表

**admin_login_attempt**（防爆破）：id, username, ip, success, fail_reason, user_agent, created_at
**admin_refresh_token**（令牌吊销）：id, admin_id, jti, token_hash（★只存哈希）, device_id, expires_at, created_at, revoked_at, revoked_by, revoked_reason, user_agent, ip
**admin_mfa_secret**：admin_id(PK), secret_enc（★加密存储）, recovery_hashes（恢复码哈希 JSON）, enabled, created_at, updated_at
**admin_session**：id, admin_id, device_id, device_label, ip, user_agent, created_at, last_active_at, revoked_at, revoked_by
**admin_ip_whitelist**：id, cidr(UNIQUE), label, enabled, created_by, created_at

---

## 四、登录与鉴权流程

### 4.1 完整登录时序

```
客户端                                  服务端
  │                                      │
  │  ① POST {p}/api/login                │
  │     {username, password}             │
  │─────────────────────────────────────▶│ 查账号 → 查状态 → 查锁定
  │                                      │ 校验密码（bcrypt）
  │                                      │ IP 限流检查
  │                                      │
  │      无 MFA ◀───────────────────────┤
  │  ② {accessToken, roles, perms}      │ 签发 Access + Refresh
  │  + Set-Cookie: srxz_admin_refresh   │ 写审计
  │◀─────────────────────────────────────│
  │                                      │
  │      有 MFA                          │
  │  ② {stage:"mfa", ticket}             │ ★ 不发令牌，只发 5 分钟票据
  │◀─────────────────────────────────────│
  │                                      │
  │  ③ POST {p}/api/login/mfa            │
  │     {ticket, code}                   │ 校验 TOTP（±1 窗口）
  │─────────────────────────────────────▶│ 或校验恢复码（一次性）
  │  ④ {accessToken}                     │ 通过 → 消费票据 → 签发令牌
  │◀─────────────────────────────────────│
```

> ★ **MFA 阶段不签发任何令牌** —— 密码泄露者即使过了第一关也拿不到可用凭证。
> ★ **票据可重试但有上限**：输错码票据不销毁（可重试），连续错 5 次后票据作废。

### 4.2 令牌规格

| 项 | Access Token | Refresh Token |
|---|---|---|
| 形态 | JWT / HS256 | 256 位随机串（不透明） |
| 有效期 | 15 分钟 | 7 天（记住我 28 天） |
| 存储位置 | 浏览器**内存变量** | HttpOnly Cookie（JS 读不到） |
| 服务端记录 | 无（无状态） | 只存 SHA-256 哈希 |
| 传递方式 | `Authorization: Bearer` | Cookie 自动携带 |
| 轮换 | — | ★ 每次刷新换新，旧令牌立即作废 |
| 吊销 | 靠 `token_version` 比对 | 直接删库记录（立即生效） |

**★ 令牌版本号机制**（解决「无状态 JWT 无法作废」的矛盾）：

Access Token 是无状态的，改密码/禁用账号后无法靠删记录让它失效。
解法：把 `token_version` 写进令牌载荷，账号的版本号一涨，旧令牌对不上号就自动作废 —— **立即生效，不等 15 分钟自然过期**。

```python
# 签发
payload = {..., "tv": row["token_version"]}
# 校验
if payload["tv"] != row["token_version"]:
    return 401 "令牌已失效，请重新登录"
```

### 4.3 刷新、注销、强制下线

| 操作 | 动作 | 效果 |
|---|---|---|
| **刷新** | 吊销旧 Refresh → 签发新 Access+Refresh | 旧令牌立即失效 |
| **重放检测** | 发现已吊销的 Refresh 再次使用 → **吊销该账号全部会话** | 判定令牌被盗 |
| **注销** | 吊销当前 Refresh + 清 Cookie | 当前设备退出 |
| **全部下线** | 吊销该账号所有 Refresh + `token_version` +1 | 所有设备退出 |
| **强制下线** | 超管/有权限者吊销目标账号全部会话 | 目标立刻掉线 |
| **改密** | 改哈希 + `token_version` +1 + 吊销全部会话 | 旧令牌全废 |

> ★ 改密码后必须吊销全部会话 —— 改密码的动机往往就是「怀疑密码泄露」，
> 那时旧会话可能已被他人持有。

---

## 五、密码安全策略

### 5.1 哈希算法

| 项 | 管理员 | 普通用户 |
|---|---|---|
| 算法 | **bcrypt**（rounds=12） | PBKDF2-HMAC-SHA256（26 万次） |
| 理由 | 高价值目标，值得更强的 KDF；bcrypt 内存密集，天然抗 GPU/ASIC 并行爆破 | 存量数据，PBKDF2 已在线运行，不做无谓迁移 |
| 降级 | bcrypt 装不上时自动降级 PBKDF2（600k 次），**哈希串自带前缀可区分**，登录时自动识别 | — |
| 底线 | **绝不退回明文或单轮 SHA-256** | — |

**存储格式**：
```
bcrypt$12$<bcrypt串>
pbkdf2_sha256$600000$<salt_b64>$<hash_b64>
```

**渐进升级**：验证通过时若检测到参数偏旧（bcrypt rounds 不足 / 仍是 PBKDF2 而 bcrypt 已可用），登录成功后自动按新参数重算回写。

### 5.2 复杂度策略（比普通用户严）

| 规则 | 要求 |
|---|---|
| 长度 | ≥ 12 位（上限 128） |
| 字符类 | 大写 / 小写 / 数字 / 符号中**至少 3 类** |
| 重复 | 不得连续 3 个及以上相同字符 |
| 弱口令 | 不得含 password / 123456 / qwerty / admin / letmein 等片段 |
| 个人信息 | 不得含账号名或真实姓名 |

### 5.3 登录防爆破

| 维度 | 阈值 | 行为 |
|---|---|---|
| **账号级** | 连续错 5 次 | 锁定账号 **15 分钟** |
| 账号级恢复 | 登录成功 | 失败计数清零 |
| 锁定过期 | 到期后 | 自动解锁并清零计数 |
| **IP 级** | 15 分钟内错 20 次 | 该 IP 限流（返回 429） |
| 账号级限流 | 1 分钟 10 次 | 复用 `security` 模块的限流 |
| 网关级 | 连续错 10 次 | 该 IP 封禁 300 秒 |

**★ 防账号枚举**：账号不存在时也执行一次假校验（`dummy_verify()`），
让「账号不存在」与「密码错误」的**响应文案和耗时完全一致**：

```
账号不存在 → "账号或密码错误"
密码错误   → "账号或密码错误"
```

---

## 六、二次安全增强（MFA）

### 6.1 策略

| 角色 | MFA | 说明 |
|---|---|---|
| 超级管理员 | **强制** | 创建时 `mfa_required=1`；`mfa/disable` 接口对超管直接 403 |
| 内部业务管理员 | 可选 | 可自助绑定/解绑（解绑需验证密码） |
| 只读审计员 | 可选 | 同上 |

> ★ 超管**不能关闭自己的 MFA** —— 否则「强制」就成了摆设：
> 拿到超管密码的人可以先关掉 MFA 再干坏事。解绑只能由另一名超管在后台操作。

### 6.2 TOTP 实现

- **标准**：RFC 6238（HMAC-SHA1，30 秒步长，6 位码）
- **零依赖**：标准库 `hmac` + `struct` + `base64` 实现，不需要 pyotp
- **时钟容错**：±1 个时间步（前后各 30 秒）
- **密钥存储**：`admin_mfa_secret.secret_enc` —— **加密存储**，用 `ADMIN_MASTER_KEY` 派生密钥做 XOR 加密
  （拿到库的攻击者无法直接拿去生成有效验证码）

> 密钥加密说明：这是对称加密而非标准 AEAD，但比明文存储强得多。
> 若需更强保护，可替换为 `cryptography` 的 AES-GCM —— 只需改 `credentials.encrypt_secret/decrypt_secret` 两个函数。

### 6.3 恢复码

- 生成 8 个一次性恢复码（如 `A1B2-C3D4-E5F6`）
- **只存哈希**（SHA-256），明文仅在绑定时返回一次
- 用掉即从库中移除，不可重复使用

### 6.4 绑定流程

```
GET  {p}/api/mfa/setup   → {secret, otpauthUri, recoveryCodes}
                              ↓ 用户用验证器 App 扫码
POST {p}/api/mfa/enable  {code}  → 校验通过 → enabled=1
```

---

## 七、接口安全

### 7.1 路由前缀

管理端全部接口挂在 `/{隐形前缀}/api/` 下，与普通用户的 `/api/` **完全分离**。

### 7.2 Nginx 安全头配置

```nginx
# ---------- 管理后台专用 location ----------
location /_adm_a1b2c3d4e5f60718/ {
    # ★ 二次密钥走自定义头，必须放行该头
    proxy_set_header X-Admin-Gate $http_x_admin_gate;

    # 安全头
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Content-Type-Options    "nosniff" always;
    add_header X-Frame-Options           "DENY" always;
    add_header Referrer-Policy           "no-referrer" always;
    add_header Permissions-Policy        "geolocation=(), microphone=(), camera=()" always;
    add_header Content-Security-Policy   "default-src 'self'; frame-ancestors 'none'; base-uri 'self'" always;

    # 真实 IP（配合 TRUST_PROXY=1）
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Real-IP         $remote_addr;

    # 不记录管理端访问日志里的密钥
    # （若用了 access_log，用 map 过滤 X-Admin-Gate 头）

    proxy_pass http://127.0.0.1:5000;
}

# ---------- 全局：管理端路径不写入访问日志 ----------
location ~ /_adm_ {
    access_log off;
    return 404;
}
```

> ★ `Referrer-Policy: no-referrer` 很关键 —— 防止管理员从管理页跳到外部链接时，
> Referer 头把隐形路径泄漏出去。

### 7.3 CORS 严格限制

管理端**只允许同源**。跨域来源一律不反射 `Access-Control-Allow-Origin`：

```python
# server.py 已有的机制，管理端复用
# 未在白名单的 Origin → 不设 Allow-Origin → 浏览器自动拦掉
```

生产环境务必配置 `CORS_ORIGINS` 只含自己的域名，管理端**不要**加入跨域白名单。

### 7.4 输入校验

| 校验项 | 规则 |
|---|---|
| 账号名 | `^[A-Za-z][A-Za-z0-9._]{3,31}$`（字母开头，4-32 位） |
| 邮箱 | 必须含 `@` 且格式合法 |
| 密码 | 复杂度策略（见 §5.2），**超长直接拒绝不截断** |
| 数值参数 | 长度 > 32 字符直接拒（防超长数字串） |
| IP/CIDR | `ipaddress` 模块解析，非法直接拒 |
| SQL 注入 | 全部使用**参数化查询**，无字符串拼接 SQL |
| JSON 解析 | 解析失败返回 400，不抛 500 |
| 路径穿越 | 路径参数只取整数（`<int:admin_id>`） |

### 7.5 上传文件安全规则

管理端涉及文件上传时，复用 `security/upload.py` 的九道关卡：

```
1. 大小限制        请求体 / 文件上限
2. 扩展名白名单    .jpg .jpeg .png .webp .bmp .gif
3. ★ 魔数嗅探      读文件头判断真实类型，与扩展名交叉验证
4. ★ 真实解码      Pillow 真的解一遍
5. 图片属性检查    单边 ≤12000px，总像素 ≤4000万（防解压炸弹）
6. ★ 重编码落盘    解码后重新编码 → 原始字节里的附加内容全部消失
7. 随机文件名      不含原始名
8. 路径校验        realpath 必须落在目标目录内
9. 过期清理        定期删除
```

> ★ 第 3 步挡「改后缀」，第 6 步最彻底 —— 即使构造出既是合法 JPEG 又是合法脚本的
> polyglot 文件，落盘的也只有解码出来的像素。

### 7.6 错误处理

- 客户端只看到规范化的 `{code, msg}`，**绝不返回堆栈或内部细节**
- 服务端日志区分：客户端输入错误 → `warning`；真正故障 → `exception`（保留完整堆栈）
- 4xx 不重试，5xx 前端自动重试（最多 3 次）

---

## 八、审计日志设计

### 8.1 高危操作清单

| 类别 | 操作码 | 严重级别 |
|---|---|---|
| **认证** | `admin.login` / `admin.login.fail` | normal / **high** |
| | `admin.login.locked` | **high** |
| | `admin.mfa.verify` / `admin.mfa.fail` | normal / **high** |
| | `admin.mfa.enable` | **high** |
| | `admin.mfa.disable` | **critical** |
| | `admin.token.refresh` | normal |
| | `admin.token.reuse` | **critical**（检测到令牌被盗） |
| | `admin.logout` / `admin.logout-all` | normal / **high** |
| | `admin.force_logout` | **high** |
| **账号** | `admin.create` | **high** |
| | `admin.update` / `admin.reset_password` | **high** |
| | `admin.disable` / `admin.enable` | **high** / normal |
| | `admin.change_password` | normal |
| | `admin.grant_role` | **critical** |
| **角色权限** | `role.create` / `role.update` / `role.delete` | **critical** |
| | `role.set_permission` | **critical** |
| **业务** | `pattern.create` / `pattern.update` | normal |
| | `pattern.delete` | **high** |
| | `pattern.license`（纹样授权变更） | **critical** |
| | `user.disable` / `user.enable` | normal |
| | `message.handle` | normal |
| **系统** | `system.config` | **critical** |
| | `system.ip_whitelist` | **critical** |
| | `audit.export` | **high** |
| | `audit.view` | normal |

### 8.2 留存规则

| 规则 | 说明 |
|---|---|
| 普通级留存 | 默认 **180 天**（`ADMIN_AUDIT_RETENTION_DAYS`） |
| **critical 级** | **永久留存，永不删除** |
| 清理方式 | 到期**归档**而非直接删除；`purge_expired()` 默认 `dry_run=True` |
| 导出 | CSV 带 BOM（Excel 打开不乱码），导出动作本身也记审计 |

### 8.3 不可删除的实现保证

**三层保障**：

1. **代码层**：`audit.py` **不提供** delete / update / truncate 接口。
   自检断言源码中不出现 `"DELETE FROM admin_audit_log"` 字面量。
2. **SQL 层**：唯一的 DELETE 出现在 `purge_expired()` 里，且带 `AND severity != 'critical'` 条件，
   并且默认 `dry_run=True`（必须显式传 `dry_run=False` 才真删 —— 双保险）。
3. **数据库层**：`admin_audit_log` 表与业务表分离，业务逻辑的清理不会误伤。

### 8.4 冗余存名（人走了也要留痕）

`actor_name` / `actor_role` / `target_name` 都是**快照字段**。
即使管理员账号被删除或改名，历史审计记录仍能显示「当时是谁操作的」——
这对非遗文化项目的版权追溯尤其重要。

---

## 九、人员流转方案

### 9.1 三种场景

| 场景 | 接口 | 动作 |
|---|---|---|
| **临时停职** | `POST {p}/api/admins/{id}/disable` | 禁用 + 吊销全部会话 |
| **恢复启用** | `POST {p}/api/admins/{id}/enable` | 启用 + 清零失败计数 |
| **正式离职** | `POST {p}/api/admins/{id}/offboard` | 见下 |

### 9.2 离职一键流程（`/offboard`）

一次调用完成 4 件事：

```
1. 禁用账号          status='disabled'
2. 令牌立即清理      吊销全部 Refresh + token_version+1
3. 解除角色授权      清空 admin_role 关联
4. 关闭 MFA          admin_mfa_secret.enabled=0
   + 记录审计（severity=critical，含离职原因与操作人）
```

> ★ **账号行保留不删除** —— 因为审计日志要能查到「谁离过职、谁批的、什么时候」。
> 物理删除会破坏审计链的完整性。行保留但状态为 `disabled`，无法登录。

### 9.3 立即生效的三重保障

| 层 | 机制 | 效果 |
|---|---|---|
| Refresh Token | 服务端删记录 | 刷新时立即失败 |
| Access Token | `token_version` 比对 | 旧令牌立即作废（不等 15 分钟过期） |
| 账号状态 | 每次请求查 `status` | 即使令牌有效也拒 |

> ★ 这是三重的。**只吊销 Refresh 是不够的** —— 已签发的 Access Token 在 15 分钟内仍能调接口。
> `token_version` 机制就是为补上这个缺口。

### 9.4 交接清单（新人接手时）

```bash
# 1. 查看当前成员
python -m admin.cli list-admins

# 2. 离职处理（吊销令牌 + 解角色 + 禁账号）
python -m admin.cli offboard <username> --reason "已离职"

# 3. 新人入职（只读角色起步，观察期后再提权）
python -m admin.cli create-admin newguy --real-name "王五" \
    --email newguy@example.com --roles auditor

# 4. 提权（用后台或 CLI 调 /roles 接口）
# 5. 交接审计记录
python -m admin.cli export-audit handover_20261028.csv
```

### 9.5 定期运维

```bash
# 清理过期令牌（建议每天凌晨）
python -m admin.cli purge-tokens

# 审计统计
python -m admin.cli audit-stats
```

crontab：
```cron
23 4 * * * cd /path/to/SRXZ && python -m admin.cli purge-tokens
```

---

## 十、快速上手

### 10.1 初始化

```bash
# 1. 生成密钥（生产环境务必显式设置环境变量）
python -c "import secrets; print(secrets.token_urlsafe(48))"   # ADMIN_JWT_SECRET
python -c "import secrets; print(secrets.token_urlsafe(48))"   # ADMIN_GATE_KEY
python -c "import secrets; print(secrets.token_urlsafe(32))"   # ADMIN_MASTER_KEY

# 2. 初始化（建表 + 种子 + 首个超管，并打印入口信息）
python -m admin.cli init

# 3. 记录输出的隐形路径与二次密钥
```

### 10.2 常用命令

```bash
python -m admin.cli status              # 查看系统状态与入口路径
python -m admin.cli list-admins         # 列出所有管理员
python -m admin.cli create-admin        # 交互式创建
python -m admin.cli reset-pwd <user>    # 重置密码
python -m admin.cli disable <user>      # 禁用
python -m admin.cli offboard <user>     # 离职一键流程
python -m admin.cli purge-tokens        # 清理过期令牌
python -m admin.cli audit-stats         # 审计统计
python -m admin.cli export-audit out.csv # 导出审计日志
```

### 10.3 自检

```bash
python admin/admin_test.py    # 60 项断言
```

覆盖：隐形路径、二次密钥、统一 404、令牌隔离、alg=none 攻击、aud 校验、
密码哈希与复杂度、防爆破锁定、MFA（含票据重试与次数上限）、RBAC 越权、
审计只增不删、离职流程、SQL 注入尝试、参数校验。

---

## 十一、上线检查清单

### 11.1 必须做

- [ ] 生产环境显式设置 `ADMIN_JWT_SECRET`（64 位以上随机串），**与 `JWT_SECRET` 不同**
- [ ] 生产环境显式设置 `ADMIN_GATE_KEY`（64 位以上随机串）
- [ ] 生产环境显式设置 `ADMIN_MASTER_KEY`
- [ ] 生产环境设置 `ADMIN_COOKIE_SECURE=1`（Cookie 只走 HTTPS）
- [ ] 生产环境设置 `TRUST_PROXY=1`（前面有 Nginx 时）**或**保持 0（直连公网时）
- [ ] Nginx 配置 `Referrer-Policy: no-referrer`（防隐形路径泄漏）
- [ ] Nginx 对 `/_adm_` 路径 `access_log off`（不记录管理端访问）
- [ ] 确认 `admin/.admin_path`、`.admin_gate`、`.admin_jwt_secret`、`.admin_master` 已进 `.gitignore`
- [ ] 确认 `srxz.db` 在备份范围内（含全部 `admin_*` 表）
- [ ] 配置定时清理过期令牌
- [ ] 超管账号**必须**绑定 MFA

### 11.2 建议做

- [ ] 评估是否开启 IP 白名单（固定办公网才划算）
- [ ] 监控 `/api/audit/high-risk` 的输出
- [ ] 监控 `admin_login_attempt` 的失败率突增
- [ ] 定期导出审计日志归档
- [ ] 交接时用 `export-audit` 留档

---

## 十二、已知边界

| 项 | 说明 |
|---|---|
| MFA 密钥加密用 XOR | 对称加密但非标准 AEAD；比明文强得多，可换 AES-GCM（只改两个函数） |
| TOTP 用 SHA1 | RFC 6238 标准做法（兼容性最好），SHA256 变体需客户端支持 |
| 限流与 MFA 票据在内存 | 单进程够用；多实例部署需换 Redis |
| 审计日志无归档系统 | 目前只做「不删除」，真正的冷归档需另加脚本 |
| 授权粒度到权限点 | 没有「行级/字段级」权限（如只读某几个省份的纹样） |
| 管理员不能自助注册 | 这是设计目标，但要确保超管账号本身有备份与交接方案 |
| MFA 密钥加密主密钥丢失 | 所有已绑定的 MFA 密钥无法解密 → 需超管在后台重置绑定 |
