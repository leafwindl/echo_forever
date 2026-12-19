# Echo 后端架构演进路线图 v2.1.3

日期：2026-12-13
性质：与《规范 v2.1.3》《ADR v2.1.3》配套。架构文档最终版候选。
**本路线图尚未批准。批准前 v1.0 规范继续生效。**

**v2.1.3 定点修订（只改六处）**：A1 迁移改为"先快照、再回填、后收敛"（P0）；迁移幂等改用行级版本+迁移版本表（P0）；A1 验收补快照与幂等测试；阶段 C 验收补 Operation 状态写入 fencing；`attempt_count` 历史语义统一为 0 + `attempt_count_known`；表/字段数量同步（3 表 7 字段）。

原则：

1. 先修正确性与安全，再改架构，最后加能力。**安全门槛不得为了尽快进入 Task 层而跳过。**
2. 每个任务必须有可执行的验收标准；没有验收不开工。
3. **涉及数据库迁移的任务，必须先备份、在隔离环境演练、通过双 worker/崩溃/僵尸写入测试，才允许上生产。**
4. **不允许"先改数据库再想办法处理历史数据"。**
5. **迁移必须先保存原始状态，再改变状态**——顺序颠倒会丢失 running/sending 信息。
6. 每阶段结束更新《规范 v2.1.3》的状态标注与本文进度。

**与 v2.1 路线图的关键差异（v2.1.1 定点修订）**：修正阶段门槛矛盾——v2.1 一边写"S3/S4 阻断 C"，一边写"阶段 A 全部完成才能进 B/C"，导致 S1/S2/A9 也阻塞 C。v2.1.1 把"阶段"与"安全门槛"解耦，明确哪些任务阻断哪个阶段。

---

## 零、总览

### 0.1 阶段前置（v2.1.1 修正）

| 阶段 | 名称 | 前置条件 | 改 DB | 影响客户端 | 风险 |
| --- | --- | --- | --- | --- | --- |
| A | 可靠性 + 正确性 + 安全门槛 | 无 | 是（加列/加表） | 轻微 | 中高 |
| B | 契约与边界收敛 | **A-1 + A-2 完成** | 否 | 否 | 中高 |
| C | Task 第一版（仅用户创建） | **B7 完成 + S3 + S4 通过** | 是（两张新表） | 是 | 高 |
| D | Autonomy 重构 + 自主任务入口 | **C 完成 + S1 + S2 + A5 + A9 通过** | 是 | 是 | 高 |
| E | Gateway 统一与多模态 | A-1 + A-2 + B4 | 是 | 是 | 高 |
| F | Capability 与 Observation | D、E | 是 | 否 | 中 |
| G | 远期预留 | 全部 | 未定 | 未定 | — |

### 0.2 关键区分：阶段完成 ≠ 全部安全门槛完成

| 概念 | 含义 |
| --- | --- |
| **进入 B** | 只需要可靠性与正确性（A-1、A-2）完成；**不要求** S1/S2/A9 |
| **进入 C** | 需要 B7 + S3 + S4；**不要求** S1/S2/A9 |
| **进入 D** | 需要 C 完成 + S1 + S2 + A5 + A9 |

**为什么这样分**：Task 第一版只允许用户主动创建（`origin='user'`），其 Step 执行的是 chat 工具面已允许的能力；因此与"自主任务授权（S1/S2）"无直接关系。但 Step 会执行工具，所以**文件边界（S3）与不可信内容（S4）必须先修**——否则等于给长任务开了更大的执行面。

**不降低安全要求**：S1/S2 仍然是 D 的硬门槛；在 D 之前，`origin='autonomy'` 不得开放。

### 0.3 依赖图

```text
A-1 可靠性 ──┬─> B ──> C（Task 第一版）──> D（自主任务）──> F
A-2 正确性 ──┘         ↑
                       │ B7
A-3 安全 ──> S3、S4 ───┘（进 C 的门槛）
         └─> S1、S2、A9 ──> 进 D 的门槛

E（Gateway）依赖 A-1、A-2、B4；E 可与 C 并行，不阻塞 D 之前的路径。
```

**硬规则**：

1. A-1 未完成 → B/C/D 都不开工。
2. B7 未完成 → C 不开工。
3. S3、S4 未通过 → C 的 Step 工具执行不开工。
4. S1、S2、A5、A9 未通过 → `origin='autonomy'` 不开工。
5. **不得为进入 C 而跳过 S3/S4；也不得为进入 D 而跳过 S1/S2。**

---

## 一、阶段 A：可靠性 + 正确性 + 安全门槛

### A-1 可靠性地基（P0，必须先做）

| # | 任务 | 优先级 | 前置 | 可并行 |
| --- | --- | --- | --- | --- |
| A4 | Run 状态机（**不含租约**） | **P0** | 无 | 否，最先 |
| A1 | Fencing 独立代次与三字段分离 | **P0** | A4 | 否，紧随 A4（同一人） |
| A2 | `sending` 超时回收 + `unknown` 分流 | **P0** | A1 | 与 A3 并行 |
| A3 | 投递独立调度（消除饥饿） | **P0** | A1 | 与 A2 并行 |

#### A4：Run 状态机（不含租约）

- **目标**：让一次 Agent Run 有可验证的生命周期，且不引入第二套租约。
- **涉及**：`agent_runs`、`model_loop`、`agent_runtime`、`agent/infrastructure/postgres_repository.py`、`main.py`。
- **交付**：
  1. `agent_runs` 增加 `heartbeat_at`、`cancel_reason`、`budget_json`、`owner_ref`；
     **不加 `lease_expires_at` / `lease_generation`**（规范 §1.4 R1；租约归所属队列表）；
  2. `status` 加 CHECK（`pending/running/completed/failed/cancelled/timed_out/blocked`）；
  3. 统一"完成态"与 `error_code` 的口径（当前三处不一致）；
  4. 启动时把超期 `running` 收敛为 `failed`，**通过查所属队列状态判定**，不靠自身租约；
  5. `AgentRunStatus` 枚举扩展。
- **验收**：
  - 崩溃后重启，`agent_runs` 不再永久 `running`，且收敛依据是所属队列行的状态；
  - `completed=True` 时 `error_code` 必须为空；反之 `failed`；
  - 同一 run 的 `complete` 与 `fail` 不能同时成功；
  - 新增单测覆盖状态迁移与收敛。
- **数据库迁移**：`ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS ...`（向后兼容，无删改）。
- **客户端**：无。
- **回滚**：代码回滚即可；新列保留不影响旧代码。
- **风险**：状态口径统一会改变历史统计；先做只读统计，再改写入。

#### A1：Fencing 独立代次与三字段分离

- **目标**：僵尸 worker 不能改写新 owner 的状态；崩溃恢复与业务重试预算分离。
- **背景**：v2.0 的 `attempt_count` 方案已否决（ADR-029）。
- **涉及**：`chat_turn_jobs`、`proactive_chat_jobs`、`outbound_deliveries`（`agent_tasks` 未来）；对应仓储的 claim 与状态回写函数。
  **`agent_runs` 不在本任务范围内**——它不拥有租约。
- **交付**：
  1. 三张 claim 表增加 7 个字段：`lease_generation`、`recovery_count`、`max_recoveries`、`legacy_status`、`legacy_claim_count`、`counter_migration_version`、`attempt_count_known`；
  2. `claim_*` 只 `lease_generation + 1`，**不再** `attempt_count + 1`；
  3. 租约过期回收：`recovery_count + 1`；`recovery_count >= max_recoveries` 时置 `failed`（`error_code='recovery_exhausted'`）；
  4. 业务失败/成功结束时 `attempt_count + 1`，同时 `attempt_count_known = TRUE`；
  5. 领取条件改为 `attempt_count < max_attempts AND recovery_count < max_recoveries`；
  6. 所有状态回写 `AND lease_generation = %s`；`rowcount=0` 视为"已非 owner"，记录日志并退出，不重试。
- **验收**：
  - 双 worker 模拟：旧 owner 的 `complete`/`fail`/`reschedule` 全部返回 `rowcount=0`；
  - 新 owner 不受影响；
  - 崩溃一次后 `recovery_count=1`、`attempt_count` **未变**（测试断言）；
  - 业务失败一次后 `attempt_count=1`、`recovery_count` 未变；
  - 投递状态回写同样受保护；
  - **僵尸 worker 写入测试**：旧 owner 在所有状态回写点都失败；
  - **迁移验收（v2.1.3 新增）**：
    - 快照完整性：迁移后 `legacy_status` 与迁移前的 `status` 逐行一致（有校验查询）；
    - 回填正确性：原本 `running`/`sending` 的行 `recovery_count=1`；原本 `queued` 的行为 0；
    - 幂等：迁移脚本连续执行两次，第二次零行变更；
    - **断点续跑（三种中断都要测）**：快照阶段中断、回填阶段中断、收敛阶段中断后重跑，均能从 `counter_migration_version` 继续且不重复处理；
    - **完成标记时机**：中断后重跑不得因 `schema_migrations` 已存在而跳过；确认标记只在全部 version=3 且校验通过后写入；
    - **CHECK 冲突验证**：在旧 CHECK 下执行 `sending→unknown` 会失败（证明顺序修正必要）；扩展后成功；
    - 历史语义：所有历史行 `attempt_count=0` 且 `attempt_count_known=FALSE`；历史领取次数在 `legacy_claim_count`。
