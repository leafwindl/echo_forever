# Echo Unified Inbound Architecture Proposal v1.0

日期：2026-12-12
性质：架构建议。**不含任何代码实施**，需用户确认后才能进入开发。
依据：`Echo_Inbound_Window_Architecture_Audit_v1.0.md` 的代码事实。

---

## 一、当前架构（已核实）

```text
                    ┌─────────────────────────────────────────┐
                    │              chat_turn_jobs             │
                    │  （窗口 + 队列 + 批次 + Turn 四合一）    │
                    └─────────────────────────────────────────┘
                                  ▲
         ┌────────────────────────┼────────────────────────┐
         │                        │                        │
   APP 文本/贴纸            微信文本（开关打开）        微信图片/手机微信/
   （无条件入队）           （条件性入队）              设备语音（永不入队）
         │                        │                        │
         └────────────────────────┴────────────────────────┘
                                  │
                    ┌─────────────┴─────────────┐
                    │   ProcessPendingChatTurns │
                    │   claim → load → prepare  │
                    └─────────────┬─────────────┘
                                  │
                    ┌─────────────┴─────────────┐
                    │  complete_turn（同事务）   │
                    │  消息 + turn 完成 + 投递单 │
                    └─────────────┬─────────────┘
                                  │
              ┌───────────────────┴───────────────────┐
              │                                       │
        APP SSE（仅 app_chat）              outbound_deliveries（非 app）
```

**同步旁路（不进上面任何一环）：**

```text
微信图片 ──┐
手机微信 ──┼──→ generate_chat_reply ──→ add_chat_turn（写消息）
设备语音 ──┘         （无窗口、无 turn、无投递单）
```

### 1.1 现有设计中被低估的优点

写建议前必须先说清楚哪些**不该改**：

1. **消息永不在存储层合并**。3 条就是 3 行，`load_batch` 只做展示层拼接。这个设计是对的，必须保留。
2. **窗口用数据库行实现，不用内存定时器**。进程重启不会丢窗口状态，这是正确选择。
3. **`complete_turn` 用单事务保证「回复落库」至多一次**。这个不变量要保留。
4. **归批按 `(user, conversation, channel)` 隔离**。阶段 1 的修复方向正确。
5. **`conversation_channel` / `producer` / `visibility` 三列的组合**已经能表达大部分渠道语义，不需要重构消息表。

---

## 二、目标架构建议

### 2.1 用户消息管线（在现有基础上演进，不重写）

```text
Channel Adapter（各渠道入口，只做鉴权与协议转换）
    ↓
Message Normalizer（统一成 NormalizedMessage：渠道、外部 ID、文本、媒体引用）
    ↓
Media Ingest（媒体先落地，拿到稳定 asset_id）
    ↓
Message Persistence（写 chat_messages + 附件 + agent_turn_id）
    ↓
Window Aggregator（现有 chat_turn_jobs，增加「媒体就绪」判断）
    ↓
Batch Worker（现有 ProcessPendingChatTurns）
    ↓
Turn Serialization（现有 conversation 级串行 + guard）
    ↓
Context Assembly（现有 build_chat_context）
    ↓
Echo Agent
```

**关键改动点只有两个：**

1. **媒体先落地再入窗**：消息在 `Media Ingest` 完成后才带 `asset_id` 入窗，避免「窗口关了但 ASR 没完成」。
2. **窗口增加就绪条件**：`claim_due_turn` 除了看 `collect_until`，还要求「该批次没有 pending 媒体」。

### 2.2 观察事件管线（新建，与聊天分离）

```text
Device / VM / Host Observation（截图、手机屏幕、B站扫描）
    ↓
Observation Normalizer（kind、device_id、captured_at、salience、原始引用）
    ↓
Event Buffer / Aggregator（去重、采样、按时间窗聚合，**有界**）
    ↓
Event Memory / Interpretation（转成结构化事实：在哪、看到什么、变化）
    ↓
Autonomous Scheduler（决定要不要行动、要不要告诉用户）
    ↓
Echo Agent
```

### 2.3 两条管线在哪里汇合

**只在 Agent 调度层汇合，不在存储层、不在窗口层汇合。**

