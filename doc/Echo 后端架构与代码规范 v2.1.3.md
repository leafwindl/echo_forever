# Echo 后端架构与代码规范 v2.1.3

更新日期：2026-12-13
前序版本：v1.0（已生效）、v2.0、v2.1、v2.1.1、v2.1.2（均为审阅稿）
性质：**v2.1.3 定点修订稿（架构文档最终版候选）。待用户批准后成为唯一生效规范。** 批准前 v1.0 继续生效。

本文件是 v2.1.2 的定点修订，**只改六处**（见附录 F），不重开架构讨论：

| # | 修订 | 优先级 |
| --- | --- | --- |
| 1 | A1 迁移改为"先快照、再回填、后收敛"（修正丢失原始状态的顺序错误） | **P0** |
| 2 | 迁移幂等改用行级版本 + 迁移版本表（不再用计数器 0 判断） | **P0** |
| 3 | `operation_id` 查重不再用 `intent_digest` 决定跳过（避免误伤正常重复操作） | P1 |
| 4 | Operation 状态写入增加 `owner_lease_generation` fencing | P1 |
| 5 | 历史终态 `attempt_count` 统一为 0 + `attempt_count_known=FALSE`（消除同字段两种语义） | P1 |
| 6 | ADR 表/字段数量同步（3 表 7 字段）；`max_recoveries` 命名与语义说明 | P1 |

**本版定位**：这是架构文档的**最后一次定点修订**。用户已明确不希望陷入版本循环；批准后冻结架构文档，进入 A4 → A1 工程实施。

v2.1.2 已通过审查的部分（阶段门槛、单一租约事实源、三字段方向、来源传递性、AppContainer 定位、Task 双入口、T1–T10 划分）**保持不变**。

---

## 0. 使用约定


### 0.1 状态标注（强制六态）

| 标注 | 含义 | 判定依据 |
| --- | --- | --- |
| **IMPLEMENTED** | 代码已经实现 | 有生产调用链与数据表 |
| **PARTIAL** | 部分实现，主链路可用但有明确缺口或第二条并行路径 | 需同时列出已实现与缺口 |
| **ABSENT** | 尚未实现 | 无代码路径 |
| **APPROVED** | 用户明确批准的设计 | 有用户决策记录；与是否已实现无关 |
| **PROPOSED** | 架构建议，尚未批准 | 需用户确认才能实施 |
| **FUTURE** | 未来考虑，不属于当前实施范围 | 只保留约束，不建结构 |

规则：

1. 一条描述跨多状态时按组件拆分，禁止整体含混。
2. **禁止把 PROPOSED 写成 APPROVED。** 架构审查认为某方案合理，不等于用户已批准。
3. 证据不足时标注主状态，并在括号内写"证据不足：<缺什么>"，不单独发明状态。
4. **APPROVED 与实现状态正交**：Task 层是 APPROVED 但 ABSENT；窗口是 APPROVED 且 IMPLEMENTED。

### 0.2 五条不可协商的底线

1. 先办对事，再谈架构。
2. 不推翻现有合理架构（Modular Monolith、Feature 模块化、四层、shared/providers/db 边界、现有数据库与窗口机制）。
3. Agent 不等于所有业务：认证、存储、事务、幂等、投递状态、设备连接、数据归属仍由确定性业务模块完成。
4. 没有真实消费者的模块不创建。
5. 区分实现与设计，状态标注不可省略。

### 0.3 已批准的产品设计（不得擅自改变）

以下九条来自用户明确决策，**任何后续设计不得与之冲突**：

| # | 已批准设计 |
| --- | --- |
| P1 | Echo 是统一的 Agent 主体，不是多个渠道各自独立的机器人 |
| P2 | 当前渠道拥有完整上下文；其他渠道提供摘要与活动概览；按需检索原始历史 |
| P3 | 跨渠道上下文采用**混合方案**：不得改为完全共享所有原始历史，也不得改为完全隔离 |
| P4 | Echo 可以自主选择主动联系渠道，但必须遵循用户偏好与权限 |
| P5 | REPLY 与 PROACTIVE 在意图上区分，但应尽可能共享统一投递机制 |
| P6 | Task / Step / Observation 设计继续保留（用户 2026-12-04 批准） |
| P7 | 长期任务支持断点恢复、步骤级执行、剩余步骤重规划 |
| P8 | 用户消息优先于自主活动 |
| P9 | 保留现有数据库、消息窗口、事务及模块化单体 |

补充已批准细节（同样来自 2026-12-04 决策与既有文档）：

- `start_long_task` 第一版仅 `chat` 模式可用，**proactive 不开放**；`goal → task` 明确留到第二版（`doc/长程任务层设计.md` §3.1、§12）。
- task step 执行前必须自己再过一遍 `tool_selection`，并显式禁止 step 调用 `start_long_task`。
- 设备语音同步链路是唯一批准的同步旁路（ADR-10）。

---

## 1. 架构总览

### 1.1 运行时视图

```text
L4 自主层    presence（意图）     proactive_chat（是否联系）
L2 通信层    chat（入站归一 → 存储 → 窗口 → 批次 → 上下文 | 出站投递）
L3 执行层    agent（Runtime）    desktop / devices / mobile_agent（能力提供者）
L1 支撑层    memory / persona / relationship / user_profile / stickers / voice
L0 基础层    auth / conversation_events / push / shared / providers / db
```

状态：`chat` 窗口与事务 IMPLEMENTED；`agent` 单轮内核 IMPLEMENTED；Task 层 APPROVED（ABSENT）；统一入站协议与统一投递事实源 PROPOSED。

关键不变量：**L2 与 L3 之间是端口契约，不是归属关系**。Runtime 不知道 Gateway 存在（IMPLEMENTED：`features/agent` 不 import `features/chat`）。

### 1.2 代码分层视图（IMPLEMENTED）

| 层 | 职责 | 禁止 |
| --- | --- | --- |
| Interface | 鉴权、请求／响应、传输和错误码映射，调用用例 | SQL、事务、业务策略、模型请求、直接 new 仓储 |
| Application | 编排用例、确定事务语义、调用纯规则与注入端口 | 导入具体仓储、供应商 SDK、HTTP 框架或读取环境、导入本 feature `infrastructure` 具体实现 |
| Domain | 实体、值对象、纯规则、错误、实际端口 | 依赖 Application、Infrastructure、框架、DB、HTTP 或环境、**其他 feature 的任何模块** |
| Infrastructure | 仓储、供应商、资源读写与原子持久化 | 依赖 Interface，抛 HTTPException |
| 装配层 | 配置、构造实现、注册和依赖注入 | 业务判断与伪造结果 |

v1.0 条款保留（原样有效）：Interface 可引用装配工厂获得用例，不直接操作仓储；用例决定事务语义，仓储执行事务/行锁/并发约束；同 feature 内 Application 不导入 Infrastructure；跨 feature 只用稳定公开 API、实际端口或事件合同；Agent 工具进入业务用例，不绑定其他 feature 的 PostgreSQL 仓储；`shared/prompting` 不导入 `features.*`；公共机制归 shared，数据归属与业务执行归 feature。

### 1.3 依赖方向法则（PROPOSED，v2.1 修订）

v2.0 的版本要求"L3 内部一律端口注入"，过严。v2.1 修正为：**允许沿层级单向依赖，只在需要反转依赖或解除循环时才引入端口。**

#### 1.3.1 分层归属

| 层 | Feature |
| --- | --- |
| L0 | `shared`、`db`、`providers`、`auth`、`system`、`conversation_events` |
| L1 | `assistant_persona`、`persona`、`relationship`、`user_profile`、`memory`、`stickers`、`voice`、`firmware_releases`、`releases` |
| L2 | `chat` |
| L3 | `agent`、`desktop`、`devices`、`mobile_agent` |
| L4 | `presence`、`proactive_chat` |
| L5 | `letters`、`study_focus`、`push` |

#### 1.3.2 允许的依赖

1. **只能依赖更低层**（数字更小）。
2. **唯一向上例外**：L2 `chat` 可以调用 L3 `agent`，且只能经 `features.agent.public` 的用例函数。这是 Gateway 调用 Runtime 的唯一合法通道。
3. **同层允许单向依赖**：L3 内部允许 `A → B` 的单向依赖，前提是 A 只使用 B 的 `public` 契约。**不要求**同级调用必须经过适配器或端口。
4. **同层不得成环**：`A → B → A` 禁止。
5. 跨 feature 只允许 `features.<name>.public`；禁止导入对方 `domain`／`application`／`infrastructure`／`interface` 的任何模块，**也不得导入对方 `public` 内部 re-export 的仓储、container getter、DB 连接参数**。
6. 事件合同（`conversation_events`）视为 L0 公开契约，可用于反向通知。
7. **端口注入的使用条件**（三者之一，不得滥用）：
   - 需要反转依赖方向（低层调用高层）；
   - 需要解除已有的环；
   - 需要替换实现做测试且替换成本低于打桩。

#### 1.3.3 收敛要求

- 新增代码必须满足上述规则；存量违规列白名单（§11.3），**只减不增**。
- 目标不是"消灭所有跨 feature 依赖"，而是**消灭环与内部穿透**。
- `check_architecture.py` 必须能判定：非 public 导入、feature 级环、`public` 导出 infra 对象。

现状（IMPLEMENTED 事实）：22 个 feature；独立 SCC 分析结果为单个 6 节点强连通分量 `agent ↔ chat ↔ desktop ↔ mobile_agent ↔ presence ↔ proactive_chat`；跨 feature 内部 import 46 处（主 Agent 独立复核）。

### 1.4 执行事实归属（PROPOSED，v2.1.1 修订）

禁止两个模块各自维护一套相互冲突的执行事实。执行链路的职责必须唯一：

| 职责 | 归属 | 禁止 |
| --- | --- | --- |
| Claim（领取） | 各队列自己的 worker（`chat` 的 turn worker、`proactive_chat` 的 job worker、未来 `agent` 的 task worker） | 跨模块代领 |
| **租约所有权** | **持有该行状态的队列表或任务表**：`chat_turn_jobs` / `proactive_chat_jobs` / `outbound_deliveries` / `agent_tasks` | **在 `agent_runs` 里另建一套租约** |
| 执行状态记录 | `agent_runs`（一次模型执行的事实：状态、心跳、取消原因、预算） | 用日志或内存代替 |
| 任务推进与恢复 | TaskWorker（`agent`），只读写 `agent_tasks` / `agent_task_steps` | 由 chat 或 proactive 代推 |
| 对外结果回写 | `chat/public.deliver_external_assistant_message`（唯一回写入口） | worker 直写消息表 |
| 投递事实 | `outbound_deliveries`（唯一投递事实源） | worker 直发后不记录 |

**核心规则：一个执行单元只能有一个租约事实源。**

| 规则 | 内容 |
| --- | --- |
| R1 | 租约只存在于"被 claim 的那一行"所在的表；`agent_runs` **不拥有租约**，也不带 `lease_generation` / `lease_expires_at` |
| R2 | `agent_runs` 只记录执行事实：`status`、`heartbeat_at`、`cancel_reason`、`budget_json`、`error_code`。心跳用于观测与告警，不作为 reclaim 依据 |
| R3 | 若 Run 的归属单元（Turn / Job / Task）被回收，Run 的 `status` 由该单元的新 owner 收敛为 `failed`/`cancelled`，**不独立 reclaim** |
| R4 | 同一执行不能出现两个 owner：claim 只发生在队列表/任务表；`agent_runs` 的写入方只能是当前 owner |
| R5 | `agent_runs` 是"执行发生过"的唯一证据；没有 `agent_runs` 记录的执行等于没发生 |
| R6 | 跨模块只能通过上述公开入口与事件协作，不能共享状态机 |

**例外条件（当前不适用，仅记录判定标准）**：只有当 Run 需要脱离所属队列独立存活（例如 Session、独立后台 Run）且能证明队列表无法承载时，才允许给 `agent_runs` 建独立租约。届时必须单独出 ADR，说明为什么"Run 的生命周期不跟随任何队列行"。


---

## 2. 模块、职责与边界

### 2.1 目录职责（v1.0 保留）

| 位置 | 职责 |
| --- | --- |
| `Echo-backend/features/` | 正在使用的业务能力 |
| `Echo-backend/shared/` | 跨业务基础设施（`config`、`interface`、`prompting`、`security`、`storage`） |
| `Echo-backend/shared/prompting/` | 已接入聊天、来信与评测的提示渲染和输入契约 |
| `Echo-backend/providers/` | 实际使用的模型、Embedding、语音、图片、搜索适配 |
| `Echo-backend/db/` | PostgreSQL 连接与 schema 初始化 |
| `main.py`、各 feature container | 生命周期、路由、任务和依赖装配 |
| `Echo-backend/tests/` | 后端测试，真实数据库测试必须显式隔离 |
| `scripts/` | 正在使用的架构、发布、评测和设备工具 |

不恢复全局 `api/`、`services/`、`repositories/`、`schemas/`、`llm_client.py` 等已删除兼容入口；不预建无消费者的 `bootstrap/` 或插件目录。

### 2.2 现有 Feature 职责

