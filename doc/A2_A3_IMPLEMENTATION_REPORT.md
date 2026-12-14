# A2 + A3 实施报告：投递超时回收、unknown 分流与独立投递调度

日期：2026-12-14
依据：《Echo 后端架构与代码规范 v2.1.3》§4.5 / §7.5 / §7.6、《Echo 后端架构演进路线图 v2.1.3》A2/A3 任务、本次 A2+A3 专项授权。
范围：**只做 A2 + A3**。未修改 A4 契约、未改动 A1 已验收的 fencing 与迁移逻辑；未创建第二套消息队列；未绕开 `outbound_deliveries`；未连接生产库（`42.193.236.243`）、未执行生产迁移、未 Push、未合并 main。

数据库：只在本地隔离 PostgreSQL（容器 `echo-a1-pg`，`127.0.0.1:55433/echo_a1_test`）演练与测试；每个测试创建临时库后 DROP。

---

## 1. 结论摘要

- **A2 已实现**：`outbound_deliveries` 七态状态机（`pending/sending/submitted/delivered/unknown/retry/failed`）落地；租约过期的 `sending` 由 reaper 按“回执 → delivered / 幂等渠道 → retry / 其余 → unknown”分流；`unknown` 不被自动领取、重试或改判，只接受明确回执确认；提供 unknown 滞留数量与时长报表；APP SSE 写入成功记录为 `submitted`（不是 `delivered`）。
- **A3 已实现**：生成循环与投递循环拆成两个独立 asyncio Task；生成循环只生成，投递循环只投递；各自拥有独立轮询间隔、租约与退避；任一循环异常不影响另一循环；投递循环同时刻最多一个渠道调用在途，回收在线程中串行执行，连接压力有上界。
- **数据库迁移**：扩展 `outbound_deliveries_status_check` 以允许 `submitted`（`unknown` 已在 A1 加入，本次未重复添加）。`init_db` 中幂等执行，只做 DDL、不改数据行。
- **测试**：新增 `tests/test_a2_a3_delivery.py`（21 例，含隔离 PostgreSQL 集成测试），更新 `test_async_chat_feature.py`、`test_history_source_labels.py` 以匹配已变更的行为/函数位置。结果见 §4。

---

## 2. A2 实现

### 2.1 投递状态机（七态）

| 状态 | 进入条件 | 写入点 | 是否自动再次领取 |
| --- | --- | --- | --- |
| `pending` | 生成成功，在同一事务内为回复组创建投递记录（**所有渠道，含 `app_chat`**） | `complete_turn`：`INSERT outbound_deliveries(status='pending', ...)` | 是 |
| `sending` | `claim_delivery` 领取 `pending/retry`（`next_attempt_at<=NOW()`、`attempt_count<max_attempts`、`recovery_count<max_recoveries`、租约为空或已过期、`FOR UPDATE SKIP LOCKED`） | `claim_delivery`：`status='sending'`、`attempt_count+1`、`lease_generation+1`、写 `lease_expires_at`、清空 `next_attempt_at` | — |
| `submitted` | 传输层已接受、但无可靠送达回执：APP SSE `broker.publish` 成功；微信桥返回 ok | `mark_delivery_submitted`：CAS `status='sending' AND lease_generation=? AND 租约有效`；`attempt_count_known=TRUE`、`lease_expires_at=NULL`、`last_error=NULL` | 否（`delivered_at IS NULL`） |
| `delivered` | 收到明确送达回执：渠道调用直接返回回执；或外部调用 `ConfirmChatDeliveryReceipt.execute(delivery_id)`（可从未送达状态确认，已 delivered 时幂等） | `mark_delivery_delivered`（sending + generation + 租约有效，`attempt_count+1`、`delivered_at=NOW()`）；`confirm_delivery_delivered`（`delivered_at=COALESCE(delivered_at, NOW())`、清租约与错误）；reaper 对“已有回执标记（`delivered_at IS NOT NULL`）的过期 sending”收敛为 delivered | 否，终态 |
| `retry` | 仅在**确定可安全重试**时：渠道显式返回 `ChatDeliveryOutcome.RETRY`（未登记渠道、无任何可发送内容等，确定未发起外部调用）；或 reaper 判定为“无回执 + 渠道在幂等白名单 + 预算未耗尽” | 投递失败：`mark_delivery_retry`（CAS 同 submitted；`attempt_count+1`、`next_attempt_at=NOW()+指数退避`、`attempt_count+1>=max_attempts` 时改落 `failed`）；reaper：`status='retry'`、`recovery_count+1`、`attempt_count` 不变、`attempt_count_known=FALSE`、`next_attempt_at=clock_timestamp()`、`last_error='sending_lease_expired'` | 是 |
| `unknown` | 外部结果不确定且不能安全重试：reaper 对“无回执 + 渠道不支持幂等（或预算耗尽）”的过期 sending；或渠道调用失败/异常无法证明未发出（`mark_delivery_unknown`，CAS 同 submitted，`attempt_count+1`、`attempt_count_known=TRUE`、`last_error='channel_delivery_unknown' / 'channel_delivery_raised'`、清租约） | `reap_expired_deliveries`、`mark_delivery_unknown` | **否**；不被 `claim_delivery` 选中，reaper 只扫 `sending`，任何自动路径都不会把它改回 retry |
| `failed` | `mark_delivery_retry` 时本次尝试耗尽 `max_attempts`（终态） | `mark_delivery_retry` 的 CASE | 否，终态 |

