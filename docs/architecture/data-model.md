# 数据模型（Phase 1）

> 状态：v0.1  
> 数据库：PostgreSQL 17 + pgvector；遵循 [开发规范](../engineering/development-standards.md) 和 [状态机](state-machines.md)。  
> 本文定义逻辑实体和关键约束；最终迁移脚本由 Alembic 维护，迁移前必须评审。

## 1. 约定

- ID 使用 UUIDv7（字符串形式）；时间使用 `timestamptz`，统一 UTC。
- 所有租户实体带 `enterprise_id`；所有项目工作对象同时带 `project_id`。即使可由外键推导，也保留这些列为授权、索引和行级安全服务。
- 一个 `User` 属于且只属于一个 `Enterprise`；不使用企业外的全局业务 User。
- 团队不是独立租户；项目归属一个团队，项目成员可以跨团队。
- 状态字段使用带 CHECK 约束的文本枚举，不使用 PostgreSQL ENUM，以便向前迁移。
- 核心字段用显式列；JSONB 仅用于稳定的范围、配置和载荷（例如任务授权范围、订阅标签、事件 payload）。
- 业务删除以归档/状态为主；审计、Run 历史、消息和审批不得物理删除。
- 跨模块不能直接读写对方表；表所属 schema 和模块边界如下。

## 2. 关系概览

```text
Enterprise
├─ User (enterprise-scoped)
├─ Team ── TeamMembership ── User
│  └─ Project ── ProjectMembership ── User
│       ├─ Task ── TaskAcceptance
│       │    ├─ TaskExecutionAuthorization
│       │    └─ Run ── RunEvent / RunToolApproval
│       ├─ ProjectAgentBinding ── Agent / AgentVersion
│       ├─ Message
│       ├─ Artifact
│       └─ ProjectKnowledgeMount ── KnowledgeCollection
├─ Agent ── AgentVersion
├─ Runtime
├─ KnowledgeSpace
│  └─ KnowledgeCollection
│       ├─ KnowledgeDocument ── KnowledgeDocumentRevision ── KnowledgeChunk
│       ├─ KnowledgeGrant
│       └─ KnowledgeCollectionSnapshot ── SnapshotRevision
└─ KnowledgeSpace (owner = enterprise)

User ── KnowledgeSpace (owner = user)
User ── Agent (owner_user_id)
```

关系规则：

- `ProjectAgentBinding` 是项目与 Agent/版本之间的关系，不是 Agent 的所有权变更。
- `TaskExecutionAuthorization` 属于任务；`Run` 属于任务或项目调度上下文。
- `TaskAcceptance` 是一次 offer/受理记录；历史保留，当前记录通过状态和唯一约束管理。
- 项目知识挂载指向知识集合，不复制文档；个人知识空间不能被项目挂载。

## 3. Schema 所有权

| Schema | 模块 | 表范围 |
|---|---|---|
| `iam` | 企业/团队/IAM | enterprises、users、teams、team_memberships、auth_transactions、login_tickets、auth_sessions、runtime_registration_tokens、service_token_revocations |
| `work` | 项目/任务 | projects、project_members、tasks、task_acceptances、task_execution_authorizations、comments、artifacts |
| `agent` | Agent 平台 | agents、agent_versions、runtimes、project_agent_bindings、project_agent_subscriptions |
| `runtime` | 调度与执行 | runs、run_events、tool_approvals |
| `messaging` | Agent 通信 | messages |
| `knowledge` | 知识库 | spaces、collections、documents、revisions、chunks、grants、snapshots、project_knowledge_mounts |
| `platform` | 平台 | audit_events、outbox_events、idempotency_keys、notifications、quota_policies |

## 4. 实体定义

### 4.1 IAM

