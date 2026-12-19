# A12 / A13 技术债与 Follow-up 清单（2026-12-16）

> 状态为提交 `c51b7eb` / `fa5bb45` 时点。螺旋原则下区分 Blocker 与后续项，但本表如实标注尚未实现的主流程要求。

## P0（阻断 A12/A13 完整验收）

1. **A12 命令执行与程序级命令策略缺失**：未实现受限 Command Worker，无法拒绝 `-EncodedCommand`、下载执行、别名/脚本绕过；需独立命令允许清单与参数策略。
2. **A12 Desktop Interaction Worker 与旧入口收口缺失**：未实现白名单业务动作+目标窗口校验，`DesktopService`/`DesktopNodeHub`/旧节点直连/auto_approve 未接入同一授权或关闭。
3. **A12 写入/提交服务缺失**：只读 Worker 之外无隔离工作区写、only-create 提交、覆盖/删除授权、TOCTOU 复检。
4. **A13 真实用户可信确认入口缺失**：高危操作只能被门禁拒绝，合法用户无法完成授权放行；需接已认证通道+具体操作/目标/参数展示与确认。
5. **A13 来源覆盖不全**：附件、OCR、语音转写、视频字幕、长期记忆、网页/工具结果的细粒度来源及记忆派生血缘未接，非工具入口未证明 fail-closed。
6. **A13 统一 EffectPolicy 未覆盖所有应用层副作用**：仅提醒快路径接入；其它应用层写入/外发/设备操作需逐点审计。

## P1（正确性/安全主流程补齐）

7. 旧 Host 执行路径（`actions.py`/`dsh.py`/`desktop` 节点等）仍可绕过新 Broker；需逐入口收口或 feature flag 关闭。
8. Broker→Worker 当前为每次新进程匿名管道 + 脚本内嵌签名，没有 Named Pipe/Loopback ACL IPC 与跨重启 nonce 持久防重放；需按 ADR-038 第 2 步验证合法/未授权/伪造/错目标/重启过期拒绝。
9. grant 仅在单进程内存中且 `issue_grant` 依赖调用方传入 Principal；需接入真实认证会话提取身份，并考虑多进程部署的存储/撤销。
10. Worker 脚本内嵌 `-EncodedCommand` 仅作为内部启动载体，需防止未来命令工具复用造成绕过；严格与模型可调用命令隔离。
11. AppContainer staging 复制由宿主进程以用户权限执行，需评估大文件/特殊文件类型（设备、FIFO、加密文件）与 TOCTOU（复制前 stat 与复制间替换）防护。
12. `file_worker.ps1` 依赖系统 PowerShell 5.1/.NET API 与固定名称 profile 生成；长期运行需验证不同 Windows 版本/无 PowerShell 环境/Profile 清理残留。

## P2（测试与可观测性）

13. 缺少 A13 ≥3 类真实注入样本端到端测试（网页、微信转发文档、OCR）及正常授权流程回归。
14. 缺少 S3 全部 11 项与 S4 全部 6 项的逐条真实集成测试与全量后端回归（本次只跑定向 25 例+3 文件回归，后者因 DATABASE_URL 缺省有 1 例环境失败）。
15. 未执行全量后端测试、Flutter/Harmony 检查（本次未影响客户端，但需补跑）。
16. Worker stdout/stderr 上限与并发调度未加；当前每请求启动 PowerShell 延迟高，需后续复用/池化但不得破坏一次性隔离。
17. 审计事件仅进程内 list + logger，未落库/集中检索；Broker 指标（拒绝原因计数、延迟）未暴露。

## P3（优化/演进）

18. 将 file_worker 改为长期运行但按请求受限的 Worker 服务（需完成 IPC 与 nonce 持久化后），降低启动开销。
19. 支持 LIST_DIR 只读操作与更丰富的只读能力（当前仅 READ_FILE）。
20. 统一 Windows AppContainer 与未来类 Unix 隔离后端接口；非 Windows 环境目前无实现（测试未 mock 冒充）。
21. 文档 `A12_SECURITY_DESIGN.md` 仍为 PoC 前设计，需与 ADR-038 分层架构合并清理。

## 复审 P1 修复状态备注（2026-12-16）

