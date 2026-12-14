# A2 + A3 实施报告：投递超时回收、unknown 分流与独立投递调度

日期：2026-12-14
依据：《Echo 后端架构与代码规范 v2.1.3》§4.5 / §7.5 / §7.6、《Echo 后端架构演进路线图 v2.1.3》A2/A3 任务、本次 A2+A3 专项授权。
范围：**只做 A2 + A3**。未修改 A4 契约、未改动 A1 已验收的 fencing 与迁移逻辑；未创建第二套消息队列；未绕开 `outbound_deliveries`；未连接生产库（`42.193.236.243`）、未执行生产迁移、未 Push、未合并 main。

数据库：只在本地隔离 PostgreSQL（容器 `echo-a1-pg`，`127.0.0.1:55433/echo_a1_test`）演练与测试；每个测试创建临时库后 DROP。

修订记录：**v5（2026-12-14，Codex 第四轮定点复审轮）**——针对 Codex 对送审提交 `0b29a5392196e0a7b853739516bfa1445c3b5def` 的 BLOCK 反馈（提醒写入两处问题：`_require_turn_claim` 在 `SELECT ... FOR UPDATE` 的等锁前求值租约；`GenerateChatReply.prepare()` 在事件循环同步调用带行锁的 `create_schedule()`），修复为行锁后的独立语句复核 + 提醒写入移入共享受限线程池，并补充真实 PostgreSQL 行锁等锁用例，详见 §7.4；**v4（2026-12-14，Codex 第三轮定点复审轮）**——针对 Codex 对送审提交 `fc2d093` 的 BLOCK 反馈（归属校验存在“先检查后写入”的挂起窗口：Agent 的 `owner_check` 返回后同步重读权威状态、模型循环 await 归属检查；提醒创建在写入边界对发起 Turn 行加锁复核；补充对应测试），详见 §7.3；**v3（2026-12-14，Codex 第二轮定点复审轮）**——针对 Codex 对送审提交 `d366079e6108c32db211cbfc324054c7a88a76c3` 的 BLOCK 反馈（B1、B3 各一个剩余 P1），补齐发送后回执前断线的 unknown 语义与 owner_check/reaper 的事件循环隔离，详见 §7；**v2（2026-12-14，Codex 定点复审轮）**——针对首轮送审提交 `8a014af7e85a24ff57caa42da366228aa6a4093c` 的 BLOCK 反馈修复 3 个 Blocker，详见 §7；v1 为首轮实现报告。

---

## 1. 结论摘要

- **A2 已实现**：`outbound_deliveries` 七态状态机（`pending/sending/submitted/delivered/unknown/retry/failed`）落地；租约过期的 `sending` 由 reaper 按“回执 → delivered / 幂等渠道 → retry / 其余 → unknown”分流；`unknown` 不被自动领取、重试或改判，只接受明确回执确认；提供 unknown 滞留数量与时长报表；APP SSE 至少写入一个订阅队列才记录为 `submitted`（不是 `delivered`），零订阅者不记 `submitted`；微信桥只在能确认尚未调用 `channel.send()`（选节点时 `desktop_offline`）才重试，拿到 `job_id` 后或发送后回执前断线（`DesktopOutcomeUnknownError`）均不重发发送命令、由投递层记 `unknown`。
- **A3 已实现**：生成循环、投递 worker 池、回收循环各自独立调度（独立 asyncio Task）；生成循环只生成，投递 worker 只投递；各自拥有独立轮询间隔、租约与退避；任一循环异常不影响其它循环；同步 PostgreSQL 仓储调用（含生成期 `owner_check` 归属查询）统一移入受限共享线程池，不阻塞事件循环；同一时刻渠道调用并发数 ≤ `chat_delivery_max_concurrency`（默认 3）；回收循环独立推进，使用专属单线程池，不被慢渠道调用、投递领取或共享池满载拖住。
- **数据库迁移**：扩展 `outbound_deliveries_status_check` 以允许 `submitted`（`unknown` 已在 A1 加入，本次未重复添加）。`init_db` 中幂等执行，只做 DDL、不改数据行。
- **测试**：`tests/test_a2_a3_delivery.py`（35 例，含隔离 PostgreSQL 集成测试与 v4/v5 提醒写入边界用例）、`test_wechat_delivery.py`（19 例，新增 4 个微信桥重试边界用例，其中 2 个走真实 `DesktopService` + `DesktopNodeHub` + `send_wechat_delivery`/`run_remote_command` 链路）、`test_agent_feature.py`（81 例，含 v3 2 个 async `owner_check` 用例与 v4 归属挂起用例）、`test_chat_feature.py`（44 例，含 v4 提醒归属用例）；更新 `test_async_chat_feature.py`、`test_history_source_labels.py` 以匹配已变更的行为/函数位置。结果见 §4。
- **v4 修订（归属校验挂起窗口）**：`AgentTurnRuntime` 在 await 型 `owner_check` 返回“仍有效”后同步重读权威 Run 状态，挂起期间被取消/清空的不再执行工具；`ModelToolLoop` 的取消探针支持 awaitable 并每次 await；`GenerateChatReply` 的提醒分支在归属查询返回后再确认一次，并在 `create_schedule` 写入边界对发起 Turn 行 `FOR UPDATE` 复核状态、`lease_generation`、绑定 Run 与租约（`ScheduleOwnerLostError` 不被吞掉）。新增 8 个测试，结果见 §4.4。
- **v5 修订（提醒写入的行锁复核与调度隔离）**：`_require_turn_claim` 先 `SELECT ... FOR UPDATE` 锁住 Turn 行并校验状态/代次/绑定 Run，再以独立语句用数据库 `clock_timestamp()` 复核租约（等锁跨过到期点也不能用锁前快照写入）；`GenerateChatReply` 的提醒写入事务改为 `await self._offload(_create_schedule)`，由共享受限线程池执行，不再占用事件循环；真实 PostgreSQL 行锁测试证明等锁期间投递与 Reaper 仍推进，释放后有效租约恰好写入一条提醒与一个 Job。结果见 §4.4、§7.4。

---

## 2. A2 实现

### 2.1 投递状态机（七态）

