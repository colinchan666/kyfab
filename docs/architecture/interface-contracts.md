# 接口契约（Phase 1，v0.1）

> 状态：v0.1 W2-draft，供并行开发使用；机器可读产物为单一规范契约 [`contracts/openapi/openapi.yaml`](../../packages/protocol/contracts/openapi/openapi.yaml)，A/B（B-19）/C（C-16）均为其中的逻辑范围，W2 contract cut 齐备、待合并评审；W4 根据 M1 PoC 结果冻结为 v0.1 contract baseline。
> 相关：[开发规范](../engineering/development-standards.md)、[状态机](state-machines.md)、[数据模型](data-model.md)。  
> 本文是语义与字段契约；OpenAPI 3.1 / JSON Schema / AsyncAPI 在 W2 生成第一批可供各角色独立开发的产物，W4 随契约冻结。生成后、未重新生成前，以本文为准，不得私自改变字段语义。

## 1. 通用约定

> **A 公共契约边界：** B-19/C-16 是 B/C 各自拥有的契约范围，不依赖 A 的实现任务；但它们使用 X-01 发布的 A 公共契约（错误信封、actor、认证约定、分页/幂等、领域事件信封等），不得另写一份近似定义。完整 W2 contract cut 以 B-19、C-16 和 A 范围合并评审通过为准。开发期的 A/B/C 切片文件已合并为单一规范契约 [`contracts/openapi/openapi.yaml`](../../packages/protocol/contracts/openapi/openapi.yaml)（Agent/目录/Run/审批 REST 及 Gateway/A2A/MCP 组件契约都在其中），切片分工作为历史记录不再维护。

- Base path：`/api/v1`。JSON 使用 UTF-8；字段名 `snake_case`；未知字段默认拒绝。
- ID：UUIDv7 字符串。时间：RFC3339 UTC（如 `2026-12-18T08:00:00Z`）。
- 枚举：小写 `snake_case`，与状态机文档一致。
- 资源路径必须带项目/团队/企业作用域；请求身份从 Bearer token 解析，不能通过 body/query 伪造租户或成员身份。
- 读接口不授予写权限；每个写接口必须在服务端重新做资源级授权。
- 写接口（POST/PATCH/DELETE）要求 `Idempotency-Key`。带版本/状态机的资源在创建和状态迁移类请求中还要带 `expected_version`；未定义 version 字段的 A-04 对象（企业/团队/成员）不要求该字段。成功后在服务端保存幂等结果。OIDC/会话流程（`/api/v1/auth/oidc/start`、`/api/v1/auth/session/exchange`、`/api/v1/auth/session/refresh`、`/api/v1/auth/logout`）使用 state/ticket 的一次性语义，不要求 `Idempotency-Key`；callback 是 GET。
- 幂等请求指纹基于请求中实际提交的字段：省略字段与显式 `null` 产生不同指纹（同 key 复用会返回 `409 idempotency_conflict`），相同字段集合和值产生相同指纹；实现见 `request_fingerprint()`。
- 分页列表：`GET ...?limit=50&cursor=...`，响应 `{ "items": [...], "next_cursor": "..." | null }`。
- 跨企业/跨项目资源访问按 `404 not_found` 处理，避免泄漏资源存在性；调用者有资源存在性但缺少角色时返回 `403 forbidden`。
- Schema 组合（`allOf`/`oneOf`/`anyOf`）规则：JSON Schema 的 `allOf` 各分支**独立校验**、互不知晓字段集。因此：**a)** `allOf` 不得用于字段继承（父分支与「未知字段默认拒绝」冲突，两个分支会互相拒绝对方字段）；Detail/摘要型超集用扁平展开 + 契约测试锁字段同步（见 `AgentDetail` 模式）；**b)** `allOf` 用于交叉约束（同一对象上叠加多视角约束，如 `RunEvent` 的 type↔data 绑定）时，每个分支只允许声明并约束自己负责的字段、**不得携带 `additionalProperties: false`**——分支一旦关闭对象就会把该分支未声明的信封字段全部拒绝；对象关闭只能由持有完整字段清单的主 schema 声明。

### 1.1 错误格式

```json
{
  "error": {
    "code": "state_conflict",
    "message": "Task state changed; refresh and retry.",
    "details": {"expected_version": 4, "current": 5},
    "request_id": "req_..."
  }
}
```

至少约定以下错误码：`validation_failed`、`unauthenticated`、`forbidden`、`not_found`、`state_conflict`、`idempotency_conflict`、`quota_exceeded`、`rate_limited`、`dependency_unavailable`、`internal_error`。HTTP 状态映射：400/401/403/404/409/429/503/500。乐观并发版本冲突（`expected_version` 与 `state_version` 不匹配）统一返回 409 `state_conflict`，不另设 `version_conflict`。

### 1.2 Actor

```json
{"type": "user", "id": "019..."}
```

`type` 为 `user`、`agent` 或 `system`。Agent 的 actor 还必须能在调用上下文中解析出 owner user；审计记录同时保存 agent 和 owner。

## 2. 身份和认证

- 桌面客户端：OIDC Authorization Code + PKCE；系统浏览器完成登录，深链回调桌面客户端；access token 通过 `Authorization: Bearer <token>` 调用 API。刷新令牌存系统 Keychain，不写日志。
- Agent Node：使用 runtime 凭据接入 `/api/v1/agent-gateway` WebSocket；不是用户 token。
- Agent Tool：使用短时 Run Token 调用 MCP 工具和知识接口；不能作为用户 token 使用。
- Node / Run Token 的最小声明包括：`enterprise_id`、`project_id`、`runtime_id` 或 `run_id`、`agent_id`、`role`、run scope、`exp`。服务端始终重新校验资源和项目状态。
- 任何 token、模型密钥、Git 凭据、API key 不进入日志、错误响应、调试 dump 或代码仓库。

