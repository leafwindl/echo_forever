# Echo Inbound Window Architecture Audit v1.0

日期：2026-12-12
范围：`Echo-backend/`（HEAD `7b07121` 基础上只读审查）
性质：只读审计。未改代码、未连生产、未执行 SQL。
方法：六个子 Agent 分区审计 + 主 Agent 交叉核验（含一处结论冲突的代码复核）

---

## 一、结论摘要

| 问题 | 结论 |
| --- | --- |
| 异步窗口如何工作 | 数据库里的一行 `chat_turn_jobs`，用 `collect_until`/`collect_deadline` 两个时间戳控制「等多久」和「最多等多久」 |
| 窗口/Queue/Batch/Turn 关系 | **四个概念合并成一行**，不是四个独立对象 |
| APP / 微信 / 设备语音是否共用窗口 | **APP 文本 + 微信文本（开启开关后）共用；微信图片、手机微信、设备语音永远不共用** |
| 图片和语音能否参与合并 | **不能**。图片走同步链路，语音走同步链路，都到不了窗口 |
| 消息是否被真合并 | 存储层**没有合并**（3 条就是 3 行），合并在 prompt 拼接和事件流两处 |
| 最严重的问题 | 见 §七 |

---

## 二、生命周期（小白版）

**用户发一条消息时发生了什么：**

1. 消息先写进 `chat_messages`（一条消息一行，永不合并）。
2. 系统找「这个用户 + 这条对话 + 这个渠道」有没有一个**还开着的窗口**。
3. 有 → 把消息挂进去，窗口的计时器重置为「2.5 秒后关闭」。
4. 没有 → 新开一个窗口，写入 `chat_turn_jobs` 一行，`collect_until = 现在 + 2.5 秒`。
5. 窗口有上限：最多等 10 秒（`collect_deadline`），最多 8 条，最多 6000 字。任一到达就立刻关闭。
6. 窗口到点后，后台 worker 领取这一行，按 `agent_turn_id` 把窗口里所有消息读出来，拼成一段 prompt（"用户连续发送了以下消息…"），交给 Agent。
7. Agent 回复，写进 `chat_messages`，窗口记录标完成。

**关键点：窗口就是数据库里的一行，没有内存定时器，没有独立队列服务。**

---

## 三、四个概念的实际关系

| 概念 | 在代码里是什么 | 证据 |
| --- | --- | --- |
| 异步窗口 | `chat_turn_jobs` 一行的 `status='collecting'` + `collect_until` + `collect_deadline` | `async_postgres_repository.py:731-746,761-812` |
| Queue（队列） | 同一行的 `status IN ('collecting','queued')` + `collect_until` 排序 + `lease_expires_at` | `async_postgres_repository.py:192-225` |
| Batch（批次） | **没有独立对象**。`ChatBatchInput` 是 `load_batch` 现场拼的 DTO，不落库 | `domain/entities.py:194-200`；`async_postgres_repository.py:292-300` |
| Agent Turn | 同一行的 `turn_id`，同时写进消息的 `agent_turn_id` 和 `conversation_events.turn_id` | `async_postgres_repository.py:362-457` |

**判定：四合一。** 一行记录同时是窗口、队列项、批次定义、Turn 记录。

代价：一行只能表达「单用户 + 单会话 + 单渠道 + 单窗口 + 单批次 + 单 Agent run」，无法表达「一批跨渠道」或「批次分片重试」。

### 3.1 窗口关闭的三个条件

```sql
-- 新建时
collect_until   = NOW() + min(quiet_window=2500ms, max_window=10000ms)
collect_deadline = NOW() + max_window=10000ms

-- 追加时（滑动）
collect_until = CASE
    WHEN close_now THEN NOW()                      -- 满 8 条 / 6000 字，立即关
    ELSE LEAST(collect_deadline, NOW() + quiet)    -- 滑动，但被 10 秒封顶
END
```

所以是**滑动静默窗口 + 固定硬截止 + 容量提前关窗**的混合。用户持续发消息不会无限延迟，因为 `collect_deadline` 封顶。

### 3.2 处理期间新消息去哪

Worker 领取时把行置 `running`。追加条件要求 `status='collecting'`，所以：

**新消息永远进新窗口，不会追加到正在处理的窗口。** 当前窗口的 `load_batch` 已冻结，不存在「一批里混进后到的消息」。

---

## 四、各渠道入站现状

| 渠道 | 是否入队 | 是否绕队列 | 串行机制 | 媒体 | 窗口 |
| --- | --- | --- | --- | --- | --- |
| APP 文本/贴纸 | ✅ 无条件 | 否 | 队列 + `ChatRequestGuard` | 只 text/sticker | ✅ 共用 |
| 微信文本 | ⚠️ **条件性**：`WECHAT_ASYNC_QUEUE=true` 才入队 | 默认配置下是 | 同步时 `asyncio.Lock` | 纯文本 | 入队时共用 |
| **微信图片** | ❌ | ✅ **始终绕过** | 进程内 `asyncio.Lock` | base64 当轮进模型，**不落库** | ❌ |
| 微信手机 Agent | ❌ | ✅ | 无全局锁，仅内存去重 | 纯文本 ≤500 字 | ❌ |
| 设备语音 | ❌ | ✅ | `ChatRequestGuard` | ASR 文本 + TTS 回传 | ❌ |
| B站 | 不是入站渠道 | — | — | 出站分享 | — |
| 抖音 | 未接入 | — | — | — | — |

