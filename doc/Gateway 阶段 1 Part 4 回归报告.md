# Gateway 阶段 1 · Part 4 回归报告

日期：2026-12-11。
分支：`feat/gateway-v1-conversation-channel`。
范围：消息数据模型规范化（`conversation_channel` / `producer`）、跨渠道来源感知、摘要来源校验、按 ID 回查。
不含：数据库迁移、历史数据清理、投递记录、Dispatcher、向量检索。

## 1. 交付提交

| 提交 | 内容 |
| --- | --- |
| `6967ea0` | v1.5 设计文档、迁移与清理脚本（未执行） |
| `015e916` | Part 1：Schema 与写入链路 |
| `b048f76` | Part 2：读取链路与 API DTO |
| `8ea61cd` | Part 2 修复：队列批次查询、实时字段统一、渠道过滤、设备标签 |
| `d245950` | Part 3：摘要来源校验、`get_message_by_id` |
| `41e8099` | Part 3 修复：严格条目解析、稳定 ID 契约、归属校验、图片回查 |
| `4cc1bdb` | Part 3 修复：图片限定回查路径、摘要候选一致、贴纸归属 |

## 2. 后端验证

| 项 | 结果 |
| --- | --- |
| 全量测试 | **718 passed / 8 skipped** |
| 架构检查 | passed |
| ruff（本轮改动文件） | passed |

8 项 skip 全部来自 `test_speaker_lab.py`，原因统一为 `isolated lab DB only`，与本次改造无关。

## 3. 跨渠道集成测试（本轮新增）

新增 `tests/test_cross_channel_history.py`，把「SQL 查询 → 行映射 → 历史渲染」串起来验证：

1. 微信消息渲染为 `[微信端]`，APP 为 `[主客户端]`；
2. B 站自主消息渲染为 `[B站自主]`，**不会被归入主客户端或微信端**；
3. 默认查询不附加渠道过滤，自主消息仍可见；
4. 指定渠道时过滤条件下推到 SQL，参数正确；
5. 渠道过滤与游标条件可组合；
6. 摘要中的来源 ID 为 `msg_` 稳定格式，可直接作为回查入参；
7. 回查 SQL 同时限定 `user_id` 与 `message_id`。

## 4. 客户端验证

| 项 | 结果 |
| --- | --- |
| `flutter analyze` | **No issues found**（96s） |
| `flutter build apk --debug` | **构建成功**（`app-debug.apk`，130s） |
| 鸿蒙 HAP 构建 | **未执行**：环境中没有 `hvigorw`，也没有 DevEco Studio 安装（`C:\Program Files\Huawei` 不存在） |

Flutter 与鸿蒙的聊天代码均未使用旧的 `channel` 字段，API DTO 改名不影响客户端解析。

## 5. 已知问题与未验证项

| 项 | 状态 |
| --- | --- |
| 真实 PostgreSQL 端到端 | 未在本环境执行，依赖审查侧隔离库复验 |
| 微信入站与 B 站投递的端到端 | 未验证 |
| APP SSE 真机接收 | 未验证（仅服务端序列化） |
| 鸿蒙构建 | 未执行（工具链缺失） |
| COS 附件文件清理 | 未实现，删除数据库记录不删对象 |
| `notification_outbox` 与消息清理顺序 | 脚本已做前置检查，未执行 |

## 6. 回滚方案

| 场景 | 做法 |
| --- | --- |
| 代码回退 | 切回 `4a3b357`（迁移前基线），恢复 `channel`/`source` 字段语义 |
| 已执行迁移 | 用 `pg_dump` 备份恢复数据库，并回退代码到同一版本 |
| 已清理历史 | 无法恢复测试消息，只能从备份恢复 |
| 只回退部分 | 不可行：Schema 与代码严格耦合，必须同版本 |

**关键约束**：新代码不能直接部署到未迁移的数据库，会因列名不存在而失败。

## 7. 下一步（Part 5，待单独批准）

1. 审查 `scripts/sql/gateway_v1_cleanup.sql` 与 `gateway_v1_migrate.sql`；
2. 选定停写窗口（需覆盖 APP 同步、APP 队列、微信、设备语音、proactive、B 站扫描、presence 七个入口）；
3. 执行顺序：备份 → 停写 → 清理 → 改名 → 加约束 → 部署 → 回归；
4. 回归重点：跨渠道历史、摘要来源、按 ID 回查、APP 队列、微信收发。
