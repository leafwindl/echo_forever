# Echo A4 技术实施方案与测试清单

日期：2026-12-13
依据：《规范 v2.1.3》§3.3 / §3.6 / §1.4、《演进路线图 v2.1.3》A4、ADR-029、ADR-005。
性质：**实施方案，不是代码变更。** 本文件不含任何代码修改；所有数据库测试必须在隔离库执行，**禁止连接生产库**。
前置：T1 批准（技术规范主体）。

---

## 一、目标与边界

### 1.1 目标

让一次 Agent Run 有可验证的生命周期；进程崩溃后不再留下永久 `running` 的僵尸记录。

### 1.2 明确边界（v2.1.3 §1.4 R1）

| 做 | 不做 |
| --- | --- |
| `agent_runs` 加执行事实字段（心跳、取消原因、预算、归属） | **不加 `lease_generation` / `lease_expires_at`**——租约归 claim 型表 |
| 7 态状态机 + DB CHECK | 不给 `agent_runs` 建独立回收逻辑 |
| 依据所属队列行收敛超期 `running` | 不动 `chat_turn_jobs` / `proactive_chat_jobs` / `outbound_deliveries` 的 claim |
| 统一完成态与 `error_code` 口径 | 不改 `model_loop` 的重试预算与工具循环 |
| `AgentRunStatus` 枚举扩展 | 不改前端/客户端协议（除非客户端消费 run 状态，当前未验证） |

---

## 二、现状核查（只读事实）

| 项 | 事实 | 证据 |
| --- | --- | --- |
| `agent_runs` 表结构 | 无 CHECK；`status VARCHAR(32) DEFAULT 'pending'`；有 `step_count`/`max_steps`/`error_code`/`started_at`/`finished_at` | `db/postgres_schema.py:423-437` |
| 无租约字段 | 无 `lease_*`、无 `cancel_reason`、无 `budget`、无归属引用 | 同上 |
| 状态枚举 | 只有 `COMPLETED` / `FAILED` | `features/agent/domain/entities.py:15-17` |
| 写入点 | `start()` 直接写 `running`；`finish()` 写 completed/failed | `features/agent/infrastructure/postgres_repository.py:10-21,52-61` |
| 完成态口径矛盾 | `model_loop.py:555-566` fallback 成功时 `completed=True` 且 `error_code='agent_step_limit'`；`agent_runtime.py` 据此记 COMPLETED；仓储按 `error_code` 落 `failed` | 三处不一致 |
| 崩溃收敛 | 无扫描、无回收，`running` 永久残留 | 全仓无读取/收敛路径 |
| 所属队列关系 | Run 由 Turn 触发，`chat_turn_jobs.agent_run_id` 记录关联 | `db/postgres_schema.py:697` |

**关键结论**：Run 的生命周期必须跟随**触发它的队列行**；`agent_runs` 只是事实记录，不能自建租约。

---

## 三、设计

### 3.1 Schema 变更

```sql
-- 执行事实字段
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS cancel_reason TEXT;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS budget_json JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS owner_ref TEXT;           -- 形如 turn:<turn_id> / job:<job_id> / task:<task_id>
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS owner_kind VARCHAR(16);   -- turn / proactive_job / task

-- 状态 CHECK（先清历史非法值，再加约束；顺序不可调换）
-- 允许：pending / running / completed / failed / cancelled / timed_out / blocked
ALTER TABLE agent_runs ADD CONSTRAINT agent_runs_status_check CHECK (status IN (...));

-- 索引：按状态+时间扫描超期 running；按 owner 反查
CREATE INDEX IF NOT EXISTS idx_agent_runs_status_started ON agent_runs(status, started_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_owner ON agent_runs(owner_kind, owner_ref);
```

**迁移注意**：

- 全部为 `ADD COLUMN`（向后兼容），无删改列；
- `owner_ref` / `owner_kind` 对历史行为 NULL，允许 NULL；
- 历史 `running` 行在部署后由收敛逻辑处理，不在迁移脚本里直接改状态（避免与 A1 的迁移窗口冲突）。

### 3.2 状态机

```text
pending ──> running ──> completed
                    ├──> failed
                    ├──> cancelled
                    ├──> timed_out
                    └──> blocked
```

规则：

