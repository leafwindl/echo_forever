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
| A-1 | A2 `sending` 回收与 `unknown` | ✅ **已通过 Codex 独立审查并由 DeepSeek Push（v5 提交 `c57c0f5`）** | 见 `doc/A2_A3_IMPLEMENTATION_REPORT.md` |
| A-1 | A3 投递独立调度 | ✅ **已通过 Codex 独立审查并由 DeepSeek Push（v5 提交 `c57c0f5`）** | 同上 |
| A-2 | A5/A6/A7/A8 | 🟡 **A5/A7/A8 实施完成，待 Codex 批次独立审查**（A5 `0cfb11a`、A8 `300d8b5`、A7 `d1762bf`） | 见 `doc/A_PHASE_2_CORRECTNESS_REPORT.md`；A-2 集成组合 `104 passed, 3 skipped`；全量 `927 passed, 4 failed（Windows AppContainer 环境）/ 153 skipped`；无 DB 迁移；未 Push |
| A-3 | A10/A11/A12/A13/A9 | 🟡 **A12 方案 v3 待定点复验；A13 设计 PASS、实施 BLOCKED（ADR-031 待用户确认）；ADR-038 待用户确认**；其余未开始 | 见 `doc/A12_SECURITY_DESIGN.md`、`doc/A13_UNTRUSTED_CONTENT_DESIGN.md`；仅方案与可行性实测，未实施 A12/A13 生产代码 |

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

---

## 六、A2 + A3 实施记录（2026-12-14）

授权：A2+A3 专项开工授权（只做 A2、A3，不重审/不修改已验收的 A4、A1，不扩大架构路线图批准范围）。详见 `doc/A2_A3_IMPLEMENTATION_REPORT.md`。

### 6.1 范围与要点

| 项 | 实施 |
| --- | --- |
| A2 状态机 | `outbound_deliveries` 七态 `pending/sending/submitted/delivered/unknown/retry/failed`；新库 CHECK 直接七态，旧库 `ensure_a2_delivery_status_check` 在 `init_db` 末尾幂等扩展 `submitted`（不改数据行、未重复 A1 的 `unknown` 迁移） |
| A2 入队 | `complete_turn` 为所有渠道（含 `app_chat`）创建 `pending` 投递记录，生成成功即入队；生成循环不再直接发布 `chat.delivery.created` |
| A2 reaper | `reap_expired_deliveries` 只扫租约过期的 `sending`：有回执标记 → `delivered`；无回执 + 渠道在幂等白名单且预算未耗尽 → `retry`（`recovery_count+1`、不消耗 attempt、`attempt_count_known=FALSE`）；其余 → `unknown`；`unknown` 不被领取、不被 reaper 改判，只接受 `ConfirmChatDeliveryReceipt` 明确回执转 `delivered` |
| A2 渠道能力 | 真实实现确认：`wechat`（微信桥无 operation_id/幂等键，`_run_remote_command` 仅解析 ok/失败）与 `app_chat`（进程内 SSE 队列）均不支持幂等重试；`CHANNEL_IDEMPOTENT_RETRY` 登记为 False，当前 `idempotent_retry_channels()==frozenset()`，生产 reaper 不会自动 retry |
| A2 submitted | APP SSE `ChatEventBroker.publish` 成功写入至少一个接收订阅队列后 `mark_delivery_submitted`（`delivered_at=NULL`）；零订阅者不记 submitted，`mark_delivery_retry(..., "app_sse_no_subscribers")`；投递异常/无确定未发出证据的失败 → `unknown`；仅显式 `RETRY`（未登记渠道、空内容）自动 retry |
| A2 可观测 | `UnknownDeliveryReport(count, oldest_since, longest_age_seconds)`；`public.get_unknown_chat_delivery_report()`；reaper 日志含回收计数与 unknown 数量/最长滞留 |
| A3 调度 | 生成循环 `run_chat_turn_loop`、投递 worker 池 `chat_delivery_max_concurrency`（默认 3）个 `_run_chat_delivery_worker`（`run_chat_delivery_loop`）、回收循环 `run_chat_delivery_reaper_loop` 各自独立 asyncio Task；投递异常与 reaper 异常互不影响 |
| A3 租约/退避 | 生成队列与投递队列各自领取、租约（`chat_turn_lease_seconds` / `chat_delivery_lease_seconds`）、轮询（`chat_worker_poll_interval_ms` / `chat_delivery_poll_interval_ms`）；投递 `mark_delivery_retry` 指数退避（`chat_delivery_retry_delay_seconds` 默认 30、`chat_delivery_retry_max_delay_seconds` 默认 600）；投递回写沿用 A1 `lease_generation` CAS |
| A3 资源 | 同步 PostgreSQL 调用统一经 `application/blocking.py: run_in_thread` → `features/chat/infrastructure/blocking.py: ThreadPoolBlockingRunner`（共享线程池 `chat_db_max_workers` 默认 4），生成与投递不阻塞事件循环；生成期 `owner_check` 经 async 闭包移到共享线程池，`GenerateChatReply`/`AgentTurnRuntime`/`ModelToolLoop` 支持 awaitable 回调；`GenerateChatReply` 的提醒写入事务（`create_schedule`，含 Turn 行锁复核）也经该共享线程池执行（`offload` 注入 `get_chat_blocking_runner()`）；reaper 使用专属单线程池 `get_chat_reaper_blocking_runner()`（`max_workers=1`），通过 `run_chat_reaper_db_call` 执行，不被共享池满载拖住；当前 `db/postgres_connection.py` 无连接池（每次查询独立建连），不新增连接池；APP publish 在事件循环直接执行 |
| A3 微信桥重试边界 | `_run_remote_command` 只在 `status == "desktop_offline"` 且无 `job_id`（`_select` 阶段离线，能确认尚未调用 `channel.send()`）时重试；`channel.send` 后节点在返回 `job_id` 前断线由 Hub 抛 `DesktopOutcomeUnknownError`（`desktop_outcome_unknown`）；已有 `job_id` 后或发送后回执丢失均不重发，投递层保守记 `unknown` |