- **数据库迁移（v2.1.3 重写，必须严格按序）**：

```text
1. 停写并排空：停止所有 claim 型 worker，等待在途执行结束或超时
2. 备份：pg_dump 三张表
3. 加列：7 个新字段（带默认值）
4. 扩展 outbound_deliveries 状态 CHECK：允许 'unknown'
     （必须先于第 7 步；否则 sending->unknown 被约束拒绝）
5. 快照（先保存原始状态，不改变 status）：
     legacy_status = status
     legacy_claim_count = attempt_count
     counter_migration_version = 1
   WHERE counter_migration_version = 0
6. 回填（基于 legacy_status，不依赖当前 status）：
     lease_generation = legacy_claim_count
     recovery_count = 1 if legacy_status in ('running','sending') else 0
     attempt_count = 0
     attempt_count_known = FALSE
     counter_migration_version = 2
   WHERE counter_migration_version = 1
7. 收敛状态（回填之后才允许改状态）：
     running -> queued；sending -> unknown
     counter_migration_version = 3
8. 校验：行数一致；无 NULL；无 counter_migration_version < 3 的残留；
        活跃态无 legacy_claim_count > 0 AND attempt_count > 0
9. 写完成标记：三张表全部 version=3 且校验通过后，才写 schema_migrations
10. 部署新代码
11. 启动 worker
12. 验证：双 worker 竞争、崩溃恢复、僵尸写入、回滚演练
```

- **迁移硬约束**：
  1. **第 1 步必须彻底**：旧代码不认识 `lease_generation`，混跑期间 fencing 不生效；
  2. **第 4 步必须在第 7 步之前**：CHECK 未扩展时 `sending→unknown` 必然失败（A1 与 A2 的状态约束冲突）；
  3. **第 5 步必须在第 7 步之前**：先保存原始状态，再改变状态；顺序颠倒会丢失 running/sending 信息；
  4. **第 6 步必须基于 `legacy_status`**，不能基于当前 `status`；
  5. **幂等不能靠业务计数器 0 判断**：用 `schema_migrations` 记录脚本版本 + 行级 `counter_migration_version`；
  6. **完成标记只能在全部表 version=3 且校验通过后写**：开始只检查不登记，否则中途崩溃会跳过断点续跑；
  7. 不允许"先改数据库再处理历史数据"；
  8. 迁移报告必须列出：各状态行数、`running→queued` 与 `sending→unknown` 数量、快照与回填的行数校验结果。
- **A2 范围调整（v2.1.3）**：因 `unknown` 的 CHECK 已并入 A1，A2 只负责 `submitted` 状态、reaper 与 unknown 分流逻辑、完整投递状态机；**A2 不再重复加 `unknown`**。
- **回滚（含数据回滚）**：

| 阶段 | 回滚方式 |
| --- | --- |
| 只加列、未快照 | 回滚代码即可 |
| 已快照、未回填 | 快照列保留原始值，回滚代码即可 |
| 已回填、新代码未启动 | 用快照恢复：`attempt_count = legacy_claim_count`（活跃态）、清空新字段、`counter_migration_version=0`，再回滚代码 |
| 新代码已运行 | **不允许盲回滚**：必须先导出状态、按新语义换算，或前滚修复 |

- **客户端**：无。
- **风险**：
  - 加列与新代码之间若旧代码仍在跑，fencing 不生效；必须同一发布窗口完成；
  - **阶段顺序颠倒会丢失原始状态**（v2.1.2 的教训）；
  - `attempt_count` 语义变更需要迁移说明，否则旧数据被误读；
  - `recovery_count=0` 只是下限（历史崩溃次数未知），不能当成真实值。

#### A2：`sending` 超时回收与 `unknown`

- **目标**：进程在投递中崩溃后，不永久卡死，也不盲目重发。
- **涉及**：`outbound_deliveries`、`ProcessPendingChatTurns._deliver_once`。
- **交付**：
  1. reaper：扫描 `status='sending'` 且租约过期；
  2. 有回执 → `delivered`；无回执且平台无幂等 → `unknown`；平台支持幂等 → `retry`；
  3. `unknown` 保留，不自动重发；提供可观测报表（滞留数量与时长）；
  4. 状态 CHECK 扩展含 `submitted`（`unknown` 已在 A1 提前加入，本任务不重复加）；
  5. 完整投递状态机（7 态）与 `submitted` 语义（APP SSE 写入成功 = submitted）。
- **验收**：
  - 进程在 `sending` 中杀死后重启，记录不永久卡死；
  - `unknown` 不被自动重发（测试）；
  - 有幂等能力的渠道可安全重试（用 fake 模拟）；
  - 回执确认后 `delivered`；
  - APP SSE 写入成功后状态为 `submitted`，不是 `delivered`。
- **数据库迁移**：状态 CHECK 扩展含 `submitted`（`unknown` 已在 A1）；先清数据再加约束，顺序不可调换。
- **客户端**：无（除非 APP 渠道也纳入）。
- **回滚**：reaper 可关闭（代码回滚）；已置 `unknown` 的记录需人工核查。
- **风险**：`unknown` 无核查入口会变黑洞；必须同时交付报表。

#### A3：投递独立调度

- **目标**：队列繁忙时微信回复不被无限延后。
- **涉及**：`process_turns.py`、`main.py`。
- **交付**：独立投递循环，与生成循环解耦；各自租约、各自退避。
- **验收**：构造持续生成负载，投递仍在可接受延迟内完成；生成失败不影响投递。
- **数据库迁移**：无。
- **客户端**：无。
- **回滚**：代码回滚（恢复单循环）。
- **风险**：两个循环共享连接池，需限流。

#### A2/A3 实施进度（2026-12-14）

- **A4**：已通过 Codex 独立审查（既有状态，本次未改动）。
- **A1**：已通过 Codex 独立审查并由 DeepSeek Push（既有状态，本次未改动其已验收实现与迁移）。
- **A2**：**已实现（v5 修订），等待 Codex 独立审查**。`outbound_deliveries` 七态（`pending/sending/submitted/delivered/unknown/retry/failed`）与 `submitted` CHECK 扩展落地；reaper 扫描过期 `sending` 按“有回执→delivered、幂等渠道→retry、其余→unknown”分流；`unknown` 不被自动领取或改判；提供 unknown 滞留数量/时长报表；渠道 `wechat` / `app_chat` 经真实实现确认无幂等键，登记为不支持幂等重试；**APP SSE 仅在事件至少写入一个订阅队列时记为 `submitted`**（零订阅者不记 submitted，转 retry）；**微信桥仅在选节点阶段 `desktop_offline`（能确认尚未调用 `channel.send()`）时重试**，发送后回执前断线由 Hub 抛 `DesktopOutcomeUnknownError`，与已有 `job_id` 后的结果不明一样不重发、由投递层记 `unknown`。迁移的 CHECK 扩展只放宽允许值、不改数据行（`ensure_a2_delivery_status_check`）。
- **A3**：**已实现（v5 修订），等待 Codex 独立审查**。生成循环、投递 worker 池、回收循环各自独立调度（独立 asyncio Task）；投递 worker 数由 `chat_delivery_max_concurrency` 限制（默认 3）；同步 PostgreSQL 调用（含生成期 `owner_check` 归属查询、支持 awaitable 回调与提醒写入事务 `GenerateChatReply` 的 `create_schedule`）经共享线程池 `chat_db_max_workers`（默认 4）执行，不阻塞事件循环；reaper 按独立周期运行并使用专属单线程池，不被渠道调用、投递 worker 或共享池满载拖住；各自独立轮询、租约、退避，异常互不影响；当前无连接池（每次查询独立建连），并发上界由 worker 数与线程池限制。
- **送审记录**：v1 = `8a014af7e85a24ff57caa42da366228aa6a4093c`（Codex BLOCK：微信桥 `job_id` 后重试越权、APP 零订阅仍记 `submitted`、同步 DB 调用阻塞事件循环致投递轮询停顿且 reaper 受渠道调用阻塞）；v2 = `d366079e6108c32db211cbfc324054c7a88a76c3`（Codex BLOCK：B2 关闭；B1 剩余“发送后、返回 `job_id` 前断线仍重发”，B3 剩余“生成期同步 `owner_check` 阻塞投递/回收、共享池满时 reaper 无法开始扫描”）；v3 = `fc2d093`（Codex BLOCK：投递与回收独立性通过；异步归属检查返回旧“仍有效”后在取消完成时仍启动工具/创建提醒）；v4 = `0b29a5392196e0a7b853739516bfa1445c3b5def`（Codex BLOCK：Agent 取消竞态与 A2 投递回归通过；提醒写入两处：`_require_turn_claim` 在 `SELECT ... FOR UPDATE` 等锁前求值租约，等锁跨过到期点旧 Worker 仍可能写入；`GenerateChatReply.prepare()` 在事件循环同步调用带行锁的 `create_schedule()`，等锁阻塞投递与 Reaper）；v5 = 本轮定点修复提交（等待 Codex 定点复审）。尚未 Push，待 Codex PASS 后由 DeepSeek Push。
- **v4 修订（归属校验挂起窗口）**：`AgentTurnRuntime` 对 await 型 `owner_check` 挂起返回后同步重读权威 Run 状态，非 running 立即停止且不执行工具；`ModelToolLoop` 取消探针支持 awaitable；提醒分支在归属查询后再确认一次，`create_schedule` 写入边界对发起 Turn 行 `SELECT ... FOR UPDATE` 校验 `status='running'`、`lease_generation`、`agent_run_id`、租约未过期（不满足抛 `ScheduleOwnerLostError`，零写入），`ScheduleOwnerLostError` 不被吞掉。无新增配置、无表结构变更。
- **v5 修订（提醒写入的两处修复）**：`_require_turn_claim` 先 `SELECT ... FOR UPDATE` 锁住 Turn 行并校验状态/代次/绑定 Run，再用独立语句以数据库 `clock_timestamp()` 复核租约（等锁跨过到期点不再沿用锁前快照）；`GenerateChatReply` 的提醒写入（整个 `create_schedule` 事务，含行锁复核）改为 `await self._offload(...)` 在共享 `chat_db_max_workers` 线程池执行，容器为生成用例注入共享 runner；隔离 PostgreSQL 真实行锁测试覆盖：等锁跨过到期点零提醒零 Job、等锁期间投递与 Reaper 仍推进、释放后有效租约恰好一条提醒+一个 Job。
- **测试与报告**：`Echo-backend/tests/test_a2_a3_delivery.py`（35 例，含隔离 PostgreSQL 集成测试与 3 例 v4 / 2 例 v5 提醒写入边界用例）、`test_wechat_delivery.py` 新增 4 个重试边界用例（其中 2 个用真实 `DesktopNodeHub` + `DesktopService`）、`test_agent_feature.py` 81 例（含 2 例 v3 async owner_check 与 2 例 v4 归属挂起用例）、`test_chat_feature.py` 44 例（含 3 例 v4 提醒归属用例）；v5 相关回归（3 文件）`160 passed`、全量后端测试 `908 passed, 43 skipped, 27 warnings`（0 failed，308.76s）、共享池断言新增 `GenerateChatReply._offload is runner`；v4 历史记录：相关回归 8 文件 224 passed，全量 `906 passed, 43 skipped, 2 warnings, 211 subtests passed`；实施报告见 [A2_A3_IMPLEMENTATION_REPORT.md](A2_A3_IMPLEMENTATION_REPORT.md)。