| 规则 | 内容 |
| --- | --- |
| R1 | 只允许单向迁移；终态不可回退 |
| R2 | `completed` 时 `error_code` 必须为 NULL |
| R3 | `failed` / `timed_out` / `blocked` 时 `error_code` 必须非空 |
| R4 | `cancelled` 时 `cancel_reason` 必须非空 |
| R5 | 同一 run 的 `finish` 只能成功一次（CAS：`WHERE status='running'`） |
| R6 | 收敛只允许 `running → failed`（`error_code='owner_terminated'` 或 `worker_lease_expired`） |

### 3.3 完成态口径统一

当前矛盾根源：`model_loop` 返回 `completed=True` + `error_code`，`agent_runtime` 与仓储各自解释。

统一规则（三处共用同一纯函数，例如 `resolve_run_outcome(completed, error_code)`）：

| 输入 | 输出 |
| --- | --- |
| `completed=True` 且 `error_code` 为空 | `completed`, `error_code=NULL` |
| `completed=True` 且 `error_code` 非空 | **`failed`**（不掩盖错误），保留 `error_code` |
| `completed=False` 且 `error_code` 为空 | `failed`，补 `error_code='unknown_failure'` |
| `completed=False` 且 `error_code` 非空 | `failed`，保留 `error_code` |

纯函数放 `features/agent/domain/`，三处调用同一份，禁止各写一套。

### 3.4 收敛逻辑（启动时执行一次 + 周期执行）

```text
对每条 status='running' 的 run：
  1. 按 owner_kind/owner_ref 查所属队列行
  2. 若所属行已终止（completed/failed/cancelled/superseded）→ 收敛 run 为 failed(owner_terminated)
  3. 若所属行仍 running 且其租约未过期 → 保留
  4. 若所属行仍 running 但租约已过期 → 由该队列的回收方处理；run 不独立回收
  5. 若 owner_ref 为空（历史行）→ 按 started_at 超过阈值收敛
```

**硬规则**：

- 收敛只改 `status`/`error_code`/`finished_at`，不改 `step_count`；
- 收敛必须幂等（重复执行结果一致）；
- 收敛不得与 A1 的 `lease_generation` 混淆：A4 不写该字段。

### 3.5 代码改动清单（文件级，不含实现）

| 文件 | 改动 |
| --- | --- |
| `db/postgres_schema.py` | 加 5 个字段、CHECK、2 个索引 |
| `features/agent/domain/entities.py` | `AgentRunStatus` 扩为 7 态 |
| `features/agent/domain/run_outcome.py`（新） | `resolve_run_outcome` 纯函数 |
| `features/agent/infrastructure/postgres_repository.py` | start 写 owner/heartbeat；finish 用纯函数；加 `reap_abandoned()` |
| `features/agent/application/agent_runtime.py` | 用纯函数判定状态；心跳写入 |
| `features/agent/application/model_loop.py` | 不改逻辑，只保证 error_code 语义 |
| `main.py` | 启动时调用一次 `reap_abandoned()`；按需加周期任务 |

**禁止**：在 A4 中改 `chat_turn_jobs` 的 claim、加 `lease_generation`、动 `process_turns.py`。

---

## 四、实施步骤

| 步 | 内容 | 产出 | 验证 |
| --- | --- | --- | --- |
| 1 | 写 schema 变更 SQL 与回滚 SQL | 迁移脚本 | 隔离库执行通过 |
| 2 | 加字段（不带 CHECK） | 列存在 | `\d agent_runs` 核对 |
| 3 | 写 `resolve_run_outcome` 纯函数 + 单测 | 纯函数 | 4 种输入 4 种输出 |
| 4 | 改 `AgentRunStatus` 与仓储 finish | 状态落库一致 | 单测 |
| 5 | 加 `reap_abandoned()` + 单测 | 收敛函数 | 幂等测试 |
| 6 | main.py 启动时调用 | 启动收敛 | 隔离库集成测试 |
| 7 | 加 CHECK（清历史非法值后） | 约束生效 | 插入非法值被拒 |
| 8 | 回归 agent 相关测试 | 全绿 | `python -m pytest Echo-backend/tests -q` |

**每步都可独立回滚**：步 1–6 只加列与代码，步 7 是唯一加约束的动作。

---

## 五、测试清单

### 5.1 单元测试（无 DB）

