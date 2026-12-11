# Gateway 阶段 1 · Part 5 SQL 审查报告

日期：2026-12-11。
对象：[gateway_v1_migrate.sql](scripts/sql/gateway_v1_migrate.sql)（清理与迁移已合并为单事务）。
状态：**脚本已按复审意见重写并在隔离库复验，尚未对现有数据库执行。**
执行前须单独批准停写窗口。

## 1. 复审发现的问题与处置

| # | 发现 | 处置 |
| --- | --- | --- |
| P0-1 | 门禁在 `BEGIN` 之前，`psql -f` 默认不停止，检查失败后仍删数据且退出码为 0 | 门禁移入事务内、首次删除之前；脚本首行 `\set ON_ERROR_STOP on` |
| P0-2 | 迁移成功后重跑，清理先删掉迁移后新增的消息，迁移才报 `already applied` | 版本表与列名检查放在首次删除前；**清理、DDL、版本登记共用一个事务** |
| P1-1 | 通知门禁漏了 Worker 实际使用的 `retry_wait` / `sending` | 未完成状态定义为 `pending` / `retry_wait` / `sending`，命中即中止 |
| P1-2 | `chat_request_results` 未清理；`proactive_chat_jobs.message_id`、`daily_letters.source_message_ids` 悬空 | 删除幂等缓存；两处引用置空或置 `[]` |
| P0-3 | 脚本写 `UPDATE letters`，实际表名是 `daily_letters`，迁移在真实 schema 上直接失败 | 改用 `daily_letters`；**验证改用迁移前真实 schema**（由 `4a3b357` 的 schema 构建器生成），不再手写推断 |

### 验证方式的教训

前几轮演练的库结构是手写的。手写时我按记忆建了 `letters`，于是脚本里的 `letters` 和假库对得上，错误被掩盖。
现在改为：从 `git show 4a3b357:Echo-backend/db/postgres_schema.py` 取迁移前建表语句，生成完整 schema（229 条语句）后再跑脚本。表名、列名、非空约束全部来自真实定义。

### 为什么合并成单事务

分两个脚本时，「清理已提交、迁移报错」会留下已删数据 + 旧结构的最坏状态，且无法回滚。
合并后任一步失败都整体回滚，状态只会是「迁移前」或「迁移后」。

独立清理脚本 `gateway_v1_cleanup.sql` **已删除**，避免误用旧版本。

### 一个被演练推翻的检查

最初保留了「存在旧 `channel` 值就中止」的检查。演练直接失败——清理与 DDL 同事务后，清理会先清空整表，旧值不可能残留，该检查永远拦住正常流程。
已删除，并改为说明：若真有残留，加 CHECK 会失败并整体回滚。

## 2. `chat_messages` 的全部引用面

无外键，删除消息不会报错，只会留下悬空指针。

| 表 | 列 | 处置 |
| --- | --- | --- |
| `chat_turn_jobs` | `input_first_message_id` / `input_last_message_id` | 删除 |
| `device_voice_turns` | `user_message_id` / `assistant_message_id` | 删除 |
| `chat_request_results` | `response_payload`（含已删除回复） | 删除 |
| `chat_message_attachments` | `message_id` | 删除 |
| `conversation_events` | 事件流 | 删除 |
| `user_memories` | `source_message_id` | 置 NULL，保留记忆内容 |
| `relationship_events` | `source_message_id` | 置 NULL |
| `study_focus_sessions` | `completion_message_id` | 置 NULL |
| `proactive_chat_jobs` | `message_id` | 置 NULL |
| `daily_letters` | `source_message_ids`（JSONB） | 置 `[]` |
| `conversations` | `summary_message_id` | 重置为 0 |

`proactive_goals.trigger_ref` 存 `memory_id` / agenda 引用，不是消息 ID，保留不动。

## 3. 隔离库复验结果

环境：`pgvector/pgvector:pg16` 临时容器，无端口映射，验证后已删除，未连接现有数据库。
库结构由迁移前真实 schema 构建器生成，不是手写。

| 场景 | 命令 | 结果 |
| --- | --- | --- |
| 正常迁移 | `psql -f`（未加 `-v`） | 成功：列改名、约束、索引、版本登记；派生表清零，业务记录保留 |
| 迁移后重跑 | 先插新消息再重跑 | `ERROR: gateway-v1 already applied`，**新增消息保留** |
| `pending` 通知 | 未加 `-v` | 中止，**消息保留** |
| `retry_wait` 通知 | 未加 `-v` | 中止，消息保留 |
| `sending` 通知 | 未加 `-v` | 中止，消息保留 |
| 后续 DDL 失败 | 人为制造 | 清理、改名、版本登记一起回滚 |

正常路径后的关键状态：

```
conversation_channel | 可空 | 无默认值
producer             | NOT NULL | 无默认值
user_memories        | 1 行（source_message_id 已置空）
daily_letters        | 正文保留，source_message_ids = []
proactive_chat_jobs  | message_id = NULL
chat_request_results | 0 行
```

## 4. 执行步骤（需停写）

```text
1. 整体停服
   （APP 同步、APP 队列、微信入站、设备语音、proactive、B 站扫描、presence 七个写入入口）
2. 停写确认后重新取得 pg_dump 备份，并做一次恢复验证
3. psql -f gateway_v1_migrate.sql
4. 部署新代码
5. 启动服务并回归
```

第 2 步顺序已调整为「先停写、再备份」：停写前取的备份可能包含飞行中的写入，不能用作出问题的回滚基线。

## 5. 现行数据预期影响（2026-12-11 只读统计）

| 表 | 前 | 后 |
| --- | ---: | ---: |
| `chat_messages` | 90 | 0 |
| `chat_message_attachments` | 17 | 0 |
| `conversation_events` | 119 | 0 |
| `chat_turn_jobs` | 5 | 0 |
| `user_memories` | 22 | 22（引用置空） |
| `relationship_events` | 1 | 1（引用置空） |
| `proactive_goals` | 31 | 31（不动） |
| `notification_outbox` | 1 | 0 |
| `bili_scan_jobs` | 8 | 0 |

## 6. 风险与回滚

| 风险 | 缓解 |
| --- | --- |
| 清错数据 | 门禁在事务内、删除之前；命中未完成任务直接中止 |
| 迁移中途失败 | 单事务，自动回滚到迁移前 |
| 重复执行 | 版本表检查在最前，且在任何删除之前 |
| 数据不可恢复 | 依赖停写后取得的备份；消息清理本身不可逆 |
| 代码与库不匹配 | 顺序固定：迁移成功后部署，部署失败则回滚代码并恢复备份 |

## 7. 待确认

| # | 事项 | 建议 |
| --- | --- | --- |
| 1 | 停写窗口 | 待定 |
| 2 | COS 附件对象 | 暂留，不在本次清理范围 |
| 3 | `user_memories` 保留内容、仅断开引用 | 采纳 |
| 4 | 执行人 | 先在获批的预发环境做完整演练（含备份恢复），再操作生产 |