- 已修复：A13-01 队列渠道透传、A13-02 历史结构化来源保留与缺失 fail-closed、A13-03 可信日程列表结果；A12-01 认证路由 `POST /api/host-isolation/read` 与关闭 `dsh_task` 旧入口；A12-02 硬链接拒绝与句柄绑定读取/staging 拷贝。
- 部分完成/仍待后续：A12-01 的全量旧 Host 收口（`exec` 等其它入口）、Command Worker 与 Desktop Interaction Worker；A12-02 的系统性写入/覆盖/删除受控提交与 OS 级隔离真实集成重验。
- 环境记录：本轮真实 AppContainer 集成测试 3 例在 `CreateProcessW(AppContainer)` 返回 error 5（Broker 单测通过）；需在可创建 AppContainer 子进程的 Windows 环境复跑 `test_host_isolation.py`，在此之前对应真实隔离验收仍为 NOT VERIFIED。
- `Echo-backend/tests/test_host_isolation.py` 运行失败会在工作区遗留 `echo_iso_*` 临时目录（icacls 修改 ACL 后清理失败），已在测试后手工清理；后续可改为授予 AppContainer SID 权限后先撤销再删除，或把 staging 放到系统临时区并显式回收。

## 第二轮复审 P1 修复状态备注（2026-12-17，基于 `8c3cd9f`）

- 已修复：A13-03 日程列表自由文本注入（服务端结构字段与 `untrusted_schedule_text` 分离，混合信封 `trust=mixed`，`cancel_chat_schedule` 归 `SELF_STATE` 保留合法取消）；A12-01 新认证入口的账号级读权限/资源范围（`HOST_ISOLATION_ACCOUNT_SCOPES_JSON` 默认空 fail-closed，`issue_grant` 签发前拒绝无权限/越界）；A12-02 句柄绑定最终路径校验（`GetFinalPathNameByHandleW` 在读取字节前比对允许根与授权目标）；Linux 启动导入回归（`appcontainer.py` 移除顶层 `import msvcrt`，延迟加载）。
- 部分验证：WSL Ubuntu 导入 `domain.policy` 与 `infrastructure.container` 成功；因 WSL 缺 `fastapi` 未完成路由/完整应用 Linux 启动验证。Windows 本机真实 AppContainer 集成 3 例仍因 `CreateProcessW` error 5 失败；全量 **847 passed, 3 failed, 153 skipped**，定向 **113 passed, 4 deselected**，架构检查通过。
- 仍待后续（不因本轮修复消失）：真实用户可信确认 UI/通道；附件/OCR/语音/视频/长期记忆等来源覆盖；A12 Command Worker（含拒绝 `-EncodedCommand`/下载执行/别名绕过）、Desktop Interaction Worker 与目标校验、写入/覆盖/删除 only-create 受控提交、Named Pipe/Loopback 授权 IPC 与跨重启防重放、旧 `exec`/Desktop 等全部宿主路径收口、子/孙进程隔离实测；跨进程授权存储与多进程部署。
- 已清理本轮 4 个测试遗留 `echo_iso_*` 临时目录；建议后续把 staging 放系统临时区并显式回收，避免失败时污染工作区。

## 第三轮复审 P1 修复状态备注（2026-12-17，基于 `e89d789`）

- 已修复：A13-03 取消日程恢复高风险门禁，仅放行服务端可信显式取消白名单（不信任模型自报；否定/歧义/泛化 fail-closed）或匹配的一次性授权，补不可信来源在场无授权取消零写入等 3 例；A12-01 账号 scope 逐级拒绝重解析点，`match_account_scope` 绑定已校验账号目录，补 Junction 指向他账号目录时签发即拒与正常账号成功用例。
- 验证：定向 16 passed；相关回归 141 passed / 3 skipped / 3 failed（失败为本机 `CreateProcessW(AppContainer) failed: 5` 环境阻断）；架构检查通过。未重跑全量（时间原因），上轮全量 847 passed / 3 failed / 153 skipped 仅作历史记录。
- 仍待后续（不因本轮修复消失）：真实用户可信确认 UI/通道；附件/OCR/语音/视频/长期记忆来源覆盖；A12 Command Worker（程序策略/拒绝 `-EncodedCommand`/下载执行/别名绕过）、Desktop Interaction Worker 与目标校验、只 create 受控提交与覆盖/删除授权、Named Pipe/Loopback IPC 与跨重启防重放、旧宿主入口收口、子/孙进程隔离实测；跨进程授权存储与多进程部署。

## 第五轮复审 P1 修复状态（2026-12-17，基于 `665e6c5`）

