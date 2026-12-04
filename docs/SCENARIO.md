# 租赁房源行为特征操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-schema` | version, status |
| 2 | `publish-schema` | version, status |
| 3 | `publish-consumer` | revision, allowed_versions |
| 4 | `online-vector` | schema_version, behavior_status, vector |
| 5 | `record-behavior` | recorded |
| 6 | `record-behavior` | recorded |
| 7 | `online-vector` | schema_version, behavior_status, vector |
| 8 | `online-vector` | behavior_status, diagnostics |
| 9 | `retract-behavior` | retracted, changed |
| 10 | `compare-vectors` | previous_behavior, next_behavior |
| 11 | `retire-schema` | status |
| 12 | `online-vector` | schema_version, schema_selection, vector |
| 13 | `erase-session` | discarded |
| 14 | `online-vector` | behavior_status, vector |
| 15 | `record-behavior` | recorded |
| 16 | `lease-vector` | state, schema_version, used_event_count |
| 17 | `lease-status` | session, leases |
| 18 | `erase-session` | discarded, voided_leases |

## 两阶段租赁

步骤 15–18 在新会话演示租赁与清除的先落账规则：先写入行为并租赁待确认向量
（`state=pending`、`used_event_count=1`），随后的会话清除在同一事务内把该待确认
租赁作废，返回 `voided_leases=1`。作废后确认旧 `lease_id` 会被拒绝；用原
`lease_id` 重试 `lease-vector` 则按原观察时点的剩余行为和现行协议签发新租赁。
确认先落账时清除不再作废该租赁，`read-adoption` 始终只回读原版本和确认时间。
这些分支的完整断言见 `tests/test_leasing.py` 与
`tests/test_leasing_concurrency.py`。