| 状态 | 进入条件 | 写入点 | 是否自动再次领取 |
| --- | --- | --- | --- |
| `pending` | 生成成功，在同一事务内为回复组创建投递记录（**所有渠道，含 `app_chat`**） | `complete_turn`：`INSERT outbound_deliveries(status='pending', ...)` | 是 |
| `sending` | `claim_delivery` 领取 `pending/retry`（`next_attempt_at<=NOW()`、`attempt_count<max_attempts`、`recovery_count<max_recoveries`、租约为空或已过期、`FOR UPDATE SKIP LOCKED`） | `claim_delivery`：`status='sending'`、`attempt_count+1`、`lease_generation+1`、写 `lease_expires_at`、清空 `next_attempt_at` | — |
| `submitted` | 传输层已接受、但无可靠送达回执：APP SSE `broker.publish` 返回 `True`（事件至少写入一个订阅队列）；微信桥发送命令执行成功 | `mark_delivery_submitted`：CAS `status='sending' AND lease_generation=? AND 租约有效`；`attempt_count_known=TRUE`、`lease_expires_at=NULL`、`last_error=NULL` | 否（`delivered_at IS NULL`） |
| `delivered` | 收到明确送达回执：渠道调用直接返回回执；或外部调用 `ConfirmChatDeliveryReceipt.execute(delivery_id)`（可从未送达状态确认，已 delivered 时幂等） | `mark_delivery_delivered`（sending + generation + 租约有效，`attempt_count+1`、`delivered_at=NOW()`）；`confirm_delivery_delivered`（`delivered_at=COALESCE(delivered_at, NOW())`、清租约与错误）；reaper 对“已有回执标记（`delivered_at IS NOT NULL`）的过期 sending”收敛为 delivered | 否，终态 |
| `retry` | 仅在**确定可安全重试**时：渠道显式返回 `ChatDeliveryOutcome.RETRY`（未登记渠道、无任何可发送内容等，确定未发起外部调用）；或 reaper 判定为“无回执 + 渠道在幂等白名单 + 预算未耗尽” | 投递失败：`mark_delivery_retry`（CAS 同 submitted；`attempt_count+1`、`next_attempt_at=NOW()+指数退避`、`attempt_count+1>=max_attempts` 时改落 `failed`）；reaper：`status='retry'`、`recovery_count+1`、`attempt_count` 不变、`attempt_count_known=FALSE`、`next_attempt_at=clock_timestamp()`、`last_error='sending_lease_expired'` | 是 |
| `unknown` | 外部结果不确定且不能安全重试：reaper 对“无回执 + 渠道不支持幂等（或预算耗尽）”的过期 sending；或渠道调用失败/异常无法证明未发出（`mark_delivery_unknown`，CAS 同 submitted，`attempt_count+1`、`attempt_count_known=TRUE`、`last_error='channel_delivery_unknown' / 'channel_delivery_raised'`、清租约） | `reap_expired_deliveries`、`mark_delivery_unknown` | **否**；不被 `claim_delivery` 选中，reaper 只扫 `sending`，任何自动路径都不会把它改回 retry |
| `failed` | `mark_delivery_retry` 时本次尝试耗尽 `max_attempts`（终态） | `mark_delivery_retry` 的 CASE | 否，终态 |

要点：

- **投递回写全部 CAS**：`mark_delivery_*` 在事务内 `SELECT ... FOR UPDATE` 校验 `status='sending'`、`lease_generation` 一致且租约未过期；UPDATE 再带同样条件，旧 owner 失去租约后写入返回 `False`（A1 fencing 语义保持）。
- **`unknown` 的出口只有人工核查 / 明确回执**：`confirm_delivery_delivered` 将 `unknown` 确认为 `delivered`；不提供自动重发。
- **预算**：reaper 进入 retry 需 `recovery_count + 1 < max_recoveries AND attempt_count < max_attempts`，否则 `unknown`（不是 `failed`，因为结果未知）。reaper 转 unknown/retry 时 `attempt_count` 不递增（避免把崩溃回收当业务尝试），`attempt_count_known=FALSE`（部分发送可能已发生，历史尝试次数不再可信）。
- **退避**：投递失败重试延迟 `min(chat_delivery_retry_delay_seconds × 2^min(attempt_count, 5), chat_delivery_retry_max_delay_seconds)`，默认 base=30s、上限 600s；`attempt_count` 为领取后的计数值。生成队列的退避/领取条件未与本队列共用参数。
- **APP SSE**：`complete_turn` 为 `app_chat` 也创建 `outbound_deliveries(status='pending')`；生成循环不再直接发布 `chat.delivery.created`。独立投递循环调用 `event_broker.publish(user_id, ChatEvent(event='chat.delivery.created', data=reply_group_payload(group)))`。`ChatEventBroker.publish` 返回 `bool`：**只有事件至少写入一个订阅队列才返回 `True`** → `mark_delivery_submitted`（`delivered_at` 保持 NULL）。零订阅者时返回 `False`：不记 `submitted`，走 retry（`last_error='app_sse_no_subscribers'`，`attempt_count+1`）；订阅者稍后出现后重试成功记为 `submitted`。历史消息已在 `complete_turn` 持久化，客户端重连靠历史补拉，不依赖本次实时事件。发布抛异常（确定未写入本进程事件流）同样走 retry（`last_error='app_sse_publish_failed'`）。
- **投递异常保守处理**：渠道调用抛异常，或返回布尔失败（无法证明未发出）→ `unknown`，不再按旧逻辑直接 retry。只有显式 `RETRY` 才进入自动重试。
- **未登记渠道**：不发起任何调用，返回 `RETRY`（确定未发出）；空内容（无任何交付项）也返回 `RETRY`。

### 2.2 渠道幂等能力（按当前真实实现确认）

| 渠道 | 实际实现证据 | 是否有稳定幂等键 / 结果查询 | 登记值 |
| --- | --- | --- | --- |
| `wechat` | `send_wechat_delivery`：把文字/贴纸编成一条序列命令，经 `_run_remote_command` 后只解析 `ok`；无 `operation_id` / 幂等键，无按投递 ID 查询接口；超时/失联无法区分“未发出”与“已发出但回执丢失”。**`_run_remote_command` 只在能证明尚未调用 `channel.send()` 时（选节点阶段 `desktop_offline` 且无 `job_id`）重试发送命令；拿到 `job_id` 后的离线/超时，以及发送后、返回 `job_id` 前断线（Hub 抛 `DesktopOutcomeUnknownError`，status=`desktop_outcome_unknown`）一律不重试**，返回失败交由投递层记 `unknown` | 无 | `False` |
| `app_chat` | `ChatEventBroker.publish` 是进程内 SSE 队列写入，不是平台幂等投递；无 operation_id，无客户端送达回执。零订阅者时 `publish` 返回 `False`（未写入任何队列）→ `retry` | 无 | `False` |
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
| `Echo-backend/features/chat/infrastructure/events.py` | `ChatEventBroker.publish` 返回 `bool`：事件至少写入一个订阅队列才为 `True`，零订阅者为 `False` |
| `Echo-backend/features/desktop/domain/entities.py`、`public.py` | 新增并导出 `DesktopOutcomeUnknownError`（code `desktop_outcome_unknown`）：命令已交给节点但回执丢失 |
| `Echo-backend/features/desktop/application/node_hub.py` | 节点断线时对未完成 pending future 设 `DesktopOutcomeUnknownError`（此前为 `DesktopOfflineError`，会被误当作发送前离线） |
| `Echo-backend/features/desktop/application/wechat_events.py` | `_run_remote_command` 重试边界收紧：仅在无 `job_id` 且 `desktop_offline`（选节点阶段，能确认尚未 `channel.send()`）时重试；`desktop_outcome_unknown` 等发送后结果不明不再重发发送命令，返回失败交由投递层记 `unknown` |

---

## 3. A3 实现：投递独立调度

### 3.1 循环拆分

- **生成循环** `main.run_chat_turn_loop()`：只调用 `process_pending_chat_turn_once()`（`ProcessPendingChatTurns.run_once`）。`ProcessPendingChatTurns` 已移除 `channel_delivery`、`_deliver_once`、`_deliver_to_channel`、`_reply_group_payload` 以及 `chat.delivery.created` 的发布；没有 due turn 时返回 `False`，只按 `chat_worker_poll_interval_ms` 退避。
- **投递 worker 池** `main.run_chat_delivery_loop()`：独立 asyncio Task，内部 `asyncio.gather` 启动 `chat_delivery_max_concurrency` 个 `_run_chat_delivery_worker()`（默认 3，配置 1–16）。每个 worker 循环调用 `process_pending_chat_delivery_once()`（`ProcessPendingChatDeliveries.run_once`）：领取、回写走共享线程池，渠道调用 / APP SSE 发布为 `await`；有进展立即继续（`sleep(0)`），无进展按 `chat_delivery_poll_interval_ms` 休眠；异常只记日志并继续。
- **回收循环** `main.run_chat_delivery_reaper_loop()`：独立 asyncio Task，按 `chat_delivery_reaper_interval_seconds`（默认 30s）周期通过 `run_chat_reaper_db_call(reap_expired_chat_deliveries_once)` 在**专属单线程池**（`get_chat_reaper_blocking_runner()`，`max_workers=1`）执行回收；异常只记日志，不退出循环。它不等待、也不受任何渠道调用、投递 worker 领取或共享池满载的影响。
- **生命周期**：lifespan 启动时分别 `create_task(run_chat_turn_loop())`、`create_task(run_chat_delivery_loop())`、`create_task(run_chat_delivery_reaper_loop())`；关闭时各自 cancel 并 suppress 收尾。三者互不 await，生成任务抛异常不会取消投递/回收 Task，投递或回收失败也不会影响生成。

