# 架构总览（Phase 1）

> 状态：v0.1，并行开发基线  
> 关联文档：[Phase 1 方案](../planning/phase1-plan.md)、[领域术语](domain-glossary.md)、[状态机](state-machines.md)、[数据模型](data-model.md)、[接口契约](interface-contracts.md)、[开发规范](../engineering/development-standards.md)

## 1. 目标与边界

Kyfab 是一个 source-available 的企业项目协同工作台。人和用户自有的 Agent 在项目内协作；DSH 提供 Agent 执行内核；远程多用户、权限、任务、知识、消息和审计由独立 Python 控制面提供。

固定边界：

- **企业是租户与主体边界**。用户、团队、Agent 所有权、Runtime、企业知识库和配额属于企业。
- **团队是企业内的中间组织与资源授权层**，不是独立租户。
- **项目是所有工作事项和执行动作的边界**。任务、审批、Run、交接、产物和项目知识挂载都在项目内。
- **Agent 归用户所有**；Phase 1 没有企业级 Agent 注册中心。项目只能通过项目 Agent 目录发现已经入驻的 Agent。
- **每个项目有且只有一个活跃的项目调度 Agent**，由项目管理员拥有，不能兼任工作 Agent。
- **Agent 受理不等于执行授权**。工作 Agent 的每个任务必须先取得人工执行授权，才能创建 Run 或访问项目数据。
- **知识库只有企业、团队、个人三层**；项目只挂载企业/团队知识，不设项目知识库。
- **客户端是基于 DSH Desktop 的企业发行版**，只交付 Windows 和 macOS；Phase 1 不做浏览器 Web 客户端。
- **DSH 基线为 `v0.3.0-rc.4`**；控制面采用 Python，DSH 及其本地运行时在 Agent Node 侧。

## 2. 关键架构决策

| 编号 | 决策 | 结果 |
|---|---|---|
| A1 | 工作台客户端采用方案 B | DSH Desktop 薄 fork + 工作台 bundle；不重写 Electron 客户端 |
| A2 | 控制面独立 | Python 模块化单体；控制面不以 Node 运行 |
| A3 | 控制面与执行节点分离 | Agent Node 主动出站连接；控制面不反向访问开发者网络 |
| A4 | Agent Node 使用 DSH | 本地 bridge 和团队受管 headless 节点都使用 DSH `v0.3.0-rc.4` |
| A5 | 项目内 Agent 发现 | 唯一发现源是项目 Agent 目录；无企业 Agent 注册中心 |
| A6 | 任务执行双阶段 | 受理（offer/accept）与人工执行授权分离 |
| A7 | 知识分层 | 企业/团队/个人；项目只挂载企业/团队集合 |
| A8 | 协作数据以控制面为准 | 任务、授权、消息、Run 状态在控制面；不依赖 Agent 本地记忆 |
| A9 | 调度由确定性服务执行 | 队列、租约、重试和消息投递不是模型 Agent 的职责 |
| A10 | 部署双路径 | 控制面同时支持 Docker Compose 与 VM 原生 systemd |

## 3. 系统上下文

```text
Windows / macOS 企业桌面发行版（DSH Desktop 薄 fork）
  Workbench bundle（工作/团队/知识库/设置）
  Workbench UI ── HTTPS/WSS ──────────────────────────────┐
  Local Agent Node bridge（独立子进程） ── 出站 WSS ──────┤
    └─ DSH Adapter → DSH runtime / 会话 / 工具 / 审批    │
                                                           ▼
                                                 Control Plane（Python）
                                                   企业/团队/IAM
                                                   项目/任务/授权
                                                   Agent 资产/项目 Agent 目录
                                                   Agent 调度/消息网关
                                                   知识库
                                                   审计/配额/通知
                                                     │
                       ┌─────────────────────────────┼─────────────────────────────┐
                       ▼                             ▼                             ▼
                 PostgreSQL 17 + pgvector         Redis                    S3/MinIO
                       ▲                             ▲
                       └──────── Index Worker / Notification Worker ────────────┘
                                                           ▲
                                                           │ 出站 WSS
                                        Team-managed Agent Node（VM/容器，headless DSH）
                                          └─ DSH Adapter / 本地仓库 / Git worktree

外部依赖（控制面不保存密钥）：
  OIDC/SSO 身份提供方；模型服务和工具凭据由用户/Runtime 配置。
```

浏览器不参与工作台运行。OIDC/SSO 的系统浏览器只用于认证回调；桌面客户端通过深链接收认证结果。控制面只提供 API，不托管工作台页面。

## 4. 组件职责

### 4.1 企业桌面发行版