### 2.1 桌面登录与会话（A-03 v0.1）

| Method | Path | 作用 |
|---|---|---|
| `POST` | `/auth/oidc/start` | 桌面提交 `enterprise_slug` 和每次登录新生成的 `client_state`；返回 OIDC `authorization_url` 与过期时间；服务端只存储并回显 `client_state`，不把它当作服务端一次性凭证 |
| `GET` | `/auth/oidc/callback` | OIDC 提供商回调；校验 state、code 与 ID token 后重定向到桌面深链，携带一次性 `ticket` 和原样回显的 `client_state`（由桌面校验且必须匹配 pending login），不携带 token |
| `POST` | `/auth/session/exchange` | 用深链 ticket 换取不透明 access token 和 refresh token |
| `POST` | `/auth/session/refresh` | 轮换 access/refresh token；返回同一 token 响应形状 |
| `POST` | `/auth/logout` | 撤销当前 Bearer token 所属会话 |
| `GET` | `/me` | 当前用户和企业摘要；A-03 返回 `user` 和 `enterprise`，团队/项目摘要由 A-04 扩展 |

登录使用 OIDC Authorization Code + PKCE（S256）、state 和 nonce；控制面不保存密码，
不把提供商 token 返回给桌面，不把 access/refresh token 放入深链。完整流程图、
请求/响应示例、企业自动供给规则、设置和错误码见
[桌面 OIDC 登录与会话](authentication.md)。

## 3. 接口矩阵

### 3.1 IAM、企业、团队、Runtime、设置

| Method | Path | 作用 | 主要 actor |
|---|---|---|---|
| `GET` | `/me` | 当前用户、企业、团队和可见项目摘要 | 用户 |
| `GET` | `/enterprises/{enterprise_id}` | 企业设置 | 企业成员；写操作需 enterprise owner/admin |
| `PATCH` | `/enterprises/{enterprise_id}` | 企业名称/设置/配额策略 | enterprise owner/admin |
| `GET` | `/enterprises/{enterprise_id}/teams` | 团队列表 | 企业成员 |
| `POST` | `/enterprises/{enterprise_id}/teams` | 创建团队 | enterprise owner/admin |
| `GET` | `/teams/{team_id}/members` | 团队成员 | 团队成员 |
| `POST` | `/teams/{team_id}/members` | 添加企业用户到团队 | 团队 owner/admin |
| `PATCH` | `/teams/{team_id}/members/{user_id}` | 修改团队角色 | 团队 owner/admin |
| `DELETE` | `/teams/{team_id}/members/{user_id}` | 移除团队成员 | 团队 owner/admin |
| `PATCH` | `/teams/{team_id}` | 修改团队名称/状态 | 团队 owner/admin |
| `GET` | `/enterprises/{enterprise_id}/users` | 企业用户目录 | 企业成员 |
| `PATCH` | `/enterprises/{enterprise_id}/users/{user_id}` | 修改企业用户角色/启用状态 | enterprise owner/admin；不得移除最后一个 active owner；禁用 active 用户前必须通过项目域停用守卫（最后一名有效项目管理员或未换绑 Manager Owner 返回 409） |
| `GET` | `/enterprises/{enterprise_id}/runtimes` | 可见 Runtime 和执行节点 | 企业成员（按所有权/团队授权过滤） |
| `POST` | `/enterprises/{enterprise_id}/runtime-registration-tokens` | 生成一次性节点注册令牌 | 用户（本地节点）或团队/企业管理员（受管节点） |
| `GET` | `/enterprises/{enterprise_id}/quota-policies` | 列出企业/团队/用户级配额策略覆盖 | enterprise owner/admin |
| `PUT` | `/enterprises/{enterprise_id}/quota-policies/{key}` | 设置配额策略 | enterprise owner/admin |
| `GET` | `/enterprises/{enterprise_id}/audit-events` | 企业治理审计 | enterprise owner/admin |

常规的资源创建/修改接口（企业角色、团队设置、通知偏好等）由 A 的模块在声明契约后补充；字段和权限不能绕过本文的 Actor、作用域和状态机规则。

### 3.2 Agent、项目 Agent 目录和 Runtime

| Method | Path | 作用 | 主要 actor |
|---|---|---|---|
| `POST` | `/agents` | 创建用户 Agent 和首个版本 | 用户；owner 为当前用户 |
| `GET` | `/agents` | 当前用户拥有的 Agent | 用户 |
| `GET` | `/agents/{agent_id}` | Agent 详情/版本 | owner |
| `PATCH` | `/agents/{agent_id}` | 改名称/描述、暂停/归档 | owner |
| `POST` | `/agents/{agent_id}/versions` | 追加不可变版本 | owner |
| `GET` | `/projects/{project_id}/agents` | 项目 Agent 目录（manager + worker + 可用人工成员） | 项目成员 |
| `POST` | `/projects/{project_id}/agents` | 成员把自己的 Agent 入驻为 worker | 项目成员且为 Agent owner |
| `PATCH` | `/projects/{project_id}/agents/{binding_id}` | 改 worker 的 auto_accept、订阅、并发，或暂停/启用 | Agent owner 或项目管理员（按字段）；manager 不能暂停 |
| `DELETE` | `/projects/{project_id}/agents/{binding_id}` | 移除 worker | owner 或项目管理员；manager 只能通过 manager 替换接口移除 |
| `PUT` | `/projects/{project_id}/manager-agent` | 替换项目调度 Agent | 项目管理员；新 Agent 必须属于该管理员 |

项目创建请求在目标态同时创建 manager binding（C-03/B-03 绑定落表后生效；C-02 阶段仅存预留引用，见 §3.3 落地节奏与 `state-machines.md` §9.6），详见 4.2。没有项目级全局 Agent 搜索接口；没有企业级 Agent 注册中心接口。

