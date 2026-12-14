# Echo 工程实施记录

用途：记录工程阶段的进度、已批准决策与实施偏差。**不重写冻结的架构规范**；架构依据仍以《规范 v2.1.3》《路线图 v2.1.3》《ADR v2.1.3》为准。

---

## 一、已批准的决策

| 编号 | 内容 | 状态 |
| --- | --- | --- |
| T1 | 批准《Echo 后端架构与代码规范 v2.1.3》T1 表格所列 ADR 的技术架构、技术方案与安全底线 | ✅ 已批准（不包含 T2–T10） |
| T3 | 开发顺序选择 B：可靠性与安全优先，Task 层置后 | ✅ 已批准 |

**未批准、不得扩大解释**：T2、T4、T5、T6、T7、T8、T9、T10。批准 T1 不授予自主创建任务、向第三人发送消息或观察设备的产品权限。

---

## 二、阶段进度

| 阶段 | 任务 | 状态 | 说明 |
| --- | --- | --- | --- |
| A-1 | A4 Run 状态机（不含租约） | ✅ **已独立验收（PASS）** | 见 `doc/A4_IMPLEMENTATION_REPORT.md`；独立验收记录见 `doc/review/A4_INDEPENDENT_REVIEW_ACCEPTANCE*.md` |
| A-1 | A1 Fencing 与三字段迁移 | ✅ **完成，独立审查 PASS，已提交 Push（`28c2dd4`）** | 见 `doc/A1_IMPLEMENTATION_REPORT.md`；迁移演练见 `doc/A1_MIGRATION_REHEARSAL.md` |
| A-1 | A2 `sending` 回收与 `unknown` | ⬜ 未开始 | — |
| A-1 | A3 投递独立调度 | ⬜ 未开始 | — |
| A-2 | A5/A6/A7/A8 | ⬜ 未开始 | — |
| A-3 | A10/A11/A12/A13/A9 | ⬜ 未开始 | 安全门槛 |

---

## 三、A4 实施记录（2026-12-13）

### 3.1 范围

只做 A4：Run 状态机、取消、心跳、预算、执行归属、启动收敛。未提前实施 A1/A2/A3/Task/自主入口。

### 3.2 关键决策（实施中发现、需要留痕）

| # | 决策 | 理由 | 影响 |
| --- | --- | --- | --- |
| D1 | `completed + error_code` → `completed` 且落库 `error_code=NULL` | 若判 failed 会改变 letters/proactive 依赖的 `== FAILED` 产品判断 | 降级原因只进日志；如产品需要可查询，后续加 `degraded_reason` |
| D2 | `timed_out` / `blocked` 状态支持但不自动映射 | 规范不足以确定既有超时的产品语义；不臆造 | 现有超时仍记 `failed` |
| D3 | `owner_ref` 只覆盖异步 `chat_turn` 路径 | 同步路径没有 turn 行，proactive job 无 run_id 关联 | 无归属 Run 用 6 小时保守阈值收敛 |
| D4 | 取消探测直接查 DB（同步） | 与既有 `record_tool_call` 一致；DB 是事实源 | 每次工具前后一次轻量 SELECT |
| D5 | 不给 `agent_runs` 加任何租约字段 | v2.1.3 §1.4 R1；租约归 claim 型表 | 收敛依据是所属队列状态，不是 heartbeat |

### 3.3 验证记录

| 项 | 命令 | 结果 |
| --- | --- | --- |
| A4 专项 | `pytest tests/test_agent_run_state.py tests/test_agent_run_repository.py -q` | 24 passed |
| agent feature | `pytest tests/test_agent_feature.py -q` | 64 passed |
| 全量后端 | `pytest Echo-backend/tests -q` | 752 passed, 8 skipped |
| 架构检查 | `python -B scripts/check_architecture.py` | passed |
| ruff（忽略既有 E501） | `ruff check --ignore E501 <修改文件>` | passed |
| 存量库迁移演练 | 隔离库旧结构 → 新 schema | 3 行保留、0 失败、CHECK 生效 |

### 3.4 数据库

- 只在隔离库演练：`echo_a4_test`、`echo_a4_test_legacy`；
- 未连接生产库（`42.193.236.243`），未执行生产迁移；
- 迁移脚本：`scripts/sql/a4_agent_run_state.sql`；
- 迁移前备份：`backups/a4_agent_runs_backup_20261213.json`。

### 3.5 未完成/风险

