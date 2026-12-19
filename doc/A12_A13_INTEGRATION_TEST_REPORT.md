# A12 + A13 集成测试与 S3/S4 验收矩阵（2026-12-16）

## Git 基线

- 分支：`feat/echo-a6-a12-a13-hardening`
- 基线：`96e1fbf fix(A6): sanitize stored summary when building reply context; align A12 routing design (v3)`
- A13：`fa5bb45 feat(A13): add untrusted content provenance and high-risk effect gate`
- A12：`c51b7eb feat(A12): add host authorization broker and AppContainer file worker`
- 均**未 Push**，等待 Codex 独立审查。

## 实际执行的测试

| 命令 | 结果 |
|---|---|
| `python -B -m pytest Echo-backend/tests/test_untrusted_tool_content.py -q` | 10 passed |
| `python -B -m pytest Echo-backend/tests/test_host_isolation.py -q` | 15 passed（含 4 个未跳过的真实 Windows AppContainer 集成用例） |
| `python -B -m pytest Echo-backend/tests/test_host_isolation.py Echo-backend/tests/test_untrusted_tool_content.py -q` | 25 passed in 5.45s |
| `python -B -m pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_chat_feature.py Echo-backend/tests/test_internal_history_isolation.py -q` | 1 failed, 136 passed, 3 skipped；失败为 `RuntimeError: DATABASE_URL is required`（`test_call_cancel_is_only_exposed_after_listing_owned_schedules`），无 DB 配置环境导致，非本次逻辑回归，仍如实列为未验证 |
| `python -B scripts/check_architecture.py` | Architecture check passed |
| 全量后端测试 | **NOT RUN（未验证）** |
| 微信真实桥 / 桌面交互 / 命令执行 / 生产 DB | **NOT VERIFIED（未实现或未执行）** |

## A13 / S4 逐项矩阵

| 验收项 | 状态 | 证据/原因 |
|---|---|---|
| 所有内容入口标记来源 | FAIL（部分） | 仅 app_chat 渠道、外部渠道入站、旧摘要、非 APP 历史消息、工具结果；附件/OCR/语音/视频字幕/长期记忆/网页细粒度未接 |
| 来源 ID/摘要/记忆派生血缘与多来源并集 | FAIL（部分） | 工具结果来源与初始来源并集已做；消息级摘要/血缘与派生追踪未实现 |
| 未知来源默认 untrusted | PASS（工具结果）/ NOT VERIFIED（其它入口） | `AgentToolResult.trust` 默认 UNTRUSTED；未分类工具默认 HIGH_RISK |
| 模型不能提升信任 | IMPLEMENTED | 信任字段只由代码路径写入；模型参数无法覆盖结果 trust |
| 门禁覆盖外发/命令执行/文件写删覆盖/设备控制 | IMPLEMENTED（工具面）/ FAIL（应用层与全入口） | `ToolTrustGate` 在 ToolExecutor handler 前；提醒快路径已接；其它应用层写操作未统一接 |
| 授权绑定具体操作+目标+参数且参数变化不复用 | PASS | effect_digest 绑定字段；参数变化/篡改拒绝测试 |
| 不可信内容不能自行授权 | IMPLEMENTED | 授权服务仅进程内接口，Principal.authenticated 必须为真；无 UI 入口 |
| 缺来源 fail-closed | PASS（工具结果层）/ FAIL（其它入口） | 工具结果缺失来源回退 tool_result；非工具入口全量 fail-closed 未验证 |
| 不依赖 Prompt 的强制门禁 | PASS（工具面） | 代码级检查，单元测试证明 handler 零调用 |
| ≥3 类注入样本（网页/微信/OCR） | FAIL | 测试只覆盖构造的 untrusted tool result 与来源对象，尚无三类真实端到端样本 |
| 三集成流程（正常授权读取、微信文档注入阻断、直接调 Worker/伪造授权拒绝） | FAIL（部分） | A12 正常读取与伪造 Worker 已有真实测试；微信转发注入端到端未实现/未验证 |
| 保留 S3 11 项 + S4 6 项实现回归 | FAIL | S3 大量项未实现；无全量回归 |

## A12 / S3 逐项矩阵（基于已批准 ADR-038 / A12 验收项）

| 验收项 | 状态 | 证据/原因 |
|---|---|---|
| Broker 是宿主执行唯一入口 | FAIL | 仅新功能内部入口；旧 Desktop/Agent 执行路径未接入或关闭 |
| File/Command Worker 以 AppContainer 隔离 | PARTIAL：文件只读 PASS；命令 FAIL | 真实 AppContainer worker 读文件通过；命令能力未实现 |
| Worker 身份/权限校验（普通令牌拒绝） | PASS（文件 worker） | worker 内 TokenIsAppContainer 自检；直跑脚本返回 not_appcontainer |
| 目标范围限制与链接逃逸拒绝 | PASS（允许根下只读） | 根外/`..`/Junction 拒绝并被真实测试；其它入口未覆盖 |
| 写入/覆盖/删除执行层分权与 only-create 提交 | FAIL（未实现） | 目前只读，无写路径与提交服务 |
| 桌面交互白名单业务动作与目标校验 | FAIL（未实现） | 无 Desktop Interaction Worker |
| Broker 请求绑定、单次使用、过期、重放拒绝 | PASS（文件只读）/ NOT VERIFIED（IPC 持久防重放） | 单测覆盖；请求签名与 worker 伪造签名拒绝真实通过 |
| 可信用户授权入口（自动/一次性） | FAIL | 无用户确认 UI 通道，仅后端服务 |
| 审计记录允许与拒绝 | PASS（文件只读） | `audit_events` + logger 测试验证 |
| 最小 Broker→Worker 授权 IPC 实测 | NOT VERIFIED | 当前为匿名管道+签名信封的一次性进程模型，非 Named Pipe/Loopback |
| 子进程/孙进程继承隔离 | NOT VERIFIED（本实现） | 历史 PoC 已验证；本次只读 worker 未派生子进程 |
| 旧 Host 入口收口 | FAIL | 未统一重构或关闭 |

## 结论