要点：

- **投递回写全部 CAS**：`mark_delivery_*` 在事务内 `SELECT ... FOR UPDATE` 校验 `status='sending'`、`lease_generation` 一致且租约未过期；UPDATE 再带同样条件，旧 owner 失去租约后写入返回 `False`（A1 fencing 语义保持）。
- **`unknown` 的出口只有人工核查 / 明确回执**：`confirm_delivery_delivered` 将 `unknown` 确认为 `delivered`；不提供自动重发。
- **预算**：reaper 进入 retry 需 `recovery_count + 1 < max_recoveries AND attempt_count < max_attempts`，否则 `unknown`（不是 `failed`，因为结果未知）。reaper 转 unknown/retry 时 `attempt_count` 不递增（避免把崩溃回收当业务尝试），`attempt_count_known=FALSE`（部分发送可能已发生，历史尝试次数不再可信）。
- **退避**：投递失败重试延迟 `min(chat_delivery_retry_delay_seconds × 2^min(attempt_count, 5), chat_delivery_retry_max_delay_seconds)`，默认 base=30s、上限 600s；`attempt_count` 为领取后的计数值。生成队列的退避/领取条件未与本队列共用参数。
- **APP SSE**：`complete_turn` 为 `app_chat` 也创建 `outbound_deliveries(status='pending')`；生成循环不再直接发布 `chat.delivery.created`。独立投递循环调用 `event_broker.publish(user_id, ChatEvent(event='chat.delivery.created', data=reply_group_payload(group)))`，成功后 `mark_delivery_submitted`，`delivered_at` 保持 NULL。发布抛异常（确定未写入本进程事件流）才走 retry（`last_error='app_sse_publish_failed'`）。
- **投递异常保守处理**：渠道调用抛异常，或返回布尔失败（无法证明未发出）→ `unknown`，不再按旧逻辑直接 retry。只有显式 `RETRY` 才进入自动重试。
- **未登记渠道**：不发起任何调用，返回 `RETRY`（确定未发出）；空内容（无任何交付项）也返回 `RETRY`。

### 2.2 渠道幂等能力（按当前真实实现确认）

| 渠道 | 实际实现证据 | 是否有稳定幂等键 / 结果查询 | 登记值 |
| --- | --- | --- | --- |
| `wechat` | `features/desktop/application/wechat_events.py:162 send_wechat_delivery`：把文字/贴纸编成一条序列命令，`_run_remote_command` 后只解析 `ok`；无 `operation_id` / 幂等键，无按投递 ID 查询接口；超时/失联无法区分“未发出”与“已发出但回执丢失” | 无 | `False` |
| `app_chat` | `ChatEventBroker.publish` 是进程内 SSE 队列写入，不是平台幂等投递；无 operation_id，无客户端送达回执 | 无 | `False` |
| 其它/未登记 | 无实现 | 无 | 一律 `False`（`channel_supports_idempotent_retry(...).get(channel, False)`） |

