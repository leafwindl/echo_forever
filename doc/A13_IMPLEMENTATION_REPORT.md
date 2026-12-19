# A13 不可信内容处理实施报告（2026-12-16）

## 结论

- 提交：`fa5bb45 feat(A13): add untrusted content provenance and high-risk effect gate`（分支 `feat/echo-a6-a12-a13-hardening`，未 Push，待 Codex 审查）。
- 状态：**PARTIAL — 主流程已实现并通过定向测试，未达到 S4 全部验收；不得标 PASS。**
- 范围：仅修改 A13 相关后端文件及新增测试；未触碰 A1/A4 代码、未建迁移。

## 已实现（IMPLEMENTED / TESTED）

1. **信任模型**（`Echo-backend/features/agent/domain/trust.py`）
   - `ContentTrust.TRUSTED/UNTRUSTED`、`UntrustedSource(source_type, source_ref, tool_call_id)`、`EffectClass.OBSERVE/SELF_STATE/HIGH_RISK`。
   - 未注册/未分类工具由 `resolve_effect_class` 默认归为 `HIGH_RISK`。
   - `effect_digest` 绑定 user_id、conversation_id、run_id、effect_type、target、parameters。
2. **结构化标记与传递**
   - `AgentToolResult.trust` 默认 `UNTRUSTED`、`untrusted_sources` 元组；`ToolDefinition.effect_class` 默认按名称分类。
   - `ModelToolLoop._tool_result_message` 输出 `trust` 与 `untrusted_sources` JSON 字段（不再只有 status/result/error_code）。
   - `ModelToolLoop.run` 维护本轮不可信来源集合（初始来源 + 本轮非 TRUSTED 工具结果）；`AgentTurn`、`OrchestrateChatWithAgent.execute`、`AgentToolExecutionContext` 均透传。
   - `ChatContext.untrusted_sources`：外部渠道入站消息（`channel != app_chat`）、历史中的非 app 渠道/外部生产者消息、非空旧摘要均产生标记；外部来源字段移入可信 system 前一并不信任。
3. **程序化门禁**（`Echo-backend/features/agent/application/authorization.py`）
   - `ToolTrustGate.evaluate`：本轮存在 untrusted 来源且工具为 HIGH_RISK 时，缺授权直接返回 `FAILED + untrusted_high_risk_requires_confirmation`，handler 不会被调用（零副作用），并记录审计 warning；观察/自身状态类不误伤。
   - `UserAuthorizationService`：授权绑定 user_id/conversation_id/run_id/effect_type/target/parameters digest，TTL（默认 120s）、单次消费（Lock 原子）、并发仅一次成功；参数变化、跨用户/会话/Run、过期、撤销、重放均拒绝。
   - 授权仅存于 Broker 进程内单例，进程重启即 fail-closed；无 UI 确认入口时授权服务不会被外部伪造。
4. **应用层快路径**
   - `GenerateChatReply.prepare` 确定性提醒快路径：存在不可信来源时不调用 `create_schedule`，返回固定错误码；正常可信提醒保持原行为。
5. **测试**（`Echo-backend/tests/test_untrusted_tool_content.py`，10 例）
   - 覆盖：不可信来源下高危调用被拒且 handler 零调用；观察工具可用且结果标 untrusted；未知工具默认高危；授权参数/主体/Run 篡改拒绝；过期与撤销拒绝；8 线程并发消费仅一次成功；工具结果信任信封；工具面不扩张。
   - 命令与结果：`python -B -m pytest Echo-backend/tests/test_untrusted_tool_content.py -q` → **10 passed**。
   - 回归：`python -B -m pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_chat_feature.py Echo-backend/tests/test_internal_history_isolation.py -q` → **1 failed, 136 passed, 3 skipped**；唯一失败 `test_call_cancel_is_only_exposed_after_listing_owned_schedules` 报 `RuntimeError: DATABASE_URL is required`（未加载 DB 环境，与本次改动无关，待隔离环境复核）。
   - 架构：`python -B scripts/check_architecture.py` → `Architecture check passed`。

## 未实现 / NOT VERIFIED（阻断 S4 完整验收）

