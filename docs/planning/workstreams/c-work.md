# Phase 1 角色任务清单：C — 项目 / 任务 / 知识

> 状态：C 的独立开发清单 v0.3，拆分自 [Phase 1 开发分工总览](../phase1-work-breakdown.md)。
> 日期：2026-12-18
> 本文件包含 C 的全部 16 项实现任务、C 在跨角色任务中的责任和管理前置项；C 可以据此独立排期、开发和验收，再进入 X 任务集成。
> 依据：[Phase 1 方案](../phase1-plan.md)、[架构总览](../../architecture/overview.md)、[接口契约](../../architecture/interface-contracts.md)、[开发规范](../../engineering/development-standards.md)

## 1. 责任边界

**C 负责：** 项目、项目成员与角色、任务状态机、TaskAcceptance、人工执行授权、验收/退回、产物、三层知识库、知识挂载和检索 ACL。

**C 不负责：** 不创建 worker Run；不直接处理 DSH 会话或 Agent Node；不决定 Agent 资产/Runtime；不维护企业成员和权限系统的第二套实现。

**关键边界：** C 拥有任务状态和人工执行授权；B 只能在 C 产生有效授权后创建 worker Run。C 提供公开任务/授权接口和 X-01 测试桩，B 可通过 fake 独立开发；真实调用在 X-02/X-04/X-05 验证。

## 2. 独立开发约定

C 的实现任务只依赖本文件中的 `C-xx`、`X-00` 平台起步包、`X-01` 的契约/桩或外部管理前置件（`P-xx`）；不依赖 B/D/A 的实现任务。

C 拥有并需要在 W2 contract cut 前提供的契约切片：

| 契约/接口 | 消费方 | 最低交付 |
|---|---|---|
| 项目、项目成员、项目设置 | A/B/D | C-16 W2 schema/mock；W4 随 X-01 冻结 |
| Task、TaskAcceptance、TaskExecutionAuthorization、Review、Artifact | A/B/D | C-16 W2 schema/mock；W4 冻结 |
| 知识空间、文档/修订、检索、挂载、引用、知识 ACL | A/B/D | C-16 W2 schema/mock；W4 冻结 |

C 的独立测试方式：使用 fake IAM/权限、fake Agent/Run/结果回写、fake 通知/outbox 和本地对象存储测试桶；不启动 A 的完整 IAM 或 B 的完整 Run 服务，也能通过 C 的状态机、HTTP、索引和检索测试。真实 A/B 集成在 X-02 至 X-08。

## 3. 你的任务

| ID | 工作包 | 交付与验收 | 独立依赖 | 窗口 |
|---|---|---|---|---|
| **C-01** | **Task、Acceptance、Authorization 状态机** | 实现文档中的状态、迁移、守卫、并发版本和领域事件；人工/Agent 两分支；禁止无授权迁移；单元测试覆盖每个 transition | — | W1–6 |
| **C-02** | **项目和项目成员** | 项目 CRUD、项目成员/角色、项目归档、至少一个 owner/admin、成员移除级联（Agent 失效、任务释放/转派保护）；跨团队成员显式加入；隔离测试 | X-00、X-01 IAM/authz 契约桩 | W3–9 |
| **C-03** | **项目创建和设置** | 项目创建同事务绑定 manager；每 active 项目恰好一个 manager；manager owner 必须项目管理员；更换 manager 必须原子；offer/auth TTL 设置；不能出现无 manager 项目 | C-02、X-01 project/agent-binding 契约桩 | W4–9 |
| **C-04** | **任务查询、看板和详情 API** | 任务创建/列表/筛选/详情、子任务、评论、人工责任人；项目成员作用域；分页和搜索；状态展示；契约测试 | C-01、C-02 | W7–12 |
| **C-05** | **Offer 与受理生命周期** | 人工和 Agent 的 offer、accept/decline、auto/manual 模式、owner 手动受理、过期、acceptance 历史；当前 acceptance 唯一；受理不创建 Run；提供公开接口供 B-09 消费，真实消息联调在集成轨 | C-01、C-04 | W7–12 |
| **C-06** | **人工执行授权** | Agent 受理后生成 pending 授权；人工 owner/admin 决定；scope/budget 快照；reject/expire/revoke；审批人权限；状态与事件；无授权不可进 authorized；Agent 不能审批 | C-01、C-05、X-01 authz 契约桩 | W7–13 |
| **C-07** | **验收、退回和重新派发** | 人工/Worker 完成提交、`in_review`、approve/return、退回后新周期；通过 X-01 Run 结果契约处理失败/失联回 open；旧 acceptance 和授权不可复用；保留历史 | C-01、C-06、X-01 run-result 契约桩 | W9–15 |
| **C-08** | **知识域模型和存储** | 企业/团队/个人空间、集合、文档、修订、Chunk、快照、Grant、项目挂载实体；对象存储元数据；无项目知识库；AI 内容默认个人草案 | X-00、X-01 authz 契约桩 | W4–10 |
| **C-09** | **知识解析与索引 Worker** | Markdown/PDF 解析、切分、embedding、索引、重建、失败重试；修订状态 `draft/processing/ready/failed`；任务幂等；内容权限与存储 | C-08、X-01 outbox/event 契约桩 | W8–15 |
| **C-10** | **检索、ACL、挂载和引用** | 混合全文/向量检索；企业/团队/个人和项目挂载过滤；latest/pinned 快照；引用带文档/版本；项目成员和 Run Token 均走同一授权；跨层越权测试 | C-08、C-09、X-01 authz 契约桩 | W9–16 |
| **C-11** | **个人知识草案、Agent 沉淀和晋升** | Agent 只能写所有者个人草案；草案不进入项目检索；从个人发布/复制到团队/企业需要目标写权限和人工确认；保留来源与审计 | C-09、C-10、X-01 knowledge MCP 契约桩 | W12–19 |
| **C-12** | **收件箱和我的工作读模型** | 待授权、待验收、人工 offer、Agent 异常、配额提醒的查询；未读/已读；按用户/项目过滤；消费 X-01 通知契约，错误和空状态测试 | C-04、C-06、X-01 notification 契约桩 | W11–17 |
| **C-13** | **产物和结果关联** | 产物/PR 链接、版本、校验和、与 task/run 关联、项目权限、列表查询；人工上传和 Agent 上传共用规则 | C-01、C-04 | W10–15 |
| **C-14** | **审计和配额业务钩子** | 任务/授权/项目/知识关键动作产生审计；通过 X-01 契约接入配额/审计 provider；重试/并发不会多扣额度；事件不丢 | C-04、C-06、X-01 quota/audit 契约桩 | W5–14 |
| **C-15** | **C 域隔离和安全测试** | 无授权 Run 前置状态、manager 自派/审批拒绝、成员移除级联、任务越权、个人 KB 隔离、知识 ACL、跨企业/项目/团队、并发版本；纳入 X-04 | C-01、C-02、C-06、C-10 | W6–21 |
| **C-16** | **C 域契约和文档** | 任务、受理、授权、知识、产物和领域事件 schema；mock 数据、字段说明、生成物校验和示例；W2 供 B/D 使用，W4 随 X-01 冻结 | — | W1–2 |