- 能力表位于 `features/chat/domain/delivery.py`：`CHANNEL_IDEMPOTENT_RETRY = {"wechat": False, "app_chat": False}`；`idempotent_retry_channels()` 当前返回空集，因此**生产上 reaper 对过期 sending 只会转 `unknown` 或 `delivered`**，不会出现自动 retry。
- 幂等重试分支已实现并由测试用 fake 幂等渠道验证：`reap_expired_deliveries(idempotent_channels={"Fake_Idempotent"})` → `retry`。
- 渠道投递通过 `_CHANNEL_DELIVERERS` 注册表登记（`wechat → _deliver_wechat_reply`），不再硬编码 `if channel != "wechat"`。

### 2.3 unknown 可观测

- `UnknownDeliveryReport(count, oldest_since, longest_age_seconds)`；`get_unknown_delivery_report()` 以数据库 `clock_timestamp()` 统计 `status='unknown'` 的行数、最早 `updated_at`、最长滞留秒数（`MAX(GREATEST(EXTRACT(EPOCH FROM (clock_timestamp() - updated_at)), 0))`）。
- 访问入口：
  - `features.chat.public.get_unknown_chat_delivery_report()`
  - `features.chat.public.reap_expired_chat_deliveries()` 返回 `DeliveryReaperRun(retried, unknown, delivered, unknown_report)`
  - `ReapExpiredChatDeliveries.unknown_report()`
- 投递循环每 `chat_delivery_reaper_interval_seconds`（默认 30s）执行一次 reaper；reaper 在有任何回收或存在 unknown 时输出 WARNING 日志，包含 `recovered_to_retry / recovered_to_unknown / recovered_to_delivered / unknown_count / longest_unknown_age_seconds`。

### 2.4 数据库迁移（CHECK 扩展 `submitted`）

- 新库：`db/postgres_schema.py` 建表 `outbound_deliveries` 的 `CHECK (status IN ('pending', 'sending', 'submitted', 'delivered', 'unknown', 'retry', 'failed'))`。
- 旧库：`ensure_a2_delivery_status_check(cursor)` 读取 `outbound_deliveries` 的 status CHECK 定义；全部已包含 `'submitted'` 时不执行 DDL；否则 DROP 该约束并 ADD 七态约束。由 `init_db` 在 schema 语句之后调用（幂等）。**未改动 A1 的 `_extend_outbound_status_check`，未重复添加 `unknown`**。
- 数据行不变更（只扩展约束允许值，原有六态数据全部仍然合法）。
- 回滚：代码回滚即可恢复单循环与原投递语义；已产生的 `unknown` 与 `submitted` 行需按人工流程核查/回退（`unknown` 不得当作未发送直接重置为 pending）。