| 实体 | 关键字段 | 约束/说明 |
|---|---|---|
| `iam.enterprises` | `id`、`name`、`slug`、`status`、`settings`、`created_at`、`updated_at` | `slug` 唯一；租户最高边界 |
| `iam.users` | `id`、`enterprise_id`、`oidc_issuer`、`oidc_subject`、`email`、`display_name`、`enterprise_role`、`status`、`created_at`、`updated_at` | 属于唯一企业；`enterprise_role` 为 owner/admin/member；唯一 `(enterprise_id, oidc_issuer, oidc_subject)` |
| `iam.teams` | `id`、`enterprise_id`、`name`、`slug`、`status`、`created_at` | 唯一 `(enterprise_id, slug)`；不允许嵌套团队 |
| `iam.team_memberships` | `id`、`enterprise_id`、`team_id`、`user_id`、`role`、`created_at` | 唯一 `(team_id, user_id)`；role 为 owner/admin/member |
| `iam.auth_transactions` | `id`、`enterprise_id`、`state_hash`、`nonce`、`code_verifier`、`oidc_redirect_uri`、`desktop_redirect_uri`、`client_state`、`expires_at`、`consumed_at`、`created_at` | 一次性 OIDC 登录事务；只存 `state` 的哈希；短 TTL |
| `iam.login_tickets` | `id`、`ticket_hash`、`enterprise_id`、`user_id`、`expires_at`、`consumed_at`、`created_at` | 桌面深链的一次性 ticket；只存哈希 |
| `iam.auth_sessions` | `id`、`enterprise_id`、`user_id`、`access_token_hash`、`refresh_token_hash`、`access_expires_at`、`refresh_expires_at`、`revoked_at`、`created_at`、`rotated_at` | 不透明 access/refresh token 只存 SHA-256 哈希；刷新时轮换，logout 撤销 |
| `iam.runtime_registration_tokens` | `id`、`enterprise_id`、`owner_type`、`owner_id`、`token_hash`、`created_by_user_id`、`created_at`、`expires_at`、`consumed_at` | 只存 token 哈希；一次性短时使用；`token_hash` 唯一 |
| `iam.service_token_revocations` | `jti`、`enterprise_id`、`token_use`、`revoked_at`、`reason` | 吊销 Node credential / Run Token 的 `jti`；验证时查询 |

`iam.users` 是企业内业务用户；OIDC 只提供认证身份，不拥有 Agent 或知识。没有独立的 `EnterpriseMembership` 业务实体。

企业 SSO 的自动供给配置位于 `iam.enterprises.settings.sso`：
`allowed_email_domains` 是允许的邮箱域名列表，`auto_provision` 默认为
`true`。只有邮箱已验证且域名允许时才可新建 `member`；已有绑定用户保留其
企业角色。桌面 OIDC 登录和会话细节见
[认证设计](authentication.md)。

### 4.2 Project、任务和授权

| 实体 | 关键字段 | 约束/说明 |
|---|---|---|
| `work.projects` | `id`、`enterprise_id`、`team_id`、`name`、`description`、`status`、`state_version`、`settings`、`created_by_user_id`、`created_at`、`updated_at` | 必须属于同企业团队；status 为 active/archived，归档不可逆（`archived → active` 禁止，409）；`state_version` 初始 1，`PATCH` 带 `expected_version`，不匹配 409 `state_conflict`，仅真实变更递增。C-02 起另带 `manager_agent_id`、`manager_agent_version_id`、`manager_binding_id` 三个 manager 引用预留列（无外键，尚未建真实 binding 行）：绑定行在 `agent.project_agent_bindings`（表与领域服务归 B），C-03 落真实 binding 行时沿用 `manager_binding_id` 作为该 binding 主键（存量预留项目按 C-03 补绑方案处理，见 state-machines.md §9.6） |
| `work.project_members` | `id`、`enterprise_id`、`project_id`、`user_id`、`role`、`created_at` | 唯一 `(project_id, user_id)`；role 为 owner/admin/member/viewer；至少一个 owner/admin |
| `work.tasks` | `id`、`enterprise_id`、`project_id`、`parent_task_id`、`human_owner_id`、`created_by_type`、`created_by_id`、`assignee_type`、`assignee_id`、`title`、`description`、`status`、`state_version`、`offer_expires_at`、`created_at`、`updated_at` | `human_owner_id` 必填且为项目成员；status 见 Task 状态机；`created_by` 为用户或 manager Agent；assignee 为用户或 worker Agent |
| `work.task_acceptances` | `id`、`enterprise_id`、`project_id`、`task_id`、`actor_type`、`actor_id`、`mode`、`status`、`offered_at`、`expires_at`、`accepted_at`、`declined_at`、`reason`、`created_at`、`updated_at` | 当前 `offered`/`accepted` 每个任务最多一条；mode 为 auto/manual；历史记录保留 |
| `work.task_execution_authorizations` | `id`、`enterprise_id`、`project_id`、`task_id`、`acceptance_id`、`worker_agent_id`、`agent_version_id`、`status`、`state_version`、`scope`、`budget`、`expires_at`、`decided_by_user_id`、`decided_at`、`consumed_at`、`revoked_at`、`created_at` | 只针对 worker Agent；每个任务最多一条 pending/approved；status 见授权状态机 |
| `work.comments` | `id`、`enterprise_id`、`project_id`、`task_id`、`author_type`、`author_id`、`body`、`parent_id`、`created_at`、`updated_at` | 评论属于任务；作者为用户或项目内 Agent；不授予权限 |
| `work.artifacts` | `id`、`enterprise_id`、`project_id`、`task_id`、`run_id`、`name`、`version`、`storage_key`、`sha256`、`size`、`mime_type`、`source_type`、`source_url`、`created_by_type`、`created_by_id`、`created_at` | 不可变版本；`run_id` 可空（人工上传）；产物访问随项目 |