### 6.2 新增文件与配置

- 新增：`Echo-backend/features/chat/domain/delivery.py`、`application/deliver_replies.py`、`application/reap_deliveries.py`、`application/blocking.py`、`infrastructure/blocking.py`、`Echo-backend/tests/test_a2_a3_delivery.py`、`doc/A2_A3_IMPLEMENTATION_REPORT.md`。
- 配置：`CHAT_DELIVERY_POLL_INTERVAL_MS`（默认 200，50–5000）、`CHAT_DELIVERY_LEASE_SECONDS`（默认 180，30–900）、`CHAT_DELIVERY_RETRY_DELAY_SECONDS`（默认 30，1–3600）、`CHAT_DELIVERY_RETRY_MAX_DELAY_SECONDS`（默认 600，1–3600）、`CHAT_DELIVERY_REAPER_INTERVAL_SECONDS`（默认 30，1–3600）、`CHAT_DELIVERY_REAP_BATCH_SIZE`（默认 50，1–500）、`CHAT_DELIVERY_MAX_CONCURRENCY`（默认 3，1–16）、`CHAT_DB_MAX_WORKERS`（默认 4，1–16）。

### 6.3 独立审查与修订

- v1 提交 `8a014af7e85a24ff57caa42da366228aa6a4093c`（A2+A3 首版实现、测试与报告），送 Codex 独立审查 → **BLOCK**：3 个 Blocker（B1 微信桥在 `job_id` 后重试越权；B2 APP 零订阅仍记 submitted；B3 同步 DB 调用阻塞事件循环导致投递轮询停顿、渠道挂起时 reaper 不能推进）与 FOLLOW-UP 建议。
- v2 定点修复（见报告 §7）：B1 微信桥仅在无 `job_id` 且提交前离线时重试；B2 `ChatEventBroker.publish` 返回是否写入至少一个订阅队列，零订阅者不记 submitted 而走 retry；B3 同步 DB 调用移到共享线程池、拆出独立 reaper 循环与投递 worker 池。未扩大范围，未改 A4/A1 已验收实现。
- v2 提交 `d366079e6108c32db211cbfc324054c7a88a76c3`，Codex 定点复审 **BLOCK**：B2 已关闭；B1 剩余“发送后、返回 job_id 前断线仍重发”（`DesktopOfflineError` 判据不足）；B3 剩余“生成期同步 `owner_check` 仍阻塞投递与回收”，且共享池 4 线程全占时 reaper 无法开始扫描。
- v3 定点修复（见报告 §7.2）：B1 新增 `DesktopOutcomeUnknownError`，Hub 在节点断线时对已发出 pending future 设该异常（不再误报 `DesktopOfflineError`）；`_run_remote_command` 只重试“选节点阶段离线”这一可确认尚未发送的分支，发送后回执丢失交由投递层记 `unknown`。B3 `owner_check` 改为 async 闭包经共享线程池查询，Agent/模型取消探针支持 awaitable 回调；reaper 使用独立单线程池（`get_chat_reaper_blocking_runner()` / `run_chat_reaper_db_call`），共享池满载不影响回收。未扩大范围，未改 A4/A1 已验收实现。
- v3 状态：等待 Codex 定点复审；尚未 Push。PASS 后由 DeepSeek Push；BLOCK 则继续修复产生新 Commit。
- v3 定点复审（Codex 对 `fc2d093`）**BLOCK**：微信重试边界、投递与回收独立性（含共享池满载时专属 reaper 池）均通过；新问题为异步归属检查返回旧“仍有效”后，在 await 恢复前完成的取消仍让旧 Run 启动工具/创建提醒（“先检查后写入”挂起窗口）。
- v4 定点修复（见报告 §7.3）：`agent_runtime.py` 抽出 `_state_stop_reason()`，`_owner_lost` 遇到 awaitable 挂起后在 `_is_cancelled` 中同步重读权威 Run 状态并判定，非 running 立即停止；`model_loop.py` 取消探针统一 async 并 await，保留原有检查点与同步回调兼容。`generate_reply.py` 提醒分支 `_reminder_owner_lost()` 挂起返回后再确认一次，`create_schedule` 写入边界新增 `claim_turn_id/claim_run_id/claim_lease_generation`，在 `postgres_repository.py` 内的同一事务、任何 INSERT 之前对 `chat_turn_jobs` 行 `FOR UPDATE` 校验状态、代次、绑定 Run 与租约，不满足抛 `ScheduleOwnerLostError` 回滚（零提醒、零 Job），应用层记录日志并转为 `RuntimeError`，不再落入 Agent 分支。
- v4 状态：等待 Codex 定点复审；尚未 Push。PASS 后由 DeepSeek Push；BLOCK 则继续修复产生新 Commit。
- v4 提交 `0b29a5392196e0a7b853739516bfa1445c3b5def`，Codex 定点复审 **BLOCK**：Agent 取消竞态与 A2 投递回归通过；提醒写入两处阻断——`_require_turn_claim` 在 `SELECT ... FOR UPDATE` 结果列计算 `lease_valid`，另一事务只持锁不改行时等锁前快照为 true，等锁跨过数据库到期点旧 Worker 仍可能写入 1 条提醒 + 1 个 Job；`GenerateChatReply.prepare()` 在事件循环同步调用带行锁的 `create_schedule()`，等锁期间投递与 Reaper 不推进。
- v5 定点修复（见报告 §7.4）：`postgres_repository.py::_require_turn_claim` 改为第一条 `SELECT ... FOR UPDATE` 只锁行读取状态/代次/绑定 Run，校验后再用独立语句 `SELECT (lease_expires_at IS NOT NULL AND lease_expires_at > clock_timestamp()) AS lease_valid` 复核租约（READ COMMITTED 每条语句新快照且本事务已持锁），否则抛 `ScheduleOwnerLostError("owner_lease_expired")`；`generate_reply.py` 的 `GenerateChatReply` 新增 `offload: BlockingRunner | None = None`（默认 `run_in_thread`），提醒的 `create_schedule` 包进 `await self._offload(_create_schedule)`，`container.get_generate_chat_reply_use_case` 注入共享 `get_chat_blocking_runner()`，保留 `ScheduleOwnerLostError` 先捕获转 `RuntimeError("reminder owner lost: ...")` 的语义。
- v5 状态：已新增隔离 PostgreSQL 真实行锁回归用例 2 例（`ReminderWriteBoundaryTests.test_lease_expiring_while_waiting_for_row_lock_creates_nothing`、`test_delivery_and_reaper_advance_while_reminder_write_waits_for_row_lock`）并更新共享 runner 断言；等待 Codex 定点复审；尚未 Push。PASS 后由 DeepSeek Push；BLOCK 则继续修复产生新 Commit。

