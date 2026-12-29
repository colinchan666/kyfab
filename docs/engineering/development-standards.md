# 开发规范（Phase 1）

> 状态：v0.1，并行开发基线  
> 生效日期：2026-12-18  
> 适用范围：Kyfab Phase 1 的控制面、客户端发行版、Agent Node bridge、协议和文档。  
> 规范来源：[Phase 1 方案](../planning/phase1-plan.md)、[架构总览](../architecture/overview.md)、[接口契约](../architecture/interface-contracts.md)。如发生冲突，以 Phase 1 方案中的产品和安全决策为准，并由 A 发起 ADR 或契约变更。

## 1. 固定基线

| 项目 | Phase 1 基线 |
|---|---|
| DSH | **`v0.3.0-rc.4`**，固定上游版本/commit；禁止自动跟随最新版 |
| DSH 客户端形态 | 基于 DSH Desktop 的企业发行版（薄 fork + 工作台 bundle）；只做 Windows/macOS |
| 控制面 | Python 3.12+，独立后台；**不使用 Node 作为控制面运行时** |
| Python 工具链 | `uv`、`ruff`、`mypy`、`pytest`；FastAPI、Uvicorn、Pydantic v2、SQLAlchemy 2、Alembic、asyncpg、Celery、Redis、Authlib |
| Node/TypeScript | 遵循 DSH `v0.3.0-rc.4` 的 engines：`^24.22.3 || >=26.13.1`；当前开发固定 Node **24.22.3** |
| JS 工具链 | DSH 基线使用 pnpm 11.28.5；TypeScript、oxlint、Vitest 跟随固定 DSH 版本，不单独升级 |
| 数据库 | PostgreSQL 17 + pgvector；Redis；S3 兼容对象存储（MinIO 或外部 S3） |
| 部署 | Docker Compose 与 VM 原生 systemd 均支持；控制面不托管浏览器工作台 |
| 本地开发依赖 | VMware 上的 Ubuntu 24.04 LTS VM；PostgreSQL 17/pgvector、Redis、MinIO 作为原生 systemd 服务运行，监听 VM loopback，由宿主 SSH tunnel 访问；本地开发不使用 Docker |
| 客户端交付 | Windows/macOS 企业桌面发行版；浏览器 Web、Linux、移动端不在 Phase 1 |
| 许可 | 项目自有 source-available 许可待定稿；DSH 为 MIT；外部贡献需 CLA |

当前开发环境的 Node 或 Python 版本不满足本表时，先升级工具链再开始实现。不能通过降低 DSH Node 要求或绕过 DSH 类型检查来适配旧环境。

## 2. 仓库与模块边界

### 2.1 目录职责

| 目录 | 内容 | DRI |
|---|---|---|
| `apps/control-plane/` | Python 控制面：企业/团队、IAM、权限、项目、任务、知识、Run 编排、Agent 目录 | A（平台/企业），B（Agent/Run），C（项目/任务/知识） |
| `apps/workbench-bundle/` | DSH 客户端工作台 UI bundle 和前端共享组件 | D |
| `apps/agent-node/` | 本地/受管 Agent Node bridge、DSH Adapter、消息与任务桥 | B |
| `apps/desktop-fork/` | 固定 DSH Desktop 版本上的薄壳补丁、构建和发行资源 | D |
| `packages/protocol/` | OpenAPI、JSON Schema、事件信封、协议生成物 | A 维护契约基础设施；B/C 维护各自领域 schema |
| `packages/ui/` | 设计系统和不依赖控制面的共享 UI 组件 | D |
| `deploy/` | VMware 开发 VM 配置、systemd、Docker 部署资产和环境模板 | A |
| `docs/` | 产品方案、架构、ADR、契约、运维和贡献文档 | 各模块 DRI |

### 2.2 依赖规则

- 控制面是模块化单体，不是按领域拆成多个可独立部署服务。模块边界按数据所有权和接口划分。
- 模块之间只能通过公开的领域服务接口、命令或版本化事件交互；禁止跨模块直接读写数据库表。
- `kyfab.modules.*` 等应用/领域层不得依赖 `kyfab.api.*`。领域/服务层使用自有领域异常，HTTP 错误映射由 API 边界集中完成。
- `packages/protocol/` 是跨语言契约源。控制面和 UI 不得各自复制一份“看起来差不多”的类型。
- 客户端 UI 不访问数据库、不访问 Agent Node 的本地服务地址，也不直接信任任何客户端传入的权限字段。
- DSH Adapter 只通过 DSH 官方接口和本项目的 MCP 工具桥访问 DSH；业务逻辑不放进 DSH 内核或 DSH Desktop 壳层补丁。
- 禁止引入企业级 Agent 注册中心；计划中的 `packages/` 或其他目录不得生成该概念的实现。
- 禁止在项目下创建第四层知识库；项目只能挂载企业/团队知识集合。