`projects.settings` 推荐字段（JSON Schema 校验）：`offer_ttl_seconds`、`execution_authorization_ttl_seconds`、`max_active_worker_runs`（固定为 1 的产品规则另见状态机）、`auto_accept_allowed`、`tool_approval_ttl_seconds`。

### 4.3 Agent 与 Runtime

| 实体 | 关键字段 | 约束/说明 |
|---|---|---|
| `agent.agents` | `id`、`enterprise_id`、`owner_user_id`、`name`、`description`、`status`、`created_at`、`updated_at` | owner 为企业内用户；Agent 归属用户；无企业级注册中心表；status 为 active/paused/archived |
| `agent.agent_versions` | `id`、`enterprise_id`、`agent_id`、`version_no`、`runtime_id`、`instructions`、`skills`、`model_ref`、`config`、`dsh_version`、`created_by_user_id`、`created_at` | 版本不可变；唯一 `(agent_id, version_no)`；不保存模型密钥 |
| `agent.runtimes` | `id`、`enterprise_id`、`owner_type`、`owner_id`、`kind`、`name`、`dsh_version`、`os`、`architecture`、`capabilities`、`status`、`last_seen_at`、`registered_at` | owner 为用户或团队；user owner 必须是项目成员才可使用；team runtime 只服务该团队项目；在线状态由心跳推导 |
| `agent.project_agent_bindings` | `id`、`enterprise_id`、`project_id`、`agent_id`、`agent_version_id`、`owner_user_id`、`role`、`status`、`auto_accept`、`max_concurrent_runs`、`created_by_user_id`、`created_at`、`updated_at`、`removed_at` | role 为 manager/worker；唯一未移除 `(project_id, agent_id)`；每个 active 项目有且只有一个 active manager；manager owner 必须为项目管理员；worker owner 必须为项目成员；manager 不允许 paused |
| `agent.project_agent_subscriptions` | `id`、`enterprise_id`、`binding_id`、`topic`、`created_at` | 唯一 `(binding_id, topic)`；调度服务按项目目录和 topic 匹配工作 Agent |

`ProjectAgentBinding` 的 `owner_user_id` 与 Agent 所有者必须一致；可在应用层校验并加数据库触发器/约束作为防御。绑定版本固定，升级版本需要显式更新或重新绑定，不能在 Run 中途变化。

### 4.4 Run、工具审批和消息

| 实体 | 关键字段 | 约束/说明 |
|---|---|---|
| `runtime.runs` | `id`、`enterprise_id`、`project_id`、`kind`、`task_id`、`authorization_id`、`project_agent_binding_id`、`agent_id`、`agent_version_id`、`runtime_id`、`status`、`trigger_type`、`triggered_by_type`、`triggered_by_id`、`lease_id`、`lease_expires_at`、`heartbeat_at`、`failure_code`、`created_at`、`started_at`、`ended_at` | worker 必须有 task_id 和 authorization_id；scheduler 必须无 task/authorization 并绑定 active manager；唯一 `authorization_id`（一次授权最多一个 worker Run）；worker 每任务最多一个 active Run（部分唯一索引） |
| `runtime.run_events` | `id`、`enterprise_id`、`project_id`、`run_id`、`seq`、`type`、`payload`、`created_at` | 唯一 `(run_id, seq)`；只追加 |
| `runtime.tool_approvals` | `id`、`enterprise_id`、`project_id`、`run_id`、`tool_call_id`、`tool_name`、`request_payload`、`status`、`expires_at`、`decided_by_user_id`、`decided_at`、`created_at` | status 为 pending/approved/rejected/expired/cancelled；审批人必须是人类且具有项目权限 |
| `messaging.messages` | `id`、`enterprise_id`、`project_id`、`task_id`、`sender_type`、`sender_id`、`recipient_agent_id`、`type`、`protocol_version`、`idempotency_key`、`correlation_id`、`causation_id`、`seq`、`payload`、`status`、`created_at`、`delivered_at`、`acked_at`、`expires_at` | 项目内消息；接收方是项目 Agent；唯一 `(project_id, seq)` 和 `(project_id, sender_type, sender_id, idempotency_key)`；禁止跨项目 |

`Run` 中的 `project_agent_binding_id` 记录执行时的项目角色绑定；Agent version、Runtime 和 DSH 版本必须在 Run 上可追溯。队列/调度实现不得以内存中的绑定状态代替该记录。

