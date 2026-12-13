# Echo 后续任务清单（FOLLOW-UP BACKLOG）

规则：螺旋式开发；非阻断问题记录在此，不因此停止当前阶段。只有数据安全、业务正确性、权限边界问题才暂停当前阶段。

| # | 来源 | 事项 | 影响 | 建议阶段 | 状态 |
| --- | --- | --- | --- | --- | --- |
| F1 | A1 方案 | 外部工具操作完整幂等（`operation_id`） | 第三方 exactly-once 未保证；A1 不得宣称 | A2 / Task 阶段 C | 待处理 |
| F2 | A1 方案 | `suppress_job` 20 个调用点逐类定性（哪些算"业务尝试结束"） | `attempt_count` 统计口径 | A1-4（proactive 改造） | 待处理 |
| F3 | A1 方案 | 历史 `attempt_count` 不精确性说明 | 历史统计与预算解释 | A1-2 迁移报告 | 待处理 |
| F4 | A1 方案 | `collecting` 预算边界验证 | `collecting` 行预算语义 | A1-3（chat 改造） | 待处理 |
| F5 | A1 方案 | Lease TTL 与续租（当前 chat/proactive 180s） | 长任务写回会被拒 | A1 后独立任务 | 待处理 |
| F6 | A1 方案 | `outbound_deliveries` 的 `sending` 超时回收 | A1 拒绝过期写回后，行会停在 `sending` | A2（unknown reaper） | 待处理 |
| F7 | A1 方案 | 旧代码没有迁移窗口门禁 | 生产迁移窗口内误启动旧代码仍会写 | 运维 Runbook 纪律 | 待处理 |
| F8 | A1-1 | `db/postgres_schema.py`、`tests/test_postgres_schema.py` 存在 52 处既存 E501（非本次引入） | 全量 ruff 不干净，定位新增违规变难 | 独立清理任务 | 待处理 |
| F9 | A1-1 | A4 集成测试 `setUpClass` 直接用 `build_postgres_schema_sql()` 建 schema，绕过 `init_db` 门禁 | 仅测试专用；生产入口已受门禁保护 | 测试基建整理 | 待处理 |
| F10 | A1-1 | `schema_migrations` 目前只登记 A1 一个版本；后续 A2/A3 需要版本命名与回滚约定 | 多迁移版本并存时的顺序管理 | A2 设计时 | 待处理 |
| F11 | A1-1 独立审查 / P2 | 现有 PostgreSQL 集成测试只检查七列是否存在，未从目录验证列类型、默认值、可空性及队列索引 | Schema 漂移可能只被 SQL 字符串断言发现 | 本轮已在隔离 PostgreSQL 补查 21 个列定义和关键索引 | A1-6 | 待处理 |
| F12 | A1-1 独立审查 / P2 | Chat 和 Outbound 新建表限制 `max_recoveries > 0`，Proactive 和增量列定义没有同一约束 | 同一个非法恢复预算在不同队列或建表路径的行为不同 | 三表默认均为 5，当前阶段没有恢复预算写入入口 | A1-6 | 待处理 |

---

*每轮完成后追加；关闭时写明验证证据。*
