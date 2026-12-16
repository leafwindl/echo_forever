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
- **A12 / S3**：**仅完成现状审查、技术方案（v3 响应复验的 A12-D01 微信桥路由冲突）与可行性实测，未实施代码，待用户确认 ADR-038，设计待定点复验**。Windows 11 本机隔离测试证实 AppContainer 可落地：子进程 `TokenIsAppContainer=1`、普通用户可读测试文件而 AppContainer 读取 denied 目录被拒、写 denied 被拒、allowed 目录可读、临时 AppContainer 清理成功；其余场景（符号链接、`exec` 间接访问、子进程继承、网络出口、删除/覆盖授权、一次性授权通道等）**未验证**；现状 11 项实现均 FAIL/未验证。v3 依据代码现状把微信桥发送（`send_wechat_delivery`/`send_wechat_text`/`computer_wechat_send` 等）、贴纸准备（`_prepare_sticker_file`）、桥读取归类为 **Echo VM 内具体操作**（`owner_type="echo"`，请求访问节点自身 `127.0.0.1:8765`，贴纸目录 `C:\EchoComputer\images`），不再误归宿主 `exec`；新增服务端声明 `DesktopOperation` 静态映射与显式 `operation` 贯穿 `DesktopService`/`DesktopNodeHub`/`remote_command`/节点协议（`wechat_bridge.send`、`wechat_bridge.sticker_prepare`、`echo_vm.shell` 三者分离，不按 `action` 分派），节点必须声明 echo/echo_vm/wechat_bridge 能力并通过部署核验；宿主节点拒绝桥操作、VM 离线不回退；若未来迁宿主须另立方案。部署事实（桥源码不在仓库）需部署侧确认，未验证。方案其余见 [A12_SECURITY_DESIGN.md](A12_SECURITY_DESIGN.md)。
- **A13 / S4**：**现状审查与技术方案（v2 响应 A13-D01/D02/D03）经 Codex 复验设计 PASS；未实施代码，实施审查 BLOCKED，待用户确认 ADR-031**。现状无数据级 `untrusted` 标记/来源追踪/程序化门禁（`ModelToolLoop._tool_result_message` 仅写 status/result/error_code；`ToolExecutor` 仅按模式/次数/参数校验），网页/微信/OCR/截图描述等均无标记，现有防护仅 System Prompt 提示。方案：Domain 信任模型与来源（新工具/未分类结果默认 `untrusted`）、工具结果结构化 `trust=untrusted` 标记并贯穿上下文（当前入站/跨轮历史/摘要/context_notes/附件/A6 事实同源传递，未知默认受限）、同轮 untrusted 来源在场时高风险外发/执行/设备工具 fail-closed、用户可信通道的一次性授权放行（绑定服务端规范化完整具体副作用摘要，短有效期、原子单次消费，参数变化/重放/跨 Run 拒绝）、统一 `EffectPolicy` 覆盖 ToolExecutor 之外应用层副作用（含 `GenerateChatReply.prepare` 提醒快路径 `create_schedule`，拒绝时零调用）、工具面与 `proactive` 注册不扩张、≥3 类提示注入及跨轮回放/授权绑定回归测试设计。详见 [A13_UNTRUSTED_CONTENT_DESIGN.md](A13_UNTRUSTED_CONTENT_DESIGN.md)。
- **范围确认**：未改规范/ADR 正文与 ADR 状态；未跑真实微信桥/APP SSE 设备验收；未连接生产库/生产迁移；未 Push、未合并 main。阶段门槛不变（S3/S4 未通过，C 阶段仍被阻断）。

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
- **涉及**：`computer_tools`（exec/launch/文件操作）、`desktop_tools`、`desktop/domain/rules.py`、宿主执行账户配置。
- **交付**：
  1. 明确宿主与 Echo VM 的**两套执行边界**（VM 自由、宿主默认不开放任意 Shell）；
  2. 授权目录白名单（能力声明 `allowed_roots`）；
  3. 路径规整后校验，防 `..`、符号链接逃逸、目录逃逸；
  4. 读取与写入权限分开；
  5. 删除/覆盖需明确授权；
  6. **执行层隔离（v2.1.2 修正技术定位）**：宿主侧以 **AppContainer（或等价 OS 级强制隔离）为主机制**，受限账户/Token 配合，Job Object 仅做进程树与资源限制，命令白名单为可选补充；
  7. 子进程继承约束与网络出口约束（防止下载执行绕过）；
  8. **产品边界**：Agent 自主执行默认无任意 Shell；用户明确授权的一次性操作可走受控执行通道；自主任务不得继承用户手动权限。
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
  10. **隔离机制有效性证明**：文件访问被阻断的证据来自隔离机制本身（AppContainer/受限身份），**不是**"用了 Job Object"或"加了路径校验"；
  11. **用户授权通道可用**：用户显式授权的一次性命令能通过受控通道完成，且审计留痕。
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