- 已修复：取消解析改为从明确定义的单目标句式提取目标 `target`，与当前账号 active/paused 日程的 ID 或完整名称精确匹配，不再整句搜索；编辑/改名类目标被拒绝，多目标句提取完整目标不匹配任何单一日程而返回空白名单；新增仅单一活动日程“每周复盘”的直接解析反例及 `prepare → ToolTrustGate` 两反例零删除回归（`把每周复盘的标题改成取消`、`取消每周复盘和出门提醒`），保留主人语音成功取消与来源传递正例，并新增按名称精确取消正例。
- 验证：定向 `test_review_fixes.py` 20 passed；相关回归 167 passed / 3 skipped；全量后端测试 856 passed / 3 failed / 153 skipped（3 个失败为本机真实 AppContainer 集成 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过/未弱化）；架构检查与 `git diff --check` 通过。本机真实设备语音验收未重跑。
- 仍待后续（不因本轮修复消失）：真实用户可信确认 UI/通道；附件/OCR/语音/视频/长期记忆来源覆盖；A12 Command Worker（程序策略/拒绝 `-EncodedCommand`/下载执行/别名绕过）、Desktop Interaction Worker 与目标校验、只 create 受控提交与覆盖/删除授权、Named Pipe/Loopback IPC 与跨重启防重放、旧宿主入口收口、子/孙进程隔离实测；跨进程授权存储与多进程部署。S3/S4 完整准入仍未通过，阶段 C 继续阻断。
- 后续小改进（非阻断）：显式取消的否定/泛化词表可随中文自然语言表达补充；标签匹配在重名时已按 fail-closed 拒绝，可在后续确认 UI 中让用户直接点选具体日程 ID。

## 第四轮复审 P1 修复状态（2026-12-17，基于 `92bf004`）

- 已修复：A13-03 取消意图改为完整肯定单目标指令匹配，问句/否定/假设/多段不再触发可信白名单；`GenerateChatReply.prepare` 将已验证主人的 `device_voice` 当前指令视为可信指令来源（`speaker_role == "owner"`），保留 `external_message` 及上下文不可信来源并继续经过 `ToolTrustGate` 高风险门禁；新增 3 例真实 `prepare` → 门禁入口回归与解析正反例。
- 验证：定向 `test_review_fixes.py` 18 passed；Agent/Chat/Review 相关回归 143 passed；全量后端测试 854 passed / 3 failed / 153 skipped（失败为本机真实 AppContainer 集成 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过/未弱化）；架构检查通过。
- 仍待后续（不因本轮修复消失）：真实用户可信确认 UI/通道；附件/OCR/语音/视频/长期记忆来源覆盖；A12 Command Worker（程序策略/拒绝 `-EncodedCommand`/下载执行/别名绕过）、Desktop Interaction Worker 与目标校验、只 create 受控提交与覆盖/删除授权、Named Pipe/Loopback IPC 与跨重启防重放、旧宿主入口收口、子/孙进程隔离实测；跨进程授权存储与多进程部署。


## 第六轮收口：A13-03 取消授权状态（2026-12-17，基于 `63f4abd`）

- 已关闭：自然语言推导/透传 `trusted_cancel_schedule_ids` 的取消授权旁路已整条删除，`ToolTrustGate` 不再按白名单放行取消；`cancel_chat_schedule` 保持 HIGH_RISK，只接受现有 `UserAuthorizationService` 的一次性授权（绑定用户、会话、执行轮次、工具、具体日程与参数），换目标、参数不符、过期、已消费与重放均在 handler 前拒绝。
- 语音取消行为：`device_voice` 主人身份校验与来源传递保留；主人语音可发起取消，但命中门禁且无匹配授权时返回 `untrusted_high_risk_requires_confirmation` 且零删除。**真实可信确认入口当前仍未实现/未接出到生产**（无确认 UI，无真实认证通道调用 `issue_grant`），因此带不可信来源的语音取消当前暂不可完成；测试中的授权入口仅为进程内 `UserAuthorizationService.issue_grant` + `ToolTrustGate.effect_for`/`effect_digest`，不能替代生产确认入口。
- 仍待后续：真实用户可信确认 UI/通道与生产授权签发链路；附件/OCR/语音/视频/长期记忆等领域来源覆盖；统一 EffectPolicy 覆盖其它应用层副作用；A12 Command/Desktop Interaction Worker、受控写入/覆盖删除授权、Named Pipe/Loopback 授权 IPC 与跨重启防重放、旧宿主入口全量收口、子/孙进程隔离实测；跨进程授权存储与多进程部署；真实设备语音验收重跑。S3/S4 完整验收未通过，阶段 C 继续阻断。
- 本轮验证快照：定向 26 passed / 4 subtests；受影响 Agent+Chat 回归 233 passed / 3 skipped / 159 subtests；全量后端 855 passed / 153 skipped / 215 subtests；架构检查与 `git diff --check` 通过。全部为 2026-12-17 本机实跑结果。