- 无真实用户可信确认 UI/通道；当前仅提供后端授权服务接口，生产入口尚未接出授权流程（只能阻止，不能完成用户授权后的正常放行）。
- 来源覆盖不完整：附件/OCR/语音转写/视频字幕/长期记忆/网页细粒度来源未逐一接入；`conversation_summary` 一律标 untrusted 而非来源级追踪；模型上下文信封未全量标注。
- `EffectPolicy` 尚未统一抽取为跨应用层策略，除提醒快路径外其它应用层副作用（如主动聊天注册、其它工具外的写操作）未逐点审计。
- 未做 §3 全链路实测：微信转发文档注入→外发阻断、用户直接指令正常执行、跨轮记忆污染、真实模型行为回归未验证。
- 无实际 S4 逐项矩阵证据的条目一律 **NOT VERIFIED**，不能以本报告替代任务书验收。

## 仍需修复的关键风险（P0/P1）

- P0：用户可信确认入口缺失，导致合法高危操作无法放行；需在实施报告中列为未完成主流程。
- P1：上下文与工具来源未覆盖全部入口，存在未标记外部内容绕过门禁的可能。
- P1：grant 仅在进程内且 issue 接口未接真实认证连接（依赖调用方传入已认证 Principal），需接入实际认证/会话层。

## 复审 P1 修复记录（Codex BLOCK 后）

- **A13-01 队列渠道透传**：`Echo-backend/features/chat/application/process_turns.py::ProcessPendingChatTurns.run_once` 现将 `turn.channel` 作为 `message_channel` 传入 `GenerateChatReply.prepare`，微信等非 app_chat 排队消息不再因渠道丢失被当作可信。`Echo-backend/tests/test_async_chat_feature.py` 增加 `test_turn_channel_reaches_prepare_for_queued_wechat` 断言。
- **A13-02 历史结构化来源保留**：`Echo-backend/features/chat/infrastructure/postgres_repositories.py::_render_timestamped_history` 保留 `conversation_channel`、`producer`、`has_attachments`；`Echo-backend/features/chat/infrastructure/context_builder.py` 的 `_history_untrusted_sources` 将非 `app_chat` 渠道、未知 producer、附件渲染为 `history_message`/`history_attachment` 不可信来源，缺失来源同样 fail-closed 为 untrusted；app_chat + inbound/agent 且无附件保持可信。`Echo-backend/tests/test_review_fixes.py` 覆盖。
- **A13-03 可信日程列表与取消回归**：`Echo-backend/features/agent/infrastructure/tools/schedule_tools.py` 的 `list_chat_schedules` 结果显式标记为服务端可信事实（`trust=ContentTrust.TRUSTED`），不污染本轮不可信集合；取消日程仍受“存在不可信来源时需绑定具体操作的确认”门禁约束。
- **旧回归结论更正**：原报告将 `test_call_cancel_is_only_exposed_after_listing_owned_schedules` 的 `RuntimeError: DATABASE_URL is required` 归因为环境问题；实际是 `list_chat_schedules` 被默认标 untrusted 引发的代码回归，已修复。修复后定向回归 `Echo-backend/tests/test_review_fixes.py`、`test_async_chat_feature.py`、`test_agent_feature.py`、`test_untrusted_tool_content.py`、`test_context_builder.py` 共 **155 passed in 5.48s**（追加 HTTP 入口 2 例后 `test_review_fixes.py` 7 passed），`test_desktop_feature.py` + `test_wechat_delivery.py` **29 passed in 1.96s**，`scripts/check_architecture.py` 通过；全量 `python -B -m pytest Echo-backend/tests -q`：**841 passed, 3 failed, 153 skipped**，3 个失败均为真实 AppContainer 集成用例（`CreateProcessW(AppContainer) failed: 5`）。
- 仍未完成：真实用户可信确认 UI、完整来源入口覆盖、跨进程/多进程授权存储；S4 仍不可宣称通过。

## 第二轮复审 P1 修复记录（2026-12-17，基于 `8c3cd9f`）