### 6.4 测试结果（v3 最终代码）

- 专项：`tests/test_a2_a3_delivery.py`（30 例）+ `tests/test_async_chat_feature.py`（42 例）+ `tests/test_wechat_delivery.py`（19 例）+ `tests/test_agent_feature.py`（79 例）→ `170 passed, 2 warnings in 40.71s`（含隔离 PostgreSQL 的 A2/A3 集成用例；v2 历史：`test_a2_a3_delivery.py` + `test_async_chat_feature.py` 69 passed，`test_wechat_delivery.py` 17 passed）。
- 全量后端测试（v3 最终代码，本地隔离 PostgreSQL，`ECHO_A1_TEST_DATABASE_URL` 指向 `echo-a1-pg` 容器临时库）：`898 passed, 43 skipped, 27 warnings in 268.81s`，0 failed（v2 历史：891 passed, 43 skipped；skip：35 项 A4 DB 环境变量未设 + 8 项 speaker_lab 隔离实验室库未开启，均为既有 skip）。
- `python -B scripts/check_architecture.py` → `Architecture check passed`。
- 未做真实微信桥/真实客户端 SSE 设备验收；未连接生产库、未部署生产迁移；未改客户端代码。

### 6.5 测试结果（v4 最终代码）

- 新增 8 个用例：`test_agent_feature.py` 2 个（归属检查挂起后取消不再执行工具；有效归属正常执行）、`test_chat_feature.py` 3 个（提醒归属挂起后取消零创建；有效归属正常创建并传 claim 守卫；写入边界归属丢失不被吞）、`test_a2_a3_delivery.py` 3 个真实 DB 用例（`ReminderWriteBoundaryTests`：有效领取创建 schedule+job；取消 Turn 拒绝零写入；旧代次/过期租约/换绑 Run/缺 Turn 均拒绝零写入）。
- 相关回归（8 个文件，带 `ECHO_A1_TEST_DATABASE_URL`）：`224 passed, 1 warning in 103.11s`，0 failed。
- 全量后端测试（带 `ECHO_A1_TEST_DATABASE_URL`）：`906 passed, 43 skipped, 2 warnings, 211 subtests passed in 227.15s`，0 failed；skip 仍为 35 项 A4 DB 环境变量 + 8 项 speaker_lab 实验室库。
- `python -B scripts/check_architecture.py` → `Architecture check passed`。

