# A6 实施报告：模型历史默认排除 `visibility='internal'`

日期：2026-12-15（2026-12-16 v2：响应 Codex 独立审查 [CODEX_REVIEW_A6.md](CODEX_REVIEW_A6.md) 的 A6-01/A6-02 两项 P1，见 §2.5、§2.6；2026-12-16 v3：二次复验后修复 A6-01 残留——回复上下文读取旧摘要时清洗 internal 条目，见 §2.7）
依据：《Echo A6 + A12/S3 + A13/S4 开发任务书 V1.0》、《Echo 后端架构与代码规范 v2.1.3》§6.4、《Echo 后端架构演进路线图 v2.1.3》A6。
基线：`feat/gateway-v1-conversation-channel` 的 A2+A3 验收提交 `c57c0f5e40fa6cd0b10b7d126908f471d223d038`；开发分支 `feat/echo-a6-a12-a13-hardening`。
范围：**只实现 A6**。A12、A13 仅完成现状审查、方案与可行性验证文档，未修改其生产代码，未将 ADR-031/ADR-038 标为已批准；未改动 A1/A2/A3/A4 已验收实现；未连接生产库、未部署迁移、未 Push、未合并 main。

## 1. 结论摘要

- **A6 已实现（v3 修复后）**：`get_history` 两个 SQL 分支（有/无 `conversation_id`）都在 `LIMIT` 之前过滤 `visibility <> 'internal'`；`main_chat`、`wechat_history`、`device_history` 照常进入模型历史；内部记录不被删除，其它读取者按各自契约读取。
- **A6-01 已修复（摘要路径）**：`maybe_update_conversation_summary` 读取摘要候选时使用 `get_conversation_messages(..., exclude_internal=True)`；旧摘要引用的消息 id 经 `_allowed_source_ids` → `filter_owned_message_ids`（SQL 增加 `AND visibility <> 'internal'`）校验；在把旧摘要送入摘要模型前同样用 `_sanitize_summary` 过滤（不再仅过滤模型输出），因此新摘要候选与旧摘要来源都不会包含 internal 留痕。
- **A6-02 已修复（内部事实通道不混入外部内容）**：`get_internal_context_notes` 只返回**受信系统生产者**（`producer NOT IN ('bili_worker')`）的 internal 记录，并在 SQL 与渲染层双重排除外部来源生产者（`EXTERNAL_CONTEXT_NOTE_PRODUCERS = {"bili_worker"}`）；B 站候选等外部标题不再进入 `system` 消息。记录原文仍保留在 DB（`visibility='internal'`），B 站回复/用户可见文本与来源附件不受影响；内部通道仍是独立 `system` 事实块，明确声明不是 Echo 对用户说过的话、不混入 `history`。
- **A6-01 v3 修复（读取时清洗回复上下文旧摘要）**：此前只在摘要更新路径过滤；若摘要更新未触发（例如游标已在末尾），已落库的旧摘要仍可能把 internal 条目送入回复模型。新增 `conversation_summary.load_sanitized_conversation_summary(user_id, conversation_id)`：读取已落库摘要后，复用 `_allowed_source_ids`（`filter_owned_message_ids` 已排除 internal）与 `_sanitize_summary` 按来源校验重建，只保留当前仍属于该机器人账号/会话可见消息支撑的事实；不写库、不改摘要游标。`context_builder.build_chat_context` 改为经此函数读取摘要（chat 与 proactive 回复上下文共用同一装配路径）；另新增隔离 PostgreSQL 回归直接走 `build_chat_context` 验证旧摘要中的 internal 事实不进入回复/主动上下文消息与 `conversation_summary`，用户可见事实保留、旧摘要原文/游标与 internal 原始行不变。
- **数据库迁移**：无。**客户端**：无。**部署配置**：无新增。
- **测试**：`Echo-backend/tests/test_internal_history_isolation.py` 共 15 例（v2 新增 PG 摘要回归；v3 新增回复上下文旧摘要清洗 PG 回归；含隔离 PostgreSQL 集成测试）。v3 定向 3 文件（隔离 + 既有摘要测试 `test_conversation_summary.py`/`test_summary_sources.py`）`36 passed`；相关回归与全量后端测试结果见 §5。
- **状态**：A6 v3 修复完成（本地定向 36 passed、相关回归 182 passed、全量 923 passed / 43 skipped / 0 failed、架构检查通过）；**等待 Codex 定点复验，不自行标 PASS**，PASS 后由 DeepSeek Push；A12 方案待定点复验、A13 设计 PASS 但实施 BLOCKED，二者 ADR-038/ADR-031 仍待用户确认，未实施。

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