| Feature | 主要职责 | 事实校订 |
| --- | --- | --- |
| `auth` | 验证码、身份、令牌与会话 | `public.ensure_user_identity` 暴露 `conn`，需收口 |
| `assistant_persona` | 助手固定人格与版本 | 无 Application 层 |
| `persona` | 用户显式偏好和首次引导数据 | — |
| `relationship` | 相处方式、熟悉进度、关系信号与亲昵边界 | — |
| `chat` | 消息、批次、历史、交付、入站队列与投递 worker | 同时承担 Gateway 与渠道适配 |
| `agent` | Turn 执行内核、工具面、轨迹、交付处理、主动消息决策 | 无 Interface（不被 HTTP 直调）；`proactive_planner` 是决策不是执行 |
| `memory` | 长期记忆管理、抽取、索引与召回 | public 导出 infra 函数 |
| `proactive_chat` | 主动策略、提醒任务与到期处理 | 47KB 仓储含产品策略；worker 兼执行器 |
| `letters` | 来信证据、生成、配图、发布和阅读状态 | Interface 直连仓储 |
| `stickers` | 表情资产、搜索、生成和发送 | Interface 直连仓储 |
| `voice` | ASR、TTS、语音资源与清理 | public 导出用例类与 container getter |
| `devices` | 配对、连接、设备语音、声纹录入与校准 | `device_management` 直连 DB，Interface 直调 18 个函数 |
| `desktop` | 节点配对、在线状态、审批后的电脑操作与审计；另含微信桥接 | 渠道适配错位，是依赖环主要成因 |
| `presence` | 在场状态、心跳、内心念头、跨重启接续 | tick 内同步 DB 调用；念头越界决定"要不要说" |
| `mobile_agent` | 手机（微信）Agent 接入 | 与 desktop 重复实现微信渠道 |
| `conversation_events` | 统一事件流 | 只写不读 |
| `firmware_releases` | 设备固件版本数据与查询 | — |
| `study_focus` | 专注记录、完成反馈与专注证据 | Interface 内直接建 proactive goal |
| `push` | 推送目标、通知 Outbox、发送与重试 | schema 内联在 router |
| `releases` | 手机应用版本、发布和下载 | public 就是仓储 re-export |
| `system` | 健康检查与版本信息 | — |
| `user_profile` | 用户画像数据 | public 直连仓储构造 |

分层现状（IMPLEMENTED 事实，主 Agent 核对）：22 个 feature 中 14 个四层齐备；缺 Application 层 5 个（`assistant_persona`、`firmware_releases`、`releases`、`study_focus`、`user_profile`）；`agent`、`conversation_events` 无 Interface（不被 HTTP 直调，合理）；`system` 无 Domain（可接受）。

### 2.3 本次不新增的 Feature

| 候选 | 结论 | 理由 |
| --- | --- | --- |
| `gateway` 独立 feature | **不建** | `chat` 已承担 Gateway；拆出会同时移动消息表、窗口、投递三套资产 |
| `runtime` 独立 feature | **不建** | `agent` 就是 Runtime 宿主 |
| `observation` feature | **不建**（FUTURE） | 无第二消费方；见 §6.4 |
| `capability` 注册表 | **不建** | 现有 `ToolSpecification` + 注册表足够 |
| `task` 独立 feature | **不建** | Task 是 `agent` 内部层 |
| `channel_registry` | **不建**（FUTURE） | 第二个真实渠道落地时再建 |

### 2.4 结构与清理纪律（v1.0 §1 保留）

按实际业务组织模块；新增结构必须有当前消费者或可执行运维用途；禁止占位 feature、空路由、空注册；Protocol 必须有生产实现和消费方；不为四层凑文件，也不把 SQL/流程塞进路由；删除代码同步清理参数/注册/测试；判断未使用必须检查路由、后台任务、公开 API、脚本、客户端与测试；禁止删除失败测试、弱化权限、吞异常、伪造成功；历史决策文档可归档，但不得指导旧运行入口。

---

## 3. Agent Runtime 规范

### 3.1 定位（PROPOSED）

**Agent Runtime 是执行系统，不是模型调用模块。** 四条判据缺一不算 Runtime：

1. 能说清"这次执行是什么"——身份、归属、状态机、租约；
2. 能说清"它能做什么、做了多少"——工具面与预算；
3. 能说清"失败了从哪继续"——断点；
4. 能说清"有更重要的事时怎么让"——优先级与让位。

现状：第 2 条部分满足，其余三条不满足（P0-1/P0-2）。

职责边界：

| 属于 Runtime | 不属于 Runtime |
| --- | --- |
| 模型推理循环、工具调用与结果归一 | 消息存储、窗口归批、投递 |
| 预算（步数／时间／工具次数） | 权限数据与授权状态 |
| 执行状态机、租约、断点、恢复 | 渠道协议转换 |
| 任务规划、重规划、步骤推进 | 是否联系用户的产品策略 |
| 向能力端口发起调用 | 能力的具体实现 |

### 3.2 三级执行单元

| 单元 | 定义 | 存储 | 状态 |
| --- | --- | --- | --- |
| **Agent Run** | 一次模型执行：装配 → 模型/工具循环 → 结果 | `agent_runs` + `agent_tool_calls` | PARTIAL（有记录，无状态机/租约/取消） |
| **Agent Turn** | 一次用户交互：一批消息 → 一次回复 | `chat_turn_jobs` | IMPLEMENTED |
| **Agent Task** | 跨多个 Run 的长期目标 | `agent_tasks` + `agent_task_steps` | **APPROVED（ABSENT）** |

关系：

```text
Task 1:N Run     （长期目标跨多次执行）
Turn 1:1 Run     （现状；Turn 是交互单元，Run 是执行事实单元）
Task 1:N Step    （Step 不产生 Turn，不装配聊天上下文、不产生气泡）
```

硬规则：

- Run 是唯一可验证的执行事实单元。
- Turn 可以整批重跑（回复尚未交付时）；**Task 不得整任务重跑**，只能从断点续跑。
- Step 失败 → 重规划剩余步骤（已批准设计 §5.3），不是无限重试同一步。

### 3.3 执行内核（IMPLEMENTED，保留）

不重写：`AgentTurnRuntime`、`ModelToolLoop`、`TurnPolicy`/`TurnProfile`、`ToolExecutor`、`DeliveryGate`/`TurnFallbacks`、`tool_selection`。

改造要求（PROPOSED）：

1. `AgentRunStatus` 扩展为 `PENDING / RUNNING / COMPLETED / FAILED / CANCELLED / TIMED_OUT / BLOCKED`，加 DB CHECK。
2. `agent_runs` 增加 `heartbeat_at`、`cancel_reason`、`budget_json`、`owner_ref`（记录归属的 turn/job/task 标识）。
   **不得增加 `lease_generation` 或 `lease_expires_at`**——租约归所属队列表/任务表所有（§1.4 R1）。
   `heartbeat_at` 只用于观测与告警，不作为 reclaim 依据（§1.4 R2）。
3. `model_loop` 在循环头与每次工具调用前后检查取消状态（协作式，不做 asyncio 硬杀）。
4. 修正 Run 完成态与 `error_code` 的矛盾（`model_loop.py:555-566` 与 `agent_runtime.py`、`agent/infrastructure/postgres_repository.py:60` 三处口径不一致）。
5. 工具自报超时（150–340s）必须 ≤ Run 总预算，或由 Task 层承接；**禁止注册注定被 Run 预算截断的工具**。

### 3.4 工具执行生命周期（PROPOSED）

```text
注册（ToolSpecification：名称/描述/同步 schema/超时/允许模式/调用上限/风险等级）
  → 选择（模式 + 能力在线状态 + 任务范围）
  → 校验（参数模型 + 允许模式 + 本 turn 次数 + 授权 + 风险分级）
  → 执行（超时、并发策略、取消检查、逻辑操作 ID）
  → 归一（AgentToolResult）
  → 交付收集（delivery gate）
  → 记账（agent_tool_calls）
```

硬规则：

- schema 来自真实参数模型，不维护第二份定义。
- 工具不得 import 其他 feature 的仓储/container/领域实体；能力经 public 契约或端口获得。
- 结果必须声明 `safe_for_model`（给模型看的摘要）与 `data`（完整数据）的边界；完整数据不得整块进上下文。
- **有外部副作用的工具必须接受 Runtime 注入的 `operation_id`**（见 §3.6.3），重试时复用同一 ID。
- 离线能力不宣布给模型（`tool_availability`）。

### 3.5 任务创建的两个入口（PROPOSED，v2.1 新增）

这是 v2.0 的逻辑缺口。已批准设计只定义了第一条入口，第二条（自主任务）在第一版明确不做（`doc/长程任务层设计.md` §12："不接 proactive_chat（goal → task 留到第二版）"）。v2.1 把它作为 **PROPOSED** 提出，**不改变已批准设计的第一版范围**。

#### 3.5.1 两条入口，一个应用服务

```text
用户请求（chat 模式）
  start_long_task Tool
    → TaskApplicationService.create_task(origin='user', ...)

自主意图（presence / runtime 内部）
  Presence 产出 Intent
    → Runtime 调度器判定可执行
    → TaskApplicationService.create_task(origin='autonomy', ...)

两者共享：任务生命周期、预算、断点恢复、幂等、安全校验
两者不共享：触发方式、授权范围、是否经过模型工具层
```

**关键区分（必须写进实现，不得混淆）**：

| 维度 | 用户创建 | 自主创建 |
| --- | --- | --- |
| 触发 | 模型调用 `start_long_task` 工具 | 代码路径：Intent → 调度器 → 应用服务 |
| 是否经过模型工具层 | 是 | **否**。不给 proactive 模型注册 `start_long_task` |
| 模型工具面 | chat 模式原有工具面 | **保持不变**，不因自主任务而扩张 |
| 授权范围 | 用户当轮请求隐含的范围 | 独立 `autonomy_scope`（允许的能力/工具白名单 + 预算上限），代码门禁 |
| 来源标记 | `origin='user'` | `origin='autonomy'` + `origin_ref`（Intent ID） |
| 是否可发消息 | 由交付链路决定 | **不可直接发**；只能产 ContactRequest，由 Contact Gate 裁决 |

#### 3.5.2 硬约束

1. **自主任务不得因此获得任意模型 Tool 调用权限。** proactive 模型的工具面不扩张；自主任务的步骤执行器只允许 `autonomy_scope` 内的能力。
2. **自主任务必须有独立授权与预算**：工具白名单、单任务步数上限、单日自主任务数上限、总时长上限。全部由代码检查，不靠 Prompt。
3. **自主任务不得绕过用户消息优先级**（§3.8）。
4. **自主任务不得绕过用户偏好**：用户关闭自发活动时，不得创建或推进自主任务（不只是"不投递"）。
5. **不能仅通过 Prompt 控制自主任务权限**。Prompt 只影响表达，不影响准入。
6. 第一版实现顺序：先落地已批准的第一版（仅 `origin='user'`），再实现 `origin='autonomy'`。**不得因为要支持自主入口而推迟第一版。**

#### 3.5.3 状态与消费者

| 项 | 状态 |
| --- | --- |
| `start_long_task`（仅 chat） | APPROVED（ABSENT） |
| 自主创建入口 `origin='autonomy'` | PROPOSED |
| `TaskApplicationService.create_task` | PROPOSED（第一版可为内部函数） |
| 自主授权范围 `autonomy_scope` | PROPOSED |

### 3.6 执行可靠性：租约代次、幂等与状态 CAS（PROPOSED，v2.1 核心）

v2.0 提议"用现有 `attempt_count` 作 fencing 代次"。**该方案经代码核实不可行**，v2.1 改为独立字段。

#### 3.6.1 核实结论

| 核实项 | 事实 | 证据 |
| --- | --- | --- |
| `attempt_count` 语义 | **已领取执行次数**（领取时 +1） | `chat/infrastructure/async_postgres_repository.py:216`、`proactive_chat/infrastructure/postgres_repository.py:514`、`:484`（delivery） |
| 是否被重置 | 无重置路径 | 全量 grep |
| 租约回收是否 +1 | **不 +1**，只按当前值判 queued/failed | `async_postgres_repository.py:176-190`、`postgres_repository.py:477-495` |
| 退避重排是否 +1 | 不 +1 | `async_postgres_repository.py:687-700` |
| 与重试预算关系 | **同一个计数器**，受 `max_attempts=2` 约束 | `chat_turn_jobs.max_attempts`、`outbound_deliveries.max_attempts=5` |

**冲突**：崩溃恢复会消耗业务重试配额（一次崩溃 + 一次重领 = 用掉一个名额）。若把 `attempt_count` 同时当 fencing 代次，会出现"为保可靠性把 max_attempts 调大，从而把业务重试也放宽"的耦合失控。

**结论：`attempt_count` 保留为业务重试计数，不得承担租约代次。**

#### 3.6.2 方案：三字段分离

claim 型表（`chat_turn_jobs`、`proactive_chat_jobs`、`outbound_deliveries`、未来 `agent_tasks`）增加两个字段：

```sql
lease_generation BIGINT  NOT NULL DEFAULT 0
recovery_count   INTEGER NOT NULL DEFAULT 0
```

**`agent_runs` 不加这两个字段**（见 §1.4）。

**三字段语义（v2.1.1 明确，消除 v2.1 的矛盾）**：

| 字段 | 含义 | 递增时机 | 预算约束 | 现状 |
| --- | --- | --- | --- | --- |
| `lease_generation` | 租约代次：这次写入属于哪个 owner | **每次 claim +1**（含崩溃后重新领取） | 无上限 | ABSENT |
| `attempt_count` | **业务执行尝试次数**：因业务原因发生的执行 | **业务尝试结束时 +1**（失败/放弃）；崩溃不计 | `attempt_count < max_attempts` | 当前语义不同，需改 |
| `recovery_count` | **崩溃恢复次数**：租约过期后被动回收 | **租约过期回收时 +1** | `recovery_count < max_recoveries` | ABSENT |

