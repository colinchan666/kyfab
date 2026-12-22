# 服务身份、节点凭据与 Run Token（A-06）

状态：A-06 服务凭据首切片已实现（2026-12-22）；Gateway 握手和 Run 生命周期接入待 B/C。机器可读定义见
[`a-control-plane.yaml`](../../packages/protocol/contracts/openapi/a-control-plane.yaml) 中的
`RuntimeRegistrationToken*`、`NodeCredentialClaims`、`RunTokenClaims` 及 security schemes。

## 1. 凭据种类

| 凭据 | 用途 | 不能用于 |
|---|---|---|
| 用户 access token（A-03） | 控制面 REST API 的 `Authorization: Bearer` | Agent Gateway、Run Token 接口 |
| Runtime registration token | Agent Node 首次注册/重连握手的一次性、短时令牌 | 普通用户 API |
| Node credential | Agent Node 通过 Gateway 持续连接和心跳的节点凭据 | 普通用户 API、Run Token |
| Run Token | 一次 Run 的短时能力令牌，用于 MCP 工具/项目知识检索 | 普通用户 API、Gateway 节点认证 |

这些凭据不可互换。服务端必须按 `token_use`、security scheme 和接口类型分别校验；不能用用户
access token 伪造 Agent 身份，也不能把节点凭据或 Run Token 当作桌面用户的登录令牌。

## 2. Runtime registration token

`POST /api/v1/enterprises/{enterprise_id}/runtime-registration-tokens` 创建一次性注册令牌。

```json
{
  "owner_type": "user",
  "owner_id": "0193f60f-0600-782e-a20d-ac88d8caede3"
}
```

`owner_type` 为 `user` 或 `team`。`owner_id` 必须与类型一致：

- `owner_type=user`：只能是为当前登录用户自己创建本地 Runtime 令牌；`owner_id` 必须等于当前用户 id。
- `owner_type=team`：目标团队必须属于当前企业；调用者必须是该团队的 owner/admin，或者是当前企业的
  owner/admin。
- 跨企业目标一律 `404 not_found`，无权限返回 `403 forbidden`。

响应只在这一次返回 `token` 明文（`token_type=Bearer`，另含 `id`、`owner_type`、`owner_id`、
`created_at`、`expires_at`）。令牌必须短时、只能消费一次；控制面只保存哈希，不写日志。Replay 或过期
的注册令牌应被拒绝。写接口需要 `Idempotency-Key`。

Agent Node 在 WSS 的 `node.hello` 握手中使用该注册令牌，成功后获得 `NodeCredentialClaims` 对应的
节点凭据。Gateway 帧格式和握手细节由 B 的 Agent Gateway 契约定义，但必须先完成本节的令牌校验。
没有公开的 HTTP 端点用于直接签发 Run Token；控制面在 Run 创建/租约时签发并通过 Gateway 传递。

## 3. Run Token claims

`RunTokenClaims` 的最小声明为：

| 字段 | 说明 |
|---|---|
| `iss` | 控制面 issuer，配置值 |
| `aud` | 资源服务器 audience，`kyfab-control-plane` |
| `jti` | 令牌唯一标识，用于排查、吊销与重放记录 |
| `iat` / `exp` | 签发时间 / 到期时间；必须短时，不能超过执行授权窗口 |
| `token_use` | 固定为 `run` |
| `enterprise_id` | 企业，硬隔离边界 |
| `project_id` | 本次 Run 所属项目；其他项目不能复用 |
| `runtime_id` | 执行节点 Runtime |
| `run_id` | 本次 Run |
| `agent_id` | 执行 Agent |
| `project_agent_binding_id` | 执行时的项目绑定 |
| `role` | `manager` 或 `worker` |
| `scope` | 经人工授权批准的 scope 快照，不得扩大 |

`scope` 是 `additionalProperties: true` 的对象，具体仓库、分支、知识集合、工具、运行时长和成本字段
由 C 的执行授权契约提供；A-06 原样复制，不能增加授权范围之外的能力。至少应在每次调用时校验
`project_id`、`agent_id`、Run/绑定状态与动作权限的交集。

## 4. Node credential claims

`NodeCredentialClaims` 至少包含：`iss`、`aud`、`jti`、`iat`、`exp`、`token_use=node`、
`enterprise_id`、`runtime_id`、`owner_type`、`owner_id`。它只证明某个 Runtime 节点身份，不得当作
用户或 Run 身份使用。

## 5. 签发和校验约束

- 令牌必须由控制面使用非对称密钥签名；验证端固定 issuer/audience，拒绝 `none` 和 HMAC 类算法。
  密钥轮换应通过带 key id 的验证公钥集合完成，不能接受未经验证的客户端生成令牌。
- `exp` 必须存在且短时有效。Run Token 的 `exp` 不得超出对应执行授权/租约允许的时间窗口；过期后
  不能续用，只能重新校验并签发。
- 每次调用都要重新查询企业、项目、成员、Runtime、绑定和授权状态，不能只相信令牌里的角色声明。
  Agent 权限 = 所有者项目权限 ∩ 项目绑定角色/范围 ∩ Runtime 所有者权限 ∩ 本次人工执行授权。
- Run Token 的 `project_id`、`run_id`、`agent_id` 或绑定不匹配时拒绝跨项目/跨 Run 重放。
- 绑定移除、成员移出、Runtime 失效/更改所有者、任务授权撤销或 Run 终止后，相关 tokens 必须立即
  在后续请求中失效；`jti` 用于吊销记录和审计。节点凭据更换/轮换时旧凭据必须在后续握手中被拒绝。
- 令牌、密钥、工具参数和错误详情不得写入日志、错误响应或调试 dump。失败响应使用统一
  `ErrorEnvelope`，不得回显令牌。

Gateway 消息契约由 B-19 提供；本切片只固定 A-06 负责的注册、凭据种类、claims 与校验边界。

## 6. 实现状态

- `iam.runtime_registration_tokens`、`iam.service_token_revocations` 和迁移
  `0010_service_credentials` 已实现。`POST /runtime-registration-tokens` 校验用户/团队 owner
  权限，要求 `Idempotency-Key`，返回短时单次 token（`token_type=Bearer`）；数据库只保存
  `token_hash`。token 由配置 pepper 与请求上下文确定性派生，幂等重放可以恢复同一响应而不保存明文。
- `consume_runtime_registration_token()` 使用行锁原子消费；重复消费、过期或不存在的 token
  统一拒绝。Gateway 握手仍需 B 调用该函数后方可签发 Node credential。
- `ServiceCredentialService` 使用配置的 ES256 私钥签发 `NodeCredentialClaims` /
  `RunTokenClaims`，验证端只允许 ES256，固定校验 issuer、audience、`token_use`、`exp`/`iat`、
  claims 形状以及调用方给出的 enterprise/project/runtime/run/agent/binding 预期值。额外的公钥
  JWK 集合用于签名密钥轮换。
- `revoke_service_token()` 按 `jti` 写入吊销表；后续 `verify_node_credential()` /
  `verify_run_token()` 查询到即拒绝。每次调用仍必须由调用方重新检查企业、项目、Runtime、绑定
  和人工授权状态；令牌本身不授予状态权限。
- 尚未接入：Gateway `node.hello`、Runtime/Agent 表的存在性与所有者校验、Run 创建/租约时的
  实际签发调用、执行授权窗口和 C 状态联合校验、绑定移除/成员移出等事件的自动吊销，以及常驻
  密钥加载/轮换配置管理。