### 3.3 项目、成员、知识挂载和审计

| Method | Path | 作用 | 主要 actor |
|---|---|---|---|
| `POST` | `/teams/{team_id}/projects` | 创建项目并绑定 manager Agent（C-03 起同事务建真实 binding；C-02 返回预留 `manager_binding_id`） | 团队内允许创建项目的用户；成为项目 owner（角色 `owner`） |
| `GET` | `/projects/{project_id}` | 项目详情与设置 | 项目成员 |
| `PATCH` | `/projects/{project_id}` | 项目名称/描述/设置；须带 `expected_version`（不匹配 409 `state_conflict`，真实变更递增 `state_version`，重复归档匹配版本时幂等 200 不递增）；归档不可逆（回 active 409），本地事务取消全部非终态任务并撤销 pending/approved 授权，活跃 worker Run 由 B-10 异步幂等取消；归档后任务命令/offer/受理/授权决定/启动 Run 与改 settings、成员写操作均 409，仅 name/description 可改 | 项目管理员 |
| `GET` | `/projects/{project_id}/members` | 项目成员 | 项目成员 |
| `POST` | `/projects/{project_id}/members` | 添加项目成员（归档项目 409） | 项目管理员；跨团队成员需显式添加 |
| `PATCH` | `/projects/{project_id}/members/{user_id}` | 修改项目角色（归档项目 409）；须保留至少一名 active owner/admin；manager Agent 所有者在其绑定存续期间必须保持管理员（后者随 B-03 绑定表落地后强制） | 项目管理员 |
| `DELETE` | `/projects/{project_id}/members/{user_id}` | 移除项目成员（归档项目 409）；offered 自动释放回 open，仍持未完结任务责任（非终态 human_owner 或 accepted/in_progress/in_review assignee）则 409，不能移除最后一个 owner/admin；失效其 worker Agent 绑定（随 B-03 绑定表落地后执行） | 项目管理员 |
| `GET` | `/projects/{project_id}/audit-events` | 项目动作审计 | 项目管理员 |
| `POST` | `/projects/{project_id}/knowledge-mounts` | 挂载企业/团队知识集合 | 项目管理员或知识管理员（按目标权限） |
| `PATCH` | `/projects/{project_id}/knowledge-mounts/{mount_id}` | 切换 latest/pinned 或快照 | 项目管理员/知识管理员 |
| `DELETE` | `/projects/{project_id}/knowledge-mounts/{mount_id}` | 撤销知识挂载 | 项目管理员/知识管理员 |

项目创建中的 manager 必须满足：

- 调用者是项目创建人，且是 manager Agent 的所有者；
- manager binding 的 role 为 `manager`，同事务创建；
- 当前项目不存在其他 active manager；
- manager 不能同时被创建为 worker。

落地节奏：C-02 先持久化三个 manager 引用预留列（`manager_binding_id` 为预留主键，**尚未创建真实 binding 行**），`agent.project_agent_bindings` 与 B-02 Agent 表就绪后由 C-03 调用 B-03 绑定服务同事务创建真实 binding（新创建项目沿用预留 `manager_binding_id`；C-03 前的存量预留项目走 C-03 补绑方案）并强制上述规则。跨任务开放项与验收条件见 `state-machines.md` §9.6。

### 3.4 Task 与执行授权

| Method | Path | 作用 | 主要 actor |
|---|---|---|---|
| `POST` | `/projects/{project_id}/tasks` | 创建任务 | 项目成员；调度 Agent 经 MCP；必须有人工责任人（缺失时人工默认创建人，Agent 默认项目管理员） |
| `GET` | `/projects/{project_id}/tasks` | 任务列表/筛选 | 项目成员 |
| `GET` | `/projects/{project_id}/tasks/{task_id}` | 任务详情、当前 acceptance/auth/run 摘要 | 项目成员 |
| `POST` | `/projects/{project_id}/tasks/{task_id}/offers` | 向 worker Agent 或人工成员发 offer | 项目管理员、任务人工责任人、manager Agent |
| `POST` | `/projects/{project_id}/tasks/{task_id}/accept` | 受理人工 offer，或 Agent owner 代自己的 Agent 手动受理 | 当前人工 assignee / Agent owner |
| `POST` | `/projects/{project_id}/tasks/{task_id}/decline` | 拒绝 offer，任务回 open | 当前 assignee 或其所有者 |
| `POST` | `/projects/{project_id}/tasks/{task_id}/start` | 人工 assignee 开始处理 | 当前人工 assignee |
| `POST` | `/projects/{project_id}/tasks/{task_id}/submit` | 人工 assignee 提交成果 | 当前人工 assignee |
| `POST` | `/projects/{project_id}/tasks/{task_id}/review` | 人工验收（approve/return） | 任务人工责任人、项目管理员 |
| `POST` | `/projects/{project_id}/tasks/{task_id}/cancel` | 取消任务；同时取消当前 offer/受理及待定或已批准的授权，活动 worker Run 走 Run 契约取消 | 任务人工责任人、项目管理员；worker Agent 只能请求取消 |
| `GET` | `/projects/{project_id}/tasks/{task_id}/acceptances` | 受理历史 | 项目成员 |
| `GET` | `/projects/{project_id}/tasks/{task_id}/execution-authorizations` | 执行授权历史 | 项目成员 |
| `POST` | `/projects/{project_id}/execution-authorizations/{authorization_id}/decision` | 人工批准/拒绝工作 Agent 执行 | 任务人工责任人、项目管理员 |
| `POST` | `/projects/{project_id}/tasks/{task_id}/comments` | 发表评论/人工意见 | 项目成员；Agent 走消息/工具，不冒充用户评论 |
| `GET` | `/projects/{project_id}/tasks/{task_id}/comments` | 评论列表 | 项目成员 |