- 真实进程 kill 测试未做（需完整服务）；
- `owner_ref` 未覆盖同步路径；
- 工具超时（150–340s）> Run 预算（45s）问题已报告、未修（属 Task 层承接范围）；
- `agent_tool_calls` 存全量参数的审计问题未处理。

### 3.6 独立审查修复（2026-12-13）

独立审查判定 **FAIL**（F01–F12）。处理结果：

| 编号 | 处理 |
| --- | --- |
| F01 恢复覆盖不全 | 游标分页扫完 + 60s 周期复查 + 归属比对 run_id |
| F02 取消未接通 | `clear_context` → `cancel_runs`；进度回调后/最终补答前重检 |
| F03 身份证据 | 租约过期返回 None；不用 heartbeat 当年龄 |
| F04 异常逃逸 | `start` 后全段收束，含 `CancelledError` |
| F05 值域 | 仓储拒绝非法终态/空原因 |
| F06 降级/输家 | 降级日志；CAS 失败读回事实并放弃本地交付 |
| F07 工具超时 | **未实施，方案待用户确认** |
| F08 proactive 归属 | 透传 job 归属 + 探针支持 |
| F09 收敛写入 | `mark_reaped` 保留进度与心跳；异常隔离 |
| F10 测试 | 补双连接竞争/非法值/分页/取消链路；独立 SQL 未执行（无 psql） |
| F11 状态语义 | 取消步数已记；timed_out/blocked 仍待确认 |
| F12 分层 | 归属查询下移到 infrastructure，public 仅 re-export |

修复后验证：A4 专项 41 passed；agent feature 71 passed；全量 **776 passed, 8 skipped**；架构检查 passed；ruff（忽略既有 E501/SIM108）passed。

### 3.6.1 第二轮复核修复（2026-12-13）

复核指出 F01/F02 共同根因：`chat_turn_jobs.agent_run_id` 只在 Turn 完成时写入，Run 执行期间为空，恢复探针无法区分新旧执行。

**修复**：Run 创建后立即绑定 Turn（`bind_turn_run` + `AgentTurn.on_run_started`）：

- 绑定成功 → `agent_run_id` 即当前 Run；新 claim 绑定新 Run 后，旧 Run 在下一轮复查被收敛；
- 绑定失败（Turn 已取消/被回收）→ 立即 `cancel(owner_unavailable)`，零模型/工具调用；
- 绑定回调异常 → 只记日志，不误杀。

**新增复验测试（真实隔离库）**：绑定记录、新 claim 收敛旧 Run、Turn 取消收敛、租约过期不误判、`clear_context → cancel_runs` 端到端、绑定失败中止。

### 3.6.2 第三轮复验修复（2026-12-13）

复验 RETEST_02 仍判 FAIL，集中在绑定异常与重领时序。修复：

| 项 | 修复 |
| --- | --- |
| F01-A 新 Run 被提前收敛 | `owner_bound_at` 可见性：未绑定 + 宽限期内保留，超窗才失效 |
| F01-B 迟到绑定覆盖新归属 | 绑定校验 `attempt_count` + 未过期租约 |
| F02-A 绑定异常仍执行 | 异常即 `failed/owner_binding_failed`，零模型零工具 |
| F02-B 取消不同步 | `is_owner_cancelled` 注入 Turn 权威取消事实 |
| F11 取消步数 | `update_cancelled_progress` 只增不减补记 |

修复后：全量 **781 passed, 8 skipped**；架构 passed；ruff passed；旧库迁移演练 0 失败。

**仍未做**：F10 独立 psql/旧库/失败回滚/真实进程重启（需授权实例）；工具执行中途暂停再走真实清空入口的时序用例（当前用端到端 + 单测组合覆盖）。

### 3.6.3 方案 B 两阶段启动（2026-12-13）

用户批准方案 B 并要求修订为可验证的两阶段启动协议。实施要点：

- **绑定前置于创建**：Worker 预生成 `run_id`，claim 的单条 UPDATE 原子写入 `agent_run_id`；随后才创建 `agent_runs`；
- **启动确认**：队列 running + 指向本 Run + 领取身份一致 + 租约有效，任一失败零模型零工具；
- **删除时间推断**：`owner_bound_at`、60s 宽限、`reaped_orphan` 全部移除；恢复器只读队列行；
- **Proactive 对称**：新增 `agent_run_id` 列与独立 `job_run_owner_state`，保留自己的重试语义；
- **幂等**：`start` 用 `ON CONFLICT (run_id)` + owner 校验；不确定提交用原 ID 查回或重试；
- **取消**：`owner_check` 四条件在循环头/工具前后/最终补答前检查，协作式停止。