### 3.2 各自租约与退避

| 维度 | 生成循环 | 投递循环 |
| --- | --- | --- |
| 队列/事实源 | `chat_turn_jobs` | `outbound_deliveries`（唯一投递事实源） |
| 轮询间隔 | `chat_worker_poll_interval_ms`（默认 200，50–5000） | `chat_delivery_poll_interval_ms`（默认 200，50–5000）；回收间隔 `chat_delivery_reaper_interval_seconds`（默认 30，1–3600） |
| 租约 | `chat_turn_lease_seconds`（默认 180，30–900）；`claim_due_turn` + `lease_generation` | `chat_delivery_lease_seconds`（默认 180，30–900）；`claim_delivery` + `lease_generation`（`FOR UPDATE SKIP LOCKED`） |
| 退避 | due/collect_until/reschedule 由生成队列控制 | `next_attempt_at` 指数退避：base `chat_delivery_retry_delay_seconds`（默认 30，1–3600）、上限 `chat_delivery_retry_max_delay_seconds`（默认 600，1–3600） |
| 回收 | 生成队列原有 claim 内回收 | 独立 reaper Task：每轮最多 `chat_delivery_reap_batch_size`（默认 50，1–500）条 |
| 并发 | 单 Task 顺序执行；同步仓储与 `owner_check` 走共享线程池 `chat_db_max_workers`（默认 4，1–16） | `chat_delivery_max_concurrency`（默认 3，1–16）个 worker；同步 DB 调用共享线程池 `chat_db_max_workers`；回收循环用专属单线程池（1 线程，与共享池隔离） |

生成循环不再领取、投递、也不发布投递事件；投递/回收循环不做生成、不触碰 `chat_turn_jobs`。三者仅通过既有数据库与 `ChatEventBroker` 协作。

### 3.3 并发与资源限制

- **同步 PostgreSQL 仓储不再在事件循环上运行**：新增 `application/blocking.py` 的 `run_in_thread(fn)` 端口与 `infrastructure/blocking.py` 的 `ThreadPoolBlockingRunner`（`max_workers = chat_db_max_workers`，默认 4，1–16）。生成用例与投递用例的同步仓储调用（`claim_due_turn`、`claim_delivery`、`complete_turn`、`mark_delivery_*`、`load_reply_group_by_id` 等）全部通过 `await self._offload(...)` 提交到共享线程池执行；生成任务阻塞在一个 150ms 的同步 DB 调用时，投递轮询照常运行（测试 `test_delivery_loop_advances_while_generation_blocks_in_sync_repository` / `test_delivery_loop_advances_while_generation_loop_is_blocked`）。
- **生成期归属查询也离开事件循环**：`ProcessPendingChatTurns` 传给 `reply_generator.prepare` 的 `owner_check` 改为 async 闭包 `_owner_check()`，内部 `await self._offload(lambda: repository.turn_run_owner_state(...))`；`GenerateChatReply.prepare`（含 reminder 主动消息分支）、`AgentTurnRuntime`（`_owner_lost` / `_is_cancelled`）与 `ModelToolLoop` 的取消/归属探针均支持 awaitable 回调并 `await`，每次检查的语义（失败时停止、启动中止 `startup_aborted_owner_check_failed`）保持不变；同步回调（如主动消息 Worker）仍兼容。测试 `test_delivery_and_reaper_advance_while_generation_owner_check_blocks`（真实 Chat Worker + 真实循环，仓储替身的 `turn_run_owner_state` 阻塞在 Event 上）断言 owner_check 未释放时投递与回收都在推进；`test_async_owner_check_stops_loop_before_next_tool` / `test_async_owner_check_exception_aborts_before_any_model_call` 断言 agent 运行期归属失效与异常仍能停止执行。
- **提醒写入事务也离开事件循环（v5）**：`GenerateChatReply` 新增可注入的 `offload: BlockingRunner | None = None`（默认 `run_in_thread`），`container.get_generate_chat_reply_use_case` 传入共享 `get_chat_blocking_runner()`；`prepare()` 的提醒分支把整个 `create_schedule(...)`（含 Turn 行 `SELECT ... FOR UPDATE` 等锁与 `chat_schedules` / `proactive_chat_jobs` 写入）包进 `await self._offload(_create_schedule)`，等锁期间事件循环可继续驱动投递与 Reaper；`ScheduleOwnerLostError` 仍在应用层先捕获并转为 `RuntimeError("reminder owner lost: ...")`，不会落入 Agent 分支。
- **渠道调用并发有上界**：投递 worker 数 = `chat_delivery_max_concurrency`（默认 3），每 worker 同一时刻只持有一条已领取的投递；慢渠道调用只占住自己的协程，不阻塞其他 worker 的领取与回写（测试 `test_delivery_loop_advances_other_deliveries_while_one_channel_call_hangs`）。`claim_delivery` 使用 `FOR UPDATE SKIP LOCKED`，不同 worker 不会领到同一行；单 worker 下 `max_active == 1`、每条投递只被消费一次（测试 `test_single_worker_loop_consumes_each_delivery_once_with_lease`）。
- **回收不依赖渠道调用返回，也不与共享池争抢**：回收在独立 Task + 独立周期 + 专属单线程池（`get_chat_reaper_blocking_runner()`，`max_workers=1`，独立于 `get_chat_blocking_runner()` 的共享池）执行；渠道调用悬挂跨多个回收周期时 reaper 仍持续执行（测试 `test_reaper_loop_runs_independently_when_channel_call_hangs_and_fails`）；共享池 4 线程全部被占用且共享池任务在排队时，真实 `run_chat_delivery_reaper_loop` 仍持续完成扫描（测试 `test_reaper_loop_advances_when_shared_chat_pool_is_saturated`），`A3ContainerWiringTests.test_reaper_uses_dedicated_single_thread_runner` 断言专属 runner 为单线程且与共享 runner 不同实例。
- **连接压力**：当前 `db/postgres_connection.py` 每次 `get_connection()/transaction()` 独立 `psycopg.connect`（无共享连接池）；同时在途的同步 DB 调用数受 `chat_db_max_workers` 限制，渠道 `await` 期间不持有连接/事务；每轮投递的 DB 次数固定有界。
- 不新增第二套队列/租约：投递以 `outbound_deliveries` 为唯一事实源，沿用 A1 的 `lease_generation` fencing 语义。

### 3.4 涉及文件（A3）

