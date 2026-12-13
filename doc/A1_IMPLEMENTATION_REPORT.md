# A1 实施报告：Fencing 与领取身份

日期：2026-12-13（初版；同日两轮审查修复后修订）
依据：《Echo 后端架构与代码规范 v2.1.3》§3.3/§3.6、《Echo A4 技术实施方案》、A1 任务书。
范围：**只做 A1**。未改 A4 契约、未实施 A2/A3、未创建 Task 层、未扩大 Gateway 改造、未连接生产库（`42.193.236.243`）、未执行生产迁移、未清理历史数据。
数据库：只在本地隔离 PostgreSQL（容器 `echo-a1-pg`，`127.0.0.1:55433/echo_a1_test`）演练与测试。

> **修订说明**：A1-4 独立审查判定 BLOCK，指出两个 P1：动作 Goal 交付前未在同一事务提交 Job 终态与 Goal reported；旧 generation 回收后 Job 可能长期 running。本版已修复并补测试，待审查方复验。修复记录见 §8。

---

## 1. 三表写入点盘点

### 1.1 `chat_turn_jobs`

| 写入点 | 位置 | SQL 关键条件 | 调用者 |
| --- | --- | --- | --- |
| claim | `features/chat/infrastructure/async_postgres_repository.py:181 claim_due_turn` | 先收敛耗尽 `queued` 行、回收过期 `running`（`recovery_count+1`），再选 `status IN ('collecting','queued')` 且预算未耗尽、同会话无 running；UPDATE running + `lease_generation = lease_generation + 1` | `ChatWorker` / `process_turns` 轮询 |
| lease renewal | 无独立入口 | 本 feature 没有 `renew_*` 方法；租约只在 claim 时设置，由 `lease_seconds` 覆盖执行窗口 | — |
| lease recovery | `claim_due_turn` 第 2 步（`:207` 一带） | `status='running' AND lease_expires_at < clock_timestamp()`，`recovery_count+1`，不消耗 `attempt_count` | 下一次 claim |
| complete | `:428 complete_turn` | 锁行后校验 `status='running'`、`lease_generation` 一致、租约有效、`agent_run_id` 一致；事务内写消息并置 succeeded | `process_turns` |
| fail | `:963 fail_turn` | `status='running' AND lease_generation=%s` 且租约有效；`attempt_count+1` 置 failed | `process_turns` 异常收尾 |
| retry / 重排 | `:1004 reschedule_turn` | 同一 generation/租约校验；置 `queued` + `collect_until`，不消耗 attempt | 延迟/让位决策 |
| reschedule（投递重试 Turn） | `:862 claim_delivery_retry_turn` | 只领取 `delivery_retry` 关联 Turn；带 generation | 投递 Worker |
| mark completed | `:928 mark_delivery_completed` | `status='running' AND lease_generation=%s` 且租约有效 | 投递 Worker |
| bind run | `:299 bind_turn_run` | 只绑定 owner，不改状态；带 generation | `GenerateChatReply.prepare` |
| 取消/清理 | `features/chat/infrastructure/postgres_repositories.py:587`（clear_context） | 置 cancelled，RETURNING `agent_run_id` | `clear_context` |
| 创建 | `:1057 _append_or_create_turn` | INSERT `collecting`/`queued` | `accept_message` |
| 迁移 | `db/a1_fencing_counters.py:436` | 迁移期状态回填/收敛 | 迁移 CLI |

### 1.2 `proactive_chat_jobs`