### 6.6 测试结果（v5 最终代码）

- 新增 2 个隔离 PostgreSQL 真实行锁用例（`test_a2_a3_delivery.py::ReminderWriteBoundaryTests` 由 3 例增至 5 例）：等锁跨过数据库到期点零提醒零 Job；等锁期间投递与 Reaper 推进、释放后有效租约恰好一条提醒 + 一个 Job。另在 `A3ContainerWiringTests.test_chat_blocking_runner_is_shared_between_generation_and_delivery` 增加 `GenerateChatReply._offload is runner` 断言。
- 新回归用例定向运行（`-k "ReminderWriteBoundaryTests or shared_between_generation"`）：`6 passed, 29 deselected, 2 warnings in 18.81s`。旧代码对照：将 `_require_turn_claim` 替身为旧版合并 SELECT 查询后运行同用例 → `FAILED (failures=1)`（`AssertionError: None is not an instance of ScheduleOwnerLostError`，旧代码成功写入），证明新用例能捕获旧缺陷。
- 相关回归（3 个文件，带 `ECHO_A1_TEST_DATABASE_URL`）：`test_a2_a3_delivery.py`（35 例）+ `test_chat_feature.py`（44 例）+ `test_agent_feature.py`（81 例）→ `160 passed, 2 warnings in 59.50s`，0 failed。
- `python -B scripts/check_architecture.py` → `Architecture check passed`。
- 全量后端测试（v5 最终代码，带 `ECHO_A1_TEST_DATABASE_URL`）：`908 passed, 43 skipped, 27 warnings in 308.76s`，0 failed；skip 仍为 35 项 A4 DB 环境变量 + 8 项 speaker_lab 实验室库。未做真实微信桥/APP 设备验收。

---

## 7. A6 + A12/S3 + A13/S4 任务（2026-12-15）

### 7.1 基线、分支与范围

- 任务书：《Echo A6 + A12/S3 + A13/S4 开发任务书 V1.0》。
- 基线：A2+A3 验收并已 Push 的提交 `c57c0f5e40fa6cd0b10b7d126908f471d223d038`（`feat/gateway-v1-conversation-channel`）。
- 新建开发分支：`feat/echo-a6-a12-a13-hardening`（从上述提交切出）；不修改 A1/A2/A3/A4 已验收代码，不合并 main、不部署生产迁移、不 Push、不删改 4 个既有未跟踪项（`.archify/`、`persona-research-2026.html`、`scripts/redraw-architecture.cmd/.ps1`）。
- 本轮**只实现 A6**；A12、A13 仅完成现状审查、技术方案与可行性实测，不修改其生产代码，不将 ADR-031/ADR-038 标为已批准；不扩大 proactive 工具注册，不修改用户宿主环境配置。

