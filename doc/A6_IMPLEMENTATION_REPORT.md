# A6 实施报告：模型历史默认排除 `visibility='internal'`

日期：2026-12-15  
依据：《Echo A6 + A12/S3 + A13/S4 开发任务书 V1.0》、《Echo 后端架构与代码规范 v2.1.3》§6.4、《Echo 后端架构演进路线图 v2.1.3》A6。  
基线：`feat/gateway-v1-conversation-channel` 的 A2+A3 验收提交 `c57c0f5e40fa6cd0b10b7d126908f471d223d038`；开发分支 `feat/echo-a6-a12-a13-hardening`。  
范围：**只实现 A6**。A12、A13 仅完成现状审查、方案与可行性验证文档，未修改其生产代码，未将 ADR-031/ADR-038 标为已批准；未改动 A1/A2/A3/A4 已验收实现；未连接生产库、未部署迁移、未 Push、未合并 main。

## 1. 结论摘要

- **A6 已实现**：`get_history` 两个 SQL 分支（有/无 `conversation_id`）都在 `LIMIT` 之前过滤 `visibility <> 'internal'`；`main_chat`、`wechat_history`、`device_history` 照常进入模型历史；内部记录不被删除，其它读取者行为不变。
- **内部事实不丢失**：新增 `get_internal_context_notes` 作为独立只读通道，只读取 `visibility='internal'` 的未删除记录，由 `build_chat_context` 渲染为独立的 `system` 事实块（明确声明不是 Echo 对用户说过的话、不得当作历史对话复述），不混入 `history`。
- **数据库迁移**：无。**客户端**：无。**部署配置**：无新增。
- **测试**：新增 `Echo-backend/tests/test_internal_history_isolation.py` 共 12 例（含隔离 PostgreSQL 集成测试）。定向 `12 passed`；相关回归 6 个文件 + 本文件共 7 个文件 `146 passed`；全量后端测试结果见 §5。
- **状态**：A6 实现与本地测试 **PASS**；等待 Codex 独立代码审查，PASS 后由 DeepSeek Push；A12/A13 仍为“待用户确认（ADR-038/ADR-031）”，未实施。

## 2. 实现

### 2.1 `get_history` 默认排除 `internal`

文件：`Echo-backend/features/chat/infrastructure/postgres_repositories.py`

- 函数 `get_history`（约 633 行起）的两个 SQL 分支都在 `WHERE` 中新增 `AND visibility <> 'internal'`（672、701 行），位置在 `LIMIT` 之前，保证：
  - 内部记录不占用 `limit` 名额，最新可见历史仍能填满；
  - 分页游标（`id > after_message_id`、`id < before_message_id`）、`channel` 过滤、`status='active'`、`device_voice_turns` 未知发言者排除、`ORDER BY id DESC` + 反转的既有语义不变；
  - `visibility` 是 `NOT NULL DEFAULT 'main_chat'` 的既有列，`main_chat` / `wechat_history` / `device_history` 等非 internal 值不受影响。
- 只改 `get_history`；`get_conversation_messages`、`get_message_by_id`、`list_recent_assistant_contents`、`list_messages_page` 等其它读取者保持原样。

### 2.2 独立内部事实通道

文件：`Echo-backend/features/chat/infrastructure/postgres_repositories.py`

新增 `get_internal_context_notes(user_id, conversation_id, *, after_message_id=0, before_message_id=None, limit=5, timezone_name="UTC") -> list[dict[str, str]]`（约 732 行）：

- 只读取 `visibility = 'internal'`、`status = 'active'`、匹配 `user_id` 与 `conversation_id` 的记录；
- 接受与历史相同的 `after_message_id` / `before_message_id` 边界（使用摘要后的范围）；
- 倒序取最近 `limit`（默认 5）条后反转成时间升序；空 `conversation_id` 直接返回 `[]`，不查询；
- 每条内容截断到 1200 字，返回 `{"content": ..., "local_time": ISO 时间}`；时区与历史一致，无效时区回退 UTC；
- 不修改/不删除任何 DB 行，不改表结构。

### 2.3 上下文装配为独立 system 事实块

文件：`Echo-backend/features/chat/infrastructure/context_builder.py`