**v2.1 的矛盾与修正**：v2.1 §3.6.2 写"崩溃恢复不消耗 `attempt_count`"，§3.6.3 又写"`attempt_count` 每次 claim 递增"——两条不能同时成立，因为崩溃后重新 claim 也是一次 claim。v2.1.1 明确：**`attempt_count` 不再在 claim 时递增**，改为在业务尝试结束时递增；claim 时只递增 `lease_generation`。

**实现语义（必须写进代码，不能只改文档）**：

1. `claim_*` 只做：`status='running'`、`lease_generation = lease_generation + 1`、`lease_expires_at = NOW() + TTL`。**不再** `attempt_count + 1`。
2. 租约过期回收：`status='queued'`（或 `failed` 当 `recovery_count >= max_recoveries`）、`recovery_count = recovery_count + 1`、`lease_expires_at = NULL`。
3. 业务失败并决定重试：`status='queued'`、`attempt_count = attempt_count + 1`。
4. 业务成功结束：`attempt_count = attempt_count + 1`（记录实际执行过的次数），`status='completed'`。
5. 领取条件改为：`attempt_count < max_attempts AND recovery_count < max_recoveries`。
6. 所有状态回写仍必须 CAS `lease_generation`。

**`max_recoveries` 的定义（v2.1.2 补齐）**：

| 项 | 定义 |
| --- | --- |
| 形态 | **表字段**，与 `max_attempts` 并列：`max_recoveries INTEGER NOT NULL DEFAULT 5`。按表/按行可调，不用全局配置常量 |
| 建议默认值 | `chat_turn_jobs=5`、`proactive_chat_jobs=5`、`outbound_deliveries=5`、`agent_tasks=10`（长任务对基础设施故障更容忍） |
| 语义 | **允许发生租约过期回收的次数上限**。`recovery_count` 每次回收 +1；达到 `max_recoveries` 时置 `failed`，`error_code='recovery_exhausted'` |
| 有效恢复次数 | **max_recoveries − 1**。例：`max_recoveries=2` 表示第 1 次过期后可恢复、第 2 次过期后终止，即只允许 1 次实际恢复 |
| 判断顺序 | 回收时先 `recovery_count = recovery_count + 1`，再判断 `recovery_count >= max_recoveries` → `failed`，否则 `queued` |
| 领取条件 | `recovery_count < max_recoveries`（已达上限的行不再被领取） |

**为什么是表字段而不是配置常量**：不同队列的故障代价不同（投递可重试，长任务重跑代价高）；字段允许逐行调整，也便于迁移时对特定行放宽。

**数据迁移（v2.1.3 重写，不可省略）**：

v2.1.1 的错误是"旧 `attempt_count` 直接继承"；v2.1.2 改为按状态迁移，但**顺序仍有逻辑错误**——它先收敛状态（running→queued、sending→unknown）再回填计数器，此时已经无法区分"原来是 running"还是"原来是 queued"。v2.1.3 修正为：**先快照，再回填，后收敛**。

**新增字段（v2.1.3 明确数量）**：

当前改造 **3 张现有表**（`chat_turn_jobs`、`proactive_chat_jobs`、`outbound_deliveries`）；`agent_tasks` 未来创建时采用同一套规则，本任务不改。

| 类别 | 字段 | 作用 |
| --- | --- | --- |
| 运行时 | `lease_generation BIGINT NOT NULL DEFAULT 0` | 租约代次 |
| 运行时 | `recovery_count INTEGER NOT NULL DEFAULT 0` | 崩溃恢复次数 |
| 运行时 | `max_recoveries INTEGER NOT NULL DEFAULT 5` | 允许的租约过期事件上限（含终止那次） |
| 运行时 | `attempt_count`（**已有，语义变更**） | 新语义：业务执行尝试次数 |
| 迁移辅助 | `legacy_status VARCHAR(24)` | 迁移前的原始状态快照，只读 |
| 迁移辅助 | `legacy_claim_count INTEGER NOT NULL DEFAULT 0` | 迁移前的旧 `attempt_count`，只读 |
| 迁移辅助 | `counter_migration_version SMALLINT NOT NULL DEFAULT 0` | 行级迁移阶段标记（0/1/2/3） |
| 语义标记 | `attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE` | `attempt_count` 是否为新语义下的真实值 |

**共新增 7 个字段**（`attempt_count` 是既有字段改语义，不计入新增）。

**历史终态语义统一（v2.1.3 修正）**：旧值是领取次数，不是业务执行次数，无法还原真实业务尝试。因此：

- **所有历史行**（含终态）新 `attempt_count = 0`、`attempt_count_known = FALSE`；
- 历史领取次数一律看 `legacy_claim_count`；
- 新写入的行 `attempt_count_known = TRUE`；
- 统计与报表必须区分：`attempt_count` 只统计新语义，历史行为用 `legacy_claim_count`；
- **禁止**把旧值继续留在新字段里造成同字段两种语义。

**迁移快照与回填规则**（按 `legacy_status` 判定）：

| `legacy_status` | `lease_generation` | `recovery_count` | `attempt_count` | `attempt_count_known` | 说明 |
| --- | --- | --- | --- | --- | --- |
| `collecting` / `pending` | 0 | 0 | 0 | FALSE | 从未领取 |
| `queued` / `retry_wait` | 旧值 | 0 | 0 | FALSE | 旧值语义不可辨，给完整新预算 |
| `running` / `sending` | 旧值 | **1** | 0 | FALSE | 迁移停机造成一次中断 |
| 业务已完成终态 | 旧值 | 0 | 0 | FALSE | 不再领取 |
| 已终止终态 | 旧值 | 0 | 0 | FALSE | **不得因迁移重新可领取** |

**迁移顺序（v2.1.3 唯一版本，顺序不可调换）**：

```text
1. 停写并排空：停止所有 claim 型 worker，等待在途执行结束或超时
2. 备份：pg_dump 三张表
3. 加列：7 个新字段（带默认值）
4. 扩展状态 CHECK：outbound_deliveries 允许 'unknown'
     （必须先于第 7 步；否则第 7 步 sending->unknown 会被约束拒绝）
5. 快照（先保存原始状态）：
     UPDATE <table> SET legacy_status = status,
                         legacy_claim_count = attempt_count,
                         counter_migration_version = 1
     WHERE counter_migration_version = 0
6. 回填（基于 legacy_status，不依赖当前 status）：
     UPDATE <table> SET lease_generation = legacy_claim_count,
                         recovery_count = CASE WHEN legacy_status IN ('running','sending') THEN 1 ELSE 0 END,
                         attempt_count = 0,
                         attempt_count_known = FALSE,
                         counter_migration_version = 2
     WHERE counter_migration_version = 1
7. 收敛状态（回填之后才允许改状态）：
     running -> queued；sending -> unknown；counter_migration_version = 3
8. 校验：行数一致、无 NULL、无 `counter_migration_version < 3` 的残留、
        活跃态无 `legacy_claim_count > 0 AND attempt_count > 0`
9. 写完成标记：所有表全部 version=3 且校验通过后，才写 `schema_migrations`
10. 部署新代码
11. 启动 worker
12. 验证：双 worker 竞争、崩溃恢复、僵尸写入、回滚演练
```

**为什么第 4 步必须在第 7 步之前（v2.1.3 补充）**：A2 原本负责扩展 `outbound_deliveries` 的状态 CHECK 以加入 `unknown`（见 ADR-034：当前只有 5 态）。若 A1 先执行 `sending → unknown`，会因 CHECK 拒绝而整段迁移失败。**因此把"允许 `unknown`"提前到 A1**；`submitted` 与完整投递状态机仍留在 A2。

**幂等与断点续跑（v2.1.3 新增）**：

v2.1.2 用 `legacy_claim_count = 0 AND lease_generation = 0` 判断未迁移，**不成立**——0 是合法历史值，重复执行会误处理。v2.1.3 改为两级标记：

| 级别 | 机制 |
| --- | --- |
| 脚本级 | 迁移版本表 `schema_migrations(version)` 写入如 `a1_fencing_counters_v1`；脚本启动先查，已存在则整段跳过 |
| 行级 | `counter_migration_version`：0=未迁移、1=已快照、2=已回填、3=已收敛 |

**完成标记的写入时机（v2.1.3 明确，不可提前）**：

```text
开始：只检查 schema_migrations，不登记
每阶段：只更新行级 counter_migration_version
全部表达到 version=3 且校验全部通过
最后：才 INSERT schema_migrations('a1_fencing_counters_v1')
```

**禁止在第 1 步之前或任何中间阶段写完成标记**——否则中途崩溃后重启会直接跳过，行级进度失去意义。

规则：

1. 每个阶段只处理 `counter_migration_version = N` 的行，处理后置 `N+1`，**天然幂等**；
2. 中途失败可从中断阶段继续，不会重复处理已完成行；
3. 脚本必须能回答：哪些行已迁移、哪些未迁移、失败停在哪个阶段、重复执行是否改变结果；
4. **禁止**用业务计数器（`attempt_count`、`legacy_claim_count`）的 0 值判断迁移状态；
5. 迁移完成后，`legacy_status` / `legacy_claim_count` / `counter_migration_version` 保留（只读，供审计与回滚），不删除；
6. **必须在隔离环境实测**：快照阶段中断、回填阶段中断、收敛阶段中断三种情况下的重跑。

**关键约束**：

1. **第 1 步必须彻底排空**：旧代码不认识 `lease_generation`，混跑期间 fencing 不生效。
2. **第 4 步必须在第 7 步之前**：CHECK 未扩展时 `sending→unknown` 必然失败。
3. **第 5 步必须在第 7 步之前**：先保存原始状态，再改变状态；顺序颠倒会丢失 running/sending 信息。
4. **第 6 步必须基于 `legacy_status`**，不能基于当前 `status`。
5. 不删除列、不改类型、不重置业务数据。

**回滚（含数据回滚）**：

| 阶段 | 回滚方式 |
| --- | --- |
| 只加列、未快照 | 回滚代码即可 |
| 已快照、未回填 | `legacy_status`/`legacy_claim_count` 保留原始值，回滚代码即可 |
| 已回填、新代码未启动 | 用快照反向恢复：`attempt_count = legacy_claim_count`（活跃态）、清空新字段、`counter_migration_version = 0`，再回滚代码 |
| 新代码已运行 | **不允许盲回滚**：先导出状态、按新语义换算，或前滚修复 |

**已知不精确性（必须写进迁移报告）**：

- `recovery_count` 对历史行只是下限（历史崩溃次数未记录）；
- `lease_generation` 用旧领取次数近似；
- 历史行的 `attempt_count` 统一为 0 且 `attempt_count_known=FALSE`，**不是真实业务次数**；
- 迁移报告必须列出：各状态行数、`running→queued` 与 `sending→unknown` 数量、快照与回填的行数校验结果。

**`max_recoveries` 的命名说明**：保留该名称，定义为"允许的租约过期回收事件上限（含导致终止的那一次）"，有效恢复次数 = N−1。若团队认为名称易误解，可在实现前改名为 `max_lease_expirations`，语义不变。

**为什么不能用方案"继续在 claim 时 +1"**：那样崩溃恢复必然消耗业务重试预算，且无法分别观测"业务失败"与"基础设施故障"。三字段分离后，两者的预算独立，可分别告警。

#### 3.6.3 五类 ID 必须区分

| ID | 回答的问题 | 生命周期 | 现状 |
| --- | --- | --- | --- |
| `lease_generation` | 这次写入属于哪个 owner | 每次 claim 递增 | ABSENT |
| `attempt_count` | 这个单元经历了几次业务尝试 | 业务尝试结束时递增 | IMPLEMENTED（语义待改） |
| `tool_call_id` | 这一次工具调用是哪一次 | 单次调用 | IMPLEMENTED（`agent_tool_calls`） |
| `operation_id` | **同一个逻辑副作用**是哪一次 | 跨重试/重启/重规划不变 | ABSENT |
| `delivery_id` | 这一次对外投递是哪一次 | 单条投递记录 | IMPLEMENTED（`outbound_deliveries`） |

#### 3.6.3.1 `operation_id` 的稳定身份（v2.1.2 修订）

v2.1 的两种格式都不成立（`op:{task_id}:{step_no}` 在多工具冲突；`op:{run_id}:...` 重启后失效）。v2.1.1 改为 `(scope_type, scope_id, operation_slot)`，但**仍有缺陷**：`scope_id` 用 `(task_id, step_no)`，而重规划会改变 `step_no`，同一逻辑副作用会被分配两个身份，重新引入重复发送风险。

**修正后的四层模型**：

```text
Task
 ├── Step（plan_version + step_no）：计划中的步骤，重规划会变
 └── Logical Step（logical_step_id）：逻辑步骤身份，跨 plan_version 稳定
       └── Logical Operation（operation_id）：稳定的副作用身份
             └── Attempts（tool_call_id 级）：每次实际调用
```

| 概念 | 定义 | 稳定性 |
| --- | --- | --- |
| `logical_step_id` | 任务内逻辑步骤 ID，首次规划时分配；重规划可继承 | **跨 plan_version 稳定** |
| `operation_slot` | 该 logical step 内第几个逻辑副作用（0,1,2...） | 跨重试/重启稳定 |
| `operation_id` | `op:{task_id}:{logical_step_id}:{slot}` | **首次写入后不变** |
| `tool_call_id` | 每次实际工具调用 | 每次调用不同 |