验证：全量 **778 passed, 8 skipped**；架构 passed；ruff passed；旧库迁移演练 0 失败；10 项必验 10/10（含挂起工具 + 真实 `clear_context`）。

### 3.6.4 第五轮复验修复（2026-12-13）

复验 FAIL 四项，全部处理：

| 项 | 修复 |
| --- | --- |
| P0 旧 Worker 完成覆盖新绑定 | `complete_turn` 加锁校验 `attempt_count` + `agent_run_id`；`fail_turn`/`reschedule_turn` 同样加领取条件 |
| P1 普通 Proactive 绕过归属 | 非 Goal 分支补齐 `run_id`/`claim_attempt`/`owner_check`；`suppress_job`/`defer_job_to` 加领取条件 |
| P1 空库初始化顺序 | 增量 ALTER/索引移到所有 CREATE 之后；空库演练 0 失败 |
| P2 模型超时重试 | 重试前复查归属；Run 状态读取失败保守停止 |
| 验收 | 集成测试改为直接调用生产探针 |

验证：全量 **780 passed, 8 skipped**；架构 passed；ruff passed；空库初始化 0 失败；旧库升级 0 失败。

### 3.6.5 交付前自核验（2026-12-13）

用户指出交付前未按审查视角自检。补做系统性重扫，发现 4 处同类遗留（`fail_job` 两分支、`persist_delivery`、`schedule_inactive`）并修复；另确认 `mark_delivery_failed`/`claim_delivery_retry_turn`/`mark_delivery_completed` 无业务调用方（未接线遗留）。

验证：全量 **781 passed, 8 skipped**；ruff passed；架构 passed；空库初始化 0 失败；旧库升级 0 失败；新增 `test_old_claim_cannot_suppress_new_claim`。

自核验清单已写入 A4 报告 §13.6，后续每轮执行。

### 3.7 待用户确认

1. **F07 预算方案**：已提交受影响清单（45s 预算下 **21 个工具**超时，最长 340s）。建议 A+D（默认 120s + 超预算工具标记 Task 承接），**未实施**；
2. **F11 状态语义**：建议只把"确定耗尽 Run 总预算"映射 `TIMED_OUT`，`BLOCKED` 留给整 Run 门禁；需确认 letters/proactive 消费者行为；
3. **F10 独立 PostgreSQL 验收**：需要用户授权的可写临时实例；当前只用本地隔离库。
4. 以上确认后复验，通过才进入 A1。

---

## 四、下一步（等待用户确认）

1. 用户验收 A4；
2. 确认后进入 A1：Fencing 三字段迁移（先隔离库演练，双 worker/崩溃/僵尸写入测试）；
3. A1 之前不碰生产库。

---

## 五、A1 实施

### 5.1 A1-1 Schema 与启动门禁（2026-12-13）

用户批准 A1 并追加 P0：新代码启动必须确认迁移完成标记；旧库不得被启动期自动 DDL 绕过迁移与备份。

| 项 | 实施 |
| --- | --- |
| 三张 claim 表 | 各 +7 列：`lease_generation`、`recovery_count`、`max_recoveries`、`legacy_status`、`legacy_claim_count`、`counter_migration_version`、`attempt_count_known`；`attempt_count` 语义变更（本轮仅结构） |
| `outbound_deliveries` | 建表 CHECK 允许 `unknown`（为迁移收敛 `sending→unknown` 铺路） |
| 迁移登记 | `schema_migrations(version, applied_at)`；常量 `a1_fencing_counters_v1` / `a1_fencing_counters_v1_in_progress` |
| 启动预检 | 全新库 → 初始化并写完成标记；旧库无登记 → `MigrationRequiredError`；`_in_progress` → `MigrationInProgressError`；已迁移 → 幂等放行。预检先于任何 DDL |
| 旧库保护 | 旧库未迁移时启动不会补列、不会创建登记表；`init_db` 拒绝 |
| 新库路径 | `init_db()` 直接建新结构并写标记；`scripts/init_postgres_schema.py` 改走同一门禁，只用于全新库 |
| 启动失败 | `main.lifespan` 捕获 `SchemaStartupError`，记录可读错误后拒绝启动 |

验证：`test_postgres_schema.py` 12 项、`test_a1_schema_startup.py` 7 项（临时隔离库）全过；A4 集成 35 项通过；chat/proactive/agent 相关 127 项通过；架构检查 passed。