- 新增 `INTERNAL_CONTEXT_NOTES_GUIDANCE` 与 `_render_internal_context_notes(notes)`（约 131-149 行）：渲染为独立事实块，前缀声明“以下是本会话的内部动作留痕，只作为系统事实帮助理解背景：它们不是 Echo 对用户发送或说过的话，不要当作历史对话复述，也不要向用户声称已经发送或告知过这些内容。”
- `build_chat_context`（约 347 行起）在 `unknown_speaker or not memory_enabled or not conversation_id` 时不读取内部事实；否则以与 `get_history` 相同的摘要/时间边界读取内部记录（401-411 行）。
- 内部事实以单独 `{"role": "system", "content": internal_context}` 消息追加在历史消息之前（564-567 行附近），**不进入 `history` 列表**；`history_times`、token 裁剪、助理锚点等按历史列表计算的逻辑不受内部记录影响。
- 调用链变化：`GenerateChatReply` → `context_provider.build_chat_context` → `get_history`（排除 internal） + `get_internal_context_notes`（独立通道）→ 模型消息：`system` 事实块（若有内部留痕）→ 可见对话历史 → 当前轮用户消息。

### 2.4 修改文件清单与原因

| 文件 | 变更原因 |
| --- | --- |
| `Echo-backend/features/chat/infrastructure/postgres_repositories.py` | `get_history` 两分支排除 internal（LIMIT 之前）；新增 `get_internal_context_notes`；`add_internal_assistant_note` 文档更新（不改写入行为） |
| `Echo-backend/features/chat/infrastructure/context_builder.py` | 读取内部事实、渲染并作为独立 system 消息注入；不改变可见历史与其它上下文组装 |
| `Echo-backend/tests/test_internal_history_isolation.py`（新增） | A6 回归测试 12 例（含隔离 PostgreSQL 写入/读取/保留断言） |
| `doc/A6_IMPLEMENTATION_REPORT.md`、`doc/A6_A12_A13_ARCHITECTURE_REVIEW.md`、`doc/A12_SECURITY_DESIGN.md`、`doc/A13_UNTRUSTED_CONTENT_DESIGN.md` | 本次交付文档 |
| `doc/Echo 后端架构演进路线图 v2.1.3.md`、`doc/Echo 工程实施记录.md`、`doc/README.md` | 更新进度/索引（不改规范/ADR 正文与 ADR 状态） |

未修改：所有 A1/A2/A3/A4 已验收代码与测试、其它工具/权限实现、ADR 文件、客户端。

## 3. 设计取舍与边界

- **为什么用独立通道而不是删除/忽略内部记录**：内部留痕（B 站候选列表、主动任务纯动作 L0）仍可能在后续需要被模型了解为“系统事实”，直接丢弃会丢信息；但以 `assistant` 历史消息出现会让模型把它当成自己说过的话。因此保留记录原文（DB 不删），只把“模型对话历史”的语义修正为排除 internal，并用明确的系统事实块分隔。
- **不是安全信任边界**：内部系统事实块仍由 Echo 自身写入（`producer` 为 `bili_worker`/`presence`），不对外部网页/微信内容背书；A13 的不可信标记是独立问题（见 [A13_UNTRUSTED_CONTENT_DESIGN.md](A13_UNTRUSTED_CONTENT_DESIGN.md)），本次未对内部事实块作外部来源内容注入。
- **其它消费者**：`get_conversation_messages`、`get_message_by_id`、`list_recent_assistant_contents` 继续可读取 internal 记录（保留现有接口契约，供管理/摘要/后续通道使用）；`list_messages_page` 仍只读 `main_chat`（既有行为）。

## 4. 新增测试及目的（12 例）

文件：`Echo-backend/tests/test_internal_history_isolation.py`

