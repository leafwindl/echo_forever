# Echo Communication Gateway 重构设计 v1.5

更新日期：2026-12-10。
定位：在现有系统上做通信基础设施治理。测试阶段历史数据可清空，不为兼容旧数据牺牲模型正确性。
本文是实施依据；与代码冲突时以代码为准，并先改本文。

## 0. 修改记录

### v1.4 → v1.5

| # | 问题 | 处置 |
| --- | --- | --- |
| 1 | `source_channel` 名义上像「来源」，实际语义是「消息所属对话」 | **改名为 `conversation_channel`**，并在代码注释、Repository、API 文档统一 |
| 2 | **P0**：先加 CHECK 再加清理，旧值 `bili`/`presence_action` 会导致约束失败 | 迁移顺序重排：备份 → 停写 → 清数据 → 改名 → 加约束 → 部署 → 回归（§6） |
| 3 | **P0**：删光消息却保留 pending 通知，可能产生孤立任务 | 已核查：`notification_outbox` **无外键**、push worker **不重读消息**；当前库无 pending。清理策略见 §6.4 |
| 4 | `producer` 有 `DEFAULT 'system'`，会掩盖遗漏 | **移除默认值**，改 NOT NULL，遗漏即报错 |
| 5 | 只列了 7 个写入接口，未核对业务调用者 | §5 补**全部调用者映射表** |
| 6 | 摘要只校验 ID 存在与归属，未校验候选集合 | §8 增加**候选集合校验** |
| 7 | 自主消息不进渠道历史的行为未列为限制 | §9 明确为阶段 1 已知限制并加测试 |
| 8 | 「迁移幂等」表述矛盾 | 改用 **migration ledger**，一次性迁移不称幂等 |
| 9 | 附件文件清理未定义 | §6.5 明确：删 DB 记录，COS 对象暂不删 |

## 1. 约束

1. 测试阶段历史数据可清空；**不清理**长期配置表。
2. 不拆微服务。
3. 阶段 1 不引入 `outbound_deliveries`、不改渠道选择、不做向量检索。
4. **未获确认前，不对现有数据库执行清理或迁移。**

## 2. 消息三维模型（不变）

| 维度 | 问题 | 存哪 |
| --- | --- | --- |
| 对话归属 `conversation_channel` | 这条消息属于哪条对话 | `chat_messages.conversation_channel` |
| 产生者 `producer` | 谁产生的 | `chat_messages.producer` |
| 实际投递 | 发到了哪里 | 阶段 3 的 `outbound_deliveries` |

### 2.1 `conversation_channel` 定义

> **这条消息所属的对话渠道。**

- 用户消息：从哪个外部渠道进入。
- 助手回复：继承触发它的用户消息所在渠道。
- 自主消息：**NULL**。

命名理由：它描述「对话归属」，不是「消息来源」，也不是「投递目标」。禁止在代码或文档中再把它当作来源或投递渠道使用。

### 2.2 `producer` 取值

`inbound` / `agent` / `proactive` / `bili_worker` / `presence` / `system`

### 2.3 与 `visibility` 正交

`visibility` 继续表示是否对用户展示，保留不动。

## 3. 字段设计

| 字段 | 变更 |
| --- | --- |
| `channel` | 改名 → `conversation_channel`，可空，无默认值 |
| `source` | 改名 → `producer`，**NOT NULL 且无默认值** |
| `in_reply_to_message_id` | 保留，即 trigger 关联 |

```sql
CHECK (conversation_channel IS NULL
       OR conversation_channel IN ('app_chat','wechat','douyin','device_voice'))
CHECK (producer IN ('inbound','agent','proactive','bili_worker','presence','system'))
```

`producer` 不设默认值：新增写入点漏填时直接报错，不静默落成 `system`。

## 4. 写入接口（7 个）

| # | 位置 | 角色 | `conversation_channel` | `producer` |
| --- | --- | --- | --- | --- |
| 1 | `add_chat_turn`（同步） user | 入参渠道 | `inbound` |
| 2 | `add_chat_turn`（同步） assistant | 同 user | `agent` |
| 3 | `async_postgres_repository`（队列） user | 入参渠道 | `inbound` |
| 4 | `async_postgres_repository`（队列） assistant | 同 user | `agent` |
| 5 | `add_external_assistant_message` | assistant | **NULL** | 入参 `producer`（必填） |
| 6 | `add_internal_assistant_note` | assistant | **NULL** | 入参 `producer`（必填） |
| 7 | `proactive_chat.persist_delivery` | assistant | **NULL** | `proactive` |

## 5. 业务调用者映射（v1.5 新增，必须逐一核对）

### 5.1 `add_external_assistant_message` 的调用链

`add_external_assistant_message` 仅被 `chat/public.deliver_external_assistant_message` 调用；后者的业务调用者：