**重规划时的身份规则**：

1. **已完成步骤**：`logical_step_id` 与其 `operation_id` 全部保留，不因重规划改变。
2. **未完成步骤被新计划沿用**：planner 必须显式返回 `supersedes_logical_step_id`（或等价字段）；Runtime 复用原 `logical_step_id`，从而复用原 `operation_id`。
3. **新计划产生的新步骤**：分配新的 `logical_step_id`。
4. **无法判断是否同一操作时**：默认分配新 `logical_step_id`，并依赖下一条的"执行前查重"兜底。

**执行前查重（v2.1.3 修正误伤问题）**：

v2.1.2 的规则是"按 `(task_id, tool_name, intent_digest)` 查到 `succeeded` 就跳过"，**会误伤正常操作**：用户明确要求"再给 A 发一次同样的话"时，两次操作参数相同、意图摘要相同，第二次会被错误跳过。

修正后的职责划分：

| 判断依据 | 职责 | 是否决定跳过 |
| --- | --- | --- |
| `operation_id` | **唯一逻辑操作身份** | ✅ 是（唯一依据） |
| `(logical_step_id, slot)` | 区分不同逻辑副作用 | ✅ 是（构造身份） |
| `args_digest` | 检测同一 operation 的参数是否被意外改变 | ❌ 否（只报错或新 slot） |
| `intent_digest` | **辅助发现疑似重复** | ❌ **否**（只标记） |

执行前流程：

```text
1. 用 (task_id, logical_step_id, slot) 构造 operation_id
2. 按 operation_id 查记录：
     succeeded        → 跳过执行，复用结果（同一操作的重试）
     unknown          → 拒绝执行，任务置 blocked，要求核查
     executing 未过期 → 拒绝执行（不应并发）
     failed（确认未生效）→ 允许重试，复用同一 operation_id
     不存在           → 新建 prepared 记录并执行
3. 额外查重（不决定跳过）：查同 task 内 args_digest 相同的其他 succeeded operation
     → 若有，写入 suspected_duplicate 标记，交由上层策略（可要求确认）
     → 不同 logical_step_id 的相同参数**不得自动跳过**
```

**`intent_digest` 的定义必须收紧**：只由**结构化字段**计算（工具名 + 规范化参数 + 目标标识），**不得包含模型生成的自由文本摘要**——否则同一意图换一种说法就得到不同哈希，查重失效。若确实需要意图语义，单独存 `intent_text` 供人读，不参与哈希。

**唯一约束与并发分配**：

- `UNIQUE(operation_id)`；
- `UNIQUE(logical_step_id, operation_slot)`；
- 同一 task 只有一个 owner（任务租约保证），因此 slot 分配在单执行者内串行完成；
- **slot 必须在执行前先写库再执行**，禁止只存在内存计数器；
- 同一 `(logical_step_id, slot)` 的参数变化 → 视为新操作，必须分配新 slot 或报错，**禁止静默复用**。

**规则**：

1. `operation_id` 不是运行时临时拼接，而是"首次执行前写入、之后始终从库里读"。
2. 同一逻辑副作用在重试、进程重启、**重规划后**必须拿到同一个 `operation_id`。
3. 不同逻辑副作用必须不同 ID；**即使参数完全相同**。
4. 操作记录至少包含：`operation_id`、`task_id`、`logical_step_id`、`operation_slot`、`plan_version`、`step_no`（当前关联）、`tool_name`、`args_digest`、`intent_digest`、`suspected_duplicate`、`owner_lease_generation`、`status`、`result_ref`、`created_at`、`updated_at`。

**操作状态机（必须持久化）**：

| 状态 | 含义 | 进入条件 |
| --- | --- | --- |
| `prepared` | 已登记，未执行 | 首次写入 |
| `executing` | 正在执行 | 执行前 CAS 置位 |
| `succeeded` | 执行成功 | 工具返回 `COMPLETED` |
| `failed` | 执行失败且确定无外部副作用 | 工具返回 `FAILED` 且可确认未生效 |
| `unknown` | **已发出但无法确认外部结果** | 执行中崩溃、超时、无回执 |

**unknown 的硬规则**：外部平台不支持幂等时，`unknown` 状态**不得因"数据库没有成功记录"而再次执行**。必须先核查（查询平台、用户确认或人工介入）。

**持久化载体（v2.1.1 明确）**：优先复用现有 `agent_tool_calls` 加列（`operation_id`、`slot`、`args_digest`、`intent_digest`、`suspected_duplicate`、`owner_lease_generation`、`status`、`result_ref`），**不新建独立 operations 表**；只有当"一个工具调用产生多个逻辑副作用"成为真实需求时，才拆表。

#### 3.6.4 状态回写必须 CAS（清单）

**Task / Turn / 投递状态回写**：

| 回写点 | 当前条件 | 目标条件 |
| --- | --- | --- |
| `complete_turn` | 事务内 `status='running'` | `+ lease_generation = %s` |
| `fail_turn` | `status='running'` | `+ lease_generation = %s` |
| `reschedule_turn` | `status='running'` | `+ lease_generation = %s` |
| `mark_delivery_delivered` | `status='sending'` | `+ lease_generation = %s` |
| `mark_delivery_retry` | `status='sending'` | `+ lease_generation = %s` |
| proactive job 状态回写 | `status='running'` | `+ lease_generation = %s` |
| 未来 task 状态回写 | — | 必须 CAS |

**Operation 状态回写（v2.1.3 新增，Task 开发前必须实现）**：

Operation（`agent_tool_calls` 中的逻辑操作记录）也必须受 Task 租约约束，否则僵尸 worker 可以改写新 owner 的操作状态：

| 写入点 | 条件 |
| --- | --- |
| `prepared → executing` | `AND owner_lease_generation = %s`（当前 task owner 的代次） |
| `executing → succeeded` | `AND owner_lease_generation = %s AND status='executing'` |
| `executing → failed` | 同上 |
| `executing → unknown`（租约过期且外部结果不明） | 由回收方执行；校验 `owner_lease_generation` |
| 旧 generation 的任何写入 | **必须失败**（`rowcount=0`），不得启动新操作或覆盖新 owner |

规则：

1. `agent_tool_calls` 增加 `owner_lease_generation BIGINT NOT NULL DEFAULT 0`；
2. 写入时从当前 Task/Turn 的租约读取 `lease_generation` 并写进该字段；
3. 所有 operation 状态写入 `AND owner_lease_generation = %s`；
4. 新 owner（generation 递增后）可以覆盖旧记录，旧 owner 不能；
5. **数据库 fencing 不能阻止已经发往第三方平台的请求**：外部幂等能力必须独立处理（§4.5、§7.4）；租约过期且外部结果不明时一律进 `unknown`，不得直接重发。

**新 owner 如何接管旧 Operation（v2.1.3 明确）**：

前提：Worker A（generation=1）崩溃，Worker B（generation=2）领取了 Task。B 不能直接按 `owner_lease_generation=2` 找到 A 留下的记录（原记录仍是 1），必须做**原子接管 CAS**：

```sql
UPDATE agent_tool_calls
SET owner_lease_generation = 2, updated_at = NOW()
WHERE operation_id = %s
  AND owner_lease_generation = 1
  AND status = '<期望的原状态>'
```

按原状态分别处理：

| 原 Operation 状态 | B 的处理 |
| --- | --- |
| `prepared` | CAS 接管（1→2），保持 `prepared`，然后执行 |
| `executing` | **先判定外部副作用是否可能已发生**；无法确定 → 转 `unknown`；确认未发生 → 转 `failed` 后按失败处理 |
| `succeeded` | 读取结果并复用，**不再执行** |
| `failed`（确认未生效） | CAS 接管后允许重试，复用同一 `operation_id` |
| `unknown` | **阻止执行**，任务置 `blocked`，等待核查 |

**硬规则**：

1. **接管数据库记录 ≠ 可以安全重新执行外部操作。** 接管只解决"谁有权写这一行"，不解决"外部是否已经发生过"。
2. 只允许从 `prepared` / `failed`（确认未生效）两个状态**接管并执行**；`executing` 必须先判定副作用，`unknown` 必须阻止。
3. 接管与执行必须是两个可分离的步骤，中间崩溃后重新接管不能跳过判定。
4. 接管逻辑必须进入 StepExecutor 的验收（阶段 C）。

**所有回写点均为单行 UPDATE，CAS 改造成本低**（已核实）。

### 3.7 断点与恢复（PROPOSED）

| 场景 | 语义 | 要求 |
| --- | --- | --- |
| Turn 执行中崩溃 | 整批重跑（回复未交付） | 消息已落库；`complete_turn` 事务保证回复至多一次；CAS 防僵尸 |
| Task 步骤中崩溃 | 从 `current_step_no + 1` 续跑 | 已完成步骤不重做；重执行当前步骤要求 `operation_id` 幂等 |
| 进程重启 | 所有 claim 型 worker 靠 DB 租约恢复 | 禁止只靠内存定时器或内存队列 |
| 用户取消 | `cancelled`，不再恢复 | 取消原因落库 |
| 超过 deadline | `expired`，摘要回写 | 不静默消失 |
| 外部结果未知 | `unknown`（见 §4.5） | 不得直接当失败并盲目重发 |

### 3.8 优先级与让位（PROPOSED）

用户消息永远优先于自主活动（P8）。

| 优先级 | 类型 | 抢占规则 |
| --- | --- | --- |
| P0 | 用户交互消息（APP／微信／设备语音） | 可要求自主活动让位 |
| P1 | 用户显式创建的定时任务、Task 步骤 | 不抢占 P0 |
| P2 | 自主动作（presence 念头、B站扫描、自主 Task） | 遇到 P0 让位 |

实现要求：用户消息落库成功后写**让位信号（DB）**；自主执行在步骤边界检查；让位后置 `paused`（不是 `failed`）并保存断点；用户回合结束后按新鲜度决定是否恢复。

### 3.9 取消（PROPOSED，v2.1 修订）

v2.0 的 ADR-030 建议"进程内 `asyncio.Event`"。**多实例下进程内事件不能保证正确性**，v2.1 修订为：

| 层 | 机制 | 地位 |
| --- | --- | --- |
| 事实源 | `chat_turn_jobs.status='cancelled'` / `agent_runs.cancel_reason` / `agent_tasks.status='cancelled'` | **唯一正确性来源** |
| 快速通知 | 进程内 `asyncio.Event` | 优化，可无 |
| 跨实例传播 | DB 轮询（执行前查询）或 PostgreSQL `LISTEN/NOTIFY` | 正确性补充 |

规则：

1. **取消状态写入 DB 才算取消成功**；进程内 Event 只是加速度。
2. 每个步骤执行前检查取消状态；工具执行前检查一次。
3. **已经开始的外部副作用**：定义"尽力而为"语义——不回滚已发出的请求，记录结果；若外部支持取消则调用。
4. 取消原因必须持久化。
5. **取消后禁止自动恢复**（与"让位暂停"区分：让位可恢复，取消不可）。
6. 部署策略：**按多实例正确性设计，近期可以单实例部署**。

### 3.10 Session-based Execution（FUTURE）

游戏等持续交互需要 Session。约束：Session 内部快速循环，模型只在关键决策点介入；有显式开始/暂停/结束与超时；不进入 `chat_turn_jobs`；独立表与 worker。本次不设计、不建表。触发条件见 §9.4。

### 3.11 不引入 Agent 编排框架（PROPOSED）

不引入 LangGraph / AutoGen。理由：缺口是工程能力（持久状态机、租约、断点、抢占），框架不提供且会引入第二状态源；现有内核的重试预算、交付门禁、确定性兜底是框架不覆盖的资产；Echo 是单人格陪伴，非多 Agent 协作。

复核条件：任务出现 ≥2 种拓扑且需要并行 Step 时，优先自研 `step.depends_on`。

---

## 4. Communication Gateway 规范

### 4.1 边界（PROPOSED）

Gateway 负责"把外部事件变成确定的内部输入，把内部输出变成确定的外部投递"。不做推理、不做人格、不做业务决策。

属于 Gateway：渠道鉴权、协议转换、幂等、消息与媒体持久化、异步窗口、上下文材料装配、投递/重试/回执。
不属于 Gateway：回复生成、是否主动联系、任务规划、记忆抽取、设备能力实现。

现状（IMPLEMENTED）：入站 5 条入口、出站 3 条路径；3 条入站旁路同步执行，2 条出站不经 `outbound_deliveries`。

### 4.2 统一入站协议（PROPOSED）

| 字段 | 说明 | 现状 |
| --- | --- | --- |
| `channel` | 来源渠道（DB CHECK 约束） | IMPLEMENTED |
| `external_message_id` | 平台侧消息 ID | PARTIAL |
| `client_message_id` | 幂等键 | PARTIAL |
| `user_id` | 服务端解析 | IMPLEMENTED |
| `text` | 文本 | IMPLEMENTED |
| `media[]` | type／url／local_path／mime／size／status | ABSENT |
| `visibility` | `main_chat`／`wechat_history`／`device_history`／`internal` | IMPLEMENTED |
| `created_at` | 平台时间 | PARTIAL |
| `producer` | 固定 `inbound` | IMPLEMENTED |

硬规则：`(user_id, client_message_id)` 唯一（已存在，`postgres_schema.py:1153-1157`）；`INSERT INTO chat_messages` 只允许一个仓储函数；`producer` 与 `conversation_channel` 必须显式传参无默认值；媒体先落地再关联；**同步旁路只允许设备语音**，其余必须走队列，且同步旁路也必须写投递事实。

