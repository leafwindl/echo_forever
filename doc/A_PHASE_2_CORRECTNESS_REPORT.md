# Echo A-2 正确性阶段实施报告（A5 / A7 / A8）

日期：2026-12-19
分支：`feat/echo-a6-a12-a13-hardening`
基线：A-1 已通过审查；A5/A7/A8 提交见下表。
状态：**初审 A8 PASS、A5/A7 BLOCKED；2026-12-19 已修复三个 P1，等待 Codex 定点复验；尚未 Push，不宣称已通过验收或已正式取得阶段 B 准入资格。**

## 一、范围与提交关系

本轮只完成 A-2 的 A5、A7、A8；不修改已通过的安全专项，不替换既有队列、授权或审批机制，不新增数据库迁移。

| 任务 | Commit SHA | 父提交 | 提交说明 |
| --- | --- | --- | --- |
| A5 用户偏好全路径生效 | `0cfb11a9f29fa3abbb47accc4f3a5dea68327d7f` | `339fa82`（A12 既有提交） | `feat(proactive): enforce user contact preferences across all paths` |
| A8 渠道信号结构化与能力声明 | `300d8b54558969ac505f8b5fac40d66dfd32fa7b` | `0cfb11a9f29fa3abbb47accc4f3a5dea68327d7f` | `feat(chat): declare channel capabilities and soften history labels` |
| A7 微信入站图片持久化与历史回查 | `d1762bfc0a89843d007965edef980fae054c3e29` | `300d8b54558969ac505f8b5fac40d66dfd32fa7b` | `feat(wechat): persist validated inbound images and history summaries` |

工作区中用户原有的三份文档修改、`.archify/`、ADR-038 验证报告、历史 `doc/CODEX_*.md`、页面脚本等未纳入提交；A-2 文档提交只包含本报告与相关状态/索引/遗留清单更新。

## 二、A5 用户偏好全路径生效

### 原始验收要求

- 所有自发路径（含 `presence` goal）统一过偏好判断，`allow_spontaneous_chat`、`enabled`、暂停、未回复与静默时段在同一处判定。
- 测试矩阵覆盖 `presence` 开/关 × 用户偏好开/关 × `schedule` / `spontaneous` / `goal` 组合；无数据库迁移。

### 实现

- 新增纯领域策略 `Echo-backend/features/proactive_chat/domain/contact_policy.py`：`ContactKind`（`schedule`、`spontaneous`、`presence_goal`）、`ContactDecision`、`decide_contact()`、`is_quiet()`、`quiet_end_after()`。
- 总开关、`allow_spontaneous_chat`、`allow_echo_scheduling`、暂停、连续未回复与静默时段统一由 `decide_contact()` 判定；`schedule` 的显式用户提醒与 Echo 自主日程分别处理，不再把显式用户提醒误当自发消息。
- `proactive_chat/application/worker.py` 的自发/日程/presence goal 路径、`presence/infrastructure/adapters.py` 与 `presence/application/presence_service.py` 均接入同一策略；`public.py` 导出 presence goal 判定入口。

### 验收证据

- `Echo-backend/tests/test_a5_contact_preferences.py`：总开关阻断所有自发类型、仅关闭自发消息、仅关闭 Echo 排程、暂停/连续未回复、静默时段与显式用户提醒例外。
- 集成组合运行 `104 passed, 3 skipped`（含 A5/A7/A8 与历史/微信相关测试；3 个跳过项均为未设置 `ECHO_A1_TEST_DATABASE_URL` 的数据库集成测试）。
- 结论：**IMPLEMENTED / TESTED（内存仓储与纯策略单测）**；无真实 PostgreSQL 变更，无需生产迁移。

## 三、A8 渠道信号结构化注入与渠道能力声明

### 原始验收要求

- 模型明确知道当前渠道及能力，不再模仿历史中的 `[微信端]` 等标签。
- 历史标签只用于溯源或改为非 `[` 前缀；含渠道标签历史不会导致 `prepare` 因协议检查整轮失败；模型输出不再以 `[微信端]` 开头。