新增 `get_internal_context_notes(user_id, conversation_id, *, after_message_id=0, before_message_id=None, limit=5, timezone_name="UTC") -> list[dict[str, str]]`（约 732 行；v2 增加 `producer` 排除外部来源）：

- 只读取 `visibility = 'internal'`、`status = 'active'`、匹配 `user_id` 与 `conversation_id` 的记录；
- 接受与历史相同的 `after_message_id` / `before_message_id` 边界（使用摘要后的范围）；
- 倒序取最近 `limit`（默认 5）条后反转成时间升序；空 `conversation_id` 直接返回 `[]`，不查询；
- 只读取受信系统生产者：`AND COALESCE(producer, '') <> ALL(%s::text[])`，排除 `EXTERNAL_CONTEXT_NOTE_PRODUCERS`（当前 `{"bili_worker"}`）；返回 `{"content": ..., "local_time": ISO 时间, "producer": ...}`；内容截断到 1200 字，时区与历史一致，无效时区回退 UTC；
- 不修改/不删除任何 DB 行，不改表结构。

### 2.3 上下文装配为独立 system 事实块

文件：`Echo-backend/features/chat/infrastructure/context_builder.py`

- 新增 `INTERNAL_CONTEXT_NOTES_GUIDANCE` 与 `_render_internal_context_notes(notes)`：渲染为独立事实块，前缀声明“以下是本会话的内部动作留痕，只作为系统事实帮助理解背景：它们不是 Echo 对用户发送或说过的话，不要当作历史对话复述，也不要向用户声称已经发送或告知过这些内容。”v2 在渲染层再次跳过 `producer in EXTERNAL_CONTEXT_NOTE_PRODUCERS` 的条目，保证即使调用方直接传入外部留痕也不会进入固定系统指引块。
- `build_chat_context`（约 347 行起）在 `unknown_speaker or not memory_enabled or not conversation_id` 时不读取内部事实；否则以与 `get_history` 相同的摘要/时间边界读取内部记录（401-411 行）。
- 内部事实以单独 `{"role": "system", "content": internal_context}` 消息追加在历史消息之前（564-567 行附近），**不进入 `history` 列表**；`history_times`、token 裁剪、助理锚点等按历史列表计算的逻辑不受内部记录影响。
- 调用链变化：`GenerateChatReply` → `context_provider.build_chat_context` → `get_history`（排除 internal） + `get_internal_context_notes`（独立通道）→ 模型消息：`system` 事实块（若有内部留痕）→ 可见对话历史 → 当前轮用户消息。

### 2.4 修改文件清单与原因

| 文件 | 变更原因 |
| --- | --- |
| `Echo-backend/features/chat/infrastructure/postgres_repositories.py` | `get_history` 两分支排除 internal（LIMIT 之前）；新增 `get_internal_context_notes`；`add_internal_assistant_note` 文档更新（不改写入行为） |
| `Echo-backend/features/chat/infrastructure/context_builder.py` | 读取内部事实、渲染并作为独立 system 消息注入；v3 改为通过 `load_sanitized_conversation_summary` 读取摘要，不改变可见历史与其它上下文组装 |
| `Echo-backend/features/chat/infrastructure/conversation_summary.py` | v2：摘要候选与旧摘要清洗排除 internal；v3：新增 `load_sanitized_conversation_summary`，在回复上下文读取旧摘要时按来源校验清洗 |
| `Echo-backend/tests/test_internal_history_isolation.py`（新增） | A6 回归测试 15 例（含隔离 PostgreSQL 写入/读取/保留/摘要/回复上下文清洗断言） |
| `doc/A6_IMPLEMENTATION_REPORT.md`、`doc/A6_A12_A13_ARCHITECTURE_REVIEW.md`、`doc/A12_SECURITY_DESIGN.md`、`doc/A13_UNTRUSTED_CONTENT_DESIGN.md` | 本次交付文档 |
| `doc/Echo 后端架构演进路线图 v2.1.3.md`、`doc/Echo 工程实施记录.md`、`doc/README.md` | 更新进度/索引（不改规范/ADR 正文与 ADR 状态） |