### 4.1 微信图片专项（重点验证）

当前代码：

```python
# features/desktop/interface/router.py:217
if settings.wechat_async_queue and not clean_images:
    await enqueue_wechat_message(...)          # 入队
    return {"ok": True}
background.add_task(relay_wechat_message, ..., use_async_queue=False)  # 同步
```

确认：

| 项 | 结论 |
| --- | --- |
| 是否绕过队列 | **是，只要 `images` 非空** |
| 是否写 `chat_messages` | 写（channel=wechat） |
| **是否写附件** | **不写**（`user_content_parts=()`） |
| 是否写 `outbound_deliveries` | 不写（同步路径自己发微信） |
| 是否有幂等键 | **没有**（同步路径不传 `client_message_id`） |
| 图片生命周期 | **只在当前轮**；下一轮历史只剩「（微信）xx 给你发来图片」 |

---

## 五、媒体与窗口的关系

### 5.1 窗口按什么计时

**按消息落库时间（事务开始时刻）计时，与媒体是否就绪无关。**

证据：`accept_message` 先 `_add_message_record`，再 `_append_or_create_turn`，`NOW()` 是事务时间。

### 5.2 七种组合能否进同一个 Batch

| 组合 | 能否同 Batch | 断点 |
| --- | --- | --- |
| Text + Image | ❌ | 图片走同步，文字走队列 |
| Image + Text | ❌ | 同上，且顺序不定 |
| 多张 Image | ⚠️ 仅当同一事件 `images[]` 多张时同轮 | 桥行为 UNKNOWN |
| Text + Audio | ❌ | 音频无入站类型 |
| Audio + Text | ❌ | 设备语音独立同步 |
| Video + Text | ❌ | 无视频入站 |
| File + Text | ❌ | 无文件入站 |

**唯一能进同一 Batch 的多模态组合是 APP 的 Text + Sticker。**

### 5.3 「语音 ASR 未完成，窗口先关」会发生吗

**当前不会，因为语音根本不进窗口。**

- 设备语音：`send_chat_message` 同步执行，ASR 完成后才生成，无窗口。
- APP 语音：`/voice/asr` 只返回文本，客户端再发文本。
- 即使强行让语音入队：`accept_message` 直接拒绝（只允许 text/sticker）。

**但这是未来风险**：如果做语音入队，`claim_due_turn` 只看 `collect_until`，不看媒体状态，窗口会在 ASR 前关闭。需要新增「媒体就绪」状态。

---

## 六、并发与可靠性

### 6.1 实际保证

| 环节 | 语义 |
| --- | --- |
| 入站消息落库 | 同 `client_message_id` **至多一条**（唯一索引） |
| 生成执行 | **至少一次**（崩溃/租约过期会重跑） |
| 回复落库 | **至多一次**（事务内状态守卫 + rollback） |
| APP 实时投递 | best-effort（进程内 broker，重连补历史） |
| 微信异步投递 | **至多一次，但 `sending` 卡死会永久丢失** |
| 微信同步链路 | 至多一次（202 后崩溃即丢），无幂等 |

### 6.2 一处子 Agent 结论冲突及主 Agent 裁定

- **Agent A** 判定：租约过期后新旧 worker 都能写助手消息 → 重复回复（P1）。
- **Agent E** 判定：`complete_turn` 在同一事务内先写消息再校验状态，失败整体回滚 → 回复至多一次。

**主 Agent 复核代码后采信 E**：

`async_postgres_repository.py:302-473` 的 `complete_turn` 在 `with transaction()` 内：
1. `SELECT status ... FOR UPDATE` 检查 running；
2. 写助手消息；
3. `UPDATE chat_turn_jobs ... WHERE status='running'`；
4. `rowcount != 1` → `raise RuntimeError` → **事务回滚，助手消息不落库**。

所以真正的风险不是「重复回复」，而是：

- **僵尸 worker 的 `fail_turn` / `reschedule_turn` 只校验 `status`，不校验租约**，可以把新 owner 正在跑的 turn 置为 failed/queued → 新 owner 的写入被回滚 → **用户无回复**（P1，多实例才可触发）；
- 模型调用可能重复（成本翻倍）。

### 6.3 五个场景的实际行为

| 场景 | 实际行为 | 风险 |
| --- | --- | --- |
| A. 连发三条，领取后崩溃 | 消息已落库；180 秒后租约回收重跑；重试 2 次仍失败则 `failed`，**无 SSE 通知** | P2 |
| B. 处理中新发两条 | 进入新窗口，等当前完成后串行处理 | P3 |
| C. 窗口关闭瞬间新消息 | 不会进旧窗口；最坏收到两条回复 | P3 |
| D. 超过最大窗口 | 10 秒后新窗口；队列积压 20 条后返回 429 | P2 |
| E. 两渠道同时发 | 归批隔离，但**执行按 conversation 串行**（唯一索引只看 conversation）→ 队列头阻塞 | P2 |