**未做**：迁移脚本与演练（A1-2）；仓储/Worker 的 generation/租约改造（A1-3 起）。

### 5.2 A1-1 审查修复（2026-12-13）

独立审查判 FAIL，两条 P1 均为启动门禁误判：

| 项 | 误判 | 修复 |
| --- | --- | --- |
| P1-A | 三张 claim 表都不存在时只查登记表记录；已有 `users` 数据、尚未引入 claim 表的历史库被判为 `new_database`，会执行初始化 DDL 并写 A1 标记 | 新库初始化仅允许在完全空白库：无 claim 表且无 `users`/`conversations`/`chat_messages`/`agent_runs`；有业务表 → `MigrationRequiredError` |
| P1-B | 存在完成标记即返回 `migrated`，不校验结构；缺表、缺列或旧 5 态投递约束仍会启动并执行 DDL | `migrated` 分支只读校验：三表存在、七列类型匹配、`outbound_deliveries` 的 status CHECK 允许 `unknown`；不符抛 `SchemaStructureMismatchError` |

新增测试：`test_a1_schema_startup.py` 由 7 项增至 12 项（业务表旧库拒绝、缺表、缺列、列类型错、旧 CHECK 五种结构不符均拒绝）。定点复验覆盖审查者的两条复现路径。

验证：Schema/门禁 24 项、A4 集成 35 项、相关 8 文件合计 231 项通过；架构 passed；ruff 新增行通过。

**未做**：迁移脚本与演练（A1-2）。

### 5.3 A1-2 迁移工具（2026-12-13）

| 项 | 实施 |
| --- | --- |
| 迁移核心 | `db/a1_fencing_counters.py`：`preflight → add_columns → gate → snapshot → backfill → converge → verify → mark_done`；`_in_progress` 窗口标记；有效租约 drain 等待；行级 `counter_migration_version` 断点续跑；`verify` 只读校验；`rollback` 恢复旧计数与旧状态 |
| 模块路径 | `db/migrations` 是架构脚本禁止恢复的历史兼容目录，迁移模块落在 `db/a1_fencing_counters.py`（架构检查通过） |
| CLI | `scripts/migrate_a1_fencing_counters.py`：停服确认、隔离白名单、`--stop-after`、`--rollback`、`--verify-only`、`--no-wait-for-drain`、`--dry-run`；退出码区分 stopped/drain-timeout/blocked/error |
| 隔离演练 | `scripts/rehearse_a1_migration.py`：正常迁移、重复执行、snapshot/backfill/converge 三种中断续跑、回滚、有效租约阻断、新代码行门禁，共 8 个场景；证据写入 `doc/A1_MIGRATION_REHEARSAL.md` |
| 测试 | `tests/test_a1_migration.py` 12 项：映射、幂等、三种中断、回滚、租约阻断、过期租约、新代码门禁、`_in_progress` 启动阻断、`unknown` CHECK |

验证：迁移测试 12 项、相关 9 文件 **243 项**通过；隔离演练 **8/8 PASS**；架构 passed；ruff 新增文件 passed。

**未做**：Chat/Proactive/Outbound 仓储与 Worker 的 generation/租约回写改造（A1-3 起）；生产迁移。

### 5.4 A1-2 审查修复（2026-12-13）

独立审查 FAIL（1 P0 + 3 P1），全部修复：

| 项 | 问题 | 修复 |
| --- | --- | --- |
| P0 | `--rollback` 按 `counter_migration_version>0` 更新，会清零新代码行（version=3、legacy_status NULL）的计数 | 回滚前检测新代码行并拒绝；只处理 `legacy_status IS NOT NULL` 的历史行；CLI 回滚同样要求 `--confirm-service-stopped` |
| P1 | 收敛后回滚恢复 `running` 但租约仍为 NULL，旧 Worker 无法回收，任务卡死 | 回滚恢复 `running` 时写入已过期租约（`NOW()-1s`）；补"收敛后回滚"测试 |
| P1 | 同 schedule 的两条过期任务收敛时 `scheduled_for=NOW()` 撞唯一约束，迁移停在 version=2 | 收敛保留原 `scheduled_for`（已到期即可被领取），不再统一改时间 |
| P1 | verify 与 mark_done 之间可插入回滚；行数漂移不会被发现 | 迁移/回滚共用 `pg_advisory_lock` 串行；verify 与完成标记同一事务；verify 逐表对比 preflight 行数基线 |

