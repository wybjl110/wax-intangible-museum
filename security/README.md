# 安全子系统

> 素染新章 · 限流 / CSRF / 输入校验 / 接口签名 / 跨域 / 文件上传
> 版本 1 · 2026-10-28

---

## 一、六项防护做了什么

| # | 防护 | 实现 | 挡住的攻击 |
|---|---|---|---|
| 1 | **请求限流** | 滑动窗口近似（固定窗口 + 上窗口加权），按 IP + 接口分组 + 用户三维 | 撞库、暴力破解、脚本刷接口、DoS |
| 2 | **CSRF 防护** | SameSite=Lax Cookie + Origin/Referer 白名单校验 | 跨站伪造写操作（改资料、踢下线、换令牌） |
| 3 | **输入校验** | 统一字段校验器（类型/长度/范围/字符集/枚举/数组） | SQL 注入、超长输入打库、存储型 XSS、路径穿越 |
| 4 | **接口签名** | HMAC-SHA256 + 时间戳 + nonce 防重放 | 请求篡改、重放攻击 |
| 5 | **跨域规范** | 精确 origin 白名单 + `supports_credentials` | 任意站点读取带凭据的响应 |
| 6 | **文件上传** | 魔数嗅探 + 真实解码 + 重编码落盘 | 改后缀传马、伪装图片、解压炸弹 |

---

## 二、目录与文件

```
security/
├── __init__.py         入口（register(app) + 装饰器）
├── ratelimit.py        请求限流
├── csrf.py             CSRF 防护
├── validation.py       输入校验
├── signature.py        接口签名
├── upload.py           文件上传安全
├── security_test.py    模块自检（50 项）
└── http_test.py        HTTP 层实测（24 项，打真接口）
```

---

## 三、逐项说明

### 3.1 请求限流

```python
from security import ratelimit

ratelimit.check_limit("auth", user_id=None)   # 返回 (是否放行, 提示, Retry-After)
```

装饰器用法：

```python
@app.route("/api/auth/login", methods=["POST"])
@security.rate_limit("auth")
@security.csrf_protect
def login(): ...
```

**预设策略**（`security/ratelimit.py` 的 `POLICIES`）：

| 分组 | 限制 | 用途 |
|---|---|---|
| `auth` | 10 / 分钟 | 登录、注册、刷新 |
| `password` | 5 / 分钟 | 密码相关（预留） |
| `search` | 120 / 分钟 | 检索 |
| `upload` | 20 / 分钟 | 文件上传 |
| `generate` | 30 / 分钟 | 生图 |
| `default` | 300 / 分钟 | 其余 |

外加**全局兜底**：单 IP 每分钟 600 次（防止换接口绕过）。

**三个维度同时生效**：接口分组（按 IP）+ 全局（按 IP）+ 接口分组（按用户，登录后）。
用户维度是为了防止「换 IP 绕过」。

> ★ 单进程内存实现。多实例部署需要换 Redis —— 只改 `ratelimit.py` 的 `_Backend` 一层。

### 3.2 CSRF 防护

判定逻辑（`security/csrf.py` 的 `check_csrf`）：

```
1. GET/HEAD/OPTIONS            → 放行（安全方法）
2. 完全不带 Cookie             → 放行（纯 Bearer 头场景，跨站发不出自定义头）
3. 带 Cookie → 校验 Origin     → 在白名单/同源则放行
4. 带 Cookie + 无 Origin/Referer → 拒绝
```

> ★ 第 2 步的判断依据是「有没有带**任何** Cookie」，不是「有没有带 Refresh Cookie」。
> 早先只判断 Refresh Cookie，忽略了其它 Cookie —— 浏览器一旦带了任何别的 Cookie，
> 检查就被整体跳过，形同虚设。

白名单与 CORS 共用同一份（`server.py` 里 `app._srxz_cors_origins` → `csrf.configure()`）。

**同源判定用主机名而非完整 URL**：反代常把 443 转 8080，协议/端口不同但域名相同。

### 3.3 输入校验

```python
from security.validation import Validator

v = Validator()
name = v.str(data.get("name"), "name", min_len=1, max_len=40)
email = v.email(data.get("email"), "email")
n = v.int(data.get("limit"), "limit", default=20, min_value=1, max_value=100)
if v.failed:
    return _err(v.first_error()[1])
```

**转义与净化分开**：
- `escape()` —— 存库前转义（防存储型 XSS）
- `strip_control()` —— 去控制字符
- `contains_dangerous()` —— 检测 `../`、`<script`、`javascript:`、空字节等

**超长直接拒绝，不截断** —— 截断会静默丢数据。

### 3.4 接口签名

```
METHOD \n PATH \n TIMESTAMP \n NONCE \n SHA256(body)
```

用 `\n` 分隔各段（防参数拼接歧义）；body 取哈希（JSON 键序/空白会变，直接拼不稳定）。

客户端：

```js
const headers = { 'X-Sign-Timestamp': ts, 'X-Sign-Nonce': nonce, 'X-Sign-Signature': sig };
```

服务端：

```python
@app.route("/api/xxx", methods=["POST"])
@security.require_sign
def xxx(): ...
```

> ★ **默认不全局启用** —— 签名会增加前后端复杂度。
> 适合的：金额/权益相关的写操作、对外开放的 API。
> 内部接口用 Bearer Token + 限流 + 校验就够了。

### 3.5 跨域规范

