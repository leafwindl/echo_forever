# Echo 后端架构审查报告 v2.1.3（最终定点修订）

日期：2026-12-13
范围：v2.1.2 → v2.1.3 的定向修订。**架构文档最后一次定点修订。**
性质：只读核查 + 文档修订。未修改源代码、Schema、配置、客户端；未连接服务器；未执行迁移；未提交 Git。

---

## 一、本轮修订的六项

| # | 问题 | 优先级 | 结果 |
| --- | --- | --- | --- |
| 1 | 迁移顺序"先收敛再回填"丢失原始状态 | **P0** | 已改为"先快照、再回填、后收敛" |
| 2 | 迁移幂等用业务计数器 0 判断 | **P0** | 已改为迁移版本表 + 行级 `counter_migration_version` |
| 3 | `intent_digest` 命中即跳过会误伤正常重复操作 | P1 | 已改为只按 `operation_id` 决定跳过 |
| 4 | Operation 状态写入缺 fencing | P1 | 已加 `owner_lease_generation` |
| 5 | 历史终态 `attempt_count` 语义不统一 | P1 | 已统一为 0 + `attempt_count_known=FALSE` |
| 6 | 表/字段数量与命名描述不一致 | P1 | 已明确 3 表 7 字段；`max_recoveries` 加语义说明 |

---

## 二、两个 P0 的修正细节

### 2.1 迁移顺序（先快照、再回填、后收敛）

v2.1.2 的顺序是"加列 → 收敛活跃态 → 按状态回填"。问题：收敛后 `running` 变 `queued`、`sending` 变 `unknown`，回填时**已经无法区分原始状态**，`recovery_count=1` 无法正确赋值。

v2.1.3 修正：

```text
1. 停写并排空
2. 备份
3. 加列（7 个字段）
4. 快照：legacy_status = status，legacy_claim_count = attempt_count，版本=1
5. 回填：基于 legacy_status 计算 lease_generation / recovery_count / attempt_count，版本=2
6. 收敛：running→queued、sending→unknown，版本=3
7. 校验
8. 部署
9. 启动
10. 验证
```

**关键**：第 4 步必须在第 6 步之前；第 5 步必须基于 `legacy_status`，不能基于当前 `status`。

### 2.2 迁移幂等（版本标记，不用 0 判断）

v2.1.2 用 `legacy_claim_count=0 AND lease_generation=0` 判断未迁移。但 0 是合法历史值（从未领取的任务），重复执行会误处理，甚至把 `recovery_count=1` 重置为 0。

v2.1.3 修正：

| 级别 | 机制 |
| --- | --- |
| 脚本级 | `schema_migrations` 记录 `a1_fencing_counters_v1`，已存在则跳过 |
| 行级 | `counter_migration_version`：0=未迁移、1=已快照、2=已回填、3=已收敛 |

每个阶段只处理 `= N` 的行并置 `N+1`，天然幂等、可断点续跑，能回答"哪些已迁移/未迁移/失败停在哪/重复执行是否改变结果"。

---

## 三、其余四项修正

### 3.1 查重不再误伤（P1）

v2.1.2：按 `(task_id, tool_name, intent_digest)` 查到 `succeeded` 就跳过。**会误伤**"用户明确要求再发一次同样的话"——两次操作参数相同，第二次被跳过。

v2.1.3：

| 依据 | 职责 | 决定跳过 |
| --- | --- | --- |
| `operation_id` | 唯一身份 | ✅ 是 |
| `(logical_step_id, slot)` | 构造身份 | ✅ 是 |
| `args_digest` | 检测参数变化 | ❌ 否 |
| `intent_digest` | 标记疑似重复 | ❌ **否** |

`intent_digest` 只由结构化字段计算，不含模型自由文本。

### 3.2 Operation 写入 fencing（P1）

新增 `agent_tool_calls.owner_lease_generation`；所有 operation 状态写入 `AND owner_lease_generation = %s`；旧 generation 的写入必须失败。已补进 §3.6.4 CAS 清单与阶段 C 验收。

同时明确：**数据库 fencing 不能阻止已发往第三方平台的请求**，外部幂等必须独立处理。

### 3.3 历史计数器语义统一（P1）

所有历史行 `attempt_count = 0`、`attempt_count_known = FALSE`；历史领取次数只看 `legacy_claim_count`。新写入行 `attempt_count_known = TRUE`。避免同一字段存在两种语义。

### 3.4 表/字段数量与命名（P1）