- **A13-03 日程列表只信任服务端结构化字段，自由文本单独标不可信**：
  - `Echo-backend/features/agent/infrastructure/tools/schedule_tools.py` 的 `list_chat_schedules` 结果把服务端生成的 `schedule_id/status/next_run_at/timezone` 放入 `schedules`（可信事实），把用户可写的 `user_visible_label`/`intent` 移到 `untrusted_schedule_text`，并为含自由文本的条目生成 `UntrustedSource(source_type="schedule_user_text", source_ref=schedule_id)`。
  - `Echo-backend/features/agent/application/model_loop.py` 只要工具结果带有 `untrusted_sources` 就并入本轮来源集合（即使结果整体 `trust=TRUSTED`）；`_tool_result_message` 在 `trust=TRUSTED` 且存在来源时输出 `trust="mixed"` 信封，模型可见不可信来源标注，不能把自由文本当可信事实。
  - `Echo-backend/features/agent/domain/trust.py` 将 `cancel_chat_schedule` 归为 `SELF_STATE`（用户取消自己的提醒，绑定到具体 `schedule_id`，不是外发/命令/文件/设备高危操作），保留合法语音“列出后取消”回归；创建提醒等高风险操作在存在不可信来源时仍需绑定具体操作的确认，门禁不放松。
  - `Echo-backend/tests/test_review_fixes.py` 新增混合信封测试：断言结构字段与自由文本分离、自由文本来源进入 `untrusted_sources`、信封 `trust="mixed"`，并保留语音取消回归测试（`test_agent_feature.py`）。
- **验证（2026-12-17）**：定向 `pytest Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_untrusted_tool_content.py Echo-backend/tests/test_host_isolation.py -k "not AppContainerFileWorkerIntegrationTests"` → **113 passed, 4 deselected**；`python -B scripts/check_architecture.py` → **Architecture check passed**；全量 `pytest Echo-backend/tests -q` → **847 passed, 3 failed, 153 skipped**，3 个失败为真实 AppContainer 集成用例的本机 `CreateProcessW(AppContainer) failed: 5`（环境阻断，未跳过/未弱化）。
- **仍未完成**：真实用户可信确认 UI/通道、附件/OCR/语音/视频/长期记忆等全量来源覆盖、跨进程授权存储；S4 仍不通过，不得宣称 PASS。

## 第三轮复审 P1 修复记录（2026-12-17，基于 `e89d789`）

- **A13-03 取消日程恢复高风险门禁与可信显式取消通道**：
  - `Echo-backend/features/agent/domain/trust.py` 将 `cancel_chat_schedule` 移出 `_SELF_STATE_TOOLS`，恢复为 `HIGH_RISK`；新增 `message_requests_schedule_cancellation` 与 `explicitly_cancelled_schedule_ids`：仅从可信用户消息与服务端 `schedules` 列表计算允许取消的日程 ID，支持匹配日程 ID 或唯一 label，出现否定词（不要/别/无需/暂停/不取消）、泛化指代（所有/全部/这些）、歧义或无匹配时返回空集合（fail-closed）。
  - `Echo-backend/features/agent/application/authorization.py` 的 `ToolTrustGate.evaluate` 在本轮存在不可信来源时，取消请求仅放行满足下列条件之一：服务端计算出的 `trusted_cancel_schedule_ids` 包含目标；或已有绑定目标/参数摘要、未消费且未过期的可信用户一次性授权。否则固定错误码 `untrusted_high_risk_requires_confirmation` 拒绝，handler 不执行、零副作用并审计。
  - 可信取消 ID 只能由 `GenerateChatReply.prepare` 在非外部渠道、非 proactive 且无初始不可信来源时计算并通过 `AgentTurn → LoopModel.run → ToolExecutionContext` 透传；模型参数或工具结果不能写入该白名单。`tests/test_agent_feature.py` 合法语音取消回归改用可信通道传入 `trusted_cancel_schedule_ids`；`tests/test_review_fixes.py` 新增 3 例：不可信来源在场无授权取消被拒且 repo 零删除、错误/不匹配 ID 被拒、匹配一次性授权放行且重放被拒。
- **验证**：定向 `pytest Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_agent_feature.py -k "review or cancel_is_only_exposed or A13CancelGate"` → **16 passed**；A13/A6 相关回归 `pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_agent_tool_surface.py Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_untrusted_tool_content.py Echo-backend/tests/test_host_isolation.py Echo-backend/tests/test_internal_history_isolation.py -q` → **141 passed, 3 skipped, 3 failed**（3 failed 均为本机 `AppContainerFileWorkerIntegrationTests` 的 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过/未弱化）；`python -B scripts/check_architecture.py` → **Architecture check passed**。
- **状态不变**：真实可信确认 UI/通道、附件/OCR/语音/视频/长期记忆等全量来源覆盖、跨进程授权存储仍未实现；S4 仍未通过。