### 实现

- 新增 `Echo-backend/features/chat/domain/channels.py`：服务端声明 APP 聊天、微信桥接、设备语音通话及未知渠道的 `ChannelCapability`（传输方式、回复/入站媒体、语音输出、贴纸上限、指导语），由 `resolve_channel_capability()` 与 `render_channel_capability_context()` 生成 system 块；未知渠道按保守纯文本处理。
- `context_builder.py` 在主对话与写入型上下文中加入“当前渠道与能力事实”system 块，并把解析后的渠道传入消息元数据；不再从历史标签猜当前渠道。
- `postgres_repositories.py` 的历史渲染从 `[{label}] ...` 改为 `来自{label}：...`，保留来源信息但不以 `[` 开头。
- `agent/domain/delivery.py` 与 `generate_reply.py` 新增 `strip_echoed_history_labels()`：清理模型复读的历史来源标签；同时保留协议结构防护（JSON 数组、代码块、结构标记、交付协议字段仍拒绝）。

### 验收证据

- `Echo-backend/tests/test_channel_context_a8.py` 6 个测试：已知渠道能力差异、未知渠道保守纯文本、上下文 system 块、输出去除复读标签、`prepare` 接受历史渠道标签与自然方括号、仍拒绝 JSON 数组/结构标记。
- `test_history_source_labels.py`、`test_cross_channel_history.py`、`test_internal_history_isolation.py`、`test_summary_sources.py` 随相关回归通过（组合套件 `104 passed, 3 skipped`）。
- 结论：**结构化注入、历史兼容与确定性输出清理已 IMPLEMENTED / TESTED**；路线图中“模型输出不再以 `[微信端]` 开头（采样评测）”没有调用真实模型做采样，**真实模型采样 = NOT VERIFIED**，已列入遗留清单。

## 四、A7 微信入站图片持久化与历史回查

### 原始验收要求

- 微信图片不再“当轮感知、过后即忘”：写 `chat_message_attachments`；MIME 不硬编码；大小/张数上限；历史渲染“收到一张图片”；下一轮可见媒体摘要并可回查；超限被拒且错误明确。
- 可能补 `(message_id, position)` 唯一约束；本轮未新增数据库迁移。

### 实现

- 新增领域校验 `Echo-backend/features/chat/domain/inbound_images.py`：
  - 上限：最多 4 张、单张 5 MiB；超数量/超大小分别返回 `too_many_images`、`image_too_large`。
  - `sniff_image_mime()` 按魔数识别 PNG/JPEG/GIF/WebP；声明 MIME 与真实类型不一致拒绝；支持 raw base64 与 `data:image/...;base64,`，输出规范 data URL。
  - `InboundImage.attachment_metadata()` 记录 `url`、`mime_type`、`size_bytes`、`sha256`；`render_image_history_note()` 生成“收到一张图片（MIME，大小 字节）”摘要。
- HTTP 入口 `features/desktop/interface/router.py` 的 `/wechat/events` 在入队/后台投递前校验图片：非列表返回 400，超限返回 413，其他编码/类型/MIME 错误返回 400，且不创建后台任务；校验通过后把规范 data URL 交给原链路。
- 持久化与历史：
  - `generate_reply.py` 的 `prepare` 在产生提醒/模型/仓储副作用前规范化 `user_images`；`execute` 把规范化图片追加为 `ContentPart(type="image", url=data_url)`，随助手调用链写入既有 `chat_message_attachments`，并传给模型上下文。
  - `context_builder.py` 保留已规范化 `data:image/...` 的原 MIME，不再把所有图片硬编码成 PNG；旧 raw base64 仍兼容。
  - `postgres_repositories.py` 写入完整附件 metadata；`_append_history_facts()` 为图片追加 `[图片] 收到一张图片（MIME，大小 字节）`，摘要不包含 base64；`_history_content_parts(include_images=True)` 可回查结构化 `image` part（`get_message_by_id()` 复用该 helper 的 `include_images=True` 路径）。

