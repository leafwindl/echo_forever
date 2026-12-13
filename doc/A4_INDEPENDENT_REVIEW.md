# Echo A4 独立技术审查

审查日期 2026-12-13（北京时间）。范围为 Agent Run 状态机（不含租约）。本报告依据 v2.1.3 规范、路线图与 ADR，以及工作树中的 Python、SQL 和测试。T1 仅采用已批准的技术决策，按 T3-B 将 Task 置后。实施方案、DeepSeek 报告及工程记录用于核对主张与计划，三份 v2.1.3 文件用于判定合规性。

## 1. 总体结论

**FAIL**

A4 不能验收。Run 在服务器快速重启后可以长期滞留在 `running`，现有真实取消入口只更新所属 Turn，执行中的 Run 仍可发起工具调用。另有两个独立问题：仓储允许非法终态写入，已注册工具的超时超过 Run 总预算。以上可由当前实现及实际 SQL 证实，和是否已部署无关。

审查基线为 `HEAD ccec691850f633ecf4a065a01a6545cbb2dda6b8`。分别检查未暂存 diff、暂存 diff、未跟踪的 A4 两份实现、两份测试和 SQL，另查现有调用方。暂存 diff 为空，A4 实现仍在工作树中。跟踪 diff 有 15 个文件，A4 源码、SQL 和测试均可读取。代码和数据库在本次审查中均未修改。

下文路径相对项目根目录。表中 `A` 代表 `Echo-backend/features/agent`，`C` 代表 `Echo-backend/features/chat`，`B` 代表 `Echo-backend`。

## 2. 架构合规性

| v2.1.3 依据 | 审查结果 | 证据 |
| --- | --- | --- |
| 规范 §1.4 R1–R2，ADR-029、ADR-040，路线图 A4 | 租约边界符合。Run 新增执行事实和 owner 分类，租约仍由队列持有。心跳用途存在一个违规分支，见 F03。 | `B/db/postgres_schema.py:423–469`，`scripts/sql/a4_agent_run_state.sql:44–73`，`C/public.py:51–75`，`A/application/reap_runs.py:71–81`。 |
| §1.4 R3–R4，路线图 A4 | 有所属 Turn 的启动判定，但恢复只运行一批，且仅按业务 ID 查询当前归属，旧执行可能被新 claim 掩盖。Run 状态 CAS 只保证本行不能被另一个终态覆盖。 | `B/main.py:162–193`，`A/infrastructure/postgres_repository.py:101–117,146–158`。旧 owner 的完整 fencing 属于 A1。 |
| §1.4 R5–R6，§1.3 | 现有异步 Turn 的归属 ID 经过 Chat 和 Agent 的公开调用透传；proactive job 入口缺归属。启动层调用公开 Chat 查询，SQL 却直接落在 `chat/public.py`。 | `C/application/process_turns.py:56–76` → `C/application/generate_reply.py:517–530` → `C/infrastructure/adapters.py:51–69` → `A/public.py:144–155` → `A/application/orchestrate_chat.py:72–94` → `A/application/agent_runtime.py:69–82`。 |
| §3.3，路线图 A4 | 保留原有 Runtime、ModelToolLoop、TurnPolicy、ToolExecutor、DeliveryGate 等执行内核。A4 增量未加入 A1 fencing／计数迁移、A2 unknown 回收、A3 调度改造，未新增 Task、Autonomy 或 Gateway 功能。 | 全部跟踪 diff 与 A4 未跟踪源文件。已有投递 worker、队列租约和主动功能按基线识别。 |
| §3.3 第 3–5 条、§3.9、ADR-030 | 单元层具备协作检查和状态持久化能力，真实取消调用路径、工具启动边界和超时合规性未达标。 | 详见第 5 节。 |

`owner_kind VARCHAR(16)` 是实现额外增加的归属类型判别列，语义属于执行事实。当前缺少 owner 两列配对校验和明确的无队列入口分类。报告对已有队列遗漏与真正无队列的入口分别处理。

## 3. 数据库迁移审查

