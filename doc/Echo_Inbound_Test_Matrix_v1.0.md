# Echo Inbound Test Matrix v1.0

日期：2026-12-12
性质：测试场景矩阵。**严格区分「本轮实际执行」与「代码分析推断」**。
本轮为只读审计，未连接生产库、未执行测试、未运行探针。

标注说明：
- **PASS**：有实际执行证据（注明是历史执行还是本轮执行）；
- **FAIL**：实际执行且不符合预期；
- **CODE_VERIFIED**：未执行，但代码路径可推导出结论；
- **NOT TESTED**：未执行且无充分代码依据；
- **NOT APPLICABLE**：场景在当前架构下不存在。

---

## 一、场景矩阵

| 编号 | 场景 | 结果 | 依据 |
| --- | --- | --- | --- |
| T1 | 连续发送三条文本 | **PASS（历史执行）** | 2026-12-11 生产验证：`distinct_turns=1`，`message_count=3`，用户消息 3 条 → 回复 3 段，全部 `in_reply_to` 指向最后一条。记录见 `doc/入站消息队列统一.md`。**本轮未复跑** |
| T2 | 两条文本间隔较长 | **CODE_VERIFIED** | 间隔 > 2.5 秒时，第一批 `collect_until` 已过，追加谓词不成立，必然新建 turn。`async_postgres_repository.py:731-746`。本轮未执行 |
| T3 | Text + Image + Text | **FAIL（设计层面）** | 图片走同步链路，文本走队列，无法进同一批次。`desktop/interface/router.py:217`。这不是「测试失败」，是能力缺失 |
| T4 | 多张图片连续发送 | **NOT TESTED** | 仅当 bridge 在同一事件 `images[]` 给多张时，`_turn_input_message` 会循环塞入多条 `image_url`（`context_builder.py:198-207`）。bridge 是否这样推送 UNKNOWN |
| T5 | Text + Audio | **CODE_VERIFIED（不能合并）** | 音频无入站类型（`accept_message.py:46-63` 只允许 text/sticker）；设备语音走独立同步链路。不存在「ASR 影响窗口」的场景 |
| T6 | Worker 处理期间继续发消息 | **CODE_VERIFIED** | 处理中的 turn 是 `running`，追加谓词不成立 → 新消息进新 turn；当前批次 `load_batch` 已冻结。`async_postgres_repository.py:731-746,232-247` |
| T7 | 窗口关闭瞬间新消息到达 | **CODE_VERIFIED** | 无「关闭」写入，只有时间谓词；竞争由 collecting 行锁裁决。新消息不会进已关窗口，最坏两条回复。`async_postgres_repository.py:731-747` |
| T8 | Worker 执行期间进程崩溃 | **NOT TESTED** | 代码推导：租约 180 秒后回收，`attempt_count < 2` 则 `queued` 重跑，否则 `failed` 且**无 SSE 通知**。`async_postgres_repository.py:174-191`。未做真实崩溃注入 |
| T9 | 两个渠道同时收到消息 | **PASS（历史执行）** | 2026-12-11 验证：微信 1 条 + APP 1 条 → 2 个 turn（`wechat` / `app_chat`），回复各回各渠道。**本轮未复跑** |
| T10 | 用户发消息时 Echo 正在自主任务 | **CODE_VERIFIED（不能打断）** | 消息排队；无取消 API；`reschedule_turn` 退避失效形成热循环。`process_turns.py:50-52`、`async_postgres_repository.py:687-700` |
| T11 | Echo 连续观察屏幕 | **NOT APPLICABLE（无连续采集）** | 设备链路是单飞 request/response，无帧流；截图工具不写 `chat_messages`。`node_hub.py:126-171`、`desktop_tools.py:224-265` |
| T12 | 用户连续发送大量消息 | **CODE_VERIFIED** | 队列积压达 20 条后返回 429（APP）；微信入队失败返回 503。`accept_message.py:92-104`、`router.py:160-165`。未做压测 |

---

## 二、统计

| 结果 | 数量 | 场景 |
| --- | --- | --- |
| PASS（历史执行） | 2 | T1、T9 |
| FAIL | 1 | T3（能力缺失，非缺陷） |
| CODE_VERIFIED | 5 | T2、T5、T6、T7、T10、T12 |
| NOT TESTED | 3 | T4、T8 |
| NOT APPLICABLE | 1 | T11 |

**本轮实际执行 0 项**。PASS 的两项来自此前的生产验证，本轮只读审计未复跑。

---

## 三、发现的测试缺口

| 缺口 | 说明 |
| --- | --- |
| `_turn_input_message` 的 images 分支无单测 | `tests/test_context_builder.py` 只测纯文本路径 |
| `outbound_deliveries` 无集成测试 | 只有 fake repository 的状态流转测试 |
| `sending` 状态无回收测试 | 因为回收代码本身不存在 |
| 窗口边界竞态无测试 | T7 只能靠代码推导 |
| 崩溃恢复无测试 | T8 未做崩溃注入 |
| 媒体入模无端到端测试 | 图片是否真的被模型理解，无验证 |

---

## 四、建议补充的测试

| 优先级 | 测试 | 目的 |
| --- | --- | --- |
| P0 | 微信图片写附件 + 历史回传 | 验证「感知但失忆」缺陷已修 |
| P1 | `outbound_deliveries.sending` 回收 | 验证进程中断后能恢复 |
| P1 | 渠道标签模仿防护 | 验证 `[微信端]` 不再导致整轮失败 |
| P2 | 窗口边界竞态（并发探针） | 验证 T7 的代码推导 |
| P2 | 崩溃恢复（kill -9 注入） | 验证 T8 |
| P3 | 多进程部署 | 验证内存 guard 失效的影响 |
