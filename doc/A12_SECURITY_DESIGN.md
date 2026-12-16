# A12 / S3 文件与执行边界：技术方案与 Windows 可行性实测

日期：2026-12-15（2026-12-16 修订：响应独立设计审查 [CODEX_DESIGN_REVIEW.md](CODEX_DESIGN_REVIEW.md) 的 A12-D01/A12-D02；2026-12-16 二次修订：响应复验指出的 A12-D01 微信桥路由冲突，见 §4.1.1、§4.3、§4.5、§7、§11）
状态：**仅技术方案 + 可行性实测，未实施生产代码；ADR-038 仍为“待用户确认”，正式实现需用户明确批准；设计审查仍待复验（最近一次复验 A12 为 FAIL，剩余路由问题已按 v3 修订），不标 PASS。**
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

### 4.1.1 宿主执行入口全量分类与隔离绑定（响应 A12-D01）

每个可能触发宿主进程、文件或设备副作用的入口都必须静态声明目标执行环境与强制点，不能只按 `owner_type` 字符串或工具描述推断：

| 入口（tool / 调用点） | 现状路径 | 目标执行环境 | 允许操作 | 强制点与隔离绑定 |
| --- | --- | --- | --- | --- |
| `computer_exec` / `computer_launch` / `computer_click` / `computer_type` / `computer_key` | `owner_type="echo"` → `DesktopService` → `DesktopNodeHub` → 节点脚本；当前桌面节点未实现这些 handler | Echo VM（`echo_vm`） | VM 内受控 shell / 文件 / 设备动作（具体操作 `echo_vm.shell` / `echo_vm.gui_control`） | 节点部署身份必须核验为授权 VM；请求 `echo_vm` 绝不路由到 Windows 宿主节点；VM 共享目录/挂载/剪贴板显式白名单并审计，不得访问宿主盘符/凭据 |
| `desktop_dsh_task` | `owner_type="user"` → `actions/dsh.py` `subprocess.run`（宿主 DSH CLI） | 宿主隔离执行环境（`windows_host`） | 仅作为带受控任务参数的受控任务（工作区为隔离工作区或只读输入） | 宿主节点只能通过唯一 `HostIsolatedExecutor`（AppContainer/受限身份，见 §4.3）启动；`workspace` 不得指向任意宿主路径；无隔离配置/核验失败直接拒绝，不回退普通子进程 |
| `desktop_open_app` | `owner_type="user"` → `actions/apps.py` `Popen` | 宿主隔离执行环境 | 仅应用白名单内的应用，无任意附加参数 | 同上：禁止直接 `Popen`，只能由 `HostIsolatedExecutor` 启动；若 AppContainer 下 GUI 启动能力不满足则禁用该入口 |
| `desktop_notepad_write` | `owner_type="user"` → 节点写文件动作 | 宿主受控文件提交服务（见 §4.2/§4.3） | 新建文件；覆盖/删除已有文件须单独授权 | 模型/节点脚本不直接持有宿主写权限；由提交服务在隔离工作区外执行，规则见 §4.2 |
| `desktop_look` / `desktop_screenshot` / `desktop_status` / `desktop_speak` / `desktop_media_control` / `desktop_music_search_play` | `owner_type="user"` → 桌面节点观察/设备动作 | 宿主隔离环境或只读观察 | 只读观察或用户授权的设备动作，不授予文件/命令权限 | 所有宿主节点动作统一经 `DesktopExecutionGateway`；节点 manifest 必须声明 `isolation_profile` 并通过核验；未核验节点只允许声明为只读观察的能力，拒绝进程/文件/外发能力 |
| `computer_screenshot` | `owner_type="echo"` → VM | Echo VM | 只读观察（`echo_vm.screen_capture`） | VM 身份核验；桥接命令不得落到宿主未隔离令牌 |
| `computer_wechat_send`；投递循环 `wechat_events.send_wechat_delivery` / `send_wechat_text`；`bili_share_worker` 的 `/send` `/send_sequence` 调用 | 均为 `owner_type="echo"` → `run_remote_command` / `_run_remote_command` 的 PowerShell `Invoke-RestMethod`，访问目标节点自身的 `http://127.0.0.1:8765/send` 或 `/send_sequence` | **Echo VM（`echo_vm`）**：由 VM 节点上运行的微信桥接收并发送，不是宿主节点 | 仅向本地微信桥发送已授权文本/贴纸（具体操作 `wechat_bridge.send`） | 必须按服务端声明的**具体操作**路由（不能只看 `action="exec"`）；目标节点必须声明 `owner_type="echo"`、`execution_environment="echo_vm"`、具备 `wechat_bridge` 能力并通过 VM 部署身份/隔离核验；宿主 Windows 节点拒绝该操作；无在线 VM 节点即失败，禁止回退到宿主或普通 PowerShell |
| `wechat_events._prepare_sticker_file`（贴纸准备） | 同为 `owner_type="echo"` 的远端 PowerShell 命令，下载/准备贴纸到 `C:\EchoComputer\images`（与微信桥 `IMAGE_OUT_DIR` 同一 VM 路径） | **Echo VM（`echo_vm`）**：素材在 VM 内准备，供同一 VM 上微信桥读取 | 仅从授权贴纸来源准备文件到微信桥图片目录（具体操作 `wechat_bridge.sticker_prepare`），不得写任意路径/执行任意命令 | 必须声明为独立操作 `wechat_bridge.sticker_prepare`，不得复用通用 VM `exec`；目标节点校验同 `wechat_bridge.send`；校验来源、目标目录在 VM 内且不指向共享宿主目录；脚本执行在 VM 边界内并受 A13 门禁约束 |
| `computer_wechat_messages` / `computer_wechat_sessions`（`computer_tools` 的桥接读取） | `owner_type="echo"` → `run_remote_command` 的 PowerShell HTTP 命令，访问 VM 节点自身 `127.0.0.1:8765` 的 `/messages` `/sessions` | Echo VM | 只读观察（`wechat_bridge.messages` / `wechat_bridge.sessions`） | 同上按具体操作路由；只读操作不授予写/外发权限；与外发共用桥能力核验，未通过核验/节点错配直接拒绝 |
| `desktop_exec` / `desktop_launch`（旧 rules 允许但节点无 handler） | 节点不支持 | — | 不开放 | 保持拒绝；若未来实现必须纳入本表并重新评审 |

