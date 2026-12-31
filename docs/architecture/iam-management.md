# 企业、团队与成员治理 API（A-04）

状态：A-04 W2 契约切片已实现（2026-12-21）。机器可读契约见
[`openapi.yaml`](../../packages/protocol/contracts/openapi/openapi.yaml)。
统一授权由 A-05 的 `AuthorizationService` 提供；A-04 路由已通过同一服务的 Query/Guard 语义执行权限，
不再维护独立的角色判定。

## 已实现范围

| 方法与路径 | 权限 | 说明 |
|---|---|---|
| `GET /api/v1/me` | 当前用户 | 返回用户、企业、active 团队成员摘要和可见项目摘要 |
| `GET /api/v1/enterprises/{enterprise_id}` | 企业成员 | 读取当前企业的名称、状态、设置和时间戳 |
| `PATCH /api/v1/enterprises/{enterprise_id}` | 企业 owner/admin | 修改企业 `name` 和完整 `settings`，需要 `Idempotency-Key` |
| `GET /api/v1/enterprises/{enterprise_id}/users` | 企业成员 | 游标分页列出企业用户目录（含状态和角色） |
| `PATCH /api/v1/enterprises/{enterprise_id}/users/{user_id}` | 企业 owner/admin | 修改企业用户角色/启用状态；必须保留至少一个 active owner；禁用 active 用户前通过项目域用户停用守卫校验有效项目管理员/Manager Owner，需要 `Idempotency-Key` |
| `GET /api/v1/enterprises/{enterprise_id}/teams` | 企业成员 | 游标分页列出企业团队 |
| `POST /api/v1/enterprises/{enterprise_id}/teams` | 企业 owner/admin | 创建团队并自动把创建者设为团队 owner，需要 `Idempotency-Key` |
| `PATCH /api/v1/teams/{team_id}` | 团队 owner/admin | 修改团队名称/状态，需要 `Idempotency-Key` |
| `GET /api/v1/teams/{team_id}/members` | 团队成员 | 游标分页列出团队成员及其用户摘要 |
| `POST /api/v1/teams/{team_id}/members` | 团队 owner/admin | 添加同一企业内的活跃用户，需要 `Idempotency-Key` |
| `PATCH /api/v1/teams/{team_id}/members/{user_id}` | 团队 owner/admin | 修改团队角色，需要 `Idempotency-Key` |
| `DELETE /api/v1/teams/{team_id}/members/{user_id}` | 团队 owner/admin | 移除团队成员，需要 `Idempotency-Key` |
| `GET /api/v1/enterprises/{enterprise_id}/audit-events` | 企业 owner/admin | 游标分页读取企业治理审计记录 |

`team_id` 或成员路径中的目标用户若属于其他企业，统一按 `404 not_found` 处理，避免泄漏资源存在性；同一企业内的团队成员权限不足返回 `403 forbidden`。企业管理员不会自动获得团队内容/成员列表权限，必须成为该团队成员。

`GET /api/v1/me` 的 `teams` 来自当前用户的 active 团队关系，按团队创建时间稳定排序。`projects` 的
契约字段已定义，但 C-02 的表和实现尚未落地；A-04 目前返回空数组，不能伪造项目权限，C 项目模型合并
后再接入。其他角色的可见项目摘要也必须先由 C 的项目成员关系确认。

## 数据模型

- `iam.users`：企业用户已有 `enterprise_role` 和 `status` 字段；用户目录接口不暴露 OIDC subject/令牌。
- `iam.teams`：企业内团队，唯一 `(enterprise_id, slug)`；`status` 为 `active`/`archived`。
- `iam.team_memberships`：团队成员关系，唯一 `(team_id, user_id)`；`role` 为 `owner`/`admin`/`member`。
- `platform.audit_events`：只追加的企业治理审计记录。
- `platform.idempotency_keys`：按企业、actor、scope 和 key 唯一保存的幂等结果。

迁移：[`0004_iam_teams_memberships.py`](../../apps/control-plane/migrations/versions/0004_iam_teams_memberships.py)、
[`0005_platform_audit_idempotency.py`](../../apps/control-plane/migrations/versions/0005_platform_audit_idempotency.py)。

## 幂等

A-04 写接口必须带 `Idempotency-Key`（1–255 字符）：

- 同一 enterprise、用户、接口 scope、key 且请求体相同：返回首次成功响应，不重复执行写操作；
- 同一 scope、key 但请求体不同：返回 `409 idempotency_conflict`；
- 幂等记录与业务变更、审计写入处于同一数据库事务；幂等记录的保留 TTL 暂为 24 小时；
- 未成功的请求不会留下可重放的幂等结果。