所有命令都带 `expected_version`；状态迁移成功后返回最新 Task。仅人工用户能调用审批/验收/取消命令；Agent 通过 A2A 消息表达受理、拒绝或进度，不能调用这些人类命令。人工 `submit` 与 worker Run 完成驱动同一服务端状态迁移。Run 与工具审批接口的**契约 schema 归 B-19**，而 **worker Run 的运行时创建与取消执行归 B-10**（Run 取消路径与编排见 `state-machines.md` §9.3），C 域只在 Task 状态上记录 Run 引用并处理 `run_started` 等任务状态回写。

### 3.5 Run、工具审批和收件箱

| Method | Path | 作用 | 主要 actor |
|---|---|---|---|
| `GET` | `/projects/{project_id}/runs/{run_id}` | Run 状态和授权/节点引用 | 项目成员 |
| `GET` | `/projects/{project_id}/runs/{run_id}/events?after_seq=0` | Run 事件分页/续拉 | 项目成员 |
| `POST` | `/projects/{project_id}/runs/{run_id}/cancel` | 取消 Run | 任务人工责任人、项目管理员；规则见状态机 |
| `POST` | `/projects/{project_id}/tool-approvals/{approval_id}/decision` | 人工处理高风险工具审批 | 任务人工责任人、项目管理员；不得为 Agent |
| `GET` | `/me/inbox` | 待确认、待验收、人工 offer、异常、配额提醒的派生读视图 | 当前用户 |
| `POST` | `/me/inbox/{notification_id}/read` | 标记已读 | 当前用户 |

没有公开的“直接创建 worker Run”接口。Run 只由控制面在授权通过或 manager 调度角色下创建。

### 3.6 知识

| Method | Path | 作用 | 主要 actor |
|---|---|---|---|
| `GET` | `/knowledge/spaces` | 当前用户可访问的企业/团队/个人空间 | 用户；按所有权和团队过滤 |
| `POST` | `/knowledge/spaces/{space_id}/collections` | 创建知识集合 | 空间所有者或知识管理员；个人空间归一 |
| `POST` | `/knowledge/collections/{collection_id}/documents` | 上传文档（multipart） | 集合写入权限；个人草案仅本人 |
| `POST` | `/knowledge/documents/{document_id}/revisions` | 新版本/重新索引 | 文档写权限 |
| `POST` | `/knowledge/collections/{collection_id}/snapshots` | 创建集合快照 | 集合/空间知识管理员 |
| `POST` | `/knowledge/collections/{collection_id}/grants` | 受限集合的显式授权 | 空间/集合知识管理员 |
| `POST` | `/knowledge/documents/{document_id}/promote` | 将个人草案或已有文档发布/复制到目标团队/企业集合；目标权限人工确认 | 源文档所有者 + 目标集合写权限 |
| `POST` | `/projects/{project_id}/knowledge/search` | 项目内知识检索（带权限过滤） | 项目成员或带 Run Token 的 Agent |

知识接口不允许 Agent 直接写团队/企业空间；Agent 的个人草案写入走 MCP 工具，默认只有所有者可见。项目知识挂载不复制文档。

### 3.7 权限 Query 与 Guard（A-05 首切片）

`POST /api/v1/authz/query` 对当前 Bearer 会话对应的 actor 求一个 `action` 和一个 `resource` 的权限。
actor、企业、成员身份不能通过 body/query 指定。`allowed=false` 是正常决策；格式错误的是 400，未认证
是 401，跨企业或不存在资源是 404。查询只读，不需要 `Idempotency-Key`，其结果只是 UI/诊断信息，
**不是授权凭证**；所有写路径必须在提交前用同一套策略重新执行服务端 Guard。

权限来源包括 enterprise/team/project 角色、资源所有权、显式资源授权、任务人工责任人和 Run scope；
企业角色不会自动带来团队或项目权限。动作命名、初始动作目录、拒绝原因和 Agent 交集规则见
[权限查询与授权守卫](authorization.md)。详情结构为 `PermissionQuery` / `PermissionDecision`，定义在
[`openapi.yaml`](../../packages/protocol/contracts/openapi/openapi.yaml)。

### 3.8 服务凭据、节点凭据与 Run Token（A-06）

`POST /api/v1/enterprises/{enterprise_id}/runtime-registration-tokens` 生成短时、一次性注册令牌：用户只能为
自己创建本地节点令牌；team owner/admin 或 enterprise owner/admin 可创建团队受管节点令牌。响应只在
本次返回 token 明文，控制面只保存哈希。

用户 access token、Runtime registration token、Node credential 和 Run Token 不可互换；Agent Gateway 使用
Node credential，MCP/知识接口使用 Run Token，均不能作为用户 token。Run Token 的最小 claims 包含
`iss`、`aud`、`jti`、`iat`、`exp`、`token_use=run`、`enterprise_id`、`project_id`、`runtime_id`、`run_id`、
`agent_id`、`project_agent_binding_id`、`role` 和经人工授权的 `scope` 快照。每次调用都必须重新校验
当前企业、项目、成员、Runtime、绑定和授权状态，拒绝跨项目重放；绑定/授权移除、Runtime 撤销或 Run
结束后 token 必须在后续调用失效。完整定义见[服务身份、节点凭据与 Run Token](service-credentials.md)。

### 3.9 配额策略与原子执行（A-07）

`GET/PUT /api/v1/enterprises/{enterprise_id}/quota-policies[/{key}]` 管理企业、团队、用户级策略覆盖。
有效限制取所有适用层级策略的最小值；新建 Agent、项目、绑定、消息或 Run 的检查与业务写入必须
在同一事务内原子完成，不能超发。超限返回 `quota_exceeded`（409）及 `QuotaExceededDetails`，消息
速率等滑动窗口限制可用 `rate_limited`（429）。降低额度只能拒绝新分配，不能静默删除已有资源。
键、初始值和 hook 语义见[配额策略与原子执行](quota-policies.md)。

