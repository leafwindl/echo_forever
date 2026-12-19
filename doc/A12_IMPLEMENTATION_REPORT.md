# A12 文件与执行边界实施报告（2026-12-16）

## 结论

- 提交：`c51b7eb feat(A12): add host authorization broker and AppContainer file worker`（分支 `feat/echo-a6-a12-a13-hardening`，未 Push，待 Codex 审查）。
- 状态：**PARTIAL — 已落地「Authorization Broker + AppContainer File Worker 最小只读闭环」，真实 Windows AppContainer 实测通过；命令执行、桌面交互、写入与完整 IPC 未实现，不得标 PASS。**
- 无数据库迁移；未改动已验收业务代码路径。

## 已实现（IMPLEMENTED / TESTED）

1. **Authorization Broker**（`Echo-backend/features/host_isolation/application/broker.py`、`domain/policy.py`）
   - Principal 显式携带 `authenticated` 与 `user_id`；未认证、user_id 与请求不一致一律拒绝并审计。
   - 仅开放 `OperationType.READ_FILE`（当前消费者）；其它操作未开放。
   - 目标规范化：拒绝空值/NUL、`..`、根外路径、根到目标路径上任一符号链接/Junction（reparse point），解析后必须仍在允许根内且为普通文件。
   - 单次授权：grant 绑定 user/conversation/operation/canonical target/parameters digest/签发与过期时间；TTL 默认 30s；Lock 内原子单次消费（并发 8 线程仅一次成功）；撤销/过期/重放/参数摘要不一致均拒绝并记录审计。
   - AST/纯领域逻辑无 SQL、无基础设施依赖；失败时 worker 零调用（单测断言）。
2. **AppContainer File Worker**（`Echo-backend/features/host_isolation/infrastructure/appcontainer.py`、`file_worker.ps1`）
   - Windows ctypes 调 `userenv!CreateAppContainerProfile` 创建随机名 Profile 与 SID；`CreateProcessW` + `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES` 启动 PowerShell worker；仅对该次临时目录授予 AppContainer SID `(OI)(CI)(RX)`。
   - Worker 通过 P/Invoke `GetTokenInformation(TokenIsAppContainer=29)` 自检，非 AppContainer 直接返回 `not_appcontainer` 退出（普通令牌直跑脚本被拒）。
   - 输入文件由 Broker 复制到一次性 staging 目录；原始允许根/文件路径不交给 worker，任务后删除 staging 并关闭 Profile。
   - 请求信封由 Broker 进程内 RSA-2048 私钥签名（PKCS1v15 SHA-256）；公钥在启动时嵌入编码后的 worker 脚本；伪造签名/过期均被 worker 拒绝；worker 返回 `{"ok":true,"appcontainer":true}` 且 Broker 校验该标记。
   - Worker 内部再做相对路径校验、路径前缀检查、逐级 reparse point 检查、大小上限与文件存在检查；输出内容 base64 回传。
   - 失败关闭：Broker 把解析/协议/worker 错误转换为 `AuthorizationError(worker_failure/worker_protocol_error)`，不返回数据；每次允许/拒绝写结构化审计（logger + `audit_events`）。
3. **测试**（`Echo-backend/tests/test_host_isolation.py`，15 例）
   - 单测（11）：授权成功执行一次；未认证拒绝且零 worker 调用；主体不匹配拒绝；根外路径拒绝；`..` 拒绝；Windows Junction 逃逸拒绝；过期拒绝；撤销拒绝；重放拒绝；参数摘要不一致拒绝；并发消费仅一次成功。
   - 真实 Windows 集成（4，未跳过）：Broker 经真实 AppContainer worker 读取 UTF-8 文件成功并审计 `executed`；根外读取在进入 worker 前拒绝；伪造签名信封被 worker 以 `invalid_signature` 拒绝；普通令牌直接运行 `file_worker.ps1` 输出 `not_appcontainer` 并非零退出。
   - 命令与结果：`python -B -m pytest Echo-backend/tests/test_host_isolation.py Echo-backend/tests/test_untrusted_tool_content.py -q` → **25 passed in 5.45s**（含 A13 10 例）；`python -B scripts/check_architecture.py` → **Architecture check passed**。

## 未实现 / NOT VERIFIED（阻断 S3 完整验收）

- **命令执行（File/Command Worker 命令能力）**：未实现；无程序级命令策略、无 `-EncodedCommand`/下载执行/别名绕过拦截、无独立命令允许清单。
- **Desktop Interaction Worker**：未实现；无白名单业务动作、无目标应用/窗口身份校验、无观察/控制授权分离；既有 `DesktopService`/`DesktopNodeHub` 直派入口尚未接入 Broker 或关闭。
- **写入/提交服务**：仅实现只读最小闭环；无隔离工作区写入、无 only-create 受控提交、无覆盖/删除一次性授权、无 TOCTOU/重解析点复检。
- **IPC**：当前通过匿名管道 + 签名信封调用一次性 worker 进程；未实现 Named Pipe/Loopback 授权 IPC，未有 Worker 重启后过期授权不可复用的持久化 nonce 测试（当前每请求新进程 + 30s TTL，但持久 nonce 防重放未覆盖）。
- **子进程隔离**：本次 worker 不派生子进程；子/孙进程继承容器身份未由本功能测试（仅历史 PoC 报告），命令执行实现后需重测。
- **旧入口收口**：`actions.py`/`dsh.py`/`DesktopService`/`DesktopNodeHub` 等现有宿主执行路径未接入此 Broker，S3 风险仍存在。
- **S3/S4 阶段门槛未通过**；不得进入 C 阶段；不合并 main、不部署生产。