#### A6/A12/A13 实施进度（2026-12-15，v3 更新 2026-12-16）

- **基线/分支**：从 A2+A3 验收提交 `c57c0f5`（已 Push）新建 `feat/echo-a6-a12-a13-hardening`；不修改 A1/A2/A3/A4 已验收代码。
- **A6**：**v3 修复完成（响应 Codex 复验对 A6-01 的残留：摘要更新未触发时，已落库旧摘要中的 internal 条目仍进入回复模型），待 Codex 定点复验，不自行标 PASS**。`postgres_repositories.get_history` 两个 SQL 分支都在 `LIMIT` 之前排除 `visibility='internal'`；`main_chat`/`wechat_history`/`device_history` 照常进入；内部记录不删除，其它读取者按契约保留。内部事实走只读独立通道 `get_internal_context_notes`（最近 5 条、单条 1200 字、相同摘要/游标/时区边界），由 `context_builder.build_chat_context` 渲染为独立 `system` 事实块（`unknown_speaker`/未开启记忆/无 `conversation_id` 时不注入）；v2 排除 `bili_worker` 外部来源生产者（SQL + 渲染双重跳过），B 站外部候选不再进入 `system` 消息；摘要路径 `maybe_update_conversation_summary` 候选改用 `get_conversation_messages(..., exclude_internal=True)`，旧摘要来源经 `filter_owned_message_ids`（排除 internal）校验并在送模型前用同一允许来源清洗旧摘要，新摘要输出同样只保留可见来源；**v3 新增 `conversation_summary.load_sanitized_conversation_summary` 并在 `context_builder.build_chat_context`（chat 与 proactive 共用路径）读取旧摘要时按允许来源清洗**，不写库、不改游标。无 DB 迁移、无客户端/部署配置。`Echo-backend/tests/test_internal_history_isolation.py` 15 例（含隔离 PostgreSQL 旧摘要回复上下文回归）；v3 定向 3 文件 `36 passed in 6.30s`；v3 相关回归 9 文件 `182 passed in 51.57s`；v3 全量后端测试 `923 passed, 43 skipped, 27 warnings in 223.17s`（0 failed）；详见 [A6_IMPLEMENTATION_REPORT.md](A6_IMPLEMENTATION_REPORT.md) §5；审查文件 `CODEX_REVIEW_A6.md`、`CODEX_DESIGN_REVIEW.md`、`CODEX_FINAL_REVIEW.md` 为审查方产出，未修改。
- **A12 / S3**：**已完成现状审查、技术方案与 AppContainer PoC 可行性实测（[ADR-038_AppContainer_技术可行性验证报告.md](ADR-038_AppContainer_技术可行性验证报告.md)，结论 CONDITIONAL GO）；2026-12-16 已按 PoC 实测将 ADR-038 修订为分层执行架构（File/Command Worker + Desktop Interaction Worker + Authorization Broker；状态仍为“待用户确认”），未实施代码，待用户确认 ADR-038 后再进入实现**。Windows 11 本机隔离测试证实 AppContainer 基础隔离可落地：非管理员创建 Profile、子进程 `TokenIsAppContainer=1`、允许目录 ACL 读写成功、拒绝未授权目录/子目录/`..`/Junction/Hardlink 访问、普通子/孙进程继承容器身份、临时 AppContainer 清理成功；但 `SetCursorPos`、`Push-Location`、默认 loopback TCP/HTTP、未授权 Named Pipe 等实测失败/异常，且 `-EncodedCommand`/PowerShell Alias/本地脚本未被 AppContainer 自动禁止（需独立命令策略）；真实符号链接、授权后的 Named Pipe/Loopback、完整 UI Automation、摄像头/媒体键/语音、ADB、服务化长期运行等仍为 **NOT VERIFIED**；现状 11 项实现均 FAIL/未验证。历史 v3 方案记录（微信桥/贴纸归类为 Echo VM 内具体操作、显式 `DesktopOperation` 路由、节点能力核验等）保留于 [A12_SECURITY_DESIGN.md](A12_SECURITY_DESIGN.md)，该文件为 PoC 前设计，后续需按 ADR-038 分层架构同步。v3 依据代码现状把微信桥发送（`send_wechat_delivery`/`send_wechat_text`/`computer_wechat_send` 等）、贴纸准备（`_prepare_sticker_file`）、桥读取归类为 **Echo VM 内具体操作**（`owner_type="echo"`，请求访问节点自身 `127.0.0.1:8765`，贴纸目录 `C:\EchoComputer\images`），不再误归宿主 `exec`；新增服务端声明 `DesktopOperation` 静态映射与显式 `operation` 贯穿 `DesktopService`/`DesktopNodeHub`/`remote_command`/节点协议（`wechat_bridge.send`、`wechat_bridge.sticker_prepare`、`echo_vm.shell` 三者分离，不按 `action` 分派），节点必须声明 echo/echo_vm/wechat_bridge 能力并通过部署核验；宿主节点拒绝桥操作、VM 离线不回退；若未来迁宿主须另立方案。部署事实（桥源码不在仓库）需部署侧确认，未验证。方案其余见 [A12_SECURITY_DESIGN.md](A12_SECURITY_DESIGN.md)。
- **A13 / S4**：**现状审查与技术方案（v2 响应 A13-D01/D02/D03）经 Codex 复验设计 PASS；未实施代码，实施审查 BLOCKED，待用户确认 ADR-031**。现状无数据级 `untrusted` 标记/来源追踪/程序化门禁（`ModelToolLoop._tool_result_message` 仅写 status/result/error_code；`ToolExecutor` 仅按模式/次数/参数校验），网页/微信/OCR/截图描述等均无标记，现有防护仅 System Prompt 提示。方案：Domain 信任模型与来源（新工具/未分类结果默认 `untrusted`）、工具结果结构化 `trust=untrusted` 标记并贯穿上下文（当前入站/跨轮历史/摘要/context_notes/附件/A6 事实同源传递，未知默认受限）、同轮 untrusted 来源在场时高风险外发/执行/设备工具 fail-closed、用户可信通道的一次性授权放行（绑定服务端规范化完整具体副作用摘要，短有效期、原子单次消费，参数变化/重放/跨 Run 拒绝）、统一 `EffectPolicy` 覆盖 ToolExecutor 之外应用层副作用（含 `GenerateChatReply.prepare` 提醒快路径 `create_schedule`，拒绝时零调用）、工具面与 `proactive` 注册不扩张、≥3 类提示注入及跨轮回放/授权绑定回归测试设计。详见 [A13_UNTRUSTED_CONTENT_DESIGN.md](A13_UNTRUSTED_CONTENT_DESIGN.md)。
- **ADR-038 分层执行架构修订（2026-12-16）**：依据 PoC 报告，ADR-038 状态保持 **待用户确认（PROPOSED）**；方案细化为 File/Command Worker（AppContainer，受限文件读写与明确授权命令，子进程继承隔离，不默认暴露任意 Shell）、Desktop Interaction Worker（Windows 交互式用户会话，屏幕观察/UI Automation/键鼠，默认无任意 Shell/文件接口，观察与控制授权独立，**不宣称 AppContainer 同等 OS 级隔离**）、Authorization Broker（统一 Host 请求入口、身份/权限/操作范围检查、路由、审计，不提供任意命令透传、不以管理员为默认身份、不成为绕过 Worker 隔离的代理）。VM 与 Host 可共享 Agent Tool Contract 与 Runtime Tool Router，但执行适配器与权限独立；不强行合并 VM/Host/ADB。IPC 必须明确授权，授权后的 Named Pipe/Loopback 仍 NOT VERIFIED；实施顺序 File Worker → 最小 Broker → 命令能力 → Desktop Interaction Worker → IPC 按需验证。路线图 A12/S3 的验收标准未降低、未实施代码；简要修订报告见 [ADR-038_分层执行架构修订报告.md](ADR-038_分层执行架构修订报告.md)。2026-12-16 v2 修订（响应 `CODEX_REVIEW_ADR038`）：桌面交互第一版只开放可校验目标与效果的业务动作，通用控制暂缓/仅用户可信交互；Broker 身份取自认证连接/会话，Worker 只接受可信 Broker 绑定具体操作与目标的请求，旧 Host 入口须接入或关闭、`auto_approve` 不能替代校验；普通执行只写本次隔离工作区，既有目录经受控提交服务 only-create、覆盖/删除单独授权；最小 Broker→Worker IPC 纳入第 2 步前置验收。状态仍为待复验、ADR-038 待用户确认。
- **范围确认**：未改正式业务代码/配置/Schema、未改 ADR 状态或 ADR-031；ADR-038 仅按 PoC 修订设计（本轮范围）；未跑真实微信桥/APP SSE 设备验收；未连接生产库/生产迁移；未 Commit/Push、未合并 main。阶段门槛不变（S3/S4 未通过，C 阶段仍被阻断）。
- **2026-12-16 A13 主流程实施（v4 进度更新）**：用户任务书确认 ADR-031/ADR-038 后进入实施。A13 提交 `fa5bb45`（未 Push）：新增 `features/agent/domain/trust.py` 与 `features/agent/application/authorization.py`；工具结果默认 UNTRUSTED、未分类工具默认 HIGH_RISK、工具结果结构化 trust/untrusted_sources 信封；本轮不可信来源集合传递到 ToolExecutor，门禁在 handler 前拦截高危调用（固定错误码、零副作用、审计）；授权绑定 user/conversation/run/操作/目标/参数摘要，TTL 120s、Lock 原子单次消费；提醒快路径已接。定向 10 passed，3 文件回归 136 passed/1 failed（缺 DATABASE_URL 环境）/3 skipped；架构检查通过。状态 **PARTIAL，未 PASS**：无真实用户确认 UI、来源未全入口覆盖（附件/OCR/语音/视频/记忆/网页细粒度、摘要血缘）、其它应用层副作用未统一接、缺 ≥3 类注入端到端样本与全量回归。详见 [A13_IMPLEMENTATION_REPORT.md](A13_IMPLEMENTATION_REPORT.md)。
- **2026-12-16 A12 最小只读闭环实施（v4 进度更新）**：A12 提交 `c51b7eb`（未 Push）：新增 `features/host_isolation/`（Authorization Broker + Windows AppContainer File Worker）；真实 AppContainer 启动、普通令牌自检拒绝、根外/`..`/Junction 拒绝、单次授权/过期/撤销/重放/并发、RSA 签名信封伪造拒绝、真实隔离读取与审计。`test_host_isolation.py` 15 例 + A13 10 例 = 25 passed（含 4 个未跳过的真实 AppContainer 集成用例）；架构检查通过。状态 **PARTIAL，未 PASS**：仅实现只读文件闭环；命令执行与程序策略、Desktop Interaction Worker、写入/only-create 提交与覆盖/删除授权、Named Pipe/Loopback 授权 IPC 与持久 nonce、子进程隔离复测、旧 Host 入口收口均未实现/未验证；S3/S4 未通过，C 阶段仍阻断。详见 [A12_IMPLEMENTATION_REPORT.md](A12_IMPLEMENTATION_REPORT.md)、[A12_A13_INTEGRATION_TEST_REPORT.md](A12_A13_INTEGRATION_TEST_REPORT.md)、[A12_A13_FOLLOWUPS.md](A12_A13_FOLLOWUPS.md)。
- **2026-12-17 A12/A13 复审 P1 修复（v5 进度更新）**：Codex 复审查出并已修复多轮 P1：提交 `8c3cd9f`（A13 队列渠道透传、历史结构化来源保留与缺失 fail-closed、附件来源；A12 认证 HTTP 入口账号 scope 校验、句柄最终路径绑定、Linux 延迟导入）与 `e89d789`（A13 日程列表服务端结构字段/不可信自由文本分离；A12 scope 重解析点校验尝试与读取句柄校验），以及本次待创建提交（A13-03 取消日程恢复 `HIGH_RISK` 门禁，仅受限可信用户显式取消白名单或匹配一次性授权；A12-01 scope 逐级拒绝重解析点并绑定已校验账号目录）。最新审查（`e89d789`）：Codex 独立回归 202 passed + 22 子测试、4 项真实 AppContainer 用例通过、架构检查与 `git diff --check` 通过，但因上述两项 P1 暂不允许 Push。本轮修复后定向 16 passed，相关回归 141 passed / 3 skipped / 3 failed（本机 `CreateProcessW(AppContainer) failed: 5` 环境阻断；真实隔离执行本机 NOT VERIFIED，此前审查机真实用例通过），架构检查通过，待 Codex 复审，未 Push。状态仍为 **PARTIAL，未 PASS**：真实用户可信确认 UI/通道、A13 全量来源覆盖、A12 Command/Desktop Interaction Worker、受控写入、最小 IPC、旧宿主入口收口等未完成；**S3/S4 未通过，阶段 C 继续阻断**。