### 3.10 通知与收件箱（A-09）

`GET /api/v1/me/inbox` 返回当前用户的 `NotificationListResponse`（items、next_cursor、unread_count）；
`POST /api/v1/me/inbox/{notification_id}/read` 只可标记当前用户的通知为已读。通知项目类型、payload
和已读语义见[通知与收件箱](notifications.md)。通知从领域事件至少一次投递并按事件幂等去重；它只是
摘要和导航引用，不能携带敏感 token/完整 prompt/模型输出/工具参数，也不是任务、授权或 Run 状态的
权威来源。

## 4. 核心请求和响应

### 4.1 运行时示例

- 请求头：`Authorization: Bearer <access_token>`、`Idempotency-Key: <uuid>`、`Content-Type: application/json`。
- 状态命令示例：

```json
{
  "expected_version": 4,
  "decision": "approve"
}
```

### 4.2 创建项目和 manager Agent

```http
POST /api/v1/teams/{team_id}/projects
Idempotency-Key: 8c3f...
```

- 项目设置 `settings` 为严格对象：PATCH 省略的属性保持不变，显式 `null` 被校验拒绝；TTL 字段
  （`offer_ttl_seconds`、`execution_authorization_ttl_seconds`、`tool_approval_ttl_seconds`）
  的范围为 1 秒至 30 天（`maximum: 2592000`）。

```json
{
  "name": "Payment Platform",
  "description": "Payment service consolidation",
  "manager_agent_id": "019...",
  "manager_agent_version_id": "019...",
  "settings": {
    "offer_ttl_seconds": 3600,
    "execution_authorization_ttl_seconds": 86400,
    "auto_accept_allowed": false
  }
}
```

`201 Created` 返回 `ProjectCreateResponse`（字段为 `project`、`manager_binding_id`、`membership`），其中创建者项目角色在 `membership.role` 中为 `owner`。目标态（C-03/B-03 绑定落表后）`manager_binding_id` 指向同事务创建的真实 manager binding 行；C-02 阶段它是预留标识（落地节奏见 §3.3）。`manager_agent_id` 必须由调用者拥有（C-03 落真实绑定时校验）；不能把 manager 绑定给其他所有者的 Agent。

创建 Agent 和首个版本的请求示例：

```http
POST /api/v1/agents
```

```json
{
  "name": "Project Scheduler",
  "description": "Plans and dispatches project work.",
  "version": {
    "runtime_id": "019...",
    "instructions": "You are the project scheduler...",
    "skills": ["task-planning"],
    "model_ref": "model-profile:default",
    "config": {},
    "dsh_version": "v0.3.0-rc.4"
  }
}
```

返回 Agent 和不可变的 `agent_version_id`。创建项目前，客户端需要这两个标识；若项目创建失败，Agent 仍归用户，可继续使用。

### 4.3 Agent 项目绑定

```json
{
  "id": "019...",
  "project_id": "019...",
  "agent_id": "019...",
  "agent_version_id": "019...",
  "owner_user_id": "019...",
  "role": "worker",
  "status": "active",
  "auto_accept": false,
  "max_concurrent_runs": 2,
  "subscriptions": ["backend", "api-design"]
}
```

- `role=worker` 由成员自助入驻自己的 Agent；owner 必须是项目成员。
- `role=manager` 只能通过项目创建或 manager 替换接口产生；owner 必须是项目管理员。
- `auto_accept` 只对 worker 生效；默认 `false`。manager 不能接受工作 offer。

### 4.4 Task 响应摘要

```json
{
  "id": "019...",
  "enterprise_id": "019...",
  "project_id": "019...",
  "parent_task_id": null,
  "title": "Design the settlement API",
  "description": "...",
  "status": "pending_authorization",
  "state_version": 4,
  "human_owner": {"type": "user", "id": "019..."},
  "assignee": {
    "type": "agent",
    "id": "019...",
    "owner_user_id": "019..."
  },
  "created_by": {"type": "agent", "id": "019..."},
  "offer_expires_at": null,
  "created_at": "2026-12-18T08:00:00Z",
  "updated_at": "2026-12-18T08:02:00Z",
  "current_acceptance": {"id": "019...", "status": "accepted", "mode": "auto"},
  "pending_authorization": {"id": "019...", "status": "pending", "version": 1}
}
```

列表返回摘要；详情可以带当前 acceptance、authorization、Run 摘要和评论计数。客户端不得通过猜测状态改变后续行为。

### 4.5 执行授权决策

```http
POST /api/v1/projects/{project_id}/execution-authorizations/{authorization_id}/decision
```

```json
{
  "expected_version": 1,
  "decision": "approve",
  "scope": {
    "repositories": ["acme/payment-facade"],
    "allowed_tool_categories": ["read", "edit"],
    "max_wall_time_seconds": 3600
  },
  "budget": {"max_cost_units": 500}
}
```

`decision` 为 `approve` 或 `reject`。批准时服务端保存不可变 scope/budget 快照、审批人和时间，创建 worker Run；拒绝时任务回 `open`。调度 Agent 不能调用该接口；Agent owner 只有同时是任务人工责任人/项目管理员时才具备权限。

执行授权的 `expires_at` 必填、非空，创建时按项目 `execution_authorization_ttl_seconds`（默认 86400 秒）固定，不能由审批请求指定。`pending` 必须在 `expires_at` 前完成决策，`approved` 必须在 `expires_at` 前由 worker Run 启动消费；批准不延长或重算截止时间。到期的 `pending`/`approved` 授权由系统置为 `expired`、任务回 `open` 并 supersede 当前 acceptance，同时取消对应未启动的 `queued`/`leased` Run。完整状态规则见[状态机](state-machines.md) §3。