验证：迁移测试 **17 项**通过；隔离演练 **11/11 PASS**（新增收敛后回滚、双 schedule、新代码行回滚门禁）；架构 passed；ruff passed。

**未做**：Chat/Proactive/Outbound 仓储与 Worker 的 generation/租约回写改造（A1-3 起）；生产迁移。

### 5.5 A1-2 行数基线持久化修复（2026-12-13）

复验 BLOCK：行数校验失败后直接重跑，preflight 会把缺行后的数量重新记为基线，最终写入完成标记并放行启动门禁。

| 项 | 修复 |
| --- | --- |
| 基线持久化 | 新增迁移工具内部状态表 `a1_migration_state`；首次进入窗口时把三表行数基线与 `_in_progress` 写在同一事务 |
| 续跑复用 | 存在 `_in_progress` 时读取持久化基线；基线缺失 → 拒绝续跑，不得回退为当前行数 |
| 完成/回滚清理 | mark_done 与 rollback 在同一事务删除 `_in_progress` 与基线 |
| 校验 | verify 始终与持久化基线逐表对比；首次运行与任意次重跑都在缺行时拒绝写完成标记 |

验证：迁移测试 **19 项**通过（新增首次运行内漂移、重跑仍拒绝）；隔离演练 **12/12 PASS**（新增行数漂移场景）；相关全量测试通过；架构/ruff passed。

**未做**：Chat/Proactive/Outbound 仓储与 Worker 的 generation/租约回写改造（A1-3 起）；生产迁移。

### 5.6 A1-3 Chat 全链路 Fencing（2026-12-13）

| 项 | 实施 |
| --- | --- |
| claim | `claim_due_turn` 只 +`lease_generation`，不再 +`attempt_count`；领取条件加 `attempt_count<max_attempts AND recovery_count<max_recoveries`；先收敛耗尽 queued 行 |
| 回收 | 租约过期只 +`recovery_count`（崩溃不消耗业务预算）；达 `max_recoveries` 落 `failed/recovery_exhausted` |
| 回写 | `complete_turn` / `fail_turn` / `reschedule_turn` / `bind_turn_run` / `turn_run_owner_state` 全部改为 generation + 租约有效性 CAS；complete/fail +`attempt_count` 且 `attempt_count_known=TRUE`；让位不计数 |
| 投递 | `claim_delivery` 只 +generation；delivered/retry/failed/completed 全部 +generation +租约 CAS；delivered/retry 在尝试结束时 +`attempt_count` |
| worker | `process_turns` 传递 `turn.lease_generation` / `delivery["lease_generation"]`；A4 `claim_attempt` 参数名暂留、值改为 generation（A1-5 统一收口） |
| 测试 | 新增 `test_a1_chat_fencing.py` 11 项（claim/owner/旧 generation/过期租约/崩溃恢复/恢复上限/业务失败/让位/投递）；A4 集成断言同步 |

验证：10 个相关测试文件 **261 项 passed**；架构 passed；ruff 新增行 passed。

**未做**：Proactive 全链路（A1-4）；A4 接口正式改名（A1-5）；生产迁移。

### 5.7 A1-3 审查修复（2026-12-13）

独立审查 BLOCK（3 P1 + 2 P2），全部修复：

| 项 | 问题 | 修复 |
| --- | --- | --- |
| P1 | `complete_turn` 等行锁期间租约过期，`NOW()` 事务内固定仍允许完成 | 拿到行锁后用实际时钟复核租约；最终 UPDATE 用 `clock_timestamp()`；chat 仓储所有租约比较统一实时时钟；补跨过期点锁等待测试（无消息残留） |
| P1 | 旧 owner 回写失败后仍发布 `chat.turn.failed` / `chat.typing.stopped` | 失败事件以 `fail_turn` 成功为前提；`typing.stopped` 仅在本次领取完成/失败成功时发布；补事件集断言 |
| P1 | Outbound 租约过期后仍发起渠道调用 | 新增 `delivery_claim_is_live`，渠道调用前复核 status/generation/有效租约；补"读取后过期零渠道调用"测试 |
| P2 | 新 outbound 行未写 `attempt_count_known` / `counter_migration_version` | INSERT 显式写 TRUE / 3；补合同测试 |
| P2 | `mark_delivery_failed` 接受过期 running 行 | completed 行保留 generation 校验；running 行要求有效租约 |

验证：10 个相关测试文件 **266 项 passed**；架构 passed；ruff 新增行 passed。

**未做**：Proactive 全链路（A1-4）；A4 接口正式改名（A1-5）；生产迁移。