scope 包含资源路径（例如 `team.members.update:{team_id}:{user_id}`），因此不同端点的同名字符串是独立幂等域。本轮新增的写接口使用 `enterprise.users.update:{enterprise_id}:{user_id}` 和 `team.update:{team_id}` scope。A-08 已提供通用的过期幂等记录清理和 outbox/审计基础，见[平台公共基础](platform-common.md)。

## 分页

列表接口接受 `limit`（1–200，默认 50）和 `cursor`。排序：

- 团队：`(created_at, id)` 升序；
- 企业用户：`(created_at, id)` 升序；
- 团队成员：`(created_at, id)` 升序；
- 审计事件：`(occurred_at, id)` 升序。

当前 `next_cursor` 是十进制偏移量；客户端应将其视为不透明字符串，不要依赖具体格式。

## 审计动作

A-04 写操作在同一事务内向 `platform.audit_events` 追加记录，`result=success`：

- `enterprise.updated`
- `enterprise.user_updated`
- `team.created`
- `team.updated`
- `team.member_added`
- `team.member_role_changed`
- `team.member_removed`

幂等重放不会重复执行操作，也不会重复写审计记录。审计行通过已有 API 只读查询，没有修改/删除接口。

## 用户禁用与跨模块有效管理员保护

- **有效用户/有效项目管理员定义**：`iam.users.status == "active"` 是唯一标准。项目成员行仍存在但
  对应用户为 `disabled` 时，该成员不计为有效项目 owner/admin；归档项目不参与禁用保护。
- `PATCH /api/v1/enterprises/{enterprise_id}/users/{user_id}` 将 active 用户改为 `disabled` 前，
  调用 A 在 `modules/iam/offboarding.py` 定义的事务性端口 `UserOffboardingGuard`：
  `find_disable_blockers(session, *, enterprise_id, user_id)` 返回阻塞该用户的 active 项目列表
  （`OffboardingBlocker(project_id, reason)`），原因包括最后一名有效项目 owner/admin 与仍为 active
  manager binding 的所有者（未换绑）。存在任一阻塞时 IAM 返回 `409 state_conflict`，错误消息要求先
  转交项目管理员或换绑 manager，`details.blockers` 列出 `project_id`/`reason`；用户状态不变。
- 守卫未挂载或项目域返回依赖不可用时 fail-closed：禁用返回 `503 dependency_unavailable`，不能以
  “无项目”放行。C 提供真实适配器，由应用装配层传入 `create_app(user_offboarding_guard=adapter)`。
  未接入真实适配器、未完成联调前不得单独发布该禁用流程，禁止注入空实现。IAM 不直接查询 `work`/`agent` 表。
- 共用调用方 `AsyncSession`，锁保持至事务结束。顺序：用户（按 ID 升序）→ 团队（如需）→ 项目
  （按 ID 升序）→ 任务。IAM 锁定目标用户和企业 active owner（`FOR NO KEY UPDATE`），刷新状态，
  先拦截最后一名企业 owner 的降级/禁用，再由适配器锁相关 active 项目并重新查询成员及绑定。
- C 创建项目、增加成员、升为管理员或换绑 manager 前，先一次性调用
  `kyfab.modules.iam.offboarding.lock_active_project_users(session, enterprise_id=..., user_ids=[...])`，
  包含创建者及所有新责任人，使用 `FOR SHARE` 检查本企业 active 状态；不能在已持有项目锁后补锁用户。
  若禁用先提交，等待方重查失败；若赋权先提交，禁用方在取得用户锁后才能扫描项目，能看到新职责。
  纯移除、降权仍先锁项目，在锁内读取最新有效用户状态，不能再反向获取用户写锁。
- 已为 disabled 或本次只修改 `enterprise_role` 时不触发项目停用守卫。

## 尚未纳入本切片

以下能力在计划中与企业管理相邻，但当前 X-01 A 契约尚未定义请求/响应形状，因此没有自行发明：

- 企业用户搜索/筛选（当前只提供分页目录）
- 更丰富的团队设置（当前 `PATCH /teams/{team_id}` 只支持 name/status）
- 团队删除 API（通过状态字段归档）
- 最后一名团队 owner 保护的进一步策略（企业 active owner 保护已实现）
- 配额/通知的领域 hook 与后续 A-14 管理 API

这些需要与 B/C/D 消费方确认后续范围，再进入后续 A-04/A-14 工作。