`TaskEventData.reason` 仅用于拒绝/取消/退回等原因，上限 500 字符；`TaskSubmitCommand.summary`（上限 1000）在 `task.submitted` 事件中写入独立的 `TaskEventData.summary` 字段，不截断、不复用 `reason`。

### 4.6 Run 和 RunEvent

```json
{
  "id": "019...",
  "project_id": "019...",
  "kind": "worker",
  "task_id": "019...",
  "authorization_id": "019...",
  "agent_id": "019...",
  "agent_version_id": "019...",
  "runtime_id": "019...",
  "status": "running",
  "created_at": "2026-12-18T08:05:00Z",
  "started_at": "2026-12-18T08:05:03Z",
  "ended_at": null
}
```

```json
{
  "run_id": "019...",
  "seq": 42,
  "type": "tool.result",
  "occurred_at": "2026-12-18T08:05:10Z",
  "data": {"summary": "tests passed"}
}
```

`scheduler` Run 的 `task_id` 和 `authorization_id` 为空，必须绑定项目 manager binding；`worker` Run 必须有任务和已批准授权的引用。RunEvent 的 `data` 必须是已声明 schema；大日志和附件通过对象存储引用，不塞入事件。

## 5. 领域事件契约

领域事件供控制面内部、Worker、客户端实时投影和审计使用。外部系统不能把事件当授权；授权和状态以数据库记录为准。

```json
{
  "event_id": "019...",
  "type": "task.execution_authorized",
  "version": 1,
  "occurred_at": "2026-12-18T08:04:00Z",
  "enterprise_id": "019...",
  "project_id": "019...",
  "actor": {"type": "user", "id": "019..."},
  "subject": {"type": "task", "id": "019..."},
  "correlation_id": "019...",
  "causation_id": "019...",
  "data": {}
}
```

关键事件及必须出现的字段：

| 事件 | 触发时机 | 关键 data 字段 |
|---|---|---|
| `task.offered` | 任务从 open 到 offered | `task_id`、`assignee`、`acceptance_id`、`expires_at` |
| `task.accepted` | 受理成功 | `task_id`、`acceptance_id`、`actor_agent/owner` |
| `task.acceptance_declined` | 拒绝/撤销 offer | `task_id`、`acceptance_id`、`reason` |
| `task.offer_expired` | offer TTL | `task_id`、`acceptance_id` |
| `task.authorization_requested` | 工作 Agent 受理后 | `task_id`、`authorization_id`、`expires_at` |
| `task.execution_authorized` | 人工批准 | `task_id`、`authorization_id`、`run_id`、`approved_by` |
| `task.execution_rejected` | 人工拒绝 | `task_id`、`authorization_id`、`rejected_by` |
| `task.execution_authorization_expired` | 授权过期 | `task_id`、`authorization_id` |
| `task.started` | 人工开始或 worker Run 启动 | `task_id`、`run_id`（可选） |
| `task.submitted` | 人工提交/worker Run 完成 | `task_id`、`run_id`（可选）、`summary`（可选，提交摘要） |
| `task.review_approved` | 人工验收通过 | `task_id`、`reviewed_by` |
| `task.review_returned` | 人工验收退回 | `task_id`、`reviewed_by`、`reason` |
| `task.execution_failed` | worker Run 失败/失联 | `task_id`、`run_id`、`failure_code` |
| `task.cancelled` | 人工取消或项目归档取消非终态任务 | `task_id`、`reason`（项目归档取消时为 `"project archived"`）、`acceptance_id` / `authorization_id`（如有） |
| `run.created` / `run.started` | Run 生命周期 | `run_id`、`kind`、`task_id`/`authorization_id`、`runtime_id` |
| `run.completed` / `run.failed` / `run.lost` | Run 终态 | `run_id`、`failure_code`、`ended_at` |
| `message.delivered` / `message.failed` | 消息投递 | `message_id`、`recipient_agent_id`、`status` |
| `knowledge.mounted` / `knowledge.revoked` | 项目知识挂载 | `project_id`、`mount_id`、`collection_id` |

注：上表只列关键提示字段；Task 事件的正式 `data` 字段集以 `packages/protocol/contracts/openapi/openapi.yaml` 的 `TaskEventData`（`additionalProperties: false`）为准。操作者身份统一由公共 envelope 的 `actor`（`type` + `id`）承载，不在单个事件的 `data` 里另设 `cancelled_by` 之类的专用字段。

事件消费者必须以 `event_id` 去重，以 `subject` 重新读取当前资源；不能只靠事件里的快照做授权决策。领域事件不包含模型提示全文、Git 凭据或未脱敏的日志。

## 6. A2A 消息契约

A2A 消息是项目内 Agent 收件箱协议，不提供 Agent 直连网络。注册和发现来自项目 Agent 目录；消息由控制面持久化、投递和审计。

```json
{
  "message_id": "019...",
  "project_id": "019...",
  "task_id": "019...",
  "from": {"type": "agent", "id": "019..."},
  "to": {"type": "agent", "id": "019..."},
  "type": "task.offer",
  "protocol_version": 1,
  "correlation_id": "019...",
  "idempotency_key": "019...",
  "created_at": "2026-12-18T08:10:00Z",
  "payload": {}
}
```

`from.type` 可以是 `agent` 或 `system`；`to` 必须是项目内 active 的 Agent。`task.offer` 的接收方必须是 active worker；`task.accept`、`task.decline`、`task.progress`、`task.complete` 可以发回 manager。人类成员不接收 A2A 消息，人类 offer 走 REST/收件箱。