### 7.2 A6 实现（v1）

- **现状**：`postgres_repositories.get_history` 无 `visibility` 过滤，内部留痕（`add_internal_assistant_note`，`visibility='internal'`、`role='assistant'`、`conversation_channel=NULL`）会作为助手历史进入模型上下文；生产者仅两处：`bili_scan_worker`（B站候选列表）与 `proactive_chat/application/worker.py` 的 pure_action L0 留痕；`context_builder.build_chat_context` 是 `get_history` 唯一生产消费者。
- **改动**：
  1. `postgres_repositories.get_history` 两个 SQL 分支（有/无 `conversation_id`）都在 `LIMIT` 之前增加 `visibility <> 'internal'`；`main_chat`/`wechat_history`/`device_history` 照常进入；不删除 DB 内部记录，不改其它读取者（`get_conversation_messages`、`get_message_by_id`、`list_recent_assistant_contents`、`list_messages_page`）。
  2. 新增独立只读通道 `get_internal_context_notes(user_id, conversation_id, *, after_message_id=0, before_message_id=None, limit=5, timezone_name="UTC")`：只读 `visibility='internal' AND status='active'`，与历史相同的摘要/游标边界，倒序取最近 N 条后反转升序，返回 `{"content", "local_time"}`，单条截断 1200 字，空 `conversation_id` 不查询。
  3. `context_builder.build_chat_context` 在 `unknown_speaker or not memory_enabled or not conversation_id` 时不读取内部事实；否则读取并以独立 `system` 消息（`_render_internal_context_notes`）注入，前缀声明“内部动作留痕、只作为系统事实、不是 Echo 对用户说过的话、不得当历史对话复述或声称已发送”；不进入 `history` 列表，不影响 `history_times`/token 裁剪/助理锚点；无记录时不产生空块。
- **迁移/客户端/部署**：均无（利用既有 `visibility` 列与索引；回滚即回退代码，DB 未动）。
- **报告**：[A6_IMPLEMENTATION_REPORT.md](A6_IMPLEMENTATION_REPORT.md)。

### 7.3 A12 / S3 方案与实测（未实施代码）

- 现状 11 项安全场景均 **FAIL**：`desktop/domain/rules.py` 的 `validate_action_arguments` 仅做应用白名单/参数长度与类型校验（`exec command` 任意、4000 字；`launch path` 任意），无 `allowed_roots`/路径规整/符号链接/读写分离/删除授权/OS 隔离；`computer_*`（Echo owner_type）走 Windows 桌面桥 `127.0.0.1:8766`（Bridge handler 调宿主 `subprocess`/`os.startfile` 等，当前宿主进程账户 leafwind 执行）；`desktop_node` 实际能力仅 open_app/media/screen/camera/dsh_task/music/notepad/speak，`exec/launch/click/type/key` 在节点返回 unsupported_action，但 Echo 后端规则已登记；当前用户显式操作与 Echo 自主调用共用同一 desktop 通道（`owner_type=echo`），无 `autonomy_scope` 或一次性授权通道；工具在 chat/proactive 模式均注册（`computer_*`、`desktop_*`、`mobile_*`、`wechat_send` 等）。
- **Windows AppContainer 可行性实测**（本机 Windows 11 Pro 10.0.26300，探索性临时脚本已删除；无害测试文件在临时目录并清理，未触碰真实敏感文件）：
  - `userenv.CreateAppContainerProfile` 成功，SID 形如 `S-1-15-2-2067745155-...`；`CreateProcessW` + `STARTUPINFOEXW` + `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` 启动 `cmd.exe` 成功；子进程 `GetTokenInformation(TokenIsAppContainer=1)` = **1**（已证实）。
  - 文件 ACL 测试：allowed 目录对 SID 授 `(OI)(CI)M`，denied 保持默认 ACL；普通用户两目录均可读；AppContainer 子进程读 allowed 成功、读 denied **拒绝访问**、写 denied **未产生目标**（已证实文件系统边界有效）。
  - `DeleteAppContainerProfile` 清理成功；容器内 `curl` 网络探针输出不可靠（`CURL_EXIT=0` 但未确认是否建文件），网络出口限制 **NOT VERIFIED**；`whoami /groups` 在容器内显示普通用户组（未显示 AppContainer SID/Low 标签），令牌标志为准，如实记录。