| 项目 | SQL 检查结论 |
| --- | --- |
| 作用范围 | 独立脚本第 21–24、75–76 行创建或写入 `schema_migrations`；业务表 DDL 只落在 `agent_runs`。两个新增索引都在 `agent_runs`，没有对 `chat_turn_jobs`、`proactive_chat_jobs`、`outbound_deliveries` 执行 DDL/DML。启动 schema 本身仍初始化其他既有表，A4 diff 没有改它们。 |
| 迁移顺序 | psql 在事务和 `ON_ERROR_STOP` 下运行，检查旧状态 → 加列 → 建 `NOT VALID` CHECK → 校验历史行 → 建索引 → 写迁移标记 → 提交。最后三条统计 SELECT 在提交之后。未知历史值只出 NOTICE，然后在 VALIDATE 失败，迁移事务随之失败；没有自动删除、覆盖或归一历史行。 |
| 状态与兼容性 | CHECK 包含七个小写值，基线 schema 的默认 `pending`、基线写入的 `running/completed/failed` 均兼容。基线 `status` 为 NOT NULL。生产实际分布没有只读查询结果，无法确认是否存在额外历史值、大小写变体或 schema 漂移。旧 `pending` 会保留，启动恢复也不会处理它。 |
| NULL 与默认值 | 四个可空字段保留未知语义。新建 `budget_json` 为 NOT NULL JSONB，默认空对象；`start` 的 `budget=None` 或空 dict 写 `{}`。运行不会读取旧 budget，因此空 budget 不触发本版本执行异常。CHECK 只约束状态集合，不约束终态字段组合或 owner 配对。若库已存在同名但定义不同的列、索引或约束，当前守卫不会主动修复。 |
| 重跑与并发部署 | 顺序在正常基线下按名称可重跑；同名 CHECK 只检查存在，然后 VALIDATE，未对比表达式。独立 SQL 写 marker，`init_db` 自动启用同一结构但不登记 A4 marker，二者不能视作相同的迁移记账路径。启动时做 DDL/校验，迁移建议在维护窗口单执行，锁等待、实际校验耗时与并发启动尚未实测。 |
| 回滚 | 路线图首选回滚代码并保留新增列。旧仓储 `finish` 缺 CAS，混跑新旧 worker 时可覆盖新版本写入的终态。脚本第 85–95 行的结构回滚会丢新增执行事实，无法把已写新增终态还原成旧语义；只能在评估兼容、停写、导出后决定是否需要，不能视作无损回滚。 |
| 测试证据 | 独立 SQL 未执行。现有集成测试的 schema 重跑是在新 schema 中插入新行后重放 Python schema，无法证明旧库迁移、独立 psql 脚本、未知状态回滚、同名错误定义或其他队列表未被动到。DeepSeek 文档中的 3 行演练属于其报告证据。 |

## 4. 状态机审查

| 状态 | 实际进入条件 | 实际退出与缺口 |
| --- | --- | --- |
| `PENDING` | 数据库默认或历史记录，或被 `finish(PENDING)` 非法写入。 | 没有 `PENDING → RUNNING` 的应用路径。即时 Run 新建直接是 `RUNNING`，无需为了激活枚举引入新队列，历史 pending 的语义需要明确。 |
| `RUNNING` | `start()` 原子插入，初始化心跳、归属和预算。 | `finish` 和 `cancel` 按原状态 CAS。目标校验缺失，`finish(RUNNING)` 能重复返回成功，并写出 running 带 `finished_at`。初始消息构造或 Loop 异常逃逸后不会补终态。 |
| `COMPLETED` | Runtime 根据 `outcome.completed` 写入；通常将错误清空。 | 正常终态不可被后续 A4 CAS 覆盖。仓储公开 `finish` 可接收非空 error，CHECK 允许。降级成功与真实执行成功被合并，见下。 |
| `FAILED` | Loop 常规失败、既有超时和恢复 CAS；Runtime 补 `unknown_failure`。 | 终态无合法退出。仓储可写空错误；恢复覆盖 step count 为 0。 |
| `CANCELLED` | `cancel` 或无约束 `finish(CANCELLED)`。Loop 检测后跳过终态回写。 | 终态无合法退出。空取消原因可落库，运行时取消步数没有回写。已有用户操作未接上 Run 取消。 |
| `TIMED_OUT` | CHECK 枚举，仓储手工指定可写；默认超时经过 Loop 仍映射为 `FAILED`。 | 终态无合法退出，实际无业务写入。v2.1.3 路线图明文要求失败口径和枚举，未逐类规定所有 timeout 的映射。这是待确认的状态语义与测试缺口，区别于 §3.3 的预算硬规则。 |
| `BLOCKED` | CHECK 枚举，仓储手工指定可写。当前工具路由拒绝为工具失败结果，可继续生成回复。 | 终态无合法退出，实际无 Run 门禁终态写入。不能凭枚举认定已实现业务阻断。 |

**三处一致性。** `model_loop.py:551–635` 仍实际产生 `completed=True + agent_step_limit`（包括仅有确定性的工具失败文案）；`run_outcome.py:30–40` 把它翻译为 `COMPLETED/NULL`；`agent_runtime.py:113–152` 同时清掉返回给既有消费者的错误，`postgres_repository.py:90–117` 则照收传参。普通成功/失败路径的返回和库一致，终态不变量和所有写入路径未统一。开发记录声称降级原因只进日志，规则函数和 Runtime 没有记录该原因，且前置异常落日志和最终降级原因不是同一件事。建议显式区分“回复可交付”与“本次执行成功”，经用户确认后落实统一语义，并保留必要的降级可观测性。