### 6.4 发现的两个实现缺陷

1. **`reschedule_turn` 的 250ms 退避失效**：写入 `status='queued'` + `collect_until=NOW()+250ms`，但 `claim_due_turn` 对 `queued` **无条件立即领取**（`job.status='queued' OR collect_until <= NOW()`）→ 形成 claim→reschedule 热循环，且每次 claim 都 `attempt_count+1`，会消耗重试预算。
2. **投递饥饿**：`run_once` 只在没有可领生成任务时才投递，队列繁忙时微信回复无限延后。

---

## 七、风险清单

### P0（可能导致消息丢失或严重错误）

| # | 风险 | 证据 |
| --- | --- | --- |
| 1 | 微信图片「感知但不记忆」：不落库、不进历史，下一轮只剩文本 | `wechat_events.py:326-333`；`generate_reply.py:718`；`postgres_repositories.py:348-351` |
| 2 | 观察事件没有管线（与「自主型 AI」目标冲突） | 全仓无 observation 表；`desktop_tools.py` 不写 chat_messages |
| 3 | 实时视觉前提缺失：设备链路是单飞 request/response，无帧流 | `node_hub.py:126-171` |

### P1（核心流程/多模态明显缺陷）

| # | 风险 | 证据 |
| --- | --- | --- |
| 4 | `outbound_deliveries.status='sending'` 无回收 → 进程中断后微信回复永久丢失 | `async_postgres_repository.py:477-534`，全仓无 sending reaper |
| 5 | 投递只在无生成任务时调度 → 微信回复饥饿 | `process_turns.py:47-49` |
| 6 | 无 fencing：僵尸 worker 可改写新 owner 的 turn 状态 | `fail_turn`/`reschedule_turn` 只校验 status |
| 7 | 渠道标签被模型模仿 → 以 `[` 开头 → 整轮 `fail_turn`，无重试 | `delivery.py:139-142`；生产日志已出现 `[微信端]` |
| 8 | 微信同步链路无幂等 + 202 后崩溃丢消息 | `wechat_events.py:326-333` |
| 9 | 微信长文本（≥约 1990 字）入队必 503 永久失败 | `router.py:222` 截断 + 前缀 + `accept_message.py:51-54` 校验 |
| 10 | 图片入模无校验：MIME 硬编码 png、无大小/数量上限 | `context_builder.py:203-205` |
| 11 | 不能打断主动任务 | 无取消 API；消息只能排队 |

### P2

- `agent_turn_id` 语义混杂（turn_id / run_id / goal_id / NULL），无 FK；
- `in_reply_to_message_id` 指向内部 id、只指最后一条、无 FK；
- 附件表无 CHECK、无外键；
- `reschedule_turn` 退避失效 + 热循环；
- `conversation_events` 只写不读；
- 内存 guard / asyncio.Lock / SSE broker 都只在单进程有效；
- `get_history` 不过滤 visibility，internal 观察进模型上下文。

### P3

- `CHANNEL_LABELS` 缺 `douyin`；
- `build_chat_context` 的 `message_channel` 参数 `del` 后空转；
- `container.py:160` 把 `()` 传给 `str` 参数；
- 文档漂移多处。

---

## 八、代码位置索引

| 主题 | 位置 |
| --- | --- |
| 入队 | `features/chat/application/accept_message.py:26-77` |
| 窗口创建/追加 | `features/chat/infrastructure/async_postgres_repository.py:716-813` |
| 领取与租约回收 | 同文件 `:172-227` |
| 批次加载 | 同文件 `:229-300` |
| 完成与投递写入 | 同文件 `:302-473` |
| Worker | `features/chat/application/process_turns.py:46-156` |
| 投递领取 | `features/chat/infrastructure/async_postgres_repository.py:477-534` |
| 微信入口 | `features/desktop/interface/router.py:188-244` |
| 微信同步链路 | `features/desktop/application/wechat_events.py:220-364` |
| 图片入模 | `features/chat/infrastructure/context_builder.py:191-208` |
| 渠道标签渲染 | `features/chat/infrastructure/postgres_repositories.py:736-784` |
| 协议输出校验 | `features/agent/domain/delivery.py:139-150` |
| 表结构 | `db/postgres_schema.py:207-234,640-706,1187-1191` |

---

## 九、审计边界

| 项 | 状态 |
| --- | --- |
| `wechat_bridge.py` 真实行为 | UNKNOWN（源码不在仓库） |
| 生产 `.env` 的 `WECHAT_ASYNC_QUEUE` 实际值 | UNKNOWN（本轮未连库；主 Agent 此前操作时改为 true，但审计按仓库默认 false 记录） |
| 生产是否已执行 gateway-v2 迁移 | UNKNOWN |
| 生产 `LLM_MODEL` 是否多模态 | UNKNOWN |
| 多进程部署 | 仓库内为单进程单副本（`Dockerfile:23` 无 `--workers`） |