- **方案**：[A12_SECURITY_DESIGN.md](A12_SECURITY_DESIGN.md)（两套执行边界、文件边界、执行隔离架构、先证明文件访问阻断的 11 场景矩阵与验证命令、一次性授权通道、`autonomy_scope`、迁移/部署/回滚、待用户确认项）。ADR-038 仍为“待用户确认”；未改宿主执行账户/安装安全配置/修改工具权限。

### 7.4 A13 / S4 方案（未实施代码）

- **现状**：无数据级 `untrusted` 标记/来源追踪；`web_search` 结果 `safe_for_model` 仅 JSON 文本、`wechat_messages`/`wechat_send` 输出与 `phone_screen_ocr` 文本、`computer_screenshot` 的视觉模型描述、`wechat` 入站消息与 `share_scan` OCR 等均按普通 user/tool 文本进入模型；`ModelToolLoop._tool_result_message` 仅写 `status/result/error_code`；`ToolExecutor.execute` 仅做注册/模式/次数/参数校验；`TurnProfile` 仅分 chat/call（call 只放行搜索+定时）；`context_notes` 仅作为可信 assistant 关联；唯一“可信结构化附件”标记是贴纸语义。现有防护仅为 System Prompt 提示（`web_search_tools`、computer_tools 等），无程序化门禁。
- **方案要点**：Domain `TrustLabel`/`ToolResultProvenance`（`trusted|untrusted`、来源 channel/tool/url/时间）贯穿工具输出、tool message 与后续上下文；不可信内容不得授予工具/权限/模式；同轮 untrusted 来源在场时外发/写/执行/设备/共享等工具由 `ToolExecutor` + 程序化 policy 拦截或要求用户确认（用户本人可信通道的一次性显式确认可放行）；llm 不可见的结构化非可信摘要保留在上下文；Observe 类工具结果同样 untrusted；proactive 工具注册范围不扩大；`phone_screen_ocr`/截图描述等也统一接入；测试 ≥3 类注入（网页/微信/OCR+截图）与合法路径回归、一次性授权消费者、无未授权外发、不可信不能获得额外权限；默认关闭高风险工具直至 S3 通过。ADR-031 仍“待用户确认”。
- **文档**：[A13_UNTRUSTED_CONTENT_DESIGN.md](A13_UNTRUSTED_CONTENT_DESIGN.md)。

### 7.5 架构审查文档

- [A6_A12_A13_ARCHITECTURE_REVIEW.md](A6_A12_A13_ARCHITECTURE_REVIEW.md)：三项的现状审查（实现位置、调用链、问题、已有能力、缺失）、预计改动文件、DB/客户端/部署影响、测试与回滚、实现拆分顺序、冲突与 Blockers/Follow-ups。

### 7.6 A6 测试结果（v1 最终代码）

- 新增 `Echo-backend/tests/test_internal_history_isolation.py` 12 例（隔离 PostgreSQL 集成测试 1 例 + 单元 11 例）。定向（`ECHO_A1_TEST_DATABASE_URL=postgresql://echo:a1_test_password@127.0.0.1:55433/echo_a1_test`）：`12 passed in 5.62s`。
- 相关回归（同一环境，`test_chat_feature.py`、`test_async_chat_feature.py`、`test_proactive_chat_feature.py`、`test_a1_chat_fencing.py`、`test_postgres_schema.py`、`test_cross_channel_history.py` + 新文件，7 文件）：`146 passed in 50.88s`，0 failed。
- `python -B scripts/check_architecture.py`（仓库根）：`Architecture check passed`。
- 全量后端测试结果（带 `ECHO_A1_TEST_DATABASE_URL`，隔离 PostgreSQL `echo-a1-pg`）：`920 passed, 43 skipped, 27 warnings in 263.40s`，0 failed（skip 为 35 项 A4 DB 环境变量 + 8 项 speaker_lab 实验室库，与基线一致）。
- 未做：真实微信桥/APP SSE 设备验收、生产库验证；`ECHO_A4_TEST_DATABASE_URL` 未设置导致 35 项 A4 DB 相关测试照常 skip，speaker_lab 8 项 skip。

### 7.7 Codex 审查反馈与 v2 修复（2026-12-16）