| 文件 | 改动 |
| --- | --- |
| `Echo-backend/features/chat/application/process_turns.py` | 移除投递逻辑与 `channel_delivery` 依赖，仅保留生成；同步仓储调 `_offload`；`owner_check` 改为 async 闭包并经 `_offload` 查询归属 |
| `Echo-backend/features/chat/application/deliver_replies.py`（新增） | 独立投递用例；同步仓储调 `_offload`；回执缺失时报 retry |
| `Echo-backend/features/chat/application/reap_deliveries.py`（新增） | 独立回收/回执用例 |
| `Echo-backend/features/chat/application/blocking.py`（新增） | `run_in_thread` 阻塞调用端口 |
| `Echo-backend/features/chat/infrastructure/blocking.py`（新增） | `ThreadPoolBlockingRunner(max_workers=..., thread_name_prefix=...)`：共享池与 reaper 专属池共用该类，单例由容器持有 |
| `Echo-backend/features/chat/infrastructure/container.py` | 渠道注册表、投递/回收/回执 getter、共享 runner 与 reaper 专属单线程 runner 注入 |
| `Echo-backend/features/chat/public.py` | 导出投递/回收/报告/回执与 `run_chat_reaper_db_call` |
| `Echo-backend/main.py` | 新增 `run_chat_delivery_loop` / `_run_chat_delivery_worker` / `run_chat_delivery_reaper_loop`，lifespan 启停独立 Task；reaper 循环通过 `run_chat_reaper_db_call` 使用专属单线程池 |
| `Echo-backend/features/agent/application/agent_runtime.py`、`model_loop.py`、`generate_reply.py`、`orchestrate_chat.py`、`agent/public.py`、`chat/domain/services.py`、`chat/infrastructure/adapters.py` | `owner_check` / 取消探针类型签名扩展为可返回 Awaitable，运行期支持 `await`；保留同步回调兼容与失败/异常时保守停止语义 |
| `Echo-backend/shared/config/settings.py` | 新增 8 个 `CHAT_DELIVERY_*` / `CHAT_DB_*` 配置（见 §3.2） |

---

## 4. 测试

### 4.1 隔离环境

- 本地容器 `echo-a1-pg`，`127.0.0.1:55433`，库 `echo_a1_test`，用户 `echo`（密码为本地测试值，不涉及生产）。
- 环境变量 `ECHO_A1_TEST_DATABASE_URL` 指向隔离库；测试在每个用例中 `CREATE DATABASE a2_test_chat_* / a3_test_chat_*`，`init_db` 后执行用例并 `DROP DATABASE ... WITH (FORCE)`；库名前缀不在白名单时 Skip。
- 未连接生产库，未部署迁移。

### 4.2 A2 覆盖（`tests/test_a2_a3_delivery.py` 的数据库集成用例）

| 验收点 | 用例（核心断言） |
| --- | --- |
| sending 超时恢复 | `test_expired_sending_without_receipt_becomes_unknown_and_is_not_retried`：过期 sending → `unknown`，`recovery_count+1`、`attempt_count` 不变、`attempt_count_known=FALSE`、`last_error='sending_lease_expired'`、清租约；`claim_delivery` 返回 None；再跑 reaper 不改变行 |
| 非 sending 不受 reaper 影响 | `test_reaper_only_touches_expired_sending`：live sending、submitted、retry、unknown、delivered、failed、pending 全部保持不变 |
| unknown 不自动重发 | `test_channel_delivery_unknown_outcome_is_not_retried_until_receipt`、`test_channel_delivery_raised_is_unknown_not_retried`：渠道显式 UNKNOWN / 抛异常 → unknown，`claim_delivery` None、再次 `run_once()` 返回 False、reaper 计数为 0；只有 `ConfirmChatDeliveryReceipt` 才能变 delivered |
| 幂等渠道安全重试 | `test_idempotent_channel_expired_sending_enters_retry_and_is_reclaimed`：`idempotent_channels={"Fake_Idempotent"}` 时过期 sending → `retry`（`recovery_count+1`、不消耗 attempt），重新 claim 后 `lease_generation+1`、可正常 submitted；`A3ContainerWiringTests.test_wechat_bridge_outcomes_stay_conservative` 同时断言 wechat/app_chat/未登记均不支持幂等、`idempotent_retry_channels()==frozenset()` |
| 预算耗尽 | `test_reaper_respects_attempt_and_recovery_budgets`：幂等渠道 attempt 或 recovery 耗尽 → `unknown` |
| 回执确认后 delivered | `test_expired_sending_with_receipt_becomes_delivered`：带 `delivered_at` 的过期 sending → delivered；`test_receipt_confirmation_moves_sending_submitted_unknown_to_delivered`：sending/submitted/unknown → delivered、重复回执幂等且 `delivered_at` 不变、不存在记录返回 False |
| APP SSE 成功后 submitted（含零订阅） | `test_complete_turn_enqueues_app_delivery_and_sse_publish_marks_submitted`：真实 `complete_turn` 写 pending；有订阅者时 publish 成功 → `submitted`、`delivered_at=NULL`、`attempt_count=1`、`attempt_count_known=TRUE`、清租约与错误；订阅队列收到 `chat.delivery.created` 事件（含 reply_group_id 与消息）；回执后才 delivered。`test_app_sse_publish_failure_schedules_retry_then_recovers`：publish 异常 → retry（`app_sse_publish_failed`、next_attempt_at 未到不可 claim）→ 到期重发成功 → submitted。`test_app_delivery_without_receiving_subscriber_is_not_submitted_and_retries`：**零订阅者 → 不 submitted，retry（`app_sse_no_subscribers`），订阅者出现后重试成功 → submitted 且队列收到事件**。`ChatEventBrokerDeliveryReceiptTests`（`test_publish_without_subscriber_returns_false`、`test_publish_with_subscriber_returns_true_and_enqueues_once`）断言 broker 返回实际接收结果；`test_async_chat_feature.py` 的 `test_app_sse_without_receiving_subscriber_schedules_retry` 断言 fake broker 返回 False 时同样 retry。 |
| 渠道 submitted / delivered | `test_channel_delivery_submitted_and_explicit_delivered`：微信成功=submitted（无 delivered_at）；显式 DELIVERED=delivered（有 delivered_at） |
| unknown 报表 | `test_unknown_delivery_report_reports_count_and_longest_age`：空报表 (0, None, None)；两条 unknown 按最老 updated_at 计算数量与滞留秒数、`oldest_since` 时间；reaper 返回的 `DeliveryReaperRun.unknown_report` 一致 |
| submitted CHECK 迁移与状态约束 | `test_status_check_accepts_submitted_and_old_a1_check_is_upgraded`：模拟 A1 旧 CHECK（含 unknown、不含 submitted）；`init_db` 升级后可插入 submitted；重复 `init_db` 幂等；约束定义含 submitted；七态全部可插入、非法状态被 CHECK 拒绝 |
| 微信桥结果语义 | `A3ContainerWiringTests.test_wechat_bridge_outcomes_stay_conservative`：桥 ok→submitted、False→unknown、异常→unknown、空内容→retry 且不调用桥 |
| 微信桥重试边界 | `tests/test_wechat_delivery.py::WechatBridgeRetrySafetyTests.test_result_unknown_after_job_submitted_is_not_resubmitted`：exec 返回 `job_id`、`job_result` 离线 → `send_wechat_delivery` 返回 False，且 exec 只发生一次（发送命令只提交一次，由投递层记 unknown）；`test_submit_offline_before_any_job_id_is_retried_and_then_succeeds`：首次 exec 离线（无 job_id、可证明未提交）→ 重试 exec 成功 → True。**v3 新增（真实 `DesktopNodeHub` + `DesktopService`）**：`test_node_disconnect_after_exec_received_is_not_resubmitted`：节点收到 `send_sequence` exec 后、返回 `job_id` 前断线 → `run_remote_command` 得到 `desktop_outcome_unknown`、`send_wechat_delivery` 返回 False、重连后 exec payload 仍只有 1 条（不重发），桌面动作记录为 `failed/desktop_outcome_unknown`，最终由投递层记 `unknown`；`test_offline_before_send_is_retried_and_recovers_with_real_hub`：未注册节点（选节点阶段离线、未调用 `channel.send`）→ 重试并在节点出现后成功发送 1 次 → True |

### 4.3 A3 覆盖

