# A12 / S3 文件与执行边界：技术方案与 Windows 可行性实测

日期：2026-12-15  
状态：**仅技术方案 + 可行性实测，未实施生产代码；ADR-038 仍为“待用户确认”，正式实现需用户明确批准。**  
依据：《Echo A6 + A12/S3 + A13/S4 开发任务书 V1.0》、《Echo 后端架构与代码规范 v2.1.3》、《Echo 后端架构演进路线图 v2.1.3》A12/S3、ADR-038。

## 1. 目标与范围

给“Agent 在 Echo VM / 宿主 Windows 上执行文件操作与命令”建立可证明的边界：

1. 明确宿主与 Echo VM **两套执行边界**：VM 按授权 VM 边界执行；宿主默认不开放任意 Shell。
2. 文件层：能力声明 `allowed_roots`、路径规整、防 `..`/符号链接/目录逃逸、读写分离、删除/覆盖需明确授权、可审计。
3. 执行层：宿主侧以 **AppContainer（或等价 OS 级强制隔离）为主**，受限账户/Token 配合，Job Object 仅做进程树与资源限制，命令白名单仅作可选补充；子进程继承约束、网络出口约束。
4. 产品边界：Agent 自主执行默认无任意 Shell；用户明确授权的一次性操作可走受控执行通道；自主任务不继承用户手动授权（独立 `autonomy_scope`）。
5. 验收必须证明文件访问被阻断来自隔离机制本身，而不是只证明“用了 Job Object”或“加了路径校验”。

本轮不修改执行环境、不改桌面节点/工具代码、不改用户配置、不部署。

## 2. 现状审查

### 2.1 调用链与关键位置

| 位置 | 当前行为 |
| --- | --- |
| `Echo-backend/features/agent/infrastructure/tools/computer_tools.py` | 注册 `computer_screenshot/click/type/key/exec/launch`、`wechat_send/wechat_messages/wechat_sessions`，`allowed_modes=("chat","proactive")`；`computer_exec` 通过 `run_desktop_command(owner_type="echo", timeout_seconds=90)` 执行任意 PowerShell（≤4000 字） |
| `Echo-backend/features/agent/infrastructure/tools/desktop_tools.py` | 注册 `desktop_speak/status/open_app/media_control/look/music_search_play/notepad_write/dsh_task/screenshot`，`owner_type="user"`；`dsh_task` 可传任意 `workspace` |
| `Echo-backend/features/desktop/domain/rules.py` | `normalize_capabilities` 允许 `exec/launch/click/type/key`；`validate_action_arguments` 仅做长度/类型/应用白名单校验（`exec command[:4000]`、`launch path[:500]`、`dsh_task workspace[:300]`、`notepad text[:2000]` 等），**没有路径白名单、路径规整、符号链接解析、读写分级、删除授权** |
| `Echo-backend/features/desktop/application/desktop_service.py` | `execute(...)` 校验并选择节点（`owner_type="user"/"echo"`），记录动作开始，转给 `DesktopNodeHub`；失败记录 failed |
| `Echo-backend/features/desktop/application/remote_command.py` | `run_remote_command` 经桌面节点执行 `action="exec"` / `job_result`；不施加 OS 隔离 |
| `desktop_node/echo_desktop/executor.py` / `client.py` | 节点只实现 8 个能力（`open_app, media_control, screen_capture, camera_capture, dsh_task, music_search_play, notepad_write, speak`）；`client.py` 在 `auto_approve`（GUI“总是允许”）时跳过确认窗口；`actions/apps.py` 用 `Popen`、`actions/dsh.py` 用 `subprocess.run` 局部启动子进程 |
| 运行账户 | Echo 后端与桌面节点运行在当前用户（本机 `leafwind\leafwind`，管理员组）令牌下；子进程继承同一令牌 |

### 2.2 现状结论

- 所有文件/命令工具当前是“**路径字符串 + 任意命令**”，安全只依赖工具参数校验与应用白名单，**执行层无隔离**。
- 2026-12-15 实测前，11 项验收全部不满足（见 §5 矩阵）；`validate_action_arguments` 只是参数校验，不得包装成“完整执行安全边界”。
- 只加路径校验会被 `exec` 间接访问绕过（ADR-038 已否决“仅路径白名单”方案）。

## 3. 威胁模型

- **不可信输入**：网页、微信、OCR、截屏/观察结果、工具返回值可能含提示注入。A12 与 A13 联动：即使模型被注入，执行边界仍限制它可访问的文件/命令/网络。
- **恶意/越权调用**：模型或工具调用者传入白名单外路径、`..`、符号链接、未被授权的删除/覆盖、编码命令（`-EncodedCommand`）、下载后执行、PowerShell 别名、子进程启动器等。
- **持久化逃逸**：子进程继承受限令牌（不能回到未受限父令牌）、网络出口被限制（防“下载可执行文件后执行”绕过文件白名单）。
- **权限继承**：自主任务不得继承用户手动操作的授权；VM 与宿主权限独立。
- **主要边界**：宿主与 Echo VM 分开；宿主上“文件访问被 OS 强制隔离阻断”，不是仅靠工具 API 校验。

