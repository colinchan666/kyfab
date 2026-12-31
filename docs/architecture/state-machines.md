# 流程状态机

> 状态：v0.1  
> 相关：[领域术语](domain-glossary.md)、[数据模型](data-model.md)、[接口契约](interface-contracts.md)

## 0. 通用规则

- 状态枚举使用小写 `snake_case`；所有状态迁移由服务端用例执行，并增加 `state_version`。
- 状态迁移与 `OutboxEvent` 同事务写入；外部消费者不能依赖进程内通知。
- 任何 Agent 行为都不能直接改状态。Agent 通过 Gateway/MCP 提交命令，控制面校验权限和状态后再执行迁移。
- 审批（人工执行授权、工具审批）不能由 Agent 发起后自动生效；必须记录人类 actor。
- 没有“Agent 自动确认执行”状态。调度 Agent 的 scheduler Run 使用项目级角色授权，不经过任务执行授权。

## 1. Task 任务状态机

> 实现位置：`apps/control-plane/src/kyfab/modules/work/state_machine.py`（迁移策略表为唯一事实来源，
> 单元测试逐条覆盖本节全部迁移与禁止迁移）；用例编排在
> `kyfab/modules/work/service.py`。

### 1.1 状态

| 状态 | 中文 | 说明 |
|---|---|---|
| `open` | 待派发 | 没有当前有效受理；可被 offer；没有活跃 worker Run |
| `offered` | 已派发 | 对某个工作 Agent 或人工成员有未决 offer |
| `accepted` | 已受理 | 工作 Agent 或人工成员已受理；Agent 路径接下来进入授权等待，人工路径可直接开始 |
| `pending_authorization` | 待人工确认执行 | 工作 Agent 已受理，等待任务人工责任人/项目管理员批准 |
| `authorized` | 已授权 | 已批准，工作 Agent 的 worker Run 可以创建/排队 |
| `in_progress` | 执行中 | worker Run 正在执行，或人工成员正在处理 |
| `in_review` | 待人工验收 | 执行结果/人工提交物已提交，等待人工验收 |
| `done` | 已完成 | 人工验收通过；终态 |
| `cancelled` | 已取消 | 任意非终态可以取消；终态 |

`offered`、`accepted` 是工作流状态，不是身份状态。`pending_authorization` 和 `authorized` 只适用于工作 Agent；人工受理分支不进入这两个状态。

### 1.2 迁移

| 事件/命令 | 从 | 到 | 执行者 | 守卫和副作用 |
|---|---|---|---|---|
| `task.offered` | `open` | `offered` | 项目管理员、任务人工责任人、项目调度 Agent | assignee 必须是项目人工成员或活跃工作 Agent；不能是 manager Agent；创建一个 `TaskAcceptance(offered)`；设置 offer 过期时间 |
| `task.accepted` | `offered` | `accepted` | assignee；工作 Agent 可由 auto-accept 策略触发 | 只允许当前 assignee；写入 `TaskAcceptance(accepted)`；人工成员保留在 accepted，工作 Agent 自动创建 pending authorization |
| `task.acceptance_declined` | `offered` | `open` | assignee 或其所有者 | 写入 `TaskAcceptance(declined)`；清除当前 assignee；记录原因 |
| `task.offer_expired` | `offered` | `open` | 系统 | 到期后写入 `TaskAcceptance(expired)`；清除 assignee |
| `task.cancelled` | 任意非终态 | `cancelled` | 任务人工责任人、项目管理员；工作 Agent 只能请求、不能直接取消 | 取消当前 offer/acceptance；取消活跃 worker Run（若存在）；作废 pending/approved 授权；scheduler Run 不受影响 |
| `task.authorization_requested` | `accepted` | `pending_authorization` | 系统（在工作 Agent 受理时自动） | 创建 `TaskExecutionAuthorization(pending)`；任务人工责任人/项目管理员收到待办；不创建 Run |
| `task.execution_authorized` | `pending_authorization` | `authorized` | 任务人工责任人、项目管理员 | 将授权记录从 pending 改为 approved，保存 scope/budget/approver；创建 worker Run；不等待 Run 调度开始 |
| `task.execution_rejected` | `pending_authorization` | `open` | 任务人工责任人、项目管理员 | 授权改为 rejected；将当前 acceptance 置为 superseded；清除 assignee |
| `task.execution_authorization_expired` | `pending_authorization` 或 `authorized` | `open` | 系统 | 到期未决策或未启动；授权改为 expired；acceptance superseded；清除 assignee；取消对应未启动的 worker Run |
| `task.started` | `accepted` | `in_progress` | 当前人工 assignee | 仅人工任务；Agent 任务不能走这个入口 |
| `task.started` | `authorized` | `in_progress` | 系统（worker 启动许可事务） | 唯一匹配的 worker Run 逻辑启动并消费授权；不等待节点实际执行确认 |
| `task.execution_revoked` | `authorized` | `open` | 任务人工责任人、项目管理员 | 授权从 approved 改为 revoked；取消尚未开始的 worker Run；acceptance superseded |
| `task.execution_failed` | `authorized` 或 `in_progress` | `open` | 系统 | 仅工作 Agent 路径；Run failed/lost；授权已 consumed 的保持 consumed，未开始的改为 revoked；acceptance superseded；不自动创建新 Run |
| `task.submitted` | `in_progress` | `in_review` | 人工 assignee、控制系统（worker Run 成功结束） | 人工提交或 Run 成功结束后提交结果；人工任务不产生授权记录 |
| `task.review_approved` | `in_review` | `done` | 任务人工责任人、项目管理员 | 记录验收人和时间；不自动关闭其他任务 |
| `task.review_returned` | `in_review` | `open` | 任务人工责任人、项目管理员 | 记录退回原因；当前 acceptance superseded；不自动复用旧授权；新执行必须重新走 offer/accept/授权 |
| `task.cancelled` | `in_review` | `cancelled` | 任务人工责任人、项目管理员 | 终态 |