## 第四轮复审 P1 修复记录（2026-12-17，基于 `92bf004`）

- **A13-03 严格取消意图解析**：`Echo-backend/features/agent/domain/trust.py::message_requests_schedule_cancellation` 不再用裸子串判断“取消”。只接受完整的肯定单目标指令：动作在前带目标（如“取消我明天的提醒”“取消 schedule_owned”）、礼貌前缀（请/帮我/麻烦）、把字句（“把明天的提醒取消掉”）、目标在前（“明天的提醒不用提醒我了”）；问句（如何/能不能/吗/问号）、否定（不想/不要/别/无需/不）、假设（如果/假如/万一）、多段夹杂（逗号/分号/换行）一律返回 `False`，只能走匹配的一次性授权。`explicitly_cancelled_schedule_ids` 继续在服务端按用户拥有且唯一匹配的 ID 或 label 计算白名单，歧义/无匹配返回空集合。
- **A13-03 已验证主人的设备语音可信指令**：`Echo-backend/features/chat/application/generate_reply.py::prepare` 新增 `instruction_trusted`：`app_chat` 无初始不可信来源，或 `message_channel == device_voice` 且服务端验证的 `speaker_role == "owner"`，才可按显式取消指令生成 `trusted_cancel_schedule_ids`；`proactive` 仍例外禁止。`device_voice` 的 `external_message` 与上下文不可信来源（OCR/历史/摘要等）仍完整保存在 `untrusted_sources` 并传入 Agent；白名单只包含该可信指令明确指向的唯一日程，模型/不可信内容不能写入。`ToolTrustGate` 对取消仍按 `HIGH_RISK` 门禁：目标在白名单内或存在匹配的一次性授权才放行；其他目标、未验证说话人或上下文不可信来源下越界目标仍返回 `untrusted_high_risk_requires_confirmation` 且零删除。
- **真实入口回归**：`Echo-backend/tests/test_review_fixes.py` 扩充取消解析正反例，并新增 `GenerateChatReply.prepare()` → 替身 orchestrator 捕获 kwargs → 实际 `ToolExecutor/ToolTrustGate` 的 3 例：`app_chat` 生成白名单并成功；`device_voice + owner` 保留 `external_message` 与上下文来源且按明确目标成功、越界目标被拒零删除；`known/None/unknown` 说话人与问句/否定句均无白名单、门禁拒绝零删除。
- **验证（2026-12-17）**：`pytest Echo-backend/tests/test_review_fixes.py -q` → **18 passed**；`pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_chat_feature.py Echo-backend/tests/test_review_fixes.py -q` → **143 passed**；全量 `pytest Echo-backend/tests -q` → **854 passed, 3 failed, 153 skipped**（3 个失败均为本机真实 AppContainer 集成 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过/未弱化）；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。S3/S4 仍未通过，真实确认 UI/通道、全量来源覆盖、A12 其余 Worker/IPC 等仍在 Follow-up。

## 第五轮复审 P1 修复记录（2026-12-17，基于 `665e6c5`）