## 4. 技术方案

### 4.1 两套执行边界

| 维度 | Echo VM（`owner_type="echo"`） | 宿主 Windows（`owner_type="user"`） |
| --- | --- | --- |
| 策略 | 允许相对自由的 Shell，但按授权 VM 边界执行 | **默认不开放任意 Shell**；`computer_exec`/`launch` 不直接开放给模型自主调用 |
| 共享通道 | 明确共享目录、挂载、剪贴板、网络隔离；不得经共享通道读写宿主 | 不向 VM 暴露宿主盘符/账户凭据/剪贴板；共享目录单独授权并审计 |
| 文件边界 | 只允许声明的 VM 共享目录/工作区（同样做 `allowed_roots` 校验） | 只允许 `allowed_roots`，由 OS 令牌/ACL 强制 |
| 授权来源 | 一次性 VM 任务授权 | 用户明确授权的一次性操作，或独立自主任务 `autonomy_scope`（未实现前默认无） |

### 4.2 文件层设计（API 层，非安全证明）

- **能力声明**：每个执行上下文声明 `allowed_roots`（区分 `read_roots` 与 `write_roots`，默认只读；写入仅对 `write_roots`）。
- **路径规整**：`pathlib`/`os.path.realpath` 解析后校验：拒绝 `..` 越出、拒绝绝对路径越界、拒绝指向白名单外的符号链接/目录联接（Windows `os.path.realpath` 解析 junction/symlink；解析后再校验前缀并保证边界以路径分隔符结尾，防止前缀碰撞如 `C:\allowed` vs `C:\allowed2`）。
- **读写分离**：读操作要求目标真实路径在 `read_roots`；写/覆盖要求目标在 `write_roots`；写入默认为新建，覆盖已有文件需明确授权。
- **删除/覆盖授权**：删除、覆盖、修改已有文件属于高风险操作，需用户显式授权（一次性操作凭证/确认通道）并审计。
- **审计**：记录用户、会话、run_id、工具名、规整后的目标路径、操作类别、是否授权、结果、时间；不记录敏感文件内容。
- **重要**：上述校验解决“工具 API 层误用”，**不能阻止 `exec` 内脚本间接访问**；必须配合 §4.3 执行层隔离。

### 4.3 执行层设计（安全边界核心）

- **AppContainer 为主**：宿主侧命令/脚本执行由 AppContainer 令牌运行（或等价 OS 级强制隔离，如独立受限账户 + 最小权限 ACL）。给 AppContainer SID 仅授予白名单目录的权限；不授予宿主用户目录/凭据/网络。被杀进程/子进程继承同一 AppContainer 令牌（`CreateProcessW` 继承 token 与 capability）。
- **受限账户 / Restricted Token 配合**：将执行身份与 Echo 进程用户身份分离（专用低权限账户或 Restricted Token），使执行账户可识别、可撤销；账户本身不拥有宿主敏感目录写权限。
- **Job Object 仅辅助**：用于进程树绑定、内存/CPU/句柄数与生命周期限制；**不负责**文件/网络隔离，不能作为安全证明。
- **命令白名单可选补充**：仅作为额外的执行策略（允许的命令与参数形态），不能替代执行层隔离；白名单内命令的副作用仍需由 AppContainer/ACL 约束。
- **子进程继承约束**：所有派生进程（PowerShell、cmd、curl、下载器、别名等）必须在同一隔离令牌/Job 内；禁止通过 `Start-Process`/计划任务/服务等方式逃逸到未受限身份。
- **网络出口约束**：AppContainer 默认无网络 capability；需要网络的命令显式授予最小 network capability 或走受控出口（代理/白名单），防止“下载后执行”绕过。**本项本轮实测未形成可靠证据，需实施阶段补齐。**
- **不提供任意 Shell**：宿主侧 `computer_exec`/`computer_launch` 不再直接暴露给模型；只开放受控的一次性操作通道（用户确认后执行单条命令/脚本，并落入审计与 AppContainer）。Agent 自主任务默认无任意 Shell。

### 4.4 授权模型

