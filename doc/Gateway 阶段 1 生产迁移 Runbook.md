# Gateway 阶段 1 · 生产迁移 Runbook

窗口：**2026-12-12（周六）02:00–02:30 北京时间**（30 分钟）
目标版本：`82aee89`（SQL 与代码；`4ed5996` 仅新增演练报告，不部署）
基线版本：`4a3b357`
路径：`/opt/echo/app`
数据库：容器 `echo-postgres`，库 `echo`，**角色 `echo`（该实例没有 `postgres` 角色）**
公网入口：Nginx → `127.0.0.1:8000`

## 0. 窗口前（白天完成，不影响线上）

### 0.1 记录并备份镜像

```bash
cd /opt/echo/app
COMPOSE_IMAGE=$(docker compose config --images | grep echo-backend)
OLD_IMAGE=$(docker inspect echo-backend --format '{{.Image}}')
echo "compose_image=$COMPOSE_IMAGE" | tee /root/gw_migration_notes.txt
echo "old_image=$OLD_IMAGE" | tee -a /root/gw_migration_notes.txt

docker tag "$OLD_IMAGE" echo-backend:pre-migration

git fetch && git checkout -f 82aee89
docker compose build echo-backend
NEW_IMAGE=$(docker compose config --images | grep echo-backend | xargs docker inspect --format '{{.Id}}')
echo "new_image=$NEW_IMAGE" | tee -a /root/gw_migration_notes.txt
```

### 0.2 定位 Nginx 配置文件

```bash
sudo grep -rl "proxy_pass http://127.0.0.1:8000" /etc/nginx/ | tee -a /root/gw_migration_notes.txt
```

把路径记下来，后续维护模式与恢复都要用。Echo 与其它项目共用 Nginx，**不能整体停 nginx**。

## 1. 02:00–02:10 关闭入口 + 停写 + 备份校验

### 1.1 先关公网入口

```bash
sudo cp "$ECHO_NGINX_CONF" /root/echo_nginx_backup.conf
sudo sed -i 's|proxy_pass http://127.0.0.1:8000;|return 503;|' "$ECHO_NGINX_CONF"
sudo nginx -t && sudo systemctl reload nginx
curl -s -o /dev/null -w '%{http_code}\n' https://api.echoaiforever.cn/health/ready
```

期望 `503`。失败则取消。

> 顺序很重要：先挡外部流量，再停服务。否则回归期间后端一启动，Nginx 就会把用户请求放进来。

### 1.2 停写

```bash
docker stop echo-backend
docker inspect echo-backend --format '{{.State.Status}}'   # 期望 exited
```

### 1.3 确认没有其它写入源

```bash
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT count(1) FROM pg_stat_activity WHERE datname='echo' AND pid <> pg_backend_pid();"
```

期望 **0**。非 0 说明还有客户端连着（外部脚本、旧容器），取消迁移。

两次计数只作辅助：

```bash
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT count(1) FROM chat_messages;"
sleep 10
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT count(1) FROM chat_messages;"
```

### 1.4 停写后备份（可单事务恢复的格式）

```bash
mkdir -p ~/gateway_backup
{
  echo "DROP TABLE IF EXISTS public.schema_migrations;"
  docker exec echo-postgres pg_dump -U echo -d echo -Fp --clean --if-exists --no-owner --no-privileges
} > ~/gateway_backup/pre_migration_20261212.sql
echo "exit=$?"
head -1 ~/gateway_backup/pre_migration_20261212.sql
wc -c ~/gateway_backup/pre_migration_20261212.sql
```

**把 `DROP TABLE ... schema_migrations` 写进备份文件第一行**，回滚时用 `docker cp` 复制进容器再 `psql -1 -f 真实文件`，DROP 与数据恢复才会共用一个事务。

注意：重定向必须在**宿主机**执行。`docker exec sh -c "... > path"` 会把文件写进容器，重启即丢。
`/opt/echo/app/data/backups` 属 root，备份先落在 `~/gateway_backup`，需要时再 `sudo cp` 归档。

**必须是 `-Fp --clean --if-exists`**：回滚用 `psql -1` 单事务恢复，自定义格式 `-Fc` 无法参与事务。

`exit` 必须为 0，文件大小与以往备份同量级（约 1.1 MB）。

### 1.5 验证备份可恢复