## 第七轮状态：P0 可信确认与 P1 收口（2026-12-17，基于 `7a5b0ce`）

- 已关闭：P0 最小可信确认闭环（后端 API）——门禁生成待确认请求，认证用户可列出/确认/拒绝，确认后经现有一次性授权与 `ToolTrustGate` 仅执行一次并记录结果；跨用户、参数变化、过期、拒绝、重放均零执行。`computer_click/type/key/exec/launch` 已返回 `host_execution_requires_broker` 并停止派发；`desktop_dsh_task` 维持关闭。
- 仍待后续（P1/P2）：确认服务为进程内内存（重启丢失、多进程不共享），需持久化与跨进程原子单次消费；APP 无确认页面与 SSE 推送，需接入现有可信客户端展示待确认请求/结果；`ConfirmationService` 的 TTL/容量、确认结果通知属于 P2。
- 仍待后续（A12 P0/P1）：Command Worker（程序级命令策略、拒绝 `-EncodedCommand`/下载执行/别名绕过、子/孙进程隔离实测）、Desktop Interaction Worker（目标身份校验、观察/控制授权分离）、隔离写入/only-create 提交及覆盖删除授权、Named Pipe/Loopback 授权 IPC 与跨重启防重放、剩余 `desktop_*` 业务动作逐一评审收口。
- 仍待后续（A13）：附件/OCR/语音转写/视频字幕/长期记忆等领域来源覆盖；应用层副作用统一 `EffectPolicy`；≥3 类真实注入端到端样本；真实 APP 确认 UI 集成验收。
- 本轮验证：定向 40 passed；Agent/Chat/Desktop 回归 224 passed / 3 skipped；全量 859 passed / 3 failed / 153 skipped（3 failed 为本机真实 AppContainer 环境失败）；架构检查与 `git diff --check` 通过。S3/S4 未通过，阶段 C 继续阻断。

## 第八轮状态：A13 P1-01/02/04 修复（2026-12-18，基于 `39207b5`）

- 已关闭：P1-01 提醒快路径提交服务端绑定待确认请求，可信 API 可确认；P1-02 `PendingConfirmation` 保留 `trigger_message`，确认恢复设置 `is_confirmation_resume`，关闭自主调度时确认后仍合法创建一次并继续校验归属/参数/业务限制；P1-04 网页、微信工具、手机 OCR 三类生产工具来源贯通并各自端到端验证零外发。
- 仍待后续（P1）：**A12 P1-03 未完成**——Command Worker 与程序级命令策略、Desktop Interaction Worker 与目标校验、受控写入/only-create 提交及覆盖删除授权、最小授权 IPC 与跨重启防重放、实际 Windows 权限/子进程验证；因此 S3 仍 BLOCKED。A13：真实微信入站队列 → Agent 全链、语音转写、视频字幕、附件、长期记忆等领域来源覆盖；统一应用层 EffectPolicy；真实 APP 确认页面/客户端消费者与 SSE 通知；多进程/持久化确认服务。
- 本轮验证：定向 + 受影响回归 **183 passed, 137 subtests passed**；全量后端 **867 passed, 153 skipped, 0 failed, 215 subtests passed**；架构检查与 `git diff --check` 通过。A13-03 结案状态保持不变；S4 部分关闭但完整准入未通过，阶段 C 继续阻断。

## 第九轮状态：A12 受控文件提交与命令白名单（2026-12-18，基于 `9519ff4`）

