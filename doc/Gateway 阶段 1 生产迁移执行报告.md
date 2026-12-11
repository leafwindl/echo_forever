# Gateway 阶段 1 · 生产迁移执行报告

执行时间：2026-12-11 20:35–20:55（北京时间）
目标版本：`82aee89`，基线 `4a3b357`
执行人：DeepSeek（按 Runbook `7b7a528`）
结果：**迁移成功，公网已恢复**

## 1. 实际执行与耗时

| 步骤 | 动作 | 耗时 | 结果 |
| --- | --- | --- | --- |
| 1 | 备份 Nginx 配置并替换为 `return 503` | < 1s | 外部 503 |
| 2 | 停 `echo-backend` | 3s | `exited` |
| 3 | `pg_stat_activity` 与两次计数 | 12s | 连接 0，计数 96/96 |
| 4 | 停写后备份（含 DROP 首行） | ~2s | 1,137,958 字节，`exit=0` |
| 5 | 隔离容器验证恢复 | ~10s | 96\|22\|14\|35\|1 完全一致 |
| 6 | 门禁复核 | < 1s | 未完成通知 0、活跃回合 0、无版本表 |
| 7 | 执行迁移脚本 | < 1s | `gateway-v1` |
| 8 | 打 tag + `compose up -d --no-build` | ~8s | 镜像 `e4431050d564` |
| 9 | `/health/ready` | 12s | `ready` |
| 10 | 恢复 Nginx | < 1s | 外部 200 |

停写总时长约 **50 秒**（不含 SSH 网络抖动）。

## 2. 迁移结果核验

| 项 | 结果 |
| --- | --- |
| `schema_migrations` | `gateway-v1` |
| 运行镜像 | `sha256:e4431050d564`（新） |
| `chat_messages` 列 | `conversation_channel` / `producer` |
| `chat_messages` 行数 | 0（按计划清理） |
| `user_memories` | 22（内容保留） |
| `daily_letters` | 14（正文保留，来源引用清空） |
| `proactive_goals` | 35（未动） |
| `users` | 1 |
| 后端错误日志 | 0 条 ERROR/Traceback |
| 公网 | 200 |

## 3. 过程中遇到的问题

| 问题 | 处理 |
| --- | --- |
| 验证备份时 SSH 连接超时约 1 分钟 | 重试后恢复；期间后端保持停止、Nginx 保持 503，未暴露流量 |
| 回归脚本 401 | `TokenService` 需传 `key_id=settings.auth_jwt_key_id`，默认 `echo-v1` 与生产 `echo-fresh-...` 不匹配；修正后历史接口 200 |
| 发消息 403 | `{"detail":"App 聊天已关闭..."}`，属**既有配置** `APP_CHAT_ENABLED=false`，生产本来就只走微信，不是迁移引入 |
| `desktop_nodes` 查询报列不存在 | 实际列名是 `node_id/status/last_seen_at`，非 `hostname`，已修正 |

## 4. 未完成的验收项

| 项 | 状态 | 原因 |
| --- | --- | --- |
| 微信收发验收 | **未验证** | 两个 `desktop_nodes` 均为 `offline`，最后在线 2026-12-06/07，属既有 agent 离线问题，与本次迁移无关 |
| APP 发消息 | 不适用 | 生产 `APP_CHAT_ENABLED=false` |
| 历史读取 | 已验证 | HTTP 200 |
| 回复关联与渠道标签 | 隔离环境已验证 | 生产需真实对话产生数据后再看 |

## 5. 回滚可用性

- 备份：`~/gateway_backup/pre_migration_20261212.sql`（可单事务恢复，已隔离验证）
- 旧镜像：`echo-backend:pre-migration` = `0dc3f680a54f`
- 代码：`git checkout -f 4a3b357`
- 回滚步骤：Runbook 3.2（停后端 → `docker cp` 备份进容器 → `psql -1 -f` → 切旧镜像 → 启动）

## 6. 环境清理

- 隔离验证容器已删除；
- 容器内回归脚本、`/tmp/migrate.sql` 已删除；
- 服务器 `/tmp/echo_pre.dump`、`/tmp/gw_regression*.py` 已删除；
- 演练公钥仍在（后续验收需要），验收完成后移除。

## 7. 后续

1. **重启电脑端 `EchoComputerAgent`**，恢复微信 bridge；
2. 发一条微信消息，确认 Echo 正常回复；
3. 回查该消息的 `conversation_channel` 与 `producer` 是否为 `wechat` / `inbound`；
4. 验收通过后移除演练公钥，标记阶段 1 完成。