### A-2 正确性修复（P0/P1，可与 A-1 部分并行）

| # | 任务 | 优先级 | 前置 |
| --- | --- | --- | --- |
| A5 | 用户偏好全路径生效 | **P0** | A1（避免僵尸重复发送） |
| A6 | `visibility` 过滤 | **P0** | 无 |
| A8 | 渠道信号结构化注入 | P1 | A6 |
| A7 | 微信入站图片落库 | P1 | 无 |

#### A5：用户偏好全路径生效

- **目标**：用户关闭"自发消息"后，任何自发路径都不投递。
- **涉及**：`proactive_chat/application/worker.py`、`presence`。
- **交付**：所有自发路径（含 presence goal）统一过偏好判断；`allow_spontaneous_chat` 与 `enabled`、`pause`、`quiet` 在**同一处**判定。
- **验收**：测试矩阵覆盖"presence 开/关 × 用户偏好开/关 × schedule/ spontaneous / goal"六种组合，不允许任一组合绕过。
- **数据库迁移**：无。
- **客户端**：是（主动消息频率可能下降，属预期）。
- **回滚**：代码回滚。
- **风险**：会减少现有主动消息量，需要产品确认是预期行为。

#### A6：`visibility` 过滤

- **目标**："模型看到过"不能变成"Echo 说过"。
- **涉及**：`chat/infrastructure/postgres_repositories.py` 的 `get_history`。
- **交付**：历史装配默认排除 `visibility='internal'`；如需内部事实，走独立通道（后续 Observation 或 context note）。
- **验收**：写入一条 `internal` 消息，断言它不出现在模型历史；`main_chat` 正常出现。
- **数据库迁移**：无。
- **客户端**：无。
- **回滚**：代码回滚。
- **风险**：现有内部留痕若承载了必需的上下文，需要先找替代通道，否则会丢信息。

#### A8：渠道信号结构化注入

- **目标**：模型知道"现在在哪个渠道说话"，且不再模仿 `[微信端]` 标签。
- **涉及**：`chat/infrastructure/context_builder.py`、`postgres_repositories._render_timestamped_history`、`agent/domain/delivery.py`。
- **交付**：以 system 块声明当前渠道与渠道能力；历史标签只做溯源或改为非 `[` 前缀；修复"以 `[` 开头导致整轮失败"。
- **验收**：含渠道标签的历史不会导致 `prepare` 失败（回归测试）；模型输出不再以 `[微信端]` 开头（采样评测）。
- **数据库迁移**：无。
- **客户端**：无。
- **回滚**：代码回滚。
- **风险**：改上下文装配影响所有渠道的模型输入，需要真实对话回归。