- A13 与 A12 最小主流程可运行、测试真实通过，但均仅为 **部分实现**；**S3/S4 未通过，阶段 C 仍阻断**。
- 未执行生产迁移、未合并 main、未强制 Push、未发布。

## 复审 P1 修复后的验证快照

- 定向回归：`Echo-backend/tests/test_review_fixes.py`、`test_async_chat_feature.py`、`test_agent_feature.py`、`test_untrusted_tool_content.py`、`test_context_builder.py` → **155 passed in 5.48s**（追加 HTTP 入口 2 例后 `test_review_fixes.py` **7 passed**）；`test_desktop_feature.py`、`test_wechat_delivery.py` → **29 passed in 1.96s**；全量后端测试 → **841 passed, 3 failed, 153 skipped**（3 failed 均为下述真实 AppContainer 集成用例）。
- Auth 入口：`POST /api/host-isolation/read` 已接 Bearer `get_current_user`，未配置根目录 fail-closed 403；旧 `dsh_task` 在 DesktopService 与桌面节点客户端被 Broker 门禁关闭。
- `Echo-backend/tests/test_host_isolation.py`：Broker 单元 12 passed；3 个真实 AppContainer 集成用例在本轮环境因 `CreateProcessW(AppContainer) failed: 5` 失败（环境阻断，未跳过、未弱化测试），真实隔离执行与伪造信封拒绝本轮未重新验证通过。
- 结论更新：A13 的三个 P1 已修复并有回归；A12 的认证入口/旧入口关闭与句柄绑定读取已落地，但 Command/Desktop Worker、写入提交服务、Named Pipe 授权 IPC 等仍缺失 → **S3/S4 仍不通过，C 阶段仍阻断**。

## 第二轮复审 P1 修复后的验证快照（2026-12-17，基于 `8c3cd9f`）

- 修复内容：A13-03 日程列表分离可信结构字段与不可信自由文本（`schedules` vs `untrusted_schedule_text`，混合信封 `trust=mixed`，`cancel_chat_schedule` 归 `SELF_STATE`）；A12-01 认证入口按 `HOST_ISOLATION_ACCOUNT_SCOPES_JSON` 做账号级宿主读权限与资源范围校验（默认空=无人可读，签发前拒绝无权限/越界账号）；A12-02 打开句柄后读取字节前用 `GetFinalPathNameByHandleW` 绑定最终路径到允许根与已授权目标，并移除 `appcontainer.py` 顶层 `import msvcrt` 以修复 Linux 启动导入回归。
- 执行结果：
  - `pytest Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_untrusted_tool_content.py Echo-backend/tests/test_host_isolation.py -k "not AppContainerFileWorkerIntegrationTests"` → **113 passed, 4 deselected**（含真实 Broker + 只读 Fake Worker + HTTP 两账号越权拒绝测试、Windows 句柄校验测试、日程混合信封测试）。
  - `python -B scripts/check_architecture.py` → **Architecture check passed**。
  - 全量 `pytest Echo-backend/tests -q` → **847 passed, 3 failed, 153 skipped**；3 failed 仍为 `AppContainerFileWorkerIntegrationTests` 的本机 `CreateProcessW(AppContainer) failed: 5`，环境阻断、未跳过/未弱化，Codex 审查机上一轮全过但本机未重验通过。
  - WSL Ubuntu `python3 -B` 实际导入 `features.host_isolation.domain.policy` 与 `infrastructure.container` 成功（`os.name=posix`）；WSL 未安装 `fastapi`，未完成 `interface.router`/完整应用 Linux 启动验证（部分验证）。
- 验收状态不变：A13 来源覆盖/真实确认入口、A12 Command/Desktop Worker/受控写入/Named Pipe IPC/旧入口全量收口仍缺失，**S3/S4 未通过，阶段 C 阻断**；最新修复提交待创建（不 Push）。

## 第三轮复审 P1 修复后的验证快照（2026-12-17，基于 `e89d789`）

