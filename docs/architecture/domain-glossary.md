# 领域术语与边界

> 状态：v0.1  
> 代码中的实体名、枚举值和字段名以本文件和接口契约中的标识为准。业务描述以 Phase 1 方案为准。

## 1. 组织与主体

| 术语 | 代码标识 | 定义 |
|---|---|---|
| 企业 | `Enterprise` | 最高租户和主体边界。企业拥有用户、团队、Runtime、企业知识库和配额配置。用户属于且只属于一个企业。 |
| 用户 | `User` | 企业内业务用户；OIDC 身份绑定到该用户。一个自然人在不同企业使用独立 `User`。 |
| 企业角色 | `EnterpriseRole` | `owner`、`admin`、`member`。管理企业、团队、企业级配置和治理，不代表自动拥有项目内容。 |
| 团队 | `Team` | 企业内的组织和资源授权层；拥有团队成员、团队知识库和团队项目。团队不是独立租户。 |
| 团队成员 | `TeamMembership` | 团队与用户的关联；一个用户可以加入多个团队。 |
| 团队角色 | `TeamRole` | `owner`、`admin`、`member`。 |
| 项目管理员 | `ProjectRole.owner/admin` | 人，负责项目成员、项目设置、选择/更换调度 Agent、审批和项目治理。 |
| 项目成员 | `ProjectMember` | 可以是本团队成员，也可以是跨团队成员；必须通过项目成员关系获得项目内容权限。 |
| 个人 | `User` 私有范围 | 个人 Agent、个人知识库、个人通知偏好；不是独立管理层。 |

## 2. Agent 与执行

| 术语 | 代码标识 | 定义 |
|---|---|---|
| Agent | `Agent` | 用户拥有的可复用主体和配置；有唯一所有者。Phase 1 没有企业级 Agent 注册中心。 |
| Agent 所有者 | `Agent.owner_user_id` | 拥有 Agent 的用户；控制版本、Runtime、自动受理和项目入驻。 |
| Agent 版本 | `AgentVersion` | Agent 的不可变配置版本，含指令、技能/能力、模型引用和 Runtime 绑定；项目绑定固定一个版本。 |
| Runtime | `Runtime` | 真正执行 Agent 的本地客户端或团队受管节点。记录所有者、DSH 版本、能力、最后心跳和在线状态。 |
| 项目 Agent 绑定 | `ProjectAgentBinding` | Agent 在项目内的角色关系；不复制 Agent、不转移所有权。绑定绑定 Agent 版本、所有者和项目内角色。 |
| 调度 Agent | `ProjectAgentBinding.role = manager` | 每个项目唯一、由项目管理员拥有的调度角色；负责发现、分派、跟踪和异常升级，不能成为工作 Agent。 |
| 工作 Agent | `ProjectAgentBinding.role = worker` | 项目成员把自己的 Agent 入驻项目后获得的工作角色；可受理任务，但在人工授权前不能执行。 |
| 项目 Agent 目录 | Project Agent Directory | 项目内发现和匹配 Agent 的唯一来源；不是企业目录。 |
| Agent 卡片 | Agent Card | 面向调度的投影，包含 Agent/版本、所有者、角色、能力、订阅、Runtime 健康、容量和自动受理策略。 |
| 调度运行 | `Run.kind = scheduler` | 调度 Agent 执行的项目级调度任务；由项目管理员选择调度 Agent 时授予项目级角色。 |
| 工作执行 Run | `Run.kind = worker` | 工作 Agent 执行一个任务的一次运行；必须有有效人工执行授权。 |
| Agent Node | Agent Node | 控制面与 DSH 执行之间的执行端。本地形态内置于企业桌面发行版；团队形态是 headless DSH 节点。 |
| 本地 Agent Node bridge | Local Agent Node bridge | 桌面发行版内的独立进程，负责注册、心跳、任务接收、DSH 会话驱动和事件回传；UI 渲染进程不执行 DSH。 |
| DSH Adapter | DSH Adapter | 将 DSH 的会话、事件、审批、取消和产物能力包装成控制面协议的适配层；只使用官方接口。 |

**禁止混用：**

- “Agent 归属企业/团队”是错误表述；Agent 归用户所有。
- “企业 Agent 注册中心”不是 Phase 1 概念。
- “调度 Agent 兼工作 Agent”在同一项目内禁止。
- “Agent 已受理所以可以执行”错误；见 `TaskAcceptance` 与 `TaskExecutionAuthorization`。

## 3. 工作与任务

