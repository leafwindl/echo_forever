# Echo A4 轻量验收

## 1. 总体结论

**FAIL。** Chat 的旧领取覆盖问题与空库初始化顺序已修正。Proactive 迟到交付仍会越过领取校验，Chat 显式提醒则因 ID 混用导致正常完成被拒绝。基线为 `feat/gateway-v1-conversation-channel`，HEAD `ccec691`，审查当前工作树和专项测试。

## 2. 四项结果

| 项目 | 证据 |
| --- | --- |
| 绑定 | Chat 完成加锁校验 running、attempt 和当前 Run ID，最终 UPDATE 重复检查领取身份。旧 Worker 不能按上一轮路径覆盖新绑定。正确领取的显式提醒使用 schedule ID 返回，触发新增校验拒绝。见 `Echo-backend/features/chat/infrastructure/async_postgres_repository.py:377–403,499–520`。 |
| 启动 | 原 Run ID 查回与重试、归属拒绝、探针异常及 Run 状态读取失败都已有定点单测通过。普通 Proactive 传入领取信息并在 planner 之前增加检查。见 `Echo-backend/features/agent/application/agent_runtime.py:106–149,183–230` 与 `Echo-backend/features/proactive_chat/application/worker.py:62–77,163–178`。 |
| 运行期取消 | 工具边界和模型超时重试的定点单测通过。接管后旧 Worker 仍可能在 Proactive 的数据库交付路径落地，详见问题清单。真实挂起工具与进程级接管本次未验证。 |
| Chat / Proactive | 两者领取原子写入 Run ID，Proactive 保留领取计数和调度语义。生成的空库 SQL 已确认先 CREATE 后 ALTER。Proactive 迟到交付的问题仍阻塞验收。 |

## 3. 问题清单

| 优先级 | 发现与证据 |
| --- | --- |
| P0 | **Proactive 旧 Worker 在领取条件失败后仍交付。** `Echo-backend/features/proactive_chat/infrastructure/postgres_repository.py:972–1114` 先写消息与 notification outbox，末尾的领取条件 UPDATE 未检查 rowcount。调用真实仓储方法，将数据库边界替换为“最终 UPDATE 影响 0 行”，观测到消息、通知、偏好更新和事务提交路径，仍返回一条消息。上层会将非空结果用于微信发送（`Echo-backend/features/proactive_chat/application/worker.py:238–258`）；本次未调用微信。应在同一事务里锁定并确认领取，再执行消息和 outbox 写入；领取失效时返回空且零写入。这个问题在事务边界可修。 |
| P1 | **合法的 Chat 显式相对提醒创建后却不能完成 Turn。** `Echo-backend/features/chat/application/generate_reply.py:365–390` 返回 `run_id=schedule.schedule_id`，`Echo-backend/features/chat/infrastructure/async_postgres_repository.py:388–403` 要求 `reply.run_id` 等于队列预绑的 Run ID。用解析和日程替身走真实 `prepare → complete_turn`，正确领取（R001）下返回 S001 后完成被拒。日程业务 ID 应独立于领取 Run ID 表达，同时保留领取校验。 |

## 4. 尚未验证

定点测试 **7 通过、5 跳过**。真实 PostgreSQL 的双连接领取、旧 Worker 迟到完成、Proactive 恢复、挂起工具时取消和子进程崩溃重启未独立执行。开发方补做的数据库与进程验证有文档记录；本次两个反例使用数据库替身，未写库或触发外部投递。A1 仍负责完整队列 fencing，外部副作用还需要调用端协议支持。

## 5. 最终建议

**A4 不可验收，暂不进入 A1。** 补两条端到端断言即可聚焦收口：重新领取后旧 Proactive 在消息、通知和用户可见交付上均为零写入；显式提醒在正确的领取下只创建一次并正常完成 Turn。