```bash
docker run -d --rm --name verify-restore \
  -e POSTGRES_USER=echo -e POSTGRES_PASSWORD=x -e POSTGRES_DB=echo pgvector/pgvector:pg16
sleep 5
docker cp $HOME/gateway_backup/pre_migration_20261212.sql verify-restore:/tmp/b.sql
docker exec verify-restore psql -U echo -d echo -1 -v ON_ERROR_STOP=1 -f /tmp/b.sql
echo "restore_exit=$?"
docker exec verify-restore psql -U echo -d echo -t -c \
  "SELECT (SELECT count(1) FROM chat_messages), (SELECT count(1) FROM user_memories),
          (SELECT count(1) FROM daily_letters), (SELECT count(1) FROM proactive_goals),
          (SELECT count(1) FROM users);"
docker rm -f verify-restore
```

恢复退出码必须为 0，五个行数必须与生产当前值逐一相符。

### 1.6 复核迁移门禁

```bash
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT count(1) FROM notification_outbox WHERE status IN ('pending','retry_wait','sending');"
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT count(1) FROM chat_turn_jobs WHERE status IN ('collecting','queued','running');"
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT to_regclass('public.schema_migrations');"
```

前两条必须为 0，第三条应为空。

**放行条件：1.1 返回 503、1.3 为 0、1.4 退出码 0、1.5 行数一致、1.6 全部满足。**

## 2. 02:10–02:20 迁移 + 部署 + 回归（入口仍关闭）

### 2.1 执行迁移

```bash
cd /opt/echo/app
docker cp scripts/sql/gateway_v1_migrate.sql echo-postgres:/tmp/migrate.sql
docker exec echo-postgres psql -U echo -d echo -f /tmp/migrate.sql
echo "migrate_exit=$?"
```

脚本首行 `\set ON_ERROR_STOP on` 且为单事务。出现 ERROR 即整体回滚。

**报错时先查状态，别急着恢复备份：**

```bash
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT to_regclass('public.schema_migrations');"
docker exec echo-postgres psql -U echo -d echo -t -c \
  "SELECT string_agg(column_name, ',' ORDER BY column_name) FROM information_schema.columns \
   WHERE table_name='chat_messages' AND column_name IN ('channel','source','conversation_channel','producer');"
```

若版本表为空且列名仍是 `channel,source`，说明事务已回滚到迁移前，**不需要恢复备份**，直接进入回滚或改期。
只有确认数据已被部分改动（理论上不会发生）才执行 3.2 恢复。

### 2.2 校验结构

```bash
docker exec echo-postgres psql -U echo -d echo -t -c "SELECT version FROM schema_migrations;"
```

期望 `gateway-v1`。

### 2.3 切换代码（不构建）

```bash
cd /opt/echo/app
docker compose up -d --no-build echo-backend
docker inspect echo-backend --format '{{.Image}}'
```

镜像 ID 必须等于 `/root/gw_migration_notes.txt` 里的 `new_image`。不一致立即停止。

### 2.4 健康检查

```bash
sleep 15
curl -s localhost:8000/health/ready
docker compose ps echo-backend
```

期望 `{"status":"ready","database":"ok"}`。

### 2.5 本机回归（外部仍 503）

| 检查 | 命令/方式 | 期望 |
| --- | --- | --- |
| 历史读取 | `curl -H "Authorization: Bearer <token>" localhost:8000/chat/messages` | 200，无 500 |
| 发消息 | `POST /chat/messages` | 202，`conversation_channel=app_chat`、`producer=inbound` |
| 模型回复 | 等 30s 查历史 | 出现 `producer=agent` |
| 回复关联 | 查库 `in_reply_to_message_id` | 指向用户消息 |
| 外部仍挡 | `curl https://api.echoaiforever.cn/health/ready` | 仍是 503 |

**放行条件：2.2、2.3 镜像一致、2.4、2.5 全部通过。**

## 3. 02:20–02:30 放量或回滚

### 3.1 通过

```bash
sudo cp /root/echo_nginx_backup.conf "$ECHO_NGINX_CONF"
sudo nginx -t && sudo systemctl reload nginx
curl -s -o /dev/null -w '%{http_code}\n' https://api.echoaiforever.cn/health/ready
```

期望 200。观察 10 分钟：错误日志、健康检查、微信收发。

### 3.2 回滚

顺序必须是：**停后端 → 恢复数据 → 再启动旧镜像**。先启动旧后端会连上新 schema，直接崩。

