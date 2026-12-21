# 配额策略与原子执行（A-07）

状态：A-07 W2 契约切片（2026-12-21）；实现待 A-07。机器可读定义见
[`a-control-plane.yaml`](../../packages/protocol/contracts/openapi/a-control-plane.yaml) 的
`QuotaPolicy*`、`QuotaScopeType`、`QuotaPolicyKey` 和 `QuotaExceededDetails`。

## 1. 配额策略 API

| Method | Path | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/api/v1/enterprises/{enterprise_id}/quota-policies` | enterprise owner/admin | 游标分页列出显式策略覆盖；可按 `scope_type`、`scope_id`、`key` 过滤 |
| `PUT` | `/api/v1/enterprises/{enterprise_id}/quota-policies/{key}` | enterprise owner/admin | 为指定 scope 创建或替换策略；需要 `Idempotency-Key` |

`PUT` 请求体为 `QuotaPolicyUpsert`：

```json
{
  "scope_type": "team",
  "scope_id": "0193f60f-0600-7a57-a6d6-b93353d0694c",
  "value": 10
}
```

- `scope_type` 为 `enterprise`、`team` 或 `user`。
- `scope_type=enterprise` 时 `scope_id` 必须等于路径中的 `enterprise_id`；team/user 的 `scope_id` 必须
  属于该企业，否则按 `404 not_found` 处理。
- `value` 是非负整数；`0` 允许把新建/新入驻/新 Run 的额度降为零，不得静默删除已有资源。
- 未知 key、非法 scope 或非整数 `value` 返回 `400 validation_failed`。
- 成功返回完整 `QuotaPolicy`；同一 `(scope_type, scope_id, key)` 再次 PUT 是替换值并保留同一资源 id。

## 2. 初始配额键

以下初始值来自 Phase 1 方案 9.5，企业可按策略覆盖：

| `key` | 建议初始值 | 含义 |
|---|---:|---|
| `user.active_agents` | 10 | 每个用户拥有的活跃 Agent 数 |
| `project.worker_agents` | 20 | 每个项目的工作 Agent 数 |
| `project.member_worker_agents` | 3 | 每个成员在单个项目入驻的工作 Agent 数 |
| `project.active_managers` | 1 | 每个项目的活跃调度 Agent 数 |
| `agent.active_projects` | 10 | 单个 Agent 同时参与的活跃项目数 |
| `agent.concurrent_runs` | 2 | 单个 Agent 并发执行的 Run 数 |

运行并发与消息速率也必须按同一 `(key, scope_type, scope_id)` 策略和原子钩子限额；其部署初始值由
实现配置给出（不把未在方案 9.5 中给出的数字硬编码进本契约）。调度 Agent 不占
`project.worker_agents`，但占 `user.active_agents`；配额按活跃记录计数，归档或移出项目释放名额。

## 3. 有效限制与原子性

- 一个动作的有效限制是**所有适用企业、团队、用户级显式策略的最小值**；没有显式策略时取部署
  默认值。更窄的 scope 不能放宽更宽的 scope。
- B/C 在创建 Agent、项目绑定、项目、消息或 Run 时必须调用 A-07 的额度校验/保留原语，并与自身业务
  写入在同一数据库事务内完成。并发执行不能超发；保留失败必须回滚，不允许先写入再检查。
- 超限返回统一错误 `quota_exceeded`（HTTP `409`），`details` 使用 `QuotaExceededDetails`，至少包含
  `key`、`limit`、`current`；可能的 `scope_type`/`scope_id` 表示生效层级。不能静默驱逐已有资源。
- 降额只拒绝新的分配；已归档/移除的资源自动释放其计数。消息速率或滑动窗口类限制可使用
  `rate_limited`（HTTP `429`）和 `Retry-After`，但不得绕过原子检查。
- 策略变更、校验结果、超限拒绝都要留下审计；不能只依赖客户端或 UI 限制。配额计数是业务事实，
  不能用缓存猜测。

## 4. 尚未实现

A-07 的数据库表、原子计数/保留、并发测试和与 B/C 的钩子实现由 A-07 任务补齐；本切片先固定策略
API、键/scope 语义、有效限制计算和超限错误形状。