**并发。** 对两个真正终态的正常写入，`WHERE status='running'` 提供原子条件，静态 SQL 支持一次胜出，未在真实 PostgreSQL 双连接下实证。条件写入失败时 Runtime 只重新读 `status`，仍返回本地计算的 `final_error` 与本地内容，例如数据库已有 `FAILED/owner_terminated` 而本地成功，返回 `FAILED/NULL`，Chat 又直接消费文本和错误字段。取消和恢复都可能争用 Run；终态 CAS 保证落库状态，尚未保证上层交付一致。

**异常。** Loop 主 try 捕获普通异常并返回失败；不能据此认定所有错误都会收束。消息装配在 `start` 后、Loop 外，进程级协程取消可穿过 `except Exception`，仓储 finish 失败也直接传播。既有最终补答 helper 可吞掉非特定异常并返回空，后续能选确定性文案并落 completed，原错误类型消失。该分支是否属于允许交付的降级须确认，不能以“有回复”替代 Run 执行事实。未找到其它生产代码直接对 `agent_runs` 写状态绕过仓储。

## 5. 取消、心跳和预算审查

### 取消

1. **真实请求链缺口。** 已有清空上下文入口 `C/interface/router.py:255` → Chat 应用／仓储 → `C/infrastructure/postgres_repositories.py:554–565` 持久化 `chat_turn_jobs.status='cancelled'` 和 `conversation_cleared`。A4 轮询 `A/application/agent_runtime.py:91–97` 只读当前 Run 的状态。搜索生产调用方未找到 `PostgresAgentRunRepository.cancel` 的消费者、也未找到从 Turn 取消到 Run 取消的连接。因此该用户操作不会实时阻止当前 Run 的下一次工具调用，也不持久化 Run 的 `cancel_reason`。启动探针若后来见到已取消的 Turn，会按通用 `owner_terminated` 写 failed，仍丢取消语义。
2. **三个名义检查点。** `model_loop.py:172–175,242–245,303–324` 在步骤前、批内每个调用处理前、工具结果记账后读取状态。用户取消路径没有调用 `asyncio.Task.cancel()`，不会为了收到用户取消而中断一个已经发出的外部动作，且正常返回的结果会先尝试记账。记账异常被既有 helper 捕获，因此不能保证此时一定落库。既有 `wait_for` 是总预算和工具超时机制，预算耗尽时仍会取消等待中的本地 coroutine，外部请求是否停止取决于工具适配器。
3. **取消窗口。** `model_loop.py:243–260,286–300` 在一次可挂起的通话进度回调前探测，回调期间取消仍会进入 executor。`model_loop.py:544–559` 的最后无工具补答也没有重新检查。若状态查询抛异常，Runtime 和 Loop 都将它解释为“继续”，取消事实无法确认时仍可开启下一步工具。一个已经开始的工具和一个在确认取消后才发起的新工具，应使用不同的处理。
4. **记账与返回。** Repository `cancel()` 写原因并 CAS，但接受空原因。`agent_runtime.py:139–141` 的注释称记录步数，实际只有日志且未带步数。CAS 输给取消时，运行时仍可能返回原计算的 `final_error` 或内容。必须通过实际状态＋原因读回，并定义取消后如何保全已经产生的审计结果与避免新交付。

### 心跳

`start` 初始化；模型成功返回后、每个进入记账分支的工具结果处理后各更新；finish/cancel 也写时间。整个模型或工具等待期间没有定时 heartbeat。心跳更新异常在 `model_loop.py:864–869` 被捕获，只影响观测。常见 6 步、4 次工具的成功路径约有 12 次 Run 行写入（含新建、终态，两类心跳按事件计），另外每步一次、每工具前后各一次同步取消读取，工具记账另有事务；拒绝或限额结果也可增加心跳和查询，不能把该估计当作硬上限。`db/postgres_connection.py:16–22` 每次开启连接，调用在 async 执行链内同步进行。频率按事件控制，无高频定时轮询，但压力数据与最长有效间隔未测。若 `started_at` 为空，恢复会读 `heartbeat_at` 决定 ownerless Run 是否失败，这与规范只用于观测/告警冲突，虽未创建第二租约。

### 预算