| 业务位置 | 旧 `source` | 新 `producer` | `conversation_channel` |
| --- | --- | --- | --- |
| `bili_scan_worker._notify_completed` | `"bili"` | `bili_worker` | NULL |
| `bili_scan_worker._notify_failed` | `"bili"` | `bili_worker` | NULL |
| `presence/bili_share_worker` | `"bili"` | `bili_worker` | NULL |
| `proactive_chat/worker.py:407`（动作汇报） | `"presence"` | `presence` | NULL |
| 验收脚本遗留 `"verify"` | `"verify"` | `system`（或随数据清理消失） | NULL |

### 5.2 `add_internal_assistant_note` 的调用链

仅被 `chat/public.record_internal_assistant_note` 调用；后者的业务调用者：

| 业务位置 | 旧 `source` | 新 `producer` | `conversation_channel` |
| --- | --- | --- | --- |
| `bili_scan_worker`（候选留痕） | `"bili"` | `bili_worker` | NULL |
| `proactive_chat/worker.py:419`（纯动作） | `"presence_action"` | `presence` | NULL |

### 5.3 `add_chat_turn` / 异步写入 的调用者

| 业务位置 | `conversation_channel` |
| --- | --- |
| APP 队列（`async_postgres_repository`） | `app_chat` |
| APP 同步（`send_chat_message`） | `app_chat` |
| 微信（`wechat_events` → `generate_chat_reply`） | `wechat` |
| 设备语音（`devices`） | `device_voice` |

### 5.4 `persist_delivery`

`proactive_chat/infrastructure/postgres_repository.persist_delivery`：`conversation_channel=NULL`，`producer='proactive'`。

### 5.5 验收标准

- 任意消息的 `(conversation_channel, producer)` 能唯一回答「属于哪条对话、谁产生」；
- 用户消息 `producer='inbound'` 且 `conversation_channel` 非空；
- agent 回复的 `conversation_channel` 等于其 `in_reply_to_message_id` 指向的用户消息；
- 自主消息 `conversation_channel IS NULL` 且 `producer IN ('proactive','bili_worker','presence','system')`。

## 6. 迁移方案（顺序已修正）

### 6.1 前置核查结论

| 项 | 结论 |
| --- | --- |
| `notification_outbox` 是否引用 `chat_messages` | 只有 `message_id` 字段，**无外键**（schema 792-808） |
| push worker 发送时是否重读消息 | **否**，只读 `notification_outbox.payload`（`postgres_repository.py:88,116`） |
| 当前库是否有 pending/running 通知 | **无**（仅 1 条 `sent`） |
| `bili_scan_jobs` 是否引用聊天消息 | 无外键，仅存 job 自身字段 |
| 附件文件是否随 DB 记录删除 | **否**，COS 对象保留（见 §6.5） |
| Flutter 是否使用 chat 渠道字段 | **否**（`app/lib` 中 channel 均为 MethodChannel/更新渠道） |
| 鸿蒙是否使用 | **否**（`harmony_app` 中 channel 仅用于版本发布） |

### 6.2 执行顺序（不可调换）

```text
1. pg_dump 备份 chat_messages / chat_message_attachments / conversation_events /
   notification_outbox / bili_scan_jobs / conversations
2. 暂停写入：停止 chat worker、proactive worker、bili scan worker、presence worker
   （或整体停服）
3. 记录清理前行数
4. 清理测试历史（§6.4）
5. 重命名列：channel → conversation_channel；source → producer
6. 去掉 conversation_channel 的 NOT NULL 与默认值；去掉 producer 默认值
7. 添加 CHECK 约束与 NOT NULL
8. 部署新代码（含 schema 定义改为新列名）
9. 启动服务，执行回归测试（§10）
```

**必须在第 4 步清空旧值之后再加 CHECK**，否则 `bili` / `presence_action` 会导致约束创建失败。

### 6.3 DDL

```sql
-- 在清理完成之后执行
ALTER TABLE chat_messages RENAME COLUMN channel TO conversation_channel;
ALTER TABLE chat_messages RENAME COLUMN source TO producer;

ALTER TABLE chat_messages ALTER COLUMN conversation_channel DROP NOT NULL;
ALTER TABLE chat_messages ALTER COLUMN conversation_channel DROP DEFAULT;
ALTER TABLE chat_messages ALTER COLUMN producer DROP DEFAULT;
ALTER TABLE chat_messages ALTER COLUMN producer SET NOT NULL;

ALTER TABLE chat_messages
    ADD CONSTRAINT chat_messages_conversation_channel_check
    CHECK (conversation_channel IS NULL
           OR conversation_channel IN ('app_chat','wechat','douyin','device_voice'));

ALTER TABLE chat_messages
    ADD CONSTRAINT chat_messages_producer_check
    CHECK (producer IN ('inbound','agent','proactive','bili_worker','presence','system'));
```

迁移版本通过 `schema_migrations(version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ)` 记录，**由迁移脚本写入，不声称幂等**。

### 6.4 清理范围