### 2.5 涉及文件（A2）

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/features/chat/domain/delivery.py`（新增） | `ChatDeliveryOutcome(SUBMITTED, DELIVERED, RETRY, UNKNOWN)`、`DeliveryReapResult`、`UnknownDeliveryReport`、`CHANNEL_IDEMPOTENT_RETRY`、`channel_supports_idempotent_retry`、`idempotent_retry_channels` |
| `Echo-backend/features/chat/domain/repositories.py` | `ChatTurnRepository` 增加 `mark_delivery_submitted`、`mark_delivery_unknown`、`confirm_delivery_delivered`、`reap_expired_deliveries`、`get_unknown_delivery_report` |
| `Echo-backend/features/chat/infrastructure/async_postgres_repository.py` | `complete_turn` 对所有渠道（含 APP）入队；新增 `mark_delivery_submitted`、`mark_delivery_unknown`、`confirm_delivery_delivered`、`reap_expired_deliveries`、`get_unknown_delivery_report` |
| `Echo-backend/features/chat/application/deliver_replies.py`（新增） | 独立投递用例 `ProcessPendingChatDeliveries` 与 `reply_group_payload`（自 `process_turns.py` 迁出） |
| `Echo-backend/features/chat/application/reap_deliveries.py`（新增） | `ReapExpiredChatDeliveries`、`DeliveryReaperRun`、`ConfirmChatDeliveryReceipt` |
| `Echo-backend/features/chat/infrastructure/container.py` | 渠道注册表 `_CHANNEL_DELIVERERS`；`deliver_reply_to_channel` 返回 `ChatDeliveryOutcome`（微信成功→submitted，失败/异常→unknown）；投递、reaper、回执用例的 getter 与重置 |
| `Echo-backend/features/chat/public.py` | 导出 `process_pending_chat_delivery_once`、`reap_expired_chat_deliveries_once`、`get_unknown_chat_delivery_report`、`confirm_chat_delivery_receipt` |
| `Echo-backend/db/postgres_schema.py` | 新库 CHECK 七态；`ensure_a2_delivery_status_check` 与 `init_db` 接入 |

---

## 3. A3 实现：投递独立调度

### 3.1 循环拆分

- **生成循环** `main.run_chat_turn_loop()`：只调用 `process_pending_chat_turn_once()`（`ProcessPendingChatTurns.run_once`）。`ProcessPendingChatTurns` 已移除 `channel_delivery`、`_deliver_once`、`_deliver_to_channel`、`_reply_group_payload` 以及 `chat.delivery.created` 的发布；没有 due turn 时返回 `False`，只按 `chat_worker_poll_interval_ms` 退避。
- **投递循环** `main.run_chat_delivery_loop()`：独立 asyncio Task。每次迭代：
  1. 距上次回收超过 `chat_delivery_reaper_interval_seconds` 时，在 `asyncio.to_thread` 中执行 `reap_expired_chat_deliveries_once()`（独立 try/except，reaper 失败只记日志）；
  2. 调用 `process_pending_chat_delivery_once()`（`ProcessPendingChatDeliveries.run_once`，独立 try/except）；有进展立即继续（`sleep(0)`），空闲按 `chat_delivery_poll_interval_ms` 休眠。
- **生命周期**：lifespan 启动时分别 `create_task(run_chat_turn_loop())` 与 `create_task(run_chat_delivery_loop())`；关闭时各自 cancel 并 suppress 收尾。两个 Task 互不 await，生成任务抛异常不会取消投递 Task。

### 3.2 各自租约与退避

| 维度 | 生成循环 | 投递循环 |
| --- | --- | --- |
| 队列/事实源 | `chat_turn_jobs` | `outbound_deliveries`（唯一投递事实源） |
| 轮询间隔 | `chat_worker_poll_interval_ms`（默认 200，50–5000） | `chat_delivery_poll_interval_ms`（默认 200，50–5000） |
| 租约 | `chat_turn_lease_seconds`（默认 180，30–900）；`claim_due_turn` + `lease_generation` | `chat_delivery_lease_seconds`（默认 180，30–900）；`claim_delivery` + `lease_generation` |
| 退避 | due/collect_until/reschedule 由生成队列控制 | `next_attempt_at` 指数退避：base `chat_delivery_retry_delay_seconds`（默认 30，1–3600）、上限 `chat_delivery_retry_max_delay_seconds`（默认 600，1–3600） |
| 回收 | 生成队列原有 claim 内回收 | 独立 reaper：`chat_delivery_reaper_interval_seconds`（默认 30，1–3600）、`chat_delivery_reap_batch_size`（默认 50，1–500） |

生成循环不再领取、投递、也不发布投递事件；投递循环不做生成、不触碰 `chat_turn_jobs`。两者仅通过既有数据库与 `ChatEventBroker` 协作。

### 3.3 并发与资源限制

- 每个进程一个投递循环 Task，顺序执行：一次回收（`to_thread` 中串行执行，完成才进入下一步）→ 至多一次 `claim_delivery` → 至多一次渠道调用；同一时刻最多一个投递在途（测试 `test_single_delivery_loop_keeps_one_channel_call_in_flight` 观测 `max_active == 1`）。
- 未引入连接池；当前 `db/postgres_connection.py` 的每次 `get_connection()/transaction()` 都是独立 `psycopg.connect`，不存在共享连接池被两循环争抢的情形；每轮投递的数据库连接次数固定有界，APP SSE 路径不连接外部渠道，微信桥调用在 `await` 中不持有数据库连接/事务。
- 不新增第二套队列/租约：两循环共用 A1 的 `lease_generation` fencing 语义，各自操作自己的表。

### 3.4 涉及文件（A3）

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/features/chat/application/process_turns.py` | 移除投递逻辑与 `channel_delivery` 依赖，仅保留生成 |
| `Echo-backend/features/chat/application/deliver_replies.py`（新增） | 独立投递用例 |
| `Echo-backend/main.py` | 新增 `run_chat_delivery_loop`，lifespan 启停独立 Task |
| `Echo-backend/shared/config/settings.py` | 新增 6 个 `CHAT_DELIVERY_*` 配置（见 §3.2） |

