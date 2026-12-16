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