禁止迁移：

- `open` 不能直接到 `pending_authorization`、`authorized` 或 `in_progress`。
- `offered` 不能在未受理时直接创建 worker Run。
- `pending_authorization` 不能直接到 `in_progress`；必须先有 `task.execution_authorized` 和 worker Run。
- `accepted`（工作 Agent）不能绕过授权直接开始。
- 调度 Agent 不能成为任务 assignee；`task.offered` 对 manager binding 一律拒绝。
- 任何非人工 actor 不能触发 `task.execution_authorized`、`task.execution_rejected`、`task.review_approved` 或 `task.review_returned`。

### 1.3 任务分支

**工作 Agent 路径：**

```text
open → offered → accepted → pending_authorization → authorized
     → in_progress → in_review → done
```

受理时不访问项目资源。授权后的 worker Run 启动时消耗授权；Run 失败、节点丢失、执行撤销或取消后，任务回到 `open`。

**人工成员路径：**

```text
open → offered → accepted → in_progress → in_review → done
```

人工路径不需要 `pending_authorization`/`authorized`，也不产生 `TaskExecutionAuthorization`。人工成员仍必须受理并开始任务。

**退回：** `task.review_returned` 回到 `open`，当前 acceptance superseded。原执行记录保留，不能复用旧 acceptance 或旧授权；需要新的 offer 和（Agent 路径）新的人工授权。

**失败重试：** v0.1 不自动为失败的任务创建新 worker Run。失败任务的恢复方式是重新 offer → accept → 人工授权 → 新 Run。调度 Agent 可以重新匹配，但不能绕过人工确认。

### 1.4 并发和不变量

- 一个任务同一时刻最多一个当前 `offered`/`accepted` acceptance。
- 一个任务同一时刻最多一个活跃 worker Run；调度 Run 不计入。
- 任务处于 `open` 时没有当前 acceptance、没有 assignee、没有活跃 worker Run；历史和旧授权保留用于审计。
- 一个任务同时最多一个 pending 或 approved 的 `TaskExecutionAuthorization`。
- 任何 worker Run 必须有有效 approved/approved-then-consumed 授权；无授权 Run 为不变量违反。
- `Task.human_owner_id` 必须始终是项目成员；项目管理员不能通过修改权限绕过。
- `Task.state_version` 每次迁移递增；命令带 `expected_version`。
- 任务失败/退回时，旧 worker Run 保留，不删除审计和产物。
- 任务 assignee 为人工成员时，该成员必须是项目成员；被移出项目后不能继续接受/执行。

## 2. TaskAcceptance 受理记录

`TaskAcceptance` 是一次 offer/受理尝试，不是任务本身。

