# Phase 1 角色任务清单：B — Agent 平台 / 执行与通信

> 状态：B 的独立开发清单 v0.3，拆分自 [Phase 1 开发分工总览](../phase1-work-breakdown.md)。
> 日期：2026-12-18
> 本文件包含 B 的全部 18 项实现任务、B 在跨角色任务中的责任和管理前置项；B 可以据此独立排期、开发和验收，再进入 X 任务集成。
> 依据：[Phase 1 方案](../phase1-plan.md)、[架构总览](../../architecture/overview.md)、[接口契约](../../architecture/interface-contracts.md)、[开发规范](../../engineering/development-standards.md)

## 1. 责任边界

**B 负责：** Agent 资产与版本、Runtime、项目 Agent 绑定/目录、DSH Adapter、Agent Node、Agent Gateway、调度、A2A 消息、Run 生命周期和工具审批桥。

**B 不负责：** 不创建或审批 `TaskExecutionAuthorization`；不直接改 Task 状态或写 Task 表；不决定项目成员和知识 ACL；不 fork DSH 内核。

**关键边界：** C 拥有 Task、Acceptance、Authorization 和知识状态。B 通过 X-01 的契约/接口消费它们；B 只能在 C 产生有效授权后创建 worker Run，并把 Run 结果通过契约回写。

## 2. 独立开发约定

B 的实现任务只依赖本文件中的 `B-xx`、`X-00` 平台起步包、`X-01` 的 B/C/A 契约/桩或外部管理前置件（`P-xx`）；不依赖 C/D/A 的实现任务。

B 拥有并需要的契约切片：

| 契约/接口 | 消费方 | 最低交付 |
|---|---|---|
| Agent、AgentVersion、Runtime、ProjectAgentBinding、项目 Agent 目录 | A/C/D | B-19 W2 schema/mock；W4 随 X-01 冻结 |
| Run、RunEvent、Gateway 帧、租约和工具审批协议 | A/C/D | B-19 W2 schema/mock；W4 冻结 |
| A2A 消息、订阅、MCP 工具协议 | A/C/D | B-19 W2 schema/mock；W4 冻结 |

B 的独立测试方式：用本地 DSH test process、fake IAM/权限、fake Task/Authorization 和 Gateway 测试客户端运行 B 的组件测试；不启动 C 的完整任务服务或 D 的完整客户端，也能验证 Agent/Run/消息核心逻辑。真实 C/A/D 集成在 X-02 至 X-08。

**任务变更说明：** 原 DSH 兼容回归和升级流程已并入 X-08；新增 B-19 负责 B 域契约切片和 fixture。

## 3. 你的任务

