# 平台公共基础：审计、Outbox、幂等与通用 API（A-08）

状态：A-08 基础实现已加入（2026-12-22）。本文件说明控制面共享平台原语；对应的机器可读契约
在 [`openapi.yaml`](../../packages/protocol/contracts/openapi/openapi.yaml) 和
[`platform-events.yaml`](../../packages/protocol/contracts/asyncapi/platform-events.yaml)。

## 1. 事务性 Outbox

`platform.outbox_events` 保存与业务状态写入同一事务的领域事件：

- 字段：`id`、`enterprise_id`、`aggregate_type`、`aggregate_id`、`type`、`version`、
  `actor_type`、`actor_id`、`payload`、`occurred_at`、`published_at`、`attempts`、`last_error`。
  `actor_type`/`actor_id` 可空以兼容迁移前的旧行（及尚未传入 actor 的调用方）；数据库 check
  约束要求二者同时为空，或同时非空且 `actor_type ∈ {user, agent, system}`、`actor_id` 非空。
  `OutboxEvent` 契约采用相同约束；旧调用方可省略 actor 字段或传 null，完整 actor 的 id 长度为
  1–200 字符。
- 调用 `append_outbox_event()` 只把事件加入调用者当前的 `AsyncSession`，不会自行提交。业务变更、
  审计和 outbox 必须一起 commit/rollback；业务回滚时 outbox 也不能留下。新领域调用方必须同时传入
  `actor_type` 与 `actor_id`（只传其一会抛 `ValueError`，`actor_id` 最长 200 字符）；不传则两列
  写为 NULL，投递时按 legacy system actor 处理。
- `build_domain_envelope(event)`（`kyfab.modules.platform.envelope`）把一行 outbox 映射为共享
  `DomainEventEnvelope`；事件必须先由调用方 flush 生成 id，未生成 id 时抛 `ValueError`。组装函数
  不 flush、不提交事务，也不生成替代 id。`event_id` 取 outbox id，`subject` 取 `aggregate_type`/`aggregate_id`，
  `occurred_at` 规范为 UTC RFC 3339，`project_id` 仅在 payload 中为合法 UUID 时提取否则为 null，
  `actor` 取 actor 两列；旧行或未带 actor 的行显式归为 `{"type": "system", "id": "legacy"}`，
  以便仍通过信封契约。`data` 是 payload 原样拷贝，actor 绝不写进 `data`（`TaskEventData` 等
  领域 payload 契约仍保持 `additionalProperties: false`）。`correlation_id`/`causation_id` 由
  调用方按需传入、可为 null，目前不落 outbox 列。
- 消费者用 `claim_pending_outbox_events()` 以 `FOR UPDATE SKIP LOCKED` 读取未发布批次，处理后
  `mark_outbox_published()` 再提交；失败用 `mark_outbox_failed()` 记录 `attempts` 和
  `last_error`，供后续重试。
- 投递语义是 **至少一次**。消费者必须按 `event id` 幂等；不能声称 exactly-once。Outbox 不是权限
  或当前状态的权威，消费方仍应按资源 id 重新读取领域事实。
- 需要独立消费全部 outbox 事件的投影消费者使用 `platform.outbox_checkpoints` 的具名 cursor，
  不改写全局 `published_at`；A-09 `NotificationWorker` 已采用这一模式，并在通知写入/consumer
  cursor 同一事务中提交，失败重试按通知去重键幂等。
- 已发布事件的清理由维护任务调用 `purge_published_outbox_events(before=...)`；推荐保留 30 天。
  未发布或失败事件不能因保留清理而静默丢失。

## 2. 幂等

`platform.idempotency_keys` 的唯一键为
`(enterprise_id, actor_type, actor_id, scope, key)`，保存请求哈希、响应状态和响应体：

- `claim_idempotency()` 在业务事务中先占用或读取记录；同 key 同请求返回首次成功结果，请求体
  不同返回 `409 idempotency_conflict`；不完整/进行中的记录不重放。
- 请求指纹由 `request_fingerprint(payload)` 计算：`payload.model_dump(mode="json",
  exclude_unset=True)` 后按 canonical JSON（排序键、紧凑分隔符、UTF-8）编码，前置 `v2:` 再做
  SHA-256。省略字段不进入指纹，显式 `null` 保留；无载荷仍用原 `SHA-256("null")`。
- 旧版有载荷指纹无法证明原请求是否省略字段，禁止双读回退。切换前停止旧写实例，盘点存量键；
  在过期记录被维护任务清除前，旧键与新版有载荷请求一律返回 `409 idempotency_conflict`，包括
  相同请求的重试。先核对原操作结果，不能自动换键重复写入，也不能提前删除有效记录。
- scope 由 `(方法与资源路径)` 决定；同一 `Idempotency-Key` 在另一个 scope 下独立。
- 默认 TTL 来自 `KYFAB_IDEMPOTENCY_TTL_SECONDS`（默认 24 小时）；`purge_expired_idempotency_keys()`
  删除过期记录，之后同 key 可作为新的请求。清理必须由维护任务或 Worker 在独立事务中执行。
- 路由统一使用 `begin_idempotent_write()` / `complete_idempotent_write()` 完成 claim、replay、
  结果存储和提交。需要返回不可持久化秘密的接口可以通过 `replay` 回调重建响应，但不能把明文
  写入幂等记录。
- 幂等记录与业务写入、审计写入同事务；失败事务回滚后不会留下可重放的假成功。禁止把 token、
  请求正文或敏感字段放进响应体之外的调试数据。
- `actor_type` 可为 user/agent/system 等已确认的 actor 类型；键仍包含租户与 actor。

## 3. 审计

- `platform.audit_events` 只追加；只能通过 `append_audit_event()` 写入，不提供更新/删除业务 API。
- `append_audit_event()` 接受 `actor_type=user|agent|system`；Agent 行为同时保留可解析的 owner
  用户（按领域记录）与该 actor。
- 审计行保留 `enterprise_id`、可选的 `team_id`/`project_id`、actor、action、resource、result、
  metadata 和 `occurred_at`。metadata 不得写入 token、密钥、完整 prompt 或受限内容。
- 企业审计查询使用 `GET /api/v1/enterprises/{enterprise_id}/audit-events`；项目审计由 C 的
  领域实现提供。保留期按企业数据保留策略执行，A-08 不通过普通 API 或自动清理删除审计。
  归档/导出流程落地前，企业审计行保持可查。

## 4. 请求 ID、分页和标准错误

- 请求中间件接受长度 1–64 且仅含 `[A-Za-z0-9._-]` 的 `X-Request-ID`；否则生成新的 UUIDv7。
  所有响应都回显该头，错误信封里的 `request_id` 与响应头一致。
- 错误统一使用 `ErrorEnvelope`（`error.code/message/details/request_id`）；业务异常用 `AppError`，
  不得用裸 500 文本或泄露内部信息。
- 列表接口使用共享分页原语 `cursor_offset()` / `next_cursor()`：`limit` 默认 50、最大 200；
  `cursor` 是服务端返回的不透明字符串，客户端不要解析。非法 cursor 返回 `400 validation_failed`。
- 这些原语位于 `kyfab.api.pagination`；A-04 及各领域列表应复用它，不应各自定义差异化的分页语义。