---

## 4. 测试

### 4.1 隔离环境

- 本地容器 `echo-a1-pg`，`127.0.0.1:55433`，库 `echo_a1_test`，用户 `echo`（密码为本地测试值，不涉及生产）。
- 环境变量 `ECHO_A1_TEST_DATABASE_URL` 指向隔离库；测试在每个用例中 `CREATE DATABASE a2_test_chat_* / a3_test_chat_*`，`init_db` 后执行用例并 `DROP DATABASE ... WITH (FORCE)`；库名前缀不在白名单时 Skip。
- 未连接生产库，未部署迁移。

### 4.2 A2 覆盖（`tests/test_a2_a3_delivery.py` 的数据库集成用例）

| 验收点 | 用例（核心断言） |
| --- | --- |
| sending 超时恢复 | `test_expired_sending_without_receipt_becomes_unknown_without_auto_resend`：过期 sending → `unknown`，`recovery_count+1`、`attempt_count` 不变、`attempt_count_known=FALSE`、`last_error='sending_lease_expired'`、清租约；`claim_delivery` 返回 None；再跑 reaper 不改变行 |
| 非 sending 不受 reaper 影响 | `test_reaper_only_touches_expired_sending`：live sending、submitted、retry、unknown、delivered、failed、pending 全部保持不变 |
| unknown 不自动重发 | 同上 + `test_channel_delivery_unknown_outcome_is_not_retried_until_receipt`、`test_channel_delivery_raised_is_unknown_not_retried`：渠道显式 UNKNOWN / 异常 → unknown，`claim_delivery` None、再次 `run_once()` 返回 False、reaper 计数为 0；只有 `ConfirmChatDeliveryReceipt` 才能变 delivered |
| 幂等渠道安全重试 | `test_idempotent_channel_lease_expiry_enters_retry_and_reclaims_with_new_generation`：`idempotent_channels={"Fake_Idempotent"}` 时过期 sending → `retry`（`recovery_count+1`、不消耗 attempt），重新 claim 后 `lease_generation+1`、可正常 submitted；`test_wechat_and_unknown_channels_are_not_idempotent`：默认 wechat/app_chat/未登记均为 False、`idempotent_retry_channels()==frozenset()` |
| 预算耗尽 | `test_attempt_and_recovery_budgets_become_unknown`：幂等渠道 attempt 或 recovery 耗尽 → `unknown` |
| 回执确认后 delivered | `test_delivered_at_receipt_converges_expired_sending_to_delivered`：带 `delivered_at` 的过期 sending → delivered；`test_receipt_confirmation_is_idempotent_and_confirms_unknown`：sending/submitted/unknown → delivered、重复回执幂等且 `delivered_at` 不变、不存在记录返回 False |
| APP SSE 成功后 submitted | `test_complete_turn_enqueues_app_delivery_and_sse_publish_marks_submitted`：真实 `complete_turn` 写 pending；投递用例 publish 成功 → `submitted`、`delivered_at=NULL`、`attempt_count=1`、`attempt_count_known=TRUE`、清租约与错误；broker 收到 `chat.delivery.created` 事件（含 reply_group_id 与消息）；回执后才 delivered。`test_app_sse_publish_failure_schedules_retry_then_recovers`：publish 异常 → retry（`app_sse_publish_failed`、next_attempt_at 未到不可 claim）→ 到期重发成功 → submitted |
| 渠道 submitted / delivered | `test_channel_delivery_submitted_and_explicit_delivered`：微信成功=submitted（无 delivered_at）；显式 DELIVERED=delivered（有 delivered_at） |
| unknown 报表 | `test_unknown_report_counts_and_age`：空报表 (0, None, None)；两条 unknown 按最老 updated_at 计算数量与滞留秒数、`oldest_since` 时间；reaper 返回的 `DeliveryReaperRun.unknown_report` 一致 |
| submitted CHECK 迁移 | `test_schema_extends_old_status_check_with_submitted`：模拟 A1 旧 CHECK（含 unknown、不含 submitted）；`init_db` 升级后可插入 submitted；重复 `init_db` 幂等；约束定义含 submitted |
| 状态约束 | `test_status_check_accepts_seven_states_and_rejects_unknown_string`：七态全可插入、非法状态被 CHECK 拒绝 |
| 微信桥结果语义 | `A3ContainerWiringTests.test_wechat_bridge_outcomes_stay_conservative`：桥 ok→submitted、False→unknown、异常→unknown、空内容→retry 且不调用桥 |

