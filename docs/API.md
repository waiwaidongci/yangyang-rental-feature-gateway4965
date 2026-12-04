# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 两阶段向量动作

- `lease-vector`：入参与 `online-vector` 一致，返回待确认租赁（含 `lease_id`、
  `state=pending`、`vector`、`used_event_count`）。带 `lease_id` 重发时，待确认
  租赁原样返回；已采用租赁返回采用记录；已作废租赁按原观察时点的剩余行为和现行
  协议重渲染并签发新租赁，响应带 `reissued_from`。
- `confirm-vector`：入参 `{"lease_id": "..."}`，把待确认租赁落账为 `adopted` 并
  写入 `confirmed_at`；重复确认幂等且不改写记录；作废租赁返回 422。
- `read-adoption`：入参 `{"lease_id": "..."}`，仅回读 `lease_id`、原
  `schema_version` 和 `confirmed_at`，不重新计算向量。
- `lease-status`：入参 `{"session": "..."}`，列出该会话全部租赁的生命周期。

租赁动作不在通用 Idempotency-Key 重放集合内：重发语义由 `lease_id` 在领域层承载，
避免通用回执在清除或协议变化后冻结本应重算的结果。