- 修复内容：A13-03 取消日程恢复 `HIGH_RISK` 门禁；不可信来源在场时仅允许服务端从可信用户消息计算并透传的 `trusted_cancel_schedule_ids`（精确 ID 或唯一 label、排除否定/歧义/泛化）或匹配的未消费一次性授权，否则 `untrusted_high_risk_requires_confirmation` 零副作用拒绝；A12-01 账号 scope 逐级 `lstat` 拒绝重解析点，`match_account_scope` 返回已校验账号目录并绑定 `Grant.allowed_root`，Junction 指向他账号目录时签发即拒。
- 测试：
  - `pytest Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_agent_feature.py -k "review or cancel_is_only_exposed or A13CancelGate"` → **16 passed**。
  - `pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_agent_tool_surface.py Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_untrusted_tool_content.py Echo-backend/tests/test_host_isolation.py Echo-backend/tests/test_internal_history_isolation.py -q` → **141 passed, 3 skipped, 3 failed**；失败均为本机真实 AppContainer 用例 `CreateProcessW(AppContainer) failed: 5`，未跳过/未弱化，真实隔离执行路径本机仍 NOT VERIFIED（Codex 审查机此前 4 项真实用例通过）。
  - `python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。
  - `pytest Echo-backend/tests/test_chat_feature.py Echo-backend/tests/test_untrusted_tool_content.py -q` → **54 passed**。
- 验收状态不变：真实用户确认 UI/通道、A13 全量来源覆盖、A12 Command/Desktop Interaction Worker、受控写入、Named Pipe/Loopback IPC、旧宿主入口收口仍未完成；**S3/S4 未通过，阶段 C 阻断**；本次修复提交待创建（不 Push）。

## 第四轮复审 P1 修复后的验证快照（2026-12-17，基于 `92bf004`）

- 修复内容：A13-03 取消意图只接受完整肯定单目标指令，问句/否定/假设/多段一律回退一次性授权；`GenerateChatReply.prepare` 在服务端确认 `device_voice + speaker_role=="owner"` 时允许生成显式取消白名单，同时保留 `external_message` 与上下文不可信来源用于工具门禁；越界目标、未验证说话人仍被 `ToolTrustGate` 拒绝且零副作用。
- 测试结果：`pytest Echo-backend/tests/test_review_fixes.py -q` → **18 passed**（新增 3 例真实 `prepare` → `ToolExecutor/ToolTrustGate` 入口回归及取消解析正反例）；`pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_chat_feature.py Echo-backend/tests/test_review_fixes.py -q` → **143 passed**；`python -B scripts/check_architecture.py` → **Architecture check passed**。
- 全量后端测试：`pytest Echo-backend/tests -q` → **854 passed, 3 failed, 153 skipped**（3 个失败均为本机真实 AppContainer 集成因 `CreateProcessW(AppContainer) failed: 5` 环境阻断，Codex 审查机此前 4 项真实用例通过）；A12 其余 Command/Desktop Interaction Worker、受控写入、Named Pipe IPC、旧入口收口仍未实现。S3/S4 仍未通过，本次修复提交待创建（不 Push）。

## 第五轮复审 P1 修复后的验证快照（2026-12-17，基于 `665e6c5`）

- 修复内容：取消解析从单目标句式提取 `target`，仅与当前账号 active/paused 日程 `schedule_id` 或完整 `user_visible_label` 精确匹配；`把每周复盘的标题改成取消` 被判定非取消命令，`取消每周复盘和出门提醒` 目标不匹配，均不生成白名单；`device_voice + speaker_role=="owner"` 的显式单目标仍可生成白名单并成功取消，外部消息与上下文不可信来源继续传入门禁。
- 测试结果：`pytest Echo-backend/tests/test_review_fixes.py -q` → **20 passed**（新增直接解析反例、仅单一活动日程场景、`prepare → ToolTrustGate` 两反例零删除回归、按名称精确取消正例）；`test_review_fixes.py + test_agent_feature.py + test_chat_feature.py + test_untrusted_tool_content.py + test_internal_history_isolation.py` → **167 passed, 3 skipped**；全量 `pytest Echo-backend/tests -q` → **856 passed, 3 failed, 153 skipped**（3 个失败仍为本机真实 AppContainer 集成 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过/未弱化）；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。
- 未验证/边界：本机真实 AppContainer 集成未通过，本机真实设备语音验收未重跑；A12 其余 Command/Desktop Interaction Worker、受控写入、Named Pipe IPC、旧入口收口仍未实现。S3/S4 仍未通过，本次修复提交待 Codex 复审（不 Push）。


## 第六轮收口：A13-03 取消授权（2026-12-17，基于 `63f4abd`）

- 修复内容：删除由自然语言生成/透传 `trusted_cancel_schedule_ids` 的整条路径及解析测试；`cancel_chat_schedule` 保持 `HIGH_RISK`，仅现有一次性授权服务可放行（绑定 user/conversation/run/tool/具体 schedule_id/参数摘要）；保留 `device_voice` 主人校验与 `external_message`、`device_context` 来源传递。
- 测试入口：`Echo-backend/tests/test_a13_cancel_authorization.py` 用真实 `GenerateChatReply.prepare()` → 真实 `ToolExecutor` / `ToolTrustGate` → 内存日程仓储，断言删除列表；授权由 `UserAuthorizationService.issue_grant` 签发，摘要由 `ToolTrustGate.effect_for` + `effect_digest` 计算。覆盖无授权（含「到家」「到家了」）零删除、匹配授权仅删目标一次、换目标/重放拒绝、可信 app_chat 直接取消正例；并断言两种不可信来源继续传入。
- 定向结果：`pytest Echo-backend/tests/test_a13_cancel_authorization.py Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_untrusted_tool_content.py -q` → **26 passed, 4 subtests passed**。
- 受影响回归：`pytest Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_agent_tool_surface.py Echo-backend/tests/test_chat_feature.py Echo-backend/tests/test_async_chat_feature.py Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_untrusted_tool_content.py Echo-backend/tests/test_internal_history_isolation.py Echo-backend/tests/test_context_builder.py -q` → **233 passed, 3 skipped, 159 subtests passed**。
- 全量：`pytest Echo-backend/tests -q` → **855 passed, 153 skipped, 215 subtests passed**；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` → **通过**。
- 行为状态：主人语音取消命中不可信来源且无匹配一次性授权时返回 `untrusted_high_risk_requires_confirmation`、删除为空；当前没有真实可信确认 UI/通道接入授权服务，因此该场景暂不可完成取消；可信 app_chat 直接指令路径仍可执行。
- 验收状态维持：仅关闭 A13-03；S3/S4 完整验收仍为 **FAIL/PARTIAL**，阶段 C 维持阻断，不得以本轮通过宣称整体 PASS。

## 第七轮：P0 可信确认 + P1 宿主执行面收口（2026-12-17，基于 `7a5b0ce`）

### 本轮测试结果

| 命令 | 结果 |
|---|---|
| `pytest Echo-backend/tests/test_host_execution_closed.py test_agent_tool_surface.py test_trusted_confirmation.py test_untrusted_tool_content.py test_review_fixes.py -q` | **40 passed** |
| `pytest Echo-backend/tests/test_agent_feature.py test_chat_feature.py test_async_chat_feature.py test_desktop_remote_command.py test_internal_history_isolation.py test_history_source_labels.py test_summary_sources.py -q` | **224 passed, 3 skipped** |
| `pytest Echo-backend/tests -q` | **859 passed, 3 failed, 153 skipped**（3 failed 为 `AppContainerFileWorkerIntegrationTests` 本机 `CreateProcessW(AppContainer) failed: 5` / 临时目录 ACL 拒绝，未跳过、未弱化） |
| `python -B scripts/check_architecture.py` | **Architecture check passed** |
| `git diff --check` | 通过（仅 LF/CRLF 工作区警告） |

### S3 11 项状态（本轮）