- 当前改造 **3 张现有表**（`chat_turn_jobs`、`proactive_chat_jobs`、`outbound_deliveries`）；`agent_tasks` 未来同规则；
- 新增 **7 个字段**：`lease_generation`、`recovery_count`、`max_recoveries`、`legacy_status`、`legacy_claim_count`、`counter_migration_version`、`attempt_count_known`；
- `max_recoveries` 保留名称，定义为"允许的租约过期回收事件上限（含终止那次）"，有效恢复次数 = N−1；若团队认为易误解，实现前可改名 `max_lease_expirations`，语义不变。

---

## 四、v2.1.3 收尾修正（用户复审后，四处）

用户复审 v2.1.3 时指出四个工程边界，已在原文件中修正，**未生成 v2.1.4**。

| # | 问题 | 优先级 | 修正 |
| --- | --- | --- | --- |
| 1 | **A1 与 A2 的状态 CHECK 冲突**：A1 收敛要写 `sending→unknown`，但 `unknown` 的 CHECK 扩展在 A2 | **P0** | 把"允许 `unknown`"提前到 A1 第 4 步（收敛之前）；A2 只负责 `submitted` 与完整状态机 |
| 2 | 迁移完成标记可能提前写入 | **P0** | 明确"开始只检查不登记，全部 version=3 且校验通过后才写 `schema_migrations`"；补三种中断续跑测试 |
| 3 | Operation 接管语义未定义 | P1（C 阶段） | 补原子接管 CAS + 按状态分流表；明确"接管 ≠ 可重发" |
| 4 | 待确认问题里 T1 仍写 v2.1.2 | P1 | 改为 v2.1.3 |

**关于修正 1 的细节**：ADR-034 记录 `outbound_deliveries` 当前只有 5 态（无 `unknown`）。若 A1 第 7 步直接写 `unknown`，数据库 CHECK 会拒绝，整段迁移失败。现在 A1 第 4 步先扩展 CHECK，A2 不再重复。

**关于修正 3 的细节**：新 owner（generation=2）不能直接按 `owner_lease_generation=2` 命中旧记录（原记录是 1），必须先做原子接管 CAS。按原状态分流：`prepared` 接管后执行；`executing` 先判定副作用、无法确定转 `unknown`；`succeeded` 复用；`failed`（确认未生效）重试；`unknown` 阻止。

---

## 五、本轮未做的事（诚实说明）

1. **未运行任何代码或测试**：不能证明迁移脚本可执行、fencing 语义正确、AppContainer 方案可行；
2. **未连接服务器**：用户提供的 SSH 凭据**未使用**（任务约束不允许连库/迁移）；
3. **未验证 `counter_migration_version` 在真实数据量下的性能**；
4. **未验证 `operation_slot` 分配算法**；
5. **未验证 `intent_digest` 规范化的稳定性**；
6. **未验证 AppContainer 兼容性**；
7. **未验证历史记忆来源回填覆盖率**。

---

## 六、仍然存在的技术争议

| # | 争议 | 现状 |
| --- | --- | --- |
| 1 | `operation_slot` 分配算法 | 建议按执行顺序 + 持久化 |
| 2 | 操作记录载体 | 建议复用 `agent_tool_calls` 加列 |
| 3 | `unknown` 核查手段 | 取决于平台能力 |
| 4 | 跨渠道摘要生成时机 | 未评估成本 |
| 5 | 历史记忆来源回填覆盖率 | 未知 |
| 6 | AppContainer 具体配置 | 需工程可行性验证 |
| 7 | `max_recoveries` 默认值 | 5/10 是经验值 |

---

## 七、结论

1. **六项定点修订 + 四处收尾修正全部完成**，五份文档同步。
2. **四个 P0 已修**：迁移顺序、迁移幂等、A1/A2 CHECK 冲突、完成标记时机。
3. **没有修改任何已通过审查的架构结论**。
4. **没有修改代码、Schema、配置、客户端**。
5. **仍未批准**：v2.1.3 需用户批准 T1–T10；T4/T7 必须单独拍板。
6. **这是架构文档的最终版**：不再做 v2.1.4，除非工程实施中发现设计性错误。

**施工纪律（已写入路线图）**：

- A4 先做，A1 后做；
- 每一步先备份、隔离环境演练；
- 迁移必须按"停写→备份→加列→快照→回填→收敛→部署→启动"；
- 必过测试：双 worker 竞争、崩溃恢复、僵尸写入、迁移幂等、断点续跑；
- 不允许为了赶进度先改数据库再处理历史数据。

**文档冻结纪律**：v2.1.3 批准后停止架构文档迭代，进入工程实施。实施期间若发现必须改设计，先列原因、替代方案与影响，再确认——不允许边改文档边改代码。

---

*v2.1.3 只改文档，未动一行业务代码。批准前 v1.0 继续生效。*