| 状态 | 含义 | 终止 |
|---|---|---|
| `offered` | 已向当前候选发出 offer | 否 |
| `accepted` | 候选已受理 | 当任务进入新周期时变为 `superseded` |
| `declined` | 候选拒绝 | 是 |
| `expired` | offer 过期 | 是 |
| `superseded` | 任务重置或本轮受理被作废 | 是 |

规则：

- 每个 `offered` 记录绑定一个 assignee（人工用户或工作 Agent）、一个项目和一个版本快照。
- 任务最多有一条当前 `offered` 或 `accepted` 记录。
- 自动受理仍产生 `accepted` 记录，`mode=auto`；手动受理 `mode=manual`。
- 任务回到 `open` 时，当前 offer/acceptance 必须变为 declined/expired/superseded，不能保持“已受理”。

## 3. TaskExecutionAuthorization 执行授权

### 3.1 状态

| 状态 | 说明 |
|---|---|
| `pending` | 工作 Agent 已受理，等待人工确认 |
| `approved` | 人工已批准，已保存 scope/budget；等待 worker Run 启动 |
| `rejected` | 人工拒绝 |
| `expired` | 在 `expires_at` 前未决策（pending），或在 `expires_at` 前未由 worker Run 启动（approved） |
| `revoked` | 管理员/人工责任人撤销 |
| `consumed` | worker Run 启动许可已提交，授权被一次性消耗；不等于 DSH 已实际执行 |

### 3.2 迁移和规则

- `pending` → `approved` / `rejected` / `expired` / `revoked`。
- `approved` → `consumed`（处理 `run.start_requested` 的许可事务提交）/ `expired` / `revoked`。
- `consumed` 不再被复用；新的执行必须创建新的授权记录。
- 批准时必须保存范围快照：允许的仓库/分支、知识范围、工具类别、预算、超时、审批人。审批后不能静默扩大范围；扩张或新授权需要重新人工确认。
- `expires_at` 在创建授权请求时按项目当前 `execution_authorization_ttl_seconds` 计算并固定；它是授权从 pending 决策到 approved 后 worker Run 启动的**同一绝对截止时间**。批准不延长、也不重算 `expires_at`。
- `decide_authorization` 在 `now >= expires_at` 时拒绝 `pending` 决策；`run_started` 在 `now >= expires_at` 时拒绝消费 `approved` 授权并保持任务/授权不变，之后由 `expire_authorization` 置为 `expired`。
- 撤销/过期只阻止尚未开始的 worker Run；已开始 Run 的撤销需要显式 cancel，并由控制面处理正在执行的副作用。
- `pending`/`approved` 的授权过期由系统执行；与启动消费串行化。过期先提交时将对应 `queued`/`leased` worker Run 置为 `cancelled`、撤回未启动租约，拒绝迟到的启动确认；任务回 `open`，清除 assignee，acceptance superseded。启动已消费的授权不能再过期。
- `expires_at` 必填且非空，默认 TTL 为 86400 秒。历史空值不得视为无限期：上线前按创建时的有效 TTL 回填；无法还原的未消费授权禁止审批/启动，按到期处理并以 `created_at` 作为保守截止时间。历史终态记录不能凭空构造有效期，须完成数据核对后再切换契约。
- 任何 Agent（包括调度 Agent）不能作为 `decided_by_user_id`。Agent 所有者若同时具备任务人工责任人/项目管理员身份，才可依该身份审批。

## 4. Run 状态机

### 4.1 状态

```text
queued → leased → running → completed
                  ↘ waiting_approval ↗
queued/leased/running/waiting_approval → failed | cancelled | lost
```

| 状态 | 说明 |
|---|---|
| `queued` | 已创建，等待 Runtime/调度服务分派 |
| `leased` | 已分配 Runtime。worker 只允许无副作用准备，等待许可事务；scheduler 等待节点确认 |
| `running` | worker 启动许可已提交（逻辑启动），实际执行以节点确认为证；scheduler 的 DSH 会话已开始 |
| `waiting_approval` | DSH 工具调用等待人工工具审批 |
| `completed` | 执行成功结束；worker Run 使任务进入 `in_review` |
| `failed` | 执行明确失败 |
| `cancelled` | 被取消 |
| `lost` | 节点失联/租约失效且无法确认执行结果 |

调度 Run 与工作 Run 共享状态机，但：

