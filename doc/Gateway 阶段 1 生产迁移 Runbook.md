# Gateway 阶段 1 · 生产迁移 Runbook

窗口：**2026-12-12（周六）02:00–02:30 北京时间**（30 分钟）
目标版本：`82aee89`（SQL 与代码；`4ed5996` 仅新增演练报告，不部署）
基线版本：`4a3b357`
路径：`/opt/echo/app`
数据库：容器 `echo-postgres`，库 `echo`，用户 `echo`

## 0. 窗口前（12-11 白天，不影响线上）

| # | 动作 | 目的 |
| --- | --- | --- |
| 1 | `cd /opt/echo/app && git fetch && git checkout -f 82aee89`（可先只 fetch） | 确认目标代码可获取 |
| 2 | `docker compose build echo-backend` | **提前构建**，避免窗口内构建超时 |
| 3 | `docker tag <当前后端镜像> echo-backend:pre-migration` | 回滚备份 |
| 4 | 确认 `/opt/echo/app/data/backups/` 有足够空间 | 存放停写后备份 |

> 第 2 步是关键。演练没有测过 `--build` 耗时，窗口内构建可能超过 10 分钟，必须提前。

## 1. 02:00–02:10 关闭写入 + 备份校验

### 1.1 停止写入

```bash
docker stop echo-backend
```

`echo-backend` 是唯一的写入入口（APP、队列 worker、微信 bridge 上游、proactive、B 站、presence 全在容器内）。

### 1.2 确认真的停了

间隔 10 秒查两次，数量必须相同：

```bash
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT count(1) FROM chat_messages;"
sleep 10
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT count(1) FROM chat_messages;"
```

> 不一致 = 仍有写入源（可能 socket 未断或外部脚本），**取消迁移**。

### 1.3 停写后备份

```bash
docker exec echo-postgres pg_dump -U echo -d echo -Fc --no-owner --no-privileges \
  > /opt/echo/app/data/backups/pre_migration_20261212.dump
ls -lh /opt/echo/app/data/backups/pre_migration_20261212.dump
```

### 1.4 验证备份可恢复

```bash
docker run -d --rm --name verify-restore -e POSTGRES_PASSWORD=x -e POSTGRES_DB=echo \
  pgvector/pgvector:pg16
sleep 5
docker cp /opt/echo/app/data/backups/pre_migration_20261212.dump verify-restore:/tmp/x.dump
docker exec verify-restore pg_restore -U postgres -d echo --no-owner --no-privileges -j 4 /tmp/x.dump
docker exec verify-restore psql -U postgres -d echo -t -c \
  "SELECT (SELECT count(1) FROM chat_messages), (SELECT count(1) FROM users);"
docker rm -f verify-restore
```

记录行数，与生产当前值对比。**恢复失败或行数不符 → 取消迁移。**

### 1.5 复核门禁

```bash
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT count(1) FROM notification_outbox WHERE status IN ('pending','retry_wait','sending');"
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT count(1) FROM chat_turn_jobs WHERE status IN ('collecting','queued','running');"
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT count(1) FROM schema_migrations;"   # 应报错或返回空，表示尚未迁移
```

两条计数都必须为 **0**，否则**取消**。

**放行条件：1.2、1.4、1.5 全部通过。**

## 2. 02:10–02:20 迁移 + 部署 + 回归

### 2.1 执行迁移

```bash
cd /opt/echo/app
docker cp scripts/sql/gateway_v1_migrate.sql echo-postgres:/tmp/migrate.sql
docker exec echo-postgres psql -U echo -d echo -f /tmp/migrate.sql
```

脚本头部已 `\set ON_ERROR_STOP on` 且为单事务。看到 `ERROR` 即整体回滚，**进入 3.2 恢复流程**。

### 2.2 校验结构

```bash
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT version FROM schema_migrations;"
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns \
   WHERE table_name='chat_messages' AND column_name IN ('channel','source','conversation_channel','producer');"
```

期望：`gateway-v1`；列名为 `conversation_channel,producer`。

### 2.3 切换代码（不构建）

```bash
cd /opt/echo/app
git checkout -f 82aee89
docker compose up -d echo-backend     # 使用 0.2 已构建好的镜像
```

### 2.4 健康检查

```bash
sleep 15
curl -s localhost:8000/health/ready
docker compose ps echo-backend
docker exec echo-backend git rev-parse --short HEAD 2>/dev/null || echo "(镜像内无 git，改为核对构建时间)"
```

期望 `{"status":"ready","database":"ok"}`。

### 2.5 回归（入口仍关闭）

| 检查 | 方式 | 期望 |
| --- | --- | --- |
| 历史读取 | `GET /chat/messages`（带 token） | 200，items 为空，无 500 |
| 发消息 | `POST /chat/messages` | 202，`conversation_channel=app_chat`、`producer=inbound` |
| 模型回复 | 等 30s 再查历史 | 出现 `producer=agent` 的回复 |
| 回复关联 | 查库 `in_reply_to_message_id` | 指向用户消息 |
| 渠道渲染 | 调 `get_history` 或看模型是否知道渠道 | 带 `[主客户端]` |

**放行条件：2.2、2.4、2.5 全部通过。**

## 3. 02:20–02:30 放量或回滚

### 3.1 通过

开放外部入口，观察 10 分钟：错误日志、`/health/ready`、微信收发是否正常。

### 3.2 回滚（任一环节失败）

```bash
# 1) 代码回到基线
cd /opt/echo/app && git checkout -f 4a3b357
docker compose up -d echo-backend        # 用 pre-migration 镜像 tag

# 2) 恢复数据（先停后端）
docker stop echo-backend
docker exec echo-postgres psql -U echo -d echo -c "DROP SCHEMA public CASCADE; CREATE SCHEMA public;"
docker exec -i echo-postgres pg_restore -U postgres -d echo --no-owner --no-privileges \
  < /opt/echo/app/data/backups/pre_migration_20261212.dump
```

> `pg_restore` 用 `postgres` 超管恢复；恢复前 `DROP SCHEMA` 是必要的，因为迁移已改名并加约束。

```bash
docker start echo-backend
curl -s localhost:8000/health/ready
```

回滚后数据回到**停写时刻**状态，停写期间的测试消息会丢失（可接受）。

## 4. 决策点与责任人

| 时点 | 决策 | 失败处置 |
| --- | --- | --- |
| 02:00 | 停写是否彻底 | 取消，改期 |
| 02:08 | 备份是否可恢复 | 取消，改期 |
| 02:10 | 门禁是否为 0 | 取消，改期 |
| 02:15 | 迁移是否报错 | 立即回滚 |
| 02:20 | 健康检查与回归 | 回滚 |
| 02:25 | 是否放量 | 继续停写并回滚 |

**原则：任何一步不确定，选回滚或改期，不选「先放量看看」。**

## 5. 已知风险

| 风险 | 缓解 |
| --- | --- |
| 窗口内构建镜像超时 | 提前构建（0.2） |
| 停写不彻底 | 两次计数比对 |
| 微信 bridge 重连失败 | 停写期间 bridge 会断开，启动后自动重连；若 5 分钟未恢复，手动重启电脑端 agent |
| 回滚耗时超窗口 | 3.2 可延长到 02:40，宁可多停写，不带病放量 |
| 生产备份文件残留占空间 | 迁移成功后保留 7 天再清理 |

## 6. 事后

1. 记录实际各阶段耗时，回填演练报告；
2. 删除 `echo-postgres:/tmp/migrate.sql`；
3. 观察 24 小时内的 500 错误与微信投递失败率；
4. 保留 `pre_migration_20261212.dump` 至少 7 天。
