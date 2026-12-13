# A4 两阶段启动协议（方案 B 修订版）

日期：2026-12-13
依据：v2.1.3 §1.4/§3.3/§3.9、路线图 A4、用户批准的方案 B + 第 1–10 条实施约束。
状态：**设计已确认无 v2.1.3 冲突，实施中**。

---

## 0. 代码审查结论（实施前核对，非假设）

| 检查项 | 实际代码 | 与评审材料一致性 |
| --- | --- | --- |
| Chat `claim_due_turn` | 先回收过期 running（→ queued/failed），再 `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1`，再 `UPDATE ... SET status='running', attempt_count+1, started_at, lease_expires_at, error_code=NULL RETURNING *` | 一致；**第二条 UPDATE 可原子写入 `agent_run_id`** |
| Proactive `claim_due_job` | 同样先回收过期 running（→ retry_wait/failed），再 `SELECT ... FOR UPDATE SKIP LOCKED`，再 `UPDATE ... status='running', attempt_count+1, lease RETURNING *` | 一致；**`attempt_count` 每次 claim 递增，可作领取快照** |
| 两种 Worker 的计数与租约 | Chat：`attempt_count`、`lease_expires_at=NOW()+lease_seconds`；Proactive：同构，另有 `scheduled_for` 重试语义 | 一致；两者不能共用同一段语义代码 |
| `AgentTurnRuntime.run` | `start` 先提交；随后 `on_run_started` 绑定（独立事务）；`mark_owner_bound` 再独立事务 | 与评审一致，本方案删除后两者 |
| `agent_runs` Repository | `start` 自己生成 run_id 并 INSERT；`mark_reaped` 只写终态 | 一致；需改为接受外部 run_id 并幂等 |
| 取消探测 | `get_status == cancelled` + `turn_is_cancelled()` | 一致；需扩展为四条件归属检查 |
| 启动恢复器 | `owner_bound_at IS NULL` → 60s 内保留、超窗 `False`；已绑定再查队列 | 与评审一致；**本方案删除该时间推断** |
| `complete_turn` | `UPDATE chat_turn_jobs SET status='completed', agent_run_id=reply.run_id` | 新发现：完成时会覆盖绑定；必须保证 `reply.run_id` 与 claim 绑定的 Run 相同 |

---

## 1. 两阶段启动协议

```text
Chat Worker 循环
  │
  ├─ 预生成 run_id（claim 之前）
  │
  ├─ claim_due_turn(lease_seconds, run_id)
  │     └─ 单条 UPDATE：status='running' + attempt_count+1 + lease + agent_run_id=run_id
  │        成功 = "本次领取身份" 与 "Run 归属" 同时持久化（原子）
  │        返回 ChatTurnJob（含 attempt_count = 本次领取号）
  │
  ├─ AgentTurnRuntime.run(run_id, claim_attempt, owner_check)
  │     │
  │     ├─ start(run_id, owner_kind, owner_ref, budget)   ← 幂等
  │     │     INSERT ... ON CONFLICT (run_id) DO NOTHING
  │     │     冲突时读回并校验 owner_kind/owner_ref 一致，否则抛冲突
  │     │
  │     ├─ 启动确认：owner_check() 必须为 None
  │     │     owner_check 校验四条件：
  │     │       1) 队列 status == running
  │     │       2) agent_run_id == run_id
  │     │       3) attempt_count == claim_attempt
  │     │       4) lease_expires_at > NOW()
  │     │     任一失败 → 收敛 Run（failed/startup_aborted_<reason>），零模型零工具
  │     │
  │     ├─ ModelToolLoop：循环头、工具调用前、进度回调后、工具后、最终补答前
  │     │     每次调用 owner_check()，非 None 即协作式停止
  │     │
  │     └─ finalize：终态 + 取消原因 + 步数
  │
  └─ 异常/失败 → 既有 fail_turn 逻辑（Turn 回 queued 或 failed）
```

**Proactive 完全对称**，但：

- 用自己的 `claim_due_job(lease_seconds, run_id)` 写入 `agent_run_id`；
- 用自己的状态机（pending/retry_wait/running/succeeded/failed）与 `scheduled_for` 重试；
- 领取身份同样是 `attempt_count`，但**封装在 `ClaimIdentity` 里**，不复制 Chat 的判定代码。