- `worker` Run 必须有 `task_id` 和 `authorization_id`；授权必须 approved 且未到 `expires_at`，并原子迁移为 consumed；过期授权不能被启动消费。
- `scheduler` Run 必须绑定 active manager binding；没有任务执行授权，由项目管理员在项目级授予调度角色。scheduler Run 不推进 Task 状态。
- scheduler Run 不能审批工作任务的执行授权。
- 一个任务最多一个活跃 worker Run；scheduler Run 不计入这个限制。

### 4.2 迁移

| 事件 | 从 | 到 | 说明 |
|---|---|---|---|
| `run.created` | — | `queued` | 仅由控制面在授权通过或 manager 调度角色下创建 |
| `run.leased` | `queued` | `leased` | 调度服务选择 Runtime，写入租约和过期时间 |
| `run.started` | `leased` | `running` | 领域事件：worker 在发放启动许可的事务中记录；scheduler 仍由节点确认 DSH 会话开始 |
| `run.lease_requeued` | `leased` | `queued` | 节点在启动前失败、没有副作用；清理租约后重新分派；不是新 Run |
| `run.approval_requested` | `running` | `waiting_approval` | 至少一个工具审批待决 |
| `run.resumed` | `waiting_approval` | `running` | 所有待决工具审批已决策；被拒绝的工具可由 DSH 继续处理 |
| `run.completed` | `running` | `completed` | worker Run 完成时任务进入 `in_review`；scheduler Run 只结束 |
| `run.failed` | `queued`/`leased`/`running`/`waiting_approval` | `failed` | 永久错误或重试耗尽；worker Run 失败后任务回到 `open` |
| `run.cancelled` | 任意非终态 | `cancelled` | 用户取消、任务取消或授权撤销；任务状态由对应 Task 命令单独决定 |
| `run.lost` | `leased`/`running`/`waiting_approval` | `lost` | 租约/心跳超时；worker Run 对应任务回到 `open` |

规则：

- 已开始的 worker Run 失联后不自动复用原授权重跑，任务进入 `open`。恢复需要重新 offer、受理和人工授权。
- 仅在持锁确认尚未发放许可、旧租约失效、无执行副作用且授权仍有效时，可用 `run.lease_requeued` 将 `leased` 回队，重派同一个 Run 必须换租约 ID。已消费后绝不回队。
- 任何 terminal Run 不能回到非终态。任务侧需要重试时创建新 Run，并保留旧 Run。
- 事件流使用 Run 内递增 `seq`；断线后可按序号补拉。

#### Worker 两阶段启动和异常恢复