`agent_runtime.py:64–109` 从同一个 profile 和 timeout 参数创建快照以及执行预算。Loop 用 `profile.max_steps`、`profile.max_tool_calls`、单调时钟 deadline，`model_loop.py:286–300,736–774,861–862` 用剩余时长约束模型/工具等待，`execute_tool.py:90–98` 再以工具注册超时设内层上限。执行预算有真实调用链。`budget_json` 是快照，没有读取/控制/恢复行为。额外补答在主循环用完 max_steps 后还能再进行，数据里的 max_steps 不是总模型调用次数上限。deadline 在 Run INSERT 和初始消息构造之后才开始，状态和心跳 DB I/O、进度回调、取消清理也没有被一个顶层绝对 deadline 收束；deadline 耗尽后仍给调用至少 1ms。

设置 `B/shared/config/settings.py:969–971` 默认 45s、允许上限 180s。现有注册规格为 `desktop_dsh_task` 340s（`desktop_tools.py:457–464`）、`phone_run_task` 180s（`mobile_tools.py:801–809`）、`computer_exec` **100s**（`computer_tools.py:364–369`，150s 是同文件另一调用参数，不是该工具注册值）；其余 Computer 注册项也有 60、170、130、100s 等。这些工具在适用路由被选中时，如果运行到自报超时，会先被默认 Run 剩余预算打断；不代表每一次工具调用都会超时。340s 单靠当前设置上限无法容纳。规范 §3.3 明文约束，T3-B 将 Task 置后，A4 仍须提出可验收的兼容方案，例如注册/路由预算门禁并处理用户可见能力变更，或明确调整现有 Run/工具时限及运行上限，方案由用户确认。

## 6. 崩溃恢复审查

`main.py:180–193` 在 init_db 后、worker 启动前只跑一次收敛。`reap_runs.py:25–91` 读取仓储列表，`postgres_repository.py:146–158` 按 `started_at ASC NULLS FIRST` 取最多 200 条。调用方只认识 `chat_turn`，按 Turn ID 单独 SELECT 状态与到期布尔值，随后对 Run 做另一事务的 CAS。状态/租约证据与 Run 写入没有原子绑定。

| 场景 | 当前代码行为 | 判定 |
| --- | --- | --- |
| A. 执行中突然重启 | 若启动时旧 Turn 的租约还有效，Run 被保留；随后已有队列 worker 回收/重领 Turn（`C/infrastructure/async_postgres_repository.py:169–222`），未收束该 Run；A4 无第二次扫描。若启动前租约已过期，则探针直接把 Run 置 failed，队列尚未执行自己的回收。 | 快速重启可遗留永久 running。预先按到期时间收束仍在运行的旧 worker 有竞争窗口；当前条件允许旧 worker 尚未退场，甚至已经开始工具。无证据证明实际部署发生过误杀。 |
| B. Run running，所属队列终态 | 前 200 条、`chat_turn` 可查时，收束为 `failed/owner_terminated`，不动队列。Turn 为 cancelled 也走 failed。排在第 201 条之后及有 proactive 归属但未接入的运行不受该路径处理。 | 有限通过，缺覆盖范围与取消终态语义。 |
| C. Run 正在执行、所属队列有效 | `running && !lease_expired` 保留。NULL lease 同样被当作未过期。若 Turn 同一 ID 已被另一 worker 重新 claim，当前快照也可能保留属于旧 claim 的 Run。 | 正常有效队列不误终止；NULL 歧义、快照竞争需明确。按执行代次识别旧 owner 的完整 fencing 属 A1，A4 仍需在既有回收边界拿到足够的归属证据。 |
| D. Run 已 completed，再次启动 | running 查询排除已终态。若 SELECT 后被正常完成，收敛 CAS 写入为 0 并计数。 | 终态保持。重复恢复有条件更新保护；当前集成重启测试没有实际启动服务。 |
| E. 缺少有效 owner_ref | 已识别的 `chat_turn` 查不到记录视为失效并立即失败；未知 kind 返回 None 并永久保留。无 owner 的 Run 超过六小时可失败，更年轻或时间都为空则保留；仅有 heartbeat 时用心跳判断年龄。 | 缺失、无效、探测不明三种情况处置不同。未确认六小时兜底的适用数据和操作策略，且只有启动触发。过期无 owner 失败需要区分真正无队列与漏绑 owner；历史孤儿应预览、告警、确认范围，避免批量改写证据不足的记录。 |

额外可证实的边界是 200 条最旧有效/未知行能饿死第 201 条终态归属行，重复启动也可能一直扫同一批。单条数据库探测或 finish 抛异常会中断整个收敛和 lifespan 启动；`failed_to_write` 只统计 CAS 为 False，没有异常隔离。`finish(..., 0)` 会覆盖已有 step_count，且把观察用的 heartbeat 刷为当前时间，影响故障排查。上线前应区分“扫描失败”和“真的身份未知”，输出可观测的保留、失败和待复核结果。