- 以 DSH Desktop `v0.3.0-rc.4` 为基础做薄 fork；工作台是默认主界面，DSH 原生聊天/插件页只在 Run 详情和运行环境配置中按需出现。
- `workbench-bundle` 实现四个板块；客户端主进程负责窗口、系统安全存储、系统通知、文件选择、托盘、自动更新和本地 Agent Node bridge 生命周期。
- 渲染进程不执行 DSH 或本地命令，不直接连接 Agent Node 的网络地址。
- 本机 bridge 使用 DSH Desktop 自带运行时；团队受管节点使用相同协议的 headless DSH。

### 4.2 控制面（Python，独立部署）

控制面是模块化单体，模块可以在同一进程中部署，但不能省掉接口、数据所有权和权限边界。

| 模块 | 拥有 | 不拥有 |
|---|---|---|
| IAM / 企业团队 | 企业、用户、团队、成员关系、企业/团队角色、SSO 会话、服务令牌、权限原语 | 项目业务状态、Agent 执行状态 |
| 项目与工作 | 项目、项目成员/角色、任务、评论、产物、项目设置 | 企业身份、Agent 定义、企业/团队知识 |
| 任务与授权 | 任务状态机、人工责任人、受理记录、执行授权、验收 | 工作 Agent 的 DSH 会话 |
| Agent 与 Runtime | 用户 Agent、版本、Runtime 绑定、项目 Agent 绑定、项目 Agent 目录、调度和 Run | 企业成员身份、任务业务状态 |
| Agent 通信 | 项目内订阅、offer/accept、Agent 消息、Gateway 路由、离线队列 | 知识文档、项目成员管理 |
| 知识库 | 企业/团队/个人知识空间、集合、文档版本、索引、检索、知识挂载和 ACL | 项目任务、Agent 权限 |
| 平台 | 配额、审计、通知、文件、outbox、搜索投影、任务/Knowledge Worker 编排 | 领域用例的决策 |

完整的模块 DRI 和协作接口见 Phase 1 方案第 10.2 节。

### 4.3 Worker 和外部组件

- **Index Worker**：消费文档/修订事件，解析、切分、嵌入、索引；记录引用版本和失败状态。
- **Notification Worker**：把领域事件投影为用户通知和收件箱。
- **Redis**：存在、短时缓存、队列唤醒、跨副本网关唤醒；不是业务事实来源。
- **S3/MinIO**：文档原件、产物和需要保留的文件附件；数据库保存元数据和摘要。
- **OIDC/SSO**：认证；控制面不保存用户密码。

## 5. 关键运行流程

### 5.1 项目建立

1. 用户（发起人）通过客户端登录，选择一个团队。
2. 发起人创建/选择自己已有的 Agent，作为新项目的调度 Agent；也可以先创建项目后再补，但 Phase 1 项目创建必须在同一事务中绑定调度 Agent。
3. 发起人成为项目管理员；调度 Agent 的角色为 `manager`。项目只能有一个活跃 `manager`。
4. 项目管理员添加成员；成员可在项目中入驻自己拥有的 Agent（`worker`），或保持人工受理。
5. 若调度 Agent 的 Runtime 离线，项目仍可运行；成员可通过人工/管理人工作业，项目可更换调度 Agent。

### 5.2 任务执行

```text
创建任务（人工负责人）
  → offer 给工作 Agent 或人工成员
  → 受理（自动/人工）
  → 工作 Agent 分支：等待人工执行授权
       ├─ 拒绝/超时 → 回到 open
       └─ 批准 → authorized → Worker Run 排队 → 执行 → in_review
  → 人工分支：accepted → in_progress → 提交 → in_review
  → 人工验收 → done；退回 → open
```

关键点：

- 人工执行授权只针对工作 Agent 的 worker Run。人工处理任务没有 Agent 执行授权门。
- Worker Run 只能在授权通过后创建；授权记录在启动时消耗。
- 调度 Agent 的 scheduler Run 由项目管理员在项目级授权；它不逐任务申请执行授权，但不能执行任务或审批工作执行。
- 审批由任务人工责任人或项目管理员完成；调度 Agent、工作 Agent 和 Agent 所有者（除非同时具有审批身份）都不能确认执行。

### 5.3 调度与 Agent 通信

1. 调度 Agent 读取项目任务/角色/Agent 目录，生成任务或 offer。
2. 调度服务把 offer 通过 Gateway 发到项目内工作 Agent 的收件箱；Agent Node 受理后回传 `task.accept`。
3. 控制面只把该受理写成 `TaskAcceptance`；不创建 worker Run。
4. 人工执行授权通过后，任务编排器创建 worker Run 并分派到可用 Runtime。
5. 工作 Agent 通过 Run 令牌访问任务、知识和产物；执行事件流回到控制面。
6. 失败/失联时任务回到 `open`；需要重新 offer、受理和授权，不能复用旧授权偷偷重跑。

### 5.4 知识检索