| 写入点 | 位置 | SQL 关键条件 | 调用者 |
| --- | --- | --- | --- |
| claim | `features/proactive_chat/infrastructure/postgres_repository.py:482 claim_due_job` | 领取 SELECT 为 `status IN ('pending','retry_wait')` 且预算未耗尽；UPDATE running + `lease_generation+1`（回写另校验 `status='running' AND lease_generation=%s AND lease 有效`） | `ProcessProactiveChatJobs` |
| lease recovery（同一 claim） | 同上，`:468` 一带 | 过期 running：`recovery_count+1`，转 `retry_wait` 或 `failed` | 下一次 claim |
| 耗尽僵尸收敛（同一 claim） | 同上，`:429/439` 一带 | pending/retry_wait 且 attempt 已耗尽 → failed | 下一次 claim |
| complete（动作 Goal） | `:724 complete_goal_job` | 锁 Job：`status='running' AND lease_generation=%s AND lease 有效`；同事务锁 Goal `status='pending'`；Job→succeeded、Goal→reported | `_deliver_goal_job` |
| fail（动作 Goal） | `:769 fail_goal_job` | 同一锁；`attempt_count+1`，Job→failed/retry_wait、Goal→failed | `_deliver_goal_job` 异常 |
| suppress（动作 Goal） | `:821 suppress_goal_job` | 同一锁；Job→suppressed、Goal→failed | 门禁分支 |
| suppress（文本 Job） | `:1078 suppress_job` | `status='running' AND lease_generation=%s` | 门禁分支 |
| defer | `:1120 defer_job_to` | `status='running' AND lease_generation=%s`；转 retry_wait | 任务重排 |
| fail | `:1161 fail_job` | 同一 generation 条件；消耗一次 attempt | 文本分支异常 |
| delivery 持久化 | `:1223 persist_delivery` | 先校验 Job running + generation；同事务可写 Goal reported；再写 `chat_messages` + `notification_outbox` + 推进 schedule | 文本交付 |
| 创建 | `:1443 _insert_job` | INSERT pending | 调度/Goal 创建 |
| 迁移 | `db/a1_fencing_counters.py:443` | 迁移期回填/收敛 | 迁移 CLI |

### 1.3 `outbound_deliveries`

| 写入点 | 位置 | SQL 关键条件 | 调用者 |
| --- | --- | --- | --- |
| 创建 | `features/chat/infrastructure/async_postgres_repository.py:592`（accept/完成时 INSERT） | 写 `lease_generation`、状态 pending | 聊天回复交付 |
| claim | `:625 claim_delivery` | 过期回收后领取；`lease_generation+1` | 投递 Worker |
| liveness | `:654 delivery_claim_is_live` | 只读校验 generation + 租约 | 投递链路 |
| delivered | `:669 mark_delivery_delivered` | `status='sending' AND lease_generation=%s` | 投递 Worker |
| retry | `:709 mark_delivery_retry` | 同一 generation；转 retry_wait | 投递失败 |
| failed | `:813 mark_delivery_failed` | 同一 generation；置 failed | 不可重试错误 |
| 迁移 | `db/a1_fencing_counters.py:450` | 扩展 CHECK、回填计数、收敛状态 | 迁移 CLI |

### 1.4 旧 `attempt_count` 领取身份判断

旧代码把 `attempt_count` 同时当“业务预算”和“领取代次”。A1 后：

- **业务预算**仍看 `attempt_count < max_attempts`（保留原语义：进程崩溃不消耗、业务失败才消耗）。
- **领取身份/fencing** 一律改为 `lease_generation` + 租约有效；`claim_due_job` 的 `WHERE` 不再用 `attempt_count` 判断归属。
- 三张表所有状态回写都校验当前 `lease_generation`；旧 Worker 的 generation 不匹配即拒绝写入。
- 迁移期历史行不可反推真实代次，`legacy_claim_count` 保留原始领取次数，`lease_generation` 取其近似值；详见 §3。

---

## 2. 设计

### 2.1 三字段语义

| 字段 | 递增时机 | 用途 |
| --- | --- | --- |
| `lease_generation` | 每次成功领取（claim） | Fencing 令牌；所有状态回写必须匹配 |
| `recovery_count` | 租约过期被回收 | 限制恢复次数；达到上限转 failed |
| `attempt_count` | 业务尝试结束（成功、失败、suppress） | 业务重试预算；崩溃/租约过期不消耗 |

`attempt_count_known` 保留：迁移期无法确定历史尝试时为 false，首次业务结束置 true。

### 2.2 状态回写校验

所有 Job/Turn/Delivery 回写统一的形式：

```sql
UPDATE ... WHERE <业务键> AND status = '<期望状态>'
   AND lease_generation = %s
   AND lease_expires_at > clock_timestamp()
```

行数不为 1 即拒绝（返回 False / 0 / []），调用方不得继续外部副作用。`FOR UPDATE` 加锁顺序固定为 jobs → goals → schedules，避免死锁。

### 2.3 旧 Worker 拒绝矩阵