**现状核对与边界说明（2026-12-16 复验响应）**：

1. **微信桥和贴纸准备的部署位置（代码事实）**：`computer_tools.py` 的 `wechat_send/messages/sessions`、`wechat_events.py` 的 `send_wechat_text`/`send_wechat_delivery`/`_prepare_sticker_file` 均经 `run_remote_command(..., owner_type="echo")` 的**通用** `action="exec"` 下发 PowerShell 命令；命令里的 `http://127.0.0.1:8765` 是**被执行节点自身的回环地址**，不是后端宿主；贴纸目录 `C:\EchoComputer\images` 与节点默认名 `EchoComputer`、`scripts/create_echo_computer.py` 创建的 `owner_type="echo"` 节点一致，`manage_nodes.py` 也默认创建 `owner_type="echo"` 的 `EchoComputer` 节点。故本方案把微信桥发送、贴纸准备与桥读取归类为 **Echo VM 内操作**，而不是宿主 Windows 进程。
2. **部署事实仍需核验**：微信桥源码（`wechat_bridge.py`）不在本仓库，实际部署机器/监听绑定/图片目录的归属没有可核查的仓库证据；正式实施前必须在部署侧确认桥只运行在授权 Echo VM 节点上（回环监听、文件仅 VM 内）。若部署侧实际把桥放在宿主或共享目录，必须暂停并按第 3 条另立方案，**不能沿用本表上线**。
3. **若未来把桥或贴纸准备迁到宿主**：那是单独的架构变更，需补充桥的归属/启动（受 AppContainer 或受限身份保护的服务/进程）、只允许该 VM/服务访问的受控本地通道（不能暴露通用 HTTP 到任意本地进程）、贴纸数据流从 VM 图片目录迁到受控提交服务，并重新经过 ADR 与安全审查；未批准前不实现、不把 `wechat_bridge.*` 操作路由到 `windows_host`。
4. **不能按 `action` 笼统分派**：当前 `DesktopService.execute` 只接受通用 `action`（`exec`/`job_result`），`run_remote_command` 也不带具体操作语义；实现阶段必须新增服务端声明的具体操作字段（见下方规则 0），同一 `action="exec"` 的 VM 命令、微信桥发送、贴纸准备必须能按不同操作区分，否则不得放行。

**具体操作声明（规则 0，实施前置）**：