| 类 / 用例 | 目的 |
| --- | --- |
| `HistoryVisibilityTests.test_history_excludes_internal_before_limit_without_conversation` | 无 `conversation_id` 分支：LIMIT 之前排除 internal，可见历史条数/排序正确 |
| `HistoryVisibilityTests.test_history_excludes_internal_before_limit_with_conversation` | 有 `conversation_id` 分支：同上，internal 不占 LIMIT 名额 |
| `HistoryVisibilityTests.test_channel_cursor_and_status_filters_stay_intact` | 渠道过滤、游标、删除状态、`main_chat`/`wechat_history` 可见性不变 |
| `HistoryVisibilityTests.test_attachments_only_loaded_for_visible_rows` | 附件只装配到可见行，不落在 internal 行上 |
| `InternalContextNotesReaderTests.test_only_internal_records_are_returned_in_ascending_order` | 独立通道只返回 internal、升序、带本地时间 |
| `InternalContextNotesReaderTests.test_limit_and_cursors_apply_to_internal_records` | 独立通道 limit 与游标边界正确 |
| `InternalContextNotesReaderTests.test_empty_conversation_id_skips_query` | 空 conversation_id 不查询 |
| `InternalContextRenderingTests.test_render_helper_empty_inputs` | 无内部事实时不产生空系统块 |
| `InternalContextRenderingTests.test_render_helper_marks_facts_as_non_dialogue` | 渲染明确声明非对话、非 Echo 说过的话 |
| `BuildContextInternalChannelTests.test_context_builder_puts_internal_notes_in_system_channel_not_history` | 装配后 internal 只出现在 system 事实块、不在 history 消息列表；可见历史正常 |
| `BuildContextInternalChannelTests.test_context_builder_skips_internal_notes_when_memory_disabled` | 记忆关闭/未知说话者时不注入内部事实 |
| `InternalHistoryPostgresTests.test_internal_notes_are_isolated_from_history_and_preserved_in_database` | 隔离 PostgreSQL：写入 main/wechat/internal 后，`get_history` 无 internal（含 limit=2 与无 conversation_id 分支）；独立通道可取；DB internal 行仍存在且 active；其它读取者仍可读 |

测试使用隔离 PostgreSQL 的既有模式：仅当设置 `ECHO_A1_TEST_DATABASE_URL` 且库名以 `echo_a1_test`/`a1_test` 开头时运行，每个用例建临时库后 `DROP DATABASE ... WITH (FORCE)`；未设置环境变量时用例 skip（不掩盖为通过）。

## 5. 测试结果

- 定向：`pytest Echo-backend/tests/test_internal_history_isolation.py -q`（带 `ECHO_A1_TEST_DATABASE_URL=postgresql://echo:a1_test_password@127.0.0.1:55433/echo_a1_test`）→ **12 passed in 5.62s**。
- 相关回归（带同一环境变量）：`test_chat_feature.py`、`test_async_chat_feature.py`、`test_proactive_chat_feature.py`、`test_a1_chat_fencing.py`、`test_postgres_schema.py`、`test_cross_channel_history.py` → **146 passed in 50.88s**（0 failed）。
- 架构检查：`python -B scripts/check_architecture.py`（仓库根目录）→ **Architecture check passed**。
- 全量后端测试（带 `ECHO_A1_TEST_DATABASE_URL`，隔离 PostgreSQL `echo-a1-pg`）：`920 passed, 43 skipped, 27 warnings in 263.40s`，**0 failed**（skip 为 35 项 A4 DB 环境变量 + 8 项 speaker_lab 实验室库，与基线一致）。
- 未执行：真实微信桥/APP SSE 设备验收、生产库验证；不影响 A6 代码逻辑，如实记录。

## 6. 数据库迁移、客户端、部署

- 数据库迁移：无（仅查询过滤与新只读查询，利用既有 `visibility` 列与索引）。
- 客户端：无改动。
- 部署：无新增环境变量/配置。
- 回滚：代码回滚即可（恢复旧 `get_history` 与旧上下文装配）；DB 未删除/修改任何 internal 记录。

## 7. Follow-up 与剩余风险（不阻断 A6）

1. **内部事实通道参数**：默认保留最近 5 条、单条 1200 字；若后续 Observation/context note 成为正式内部事实载体，可调整读取策略/迁移通道（不在 A6 范围）。
2. **`list_recent_assistant_contents`**：仍会把 internal 助手内容算入最近助手内容（用于 greeting 等）；本次未改其它消费者行为，后续如发现该消费者不应包含 internal，可在其自身用例中处理。
3. **A13 联动**：内部系统事实块不属于外部不可信内容；若未来把外部工具结果写入 internal 记录，需沿用 A13 的信任标记策略，避免经事实块回流为“可信系统事实”。
4. **未运行真实客户端/微信桥验收**：A6 为纯后端读取/装配逻辑，已由隔离 PostgreSQL 与单元测试覆盖；真实环境验收随 Codex 审查与部署流程进行。
5. A12/A13 仅方案与实测，未实现；其未验证项与待确认项详见各自文档，不因 A6 通过而改变状态。

## 8. 状态

- A6 实现：**PASS（本地实现 + 测试）；等待 Codex 独立审查**。
- A12：**方案完成、部分实测（AppContainer 文件隔离可行性 PASS 基础项；其余 NOT VERIFIED）；待用户确认 ADR-038，未实施**。
- A13：**方案完成；待用户确认 ADR-031，未实施**。
- 提交：A6 独立 Git 提交（见实施记录/最终回复）；未 Push。