- 已落地（PARTIAL）：Broker + 认证 HTTP 受控文件 create/overwrite/delete（一次性授权绑定目标、旧/新内容摘要；only-create 拒绝覆盖；重解析点/硬链接复核；原子替换；审计）；程序级命令白名单（仅 `whoami.exe`/`hostname.exe` 无参数）与真实 AppContainer 命令执行；`test_host_isolation_ops.py` 9 例新增（含真实 Windows 集成 1 例）。`test_host_isolation_ops.py + test_host_isolation.py` → **24 passed, 6 subtests passed**；全量后端 **876 passed, 153 skipped, 0 failed, 221 subtests passed**；架构检查通过；实现提交 `8123ecc`。
- 仍待后续（P1）：Desktop Interaction Worker（目标应用/窗口身份校验、有限业务动作、观察与控制授权分离）；Named Pipe/Loopback 最小授权 IPC 与 Worker 重启后过期授权不可复用真实 Windows 实测；文件/命令入口的真实 APP 确认端到端与旧宿主入口剩余 `desktop_*` 业务动作逐一收口；子/孙进程隔离专项验收；确认服务持久化/多进程化与 APP 确认 UI/SSE。S3 仍 BLOCKED，阶段 C 继续阻断，不 Push。

## 第十轮状态：A12 P1-A12-04 / P1-A12-05 修复（2026-12-18，基于 `85a0be2`）

- 已关闭：P1-A12-04 旧读 scope 自动放行写/删/命令——新增 `HOST_ISOLATION_WRITE_SCOPES_JSON` 显式写权限，默认拒绝，读 scope 保留只读；P1-A12-05 重复命令/覆盖/删除——新增服务端预签发单次审批端点，执行只消费与账号/操作/目标/参数摘要绑定的 `approval_id`，重复、错配、过期、撤销均零执行。测试见 `test_host_isolation_ops.py` 18 例（含真实 AppContainer 命令 1 例）。
- 可信确认入口现状：已提供认证 HTTP 审批签发/执行后端流程（`Depends(get_current_user)` + 账号 scope + 单次 `approval_id`）；真实 APP 确认页面/SSE 推送仍未实现，不能声称端到端 APP 验收通过。
- 仍待后续（P1）：Desktop Interaction Worker；Named Pipe/Loopback 最小授权 IPC 与跨重启防重放；文件对象/外部并发修改证据与真实 APP 确认端到端；子/孙进程隔离专项；旧宿主剩余 `desktop_*` 动作收口；确认服务持久化/多进程化（A13）与 APP 确认 UI/SSE。
- 本轮验证：定向 **45 passed, 6 subtests passed**；全量后端 **885 passed, 153 skipped, 0 failed, 221 subtests passed**；架构检查通过；`git diff --check` 通过。实现提交见本轮独立 Commit；S3/S4 仍未完整通过，阶段 C 继续阻断，不 Push。

## 第十一轮状态：收尾轮（2026-12-18，基于 `99f5cc7`）

- 已关闭：文件提交最终对象绑定——审批绑定文件身份，提交时 pin 同一句柄校验卷序列号/文件索引/旧内容摘要，审批后同内容替换目标亦拒绝且无 `.bak` 残留（`test_host_isolation_ops.py` 两例，`ControlledFileCommitTests` 10 passed）；最小客户端可信确认入口——Flutter `ConfirmationsPage`、`ChatApi` 列表/确认/拒绝 API、路由与菜单入口、展示服务端操作/目标/参数/状态/结果，Widget/API 测试 4 passed（`test/features/chat` 31 passed）。
- 已关闭（证据更新）：真实 Windows 临时文件上的 only-create、覆盖、删除审批与重放/错配拒绝；后端网页/微信工具/OCR 三类来源到零外发回归复跑通过。
- **仍阻断（P1）**：Desktop Interaction Worker 白名单业务动作、观察/控制授权分离、派发前与执行时目标校验、旧 `desktop_*` 宿主入口完整收口；Named Pipe/Loopback 最小授权 IPC、调用者身份验证、Worker 重启后已消费/过期授权防重放实测；子/孙进程 OS 隔离专项。
- **NOT VERIFIED / 环境阻断**：本机真实 AppContainer 进程启动 `CreateProcessW(AppContainer) failed: 5`，4 个真实 AppContainer 用例失败（未跳过/未弱化），OS 层实际阻断、受控命令真实执行、子/孙进程证据本轮未取得；全量 883 passed / 4 failed / 153 skipped。
- **仍待后续**：真实 APP 真机确认正反验收（本机 `adb` 无设备）、真实微信入站全链、真实 APP 宿主对 A12 文件/命令/覆盖/删除确认端到端、确认服务持久化/多进程化与 SSE 推送；确认页当前 5s 轮询、进程内存储，不具备重启恢复/多进程可用性。
- **结论**：S3/S4 仍未完整通过，阶段 C 继续阻断；不 Push、不合并 main、不部署，等待 Codex 验收。