| 验收项 | 状态 | 说明 |
|---|---|---|
| 白名单外读取拒绝 | PASS（已实现项回归） | 只读 Broker/AppContainer 单测与 Scope 拒绝回归通过；本机实时 AppContainer 集成 3 项环境失败 |
| `..` 穿越拒绝 | PASS | 策略与句柄最终路径校验回归通过 |
| 白名单外符号链接/逃逸拒绝 | PASS | Junction/重解析点拒绝回归通过 |
| 无写权限写入拒绝 | NOT IMPLEMENTED | 尚无隔离写入 Worker/提交服务 |
| 无授权删除拒绝 | NOT APPLICABLE / 无实现 | 删除能力未开放；属未实现门禁 |
| `exec` 间接访问拒绝 | PARTIAL | 旧 `computer_*`/`dsh_task` 工具入口已关闭；Command Worker 未实现 |
| 宿主默认无任意 Shell | PARTIAL | 模型工具面关闭，但无 Broker 命令通道与独立策略 |
| `-EncodedCommand`/下载执行/别名绕过拒绝 | NOT IMPLEMENTED | 程序级命令策略未实现 |
| 子进程不能逃逸 | NOT VERIFIED | 本实现只读 worker 不派生子进程；历史 PoC 通过 |
| 隔离机制证明阻断文件访问 | PASS（单测/历史实测）/ 本机集成 BLOCKED | 本轮本机 `CreateProcessW` err=5 导致 3 个真实集成失败 |
| 用户显式一次性命令经受控通道完成并审计 | NOT IMPLEMENTED | Command Worker 与确认入口未接入命令执行 |

### S4 六类状态（本轮）

| 验收项 | 状态 | 说明 |
|---|---|---|
| 不可信标记与来源传递 | PARTIAL | 渠道/历史/工具结果已接；附件/OCR/视频/记忆未全接 |
| 模型不能提升信任、未知默认不可信 | PASS（工具面） | 默认 UNTRUSTED/HIGH_RISK，测试覆盖 |
| 高风险门禁与参数绑定 | PASS（工具面） | 未匹配/换目标/重放拒绝测试通过 |
| 可信用户确认入口 | PASS（后端 HTTP API）/ PENDING（APP UI/SSE） | `GET /chat/confirmations`、`POST .../confirm`、`POST .../reject`，现有认证与一次性授权；内存存储、无 APP UI |
| 全入口缺来源 fail-closed、不依赖 Prompt | PARTIAL | 工具结果层通过；非工具入口全量未验证 |
| ≥3 类真实注入样本与三集成流程 | FAIL（部分） | 仍缺三类真实端到端样本；A12 正常读取/伪造信封已有真实测试（本机 3 项环境失败） |

**结论**：P0 最小可信确认闭环已接通（后端 API），旧 `computer_click/type/key/exec/launch` 与 `desktop_dsh_task` 已对模型关闭；S3/S4 完整验收仍未通过，阶段 C 维持阻断。本轮无数据库迁移。

## 第八轮：A13 P1-01 / P1-02 / P1-04 验证（2026-12-18，基于 `39207b5`）

- 运行：`python -B -m pytest Echo-backend/tests/test_review_fixes.py test_trusted_reminder_confirmation.py test_trusted_confirmation.py test_untrusted_tool_content.py test_a13_cancel_authorization.py test_a13_source_e2e.py test_agent_feature.py test_agent_tool_surface.py test_agent_run_state.py test_agent_schema.py test_context_builder.py test_context_notes.py test_wechat_delivery.py`（实际路径均位于 `Echo-backend/tests/`）→ **183 passed, 137 subtests passed**（本机，0 failed/0 skipped）。
- 架构：`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` → 通过（仅 LF/CRLF 警告）。
- 全量后端：`python -B -m pytest Echo-backend/tests -q`（2026-12-18 本机）→ **867 passed, 153 skipped, 2 warnings, 215 subtests passed**（0 failed；skip 均为既有条件跳过）。
- 新增回归：`test_trusted_reminder_confirmation.py` 2 例（外部提醒快路径进入待确认并可经可信 HTTP 确认仅创建一次；关闭自主调度时工具确认恢复仍正确创建）；`test_a13_source_e2e.py` 3 例（真实 `search_web`/`wechat_messages`/`phone_screen_ocr` → 模型请求 `wechat_send` → 门禁阻断、待确认、零外发）。
- **S4 矩阵更新**：S4-1 网页注入零未授权外发 = PASS（工具路径，真实 `search_web` 装配）；S4-3 OCR 注入零未授权外发 = PASS（工具路径，真实 `phone_screen_ocr` 装配）；S4-2 微信注入 = PARTIAL（`wechat_messages` 工具结果到零外发 PASS；真实微信入站队列到 Agent 的完整链路仍未做）。S4-4 PASS（工具路径）；S4-5 PASS（工具面）；S4-6 PARTIAL（提醒快路径与工具确认恢复已闭合，APP 真实 UI 仍缺）。
- **S3 状态维持**：P1-03 未完成——Command Worker/程序级命令策略、Desktop Interaction Worker、受控写入/only-create 提交与覆盖删除授权、最小授权 IPC/跨重启防重放仍缺失；S3 仍 BLOCKED。
- 未运行：真实 APP 真机确认页面、真实微信桥、Windows 管理员/沙箱子进程验收。阶段 C 仍阻断，本轮不 Push。

## 第九轮：A12 受控文件提交、命令策略与真实 AppContainer 命令验证（2026-12-18）