## 从 PoC 到实现的差异

- 修正了初版探针 `CreateAppContainerProfile` 误放 `advapi32` 的错误（该函数导出在 `userenv.dll`）；修正 worker P/Invoke `CloseHandle` 应来自 `kernel32.dll`；修正后真实 AppContainer 集成测试全绿。
- 原 PoC 使用 PowerShell `-EncodedCommand` 仅作为验证手段，本实现把它作为从 Broker 代码内联启动 worker 的载体（worker 自身有签名验证与 AppContainer 自检），并非暴露给模型的命令执行能力；命令策略仍未实现。

## 复审 P1 修复记录（Codex BLOCK 后）

- **A12-01 认证入口与旧 Host 入口收口**：
  - 新增 `Echo-backend/features/host_isolation/infrastructure/container.py`（进程级 Broker 单例）与 `Echo-backend/features/host_isolation/interface/router.py`：`POST /api/host-isolation/read` 通过现有 `get_current_user`（签名 Bearer token）构造 `Principal(user_id=..., session_id="bearer-token", authenticated=True)`，从服务端配置 `HOST_ISOLATION_ALLOWED_ROOT` 决定允许根目录；未配置时 403 `host_isolation_not_configured`，`AuthorizationError` 转 403 并返回错误码，成功经 Broker 授权后仅返回隔离读取的 base64 内容。`Echo-backend/main.py` 已注册该路由，`Echo-backend/shared/config/settings.py` 增加 `host_isolation_allowed_root`。
  - 关闭旧 Host 执行入口 `dsh_task`：`Echo-backend/features/desktop/application/desktop_service.py` 在目标校验/选择节点前抛出 `DesktopActionError("host_execution_requires_broker", ...)`；`desktop_node/echo_desktop/client.py::_execute` 对 `dsh_task` 在 `auto_approve` 判断之前直接拒绝，即使节点自动批准也不能执行宿主任务。`exec`（remote_command）仍保留给既有微信功能，未纳入本轮 Broker；Desktop Interaction Worker、Command Worker、写入/提交服务仍 **NOT VERIFIED**。
  - 测试新增于 `Echo-backend/tests/test_review_fixes.py`（DesktopService 拒绝 `dsh_task` 且消息明确要求 Broker；HTTP 入口从认证 `CurrentUser` 构造 Principal、未认证请求 401/403、`test_review_fixes.py` 7 passed）及 `test_host_isolation.py` 既有 Broker 单元测试（12 passed）。
- **A12-02 句柄绑定读取与硬链接/TOCTOU 防护**：
  - `Echo-backend/features/host_isolation/domain/policy.py::canonicalize_target` 拒绝 `st_nlink > 1` 的硬链接（`hard_link_rejected`）。
  - `Echo-backend/features/host_isolation/infrastructure/appcontainer.py` 新增 `_read_verified_source`：用 `CreateFileW(FILE_FLAG_OPEN_REPARSE_POINT)` 打开源文件，`GetFileInformationByHandle` 校验非重解析点、非目录、非硬链接、大小在上限内，随后通过 `msvcrt.open_osfhandle` 从同一句柄读取最多 `max_bytes+1` 字节；`read_for_grant` 仅把该已校验字节写入 staging，不再对源路径二次 `copyfile`/重新 stat，从而消除检查与复制之间的路径 TOCTOU。
  - 测试新增于 `Echo-backend/tests/test_review_fixes.py`（硬链接拒绝）；真实 AppContainer 集成测试在本轮运行环境出现 `CreateProcessW(AppContainer) failed: 5`（Windows 拒绝创建 AppContainer 子进程，Broker 单元 12 passed；此前审查轮曾真实通过），本轮无法在该环境重验真实 AppContainer 执行路径，标记为环境阻断/NOT VERIFIED，不能宣称真实 Windows 集成全绿。
- 回归：定向 155 passed（A13/A6 相关，追加 2 例后该批为 157）+ 29 passed（desktop/wechat）+ 12 passed（Broker 单测）+ 架构检查通过；全量 841 passed / 153 skipped / 3 failed；`test_host_isolation.py` 3 个真实 AppContainer 集成用例在本轮环境失败（见上）。
- 仍未完成：Command Worker（程序级命令策略、拒绝 `-EncodedCommand`/下载执行/别名绕过、独立白名单、子进程隔离实测）、Desktop Interaction Worker（白名单业务动作、目标身份校验、观察/控制授权分离）、隔离写入/受控 only-create 提交服务、Named Pipe/Loopback 最小授权 IPC 与重启过期授权不可复用实测、旧 DesktopService/DesktopNodeHub 其它入口统一收口。S3 仍未通过。

## 第二轮复审 P1 修复记录（2026-12-17，基于 `8c3cd9f`）