- 企业知识库按企业范围读取；团队知识库按团队成员读取；个人知识库仅所有者读取。
- 项目挂载集合后，项目成员通过项目取得被挂载内容的访问；跨团队项目成员不会自动获得整个团队知识库。
- Agent 必须通过带 Run 令牌的检索接口访问知识，不能直接访问向量表或对象存储。
- 检索结果带文档、集合、版本和引用；检索前按 ACL 过滤。
- 个人知识库只有在所有者明确授权的项目/运行中才可进入上下文；Agent 产出的知识默认作为所有者个人草案，不自动发布。

## 6. 一致性、事件和实时通信

- PostgreSQL 是业务事实来源；Run 事件、消息和审批持久化在控制面。
- 所有跨模块副作用通过事务内 outbox 写入，再由 Worker/Gateway 投递；消费者按 `event_id` 幂等。
- `run_events` 是 Run 的执行记录；`Task` 状态不由 DSH 会话日志推导。
- UI WebSocket 是体验优化：客户端重连后用游标/序号补拉，不能以“连接期间推过”为唯一事实。
- Agent Node 使用出站 WSS，支持断线重连、租约心跳、命令确认和至少一次消息。
- 队列和租约是确定性服务；调度 Agent 负责理解和决策，但不得负责可靠投递。
- 消息、文档和工具输出是不可信输入；任何消息都不能成为权限提升或审批依据。

## 7. 信任边界

1. **企业边界**：所有租户相关表带 `enterprise_id`；跨企业引用一律拒绝。
2. **项目边界**：所有工作对象带 `project_id`；项目成员和 Agent 绑定是独立授权。
3. **Runtime 边界**：本地 Runtime 属于用户机器；Runtime 所有者必须对项目有权限。团队受管 Runtime 由团队授权；数据下发给谁，谁就可能接触它。
4. **Agent 边界**：Agent 是执行主体，不是权限来源；其权限不超过所有者项目权限、项目绑定权限和人工授权范围。
5. **客户端边界**：桌面客户端通过系统浏览器完成 OIDC；令牌在 Keychain；渲染进程无 Node 集成；更新包签名；不默认启用遥测。
6. **供应链边界**：DSH 保持 MIT；第三方依赖逐个审查；不捆绑非开源可选 payload；不复制 Multica 源码。

## 8. 数据所有权与隔离

| 数据 | 所有者 | 关键隔离 |
|---|---|---|
| 企业、用户、团队、成员关系 | IAM | `enterprise_id`；用户属于唯一企业 |
| 项目、项目成员、任务、审批、产物 | 项目与工作/任务模块 | `enterprise_id + project_id` |
| Agent 定义、版本、Runtime、项目 Agent 绑定 | Agent 模块 | Agent 归用户；绑定归项目 |
| Run、事件、租约、工具审批 | Run/Runtime 模块 | 项目归属、Runtime 访问检查 |
| 文档、修订、索引、知识挂载 | 知识模块 | 企业/团队/个人所有权；项目挂载 |
| 审计、outbox、通知 | 平台模块 | 租户/项目；审计只追加 |

在实体表上冗余 `enterprise_id`（及适用时的 `project_id`）是为了授权查询和数据库行级安全的防御深度；跨模块数据一致性仍通过接口/事件和显式事务维护。

## 9. 部署拓扑

- **本地开发**：VMware 上的 Ubuntu 24.04 LTS VM 运行原生 systemd 管理的 PostgreSQL 17/pgvector、Redis 和 MinIO；控制面通过 VM loopback 或 SSH tunnel 访问，不依赖 Docker。
- **Docker Compose 部署**：控制面 API、Celery Worker、PostgreSQL、Redis、MinIO/S3；可选 Nginx 只做 API 反向代理。
- **VM 原生 systemd 部署**：控制面服务、Worker 服务、Nginx、外部或本机 PostgreSQL/Redis/对象存储；不要求 Docker。
- **企业桌面发行版**：独立构建和发布；Windows/macOS 安装包、签名/notarization、自动更新通道。
- **Agent Node**：本地 bridge 随客户端发行版；团队受管节点 headless 部署在 VM/容器。
- **浏览器**：不是 Phase 1 工作台入口。
- Kubernetes/Helm 不是 Phase 1 前置条件。

## 10. 非功能基线

- 单部署目标规模：200–500 用户、20–50 并发 Run；控制面可水平扩展。
- API P95 < 500ms；Run 事件端到端 P95 < 2s；内部可用性目标 99.5%。
- 节点断线后任务不丢；Run 可恢复或明确失败；消息可重放；数据库/对象存储可备份恢复。
- 业务层授权检查 + 数据库行级安全（纵深防御）；审计不可变。
- 任何不满足上述边界的实现不进主线；需要变更时走 ADR 和契约评审。