### 5.8 A1-3 二次审查修复（2026-12-13）

复验 BLOCK：`fail_turn` / `reschedule_turn` / `mark_delivery_delivered` 的单条 UPDATE 在等行锁期间租约过期后仍提交；把谓词换成 `clock_timestamp()` 也不能保证在取得行锁后求值。

| 项 | 修复 |
| --- | --- |
| 锁顺序 | 上述三个方法及同类 `bind_turn_run`、`mark_delivery_retry`、`mark_delivery_completed`、`mark_delivery_failed` 全部改为 `SELECT ... FOR UPDATE` → 校验状态/generation/租约 → `UPDATE`；UPDATE 只按主键写，不再依赖租约谓词 |
| 租约复核 | 行锁取得后同时校验数据库 `clock_timestamp()` 与进程实际时钟；失败返回 False，原状态/计数不变 |
| 复验测试 | 新增 3 项：持锁跨过租约到期点后 `fail_turn` / `reschedule_turn` / `mark_delivery_delivered` 均拒绝且计数不变；有效租约正常写入由既有用例覆盖 |

验证：10 个相关测试文件 **269 项 passed**；架构 passed；ruff 新增行 passed。

**未做**：Proactive 全链路（A1-4）；A4 接口正式改名（A1-5）；生产迁移。

### 5.9 A1-3 三次审查修复（2026-12-13）

复验 BLOCK：Worker 时钟落后 PostgreSQL 500ms 时，`SELECT ... FOR UPDATE` 的 `lease_valid` 仍可能在等锁前求值，失败/重排/投递成功/投递重试四条路径仍能在租约过期后写入。

| 项 | 修复 |
| --- | --- |
| 最终校验 | 七个 owner 回写方法的最终 `UPDATE` 全部补回 `lease_expires_at > clock_timestamp()` 谓词；此时行锁已由前一步 `SELECT ... FOR UPDATE` 持有，谓词在持锁后求值 |
| 判定顺序 | `SELECT` 的 `lease_valid` 与进程时钟只作早期拒绝；数据库最终 UPDATE 是唯一准入依据，不依赖 Worker 时钟 |
| 复验测试 | 新增 4 项：模拟 Worker 时钟落后 500ms + 真实行锁等待跨过 DB 到期点，`fail_turn` / `reschedule_turn` / `mark_delivery_delivered` / `mark_delivery_retry` 均拒绝且计数不变；有效租约正常路径由既有用例覆盖 |

验证：10 个相关测试文件 **273 项 passed**；架构 passed；ruff 新增行 passed。

**未做**：Proactive 全链路（A1-4）；A4 接口正式改名（A1-5）；生产迁移。

### 5.10 A1-4 Proactive 全链路 Fencing（2026-12-13）

| 项 | 实施 |
| --- | --- |
| claim | `claim_due_job` 只 +`lease_generation`；领取条件加 `attempt_count<max_attempts AND recovery_count<max_recoveries`；耗尽行先收敛 |
| 回收 | 租约过期只 +`recovery_count`；达上限落 `failed/recovery_exhausted`；不改 `scheduled_for`（避免同 schedule 唯一冲突） |
| 回写 | `suppress_job` / `defer_job_to` / `fail_job` 改为「SELECT FOR UPDATE → 校验 generation/租约 → 最终 UPDATE 带 `clock_timestamp()`」；suppress/fail +`attempt_count` 且 known；defer 不计数 |
| 交付 | `persist_delivery` SELECT 校验 generation/租约；succeeded 与 schedule_inactive 分支 +`attempt_count`；最终 UPDATE 用数据库时钟复核 |
| 新建/复活 | `_insert_job` 新行写 known=TRUE/version=3；ON CONFLICT 复活重置 `attempt_count/recovery_count` 并置 known=TRUE |
| worker | 全部回写传 `job.lease_generation`；补齐两处 quiet_hours `defer_job_to` 的 generation |
| 测试 | 新增 `test_a1_proactive_fencing.py` 15 项（claim/owner/旧 generation/过期租约/崩溃恢复/恢复上限/业务失败/让位/僵尸收敛/persist/锁等待+时钟偏差）；A4 proactive 断言更新 |

验证：11 个相关测试文件 **288 项 passed**；架构 passed；ruff 新增/修改行 passed。

**未做**：A4 接口正式改名（A1-5）；A1-6 整体集成与交付；生产迁移。

---

*本记录只追加进度与决策，不修改已冻结的架构文档。*