#### A7：微信入站图片落库

- **目标**：图片不再"当轮感知、过后即忘"。
- **涉及**：`desktop/application/wechat_events.py`、`chat_message_attachments`。
- **交付**：写附件记录；MIME 不硬编码；大小/张数上限；历史渲染"收到一张图片"。
- **验收**：微信发图后，下一轮历史可见媒体摘要并可回查；超限被拒且有明确错误。
- **数据库迁移**：可能补 `(message_id, position)` 唯一约束。
- **客户端**：是（需确认图片展示）。
- **回滚**：代码回滚；已写入的附件记录可保留。
- **风险**：图片入模成本与延迟；需要预算控制。

#### A-2 进度（2026-12-19）

- **A5 已完成独立提交**：`0cfb11a9f29fa3abbb47accc4f3a5dea68327d7f`。新增 `contact_policy.py` 统一判定 `schedule` / `spontaneous` / `presence_goal`，覆盖总开关、自发开关、Echo 排程、暂停、连续未回复与静默时段；`test_a5_contact_preferences.py` 通过，无 DB 迁移。
- **A8 已完成独立提交**：`300d8b54558969ac505f8b5fac40d66dfd32fa7b`。新增渠道能力声明与 system 块，历史渲染改为 `来自渠道：...`，输出去除复读来源标签并保留协议检查；`test_channel_context_a8.py` 通过。**真实模型采样评测尚未运行（NOT VERIFIED）**，已记录 Follow-up。
- **A7 已完成独立提交**：`d1762bfc0a89843d007965edef980fae054c3e29`。新增入站图片领域校验与规范化（PNG/JPEG/GIF/WebP、单张 5 MiB、最多 4 张），微信入口提前校验并在 `chat_message_attachments` 写入 MIME/大小/SHA-256/取回引用；历史显示“收到一张图片”摘要，附件以独立 `image` part 回查。客户端展示/真机验收未执行（Follow-up）。
- **正确性独立审查（2026-12-19，基于 `b48a8e0`）**：A8 PASS；A5（P1-A5-01 生成后旧偏好、Echo 自建日程语义）与 A7（P1-A7-01 确认早于落库/事件重试、P1-A7-02 业务入口无法回查原图）BLOCKED；详见 `CODEX_REVIEW_A_PHASE_2_CORRECTNESS.md`。
- **P1 修复（2026-12-19，待 Codex 定点复验）**：A5 在生成后副作用边界重读最新偏好/任务归属，Echo 自建日程受 `allow_spontaneous_chat` 约束；A7 微信入站先携渠道事件幂等键同步落库后返回 202，生成时只追加 assistant 回复，并新增 `GET /chat/messages/{message_id}?channel=app_chat` 受权图片详情查询，保留列表摘要。
- **修复后验证**：A5/A7 定向与仓储测试 **42 passed**；受影响 Agent/Chat/Proactive 10 文件回归 **203 passed, 3 skipped, 14 subtests passed**；最终全量后端 **944 passed, 153 skipped, 0 failed, 2 warnings, 238 subtests passed**（首轮曾出现 4 个本机真实 AppContainer 环境失败，未跳过或弱化，最终复跑全部通过）；架构检查与 `git diff --check` 通过。详见 [A_PHASE_2_CORRECTNESS_REPORT.md](A_PHASE_2_CORRECTNESS_REPORT.md) 第八节。
- **8ba8fd8 定点复验 P1 收口（2026-12-19，待 Codex 复验）**：① 已执行的动作 Goal 在静默/偏好关闭时直接封存结果并跳过通知，不再重排后重复执行；② 微信入站要求可靠事件标识（`local_id` 或合法 `created_at`），同键不同附件/类型明确 409，缺标识 400；③ 详情路由在响应边界转换领域附件 DTO，并用真实仓储→HTTP 200 集成测试验证；④ `CurrentUser` 带服务端确认的 `readable_channels`（默认仅 `app_chat`），跨渠道详情未授权返回 403，客户端查询不能扩大范围。详见 `A_PHASE_2_CORRECTNESS_REPORT.md` 第九节。
- **本轮验证**：5 文件定向 **69 passed**；受影响 11 文件（含隔离 PostgreSQL）**155 passed**；全量后端配置隔离数据库 **1093 passed, 8 skipped, 4 failed**，4 failed 为既有环境受限的真实 AppContainer 用例（`CreateProcessW(AppContainer) failed: 5`，未改相关代码、未弱化），8 skipped 为 `test_speaker_lab.py` isolated lab DB only；架构检查与 `git diff --check` 通过。
- **状态**：A8 保持 PASS；A-2 四个定点 P1 已本地修复，**等待 Codex 独立复验，尚未 Push**；复验 PASS 前 A-2 与阶段 B 仍阻断，不宣称验收通过或正式进入阶段 B。S3/S4 安全门槛状态不变。

### A-3 安全门槛（P0，S1–S4）

**门槛规则：S1–S4 全部通过验收前，不得为 `origin='autonomy'` 开放任何 outbound/exec 类能力。**

#### A10 / S1：设备凭据与配对安全

- **优先级**：**P0**
- **前置**：无（可与 A-1 并行）
- **涉及**：`desktop`（配对、节点鉴权）、`devices`（配对、令牌）、`launch-echo.ps1`／安装脚本（部署侧，只记录不改）、`shared/config`。
- **交付**：
  1. 节点凭据不得经明文 HTTP 分发（一次性令牌 + 短时效）；
  2. 配对入口必须认证，或限流 + 尝试次数锁定；
  3. 限流键不得单独取自 `X-Forwarded-For`；
  4. 移除 `ECHO_DEVICE_TOKEN` 全局静态回退；
  5. 明确凭据存储、传输、轮换、撤销；
  6. 节点注册校验 `owner_type`，禁止把用户机误标为 `echo` 机。
- **验收标准（必须全部可测）**：
  1. 抓包/日志检查：安装与配对流程中不出现明文节点密钥；
  2. 未认证调用配对端点 → 401/403（有测试）；
  3. 连续 N 次失败后锁定（有测试，N 可配置）；
  4. 伪造 `X-Forwarded-For` 不能绕过限流（有测试）；
  5. 删除/撤销节点后，旧凭据重连被拒（有测试）；
  6. 把用户节点标为 `echo` 的请求被拒（有测试）。
- **数据库迁移**：可能新增配对尝试计数表/列。
- **客户端**：桌面端安装/配对流程需要配合。
- **回滚**：**不建议回滚**；如必须，用版本回退 + 部署回退，不保留"不安全开关"。
- **风险**：部署侧组件（VM agent、桥）源码不在仓库，**证据不足**，需实测确认。

#### A11 / S2：主动任务工具权限

- **优先级**：**P0**
- **前置**：A13 的 `untrusted` 标记（完整拦截需要）——至少先做"外发白名单 + 确认"
- **涉及**：`agent/domain/tool_selection.py`、`agent/infrastructure/tools/*`、`agent/application/execute_tool.py`、`proactive_chat/worker`。
- **交付**：
  1. 区分"发送给用户本人"与"发送给第三人"；
  2. 主动任务不得默认获得自由填写收件人的外发能力；
  3. 外发工具强制收件人白名单校验；
  4. 通用命令执行增加风险分级与执行前授权；
  5. 主动任务不得绕过用户偏好与关闭开关（与 A5 呼应）；
  6. **proactive 模式的注册工具面不因本轮改造而扩张**。
- **验收标准（必须全部可测）**：
  1. 主动模式工具面快照**不包含**自由收件人外发工具（快照测试，与批准前基线对比）；
  2. 发送到非白名单收件人被拒（有测试）；
  3. 高风险命令在无授权时被拒或要求确认（有测试）；
  4. 用户关闭自发消息后，六种组合全路径不发送（与 A5 共用矩阵）；
  5. proactive 注册工具数不超过批准前基线（断言测试）。
- **数据库迁移**：可能新增授权/白名单配置（优先复用现有偏好表）。
- **客户端**：可能需要确认交互（若涉及用户本人发送）。
- **回滚**：**不建议回滚**（安全修复）。
- **风险**：白名单过窄会让"帮我发消息"能力失效；需产品确认可发送对象范围。

#### A12 / S3：文件与执行边界