## 第十二轮状态：P1-A12-06 覆盖中断一致性修复（2026-12-18，基于 `5daadca`）

- **已关闭**：P1-A12-06 覆盖两步提交导致原路径在中断后消失——`win32_file.PinnedFile.replace_with` 改为完整暂存并 `fsync`、提交前复核固定对象身份、再用 `ReplaceFileW` 原子替换；`broker.overwrite_file` 不再生成 `.bak`；Broker 启动时清理暂存并恢复旧版遗留 `.bak`。真实 Windows 子进程在替换前/后退出码 76 的回归与旧备份恢复用例均通过，`ControlledFileCommitTests` 12 passed。
- **验证**：`test_host_isolation_ops.py` 排除 AppContainer 环境用例 21 passed / 1 deselected；8 个相关测试文件 61 passed / 4 failed（均为本机 `CreateProcessW(AppContainer) failed: 5`，未跳过/弱化）；全量后端 885 passed / 4 failed / 153 skipped；架构检查与 `git diff --check` 通过。
- **仍待后续（不因本轮修复消失）**：Desktop Interaction Worker 白名单业务动作、观察/控制授权分离与目标校验；Named Pipe/Loopback 最小授权 IPC 与 Worker 重启后已消费/过期授权防重放实测；子/孙进程 OS 隔离实测；真实 APP 宿主确认与真机正反验收；真实微信入站全链；确认服务持久化/多进程化/SSE。S3/S4 仍未完整通过，阶段 C 继续阻断，不 Push。

## 第十三轮状态：文件提交事务化与边界收口（2026-12-18，基于 `25bb2b4`）

- **已关闭**：
  - P1-A12-06：覆盖不再依赖 `ReplaceFileW` 的路径交换与失败语义，改为固定目标及父目录句柄链 + 服务受管事务目录（完整旧版备份、新版暂存、原子清单）+ 同一目标句柄写入/回滚；部分写入崩溃或写入 API 失败可自动回滚或保留可验证事务包，Broker 重启时校验归属、身份、新旧摘要后恢复/清理。证据：`test_host_isolation_ops.py` 真实子进程写入前/部分写入后/写完清理前退出、可恢复/不可恢复写入失败用例；`ControlledFileCommitTests` **16 passed**。
  - P1-A12-07：移除用户目录 `.bak`/`.tmp` 扫描恢复/清理；启动恢复只处理受管 `.echo-host-isolation-tx/<32hex>/` 事务，用户目录同名仿旧备份、暂存文件、孤立备份和“部分目标 + 旧备份”均保持原样。证据：`test_startup_recovery_never_touches_user_backup_or_staging_like_files`。
  - P1-A12-08：审批身份包含文件+父目录身份，覆盖审批后父目录替换（即使新旧同名同内容）被拒；目标句柄与父目录链锁阻止提交期间并发替换/写入/重命名；备份摘要不匹配或事务目标越出写 scope 时拒绝恢复并保留原样。证据：`test_overwrite_rejects_parent_directory_replaced_after_approval`、`test_overwrite_pins_target_and_parent_directories_during_commit`、`test_startup_recovery_requires_matching_hash_and_owned_target`。