| 验收点 | 用例（核心断言） |
| --- | --- |
| 持续生成负载下投递仍推进 | `A3DatabaseDeliveryLoopTests.test_pending_app_delivery_advances_through_real_loop_while_generation_blocked`：真实隔离 PostgreSQL，真实 `run_chat_delivery_loop` + `ProcessPendingChatDeliveries`，生成循环被阻塞；真实 `complete_turn` 产生的 APP pending 在生成循环未完成时被推进到 `submitted`（`attempt_count=1`、`delivered_at=NULL`），生成 Task 仍未完成。`A3DeliveryLoopIsolationTests.test_delivery_loop_advances_while_generation_loop_is_blocked` 与 `test_delivery_loop_advances_while_generation_blocks_in_sync_repository`：生成分别阻塞在 `await` 与同步仓储调用（线程池中阻塞在 Event，5s）时投递仍推进，后者断言 3 条投递在 1s 内 submitted（修复前事件循环被阻塞约 5s，必失败） |
| 生成失败不影响投递 | `A3DeliveryLoopIsolationTests.test_delivery_loop_advances_while_generation_loop_raises`：生成循环每轮抛 `RuntimeError`，投递照常推进（≥3 次） |
| 回收独立于渠道调用 | `test_reaper_loop_runs_independently_when_channel_call_hangs_and_fails`：投递渠道调用悬挂、reaper 调用本身抛错时，独立 `run_chat_delivery_reaper_loop` 仍持续被调度（≥3 次），投递 Task 未退出 |
| 慢渠道不拖住其它投递 | `test_delivery_loop_advances_other_deliveries_while_one_channel_call_hangs`：`max_concurrency=2`，一条渠道调用挂起时另一条仍完成 submitted；挂起那条只被 claim 一次、未被重复领取 |
| 并发限制与租约 | `test_single_worker_loop_consumes_each_delivery_once_with_lease`：单 worker、4 条投递，断言每条被领取一次（claimed_ids 为全部 4 条）、每次 claim 的租约为 7s、4 条全部 submitted、渠道 `max_active==1`；`test_delivery_and_reaper_use_cases_use_their_own_limits` 与 `test_chat_blocking_runner_is_shared_between_generation_and_delivery`：投递/回收使用各自 lease、retry、batch 配置，共享线程池为单例且 `max_workers==chat_db_max_workers` |
| 生成期 owner_check 阻塞不拖住投递/回收（v3） | `test_delivery_and_reaper_advance_while_generation_owner_check_blocks`：真实 `ProcessPendingChatTurns` 通过 `_owner_check` 调用仓储 `turn_run_owner_state`（同步阻塞在 Event 上），同时运行真实 `run_chat_turn_loop`、`run_chat_delivery_loop`、`run_chat_delivery_reaper_loop`；在 owner_check 未释放时投递 2 条全部 submitted、回收执行 ≥2 次、三个任务均存活 |
| 共享池满载时回收仍推进（v3） | `test_reaper_loop_advances_when_shared_chat_pool_is_saturated`：用全部 `shared.max_workers`（=4）个线程占满共享池并让一个任务在共享池排队未启动，真实 `run_chat_delivery_reaper_loop` 仍完成 ≥2 次回收扫描；`A3ContainerWiringTests.test_reaper_uses_dedicated_single_thread_runner`：`get_chat_reaper_blocking_runner()` 是独立的 `ThreadPoolBlockingRunner`（`max_workers==1`）且与共享 runner 不是同一实例 |
| agent 运行期异步归属检查（v3） | `test_agent_feature.py::test_async_owner_check_stops_loop_before_next_tool`：async `owner_check` 运行期返回失效原因 → 运行 CANCELLED，后续工具调用数为 0；`test_async_owner_check_exception_aborts_before_any_model_call`：async `owner_check` 抛异常 → 启动中止 `startup_aborted_owner_check_failed`，未调用模型，运行记录落 failed |
| 归属查询挂起后返回旧“仍有效”不执行工具（v4） | `test_agent_feature.py::AgentRunLifecycleTests.test_stale_owner_check_result_cannot_execute_tool_after_clear_context`：模型返回工具调用后 async `owner_check` 挂起，期间 `repository.cancel(run_id, "conversation_cleared")` 完成清空取消，随后 `owner_check` 返回挂起前读取的旧 `None`；断言 Run 为 CANCELLED、模型只调用 1 次、`repository.tool_calls == []`（工具未执行）。`test_async_owner_check_valid_keeps_normal_execution`：async 归属检查挂起后仍有效 → 正常 COMPLETED |
| 提醒创建归属查询挂起 / 写入边界（v4） | `test_chat_feature.py::ChatReplyLifecycleTests.test_reminder_stale_async_owner_check_skips_schedule`：归属查询挂起期间清空会话，旧 `None` 返回后 `prepare` 抛 `RuntimeError("reminder owner lost: ...")` 且 0 个提醒被创建。`test_reminder_async_owner_check_valid_creates_schedule_with_claim_guard`：有效 async 归属检查 → 创建 1 个提醒并传 `claim_turn_id=T001 / claim_run_id=R001 / claim_lease_generation=2`。`test_reminder_write_boundary_owner_loss_is_not_swallowed`：写入边界抛 `ScheduleOwnerLostError("owner_lease_expired")` 时不被 `(ValueError, RuntimeError)` 吞掉，向调用方抛 `RuntimeError("reminder owner lost: owner_lease_expired")` |
| 提醒写入与 Turn 行同锁复核 / 失败零写入（v4，隔离 PostgreSQL） | `test_a2_a3_delivery.py::ReminderWriteBoundaryTests`（3 例）：`test_valid_claim_creates_schedule_and_pending_job`：有效领取（running、代次 2、绑定 run、租约未过期）创建 `chat_schedules` 1 行 + `proactive_chat_jobs` 1 行；`test_claim_guard_rejects_cancelled_turn_and_creates_nothing`：Turn `cancelled` 抛 `ScheduleOwnerLostError` 且两表均 0 行；`test_claim_guard_rejects_stale_generation_expired_lease_and_reassigned_run`：`lease_generation` 过期、租约过期、绑定 `agent_run_id` 被换、Turn 不存在均抛 `ScheduleOwnerLostError`，且两表始终 0 行写入 |
| 提醒等锁跨过数据库到期点零写入（v5，隔离 PostgreSQL） | `ReminderWriteBoundaryTests.test_lease_expiring_while_waiting_for_row_lock_creates_nothing`：另一事务 `SELECT ... FOR UPDATE` 只锁住 Turn 行、不改行；worker 线程调用带 claim guard 的 `create_schedule` 并阻塞在该行锁上；持锁事务一直等到数据库 `lease_expires_at <= clock_timestamp()`（期间 worker 始终等锁，确认 `pg_stat_activity` 存在 Lock 等待），再提交释放；worker 返回 `ScheduleOwnerLostError("owner_lease_expired")`，`chat_schedules` 与 `proactive_chat_jobs` 均为 0 行。对照验证：把 `_require_turn_claim` 替身为旧版“合并 SELECT 计算 `lease_valid` + FOR UPDATE”后，同用例失败（捕获到 `error is None`，即旧代码成功写入），证明回归用例能捕获旧缺陷 |
| 提醒写入等锁期间投递与 Reaper 推进 / 有效租约恰好一条（v5，隔离 PostgreSQL） | `ReminderWriteBoundaryTests.test_delivery_and_reaper_advance_while_reminder_write_waits_for_row_lock`：真实 `GenerateChatReply.prepare` 通过真实 `PostgresProactiveChatRepository` 在 Turn 行锁上等锁（真实共享线程池执行提醒写入）期间，真实 `run_chat_delivery_loop` 将 2 条投递回写为 `submitted`（`dlv_0`、`dlv_1`，渠道调用 2 次），真实 `run_chat_delivery_reaper_loop` 完成 ≥2 次回收扫描，`prepare_task` 始终未完成；释放行锁后 `prepare` 成功返回（含“已经帮你设置好了”、`run_id` 一致），`chat_schedules` 1 行、`proactive_chat_jobs` 1 行。`A3ContainerWiringTests.test_chat_blocking_runner_is_shared_between_generation_and_delivery` 增加断言 `GenerateChatReply._offload is runner` |
| 未登记渠道不发调用 | `A3ContainerWiringTests.test_unregistered_channel_is_not_called`：返回 RETRY |