未修改：所有 A1/A2/A3/A4 已验收代码与测试、其它工具/权限实现、ADR 文件、客户端。

### 2.5 A6-01 修复：摘要候选与旧摘要来源都不再包含 internal

文件：`Echo-backend/features/chat/infrastructure/conversation_summary.py`、`Echo-backend/features/chat/infrastructure/postgres_repositories.py`

- `maybe_update_conversation_summary`：读取候选消息改为 `get_conversation_messages(user_id, conversation_id, after_message_id=summary_message_id, exclude_internal=True)`；`_allowed_source_ids` 校验旧摘要引用和候选来源时使用的 `filter_owned_message_ids` SQL 增加 `AND visibility <> 'internal'`，旧摘要中引用 internal 行的来源校验不通过。
- 在调用摘要模型前，先计算 `allowed_ids = _allowed_source_ids(user_id, conversation_id, existing_summary, rows)`，并使用 `_sanitize_summary(existing_summary, allowed_ids)` 清洗旧摘要后再拼入提示；模型输出的清洗逻辑保持使用同一 `allowed_ids`。因此旧摘要若包含历史遗留的 internal 内容/引用，摘要模型不会再看到，落库的新摘要也只会保留允许的可见来源引用。
- `get_conversation_messages` 增加 keyword-only 参数 `exclude_internal: bool = False`（默认行为保持兼容：管理/其它读取者可继续读 internal）；只有摘要路径显式传 `True`。未改表结构，无迁移。
- 新增 PG 回归 `test_summary_candidates_and_existing_summary_exclude_internal_sources`：构造可见消息、internal 消息与引用两者的旧摘要，验证传给摘要模型的提示不含旧 internal 内容/ID、候选只含可见消息、新摘要只保留可见引用、internal 原始行仍在 DB。

### 2.6 A6-02 修复：外部来源留痕不进入 system 事实块

文件：`Echo-backend/features/chat/infrastructure/postgres_repositories.py`、`Echo-backend/features/chat/infrastructure/context_builder.py`

- `EXTERNAL_CONTEXT_NOTE_PRODUCERS = frozenset({"bili_worker"})`：明确标记会产生外部网页/候选文本的 internal 生产者。`get_internal_context_notes` 在 SQL 中排除这些生产者，`_render_internal_context_notes` 在渲染层再次跳过，保证 system 事实块只包含受信系统留痕（如 `presence` 纯动作 L0）。
- B 站候选等外部标题不再经内部事实通道进入 `system` 消息；原始 internal 记录不被删除，B 站 worker 的用户可见回复、`context_notes` 渠道与对话历史行为未改。
- 新增/更新测试：`test_render_helper_skips_external_source_producers` 直接给渲染器传入 `bili_worker` 与外部的候选标题，断言输出不含外部正文；`test_context_builder_puts_internal_notes_in_system_channel_not_history` 注入 `bili_worker` 留痕后断言所有上下文 `messages` 均不含外部候选/标题；独立通道查询测试与 PG 测试也验证 SQL 排除逻辑。

### 2.7 A6-01 v3 修复：回复上下文读取旧摘要时清洗 internal 条目

文件：`Echo-backend/features/chat/infrastructure/conversation_summary.py`、`Echo-backend/features/chat/infrastructure/context_builder.py`

