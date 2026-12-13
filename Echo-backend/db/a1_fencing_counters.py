"""A1 fencing 计数器迁移。

依据《Echo 后端架构与代码规范 v2.1.3》§3.6.2 与《A1 技术实施方案》§5：

    preflight → add_columns → gate → snapshot → backfill → converge → verify → mark_done

约束：

- 每个阶段独立事务、只处理 ``counter_migration_version = N`` 的行，可中断续跑；
- 完成标记只在 verify 全绿后写；任何中间阶段崩溃都不写；
- 迁移窗口用 ``a1_fencing_counters_v1_in_progress`` 标记，应用启动会被门禁拒绝；
- 只允许在停服后执行；旧库/新代码已写入的库会被拒绝。
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Any

import psycopg

from db.postgres_schema import (
    A1_CLAIM_TABLES,
    A1_MIGRATION_IN_PROGRESS,
    A1_MIGRATION_VERSION,
    A1_REQUIRED_COLUMNS,
    MigrationInProgressError,
    SchemaStructureMismatchError,
    _validate_migrated_structure,
)

MIGRATION_STAGES = (
    "preflight",
    "add_columns",
    "gate",
    "snapshot",
    "backfill",
    "converge",
    "verify",
    "mark_done",
)

REHEARSAL_DATABASE_PREFIXES = ("a1_test", "echo_a1_test")
DRAIN_POLL_SECONDS = 2.0
# 会话级 advisory lock：迁移与回滚互斥，防止 verify 与 mark_done 之间被回滚插入。
MIGRATION_LOCK_KEY = 0x41314645
# 迁移工具内部状态：首次进入窗口时持久化行数基线，续跑复用，防止重跑洗掉缺行。
MIGRATION_STATE_TABLE = "a1_migration_state"
ROW_BASELINE_KEY = "a1_fencing_counters_v1_row_baseline"

A1_COLUMN_DDL = (
    "lease_generation BIGINT NOT NULL DEFAULT 0",
    "recovery_count INTEGER NOT NULL DEFAULT 0",
    "max_recoveries INTEGER NOT NULL DEFAULT 5",
    "legacy_status VARCHAR(24)",
    "legacy_claim_count INTEGER NOT NULL DEFAULT 0",
    "counter_migration_version SMALLINT NOT NULL DEFAULT 0",
    "attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE",
)

# legacy_status 允许为 NULL（新代码写入行），不参与 NULL 校验。
A1_NOT_NULL_COLUMNS = tuple(
    column for column in A1_REQUIRED_COLUMNS if column != "legacy_status"
)


class MigrationError(RuntimeError):
    """迁移无法安全执行。"""


class MigrationBlocked(MigrationError):
    """数据库状态明确不允许迁移（例如新代码已写入）。"""


class MigrationDrainTimeout(MigrationError):
    """存在有效租约的在途行，等待超时。"""


class MigrationStopped(MigrationError):
    """到达 --stop-after 指定阶段（演练中断注入）。"""


@dataclass
class MigrationStats:
    mode: str = "migrate"
    stages: list[str] = field(default_factory=list)
    row_counts: dict[str, int] = field(default_factory=dict)
    in_flight_valid: int = 0
    in_flight_expired: int = 0
    drained: bool = False
    snapshot_rows: dict[str, int] = field(default_factory=dict)
    backfill_rows: dict[str, int] = field(default_factory=dict)
    converged: dict[str, int] = field(default_factory=dict)
    checks: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "stages": list(self.stages),
            "row_counts": dict(self.row_counts),
            "in_flight_valid": self.in_flight_valid,
            "in_flight_expired": self.in_flight_expired,
            "drained": self.drained,
            "snapshot_rows": dict(self.snapshot_rows),
            "backfill_rows": dict(self.backfill_rows),
            "converged": dict(self.converged),
            "checks": dict(self.checks),
        }


def _connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url)


def _database_name(database_url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(database_url).get("dbname") or "")


@contextmanager
def _migration_lock(database_url: str):
    """串行化迁移与回滚；连接关闭时自动释放会话级 advisory lock。"""
    lock_conn = psycopg.connect(database_url, autocommit=True)
    try:
        lock_conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        yield
    finally:
        with suppress(psycopg.Error):
            lock_conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
        lock_conn.close()


def assert_rehearsal_target(database_url: str) -> None:
    """演练只允许隔离库。"""
    dbname = _database_name(database_url)
    if not dbname.startswith(REHEARSAL_DATABASE_PREFIXES):
        raise MigrationError(
            f"--rehearsal 只允许库名以 {REHEARSAL_DATABASE_PREFIXES} 开头的隔离库，"
            f"当前 dbname={dbname or '<empty>'}。"
        )


def _has_version(cursor, version: str) -> bool:
    cursor.execute(
        "SELECT 1 FROM schema_migrations WHERE version = %s",
        (version,),
    )
    return cursor.fetchone() is not None


def _table_exists(cursor, table: str) -> bool:
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (table,))
    row = cursor.fetchone()
    return bool(row and row[0])


def _table_count(cursor, table: str) -> int:
    cursor.execute(f"SELECT count(*) FROM {table}")
    row = cursor.fetchone()
    return int(row[0]) if row else 0


def _ensure_registry_and_state(database_url: str) -> None:
    with _connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS a1_migration_state (
                state_key TEXT PRIMARY KEY,
                state_value JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )


def _load_row_baseline(cursor) -> dict[str, int] | None:
    cursor.execute(
        "SELECT state_value FROM a1_migration_state WHERE state_key = %s",
        (ROW_BASELINE_KEY,),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    value = row["state_value"] if isinstance(row, dict) else row[0]
    if isinstance(value, str):
        value = json.loads(value)
    return {str(key): int(count) for key, count in dict(value).items()}


def _save_row_baseline(cursor, counts: dict[str, int]) -> None:
    cursor.execute(
        "INSERT INTO a1_migration_state (state_key, state_value, updated_at) "
        "VALUES (%s, %s::jsonb, NOW()) "
        "ON CONFLICT (state_key) DO UPDATE "
        "SET state_value = EXCLUDED.state_value, updated_at = NOW()",
        (ROW_BASELINE_KEY, json.dumps(counts, ensure_ascii=False)),
    )


def _delete_row_baseline(cursor) -> None:
    cursor.execute(
        "DELETE FROM a1_migration_state WHERE state_key = %s",
        (ROW_BASELINE_KEY,),
    )


def _in_flight_counts(database_url: str) -> tuple[int, int]:
    """返回（有效租约数，过期/空租约数）。"""
    valid = 0
    expired = 0
    with _connect(database_url) as conn, conn.cursor() as cursor:
        for table, status in zip(
            A1_CLAIM_TABLES, ("running", "running", "sending"), strict=True
        ):
            cursor.execute(
                f"SELECT count(*) FROM {table} "
                "WHERE status = %s AND lease_expires_at IS NOT NULL "
                "AND lease_expires_at > NOW()",
                (status,),
            )
            valid += int(cursor.fetchone()[0])
            cursor.execute(
                f"SELECT count(*) FROM {table} "
                "WHERE status = %s AND (lease_expires_at IS NULL OR lease_expires_at <= NOW())",
                (status,),
            )
            expired += int(cursor.fetchone()[0])
    return valid, expired


def _wait_for_drain(
    database_url: str,
    stats: MigrationStats,
    *,
    max_wait_seconds: int,
    wait_for_drain: bool,
) -> None:
    valid, expired = _in_flight_counts(database_url)
    stats.in_flight_valid = valid
    stats.in_flight_expired = expired
    if valid == 0:
        stats.drained = True
        return
    if not wait_for_drain:
        raise MigrationDrainTimeout(
            f"存在 {valid} 条有效租约的在途记录；停服后请等待租约过期，"
            "或去掉 --no-wait-for-drain 以等待租约过期。"
        )
    deadline = time.monotonic() + max(max_wait_seconds, 0)
    while valid > 0:
        if time.monotonic() > deadline:
            raise MigrationDrainTimeout(
                f"等待在途租约过期超时（仍有 {valid} 条）；先确认服务已停止，"
                "再重试或调大 --max-drain-wait。"
            )
        time.sleep(DRAIN_POLL_SECONDS)
        valid, expired = _in_flight_counts(database_url)
        stats.in_flight_valid = valid
        stats.in_flight_expired = expired
    stats.drained = True


def _preflight(
    database_url: str,
    stats: MigrationStats,
    *,
    service_stopped: bool,
) -> bool:
    """返回 True 表示库已完成迁移（只需 verify）。"""
    if not service_stopped:
        raise MigrationError(
            "迁移要求先停止整个后端服务（API + worker），"
            "并显式传入 --confirm-service-stopped。"
        )
    _ensure_registry_and_state(database_url)
    with _connect(database_url) as conn, conn.cursor() as cursor:
        for table in A1_CLAIM_TABLES:
            if not _table_exists(cursor, table):
                raise MigrationError(
                    f"缺少 claim 表 {table}；迁移工具不负责从空库建表。"
                )
        if _has_version(cursor, A1_MIGRATION_VERSION):
            stats.mode = "already_migrated"
            stats.drained = True
            return True
        if _has_version(cursor, A1_MIGRATION_IN_PROGRESS):
            baseline = _load_row_baseline(cursor)
            if baseline is None:
                raise MigrationError(
                    "迁移窗口已存在但缺少持久化行数基线；拒绝续跑，请人工核对数据。"
                )
            stats.row_counts = baseline
        else:
            baseline = {
                table: _table_count(cursor, table) for table in A1_CLAIM_TABLES
            }
            cursor.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (A1_MIGRATION_IN_PROGRESS,),
            )
            _save_row_baseline(cursor, baseline)
            stats.row_counts = baseline
    return False


def _stage_preflight(
    database_url: str,
    stats: MigrationStats,
    *,
    service_stopped: bool,
    max_drain_wait: int,
    wait_for_drain: bool,
) -> bool:
    already = _preflight(
        database_url,
        stats,
        service_stopped=service_stopped,
    )
    if already:
        return True
    _wait_for_drain(
        database_url,
        stats,
        max_wait_seconds=max_drain_wait,
        wait_for_drain=wait_for_drain,
    )
    return False


def _stage_add_columns(database_url: str) -> None:
    with _connect(database_url) as conn, conn.cursor() as cursor:
        for table in A1_CLAIM_TABLES:
            for ddl in A1_COLUMN_DDL:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {ddl}")
        _extend_outbound_status_check(cursor)


def _status_check_names(cursor) -> list[str]:
    cursor.execute(
        """
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        WHERE t.relname = 'outbound_deliveries'
          AND c.contype = 'c'
          AND position('status' in pg_get_constraintdef(c.oid)) > 0
        """
    )
    return [str(row[0]) for row in cursor.fetchall()]


def _status_check_definitions(cursor) -> list[str]:
    cursor.execute(
        """
        SELECT pg_get_constraintdef(c.oid)
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        WHERE t.relname = 'outbound_deliveries'
          AND c.contype = 'c'
          AND position('status' in pg_get_constraintdef(c.oid)) > 0
        """
    )
    return [str(row[0]) for row in cursor.fetchall()]


def _extend_outbound_status_check(cursor) -> None:
    definitions = _status_check_definitions(cursor)
    if definitions and all("'unknown'" in item for item in definitions):
        return
    for name in _status_check_names(cursor):
        cursor.execute(f'ALTER TABLE outbound_deliveries DROP CONSTRAINT "{name}"')
    cursor.execute(
        "ALTER TABLE outbound_deliveries ADD CONSTRAINT outbound_deliveries_status_check "
        "CHECK (status IN ('pending','sending','delivered','unknown','retry','failed'))"
    )


def _stage_gate(database_url: str) -> None:
    with _connect(database_url) as conn, conn.cursor() as cursor:
        total = 0
        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"SELECT count(*) FROM {table} "
                "WHERE counter_migration_version = 3 AND legacy_status IS NULL"
            )
            total += int(cursor.fetchone()[0])
        if total > 0:
            raise MigrationBlocked(
                f"检测到 {total} 行已由新代码写入（version=3 且无 legacy_status 快照）；"
                "该库不能按历史行迁移。"
            )


def _stage_snapshot(database_url: str, stats: MigrationStats) -> None:
    with _connect(database_url) as conn, conn.cursor() as cursor:
        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"UPDATE {table} "
                "SET legacy_status = status, "
                "    legacy_claim_count = attempt_count, "
                "    counter_migration_version = 1 "
                "WHERE counter_migration_version = 0"
            )
            stats.snapshot_rows[table] = max(cursor.rowcount, 0)


def _stage_backfill(database_url: str, stats: MigrationStats) -> None:
    with _connect(database_url) as conn, conn.cursor() as cursor:
        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"UPDATE {table} "
                "SET lease_generation = legacy_claim_count, "
                "    recovery_count = CASE "
                "        WHEN legacy_status IN ('running','sending') THEN 1 ELSE 0 END, "
                "    attempt_count = 0, "
                "    attempt_count_known = FALSE, "
                "    counter_migration_version = 2 "
                "WHERE counter_migration_version = 1"
            )
            stats.backfill_rows[table] = max(cursor.rowcount, 0)


def _stage_converge(database_url: str, stats: MigrationStats) -> None:
    with _connect(database_url) as conn, conn.cursor() as cursor:
        cursor.execute(
            "UPDATE chat_turn_jobs "
            "SET status = 'queued', lease_expires_at = NULL, "
            "    updated_at = NOW(), counter_migration_version = 3 "
            "WHERE counter_migration_version = 2 AND status = 'running'"
        )
        stats.converged["chat_turn_jobs"] = max(cursor.rowcount, 0)
        cursor.execute(
            "UPDATE proactive_chat_jobs "
            "SET status = 'retry_wait', lease_expires_at = NULL, "
            "    updated_at = NOW(), counter_migration_version = 3 "
            "WHERE counter_migration_version = 2 AND status = 'running'"
        )
        stats.converged["proactive_chat_jobs"] = max(cursor.rowcount, 0)
        cursor.execute(
            "UPDATE outbound_deliveries "
            "SET status = 'unknown', lease_expires_at = NULL, "
            "    updated_at = NOW(), counter_migration_version = 3 "
            "WHERE counter_migration_version = 2 AND status = 'sending'"
        )
        stats.converged["outbound_deliveries"] = max(cursor.rowcount, 0)
        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"UPDATE {table} SET counter_migration_version = 3 "
                "WHERE counter_migration_version = 2"
            )


def _table_checks(cursor, table: str) -> dict[str, Any]:
    cursor.execute(f"SELECT count(*) FROM {table}")
    total = int(cursor.fetchone()[0])
    null_conditions = " OR ".join(
        f"{column} IS NULL" for column in A1_NOT_NULL_COLUMNS
    )
    cursor.execute(f"SELECT count(*) FROM {table} WHERE {null_conditions}")
    nulls = int(cursor.fetchone()[0])
    cursor.execute(
        f"SELECT count(*) FROM {table} WHERE counter_migration_version < 3"
    )
    pending = int(cursor.fetchone()[0])
    return {"rows": total, "null_columns": nulls, "pending_rows": pending}


def _verify_with_cursor(cursor, expected_rows: dict[str, int] | None = None) -> dict[str, Any]:
    """在给定游标上只读校验；``expected_rows`` 用于对比迁移前行数。"""
    checks: dict[str, Any] = {"ok": True, "tables": {}, "problems": []}
    for table in A1_CLAIM_TABLES:
        table_check = _table_checks(cursor, table)
        checks["tables"][table] = table_check
        if table_check["null_columns"]:
            checks["problems"].append(
                f"{table}: {table_check['null_columns']} 行有 NULL 新字段"
            )
        if table_check["pending_rows"]:
            checks["problems"].append(
                f"{table}: {table_check['pending_rows']} 行未到 version=3"
            )
        if expected_rows is not None:
            expected = expected_rows.get(table)
            table_check["expected_rows"] = expected
            if expected is not None and table_check["rows"] != expected:
                checks["problems"].append(
                    f"{table}: 行数 {table_check['rows']} != 迁移前 {expected}"
                )

    cursor.execute(
        "SELECT count(*) FROM chat_turn_jobs WHERE status = 'running'"
    )
    checks["chat_running"] = int(cursor.fetchone()[0])
    cursor.execute(
        "SELECT count(*) FROM proactive_chat_jobs WHERE status = 'running'"
    )
    checks["proactive_running"] = int(cursor.fetchone()[0])
    cursor.execute(
        "SELECT count(*) FROM outbound_deliveries WHERE status = 'sending'"
    )
    checks["outbound_sending"] = int(cursor.fetchone()[0])
    for key in ("chat_running", "proactive_running", "outbound_sending"):
        if checks[key]:
            checks["problems"].append(f"{key}={checks[key]}")

    mixed = 0
    for table in A1_CLAIM_TABLES:
        cursor.execute(
            f"SELECT count(*) FROM {table} "
            "WHERE counter_migration_version = 3 "
            "  AND legacy_claim_count > 0 AND attempt_count > 0"
        )
        mixed += int(cursor.fetchone()[0])
    checks["legacy_and_new_counts"] = mixed
    if mixed:
        checks["problems"].append(
            f"{mixed} 行同时有 legacy_claim_count>0 与 attempt_count>0"
        )

    definitions = _status_check_definitions(cursor)
    checks["outbound_status_checks"] = definitions
    if not definitions or any("'unknown'" not in item for item in definitions):
        checks["problems"].append("outbound_deliveries status CHECK 未全部允许 unknown")

    _validate_migrated_structure(cursor)
    checks["ok"] = not checks["problems"]
    return checks


def verify(database_url: str) -> dict[str, Any]:
    """只读校验；返回 ``ok`` 与逐表结果。"""
    with _connect(database_url) as conn, conn.cursor() as cursor:
        return _verify_with_cursor(cursor)


def _stage_verify(database_url: str, stats: MigrationStats) -> None:
    checks = verify(database_url)
    stats.checks = checks
    if not checks["ok"]:
        raise SchemaStructureMismatchError(
            "A1 迁移校验失败：" + "；".join(checks["problems"])
        )


def _stage_verify_and_mark(
    database_url: str,
    stats: MigrationStats,
    *,
    stop_before_mark: bool = False,
) -> None:
    """最终校验与完成标记在同一事务内；advisory lock 防插入回滚。"""
    with _connect(database_url) as conn, conn.cursor() as cursor:
        checks = _verify_with_cursor(cursor, stats.row_counts)
        stats.checks = checks
        if not checks["ok"]:
            raise SchemaStructureMismatchError(
                "A1 迁移校验失败：" + "；".join(checks["problems"])
            )
        if stop_before_mark:
            raise MigrationStopped(
                "已在阶段 verify 后停止（--stop-after=verify）；可再次执行继续。"
            )
        cursor.execute(
            "DELETE FROM schema_migrations WHERE version = %s",
            (A1_MIGRATION_IN_PROGRESS,),
        )
        _delete_row_baseline(cursor)
        cursor.execute(
            "INSERT INTO schema_migrations (version) VALUES (%s) "
            "ON CONFLICT (version) DO NOTHING",
            (A1_MIGRATION_VERSION,),
        )


def _stop_if_requested(stop_after: str | None, stage: str) -> None:
    if stop_after == stage:
        raise MigrationStopped(
            f"已在阶段 {stage} 后停止（--stop-after={stop_after}）；"
            "可再次执行继续。"
        )


def run_migration(
    database_url: str,
    *,
    service_stopped: bool = False,
    stop_after: str | None = None,
    rehearsal: bool = False,
    max_drain_wait: int = 600,
    wait_for_drain: bool = True,
) -> dict[str, Any]:
    """执行 A1 迁移；返回统计。``stop_after`` 用于演练中断注入。"""
    if stop_after is not None and stop_after not in MIGRATION_STAGES:
        raise MigrationError(f"未知阶段 {stop_after}；可选 {MIGRATION_STAGES}")
    if rehearsal:
        assert_rehearsal_target(database_url)

    stats = MigrationStats()
    with _migration_lock(database_url):
        already = _stage_preflight(
            database_url,
            stats,
            service_stopped=service_stopped,
            max_drain_wait=max_drain_wait,
            wait_for_drain=wait_for_drain,
        )
        if already:
            stats.stages.append("preflight")
            _stage_verify(database_url, stats)
            stats.stages.append("verify")
            return stats.as_dict()
        stats.stages.append("preflight")
        _stop_if_requested(stop_after, "preflight")

        _stage_add_columns(database_url)
        stats.stages.append("add_columns")
        _stop_if_requested(stop_after, "add_columns")

        _stage_gate(database_url)
        stats.stages.append("gate")
        _stop_if_requested(stop_after, "gate")

        _stage_snapshot(database_url, stats)
        stats.stages.append("snapshot")
        _stop_if_requested(stop_after, "snapshot")

        _stage_backfill(database_url, stats)
        stats.stages.append("backfill")
        _stop_if_requested(stop_after, "backfill")

        _stage_converge(database_url, stats)
        stats.stages.append("converge")
        _stop_if_requested(stop_after, "converge")

        _stage_verify_and_mark(
            database_url,
            stats,
            stop_before_mark=stop_after == "verify",
        )
        stats.stages.append("verify")
        stats.stages.append("mark_done")
        return stats.as_dict()


def run_rollback(
    database_url: str,
    *,
    rehearsal: bool = False,
    service_stopped: bool = False,
) -> dict[str, Any]:
    """回滚已回填但未写完成标记的迁移。

    只处理有迁移快照的历史行（``legacy_status IS NOT NULL``）；已由新代码
    写入的行会阻止回滚，避免清掉新语义计数。恢复 ``running`` 时写入已过期
    租约，让旧 Worker 的回收逻辑仍能接管。
    """
    if rehearsal:
        assert_rehearsal_target(database_url)
    if not service_stopped:
        raise MigrationError(
            "回滚同样要求先停止整个后端服务（API + worker），"
            "并显式传入 --confirm-service-stopped。"
        )
    with (
        _migration_lock(database_url),
        _connect(database_url) as conn,
        conn.cursor() as cursor,
    ):
        if not _table_exists(cursor, "schema_migrations"):
            raise MigrationError("schema_migrations 不存在，没有可回滚的迁移。")
        if _has_version(cursor, A1_MIGRATION_VERSION):
            raise MigrationBlocked(
                "A1 完成标记已写入：新代码可能已运行，禁止盲目回滚；请前滚修复。"
            )
        new_code_rows = 0
        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"SELECT count(*) FROM {table} "
                "WHERE counter_migration_version = 3 AND legacy_status IS NULL"
            )
            new_code_rows += int(cursor.fetchone()[0])
        if new_code_rows:
            raise MigrationBlocked(
                f"检测到 {new_code_rows} 行已由新代码写入；回滚会清掉新语义计数，"
                "拒绝执行。请核对后前滚修复。"
            )

        stats: dict[str, Any] = {
            "mode": "rollback",
            "restored": {},
            "cleared": {},
        }
        history = "counter_migration_version > 0 AND legacy_status IS NOT NULL"
        for table, legacy, current, target in (
            ("chat_turn_jobs", "running", "queued", "running"),
            ("proactive_chat_jobs", "running", "retry_wait", "running"),
            ("outbound_deliveries", "sending", "unknown", "sending"),
        ):
            cursor.execute(
                f"UPDATE {table} "
                "SET status = %s, "
                "    lease_expires_at = NOW() - INTERVAL '1 second', "
                "    updated_at = NOW() "
                f"WHERE legacy_status = %s AND status = %s AND {history}",
                (target, legacy, current),
            )
            stats["restored"][table] = max(cursor.rowcount, 0)

        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"UPDATE {table} SET attempt_count = legacy_claim_count "
                f"WHERE {history}"
            )
            stats["cleared"][table] = max(cursor.rowcount, 0)

        for table in A1_CLAIM_TABLES:
            cursor.execute(
                f"UPDATE {table} "
                "SET lease_generation = 0, recovery_count = 0, "
                "    attempt_count_known = FALSE, counter_migration_version = 0, "
                "    legacy_status = NULL, legacy_claim_count = 0 "
                f"WHERE {history}"
            )

        cursor.execute(
            "DELETE FROM schema_migrations WHERE version = %s",
            (A1_MIGRATION_IN_PROGRESS,),
        )
        if _table_exists(cursor, MIGRATION_STATE_TABLE):
            _delete_row_baseline(cursor)
    return stats


def migration_in_progress(database_url: str) -> bool:
    """供演练/运维检查窗口标记。"""
    with _connect(database_url) as conn, conn.cursor() as cursor:
        if not _table_exists(cursor, "schema_migrations"):
            return False
        return _has_version(cursor, A1_MIGRATION_IN_PROGRESS)


def assert_startup_allowed(database_url: str) -> None:
    """测试/演练辅助：复用应用启动门禁。"""
    from db.postgres_schema import prepare_schema_startup

    with _connect(database_url) as conn, conn.cursor() as cursor:
        prepare_schema_startup(cursor)


__all__ = [
    "MIGRATION_LOCK_KEY",
    "MIGRATION_STAGES",
    "MigrationBlocked",
    "MigrationDrainTimeout",
    "MigrationError",
    "MigrationInProgressError",
    "MigrationStats",
    "MigrationStopped",
    "assert_rehearsal_target",
    "assert_startup_allowed",
    "migration_in_progress",
    "run_migration",
    "run_rollback",
    "verify",
]