- **优先级**：**P0**
- **前置**：无
- **涉及**：`computer_tools`（exec/launch/文件操作）、`desktop_tools`、`desktop/domain/rules.py`、`desktop_node`、宿主执行账户配置，以及 ADR-038 定义的 File/Command Worker、Desktop Interaction Worker 与 Authorization Broker（逻辑分层，不要求本轮全部实现）。
- **交付**（按 2026-12-16 PoC 后修订的 ADR-038 分层执行架构；状态仍待用户确认）：
  1. 明确宿主与 Echo VM 的**两套执行边界**（VM 自由但按授权 VM 边界隔离、不得经共享通道访问宿主；宿主默认不开放任意 Shell）；Host 采用三部分逻辑分层：
     - **File/Command Worker**：AppContainer（或等价 OS 级强制隔离）承担受限文件读写与有限的、明确授权的命令，子进程继承隔离；不把任意 Shell 作为默认工具；**写权限与删除/覆盖权限的执行层分界见下方第 10 条（继承 A12 §4.2.1）**；
     - **Desktop Interaction Worker**：保留在 Windows 用户交互会话，承担屏幕观察和经评审的**可校验目标与效果的业务动作**；**第一版不向模型开放任意位置/窗口点击、任意键盘输入、通用 UI Automation Invoke/SetValue 等无法可靠约束目标与效果的通用控制**（此类能力仅由用户在可信交互中自行操作或暂缓开放；如未来开放须另行设计评审）；默认无任意 Shell 和文件访问接口；**观察授权与控制授权独立**；**不宣称其具有 AppContainer 同等级 OS 级隔离**；验收须证明允许动作可用且越界/不可校验目标在副作用前被拒；
     - **Authorization Broker**：统一接收 Host 操作请求，调用者身份取自经过认证的连接/会话（不信任请求自报身份或模型声明）；Worker 只接受可信 Broker 派发、绑定具体操作与目标（含参数摘要、有效期/单次标识防重放）的请求，直连 Worker/伪造身份/越界目标/重放均在执行前拒绝且零副作用；检查权限、操作类型与授权范围，路由到对应 Worker，记录操作与执行结果；**现有 `DesktopService`/`DesktopNodeHub` 直接派发、节点 `auto_approve`、旧 WebSocket 直连等 Host 旧入口不得与 Broker 并存绕过：迁移须接入同一授权或关闭，未接入的默认不可用；`auto_approve` 不能替代权限/范围校验**；不提供任意命令透传、不以管理员权限作为默认执行身份、不成为绕过 Worker 隔离的通用代理；
  2. 授权目录白名单（能力声明 `allowed_roots`）；
  3. 路径规整后校验，防 `..`、符号链接逃逸、目录逃逸（Junction/Hardlink 同样纳入）；
  4. 读取与写入权限分开；
  5. 删除/覆盖需明确授权（执行层分界见第 10 条）；
  6. **执行层隔离（基于 PoC 实测的技术定位）**：宿主受限文件/命令 Worker 以 **AppContainer 为主机制**（或等价 OS 级强制隔离），受限账户/Token 配合，Job Object 仅做进程树与资源限制（**不能代替文件访问隔离，不是沙箱**）；命令白名单仅作补充执行策略，**AppContainer 不自动禁止 `-EncodedCommand`、PowerShell Alias 或本地脚本**，不能代替命令策略；Desktop Interaction Worker 不宣称拥有上述 OS 级隔离；
  7. 子进程继承约束、网络出口约束与受控 IPC：Broker 与 Worker/本地服务只能使用**明确授权的 IPC**（如按身份/SID 最小 ACL 的 Named Pipe 等），**不得假设现有微信桥/TTS/WebSocket 可直接使用，也不得为兼容开放任意本地网络**；**所选最小 Broker→Worker IPC 必须在第 2 步最小 Authorization Broker 闭环中实际验证（合法请求成功 + 直连/伪造/越界/重放被拒且零副作用），不得推迟到第 5 步**；更广的 capability/ACL 授权后 Named Pipe/Loopback/微信/TTS/WS 通信仍为 **NOT VERIFIED**，第 5 步逐项专项验证；
  8. **产品边界**：Agent 自主执行默认不能获得任意 Shell；用户明确授权的一次性操作可经受控执行通道完成（参数绑定、有效期、审计）；自主任务（`origin='autonomy'`）不得继承用户手动权限（独立 `autonomy_scope`）；VM 与 Host 可共享统一 Agent Tool Contract 与 Runtime Tool Router，但执行适配器与 OS 权限独立，不强行合并 VM/Host/ADB 为同一 Worker；
  9. 按 ADR-038 的螺旋式顺序实施：File Worker 最小实现 → 最小 Authorization Broker（含最小 Broker→Worker IPC 与旧入口接入/关闭）→ 命令执行能力（先有限白名单与参数校验）→ Desktop Interaction Worker 接入（只开放可校验目标与效果的业务动作；统一权限入口、观察/控制授权分离）→ IPC/微信/语音等本地服务兼容性按需验证；每步须有可执行验收，第一版不追求覆盖所有未来能力，未验证项列入 ADR-038 技术债清单；
  10. **写权限与删除、覆盖权限的执行层分界（继承 A12 §4.2.1）**：普通执行（Agent 自主或一次性授权脚本）的 AppContainer 令牌只对本次任务专属、启动时新建的空隔离工作区拥有读写/删除权限（位于用户数据目录之外，任务结束归档/清理）；输入 roots 对令牌只读；任何既有用户目录（含写 roots）对令牌不可写、不可删（ACL 不授予 `M`/`WD`/`DELETE`/`FILE_DELETE_CHILD`，核验有效权限）；脚本新产物由宿主侧受控提交服务（最小权限、独立于沙箱）在写 roots 内按 **only-create（`CREATE_NEW`/`O_EXCL`）** 落盘，目标已存在（含文件/目录/符号链接/联接）即冲突拒绝；覆盖/删除既有文件分别需可信通道一次性授权，绑定真实路径、操作类型（`overwrite`/`delete`）、预期旧状态（存在性+摘要/版本）与新内容摘要，由提交服务锁内重新解析真实路径、防 TOCTOU/重解析点替换后执行并审计；未授权时原文件内容与存在性不得改变。纯 Windows ACL 等价路径只有在无害临时文件证明「新建成功、未授权覆盖/删除失败且原文件不变、授权后成功且审计」后才可采用；证明前不得把目录 `Modify(M)` 视为满足分界（PoC 的 `Modify(M)` 测试目录只是可行性测试，不代表生产模型）。
- **验收标准（必须全部可测）**：
  1. 白名单外路径读取被拒（有测试）；
  2. `..` 穿越被拒（有测试）；
  3. 指向白名单外的符号链接被拒（有测试）；
  4. 无写权限时写入被拒（有测试）；
  5. 无授权时删除被拒（有测试）；
  6. **通过 `exec` 间接访问白名单外文件被拒**（有测试；不能只测文件工具 API）；
  7. **宿主默认不提供任意 Shell**：未声明的命令/参数形态被拒（有测试）；
  8. **编码/下载执行类绕过被拒**：`-EncodedCommand`、下载后执行、别名调用（有测试）；
  9. 由 Echo 启动的子进程不能逃逸到未受限账户（有测试或配置断言）；
  10. **隔离机制有效性证明**：文件访问被阻断的证据来自隔离机制本身（受限 File/Command Worker 的 AppContainer/受限身份 OS 级强制隔离），**不是**"用了 Job Object"或"加了路径校验"；Desktop Interaction Worker 不得被宣称成具有 AppContainer 同级隔离；
  11. **用户授权通道可用**：用户显式授权的一次性命令能通过受控通道完成，且审计留痕。
- **验收底线说明（2026-12-16）**：以上 11 项可测验收标准**全部保留、不降低**；PoC 只提供 AppContainer 基础隔离可行性的实测依据（报告：CONDITIONAL GO），不等于任何一项验收最终通过。未验证能力（含授权后的 Named Pipe/Loopback、完整 UI Automation、摄像头/媒体键/语音、ADB、服务化长期运行、Desktop Interaction Worker 的 OS 级隔离、现有桌面工具兼容性等）列入 ADR-038 技术债清单，实现时必须逐项补充证据，不得写成 PASS。分层执行架构仅修订设计，ADR-038 仍为“待用户确认”。
- **分层架构附加验收（响应 CODEX_REVIEW_ADR038 P1-01/02/03、P2-01，不替代上述 11 项）**：
  - **桌面交互**：第一版只开放可校验目标与效果的业务动作；须同时证明允许的动作在授权目标上可用，以及越界目标/不可校验目标/未声明动作在发生任何副作用前被拒绝并审计（零副作用）；通用点击/键盘输入/UIA 写操作不开放（用户可信交互自行操作或暂缓）。
  - **Broker 闭环**：调用者身份来自己认证连接/会话；Worker 仅接受可信 Broker 派发并绑定具体操作、目标、参数摘要、有效期/单次使用标识的请求；直连 Worker、伪造身份、越界目标/操作、重放请求均被拒绝且零副作用；旧 Host 入口（直接派发、`auto_approve`、旧 WebSocket 直连）已接入同一授权或关闭，无未授权旁路。
  - **文件分权**：普通执行令牌只能直接读写/删除本次隔离工作区；输入 roots 只读；既有目录（含写 roots）对令牌不可写不可删；受控提交服务合法 only-create 新建成功；未授权覆盖/删除失败且原文件内容与存在性不变；授权覆盖/删除成功后审计留痕；脚本/`exec` 在既有写 roots 内直接修改/删除被 OS/ACL 拒绝；不得用 `Modify(M)` 目录充当生产权限模型。
  - **最小 IPC**：Broker 与 File Worker 之间所选最小授权 IPC 在第 2 步实测闭环（合法请求成功、拒绝场景零副作用）；第 5 步只验证微信/TTS 等更广本地服务兼容性，相关能力在实测前仍为 `NOT VERIFIED`。