### 4.5 知识

| 实体 | 关键字段 | 约束/说明 |
|---|---|---|
| `knowledge.spaces` | `id`、`enterprise_id`、`owner_type`、`owner_id`、`name`、`created_at` | owner_type 为 enterprise/team/user；一个个人只有一个有效的个人空间；无项目空间 |
| `knowledge.collections` | `id`、`enterprise_id`、`space_id`、`name`、`access_mode`、`created_by_user_id`、`created_at`、`updated_at` | access_mode 为 owner_scope/restricted；权限继承空间所有权；个人空间不可挂载项目 |
| `knowledge.grants` | `id`、`enterprise_id`、`collection_id`、`grantee_type`、`grantee_id`、`permission`、`created_by_user_id`、`created_at` | grantee_type 为 user/team；permission 为 read；用于受限集合的显式授权 |
| `knowledge.documents` | `id`、`enterprise_id`、`collection_id`、`title`、`status`、`current_revision_id`、`created_by_type`、`created_by_id`、`created_at`、`updated_at` | status 为 active/archived；current_revision 必须属于该文档 |
| `knowledge.document_revisions` | `id`、`enterprise_id`、`document_id`、`revision_no`、`source_type`、`storage_key`、`sha256`、`state`、`created_by_type`、`created_by_id`、`created_at` | state 为 draft/processing/ready/failed；版本不可变；唯一 `(document_id, revision_no)` |
| `knowledge.chunks` | `id`、`enterprise_id`、`revision_id`、`ordinal`、`content`、`token_count`、`embedding`、`metadata` | 唯一 `(revision_id, ordinal)`；向量列由 pgvector 管理；只有 ready 修订可被检索 |
| `knowledge.collection_snapshots` | `id`、`enterprise_id`、`collection_id`、`label`、`created_by_user_id`、`created_at` | 不可变集合快照 |
| `knowledge.snapshot_revisions` | `id`、`enterprise_id`、`snapshot_id`、`document_id`、`revision_id` | 唯一 `(snapshot_id, document_id)`；用于项目固定版本挂载 |
| `knowledge.project_knowledge_mounts` | `id`、`enterprise_id`、`project_id`、`collection_id`、`version_mode`、`snapshot_id`、`status`、`created_by_user_id`、`created_at`、`revoked_at` | version_mode 为 latest/pinned；pinned 必须有 snapshot；只允许企业/团队集合；唯一 active `(project_id, collection_id)` |

项目挂载是授权而不是复制：删除/撤销挂载不会删除原集合；已生成的产物和引文版本继续保留。个人 Agent 生成的 drafts 不参与项目挂载，除非所有者按既有流程发布到团队/企业或显式授权进入某个 Run。

### 4.6 平台

| 实体 | 关键字段 | 约束/说明 |
|---|---|---|
| `platform.audit_events` | `id`、`enterprise_id`、`team_id`、`project_id`、`actor_type`、`actor_id`、`action`、`resource_type`、`resource_id`、`result`、`metadata`、`occurred_at` | 只追加；不能通过业务 API 修改/删除 |
| `platform.outbox_events` | `id`、`enterprise_id`、`aggregate_type`、`aggregate_id`、`type`、`version`、`actor_type`、`actor_id`、`payload`、`occurred_at`、`published_at`、`attempts`、`last_error` | 与业务写入同事务；Worker 消费并幂等发布 |
| `platform.outbox_checkpoints` | `name`、`last_event_id`、`updated_at` | 每个消费者的具名 outbox cursor；与通知投影同事务推进 |
| `platform.idempotency_keys` | `id`、`enterprise_id`、`actor_type`、`actor_id`、`scope`、`key`、`request_hash`、`response_status`、`response_body`、`created_at`、`expires_at` | 唯一 `(enterprise_id, actor_type, actor_id, scope, key)` |
| `platform.notifications` | `id`、`enterprise_id`、`user_id`、`type`、`payload`、`dedupe_key`、`source_event_id`、`created_at`、`read_at` | 收件箱投影；唯一 `(enterprise_id, user_id, dedupe_key)`；不替代任务/审批记录 |
| `platform.quota_policies` | `id`、`enterprise_id`、`scope_type`、`scope_id`、`key`、`value`、`updated_by_user_id`、`updated_at` | scope 为企业/团队/用户；有效配额取层级限制的最小值；具体默认值见方案 9.5 |

## 5. 关键数据库约束和索引

### 5.1 必须由数据库/事务保证