### 4.3 异步窗口（IMPLEMENTED，必须保留）

- 窗口是数据库一行（`chat_turn_jobs`），不用内存定时器。
- 滑动静默 2.5s + 硬截止 10s + 8 条 + 6000 字。
- 归批按 `(user_id, conversation_id, channel)`：不同渠道不合并。
- 串行按 `conversation_id`。
- 存储层不合并消息，批次只在装配层拼接。
- `complete_turn` 单事务写"回复 + 投递意图"。

允许演进（PROPOSED）：窗口增加"媒体就绪"条件；语音超时降级；`turn_id` 兼作 `batch_id` 保留并显式说明。

禁止：新建第二套消息队列；把观察事件塞进 `chat_turn_jobs`；为跨渠道批次拆表。

### 4.4 媒体生命周期（PROPOSED）

```text
received → ingested（有 asset_id）→ processed（ASR/转述/缩略图）
        ↘ failed（降级为文本占位，消息照常可回复）
```

硬规则：消息与媒体引用稳定（`stable_message_id` + `asset_id` + `position`，补 `(message_id, position)` 唯一约束）；媒体失败不阻塞回复；历史恢复渲染媒体摘要；媒体资产与消息记录生命周期分离；入模前校验 MIME/大小/张数。

### 4.5 出站投递状态机（PROPOSED，v2.1 修订）

v2.0 只写了"必须覆盖 submitted 与 unknown"，未定义语义。v2.1 补全。

#### 4.5.1 状态定义与可验证条件

| 状态 | 含义 | 可验证条件 | 当前 |
| --- | --- | --- | --- |
| `pending` | 待投递 | 记录已创建 | IMPLEMENTED |
| `sending` | 已领取，正在投递 | 租约有效（`lease_generation` 匹配） | IMPLEMENTED |
| `submitted` | **传输层已接受**，未获送达确认 | 传输调用成功返回（如 HTTP 2xx、桥返回 accepted） | ABSENT |
| `delivered` | **有可靠送达确认** | 平台回执／用户端确认 | IMPLEMENTED（但当前把"传输成功"当 delivered，需修正） |
| `unknown` | **无法确定外部是否已接受或送达** | 租约过期且无回执，或传输超时 | ABSENT |
| `retry` | 可安全重试 | 确定未送达，或平台支持幂等 | IMPLEMENTED |
| `failed` | 重试耗尽 | `attempt_count >= max_attempts` | IMPLEMENTED |

#### 4.5.2 unknown 的处理规则

1. `sending` 租约过期且**没有收到回执** → 进 `unknown`，**不得直接置 retry 重发**。
2. `unknown` 是否可以安全重试，取决于**外部平台是否有幂等能力**：

| 平台能力 | 处理 |
| --- | --- |
| 支持幂等键（能识别重复提交） | 可用同一 `operation_id`/幂等键重试；成功后 `delivered` |
| 不支持幂等键 | **不得自动重发**；保留 `unknown`，等待核查或人工处理 |
| 有能力查询投递结果 | 先查询；确认未发送再重试，确认已发送则 `delivered` |

3. 微信桥的幂等能力：**证据不足（源码不在仓库）**，默认按"不支持幂等"处理。
4. **不得声称能保证第三方平台的绝对 exactly-once**，除非有平台能力与验证依据。可实现的目标是"我方至多一次发起 + 结果可核查"。

#### 4.5.3 APP SSE 的语义（v2.1 明确）

APP SSE 是**在线推送通道**，其状态语义与外部平台不同：

| 事件 | 状态 |
| --- | --- |
| SSE broker 写入成功 | `submitted`（不是 `delivered`） |
| 客户端回执（若实现） | `delivered` |
| 无回执、连接断开 | `unknown` 或 `delivered`（取决于产品定义，必须显式选择） |

**明确结论（PROPOSED）**：APP SSE **进入统一投递状态机**，但默认只到 `submitted`；不做送达确认，重连后靠历史补拉（现有行为）。**禁止**把"SSE 写入成功"当作 `delivered`。

#### 4.5.4 统一投递硬规则

- `outbound_deliveries` 是唯一投递事实源；任何"已送达"声明必须有记录。
- 投递与生成解耦：独立调度，不允许"没有生成任务时才投递"。
- 必须有 `sending` 超时回收（reaper），按 §4.5.2 分流到 `unknown`/`retry`。
- 渠道实现通过端口/注册获得，禁止硬编码 `if channel != "wechat": return False`。
- 主动消息与普通回复共用同一状态机（P5）。
- 投递回写必须 CAS（`lease_generation`）。

### 4.6 REPLY 与 PROACTIVE（PROPOSED）

| 维度 | REPLY | PROACTIVE |
| --- | --- | --- |
| 触发 | 用户入站消息 | 自主意图或用户定时 |
| `producer` | `inbound` → `agent` | `proactive`／`presence`／`bili_worker` |
| `conversation_channel` | 有值（来源渠道） | NULL（不由用户消息触发） |
| 投递渠道 | 来源渠道 | Contact Gate 决定（P4） |
| 投递表 | `outbound_deliveries` | `outbound_deliveries`（同一张） |

已知限制：自主消息 `conversation_channel IS NULL`，不进渠道历史。用 `outbound_deliveries` 反查"实际投递到哪里"补上下文。

### 4.7 跨渠道上下文（v2.1 重写）

**已批准方案（P2/P3）不可改**：当前渠道完整上下文 + 其他渠道摘要与活动概览 + 按需检索原始历史。不得改为完全共享，也不得改为完全隔离。

v2.1 把"混合"落成**四级访问模型**，避免实现时被误解为"把所有渠道原始记录平铺进 Prompt"：

| 级别 | 内容 | 进入 Prompt 的方式 | 隐私边界 |
| --- | --- | --- | --- |
| L-A 长期记忆 | `user_memories` 等跨渠道事实 | 按相关度注入 | 共享（这是"同一个 Echo"的基础） |
| L-B 其他渠道摘要 | 渠道维度摘要 + 活动概览 | 每渠道 1 段，有 token 预算 | 共享，但**不含原文** |
| L-C 原始历史 | 其他渠道原始消息 | **默认不注入**；仅在按需检索时取回片段 | 受访问授权控制 |
| L-D 当前渠道 | 当前渠道完整历史 | 完整注入，占主要预算 | 完整 |

机制要求（PROPOSED）：

1. **渠道维度摘要**：`conversations.summary` 目前是单一 summary，需要按渠道维度生成或提供渠道过滤。摘要必须标注"这是摘要"，不得冒充原话，并记录来源渠道。
2. **按需检索**：必须有真实工具消费者（当前 `search_past_messages` 不存在，`get_message_by_id` 无生产调用）。检索结果必须带来源渠道与时间。
3. **跨渠道访问授权**：用户可关闭"其他渠道上下文"，关闭后 L-A/L-B/L-C 对该渠道不可用；L-D 不受影响。
4. **关闭行为**：关闭只影响注入与检索，不删除数据；重新开启后恢复。
5. **敏感内容过滤**：密码、支付、证件等敏感内容不进摘要、不进检索结果；由内容分类 + 关键词 + 渠道策略共同决定。
6. **自主消息归属**：自主消息 `conversation_channel IS NULL`；通过 `outbound_deliveries` 可反查实际投递渠道，用于上下文恢复（"我昨天在微信上跟她说过这句话"）。当前未实现。

#### 4.7.1 记忆与摘要的来源追踪（PROPOSED，v2.1.1 新增）

**必须解决的问题**：若不做来源追踪，渠道授权会被长期记忆绕过。

```text
1. 用户在微信告诉 Echo 一件事
2. Echo 提炼为长期记忆写入 user_memories
3. 用户关闭微信的跨渠道访问
4. Echo 仍能通过 L-A 长期记忆拿到这条信息  ← 绕过授权
```

规则：

1. **每条长期记忆必须记录来源渠道**：`source_channels`（渠道集合）与 `source_refs`（消息/事件引用）。
   现状：`user_memories` 只有 `source_message_id`（`db/postgres_schema.py` 有该列索引），可通过消息反查渠道，但**无法表达"由多个渠道信息合并产生"**。
2. **多渠道合并的记忆记录全部来源**，不得只留其中一个。
3. **来源渠道被关闭后按"严格过滤"处理**：只要记忆的 `source_channels` 包含被关闭渠道，该记忆不注入（宁可少，不可绕过）。
   - 不做"仍有其他开放来源就保留"的宽松处理——那会让关闭形同虚设。
4. **摘要继承来源渠道的访问控制**：渠道摘要（L-B）本身带 `source_channel`；关闭该渠道后，该摘要不可注入。
5. **检索结果同样过滤**：按需检索返回的片段若来自被关闭渠道，不返回。
6. **不删除数据**：过滤只作用于注入与检索；用户重新开启后恢复。
7. **来源追踪必须由写入方保证**，不能由读取方猜测；缺少来源的记忆按"不可注入"处理（fail-closed）。
8. 记忆抽取与摘要生成的提示词不得要求模型"猜测来源渠道"；来源只能来自结构化字段。

**落地要求**：

| 项 | 要求 | 现状 |
| --- | --- | --- |
| `user_memories` 来源字段 | 增加 `source_channels`（JSONB 或 TEXT[]）、`source_refs`、`derived_from` | ABSENT（只有 `source_message_id`） |
| 摘要来源字段 | 渠道摘要带 `source_channel` | ABSENT（单一 summary） |
| 注入过滤 | 按关闭渠道过滤 L-A/L-B/L-C | ABSENT |
| 多渠道合并记录 | 合并时保留全部来源 | ABSENT |
| fail-closed | 无来源的记录不注入 | ABSENT |
| **来源传递性** | 派生记忆继承原始来源 | ABSENT |

#### 4.7.2 来源的传递性（v2.1.2 新增）

只记录**直接来源**不够。记忆会演化、压缩、合并，如果派生记忆只记录直接输入，原始渠道会从来源链上消失：

```text
微信原始消息
    ↓
记忆 A（来源：微信）
    ↓ 总结
记忆 B（直接来源：记忆 A）      ← 若只记直接来源，微信信息在这里"洗白"
    ↓ 与 APP 信息合并
记忆 C（直接来源：记忆 B + APP）← 关闭微信后仍可通过 C 拿到微信内容
```

规则：

1. **合并取并集**：多条记忆合并为一条时，`source_channels` = 所有**原始**来源的并集，不是直接输入来源的集合。
2. **演化继承**：总结、压缩、改写、提炼产生新记忆时，必须继承被处理记忆的 `source_channels` 与 `source_refs`。
3. **血缘可查**：派生记忆记录 `derived_from`（父记忆 ID 列表），形成可追溯的血缘链。
4. **无法证明来源完整 → fail-closed**：任何一环缺失来源，整条派生记忆不注入；不允许"部分来源已知"就放行。
5. **来源变更向下游传播**：更新或删除某条记忆的来源时，必须检查其下游派生记忆；下游无法重新证明来源的，标记为不可注入。
6. **摘要同样适用**：渠道摘要若被再次摘要，必须继承 `source_channel` 集合。
7. **提示词不得要求模型推断来源**：来源只能来自结构化字段；模型生成的"这条记忆来自哪"不作为依据。

**落地要求**：

| 项 | 要求 |
| --- | --- |
| 记忆写入 | 合并/演化时显式计算来源并集 |
| 记忆存储 | `source_channels` + `source_refs` + `derived_from` |
| 注入过滤 | 递归取原始来源，再按关闭渠道过滤 |
| 来源变更 | 触发下游检查（可异步，但必须在下次注入前完成） |
| 历史记忆 | 按 `source_message_id` 反查渠道；反查不到的标记"来源未知"，fail-closed |

**代价**：记忆写入路径变复杂；血缘链需要维护；历史记忆可能大量不可注入。

**风险**：
- 来源并集在长期演化后可能覆盖所有渠道，导致关闭任一渠道就让大量记忆失效；这是隐私优先的必然结果，需要向用户说明；
- 血缘检查若不同步，可能出现"来源已变更但下游未更新"的窗口；建议在注入时实时校验而不是只依赖异步任务。

禁止：

- 把所有渠道原始历史平铺进 Prompt（违反 P2 的"摘要"要求）。
- 因渠道隔离而让模型丢失长期记忆（违反 P1）——但"关闭渠道后丢失该渠道来源的记忆"是授权的必然结果，不属于违反 P1。
- 用 Prompt 声明代替访问控制。
- **让摘要或长期记忆成为绕过原始历史授权的通道**。
- **只记录直接来源、不继承原始来源**（v2.1.2 明确禁止）。

---

## 5. Autonomy 规范

### 5.1 三层分离（PROPOSED）

| 决策 | 归属 | 输出 | 禁止 |
| --- | --- | --- | --- |
| 决定做什么 | Presence | `Intent` | 不写正文、不投递、不执行工具 |
| 执行任务 | Agent Runtime | Run／Task 状态、Observation | 不决定是否联系用户 |
| 决定是否联系 | Proactive Chat（Contact Gate） | `send/defer/suppress` + 渠道 + 理由 | 不生成正文、不执行工具 |

**核心不变量：自主做事 ≠ 通知用户。**

现状问题（IMPLEMENTED 事实，已复核）：
- 念头 `salience ≥ 0.3` 即推送，与 Presence 设计"念头默认不发"相悖；
- 用户关闭自发消息后，presence 产出的 goal job 仍会投递（`proactive_chat/application/worker.py:66-67` 跳过了 `:91` 的 `allow_spontaneous_chat` 检查）；
- 发送即记账（`presence_service.py:281-291`），suppress/fail 后统计失真；
- 暂停（`pause_indefinite`）把排队 goal 标 failed，恢复后不回来；
- 四处裁决"要不要说"。