```bash
set -e   # 任何一步失败立即停止，不继续往后执行

BACKUP="$HOME/gateway_backup/pre_migration_20261212.sql"
test -s "$BACKUP"   # 备份不存在或为空时立即失败，绝不进入恢复

# 1) 代码回到基线并停后端（恢复期间后端保持停止）
cd /opt/echo/app && git checkout -f 4a3b357
docker stop echo-backend
docker inspect echo-backend --format '{{.State.Status}}'   # 期望 exited

# 2) 数据恢复：先复制进容器，再用真实文件执行（-1 必须可寻址文件）
docker cp "$BACKUP" echo-postgres:/tmp/restore.sql
docker exec echo-postgres psql -U echo -d echo -1 -v ON_ERROR_STOP=1 -f /tmp/restore.sql
echo "restore_exit=$?"
docker exec echo-postgres rm -f /tmp/restore.sql

# 3) 恢复成功后才切镜像并启动旧后端（必须显式指定 compose 目录）
docker tag echo-backend:pre-migration app-echo-backend
docker compose -f /opt/echo/app/docker-compose.yml --project-directory /opt/echo/app \
  up -d --no-build echo-backend
docker inspect echo-backend --format '{{.Image}}'   # 必须等于 old_image

# 4) 验证
sleep 15
curl -s localhost:8000/health/ready
```

**要点：**

- 必须用 `echo` 角色。该实例没有 `postgres` 角色。
- 备份在**宿主机** `~/gateway_backup/`，要先 `docker cp` 进容器再 `-f`。
- **统一用 `docker cp` 复制进容器后 `-f 真实文件`**。这是复演中完整走通并核对过退出码、版本记录与列名的方式。
  本环境曾观察到 stdin 方式（`-f -` / `< 文件`）在中途失败时未整体回滚，但该差异未在其他版本复现，无法断言是 psql 版本行为。为避免版本差异，生产统一采用已验证的文件方案。
- `DROP TABLE IF EXISTS schema_migrations` 写在备份文件首行，与数据恢复共用同一个 `-1` 事务：恢复失败时它一起回滚，不会出现「新 schema + 迁移记录已删」。
- `DROP TABLE IF EXISTS schema_migrations` 写在备份文件首行，与数据恢复共用同一个 `-1` 事务：恢复失败时它一起回滚，不会出现「新 schema + 迁移记录已删」。
- 第 2 步工作目录是 `~/gateway_backup`，所以第 3 步必须用 `-f` 和 `--project-directory` 显式指向 `/opt/echo/app`，否则 compose 找不到项目。
- `set -e` 保证恢复失败时不会继续执行启动旧镜像。
- 恢复完成前**不要**打开入口。

回滚后数据回到停写时刻，停写期间的测试消息会丢失，可接受。

## 4. 决策点与责任人

| 时点 | 决策 | 失败处置 |
| --- | --- | --- |
| 02:01 | 公网是否已返回 503 | 取消，恢复 Nginx，改期 |
| 02:03 | 后端是否已停、无其它连接 | 取消，改期 |
| 02:08 | 备份恢复退出码与行数 | 取消，改期 |
| 02:10 | 门禁是否满足 | 取消，改期 |
| 02:15 | 迁移是否成功、镜像是否一致 | 回滚 |
| 02:20 | 健康检查与本机回归 | 回滚 |
| 02:25 | 是否放开入口 | 继续停写并回滚 |

**原则：任何一步不确定，选回滚或改期，不选「先放量看看」。**

## 5. 已知风险

| 风险 | 缓解 |
| --- | --- |
| 窗口内构建镜像超时 | 0.1 提前构建并记录镜像 ID |
| 停写不彻底 | 容器状态 + `pg_stat_activity` + 两次计数 |
| 回归期外部流量进入 | 先 Nginx 维护，后启后端；外部 503 复核 |
| 回滚用错角色 | 统一 `echo`；已在隔离库复演 |
| 回滚卡在空 schema | `psql -1` 单事务，失败自动回滚 |
| Nginx 改动影响其它站点 | 只改 Echo 的 server 块，`nginx -t` 后再 reload |
| 微信 bridge 重连失败 | 停写期间断开属正常；5 分钟未恢复则重启电脑端 agent |

## 6. 复演记录（2026-12-11）

在 `POSTGRES_USER=echo` 的隔离库上按本 Runbook 复演：

| 步骤 | 结果 |
| --- | --- |
| 角色核对 | 该实例只有 `echo`，无 `postgres` |
| 纯 SQL 备份 | `pg_dump -Fp --clean --if-exists`，1,135,807 字节 |
| 迁移 | 成功，`gateway-v1` |
| 回滚 | `psql -1` 退出码 0；列名恢复 `channel,source`；91 条消息、22 记忆、14 来信、32 目标、1 用户全部还原 |
| `schema_migrations` | 恢复后不存在（需显式 DROP） |
| 注入错误场景 | 由审查侧验证：事务回滚，恢复前数据保住 |

## 7. 事后

1. 记录各阶段实际耗时，回填演练报告；
2. 删除 `echo-postgres:/tmp/migrate.sql`；
3. 观察 24 小时 500 错误与微信投递失败率；
4. 保留 `pre_migration_20261212.sql` 至少 7 天；
5. 确认 Nginx 配置文件无遗留 `return 503`。