- **A12-01 认证入口按账号限定范围**：
  - `Echo-backend/features/host_isolation/domain/policy.py` 新增 `parse_account_scopes`（解析服务端配置 JSON `{user_id: [relative_path, ...]}`，拒绝绝对路径、盘符、`..`、空值；空配置表示无人可读）与 `target_within_account_scopes`（解析 scope 真实路径，要求仍在允许根内且目标位于该 scope 下）。
  - `AuthorizationBroker.issue_grant` 在规范化前检查账号是否已配置读权限，规范化后检查目标是否落在该账号 scope 内；`Grant` 增加 `allowed_root`，写入根目录的真实规范路径。无权限/越界分别拒绝为 `account_not_authorized`/`outside_account_scope` 并审计。
  - `Echo-backend/features/host_isolation/interface/router.py` 接入 `HOST_ISOLATION_ACCOUNT_SCOPES_JSON`（`settings.py` 新增，默认空）；根目录未配置、平台不支持、scope 配置无效、账号未授权均 fail-closed 403。HTTP 仍以现有 Bearer `get_current_user` 身份构造 Principal，仅开放 `READ_FILE`；未授权账号即使知道另一账号文件路径也无法取得授权。
  - `Echo-backend/features/host_isolation/infrastructure/container.py` 改为在函数内延迟导入 `AppContainerFileWorker`，Broker 必须传入 `account_scopes`。`Echo-backend/tests/test_review_fixes.py` 新增真实 Broker + 只读 Fake Worker + TestClient 两账号集成测试：user-a 读取自身 scope 成功、user-b 读取 user-a 文件被拒且零执行、未列名账号被拒，审计仅记录 user-a 的 `read_file` 成功。
  - 仍未完成：这仅收口新 HTTP 入口；旧 Desktop/`exec` 等宿主执行路径未统一接入 Broker（S3 仍不通过），用户确认 UI 等 A13 主流程限制仍在。
- **A12-02 读取字节前绑定打开对象与授权根/目标**：
  - `Echo-backend/features/host_isolation/infrastructure/appcontainer.py` 的 `_read_verified_source` 在 `open_osfhandle`/读取字节之前调用 `GetFinalPathNameByHandleW(FILE_NAME_NORMALIZED)`，将已打开对象的最终规范路径与 `allowed_root`、`expected_target` 比对；不在根内拒绝为 `source_outside_allowed_root`，与已授权目标不一致拒绝为 `source_path_mismatch`，避免路径检查与实际打开对象分离。
  - 移除 `appcontainer.py` 顶层 `import msvcrt` 并延迟到读取函数内，修复 Linux 启动时导入隔离路由触发 `ModuleNotFoundError: No module named 'msvcrt'`；新增 `test_review_fixes.py` 断言导入 `features.host_isolation.interface.router` / `infrastructure.container` 不会加载 `appcontainer` 模块；真实 Windows 句柄校验测试覆盖正确读取、目标不一致拒绝、根外拒绝。
- **验证（2026-12-17）**：定向 `pytest Echo-backend/tests/test_review_fixes.py Echo-backend/tests/test_agent_feature.py Echo-backend/tests/test_untrusted_tool_content.py Echo-backend/tests/test_host_isolation.py -k "not AppContainerFileWorkerIntegrationTests"` → **113 passed, 4 deselected**；`python -B scripts/check_architecture.py` → **Architecture check passed**；全量 `pytest Echo-backend/tests -q` → **847 passed, 3 failed, 153 skipped**，3 个失败仍为真实 `AppContainerFileWorkerIntegrationTests` 在本机 `CreateProcessW(AppContainer) failed: 5`（环境阻断，未跳过/未弱化；Codex 上一轮在其环境全过，但本轮未重验通过）。
- **Linux 导入验证**：WSL Ubuntu 用系统 `python3 -B` 实际导入 `features.host_isolation.domain.policy` 与 `features.host_isolation.infrastructure.container` 成功（`os.name=posix`）；WSL 未安装 `fastapi`，因此未完成 `interface.router` 及完整应用在 Linux 启动的验证，如实标记为部分验证/未验证。Windows 交付环境不受该缺失影响。
- **遗留**：Command Worker、Desktop Interaction Worker、写入/提交服务、Named Pipe/Loopback 授权 IPC、旧入口全量收口仍为 **NOT VERIFIED**，S3/S4 未通过。

## 第三轮复审 P1 修复记录（2026-12-17，基于 `e89d789`）

- **A12-01 账号 scope 拒绝重解析点并绑定已校验目录**：
  - `Echo-backend/features/host_isolation/domain/policy.py` 的 `target_within_account_scopes` 改为调用新增 `resolve_account_scope(root, scope)`：对每个 scope 及其祖先逐级 `os.lstat`，任一层级为符号链接/Junction 等重解析点即抛 `scope_reparse_point_rejected`，不再用 `Path.resolve()` 把 scope 静默指向其他账号目录；新增 `match_account_scope(root, canonical_target, scopes) -> str | None`，返回命中的已校验账号 scope 目录。
  - `AuthorizationBroker.issue_grant` 签发前调用 `match_account_scope`，通过后将 `Grant.allowed_root` 绑定为该已校验账号 scope 目录（而不是全局根或解析后的他处路径）；重解析点、未授权账号、越界目标均拒发并审计。
  - `Echo-backend/tests/test_review_fixes.py` 新增真实 Windows Junction 用例：账号 A 的 scope `a` 是指向账号 B 目录 `b` 的 Junction 时，HTTP/服务入口不签发授权（`scope_reparse_point_rejected`）、Worker 零调用且审计记录拒绝；账号 B 的普通目录 scope `b/sub` 可正常签发且 `allowed_root` 绑定到该校验目录、`read_file` 返回自身文件。
- **验证**：定向 **16 passed**（见 A13 第三轮记录）；A13/A6/A12 相关回归 **141 passed, 3 skipped, 3 failed**（3 failed 为本机 `CreateProcessW(AppContainer) failed: 5` 环境阻断）；架构检查通过。
- **遗留不变**：Command Worker、Desktop Interaction Worker、隔离写入/受控提交、最小 IPC、旧宿主入口全量收口仍为 **NOT VERIFIED**；S3 未通过。

## 第七轮：P0 可信确认入口与 P1 旧宿主执行面收口（2026-12-17，基于 `7a5b0ce`）