1. **企业隔离**：所有租户表 `enterprise_id` 非空；项目表/工作表的 `project_id` 必须指向同企业项目。
2. **项目有一个团队**：`projects.team_id` 非空。
3. **Manager 有且仅有一个**：部分唯一索引 `(project_id) WHERE role = 'manager' AND status = 'active'` 防重复；active 项目在创建/替换事务中必须保证恰好一个 active manager，不能通过 API 删除 manager binding。
4. **同一 Agent 不重复入驻**：部分唯一索引 `(project_id, agent_id) WHERE status <> 'removed'`。
5. **角色互斥**：同一项目同一 Agent 不能同时有 manager/worker 活跃绑定；由唯一绑定和业务检查共同保证。
6. **一个任务一个当前受理**：部分唯一索引 `task_acceptances (task_id) WHERE status IN ('offered','accepted')`。
7. **一个任务一个待决/已批准授权**：部分唯一索引 `task_execution_authorizations (task_id) WHERE status IN ('pending','approved')`。
8. **一个任务一个活跃 worker Run**：部分唯一索引 `runtime.runs (task_id) WHERE kind = 'worker' AND status IN ('queued','leased','running','waiting_approval')`。
9. **一次授权一个 worker Run**：`runtime.runs.authorization_id` 对 worker Run 唯一。
10. **权限/所有者**：`Task.human_owner_id`、binding owner、Runtime owner 的项目成员关系由授权事务校验；数据库可用 FK/约束和行级安全加强。
11. **消息项目隔离**：消息必须有项目 ID；发送/接收 Agent 必须属于项目目录。
12. **知识范围**：项目挂载不得引用个人空间；项目挂载与源集合必须在同一企业。

### 5.2 必要索引

- 任务：`(project_id, status)`、`(project_id, human_owner_id, status)`、`(project_id, assignee_type, assignee_id)`。
- Run：`(project_id, status)`、`(runtime_id, status)`、`(task_id)`（活跃 worker 部分索引）、`(authorization_id)` 唯一。
- 事件：`run_events (run_id, seq)` 唯一；`outbox_events (published_at, id)`。
- 消息：`(project_id, seq)`、`(recipient_agent_id, status)`、幂等键唯一。
- 知识：文档 `(collection_id, status)`；修订 `(document_id, revision_no)`；Chunk `(revision_id, ordinal)`；向量使用 pgvector HNSW/IVFFlat 索引，全文检索使用 GIN。
- 审计：`(enterprise_id, occurred_at)`、`(project_id, occurred_at)`、按 actor/resource。
- 配额统计：在事务内按企业/用户/项目计数，必要处使用事务级 advisory lock，避免并发超额。

## 6. 事务边界和一致性

- 创建项目 + 项目管理员成员 + 调度 Agent binding 必须同一事务完成；不能产生没有 manager 的 active 项目。（目标态规则，C-03 落真实绑定后强制；C-02 阶段先持久化项目、`role=owner` 成员行与 manager 预留引用，跨任务闭合条件见 `state-machines.md` §9.6 OI-1。）
- 任务状态迁移、`state_version` 递增、当前 acceptance/authorization 变更和 outbox 写入同一事务。
- 工作 Run 创建与授权批准必须可以追溯；创建成功后才发 `run.created`。
- 成员移出项目、binding 失效、任务释放/重新分配、授权作废和 worker Run 取消需要按一个业务用例处理，不能在客户端分多次“猜测”状态。
- 配额检查与创建/入驻写入同一事务；使用数据库约束或锁定避免并发超标。
- 业务表不做跨模块直接 join；需要跨模块查询时由拥有方提供 API/读模型或发布事件，避免形成隐式耦合。

## 7. 生命周期和保留

- 企业/团队归档保留历史；项目 `archived` 为不可逆终态（回 `active` 为 409）。归档事务内取消全部非终态任务（offer/acceptance 失效）、撤销全部 `pending`/`approved` 执行授权，并通过 Run 取消路径取消活跃 worker Run、阻止一切新 Run；归档后锁定 settings 和成员管理写操作，仅保留只读检索与名称/描述修改。
- 用户离开企业/项目时：Worker binding 失效；成员移除时其 `offered` 任务自动释放回 `open`，若仍持有未完结任务责任（任一非终态任务的 `human_owner_id`，或 `accepted`/`in_progress`/`in_review` 的当前 `assignee`）则以 409 拒绝移除，须由项目管理员先转派/取消；manager owner 离开必须先更换 manager。
- 审计、Run 历史、授权记录和消息不可硬删除；按企业数据保留策略归档。
- 私密个人知识库在用户退出企业后的数据处理需要单独隐私策略；不能默认暴露给企业管理员。