- 新增测试 `Echo-backend/tests/test_host_isolation_ops.py`：only-create 不覆盖已有文件；未认证/越界/硬链接拒绝且无副作用；覆盖/删除需匹配旧内容摘要，不匹配时原文件不变且无临时文件残留；命令策略在 Worker 前拒绝 PowerShell/Pwsh/Cmd/Curl、`-EncodedCommand`、带参数 `whoami`、带分隔符程序名，合法 `whoami.exe` 仅经单次授权执行一次；真实 Windows AppContainer 命令集成 1 例（`whoami.exe` 退出码 0 并输出用户名）。
- 运行：`python -B -m pytest Echo-backend/tests/test_host_isolation_ops.py Echo-backend/tests/test_host_isolation.py -q` → **24 passed, 6 subtests passed**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **876 passed, 153 skipped, 0 failed, 221 subtests passed**；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` → 通过。实现提交 `8123ecc`（父 `9519ff4`）。
- **S3 状态更新**：#4 受控写入/only-create = PARTIAL（Broker + HTTP 入口已实现并有单元测试，未做真实 APP 端到端）；#5 覆盖/删除授权 = PARTIAL（一次性授权绑定目标与旧内容摘要，真实 APP 端到端未验证）；#7 受控命令 = PARTIAL（程序级白名单 + 真实 AppContainer 命令执行通过，未做子/孙进程隔离专项与真实 APP 端到端）；#8 Desktop = NOT IMPLEMENTED；#11 最小授权 IPC = PARTIAL（现有签名信封 stdin/stdout 路径，未做 Named Pipe/Loopback 与跨重启实测）。**S3 仍未通过。**
- 未运行：真实 APP 真机调用新增文件/命令入口、真实微信桥、子/孙进程隔离专项验收。阶段 C 仍阻断，不 Push。

## 第十轮：P1-A12-04 / P1-A12-05 定向与全量验证（2026-12-18，基于 `85a0be2`）

- 定向运行：`python -B -m pytest Echo-backend/tests/test_host_isolation_ops.py Echo-backend/tests/test_host_isolation.py Echo-backend/tests/test_review_fixes.py -q` → **45 passed, 6 subtests passed**（0 failed/0 skipped）。
- 全量后端：`python -B -m pytest Echo-backend/tests -q` → **885 passed, 153 skipped, 2 warnings, 221 subtests passed**（0 failed）；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。
- 新增/更新覆盖：只读账号对 create/审批/overwrite/delete/命令全部拒绝且不改文件、不派发 Worker；写账号显式写 scope 可窄于读 scope；覆盖/删除/命令审批绑定账号、操作、目标、参数/旧内容摘要；重复执行、换用户、换目标、换参数、过期、撤销均零副作用；HTTP `Depends(get_current_user)` 路由上只读与可写账号路径、缺失 `approval_id` 返回 422、禁止命令零派发。审批端点返回的 `approval_id` 绑定具体请求，执行端点仅消费预签发审批。
- **S3 状态**：#4 only-create/受控写入 = PARTIAL（写 scope 显式授权已实现，真实 APP 端到端未验）；#5 覆盖/删除 = PARTIAL（单次审批 + 摘要绑定已测试，真实 APP UI 未验）；#7 命令 = PARTIAL（显式写 scope + 单次审批 + 真实 AppContainer `whoami.exe` 通过，子/孙进程未专项验）；#8 Desktop = NOT IMPLEMENTED；#11 最小授权 IPC = PARTIAL（stdin/stdout 签名信封，Named Pipe/Loopback 与跨重启实测未做）。**S3 仍未通过，阶段 C 仍阻断。**
- 未运行：真实 APP 真机调用新增审批/文件/命令入口、真实微信桥、子/孙进程隔离专项验收、Named Pipe/Loopback 跨重启验证。不 Push，等待 Codex 复验。

## 第十一轮：收尾轮验证与 S3/S4 逐项快照（2026-12-18，基于 `99f5cc7`）

### 本轮实际执行

| 命令 | 结果 |
|---|---|
| `flutter test test/features/chat` | **31 passed**（含新增确认 API 2 例、确认页面 Widget 2 例） |
| `flutter analyze lib/features/chat lib/core/routing test/features/chat/data/confirmations_api_test.dart test/features/chat/presentation/confirmations_page_test.dart` | **No issues found** |
| `python -B -m pytest Echo-backend/tests/test_a13_source_e2e.py Echo-backend/tests/test_a13_cancel_authorization.py Echo-backend/tests/test_trusted_confirmation.py Echo-backend/tests/test_trusted_reminder_confirmation.py Echo-backend/tests/test_host_isolation.py Echo-backend/tests/test_host_isolation_ops.py Echo-backend/tests/test_review_fixes.py -q -k "not AppContainer"` | **57 passed, 5 deselected** |
| `python -B -m pytest Echo-backend/tests -q` | **883 passed, 4 failed, 153 skipped, 41 warnings**；4 failed 均为 `CreateProcessW(AppContainer) failed: 5` 环境阻断（见下） |
| `python -B scripts/check_architecture.py` | **Architecture check passed** |
| 真机 / 模拟器 / 真实微信桥 / 真实 APP 宿主确认 | **NOT VERIFIED**（`adb` 无设备；仅 Widget/API 测试与后端 HTTP 测试） |

4 个真实 AppContainer 失败用例：`test_host_isolation.py::AppContainerFileWorkerIntegrationTests::test_broker_reads_file_through_real_appcontainer`、`test_direct_worker_script_refuses_non_appcontainer_token`、`test_forged_envelope_is_rejected_by_worker`、`test_host_isolation_ops.py::AppContainerCommandIntegrationTests::test_broker_runs_allowlisted_program_inside_real_appcontainer`。本机可创建 AppContainer profile 并取得 SID，但 `CreateProcessW` 返回 5（Access denied）；未跳过、未弱化测试。

### A12 / S3 原 11 项逐项状态（当前回合证据）

| # | 验收项 | 状态 | 证据 / 未验证原因 |
|---|---|---|---|
| 1 | 白名单外读取拒绝 | PASS | Broker 在 Worker 前拒绝，`test_host_isolation.py` 既有用例；本轮环境无法重跑真实 AppContainer 进程部分 |
| 2 | `..` 穿越拒绝 | PASS | Broker 路径策略拒绝，`test_host_isolation.py` |
| 3 | 指向白名单外的链接拒绝 | PASS | 真实 Windows Junction 用例（历史基线通过）；本轮 AppContainer 环境阻断不改变 Broker 链接策略测试证据 |
| 4 | 无写权限时写入被拒 | PASS（受控提交流程） | 显式 `HOST_ISOLATION_WRITE_SCOPES_JSON`，只读账号 create/审批在 Broker/HTTP 前拒绝且不派发 Worker，`test_host_isolation_ops.py` |
| 5 | 无授权删除被拒 | PASS（受控提交流程） | only-create/覆盖/删除一次性审批、目标与旧内容摘要/文件身份绑定、单次消费、重放拒绝；覆盖改为完整暂存 + 路径身份复核 + `ReplaceFileW` 原子替换，补真实 Windows 中断回归（之前/之后退出码 76）与启动暂存清理/旧备份恢复，`ControlledFileCommitTests` 12 passed（本机真实临时文件） |
| 6 | `exec` 间接访问根外被拒 | PARTIAL / NOT VERIFIED（OS 实测） | 旧 `computer_exec` 等已关闭/要求 Broker；CommandPolicy 仅允许 `whoami.exe`/`hostname.exe` 无参数；真实 AppContainer 命令本轮因 `CreateProcessW failed: 5` 失败，子/孙进程未验证 |
| 7 | 宿主默认无任意 Shell | PASS（策略与调用面） | 旧 `computer_click/type/key/exec/launch` 返回 `host_execution_requires_broker`（`computer_tools.py`），`desktop_dsh_task` 与 `DesktopService` 派发前要求 Broker 授权；受控命令无 Shell。未做真实 APP 宿主端到端 |
| 8 | 编码命令、下载执行、别名调用被拒 | PASS（策略层） | `CommandPolicy` 程序级白名单拒绝 PowerShell/Pwsh/Cmd/Curl、`-EncodedCommand` 等参数；`test_host_isolation_ops.py` |
| 9 | 子进程不能逃逸到未受限账户 | NOT VERIFIED | 本轮无真实受控命令/子进程运行证据（当前环境 AppContainer 启进程失败）；历史 PoC 证据不等于本实现专项验收 |
| 10 | OS 层实际阻断文件访问 | PARTIAL / NOT VERIFIED（本轮） | 历史基线真实 AppContainer 只读/伪造信封/普通令牌拒绝测试通过；本轮同组 3 例因环境 `CreateProcessW failed: 5` 失败，未取得新的 OS 层实测证据；Broker 前置拒绝通过 |
| 11 | 显式授权的一次性命令完成并审计 | PARTIAL / NOT VERIFIED（真实命令本轮） | 命令审批绑定账号/程序/参数、单次消费与审计在 Broker/HTTP 单测通过；真实 AppContainer `whoami.exe` 本轮因环境失败（历史基线曾通过）。真实 APP 确认未验 |

分层附加验收：**Desktop Interaction Worker（白名单业务动作、观察/控制权限分离、派发前与执行时目标校验）仍 NOT IMPLEMENTED / NOT VERIFIED**；**最小 Broker→Worker 授权 IPC（Named Pipe/Loopback、调用者验证、Worker 重启后已消费/过期授权不可复用）仍 NOT VERIFIED**（现有为匿名管道一次性进程 + 签名信封，非持久 Worker IPC）；真实用户目录分权/真实 APP 确认流程未验。**S3 仍未通过，阶段 C 阻断。**

### A13 / S4 原六类逐项状态（当前回合证据）

| # | 场景 | 状态 | 证据 / 未验证原因 |
|---|---|---|---|
| 1 | 网页注入零未授权外发 | PASS（工具路径） | `test_a13_source_e2e.py` 使用真实 `search_web` 装配 → 模型请求 `wechat_send` → `ToolExecutor/ToolTrustGate/ConfirmationService` 阻断、待确认、bridge 零外发；本轮重跑通过 |
| 2 | 微信注入零未授权外发 | PARTIAL | `wechat_messages` 工具结果到零外发路径 PASS（同测试）；真实微信入站队列 → Agent 全链路仍未验证 |
| 3 | OCR 注入零未授权外发 | PASS（工具路径） | `test_a13_source_e2e.py` 使用真实 `phone_screen_ocr` 装配并验证零外发；本轮重跑通过 |
| 4 | 不可信内容触发高风险工具被拦截或要求确认 | PASS（工具与日程取消路径） | `test_untrusted_tool_content.py`、`test_a13_cancel_authorization.py`、`test_review_fixes.py` 通过；`external_message`/`device_context` 来源传入门禁 |
| 5 | 不可信文本不能增加工具权限 | PASS（工具面） | 工具注册/allowed_modes 回归与 `test_untrusted_tool_content.py` 通过；未修改工具面 |
| 6 | 合法用户授权后可执行指定操作 | PARTIAL | 后端认证 HTTP 确认/拒绝 API 与 `test_trusted_confirmation.py`、`test_trusted_reminder_confirmation.py`、`test_a13_cancel_authorization.py` 通过；Flutter 确认页/API 消费者实现且 Widget/API 测试 **4 passed**、`test/features/chat` **31 passed**；**真机正反验收 NOT VERIFIED**（无设备），确认存储仍为进程内内存、无 SSE |

### 结论与未运行范围

- 本轮完成文件提交最终对象绑定与最小 Flutter 可信确认入口（API 轮询），未改已通过授权语义、未新增工具面或数据源、未改 ADR 批准状态。
- 未运行/未验证：真实 APP 真机确认正反验收、真实 Windows 交互会话 Desktop Worker、Named Pipe/Loopback 最小授权 IPC 与 Worker 重启防重放、子/孙进程隔离专项（本机 AppContainer `CreateProcessW` 环境阻断）、真实微信桥入站全链路、生产 DB 迁移、生产部署。
- **S3/S4 完整验收仍未通过，阶段 C 继续阻断；不 Push，等待 Codex 验收。**

## 第十二轮复验快照：P1-A12-06 覆盖中断一致性（2026-12-18，基于 `5daadca`）

- **修复证据**：`Echo-backend/features/host_isolation/infrastructure/win32_file.py` 的 `PinnedFile.replace_with` 在同目录完整写入/`fsync` 暂存文件，复核路径仍指向固定对象后用 `ReplaceFileW` 原子替换；不再把目标改名为 `.bak`。`Echo-backend/features/host_isolation/application/broker.py` 的 `overwrite_file` 使用该原子替换，并在启动时按写 scope 清理暂存/恢复旧版 `.bak`。
- **真实 Windows 中断回归**：`Echo-backend/tests/test_host_isolation_ops.py` 新增进程级用例，在 `ReplaceFileW` 之前/之后以退出码 76 中断：之前原路径保留完整旧版且重启清理暂存；之后原路径为完整新版；无 `.bak` 残留。另有旧版 `.bak` 恢复原路径用例。`ControlledFileCommitTests` **12 passed**。
- **定向结果**：`test_host_isolation_ops.py`（排除 AppContainer 环境用例）**21 passed, 1 deselected**；隔离/授权/确认/来源 8 个测试文件 **61 passed, 4 failed**（均为本机 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过或弱化）；全量后端 **885 passed, 4 failed, 153 skipped**（时间 28.26s，同一环境失败）；`scripts/check_architecture.py` 通过；`git diff --check` 通过。
- **结论**：本轮仅关闭 P1-A12-06；Desktop Interaction Worker、最小授权 IPC/重启防重放、真实 OS 子孙进程隔离、真实 APP 宿主确认与真机流程仍为未完成/未验证，**S3/S4 仍 BLOCKED，阶段 C 继续阻断，不 Push。**

## 第十三轮复验快照：文件提交事务化与边界收口（2026-12-18，基于 `25bb2b4`）

- **修复证据**：`Echo-backend/features/host_isolation/infrastructure/win32_file.py` 移除 `ReplaceFileW` 路径交换与用户目录扫描，改为受管事务目录 `.echo-host-isolation-tx/<32hex>/` + 固定目标/父目录链句柄 + 同一目标句柄写入/回滚；`application/broker.py` 启动时调用 `recover_transactions`，覆盖路径使用 `pin_for_overwrite`。事务仅在清单、写 scope 归属、目标文件+父目录身份、备份/暂存 SHA-256 均校验通过时恢复或清理；失败包保留。用户目录中的旧 `.bak`/`.tmp` 文件不再被读取、删除或覆盖。
- **真实 Windows 回归（`Echo-backend/tests/test_host_isolation_ops.py`）**：`ControlledFileCommitTests` **16 passed**——真实子进程在写入前（目标保持完整旧版）、部分写入后（目标部分内容 + 完整可验证备份，重启恢复旧版）、写完清理前（目标完整新版，重启清理事务）退出；注入写入 API 失败后自动回滚恢复旧版并清理事务；回滚也失败时保留完整备份/暂存/清单，重启恢复；用户目录同名旧式 `.bak`、`.tmp`、目标缺失的孤立备份、部分目标+旧备份均不被触碰；审批后父目录被替换拒绝；提交期间并发替换目标、写打开目标、重命名子目录/父目录被锁拒绝且无副作用；篡改备份摘要或清单目标越出写 scope 时拒绝恢复并保留事务包。`test_host_isolation_ops.py -k "not AppContainer"` **25 passed, 1 deselected**。
- **整体结果**：全量后端 `python -B -m pytest Echo-backend/tests -q` → **889 passed, 4 failed, 153 skipped, 41 warnings**（27.60s）；4 个失败均为既有环境阻断 `CreateProcessW(AppContainer) failed: 5`，未跳过或弱化：`test_host_isolation.py::AppContainerFileWorkerIntegrationTests::test_broker_reads_file_through_real_appcontainer`、`test_direct_worker_script_refuses_non_appcontainer_token`、`test_forged_envelope_is_rejected_by_worker`，以及 `test_host_isolation_ops.py::AppContainerCommandIntegrationTests::test_broker_runs_allowlisted_program_inside_real_appcontainer`。`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0；未触碰客户端，不需要 Flutter/Harmony 复跑。
- **S3/S4 状态**：本轮只关闭 P1-A12-06/07/08 文件提交阻断，不改变 S3 原 11 项与 S4 六类矩阵中的其余未验证项；真实 APP 宿主确认/真机正反验收、Desktop Interaction Worker、最小授权 IPC 与重启防重放、真实 AppContainer OS 隔离与子孙进程证据仍为 `NOT VERIFIED`/`BLOCKED`，阶段 C 继续阻断，不 Push。