### 5.2 Presence（IMPLEMENTED，需收窄）

保留：心跳与 tick、在场状态、`next_tick_at`、静默时段、念头生成（`presence_thoughts`）、跨重启接续、议程活动、记忆沉淀。

收窄（PROPOSED）：只产 `Intent`，不建 goal、不算 outreach、不决定触达；tick 内禁止阻塞式同步 DB 调用；念头默认不联系用户；tick 循环必须有 DB 租约。

### 5.3 Proactive Chat（IMPLEMENTED，收窄为 Contact Gate + Delivery Gateway）

保留：偏好、预算、去重、`notification_outbox`、`proactive_goals`/`proactive_chat_jobs` 作为审计轨迹。

收窄（PROPOSED）：唯一裁决点 `ContactDecision(send|defer|suppress, channel, reason, expires_at)` 落库可审计；用户偏好全路径生效；`paused ≠ failed`；发送成功才计数；投递不得绕过 `outbound_deliveries`；渠道由决策产出；产品策略从仓储上移到 domain。

### 5.4 休眠与唤醒（IMPLEMENTED 基础，PROPOSED 增强）

轻量 Runtime 常驻（presence tick），复杂执行按需唤醒；无活动可休眠；用户消息可打断自主活动。唤醒来源必须可枚举：tick、用户消息、定时任务、外部事件、任务恢复。

### 5.5 中断与让位（PROPOSED）

见 §3.8 / §3.9。禁止硬 `asyncio.cancel`、禁止在工具执行中途中断、禁止无限延后用户消息。

### 5.6 自主任务与用户消息优先级（PROPOSED，v2.1 新增）

自主任务（`origin='autonomy'`）必须遵守：

1. 用户消息到达 → 自主任务在步骤边界 `paused`，保存断点。
2. 用户消息处理完成后，按**新鲜度**决定是否恢复：任务目标仍有效、依赖数据未过期、用户未取消。
3. 自主任务不得占用用户会话的唯一 running 槽位（`idx_chat_turn_jobs_one_running` 只管 chat turn；自主任务有自己的表与租约）。
4. 自主任务产生的消息必须经 Contact Gate，不得直发。

---

## 6. Capability 规范

### 6.1 三个概念不能混（v1.0 强化）

| 概念 | 是什么 | 谁拥有 |
| --- | --- | --- |
| 能力提供者 | 确定性业务能力，有自己的数据与事务 | Feature（Domain + Application） |
| Tool | Agent 调用能力的**接口**：名称、描述、schema、超时、返回形状 | `agent` 工具层 |
| Skill | 任务流程、策略与经验封装 | 尚无独立载体（PROPOSED，暂不建） |

规则：Tool 是接口不是实现；能力提供者不知道 Tool 存在；Skill 只有在"同一多步骤流程被重复编排 ≥2 次"时才创建；当前不存在 Skill 机制（ABSENT），不预建。

### 6.2 能力域与抽象（PROPOSED）

| 环境 | 现状 | 抽象建议 |
| --- | --- | --- |
| 宿主电脑 | IMPLEMENTED（节点 + 审批 + 远程命令 + 审计） | 保留；观察与控制分离（§6.3） |
| Echo 专属虚拟机 | PARTIAL（`computer_*` 工具 + `owner_type='echo'`） | 保留现有工具面，不引入 VM 抽象层 |
| Android 手机 | IMPLEMENTED（WebSocket + 无障碍；后端不碰 adb） | 保留；长动作交给 Task 层 |
| 游戏 | ABSENT | FUTURE；需要 Session（§3.10） |

**明确不做**：

- 把三者合并成统一 `Computer` 接口：传输层已统一，差异在**权限语义**；合并成 `target` 参数后，一次误选就能把"无批准执行"打到用户电脑上。
- 后端接入 ADB 并作为能力抽象：后端目前 0 命中 adb；手机走 WebSocket。
- 新建 `capability` feature：`ToolDefinition` 已是统一合同，缺的是元数据。

**建议做**：统一可见形状（`ToolSpecification`）；统一可用性判断（`tool_availability`）；统一权限声明（风险等级 + 允许来源）；统一节点能力校验（服务端派发前校验，当前节点自报但服务端从不检查）。

### 6.3 观察与控制分离（PROPOSED）

| 权限 | 内容 | 默认 | 要求 |
| --- | --- | --- | --- |
| 观察 | 截屏、窗口、摄像头、OCR、通知读取 | **拒绝**（需授权） | 按用户 + 设备 + 时效授权，可撤销 |
| 控制 | 点击、输入、执行命令、打开应用 | **拒绝**（需授权） | 危险操作需逐次确认；有审计 |
| 敏感内容 | 密码、支付、隐私窗口 | **排除** | 需要显式例外并审计 |

**权限是两项独立授权，不是同一个开关。** 当前实现是同一节点配对 + 同一批准流程（IMPLEMENTED 事实）；桌面端 `auto_approve` 默认 `True`（ABSENT 安全默认）。

### 6.4 两类 Observation 必须区分（v2.1 修订，核心）

v2.0 把两种 Observation 混为一谈，导致"推迟全局管线"被误读为"Task 的 observation 也可以不做"。v2.1 明确拆分：

| 类型 | 定义 | 归属 | 状态 |
| --- | --- | --- | --- |
| **Task Step Observation** | 任务某一步实际发生了什么（结构化结果） | `agent_task_steps.observation` | **APPROVED（ABSENT）** |
| **环境 Observation 事件流** | Echo 观察到的环境事实（截图、窗口、手机屏幕、B站扫描） | 尚无独立载体 | **FUTURE** |

硬规则：

1. **Task Step Observation 不得因推迟全局 Observation 管线而被省略。** 它是已批准设计的一部分（P6），随 Task 层一起实现。
2. Task Step Observation 的形态按已批准设计：`{status, safe_for_model, data_keys, error_code}`；planner 只读 `safe_for_model`。
3. 全局环境 Observation 暂不建独立 feature、暂不建独立管线。触发条件：出现**第二个**真实消费方（presence 之外）。
4. 过渡期只允许"最小闭环"：若 presence 需要环境事实，先通过能力端口按需读取（不落库），不建表。
5. **正确性修复优先**：`get_history` 必须按 `visibility` 过滤（ABSENT；`postgres_repositories.py:595-682` 不过滤），否则"模型看到过"会被当成"Echo 说过"。这是建任何 Observation 表之前必须先修的。
6. 无论哪种 Observation 都不得：进入 `chat_turn_jobs`、占用聊天 token 预算、冒充 assistant 消息。

### 6.5 Tool 与 Skill 划分（PROPOSED）

通用 Tool：单次、参数化、结果可判定（读写文件、执行命令、截屏、点击、输入、搜索、发消息、查询状态）。
专属 Skill：多步骤、需要判定"这一步算不算成功"、有失败分支（"看视频并总结"、"手机完成下单"）。
当前所有能力都是 Tool 粒度（IMPLEMENTED）；长流程由 Task Step 序列承担（APPROVED）。**Step 机制可用之前，不新增 Skill 层。**

### 6.6 能力如何提供给 Runtime（IMPLEMENTED，需治理）

现状：工具注册在 `agent/infrastructure/tools/__init__.py`，`ToolSpecification` 暴露，`tool_availability` 判断可用，跨 feature 能力直接 import（违规）。

治理（PROPOSED）：工具依赖 public 契约或端口；禁止持有其他 feature 仓储；注册即能调用，不注册注定失败的能力。

### 6.7 工具面治理（PROPOSED）

现状：默认 46 个工具（含条件注册共 47）；三套流程机制并存（`AppSkill`／`ActionSpec`／`chat_action_routing`）；新增能力要改 4 处。

要求：

1. `ToolSpecification` 增加 `target`、`availability`、`requires_approval`、`risk`（observe/outbound/exec）、`allow_from`、`async_ok`。
2. `tool_selection` 由注册表派生，删除手写名字元组；`ActionSpec` 退化为主动场景配置。
3. 一个工具文件内不得同时包含"设备原语""App 流程""内嵌模型循环"。
4. 内嵌模型循环（`phone_run_task`）上移到 Application 或 worker，不得绕过 `TurnPolicy` 预算。
5. 重复实现收敛：两个 B 站 worker、五处本地桥命令。

### 6.8 设备凭据与配对（PROPOSED，v2.1 新增）

现状（IMPLEMENTED 事实）：VM 节点密钥放在 `0.0.0.0:8899` 静态服务目录中，安装脚本从该地址下载含 token 的配置；配对端点未认证、无尝试锁定、限流键取自可伪造的 `X-Forwarded-For`；`ECHO_DEVICE_TOKEN` 存在全局静态回退。

要求：

1. 节点凭据不得经明文 HTTP 分发；至少一次性令牌 + 短时效。
2. 配对入口必须认证或限流 + 尝试次数锁定。
3. 禁止全局静态 token 回退；必须有撤销机制。
4. 凭据存储、传输、轮换、撤销必须有明确文档与测试。
5. 节点注册时校验 `owner_type`，禁止把用户机误标为 `echo` 机。

---

## 7. Execution Safety 规范

原则：Echo 能自主操作电脑和手机之后，**不能只靠 Prompt 约束行为**。权限、边界、危险确认、审计与恢复必须由程序保证。

### 7.1 权限体系（PROPOSED，现状 PARTIAL）

权限模型是**代码门禁**，Prompt 只是解释。

| 权限项 | 粒度 | 现状 |
| --- | --- | --- |
| 渠道收发 | 按渠道 | PARTIAL |
| 宿主观察 | 单独授权 | ABSENT |
| 宿主控制 | 单独授权 + 危险确认 | PARTIAL |
| 虚拟机操作 | 独立边界 | PARTIAL |
| 手机操作 | 按设备 | PARTIAL |
| 文件访问 | 路径白名单 | **ABSENT** |
| 记忆读写 | 按用户 | IMPLEMENTED |
| 主动联系 | 按渠道 + 频率 | PARTIAL |

要求：每个有副作用的能力声明 `required_permissions` 与 `risk_level`；权限检查在执行前；权限数据有归属、可审计、可撤销；高风险操作需显式确认且不可被模型自我批准。

**明确不建**：独立 RBAC／权限表／PolicyEngine／审计微服务（一人一租户，无第二类主体；`ToolSpecification` 加静态元数据足够）。

### 7.2 设备隔离（PROPOSED）

宿主电脑：观察与控制独立授权；控制需审批；敏感窗口默认排除。
专属虚拟机：Echo 自由使用；不得通过共享目录、剪贴板、网络回环绕过宿主边界。
Android：按设备授权；危险命令（清数据、卸载、改设置）默认禁止或需确认。

**不统一三者的权限语义**（它们的安全边界与失败代价不同）。

### 7.3 文件与执行边界（PROPOSED，v2.1.2 修订，现状 ABSENT）

现状：`computer_exec` 可执行任意 PowerShell（≤4000 字）；`launch` 任意路径；`dsh_task` 任意 workspace；无目录白名单、无只读模式。

**核心修正（v2.1.1 提出，v2.1.2 纠正技术定位）**：路径白名单不足以构成边界。只要允许在宿主 Windows 上执行任意 Shell，仅在文件工具层校验路径就是无效的——脚本、子进程、系统命令都能间接访问文件。边界必须在执行层。

#### 7.3.1 两个设备环境，两套执行边界

| 环境 | 执行边界 | 要求 |
| --- | --- | --- |
| **Echo 专属 VM** | 允许相对自由的 Shell | 必须明确共享目录、挂载点、剪贴板、网络隔离策略；VM 内文件自由，但**不得通过共享通道读写宿主** |
| **宿主 Windows** | **Agent 默认不开放任意 Shell** | 按 §7.3.3 的分层机制实现；**不得**以"提示模型不要乱来"代替 |

#### 7.3.2 文件访问要求（API 层）

1. 明确宿主与 VM 的文件访问边界：VM 自由，宿主受限。
2. 授权目录白名单（能力声明 `allowed_roots`）。
3. 路径规整后校验，防路径穿越（`..`）、符号链接逃逸、目录逃逸。
4. **读取与写入权限分开**；高风险写入与删除需明确授权。
5. 文件操作可审计（路径、操作类型、结果）。

#### 7.3.3 Windows 执行层的技术定位（v2.1.2 修正）

v2.1.1 把 Restricted Token、AppContainer、Job Object 并列写成"三选一沙箱"，**这是错误的**。三者的能力边界不同，不能互相替代：

| 技术 | 正确定位 | 能做什么 | 不能做什么 |
| --- | --- | --- | --- |
| **AppContainer** | **主要隔离机制** | 文件、网络、进程等资源的强制隔离；按需授予 capability | 不能自动继承宿主已有的访问权（这正是它的价值） |
| **独立受限账户 / Restricted Token** | **降低执行身份**，配合 ACL | 让执行身份没有宿主文件的访问权；限制令牌权限 | 单独使用时，若账户仍有权限则隔离不成立 |
| **Job Object** | **辅助管理**：进程树、资源限制、生命周期 | 限制 CPU/内存、保证子进程随父进程终止、防止逃逸到本 Job 外 | **不是安全沙箱**；它不限制文件/网络访问，不能单独作为"防访问宿主文件"的边界 |
| **命令白名单** | 可选执行策略 | 只允许声明的命令与参数形态 | 需要持续维护；不能覆盖白名单内命令的全部副作用 |