| 消息类型 | 方向 | 语义/效果 |
|---|---|---|
| `task.offer` | 调度者 → 工作 Agent | 投递 offer；任务已先由控制面进入 `offered` 并生成 `TaskAcceptance(offered)`。消息本身不授予执行权限 |
| `task.accept` | 工作 Agent → 调度者/控制面 | 仅在 binding.auto_accept=true 且 Agent 属于项目目录时，控制面记录受理并进入人工授权等待；false 时拒绝该自动受理 |
| `task.decline` | 工作 Agent → 调度者/控制面 | 记录拒绝并释放当前 offer；任务回 open |
| `task.progress` | 工作 Agent → 调度者 | 进度通知；不改变任务状态、不授予权限 |
| `task.complete` | 工作 Agent → 调度者 | 结果完成通知；任务进入 in_review 的权威依据是关联 worker Run 的成功结束，消息不能替代 Run 状态 |
| `task.cancel` | 任意 Agent → 控制面 | 取消请求/通知；**不能**直接取消任务。只有任务人工责任人/项目管理员通过 REST 的 cancel 命令可以改变任务终态 |
| `message` | 双向 | 澄清、协作、通知；不得自动成为权限/系统指令，不直接改变 Task 状态 |

规则：

- 消息必须有项目和任务上下文；`task_id` 为空的普通消息也只能在项目内。跨项目接收方/发送方拒绝。
- 接收 Agent 必须属于项目目录且未 removed/paused；工作 Agent 不能把 manager binding 作为普通工作 Agent 使用。
- 消息持久化；离线时排队，TTL 到期按项目策略转人工/重派，不能无限占用 offer。
- 一条消息触发一次处理，不改变任务授权状态；任何 Agent 都不能借消息越过人工执行确认。
- `task.offer` 不创建 Run；`task.accept` 不创建 Run；只有 `task.execution_authorized` 后由控制面创建 worker Run。

## 7. Agent Gateway 协议

### 7.1 连接和注册

- 连接：`wss://<control-plane>/api/v1/agent-gateway`，只允许 Agent Node 主动出站；不允许控制面反向连接用户网络。
- 节点使用一次性 runtime registration token 或节点凭据完成 `node.hello` 握手；`node.hello` 携带 `protocol_version`、节点信息、DSH `v0.3.0-rc.4` 版本和 Runtime 能力。
- 控制面创建/恢复 Runtime，返回 `runtime_id`、心跳间隔和租约 TTL。节点凭据只保存哈希；日志不记录 token。
- 断线重连后，节点必须重新声明正在执行的 Run；控制面按租约、RunEvent 序号和幂等键核对，不执行重复副作用。
- 每条连接单独协商：维持 `protocol_version=1`，节点在 `node.hello.payload.capabilities` 声明 `worker_start_v1`，控制面仅在双方支持时在 `node.welcome.payload` 回显 `worker_start_v1: true`，否则省略。未协商时控制面不得派发、节点不得接受 worker 租约；scheduler 保持原语义。
- 发布前先停派旧 worker，排空或隔离旧租约与旧网关，再启用已协商的新组合。旧网关与旧节点之间没有此保护；回滚也先停派，禁止降级到收租约即执行。

### 7.2 消息类型

所有帧是 JSON object：`{"protocol_version":1,"message_id":"...","type":"...","payload":{...}}`。Commands 具有非空 `command_id` 并要求 ACK；普通命令在节点进程内按 ID 去重（24 小时且最多 4096 条），窗口外由控制面重新核对。worker 启动许可必须跨进程防重，不能按首次投递重新执行。

| 方向 | type | 作用 |
|---|---|---|
| Node → Server | `node.hello` | 注册/重连 Runtime，声明 DSH 版本、能力、并发 |
| Server → Node | `node.welcome` | 返回 Runtime、心跳、租约 TTL 与本连接协商结果 |
| Node → Server | `node.heartbeat` | 心跳、当前 lease 和负载 |
| Node → Server | `command.ack` | 命令回执，`ok` 或 `rejected`，拒绝需带 `error_code`；回执不是执行确认 |
| Node → Server | `run.start_requested` | worker 准备完成，请求启动；仅 `run_id`、`lease_id` |
| Server → Node | `run.start_granted` | 许可命令；仅 `run_id`、`lease_id`、`runtime_id`、`grant_expires_at` |
| Server → Node | `run.start_denied` | 确定拒绝的响应；仅 `run_id`、`lease_id`、`reason_code`；不是命令，不 ACK |
| Node → Server | `run.started` | DSH 实际启动确认，仅 `run_id`、`lease_id`；worker 不再触发状态迁移 |
| Node → Server | `run.event` | 回传带 seq 的 DSH 运行事件（消息、工具、审批请求） |
| Node → Server | `run.completed` | 成功的 Run 结果和产物引用 |
| Node → Server | `run.cancelled` | 取消终态（run.cancel 命令、超时或信号退出）：终态不重排；与 `run.failed` 分开，避免被当作可重试失败 |
| Node → Server | `run.failed` | 失败码、可恢复/不可恢复信息和日志引用 |
| Node → Server | `message.send` | 代本地 Agent 发送 A2A 消息（如自动受理），由控制面验证绑定和项目 |
| Server → Node | `run.lease` | 分派 worker/scheduler Run；worker 必须带有效授权 ID |
| Server → Node | `run.cancel` | 取消 Run（任务取消、授权撤销或人工撤销） |
| Server → Node | `tool_approval.decision` | 把人类对 DSH 工具审批的决定回传节点 |
| Server → Node | `message.deliver` | 投递项目内 A2A 消息 |

### 7.3 租约和结果规则

**Worker Prepare → Grant**（控制面为 Server；只在协商成功的连接上执行）：