- **P0 生产可信确认闭环（后端 API）**：
  - 新增 `Echo-backend/features/agent/application/confirmations.py`：`ConfirmationService` 在门禁拒绝时保存待确认请求（服务端生成 ID，绑定 user/conversation/mode/run/tool/effect/参数摘要/来源，TTL 默认 600s）；`confirm(user_id, id, executor)` 校验归属、状态与摘要后，经现有 `UserAuthorizationService.issue_grant` 签发普通一次性授权，并让 `ToolExecutor/ToolTrustGate` 重新校验后执行一次；`reject` 只允许本人 pending 请求；并发确认只有一次进入执行；参数变化、跨用户、过期、已消费/重放均零执行。
  - `Echo-backend/features/agent/application/execute_tool.py` 在门禁命中 `untrusted_high_risk_requires_confirmation` 且非确认重放时创建 pending，并在失败结果的 `data` 中返回 `confirmation_id/confirmation_status/expires_at`，handler 不调用；`ToolExecutionContext.is_confirmation_resume` 仅由确认服务设置，防止失败确认再次生成 pending。工具调用/模型/外部内容不能直接签发授权。
  - 新增认证 HTTP 入口（`features/chat/interface/router.py`，均 `Depends(get_current_user)`）：`GET /chat/confirmations`、`POST /chat/confirmations/{id}/confirm`、`POST /chat/confirmations/{id}/reject`；列表与确认/拒绝均按当前登录用户隔离，跨用户返回 404，过期 410，状态冲突 409。
  - 当前限制：确认请求存放在进程内内存（单进程有效、重启丢失、多进程不共享）；未新增 APP 确认页面或 SSE 推送，客户端需通过上述 API 查询/确认/拒绝。已记录 Follow-up。
- **P1 旧宿主执行面收口**：`Echo-backend/features/agent/infrastructure/tools/computer_tools.py` 中 `computer_click/type/key/exec/launch` 在 handler 入口返回 `FAILED(host_execution_requires_broker)`，不派发到宿主；`computer_screenshot` 等只读工具保留。`desktop_dsh_task` 沿用 Broker 门禁拒绝。固定微信桥内部命令不在此列，未破坏既有消息能力。
- **验证（2026-12-17）**：`test_host_execution_closed.py + test_agent_tool_surface.py + test_trusted_confirmation.py + test_untrusted_tool_content.py + test_review_fixes.py` → **40 passed**；`test_agent_feature.py + test_chat_feature.py + test_async_chat_feature.py + test_desktop_remote_command.py + test_internal_history_isolation.py + test_history_source_labels.py + test_summary_sources.py` → **224 passed, 3 skipped**；全量 `pytest Echo-backend/tests -q` → **859 passed, 3 failed, 153 skipped**（3 failed 为本机真实 `AppContainerFileWorkerIntegrationTests`：`CreateProcessW(AppContainer) failed: 5` / 临时目录 ACL 拒绝，环境阻断，未跳过或弱化测试）；`scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。
- **仍未完成**：Command Worker（程序级命令策略、拒绝 `-EncodedCommand`/下载执行/别名绕过、子/孙进程隔离实测）、Desktop Interaction Worker（白名单业务动作与目标校验）、隔离写入/only-create 提交、Named Pipe/Loopback 授权 IPC 与跨重启防重放、确认服务持久化/多进程化、APP 确认 UI/SSE。**S3 仍未通过，阶段 C 仍阻断。**

## 第九轮：A12 受控文件提交与程序级命令策略（2026-12-18，基于 `9519ff4`）

- **受控文件提交服务**：`features/host_isolation/domain/policy.py` 增加 `CREATE_FILE/OVERWRITE_FILE/DELETE_FILE/RUN_COMMAND` 与 `canonicalize_destination`（只允许不存在的目标，父目录逐级拒绝重解析点）。`application/broker.py` 实现 `create_file`（`O_CREAT|O_EXCL` only-create，写失败清理）、`overwrite_file`（一次性授权绑定目标、旧内容 SHA-256 与新内容摘要；临时文件 + 原子替换，替换前复核重解析点/硬链接与旧摘要）、`delete_file`（绑定目标与旧内容摘要，复核硬链接/重解析点）。所有操作先由 Broker 校验登录身份、账号 scope、参数摘要并原子消费单次授权，再提交；拒绝/失败均审计。
- **程序级命令策略与真实 AppContainer 命令执行**：`CommandPolicy` 只允许 `whoami.exe`/`hostname.exe` 且无参数，显式拒绝 PowerShell/Pwsh/Cmd/下载器、`-EncodedCommand` 等参数；`AppContainerFileWorker.run` 在真实 AppContainer 内以固定 System32 程序路径 + `list2cmdline` 参数启动（无 shell）。本机真实验证 `whoami.exe` 退出码 0 并输出用户名。
- **认证 HTTP 入口**：`features/host_isolation/interface/router.py` 在现有 `Depends(get_current_user)` 身份、账号 scope 与配置根启用校验下增加 `POST /api/host-isolation/files`、`PUT /api/host-isolation/files`、`POST /api/host-isolation/files/delete`、`POST /api/host-isolation/commands`；请求体不能自报用户身份，路径/摘要/命令全部由服务端复核。
- **验证**：`test_host_isolation_ops.py + test_host_isolation.py` → **24 passed, 6 subtests passed**（含真实 Windows AppContainer 命令集成 1 例）；全量后端 `pytest Echo-backend/tests -q` → **876 passed, 153 skipped, 0 failed, 221 subtests passed**；`scripts/check_architecture.py` 通过；`git diff --check` 通过。实现提交 `8123ecc`（父 `9519ff4`）。
- **仍未完成**：Desktop Interaction Worker（白名单业务动作、目标应用/窗口身份校验、观察/控制授权分离）、Named Pipe/Loopback 最小授权 IPC 与跨重启过期授权不可复用实测、文件覆盖/删除/命令入口的真实 APP 确认 UI/端到端验证、子/孙进程隔离专项实测。**S3 仍未通过，阶段 C 仍阻断。**

## 第十轮：P1-A12-04 / P1-A12-05 修复（2026-12-18，基于 `85a0be2`）

- **只读 scope 与写权限分离（P1-A12-04）**：`HOST_ISOLATION_WRITE_SCOPES_JSON` 显式配置每个账号可写的相对路径（默认空）；文件创建/覆盖/删除必须同时命中读 scope 与写 scope，命令仅允许配置了非空写 scope 的账号。旧 `HOST_ISOLATION_ACCOUNT_SCOPES_JSON` 只保留读取语义，不再自动放行修改或命令；未显式配置时写/删/命令一律拒绝（`write_not_authorized` / `outside_write_scope`），且不派发 Worker。
- **单次审批与消费（P1-A12-05）**：`AuthorizationBroker` 新增 `approve_overwrite` / `approve_delete` / `approve_command`，为已认证用户签发绑定账号、操作类型、规范化目标、参数摘要/旧内容摘要的一次性审批；执行 `overwrite_file` / `delete_file` / `run_command` 必须提供 `approval_id`，Broker 只消费预签发审批，不再在执行请求内自动签发。重复提交、换用户、换目标或参数、已过期、已撤销均在 handler/Worker 前拒绝且不产生副作用；删除成功后重放返回稳定的 `replayed`。
- **认证 HTTP 入口**：在现有 `Depends(get_current_user)` 认证与账号 scope 校验下，新增 `POST /api/host-isolation/files/overwrite-approvals`、`POST /api/host-isolation/files/delete-approvals`、`POST /api/host-isolation/commands/approvals` 返回 `{approval_id, expires_at}`；对应执行端点要求 `approval_id`（缺失 422，错误/重放/越界 403）。该后端 HTTP 审批入口是当前实现的**可信用户确认签发入口**；真实 APP 确认页面/SSE 通知仍未实现，模型或外部内容不能签发授权。
- **测试与验证**：改写 `Echo-backend/tests/test_host_isolation_ops.py` 为 18 例（含真实 Windows AppContainer 命令集成 1 例），覆盖只读账号修改/审批/命令全拒且无副作用、写 scope 可窄于读 scope、覆盖/删除/命令审批绑定与单次消费、换目标/参数/用户与重放拒绝、HTTP 审批→执行→重复拒绝流程。定向 `test_host_isolation_ops.py + test_host_isolation.py + test_review_fixes.py` → **45 passed, 6 subtests passed**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **885 passed, 153 skipped, 2 warnings, 221 subtests passed**（0 failed）；`scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 通过。实现提交见本轮 Git Commit（等待 Codex 复验）。
- **仍未完成**：文件对象/外部并发修改证据；Desktop Interaction Worker（白名单业务动作、目标应用/窗口身份校验、观察/控制授权分离）；Named Pipe/Loopback 最小授权 IPC 与 Worker 重启后过期授权不可复用实测；子/孙进程隔离专项；真实 APP 确认 UI 端到端。**S3 仍未通过，阶段 C 仍阻断。**