**要求**：

1. 宿主侧隔离的**主机制必须是 AppContainer（或等价的 OS 级强制隔离）**，不能只靠 Job Object。
2. 受限账户/Token 用于**配合**（让执行身份本身没有权限），不是唯一手段。
3. Job Object 只用于进程树管理与资源限制，**不得被表述为"文件访问安全边界"**。
4. 命令白名单是可选补充，若采用必须校验"命令 + 参数形态"，防止 `-EncodedCommand`、下载执行、别名绕过。
5. 三项机制可以组合，但验收时**必须证明文件访问被阻断**，不能只证明"用了某个机制"。

#### 7.3.4 产品边界（v2.1.2 明确）

"宿主禁止任意 Shell"必须说清楚约束对象，避免做成功能阉割：

| 场景 | 策略 |
| --- | --- |
| **Agent 自主执行** | 默认不能获得任意 Shell；只能使用已声明、受控的能力 |
| **用户明确授权的一次性操作** | 可以通过**受控执行通道**完成（受限身份 + 审计），不是完全禁止 |
| **自主任务（`origin='autonomy'`）** | **不能继承用户手动操作时的权限**；必须有独立的 `autonomy_scope` |
| **VM 与宿主** | 权限继续独立；VM 的宽松策略不得套用到宿主 |

#### 7.3.5 执行层其余要求

1. 子进程继承约束：由 Echo 启动的进程不得逃逸到未受限账户。
2. 网络出口约束：宿主侧命令不得任意外联下载并执行内容（防止"下载脚本再运行"绕过文件白名单）。
3. 执行账户必须可识别、可审计、可撤销。

#### 7.3.6 禁止

- 用路径白名单假装覆盖了 `exec` 的间接访问；
- 在宿主上开放无约束的 Shell，同时宣称"文件访问有边界"；
- 把 VM 的宽松策略套用到宿主；
- 用 Prompt 说明代替执行层隔离。

### 7.4 幂等与外部副作用（PROPOSED）

| 副作用 | 幂等要求 |
| --- | --- |
| 发送消息 | `(user_id, client_message_id)`（已存在）+ `operation_id` |
| 发送通知 | `notification_outbox` + `operation_id` |
| 设备操作 | `operation_id` 透传；不支持幂等的平台维护去重表 |
| 文件写入 | 目标路径 + 内容哈希 + `operation_id` |
| 模型调用 | 不做跨轮幂等；同轮去重不等于跨轮幂等 |

规则：**声明表示能力，结果表示事实。** "已发送/已执行"必须有真实凭据（`outbound_deliveries` 状态、工具 `COMPLETED`），不接受模型自述。`operation_id` 与状态机见 §3.6.3.1；`unknown` 状态不得因"数据库无成功记录"而重试。

**入站确认与图片回查（A7 修复口径，2026-12-19）**：对用户消息返回“已接收/202”前必须先持久化消息与附件；渠道事件标识进入 `client_message_id` 幂等键，重试命中已有记录时不得重复写入或重复派发后台生成；已持久化的用户轮只追加 assistant 回复；原始图片经受权详情入口按需回查，列表与模型历史仍保留摘要，不把原图塞进默认历史。所有逻辑仍受既有用户身份与渠道可见性约束。

### 7.5 租约与 Fencing（PROPOSED，v2.1 修订）

见 §3.6。要点：独立 `lease_generation`；所有回写 CAS；崩溃恢复与业务重试分离；`sending` 有超时回收；`unknown` 不盲目重发。

**不使用 `attempt_count` 作为 fencing token**（v2.0 方案已否决，理由见 §3.6.1）。

### 7.6 并发（PROPOSED）

同一用户／同一设备的关键操作必须串行（DB 级，不是进程内锁）。进程内锁只能作为优化。工具并发策略必须显式声明（当前全串行，可接受）。

### 7.7 审计与日志（PROPOSED）

有副作用的操作必须可审计：谁、何时、什么权限、什么参数、什么结果。日志不泄露密钥、令牌、原始音频、私人正文。审计数据有保留期与访问控制。**审计表不得无界存储全量正文**（当前 `agent_tool_calls` 存全量 `input_summary`/`output_summary`，日志过滤器只脱敏凭据）。

### 7.8 不可信内容与提示注入（PROPOSED，现状 ABSENT）

工具结果（网页、微信消息、OCR、截图描述）是外部不可信数据。

1. 进入上下文时带 `untrusted` 标记与来源。
2. 不可信内容**不能自行授予工具权限**。
3. 同一轮内由不可信内容触发的外发/执行/设备操作，必须显式确认或被程序拦截。
4. 观察内容（屏幕/OCR）与用户输入同等视为不可信。
5. 提示注入防护是代码门禁，不是提示词免责声明。

### 7.9 安全门槛（PROPOSED，v2.1 新增）

以下四项是**扩大自主执行能力之前必须完成的门槛**，不是"备注"：

| # | 门槛 | 阻断什么 |
| --- | --- | --- |
| S1 | 设备凭据与配对加固（A10） | 未授权节点接入、凭据泄露 |
| S2 | 主动任务工具权限收窄（A11） | 模型/注入内容自主外发给第三人 |
| S3 | 文件与执行边界（A12） | 任意读宿主文件、任意 Shell 间接访问、任意写/删 |
| S4 | 不可信内容标记与拦截（A13） | 网页/微信内容驱动外发与执行 |

**门槛与阶段的对应（v2.1.1 修正，消除 v2.1 的矛盾）**：

| 阶段 | 必须满足 | 不包含 |
| --- | --- | --- |
| B 契约与边界收敛 | A-1 可靠性 + A-2 正确性完成 | 不要求 S1/S2/A9 |
| C Task 第一版（仅 `origin='user'`） | B7 完成 + **S3、S4** 通过 | 不要求 S1/S2/A9 |
| D 自主任务（`origin='autonomy'`） | C 完成 + **S1、S2、A5、A9** 通过 | — |

规则：

1. **S3/S4 未通过，不得启动 Task 的 Step 工具执行**——因为 step 会调用工具，文件边界与不可信内容是前置。
2. **S1/S2 未通过，不得开放 `origin='autonomy'`**——自主执行范围扩大前必须完成设备与主动权限加固。
3. 不得因为"S1/S2 与用户主动创建任务无直接关系"就降低要求；但也不得让它们无条件阻塞与自主能力无关的阶段（v2.1 的写法造成了这个矛盾，v2.1.1 已改）。
4. 具体任务与验收标准见《演进路线图 v2.1.1》阶段 A。

---

## 8. 数据、契约与配置

v1.0 第 5 章保留：明确 DTO/schema；API 有输入输出；用户来自服务端验证；关键写入幂等；领域错误映射到 HTTP；数据按用户与归属隔离；schema 变更说明原因；关键任务持久化状态/重试/租约/错误/结果；`asyncio.create_task` 不能成为唯一记录；配置集中 `shared/config`；日志不泄露密钥与正文。

补充（PROPOSED）：

- 跨 feature 公开契约类型必须是稳定 DTO，不得暴露仓储对象或 ORM 行。
- 公开契约变更视同 API 变更，需同步消费者与测试。
- 新增任务表必须说明与现有表的边界（当前 `chat_turn_jobs`／`proactive_chat_jobs`／`outbound_deliveries`／`agent_runs` 等 13 张），避免语义重叠。
- 新增 claim 型表必须包含 `lease_generation`、`recovery_count`、`lease_expires_at`、`attempt_count`、`max_attempts` 五个字段（v2.1.1 增加 `recovery_count`）。
- 租约只存在于 claim 型表；`agent_runs` 等执行事实表不得携带租约字段（§1.4 R1）。
- 长期记忆与渠道摘要必须记录来源渠道；无来源的记录按 fail-closed 不注入（§4.7.1）。

---

## 9. Prompt 六类材料

v1.0 第 4 章整体保留（六类内容模型、资产与机制、管理与选择、约束与验证）。补充：

### 9.1 自主性不得只靠 Prompt（PROPOSED）

"什么时候主动说话""要不要打断用户""该不该做某件事"必须由 Presence／Contact Gate／权限模块的程序逻辑决定。Prompt 可以影响表达方式，不能作为行为准入的唯一依据。只有 Prompt 约束的自主行为必须记为技术债。

### 9.2 提示资产与真实加载链一致（保留）

资产必须与真实加载器、消费者在同一变更接入；不预建空目录或占位文件；迁移同时替换加载位置并删除旧内容源。

---

## 10. 代码规范与可执行检查

### 10.1 现有检查（IMPLEMENTED）

```powershell
python -B scripts/check_architecture.py
python -m pytest Echo-backend/tests -q
python -m ruff check <本次修改的Python文件>
```

Flutter 在 `app/` 下：`flutter analyze`、`flutter test`。

### 10.2 检查缺口与扩展（PROPOSED）

当前脚本只做四类检查（删除的兼容路径、层内禁导前缀、空路由、提示资产消费者），**不检查**：

| 缺口 | 建议规则 |
| --- | --- |
| 跨 feature 非 public import | 禁止 `features.X.<非 public>` |
| Application → 本 feature infrastructure | 层内禁导扩展 |
| Interface → infrastructure 仓储 | 只允许 container／public |
| feature 级依赖环 | SCC 检测 + 白名单 |
| `public` 导出 infra 对象 | 启发式告警 |
| 工具直连他 feature 仓储 | 单独规则 |
| claim 型表缺 `lease_generation` | schema 检查（可选） |

要求：先出白名单，落地后只减不增。

### 10.3 测试与如实报告（保留）

仓储测试用隔离测试库；声纹实验测试须 `ECHO_LAB_DB_TEST=1`；如实列出运行/通过/失败/跳过/未验证；Prompt 评测复用真实选择、渲染、后处理；不以"某句长文存在"替代人格评测；验证正常行为不被误伤。

### 10.4 语言与工具纪律（v1.0 §6 保留）

Python 用业务命名、显式依赖、可测试纯规则；Flutter 用 Dart/Flutter 格式化/分析/测试，不套用 TS 门禁；`pyproject.toml` 的 Black/Ruff 配置不等于 CI 已运行；至少运行架构检查与相关测试。

---

## 11. 存量边界与迁移纪律

### 11.1 v1.0 条款保留

`chat`、`agent`、`proactive_chat` 仍有历史跨内部依赖和依赖环，不得扩大；正文与示例尚未全部外置；部分 API 错误格式未统一；保留用户未提交工作；Windows 删除前核对绝对路径。

### 11.2 事实更正（v2.1 / v2.1.1 / v2.1.2 / v2.1.3 新增/修正）

| 文档表述 | 实际 | 处理 |
| --- | --- | --- |
| v2.0 ADR-029"用 `attempt_count` 作 fencing 代次" | 与重试预算同源，重启恢复消耗重试配额 | **v2.1 否决**，改独立 `lease_generation` |
| v2.0"`task_id:step_no:attempt` 作为幂等键" | attempt 变化会使同一副作用被视为新操作 | **v2.1 修正**，改 `operation_id` |
| v2.0 ADR-030"进程内 `asyncio.Event`" | 多实例不安全 | **v2.1 修正**，DB 为事实源 |
| v2.0 §6.4"Observation 暂不建 feature，先做独立表" | 与 Task Step Observation 混用 | **v2.1 拆分**（§6.4） |
| v2.0 §1.3"L3 内部一律端口注入" | 过严 | **v2.1 修正**（§1.3.2） |
| v2.0 ADR-028 推荐 B 却写"建议 A 的默认值" | 自相矛盾 | **v2.1 修正** |
| **v2.1.1"旧 `attempt_count` 保持原值，从部署后按新语义递增"** | 旧值是领取次数（含崩溃），直接继承会把崩溃记成业务失败，旧任务少掉重试机会 | **v2.1.2 修正**：按状态迁移，旧值存入 `legacy_claim_count`，活跃态 `attempt_count` 归零 |
| **v2.1.1 A1 正文"加列→回填→部署"与回滚段"加列→部署→回填"** | 两处矛盾；且未要求停旧 worker | **v2.1.2 统一**为"停写→备份→加列→收敛→回填→部署→启动"，回滚含数据回滚 |
| **v2.1.1"受限 token / AppContainer / Job Object"并列当沙箱** | Job Object 只做进程组与资源管理，不限制文件/网络访问，不能单独作为文件边界 | **v2.1.2 修正**：AppContainer 为主机制，受限身份配合，Job Object 仅辅助 |
| **v2.1.1 `scope_id=(task_id, step_no)` 作 `operation_id` 基础** | 重规划改变 `step_no` 会生成新身份，重新引入重复副作用 | **v2.1.2 修正**：引入 `logical_step_id` + 执行前查重 |
| **v2.1.2 迁移顺序"先收敛再回填"** | 收敛后无法区分原 running/sending，`recovery_count=1` 无法正确赋值 | **v2.1.3 修正**：先快照 `legacy_status`，再回填，最后收敛 |
| **v2.1.2 幂等判断 `legacy_claim_count=0 AND lease_generation=0`** | 0 是合法历史值，重复执行会误处理，可能重置 `recovery_count` | **v2.1.3 修正**：迁移版本表 + 行级 `counter_migration_version` |
| **v2.1.2 查重按 `intent_digest` 命中即跳过** | 会误伤"用户明确要求再执行一次相同操作" | **v2.1.3 修正**：只按 `operation_id` 决定跳过；`intent_digest` 仅标记疑似重复 |
| **v2.1.2 终态 `attempt_count` 保留旧值** | 同一字段存在"领取次数"与"业务尝试次数"两种语义 | **v2.1.3 修正**：历史行全部置 0 + `attempt_count_known=FALSE` |
| Gateway v1.5"阶段 1 不引入 `outbound_deliveries`" | 表已建并已同事务写入 | 文档过期 |
| Gateway v1.5 §11"`(user_id, client_message_id)` 无唯一约束" | 唯一索引已存在 | 文档过期 |
| `Echo_Inbound_Architecture_Decisions` 10 条 | 标注"待用户确认"，仍属建议 | 不得作为实施依据 |
| 长程任务层设计（用户已决策） | 代码零实现 | APPROVED（ABSENT） |
| `Agent 工具面基线` | 自认长期过期 | 需重写或归档 |