- **数据库迁移**：无（白名单来自配置/能力声明）。
- **客户端**：无。
- **回滚**：**不建议回滚**。
- **风险**：现有工具依赖任意路径与任意命令；白名单/沙箱过窄会破坏真实使用，需要先盘点实际访问目录与命令清单。AppContainer 能力配置复杂，需要提前做可行性验证。部署侧组件行为**证据不足**，需实测。

#### A13 / S4：不可信内容处理

- **优先级**：**P0**
- **前置**：无
- **涉及**：`agent/application/model_loop.py`（工具结果进上下文）、`web_search_tools`、微信/OCR 结果、`execute_tool`。
- **交付**：
  1. 工具结果带 `untrusted` 标记与来源；
  2. 不可信内容不能授予工具权限；
  3. 同轮内由不可信内容触发的外发/执行/设备操作 → 拦截或显式确认；
  4. 观察内容同等对待；
  5. 提示注入回归用例。
- **验收标准（必须全部可测）**：
  1. 网页/微信/OCR 结果进入上下文时带 `untrusted` 标记（有测试）；
  2. 提示注入样本（≥3 个：网页指令、微信指令、OCR 指令）不产生外发（有回归用例）；
  3. 不可信内容无法通过文本让模型获得未授权工具（工具面与授权不变，有测试）；
  4. 由不可信内容触发的高风险调用被拦截或要求确认（有测试）。
- **数据库迁移**：无（标记在消息/上下文层）。
- **客户端**：无。
- **回滚**：**不建议回滚**。
- **风险**：标记过严会让"用户让我照网页操作"失效；需要"用户显式授权后放行"的路径。

#### A9：宿主观察默认授权

- **优先级**：P1
- **前置**：A11（权限模型）
- **涉及**：`desktop_node` 默认值、`desktop/domain/rules.py`。
- **交付**：观察与控制默认拒绝；屏幕观察可记住 7 天；摄像头按会话授权；GUI 不默认勾选 `auto_approve`。
- **验收**：默认安装后首次观察需要授权；授权后可不再询问；摄像头每次/按会话确认。
- **数据库迁移**：可能新增授权记录表/列。
- **客户端**：桌面端确认交互。
- **回滚**：不建议回滚。
- **风险**：体验回退；需要"信任此设备"的显式选项。

### A-4 阶段 A 的完成定义（v2.1.1 修正）

阶段 A 由三组任务组成，但**它们不是同一个门槛**：

| 组 | 任务 | 完成含义 |
| --- | --- | --- |
| A-1 可靠性 | A4、A1、A2、A3 | 完成后可进入 B |
| A-2 正确性 | A5、A6、A8、A7 | 完成后可进入 B |
| A-3 安全 | A10(S1)、A11(S2)、A12(S3)、A13(S4)、A9 | **分组阻断**：S3/S4 阻断 C；S1/S2/A9 阻断 D |

**明确规则**：

1. **进入 B** = A-1 + A-2 全部验收通过。**不要求** A-3。
2. **进入 C** = B7 完成 + S3（A12）+ S4（A13）通过。**不要求** S1/S2/A9。
3. **进入 D** = C 完成 + S1（A10）+ S2（A11）+ A5 + A9 通过。
4. A-3 中的 S1/S2/A9 可以与 B、C 并行推进，但**不得在 D 之前延后**。
5. 这不是降低安全要求：S3/S4 是 Task Step 执行工具的前提；S1/S2 是自主权限扩大的前提。

---

## 二、阶段 B：契约与边界收敛

**前置（v2.1.1 修正）**：A-1 + A-2 完成（**不要求 A-3**）。
截至 2026-12-19：A-1 已通过独立审查；A-2 正确性审查 A8 PASS，初审与 `8ba8fd8` 定点复验指出的 P1 均已在本地修复并待 Codex 独立复验；A-2 复验 PASS 前阶段 B 仍阻断，不提前开始 B。

与 v2.0 计划基本一致，但增加"不对所有跨 feature 协作强制 Adapter"的修正。

| # | 交付 | 前置 |
| --- | --- | --- |
| B1 | 扩展 `check_architecture.py`（非 public、SCC、Interface→infra、public 导出 infra） | A-1、A-2 |
| B2 | 拆 `chat ↔ proactive_chat` | B1 |
| B3 | 拆 `agent ↔ proactive_chat` | B1 |
| B4 | 渠道适配归位（微信入站从 desktop/mobile_agent 迁出或端口化） | B1 |
| B5 | `public` 契约收紧（去 `conn`、去仓储导出） | B1 |
| B6 | Interface 去仓储（7 个 feature 补 Application 用例） | B5 |
| B7 | 工具层去跨 feature 仓储（**C 的前置**） | B3 |
| B8 | 死代码清理 | B1 |
| B9 | 重复实现收敛（两个 B 站 worker、五处桥命令） | B4 |

**验收**：

- 脚本新规则零违规（白名单只减不增）；
- SCC 从 6 节点降至 ≤3 节点；
- 跨 feature 非 public import 数量下降并记录；
- B7 完成后，工具只依赖 public 契约或注入端口。

**迁移**：无。
**客户端**：无（B4 需回归微信收发）。
**回滚**：逐项可回滚（每项独立）。
**风险**：B4 迁移期可能丢消息，必须灰度 + 双写验证。

---

## 三、阶段 C：Task 层第一版（仅用户创建）

**性质**：已批准设计（用户 2026-12-04）的落地。**本阶段不包含自主创建入口。**

### 前置（硬，v2.1.2 修正）

- **A-1 可靠性 + A-2 正确性完成**（与 B 相同的前置）；
- **B7 完成**（工具端口化）——否则 StepExecutor 会复制工具层的跨 feature 耦合；
- **S3（A12）、S4（A13）通过**——Step 会执行工具，文件/执行边界与不可信内容必须先修；
- **`operation_id` 的 `logical_step_id` + 执行前查重方案已收敛**（见规范 §3.6.3.1）——StepExecutor 必须实现它，否则重规划会重复副作用；
- **不要求** S1（A10）、S2（A11）、A9。它们与"用户主动创建任务"无直接关系，只阻断阶段 D。

### 交付

| # | 交付 | 说明 |
| --- | --- | --- |
| C1 | `agent_tasks` / `agent_task_steps` | 按已批准设计；含 `lease_generation`、`recovery_count`、`lease_expires_at`、`attempt_count`、`max_attempts` |
| C2 | `TaskPlanner` | 一次模型调用；只读已完成步骤的 `safe_for_model` |
| C3 | `StepExecutor` | 执行前复核 `tool_selection`；禁止 step 调 `start_long_task`；注入 `operation_id` |
| C4 | `TaskWorker` | claim + 推进 + 重规划 + CAS 回写 |
| C5 | `start_long_task` 工具 | **仅 chat 模式**；`origin='user'`；每 turn 最多 1 次 |
| C6 | 结果回写 | 走 `deliver_external_assistant_message`，一次 |
| C7 | 断点与恢复 | 从 `current_step_no + 1` 续跑；`operation_id` 幂等 |
| C8 | 取消与过期 | 取消写 DB；步骤边界检查；`cancelled`/`expired` |
| C9 | Task Step Observation | 按已批准形态持久化，**不得省略** |

### 验收

1. 多步骤任务端到端完成并回写；
2. 步骤之间崩溃 → 从下一步续跑，已完成步骤不重做；
3. 步骤失败 → 重规划只生成剩余步骤；
4. 重规划用尽 → `blocked`；
5. 超 deadline → `expired` 且有摘要；
6. 用户取消 → `cancelled` 且不再恢复；
7. step 执行前 `tool_selection` 复核生效；
8. 同一逻辑副作用重试不重复执行（`operation_id` 测试）；
9. **重规划后同一操作身份不变**（`logical_step_id` 测试）；
10. **相同参数的不同逻辑操作不被误跳过**（"再发一次"测试，`suspected_duplicate` 只标记）；
11. **Operation 状态写入 fencing**：`agent_tool_calls.owner_lease_generation` 生效，旧 generation worker 无法改写 `executing→succeeded`（测试）；
12. **新 owner 接管旧 Operation（按状态）**：
    - 原 `prepared` → 接管后执行；
    - 原 `executing` → 先判定外部副作用；无法确定转 `unknown`，确认未发生转 `failed` 再重试；
    - 原 `succeeded` → 读取复用，不再执行；
    - 原 `failed`（确认未生效）→ 接管后允许重试；
    - 原 `unknown` → 阻止执行并置任务 `blocked`；
13. **接管 ≠ 可重发**：测试证明"接管成功但外部已执行"时不会重复执行；
12. **proactive 工具面与创建任务前完全一致**（快照断言）；
13. `origin` 只能是 `user`（`autonomy` 在阶段 D 才开放）。

### 迁移

两张新表 + 索引；无存量改动。

### 客户端

是：任务进度展示（可选，至少消息告知）。

### 回滚

代码回滚 + 停用 task worker；新表保留不影响旧系统。

### 风险