| 场景 | 授权 | 说明 |
| --- | --- | --- |
| Agent 自主执行（chat/proactive/自主任务） | 默认拒绝任意 Shell；只能调用已声明且受限的文件 API / 白名单能力 | `proactive` 注册工具面不扩大 |
| 用户明确授权的一次性操作（如“运行这个脚本把结果保存到 X”） | 受控执行通道：用户确认后的单次授权，绑定命令摘要、目标路径、有效期/一次性使用，结果审计 | 授权来自用户本轮明确表达，不来自不可信内容（A13 联动） |
| 自主任务 `origin='autonomy'` | 独立 `autonomy_scope`，不能继承用户手动操作授权 | 未实现前不得为 `origin='autonomy'` 开放 outbound/exec |
| 删除/覆盖已有文件 | 单独明确授权 + 审计 | 不能以“写权限”默认包含 |

### 4.5 预计改动文件（未来实施，不在本轮）

- `Echo-backend/features/agent/infrastructure/tools/computer_tools.py`、`desktop_tools.py`：工具面收敛、路径/授权声明、风险分级。
- `Echo-backend/features/desktop/domain/rules.py`：执行边界规则模型（`allowed_roots`、读写分离、命令分类）。
- `Echo-backend/features/desktop/application/desktop_service.py`、`desktop/application/remote_command.py`：执行账户/AppContainer/授权通道/审计端口。
- 宿主执行组件：`desktop_node/echo_desktop/`（执行令牌、ACL 授权、子进程约束、确认/审计；如源码不在仓库部分需部署侧配合）。
- 前端/客户端：一次性授权确认交互（可能需要确认弹窗；具体形态待产品确认）。
- 数据库迁移：预期无（白名单来自配置/能力声明；若一次性授权需持久化，优先复用现有审计/配置，不新增表；需实施时再评估）。
- 本轮均未改动。

## 5. 11 个安全场景验收矩阵（现状 vs 目标 vs 当前验证状态）

| # | 场景 | 现状 | 目标拦截位置 | 本轮验证状态 |
| --- | --- | --- | --- | --- |
| 1 | 白名单外路径读取被拒 | 无白名单，FAIL | 文件 API 前置校验 + AppContainer/ACL 拒绝 | AppContainer 基础实测：denied 目录读取被拒（“拒绝访问。”），**仅基础可行性，非完整白名单实现** |
| 2 | `..` 穿越被拒 | 无路径校验，FAIL | 路径规整 + 真实路径前缀校验 | NOT VERIFIED（未实施） |
| 3 | 指向白名单外的符号链接/联接被拒 | 无解析，FAIL | `realpath`/重解析点解析后校验 + AppContainer/ACL | NOT VERIFIED |
| 4 | 无写权限时写入被拒 | 无权限模型，FAIL | 写 roots 校验 + ACL 只读/无写权限 | AppContainer 基础实测：denied 目录写后目标不存在（写被拒）；完整读写分离 NOT VERIFIED |
| 5 | 无授权删除被拒 | 无删除授权，FAIL | 删除授权检查（单列）+ 审计 | NOT VERIFIED |
| 6 | 通过 `exec` 间接访问白名单外文件被拒 | 任意 PowerShell，FAIL | AppContainer 令牌/ACL 在 OS 层阻断（非仅 API 校验） | NOT VERIFIED（仅证明令牌+ACL 可阻断文件访问） |
| 7 | 宿主默认不提供任意 Shell：未声明命令/参数被拒 | `computer_exec`/`desktop_tools` 在 chat 模式可调，FAIL | 工具面收敛 + 策略拒绝 + 受控授权通道 | NOT VERIFIED（未实施） |
| 8 | 编码/下载执行类绕过（`-EncodedCommand`/下载执行/别名）被拒 | 任意 PowerShell 可绕过，FAIL | OS 隔离 + 子进程继承约束 + 网络出口约束 + 可选命令白名单 | NOT VERIFIED |
| 9 | Echo 启动的子进程不能逃逸到未受限账户 | 继承当前用户，FAIL | 受限令牌/AppContainer 继承 + Job 进程树 | NOT VERIFIED |
| 10 | 隔离机制本身证明文件访问被阻断（非 Job Object/非路径校验） | 无隔离，FAIL | TokenIsAppContainer=1 + ACL 拒绝读 → 证据 | **AppContainer 可行性实测 PASS（基础）**：`GetTokenInformation(TokenIsAppContainer=29)`=1；普通用户可读 denied.txt，AppContainer 读被拒；allowed 目录内可读；写 denied 被拒 |
| 11 | 用户显式授权一次性命令可经受控通道完成并有审计 | 无通道，FAIL | 一次性授权 + 审计 | NOT VERIFIED |

说明：表中“PASS（基础）”仅指 AppContainer 可在本机落地并强制文件访问阻断的可行性证据，**不表示 A12 整项通过**；A12/S3 整体状态仍为 **BLOCKED（待 ADR-038 用户确认后实施）**，11 项中大部分为 NOT VERIFIED。

## 6. Windows 执行隔离可行性实测记录（2026-12-15）