### 4.4 运行结果（2026-12-14）

- 环境：`ECHO_A1_TEST_DATABASE_URL=postgresql://echo:<本地测试密码>@127.0.0.1:55433/echo_a1_test`（本地隔离容器 `echo-a1-pg`，非生产）。
- 专项（**v3 最终代码状态**，带 `ECHO_A1_TEST_DATABASE_URL`）：`pytest tests/test_a2_a3_delivery.py tests/test_async_chat_feature.py tests/test_wechat_delivery.py tests/test_agent_feature.py -q` → **`170 passed, 2 warnings in 40.71s`**（`test_a2_a3_delivery.py` 30 例 + `test_async_chat_feature.py` 42 例 + `test_wechat_delivery.py` 19 例 + `test_agent_feature.py` 79 例；含隔离 PostgreSQL 的 A2/A3 集成用例，0 failed、0 skipped）。
- v2 阶段历史记录（`d366079`）：`pytest tests/test_a2_a3_delivery.py tests/test_async_chat_feature.py -q` → 69 passed；`pytest tests/test_wechat_delivery.py -q` → 17 passed；Codex 独立验证为 108 项通过、22 个子测试通过、15 项跳过（其环境只读，隔离库用例未运行）。
- A2/A3 直接相关的 A1 回归（隔离数据库集成测试）在 v1 与 v2 均通过（v2 全量测试中包含且无失败）：`tests/test_a1_chat_fencing.py`、`tests/test_a1_schema_startup.py`、`tests/test_a1_migration.py`、`tests/test_a1_proactive_fencing.py`、`tests/test_a1_proactive_worker_integration.py`、`tests/test_postgres_schema.py`。
- **全量后端测试**（**v3 最终代码状态**，带 `ECHO_A1_TEST_DATABASE_URL` 跑 `pytest Echo-backend/tests -q`，耗时 268.81s）：**`898 passed, 43 skipped, 27 warnings`，0 failed**（v2 历史：`891 passed, 43 skipped`）。
  - 43 项跳过：35 项为 `ECHO_A4_TEST_DATABASE_URL not set`（A4 既有数据库集成/并发测试；本次未配置该变量，也未重审 A4），8 项为 `tests/test_speaker_lab.py` 的 `isolated lab DB only`（需 `ECHO_LAB_DB_TEST=1` 的隔离实验室数据库，本次未开启）。本次未删除、弱化或新增任何 skip。
- **v4 最终代码状态（带 `ECHO_A1_TEST_DATABASE_URL`）**：
  - 相关回归（8 个文件：`test_agent_feature.py`、`test_chat_feature.py`、`test_a2_a3_delivery.py`、`test_proactive_chat_feature.py`、`test_proactive_chat_repository.py`、`test_proactive_planner.py`、`test_a1_proactive_fencing.py`、`test_a1_proactive_worker_integration.py`）：**`224 passed, 1 warning in 103.11s`**，0 failed。
  - **全量后端测试**（Echo-backend 目录下 `pytest tests -q`，耗时 227.15s）：**`906 passed, 43 skipped, 2 warnings, 211 subtests passed`**，0 failed；43 项跳过原因同上（35 项 A4 DB 环境变量 + 8 项 speaker_lab 实验室库）。
- **v5 最终代码状态（带 `ECHO_A1_TEST_DATABASE_URL`）**：
  - 回归（`test_a2_a3_delivery.py` 35 例 + `test_chat_feature.py` 44 例 + `test_agent_feature.py` 81 例）：**`160 passed, 2 warnings in 59.50s`**，0 failed。
  - 新回归用例定向（`-k "ReminderWriteBoundaryTests or shared_between_generation"`）：**`6 passed, 29 deselected, 2 warnings in 18.81s`**；旧代码对照：将 `_require_turn_claim` 临时替身为旧版“合并 SELECT 计算 `lease_valid` + FOR UPDATE”后运行同用例 → **`FAILED (failures=1)`**（`AssertionError: None is not an instance of <class '...ScheduleOwnerLostError'>`，旧代码写入成功），证明新用例能捕获旧缺陷。
  - **全量后端测试**（Echo-backend 目录下 `pytest tests -q -rs`，耗时 308.76s）：**`908 passed, 43 skipped, 27 warnings`，0 failed**；43 项跳过原因同上（35 项 A4 DB 环境变量 + 8 项 speaker_lab 实验室库）。
- `python -B scripts/check_architecture.py` → `Architecture check passed`。
- 客户端（Flutter/Harmony）未改，未执行客户端检查；未做真实微信桥/真实 APP 设备验收（见 §4.5）。

### 4.5 未覆盖 / 未验证（如实声明）

- 未连接真实微信桥、真实客户端 SSE 订阅做端到端设备验收（本次只做单元/应用层/隔离数据库集成测试）；微信桥重试边界：v2 用 fake `RemoteCommandService` 走真实 `send_wechat_delivery`/`run_remote_command` 代码链，v3 另用真实 `DesktopNodeHub` + `DesktopService` + 测试 channel 覆盖“发送后回执前断线”与“发送前离线恢复”，未向真实微信发送消息。
- 未做长稳压测、多进程/多实例并发压测（投递并发上界由 `chat_delivery_max_concurrency` worker 数与共享线程池 `chat_db_max_workers` 限制保证，已由 fake 观测 `max_active==1`、真实库推进测试与并发挂起测试佐证）。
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
| F8 | 连接池并发预算 | 当前无连接池；若后续引入共享连接池，需要为生成、投递 worker、reaper 分配并发预算并做压测验证。 | P3 |
| F9 | Agent 运行时自身同步仓储调用 | `AgentTurnRuntime._read_state`（`get_run_state`）、`ModelToolLoop` 的 `touch_heartbeat` / `record_tool_call` 等仍是 A4 既有同步调用，运行在事件循环上；极端慢 DB 下仍可能短暂阻塞事件循环。本次按“不重新修改已验收 A4”的边界未改动，建议后续统一移到受限线程池。 | P2 |

---

## 6. 交付与边界确认

- 交付：A2 实现、A3 实现、CHECK 扩展迁移逻辑、自动化测试、本报告、路线图进度更新。
- 未改：A4 既有契约语义与测试断言、A1 已验收的 fencing 实现与迁移步骤（仅 `init_db` 末尾追加 A2 的幂等 CHECK 扩展调用；A1 相关测试全部通过）。为 B3 仅在 `agent_runtime.py` / `model_loop.py` 对 `owner_check` 与取消探针做了最小 awaitable 兼容（同步回调行为不变，A4 相关测试全部通过）。
- Git：v1 送审提交 `8a014af7e85a24ff57caa42da366228aa6a4093c`；v2 修复提交 `d366079e6108c32db211cbfc324054c7a88a76c3`；v3 修复提交 `fc2d093`（Codex 第三轮定点复审 BLOCK）；v4 修复提交 `0b29a5392196e0a7b853739516bfa1445c3b5def`（Codex 第四轮定点复审 BLOCK：提醒写入两处问题）；v5 修复基于 `0b29a53` 在 `feat/gateway-v1-conversation-channel` 分支新建独立 Commit（本报告随该提交），**等待 Codex 定点复审**；PASS 前不 Push；未合并 main、未强制 Push、未部署生产数据库迁移。