## 7. 测试质量审查

### 7.1 独立执行记录

| 分类 | 命令或执行方法 | 观察结果 |
| --- | --- | --- |
| 已实际通过 | `python -B scripts/check_architecture.py` | `Architecture check passed`。在移除本项目 .env 和数据库文件的临时源码副本中复核通过；该检查结果不能覆盖公开入口直接持有 SQL 的问题。 |
| 已实际通过 | `git diff --check` | 退出码 0，Git 给出 CRLF 预警。此命令只覆盖跟踪 diff，未跟踪的 A4 源码另外阅读。 |
| 已实际通过 | 临时目录中经无 socket 回环的测试引导运行 pytest，参数见下 | **133 passed, 13 skipped, 22 subtests passed in 2.64s**。包含状态函数、恢复单元与 agent/chat/letters/proactive 相关行为。 |
| 已尝试，环境阻断 | 原生 `python -B -m pytest -q -rs -p no:cacheprovider Echo-backend/tests`（临时副本）及针对性启动 | 原生 Windows asyncio 测试在创建事件循环时卡在 `socket.accept → _fallback_socketpair → _make_self_pipe`。带 15 秒 faulthandler 的针对性启动输出了对应堆栈。属于环境阻断，无应用断言失败。 |
| 已执行但失败 | 第一次在测试进程内换用 Selector 且移除自唤醒 socket 的探针 | WinError 10022（空集合 select）；改用无 fd 时仅等待 timeout 的测试 shim 后通过。属于验收环境适配失败。 |
| 未执行／跳过 | PostgreSQL 13 个用例、独立 SQL、真实旧库升级/回滚、真实进程 kill 与重启 | PostgreSQL 测试 setUp 启动真实 DDL，测试主体会改写、删除测试数据。遵循本轮任何数据库不得修改的边界，未配测试 DSN。Docker 当前进程访问返回管道权限不足，也未尝试连接现有库。 |
| 全量回归已实际通过 | 同一测试引导下运行 `python -B -m pytest -q -rs -p no:cacheprovider -o faulthandler_timeout=20 Echo-backend/tests` 的等价参数 | **739 passed, 21 skipped, 2 warnings, 211 subtests passed in 18.76s**，退出码 0。13 项 A4 PostgreSQL 用例与 8 项既有 speaker lab 数据库用例跳过。全量引导另阻止出站 socket 连接，无 fd 时以最长 20ms 等待兼容线程回调。 |

复跑的 pytest 参数（从项目根目录表示路径，实际在临时工作目录，以绝对路径传入这六个模块）：

```powershell
python -B -m pytest -q -rs -p no:cacheprovider Echo-backend/tests/test_agent_run_state.py Echo-backend/tests/test_agent_run_repository.py Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_async_chat_feature.py Echo-backend/tests/test_letters_feature.py Echo-backend/tests/test_proactive_chat_feature.py
```

实际执行器为 `python -Bu -` 中的 `pytest.main([...])`，参数与上式相同。Python 3.13.12、pytest 9.1.1。隔离目录无项目 .env，关闭插件自动加载和 pytest 缓存，清除集成测试 DSN，设置无效 DATABASE_URL，并在测试进程内封锁仓储数据库连接。因 Windows 回环环境阻断，兼容引导使用 `WindowsSelectorEventLoopPolicy`，仅在该测试进程跳过自唤醒 socket；Selector 无 fd 时仅等待定时器。它适用于 fake I/O 的调用链验证，不能证明原生网络、PostgreSQL 或部署行为。

### 7.2 独立故障注入

执行方式为临时工作目录内的 `python -Bu -`，用现有 `_build_orchestrator`、FakeWebSearch 和最小纯内存仓储替身。没有新增仓库测试代码。

| 注入 | 观察结果 |
| --- | --- |
| 初始消息构造抛 `ValueError` | 异常传播，仓储仍 `running`，零次 finish。 |
| Loop 抛出 `asyncio.CancelledError` | 传播到调用方，仓储仍 `running`，零次 finish。此处是服务器／父协程中断模拟，与用户协作取消不同。 |
| 通话进度回调将 Run 状态置取消 | 最终返回 cancelled；在取消之后实际调用 FakeWebSearch **1 次**，仓储替身记录一次 `search_web`。 |
| 心跳写入抛 `RuntimeError` | Runtime 和仓储替身最终均为 completed。 |
| 前 200 条有效，第 201 条所属队列已结束 | `scanned=200, kept=200`，零写入。 |
| 新近 ownerless、无法识别的归属、只有 7 小时前 heartbeat 的孤儿 | 前两条保留，第三条被 `abandoned_no_owner` 终止。 |
| 真实启动探针＋内存行；仓储 SQL 参数捕捉 | 第一次有效保留；模拟队列随后完成，原 Run 仍 running；显式再次调用才写 failed，第三次零写入。缺行返回 False，未知 kind 返回 None。仓储直接提交五组非法 finish SQL 参数和空 cancel 原因，均未拒绝；游标替身只验证 SQL 参数及应用校验，不代表真实 PostgreSQL 并发试验。 |

