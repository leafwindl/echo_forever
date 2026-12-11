# Gateway 阶段 1 · 验收记录

日期：2026-12-11
状态：**阶段 1 完成**

## 1. 生产迁移结果

| 项 | 值 |
| --- | --- |
| 迁移时间 | 2026-12-11 20:35（北京时间） |
| 目标版本 | `82aee89` |
| `schema_migrations` | `gateway-v1` |
| 运行镜像 | `sha256:e4431050d564` |
| `chat_messages` 列 | `conversation_channel` / `producer` |
| 停写时长 | 约 50 秒 |
| 公网 | 200 |

## 2. 微信链路验收

验收消息（2026-12-11 21:01）：

| id | role | conversation_channel | producer | in_reply_to |
| ---: | --- | --- | --- | ---: |
| 100 | user | `wechat` | `inbound` | — |
| 101 | assistant | `wechat` | `agent` | 100 |

三条验收标准全部通过：

1. 用户消息 `conversation_channel=wechat`、`producer=inbound`；
2. 助手回复 `producer=agent`；
3. 回复通过 `in_reply_to_message_id` 关联到触发它的用户消息。

后端日志对应记录：

```
POST /desktop/wechat/events 202
Chat reply prepared duration_ms=3405.6
wechat delivery sent items=2
wechat reply delivered local_id=0 items=2
```

## 3. 验收过程中修复的既有问题

两个都与本次迁移无关，是 12-06/12-07 起就存在的故障。

### 3.1 桌面 agent 假死

- 现象：`desktop_nodes` 两个节点全部 `offline`，最后心跳 12-06/12-07。
- 根因：agent 的 PowerShell 进程（pid 11944）从 12-07 18:25 起卡死；`agent_guard` 只检查进程存在，日志持续打印 `agent healthy: pid=... conns=`（连接数为空）却判定健康。
- 处置：终止卡死进程并重启计划任务 `EchoComputerAgent`，节点恢复 `online`。

### 3.2 微信桥接读不到消息列表

- 现象：`wechat_bridge` 进程健康（`/health` 返回 ok），但持续记录 `uia: message list not found after wake`。
- 根因：bridge 的文本读取路径不会主动打开聊天窗口（`open_chat` 只在处理图片时调用）。微信当时未停留在「叶子」的聊天页，`_message_list()` 返回空，于是每条消息都被丢弃。
- 处置：
  1. 重启 `EchoWechatBridge`；
  2. 通过 UIA 调用 `open_chat("叶子")` 打开聊天，消息列表恢复（9 行）；
  3. 此后 bridge 正常 `push ok status=202`。

## 4. 遗留问题（不影响本次验收）

| 项 | 说明 |
| --- | --- |
| WAL 合并警告 | bridge 日志 `WAL 合并失败（微信持续写入），改用仅主库快照（可能缺少最近消息）`；高频写入时可能漏掉最新一条，需要给 bridge 加重试或快照重试 |
| 向量检索 401 | 后端日志 `embedding API status=401`，SiliconFlow key 失效，已降级到 `memory_mode=fallback_importance`；属既有配置问题 |
| agent_guard 误判 | guard 仍以「进程存在」为健康标准，不能发现连接已断，建议改为检查 WebSocket/心跳 |
| bridge 不自动开聊天 | 建议启动时或消息列表为空时自动 `open_chat(WATCHED_CHAT)` |

## 5. 收尾

- 演练公钥已从服务器移除并验证失效；
- 虚拟机临时探测脚本已清理；
- 服务器 `/tmp` 演练文件已删除；
- 生产回滚材料保留：`~/gateway_backup/pre_migration_20261212.sql`、镜像 `echo-backend:pre-migration`、代码 `4a3b357`。
