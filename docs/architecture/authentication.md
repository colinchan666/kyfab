# 桌面端 OIDC 登录与控制面会话

状态：A-03 v0.1 实现（2026-12-21）。本文描述桌面客户端和控制面 API 使用的认证路径。跨角色契约变更仍按正常评审流程处理。A 侧机器可读切片见
[`packages/protocol/contracts/openapi/a-control-plane.yaml`](../../packages/protocol/contracts/openapi/a-control-plane.yaml)。

## 范围与边界

- 桌面客户端在系统浏览器中通过 **OIDC 授权码 + PKCE（S256）**完成认证。
- 控制面是机密 OIDC 客户端。浏览器只接收提供商的授权码；后端回调后，浏览器还会收到一次性的桌面登录 ticket。提供商 token 从不发送到桌面端。
- 用户按企业隔离。OIDC `(issuer, subject)` 在每次会话中绑定到恰好一个企业内的 `iam.users` 行；同一个自然人可以在另一个企业中拥有独立用户。
- A-03 通过 `KYFAB_OIDC_*` 设置配置一个部署级 OIDC 提供商。按企业配置 IdP 和 SSO 管理仍属于后续企业管理任务（A-04/A-14）。
- 不接收也不存储密码。桌面端将不透明控制面 token 存储在操作系统 Keychain/凭据管理器中。

## 登录流程

1. 桌面端调用 `POST /api/v1/auth/oidc/start`，传入 `enterprise_slug` 和每次登录新生成的不透明 `client_state`（至少 16 个字符）。
2. 控制面创建一个短生命周期、一次性的登录事务，包含随机 `state`、`nonce` 和 PKCE code verifier。只有 verifier 的 S256 challenge 会发送给提供商；verifier 保留在控制面。
3. 桌面端在系统浏览器中打开 `authorization_url`。提供商认证用户后，将浏览器重定向到 `KYFAB_OIDC_REDIRECT_URI`（`/api/v1/auth/oidc/callback`）。
4. 回调消费 state，在提供商 token endpoint 用 code 和 verifier 完成交换，并依据提供商 JWKS 校验 ID token 的签名和声明。
5. 将身份解析为所选企业中的活跃用户。仅当提供商把 email 标为已验证，且该邮箱域名被企业 SSO 设置允许时，新用户才会被自动供给为 `member`；否则回调以 `account_not_provisioned` 失败。
6. 回调将浏览器重定向到已配置的桌面深链 `KYFAB_OIDC_DESKTOP_REDIRECT_URI`，例如 `kyfab://auth/callback?ticket=...&client_state=...`。`ticket` 是 60 秒有效的一次性凭据，不是 access token。
7. 桌面端校验 `client_state` 是否与自己的待完成登录尝试匹配，然后携带 ticket 调用 `POST /api/v1/auth/session/exchange`。控制面返回不透明 access token 和 refresh token。
8. 桌面端调用 API 时使用 `Authorization: Bearer <access_token>`，并通过 `GET /api/v1/me` 获取当前用户和企业摘要。

start、callback 和 token 端点返回 `Cache-Control: no-store`。服务端只保存 access token、refresh token、登录 ticket 和登录 state 的 SHA-256 哈希。

## 接口

以下路径都包含 `/api/v1` 前缀。

| 方法 | 路径 | 用途 |
|---|---|---|
| `POST` | `/auth/oidc/start` | 创建登录事务；返回提供商的 `authorization_url` 和 `expires_at` |
| `GET` | `/auth/oidc/callback` | 提供商回调；消费 state 并重定向到桌面深链 |
| `POST` | `/auth/session/exchange` | 用一次性 ticket 兑换 access/refresh token 对 |
| `POST` | `/auth/session/refresh` | 轮换 access token 和 refresh token |
| `POST` | `/auth/logout` | 撤销当前 Bearer token 所认证的会话 |
| `GET` | `/me` | 当前会话的用户和企业摘要 |

### 发起登录

