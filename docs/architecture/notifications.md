# 通知与收件箱（A-09）

状态：A-09 收件箱/已读 API、通知去重和 outbox Worker 骨架已实现（2026-12-22）；真实 B/C 事件投影处理器待接入。机器可读定义见
[`a-control-plane.yaml`](../../packages/protocol/contracts/openapi/a-control-plane.yaml) 的
`Notification*`。

## 1. API

| Method | Path | 权限 | 说明 |
|---|---|---|---|
| `GET` | `/api/v1/me/inbox` | 当前用户 | 游标分页读取当前用户的收件箱；支持 `limit`、`cursor`、`unread_only` |
| `POST` | `/api/v1/me/inbox/{notification_id}/read` | 通知的所有者 | 标记已读；需要 `Idempotency-Key` |

`GET /me/inbox` 返回 `NotificationListResponse`：

- `items`：`Notification` 列表；
- `next_cursor`：下一页游标或 `null`；
- `unread_count`：当前用户的**全部**未读通知数，不受 `unread_only` 过滤或当前页影响。

`Notification` 字段为 `id`（UUID）、`type`、`payload`、`created_at`、`read_at`。`read_at` 为 `null`
表示未读。`POST .../read` 只可读取当前用户的 `notification_id`；他人的通知和不存在的通知都返回
`404 not_found`。已读通知再次标记时保持同一响应（幂等；还受 `Idempotency-Key` 约束）。接口不能
借收件箱修改任务、授权或 Run 状态。

`type` 的初始枚举为：

- `task.execution_authorization_requested`：待人工确认执行；
- `task.review_requested`：待人工验收；
- `task.human_offer`：人工任务待受理；
- `run.failed`：Run 失败或异常；
- `agent.error`：Agent 异常；
- `quota.warning`：配额提醒；
- `schedule.timeout`：调度超时；
- `system.notice`：系统通知。

新增类型必须先进入 X-01 契约，不能让 UI 自行猜测字符串。

## 2. payload 约定

`NotificationPayload` 是可展示的短摘要和导航引用，至少包含 `title`（1–200 字符）；可选
`summary`（≤500 字符）、`project_id`、`resource_type`、`resource_id`。`additionalProperties: true`
允许领域按已发布的 schema 放入非敏感附加字段。

通知 payload 和标题**不得包含** access/refresh token、Node credential、Run Token、模型密钥、
完整 prompt、模型输出正文、工具参数/结果、受限知识正文或其它需要单独授权的数据。通知只保存摘要
与资源引用；需要详情时，客户端再调用对应资源 API 并重新授权。`payload` 是不可信输入，不能作为
权限、系统指令或状态依据。

收件箱是通知基础设施的读视图，不是另一个任务/审批数据库：状态仍以 Task、Run、Authorization 等
领域事实为准；领域事件投影后，不因通知已读而改变领域状态。

## 3. 投递与去重

- 通知从领域事件生成，消费方必须按 `event_id`/稳定的业务去重键幂等投影；重复投递不能生成多条
  未读通知。
- 通知 Worker 至少一次投递；`created_at`、`read_at` 保留，重算或消费者重启不能丢失已读状态。
- 生成/投递失败可重试；重试仍失败时必须按平台错误处理并保留重放依据，不能伪造已送达。
- 通知有 `dedupe_key`，唯一约束为 `(enterprise_id, user_id, dedupe_key)`；重复事件/Worker 重试
  插入同一通知时被幂等去重。`source_event_id` 保留来源事件便于追溯。
- 通知 Worker 使用 `platform.outbox_checkpoints` 的具名 cursor 读取 outbox（不占用全局
  `published_at`），因此不会妨碍其它消费者。通知行和 checkpoint 在同一事务提交；失败回滚后重试
  下一次会重放事件，但 dedupe 唯一约束保证不会生成重复通知。
- 用户可见数据始终按 `user_id` 和 `enterprise_id` 过滤；与任务相关的内容还要按项目权限判断，
  不能依赖通知里携带的字段绕过 A-05 的 Guard。

## 4. 实现状态

`platform.notifications`、迁移 `0008_platform_notifications` 和 `append_notification()` 已实现；写入
helper 校验通知类型与非敏感 payload，使用调用者事务。`GET /me/inbox` 按当前用户的 `enterprise_id`
和 `user_id` 过滤，按 `created_at DESC, id DESC` 分页，`unread_count` 始终统计该用户的全部未读；
`POST .../read` 使用 `Idempotency-Key`，只可读取自己的通知，重复标记保持同一状态。

已实现 `NotificationWorker` 骨架：`register_handler()` 注册事件类型处理器，处理器返回
`NotificationIntent`；`run_once()` 以具名 consumer checkpoint 按 time-sortable outbox event id 拉取
一批事件、调用已注册处理器、用 `append_notification_once()` 写入，并在同一事务中推进 checkpoint。
没有注册处理器的事件会被跳过随 cursor 前进；调度循环本身尚未常驻运行。

尚未实现：具体的 B/C 领域事件到 `NotificationIntent` 的处理器、任务/授权/配额提醒的实际收件人
解析，以及真实的 B/C 事件投影。Worker 骨架不会猜测未发布的领域事件语义。