- **A13-03 授权绑定提取目标**：`Echo-backend/features/agent/domain/trust.py` 的取消命令解析改为从明确定义的单目标句式中捕获 `target`（动作在前、把/将字句、目标在前“不用提醒”），再与当前账号 active/paused 日程的 `schedule_id` 或完整 `user_visible_label` 做大小写不敏感精确匹配；不再对整句做子串/边界搜索。支持前导“我/我的/这个/那个”等所有格的候选归一，同时保留原始候选；多个候选匹配到不同日程或同名重复均返回空集合。
- **非取消与多目标拒绝**：编辑/改名类目标（`标题/名字/名称`、`改成/改为/改成/…` 等改动动词）被 `_CANCEL_TARGET_PROSE_RE` 拒绝且 `message_requests_schedule_cancellation` 返回 `False`；多目标句（如“取消每周复盘和出门提醒”“把每周复盘和出门提醒取消”）提取出的完整目标不等于任何单一标签/ID，白名单为空。取消目标现在也能覆盖“取消每周复盘”等非“提醒”结尾的唯一名称日程。
- **回归测试**：`Echo-backend/tests/test_review_fixes.py` 新增直接解析反例（含仅有一个活动日程“每周复盘”的测试数据）及 `GenerateChatReply.prepare()` → `ToolExecutor/ToolTrustGate` 回归：`把每周复盘的标题改成取消`、`取消每周复盘和出门提醒` 均白名单为空、`untrusted_high_risk_requires_confirmation`、日程删除记录为空；保留主人语音 `取消我明天的提醒` 成功、上下文/外部不可信来源仍传递，以及新增 `取消每周复盘` 按名称精确匹配成功的正例。
- **验证（2026-12-17）**：`pytest Echo-backend/tests/test_review_fixes.py -q` → **20 passed**；相关回归 `test_review_fixes.py + test_agent_feature.py + test_chat_feature.py + test_untrusted_tool_content.py + test_internal_history_isolation.py` → **167 passed, 3 skipped**；全量 `pytest Echo-backend/tests -q` → **856 passed, 3 failed, 153 skipped**（3 个失败仍为本机真实 AppContainer 集成 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过/未弱化）；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。本机真实 AppContainer 集成未通过；S3/S4 仍未通过，真实确认 UI/通道、全量来源覆盖、A12 其余 Worker/IPC 等仍在 Follow-up。


## 第六轮收口：A13-03 取消授权只走一次性可信授权（2026-12-17，基于 `63f4abd`）

- **移除自然语言白名单路径**：删除 `Echo-backend/features/agent/domain/trust.py` 中由用户文本推导取消日程 ID 的解析器（`message_requests_schedule_cancellation` / `explicitly_cancelled_schedule_ids`），删除 `ToolExecutionContext.trusted_cancel_schedule_ids` 及 `AgentTurn → run_chat_agent → GenerateChatReply.prepare → ModelToolLoop → ToolExecutor` 全链参数与透传；`Echo-backend/features/agent/application/authorization.py` 不再按白名单放行取消。相关独占解析测试同步清理。
- **取消保持 HIGH_RISK 门禁**：`cancel_chat_schedule` 未列入 observation/self_state 分类，命中门禁时只允许使用绑定到当前 `user_id`、`conversation_id`、`run_id`、`tool:cancel_chat_schedule`、具体 `schedule_id` 与参数摘要、TTL 内且未消费的一次性授权；授权必须严格匹配，无授权、换目标、参数变化、过期或重放均在 handler 前返回 `untrusted_high_risk_requires_confirmation`（或授权错误）且零删除。日程归属校验仍由工具仓储负责。
- **语音取消行为变化**：保留 `device_voice` 主人身份校验；`GenerateChatReply.prepare` 仍将非 `app_chat` 渠道标记为 `external_message` 并透传上下文来源（如 `device_context`）。主人语音可以发起取消请求，但本轮不可信来源在场且没有匹配的一次性授权时一律返回 `untrusted_high_risk_requires_confirmation`、不删除任何日程。**当前生产代码仍没有真实可信确认 UI/通道接出 `issue_grant`，因此该语音取消场景暂不可完成取消；这是已知能力缺口，不是通过自然语言绕过授权的理由。** 无不可信来源的可信直接指令路径（如 `app_chat`）仍按原逻辑放行，仅保留日程归属校验。
- **集成回归**（`Echo-backend/tests/test_a13_cancel_authorization.py`）：用真实 `GenerateChatReply.prepare()` 构造来源并捕获参数，再调用真实 `ToolExecutor` / `ToolTrustGate` 与内存日程仓储，断言实际写入记录；测试中的授权入口为现有 `UserAuthorizationService.issue_grant`，摘要由 `ToolTrustGate.effect_for` + `effect_digest` 计算后绑定具体日程参数。覆盖四组：① 主人语音含不可信来源且无授权（含“取消到家”“到家了”等）被拒、删除记录为空；② 匹配的一次性授权只删除目标日程一次、另一条保留；③ 同一授权换目标先拒绝零删除，正确消费后重放再次拒绝且无额外删除；④ 可信 `app_chat` 直接指令无来源仍可取消。测试同时断言 `external_message` 与 `device_context` 继续传入 `untrusted_sources`。
- **验证（2026-12-17）**：
  - 定向：`python -B -m pytest Echo-backend/tests/test_a13_cancel_authorization.py Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_untrusted_tool_content.py -q` → **26 passed, 4 subtests passed**。
  - 受影响 Agent / Chat 回归：`test_agent_feature.py`、`test_agent_tool_surface.py`、`test_chat_feature.py`、`test_async_chat_feature.py`、`test_review_fixes.py`、`test_untrusted_tool_content.py`、`test_internal_history_isolation.py`、`test_context_builder.py` → **233 passed, 3 skipped, 159 subtests passed**。
  - 全量后端：`python -B -m pytest Echo-backend/tests -q` → **855 passed, 153 skipped, 215 subtests passed**（2 个弃用警告；本机真实 AppContainer 集成本轮通过，跳过均为既有 skip 条件）。
  - 架构：`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` → **通过**（仅 LF/CRLF 工作区警告）。
  - 旧 `test_agent_feature.py::AgentOrchestrationTests::test_call_cancel_is_only_exposed_after_listing_owned_schedules` 已更新为通过一次性授权服务签发匹配 grant，继续验证“列出 owned 日程后只暴露 cancel 工具”的正向路径，不再使用自然语言白名单。
