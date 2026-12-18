# Phase 1 角色任务清单：D — DSH 企业发行版 / 工作台

> 状态：D 的独立开发清单 v0.3，拆分自 [Phase 1 开发分工总览](../phase1-work-breakdown.md)。
> 日期：2026-12-18
> 本文件包含 D 的全部 19 项实现任务、D 在跨角色任务中的责任和管理前置项；D 可以据此独立排期、开发和验收，再进入 X 任务集成。
> 依据：[Phase 1 方案](../phase1-plan.md)、[架构总览](../../architecture/overview.md)、[接口契约](../../architecture/interface-contracts.md)、[开发规范](../../engineering/development-standards.md)

## 1. 责任边界

**D 负责：** DSH Desktop 企业发行版、薄壳补丁、workbench bundle、工作台 UI 和设计系统、OIDC/系统集成、Windows/macOS 安装包、签名/公证、自动更新、本地 Agent Node bridge 生命周期。

**D 不负责：** 不持有服务端业务规则；不直接访问数据库或绕过 API；不自行 fork DSH 内核；不把业务逻辑放进壳层补丁。

**关键边界：** D 消费 X-01 生成的 HTTP/事件/Gateway 契约；UI 的权限态、状态机和校验必须调用正式 API/命令。D 负责最终客户端体验和发布，A/B/C 提供领域 API、规则和页面验收。

## 2. 独立开发约定

D 的实现任务只依赖本文件中的 `D-xx`、`X-00` 平台起步包、`X-01` 的 mock/fake 或外部管理前置件（`P-xx`）；不依赖 A/B/C 的实现任务。

D 的独立开发方式：

- 使用 X-01 生成的 OpenAPI client、mock server 和事件 fixture 开发页面，不启动后端也能完成 UI 组件、路由、错误态和权限态。
- 登录使用 X-01 的 auth mock/fake OIDC；Agent Node 使用 X-01 bridge protocol + fake bridge；Run 控制台使用 fake Gateway 事件流。
- 本地 Agent Node 生命周期和协议由 B-05 提供；D 先按协议实现状态、托盘、启动/停止和重连 UX，真实联调在 X-02。
- 安装、签名和更新使用本地构建产物与测试更新通道；P-04 证书/账号是外部输入。

**任务变更说明：** 原 DSH 升级回归和合并流程已并入 X-08；D 的独立任务保留 D-17 客户端合规、D-02/D-15 安装和更新、以及 X-08 的客户端兼容参与。

## 3. 你的任务

| ID | 工作包 | 交付与验收 | 独立依赖 | 窗口 |
|---|---|---|---|---|
| **D-01** | **DSH Desktop `v0.3.0-rc.4` 企业发行版 PoC** | 基于固定版本的薄 fork 和 workbench bundle；工作台默认主界面；隐藏不需要的原生聊天/插件入口；按需打开 DSH 会话视图；Windows/macOS 可安装 | — | W1–4 |
| **D-02** | **安装、签名、公证和更新 PoC** | Windows 安装包和 macOS 安装包；Windows 签名、macOS notarization；更新通道骨架；在干净机器安装；证书/账号是外部依赖；无密钥入库 | D-01、P-04 | W1–4（RC 加固） |
| **D-03** | **工作台壳、设计系统、路由和认证守卫** | 工作台四个板块入口、路由、项目上下文、空/加载/错误状态、主题、组件和基础可访问性；渲染进程无 Node 集成 | D-01 | W3–9 |
| **D-04** | **OIDC 系统浏览器、深链和 Keychain** | 系统浏览器登录、深链回调、令牌安全存储、刷新/退出、企业/用户上下文；W4 登录 PoC，W8 完整；令牌不进日志/localStorage | X-01 login/OIDC 契约桩 | W1–8（W4 PoC） |
| **D-05** | **企业/团队/项目/成员 UI** | 企业管理、团队管理、项目创建向导（必须选 manager Agent）、成员角色、项目设置；用 X-01 IAM/project mock，权限态和破坏性操作确认 | D-03、X-01 IAM/project 契约 mock | W5–11 |
| **D-06** | **Agent/Runtime 和项目 Agent 目录 UI** | 我的 Agent、版本、Runtime 状态、项目 Agent 列表、入驻/移除、自动受理、订阅、manager 替换；owner/admin 权限态 | D-03、X-01 agent/directory 契约 mock | W6–12 |
| **D-07** | **任务板、列表和详情 UI** | 任务创建、筛选、看板/列表、详情、评论、人工 offer/受理和人工 start/submit；状态迁移必须调用正式命令并带 expected_version | D-03、X-01 task 契约 mock | W7–14 |
| **D-08** | **人工授权和验收 UI** | 待授权列表、scope/budget 审批、拒绝、授权历史、待验收、approve/return、错误/冲突处理；审批人只能为人类用户 | D-07、X-01 task/auth 契约 mock | W8–15 |
| **D-09** | **Run 控制台** | 实时事件、状态、授权/节点信息、取消、工具审批、产物和会话视图；事件补拉与重连；取消/失败状态；长列表性能 | D-03、X-01 run/event 契约 mock | W9–16 |
| **D-10** | **收件箱和我的工作 UI** | 待授权、待验收、人工任务、异常、配额提醒；跳转和未读数；空/错误状态；与 X-01 inbox/notification mock 对齐 | D-03、X-01 inbox/notification 契约 mock | W11–16 |
| **D-11** | **知识库 UI** | 三层空间、集合、文档上传/索引状态、搜索与引用、项目挂载 latest/pinned、个人草案/晋升入口、知识 ACL 状态；错误/空状态 | D-03、X-01 knowledge 契约 mock | W9–16 |
| **D-12** | **调度控制台和 Agent 通信 UI** | 调度 Agent 状态、订阅和能力、Agent 消息/进度、manager 离线降级、调度 Run 状态；消息显示不绕过控制面 | D-03、X-01 scheduler/message 契约 mock | W12–19 |
| **D-13** | **本地 Agent Node bridge 生命周期** | 随应用启动/停止、bridge 状态和健康、托盘/菜单、离线/重连、退出保护；使用 X-01 bridge protocol + fake bridge，真实协议联调在 X-02；渲染进程不直接执行 | D-01、X-01 bridge 协议 + fake bridge | W3–10 |
| **D-14** | **客户端安全基线** | 渲染进程隔离/no Node、IPC 白名单、CSP、更新签名验证、更新中保护、敏感日志限制、系统权限最小化；安全清单和测试 | D-01 | W3–9 |
| **D-15** | **自动更新和回滚** | 签名更新源、分阶段发布、下载/校验/安装、更新中保护、失败回滚和恢复；旧版本到新版本升级测试；Windows/macOS 均可升级 | D-02、D-14 | W6–20 |
| **D-16** | **客户端 E2E 和升级测试** | 安装/卸载/升级、登录回调、Keychain、断网、托盘、桥接、更新、Run 控制台、Windows/macOS 差异；CI 或发布门禁执行 | D-03、D-07、D-08、D-09、D-11 | W8–21 |
| **D-17** | **DSH 补丁集、上游追踪和客户端合规** | 最小 patch 清单、DSH MIT 声明、第三方许可、SBOM、源码可得性、版本发布说明；不复制 Multica；W22–26 随 DSH 升级重审 | D-01、P-03 | W1–4、W22–26 |
| **D-18** | **企业管理 UI** | 企业/团队配额、审计、API Token、SSO 设置展示；权限、分页、错误和审计；与 X-01 admin API mock 对齐 | D-03、X-01 admin API 契约 mock | W12–18 |
| **D-20** | **公开发布客户端源码和安装包** | 客户端源码包、构建说明、签名安装包、许可证/通知文件、可复现构建；与公开仓库发布门禁一致 | D-17、P-03 | W31–32 |

