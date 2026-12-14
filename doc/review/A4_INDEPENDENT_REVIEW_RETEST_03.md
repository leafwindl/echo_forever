# Echo A4 第三轮修复独立复验

日期 2026-12-13（北京时间）。基于当前工作树、v2.1.3 规范 §1.4、§3.3、§3.9 与路线图 A4，并对照 `doc/A4_IMPLEMENTATION_REPORT.md` §11.6 和 `doc/Echo 工程实施记录.md` §3.6.2。结论为 **FAIL，暂缓 A4 验收和 A1**。建议先重新设计绑定与启动时序，再实施修复。

本轮涉及 A4 执行事实、既有 Chat/Proactive 所属队列与测试。未修改项目代码或数据库。下文路径相对项目根目录，`B/` 表示 `Echo-backend/`。

## 1. 上轮问题的进展

| 项目 | 独立核对 |
| --- | --- |
| F01-A 绑定宽限窗口 | 生产探针对新建未绑定 Chat Run 的原始场景有效。以 10 秒未绑定 Run 和仍指向旧 Run 的队列快照注入故障，扫描保留，零写入。另有 60 秒后的误收敛和标记提交窗口，见第 2 节。 |
| F01-B 旧领取迟到覆盖 | 已补 `status='running'`、`attempt_count` 对比及租约未过期约束。用的是现有队列领取快照，未新增 Run 租约。静态确认原迟到绑定的 SQL 条件已收敛，本轮未在真实 PostgreSQL 跑竞争测试。 |
| F02-A 绑定回调异常 | 原始 `on_run_started` 异常路径已终止，现有单测断言失败和零模型调用。新加的绑定标记异常及拒绝路径仍继续执行，见第 2 节。 |
| F02-B 取消事实 | 已从 Chat 既有队列注入 `turn_is_cancelled`，循环头与工具边界可在 Run 状态尚未同步时读取 Turn 的取消事实。端到端并发取消仍待验证，组装测试与生产时序的差异见第 3 节。 |
| F11 步数 | `update_cancelled_progress` 确实只增不减；Runtime 在 Loop 已返回取消时调用。另一个竞争分支未覆盖，见第 2 节。 |

## 2. 阻塞与残留问题

| 优先级 | 证据与问题 | 影响及建议 |
| --- | --- | --- |
| **P0 · R03-01：恢复器仍能误结束有效 Run** | `B/main.py:209–238` 在 `owner_bound_at IS NULL` 时，只凭 Run 年龄判定，超过 60 秒直接返回 False，**完全不查队列**。Chat 的队列绑定先提交，`B/features/agent/application/agent_runtime.py:130–138` 随后以独立事务写标记且吞掉异常。Proactive 调用 `B/features/proactive_chat/application/worker.py:534–547` 只传归属，不传绑定回调，所以该路径本来就不会写标记。 | 注入 61 秒未标记的 Run、有效且已指向该 Run 的 Chat 队列快照，生产恢复器尝试写 `failed/owner_terminated`。注入 61 秒的 Proactive Run 与有效 job，结果相同。两者的队列查询计数都为 **0**。可发生于标记写失败、旧版有效 Run 没有新列值，或活跃 Proactive 执行跨过 60 秒。60 秒只能限制未启动阶段的等待，超期不能替代队列归属事实。Proactive 需有与其实际工作流一致的归属判定。如果将来主动为 Proactive 设置标记，也要处理其探针只返回二元组、没有 Run ID 的情况。 |
| **P1 · R03-02：确认绑定未完成或 Run 已终态时仍执行工具** | `B/features/agent/infrastructure/postgres_repository.py:180–191` 的 `mark_owner_bound` 只允许 running 并返回写入是否成功。Runtime 忽略 False，异常只记日志。运行探针只将 `cancelled` 视为停止（`agent_runtime.py:130–155`）。 | 分别注入标记写异常，以及 Run 被收敛到 failed 后标记返回 False。两种情况下都调用了模型 **2 次**和搜索工具 **1 次**。注入只在仓储边界，运行的是真实 Runtime 和 Loop；没有主张真实 PostgreSQL 已发生该竞争。要求在副作用开始前确认持久化启动状态，已终态或启动事实不明时不发起新工具。单纯延长宽限期不能消除此路径。 |
| **P2 · R03-03：CAS 输给取消时仍遗漏步数** | `B/features/agent/application/agent_runtime.py:229–242` 只在 Loop 本地结果为 cancelled 时补记。若本地 Loop 已返回 completed，`finish` 输给用户取消时走第 257–283 行，读到 cancelled 后直接返回。 | 此时终态正确、交付被丢弃，但实际步数仍可能停在外部取消写入的旧值。为静态控制流结论。对持久化终态确认为 cancelled 的两个出口共用补记逻辑，并保持状态、原因和结束时间。 |
| **验收缺项 · F02/F10** | 当前集成测试改写了相关行并调用仓储方法，仍缺真实清空入口与工具执行时序的整体证据。独立 SQL、迁移回滚及真实进程重启也未验收。 | 见第 3 节的可控时序。建议将其列为 A4 的必验项。 |