| ID | 用例 | 期望 |
| --- | --- | --- |
| U1 | `resolve_run_outcome(True, None)` | `completed` |
| U2 | `resolve_run_outcome(True, 'agent_step_limit')` | `failed` + 保留 error_code |
| U3 | `resolve_run_outcome(False, None)` | `failed` + `unknown_failure` |
| U4 | `resolve_run_outcome(False, 'provider_timeout')` | `failed` + 保留 |
| U5 | 非法状态迁移（completed → running） | 被拒 |
| U6 | 终态再次 finish | 返回 False / 不改变 |
| U7 | `cancelled` 缺 `cancel_reason` | 被拒（应用层校验） |

### 5.2 集成测试（隔离库）

| ID | 用例 | 期望 |
| --- | --- | --- |
| I1 | start → finish(completed) | 库中 `completed`，`error_code IS NULL` |
| I2 | start → finish(失败) | `failed`，`error_code` 非空 |
| I3 | start 后进程"崩溃"（不 finish），所属 turn 已 completed | 收敛为 `failed(owner_terminated)` |
| I4 | start 后所属 turn 仍 running 且租约有效 | 收敛不动它 |
| I5 | 归属未知（`owner_ref` 为空）且超阈值 | 收敛为 `failed` |
| I6 | 收敛重复执行两次 | 第二次零变更 |
| I7 | 两个并发 finish | 只有一个成功 |
| I8 | 心跳更新 | `heartbeat_at` 前进 |
| I9 | 插入非法状态 | CHECK 拒绝 |

### 5.3 故障注入

| ID | 场景 | 期望 |
| --- | --- | --- |
| F1 | finish 前 kill 进程 | 重启后收敛为 failed，不永久 running |
| F2 | 收敛过程中 kill | 重启后再次收敛成功（幂等） |
| F3 | 所属队列行被删除 | 收敛为 failed(owner_terminated)，不抛未捕获异常 |
| F4 | `heartbeat_at` 写失败 | 不影响主流程；记录告警 |

### 5.4 回归

| ID | 范围 |
| --- | --- |
| R1 | `python -B scripts/check_architecture.py` 通过 |
| R2 | agent 相关既有测试全绿 |
| R3 | 真实一次对话（隔离环境）产生完整 run 记录，状态正确 |
| R4 | 取消流程：取消后 run 记 `cancelled` + `cancel_reason` |

---

## 六、验收标准映射（对应路线图 A4）

| 路线图验收项 | 对应测试 |
| --- | --- |
| 崩溃后重启，`agent_runs` 不再永久 `running` | F1、I3、I5 |
| `completed=True` 时 `error_code` 必须为空 | U1、U2、I1 |
| 同一 run 的 complete 与 fail 不能同时成功 | U6、I7 |
| 新增单测覆盖状态迁移与收敛 | U1–U7、I1–I9 |
| 收敛依据是所属队列行的状态 | I3、I4、F3 |

---

## 七、风险与回滚

| 风险 | 应对 |
| --- | --- |
| 加 CHECK 时历史非法值导致失败 | 先只读统计非法值，清成合法值后再加约束 |
| 收敛误杀仍在执行的 run | 收敛只动"所属行已终止"或"超阈值且无归属"的记录；有租约的不动 |
| 口径统一改变历史统计 | 迁移前导出统计，迁移后对比；差异必须有解释 |
| `reap_abandoned()` 在大表上慢 | 只扫 `status='running'`（有索引）；限制每批条数 |
| 客户端消费 run 状态 | **未验证**；改前查客户端是否使用 `run_id`/状态 |

**回滚**：只回滚代码，新列保留无影响；若已加 CHECK，先删除约束再回滚（不删数据）。

---

## 八、明确不做

- 不在 A4 中加 `lease_generation`/`lease_expires_at`（A1 负责）；
- 不改 turn 的 claim/回收逻辑；
- 不改模型重试预算、工具循环、交付门禁；
- 不做 Run 级前端展示；
- 不连接生产库、不执行生产迁移；
- 不引入新的后台框架或任务队列。

---

## 九、开工前的检查清单

1. T1 已批准；
2. 隔离测试库可用，且确认 `ECHO_LAB_DB_TEST` 等保护生效；
3. 生产库**只读**导出 `agent_runs` 状态分布（不写）；
4. 确认客户端是否消费 `run_id` / run 状态；
5. 确认 `agent_runs` 当前行数（决定收敛批大小）；
6. 备份方案已就绪（生产执行时使用，本阶段不用）。

---

*本方案不含代码变更。A4 完成后，才进入 A1 的迁移演练；A1 之前禁止任何生产库写操作。*