### 验收证据

- 新增 `Echo-backend/tests/test_a7_wechat_images.py` 13 个测试：上述格式/MIME/大小/数量错误；附件 metadata 写入；历史摘要不含 base64；历史标签格式；`_history_content_parts` 结构化回查（含 `include_images=False` 不返回图片）；`GenerateChatReply.execute` 持久化与上下文提供者收到规范 data URL；非法图片在任何写入前拒绝；既有 image part 不重复；router 400 永不入队、合法图片传递规范 data URL。
- 定向与相关渠道/历史回归：先 `93 passed, 3 skipped`；统一集成组合 `104 passed, 3 skipped`。
- 结论：**后端落库、校验、历史摘要与回查引用已 IMPLEMENTED / TESTED（内存/替身仓储）**；客户端图片展示与真机验收未在本轮执行（客户端改动需求归入遗留清单）。历史数据查询/DB 写入测试因未配置数据库 URL 跳过，真实 PostgreSQL 链路 = NOT VERIFIED。

## 五、测试与环境记录

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| A-2 集成组合 | `python -B -m pytest Echo-backend/tests/test_a5_contact_preferences.py Echo-backend/tests/test_a7_wechat_images.py Echo-backend/tests/test_channel_context_a8.py Echo-backend/tests/test_history_source_labels.py Echo-backend/tests/test_cross_channel_history.py Echo-backend/tests/test_internal_history_isolation.py Echo-backend/tests/test_summary_sources.py Echo-backend/tests/test_wechat_delivery.py -q -rs` | **104 passed, 3 skipped**（跳过均为 `ECHO_A1_TEST_DATABASE_URL` 未设置） |
| 全量后端 | `python -B -m pytest Echo-backend/tests -q -rs` | **927 passed, 4 failed, 153 skipped, 41 warnings in 31.79s** |
| 架构检查 | `python -B scripts/check_architecture.py` | **Architecture check passed** |
| 空白/补丁检查 | `git diff --check` | 通过（无空白错误） |

### 全量运行中的 4 个失败（不是 A-2 改动路径）

失败均为真实 Windows AppContainer 集成测试：

- `Echo-backend/tests/test_host_isolation.py::AppContainerFileWorkerIntegrationTests::test_broker_reads_file_through_real_appcontainer`
- `Echo-backend/tests/test_host_isolation.py::AppContainerFileWorkerIntegrationTests::test_direct_worker_script_refuses_non_appcontainer_token`
- `Echo-backend/tests/test_host_isolation.py::AppContainerFileWorkerIntegrationTests::test_forged_envelope_is_rejected_by_worker`
- `Echo-backend/tests/test_host_isolation.py::AppContainerCommandIntegrationTests::test_broker_runs_allowlisted_program_inside_real_appcontainer`

现象：`CreateProcessW(AppContainer) failed: 5`，另有 raw worker 因无法读取临时路径返回访问拒绝。单独复跑 `test_host_isolation.py` 为 `3 failed, 12 passed`；探测 `CreateAppContainerProfile` 返回 `0x80070005`（Access denied），说明当前执行环境不允许注册新的 AppContainer 配置。A-2 提交未修改 `features/host_isolation/` 或这些测试；该失败按**环境限制，未证实为代码回归**记录，本轮不声称其通过，也不修改安全专项代码来掩盖失败。

全量跳过的 153 项：110 × `ECHO_A1_TEST_DATABASE_URL` 未设置、32 × `ECHO_A4_TEST_DATABASE_URL` 未设置、1 × `ECHO_A4_TEST_DATABASE_URL` hanging tool、2 × `ECHO_A4_TEST_DATABASE_URL` concurrency、8 × `test_speaker_lab.py` isolated lab DB only。

## 六、阶段 B 准入与未完成项