- **结论边界**：本轮只关闭 A13-03 取消授权；S3/S4 完整验收与阶段 C 准入维持 FAIL/未通过。真实用户可信确认入口、全量来源覆盖、A12 Command/Desktop Worker 等仍按 Follow-up 处理。

## 第七轮：接通生产可信确认入口（2026-12-17，基于 `7a5b0ce`）

- **确认闭环**：新增 `Echo-backend/features/agent/application/confirmations.py`。命中 `HIGH_RISK` 门禁且存在不可信来源时，`ToolExecutor` 在 handler 前返回 `untrusted_high_risk_requires_confirmation` 并生成待确认请求（`data.confirmation_id`），服务端绑定当前 `user_id`、`conversation_id`、`conversation_mode`、`run_id`、工具、操作类型、规范化参数摘要、不可信来源及过期时间。
- **可信确认入口**：已认证 HTTP API `GET /chat/confirmations`、`POST /chat/confirmations/{id}/confirm`、`POST /chat/confirmations/{id}/reject`（`Depends(get_current_user)`）。确认时校验请求归属、pending 状态、未过期、参数摘要未变化，再调用现有 `UserAuthorizationService.issue_grant` 签发一次性授权，经原有 `ToolExecutor/ToolTrustGate` 校验并执行一次；执行结果写回确认记录。拒绝只改变状态；跨用户、参数变化、过期、已消费/重放、并发第二次确认均不执行 handler。模型/工具/外部消息不能签发授权。
- **行为边界**：确认服务当前为进程内存储（重启丢失、不跨进程），尚无 APP 页面/SSE 主动推送；客户端可通过上述 API 轮询/确认/拒绝。主人语音等带不可信来源的高风险取消在无匹配授权时仍返回确认错误；现在可由登录用户通过上述可信 API 列出并确认该请求后执行一次。此限制已进入 Follow-up。
- **验证（2026-12-17）**：新增 `Echo-backend/tests/test_trusted_confirmation.py` 6 例（待确认无副作用、跨用户拒绝、确认成功一次、重放拒绝、拒绝/过期/参数变化零执行、认证 HTTP 入口列表/确认/拒绝/跨用户/未认证），定向 `test_host_execution_closed.py + test_agent_tool_surface.py + test_trusted_confirmation.py + test_untrusted_tool_content.py + test_review_fixes.py` → **40 passed**；受影响 Chat/Agent/Desktop 回归 → **224 passed, 3 skipped**；全量 → **859 passed, 3 failed, 153 skipped**（3 failed 为本机 AppContainer 环境阻断）；架构检查通过，`git diff --check` 通过。
- **结论边界**：P0 后端可信确认闭环已可运行；A13 全入口来源覆盖、应用层 EffectPolicy、真实 APP UI/SSE、多进程确认存储等仍未全量验收，**S4 仍未通过，阶段 C 仍阻断**。