| 场景 | 结果 |
| --- | --- |
| 旧 generation 完成任务 | 拒绝；Job/Goal 不变 |
| 旧 generation 标记失败 | 拒绝；不消耗 attempt |
| 旧 generation 安排重试 | 拒绝 |
| 旧 generation suppress | 拒绝 |
| 租约已过期但尚未回收 | 拒绝（以 `clock_timestamp()` 判断） |
| 已被回收并重新领取 | 旧 Worker 见新 generation，拒绝 |
| 旧 Worker 走到动作交付 | 交付前原子收尾失败 → 不调用任何渠道 |

### 2.4 事务内外部副作用

- 动作 Goal：`complete_goal_job` 在**同一事务**内把 Job 置 succeeded、Goal 置 reported；返回 False 时 Worker 直接跳过交付。
- 文本 Goal：`persist_delivery` 在同一事务内写 Goal reported + `chat_messages` + `notification_outbox` + 推进 schedule；返回空列表时不发布任何渠道事件。该路径不写 `outbound_deliveries`。
- 门禁分支（proactive_disabled/paused/daily_budget/agent_output_rejected/empty_goal）：`suppress_goal_job` / `settle_goal_suppressed` 先提交终态，再返回。

---

## 3. 迁移设计（v2.1.3）

### 3.1 阶段

1. **preflight**：校验连接、版本、表存在、锁可用。
2. **停写排空**：迁移锁 + 等待在途 Worker；失败即停止。
3. **备份**：记录三表行数与基线快照。
4. **加列**：`lease_generation`、`recovery_count`、`attempt_count_known`、`legacy_claim_count`、`legacy_status`（幂等 `ADD COLUMN IF NOT EXISTS`）。
5. **扩展 CHECK**：`outbound_deliveries` 状态值域用 DO 块 NOT VALID → VALIDATE。
6. **快照 legacy_status**：保存迁移前状态。
7. **保存原始计数**：`legacy_claim_count = attempt_count`（回滚时据此恢复旧计数）。
8. **按快照回填**：`lease_generation = COALESCE(legacy_claim_count, 0)`；`recovery_count` 按旧状态近似；`attempt_count = 0`（历史尝试不可精确还原）。
9. **收敛状态**：`running` 且租约过期的在途行转 `retry_wait`（或按上限 failed）。
10. **校验**：列存在、CHECK 有效、状态值域、计数一致、无空代数。
11. **完成标记**：写入 `a1_fencing_counters_v1`；每次阶段切换更新 `*_in_progress` 标记，支持任意阶段中断后重跑。

### 3.2 中断恢复与回滚

- 每个阶段独立事务 + 版本标记；重跑从标记处继续。
- `--rollback` 用 `legacy_status` + `legacy_claim_count` 恢复旧状态与计数，并清理新增列/marker；回滚后可重新迁移。
- 「新代码写入检测」：迁移未完成或回滚后，若检测到新代码写入的行，拒绝切换/回滚，避免旧代码覆盖新语义。

### 3.3 演练证据

隔离库演练共 12 场景，全部 PASS，详见 [`doc/A1_MIGRATION_REHEARSAL.md`](A1_MIGRATION_REHEARSAL.md)。摘要：

- normal：8 阶段全通过，在途过期行 3 条被收敛；
- repeat：第二次运行识别 `already_migrated`；
- interrupt_snapshot / interrupt_backfill / interrupt_converge：中断后重跑均收敛并写完成标记；
- rollback / rollback_after_converge：旧状态与旧计数恢复，回滚后可重新迁移；
- new_code_gate / valid_lease / new_code_rollback_gate / row_count_drift：新代码或行数漂移时正确拒绝；
- duplicate_schedule：重复调度不覆盖已有 schedule。

---

## 4. 修改文件清单