### 11.3 违规白名单（PROPOSED，只减不增）

| # | 违规 | 现状 | 收敛方向 |
| --- | --- | --- | --- |
| 1 | 跨 feature 内部 import | 46 处 | 改 public 契约；必要时端口 |
| 2 | feature 级依赖环 | 1 个 6 节点 SCC | 按 §1.3 分层逐边收敛 |
| 3 | Interface 直连仓储/DB | 7 个 feature | 补 Application 用例 |
| 4 | Application 导 Infrastructure | ≥4 处 | 端口注入 |
| 5 | 工具直连他 feature 仓储 | 1 处 | 端口注入 |
| 6 | `public` 暴露 DB 连接/仓储 | ≥5 个 feature | 收口 |
| 7 | 死代码 | ≥5 个函数 | 确认无调用后删除 |

### 11.4 工作纪律（保留）

阅读本文与 `AGENTS.md`；找到调用方、归属、合同与测试；在消费者接入的同一变更实现；检查分层与新增依赖；运行适用检查；同步文档并如实报告。

---

## 12. 每次开发的顺序

1. 确认状态：IMPLEMENTED 演进、APPROVED 落地，还是 PROPOSED。**未批准的 PROPOSED 不得直接开工。**
2. 阅读本文、根 `AGENTS.md` 和相关入口。
3. 找到调用方、归属、合同与测试。
4. 判断是否新增跨 feature 依赖；如有，写出方向与理由。
5. 在消费者接入的同一变更实现代码、资产、配置，删除失效实现。
6. 检查分层、跨 feature 边界、共享方向、新增依赖环。
7. 运行适用检查，验证实际组装结果。
8. 同步规范与文档，如实报告边界。

---

## 附录 A：状态索引

| 概念 | 状态 | 章节 |
| --- | --- | --- |
| 依赖方向法则 | PROPOSED | §1.3 |
| 执行事实归属（单一租约事实源） | PROPOSED | §1.4 |
| Run/Turn/Task 三级 | Turn IMPLEMENTED；Run PARTIAL；Task APPROVED(ABSENT) | §3.2 |
| 自主任务创建入口 | PROPOSED | §3.5 |
| `lease_generation` | PROPOSED | §3.6.2 |
| `recovery_count` | PROPOSED | §3.6.2 |
| `operation_id`（含 slot 与状态机） | PROPOSED | §3.6.3.1 |
| 取消（DB 事实源） | PROPOSED | §3.9 |
| 统一入站协议 | PROPOSED | §4.2 |
| 投递 `submitted`/`unknown` | PROPOSED | §4.5 |
| 跨渠道上下文四级模型 | P2/P3 APPROVED；机制 PROPOSED | §4.7 |
| **记忆/摘要来源追踪** | **PROPOSED** | **§4.7.1** |
| **来源传递性（血缘继承）** | **PROPOSED** | **§4.7.2** |
| **按状态迁移旧计数器** | **PROPOSED** | **§3.6.2** |
| **`logical_step_id` 跨重规划身份** | **PROPOSED** | **§3.6.3.1** |
| Intent / Contact Gate | PROPOSED | §5 |
| 自主任务优先级 | PROPOSED | §5.6 |
| Task Step Observation | APPROVED(ABSENT) | §6.4 |
| 环境 Observation 管线 | FUTURE | §6.4 |
| 设备凭据加固 | PROPOSED | §6.8 |
| **文件与执行边界（含 OS 级）** | **PROPOSED** | **§7.3** |
| 不可信内容标记 | PROPOSED | §7.8 |
| 安全门槛 S1–S4 | PROPOSED | §7.9 |
| Session | FUTURE | §3.10 |

## 附录 B：明确不做

拆微服务；引 LangGraph/AutoGen；新建 gateway/runtime/task/capability/observation feature；重写 `chat_turn_jobs`；建 RBAC/PolicyEngine；统一 Desktop/VM/ADB 权限语义；立即建全局 Observation 管线；把自主入口做成 proactive 模型工具；用 Prompt 实现准入；为四层凑文件。

## 附录 C：v2.0 → v2.1 变更清单

| # | 变更 | 类型 |
| --- | --- | --- |
| 1 | 状态体系改为严格六态，去掉 UNKNOWN 状态 | 规范 |
| 2 | §0.3 显式列出九条已批准产品设计 | 新增 |
| 3 | §1.3 依赖法则放宽：同层允许经 public 单向依赖，端口只在反转/解环时用 | 修正 |
| 4 | §1.4 执行事实归属表 | 新增 |
| 5 | §3.5 任务创建双入口（用户 vs 自主），明确不给 proactive 注册工具 | 新增 |
| 6 | §3.6 否决 `attempt_count` fencing，改 `lease_generation`；五类 ID 区分；`operation_id` | 修正 |
| 7 | §3.9 取消改为 DB 事实源 + Event 优化 | 修正 |
| 8 | §4.5 投递状态机补 `submitted`/`unknown` 与 APP SSE 语义 | 修正 |
| 9 | §4.7 跨渠道上下文改为四级访问模型，补授权/关闭/敏感过滤/自主消息归属 | 重写 |
| 10 | §5.6 自主任务与用户优先级 | 新增 |
| 11 | §6.4 拆分 Task Step Observation 与环境 Observation | 修正 |
| 12 | §6.8 设备凭据与配对 | 新增 |
| 13 | §7.3 文件访问边界 | 新增 |
| 14 | §7.9 安全门槛 S1–S4 | 新增 |
| 15 | §11.2 新增 v2.0 错误方案的事实更正 | 新增 |
| 16 | 附录 C 本变更清单 | 新增 |

## 附录 D：v2.1 → v2.1.1 定点修订清单

本轮**只改七处**，不重开架构讨论。v2.1 已通过审查的部分保持不变。

| # | 修订 | 位置 | 问题 |
| --- | --- | --- | --- |
| 1 | 阶段门槛与前置依赖重排 | §7.9；路线图阶段 A/B/C/D | v2.1 一边说"S3/S4 才阻断 C"，一边说"阶段 A 全部完成才能进 B/C"，导致 S1/S2/A9 也阻塞 C，自相矛盾 |
| 2 | 单一租约事实源 | §1.4（新增 R1–R6）、§3.3、§3.6.2 | v2.1 让 `agent_runs` 也有租约，与"租约归队列表"冲突，可能出现双 owner |
| 3 | 三字段语义分离 | §3.6.2、§3.6.3 | v2.1 同时写"崩溃不消耗 attempt_count"和"attempt_count 每次 claim 递增"，互斥。改为 `lease_generation`（claim +1）/ `attempt_count`（业务尝试结束 +1）/ `recovery_count`（回收 +1），并给出实现语义与迁移步骤 |
| 4 | `operation_id` 稳定身份 | §3.6.3.1 | v2.1 的两个格式都有缺陷（一个 Step 多工具冲突、run_id 重启后变化）。改为 `(scope_type, scope_id, operation_slot)` 坐标 + 首次持久化 + 五态操作记录 + unknown 禁止盲目重试 + 复用 `agent_tool_calls` |
| 5 | 记忆/摘要来源追踪 | §4.7.1（新增） | v2.1 只写"关闭后 L-A/L-B/L-C 不可用"，但没说长期记忆如何知道来源。不补会被摘要与记忆绕过渠道授权。新增来源字段、严格过滤、fail-closed |
| 6 | 文件边界的 OS 级要求 | §7.3（重写） | v2.1 只要求路径白名单，无法阻止 `exec` 间接访问。改为两套执行边界：VM 明确隔离通道；宿主默认不开放任意 Shell，需沙箱或命令白名单 |
| 7 | T1 与 ADR 映射修正 | ADR v2.1.1 §八；待确认问题 v2.1.1 | v2.1 的 T1 技术基线含 ADR-029/030，但映射表把 030 放 T10、029 未列入；ADR-025 在 T1 与 T8 重复。改为"T1 只批准技术规范主体，不自动批准任何产品行为决策"，并逐条标注归属 |

**未改动的内容**：总体架构方向、模块化单体、四层、Task 双入口设计、自主任务 PROPOSED 状态、fencing 方向、取消方向、不引入框架、不建 RBAC、不拆 feature、Observation 两类拆分、投递状态机。

## 附录 E：v2.1.1 → v2.1.2 定点修订清单

本轮**只改七处**，不重开架构讨论、不扩大审查范围。

| # | 修订 | 位置 | 问题 | 优先级 |
| --- | --- | --- | --- | --- |
| 1 | 按状态迁移旧 `attempt_count` | §3.6.2 | v2.1.1 直接继承旧值，但旧值是"领取次数"（含崩溃），会把崩溃记成业务失败，迁移后旧任务少掉重试机会 | **P0** |
| 2 | 迁移/发布/回滚顺序统一 + 停写排空 | §3.6.2；路线图 A1 | v2.1.1 的 A1 正文写"加列→回填→部署"，回滚段写"加列→部署→回填"，自相矛盾；且未要求停止旧 worker | **P0** |
| 3 | Windows 执行隔离技术定位 | §7.3.3；ADR-038 | v2.1.1 把 Restricted Token / AppContainer / Job Object 并列当沙箱。Job Object 只做进程组与资源管理，不限制文件/网络，不能单独作为文件访问边界 | **P0** |
| 4 | `operation_id` 跨重规划稳定身份 | §3.6.3.1；ADR-033 | v2.1.1 的 `scope_id=(task_id, step_no)` 在重规划改变 step_no 后会产生新身份，重新引入重复副作用；新增 `logical_step_id` 与执行前查重 | P1 |
| 5 | `max_recoveries` 定义 | §3.6.2 | v2.1.1 多处引用但未定义：字段还是常量、默认值、off-by-one 语义 | P1 |
| 6 | 记忆来源传递性 | §4.7.2；ADR-043 | v2.1.1 只记直接来源，派生记忆会把原始渠道"洗白"，关闭渠道仍可经派生记忆访问 | P1 |
| 7 | A4 标题、T1/T3 边界 | 路线图；待确认问题 | 路线图表仍写"A4：Run 状态机与租约"；T1 措辞与 T2/T3/T10 随附存在歧义；T3-A 与硬门槛冲突 | P1 |

**未改动**：阶段门槛划分、单一租约事实源、三字段方向、来源追踪方向、文件边界方向、T1–T10 划分、Task 双入口、fencing 方向、取消方向、投递状态机、Observation 两类拆分。

## 附录 F：v2.1.2 → v2.1.3 定点修订清单（本轮）

本轮**只改六处**，是架构文档最后一次定点修订。

| # | 修订 | 位置 | 问题 | 优先级 |
| --- | --- | --- | --- | --- |
| 1 | 迁移改为"先快照、再回填、后收敛" | §3.6.2；路线图 A1 | v2.1.2 先收敛状态（running→queued、sending→unknown）再回填，此时已无法区分原始状态，`recovery_count=1` 无法正确赋值。修正为快照优先 | **P0** |
| 2 | 幂等改用行级版本 + 迁移版本表 | §3.6.2 | v2.1.2 用 `legacy_claim_count=0 AND lease_generation=0` 判断未迁移，但 0 是合法历史值，重复执行会误处理（甚至把 `recovery_count=1` 重置为 0） | **P0** |
| 3 | `operation_id` 查重收紧 | §3.6.3.1 | v2.1.2 用 `(task_id, tool_name, intent_digest)` 命中 `succeeded` 就跳过，会误伤"用户明确要求再发一次"的正常重复操作。改为只按 `operation_id` 决定，`intent_digest` 仅标记疑似重复 | P1 |
| 4 | Operation 状态写入 Fencing | §3.6.4 | v2.1.2 的 CAS 清单只覆盖 Turn/Delivery/Job/Task，未要求 Operation 写入校验 Task 租约代次，僵尸 worker 可改写新 owner 的操作状态 | P1 |
| 5 | 历史终态 `attempt_count` 统一 | §3.6.2 | v2.1.2 对终态"旧值或 1"，把旧领取次数语义留在新字段，同一字段两种语义。改为全部置 0 + `attempt_count_known=FALSE`，历史领取次数只看 `legacy_claim_count` | P1 |
| 6 | 表/字段数量与命名同步 | §3.6.2；ADR-029 | v2.1.2 写"四张表加三列"，实际是 3 张现有表 + 7 个新字段；`max_recoveries` 名称易误解 | P1 |

**未改动**：架构方向、模块化单体、Task 双入口、单一租约事实源、阶段门槛、来源传递性、AppContainer 定位、T1–T10 划分、投递状态机。

---

**本文状态：待用户批准。这是架构文档最终版候选；批准后冻结文档，进入 A4 → A1 工程实施。批准前 v1.0 继续生效；v2.0–v2.1.2 作为历史审阅稿保留。**