| 层 | 是否共表 | 理由 |
| --- | --- | --- |
| 采集 | ❌ | 观察是高频、低价值密度；用户消息是低频、高价值 |
| 存储 | ❌ | 观察需要自己的表（kind/salience/device/timestamp），塞进 `chat_messages` 会污染历史 |
| 窗口 | ❌ | 观察不该有 2.5 秒静默窗口，也不该占 8 条/6000 字预算 |
| 上下文装配 | ⚠️ **共入口，分预算** | 模型看到的是一份 system prompt，但观察以「只读事实块」注入，有独立 token 预算 |
| 调度 | ⚠️ **同锁，可抢占** | 都写同一个对话，必须串行；但观察任务应让位于用户消息 |

**结论：你的倾向（两条管线、在 Agent 调度层汇合）是正确的。** 审计证据支持：

- 当前 `get_history` 不过滤 `visibility`，`internal` 观察已经进了模型上下文 → 说明「混在消息表」已经开始污染；
- 但观察也没有独立表 → 说明「独立管线」还没建。

---

## 三、模块职责

| 模块 | 职责 | 现状 |
| --- | --- | --- |
| Channel Adapter | 鉴权、协议转换、返回 2xx/4xx | 分散在各 feature router，基本可用 |
| Message Normalizer | 统一消息形状（渠道、外部 ID、媒体引用） | **不存在**，各入口各写各的 |
| Media Ingest | 媒体落地、归属校验、签名 URL | **不存在**（COS 只在 B站/来信用） |
| Message Persistence | 写消息与附件 | 有，但同步/异步两条路径不一致 |
| Window Aggregator | 静默窗口、批次边界 | 有（`chat_turn_jobs`） |
| Batch Worker | 领取、生成、完成 | 有 |
| Turn Serialization | conversation 串行 | 有（DB 唯一索引 + 内存 guard） |
| Context Assembly | 历史 + 批次 + 渠道标签 | 有，但渠道标签会诱发模型模仿 |
| Observation Pipeline | 观察采集、聚合、解释 | **不存在** |

---

## 四、对目标架构草图的评估

你给的草图基本正确，但有 **三处建议调整**：

### 4.1 Media Asset 应该在 Persistence 之前，但不必阻塞「文本消息入窗」

如果文本消息必须等媒体上传完才能入窗，短文本的即时性会受损。

**建议**：消息先入库并带 `pending_media` 标记，窗口可以关闭，但 worker 领取时若发现媒体未就绪，则**只等待该批次**（毫秒级重排），不阻塞其他批次。

### 4.2 Turn Serialization 的位置需要下移

草图中 `Turn Serialization` 在 `Batch Worker` 之后。当前实现实际上是**领取时就串行**（`NOT EXISTS running` + 唯一索引），比草图更早。

**建议保留现状**：串行发生在「领取」而非「执行」，这能避免多个 worker 同时进入 Agent。

### 4.3 观察管线需要「有界」，否则会撑爆

截图每秒多张，聚合器必须有：

- 采样策略（只保留变化超过阈值的关键帧）；
- 保留窗口（如 5 分钟滚动）；
- 写入预算（每小时最多 N 条观察记录）。

否则观察表会迅速膨胀，且模型上下文会被垃圾填满。

---

## 五、两条管线的汇合契约

建议明确三个接口（设计层面，不是代码）：

1. **Observation → Context**：以「事实块」形式注入，格式如
   `[观察] 10:32 宿主桌面：Chrome 打开 B站首页`，独立 token 预算，不占聊天历史名额。
2. **Observation → Memory**：只有 salience ≥ 阈值时写一条 `user_memories`，否则滑出即丢。
3. **User Message → Scheduler**：用户消息到达时，若自主任务正在运行，置「让位标记」，由自主任务在下一个安全点主动退出。

---

## 六、不建议做的事

| 事项 | 理由 |
| --- | --- |
| 把观察事件塞进 `chat_turn_jobs` | 会破坏 2.5 秒窗口语义和 8 条上限 |
| 重写 `chat_turn_jobs` 为独立 Batch 表 | 当前四合一虽然有代价，但工作正常；拆表风险大于收益 |
| 为未来渠道预建 Adapter | 违反「只新增有当前消费者的实现」原则 |
| 现在就做媒体资产微服务 | 单进程部署下不需要；先做进程内模块，留接口 |