### 7.3 用例是否验证了真实行为

| 覆盖项 | 已有测试和局限 |
| --- | --- |
| 正常/异常迁移 | `test_agent_feature.py:1827–1921` 验证 Runtime + Loop + fake 仓储。真实仓储集成用例会读取落库状态，但 failed 测试主动填写错误、completed 测试主动传 None，均未验证仓储拒绝错误字段和非法目标。 |
| 同一 Run 并发 | `test_agent_run_repository.py:117–130` 顺序执行 complete、fail；只覆盖终态后的第二次写入，没有线程/进程、双连接、锁等待或同时发起写入。 |
| 取消检查 | Loop 测试在模型产出工具或工具处理器执行时手改 fake 状态，验证跳过工具及停止后续工具，确有行为断言。但未覆盖循环第一次进入前已取消、进度回调间隙、查询失败、真实清空上下文 → Run 取消、数据库原因和结果的一致性、用户取消与 server shutdown 的区分。 |
| 心跳与预算 | 集成测试读实际 heartbeat 并查无 lease 列，断言 `after >= before` 允许没有更新。feature 测试验证有心跳方法调用、预算参数形状和常规超时；没有验证长等待中观测陈旧、写入失败、禁注册超预算、`max_steps` 补答例外。 |
| 恢复与归属 | DB 集成的 `owner_active=lambda ...` 返回常量，只测 Run 更新；不查候选 Turn、不进 startup、不模拟回收／重领或断电。单测覆盖活跃、终止、未知、无归属年龄和重复处理；没有 200 条分页、队列取消、归属缺省或多实例写入。 |
| 迁移、兼容及回滚 | 有 CHECK 拒绝未知值和 Python schema 重放的真实 SQL 测试；缺独立 SQL 旧结构迁移、旧状态实测、失败回滚、双迁移入口及旧代码并存/回滚测试。 |
| 旧测试变更 | Git diff 未删除旧用例或断言，改了 fake 签名、补数据字段和行为测试，新增的文件级 ruff 参数忽略会覆盖整个 Agent 测试文件。Fake.finish 总返回 True，不能据该类测试判断竞争后的结果一致。 |

## 8. Bug 清单

优先级按影响排序。已复现指本地故障注入或 SQL 参数捕捉；生产数据/真实 PostgreSQL 未修改。静态证据成立的缺口也在表中标明。

