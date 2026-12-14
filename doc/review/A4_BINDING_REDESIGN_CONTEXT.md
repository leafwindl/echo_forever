# A4 绑定与启动时序：外部评审上下文包

> 用途：给外部架构评审的最小自包含材料。项目代码不在你手上，请只基于本包判断。
> 你不需要写代码，只需要回答第 6 节的三个问题，并指出方案里的逻辑漏洞。

---

## 1. 任务与不可协商的约束

**项目**：Echo，Python 3 + FastAPI + PostgreSQL 16 的模块化单体。22 个 feature，分层为 Interface / Application / Domain / Infrastructure，每个仓储自己开连接与事务，feature 之间只能通过 `public.py` 门面或端口协作。

**当前阶段 A4**：给 `agent_runs` 建立完整生命周期（状态机、取消、心跳、预算、执行归属、服务重启后的遗留恢复）。

**已批准且不可违反的约束**（来自冻结的架构规范 v2.1.3）：

1. **`agent_runs` 只记录执行事实，不拥有租约**。严禁加 `lease_generation` / `lease_expires_at`。租约只属于 claim 型队列表（`chat_turn_jobs`、`proactive_chat_jobs`、`outbound_deliveries`、未来 `agent_tasks`）。
2. **A4 不实现 A1 的完整 fencing**。队列级 `lease_generation` + `recovery_count` 属于 A1，A4 不能提前做，但 A4 的恢复必须至少在单实例+重启场景下正确。
3. **`heartbeat_at` 只用于观测告警，绝不能作为回收依据**。
4. 不重写既有执行内核（Runtime / ModelToolLoop / TurnPolicy / ToolExecutor），只做增量。
5. 分层：Agent 不能 import Chat 的内部；Chat 可以调 Agent 的 public 门面。
6. 既有队列的状态机不能改（`chat_turn_jobs` 已有 collecting/queued/running/completed/failed/cancelled 与 `attempt_count`、`lease_expires_at`）。

---

## 2. 系统结构

### 2.1 三张表（A4 目标结构）

```sql
-- 既有表：Chat 的领取事实源
chat_turn_jobs (
    turn_id TEXT PK,
    user_id TEXT,
    status VARCHAR,              -- collecting | queued | running | completed | failed | cancelled
    attempt_count INT,           -- 每次被 claim 时 +1
    max_attempts INT,
    lease_expires_at TIMESTAMPTZ,-- 队列租约
    agent_run_id TEXT,           -- 运行期绑定的 Run（本方案的关键）
    ... 消息范围、时间戳
)

-- 既有表：Proactive 的领取事实源（注意：目前没有 agent_run_id）
proactive_chat_jobs (
    job_id TEXT PK,
    status VARCHAR,              -- pending | running | retry_wait | succeeded | failed | ...
    attempt_count INT,
    lease_expires_at TIMESTAMPTZ,
    ... 
)

-- A4 新增/扩展：执行事实表，无租约
agent_runs (
    run_id TEXT PK,
    user_id TEXT,
    trigger_type VARCHAR,
    status VARCHAR,              -- pending | running | completed | failed | cancelled | timed_out | blocked
    objective TEXT,
    step_count INT,
    max_steps INT,
    error_code TEXT,
    cancel_reason TEXT,
    budget_json JSONB,
    heartbeat_at TIMESTAMPTZ,    -- 仅观测
    owner_ref TEXT,              -- 指向 chat_turn_jobs.turn_id / proactive_chat_jobs.job_id
    owner_kind VARCHAR,          -- 'chat_turn' | 'proactive_job'
    owner_bound_at TIMESTAMPTZ,  -- 当前方案的绑定标记（本次评审要决定是否保留）
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
)
```

### 2.2 执行链路

```text
Chat worker 循环:
  claim_due_turn()  -- 同一 SQL 里: status='running', attempt_count+1, 写 lease_expires_at
        │
        ▼
  load_batch() -> prepare() -> AgentTurnRuntime.run()
        │
        ▼
  runtime: start() 插入 agent_runs(status=running)  -- 独立事务
        │
        ▼
  绑定 Turn（目前独立事务，第二轮才加）
        │
        ▼
  ModelToolLoop: 模型调用 / 工具调用 / 交付
```

**关键事实**：`agent_runs` 插入与 `chat_turn_jobs.agent_run_id` 更新是**两次独立提交**，中间有窗口。

---

## 3. 问题现象（四轮独立审查，全部 FAIL）

### 第 1 轮
- 启动只扫一次 + 固定 200 条 → 遗留 Run 永久 running。
- 真实取消入口（清空上下文）只取消 Turn，不取消 Run。
- 租约仅过期就判 `owner_terminated`；ownerless 用 `heartbeat_at` 判年龄。

### 第 2 轮
- 根因：`chat_turn_jobs.agent_run_id` 原本只在 Turn **完成时**写入，Run 执行期间为空 → 恢复器无法区分新旧执行。

### 第 3 轮（加了"Run 创建后立即绑定"）
- **F01-A**：新 Run 已创建、尚未绑定时，恢复器看到 Turn 仍指向旧 Run，把新 Run 判 `owner_terminated`。
- **F01-B**：绑定 SQL 不校验领取身份，旧执行的迟到绑定能覆盖新 Run ID。

### 第 4 轮（加了 `owner_bound_at` 标记 + `attempt_count` 校验）
- **R03-01**：`owner_bound_at IS NULL` 且 Run 年龄 > 60s → 恢复器**完全不查队列**直接判失效。触发面：标记写失败、Proactive 路径从不写标记、旧数据该列为 NULL。结果：**有效 Run 被误杀**。
- **R03-02**：`mark_owner_bound` 返回 False 或抛异常 → Runtime 只记日志，**继续调用模型 2 次、工具 1 次**。
- **R03-03**：本地结果为 completed、`finish` CAS 输给用户取消时，走"输家分支"直接返回，**漏记实际步数**。

