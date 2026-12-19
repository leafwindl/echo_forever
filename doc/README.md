# 文档索引

> 2026-12-14 清理：只保留当前 Echo 后端开发（v2.1.3 架构体系 + A4/A1/A2/A3 实施）文档。旧版本 v2.x（v2.0/v2.1/v2.1.1/v2.1.2 及无版本）、v1.0 业务基线、Gateway 阶段 1 报告、旧入站设计、人设/旧客户端等历史文档已移出仓库并归档到工作区外（`F:\project_work\AI_Chat_doc_archive_2026-12-14\`），不再作为开发依据；git 历史仍可追溯。

## 当前架构规范（v2.1.3）

- [`Echo 后端架构与代码规范 v2.1.3.md`](Echo%20后端架构与代码规范%20v2.1.3.md)：唯一开发约束；根 [AGENTS.md](../AGENTS.md) 指向此文件。
- [`Echo 后端架构决策记录 ADR v2.1.3.md`](Echo%20后端架构决策记录%20ADR%20v2.1.3.md)
- [`Echo 后端架构演进路线图 v2.1.3.md`](Echo%20后端架构演进路线图%20v2.1.3.md)
- [`Echo 后端架构审查报告 v2.1.3.md`](Echo%20后端架构审查报告%20v2.1.3.md)
- [`待用户确认问题 v2.1.3.md`](待用户确认问题%20v2.1.3.md)

## 开发与审查流程

- [`overview/Echo_Project_Development_and_Review_Workflow_v2.0.md`](overview/Echo_Project_Development_and_Review_Workflow_v2.0.md)：螺旋式开发、审查与 Git 流程。

## A4（已独立验收）

- [`Echo A4 技术实施方案与测试清单.md`](Echo%20A4%20技术实施方案与测试清单.md)
- [`A4_IMPLEMENTATION_REPORT.md`](A4_IMPLEMENTATION_REPORT.md)
- [`A4_BINDING_REDESIGN.md`](A4_BINDING_REDESIGN.md)
- `review/` 下保留 A4 独立审查、复审、验收与交接记录：
  - [`review/A4_INDEPENDENT_REVIEW.md`](review/A4_INDEPENDENT_REVIEW.md)
  - [`review/A4_INDEPENDENT_REVIEW_FOLLOWUP.md`](review/A4_INDEPENDENT_REVIEW_FOLLOWUP.md)
  - [`review/A4_INDEPENDENT_REVIEW_RETEST_02.md`](review/A4_INDEPENDENT_REVIEW_RETEST_02.md)
  - [`review/A4_INDEPENDENT_REVIEW_RETEST_03.md`](review/A4_INDEPENDENT_REVIEW_RETEST_03.md)
  - [`review/A4_INDEPENDENT_REVIEW_ACCEPTANCE.md`](review/A4_INDEPENDENT_REVIEW_ACCEPTANCE.md)
  - [`review/A4_INDEPENDENT_REVIEW_ACCEPTANCE_FOLLOWUP.md`](review/A4_INDEPENDENT_REVIEW_ACCEPTANCE_FOLLOWUP.md)
  - [`review/A4_BINDING_REDESIGN_CONTEXT.md`](review/A4_BINDING_REDESIGN_CONTEXT.md)
  - [`review/A4_TO_A1_HANDOFF.md`](review/A4_TO_A1_HANDOFF.md)

## A1（已验收，提交 `28c2dd4` 已 Push）

- [`A1_技术实施方案与测试清单.md`](A1_技术实施方案与测试清单.md)
- [`A1_IMPLEMENTATION_REPORT.md`](A1_IMPLEMENTATION_REPORT.md)
- [`A1_MIGRATION_REHEARSAL.md`](A1_MIGRATION_REHEARSAL.md)

## A2 + A3（已通过 Codex 审查并由 DeepSeek Push，v5 提交 `c57c0f5`）

- [`A2_A3_IMPLEMENTATION_REPORT.md`](A2_A3_IMPLEMENTATION_REPORT.md)：七态投递状态机与 `submitted` CHECK 扩展、sending 超时回收与 unknown 分流、unknown 可观测、生成/投递/回收独立调度与共享线程池并发上限、reaper 专属线程池与 awaitable 归属检查、归属校验挂起窗口修复（Run 重读 + Turn 行同锁写入边界）、提醒写入的行锁后租约复核与共享线程池隔离（v5 等锁真实 PostgreSQL 用例）、测试与 Follow-up、Codex BLOCK 修订记录（v2/v3/v4/v5）。

## A-2 正确性（A5 / A7 / A8，实施完成，待 Codex 批次独立审查，未 Push）

- [`A_PHASE_2_CORRECTNESS_REPORT.md`](A_PHASE_2_CORRECTNESS_REPORT.md)：A5 用户偏好全路径统一判定（`0cfb11a`）、A8 渠道能力声明/结构化 System 块/历史标签与输出清理（`300d8b5`）、A7 微信入站图片校验/附件落库/历史摘要与回查（`d1762bf`）；原始验收对照、集成组合 `104 passed, 3 skipped`、全量 `927 passed, 4 failed（当前 Windows AppContainer 环境限制）/ 153 skipped`、架构检查通过、真实模型采样与客户端真机验收未覆盖项、阶段 B 准入评估。

## A6 + A12 + A13（A6 v3 待 Codex 定点复验；A12 方案待定点复验；A13 设计 PASS、实施 BLOCKED；ADR-038/ADR-031 待用户确认）

- [`A6_A12_A13_ARCHITECTURE_REVIEW.md`](A6_A12_A13_ARCHITECTURE_REVIEW.md)：三项现状审查、调用链、问题、已有能力、预计改动、测试与拆分方案。
- [`A6_IMPLEMENTATION_REPORT.md`](A6_IMPLEMENTATION_REPORT.md)：A6 实现报告 v3（`get_history` 双分支在 LIMIT 前排除 `visibility='internal'`；摘要候选/旧摘要来源排除 internal；v3 回复上下文读取旧摘要时按来源清洗、不写库不改游标；内部事实通道排除 `bili_worker` 等外部来源生产者；15 例测试；无 DB 迁移；v3 定向 36 passed、相关回归 182 passed、全量 923 passed / 43 skipped / 0 failed；等待 Codex 定点复验）。
- [`A12_SECURITY_DESIGN.md`](A12_SECURITY_DESIGN.md)：A12/S3 文件与执行边界技术方案 v3（11 个安全场景现状/验证矩阵、Windows AppContainer 可行性实测、宿主执行入口全量分类与隔离绑定、脚本新建/覆盖删除权限区分、v3 微信桥/贴纸归类为 Echo VM 具体操作并以 `DesktopOperation` 静态映射替代按 `action` 分派、节点能力声明与部署核验；仅方案与实测，未实施代码，设计待定点复验，待用户确认 ADR-038）。
- [`A13_UNTRUSTED_CONTENT_DESIGN.md`](A13_UNTRUSTED_CONTENT_DESIGN.md)：A13/S4 不可信内容全链路现状、v2 信任标记与来源贯穿（默认 untrusted）、上下文装配/历史/摘要来源传递、统一 `EffectPolicy` 应用层副作用门禁、一次性授权绑定完整具体副作用、提示注入回归测试设计、ADR-031 修订建议（设计经 Codex 复验 PASS；仅方案，实施审查 BLOCKED，未实施代码，待用户确认 ADR-031）。

## 实施记录

- [`Echo 工程实施记录.md`](Echo%20工程实施记录.md)：已批准决策、阶段进度与实施偏差。

## 后续阶段参考

- [`长程任务层设计.md`](长程任务层设计.md)：Task 层设计依据，v2.1.3 规范引用；A1 未实施 Task 层。