- **本轮验证**：`test_host_isolation_ops.py -k "not AppContainer"` **25 passed, 1 deselected**；全量后端 **889 passed, 4 failed, 153 skipped**（4 failed 为本机 `CreateProcessW(AppContainer) failed: 5` 既有环境阻断，未跳过或弱化）；`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。
- **Follow-up（不阻断本轮定点复验）**：
  - P2：覆盖采用固定句柄就地写，不具备跨多扇区的单次原子可见性；崩溃瞬间目标可能是部分内容，只有 Broker 下次启动才恢复。后续可评估独立事务卷/文件系统级快照或更细的崩溃恢复时机。
  - P2：启动恢复目前只在 Broker 初始化执行，长驻进程中若需处理遗留事务仍需重启或新增受控恢复入口。
  - 仍阻断（P1，承接第十二轮）：Desktop Interaction Worker 真实桌面白名单动作与观察/控制分离；Named Pipe/Loopback 最小授权 IPC 与 Worker 重启防重放；真实 OS 子孙进程隔离实测（本机 AppContainer 环境阻断）；真实 APP 宿主确认与真机正反验收；真实微信入站全链；确认服务持久化/多进程化/SSE。**S3/S4 仍未完整通过，阶段 C 继续阻断，不 Push。**

## 第十四轮状态：未决事务防后续提交、恢复归属与恢复目录权限（2026-12-18，基于 `39c7cfc`）

- **本轮已修复（待 Codex 定点复验）**：
  - P1-A12-06 后续提交竞争：`win32_file._pending_transaction_for` + `PinnedFile.overwrite_with` / `WindowsFileCommit.assert_no_pending_transaction` 阻止同一目标在第一笔可恢复事务未处理前再次覆盖、删除或创建（`pending_transaction`）；Broker 的 create/overwrite/delete 在 pin/写入前调用该防护。`_recover_one_transaction` 同时校验备份/暂存摘要与当前内容归属，只对旧版/新版或可归属的写入/回滚中断混合态恢复旧版；其他后来内容保留目标与事务并记 warning。`_is_own_partial_state` 收紧长内容回滚判定（要求长度等于新内容长度），避免把更长后来内容误判为旧事务混合态。证据：`test_failed_first_overwrite_blocks_second_commit_until_recovery`、`test_startup_recovery_preserves_unattributable_later_content_and_blocks_commits`、`ControlledFileCommitTests` **19 passed**。
  - 恢复目录权限：`policy.is_reserved_transaction_path` 在 Broker `issue_grant`（读/新建/覆盖/删除及审批签发）与 `win32_file._open_verified` 拒绝 `.echo-host-isolation-tx` 内路径（`reserved_transaction_path`）；普通文件接口不能读取、审批或删除 `backup.bin`/`staging.bin`/`manifest.json`。证据：`test_transaction_material_is_reserved_from_regular_file_apis`。
- **本轮验证**：`test_host_isolation_ops.py -k "not AppContainer"` **28 passed, 1 deselected**；`test_host_isolation.py -k "not AppContainer"` **11 passed, 4 deselected**；全量后端 **892 passed, 4 failed, 153 skipped**（4 failed 为本机既有 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过或弱化）；`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。
- **Follow-up（不阻断本轮定点复验）**：
  - P2：恢复归属使用“固定对象身份 + 备份/暂存摘要 + 当前内容是否为新旧混合态”的可验证判据；若外部直接写文件恰好写出与旧事务混合态完全相同的字节，内容层无法区分。服务内后续提交已被未决事务防护阻断；若需更强证明，后续可在清单增加单调版本/客户端代次并配合下游写入路径校验。
  - P2：`_pending_transaction_for` 每次变更扫描全部受管事务清单，事务量很大时需索引/缓存优化；当前按目录规模线性扫描，不改变隔离语义。
  - P2：无有效清单的孤立事务目录无法自动判定归属，恢复会保留现场；后续可提供只读诊断/受控清理运维入口，不自动删除。
  - 环境记录：真实 AppContainer 4 个集成用例仍受本机 `CreateProcessW(AppContainer) failed: 5` 阻断；Desktop Interaction Worker、最小授权 IPC/重启防重放、真实 OS 子孙进程隔离实测、真实 APP 宿主确认与真机流程、真实微信入站全链仍未验证。**S3/S4 仍未完整通过，阶段 C 继续阻断，不 Push。**

## 第十五轮状态：启动恢复冲突保留（2026-12-18，基于 `ad58d05`）

- **已处理（待 Codex 定点复验）**：
  - P1-A12-06 启动恢复误判：`win32_file._recover_one_transaction` 不再依据新旧字节前缀/后缀/混合形态推断写入归属，删除 `_is_own_partial_state` 等辅助函数。启动恢复仅清理当前内容完整等于旧备份或新暂存的已结算事务，不写目标；其他内容（含真实半写、合法后来编辑）保留目标与事务材料并记录 `host_isolation.transaction_recovery_conflict`。未决事务在 Broker 重启后继续阻止同目标 create/overwrite/delete（`pending_transaction`）。证据：`test_startup_recovery_preserves_later_color_only_edit`（新增，复现「蓝色／待处理」「金色／已发货」→「金色／待处理」）、更新后的子进程中断/API 失败/首笔失败/摘要校验用例；`ControlledFileCommitTests` **20 passed**。