## 3. 契约优先和变更控制

1. **契约先于实现。** 一个接口或事件在实现前必须进入 `docs/architecture/interface-contracts.md`；跨模块实现前由相关 DRI 和 A 评审。
2. **REST API 版本在路径中。** Phase 1 使用 `/api/v1`；破坏性变更只能发布新主版本或通过明确的兼容迁移，不能静默修改字段语义。
3. **事件类型带 schema version。** 新增可选字段可使用兼容演进；删除或改变必填字段需要新事件版本。
4. **OpenAPI 和 AsyncAPI/JSON Schema 是从契约生成的机器可读产物。** 生成物不手工修改；生成规则和校验在 W1–2 固化，W2 发布可供各角色独立开发的 contract cut 和 mock，W4 随 M1 PoC 冻结。
5. **统一协议规范。** HTTP API、领域事件、Agent A2A 消息和 Agent Gateway 命令使用本仓库的字段命名和信封约定，不各自发明格式。
6. **契约只由 DRI 改。** 任务/授权契约由 C 负责，Agent/消息契约由 B 负责，IAM/通用信封由 A 负责，客户端只消费并反馈。跨域变更需要相关双方评审。
7. **禁止未公开字段依赖。** 页面和 Agent 工具不得假设响应中存在未在契约声明的字段；临时 mock 也必须由正式 schema 生成。

## 4. 编码规范

### 4.1 Python 控制面

- 使用 Python 3.12+，依赖由 `uv` 管理；禁止把 Node/TypeScript 包引入控制面。
- 格式化和静态检查使用 `ruff`，类型检查使用 `mypy`；公共函数和跨模块接口必须有完整类型标注，边界层禁止裸 `Any`。
- API 层只负责请求解析、认证、权限入口、用例调用和响应映射；业务规则放在领域/应用服务层；数据库访问封装在 repository/adapter。
- 对按离散 action、资源类型、状态或通知类型分派的共享逻辑，应使用集中映射或注册表，不能在共享控制流中持续追加 `if/elif`。新增成员应主要通过登记数据或处理器完成；未登记 key 必须默认拒绝或显式失败，并用测试检查枚举与映射完整性。纯角色到动作规则可以数据化；所有权、self-only、资源上下文等条件保留为独立规则，不要强塞进单一表；局部输入校验和固定少量分支的业务逻辑不要求机械改成表。
- 所有外部输入经过 Pydantic 校验；所有状态写入使用显式状态机方法，不在 router 或数据库触发器中拼业务状态。
- 时间一律使用带时区的 UTC 存储和 RFC3339 输出；禁止用本地时间或 naive datetime 做持久化。
- TTL、timeout、batch size、leeway、重试次数和轮询间隔等可运维参数必须来自 `core/config.py` 的类型化配置；算法常量和领域固定规则不在此列。
- 事件循环内不得直接执行同步 I/O。外部客户端应提供 async 边界，底层同步 SDK 只能通过线程池调用并对调用方隐藏同步 client。
- 数据库写入必须位于事务内；需要写入领域事件时与业务写入在同一事务中写 outbox。
- 跨模块调用只依赖公开服务接口；不得 import 其他模块的内部包，不得直接查询其他模块的表。
- 所有错误使用项目统一异常类型和错误码，不把堆栈、SQL、密钥、内部 URL 暴露给客户端。
- 标识符：表名/列名使用 `snake_case`；枚举值使用小写 `snake_case` 或明确约定的值；ID 使用 UUIDv7。

### 4.2 TypeScript 客户端和 Agent Node

- 启用 TypeScript 严格模式；禁止滥用 `any` 和未验证的 JSON 断言。API 类型和事件类型从协议生成物导入。
- 工作台 bundle 使用 DSH 固定版本的 React/Electron 兼容工具链；不引入第二套 React 或破坏 DSH 客户端模块加载。
- 渲染进程不启用 Node 集成，不直接执行 shell、文件系统或 DSH 会话命令；需要系统能力时通过客户端主进程的白名单 IPC。
- Agent Node 使用 Node/TypeScript；DSH Adapter 与业务 adapter 分层，不能把 DSH 的私有内部接口传播到控制面。
- 客户端不复制控制面业务规则；可以为了 UX 提前校验，但最终授权和状态迁移只能由服务端决定。
- 生成的 OpenAPI/JSON Schema 类型不得手工修改；生成器配置属于协议包。