帧字段与限次重试见[接口契约 §7.3](interface-contracts.md#73-租约和结果规则)。以下三个阶段不新增 Run 状态：

1. **准备**：分发和 `run.start_requested` 分别校验。分发后仍为 `leased / authorized / approved`；不因租约或 ACK 消费。每次事务从 Run 无锁定位，再按 Task → 指定 Authorization → Run 加锁重读，必要的 Project 锁只能在 Task 前。精确匹配企业、项目、任务、当前受理、工作 Agent 与版本、Runtime 和租约；不能从 task_id 猜测授权。
2. **逻辑启动**：收到首个有效请求，拿齐锁后按控制面 UTC 校验 `now < min(expires_at, lease_expires_at)`。同一事务记录唯一 `(run_id, lease_id)` 许可命令、领域 `run.started`、`task.started`、`running / in_progress / consumed` 及对应 Outbox；`Run.started_at = consumed_at` 取同一判定时刻。仅提交成功才生效。已知回滚不发许可，提交结果未知则新事务按唯一键查明原决定，不盲目拒绝、再消费或回队。
3. **实际执行**：提交后检查未取消、未到期、连接有效，先持久化投递尝试，再发许可。WebSocket `run.started` 仅记录实际启动证据；可补报，不覆盖逻辑时间，不再次迁移或消费。实际启动后，启动截止时间不作为执行超时。

| 竞争或故障 | 权威结果 |
|---|---|
| 过期事务先提交 | 按 §3.2 回收；旧请求不发许可，其他迟到帧不能推进任务或复活 Run。 |
| 许可提交后跨截止，且证明未投递或明确未执行 | 停止投递，Run → `failed`；已消费授权不得改为 expired 或 approved。 |
| 许可/ACK/确认丢失、断线或重启 | 没有 ACK 不能证明未执行。按原许可核对节点持久记录与补报。至 `grant_expires_at + 2 × 协商心跳间隔` 仍无可靠结果，隔离旧租约、告警、Run → `lost`；宽限不延长执行许可。已确认则按正常运行规则处理。 |
| 未确认启动的失败或失联收敛 | 按原任务、授权和受理锁定，检查 `in_progress / consumed`，再锁 Run 复核租约、许可及失败证据。`failed/lost` 与 `task.execution_failed` 一次性提交，任务回 open、受理 superseded、清空 assignee；授权版本和 consumed_at 不变。若实际确认抢先提交，超时处理整体回滚；若终态已提交，迟到证据仅用于人工核查。 |
| 取消与重试 | 消费前撤销未启动租约；消费后显式取消，不将取消误报为启动失败。绝不自动重跑或复用授权；结果不明先人工核对副作用，再重新 offer、受理和授权。 |

### 4.3 工具审批

`RunToolApproval` 独立于任务执行授权：

| 状态 | 迁移 |
|---|---|
| `pending` | 批准 → `approved`；拒绝 → `rejected`；到期 → `expired`；Run 取消 → `cancelled` |
| `approved`/`rejected`/`expired`/`cancelled` | 终态 |

- 默认审批人为任务人工责任人或项目管理员；不得是工作 Agent 或调度 Agent。
- 工具审批只影响该工具调用的执行，不等同于任务执行授权，也不能生成新的 worker Run。
- 工具审批请求和决策必须持久化、可审计；审批拒绝不自动让 Agent 绕过工具。

## 5. Agent、Runtime 和项目绑定

### 5.1 Agent 资产

| 状态 | 说明 |
|---|---|
| `active` | 所有者可使用、可入驻项目 |
| `paused` | 停止新受理/新调度；已有 Run 按项目策略完成或取消 |
| `archived` | 不再可用；历史保留 |

`AgentVersion` 是不可变版本，不设发布状态；项目绑定通过固定 `agent_version_id` 使用。

### 5.2 ProjectAgentBinding

| 状态 | 说明 |
|---|---|
| `active` | 项目角色生效 |
| `paused` | 仅 worker：该项目角色暂时停止承接新任务；不改变所有权 |
| `removed` | 已退出/被移除；历史保留 |

规则：

- `role` 只能是 `manager` 或 `worker`；每个 active 项目同一时刻必须有且只有一个 active `manager`。
- manager binding 不能 paused，只有 active/removed；worker binding 可以 paused。
- 同一项目同一 Agent 最多一个未移除 binding；不能同时 manager 和 worker。
- manager binding 的 owner 必须是项目管理员；worker binding 的 owner 必须是项目成员。
- 更换 manager：旧 binding 变为 removed、新 binding 生效必须在同一事务中完成；不能出现零个或两个 active manager。
- 项目成员被移除/降权时，其 worker binding 自动移除；如该成员是 manager owner，必须先完成 manager 替换，不能先去 admin/成员身份。
- 如果 manager Agent 本身被所有者 paused/archived，binding 仍是项目唯一 manager，但调度暂时不可用；项目管理员可替换 manager 或人工处理，项目不能因此出现第二个 manager。
- auto-accept 默认关闭，仅对 worker binding 生效；auto-accept 不产生人工授权。

### 5.3 Runtime

- Runtime 注册、在线状态和最后心跳不作为项目任务状态；服务端通过心跳推导可用性。
- user-owned Runtime 的所有者必须是项目成员；team-owned Runtime 只能承接该团队项目。
- Runtime 不在线时 Run 留在 `queued`，不自动标记任务完成。
- 调度 Agent 推荐使用团队受管常驻 Runtime；本地客户端退出使本地 Runtime 离线，项目进入人工降级。

## 6. 知识状态

### 6.1 文档修订

| 状态 | 说明 |
|---|---|
| `draft` | 个人/所有者草案，不参与项目检索；Agent 生成的个人知识默认在此 |
| `processing` | 正在解析、切分、嵌入和索引 |
| `ready` | 索引完成，可被授权的检索使用 |
| `failed` | 索引失败，保留失败原因和重试入口 |

规则：

- 团队/企业文档上传后进入 `processing`，成功后 `ready`。
- 文档版本通过新建修订产生，不覆盖历史修订；检索结果引用具体 revision。
- 个人草案发布/晋升到团队或企业需要人工确认并创建目标知识资源；不是把原记录更换所有者。
- 项目只挂载企业/团队集合；个人空间不可被项目挂载。

### 6.2 项目知识挂载

- 挂载状态：`active` / `revoked`。
- 挂载可以跟随集合最新 ready 版本，也可以固定到集合快照；固定后不能隐式改指向。
- Manager/worker Agent 的检索权限按项目挂载、知识空间所有权和运行令牌过滤；个人 KB 除非所有者显式授权，不进入 Run。
- 删除/撤销挂载后，后续检索不可再使用；已被引用的产物和引用版本保留。

## 7. 消息投递

Agent 消息使用持久化投递，不直接做 Agent-to-Agent 网络连接：

| 状态 | 说明 |
|---|---|
| `queued` | 已持久化，等待 Gateway 投递 |
| `delivered` | 已送到 Agent Node/收件箱，等待确认 |
| `acked` | 接收方已确认 |
| `failed` | 永久失败或重试耗尽 |
| `expired` | 超过项目/消息 TTL |

- 至少一次投递，接收方按 message/idempotency key 幂等。
- 触发 Run 的消息和只通知的消息必须区分；消息不会绕过 `Task` 状态机和人工授权。
- 项目内消息不能跨项目路由；没有企业级全局广播。

## 8. 必须被测试维护的全局不变量

1. `worker` Run 不早于人工执行授权；任何授权记录只能消耗一次。
2. 每个 active 项目同一时刻有且只有一个 active manager binding；manager 不能执行 worker Run。
3. 一个任务同一时刻最多一个活跃 worker Run；一次授权最多一个 worker Run。
4. `Task.human_owner_id` 始终是项目成员；审批和验收 actor 必须是人类用户。
5. 成员被移出项目后，其 Agent binding 失效、其人工任务不能被继续受理。
6. 跨企业、跨项目引用和消息一律拒绝；个人知识库不进入项目索引。
7. 所有状态变化写 outbox/审计；不依赖短时内存状态恢复。
8. 项目 `archived` 为不可逆终态：归档提交后项目内不存在非终态任务、不存在 `pending`/`approved` 执行授权，且 Guard 立即拒绝该项目的新任务/offer/授权/Run（见第 9 节）。

## 9. Project 生命周期状态机

项目的业务可用性由 `status` 驱动。与 Task 不同，Project 的状态图只有 `active → archived` 一条不可逆迁移；约束的主体是**归档事务的副作用**和**状态 × 操作守卫矩阵**。契约 `ProjectStatus`、`updateProject` 与本节为同一规则的两处表述，必须同步修改。

### 9.1 状态

| 状态 | 含义 | 备注 |
|---|---|---|
| `active` | 初始状态；正常进行成员管理、任务调度与知识挂载 | 目标契约要求创建时同事务绑定 manager（要求「恰好一个 active manager」只约束 active 项目）；C-03 真实绑定落表前为预留引用，见 §9.6 |
| `archived` | 终态；只读保留历史，不再执行工作，不调度新 Run | 不可回 `active`；不要求 active manager binding |

### 9.2 迁移

Project 是带版本的状态资源：`Project.state_version` 初始为 1，`PATCH` 必须携带 `expected_version`。服务端在项目行 `FOR UPDATE` 锁内比对版本，不匹配返回 409 `state_conflict`（`error.code = state_conflict`）；仅在字段或状态真实变化时递增 `state_version`。

| 动作 / 审计 action | 源状态 | 目标状态 | 执行者 | 规则与副作用 |
|---|---|---|---|---|
| `project.archived`（审计 action；不新增领域事件类型） | `active` | `archived` | 项目 owner/admin | 校验 `expected_version` 通过后执行下节「归档副作用」，`state_version` 递增 1 |
| 重复提交 `status = "archived"` | `archived` | `archived` | 项目 owner/admin | 仍需匹配 `expected_version`（过期版本 409）；匹配则幂等 no-op：返回 200，不递增 `state_version`、不重复触发副作用、不重复写 `project.archived` 审计 |
| 任何 `archived → active` | `archived` | 拒绝 | — | 409 `state_conflict`（`error.code = state_conflict`） |

### 9.3 归档副作用

`PATCH /projects/{project_id}`（携带 `expected_version`）提交 `status = "archived"` 时：**第 1、2、4 步在同一个 C 侧数据库本地事务内原子完成**（锁顺序 project → task）；**第 3 步的 worker Run 取消不在该本地事务内**，通过 B 的 Run 生命周期异步、幂等完成（外部 Run 取消不可能与本地 DB 提交原子合并）；第 5 步的 Guard 随本地事务提交立即生效。

1. **取消非终态任务**（本地事务内）：项目内所有处于 `open`/`offered`/`accepted`/`pending_authorization`/`authorized`/`in_progress`/`in_review` 的任务按 C-01 `cancel` 迁移到 `cancelled`：当前 `offered`/`accepted` 的 acceptance 置 `superseded`、清空 `assignee`、写入 `task.cancelled` outbox 事件（`reason = "project archived"`）。
2. **撤销执行授权**（本地事务内）：项目内所有 `pending`/`approved` 的 `TaskExecutionAuthorization` 置为 `revoked` 并记录 `revoked_at`、`state_version` 递增；即使其关联任务已是终态，残留 pending/approved 授权也不允许存活。
3. **取消活跃 worker Run**（异步、幂等，由 B-10 执行）：项目内非终态 worker Run 必须通过 Run 取消路径（B 拥有的 Run 生命周期，C 不直接改 `runtime.runs` 表）取消。B-10 消费带 `reason = "project archived"` 的 `task.cancelled` 事件或接收幂等取消请求，负责去重、重试直至对应 Run 进入终态。B-10 落地前 C 侧先保证第 1、2、4 步与第 5 步 C 侧入口的 Guard，Run 取消与联调作为跨任务开放项跟踪（见 §9.6 OI-3）。
4. **写状态、版本与审计**（本地事务内）：项目 `status` 改为 `archived`、`state_version` 递增 1，追加一条 `project.archived` 审计事件（`metadata` 含 `cancelled_tasks`）。项目归档不新增 `project.*` 领域事件类型——活跃任务取消已由 `task.cancelled` 事件承载，授权失效由授权状态查询保证。
5. **立即生效的 Guard 拒绝**：本地事务提交后，一切针对该项目的新建任务、发 offer、受理、授权决定、人工 `start_task`、`run_started` 必须返回 409 `state_conflict`（与 `authorization.md` §4 的 Guard 实时计算要求一致）。实现要点：`create_task` 先锁 project 行 `FOR UPDATE` 再写入（与归档按 project → task 串行化，防止快照后插入的任务漏取消）；`offer_task` 检查已锁的 project 行；task-first 命令在持有 task 锁后**非加锁**读取项目状态（绝不在持 task 锁时再锁 project 行造成锁序倒置），未完结任务的最终一致由归档持有的 task 行锁保证。

### 9.4 状态 × 操作守卫矩阵

| 操作 | `active` | `archived` |
|---|---|---|
| 读项目详情 / 成员列表 / 项目审计 | 允许（项目成员 / owner 或 admin） | 允许（同左，只读保留） |
| 项目内知识检索 | 允许（按知识 ACL） | 允许（历史知识只读检索） |
| 改 `name` / `description` | 允许（owner/admin） | 允许（owner/admin，作归档备注） |
| 改 `settings`（TTL 等） | 允许（owner/admin） | 409 `state_conflict` |
| 新增成员 / 改角色 / 移除成员 | 允许（owner/admin；受最后 owner/admin、成员责任保护约束） | 409 `state_conflict` |
| 绑定 / 更换 manager | 允许（owner/admin，且调用者拥有目标 Agent；原子替换） | 409 `state_conflict`（C-03 落地绑定后强制） |
| 知识挂载新增 / 修改 / 撤销 | 允许（owner/admin 或知识管理员） | 409（C-08/C-10 落地挂载接口后强制） |
| 新建任务 / 发 offer / 受理 / 授权决定 / 启动 Run | 允许（按 Task 状态机与 Guard 校验） | 409 `state_conflict`（项目 Guard 拒绝） |
| 归档项目（`status = "archived"`） | 允许（owner/admin，校验 `expected_version`） | 校验 `expected_version` 后幂等 200 no-op（不递增 `state_version`） |

注：矩阵中「新建任务 / 发 offer / 受理 / 授权决定」以及人工 `start_task`、C 侧 `run_started` 的项目归档 Guard 已在 `TaskStateMachineService` 强制（任务 HTTP 路由随 C-04/C-05/C-06 暴露后自动继承该守卫）；worker Run 创建接口入口的拒绝由 B-10 在创建 Run 前实时检查项目状态，知识挂载接口守卫由 C-08/C-10 落地时强制。归档后的 `name`/`description` 修改同样需要匹配 `expected_version`。

### 9.5 成员移除与任务责任（与契约口径一致）

`removeProjectMember`（DELETE `/projects/{project_id}/members/{user_id}`）在 `active` 项目上的行为：

- **自动释放**：该成员当前被 offer 的任务（`status = offered` 且 `assignee` 为该成员）在同一事务中释放——offer 置 `declined`（记 `declined_at`）、清空 assignee、任务回 `open`、写 `task.acceptance_declined` outbox 事件，审计 actor 记执行移除的管理员。
- **阻断保护**：若成员仍是任何非终态任务的 `human_owner_id`，或是 `accepted`/`in_progress`/`in_review` 任务的当前 `assignee`，移除返回 409（`state_conflict`），调用方须先将任务转派/取消。v0.1 没有自动任务转派命令，状态机不做隐式转派。
- **并发约束**：移除过程先锁 project 行，再对被释放和被阻断任务加 `FOR UPDATE`（project → task 锁顺序）；`offer_task` 同样先锁 project 行，保证并发受理/发 offer 与移除不产生丢失更新或指向已移除成员的孤儿 offer。

### 9.6 跨任务依赖与待闭合项（开放跟踪记录）

以下规则属于目标契约，但依赖尚未落地的 B/C 任务表或服务。它们**不是 C-02 已完成项**，在对应任务落地时必须闭合并以测试证明：

| 编号 | 待闭合项 | 责任归属与前置依赖 | C-02 当前基线 | 闭合验收条件 |
|---|---|---|---|---|
| **OI-1** | 项目创建/换绑时真实创建 manager binding、校验 manager Agent 所有权与版本、保证 active 项目恰好一个 active manager、manager owner 必须为项目管理员、manager 原子替换 | **C-03** 主导项目创建/换绑编排，调用 **B-03** 绑定服务；依赖 **B-02** `Agent`/`AgentVersion` 表与 **B-03** `agent.project_agent_bindings` 表。职责边界：B 拥有 binding 表和绑定领域服务/原子不变量，C-03 在创建/换绑流程中同事务调用（消除 B-03 与 C-03 清单中“manager 原子替换”的重叠表述） | 仅存 `manager_agent_id`、`manager_agent_version_id` 与预留 `manager_binding_id`（无外键、无真实 binding 行，不校验 Agent 存在性或所有权） | 新项目创建事务以预留 `manager_binding_id` 为主键插入 `role=manager` 的真实 binding 行；非本人拥有的 Agent 或非 active 版本拒绝；并定义存量预留项目（C-03 前创建）的补绑/迁移方案与测试；归档项目绑定/换绑 409 |
| **OI-2** | 成员移除/降权时失效其 worker Agent bindings；manager binding 存续期间其 owner 必须保持项目管理员 | **B-03** 提供绑定表与绑定失效契约；**C**（C-02 接口扩展/C-15）在 `remove_member`、`update_member_role` 接入；**X-04** 安全验收覆盖 | 仅完成 offered 自动释放、任务责任阻断、最后 owner/admin 保护与成员删除；不触碰 binding | B-03 绑定契约可用后同事务/可靠事件级联失效 worker binding；manager owner 非替换直接降权/移除返回 409；补齐集成测试并通过 X-04「成员移除后 Agent 失效」用例 |
| **OI-3** | 归档时取消全部非终态 worker Run（B-10）；新建 worker Run 入口拒绝已归档项目（B-10 Run Guard） | **B-10**（Worker Run 编排与取消路径）主责；**C-15 / X-04** 提供归档与隔离联调验证。Run 取消不在 C 的归档本地 DB 事务内，按异步幂等语义验收 | C 本地事务已取消全部非终态任务并撤销全部 pending/approved 授权；C 侧 `run_started` 等入口已拒绝归档项目 | B-10 消费 `task.cancelled`（`reason="project archived"`）或幂等取消端口，去重/重试直至对应非终态 Run 全部进入 `cancelled`/终态；B-10 创建 Run 前实时检查项目非 `archived`；补充「带活跃 worker Run 的项目归档后 Run 全部取消且新 Run 被拒绝」联调测试 |