- **A-1**：A2/A3 已通过 Codex 独立审查并 Push（`c57c0f5` 等，见既有报告与路线图）。
- **A-2**：A5、A7、A8 三项代码、测试与文档已完成并分为三个独立 Commit；**待 Codex 批次独立审查**。按路线图，进入阶段 B 只需 A-1 + A-2 完成、不要求 S1/S2/A9；因此 **A-2 审查 PASS 后即具备阶段 B 正式准入资格**。当前不提前宣称 PASS，也不开始阶段 B 实现。
- **安全性 S3/S4**：仍按既有状态阻断阶段 C；本报告不改变 ADR/路线图的安全门槛结论，不覆盖 A12/A13 已通过项。
- 无 A-2 范围内 Blocker；未完成/非阻断项见 `FOLLOW_UP_BACKLOG.md`（A5/A7/A8 对应条目）及下文：
  1. 真实模型采样评测（A8 输出不以渠道标签开头）未运行；
  2. A7 客户端图片展示/回查真机验收未执行；
  3. A7 媒体二进制当前以 data URL 保存在附件 metadata，后续评估独立媒体存储/大小预算；
  4. A7 未新增 `(message_id, position)` 唯一约束迁移；
  5. 4 个真实 AppContainer 测试受当前 Windows 环境限制未通过，需在可创建 AppContainer 配置的机器补证。

## 七、交付状态

- 本地分支：`feat/echo-a6-a12-a13-hardening`
- 提交链：`339fa82` → `0cfb11a`（A5）→ `300d8b5`（A8）→ `d1762bf`（A7）
- 文档收尾提交：`b48a8e0`（A-2 实施报告、验证与阶段 B 准入说明）。
- 未 Push、未合并 `main`、未部署生产数据库迁移；初审后已按下方第八节修复并等待 Codex 定点复验。

## 八、正确性审查 P1 修复（2026-12-19，基于 `ad58d05`/`b48a8e0`）

独立审查报告 `CODEX_REVIEW_A_PHASE_2_CORRECTNESS.md` 的结论为 A8 PASS、A5/A7 BLOCKED、A-2 与阶段 B BLOCKED；本轮只关闭三个 P1，不修改已通过的 A8、A-1、A6、A12/A13。

### P1-A5-01：偏好关闭后的投递边界与 Echo 自建日程语义

- `Echo-backend/features/proactive_chat/domain/contact_policy.py`：`schedule` 按 `origin` 区分，Echo 自建日程受 `allow_spontaneous_chat` 约束；用户显式提醒仍只受总开关、Echo 排程开关、暂停/未回复/静默等既有规则约束。
- `Echo-backend/features/proactive_chat/application/worker.py`：生成完成、产生持久化或外发副作用前重新读取最新用户偏好/暂停/静默状态，并重查任务仍归属当前用户与轮次；普通主动消息、提醒、Echo 自建日程、Presence Goal 均按最新状态重判，生成过程中关闭主动消息后不再落库或外发；保留既有显式提醒例外与 Fencing。
- 测试 `Echo-backend/tests/test_a5_contact_preferences.py` 新增“生成期间切换偏好”和自建日程开关用例。

### P1-A7-01：微信 202 前同步落库与渠道事件幂等

- `Echo-backend/features/desktop/application/wechat_events.py` 新增 `persist_wechat_inbound_message`，在微信路由返回 202 前同步保存用户消息和图片附件；落库失败返回 503 且不创建后台任务。
- `Echo-backend/features/chat/infrastructure/postgres_repositories.py` 新增 `add_inbound_message` 与 `append_assistant_turn`，并由 `chat/domain/repositories.py`、`chat/infrastructure/adapters.py`、`chat/public.py` 透出 `record_inbound_message`；复用 `(user_id, client_message_id)` 既有唯一索引与 `_wechat_client_message_id(chat, local_id, content, source_created_at)` 作为渠道事件幂等键。相同事件重试只回查已有记录并返回 `created=False`，不重复写入或派发后台生成；同键不同内容拒绝。
- `Echo-backend/features/chat/application/generate_reply.py` 支持 `existing_user_message_id`：历史读取截止到该用户消息之前，生成完成只追加 assistant 轮，不重复写已持久化的用户消息和附件；旧文本生成路径保持兼容。