### 4.3 SQL 和迁移

- 使用 Alembic 管理迁移；迁移文件提交前必须经过 review，并可在空库和上一版本库上执行。
- 采用 expand/contract 方式修改表结构：先加字段/表并双写或回填，再切换读取，最后移除旧结构；不得在无部署方案时直接 drop/rename。
- 每个租户实体必须带 `enterprise_id`；项目工作对象必须带 `project_id`；跨企业、跨项目访问由查询和作用域强制过滤。
- 核心关系使用外键和数据库唯一约束；无法用约束表达的业务不变量（例如项目管理员身份）由应用事务校验。跨多行的不变量必须在同一事务内用行锁、原子条件更新或约束保证，并覆盖并发写入测试；不能只做无锁的先读后写。
- 数组/JSONB 只用于边界稳定、结构校验明确的 payload；核心状态、金额、权限和关联关系必须使用显式列。
- 高频查询必须定义索引并由查询路径证明；不得用全表扫描替代项目/企业过滤。
- 所有数据库迁移、枚举扩展和数据修复要提供回滚或向前修复方案。

## 5. API、事件和消息规范

- 使用 [接口契约](../architecture/interface-contracts.md) 中的路径、字段、状态机和错误格式。
- 写操作支持 `Idempotency-Key`；客户端重试必须复用同一个 key。服务端至少保存幂等结果到业务承诺窗口结束。
- 带 `Idempotency-Key` 的写接口必须复用共享的幂等编排能力，统一处理 scope、request fingerprint、replay 和结果存储；不得在每个路由复制 claim/replay/store 流程。需要返回不可持久化秘密（如 token/credential）的接口可以使用明确的专用重放逻辑，但不得保存秘密明文。
- 任务等状态对象使用 `state_version`；并发修改传 `expected_version`，冲突返回 `409 state_conflict`（`error.code = state_conflict`），不得最后写入覆盖。
- 事件通过 outbox 发布，采用至少一次投递；消费者按 `event_id` 去重。不得声称“恰好一次”。
- 实现 outbox dispatcher、worker 或其他跨进程副作用前，必须在设计或 PR 中写明交付语义、幂等键、重试与退避、毒丸/死信、consumer checkpoint 所有权和保留策略；未定义这些约定的异步接线不得合并。
- Agent 消息使用项目内信封、幂等键和确认机制；必须按项目 ID 隔离，跨项目消息一律拒绝。
- Agent Gateway 只作为控制面与 Agent Node 的消息通道；Agent 之间不直连、不互相暴露网络地址。
- 消息、知识文档、工具输出都视为不可信输入，不拥有权限，不自动成为系统指令。

## 6. 身份、授权和安全

- 所有项目数据访问必须同时校验企业成员状态、项目成员角色、资源归属和 Agent/Runtime 授权；UI 隐藏不是安全控制。
- 服务端授权决策必须统一通过 `AuthorizationService` 及公共 action policy 完成。路由和领域服务不得手写角色/权限集合；新增资源动作时扩展现有策略，self-only、所有者例外等规则也必须在策略中表达。
- Agent 的执行权限不得超过其所有者项目权限和项目绑定权限；工作 Agent 的工作 Run 必须有有效人工授权。
- 调度 Agent 不能审批执行、不能兼任工作 Agent、不能修改成员/权限/知识 ACL；相关用例需要在服务端拒绝，而非只靠提示词。
- 密钥、模型凭据、Git 凭据只存在执行节点或显式密钥服务，不能进入控制面日志、数据库、前端 bundle 或测试夹具。
- 日志不得包含 token、密钥、用户输入全文和敏感文件内容；必要的调试信息必须脱敏。
- 公开仓库的 CI 使用 mock 模型，不依赖内部模型账号或私有镜像；所有依赖可公开获取。
- 新增第三方依赖前检查许可证、维护状态和安全公告；不得引入 Multica 源码或资产。

## 7. 测试

- **单元测试**：纯领域逻辑、权限判定、状态机、配额计算和序列化。不可用网络或时间不稳定的断言替代。
- **集成测试**：PostgreSQL、Redis、对象存储和 outbox；本地集成测试连接 VMware 开发 VM，部署路径仍可为 systemd 或 Docker Compose。
- **契约测试**：HTTP/Schema、领域事件、Agent A2A 消息、Gateway 命令和 MCP 工具；实现与契约不一致时 CI 失败。
- **端到端测试**：Windows/macOS 客户端、一个控制面、至少两个 Agent Node；覆盖项目创建、Offer、受理、人工授权、Run、验收。
- **权限与安全测试**：跨企业、跨项目、项目成员移除、Runtime 所有者、个人知识库、Agent 消息注入、人工授权绕过。
- **故障测试**：节点断线、租约过期、重复事件、数据库重启、WebSocket 重连和自动更新中断。
- 核心安全测试（无授权 Run、跨项目、Manager 权限）必须失败即阻断发布；覆盖率只作为辅助指标。