- 复验结论：A6-02 关闭；A6-01 仍存在——摘要更新未触发时，已落库旧摘要中的 internal 条目仍进入回复模型；需在读取时清洗，并补一条直接构建回复上下文的回归。
- 新增 `load_sanitized_conversation_summary(user_id, conversation_id) -> dict[str, object]`：调用 `postgres_repositories.get_conversation_summary` 读取旧摘要与游标；摘要非空时复用 `_allowed_source_ids(user_id, conversation_id, existing_summary=summary, messages_to_summarize=[])` 与 `_sanitize_summary(summary, allowed_ids)` 重建事实，只保留来源仍为当前账号/会话可见消息的事实条目；不修改数据库摘要、不移动 `summary_message_id`。空摘要/无摘要时原样返回。
- `context_builder.build_chat_context` 的摘要读取从 `postgres_repositories.get_conversation_summary` 改为 `conversation_summary.load_sanitized_conversation_summary`（约 386 行）；chat 与 proactive 回复上下文均经该装配路径，摘要文本与 `conversation_summary` 字段都不再含 internal 条目；可见事实照常保留，历史/内部事实通道逻辑不变。
- 新增隔离 PostgreSQL 回归 `test_reply_context_sanitizes_polluted_stored_summary_without_advancing_cursor`：写入可见对话与 internal 留痕，构造引用两类的已落库旧摘要且游标已在末尾（`maybe_update_conversation_summary` 返回 False、库中摘要保持不变）；直接调用 `build_chat_context` 构建 chat 与 proactive 两类上下文，断言旧摘要 internal 事实标记不出现、可见事实仍在、摘要原文与游标未被改写、internal 原始行保留。
- 其它模型摘要消费者：`get_conversation_summary` 直接调用点仅剩余摘要更新路径与 `load_sanitized_conversation_summary` 本身；回复装配路径均走清洗读取。

## 3. 设计取舍与边界

- **为什么用独立通道而不是删除/忽略内部记录**：内部留痕（B 站候选列表、主动任务纯动作 L0）仍可能在后续需要被模型了解为“系统事实”，直接丢弃会丢信息；但以 `assistant` 历史消息出现会让模型把它当成自己说过的话。因此保留记录原文（DB 不删），只把“模型对话历史”的语义修正为排除 internal，并用明确的系统事实块分隔。
- **不是安全信任边界**：经 v2 修复后内部系统事实块只保留受信系统生产者（如 `presence`）；`bili_worker` 的外部候选文本已从该通道排除，避免外部内容进入 `system` 消息。但内部事实块仍不是通用的外部内容信任边界，A13 的不可信标记是独立问题（见 [A13_UNTRUSTED_CONTENT_DESIGN.md](A13_UNTRUSTED_CONTENT_DESIGN.md)）。
- **其它消费者**：`get_conversation_messages`、`get_message_by_id`、`list_recent_assistant_contents` 继续可读取 internal 记录（保留现有接口契约，供管理/摘要/后续通道使用）；`list_messages_page` 仍只读 `main_chat`（既有行为）。

## 4. 新增测试及目的（15 例）

文件：`Echo-backend/tests/test_internal_history_isolation.py`

| 类 / 用例 | 目的 |
| --- | --- |
| `HistoryVisibilityTests.test_history_excludes_internal_before_limit_without_conversation` | 无 `conversation_id` 分支：LIMIT 之前排除 internal，可见历史条数/排序正确 |
| `HistoryVisibilityTests.test_history_excludes_internal_before_limit_with_conversation` | 有 `conversation_id` 分支：同上，internal 不占 LIMIT 名额 |
| `HistoryVisibilityTests.test_channel_cursor_and_status_filters_stay_intact` | 渠道过滤、游标、删除状态、`main_chat`/`wechat_history` 可见性不变 |
| `HistoryVisibilityTests.test_attachments_only_loaded_for_visible_rows` | 附件只装配到可见行，不落在 internal 行上 |
| `InternalContextNotesReaderTests.test_only_internal_records_are_returned_in_ascending_order` | 独立通道只返回受信系统生产者的 internal、升序、带本地时间（外部 `bili_worker` 留痕不返回） |
| `InternalContextNotesReaderTests.test_limit_and_cursors_apply_to_internal_records` | 独立通道 limit 与游标边界正确 |
| `InternalContextNotesReaderTests.test_empty_conversation_id_skips_query` | 空 conversation_id 不查询 |
| `InternalContextRenderingTests.test_render_helper_empty_inputs` | 无内部事实时不产生空系统块 |
| `InternalContextRenderingTests.test_render_helper_marks_facts_as_non_dialogue` | 渲染明确声明非对话、非 Echo 说过的话 |
| `InternalContextRenderingTests.test_render_helper_skips_external_source_producers` | 渲染层跳过 `bili_worker` 外部来源留痕，外部候选标题不出现在输出 |
| `BuildContextInternalChannelTests.test_context_builder_puts_internal_notes_in_system_channel_not_history` | 装配后受信 internal 只出现在 system 事实块、不在 history 消息列表；外部来源 internal 不进入任何上下文消息；可见历史正常 |
| `BuildContextInternalChannelTests.test_context_builder_skips_internal_notes_when_memory_disabled` | 记忆关闭/未知说话者时不注入内部事实 |
| `InternalHistoryPostgresTests.test_internal_notes_are_isolated_from_history_and_preserved_in_database` | 隔离 PostgreSQL：写入 main/wechat/internal 后，`get_history` 无 internal（含 limit=2 与无 conversation_id 分支）；独立通道可取；DB internal 行仍存在且 active；其它读取者仍可读 |
| `InternalHistoryPostgresTests.test_summary_candidates_and_existing_summary_exclude_internal_sources` | 隔离 PostgreSQL：摘要候选（`exclude_internal=True`）、旧摘要来源校验、摘要模型提示与落库摘要均排除 internal；internal 原始行保留；`filter_owned_message_ids` 排除 internal |
| `InternalHistoryPostgresTests.test_reply_context_sanitizes_polluted_stored_summary_without_advancing_cursor` | 隔离 PostgreSQL（v3）：摘要更新不触发时，已落库旧摘要中的 internal 事实在 `build_chat_context` 的 chat/proactive 回复上下文中被清洗，可见事实保留，库中旧摘要/游标/internal 原始行不变 |