| ID | 工作包 | 交付与验收 | 独立依赖 | 窗口 |
|---|---|---|---|---|
| **B-01** | **DSH `v0.3.0-rc.4` 远程执行技术验证** | 确认官方启动、流式事件、取消、工具审批、产物回传和中断恢复边界；用本地 bridge 跑通真实远程 Run；不 fork 内核；形成适配层边界说明/ADR | — | W1–4 |
| **B-02** | **Agent 资产、版本和 Runtime API** | `Agent`、`AgentVersion`、`Runtime` 数据模型/API；用户所有权、版本不可变、Runtime 绑定、状态和配额钩子；没有企业 Agent 注册中心 | X-00、X-01 Agent/authz 契约桩 | W4–8 |
| **B-03** | **项目 Agent 绑定和目录** | manager/worker binding、每个 active 项目恰好一个 manager、manager 不可 pause、成员入驻/移除/自动受理/订阅字段、Manager 原子替换、目录过滤和容量；通过 X-01 的项目/绑定契约与 C 对接，真实联调在集成轨 | B-02、X-01 project/agent-binding 契约桩 | W4–9 |
| **B-04** | **Agent Gateway v1 服务端** | Runtime 注册、节点认证、心跳、lease、命令 ACK、事件入库、离线连接和重连；重复命令幂等；只允许出站连接 | B-01、X-01 auth/token 契约桩 | W3–9 |
| **B-05** | **本地 Agent Node bridge** | DSH Adapter 驱动、启动/停止、run 事件、取消、工具审批、产物、租约心跳、重连；向 D 提供独立 bridge 进程协议，客户端生命周期由 D-13 集成；渲染进程不执行 | B-01 | W2–9 |
| **B-06** | **团队受管 headless Agent Node** | 独立部署/注册/心跳/并发；与本地节点使用相同协议；暴露健康状态和日志；用于常驻 manager Agent；部署文档 | B-04、B-05 | W7–14 |
| **B-07** | **DSH Adapter 与 MCP 工具桥** | 官方 DSH 接口封装；任务/目录/消息/知识/产物最小工具；Run Token scope 和禁用工具；密钥不出控制面；工具调用测试 | B-01、X-01 auth/token 契约桩 | W2–12 |
| **B-08** | **项目调度服务和 scheduler Run** | manager 在项目级角色下触发 scheduler Run、订阅/能力匹配、通过工具创建/转派任务、不处理 worker 执行、不审批；manager 离线时人工降级 | B-03、B-04、B-07、B-09、X-01 task 契约桩 | W8–14 |
| **B-09** | **Offer/受理交付链** | 通过 X-01 的 Task/Acceptance 契约创建 offer、Gateway 投递、`task.accept/decline` 回传、受理记录由 C 的实现消费；受理阶段不创建 Run、不返回任务数据；自动/人工策略区分；TTL/拒绝处理 | B-04、B-07、X-01 task-authorization 契约桩 | W8–13 |
| **B-10** | **Worker Run 编排** | 仅在 C 人工执行授权后创建；通过 Task/Authorization 契约消费授权；每个任务最多一个活跃 worker Run；启动/完成/失败/失联/取消通过契约回写；失败不自动复用旧授权；无授权不执行测试 | B-03、B-04、B-05、X-01 task/auth 契约桩 | W6–15 |
| **B-11** | **自动受理策略** | Agent Node 在收到 offer 时按 binding `auto_accept` 决策；服务端校验自动模式；关闭时仅 owner 手动受理；自动受理仍进入人工执行授权等待 | B-09、X-01 task acceptance 契约桩 | W10–16 |
| **B-12** | **工具审批桥** | 将 DSH 工具审批请求持久化并交给人类决策；支持 approve/reject/expire、Run `waiting_approval`、审批拒绝后恢复；Agent 不能自批；与工具策略测试 | B-07、B-10 | W10–16 |
| **B-13** | **A2A 消息、订阅和离线队列** | 项目内 inbox、定向消息、进度/完成通知、订阅匹配、TTL、重试、幂等、离线重放；跨项目/跨企业消息拒绝；不提供 Agent 直连 | B-03、B-04、B-09 | W11–19 |
| **B-14** | **知识检索 MCP 和 Run Token 集成** | 按项目挂载、知识归属和 Run scope 检索；引用/版本返回；个人 KB 默认不进入；Agent 个人草案写入限于所有者 Run；越权/跨项目测试 | B-07、X-01 knowledge search 契约桩 | W10–15 |
| **B-15** | **产物和工作结果链路** | Agent/DSH 产物上传到对象存储、登记 `Artifact`、关联 task/run、PR 链接、校验和与权限；人工/Agent 两条路径可用 | B-10、X-01 artifact 契约桩 | W10–15 |
| **B-16** | **Run 事件流、重放和重连** | 持久化 `seq`、事件去重、游标补拉、WebSocket/事件推送、gap 检测、重连、run 状态和事件一致性；D 控制台可消费 | B-04、B-05、B-10 | W10–20 |
| **B-17** | **Runtime 健康、调度和降级** | 节点在线/心跳决策、可用 Runtime 选择、并发上限、manager 离线/不可用时的人工降级、与配额契约联动、跨项目 Runtime 拒绝 | B-04、B-08、B-10、X-01 quota 契约桩 | W12–20 |
| **B-19** | **B 域契约切片和 fixture** | Agent、AgentVersion、Runtime、ProjectAgentBinding、Run/Gateway/A2A/MCP 协议的类型 schema、示例、mock 和 fake adapter；W2 供 C/D 消费，W4 随 X-01 冻结；不能与其他角色的 schema 脱节 | — | W1–2 |