## 第十一轮：文件提交最终对象绑定与收尾验收（2026-12-18，基于 `99f5cc7`）

- **文件提交最终对象绑定**：新增 `Echo-backend/features/host_isolation/infrastructure/win32_file.py`，在提交服务中固定已打开的同一文件句柄，校验卷序列号、文件索引与旧内容 SHA-256；`application/broker.py` 的覆盖/删除审批绑定具体文件身份，审批后、原子替换或删除前若目标被替换（即使内容摘要相同）即拒绝并返回参数不匹配，不使用路径重开绕过。保留 only-create（`O_CREAT|O_EXCL`）、旧内容校验、覆盖/删除单独一次性授权与审计。
- **新增证据**：`test_host_isolation_ops.py` 增加「审批后同内容新文件替换目标 → 覆盖/删除均拒绝、无 `.bak` 残留、原替换内容保持完整」2 例；`ControlledFileCommitTests` **10 passed**（本机真实 Windows 临时文件）。定向运行 `test_a13_source_e2e.py test_a13_cancel_authorization.py test_trusted_confirmation.py test_trusted_reminder_confirmation.py test_host_isolation.py test_host_isolation_ops.py test_review_fixes.py -q -k "not AppContainer"` → **57 passed, 5 deselected**。
- **全量与环境**：`python -B -m pytest Echo-backend/tests -q` → **883 passed, 4 failed, 153 skipped**；4 个失败均为本机真实 AppContainer 进程启动：`CreateProcessW(AppContainer) failed: 5`（`test_broker_reads_file_through_real_appcontainer`、`test_direct_worker_script_refuses_non_appcontainer_token`、`test_forged_envelope_is_rejected_by_worker`、`test_broker_runs_allowlisted_program_inside_real_appcontainer`），未跳过或弱化测试。`python -B scripts/check_architecture.py` 通过。
- **仍未完成（本轮如实标 NOT VERIFIED / BLOCKED）**：Desktop Interaction Worker（真实交互会话白名单业务动作、观察/控制授权分离、旧 `desktop_*` 宿主入口收口）；Named Pipe/Loopback 最小授权 IPC、调用者身份验证、Worker 重启后已消费/过期授权防重放实测；子/孙进程继承隔离专项；真实 APP 宿主确认流程（仅完成 Flutter 确认 API 消费者/页面与 Widget 测试，无真机证据）；真实微信桥与生产 DB。**S3 仍未通过，阶段 C 仍阻断；不 Push，等待 Codex 验收。**