测试使用隔离 PostgreSQL 的既有模式：仅当设置 `ECHO_A1_TEST_DATABASE_URL` 且库名以 `echo_a1_test`/`a1_test` 开头时运行，每个用例建临时库后 `DROP DATABASE ... WITH (FORCE)`；未设置环境变量时用例 skip（不掩盖为通过）。

## 5. 测试结果

- v2 定向（带 `ECHO_A1_TEST_DATABASE_URL=postgresql://echo:a1_test_password@127.0.0.1:55433/echo_a1_test`）：`test_internal_history_isolation.py`、`test_conversation_summary.py`、`test_summary_sources.py` → **35 passed in 11.57s**。
- v3 定向（同一环境，上述 3 文件）→ **36 passed in 6.30s**。
- v3 相关回归（同一环境，上述 9 文件）→ **182 passed in 51.57s**，0 failed。
- v2 相关回归（同一环境，`test_internal_history_isolation.py`、`test_conversation_summary.py`、`test_summary_sources.py`、`test_chat_feature.py`、`test_async_chat_feature.py`、`test_proactive_chat_feature.py`、`test_a1_chat_fencing.py`、`test_postgres_schema.py`、`test_cross_channel_history.py`，9 文件）→ **181 passed in 90.82s**，0 failed。
- 架构检查：`python -B scripts/check_architecture.py`（仓库根目录）→ **Architecture check passed**。
- v3 全量后端测试（带 `ECHO_A1_TEST_DATABASE_URL`，隔离 PostgreSQL `echo-a1-pg`）：**923 passed, 43 skipped, 27 warnings in 223.17s**，0 failed（35 项 A4 DB 环境变量 `ECHO_A4_TEST_DATABASE_URL` 未设置 skip + 8 项 speaker_lab 实验室库 skip，与基线一致）。
- v2 全量后端测试（带 `ECHO_A1_TEST_DATABASE_URL`，隔离 PostgreSQL `echo-a1-pg`）：**922 passed, 43 skipped, 27 warnings in 388.99s**，0 failed（35 项 A4 DB 环境变量 `ECHO_A4_TEST_DATABASE_URL` 未设置 skip + 8 项 speaker_lab 实验室库 skip，与基线一致）。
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

- A6 实现：**v3 修复完成（A6-01 读取时清洗），本地定向 36 passed、相关回归 182 passed、全量 923 passed / 43 skipped（见 §5）；等待 Codex 复验，不自行标 PASS**。
- A12：**方案完成、部分实测（AppContainer 文件隔离可行性 PASS 基础项；其余 NOT VERIFIED）；待用户确认 ADR-038，未实施**。
- A13：**方案完成；待用户确认 ADR-031，未实施**。
- 提交：A6 独立 Git 提交（见实施记录/最终回复）；未 Push。