---

## 7. Codex BLOCK 修订记录（v2 / v3 / v4 / v5）

### 7.1 v2（针对 `8a014af`）

背景：Codex 对送审提交 `8a014af` 的独立审查结论为 **BLOCK**（3 个 Blocker），只做定点修复，未扩大范围。

| Blocker | 问题 | 修复 | 验证 |
| --- | --- | --- | --- |
| B1 微信桥重试越权 | exec 已返回 `job_id`、`job_result` 离线后，`_run_remote_command` 仍重试提交第二次 send_sequence | `features/desktop/application/wechat_events.py`：只有 `result.job_id is None` 且 `status == "desktop_offline"`（可证明提交前未送达节点）才重试；已有 `job_id` 的离线/超时/结果不明直接返回失败，不重发命令；投递层按保守语义记 `unknown` | `test_wechat_delivery.py::WechatBridgeRetrySafetyTests` 2 例（exec 只一次 / 提交前离线可重试成功） |
| B2 APP 零订阅仍记 submitted | `ChatEventBroker.publish` 零订阅者时静默返回，投递仍标 `submitted` | `features/chat/infrastructure/events.py`：`publish` 在锁内判断至少写入一个订阅队列，返回 `bool`；`deliver_replies.py` 仅在 `accepted is True` 时 `mark_delivery_submitted`，否则 `mark_delivery_retry(..., "app_sse_no_subscribers")`；APP 重连靠历史补拉 | `test_a2_a3_delivery.py` 的 `test_app_delivery_without_receiving_subscriber_is_not_submitted_and_retries`、`ChatEventBrokerDeliveryReceiptTests` 2 例；`test_async_chat_feature.py` 的 `test_app_sse_without_receiving_subscriber_schedules_retry` |
| B3 同步 DB 阻塞事件循环 / 回收依赖投递 | 生成同步仓储等待期间投递轮询为 0；渠道调用悬挂跨多个回收周期时 reaper 未运行 | 新增 `application/blocking.py`（`run_in_thread`）与 `infrastructure/blocking.py`（`ThreadPoolBlockingRunner`，`chat_db_max_workers` 默认 4）；`process_turns.py`、`deliver_replies.py`、`reap_deliveries.py`、`container.py`、`public.py` 将同步仓储调用移到共享线程池；`main.py` 拆为独立 `run_chat_delivery_reaper_loop` 与 `run_chat_delivery_loop`（`chat_delivery_max_concurrency` 个 worker，默认 3） | `test_delivery_loop_advances_while_generation_blocks_in_sync_repository`、`test_delivery_loop_advances_other_deliveries_while_one_channel_call_hangs`、`test_reaper_loop_runs_independently_when_channel_call_hangs_and_fails`、`test_chat_blocking_runner_is_shared_between_generation_and_delivery` |

同时按 FOLLOW-UP 建议更新了 A3 串行消费测试：`test_single_worker_loop_consumes_each_delivery_once_with_lease` 不再断言空轮询次数，改为断言四条投递各被领取一次、全部 submitted、最大渠道并发 1、每次领取租约为 7s。

新增配置：`CHAT_DELIVERY_MAX_CONCURRENCY`（默认 3，1–16）、`CHAT_DB_MAX_WORKERS`（默认 4，1–16）。

### 7.2 v3（针对 `d366079`）

背景：Codex 对 `d366079` 的定点复审结论为 **BLOCK**：B2 已关闭（零订阅者不再误记 `submitted`）；B1、B3 各有一个可复现的剩余 P1。v3 只修这两项，不扩大范围、不改 A1/A4。

| 上轮阻断项 | 剩余问题（Codex 复验） | v3 修复 | 验证 |
| --- | --- | --- | --- |
| B1 微信重复提交 | 已收到 `job_id` 后失联已修复；但命令已发送、节点在返回 `job_id` 前断线时，Hub 也抛 `DesktopOfflineError`，`_run_remote_command` 仍重试并换了命令 ID 再次提交 `send_sequence`。报告 §7 将“没有 `job_id`”视为未提交证据不充分 | `node_hub.py` 的 `unregister()` 对已注册 pending 的 future 改设 `DesktopOutcomeUnknownError`（新异常，code `desktop_outcome_unknown`）；`DesktopService` 记录 `failed/desktop_outcome_unknown` 并上抛，`run_remote_command` 返回该 status；`_run_remote_command` 只对 `status == "desktop_offline" and job_id is None`（`_select` 阶段离线，可确认尚未调用 `channel.send()`）重试；发送后回执丢失直接返回失败，投递层记 `unknown` | `test_wechat_delivery.py::WechatBridgeRetrySafetyTests.test_node_disconnect_after_exec_received_is_not_resubmitted`（真实 Hub+Service：exec 收到后断线，重连后 exec 仍只有 1 条、桌面记录 `desktop_outcome_unknown`）；`test_offline_before_send_is_retried_and_recovers_with_real_hub`（发送前离线重试恢复，成功发送 1 次）；原有 2 例仍通过 |
| B3 生成期归属查询阻塞事件循环 / 共享池满载时回收无法开始 | 领取查询已移出事件循环，但生成过程中同步 `owner_check` 回调（生产 Agent 同步调用）仍同时阻塞投递与回收；默认 4 线程全部占用时独立 Reaper 也无法开始扫描 | `process_turns.py` 的 `owner_check` 改为 async 闭包，内部 `await self._offload(repository.turn_run_owner_state(...))`；`generate_reply.py`（reminder 分支）、`agent_runtime.py`（`_owner_lost`/`_is_cancelled`）、`model_loop.py` 取消探针统一支持 awaitable 回调，每次检查与失败停止语义保留，同步回调兼容；`container.py` 为 reaper 新建独立单线程 runner（`get_chat_reaper_blocking_runner()`，与共享池不共享线程），`public.py` 提供 `run_chat_reaper_db_call`（移除已无消费者的 `run_chat_db_call`），`main.py` 的 `run_chat_delivery_reaper_loop` 使用专属池 | `test_a2_a3_delivery.py::A3DeliveryLoopIsolationTests.test_delivery_and_reaper_advance_while_generation_owner_check_blocks`（真实 Chat Worker，仓储 `turn_run_owner_state` 阻塞时投递 2 条 submitted、回收 ≥2 轮）；`test_reaper_loop_advances_when_shared_chat_pool_is_saturated`（共享池 4 线程全占 + 排队任务未启动时，真实 reaper loop 完成 ≥2 轮扫描）；`A3ContainerWiringTests.test_reaper_uses_dedicated_single_thread_runner`；`test_agent_feature.py` 的 2 个 async `owner_check` 用例 |

v3 无新增配置项（reaper 专属池固定 `max_workers=1`）。v3 回归结果：专项 170 passed（见 §4.4）；架构检查 `Architecture check passed`；全量结果见 §4.4。

### 7.3 v4（针对 `fc2d093`）

背景：Codex 对 `fc2d093` 的定点复审结论为 **BLOCK**：A2 投递主线与 APP SSE、微信桥边界已通过验证；剩余阻断为**归属校验的“先检查后写入”挂起窗口**（B3 归属保护不完整）。v4 只修这一类问题，不扩大范围、不改已通过的投递主线。