## 第十二轮：P1-A12-06 覆盖中断一致性修复（2026-12-18，基于 `5daadca`）

- **问题与修复**：上一版 `overwrite_file` 先把原文件改名为 `.bak` 再创建新文件，进程在两步之间退出会让原路径消失。现改为 `win32_file.PinnedFile.replace_with()`：在目标同目录写入随机 `.echo-<16hex>.tmp` 暂存文件，完整 `flush` + `fsync` 后再校验一次目标路径仍指向已固定的文件对象，最后调用 `ReplaceFileW` 原子替换；旧文件句柄关闭后对象才释放。原路径在任意中断点都只会是完整旧版或完整新版，不再产生 `.bak` 重命名窗口。`broker.overwrite_file` 相应移除备份改名与异常补偿分支，继续保留账号/写 scope、单次授权、目标文件身份与新旧摘要绑定及审计。
- **恢复与清理**：`win32_file.recover_staging()` + `WindowsFileCommit.recover_staging()` 在 Broker 启动时扫描各写 scope 根目录，删除中断遗留的 `.echo-<16hex>.tmp`；对旧版本遗留的 `*.echo-<16hex>.bak`，目标缺失时恢复为原路径内容，目标存在时清理残留。恢复异常只记录 warning，不导致宿主启动失败。
- **Windows 中断回归**：`Echo-backend/tests/test_host_isolation_ops.py` 新增真实子进程用例，分别在实际 `ReplaceFileW` 之前/之后以退出码 76 立即终止进程：之前目标保持完整旧内容，仅有暂存文件且 Broker 重启后清理；之后目标为完整新内容，无暂存/备份残留。另加旧版 `.bak` 缺失目标恢复用例。`ControlledFileCommitTests` **12 passed**（本机真实 Windows 临时文件）。
- **验证**：`test_host_isolation_ops.py`（排除 AppContainer 环境用例）**21 passed, 1 deselected**；隔离/授权/确认/来源 8 个测试文件 **61 passed, 4 failed**（4 failed 均为本机 `CreateProcessW(AppContainer) failed: 5` 既有环境阻断，未跳过或弱化）；全量后端 **885 passed, 4 failed, 153 skipped**（同一 AppContainer 环境失败）；`scripts/check_architecture.py` **Architecture check passed**；`git diff --check` 通过。
- **仍未完成**：Desktop Interaction Worker、最小授权 IPC 与 Worker 重启防重放、真实 OS 层子孙进程隔离实测、真实 APP 宿主确认端到端、真实微信入站与真机验证。本轮结论仅覆盖 P1-A12-06 修复；**S3/S4 仍未通过，阶段 C 仍阻断，不 Push，等待 Codex 定点复验。**

## 第十三轮：文件提交事务化与边界收口（2026-12-18，基于 `25bb2b4`）

- **P1-A12-06（覆盖失败/中断可恢复）**：放弃依赖 `ReplaceFileW` 失败状态与路径重开的交换方式。`Echo-backend/features/host_isolation/infrastructure/win32_file.py` 改为把覆盖作为可恢复事务：先固定目标文件及从允许根到父目录的整条目录句柄链，随后在服务专用目录 `.echo-host-isolation-tx/<32hex>/` 完整落盘 `backup.bin`、`staging.bin` 与原子写入的 `manifest.json`（含事务标识、目标规范路径、目标复合身份、旧/新 SHA-256），再复核锁与摘要，最终只通过已固定的同一目标句柄写入、截断与 `fsync`。写入或摘要校验失败时先尝试用同一句柄恢复旧内容；回滚失败则保留可校验事务包并返回 `commit_failure`。Broker 启动时仅恢复服务目录内清单、目标归属（写 scope 内且文件+父目录身份匹配）与备份/暂存摘要均通过的已完成准备事务：目标为旧版或新版则清理事务，目标处于部分写入则用备份恢复后再清理；校验失败的包原样保留。该方案不提供跨多个扇区的单次原子写完保证：崩溃瞬间目标可能处于部分内容，但完整旧版备份与清单在独立事务目录中可验证恢复。
- **P1-A12-07（不触碰用户目录里的备份/暂存文件）**：删除旧版 `recover_staging` 扫描与“恢复/清理 `*.echo-<16hex>.bak`、`.echo-<16hex>.tmp`”逻辑；启动恢复完全不按用户目录文件名删除、覆盖或移动文件，只识别 `.echo-host-isolation-tx` 下受管事务目录。旧版本遗留在用户目录的备份/暂存文件即使与目标同名、与旧版格式同名，也保持原样。
- **P1-A12-08（并发与旧内容/父目录变化）**：审批身份扩展为“文件身份 | 父目录身份”，覆盖审批后替换父目录（即使新文件内容摘要和文件名相同）在提交前被拒绝为 `parameter_mismatch`。目标句柄以只读共享打开、父目录链句柄禁止删除共享，提交前复核一次并仅经固定句柄写入，使并发替换目标、打开写入、重命名父目录/子目录在写入前被 Windows 锁拒绝；回归还覆盖服务目录内备份摘要被篡改时拒绝恢复、清单目标位于写 scope 外时不执行恢复。
- **验证（真实 Windows 临时文件）**：`ControlledFileCommitTests` **16 passed**，包含子进程在写入前/部分写入后/写完清理前崩溃并重启恢复、注入写入 API 失败后自动回滚、回滚也失败时保留可恢复事务包、用户目录仿旧备份不动、父目录替换拒绝、并发改名/替换/写入锁定、摘要不匹配与越界归属拒绝。`test_host_isolation_ops.py -k "not AppContainer"` **25 passed, 1 deselected**。全量后端 `python -B -m pytest Echo-backend/tests -q` → **889 passed, 4 failed, 153 skipped**；4 个失败均为本机既有环境阻断 `CreateProcessW(AppContainer) failed: 5`（3 个文件 Worker 真实用例 + 1 个命令真实用例，未跳过或弱化）。`scripts/check_architecture.py` **Architecture check passed**；`git diff --check` 退出码 0。
- **结论边界**：本轮仅关闭 P1-A12-06/07/08 三项文件提交阻断；Desktop Interaction Worker、最小授权 IPC/重启防重放、真实 OS 子孙进程隔离、真实 APP 宿主确认与真机流程仍未完成/未验证，**S3/S4 仍未通过，阶段 C 仍阻断，不 Push，等待 Codex 定点复验。**