- 在 desktop 领域定义服务端枚举 `DesktopOperation`（示例名，实施时可调整命名但语义必须等价）：`echo_vm.shell`（`computer_exec`）、`echo_vm.gui_control`（click/type/key/launch）、`echo_vm.screen_capture`、`wechat_bridge.send`、`wechat_bridge.sticker_prepare`、`wechat_bridge.messages`、`wechat_bridge.sessions`、`windows_host.app_launch`、`windows_host.dsh_task`、`windows_host.notepad_write`、`windows_host.device_control`、`windows_host.observe`。
- 静态映射 `DesktopOperation → (execution_target, isolation_required, allowed node owner_type, node capabilities)`：`echo_vm.*` 只允许 `owner_type="echo"` 且 `execution_environment="echo_vm"` 的节点；`wechat_bridge.*` 必须在上述基础上要求 `wechat_bridge` 能力声明并通过 VM 桥部署核验；`windows_host.*` 只允许 `owner_type="user"` 且 `execution_environment="windows_host"`、隔离 profile 核验通过的节点。未登记操作、缺节点声明、目标环境/能力不匹配一律拒绝（稳定错误码，如 `desktop_operation_not_allowed` / `desktop_node_not_eligible`），不创建进程、不回退。
- `DesktopService.execute` / `DesktopNodeHub` / 节点协议接收并校验显式 `operation`（或等价服务端字段），`run_remote_command` 必须由调用方传入具体 `operation`，禁止调用方以 `action="exec"` 默认值下发 `wechat_bridge.*` 与 `echo_vm.shell` 混合语义。远端节点回执必须同时校验操作类型与 `job_id` 归属。
- 所有具有当前消费者的入口都纳入静态工具/调用点快照测试（§7 路由验收），新增未分类入口默认拒绝。

**强制绑定规则**（实现阶段必须同时满足，并有对应测试）：

1. **节点声明与服务端校验**：节点注册/配置显式声明 `node_id`、`owner_type`（`user`/`echo`）、`execution_environment`（`windows_host`/`echo_vm`）、`capabilities`、`isolation_profile`（AppContainer SID/profile 名或受限身份标识、ACL/网络/Job 配置摘要，且该声明来自服务端配置，不可由模型或客户端修改）；`DesktopService.execute` / `DesktopNodeHub._select` 在派发前按静态 `DesktopOperation → 目标环境/能力` 映射核验节点声明。未分类操作、缺少声明、声明不匹配、隔离 profile 未就绪一律稳定错误码拒绝（fail-closed），不创建任何进程。
2. **唯一宿主进程启动器**：宿主侧所有进程启动只允许经 `HostIsolatedExecutor`（AppContainer/受限身份 + Job Object 仅作进程树/资源辅助）；`actions/apps.py`、`actions/dsh.py`、宿主侧脚本不得直接 `Popen`/`subprocess.run`/`Start-Process`。测试用静态快照锁定入口清单，新增未分类入口默认拒绝。Echo VM 内桥/命令在 VM 边界内运行，不适用宿主 `HostIsolatedExecutor` 的进程启动，但同样不得经共享通道访问宿主。
3. **执行端自检**：宿主执行端启动子进程前检查隔离 profile 实际可用（例如 `GetTokenInformation(TokenIsAppContainer=1)` 或受限身份令牌校验）；校验失败不降级、不回退。
4. **VM / 宿主绑定**：`echo_vm` 节点必须有部署身份绑定到授权的 Echo VM；Windows 宿主节点不得声明 `echo_vm` 或 `wechat_bridge` 能力。VM 与宿主的共享目录、剪贴板、挂载只走显式授权并审计，宿主盘符/凭据不向 VM 暴露；共享边界需部署侧实测，未验证配置禁止上线。
5. **工具面静态快照**：工具注册/服务调用点携带 `execution_target`（`echo_vm` / `windows_host` / `no_process`）、具体 `operation` 与 `isolation_required`；测试断言所有已注册入口都有分类：`computer_*` 与 `wechat_bridge.*` 调用点只能映射 `echo_vm`，`desktop_*` 只能映射 `windows_host` 且强制隔离；`wechat_bridge.send` / `wechat_bridge.sticker_prepare` / `echo_vm.shell` 必须映射为三者不同的操作，节点错配时拒绝且无宿主回退路径。

### 4.2 文件层设计（API 层，非安全证明）

