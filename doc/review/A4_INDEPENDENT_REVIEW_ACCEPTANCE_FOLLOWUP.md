# Echo A4 补充验收

## 结论

**FAIL。上一轮两个具体缺口已修复，Chat 提醒的领取校验仍有一个验收阻塞。** 基线为 `feat/gateway-v1-conversation-channel`，HEAD `ccec691`，检查当前工作树与 DeepSeek 报告 §14。没有修改业务代码或数据库。

## 两项复验结果

- **Proactive 旧领取迟到交付已修复。** `Echo-backend/features/proactive_chat/infrastructure/postgres_repository.py:991–1014` 在同一事务先锁 job，并校验状态和领取次数。旧领取返回空列表。最终更新影响 0 行会抛异常并进入事务回滚（`postgres_repository.py:1126–1136`；事务实现 `Echo-backend/db/postgres_connection.py:26–33`）。以替身提供当前领取 attempt 2、传入旧 attempt 1，真实仓储方法执行该读取后返回空，未调用消息写入、未走通知 SQL。未连接数据库或微信。
- **Chat 提醒 ID 混用已修复。** `Echo-backend/features/chat/application/generate_reply.py:387–393` 将队列 Run ID 原样交给完成流程。仓库的关联字段单测通过。但它只调用一次 `prepare`，而数据库里的完成测试是手工构造提醒式回复，没有走真实提醒创建入口（`Echo-backend/tests/test_chat_feature.py:357–386` 和 `Echo-backend/tests/test_agent_run_repository.py:412–429`）。

## 剩余阻塞 P1：旧领取仍能创建提醒

`Echo-backend/features/chat/application/process_turns.py:79–84` 将 `owner_check` 传入，显式提醒分支在 `Echo-backend/features/chat/application/generate_reply.py:365–393` 直接调用 `create_schedule` 并返回，未调用归属检查。后续拒绝旧领取完成 Turn 无法撤销已经通过独立事务创建的提醒（`Echo-backend/features/proactive_chat/infrastructure/postgres_repository.py:349–376`）。

用真实提醒解析和 `prepare`，依次传入同一对话的旧领取 R001（探针会返回 `owner_reassigned`）、新领取 R002（有效）。观察到归属探针调用 **0 次**、日程仓储替身创建调用 **2 次**，两次确认分别保留各自 Run ID。使用的是仓储替身，未实际创建两条数据库提醒。真实创建方法每次分配新日程 ID，因此当前代码没有在此分支看到按同一 Turn 去重的入口。

最小验收是旧领取在创建提醒前被拒且零创建，新领取只创建一次并完成回合；若要覆盖创建已提交、Turn 完成前崩溃的重领重试，以稳定 Turn 身份复用已创建提醒，或在同一事务中收束。已有正常提醒的回复和使用场景保持原样。

## 测试与建议

定点用例 **1 通过、2 跳过**。跳过的是真实 PostgreSQL 合法完成与旧 Proactive 迟到交付测试。报告记载的 **35 项隔离库集成通过**属于开发方证据，本轮未独立重跑数据库测试。

**暂不进入 A1。** 下一轮只聚焦提醒早返回的领取校验和重领去重；已复核通过的 Proactive 迟到交付修复无需重做。