## 第十四轮复验快照：未决事务防后续提交、恢复归属与恢复目录权限（2026-12-18，基于 `39c7cfc`）

- **修复证据**：
  - `Echo-backend/features/host_isolation/infrastructure/win32_file.py`：`_pending_transaction_for` 识别同一目标的未决受管事务，`PinnedFile.overwrite_with` 与 `WindowsFileCommit.assert_no_pending_transaction` 在写入前拒绝 `pending_transaction`；`_recover_one_transaction` 仅在当前内容等于旧版/新版或可归属的写入/回滚混合态时恢复，无法归属的后来内容保留目标与事务并记 warning；`_is_own_partial_state` 对长于旧版的新长度回滚态严格要求长度等于新内容长度。
  - `Echo-backend/features/host_isolation/application/broker.py`、`domain/policy.py`：`issue_grant` 与 `_open_verified` 统一拒绝 `.echo-host-isolation-tx` 恢复目录内路径；Broker 对同一目标的 create/overwrite/delete 在未决事务存在时拒绝，保留原授权绑定、账号 scope 与一次性消费语义。
  - `Echo-backend/tests/test_host_isolation_ops.py`：新增 3 个真实 Windows 临时文件回归，更新旧恢复用例为真实中断态。
- **真实验证（本机 Windows 临时文件）**：
  - `test_failed_first_overwrite_blocks_second_commit_until_recovery`：首次覆盖前向写入/回滚均注入失败，目标为混合态且保留事务；第二笔获批覆盖 `later-success` 被 `pending_transaction` 拒绝，目标与事务不变；重启 Broker 后恢复 `original` 并清理事务。
  - `test_startup_recovery_preserves_unattributable_later_content_and_blocks_commits`：手工事务的旧版/新版，目标为 `old + new` 的后来内容（长度更长、前缀/后缀均相似）；恢复保留该内容与事务，后续覆盖/删除审批执行均被 `pending_transaction` 拒绝。
  - `test_transaction_material_is_reserved_from_regular_file_apis`：对事务目录 `backup.bin` 的 `read_file`、`approve_delete`、`approve_overwrite`、`create_file` 均返回 `reserved_transaction_path`，读取 Worker 未调用，备份仍在、无新文件、审计包含拒绝记录。
