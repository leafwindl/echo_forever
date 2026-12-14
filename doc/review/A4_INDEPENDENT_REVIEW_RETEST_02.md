# Echo A4 第二轮修复独立复验

审查日期 2026-12-13（北京时间）。范围为本轮运行期绑定修复及与 F01/F02 相关的恢复、取消和验收条件。依据为当前工作树、`doc/A4_IMPLEMENTATION_REPORT.md` §11.3、`doc/Echo 工程实施记录.md` §3.6.1，以及 v2.1.3 规范 §1.4、§3.3、§3.9 与路线图 A4。下文路径相对项目根目录。

**结论：FAIL。A4 暂不能验收，A1 暂缓。** 正常路径已在第一轮模型／工具调用前写入运行期 Run ID；显式绑定返回 False 时，现有单测验证了零模型调用。问题集中在绑定异常、旧执行重入及恢复与绑定的事务边界。

## 1. 阻塞项

| 优先级 | 证据 | 触发与影响 | 修改方向 |
| --- | --- | --- | --- |
| P0 · F01-A 新 Run 可被提前收敛 | `Echo-backend/features/agent/infrastructure/postgres_repository.py:40–71` 新建 Run 后先提交；`features/chat/infrastructure/async_postgres_repository.py:214–245` 重领 SQL 保留旧 Run ID，随后另起事务绑定；`Echo-backend/main.py:205–211` 将不匹配视为归属失效。 | 旧执行已绑定 A，Turn 被重领，新 Run B 插入后、绑定前，恢复器看到队列仍是有效 running 且绑定为 A，会用 `owner_terminated` 结束 B。已调用真实生产归属探针和恢复器，在数据库边界用替身重现并捕获对 B 的终态写入。Runtime 的取消探针只识别 cancelled，若随后绑定成功，B 可能仍开始模型或工具。后半段为静态调用链推导。 | 确保新 Run 在身份尚未成立时不可被误判失效。优先考虑原子创建/绑定，或设计有明确可见性边界的两阶段启动，并让收敛写入和归属证据一致。 |
| P1 · F01-B 旧执行能绑定到已回收或重领的 Turn | `Echo-backend/features/chat/application/process_turns.py:74–79` 只传 Turn ID；`features/chat/infrastructure/async_postgres_repository.py:229–247` 只按 Turn ID 和三个状态写入，未比对本次领取，也不校验租约仍有效。SQL 参数捕捉确认没有隐含领取参数。 | 旧 worker 在前置等待后才发起绑定；若 Turn 已回到 queued，或同一 ID 处于新 claim 的 running，旧绑定仍可写入，覆盖新 Run ID。恢复可能保留旧 Run、收敛新 Run；取消也可能取错 Run。为 SQL 条件直接支持的竞争窗口，未在真实数据库模拟。 | 绑定只接受仍有效的本次领取。可利用现有队列领取快照做条件写入，拒绝 queued/collecting、过期领取与旧领取的迟到绑定。A4 无须为 Run 新建租约，队列全量 fencing 仍由 A1 完成。 |
| P1 · F02-A 绑定异常后仍发起工具 | `Echo-backend/features/agent/application/agent_runtime.py:96–119` 捕获绑定异常并设 `bound=True`。 | 注入绑定回调 `TimeoutError`，实际 Runtime 与 ModelToolLoop 仍调用模型 2 次、搜索工具替身 1 次，并最终记为 completed。若绑定未提交，`clear_context` 无法通过 Turn 找到这个 Run。 | 绑定抛异常时暂停执行；若需区分提交结果未知，可从队列读回确认同一次领取确已绑定，确认前保持零模型、零工具调用。异常与明确失去归属分别记录。 |
| P1 · F02-B Turn 取消已提交，Run 取消仍可能未生效 | `Echo-backend/features/chat/infrastructure/postgres_repositories.py:583–627` 先完成 Turn 事务，`features/chat/public.py:55–61` 再独立取消 Run；`features/agent/public.py:193–202` 吞取消写异常；`features/agent/application/agent_runtime.py:122–127` 只读 Run 状态。 | 两次提交之间、或第二次写入失败后，已取消的 Turn 对应 Run 仍可通过下一次工具前检查。周期恢复将取消的 Turn 折叠为普通 owner 终止，写成 failed；即使后来被恢复，也缺本次用户取消语义。此项为静态推导，未故意制造真实数据库故障。 | 让运行在工具边界看到所属 Turn 的权威取消事实，或在同一事务内持久化可校验的取消。需要有可观测的失败收束与重试策略。已开始的外部动作仍正常记账。 |
| P2 · F11 真实用户取消后的步数仍可能遗漏 | `Echo-backend/features/agent/public.py:198` 调用 `cancel` 时未传步数；`features/agent/infrastructure/postgres_repository.py:145–160` 用默认 0，`features/agent/application/agent_runtime.py:201–205` 只在 Run 仍为 running 时补写。 | 对正在执行的 Run 先由真实入口写 cancelled，协作退出后不会把实际已执行步数补进已取消的 Run。现有 `GREATEST` 保护旧值，无法取得 Runtime 的最新计数。 | 为已取消 Run 补记最终执行步数，保留终态、取消原因与时间。真实入口用例断言最终进度。 |

