# Echo Communication Gateway · 阶段 1 验收报告

日期：2026-12-11
分支：`feat/gateway-v1-conversation-channel`
状态：**已完成并上线**

---

## 一、阶段目标

把「消息渠道」这一概念从单一字段拆成三个独立维度，让 Echo 能分清：

- 这条消息属于哪条对话（渠道）；
- 谁产生了它（用户入站 / Agent 回复 / 主动任务 / B站 / Presence）；
- 它实际投递到了哪里（本阶段只留接口，投递记录留到后续阶段）。

原系统 `chat_messages.channel` 一个字段同时承担了三种语义，实测数据中既有 `app_chat`/`wechat` 这种真渠道，也有 `bili`/`presence_action` 这种内部来源，导致无法按渠道装配上下文。

---

## 二、交付内容

### 2.1 数据模型

| 字段 | 语义 | 取值 |
| --- | --- | --- |
| `conversation_channel` | 消息所属的对话渠道 | `app_chat` / `wechat` / `douyin` / `device_voice`，自主消息为 NULL |
| `producer` | 消息产生者 | `inbound` / `agent` / `proactive` / `bili_worker` / `presence` / `system` |
| `in_reply_to_message_id` | 触发关联（复用原有字段） | 指向用户消息 |

`producer` 为 NOT NULL 且无默认值——漏填直接报错，不静默落成 `system`。

### 2.2 代码改动

| 层面 | 内容 |
| --- | --- |
| 写入 | 7 条写入路径全部显式传 `producer`；同步回合的助手消息补上 `in_reply_to_message_id` |
| 读取 | `get_history`、`list_messages_page`、外部消息幂等回放、队列批次读取全部改用新字段 |
| DTO | `ChatHistoryMessage` / `ChatHistoryMessageResponse` 暴露 `conversation_channel` + `producer` |
| 历史渲染 | 模型可见 `[微信端]` / `[主客户端]` / `[设备]` / `[B站自主]` / `[主动活动]` |
| 摘要 | 引用格式改为稳定 ID `msg_...`；按区块严格解析；越界条目前端拦截 |
| 回查 | 新增 `get_message_by_id(user_id, message_id)`，按账号隔离 |

### 2.3 数据库迁移

单事务脚本，清理、DDL、版本登记一体：

- 清理消息、附件、事件、回合任务、幂等缓存；
- `user_memories` / `relationship_events` / `study_focus_sessions` / `daily_letters` / `proactive_chat_jobs` 保留内容、断开悬空引用；
- 列改名 + CHECK 约束 + 索引 + `schema_migrations` 版本登记。

前置门禁：版本表已存在、列已迁移、存在未完成通知（`pending`/`retry_wait`/`sending`）、存在活跃回合——任一命中即中止。

---

## 三、生产迁移结果

| 项 | 值 |
| --- | --- |
| 执行时间 | 2026-12-11 20:35（北京时间） |
| 停写时长 | **约 50 秒** |
| 备份大小 | 1,137,958 字节（停写后生成，隔离库验证可恢复） |
| `schema_migrations` | `gateway-v1` |
| 运行镜像 | `sha256:e4431050d564` |
| 公网接口 | 200 |
| 后端错误日志 | 0 条 |
| 数据保留 | 记忆 22、来信 14、主动目标 35、用户 1 |
| 数据清理 | 消息、事件、缓存按计划清零 |

回滚材料保留：停写后备份 SQL、旧镜像 `echo-backend:pre-migration`、代码 `4a3b357`。

---

## 四、验收结果

### 4.1 微信端到端

| id | role | conversation_channel | producer | in_reply_to |
| ---: | --- | --- | --- | ---: |
| 100 | user | `wechat` | `inbound` | — |
| 101 | assistant | `wechat` | `agent` | 100 |

后端日志链路：

```
POST /desktop/wechat/events 202
Chat reply prepared duration_ms=3405.6
wechat reply delivered items=2
```

### 4.2 跨渠道渲染

隔离环境验证：微信、APP、B站自主消息混合历史，渲染结果分别为 `[微信端]`、`[主客户端]`、`[B站自主]`，自主消息不会被错误归入任何渠道。

### 4.3 回查与隔离

- 摘要中的 `msg_...` 引用可直接用于 `get_message_by_id`；
- 他人 `user_id` 查询同一消息返回 `None`；
- 附件查询按账号过滤，跨账号附件被排除。

### 4.4 回归基线

| 项 | 结果 |
| --- | --- |
| 后端测试 | 718 passed / 8 skipped |
| 架构检查 | 通过 |
| Flutter 静态分析 | No issues found |
| Android Debug APK | 构建通过 |

