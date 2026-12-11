# Gateway 阶段 1 · Part 5 SQL 审查报告

日期：2026-12-11。
对象：[gateway_v1_cleanup.sql](scripts/sql/gateway_v1_cleanup.sql)、[gateway_v1_migrate.sql](scripts/sql/gateway_v1_migrate.sql)。
状态：**脚本已审查并通过隔离库演练，尚未对现有数据库执行。**
执行前须单独批准停写窗口。

## 1. 审查发现并修复的缺口

| # | 缺口 | 影响 | 处置 |
| --- | --- | --- | --- |
| 1 | `chat_turn_jobs` 未清理 | 按 `input_first_message_id` 关联消息，清空消息后留下孤儿任务 | 清理脚本整表删除 |
| 2 | `device_voice_turns` 未清理 | 同上，`user_message_id`/`assistant_message_id` 悬空 | 清理脚本整表删除 |
| 3 | `user_memories.source_message_id` 等未处理 | 三张表存消息主键，清理后悬空 | 置 NULL，**保留记忆内容** |
| 4 | 迁移脚本无重复执行保护 | 二次执行会中途失败，留下半迁移状态 | 加版本表检查、列存在检查、旧值检查 |

### 引用 `chat_messages.id` 但无外键的表

| 表 | 列 | 处置 |
| --- | --- | --- |
| `chat_turn_jobs` | `input_first_message_id` / `input_last_message_id` | 删除 |
| `device_voice_turns` | `user_message_id` / `assistant_message_id` | 删除 |
| `user_memories` | `source_message_id` | 置 NULL |
| `relationship_events` | `source_message_id` | 置 NULL |
| `study_focus_sessions` | `completion_message_id` | 置 NULL |
| `conversations` | `summary_message_id` | 重置为 0 |

`proactive_goals.trigger_ref` 存的是 `memory_id` / agenda 引用，**不是消息 ID**，保留不动。

## 2. 隔离库演练结果

环境：`pgvector/pgvector:pg16` 临时容器，无端口映射，验证后已删除。未连接现有数据库。

### 2.1 正常流程

构造旧版结构（`channel` / `source`）并写入含 `bili`、`presence_action` 的数据后：

| 步骤 | 结果 |
| --- | --- |
| 清理脚本 | 成功：消息/附件/事件/任务/设备回合清零，记忆与关系事件保留内容 |
| 迁移脚本 | 成功：列改名、约束、索引、版本记录全部完成 |
| `chat_messages` 列 | `conversation_channel`（可空、无默认）、`producer`（NOT NULL、无默认） |
| 约束 | `chat_messages_conversation_channel_check`、`chat_messages_producer_check` |
| 版本表 | `gateway-v1` |

### 2.2 重复执行保护

第二次执行迁移脚本：

```text
ERROR: gateway-v1 already applied
```

整个事务回滚，未产生半迁移状态。

### 2.3 清理脚本安全阀

构造存在 `pending` 通知的库后执行清理：

```text
ERROR: notification_outbox still has 1 pending/running rows
```

脚本中止，`chat_messages` 行数保持 1，**未误删**。

同一脚本还会在 `chat_turn_jobs` 存在 `collecting/queued/running` 时中止。

## 3. 执行步骤（需停写）

```text
1. pg_dump 备份
   chat_messages / chat_message_attachments / conversation_events / chat_turn_jobs /
   device_voice_turns / user_memories / relationship_events / study_focus_sessions /
   notification_outbox / bili_scan_jobs / conversations
2. 整体停服
   （APP 同步、APP 队列、微信入站、设备语音、proactive、B 站扫描、presence 七处写入全部停止）
3. 执行 gateway_v1_cleanup.sql
4. 执行 gateway_v1_migrate.sql
5. 部署新代码
6. 启动服务并回归
```

第 2 步必须是**停服**，不是逐个停 worker：APP 同步接口会直接写 `chat_messages`。

## 4. 当前数据库的预期影响

依据 2026-12-11 只读统计：

| 表 | 清理前 | 清理后 |
| --- | ---: | --- |
| `chat_messages` | 90 | 0 |
| `chat_message_attachments` | 17 | 0 |
| `conversation_events` | 119 | 0 |
| `chat_turn_jobs` | 5（全 completed） | 0 |
| `device_voice_turns` | 0 | 0 |
| `user_memories` | 22 | 22（`source_message_id` 置 NULL） |
| `relationship_events` | 1 | 1（同上） |
| `proactive_goals` | 31 | 31（不动） |
| `notification_outbox` | 1（sent） | 0 |
| `bili_scan_jobs` | 8 | 0 |

## 5. 风险与回滚

| 风险 | 缓解 |
| --- | --- |
| 清错真实任务 | 脚本前置检查 pending 通知与活跃回合，命中即中止 |
| 迁移中途失败 | 整体在单个事务内，失败自动回滚 |
| 重复执行 | 版本表 + 列存在 + 旧值三重检查 |
| 数据不可恢复 | 依赖 `pg_dump` 备份；清理后不可逆 |
| 新代码与旧库不匹配 | 顺序固定：先迁移后部署，不可颠倒 |

## 6. 待确认

| # | 事项 |
| --- | --- |
| 1 | 停写窗口的具体时间 |
| 2 | 是否接受 COS 附件对象暂不清理（脚本只删数据库记录） |
| 3 | 是否接受 `user_memories` 保留内容、仅断开引用 |
| 4 | 生产执行由谁操作、是否先在预发库完整演练 |