| 优先级 | 文件与行号 | 问题 | 复现条件 | 影响 | 修改建议 |
| --- | --- | --- | --- | --- | --- |
| P0 · F01 | `B/main.py:162–193,220`；`C/infrastructure/async_postgres_repository.py:169–222`；`A/infrastructure/postgres_repository.py:146–158` | 启动单次扫描遗漏之后队列到期或新 owner 接手的旧 Run，固定 200 条会饿死后续记录。 | worker 挂掉、租约未到期即重启；或前 200 行一直保留，第 201 行归属已结束（已复现后者）。 | Run 永久 running，无法通过 A4 崩溃恢复验收。 | 在既有队列回收/终态边界对确认为旧执行的 Run 收敛，辅以有游标及错误统计的复查。无须建立 Run 租约。 |
| P0 · F02 | `C/infrastructure/postgres_repositories.py:554–565`；`A/application/agent_runtime.py:91–97`；`A/application/model_loop.py:242–300` | 现有取消没有传到 Run，且进度回调在检查与执行之间可让已取消 Run 再调用工具。 | 执行时清空上下文；或在 `on_progress_text` 内持久化取消（已用 fake 重现后者）。 | 用户已取消仍可能新发外部动作，且真实入口缺 Run 取消原因。 | 接通既有 Turn 取消事实与 Run 取消及原因；在最后一个可挂起边界后重检，对有副作用工具明确探测失败策略。保留已开始动作的结果。 |
| P1 · F03 | `A/application/reap_runs.py:45–81`；`B/main.py:169–177` | 身份证据不完整；租约仅过期就按 owner_terminated 结案，ownerless 路径使用 heartbeat 年龄。 | 启动时队列仍标 running 但租约过期；或无 owner、无 started_at、只有老 heartbeat（已复现后者）。 | 到期与队列完成回收混淆；可能过早终止仍在退场的执行。失联 Run 的观测心跳成了终态判据。 | 等所属队列的回收/终态事实，或明确协调后的启动交接规则。以独立的迁移审计策略处理 ownerless 历史数据，不用 heartbeat 判终态。 |
| P1 · F04 | `A/application/agent_runtime.py:73–113`；`A/application/model_loop.py:636–652` | Run 成功创建后，消息装配／循环外异常和父协程中断可逃逸。 | `initial_messages` 抛错；Loop await 被父协程取消（均已注入）。 | 无终态，叠加 F01 后可能永久运行。 | 对创建成功后的执行全段保证收束，区分中断与用户取消，保留原异常和 CAS，不用无条件覆盖。 |
| P1 · F05 | `A/infrastructure/postgres_repository.py:90–135`；`scripts/sql/a4_agent_run_state.sql:51–67` | 仓储可写非法终态和无效原因，`finish(RUNNING)` 不消耗 CAS 条件。 | 调用 finish 传 PENDING/RUNNING、COMPLETED＋错误、FAILED 无错误、CANCELLED 无原因；或 cancel 空原因。 | 完成记录错误、重复 finish 成功、失败/取消不可审计。 | 在仓储入口保证终态和值域，评估经历史数据预检后的 DB 不变量；用非法输入与双连接测试验收。 |
| P1 · F06 | `A/application/model_loop.py:551–635,704–707`；`A/domain/run_outcome.py:34–40`；`A/application/agent_runtime.py:113–152` | 降级交付和实际执行事实混用，CAS 输家只对齐状态，Runtime 把降级错误清掉。 | 步数耗尽后生成补答，或辅助模型失败后用确定性回退；或 finish 遇到恢复/取消先写。 | 库里出现“成功”掩盖执行降级，上层可能收到失败却无错误或继续消费本地产物。 | 明确和确认降级语义，终态处理共用一个契约；CAS 失败读完整持久化结果，定义丢失写入权后的交付处理。 |
| P1 · F07 | `B/shared/config/settings.py:969–971`；`A/application/model_loop.py:286–300,551–560,861–862`；`A/infrastructure/tools/desktop_tools.py:457–464`、`mobile_tools.py:801–809`、`computer_tools.py:364–369` | 注册工具超时超出 Run 总预算，旧 deadline 仅包住部分等待且最后补答可超过 max_steps。 | 使用默认 45s，选中相应工具且执行超过剩余时间，或把主循环步数用尽。 | 长工具先被外层截断，副作用可能处于完成状态未知；预算记录与硬限制不等价。 | 由用户确认可兼容的预算/路由方案，在当前架构解决配置冲突，加入有效预算与失败边界测试。 |
| P1 · F08 | `B/features/proactive_chat/application/worker.py:69–126,518–546`；`A/public.py:33–46`；`B/main.py:169–177` | 已有 proactive job 的 Run 没传队列归属、也没有对应查询。 | 走主动 job 调用 `run_chat_agent` 的分支并在 Run finish 前中断。 | 启动无法依据真实 job 状态恢复，走不可靠的 ownerless 分支。 | 仅在既有调用链透传 job ID 与 owner 类型，查询归属状态；明确同步入口的真实无队列策略。 |
| P2 · F09 | `A/application/reap_runs.py:48–81`；`A/infrastructure/postgres_repository.py:103–110` | 收敛把 step_count 改为 0、刷新最后心跳；单次探针异常会中止 lifespan。 | 遗留行有累计步数，或者启动时单条 owner 查询/finish 失败。 | 故障取证失真，一次收敛错误可能放大成服务启动失败。 | 专用收敛写入保留原进度和最后观测时间，记录单条异常并定义启动策略。 |
| P2 · F10 | `B/tests/test_agent_run_repository.py:117–141,157–173,195–238`；`scripts/sql/a4_agent_run_state.sql:17–79` | 并发、真实归属恢复、独立 SQL 升级和回滚等关键验收没有对应真实行为测试；自动/手动迁移记账不同。 | 检查仓储用例的顺序更新、lambda 归属与仅重放 Python schema。 | 测试通过也不能排除跨事务、旧库或启动问题。 | 在授权的临时 PostgreSQL 环境补真实双连接、完整队列和旧表夹具，执行独立 psql 及回滚并核对 schema marker/行状态。 |
| P2 · F11 | `A/application/agent_runtime.py:139–141`；`A/infrastructure/postgres_repository.py:122–135`；`A/domain/run_outcome.py:30–40` | 取消后的实际步数未持久化；timed_out / blocked 缺真实映射，pending 只为默认和兼容。 | 工具执行后取消；触发既有超时／工具路由拒绝。 | 状态审计粒度不足，枚举覆盖无法证明生命周期完整。 | 关闭取消审计缺口；先与用户确认哪些现有分支应产生新 Run 状态及调用方兼容策略。 |
| P3 · F12 | `C/public.py:51–75`；`A/application/model_loop.py:193,321,864–869`；`B/db/postgres_connection.py:16–22` | 公开门面直接持有 SQL，热路径新增同步短连接与心跳写入，没有压力数据。 | 工具密集或数据库慢时；是否形成用户可感知延迟未测。 | 分层可维护性下降，潜在尾延迟。 | 将查询放回 Chat 基础设施，公开稳定查询入口；按实际连接和延迟指标决定是否合并或节流。 |