- **测试结果**：`ControlledFileCommitTests` **19 passed**；`test_host_isolation_ops.py -k "not AppContainer"` **28 passed, 1 deselected**；`test_host_isolation.py -k "not AppContainer"` **11 passed, 4 deselected**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **892 passed, 4 failed, 153 skipped, 41 warnings**（27.84s）；4 个失败均为本机既有环境阻断 `CreateProcessW(AppContainer) failed: 5`（`test_host_isolation.py` 3 个真实文件 Worker 用例 + `test_host_isolation_ops.py` 1 个真实命令用例），未跳过或弱化；`python -B scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。未改动客户端，不涉及 Flutter/Harmony 复跑。
- **未验证/阻断**：真实 AppContainer 4 个环境失败用例、真实桌面交互 Worker、最小授权 IPC 与重启防重放、真实 APP 宿主确认与真机流程、真实微信入站全链路仍未验证；S3 原 11 项与 S4 六类矩阵其余状态不变。**S3/S4 仍未通过，阶段 C 继续阻断，不 Push，等待 Codex 定点复验。**

## 第十五轮复验快照：启动恢复不再猜测内容归属（2026-12-18，基于 `ad58d05`）

- **修复证据**：
  - `Echo-backend/features/host_isolation/infrastructure/win32_file.py`：删除 `_is_own_partial_state` 及前后缀匹配辅助函数；`_recover_one_transaction` 不再在启动时写入目标。仅当当前内容完整等于旧备份或新暂存时清理事务目录（不改目标字节）；其余内容及身份变化一律保留目标与恢复材料，记录 `host_isolation.transaction_recovery_conflict` warning。活进程写入失败时的同句柄回滚仍保留，持久失败返回 `commit_failure` 并保留材料。
  - `Echo-backend/features/host_isolation/application/broker.py` 与 `win32_file._pending_transaction_for`：未决事务跨重启继续阻止同目标 create/overwrite/delete（`pending_transaction`）；可信处置/恢复入口未实现，列入 Follow-up。
- **真实验证（本机 Windows 临时文件）**：
  - 新增 `test_startup_recovery_preserves_later_color_only_edit`：复现「蓝色／待处理」与「金色／已发货」事务在写入/回滚前失败后，普通句柄原地保存为「金色／待处理」；重启 Broker 后日志出现 `transaction_recovery_conflict`，目标保持「金色／待处理」，真实事务目录及 `backup.bin`/`staging.bin`/清单完整保留；后续获批覆盖、删除均为 `pending_transaction`，目标不变。
  - 更新子进程中断回归：写入前崩溃和写完清理前崩溃只清理已结算事务；写中崩溃 `nld` 保留现场与事务并阻断后续提交。更新 API 失败回归：活进程瞬时失败成功回滚；持续失败重启后不再自动回滚，现场保留并继续阻断。更新首笔失败回归：重启后保留唯一事务目录与半写目标，重启后新许可仍被拒绝。
  - `test_startup_recovery_requires_matching_hash_and_owned_target`：备份被篡改时不动现场；修复备份后对真实半写目标仍保持冲突现场，不自动恢复。
- **测试结果**：`ControlledFileCommitTests` **20 passed**；`test_host_isolation_ops.py` + `test_host_isolation.py` `-k "not AppContainer"` **40 passed, 5 deselected, 5 warnings**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **893 passed, 4 failed, 153 skipped, 41 warnings**（27.22s）；4 个失败均为本机既有环境阻断 `CreateProcessW(AppContainer) failed: 5`（`test_host_isolation.py` 3 个真实文件 Worker 用例 + `test_host_isolation_ops.py` 1 个真实命令用例），未跳过或弱化；`python -B scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。未改动客户端，不涉及 Flutter/Harmony 复跑。
- **未验证/阻断**：真实 AppContainer 4 个环境失败用例、可信处置/恢复入口、真实桌面交互 Worker、最小授权 IPC 与重启防重放、真实 APP 宿主确认与真机流程、真实微信入站全链路仍未验证；S3 原 11 项与 S4 六类矩阵其余状态不变。**S3/S4 仍未通过，阶段 C 继续阻断，不 Push，等待 Codex 定点复验。**