| 术语 | 代码标识 | 定义 |
|---|---|---|
| 项目 | `Project` | 全部工作事项和执行动作的管理边界；归属且只归属一个团队。 |
| 任务 | `Task` | 项目中的协作单元；有一个人工责任人和一个当前受理/执行者。 |
| 任务人工责任人 | `Task.human_owner_id` | 必需的项目成员；任务创建的默认人工负责人；负责任务的审批和验收。调度 Agent 不能担任。 |
| 任务创建者 | `Task.created_by_type/id` | 人可以创建任务；调度 Agent 可以创建或拆分子任务。工作 Agent 不能直接创建顶层任务。 |
| 受理提议 | `TaskAcceptance` | 对 Agent 或人工成员的 offer/受理记录；状态包括 `offered`、`accepted`、`declined`、`expired`、`superseded`。 |
| 自动受理 | `TaskAcceptance.mode = auto` | 工作 Agent 按所有者配置自动接受 offer；仍然不能跳过人工执行授权。 |
| 执行授权 | `TaskExecutionAuthorization` | 人工对工作 Agent 执行任务的范围授权；包含范围、预算、审批人、过期时间和状态。 |
| 人工执行授权人 | `TaskExecutionAuthorization.decided_by_user_id` | 任务人工责任人或项目管理员；调度 Agent、工作 Agent 和 Agent 所有者不能自动取得该身份。 |
| Offer 有效期 | `Task.offer_expires_at` | 受理提议超时后回到待派发；不产生执行权限。 |
| Run | `Run` | 一次具体执行记录。调度 Run 和工作 Run 使用相同运行基础设施，但授权方式不同。 |
| Run 事件 | `RunEvent` | Run 的持久化执行事件，含序号、类型、载荷和时间；用于实时回放和审计。 |
| 工具审批 | `RunToolApproval` | DSH 运行中高风险工具调用的审批请求；与任务执行授权是两个独立控制点。 |
| 验收 | Task review | 人工对成果的接受/退回；退回不是执行授权拒绝。 |
| 收件箱 | Inbox | 人工用户的派生读视图：待确认执行、待验收、人工任务待受理、Agent 异常和配额提醒。 |

**状态语义：**

- `open`：待派发。
- `offered`：已向当前候选 Agent/人工成员发出 offer。
- `accepted`：工作 Agent 或人工成员已受理；Agent 还必须进入人工执行授权，人工成员可直接开始。
- `pending_authorization`：等待人工执行授权。
- `authorized`：已授权，等待 worker Run 启动。
- `in_progress`：工作正在进行（Agent Run 或人工处理）。
- `in_review`：已提交成果，等待人工验收。
- `done`、`cancelled`：终态。
- “退回/拒绝”是事件，不是新的稳定任务状态；它们把任务送回 `open` 或之前的待派发状态。

## 4. 知识

| 术语 | 代码标识 | 定义 |
|---|---|---|
| 知识空间 | `KnowledgeSpace` | 知识资源的所有权范围：企业/团队/个人。 |
| 知识集合 | `KnowledgeCollection` | 空间内的组织单位；项目挂载和检索的主要粒度。 |
| 文档 | `KnowledgeDocument` | 集合中的逻辑文档；有当前版本和归档状态。 |
| 文档修订 | `KnowledgeDocumentRevision` | 文档的不可变版本，含原文件引用、内容摘要、发布/索引状态。 |
| 文档分块 | `KnowledgeChunk` | 修订的可检索片段，含文本、嵌入和元数据；不直接暴露给 Agent。 |
| 项目知识挂载 | `ProjectKnowledgeMount` | 项目引用一个企业/团队集合的授权关系，不复制文档。 |
| 集合快照 | `KnowledgeCollectionSnapshot` | 固定某个时点的文档修订集合；项目可以选择跟随最新或固定快照。 |
| 知识授权 | `KnowledgeGrant` | 对敏感集合的显式访问授权；项目挂载和团队/企业范围是正常授权来源。 |
| 个人知识草案 | Personal KB draft | 个人空间内由本人/其 Agent 生成但尚未发布的知识修订；默认只对本人可见。 |

**边界：**

- 没有 `ProjectKnowledgeBase` 对象；项目只挂载企业/团队集合。
- 个人知识库不进入项目索引；只有本人在项目内显式授权时才进入明确范围。
- 个人知识发布到团队/企业时创建目标知识资源并保留来源和审批记录，不是直接改所有权。

## 5. 平台和协作对象

| 术语 | 代码标识 | 定义 |
|---|---|---|
| Actor | `Actor` | `user`、`agent` 或 `system`；所有写操作必须记录 actor。 |
| 项目管理员 | `ProjectRole.owner/admin` | 人可以管理项目、选择调度 Agent、移除工作 Agent、批准执行和验收。 |
| 节点凭据 | Node credential | Agent Node 注册和连接控制面的凭据；不是用户 token，也不是模型凭据。 |
| Run 令牌 | Run token | 某个 worker/scheduler Run 的短时、最小范围凭据；用于 MCP 工具和知识检索。 |
| 配额 | Quota | 用户 Agent 数、项目工作 Agent 数、每成员 Agent 数、活跃项目数、并发 Run 等限制；超过时显式失败。 |
| 审计事件 | `AuditEvent` | 不可变的治理/操作记录，含 actor、对象、动作、结果和时间。 |
| Outbox 事件 | `OutboxEvent` | 与业务写入同事务产生的内部事件，供 Worker/Gateway 投递。 |
| 幂等键 | `IdempotencyKey` | 客户端写请求的去重键；不得用于跨actor/跨企业复用。 |
| 受管节点 | Team-managed Agent Node | 部署在 VM/容器的 headless DSH 执行节点；用于常驻调度 Agent 等。 |

## 6. 明确不属于 Phase 1 的概念

- 企业级 Agent 注册中心、企业 Agent 市场、跨项目 Agent 发现。
- 项目知识库、第四层知识空间。
- 调度 Agent 兼任工作 Agent、调度 Agent 自我分配工作执行。
- Agent 自动批准人工执行授权。
- 浏览器 Web 工作台、Linux 客户端、移动客户端。
- Agent 之间直接的 P2P 网络连接、跨项目 Agent 消息或跨项目上下文。
- 企业管理员默认读取项目/个人知识内容。
