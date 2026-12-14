# Echo A4 第二轮复核补充

**结论：A4 仍不能验收，暂不进入 A1。** 本次基于修订后的实际调用链核对 F01/F02。DeepSeek 报告中的 769 项通过属于开发方测试记录，本次没有独立重跑。完整初审见 A4_INDEPENDENT_REVIEW.md。

## F01/F02 的共同根因

仓库内对 `chat_turn_jobs.agent_run_id` 的业务写入发生在 Turn 完成时（`Echo-backend/features/chat/infrastructure/async_postgres_repository.py:427–430`）。Run 已创建、正在执行但 Turn 尚未完成时，这个字段仍可能为空。

| 问题 | 当前代码证据 | 必须通过的复验 |
| --- | --- | --- |
| F01 恢复 | 分页与 60 秒复查已经加入。`Echo-backend/main.py:205–211` 只在关联 ID 非空且不匹配时判定归属失效。旧 Run 遇到同一 Turn 被重领、新 Run 尚未完成的情况，仍可能被当成有效。 | 模拟旧执行崩溃，等待既有队列重领同一个 Turn，同时让新 Run 保持执行。验证旧 Run 收敛、新 Run 保留，并检查真实数据库行。 |
| F02 取消 | `Echo-backend/features/chat/infrastructure/postgres_repositories.py:593–600` 从取消的 Turn 返回非空关联 ID，再由 `features/chat/public.py:55–60` 调用 `cancel_runs`。现有 `tests/test_agent_feature.py:2000–2003` 预先提供 Run ID，只验证转发。 | 暂停第一个工具，走真实清空上下文入口，验证正在运行的 Run 落库为 cancelled 并带原因。第一个工具的实际结果仍可记账，第二个工具不会启动。另测 Turn 在绑定前已取消及绑定和取消并发。 |

建议在第一次模型或工具调用前，建立 Run 与本次队列领取的可验证关联，并处理绑定期间所属 Turn 已取消或已换执行者的情况。租约继续归队列表。完整队列 fencing 仍属 A1。

## 待确认及独立验收

- **F07** 先提交 45 秒默认预算下受影响的工具与入口清单。优先评估现有路由对超预算工具的准入限制。任何改变用户可见能力或默认等待上限的调整先由用户确认。120 秒仍不涵盖 180 秒和 340 秒的工具。
- **F11** 建议仅将确定耗尽 Run 总预算的情况映射为 `TIMED_OUT`，`BLOCKED` 留给明确阻止整个 Run 的门禁。实施前确认语义及 letters、proactive 的消费者行为。
- **F10** 独立 PostgreSQL 验收需要经授权的可写临时实例。应执行原始 psql 脚本、旧库迁移、重复执行和失败回滚，以及真实进程退出后重启。旧版 PostgreSQL 结果与生产历史状态均未在本轮独立验证。