| 阻断点 | 问题（Codex 复验） | v4 修复 | 验证 |
| --- | --- | --- | --- |
| Agent 归属检查挂起后返回旧结果 | `AgentTurnRuntime._is_cancelled`/`_owner_lost` await 生产 `owner_check` 后直接返回 `None` 继续执行；若挂起期间 Run 已被 `clear_context` 取消，旧 Run 仍能在模型调用后执行工具。`ModelToolLoop` 的取消探针还是同步调用、不 await awaitable 结果 | `agent_runtime.py`：抽出 `_state_stop_reason()`；`_owner_lost` 遇到 awaitable 置 `owner_check_suspended=True` 并在 await 返回后，由 `_is_cancelled` 同步 `self._read_state(run_id)` 重新判定权威状态（Run 仍为 running 才返回 False），不再信任挂起期间的旧快照。`model_loop.py`：`run` 的 `_cancelled`、`_try_final_response`、`_complete_model` 的取消探针统一改为 async 并 `await`（同步回调结果直接使用），每个原有检查点均 await | `test_agent_feature.py`：`test_stale_owner_check_result_cannot_execute_tool_after_clear_context`（真实 `clear_context` 取消路径）、`test_async_owner_check_valid_keeps_normal_execution`（挂起后仍有效正常完成）；原有 79 例全通过 |
| 提醒创建的归属复核与写入之间仍有窗口 | 提醒分支只在 `create_schedule` 之前检查 `owner_check`；即使检查通过，挂起/延迟期间取消仍可能落库提醒与 Job；写入边界没有校验发起 Turn 的当前状态 | `postgres_repository.py::create_schedule` 新增可选 `claim_turn_id / claim_run_id / claim_lease_generation`，在同一事务内、任何 INSERT 之前对 `chat_turn_jobs` 发起 Turn 行 `SELECT ... FOR UPDATE` 并校验 `status='running'`、`lease_generation` 一致、`agent_run_id` 一致、`lease_expires_at` 有效；不满足抛 `ScheduleOwnerLostError` 回滚（零提醒、零 Job）。`generate_reply.py`：新增 `_reminder_owner_lost()`（首次异步归属检查返回有效后再确认一次，每次检查保留异常处理）；`prepare` 在 `chat_turn` 归属下把 `claim_turn_id=owner_ref、claim_run_id=run_id、claim_lease_generation=claim_attempt` 传给 `create_schedule`，捕获 `ScheduleOwnerLostError` 记日志并抛 `RuntimeError("reminder owner lost: ...")`，不再落入 Agent 分支 | `test_chat_feature.py`：`test_reminder_stale_async_owner_check_skips_schedule`、`test_reminder_async_owner_check_valid_creates_schedule_with_claim_guard`、`test_reminder_write_boundary_owner_loss_is_not_swallowed`；`test_a2_a3_delivery.py::ReminderWriteBoundaryTests` 3 例（隔离 PostgreSQL） |

v4 无新增配置项、无数据库表结构变更（仅查询同一 `chat_turn_jobs` 行并加行锁）。v4 回归结果：相关 8 文件 224 passed；全量 906 passed、43 skipped、0 failed；架构检查 `Architecture check passed`（见 §4.4）。

### 7.4 v5（针对 `0b29a53`）

背景：Codex 对 `0b29a53` 的定点复审结论为 **BLOCK**：Agent 取消竞态（await 归属检查返回后重读 Run 状态，取消后工具调用为零）与 A2 投递回归（微信桥重复提交保护、APP 零订阅者处理、投递调度可运行回归）均通过；提醒应用层也验证了取消后跳过创建、有效归属时携带 Turn/Run/代次。剩余阻断集中在 Chat 显式提醒写入的同一个等锁场景的两处问题。v5 只修这两处并补测试，不扩大范围、不改 A2 投递主线、不改 A1/A4 已验收实现。

| 阻断点 | 问题（Codex 复验） | v5 修复 | 验证 |
| --- | --- | --- | --- |
| A1 fencing：等锁期间租约到期，旧 Worker 仍可能写入提醒 | `_require_turn_claim()` 在 `SELECT ... FOR UPDATE` 的结果列计算 `lease_valid`。另一事务只锁住 Turn 行、不改动它时，查询可能在等待前算出 `true`，拿到锁后仍返回该值（Codex 替身游标探针显示实际仓储继续发起 1 次提醒 INSERT + 1 次 Job 写入） | `features/proactive_chat/infrastructure/postgres_repository.py::_require_turn_claim`：第一条 `SELECT status, lease_generation, agent_run_id FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE` 只负责拿行锁与读取状态/代次/绑定 Run；校验状态、代次、Run 后，再执行**独立语句** `SELECT (lease_expires_at IS NOT NULL AND lease_expires_at > clock_timestamp()) AS lease_valid FROM chat_turn_jobs WHERE turn_id = %s`（事务为 READ COMMITTED，每条语句使用新快照，且本事务已持行锁），复核失败或行缺失抛 `ScheduleOwnerLostError("owner_lease_expired")`，回滚事务零写入 | `test_a2_a3_delivery.py::ReminderWriteBoundaryTests.test_lease_expiring_while_waiting_for_row_lock_creates_nothing`：真实 PostgreSQL 中另一事务只 `SELECT ... FOR UPDATE` 持锁不改行，worker 线程阻塞在 `_require_turn_claim` 的等锁上；持锁直至数据库 `clock_timestamp()` 跨过 `lease_expires_at` 后释放；worker 抛 `ScheduleOwnerLostError("owner_lease_expired")`，两表计数 (0, 0)。旧代码对照（临时替身回合并 SELECT 版本）该用例失败：`AssertionError: None is not an instance of ScheduleOwnerLostError`（旧代码成功写入） |
| A3 调度隔离：提醒等锁阻塞投递与 Reaper | `GenerateChatReply.prepare()` 在事件循环里同步调用带行锁的 `create_schedule()`；Codex 探针让该调用等锁 250ms，期间同一事件循环独立任务一次也未推进 | `features/chat/application/generate_reply.py`：`GenerateChatReply.__init__` 新增 `offload: BlockingRunner | None = None`（默认 `run_in_thread`）；提醒分支把整个 `create_schedule(...)`（含行锁复核与两表写入）包进 `_create_schedule()`，通过 `await self._offload(_create_schedule)` 在既有共享受限线程池（`chat_db_max_workers`，默认 4）执行，保留 `ScheduleOwnerLostError` 先捕获转 `RuntimeError("reminder owner lost: ...")`；`features/chat/infrastructure/container.py::get_generate_chat_reply_use_case` 注入 `offload=get_chat_blocking_runner()` | `ReminderWriteBoundaryTests.test_delivery_and_reaper_advance_while_reminder_write_waits_for_row_lock`：真实 `GenerateChatReply.prepare` 用真实仓储在真实 Turn 行锁上等锁期间，真实 `run_chat_delivery_loop` 将 2 条投递回写为 `submitted`，真实 `run_chat_delivery_reaper_loop` 完成 ≥2 次回收扫描，`prepare_task` 仍未完成；释放后 `prepare` 成功返回，两表各 1 行。`A3ContainerWiringTests.test_chat_blocking_runner_is_shared_between_generation_and_delivery` 断言 `GenerateChatReply._offload is runner` |

第三条复验（**有效租约下恰好写入一条提醒和一个 Job**）：由 v4 `test_valid_claim_creates_schedule_and_pending_job` 与 v5 `test_delivery_and_reaper_advance_while_reminder_write_waits_for_row_lock` 在释放行锁后断言 `_counts() == (1, 1)`、`prepare` 返回成功覆盖。

v5 无新增配置项、无表结构变更、无新增 Follow-up（与 Codex 复验结论一致；既有 F1–F9 继续按 §5 跟踪）。v5 回归结果：相关回归 160 passed；全量 908 passed、43 skipped、0 failed；架构检查 `Architecture check passed`（见 §4.4）。