## 9. 与 DeepSeek 交付声明的差异

| 交付声明 | 独立核对 |
| --- | --- |
| “Run 状态机完整，7 态 + CHECK + CAS” | 七态与针对正常终态的 CAS 有代码。存在 `finish(PENDING/RUNNING)` 和终态字段组合漏洞。报告自己也披露了 timed_out / blocked 未自动映射，不能算业务覆盖。 |
| “取消机制有效” | 有 DB 轮询和仓储取消写入，常规 fake 用例有效。真实取消入口未接通，入口回调窗口已复现一次取消后新工具调用。 |
| “心跳只观察、预算有效” | 更新与硬等待预算真实存在。恢复会在没有 started_at 时用 heartbeat 决定终态；工具时限冲突是未完成的硬要求，`computer_exec` 注册值为 100s。 |
| “启动恢复正确，活跃 owner 不误杀” | 标准查到有效 Turn 时保留属实。只扫一次 200 条，队列随后变化不会触发收敛，且对仅过期队列和 owner 不全的处理不能达成同样的保证。 |
| “降级原因只进日志，状态与错误已统一” | Runtime 丢掉降级错误且没有对应的最终原因日志；并发状态回读没有回读错误。proactive 的主判定实际使用 `status != COMPLETED`（`B/features/proactive_chat/application/worker.py:549–550`），与工程记录泛称依赖 `== FAILED` 不符。 |
| “迁移安全、幂等通过、有回滚” | 静态 additive 主路径兼容已有代码的四种状态。测试重放新结构，报告另有三行旧结构的书面输出，缺独立 SQL 执行日志、回滚验证和实际旧库分布。结构回滚会删除新增事实；文档优先采用停写后回滚代码并保留新列。 |
| “complete/fail 并发只一个成功、故障恢复已测” | 两次顺序执行 CAS 和注入真假 owner 都是真测试；不等价于双连接竞争、真实队列表证据、真实服务启动/崩溃。真实 kill 未做也已在原报告披露。 |
| “全量 752 passed / 8 skipped；专项 24 / 集成 13” | 独立全量结果与开发方相差 13 个通过项和 13 个跳过项，与本次关闭 A4 集成 DSN 一致。PostgreSQL 通过主张仍属开发方记录；未独立验证生产状态、其本地库与备份内容。 |
| 文件变更清单 | 报告标题标“修改 14、新增 4”，实际其修改表列 15 项且与 Git 统计一致，新增表列 5 项并另有交付文档。范围结论根据 Git 和文件执行链。 |

## 10. 最终验收建议

**暂停 A4 验收并返工。A4 的验收阻塞同时是进入 A1 的阻塞。**

1. 优先处理 F01、F03、F08。让既有队列的终态或回收事实能够收敛所属旧 Run，覆盖快速重启、连续两次启动、仍有效队列和 200 条以上候选。先确认历史 ownerless 的处置规则与同步入口语义，再启用会批量写终态的策略。
2. 处理 F02、F04、F05、F06。把现有取消入口接入，关闭进度回调后的窗口；统一终态字段与返回结果，在创建后确保异常能留下执行事实。取消后的外部结果继续记账，用户可见降级语义先确认。
3. 就 F07 提交一个可运行的当期预算方案。若涉及调整工具可见性、延长 Run 上限或限制工具现有行为，先确认产品影响。在同一轮明确 F11 中各新增状态的语义和消费者兼容方式。
4. 在用户授权可写的临时 PostgreSQL 上补齐 F10，然后复核 F09 的收敛可观测性。验收至少需要真实队列与 Run 的持久化结果、双连接终态竞争、独立 SQL 的旧结构升级与失败回滚，以及真实进程异常退出后一次重启即可最终收敛。
5. A1 可负责队列级 `lease_generation` fencing、`recovery_count` 与业务重试计数分离，以及防止旧队列 owner 在新 claim 后继续回写的完整保障。A4 当前应完成基本生命周期和基于既有队列事实的恢复；保留已批准的单一租约事实源。

本次只提交审查及替代方案。没有执行修复、生产迁移或 A1。