### P1-A7-02：当前客户端/业务入口可回查原图

- `Echo-backend/features/chat/infrastructure/postgres_repositories.py` 新增 `get_chat_message_detail_for_channel`（按用户、稳定消息 ID、`main_chat`、`active`、指定渠道回查，APP 兼容历史 NULL 渠道）并保留 `get_message_by_id` 兼容。
- `Echo-backend/features/chat/domain/repositories.py`、`chat/infrastructure/adapters.py`、`chat/public.py` 透出详情查询；`Echo-backend/features/chat/interface/router.py` 新增 `GET /chat/messages/{message_id}?channel=app_chat`，鉴权使用现有 `get_current_user`，非法渠道 400、不存在/越权/非可见消息 404；`chat/interface/schemas.py` 新增 `ChatDetailContentPart` 的 `image` part。原列表接口继续只返回摘要，不改变历史默认契约。
- 测试 `Echo-backend/tests/test_a7_wechat_images.py` 覆盖：202 前落库、持久化失败 503、事件重试不重复派发、既有 user id 只追加 assistant、详情接口按用户/渠道返回图片且保留摘要过滤。

### 验证与未验证范围

| 检查 | 命令 | 结果 |
| --- | --- | --- |
| 定向安全与图片/偏好测试 | `python -B -m pytest Echo-backend/tests/test_a5_contact_preferences.py Echo-backend/tests/test_a7_wechat_images.py Echo-backend/tests/test_chat_postgres_repository.py -q -rs` | **42 passed** |
| 受影响 Agent/Chat/Proactive 回归（10 文件） | `python -B -m pytest Echo-backend/tests/test_a5_contact_preferences.py Echo-backend/tests/test_a7_wechat_images.py Echo-backend/tests/test_chat_postgres_repository.py Echo-backend/tests/test_channel_context_a8.py Echo-backend/tests/test_history_source_labels.py Echo-backend/tests/test_cross_channel_history.py Echo-backend/tests/test_internal_history_isolation.py Echo-backend/tests/test_summary_sources.py Echo-backend/tests/test_wechat_delivery.py Echo-backend/tests/test_agent_feature.py -q -rs` | **203 passed, 3 skipped, 14 subtests passed in 3.63s**（3 skip 为 `ECHO_A1_TEST_DATABASE_URL not set`） |
| 全量后端 | `python -B -m pytest Echo-backend/tests -q -rs` | **944 passed, 153 skipped, 0 failed, 2 warnings, 238 subtests passed in 19.83s** |
| 架构检查 | `python -B scripts/check_architecture.py` | **Architecture check passed** |
| Diff 检查 | `git diff --check` | 通过（仅 LF/CRLF 提示） |

- 首轮全量运行曾出现 4 个本机真实 AppContainer 集成环境失败（`test_host_isolation.py` 3 个文件 Worker 用例、`test_host_isolation_ops.py` 1 个命令用例；`CreateProcessW(AppContainer) failed: 5` 或 raw worker 访问临时路径被拒），未跳过或弱化；最终全量复跑这 4 项通过，结果为 **944 passed, 0 failed, 153 skipped**。153 skip 包含未配置数据库 URL（`ECHO_A1_TEST_DATABASE_URL` 110、`ECHO_A4_TEST_DATABASE_URL` 35、其他 1）及 `test_speaker_lab.py` 8 项（仅隔离实验库）。
- 真实 PostgreSQL 隔离写入/回查测试因未配置数据库 URL 跳过（`ECHO_A1_TEST_DATABASE_URL` 等），本轮只证到内存/替身仓储和架构/接口单测；真实微信桥设备/客户端真机原图展示仍为 **NOT VERIFIED**，保留在 Follow-up。
- 结论：**三个 P1 已 IMPLEMENTED / TESTED（本地定向、受影响回归、最终全量 0 failed）；A-2 与阶段 B 仍等待 Codex 定点复验，S3/S4 与阶段 C 状态不变，不 Push。**