### 4.3 A3 覆盖

| 验收点 | 用例（核心断言） |
| --- | --- |
| 持续生成负载下投递仍推进 | `A3DatabaseDeliveryLoopTests.test_pending_app_delivery_advances_through_real_loop_while_generation_blocked`：真实隔离 PostgreSQL，真实 `run_chat_delivery_loop` + `ProcessPendingChatDeliveries`，生成循环 `process_pending_chat_turn_once` 被阻塞在 `await`；真实 `complete_turn` 产生的 APP pending 记录在生成循环未完成时被推进到 `submitted`（`attempt_count=1`、`delivered_at=NULL`），断言生成 Task 仍未完成 |
| 生成失败不影响投递 | `A3DeliveryLoopIsolationTests.test_generation_failure_does_not_stop_delivery_loop`：生成循环每轮抛 `RuntimeError`，两个循环均在运行，投递继续推进（调用 ≥3 次） |
| 两个循环独立运行 | `A3DeliveryLoopIsolationTests.test_delivery_keeps_running_while_generation_is_blocked`：生成阻塞时投递循环仍被驱动；`test_reaper_failure_does_not_stop_delivery`：reaper 抛异常时投递仍运行且 reaper 被重复调度 |
| 共享资源 / 并发限制 | `A3DeliveryLoopIsolationTests.test_single_delivery_loop_keeps_one_channel_call_in_flight`：4 条投递，观测渠道调用 `max_active==1`，每次 claim 使用投递租约 7s；`A3ContainerWiringTests.test_delivery_and_reaper_use_cases_use_their_own_limits`：投递用例使用独立 lease/retry 配置与 reaper batch、reaper 幂等渠道为空、getter 为单例 |
| 未登记渠道不发调用 | `A3ContainerWiringTests.test_unregistered_channel_is_not_called`：返回 RETRY |

### 4.4 运行结果（2026-12-14）

- 环境：`ECHO_A1_TEST_DATABASE_URL=postgresql://echo:<本地测试密码>@127.0.0.1:55433/echo_a1_test`（本地隔离容器 `echo-a1-pg`，非生产）。
- 专项：`pytest tests/test_a2_a3_delivery.py tests/test_async_chat_feature.py -q` → `62 passed`（`test_a2_a3_delivery.py` 21 例 + `test_async_chat_feature.py` 41 例；含隔离 PostgreSQL 的 A2/A3 集成用例）。
- A2/A3 直接相关的 A1 回归（隔离数据库集成测试）在本轮迭代中通过：`tests/test_a1_chat_fencing.py`、`tests/test_a1_schema_startup.py`、`tests/test_a1_migration.py`、`tests/test_a1_proactive_fencing.py`、`tests/test_a1_proactive_worker_integration.py`、`tests/test_postgres_schema.py`。
- **全量后端测试**（最终代码状态，`pytest tests -q -rs`，耗时 298.77s）：**`882 passed, 43 skipped, 27 warnings`，0 failed**。
  - 43 项跳过：35 项为 `ECHO_A4_TEST_DATABASE_URL not set`（A4 既有数据库集成/并发测试；本次未配置该变量，也未重审 A4），8 项为 `tests/test_speaker_lab.py` 的 `isolated lab DB only`（需 `ECHO_LAB_DB_TEST=1` 的隔离实验室数据库，本次未开启）。本次未删除、弱化或新增任何 skip。