## 2. 实际测试证据

- 架构检查 `python -B scripts/check_architecture.py` 和 `git diff --check` 均通过。
- 后端全量 pytest 独立结果为 **749 passed, 35 skipped, 2 warnings, 211 subtests passed in 19.09s**。其中 27 项 A4 PostgreSQL 测试（22 仓储、5 绑定）与 8 项既有 speaker lab 数据库测试跳过。命令等价参数为 `python -B -m pytest -q -rs -p no:cacheprovider -o faulthandler_timeout=20 Echo-backend/tests`，实际通过 `python -Bu -` 引导调用 `pytest.main`。沿用首审的 Windows 无回环测试适配，在临时工作目录禁用数据库连接、出站 socket 和集成 DSN。
- F01-A 探针直接调用生产 `_agent_run_owner_active` 和 `reap_abandoned_runs`。注入队列快照 `("running", False, "old_run")` 和尚未绑定的 `new_run`。生产探针返回 False，收敛统计 `scanned=1, reaped_owner_terminated=1, errors=0`，内存测试仓储捕获 `mark_reaped("new_run", "owner_terminated")`。
- F01-B 在事务边界捕获实际绑定 SQL：`UPDATE chat_turn_jobs SET agent_run_id = %s, updated_at = NOW() WHERE turn_id = %s AND status IN ('collecting', 'queued', 'running')`。此证据验证生产发出的谓词与参数，未对真实 PostgreSQL 并发结果作推断之外的声明。
- F02-A 直接通过现有 orchestrator 测试夹具调用真实 Runtime/Loop，绑定回调注入 `TimeoutError`。输出 `bind_exception: completed model_calls=2 tool_calls=1 repo_status=completed`。
- 本轮维持只读数据库边界。DeepSeek 的 **776 passed / 8 skipped** 中新增的 27 个过库结果仍属于开发方记录。本次未执行独立 SQL、旧库迁移/回滚或真实进程 kill。

## 3. 新用例覆盖及下一次验收

现有数据库测试有实质价值，证明正常绑定能读回 Run ID，且两次顺序绑定后恢复能更新旧行并保留新行。`Echo-backend/tests/test_agent_run_repository.py:443–459,480–494` 复刻了启动探针，以同一条 running 记录连续绑定两次，没有经过生产 claim/reclaim，也未覆盖插入新 Run 到绑定之间的窗口。`test_agent_run_repository.py:530–542` 连续调用仓储清理与 Agent 取消，验证了最终数据库行，没有在模型或工具暂停时走真实公开清空入口。绑定失败单测覆盖返回 False，未覆盖抛异常。

请优先补三条可控制时序的回归，并直接调用生产入口：

1. **恢复与重领。** 通过既有队列 claim 创建 A，推进过期与重领。在 B 创建但尚未绑定时运行真实恢复探针和收敛，再让 A 尝试迟到绑定。断言 B 不被提前结束，A 无法覆盖新归属，旧 Run 最终收敛。
2. **绑定失败。** 分别注入显式失去归属、写入异常以及提交结果未知。确认无法验证绑定时零模型/工具，终态可查询。
3. **工具执行中的取消。** 暂停第一个工具，走真实清空上下文入口，然后放行工具。验证已有结果被记账、第二个工具未启动、Run 的 cancelled 原因与最终步数正确。覆盖绑定和取消先后两种顺序，及第二次落库失败时的权威取消检查。

**F07、F10、F11 仍待处理。** F07 的 45 秒下工具超预算清单已有，产品方案尚未获批也未实施。120 秒仍不足以覆盖 180/340 秒工具。F10 的独立 psql、旧库与失败回滚、真实进程重启需要获授权的临时 PostgreSQL 验收。F11 的 `TIMED_OUT`／`BLOCKED` 消费者语义继续等待确认。

本次仅提交审查报告，未修改项目代码或数据库。