- 审查结论：A6 **FAIL**（两项 P1：A6-01 摘要路径仍把 internal 留痕当助手历史；A6-02 B 站外部候选标题经 internal 事实通道进入 `system` 消息）；A12/A13 设计 FAIL/BLOCKED（A12-D01/D02、A13-D01/D02/D03），S3/S4 门槛仍未满足；A6 两项修复独立于 A13，可在本轮一次修完。审查提交 `85c04db` 未获准 Push；本轮不修改审查方文档、不改 ADR 状态、不实施 A12/A13。
- **A6-01 修复**：`Echo-backend/features/chat/infrastructure/conversation_summary.py` 的 `maybe_update_conversation_summary` 读取摘要候选改为 `get_conversation_messages(user_id, conversation_id, after_message_id=..., exclude_internal=True)`；`allowed_ids = _allowed_source_ids(...)` 后先用 `_sanitize_summary(existing_summary, allowed_ids)` 清洗旧摘要再送入摘要模型（不只清洗输出）；`postgres_repositories.get_conversation_messages` 新增 keyword-only `exclude_internal=False`（默认兼容其它读取者/管理工具），`filter_owned_message_ids` 的 SQL 增加 `AND visibility <> 'internal'`，旧摘要引用 internal 的来源校验不通过。
- **A6-02 修复**：`postgres_repositories.py` 定义 `EXTERNAL_CONTEXT_NOTE_PRODUCERS = frozenset({"bili_worker"})`；`get_internal_context_notes` SQL 增加 `AND COALESCE(producer, '') <> ALL(%s::text[])`，`context_builder.py::_render_internal_context_notes` 在渲染层再次跳过这些 producer；B 站候选等外部标题不再进入独立 `system` 事实块，internal 原文仍在 DB（可见用户回复/既有附件与其它读取者行为不变）；保留正常 `presence` 内部事实。
- **A12 方案修订（仅文档）**：新增 §4.1.1 宿主执行入口全量分类与隔离绑定（桌面工具 `desktop_open_app`/`desktop_dsh_task`/`desktop_notepad_write` 与微信桥发送脚本均为宿主隔离执行环境、`computer_*` 为 Echo VM；`action → execution_target/isolation` 静态映射、节点部署身份与隔离 profile 声明核验、未分类/未核验 fail-closed、唯一 `HostIsolatedExecutor`、禁止直接 Popen/subprocess）；新增 §4.2.1 脚本新建与覆盖/删除区分（普通执行仅空隔离工作区、新建产物经受控提交服务 only-create、覆盖/删除需单独用户授权并绑定路径/操作/预期状态/内容摘要、锁内重验防 TOCTOU；ACL 等价方案须无害临时文件实测证明）。状态仍“方案修订完成、待复验、ADR-038 待用户确认”，11 项验收未验证。
- **A13 方案修订（仅文档）**：`AgentToolResult` 默认 `trust=untrusted`；新增 §4.1.1 上下文装配结构化片段：当前轮、跨轮历史、摘要（按来源派生，无来源默认 untrusted）、context_notes/附件、A6 内部事实统一保留/派生来源；§4.3 来源集合来自同一装配结果并合并本轮工具结果；新增 §4.5.1 应用层副作用边界（`EffectPolicy` 覆盖 `GenerateChatReply.prepare` 提醒快路径 `create_schedule` 及其它应用层高风险入口，拒绝时仓储调用次数为 0）；重写 §4.6 一次性授权绑定服务端规范化完整具体副作用摘要（操作者/run/目标/参数/内容/短有效期/原子单次消费/执行前重验），补充跨轮回放、未分类结果、应用层提醒快路径、参数变化/重放/过期/并发等测试。状态仍“方案修订完成、待复验、ADR-031 待用户确认”，未实施。
- **v2 测试**：`Echo-backend/tests/test_internal_history_isolation.py` 13 例（新增 `test_summary_candidates_and_existing_summary_exclude_internal_sources` PG 回归，更新渲染/装配/独立通道测试）；定向 3 文件（隔离 + `test_conversation_summary.py` + `test_summary_sources.py`）：`35 passed in 11.57s`；v2 相关回归（9 文件）：`181 passed in 90.82s`（0 failed）；`python -B scripts/check_architecture.py` → `Architecture check passed`。全量后端测试（带 `ECHO_A1_TEST_DATABASE_URL` 隔离 PostgreSQL `echo-a1-pg`）：`922 passed, 43 skipped, 27 warnings in 388.99s`，0 failed（35 项 A4 DB 环境变量 + 8 项 speaker_lab skip，与基线一致）。
- 本轮未 Push；4 个既有未跟踪项与 Codex 审查文档未触碰。