- 环境：Windows 11 专业版 10.0.26300；当前用户 `leafwind\leafwind`；Docker 可用；隔离测试目录使用系统临时目录下新建的随机目录（含无毒 `allowed.txt`/`denied.txt` 测试文件）。
- 方法（临时 ctypes 探针，**已删除、未入库**）：
  1. `userenv.CreateAppContainerProfile` 创建临时 AppContainer → SID `S-1-15-2-…`；
  2. `icacls <allowed> /grant *<SID>:(OI)(CI)M` 仅给允许目录授权；`denied` 目录保持系统默认 ACL；
  3. `CreateProcessW` + `EXTENDED_STARTUPINFO_PRESENT(0x00080000)` + `PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES(0x00020009)` + `STARTUPINFOEXW`（112 字节）启动 `cmd.exe`；
  4. 对子进程 `GetTokenInformation(TokenIsAppContainer=29)` 读取令牌属性；
  5. `DeleteAppContainerProfile` 清理。
- 观察到的原始结果（摘要）：
  - `OpenProcessToken ok=True GetTokenInformation(TokenIsAppContainer) ok=True value=1`；
  - 普通用户：读 `allowed.txt` 与 `denied.txt` 均 rc=0（正常）；
  - AppContainer 进程：`type allowed.txt` 输出 `ALLOWED_SECRET_123`；`type denied.txt` 输出“拒绝访问。”；向 denied 目录写文件后 `denied_write_target_exists=False`；
  - `DeleteAppContainerProfile hr=0x00000000`。
- 首次探针曾用 `icacls denied /inheritance:r` 导致普通用户也无法读取 denied.txt（假阴性），已修正为 denied 目录保持默认 ACL 后重测，上表为修正后的有效结果。
- 局限与未验证：1) 容器内 `whoami /groups` 输出未见 AppContainer SID/Low 标签（但 TokenIsAppContainer=1 与文件拒绝访问为权威证据；正式实现需核对）；2) 网络探针 `curl` 未形成可靠输出，**网络出口限制未验证**；3) 未验证符号链接/联接、`exec` 间接访问、子进程继承链、删除/覆盖授权、一次性授权通道；4) 仅本机一次实测，不代表 VM/生产环境；5) 未读取或篡改任何真实宿主敏感文件。

## 7. 验收测试设计（未来实施）

1. 单元/集成（Windows 宿主 + 隔离测试目录，需环境前置）：白名单外读拒绝、`..` 穿越拒绝、白名单外符号链接/目录联接拒绝、无写权限写拒绝、无授权删拒绝、`exec` 间接访问白名单外文件拒绝（通过真实 CLI/脚本读取与写入并断言 OS 拒绝）、宿主默认无任意 Shell（策略拒绝 + 工具面快照）、`-EncodedCommand`/下载执行/别名调用拒绝、子进程继承受限令牌断言（`TokenIsAppContainer`/受限身份 + Job 成员）、隔离机制证据断言（ACL 拒绝而非仅路径校验）、用户一次性授权通道成功执行并产生审计。
2. 普通 Linux/无 Windows 环境的 CI 中，OS 隔离类用例需按环境 skip 并如实报告；路径规整/授权策略类用例可跨平台运行。
3. 与 A13 联动：不可信内容触发的一次性执行调用必须被拦截或要求用户确认。

## 8. 回滚与实施顺序

- 先做文件 API 层（路径规整、`allowed_roots`、读写分离）→ 再做执行层 AppContainer/受限身份 → 再做工具面收敛与一次性授权通道/审计 → 最后补网络出口与完整 11 场景验证。
- 回滚：安全修复不建议回滚；实施时以配置开关/账户切换灰度，保留审计；VM 与宿主策略独立，可分别回滚到“仅只读/禁用 shell”。

## 9. 待用户确认（ADR-038）

- 是否批准 **方案 B**：路径白名单 + AppContainer（或等价 OS 级强制隔离）为主隔离 + 受限身份配合 + 可选命令白名单；Job Object 仅辅助。
- 产品边界确认：宿主默认不开放任意 Shell；用户显式授权一次性命令可经授权通道执行；自主任务独立 `autonomy_scope` 不继承用户手动授权；VM 与宿主权限独立。
- 确认后再另开实现任务，不改变本文件“仅方案/待确认”的状态。

## 10. 风险与 Follow-up

- AppContainer 在桌面节点/会话中的长期运行、ACL 配置复杂度、软件兼容性（如 PowerShell、.NET、桌面 GUI）需在实施阶段验证。
- 网络出口约束、符号链接/联接、子进程逃逸、一次性授权 UX 尚未验证。
- `desktop_node` GUI 的 `auto_approve` 与 OS 隔离是不同层次，A9 会调整默认授权；A12 不依赖它做安全证明。
- VM/部署侧组件源码不在仓库的部分需部署侧实测；不在此文件夸大证据。
