# 权限查询与授权守卫（A-05）

状态：A-05 核心 Query/Guard 已实现（2026-12-21）。本文件定义权限 Query 的公开契约和 Guard 必须遵守的语义。
机器可读定义见
[`openapi.yaml`](../../packages/protocol/contracts/openapi/openapi.yaml) 的
`PermissionQuery` / `PermissionDecision` 及 `POST /api/v1/authz/query`。

## 1. 权限决策接口

`POST /api/v1/authz/query` 对**当前 Bearer 会话对应的 actor**计算一个动作的权限。请求体不能指定
另一个 actor、企业或成员身份；身份与企业永远从会话解析。接口只读，不改变资源，不需要
`Idempotency-Key`，可以安全重试。

```json
{
  "action": "team.member.manage",
  "resource": {
    "type": "team",
    "id": "0193f60f-0600-7a57-a6d6-b93353d0694c"
  }
}
```

```json
{
  "allowed": true,
  "action": "team.member.manage",
  "resource": {
    "type": "team",
    "id": "0193f60f-0600-7a57-a6d6-b93353d0694c"
  },
  "reason": "team_role",
  "role": "owner"
}
```

- `allowed` 是决策结果；`allowed=false` 仍是正常的 `200` 响应，不是错误。
- `reason` 表示授权依据：`enterprise_role`、`team_role`、`project_role`、`resource_owner`、
  `resource_grant`、`task_responsibility`、`run_scope` 或默认拒绝 `deny_by_default`。
- `role` 仅表示命中的角色，可为 `owner/admin/member/viewer`；非角色依据或拒绝时为 `null`。
- `action` 是小写点分隔的动作名；未知但格式合法的动作按 `deny_by_default` 拒绝。
- 请求结构非法返回 `400 validation_failed`；未认证返回 `401`；**不属于当前企业的资源**或不存在的
  资源返回 `404 not_found`。同企业内没有权限的资源应返回 `200 allowed=false`。
- 资源类型包括但不限于 `enterprise`、`team`、`project`、`agent`、`runtime`、`task`、`run`、
  `knowledge_space`、`collection`、`document`、`artifact`。资源的具体语义由拥有它的领域切片定义。

> 该 Query 仅用于 UI 状态和服务端诊断，不是授权凭证。任何写接口在提交前都必须用同一套策略重新做
> **服务端 Guard**；不能依赖客户端先前拿到的 `allowed=true`，也不能以 UI 隐藏按钮代替权限校验。
> Guard 失败返回 `403 forbidden`；跨企业/不存在按 `404 not_found` 处理。

## 2. 授权语义

1. 用户必须处于 `active`；企业也必须处于 `active`。`User.status == "active"` 是有效用户的唯一标准，
   被禁用用户的残留成员关系不能作为项目管理员/owner 计数。企业是硬隔离边界。
2. 资源必须先解析到调用者所属企业；不能通过请求体、query、路径伪造 `actor`、`enterprise_id` 或
   成员身份。
3. **企业角色**控制企业治理；**团队角色**控制团队成员、团队项目和团队知识；**项目角色**控制项目
   内容与动作。三个角色域相互独立，不会因为拥有上级角色自动获得下级资源权限。
4. 项目角色为 `owner/admin/member/viewer`。`viewer` 只读；`owner/admin` 是项目管理员。
5. 资源所有权、显式资源授权与任务人工责任人属于独立依据。资源所有者若同时缺少项目成员资格，
   仍不能借此读取项目内容；执行工作 Agent 时还要满足项目角色、绑定范围、Runtime 所有权和当次
   人工执行授权的交集。
6. 企业管理员不会自动读取团队知识库、项目任务或 Run 内容；项目管理员不会自动拥有企业或团队
   管理权限。拥有权限也不代表可以修改另一用户的 Agent 定义；安全停用等例外必须单独定义并审计。
7. Agent actor 使用 A-06 契约定义的服务身份/Run Token 上下文，不能伪造为用户 actor。其权限不超过
   所有者、项目绑定及 Run scope 的交集。
8. 不存在任何匹配规则时拒绝，不能默认放行。

## 3. 初始动作目录（A-owned）

下表是本切片发布的基础动作；B/C 在其域契约中新增动作时必须沿用同一命名并补齐资源类型和允许
角色。动作是资源上的许可，不是“页面按钮”或身份。