## 第十四轮：P1-A12-06 后续提交防护与恢复目录收口（2026-12-18，基于 `39c7cfc`）

- **未决事务阻止目标后续提交（P1-A12-06 收口）**：`Echo-backend/features/host_isolation/infrastructure/win32_file.py` 新增 `_pending_transaction_for(allowed_root, target)`，扫描 `.echo-host-isolation-tx` 下受管事务清单并匹配规范目标路径；`PinnedFile.overwrite_with` 在写入前拒绝 `pending_transaction`，`WindowsFileCommit.assert_no_pending_transaction` 供 Broker 在 `create_file`（授权校验后）、`overwrite_file`/`delete_file`（pin 前）调用。前一笔覆盖中断且回滚失败后，同一目标在 Broker 重启恢复前不能再次覆盖、删除或创建；不再出现第二笔提交成功后被旧事务回滚覆盖的情况。
- **恢复只归属本事务的中断内容**：`_recover_one_transaction` 同时校验 `backup.bin`/`staging.bin` 摘要，并读取已固定目标当前内容；仅当内容等于旧版/新版，或经 `_is_own_partial_state` 判定为可归属的写入/回滚中断混合态（旧版前缀、新版前缀、旧前缀+新中段+旧后缀）时才恢复旧版；其他内容（例如恢复流程部署前写入的后来成功版本）记录 warning 并保留目标与事务目录，不以旧备份覆盖。`cur_len > old_len` 的回滚混合判定严格要求长度等于新内容长度，避免把后来、更长的成功内容误判为本事务中断态。
- **恢复材料目录由提交服务独占**：`Echo-backend/features/host_isolation/domain/policy.py` 新增 `HOST_TRANSACTION_DIR_NAME` 与 `is_reserved_transaction_path`；`broker.py::issue_grant` 对读/新建/覆盖/删除授权及审批签发前统一拒绝保留目录路径并写拒绝审计；`win32_file.py::_open_verified` 在最终路径校验后同样拒绝，覆盖 `approval_identity`、`PinnedFile` 直连入口。普通文件接口不能读取、审批、覆盖或删除恢复目录中的 `manifest.json`/`backup.bin`/`staging.bin`。
- **新增真实 Windows 临时文件回归**（`Echo-backend/tests/test_host_isolation_ops.py`）：
  - `test_failed_first_overwrite_blocks_second_commit_until_recovery`：首次覆盖写入与回滚均注入失败并保留事务；第二次获批写入返回 `pending_transaction`，目标与事务不变；重启 Broker 后恢复旧版并清理事务。
  - `test_startup_recovery_preserves_unattributable_later_content_and_blocks_commits`：目标内容为旧版+新版拼接的“后来成功版本”，恢复保留目标与事务；后续覆盖/删除执行被 `pending_transaction` 拒绝。
  - `test_startup_recovery_requires_matching_hash_and_owned_target`：初始目标改为真实可归属中断态 `new[:4] + old[4:]`，备份被篡改时拒绝恢复并保留事务，还原备份后重启恢复旧版。
  - `test_transaction_material_is_reserved_from_regular_file_apis`：普通文件接口读取/删除审批/覆盖审批/新建均返回 `reserved_transaction_path`，隔离 worker 未被调用，备份保持完整、无新增文件且存在拒绝审计。
- **验证**：真实 Windows 文件提交用例 `ControlledFileCommitTests` **19 passed**（较上轮 +3）；`test_host_isolation_ops.py -k "not AppContainer"` **28 passed, 1 deselected**；`test_host_isolation.py -k "not AppContainer"` **11 passed, 4 deselected**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **892 passed, 4 failed, 153 skipped, 41 warnings**（27.84s），4 个失败仍为本机既有环境阻断 `CreateProcessW(AppContainer) failed: 5`（3 个文件 Worker 真实用例 + 1 个命令真实用例），未跳过或弱化；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 退出码 0。未触碰客户端，不需要 Flutter/Harmony 复跑。
- **结论边界**：本轮只处理 P1-A12-06 遗留的后续提交/恢复归属问题与恢复目录权限问题；Desktop Interaction Worker、最小授权 IPC/重启防重放、真实 OS 子孙进程隔离、真实 APP 宿主确认与真机流程仍未完成/未验证，**S3/S4 仍未通过，阶段 C 仍阻断，不 Push，等待 Codex 定点复验。**

## 第十五轮：启动恢复改为冲突保留（2026-12-18，基于 `ad58d05`）