### 4.1 A1-2 迁移

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/db/a1_fencing_counters.py`（新增） | 迁移 CLI：阶段机、中断恢复、回滚、校验、完成标记 |
| `Echo-backend/db/postgres_schema.py` | 三表新列、`outbound_deliveries` CHECK 扩展、索引 |
| `Echo-backend/db/postgres_connection.py` | 迁移锁与连接参数 |
| `Echo-backend/main.py` | 启动时 schema 校验（不自动迁移） |
| `Echo-backend/tests/test_a1_migration.py`（新增） | 12 场景集成测试 |
| `Echo-backend/tests/test_a1_schema_startup.py`（新增） | 启动 schema 校验 |
| `Echo-backend/tests/test_postgres_schema.py` | 新列与 CHECK 断言 |
| `doc/A1_MIGRATION_REHEARSAL.md`（新增） | 演练证据 |
| `doc/A1_技术实施方案与测试清单.md`（新增） | A1-1 盘点与方案 |

### 4.2 A1-3 聊天 fencing

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/features/chat/domain/entities.py` | `ChatTurnJob` 增加 `lease_generation`、`lease_expires_at` |
| `Echo-backend/features/chat/domain/repositories.py` | 契约带 generation 的回写方法 |
| `Echo-backend/features/chat/infrastructure/async_postgres_repository.py` | claim/renew/complete/fail/reschedule/delivery 全部 generation CAS |
| `Echo-backend/features/chat/application/process_turns.py` | 用 claim 返回的代次收尾 |
| `Echo-backend/tests/test_a1_chat_fencing.py`（新增） | 聊天 fencing + 投递 fencing 集成测试 |
| `Echo-backend/tests/test_agent_run_repository.py`、`test_async_chat_feature.py` | 适配新契约 |

### 4.3 A1-4 主动消息 fencing

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/features/proactive_chat/domain/entities.py` | `ProactiveChatJob` 增加 `lease_generation`、`recovery_count`、`attempt_count_known` |
| `Echo-backend/features/proactive_chat/infrastructure/postgres_repository.py` | claim/recovery/defer/fail/suppress/persist/Goal 原子收尾全部 generation CAS |
| `Echo-backend/features/proactive_chat/application/worker.py` | `claim_attempt=job.lease_generation` 透传；`_execute_goal_actions` owner 前置校验；`_deliver_goal_job` 先提交后交付；`_settle_goal_suppressed` |
| `Echo-backend/tests/test_a1_proactive_fencing.py` | fencing 专项（含 Goal 收尾、回收、恢复上限、交付持久化） |
| `Echo-backend/tests/test_proactive_chat_feature.py` | Fake Repository 与新契约对齐 |
| `Echo-backend/tests/test_a1_proactive_worker_integration.py`（新增） | 真实 Repository + Worker 端到端 9 场景 |

### 4.4 审查修复（已提交 `62bde53`，待复验）

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/features/proactive_chat/infrastructure/postgres_repository.py` | 新增 `complete_goal_job`/`fail_goal_job`/`suppress_goal_job`；`persist_delivery` 增加 `goal_result_status/goal_result_summary`；删除旧 `mark_goal_reported`/`mark_goal_failed`；`fail_goal_job` 未耗尽预算时保留 Goal pending |
| `Echo-backend/features/proactive_chat/application/worker.py` | `_deliver_goal_job` 改为先原子收尾后交付；`_execute_goal_actions` 前置 owner 校验；`_settle_goal_suppressed` |
| `Echo-backend/tests/test_a1_proactive_fencing.py` | 新增 7 个 Goal fencing 用例（含重试成功、重试耗尽） |
| `Echo-backend/tests/test_proactive_chat_feature.py` | Fake 与新契约对齐 |
| `Echo-backend/tests/test_a1_proactive_worker_integration.py`（新增） | 端到端 9 场景（含模型失败重试成功、重试耗尽两条路径） |
| `doc/A1_IMPLEMENTATION_REPORT.md`（新增） | 本报告 |

---

## 5. 测试

### 5.1 专项测试覆盖（任务书 12 项）

| # | 验收点 | 覆盖 |
| --- | --- | --- |
| 1 | 两个 Worker 同时领取 | `test_a1_proactive_fencing`（双连接竞争）、`test_a1_chat_fencing` |
| 2 | A 过期，B 接管 | fencing 回收用例（`recovery_count+1`、代次递增） |
| 3 | A 用旧 generation 完成 | `test_stale_generation_cannot_write_goal_terminal_state` 等 |
| 4 | A 用旧 generation 失败 | 同上（fail 路径） |
| 5 | A 用旧 generation 重试 | 同上（`defer_job_to` 返回 False） |
| 6 | B 正常完成 | `test_a1_proactive_worker_integration`（真实库交付） |
| 7 | 崩溃不消耗 attempt | `test_a1_chat_fencing` / `test_a1_proactive_fencing` 回收用例 |
| 8 | 业务失败消耗 attempt | `test_goal_failure_consumes_one_attempt`、文本 fail 用例 |
| 9 | recovery 上限 | fencing 恢复上限用例（超限转 failed） |
| 10 | 三表迁移/重复/中断 | `test_a1_migration.py` 12 场景 |
| 11 | 旧代码迁移后写入 | `new_code_gate`、`valid_lease`、`new_code_rollback_gate` |
| 12 | 事务内副作用 | `persist_delivery` 原子性用例、`complete_goal_job` 交付前提交用例 |