| 动作 | 资源 | 允许的企业/团队/项目关系 |
|---|---|---|
| `enterprise.read` | `enterprise` | 企业 active 成员 |
| `enterprise.manage` | `enterprise` | 企业 owner/admin |
| `enterprise.user.manage` | `enterprise` | 企业 owner/admin |
| `enterprise.audit.read` | `enterprise` | 企业 owner/admin |
| `team.create` | `enterprise` | 企业 owner/admin |
| `team.manage` | `team` | 团队 owner/admin |
| `team.member.read` | `team` | 团队成员 |
| `team.member.manage` | `team` | 团队 owner/admin |
| `runtime_registration_token.create` | `user` / `team` | 用户只能为自己创建；团队 owner/admin 或企业 owner/admin |
| `project.read` | `project` | 项目成员（含 viewer） |
| `project.manage` | `project` | 项目 owner/admin |
| `project.member.manage` | `project` | 项目 owner/admin |
| `project.agent.read` | `project` | 项目成员（含 viewer） |
| `project.agent.manage` | `project` | 项目 owner/admin |
| `project.task.read` | `project` | 项目成员（含 viewer） |
| `project.task.create` | `project` | 项目成员 |
| `project.task.approve` | `task` | 人工责任人；项目 owner/admin |
| `project.task.cancel` | `task` | 人工责任人；项目 owner/admin |
| `project.audit.read` | `project` | 项目 owner/admin |
| `project.knowledge.manage` | `project` | 项目 owner/admin 或目标集合的知识管理员 |
| `agent.read` | `agent` | Agent 所有者或项目目录中的可见成员 |
| `agent.manage` | `agent` | Agent 所有者 |
| `runtime.manage` | `runtime` | Runtime 所有者 |
| `run.read` | `run` | 所属项目成员 |
| `run.cancel` | `run` | 任务人工责任人；项目 owner/admin |

这张表是初始语义，不是穷举：B/C 新增动作时应由 X-01 评审并在消费方使用前发布；没有发布的自定义
动作应在 Query 中按 `deny_by_default` 拒绝。

## 4. Guard 实现约束

- 同一套策略必须同时服务 Query 和所有写路径的 Guard；不能复制第二套角色判断。
- Guard 使用**当前**成员关系、角色、资源状态和授权记录重新计算；Query 的历史结果不是凭证。
- 列表与检索接口要在查询条件中按同一策略过滤，不能先取全量再只在响应层隐藏。列表过滤的实现
  可以使用 A-05 的项目权限原语，但对外仍返回经过过滤的结果。
- 授权失败必须记录审计；Query 本身不生成领域审计，不改变状态。
- 角色变更、成员移除、Runtime 失效、授权撤销和项目归档后，后续 Guard 必须立即按新状态拒绝。

## 5. 已实现范围

- `POST /api/v1/authz/query`：按当前会话 actor 返回 `PermissionDecision`。
- `AuthorizationService`：同时提供 `query`、`require`（Guard）及资源对象版本的企业/团队判定。
- 企业动作：`enterprise.read`、`enterprise.manage`、`enterprise.user.manage`、
  `enterprise.audit.read`、`team.create`；团队动作：`team.manage`、`team.member.read`、
  `team.member.manage`、`runtime_registration_token.create`；用户动作：
  `runtime_registration_token.create`（仅本人）。
- A-04 的写接口已经改用同一授权服务做服务端 Guard，不再维护第二套角色判断。
- 项目角色原语已落在 `modules/iam/authorization.py` 的 `project_role_allows`，覆盖纯角色投影；
  项目成员表、任务人工责任人、资源所有权和 Run scope 的完整资源解析待 C/B 模型落地后接入。

## 6. 尚未纳入

当前资源解析实现只覆盖 A 已拥有的 `enterprise` 与 `team`。项目、Agent、Runtime、Task、Run 和知识
资源的数据库模型/解析器仍由各自领域任务实现，不能假装已授权；在它们接入前，这些资源类型的查询
返回 `404 not_found`，不要以 `allowed=true` 之外的方式绕过。批量 Query、完整越权测试矩阵和
A-06 的 Run Token claims 校验也仍在 W3–9 的实现窗内完成。