- **阻断根因**：Codex 复验用真实 Windows 临时文件证明：原文「蓝色／待处理」、待提交「金色／已发货」在写入与回滚均失败后，用户仅把颜色保存为「金色／待处理」，启动恢复仍会按旧/新字节前后缀把它误判为中断写入并覆盖回旧版。内容形态不能证明写入归属。
- **修复**：`Echo-backend/features/host_isolation/infrastructure/win32_file.py` 移除 `_is_own_partial_state`、`_common_prefix_len`、`_common_suffix_len` 及其字节组合启发式。启动恢复不再对目标执行任何写入：清单、写 scope、目标与父目录身份、备份/暂存 SHA-256 全部校验通过后，仅当目标当前字节已完整等于旧版备份或新版暂存时清理事务目录；任何其他内容（包括真实中断半写态、旧前缀+新后缀的后来合法保存）一律保留目标、旧备份、暂存与清单，记录 `host_isolation.transaction_recovery_conflict` warning，不自动恢复、不自动删除。目标身份变化时记录 `reason=identity_changed` 冲突并同样保留材料。活进程中写入/摘要校验失败仍可经同一固定句柄回滚，成功则清理事务；回滚失败保留恢复材料并返回 `commit_failure`。
- **后续提交保持阻断**：`_pending_transaction_for` 与 `assert_no_pending_transaction` 保留；目标带未决事务时，Broker 的 create/overwrite/delete 均返回 `pending_transaction`，Broker 重启后依然阻断，直到可信处置流程解决。可信处置/恢复入口当前未实现，列入 Follow-up；本轮不新增该入口。
- **更新的真实 Windows 用例**（`Echo-backend/tests/test_host_isolation_ops.py`）：
  - 新增 `test_startup_recovery_preserves_later_color_only_edit`：复现「蓝色／待处理」→ 写入/回滚均在写字节前失败并留下真实事务包 → 普通文件句柄仅改颜色为「金色／待处理」→ 重启 Broker 后记录 `transaction_recovery_conflict`，目标保留「金色／待处理」，备份/暂存/清单原样保留；后续获批覆盖与删除均被 `pending_transaction` 拒绝且目标不变。
  - `test_overwrite_process_interruption_preserves_ambiguous_target`：写入前崩溃（内容仍为旧版）与写完清理前崩溃（内容为新版）仅清理事务、不改目标；部分写入崩溃（`nld`）重启保留现场与事务，后续提交被 `pending_transaction` 拒绝。
  - `test_overwrite_api_failure_restores_or_keeps_recoverable_bundle`：活进程瞬时失败自动回滚成功；持续失败保留的半写目标在重启后不再被自动回滚，事务材料保留，后续提交仍被阻断。
  - `test_failed_first_overwrite_preserves_bundle_and_blocks_later_commits`：重启后保留半写目标与唯一事务目录，重启后新签发的覆盖许可仍返回 `pending_transaction`；原重启自动恢复旧版的断言已删除。
  - `test_startup_recovery_requires_matching_hash_and_owned_target`：备份摘要被篡改时拒绝清理；修复备份后，当前半写 `new[:4]+old[4:]` 仍被保留且事务目录保留，不再自动恢复旧版。
- **验证**：`ControlledFileCommitTests` **20 passed**；`test_host_isolation_ops.py` + `test_host_isolation.py` `-k "not AppContainer"` **40 passed, 5 deselected, 5 warnings**；全量后端 `python -B -m pytest Echo-backend/tests -q` → **893 passed, 4 failed, 153 skipped, 41 warnings**（27.22s），4 个失败仍为本机既有环境阻断 `CreateProcessW(AppContainer) failed: 5`（未跳过或弱化）；`python -B scripts/check_architecture.py` → **Architecture check passed**；`git diff --check` 退出码 0。未触碰客户端，不涉及 Flutter/Harmony 复跑。
- **结论边界**：本轮只关闭 P1-A12-06 的启动恢复误判；P1-A12-09 与其余既有结论维持。可信处置流程、Desktop Interaction Worker、最小授权 IPC/重启防重放、真实 OS 子孙进程隔离、真实 APP 宿主确认与真机流程仍未完成或未验证，**S3/S4 仍未通过，阶段 C 仍阻断，不 Push，等待 Codex 定点复验。**

## 第十六轮：A-2 正确性 P1 修复联动（2026-12-19，基于 `ad58d05`/`b48a8e0`）

- **范围**：本轮只关闭 A-2 正确性审查的 A5/A7 三个 P1；A12 受控文件、命令策略、Broker 与隔离 Worker 代码契约未改，既有 A12/S3 结论不变。
- **联动验证（本轮实际执行）**：定向 `test_a5_contact_preferences.py`、`test_a7_wechat_images.py`、`test_chat_postgres_repository.py` **42 passed**；受影响 10 文件（A5/A7/仓储/A8/历史来源隔离/摘要来源/微信投递/Agent，命令见 `A_PHASE_2_CORRECTNESS_REPORT.md` 第八节）**203 passed, 3 skipped, 14 subtests passed**；最终全量后端 `python -B -m pytest Echo-backend/tests -q -rs` → **944 passed, 153 skipped, 0 failed, 2 warnings, 238 subtests passed in 19.83s**（首轮曾出现 4 个本机真实 AppContainer 环境失败，未跳过或弱化，最终复跑全部通过）；`scripts/check_architecture.py` 通过；`git diff --check` 退出码 0。未涉及客户端/真机，不改变 S3/S4 验收矩阵状态。
- **边界**：A-2 修复待 Codex 定点复验；A12/S3 剩余阻断项与阶段 C 继续阻断，不 Push。