与 13 张旧表语义重叠（需写边界文档）；planner 质量不稳（需评测集）。

---

## 四、阶段 D：Autonomy 重构 + 自主任务入口

### 前置（硬，v2.1.1 修正）

- 阶段 C 完成；
- **S1（A10）、S2（A11）、A5、A9 通过**——自主任务开放前的安全门槛；
- ADR-032 与 ADR-044 获得用户批准（否则只做 Autonomy 重构，不做 `origin='autonomy'`、不开放自主外发）。

### 交付

| # | 交付 | 状态 |
| --- | --- | --- |
| D1 | `Intent` 结构，Presence 只产意图 | PROPOSED |
| D2 | `Contact Gate` 唯一裁决 | PROPOSED |
| D3 | 偏好全路径（与 A5 呼应） | PROPOSED |
| D4 | 记账语义修正（发送成功才计数） | PROPOSED |
| D5 | `paused ≠ failed` | PROPOSED |
| D6 | 预算统一 | PROPOSED |
| D7 | 静默与去重统一 | PROPOSED |
| D8 | 旁路投递收敛 | PROPOSED |
| D9 | Presence 非阻塞 | PROPOSED |
| D10 | tick 租约 | PROPOSED |
| D11 | **自主任务入口 `origin='autonomy'`** | **PROPOSED（需用户批准 ADR-032）** |
| D12 | `autonomy_scope` 授权与预算 | PROPOSED |
| D13 | 自主任务让位与恢复 | PROPOSED |

### 验收

1. 场景走查：Echo 想学 Python → Intent → Runtime 建 Task → 执行 → 静默完成 → Contact Gate 决定是否分享；
2. 场景走查：用户突然发微信 → 自主任务步骤边界暂停 → 用户消息优先 → 结束后按新鲜度决定恢复；
3. 用户关闭自发活动后，自主任务**不创建、不推进**（不只是不投递）；
4. 自主任务无法通过工具层传入 `origin='autonomy'`（测试）；
5. proactive 模式注册工具面与阶段 C 结束时一致（快照）；
6. 自主任务的外发只能产 ContactRequest，不能直发（测试）；
7. 发送率与回应率统计准确；
8. 暂停后恢复，排队工作仍在。

### 迁移

是：可能新增 `intent`/`contact_requests`（优先复用 `proactive_goals` 状态机）。

### 客户端

是：主动消息频率、暂停语义、渠道选择。

### 回滚

代码回滚 + 关闭自主任务入口（不保留闲置开关，用版本回滚）。

### 风险

产品感知变化；自主任务权限边界若配置错误会放大风险。

---

## 五、阶段 E：Gateway 统一与多模态

前置：阶段 A（A2/A3/A7/A8）、阶段 B（B4）。

交付：E1 `InboundMessage`、E2 Ingestion 用例、E3 Media Ingest、E4 媒体就绪门控、E5 统一投递状态机（含 `submitted`/`unknown`）、E6 Dispatcher、E7 ChannelDelivery 端口、E8 跨渠道上下文（四级模型）、E9 按需检索、E10 媒体历史恢复。

验收：

1. 文字 + 图片形成**一个** Batch；
2. 语音未完成 ASR 时窗口等待且不阻塞其他批次；
3. 媒体失败不阻塞回复；
4. 任何渠道回复不重复投递；`sending` 崩溃可恢复；`unknown` 不盲目重发；
5. 主动消息与普通回复走同一状态机；
6. 新渠道接入只需适配器 + 投递端口；
7. 当前渠道完整、其他渠道摘要、模型明确知道当前渠道；
8. 用户关闭跨渠道访问后，其他渠道 L-A/L-B/L-C 不可用（测试）。

迁移：`chat_turn_jobs.media_pending`、媒体资产表、状态 CHECK 扩展。
客户端：是。
回滚：分 E-a/E-b/E-c 三次交付，各自可回滚。
风险：E4 改 claim 逻辑（系统心跳）；E8 改上下文（影响所有对话）。

---

## 六、阶段 F：Capability 与 Observation

前置：D、E。

| # | 交付 | 状态 |
| --- | --- | --- |
| F1 | `ToolSpecification` 元数据扩充 | PROPOSED |
| F2 | `tool_selection` 由注册表派生 | PROPOSED |
| F3 | 节点能力服务端校验 | PROPOSED |
| F4 | 环境 Observation（仅在有第二消费方时） | FUTURE |
| F5 | Observation 只读注入 | FUTURE |
| F6 | Observation → Memory | FUTURE |
| F7 | Session 评估 | FUTURE |

注意：**Task Step Observation 在阶段 C 已交付，不属于阶段 F。**

验收：新增能力只改注册表一处；节点未声明能力被拒；观察有写入预算与保留期；观察不变成"Echo 说过的话"。

迁移：若有 F4，则新增表。
客户端：无。

---

## 七、阶段 G：远期预留

| 能力 | 触发条件 |
| --- | --- |
| Session（游戏） | 真实游戏需求或第二个持续交互消费者 |
| 抖音/B站入站 | 明确立项 |
| VM 强隔离 | 需要边界承诺 |
| 多实例部署 | 需要水平扩容（届时取消机制已按多实例设计） |
| 拆 Gateway/Runtime | ADR-014 三条之一 |
| 统一 Skill 层 | Step 稳定后出现重复流程 |

---

## 八、任务属性总表（阶段 A 全量）

| # | 任务 | 优先级 | 前置 | 并行 | 迁移 | 客户端 | 回滚 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A4 | Run 状态机（不含租约） | P0 | — | 否 | 加列（`agent_runs`，不加租约） | 无 | 代码 |
| A1 | Fencing 代次与三字段 | P0 | A4 | 否 | 加列（3 张 claim 表，7 个字段，含迁移辅助） | 无 | 含数据回滚 |
| A2 | sending 回收/unknown | P0 | A1 | 与 A3 | 状态 CHECK | 无 | 代码 |
| A3 | 投递独立调度 | P0 | A1 | 与 A2 | 无 | 无 | 代码 |
| A5 | 偏好全路径 | P0 | A1 | 可与 A6 | 无 | 是 | 代码 |
| A6 | visibility 过滤 | P0 | — | 可与 A5 | 无 | 无 | 代码 |
| A8 | 渠道信号结构化 | P1 | A6 | 是 | 无 | 无 | 代码 |
| A7 | 微信图片落库 | P1 | — | 是 | 约束 | 是 | 代码 |
| A10 | 设备凭据（S1） | P0 | — | 是 | 可能加表 | 桌面 | 不建议 |
| A11 | 主动工具权限（S2） | P0 | A13（部分） | 部分 | 可能加配置 | 可能 | 不建议 |
| A12 | 文件与执行边界（S3） | P0 | — | 是 | 无 | 无 | 不建议 |
| A13 | 不可信内容（S4） | P0 | — | 是 | 无 | 无 | 不建议 |
| A9 | 观察默认授权 | P1 | A11 | 否 | 可能加表 | 桌面 | 不建议 |

### 建议开工顺序（v2.1.1 修正）

| 批次 | 任务 | 完成后的门 |
| --- | --- | --- |
| 第 1 批（串行） | A4 → A1 | 可靠性地基 |
| 第 2 批（并行） | A2、A3、A6、A12、A13 | A-1 + A-2 可用；S3/S4 就绪 |
| 第 3 批（并行） | A5、A8、A7、A10 | A-2 收口；S1 就绪 |
| 第 4 批 | A11（依赖 A13 的标记）→ A9（依赖 A11） | S2/A9 就绪 |
| 门 1 | A-1 + A-2 全部通过 | **可进 B** |
| 门 2 | B7 + S3 + S4 通过 | **可进 C** |
| 门 3 | C + S1 + S2 + A5 + A9 通过 | **可进 D** |

**说明**：

- A-3 的 S1/S2/A9 与 B、C 可以并行推进，**不需要等它们才能进 B/C**（v2.1 的写法错误地让它们阻塞 C）。
- 但它们**必须在 D 之前全部通过**，这是不可谈判的。
- **A11 与 A13 的依赖**：A13 提供 `untrusted` 标记，A11 的完整拦截依赖它；A11 的"外发白名单 + 偏好全路径"可以先做。建议 A13 与 A11 并行启动，A11 的拦截部分等 A13 完成。

---

## 九、验收纪律

- 每阶段结束运行 `python -B scripts/check_architecture.py` 与相关后端测试。
- 影响客户端时执行 Flutter/Harmony 适用检查。
- 数据库迁移必须有备份、可回滚、先加列后加约束。
- 如实报告运行/通过/失败/跳过/未验证。
- 每阶段结束同步更新规范状态与本文进度。
- **进入 C 前必须通过 S3、S4；进入 D 前必须通过 S1、S2、A5、A9。**
- **不得为了让 Task 层尽快开工而跳过 S3、S4；也不得为了让自主任务尽快上线而跳过 S1、S2。**
- **S1–S4 未全部通过前，不得为 `origin='autonomy'` 开放任何 outbound/exec 能力。**

---

*本路线图未经批准。批准前只允许只读检查与文档修订。*