```python
@dataclass(frozen=True)
class ClaimIdentity:
    owner_kind: str      # "chat_turn" | "proactive_job"
    owner_ref: str       # turn_id | job_id
    claim_attempt: int   # A4 临时快照；A1 切换为 lease_generation
```

两阶段协议的三条不变量：

1. **同一事务内**完成"领取 + 归属绑定"（单条 UPDATE），不存在"已领取未绑定"窗口；
2. **Run 行存在**是唯一可执行凭据；Run 创建后必须再过启动确认；
3. 恢复器只以**队列行**为事实源，不用 `owner_bound_at`、`heartbeat_at` 或 Run 年龄推断。

---

## 2. 状态转换

| 当前 | 事件 | 目标 | 条件 |
| --- | --- | --- | --- |
| — | claim + start | `running` | claim 原子写入 agent_run_id；INSERT 成功或幂等命中 |
| `running` | 启动确认失败 | `failed` | `error_code='startup_aborted_<reason>'`；零执行 |
| `running` | 正常交付 | `completed` | CAS `WHERE status='running'` |
| `running` | 失败 | `failed` | CAS + error_code |
| `running` | 协作式取消 | `cancelled` | cancel_reason ∈ {conversation_cleared, agent_cancelled, owner_lost} |
| `running` | 恢复器：队列终态/被重领 | `failed` | `owner_terminated` |
| `running` | 恢复器：队列 running 且指向本 Run | 保留 | — |
| `running` | 恢复器：队列 running 但指向别的 Run | `failed` | `owner_terminated` |
| `running` | 恢复器：租约过期 | 保留 | 等队列回收 |
| `running` | 恢复器：无归属 | **保留 + 人工清单** | 不按时间杀 |
| 终态 | 任何写 | 不变 | CAS rowcount=0 |

---

## 3. 数据库修改

```sql
-- Chat：无需改列（agent_run_id 已存在，claim 时写入）
-- Proactive：新增归属列
ALTER TABLE proactive_chat_jobs ADD COLUMN IF NOT EXISTS agent_run_id TEXT;

-- agent_runs：删除"绑定标记"的权威用法
-- 新库不再创建 owner_bound_at；已存在该列的环境保留（数据无害，代码不读）。
```

索引：

```sql
CREATE INDEX IF NOT EXISTS idx_proactive_jobs_run ON proactive_chat_jobs(agent_run_id);
```

迁移脚本 `scripts/sql/a4_agent_run_state.sql` 同步：删除 `owner_bound_at` 创建语句，加 proactive 列与索引，加旧数据回填段（见 §7）。

---

## 4. 幂等与不确定提交（约束第 5 条）

```python
def start(run_id, user_id, ..., *, owner_ref, owner_kind, budget) -> str:
    # 1) 幂等插入
    INSERT INTO agent_runs (run_id, ...) VALUES (%s, ...)
    ON CONFLICT (run_id) DO NOTHING
    # 2) 冲突时读回
    row = SELECT status, owner_ref, owner_kind FROM agent_runs WHERE run_id=%s
    if row is None: raise RuntimeError("run row missing after conflict")
    if row.owner_ref != owner_ref or row.owner_kind != owner_kind:
        raise RunOwnerConflict(...)      # 同一次领取不允许两个 Run
    return run_id                         # 幂等成功
```

提交结果不确定（连接中断/超时）：

1. Runtime 捕获异常后用**原 run_id** 查 `get_run_state`；
2. 存在且 owner 一致 → 视为创建成功，继续；
3. 不存在 → 用**同一 run_id** 重试一次；
4. 仍失败 → 中止执行（零模型零工具），返回 `failed/run_create_failed`，由既有 fail_turn 收尾；
5. **进程内不生成第二个 run_id**：run_id 由 Worker 在 claim 前生成并贯穿整条链路。

队列指向不存在的 Run（Turn.agent_run_id 非空但 `agent_runs` 无行）：

- 恢复器不伪造 Run 行；
- 启动时由编排层（main 可同时访问 chat 与 agent 门面）输出**人工核对清单**：`turn_id / run_id / status / age`；
- Turn 本身由既有队列语义重领或失败，不由 A4 改写。

---

## 5. 运行期归属检查（约束第 6 条）

```python
owner_check() -> str | None
    "owner_missing"        # 队列行不存在
    "owner_not_running"    # status != running（终态或 queued）
    "owner_reassigned"     # agent_run_id != run_id 或 claim_attempt 不一致
    "owner_lease_expired"  # 租约已过期
    None                   # 仍有效
```