- **能力声明**：每个执行上下文声明 `allowed_roots`（区分 `read_roots` 与 `write_roots`，默认只读；写入仅对 `write_roots`）。
- **路径规整**：`pathlib`/`os.path.realpath` 解析后校验：拒绝 `..` 越出、拒绝绝对路径越界、拒绝指向白名单外的符号链接/目录联接（Windows `os.path.realpath` 解析 junction/symlink；解析后再校验前缀并保证边界以路径分隔符结尾，防止前缀碰撞如 `C:\allowed` vs `C:\allowed2`）。
- **读写分离**：读操作要求目标真实路径在 `read_roots`；写/覆盖要求目标在 `write_roots`；写入默认为新建，覆盖已有文件需明确授权。
- **删除/覆盖授权**：删除、覆盖、修改已有文件属于高风险操作，需用户显式授权（一次性操作凭证/确认通道）并审计。
- **审计**：记录用户、会话、run_id、工具名、规整后的目标路径、操作类别、是否授权、结果、时间；不记录敏感文件内容。
- **重要**：上述校验解决“工具 API 层误用”，**不能阻止 `exec` 内脚本间接访问**；必须配合 §4.3 执行层隔离。

#### 4.2.1 脚本新建文件与删除/覆盖已有文件的权限区分（响应 A12-D02）

只给目录 `Modify(M)` 权限无法区分“普通执行新建产物”与“修改/删除/覆盖已有用户文件”（用户一次性授权的脚本也不会逐个走单文件 API），因此方案采用**隔离工作区 + 受控提交服务**：

1. **普通执行的令牌权限**：Agent 自主或一次性授权脚本的 AppContainer 令牌只对其**本次任务专属、启动时新建的空隔离工作区**拥有读写/删除权限（其中无任何既有用户文件）；白名单输入 roots 只读；任何既有用户目录（含写 roots）对该令牌不可写、不可删除（ACL 不授予 `M`/`WD`/`DELETE`/`FILE_DELETE_CHILD`，继承 ACE 按最小权限配置）。隔离工作区位于用户数据目录之外，任务结束归档/清除，不能作为持久化逃逸点。
2. **新建产物走受控提交**：脚本在隔离工作区生成新文件/目录；由宿主侧受控提交服务（独立于沙箱的 Echo 受控组件，按最小权限运行）在写 roots 内执行落盘，采用 **only-create / `CREATE_NEW` / `O_EXCL` 语义**：目标不存在则创建；目标已存在（普通文件、目录、符号链接、目录联接等）则返回冲突并拒绝覆盖，提示需要单独授权。提交前对目标父目录做真实路径校验并防止 TOCTOU（见规则 5）。
3. **覆盖/修改已有文件**：属于独立于“写权限”的高风险操作，需用户经可信通道明确的一次性授权（一次性凭证绑定规整后真实路径、操作类型 `overwrite`、预期旧状态（存在性+摘要/版本）与新内容摘要；A13 联动）。只有提交服务在校验通过后执行覆盖；未授权时即使脚本能生成同名新内容，也不得触碰已有目标（原内容与存在性不变）。
4. **删除已有文件**：与写入/覆盖分开的单独明确授权（绑定真实路径、`delete`、预期状态），在锁内重新核验后由提交服务执行；审计记录操作者/会话/run_id/时间/规整路径/操作类别/授权 id/结果，不记录敏感内容。
5. **TOCTOU 与重解析点**：授权与提交均在锁内重新解析真实路径（`realpath`/重解析点），校验仍在对应 root 内、目标未见符号链接/目录联接替换、旧状态摘要与授权一致；不一致拒绝并审计。新建落盘遇同名/替换为链接同样拒绝。
6. **ACL 等价证明的可选路径**：若实施中能证明纯 Windows ACL 能达到同一效果（沙箱脚本可新建文件但不能修改/删除/覆盖任何既有文件），必须用无害临时文件给出“新建成功、未授权覆盖/删除失败且原文件不变、授权后成功且有审计”的实测证据；在证明前不得把目录 `Modify(M)` 当作已满足区分。默认按上述提交服务方案实施，不依赖弱化的 ACL 假设。

未来测试（Windows 隔离临时目录，仅无害测试文件）：脚本在写 roots 新建新文件经提交成功；脚本/`exec` 尝试覆盖或删除写 roots 内既有文件失败且原文件内容与存在性不变；替换为目标符号链接/联接被拒绝；有一次性覆盖/删除授权时成功且产生审计；重放授权失败。