## 第八轮：A13 阶段验收 P1-01 / P1-02 / P1-04 修复（2026-12-18，基于 `39207b5`）

- **P1-01 提醒快路径可确认**：`GenerateChatReply.prepare` 对外部渠道的显式提醒不再提前返回确认错误，而是经 `request_confirmation_for_context` 生成服务端绑定的 `create_chat_schedule` 待确认项；用户可在可信 APP 确认 API 中看到该请求，确认后走同一 `ToolExecutor` 门禁、一次性授权与 handler；参数变化、跨用户、过期、拒绝与重放继续保持零执行。
- **P1-02 确认后执行语义**：`PendingConfirmation` 保存并恢复服务端捕获的 `trigger_message`；确认恢复的 `ToolExecutionContext` 由确认服务设置 `is_confirmation_resume=True`（模型/工具结果不能设置该字段）。`create_chat_schedule` 将可信确认恢复与显式用户请求同视为合法用户授权，仍校验账号归属、参数和账号自主调度开关等业务限制；关闭自主调度时经确认仍可创建一次。
- **P1-04 来源贯通**：`search_web`、`wechat_messages`、`wechat_sessions`、`phone_screen_ocr` 真实 handler 返回 `trust=UNTRUSTED` 与明确 `untrusted_sources`（`web_search`/`wechat_tool`/`phone_ocr` 及来源引用）；`ToolExecutor` 为工具来源补齐实际 `call_id`。新增 `Echo-backend/tests/test_a13_source_e2e.py`，通过真实 `OrchestrateChatWithAgent`、真实工具注册与 `ToolExecutor/ToolTrustGate/ConfirmationService` 验证网页、微信工具、手机 OCR 结果经模型转为 `wechat_send` 时被门禁拦截、产生待确认项，且 bridge 无任何发送调用。
- **测试**：定向 `test_review_fixes.py test_trusted_reminder_confirmation.py test_trusted_confirmation.py test_untrusted_tool_content.py test_a13_cancel_authorization.py test_a13_source_e2e.py test_agent_feature.py test_agent_tool_surface.py test_agent_run_state.py test_agent_schema.py test_context_builder.py test_context_notes.py test_wechat_delivery.py` → **183 passed, 137 subtests passed**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **867 passed, 153 skipped, 0 failed, 215 subtests passed**；`python -B scripts/check_architecture.py` 通过；`git diff --check` 通过。未做真实 APP 真机确认界面验收。
- **边界**：P1-04 仅补齐网页/微信工具/手机 OCR 三类生产装配的工具路径证据；真实微信入站会话历史、语音转写、视频字幕、长期记忆等领域来源仍待后续。A12 P1-03（Command/Desktop Worker、受控写入/删除、最小授权 IPC、实际 Windows 验证）仍未完成，S3/S4 未通过，阶段 C 仍阻断。

## 第九轮：真实 APP 确认入口（最小客户端）与收尾回归（2026-12-18，基于 `99f5cc7`）