- **本轮验证**：`test_host_isolation_ops.py` + `test_host_isolation.py` `-k "not AppContainer"` **40 passed, 5 deselected, 5 warnings**；全量后端 **893 passed, 4 failed, 153 skipped, 41 warnings**（4 failed 为本机既有 `CreateProcessW(AppContainer) failed: 5` 环境阻断，未跳过或弱化）；`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。未改动客户端。
- **Follow-up（不阻断本轮定点复验）**：
  - P2（取代上轮“内容混合态归属”项）：启动恢复不再自动回滚无法证明归属的中间内容；需要设计可信处置/恢复入口（显式人工确认、诊断信息与审计），在此之前冲突目标保留目标与事务包并由 Broker 持续拒绝写入/删除/创建，不做自动清理或自动回滚。
  - P2：`_pending_transaction_for` 每次变更扫描全部受管事务清单，事务量很大时需索引/缓存优化；当前按目录规模线性扫描，不改变隔离语义。
  - P2：无有效清单或无法校验的孤立事务目录/冲突事务保留现场；后续可提供只读诊断/受控清理运维入口，不自动删除。
  - 环境/阶段阻断：真实 AppContainer 4 个集成用例仍受本机 `CreateProcessW(AppContainer) failed: 5` 阻断；可信处置入口、Desktop Interaction Worker、最小授权 IPC/重启防重放、真实 OS 子孙进程隔离实测、真实 APP 宿主确认与真机流程、真实微信入站全链仍未验证。**S3/S4 仍未完整通过，阶段 C 继续阻断，不 Push。**

## 第十六轮状态：A-2 正确性 P1 修复（2026-12-19，基于 `ad58d05`/`b48a8e0`）

- **本轮已修复（待 Codex 定点复验）**：
  - P1-A5-01：`contact_policy.decide_contact` 将 Echo 自建日程纳入 `allow_spontaneous_chat`；`proactive_chat/application/worker.py` 在生成后、持久化/外发前重新读取最新偏好和任务归属，覆盖普通主动、提醒、Echo 自建日程与 Presence Goal，保留显式用户提醒例外及 Fencing。证据：`test_a5_contact_preferences.py` 新增生成期间偏好切换、自建日程开关用例。
  - P1-A7-01：微信路由在 202 前调用 `persist_wechat_inbound_message` 同步写入用户消息和附件，失败返回 503 且不入后台任务；`add_inbound_message`/`record_inbound_message` 使用 `(user_id, client_message_id)` 唯一索引与 `_wechat_client_message_id(chat, local_id, content, source_created_at)` 幂等键；重试只返回已有记录且不再派发；`GenerateChatReply` 对既有 user id 只追加 assistant，历史截止到该消息之前。证据：`test_a7_wechat_images.py`、`test_chat_postgres_repository.py`。
  - P1-A7-02：新增 `get_chat_message_detail_for_channel` 与 `GET /chat/messages/{message_id}?channel=app_chat`（`get_current_user` 鉴权，按用户/渠道/可见性过滤，返回 `image` detail part），原列表摘要不变。证据：`test_a7_wechat_images.py` 新详情/权限/渠道用例。
- **本轮验证**：定向 42 passed；受影响 10 文件（命令见 `A_PHASE_2_CORRECTNESS_REPORT.md` 第八节）203 passed, 3 skipped, 14 subtests passed；最终全量后端 **944 passed, 153 skipped, 0 failed, 2 warnings, 238 subtests passed in 19.83s**（首轮曾出现真实 AppContainer 环境失败 4 项，未跳过/弱化，最终复跑全部通过）；`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。真实 PostgreSQL 隔离写入/回查与真实微信桥/真机图片显示未运行，保持 **NOT VERIFIED**。
- **Follow-up**：
  - P2：微信入站事件幂等键目前由 `chat + local_id + content + source_created_at` 推导；若上游桥在重试时改写 `source_created_at` 或同一 local_id 被彻底复用，需桥侧稳定事件 ID 才能更强幂等（本轮按既有 `_wechat_client_message_id` 口径）。
  - P2：原图回查当前返回 data URL 详情，客户端真机图片展示/缓存/大小预算仍未实现，不阻断后端复验。
  - P2：A-2 真实 PostgreSQL 隔离写入与回查测试需要 `ECHO_A1_TEST_DATABASE_URL` 环境，本轮跳过，需在 CI/可用数据库环境补证。
  - 阶段阻断不变：**A-2 等待 Codex 定点复验，S3/S4 与阶段 B/C 继续阻断，不 Push。**