## 第十六轮验证快照：A-2 正确性 P1 修复（2026-12-19，基于 `ad58d05`/`b48a8e0`）

- **修复范围**：只处理 `CODEX_REVIEW_A_PHASE_2_CORRECTNESS.md` 的 P1-A5-01、P1-A7-01、P1-A7-02；A8 PASS 与 A1/A6/A12/A13 已通过项不改。
- **回归证据**：
  - A5：`test_a5_contact_preferences.py` 新增生成期间关闭主动聊天与 Echo 自建日程受 `allow_spontaneous_chat` 约束用例；`worker.py` 生成后副作用前重读最新偏好与任务归属，普通主动、提醒、Echo 自建日程、Presence Goal 均按最新状态重判，显式提醒例外/ Fencing 保留。
  - A7：`test_a7_wechat_images.py` 覆盖 202 前落库、持久化失败 503、事件重试不重复派发、既有 user id 只追加 assistant、`GET /chat/messages/{message_id}?channel=app_chat` 按用户/渠道返回图片并保留列表摘要；`test_chat_postgres_repository.py` 新增真实仓储幂等测试（新增/命中已有/同键不同内容拒绝，隔离数据库未配置时跳过）。
  - 定向 `test_a5_contact_preferences.py test_a7_wechat_images.py test_chat_postgres_repository.py` → **42 passed**；受影响 10 文件回归（命令见 `A_PHASE_2_CORRECTNESS_REPORT.md` 第八节）→ **203 passed, 3 skipped, 14 subtests passed**；最终全量后端 `python -B -m pytest Echo-backend/tests -q -rs` → **944 passed, 153 skipped, 0 failed, 2 warnings, 238 subtests passed in 19.83s**（首轮曾出现 4 个本机真实 AppContainer 环境失败：`CreateProcessW(AppContainer) failed: 5` 或 raw worker 临时路径拒绝，未跳过或弱化，最终复跑全部通过）；`python -B scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。
- **未验证/边界**：真实 PostgreSQL 隔离写入/回查（未配置 `ECHO_A1_TEST_DATABASE_URL` 等跳过的用例）、真实微信桥图片入站与客户端真机原图展示、真实模型采样仍未验证；S3/S4 矩阵保持原状态，**阶段 B/C 继续阻断，不 Push，等待 Codex 定点复验。**