## 4. 跨角色任务中的责任

完整的 X 任务验收标准见[总览第 5 节](../phase1-work-breakdown.md)。B 的承诺如下：

| ID | B 的角色 | B 的交付/承诺 | 窗口 |
|---|---|---|---|
| **X-00** | Participant | 提供 Node/TS 工作区、Agent Node/bridge 的工程脚手架和 CI 接入，支持平台起步包独立构建 | W1–2 |
| **X-01** | Participant | 交付 B-19 的 schema/fixture/mock/fake，评审跨角色信封，配合 W4 冻结 | W1–4（W2 cut） |
| **X-02** | Lead | DSH 远程执行垂直切片：本地 bridge、真实 DSH 会话、流式事件、取消、工具审批和最小 A2A 消息 | W1–4 |
| **X-03** | Participant | 提供本地/团队 Agent Node 和 Agent/Run 测试夹具，接入双 Runtime 集成拓扑 | W2–9 |
| **X-04** | Participant | 提供无授权不运行、manager/worker 边界、Runtime、Gateway 和消息重放的安全测试 | W8–15（RC 复跑） |
| **X-05** | Participant | 提供 Run/事件恢复、节点重连、租约/幂等和 DSH 兼容证据 | W22–26 |
| **X-06** | Participant | 修复试点中的 Agent/Run/消息问题并提供运行支持 | W27–30 |
| **X-07** | Participant | 提供 Agent Node/协议的公开构建说明、源码/配置清单和发布验证 | W31–32 |
| **X-08** | Lead | DSH 兼容矩阵、Adapter/壳层/Agent Node 回归、升级检查清单；W26 前完成 RC 回归 | W1–4、W22–26 |

## 5. 管理前置和外部阻塞

完整管理清单见[总览第 13 节](../phase1-work-breakdown.md)。B 需要关注：

- **P-02 QA**：B 的 Agent/Run/消息测试需要自动化测试支持；X-04 和发布门禁不能只靠人工验证。
- **P-05 工具链**：DSH 客户端已是 `v0.3.0-rc.4`；剩余配置 Node 24.22.3，B-01/B-19 和 X-08 依赖该基线。
- **P-08 容量复核**：W4 按 PoC 结果复核 B 的 DSH 适配和 Run/通信工作量。
- **P-06 前端减负**：B 不承担 UI，但如 D 积压，B 不参与 React 页面开发，需项目负责人另定。
- **P-01/P-07**：B 提供 Agent/Run/消息的用户体验规则和技术约束，供产品负责人确认。

## 6. 本文件完成标准

- B 的实现任务测试可在不启动 A/C 的实现服务、不启动 D 的完整客户端的情况下通过；跨域使用 X-01 契约、mock 或 fake。
- B 不直接写 Task 表；worker Run 只在 C 的人工执行授权后创建；无授权 Run 测试为零。
- manager 唯一、manager 不可兼任 worker、成员移除后 binding 失效、跨项目消息/Runtime 拒绝均由独立测试覆盖。
- B-19 在 W2 可被 C/D 消费；X-02 在 W4 形成可演示技术切片；X-08 在 W26 前形成 RC 回归记录。
- 不再存在以“等 C/A/D 合并”为由的 B 实现任务排期。

## 7. 参考

- [开发分工总览与集成任务](../phase1-work-breakdown.md)
- [接口契约](../../architecture/interface-contracts.md)
- [开发规范](../../engineering/development-standards.md)
- [数据模型](../../architecture/data-model.md)
- [状态机](../../architecture/state-machines.md)