浏览器规定：**Allow-Origin 为 `*` 时不允许带凭据的请求**。所以必须按请求 Origin 精确回显。

```
命中白名单/同源 → 回显该 Origin + Allow-Credentials: true
不在白名单       → 不设 Allow-Origin（浏览器自会拦掉）
```

白名单来源：`CORS_ORIGINS` 环境变量 + 内置本地开发地址 + **同主机自动放行**。

> ★ 同主机自动放行的原因：生产环境页面与后端同域名部署时，
> 某些场景（`fetch` 的 `mode='cors'`）浏览器**仍会**带 Origin 头。
> 不自动放行自己的域名，同源请求会被自己的白名单拦掉。

### 3.6 ★ 文件上传安全

改造前 `pattern_search.py` 的漏洞：

| 漏洞 | 后果 |
|---|---|
| 只按扩展名判断 | 改个后缀就能传任意文件 |
| 不校验真实内容 | 传 `.jpg` 的 webshell 照样收 |
| 解码失败不报错 | 传非图片会静默走空向量 |
| 无清理机制 | 文件一直堆积（磁盘 + 隐私） |

现在的九道关卡：

```
1. 大小限制        请求体 12MB / 文件 12MB
2. 扩展名白名单    .jpg .jpeg .png .webp .bmp .gif
3. ★ 魔数嗅探      读文件头判断真实类型，与扩展名交叉验证
4. ★ 真实解码      Pillow 真的解一遍，解不出来就不是图片
5. 图片属性检查    单边 ≤12000px，总像素 ≤4000万（防解压炸弹）
6. ★ 重编码落盘    解码后重新编码成 PNG —— 原始字节里的附加内容全部消失
7. 随机文件名      时间戳_随机串.png，不含原始名
8. 路径校验        realpath 必须落在目标目录内
9. 过期清理        定期删除（6 小时 / 最多 200 个）
```

> ★ 第 3 步（魔数嗅探）挡住「改后缀」。
> ★ 第 6 步（重编码）最彻底：即使前面全被绕过（构造出既是合法 JPEG 又是合法脚本的
> polyglot 文件），落盘的也只有解码出来的像素 —— 脚本部分直接消失。

---

## 四、上线检查清单

### 4.1 必须做

- [ ] **Nginx 限制请求体**（与后端一致）：
      ```nginx
      client_max_body_size 12m;
      ```
- [ ] **Nginx 限制上传目录不可直接访问**（虽然本来就没挂路由，但双保险）：
      ```nginx
      location ~* ^/static/upload_temp/ { deny all; }
      ```
- [ ] **定期清理上传临时文件**：
      ```bash
      # crontab -e
      17 */6 * * * curl -s -X POST http://127.0.0.1:5000/api/search/cleanup-uploads > /dev/null
      ```
- [ ] **生产环境设置 `API_SIGN_SECRET`**（如果启用接口签名）
- [ ] **确认 CORS_ORIGINS** 配了生产域名（跨域场景）

### 4.2 建议做

- [ ] 监控 `/api/security/health` 的 `ratelimit.trackedKeys`（异常增长说明有人在刷）
- [ ] 监控 `upload.count` 与 `upload.oldestAgeHours`（清理任务是否在跑）
- [ ] 限流阈值按实际使用量调整（`POLICIES`）

---

## 五、自检

```bash
python security/security_test.py   # 50 项（模块级）
python security/http_test.py       # 24 项（HTTP 层，打真接口）
```

覆盖的真实攻击手法：

| 类别 | 断言 |
|---|---|
| 限流 | 超限被拦 / Retry-After / 不同 key 互不影响 / 窗口过期恢复 |
| CSRF | 白名单放行 / 陌生 Origin 拒 / **带其它 Cookie 也拒** / 无 Origin 拒 / GET 放行 |
| 校验 | 超长 / 非整数 / 超范围 / 非法邮箱 / 枚举外 / **脚本注入拒** / **路径穿越拒** / 超长数组 / HTML 转义 |
| 签名 | 正确通过 / **body 篡改拒** / **method 篡改拒** / 错密钥拒 / **过期时间戳拒** / 缺头拒 / **nonce 重放拒** |
| 上传 | 正常通过 / **改后缀拒** / **伪装脚本拒（.png 与 .jpg 都测）** / 非法扩展名拒 / **过小图拒** / **超大像素拒** / **超大小拒** / **损坏 JPEG 拒** / **重编码后附加内容消失** / **文件名不含原始名** |
| HTTP | 登录超限返 429 / **跨站登出返 403** / 超长昵称 400 / **改后缀上传 400** / 落盘全是 .png / 清理生效 |

---

## 六、已知边界

| 项 | 说明 |
|---|---|
| 限流是单进程内存 | 多实例需换 Redis |
| nonce 缓存是内存 | 同上；单进程够用（2 万条上限，按时间淘汰） |
| 没有验证码 / 登录失败锁定 | 防撞库目前只靠限流 + 密码哈希成本 |
| 没有 XSS 输出转义层 | 后端存库前已转义，但前端渲染仍应优先用 `textContent` 而非 `innerHTML` |
| 上传文件不做病毒扫描 | 已挡住「伪装成图片」，但杀软扫描需另接 |
| 接口签名默认不启用 | 按接口逐个开 |
| 没有 WAF / 行为分析 | 应用层防护已到位，边缘防护靠云厂商 |