8 项 skip 全部为声纹实验库测试，与本阶段无关。

---

## 五、验收期间发现并修复的既有故障

两项均与本次迁移无关，故障时间点在 12-06/12-07。

### 5.1 桌面 agent 假死

- 现象：`desktop_nodes` 全部 `offline`，最后心跳 12-06/12-07。
- 根因：agent 的 PowerShell 进程从 12-07 18:25 卡死；`agent_guard` 只检查进程是否存在，日志持续输出 `agent healthy: pid=... conns=`（连接数为空）仍判定健康。
- 处置：终止卡死进程、重启计划任务，节点恢复 `online`。

### 5.2 微信桥接读不到消息

- 现象：`wechat_bridge` 的 `/health` 正常，但持续记录 `uia: message list not found after wake`。
- 根因：bridge 的**文本读取路径不会主动打开聊天窗口**，`open_chat()` 仅存在于图片处理分支。微信未停留在目标聊天页时，`_message_list()` 返回空，消息被静默丢弃。
- 处置：UIA 调用 `open_chat("叶子")` 打开聊天后，消息列表恢复，bridge 正常推送。

---

## 六、遗留问题

| # | 问题 | 影响 | 建议 |
| --- | --- | --- | --- |
| 1 | `agent_guard` 以进程存在为健康标准 | agent 假死无法被发现 | 改为检查 WebSocket 心跳或连接数 |
| 2 | bridge 不自动打开聊天 | 切换聊天或重启后桥接失效 | 启动时及消息列表为空时自动 `open_chat` |
| 3 | WAL 合并失败警告 | 微信高频写入时可能漏最新消息 | 增加快照重试 |
| 4 | embedding 服务 401 | 向量检索降级为 `fallback_importance` | 更新 SiliconFlow key |
| 5 | `conversation_events` 仓储自开事务 | 无法与消息写入共享事务 | 后续阶段改造 |
| 6 | `(user_id, client_message_id)` 无唯一约束 | 出站幂等并发时不安全 | 后续阶段补索引 |
| 7 | 微信入站 `client_message_id` 为空 | 入站无幂等保护 | 后续阶段补 |
| 8 | COS 附件对象未清理 | 仅数据库记录被删 | 独立清理任务 |

---

## 七、当前架构状态（供下一阶段讨论）

### 已完成

- 消息三维模型落地：对话归属 / 产生者 / 投递渠道（后者仅预留接口）
- 渠道标签进入模型上下文
- 摘要来源可回查
- 生产数据完成迁移，微信链路验证通过

### 设计中但未实施

| 项 | 设计文档位置 | 说明 |
| --- | --- | --- |
| `outbound_deliveries` 投递表 | v1.5 §7 | 记录每条消息的实际投递目标 |
| Outbound Message Service | v1.5 §4 | 事务性发布：消息与投递意图同事务 |
| Outbound Dispatcher | v1.5 §4 | 后台 Worker 领取投递任务，含原子领取与 fencing |
| Delivery 状态机 | v1.5 §8 | `pending` / `sending` / `submitted` / `delivered` / `retry_wait` / `unknown` / `failed` |
| Channel Registry | v1.5 §3.3 | 渠道能力矩阵与授权 |
| `search_past_messages` | v1.5 §6.3 | 历史原文检索（阶段 2） |

### 现状约束

- 五个出站调用点仍各自决定「发哪里、发什么形态、失败怎么办」；
- 微信、APP、推送三种通道可靠性不一致：个推有状态机与重试，微信仅打日志，APP 写库即成功；
- 无法回答「这条消息实际发到了哪些渠道」。

---

## 八、下一阶段候选议题

1. **历史检索（原阶段 2）**：`search_past_messages` + `get_message_by_id` 工具化，让模型能主动回查原文。
2. **Outbound Dispatcher（原阶段 3）**：收编五个调用点，引入投递记录与状态机，解决可靠性不一致。前置依赖：`conversation_events` 事务改造、幂等唯一约束。
3. **Channel Registry（原阶段 4）**：渠道能力与授权建模，支持多渠道路由与失败回退。
4. **入站统一（原阶段 5）**：四个入站入口收敛为统一处理管线。
5. **可靠性补强**：先修遗留问题 1–4，成本低、收益直接。

### 建议的讨论焦点

- 阶段 2 与阶段 3 的先后顺序：检索是纯读、风险低；Dispatcher 触及三条生产线，风险高但收益大。
- 是否先做遗留问题 1–4 的补强，再进入 Dispatcher。
- 微信桥接的健壮性（自动开聊天、WAL 重试）是否纳入下一阶段范围。