- **客户端确认入口**：Flutter APP 新增 `app/lib/features/chat/presentation/confirmations_page.dart`，通过 `ChatApi` 复用后端已认证的 `GET /chat/confirmations`、`POST /chat/confirmations/{id}/confirm`、`POST /chat/confirmations/{id}/reject`。`confirmations_page.dart` 轮询待确认列表（5s），展示服务端保存的工具名、操作类型、具体参数/目标、状态、有效期和执行结果；仅 `pending` 状态提供「确认」「拒绝」按钮，所有授权与执行均由服务端校验，APP 不生成、不修改授权。路由 `/confirmations` 与聊天页入口「待确认操作」已接通。`app/lib/features/chat/data/dto/chat_dtos.dart`、`chat_api.dart` 增加对应 DTO 与客户端方法（路径 id URL 编码）。
- **前端验证**：新增 `app/test/features/chat/data/confirmations_api_test.dart` 2 例（列表及确认/拒绝路径编码）、`app/test/features/chat/presentation/confirmations_page_test.dart` 2 例（展示参数并确认一次展示已执行、拒绝不调用确认）。`flutter test test/features/chat` → **31 passed**；`flutter analyze lib/features/chat lib/core/routing test/features/chat/data/confirmations_api_test.dart test/features/chat/presentation/confirmations_page_test.dart` → **No issues found**。
- **后端回归（2026-12-18）**：定向 `test_a13_source_e2e.py test_a13_cancel_authorization.py test_trusted_confirmation.py test_trusted_reminder_confirmation.py test_host_isolation.py test_host_isolation_ops.py test_review_fixes.py -q -k "not AppContainer"` → **57 passed, 5 deselected**（包含网页、微信工具、OCR 三类已通过的真实工具装配到零外发回归；本轮未改其语义）。全量 `python -B -m pytest Echo-backend/tests -q` → **883 passed, 4 failed, 153 skipped**；4 failed 均为本机 AppContainer `CreateProcessW failed: 5` 环境阻断，非 A13 逻辑回归。`python -B scripts/check_architecture.py` 通过。
- **行为与边界**：日程取消仍保留 A13-03 授权语义：主人语音无匹配一次性授权时返回 `untrusted_high_risk_requires_confirmation`；可由已认证 APP 在确认页查看服务端保存的操作/目标/参数并确认或拒绝，确认后仅执行绑定操作一次。确认请求当前仍为进程内存储（重启丢失、不跨进程），无 SSE 推送，客户端采用轮询；未在真机或模拟器上执行验收（当前 `adb` 无设备），因此**真实 APP 宿主真机确认流程、正反业务真机验收标 NOT VERIFIED**，Widget/API 测试不等同真机证据。
- **结论边界**：本轮只完成文件提交最终对象绑定与最小客户端确认入口，未新增确认 UI 以外的授权框架、未改 ADR 状态；S4 完整验收与阶段 C 准入仍未通过（真实微信入站全链、真机确认验收、A12 Desktop Worker/最小授权 IPC/子进程隔离仍缺），不 Push，等待 Codex 验收。

## 第十轮：A-2 正确性 P1 修复联动（2026-12-19，基于 `ad58d05`/`b48a8e0`）

- **范围**：本轮只关闭 `CODEX_REVIEW_A_PHASE_2_CORRECTNESS.md` 的 A5/A7 三个 P1，不修改 A13 已通过的行为和测试契约（A13-03 取消授权、提醒快路径、工具路径确认、网页/微信/OCR 来源回归保持原样）。
- **A5 偏好修复**：`contact_policy.py` 将 Echo 自建日程纳入 `allow_spontaneous_chat`；`worker.py` 在生成后、持久化/外发副作用前重读最新偏好与任务归属，覆盖普通主动、提醒、Echo 自建日程、Presence Goal，保留显式用户提醒例外和 Fencing。
- **A7 图片持久化与回查**：微信路由在返回 202 前同步持久化用户消息与图片附件，失败返回 503；使用既有 `_wechat_client_message_id` 作为渠道事件幂等键并复用 `chat_messages(user_id, client_message_id)` 唯一索引，重试不重复写入/派发；`GenerateChatReply` 对既有 user id 只追加 assistant；新增 `GET /chat/messages/{message_id}?channel=app_chat` 受权详情接口，按账号/渠道返回原图引用，保留列表摘要。
- **回归验证（本轮实际执行）**：定向 `test_a5_contact_preferences.py test_a7_wechat_images.py test_chat_postgres_repository.py` **42 passed**；受影响 10 文件（命令见 `A_PHASE_2_CORRECTNESS_REPORT.md` 第八节）**203 passed, 3 skipped, 14 subtests passed**；最终全量后端 **944 passed, 153 skipped, 0 failed, 2 warnings, 238 subtests passed in 19.83s**（首轮曾出现 4 个本机真实 AppContainer `CreateProcessW(AppContainer) failed: 5`/临时路径拒绝的环境失败，未跳过或弱化，最终复跑全部通过）；`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。
- **边界**：真实 PostgreSQL 隔离写入与接口回查测试因未配置 `ECHO_A1_TEST_DATABASE_URL` 等跳过，真实微信桥/客户端真机原图展示仍 **NOT VERIFIED**；A-2 待 Codex 定点复验，S3/S4 与阶段 C 状态不变，不 Push。