### 4.3 执行层设计（安全边界核心）

- **AppContainer 为主**：宿主侧命令/脚本执行由 AppContainer 令牌运行（或等价 OS 级强制隔离，如独立受限账户 + 最小权限 ACL）。给 AppContainer SID 仅授予白名单目录的权限；不授予宿主用户目录/凭据/网络。被杀进程/子进程继承同一 AppContainer 令牌（`CreateProcessW` 继承 token 与 capability）。
- **唯一启动通道**：宿主节点所有进程入口（§4.1.1 表中的 `desktop_open_app`、`desktop_dsh_task` 等）统一经 `HostIsolatedExecutor` 启动 AppContainer/受限令牌子进程，禁止 `actions/apps.py`/`actions/dsh.py`/脚本内直接启动未隔离进程；普通执行只拿到空的隔离工作区（§4.2.1），Windows 宿主默认不向模型开放任意 Shell。微信桥和贴纸准备按现状部署在 Echo VM 内，经显式 `wechat_bridge.*` 操作在 VM 边界内执行，不走宿主 `HostIsolatedExecutor`，也不得回退为宿主脚本。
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
- `Echo-backend/features/desktop/application/wechat_events.py`：`send_wechat_text` / `send_wechat_delivery` / `_prepare_sticker_file` 改为调用显式 `wechat_bridge.send` / `wechat_bridge.sticker_prepare` 操作，不再用通用 `echo` exec 承载桥/贴纸语义；贴纸来源与目标目录白名单化。
- `Echo-backend/features/agent/infrastructure/tools/computer_tools.py` 的 `wechat_send/messages/sessions`：拆分为 `wechat_bridge.*` 具体操作并声明 `echo_vm` 目标与 A13 门禁。
- `Echo-backend/features/desktop/domain/rules.py`：执行边界规则模型（`allowed_roots`、读写分离、命令分类）。
- `Echo-backend/features/desktop/application/desktop_service.py`、`desktop/application/remote_command.py`、`desktop_node/echo_desktop/protocol.py`：执行账户/AppContainer/授权通道/审计端口；`DesktopOperation` 显式操作参数穿透调用链并按静态映射核验节点声明，桥/贴纸/VM 命令分离。
- `Echo-backend/features/desktop/domain/execution_binding.py`（新增或等价领域模块）：`DesktopOperation → execution_target/isolation/allowed_owner_type/capabilities` 静态清单、节点部署身份/隔离 profile 声明模型、未分类/未核验/节点错配拒绝规则（§4.1.1）。
- 宿主节点 `desktop_node/echo_desktop/`：`HostIsolatedExecutor`、节点 manifest 与隔离 profile 自检、`actions/apps.py`/`actions/dsh.py` 改为经隔离执行器启动、隔离工作区与受控文件提交服务（新建 only-create、覆盖/删除需单独授权，§4.2.1）；VM 节点保持桥/贴纸在 VM 内执行，不在宿主进程创建桥。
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
4. 路由与桥边界验收（响应 A12-D01 复验，实施阶段必须补齐）：文本发送（`wechat_send` 与投递循环 `send_wechat_delivery`）→ `wechat_bridge.send`；贴纸准备 → `wechat_bridge.sticker_prepare`；VM 普通命令 → `echo_vm.shell`，三者即使底层同为 `action="exec"` 也必须按操作区分；`computer_wechat_messages`/`sessions` → `wechat_bridge.messages`/`sessions`。节点错配（`wechat_bridge.*` 请求落到 `owner_type="user"`/`windows_host` 节点、无 `wechat_bridge` 能力、`echo_vm` 请求落到宿主、VM 离线且无可用 echo 节点）必须稳定拒绝，断言不触发宿主进程、不调用普通 PowerShell/回退路径；未登记操作默认拒绝；VM 桥只访问节点自身 `127.0.0.1:8765` 与 VM 内 `C:\EchoComputer\images`，贴纸准备不得写入共享宿主目录。以上为待实现/未验证，不表示本轮已通过。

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

## 11. 审查响应记录（2026-12-16，仍待复验）

针对 [CODEX_DESIGN_REVIEW.md](CODEX_DESIGN_REVIEW.md) 的 A12 两项设计 P1 修订本文件：