```http
POST /api/v1/auth/oidc/start
Content-Type: application/json

{"enterprise_slug": "acme", "client_state": "desktop-random-state-value"}
```

```json
{
  "authorization_url": "https://idp.example/authorize?...",
  "expires_at": "2026-12-21T08:10:00+00:00"
}
```

### Ticket 兑换与刷新

```http
POST /api/v1/auth/session/exchange
Content-Type: application/json

{"ticket": "kft_..."}
```

```json
{
  "access_token": "kfa_...",
  "refresh_token": "kfr_...",
  "token_type": "Bearer",
  "expires_in": 900,
  "refresh_expires_in": 2592000
}
```

`POST /auth/session/refresh` 接收 `{"refresh_token": "kfr_..."}`，并返回相同形状的 token 响应。刷新会轮换两个 token；成功响应后，之前的 access 和 refresh 值失效。

`POST /auth/logout` 不接受 body，要求当前 Bearer access token。它返回 `204`，且只撤销该会话。

### 当前用户

```http
GET /api/v1/me
Authorization: Bearer kfa_...
```

```json
{
  "user": {
    "id": "...",
    "enterprise_id": "...",
    "email": "ada@acme.example",
    "display_name": "Ada Lovelace",
    "enterprise_role": "member"
  },
  "enterprise": {"id": "...", "name": "Acme", "slug": "acme"},
  "teams": [
    {"id": "...", "name": "Core Platform", "slug": "core-platform", "role": "owner"}
  ],
  "projects": [
    {"id": "...", "name": "Workbench", "team_id": "...", "role": "member"}
  ]
}
```

A-03 先返回 user 和 enterprise。W2 A 契约已定义 A-04 的 `teams` 与 `projects` 成员摘要：
用户所属团队（`id`、`name`、`slug`、`role`）和可见项目（`id`、`name`、`team_id`、`role`）。

## 用户供给规则

所选企业在登录事务创建时固定，回调或 token 兑换都不能更改。身份首先按
`(enterprise_id, oidc_issuer, oidc_subject)` 匹配。

对于尚未绑定用户的首次登录，控制面要求：

1. 存在 `email`，且 `email_verified` 为布尔值 `true`；
2. 企业 `settings.sso.auto_provision` 不为 `false`（默认 `true`）；
3. 邮箱域名出现在
   `enterprise.settings.sso.allowed_email_domains` 中。

自动供给的角色始终是 `member`。已绑定用户保留企业管理员分配的角色和企业。同一 OIDC subject 进入另一企业时，必须满足该企业的供给规则；否则回调被拒绝。

## 配置

| 配置项 | 默认值 | 用途 |
|---|---|---|
| `KYFAB_OIDC_ISSUER` | 空 | 提供商的精确 `iss`；为空则禁用登录 |
| `KYFAB_OIDC_CLIENT_ID` | 空 | OIDC 客户端标识符 |
| `KYFAB_OIDC_CLIENT_SECRET` | 空 | 机密客户端 secret；仅从环境读取 |
| `KYFAB_OIDC_SCOPES` | `openid email profile` | 请求的 scope |
| `KYFAB_OIDC_REDIRECT_URI` | 本地控制面回调地址 | 提供商回调 URL |
| `KYFAB_OIDC_DESKTOP_REDIRECT_URI` | `kyfab://auth/callback` | 桌面端自定义协议深链 |
| `KYFAB_OIDC_DISCOVERY_URL` | issuer + `/.well-known/openid-configuration` | Discovery 覆盖地址 |
| `KYFAB_OIDC_METADATA_CACHE_TTL_SECONDS` | `300` | Discovery 缓存 TTL；`0` 表示禁用缓存 |
| `KYFAB_OIDC_JWKS_CACHE_TTL_SECONDS` | `300` | JWKS 缓存 TTL；`0` 表示禁用缓存 |
| `KYFAB_AUTH_LOGIN_START_RATE_LIMIT` | `30` | 每个客户端 IP + 企业 slug 在窗口内的登录发起次数 |
| `KYFAB_AUTH_LOGIN_START_RATE_WINDOW_SECONDS` | `60` | 限流固定窗口长度 |
| `KYFAB_AUTH_LOGIN_TRANSACTION_TTL_SECONDS` | `600` | 登录事务有效期 |
| `KYFAB_AUTH_LOGIN_TICKET_TTL_SECONDS` | `60` | 深链 ticket 有效期 |
| `KYFAB_AUTH_ACCESS_TOKEN_TTL_SECONDS` | `900` | access token 有效期 |
| `KYFAB_AUTH_REFRESH_TOKEN_TTL_SECONDS` | `2592000` | refresh token 有效期 |