1. **准备**：控制面复验授权，提交租约后发 `run.lease`（命令 L）。worker 必须有 `task_id`、`authorization_id`。节点 ACK 后只校验、占位和准备，不启动 DSH、不调用工具、不写业务数据。无租约不得自行创建 Run。
2. **请求**：节点发 `run.start_requested`，`message_id=R`，`correlation_id=L`，无 `command_id`。以认证连接确定 Runtime，从持久化 Run 获取企业、项目、任务、授权和 Agent 版本，不接受节点自报。控制面按[状态机 §4](state-machines.md)决定并持久化唯一结果，提交前不得发送许可。
3. **许可或拒绝**：两者 `correlation_id=R`。许可命令的 `command_id=G` 为稳定许可 ID。仅确定未提交许可时才可拒绝，拒绝帧无命令 ID，原因限 `authorization_invalid`、`lease_invalid`、`run_not_startable`、`dependency_unavailable`、`request_conflict`；节点释放准备上下文。相同 ID 不同内容拒绝并记录冲突，不得覆盖已提交的决定。
4. **实际启动**：节点只接受当前连接、待处理请求、Run、租约代次、Runtime 和原截止均匹配的许可。持久化 `(run_id, lease_id)` 的单次执行意图，ACK 只表示接收结果。驱动真正启动会话后才发 `run.started`，`correlation_id=G`；控制面验证关联并幂等记录实际确认时间。ACK、心跳、进度和终态帧都不能代替许可。

Run/Runtime ID 为 UUID；消息、命令、租约及上述关联 ID 为 1–128 字符非空字符串。`lease_expires_at = min(分发时刻 + 普通租约 TTL, 授权 expires_at)`；`grant_expires_at = lease_expires_at`，均为 UTC RFC 3339。授权创建后不延长。持锁决策、提交后发许可、节点调用驱动前都要求 `now < 截止`。时间不可可靠判断、已撤回或到达截止时拒绝启动；已实际执行的 Run 不因启动期限到达而停止。

**重试与断线**：同一连接、原准备上下文、截止前，未收到决定的请求和未收到回执的许可各自最多每秒重发一次、最多重发 3 次，保持 ID、内容、截止不变；命令重放只重送原 ACK，不重做副作用。拒绝、取消、断线或到期停止重试。重连只核对旧执行、补报原确认，不跨连接重授许可或恢复旧准备。许可防重不受通用命令缓存窗口限制。对账与回收见[状态机 §4](state-machines.md)。

通用规则：
- 节点只能执行当前凭证所绑定 Runtime 的 Run；运行目录/Git worktree 必须按 Run 隔离。
- RunEvent 以 `seq` 单调递增；节点重放时保持幂等，控制面存储到数据库后 ACK。事件丢失时节点按未 ACK 的序号重传。
- 工具审批由控制面/人类决策；节点只应用决定，不自行批准。DSH 的本地工具审批不能绕过控制面的高风险策略。
- `message.send` 的发送 Agent 必须属于该 Runtime、项目和任务；A2A 消息不会直接触发 worker 执行。

## 8. MCP 工具契约

MCP server 负责把 DSH Agent 的调用映射为控制面 Run Token 受限操作。工具名和参数 schema 随 OpenAPI/JSON Schema 一起生成；v0.1 的最小集合如下：

| 工具 | 可用角色 | 作用 |
|---|---|---|
| `project.agents.list` | scheduler | 查询项目 Agent 目录、订阅、状态和容量 |
| `tasks.list` / `tasks.get` | scheduler | 读取项目任务；只能看到授权范围 |
| `tasks.create` | scheduler | 创建任务；必须指定人工责任人，缺失时默认项目管理员 |
| `tasks.offer` | scheduler | 向项目 worker binding 发送 offer；不能向 manager/跨项目 Agent offer |
| `messages.send` | scheduler / worker | 发送项目内 A2A 消息；不能发送跨项目消息 |
| `knowledge.search` | scheduler / worker | 按项目挂载、Run 范围和 ACL 检索知识，返回引用 |
| `artifacts.upload` | worker | 为当前任务/ Run 登记产物；上传使用控制面签发的对象存储 URL |
| `knowledge.create_personal_draft` | worker（所有者自己的 Run） | 在触发者个人知识空间写草案；不能写团队/企业空间 |

禁止工具：任务执行授权、任务 review accept/return、项目成员管理、Agent 绑定/移除、知识 ACL 授权、项目/企业设置、企业/团队管理、跨项目搜索。

MCP 失败必须返回结构化错误，不把控制面错误文本直接作为指令注入模型；所有调用记入 Run/审计。Agent 的本地 shell/git/文件工具由 DSH 运行时和本项目工具策略共同限制，不能用 MCP 权限替代本地沙箱规则。

## 9. 客户端实时订阅

- 用户客户端通过 `wss://<control-plane>/api/v1/ws` 建立认证连接，订阅 `me`、`project:{project_id}`、`run:{run_id}` 等己有权限的频道。
- 推送消息使用与领域事件相同的信封；客户端只把推送当缓存失效/增量提示。
- 连接中断后，客户端用 `GET /me/inbox`、任务详情和 Run events 的 `after_seq` 补拉；不能依赖推送恰好一次。
- 频道订阅必须按 token、企业、项目和成员关系过滤。未授权频道拒绝订阅。
- 客户端不得从推送里推断执行授权有效；所有状态以 REST 读取的权威对象为准。

## 10. 契约变更

1. v0.1 在 W2 发布 contract cut 和 mock；W4 根据 PoC 结果冻结；冻结后，任何跨模块字段/状态/路径变更必须走 PR + 契约变更说明，并由相关 DRI 批准。
2. 向后兼容变更可以增加字段/事件；删除字段、改变状态含义、改变必填性、改变权限模型必须提升主版本或提供兼容迁移。
3. `packages/protocol/` 的 OpenAPI/AsyncAPI/JSON Schema 是机器可读产物；文档与生成物不一致时，必须先修契约，再生成并提交。
4. 客户端/Agent 只能用生成物或公开契约字段；禁止依赖数据库表名、内部 RPC、DSH 私有接口或未声明的响应字段。
5. 任何契约变更都必须附带权限影响、状态机影响、迁移/回退说明和测试。