> **C-02 跨任务待闭合跟踪项**：manager binding 真实创建与所有权校验（C-03 + B-02/B-03）、成员移除 worker binding 失效与 manager-owner 保护（B-03 + C）、归档取消活跃 worker Run 与 Run 创建 Guard（B-10 + C-15/X-04）的当前基线和闭合验收条件，统一登记在 [state-machines.md §9.6](../../architecture/state-machines.md#96-跨任务依赖与待闭合项开放跟踪记录)。C-02 未声称这三项已完成。

## 4. 跨角色任务中的责任

完整的 X 任务验收标准见[总览第 5 节](../phase1-work-breakdown.md)。C 的承诺如下：

| ID | C 的角色 | C 的交付/承诺 | 窗口 |
|---|---|---|---|
| **X-00** | Participant | 提供项目/任务/知识模块的包结构、迁移入口和数据库接入，确保 A 的平台起步包可独立加载 C 模块 | W1–2 |
| **X-01** | Participant | 交付 C-16 的 schema/fixture/mock，评审状态和事件信封，配合 W4 冻结 | W1–4（W2 cut） |
| **X-02** | Participant | 提供 Task/Acceptance/Authorization 状态、测试夹具和人工授权 PoC 支持；不单独发起 worker Run | W1–4 |
| **X-03** | Participant | 提供项目、任务、授权和知识权限的测试数据和隔离用例，接入双用户/双 Runtime 拓扑 | W2–9 |
| **X-04** | Participant | 提供 C-15 的权限/状态/知识 ACL 安全测试和复现数据 | W8–15（RC 复跑） |
| **X-05** | Participant | 提供任务/授权/知识状态在故障、恢复和升级场景的验证数据与修复 | W22–26 |
| **X-06** | Participant | 修复试点中的项目/任务/知识问题和数据迁移 | W27–30 |
| **X-07** | Participant | 提供 C 域公开文档、接口示例和发布验证 | W31–32 |

> `X-08` 为 B/D 的 DSH 联合技术线；C 不参与 DSH 兼容回归，只在知识检索/任务数据与 DSH 连接处提供契约测试数据。

## 5. 管理前置和外部阻塞

完整管理清单见[总览第 13 节](../phase1-work-breakdown.md)。C 需要关注：

- **P-01 产品负责人**：任务审批人、退回规则、知识治理和知识晋升的产品决策不能在开发中临时改变。
- **P-02 QA**：C 的状态机、知识索引/检索和 ACL 需要自动化回归；X-04 不能只靠开发自测。
- **P-05 工具链**：Python 3.12+、Node 24.22.3；控制面模块和知识 Worker 依赖该基线。
- **P-06/P-08 容量**：D 前端积压会推迟 C 的页面验收；A 的授权/配额平台若超载，C 不能通过跳过契约绕过。
- **P-07 界面规格**：任务、审批、知识页面的 UX 规则需产品负责人确认。

## 6. 本文件完成标准

- C 的实现任务测试可在不启动 A/B/D 业务服务的情况下通过；跨域使用 X-01 契约、mock 或 fake。
- Task/Acceptance/Authorization 的所有状态迁移、拒绝/过期/撤销/失败/退回路径有测试；无授权不进入 authorized，不创建 worker Run。
- 管理规则、权限、审计和配额通过 C-15 和 X-04；知识 ACL、个人草案、项目挂载和引用权限无越权。
- C-16 在 W2 提供 B/D 可用契约；迁移可回滚；无项目知识库、无企业 Agent 注册中心等边界不被破坏。
- 不以“等 B 的 Run”或“等 A 的权限服务”为 C 实现开发的前置理由。

## 7. 参考

- [开发分工总览与集成任务](../phase1-work-breakdown.md)
- [接口契约](../../architecture/interface-contracts.md)
- [开发规范](../../engineering/development-standards.md)
- [数据模型](../../architecture/data-model.md)
- [状态机](../../architecture/state-machines.md)
- [领域术语](../../architecture/domain-glossary.md)