```sql
BEGIN;

-- 前置：确认无待处理通知（当前为 0；若不为 0 则中止并人工确认）
SELECT count(1) FROM notification_outbox WHERE status IN ('pending','running');

DELETE FROM chat_message_attachments;
DELETE FROM conversation_events;
DELETE FROM chat_messages;
DELETE FROM notification_outbox WHERE status IN ('sent','failed');
DELETE FROM bili_scan_jobs WHERE status IN ('completed','failed');

UPDATE conversations SET summary = '', summary_message_id = 0;

COMMIT;
```

规则：
- `notification_outbox` 中若有 `pending` / `running`，**脚本中止**，人工确认后再处理；
- 不清理 `users`、`auth_refresh_tokens`、`user_personas`、`relationship_*`、`user_profiles`、`devices`、`desktop_nodes`、`mobile_agent_devices`、`push_targets`、`proactive_chat_preferences`、`chat_schedules`、`stickers`、`sticker_embeddings`、`study_focus_sessions`；
- 清理前后打印各表行数。

### 6.5 附件文件

- 删除 `chat_message_attachments` 记录**不会**删除 COS 对象。
- 阶段 1 的清理**只删数据库记录**，COS 对象保留。
- 列为已知遗留：后续可加按前缀清理任务（`echo/bili/`），需单独设计与审批。

### 6.6 回滚

| 项 | 说明 |
| --- | --- |
| 迁移前 | 有完整 `pg_dump` |
| 迁移失败 | 恢复备份 + 回退代码版本 |
| 数据已清空 | 回滚只能回到空历史状态，不可恢复测试消息 |
| 列改名后 | 必须同时回退代码，否则新旧列名不匹配 |

## 7. 读取点影响

| 位置 | 影响 |
| --- | --- |
| `get_history` | `SELECT conversation_channel`；新增可选 `channel` 过滤（阶段 1 仅供检索） |
| `_render_timestamped_history` | 渲染 `[微信端]` / `[主客户端]` / `[设备]` 标签；自主消息按 `producer` 渲染 `[B站自主]` / `[主动活动]` |
| `list_messages_page` | 字段改名 |
| `ChatHistoryMessage` / `ChatHistoryMessageResponse` | `channel` → `conversation_channel` + `producer` |
| Flutter / 鸿蒙 | 已确认未使用，改名不影响；仍需在改 DTO 前再跑一次客户端构建 |

## 8. 摘要来源 ID（含候选集合校验）

```text
候选消息集合（本次摘要输入，含 message_id）
  → 模型生成摘要，可引用候选中的 message_id
  → 服务端校验：引用 ID ∈ 本次候选集合，且属于当前用户
  → 不通过则丢弃该引用（不整条拒绝）
```

`get_message_by_id(user_id, message_id)` 的 `user_id` **由 Runtime 从认证会话注入**，模型不可传；返回附件时校验 `media_ref` 的归属。

## 9. 阶段 1 已知限制（必须记录并测试）

> 阶段 1 中，自主消息（`producer IN ('proactive','bili_worker','presence')`）的 `conversation_channel` 为 NULL，**不会进入 `get_history(wechat)` / `get_history(app_chat)`**。即使它实际通过微信送达，也只能经由摘要或历史检索找回。

后果：可能出现「Echo 知道你在微信说了什么，却不知道自己刚通过微信发过什么」。

阶段 3 建立 `outbound_deliveries` 后，再按实际投递目标纳入对应渠道上下文。

测试要求：构造一条自主消息并投递到微信，断言它**不出现**在 `get_history(wechat)` 中，但可被 `search_past_messages` 与摘要找到。

## 10. 阶段 1 范围与回归

### 10.1 范围

1. 两列改名 + CHECK + 去默认值
2. 7 个写入接口与 §5 全部业务调用者
3. 读取点与 API DTO
4. 测试历史清理
5. 来源标签渲染
6. 摘要来源 ID（候选集合校验）
7. `get_message_by_id`
8. 回归测试

### 10.2 回归清单

1. APP 发消息 → 回复正常，`producer` 分别为 `inbound`/`agent`，`conversation_channel` 均为 `app_chat`；
2. 微信发消息 → 回复正常，渠道为 `wechat`；
3. 主动消息 → `conversation_channel IS NULL`，`producer='proactive'`；
4. B站分享 → `producer='bili_worker'`，且不进入渠道历史（§9）；
5. 历史渲染出现来源标签；
6. 摘要不引用候选之外的 ID；
7. 全量测试与架构检查通过；
8. 鸿蒙与 Flutter 构建不受影响。

## 11. 阶段 3 保留阻塞

1. `conversation_events` 仓储自开事务，无法共享事务；
2. `(user_id, client_message_id)` 无唯一约束；
3. 微信入站 `client_message_id` 为空；
4. fencing / `submit_started_at` / `unknown` 回收按 v1.3 §8 执行。

## 12. 待确认

| # | 事项 |
| --- | --- |
| 1 | 执行清理与迁移的具体时间窗（需停写） |
| 2 | 是否接受 COS 附件文件暂不清理 |
| 3 | `conversation_events` 事务改造方案（阶段 3） |
| 4 | 微信 bridge 平台 message_id 与独立回执 |
| 5 | 抖音接入方式与能力矩阵 |