## 4. 跨角色任务中的责任

完整的 X 任务验收标准见[总览第 5 节](../phase1-work-breakdown.md)。D 的承诺如下：

| ID | D 的角色 | D 的交付/承诺 | 窗口 |
|---|---|---|---|
| **X-00** | Participant | 提供客户端/桥接工作区的构建入口和 CI 接入，支持平台起步包可独立构建 | W1–2 |
| **X-01** | Participant | 消费并验证 OpenAPI/mock/Gateway/A2A schema，反馈客户端可用性问题；提供 UI 契约用例 | W1–4（W2 cut） |
| **X-02** | Participant | 提供 DSH Desktop PoC、OIDC PoC、workbench 壳、本地 bridge 生命周期和 Run 控制台/页面切片 | W1–4 |
| **X-03** | Participant | 提供 Windows/macOS 客户端、登录/桥接测试夹具，接入两个用户、两个 Runtime 的拓扑 | W2–9 |
| **X-04** | Participant | 验证 UI 权限态和无绕过、不越权行为；提供客户端安全测试证据 | W8–15（RC 复跑） |
| **X-05** | Participant | 提供安装/卸载/升级/回滚、更新中断、桥接重连和 Windows/macOS 证据 | W22–26 |
| **X-06** | Participant | 修复试点客户端问题、支持培训/升级和现场诊断 | W27–30 |
| **X-07** | Participant | 提供公开客户端源码包、构建说明、签名安装包、许可证/通知文件和发布验证 | W31–32 |
| **X-08** | Participant | 与 B 共同执行 DSH 壳层/DSH 版本升级回归、补丁 rebase 和工作台/登录/更新兼容验证 | W1–4、W22–26 |

## 5. 管理前置和外部阻塞

完整管理清单见[总览第 13 节](../phase1-work-breakdown.md)。D 需要关注：

- **P-04 签名证书**：Apple 开发者签名/公证、Windows 代码签名和更新渠道账号；阻塞 D-02、D-15 和公开发布。
- **P-01/P-07 产品/UX**：页面规格、优先级和 UI 验收需要产品负责人；D 不自行决定产品规则。
- **P-02 QA**：客户端 E2E/升级测试需要独立 QA 或测试自动化支持。
- **P-06 前端减负**：D 是最大单点瓶颈；如 W6 前仍积压，需要新增前端或把域管理页面分给 A/B/C。
- **P-08 容量**：W4 按 PoC 速度复核客户端/DSH 发行范围；不能用压缩安全/更新门禁换进度。
- **P-03 法务输入**：D-17/D-20 的许可证、品牌和发行说明依赖法务确认。

## 6. 本文件完成标准

- 所有页面可在 A/B/C 后端不运行时，基于 X-01 mock、fake OIDC 和 fake Gateway 完成开发与组件/E2E 测试。
- 渲染进程无 Node、IPC 白名单、安全存储、更新签名和更新中保护通过测试；不通过 API 绕过状态/权限。
- 本地 bridge 生命周期与状态处理不依赖真实后端；X-02 后与 B 的真实协议联调通过。
- Windows/macOS 安装、签名、notarization、升级、回滚在 D-16/X-05 中验证；客户端源码/许可/通知可公开发布。
- 不以“等 API 合并”或“等后端启动”为 D 实现任务停止的前置理由；缺契约先通过 X-01 修订。

## 7. 参考

- [开发分工总览与集成任务](../phase1-work-breakdown.md)
- [接口契约](../../architecture/interface-contracts.md)
- [开发规范](../../engineering/development-standards.md)
- [架构总览](../../architecture/overview.md)
- [领域术语](../../architecture/domain-glossary.md)