### 四次失败的共同根因（审查方结论）

> "队列已绑定" 和 "Run 可以开始执行" 是两次提交，恢复器却用一个可能缺失的时间戳去推断两者。

---

## 4. 当前关键代码（简化）

```python
# agent_runtime.run()，当前实现
run_id = repository.start(...)               # 事务 1：INSERT agent_runs(status='running')

if turn.on_run_started is not None:          # 事务 2：绑定（chat 侧 SQL）
    try:
        bound = bool(turn.on_run_started(run_id))
    except Exception:
        bound = True                          # 曾经的错误：异常当成功
    if not bound:
        repository.cancel(run_id, "owner_unavailable", 0)
        return CANCELLED
    try:
        repository.mark_owner_bound(run_id)   # 事务 3：写 owner_bound_at
    except Exception:
        logger.warning(...)                   # 当前错误：吞掉继续

# 循环内取消探测
def _is_cancelled():
    if repository.get_status(run_id) == "cancelled": return True
    if turn.is_owner_cancelled is not None:       # 读 chat_turn_jobs.status
        return turn.is_owner_cancelled()
    return False
```

```python
# 当前绑定 SQL（chat 侧）
UPDATE chat_turn_jobs
SET agent_run_id = %s, updated_at = NOW()
WHERE turn_id = %s
  AND status = 'running'
  AND attempt_count = %s            -- 本次领取快照
  AND lease_expires_at > NOW()
```

```python
# 当前恢复探针（main.py）
if run.owner_bound_at is None:
    if now - run.started_at > 60s:
        return False                 # ← R03-01：不查队列直接判死
    return None
state = queue_state(owner_kind, owner_ref)   # status, lease_expired, agent_run_id
if state.status != "running": return False
if state.lease_expired: return None
return state.agent_run_id == run_id
```

---

## 5. 两个候选方案

### 方案 A：同事务原子启动（审查方首选）

在**同一个 PostgreSQL 事务**内完成：校验当前 Turn 领取 → 写 `agent_runs` 行（状态如 `starting`）→ 写 `chat_turn_jobs.agent_run_id`。

- 优点：只有一个提交边界，"绑定"与"可执行"原子一致，恢复器无需推断。
- 代价：现有每个仓储自开事务，跨 `chat_turn_jobs` 与 `agent_runs` 同事务需要改连接传递（例如引入 UnitOfWork / 事务上下文）；Agent 与 Chat 分层也会被打破（Agent 不能写 Chat 表）。

### 方案 B：绑定前置于创建（我推荐）

```text
1) claim Turn（attempt_count=N，租约有效）
2) [单条原子 UPDATE] 校验领取 + 写 Turn.agent_run_id = R
     WHERE turn_id=? AND status='running' AND attempt_count=N AND lease_expires_at > NOW()
     成功 = "当前领取关联 R"已持久化
3) INSERT agent_runs(run_id=R, status=running)
     成功 = "R 可执行"已持久化
4) 启动确认：重查 Turn 仍 running 且 agent_run_id == R
     失败/异常 → 立即收敛 R，零模型零工具
5) 执行
```

恢复器**只查队列行，不查任何时间戳**：

| Turn 状态 | agent_run_id | 结果 |
|---|---|---|
| running、租约有效 | == 本 Run | 保留 |
| running、租约有效 | 非空且 != 本 Run | 收敛（本 Run 是旧执行） |
| 终态 / queued / collecting | 任意 | 收敛 |
| 租约过期 | — | 保留（等队列回收） |
| 空 | — | 无归属，保守阈值 |
| Run 行不存在 | — | 无行可收敛，自然跳过 |

- 优点：不需要新标记、不需要时间窗；"Run 行存在"本身就是启动确认；迟到绑定由 `attempt_count` 拒绝。
- 代价：需要把 `run_id` 的生成提前到 Chat 侧（Agent 接受外部 run_id）；`proactive_chat_jobs` 需要新增 `agent_run_id` 列。

---

## 6. 请评审的四个问题

1. **方案 B 是否满足"可验证的启动提交边界"？**
   它把"关联"与"创建"分成两次提交（关联先、创建后），而非同一事务。在"关联已提交但 Run 未创建"的窗口里，恢复器没有 Run 行可处理，是否可接受？有没有更严格的失败情形（例如 Run 创建超时后重试导致两个 Run 争同一 Turn）？

2. **Proactive 归属是否需要与 Chat 完全对称？**
   现状：`proactive_chat_jobs` 没有 `agent_run_id`，worker 只传 `owner_ref=job_id`。若加列并按方案 B 绑定，是否会产生与 Chat 不同的语义（Proactive 的 `attempt_count`/重试语义与 Chat 不同）？

3. **方案 A 与方案 B 的取舍**
   在"每仓储自开事务 + feature 分层"的约束下，方案 A 的成本是否被低估？如果坚持 A，最小可行的事务边界设计是什么（共享连接？UnitOfWork？把 Run 插入改由 Chat 侧执行？）？

4. **旧数据过渡**
   上线时存在两类历史数据：(a) `agent_run_id` 已写、Run 已终态；(b) `agent_run_id` 为空、Run 仍 running。方案 B 分别按"队列终态收敛"和"无归属保守阈值"处理，是否有遗漏或误杀风险？

---

## 7. 期望的输出

- 对方案 B 的判定：可接受 / 需修改（指出具体失效时序）。
- 若不可接受，给出在"不加 Run 租约、不做 A1 fencing"约束下的最小修正。
- 对问题 2–4 的直接回答。
- 不需要写代码，不需要复述本包内容。