## 8. 可观测性和故障处理

- 结构化日志包含 `request_id`、`enterprise_id`、`project_id`、`run_id`、`agent_id` 等可关联字段，但不得泄漏敏感内容。
- 每个跨服务链路使用 trace/span 关联浏览器/客户端、控制面、Agent Node 和 DSH 调用；Run 事件增加序号用于重放。
- 关键指标：任务各状态停留时间、授权等待时间、Offer 成功率、Run 成功率、节点在线率、消息积压、配额使用。
- 错误必须具有可操作错误码；客户端显示用户可理解的错误，服务端保留请求关联 ID。
- 发布前完成备份恢复和节点重连演练；不允许“重启后靠人工补数据”作为重试策略。

## 9. Git、评审和发布

- 开发从 `main` 拉短暂特性分支，最终通过 PR 合入；禁止直接推 `main` 和 force-push 共享分支。
- 提交使用清晰的动词和范围（如 `feat(control-plane): ...`、`docs(architecture): ...`）；一次提交聚焦一个变更。
- PR 必须写明：变更内容、受影响契约/表、权限影响、测试方法和回滚方式。跨模块变更需要相关 DRI 评审。
- 涉及授权、幂等写、并发状态不变量或跨进程副作用的 PR，必须说明对应规则和验证方式；这些是评审必查项。
- 分支至少一名维护者评审；权限、安全、数据库迁移和客户端壳层改动必须由 A 或 D 参与评审。
- 版本使用语义化版本；正式 Release 必须包含变更日志、迁移说明、SBOM 和签名产物。
- 不把临时调试文件、IDE 配置、本地路径、真实环境变量、签名证书和私钥提交到仓库。

## 10. 许可和贡献

- 项目采用 source-available 模式，不是 OSI 开源项目；最终许可证文本仍待法务定稿。未发布 LICENSE 前不向外部授予使用许可。
- 外部贡献开放前必须上线 CLA（ICLA/CCLA）；不接受 DCO-only 贡献。CLA 需允许项目方再许可和商业授权。
- DSH 及 DSH 衍生文件保留 MIT 和上游声明；本项目新增文件按最终项目许可标注。不得删除或改写 DSH 的版权/许可声明。
- 不得复制 Multica 的代码、UI 组件、文案、图标或品牌素材；只参考通用信息架构。
- 新增依赖和发行包必须进入第三方许可清单与 SBOM；不会使用的非开源可选 payload 不打包。
- 任何与许可、品牌或商业授权有关的例外必须由 A 和项目负责人评审。

## 11. DSH 和 Agent 专项规则

- Phase 1 只基于 DSH `v0.3.0-rc.4` 适配；升级必须更新 ADR 并与 B/D 做兼容回归。
- DSH Desktop 只做薄壳定制和最小补丁；补丁放在 `apps/desktop-fork/` 并单独记录，不把领域逻辑写进补丁。
- 每个 Run 的 DSH 会话与项目任务状态分离；项目状态以控制面为准，DSH 会话日志不能替代任务/授权记录。
- 每个 Agent 必须在项目中绑定版本；工作 Agent 每次执行需要有效人工授权，调度 Agent 的执行使用项目级调度角色。
- 不要求 Agent 常驻进程；通过事件触发 Run。项目调度 Agent 的可用性不能成为项目状态唯一来源。
- 本地 Agent Node bridge 由客户端发行版管理；团队受管节点使用 headless DSH，两者使用同一注册/消息协议。

## 12. Definition of Done

一个变更只有同时满足以下条件才算完成：

1. 领域状态机、权限和边界与文档一致；不存在绕过人工授权或跨项目访问的路径。
2. 接口、事件和消息契约已更新；生成物已重新生成；没有未声明的字段依赖。
3. 数据库迁移可在空库和上一版本库执行；数据回填和回滚/回退方案明确。
4. 单元、集成、契约和必要 E2E 测试通过；安全相关用例通过。
5. 可观测性、错误码、审计和配额影响已处理。
6. 客户端（如受影响）已覆盖 Windows/macOS 行为、空状态、失败状态和权限状态。
7. 相关文档、ADR、变更日志和许可证声明已更新。
8. 至少一名维护者完成评审，且没有未解决的阻塞意见。