### 5.2 本轮运行结果（2026-12-13）

- `test_a1_proactive_fencing`：**22 passed**（57.93s）。
- `test_a1_proactive_worker_integration`：**9 passed**（28.92s），含真实 Worker 的“失败后重试成功只交付一次”和“连续失败耗尽预算”。
- `test_proactive_chat_feature + test_agent_run_repository`（带隔离库环境）：**53 passed**（17.38s）。
- 后端全量 `python -B -m pytest Echo-backend/tests -q`：**885 passed, 8 skipped, 211 subtests passed**（214.44s）；8 skipped 全为 `test_speaker_lab.py` 的 `isolated lab DB only`。
- `python -B scripts/check_architecture.py`：**Architecture check passed**。

### 5.3 隔离数据库

- 容器 `echo-a1-pg`，映射 `127.0.0.1:55433`；库 `echo_a1_test`，用户 `echo`。
- 测试通过 `ECHO_A1_TEST_DATABASE_URL` / `ECHO_A4_TEST_DATABASE_URL` 连接；每个测试新建临时库后 DROP，不触碰生产。
- 未连接 `42.193.236.243`，未执行生产迁移。

### 5.4 回滚验证

见 §3.3 与 `doc/A1_MIGRATION_REHEARSAL.md`：`rollback`、`rollback_after_converge`、`new_code_rollback_gate` 三场景 PASS。

---

## 6. 已知限制

1. 历史行 `attempt_count` 统一归零，旧领取次数只保留在 `legacy_claim_count`；`lease_generation` 为近似值。
2. `recovery_count` 对历史行只是下限。
3. 迁移采用停写排空窗口，期间主动消息与聊天 Turn 会短暂暂停；不适用于零停机场景。
4. 动作执行后的兜底文案（`_deliver_goal_actions` 失败时转文本）仍会消耗一次业务 attempt，属既有产品语义，未改。

---

## 7. 结论

- A1-1 盘点、A1-2 迁移、A1-3 聊天 fencing、A1-4 主动消息 fencing 均已实施，并经过多轮独立审查修复。
- 三表写入点全部改为 `lease_generation` 校验；旧 Worker 在 claim/complete/fail/retry/recovery/交付各路径均被拒绝。
- 迁移在隔离库完成 12 场景演练与回滚验证，未接触生产。
- 三个 P1（交付前未提交终态、旧代次阻断、可重试失败保留 Goal）已修复并提交到 `62bde53`，等待审查方复验；PASS 前不 Push。

## 8. 本轮修复记录（审查 P1）

1. **P1-1 动作 Goal 交付前未提交终态**：原实现先 `mark_goal_reported` 再执行外部动作，Job 一直 running，租约到期后可能被重复领取并重复交付。现改为交付前调用 `complete_goal_job`，在同一事务内把 Job 置 succeeded、Goal 置 reported；失败则跳过交付。文本路径由 `persist_delivery` 同一事务完成同等收尾。
2. **P1-2 旧 generation 回收后 Job 长期 running**：`fail_goal_job` / `suppress_goal_job` 现在与 complete 一样校验 generation 与租约有效性；suppress 置终态，fail 按预算置 retry_wait 或 failed；`_execute_goal_actions` 在调用 Agent 前检查 owner 与代次，旧 Worker 不再进入动作执行。
3. **P1-3 可重试失败被提前终止**（本轮 BLOCK）：`fail_goal_job` 原实现无论预算是否耗尽都把 Goal 置 failed，导致 Job 进入 retry_wait 后第二次领取无法通过 `persist_delivery` 的 pending 门禁，最终无消息、Job 停在 running。现改为：还有业务预算时 Job→retry_wait、Goal 保持 pending；预算耗尽时 Job 与 Goal 一起置 failed。新增 2 个仓储用例与 2 个真实 Worker 端到端用例。
4. 新增用例合计：fencing 22、worker integration 9；全量 885 passed，`check_architecture.py` 通过。