要启用登录，必须同时配置 `KYFAB_OIDC_ISSUER`、`KYFAB_OIDC_CLIENT_ID`、
`KYFAB_OIDC_CLIENT_SECRET`、提供商回调 URI 和桌面重定向 URI。控制面按机密客户端处理，secret 必填。

登录发起会在 Redis 中按客户端 IP 和企业 slug 限流（默认 60 秒 30 次）。超过限制返回 `429 rate_limited`；Redis 故障时采用失败关闭（fail closed），返回 `503 dependency_unavailable`。新的登录开始时，会顺带清理过期的登录事务和 ticket、已撤销的 session，以及 access 和 refresh 都已过期的 session。Discovery 和 JWKS 响应按 TTL 缓存；遇到未知 key id 时强制刷新一次 JWKS。配置的 issuer 必须与提供商的 discovery issuer 精确一致，如果提供商声明了末尾斜杠，也要保留。

OIDC discovery 文档必须声明支持 `code` 授权类型和 PKCE S256；ID token 必须使用非对称签名，并携带匹配的 `iss`、`aud`、`nonce`、`iat`、`exp` 和 `sub` 声明。服务端拒绝 `none` 和 HMAC 类 ID token 签名算法。

## 这些接口使用的错误码

| HTTP | 错误码 | 含义 |
|---|---|---|
| 400 | `invalid_oidc_callback` | 回调缺少 `code` 或 `state` |
| 400 | `oidc_authorization_denied` | 提供商返回授权错误 |
| 400 | `invalid_login_state` | state 未知、已过期或已被使用 |
| 400 | `invalid_login_ticket` | 深链 ticket 未知、已过期或已被使用 |
| 401 | `oidc_token_invalid` | 提供商 ID token 校验失败 |
| 401 | `unauthenticated` | 缺少或无效的 bearer token / refresh token |
| 403 | `account_not_provisioned` | 没有已绑定账号，且不允许自动供给 |
| 403 | `account_disabled` | 已绑定用户不处于活跃状态 |
| 403 | `account_unavailable` | 会话关联的用户或企业不处于活跃状态 |
| 403 | `enterprise_disabled` | 企业不处于活跃状态 |
| 404 | `enterprise_not_found` | 未知企业 slug |
| 429 | `rate_limited` | 登录发起的限流已超出 |
| 500 | `oidc_configuration_invalid` | 桌面重定向 URI 没有合法 scheme |
| 503 | `dependency_unavailable` | 登录限流器不可用 |
| 503 | `oidc_not_configured` | 未配置 OIDC 设置 |
| 503 | `oidc_unavailable` | discovery、JWKS 或 token 端点失败 |

## 安全说明

