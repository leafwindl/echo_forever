# A1 迁移隔离演练证据

- 生成时间：2026-12-13T13:16:38.275027+00:00
- 隔离实例：`user=echo password=*** dbname=echo_a1_test host=127.0.0.1 port=55433`
- 总体结果：PASS

| 场景 | 结果 | 证据摘要 |
| --- | --- | --- |
| normal | PASS | {"stages": ["preflight", "add_columns", "gate", "snapshot", "backfill", "converge", "verify", "mark_done"], "in_flight_expired": 3, "verify_ok": true, "chat_running_mapping": ["queued", 1, 3, 0, false], "outbound_send... |
| repeat | PASS | {"first_mode": "migrate", "second_mode": "already_migrated", "versions": ["a1_fencing_counters_v1"]} |
| interrupt_snapshot | PASS | {"stage": "snapshot", "row_version_after_stop": 1, "in_progress_after_stop": true, "final_versions": ["a1_fencing_counters_v1"]} |
| interrupt_backfill | PASS | {"stage": "backfill", "row_version_after_stop": 2, "in_progress_after_stop": true, "final_versions": ["a1_fencing_counters_v1"]} |
| interrupt_converge | PASS | {"stage": "converge", "row_version_after_stop": 3, "in_progress_after_stop": true, "final_versions": ["a1_fencing_counters_v1"]} |
| rollback | PASS | {"restored_row": ["running", 3, 0, 0, 0, null, false], "restored_counts": {"chat_turn_jobs": 0, "proactive_chat_jobs": 0, "outbound_deliveries": 0}, "in_progress_after_rollback": false, "remigrate_verify_ok": true} |
| rollback_after_converge | PASS | {"restored": {"chat_turn_jobs": ["running", true, true], "proactive_chat_jobs": ["running", true, true]}} |
| duplicate_schedule | PASS | {"statuses": ["retry_wait", "retry_wait"], "scheduled_for_distinct": true} |
| new_code_rollback_gate | PASS | {"blocked": true, "new_code_row_unchanged": [2, 0]} |
| row_count_drift | PASS | {"persisted_baseline": {"chat_turn_jobs": 5, "outbound_deliveries": 4, "proactive_chat_jobs": 4}, "outcomes": ["rejected", "rejected"], "completion_marker": ["a1_fencing_counters_v1_in_progress"]} |
| valid_lease | PASS | {"blocked": true, "attempt_count_unchanged": 3, "in_progress_marker": true} |
| new_code_gate | PASS | {"blocked": true, "reason": "new-code rows present"} |

## 已知不精确性

- 历史 `attempt_count` 统一归零，旧领取次数只看 `legacy_claim_count`；
- `lease_generation` 用旧领取次数近似；
- `recovery_count` 对历史行只是下限。

## 说明

- 演练只操作隔离库中的临时数据库，不连接生产库；
- 三个中断场景均验证了「停止 → 重跑 → 收敛 → 完成标记」链路；
- 回滚场景验证了旧计数与旧状态恢复，并能在回滚后重新迁移。