**迁移影响。** `B/db/postgres_schema.py:439,453` 和 `scripts/sql/a4_agent_run_state.sql:49–50,97` 已同步可空列与结构回滚。一条已有的成功绑定或活跃旧 Run 会保留其余数据，同时得到 `owner_bound_at=NULL`。新探针把这个 NULL 解释成从未绑定；超过宽限后，即使对应队列有效也会尝试失败收敛。四行数据保留的 DDL 演练不能覆盖这一上线行为。上线设计应明确区分旧数据未知与本版本明确未启动，补有效归属存量用例。独立 psql 脚本、旧库和回滚未执行。

## 3. 下一轮先定方案，再写修复

建议保留**所属队列为唯一的领取事实源**，把“当前领取关联此 Run”和“此 Run 可以开始执行”做成可验证的提交边界。首选在使用同一 PostgreSQL 的最小事务中校验当前 Turn 领取、写 Run 关联并完成启动状态；若必须跨事务，采用明确的启动阶段，例如待接管的 Run 或独立启动意图，仅在持久化确认后开始执行。恢复写入应带上仍处于未启动阶段的条件，不能用一个普通 running CAS 覆盖刚确认启动的 Run。旧数据在发布过渡期按队列证据识别，Proactive 走有依据的本队列规则。方案评审在 A4 内完成，无需引入第二套租约或提前实现 A1 全部 fencing。

必须补齐以下验证：

1. **新 Run 与恢复并发。** 通过生产领取入口重领。让恢复分别插入在 Run 创建后、队列绑定后、启动确认前后，注入标记失败或延时超过 60 秒。断言有效 Run 不误结束，确认启动失败的 Run 零模型、零工具调用。覆盖现有 Chat、真实有效 Proactive job 和升级前活跃数据。
2. **工具挂起时取消。** 使用可控的异步工具替身，等待工具已开始后走真实公开清空入口，在隔离 PostgreSQL 中暂缓或阻断 Run 取消写入，再释放该工具。断言 Turn 已取消、下一工具未启动、已有工具结果成功记账、Run 最终为 cancelled 且有原因和步数。再用并发成功与取消验证 CAS 败方也会补步数。该用例是对调用时序的验收，工具本身用可控替身即可。
3. **迁移与进程恢复。** 获授权的可写临时 PostgreSQL 中执行独立 psql 的旧库迁移、幂等、失败回滚，再做至少一次真实进程中断与重启。同一轮检查 F07 预算选择，确认 F11 状态语义和现有消费者兼容性。

现有 `B/tests/test_agent_run_repository.py:451–489,518–555` 由测试 SQL 模拟重领并复制生产探针，验证的是固定快照及绑定成功后关系。新增绑定窗口用例未测超窗而队列已正确关联的情形，也未覆盖第三轮新增的真实标记写失败路径。`test_owner_cancelled_stops_before_model` 在模型启动前以替身直接给出已取消。挂起工具并调用真实清空入口的用例仍需补齐。

## 4. 独立验证记录

- `python -B scripts/check_architecture.py` 与 `git -c core.safecrlf=false diff --check` 通过。
- 全量后端 **751 passed, 38 skipped, 1 warning, 211 subtests passed in 16.76s**。跳过项为 **30 项 A4 PostgreSQL 测试（22 仓储、8 绑定）及 8 项既有 speaker lab 数据库测试**。在临时工作目录以 `python -Bu -` 引导运行 `pytest.main`，等价参数为 `-q -rs -p no:cacheprovider -o faulthandler_timeout=20 Echo-backend/tests`。沿用 Windows 无回环测试适配，禁用集成 DSN、实际 PostgreSQL 和出站 socket。
- R03-01 故障注入调用真实生产探针和收敛函数。Chat 10 秒未绑定保留；61 秒已在队列成功关联但标记为 NULL 的 Chat Run，以及 61 秒且归属 job 有效的 Proactive Run，均捕获 `mark_reaped(run_id,"owner_terminated")`，没有查询各自队列。
- R03-02 故障注入沿真实 Runtime/Loop 执行，给仓储的 `mark_owner_bound` 分别注入 `TimeoutError` 和已终态导致的 False，两个探针均观察到 2 次模型调用和 1 次工具调用。
- DeepSeek 的 **781 passed / 8 skipped**、真实隔离库专项通过与四行演练属于开发方结果。真实 PostgreSQL 写事务、独立 SQL 和真实进程重启均未在本轮独立运行。