- 模型循环头、每次工具调用前、进度回调后、工具执行后、最终补答前各检查一次；
- 协作式：不 asyncio 硬杀；已开始的工具结果仍记账，不再发起下一个；
- 停止时 Run 记 `cancelled`，`cancel_reason` 区分 `owner_lost:<reason>` 与真实用户取消；
- **A4 不宣称解决全部僵尸 Worker 的外部副作用竞争**；该竞争由 A1 的队列级 fencing 收敛。

---

## 6. 恢复器规则（约束第 7 条）

| 队列事实 | 动作 |
| --- | --- |
| running、租约有效、`agent_run_id == run_id` | 保留 |
| running、租约有效、`agent_run_id != run_id`（非空） | 收敛 `failed/owner_terminated` |
| 终态 / queued / collecting | 收敛非终态 Run |
| 租约过期 | **保留**，等队列回收机制 |
| 指针为空 | **保留**，计入 `needs_review`，不按 heartbeat/年龄杀 |
| Run 行不存在 | 不伪造；进人工清单 |

`owner_bound_at` 不再被读取。

---

## 7. 旧数据（约束第 8 条）

| 类型 | 处理 |
| --- | --- |
| 已有终态 Run | 不改 |
| `owner_ref` 为空、但 Turn 的 `agent_run_id` 明确指向它 | 迁移脚本一次性回填 `owner_ref/owner_kind`（停写窗口执行） |
| 未绑定的 running Run | **不按固定时间阈值失败**；进 `needs_review` 清单 |
| 无法确定所属队列 | 进人工核对清单，不做自动收敛 |

回填 SQL（迁移脚本内，注释说明须停写）：

```sql
UPDATE agent_runs r
SET owner_ref = t.turn_id, owner_kind = 'chat_turn'
FROM chat_turn_jobs t
WHERE t.agent_run_id = r.run_id
  AND r.owner_ref IS NULL
  AND r.status = 'running';
```

上线纪律：旧 Worker 必须在受控切换中停止并排空；不在新旧逻辑并行时批量清理历史数据。

---

## 8. A1 衔接（约束第 9 条）

- `agent_runs` 不新增 `lease_generation` / `lease_expires_at`；
- `ClaimIdentity.claim_attempt` 是**临时领取快照**，全部判断集中在 `ClaimIdentity` 与 `owner_check` 两个封装点；
- A1 落地时只替换这两个封装点的实现（`attempt_count` → `lease_generation`），调用方不变；
- A4 不实施 A1 的完整 fencing。

---

## 9. 与 v2.1.3 的冲突检查

| 规范条款 | 本方案 | 结论 |
| --- | --- | --- |
| §1.4 R1：Run 无租约 | 不加 lease 字段，归属判断用队列行 | 无冲突 |
| §1.4 R2：租约归队列 | claim 与绑定都在队列行上 | 无冲突 |
| §1.4 R3–R4：恢复依据队列事实 | 恢复器只读队列行 | 无冲突 |
| §3.3：不重写执行内核 | 只改 start 契约、绑定位置、探测 | 无冲突 |
| §3.9：协作式取消 | 保留 | 无冲突 |
| ADR-029/040 | Run 执行事实 + owner 分类 | 无冲突 |

**结论：无需改变已批准架构。**

---

## 10. 验证清单（对应约束第 10 条）

| # | 验证 | 方式 |
| --- | --- | --- |
| 1 | 绑定后创建失败 | 注入 start 异常 → 零模型零工具、Turn 可重领 |
| 2 | 创建成功但响应超时 | 注入 start 超时后置成功 → 原 run_id 查回，不重复创建 |
| 3 | 重复创建请求 | 同 run_id 二次 start → 幂等，行数仍 1 |
| 4 | 旧 Worker 迟到绑定 | attempt_count 不匹配 → 拒绝 |
| 5 | 新 Worker 已领取后旧 Worker 恢复 | 旧 Run 收敛、新 Run 保留 |
| 6 | Chat 正常启动与恢复 | 隔离库集成 |
| 7 | Proactive 正常启动与恢复 | 隔离库集成 |
| 8 | 旧数据恢复 | 回填 + needs_review 用例 |
| 9 | 取消后不再调用工具 | 挂起工具 + 真实 clear_context |
| 10 | 重启后不误杀有效 Run | 探针注入（有效队列 + 无标记 Run） |