- **A12-D01（宿主执行入口与隔离绑定不完整）**：新增 §4.1.1，逐一枚举 `computer_*`（Echo VM）、`desktop_open_app`/`desktop_dsh_task`/`desktop_notepad_write`/`desktop_look` 等桌面工具、微信桥发送脚本等所有可产生副作用的入口，明确每条链路的目标执行环境、强制点与节点部署身份/隔离配置核验规则；要求未分类/核验失败/隔离不可用 fail-closed，禁止直接 `Popen`/`subprocess.run`；补充 VM/宿主共享限制与对应测试清单。**这些是未来实施方案，本轮不改执行代码、不改节点/账户配置；实测仅覆盖 §6 基础 AppContainer 机制，其余仍 NOT VERIFIED，设计待 Codex 复验。**
- **A12-D02（脚本新建与删除/覆盖区分缺强制机制）**：新增 §4.2.1，明确普通执行只获得空的隔离工作区，写 roots 的新建产物由受控提交服务以 only-create 语义落盘；覆盖/删除已有文件须单独的用户一次性授权（绑定路径/操作/预期状态/内容摘要）并在锁内重验防 TOCTOU；若以纯 ACL 等价方案实现，必须提供无害临时文件的实测证明，当前未验证。§4.3 补充唯一 `HostIsolatedExecutor` 要求。
- 两项修复均为方案修订，不表示 A12/S3 已通过：11 项验收仍未在 Echo 产品中实现；ADR-038 仍为“待用户确认”。

### 2026-12-16 二次复验响应（A12-D01 剩余路由问题）

独立复验（[CODEX_DESIGN_REVIEW.md](CODEX_DESIGN_REVIEW.md)）指出：删除/覆盖权限设计已关闭（A12-D02），但 §4.1.1 把微信桥发送归到宿主 `exec` 并要求按 `action → 目标环境` 分派，而实际 `send_wechat_delivery` 的发送与贴纸准备共用 `_run_remote_command(owner_type="echo")` 的通用 `action="exec"`，请求连接目标节点自身 `127.0.0.1:8765`，贴纸同用 VM 路径；按 `action` 分派会错误路由。本次修订：

1. **纠正分类**：依据代码核对（§4.1.1 现状核对），把微信桥发送（`send_wechat_delivery`/`send_wechat_text`/`computer_wechat_send`/`bili_share_worker` 的发送请求）、贴纸准备（`_prepare_sticker_file`）、桥读取（`wechat_messages`/`sessions`）归类为 **Echo VM 内具体操作**，不再列为宿主进程入口，也不再把这些脚本纳入宿主 `HostIsolatedExecutor`。
2. **以服务端声明的具体操作取代按 `action` 分派**：新增规则 0 `DesktopOperation` 静态映射（`echo_vm.shell` / `echo_vm.gui_control` / `echo_vm.screen_capture` / `wechat_bridge.send` / `wechat_bridge.sticker_prepare` / `wechat_bridge.messages` / `wechat_bridge.sessions` / `windows_host.*`）；`DesktopService`/`DesktopNodeHub`/`remote_command`/节点协议穿透并校验显式 `operation`；`wechat_bridge.send`、`wechat_bridge.sticker_prepare` 与 `echo_vm.shell` 必须是不同操作，不能因底层同为 `action="exec"` 合并。
3. **节点部署核验与禁止回退**：`wechat_bridge.*` 只允许 `owner_type="echo"`、`execution_environment="echo_vm"`、声明 `wechat_bridge` 能力并通过 VM 部署身份/隔离核验的节点；宿主 Windows 节点、未声明节点、VM 离线均稳定拒绝且不得回退宿主/普通 PowerShell；微信桥源码不在仓库、实际部署位置需部署侧确认（未验证，不声称已验证）。
4. **若未来迁往宿主**：另立架构变更（桥归属/启动/受限本地访问/贴纸数据流/重新审查），本轮不实施；不改变“宿主 Windows 默认不开放任意 Shell”的产品边界。
5. **验收**：§7 新增文本发送、贴纸准备、节点错配拒绝、禁止回退、未登记操作拒绝、桥/贴纸目标目录边界测试（均为实施阶段要求，当前 **NOT VERIFIED**）。

结论：A12/S3 仍为**设计待复验、实施审查 BLOCKED、ADR-038 待用户确认**；11 项 Echo 产品验收仍未实现/未验证；本轮仅修订文档，不改执行代码、不改节点/账户配置、不部署。