---

### 7.8 Codex 二次复验反馈与 v3 修复（2026-12-16）

- 复验结论（提交 `90400f9` 未获准 Push）：A6 **FAIL**（A6-01 残留：摘要更新未触发时，已落库旧摘要中的 `internal` 条目仍进入回复模型；A6-02 已关闭）；A12 设计 **FAIL**（微信桥发送与贴纸准备走 `owner_type="echo"` 通用 `exec`，方案却归宿主并按 `action` 分派，需明确如何区分及桥/贴纸部署环境）；A13 设计 **PASS**（实现仍 BLOCKED，ADR-031 待用户确认）；独立隔离库定向 166 通过、全量 957 通过。
- **A6-01 v3 修复**：`Echo-backend/features/chat/infrastructure/conversation_summary.py` 新增 `load_sanitized_conversation_summary(user_id, conversation_id)`，读取旧摘要后按既有 `_allowed_source_ids`（`filter_owned_message_ids` 已排除 internal）与 `_sanitize_summary` 重建，只保留仍属于当前账号/会话可见消息支撑的事实；不写库、不推进摘要游标。`context_builder.build_chat_context` 改为经该函数读取摘要（chat 与 proactive 共用）。新增隔离 PostgreSQL 回归 `InternalHistoryPostgresTests.test_reply_context_sanitizes_polluted_stored_summary_without_advancing_cursor`：摘要更新不触发时直接构建回复上下文，internal 条目被清洗、可见事实保留、库内旧摘要/游标/internal 原始行不变。`test_internal_history_isolation.py` 现 15 例。
- **A12 方案修订（仅文档）**：`doc/A12_SECURITY_DESIGN.md` 纠正分类——微信桥发送（`wechat_events.py` 的 `send_wechat_delivery`/`send_wechat_text`/`_prepare_sticker_file`，`computer_tools.py` 的 `computer_wechat_send`/`wechat_messages`/`wechat_sessions`，及 B 站分享 worker 的桥调用）均为 **Echo VM 内具体操作**（当前代码 `owner_type="echo"`，请求访问节点自身回环 `127.0.0.1:8765`，贴纸目录 `C:\EchoComputer\images` 属 VM 路径），不再归宿主；新增服务端声明 `DesktopOperation` 静态映射（`wechat_bridge.send`/`wechat_bridge.sticker_prepare`/`echo_vm.shell` 等分离，不按 `action` 分派），显式 `operation` 贯穿 `DesktopService`/`DesktopNodeHub`/`remote_command`/节点协议；节点须声明 echo/echo_vm/wechat_bridge 能力并通过部署核验，宿主节点拒绝桥操作、无在线 VM 不回退；未来迁宿主另立方案。桥源码不在仓库，实际部署环境标注为待部署侧确认/未验证；其余既有文件/隔离/授权方案保留，ADR-038 仍“待用户确认”，11 项实现均未验证。
- **A13 方案结论**：设计经 Codex 复验通过，实施审查 BLOCKED，未改文档内容；ADR-031 仍“待用户确认”，不实施代码。
- **v3 文档**：同步更新 `doc/A6_IMPLEMENTATION_REPORT.md`（§2.7、§4、§5、§8）、`doc/A6_A12_A13_ARCHITECTURE_REVIEW.md`（§5、§8）与 `doc/Echo 后端架构演进路线图 v2.1.3.md` 进度块；审查方文档 `CODEX_REVIEW_A6.md`/`CODEX_DESIGN_REVIEW.md`/`CODEX_FINAL_REVIEW.md` 未触碰。
- **v3 测试**：定向 3 文件（带 `ECHO_A1_TEST_DATABASE_URL=postgresql://echo:a1_test_password@127.0.0.1:55433/echo_a1_test`）`36 passed in 6.30s`；相关回归 9 文件 `182 passed in 51.57s`；`python -B scripts/check_architecture.py` → `Architecture check passed`；全量后端测试（同一隔离 PostgreSQL `echo-a1-pg`）`923 passed, 43 skipped, 27 warnings in 223.17s`，0 failed（skip 构成与基线一致：35 项 A4 DB 环境变量 + 8 项 speaker_lab）。
- 本轮未 Push（等待 Codex 复验）；未改 ADR/规范/客户端/数据库迁移；4 个既有未跟踪项与审查方产出未触碰。

---

*本记录只追加进度与决策，不修改已冻结的架构文档。*