- 每个授权请求都使用 PKCE S256、`state` 和 `nonce`。
- 桌面端必须为每次登录尝试生成新的高熵 `client_state`，并拒绝 `client_state` 与待处理登录不匹配的深链。这可以防止未经请求的深链把用户登录到攻击者发起的会话中（登录 CSRF）。后端只回显该值，无法验证桌面端自己的 pending state。
- 仅接受非对称 ID token 签名；会校验 issuer、audience、nonce、`azp`、expiry 和 issued-at 声明。服务端从不向桌面端返回提供商的 access token 或 ID token。
- 授权码、state、登录 ticket、access token、refresh token 和 client secret 不得出现在日志中。应用安装了一个 Uvicorn 访问日志过滤器，将 OIDC 回调的 query 替换为 `?<redacted>`。反向代理/负载均衡器的访问日志不在该过滤器范围内，也必须抑制或脱敏回调 query；这部分部署日志配置由 A-10 负责。
- 按 OIDC 要求，提供商回调路径使用 GET；它在 query string 中携带短生命周期授权码和 state。即使 query 被观察到，PKCE 和一次性 state 也能限制重放。
- 会话不透明且可撤销。Logout 撤销当前会话；refresh 会轮换两个 token。后续 A-08/A-03 加固任务可能会增加 refresh token 重用检测和审计事件。

## 已接受的决定（2026-12-21）

- Refresh 有效期为滑动过期：每次轮换都会把 `refresh_expires_at` 重置为配置的 refresh TTL。目前没有绝对会话上限。
- refresh token 重用检测仍保留在 A-08/A-03 加固待办中，优先级不变；不提前作为即时门禁。
- 同一已验证邮箱对应不同 OIDC subject 时，需要重复账号/账号关联策略。A-03 的身份键仍是 `(enterprise_id, oidc_issuer, oidc_subject)`，不按 email 自动关联。
- OAuth `state` 为一次性。回调会在调用提供商 token 交换之前提交 `consumed_at`，因此交换或回调失败后必须重新发起登录；目前接受这一取舍。

## 验证

`tests/test_oidc.py` 覆盖 PKCE/state/nonce 参数、discovery 检查，以及真实 RSA/JWKS ID token 校验。`tests/integration/test_auth_flow.py` 覆盖针对真实 PostgreSQL 的完整流程，包括首次登录自动供给、state/ticket 单次使用拒绝、refresh 轮换、logout，以及未供给身份的跨企业拒绝。这些 integration 测试在本地需显式设置 `KYFAB_RUN_INTEGRATION=1`（或运行 `make control-integration`）才会启用；CI 的 `integration` job 会启动 PostgreSQL、Redis 和 MinIO 后运行它们。

### M1 真实提供商验证

2026-12-21，流程还在原生运行于 Ubuntu 开发 VM 的真实 **Keycloak 26.8.3** 提供商上完成端到端验证（OpenJDK 21.0.13.1、PostgreSQL、systemd）。验证路径为：Keycloak 登录表单 → 授权码回调 → PKCE 交换 → ID token 校验 → JIT 企业用户自动供给 → 一次性深链 ticket → 会话兑换 → `/me` → refresh 轮换 → logout。

提供商配置、已灌入的测试企业、被忽略的 `.env.m1` 设置和 `deploy/vm/keycloak/m1_smoke.py` 冒烟测试见 [Keycloak M1 指南](../../deploy/vm/keycloak/README.md)。这是仅用于开发的提供商，与生产客户 IdP 分离。

### 提供商兼容性检查清单

Keycloak 26.8.3 是当前已验证的提供商。接入新提供商前，应按以下清单测试：

- 在 `<issuer>/.well-known/openid-configuration` 提供 OIDC discovery（或显式配置 `KYFAB_OIDC_DISCOVERY_URL`）；
- 声明支持 Authorization Code + PKCE S256；
- ID token 使用非对称签名（RS/PS/ES/EdDSA），且 JWKS URI 可访问；
- token endpoint 客户端认证与已配置的 client secret 兼容（当前 Authlib 默认：`client_secret_basic`）；
- ID token 包含 `email` 和 `email_verified` 声明，以支持首次登录自动供给（否则用户必须已经绑定到企业）；
- 注册的回调 URI 与实际使用的值完全一致
  （`KYFAB_OIDC_REDIRECT_URI`）。

当前实现不调用 UserInfo 端点，因此如果提供商只通过 UserInfo 暴露 email，需要适配器，或由管理员显式供给用户。按企业配置 IdP、SCIM、SAML 和 LDAP 仍不在 A-03 范围内。