- `python -B scripts/check_architecture.py` → `Architecture check passed`。
- 客户端（Flutter/Harmony）未改，未执行客户端检查；未做真实微信桥/真实 APP 设备验收（见 §4.5）。

### 4.5 未覆盖 / 未验证（如实声明）

- 未连接真实微信桥、真实客户端 SSE 订阅做端到端设备验收（本次只做单元/应用层/隔离数据库集成测试）。
- 未做长稳压测、多进程/多实例并发压测（A3 的“共享连接池”在当前无连接池实现下表现为每查询独立连接；并发上界由单 Task 串行结构保证，已由 fake 观测 `max_active==1` 与真实库推进测试佐证）。
- 未执行生产数据库迁移、备份或回滚演练（只做了隔离库旧 CHECK 升级测试）。

---

## 5. Follow-up 清单

| # | 项 | 说明 | 建议优先级 |
| --- | --- | --- | --- |
| F1 | 微信桥结构化结果 | 当前 `send_wechat_delivery` 只有 ok/失败布尔值；失败/超时无法区分“确定未发出”与“已发出但回执丢失”，已保守转 `unknown`（不重发）。后续让桥返回结构化错误码/回执，使“确定未发出”可安全走 retry | P2 |
| F2 | 微信桥超时与投递租约匹配 | `wechat_events.py` 的 `_run_remote_command` 超时为 180s，与默认 `chat_delivery_lease_seconds=180` 相同；极端慢请求下可能先被 reaper 标 unknown。建议后续调小桥超时或让租约显著大于外部调用超时 | P2 |
| F3 | 真实送达回执接入 | 目前 `delivered` 需调用 `ConfirmChatDeliveryReceipt` / 渠道显式回执；APP 客户端回执协议未接入（APP 侧只到 submitted，重连靠历史补拉，符合当前规范允许的默认）。 | P2 |
| F4 | unknown 管理入口与告警 | 已提供报表函数与 reaper 日志；尚无 HTTP 管理查询/人工核查操作端点与指标告警。 | P2 |
| F5 | 生产迁移演练 | `submitted` CHECK 迁移只在隔离库验证；上生产前仍需备份、持久化迁移脚本/演练（`ensure_a2_delivery_status_check` 是 `init_db` 内幂等 DDL）。 | P1（生产上线前） |
| F6 | 长时间稳定性压测 | 真实 DB 下持续生成 + 投递并行的长稳压测、慢渠道/慢查询下两循环延迟分布观测。 | P2 |
| F7 | 渠道幂等声明随实现演进 | 将来渠道提供幂等键/operation_id 或结果查询接口时，需在 `CHANNEL_IDEMPOTENT_RETRY` 中登记并补对应实现（当前全部为 False）。 | P3 |

---

## 6. 交付与边界确认

- 交付：A2 实现、A3 实现、CHECK 扩展迁移逻辑、自动化测试、本报告、路线图进度更新。
- 未改：A4 契约与测试、A1 已验收的 fencing 实现与迁移步骤（仅 `init_db` 末尾追加 A2 的幂等 CHECK 扩展调用；A1 相关测试全部通过）。
- Git：创建独立 Commit 于 `feat/gateway-v1-conversation-channel` 分支；**等待 Codex 独立审查**；PASS 前不 Push；未合并 main、未强制 Push、未部署生产数据库迁移。
