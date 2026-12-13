# ruff: noqa: E402, I001
"""A1 迁移隔离演练：三阶段中断、重复执行、回滚、租约与新代码门禁。

只允许隔离库（dbname 以 a1_test / echo_a1_test 开头）。脚本会在隔离实例中
创建临时数据库，逐场景演练后删除；不会连接生产库。

    python scripts/rehearse_a1_migration.py \
        --database-url "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"

证据写入 doc/A1_MIGRATION_REHEARSAL.md（可用 --report 覆盖）。
"""

import argparse
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "Echo-backend"
sys.path.insert(0, str(BACKEND_ROOT))

import psycopg  # noqa: E402

from db.a1_fencing_counters import (  # noqa: E402
    MigrationBlocked,
    MigrationDrainTimeout,
    MigrationStopped,
    migration_in_progress,
    run_migration,
    run_rollback,
    verify,
)
from db.postgres_schema import (  # noqa: E402
    A1_MIGRATION_VERSION,
    SchemaStructureMismatchError,
)

ALLOWED_DBNAME_PREFIXES = ("a1_test", "echo_a1_test")

LEGACY_SCHEMA_SQL = (
    """
    CREATE TABLE chat_turn_jobs (
        id BIGSERIAL PRIMARY KEY,
        turn_id TEXT NOT NULL UNIQUE,
        user_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        channel VARCHAR(24) NOT NULL,
        status VARCHAR(24) NOT NULL DEFAULT 'collecting',
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 2,
        agent_run_id TEXT,
        error_code TEXT,
        lease_expires_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE proactive_chat_jobs (
        id BIGSERIAL PRIMARY KEY,
        job_id TEXT NOT NULL UNIQUE,
        schedule_id TEXT,
        user_id TEXT NOT NULL,
        conversation_id TEXT,
        scheduled_for TIMESTAMPTZ NOT NULL,
        status VARCHAR(16) NOT NULL DEFAULT 'pending',
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 2,
        lease_expires_at TIMESTAMPTZ,
        error_code TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE(schedule_id, scheduled_for)
    )
    """,
    """
    CREATE TABLE outbound_deliveries (
        delivery_id TEXT PRIMARY KEY,
        turn_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        channel VARCHAR(24) NOT NULL,
        reply_group_id TEXT NOT NULL,
        status VARCHAR(16) NOT NULL DEFAULT 'pending'
            CHECK (status IN ('pending', 'sending', 'delivered', 'retry', 'failed')),
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        lease_expires_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
)

CHAT_ROWS = (
    ("turn_collecting", "collecting", 0, None),
    ("turn_queued", "queued", 1, None),
    ("turn_running", "running", 3, "expired"),
    ("turn_completed", "completed", 2, None),
    ("turn_failed", "failed", 2, None),
)
PROACTIVE_ROWS = (
    ("job_pending", "pending", 0, None),
    ("job_running", "running", 1, "expired"),
    ("job_succeeded", "succeeded", 2, None),
    ("job_retry", "retry_wait", 1, None),
)
OUTBOUND_ROWS = (
    ("d_pending", "pending", 0, None),
    ("d_sending", "sending", 2, "expired"),
    ("d_delivered", "delivered", 1, None),
    ("d_failed", "failed", 5, None),
)


def _dbname(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


def _redact_url(url: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    if params.get("password"):
        params["password"] = "***"
    return psycopg.conninfo.make_conninfo(**params)


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


class Rehearsal:
    def __init__(self, admin_url: str):
        self.admin_url = admin_url
        self.results: list[dict] = []

    # ---------- database lifecycle ----------

    def _create(self) -> str:
        dbname = f"a1_test_rehearsal_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{dbname}"')
        return _with_dbname(self.admin_url, dbname)

    def _drop(self, url: str) -> None:
        dbname = _dbname(url)
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')

    def _prepare(self) -> str:
        url = self._create()
        with psycopg.connect(url, autocommit=True) as conn:
            for statement in LEGACY_SCHEMA_SQL:
                conn.execute(statement)
            for turn_id, status, attempts, lease in CHAT_ROWS:
                conn.execute(
                    """
                    INSERT INTO chat_turn_jobs (
                        turn_id, user_id, conversation_id, channel, status,
                        attempt_count, lease_expires_at
                    ) VALUES (%s, 'u_rehearsal', 'conv_rehearsal', 'app_chat', %s, %s,
                        CASE WHEN %s = 'expired' THEN NOW() - INTERVAL '1 minute' END)
                    """,
                    (turn_id, status, attempts, lease),
                )
            for job_id, status, attempts, lease in PROACTIVE_ROWS:
                conn.execute(
                    """
                    INSERT INTO proactive_chat_jobs (
                        job_id, user_id, scheduled_for, status, attempt_count,
                        lease_expires_at
                    ) VALUES (%s, 'u_rehearsal', NOW() - INTERVAL '1 second', %s, %s,
                        CASE WHEN %s = 'expired' THEN NOW() - INTERVAL '1 minute' END)
                    """,
                    (job_id, status, attempts, lease),
                )
            for delivery_id, status, attempts, lease in OUTBOUND_ROWS:
                conn.execute(
                    """
                    INSERT INTO outbound_deliveries (
                        delivery_id, turn_id, user_id, channel, reply_group_id,
                        status, attempt_count, lease_expires_at
                    ) VALUES (%s, 'turn_rehearsal', 'u_rehearsal', 'wechat', 'rg_rehearsal',
                        %s, %s,
                        CASE WHEN %s = 'expired' THEN NOW() - INTERVAL '1 minute' END)
                    """,
                    (delivery_id, status, attempts, lease),
                )
        return url

    def _migrate(self, url: str, **kwargs):
        options = {
            "service_stopped": True,
            "rehearsal": True,
            "wait_for_drain": False,
        }
        options.update(kwargs)
        return run_migration(url, **options)

    def _fetch(self, url: str, sql: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(url) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def _versions(self, url: str) -> set[str]:
        rows = self._fetch(url, "SELECT version FROM schema_migrations")
        return {str(row[0]) for row in rows}

    # ---------- scenarios ----------

    def run(self) -> dict:
        self._record("normal", self._scenario_normal)
        self._record("repeat", self._scenario_repeat)
        self._record("interrupt_snapshot", self._scenario_interrupt, "snapshot")
        self._record("interrupt_backfill", self._scenario_interrupt, "backfill")
        self._record("interrupt_converge", self._scenario_interrupt, "converge")
        self._record("rollback", self._scenario_rollback)
        self._record("rollback_after_converge", self._scenario_rollback_after_converge)
        self._record("duplicate_schedule", self._scenario_duplicate_schedule)
        self._record("new_code_rollback_gate", self._scenario_new_code_rollback_gate)
        self._record("row_count_drift", self._scenario_row_count_drift)
        self._record("valid_lease", self._scenario_valid_lease)
        self._record("new_code_gate", self._scenario_new_code_gate)
        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "database_url": _redact_url(self.admin_url),
            "results": self.results,
            "ok": all(result["ok"] for result in self.results),
        }

    def _record(self, name: str, scenario, *args) -> None:
        try:
            detail = scenario(*args)
            self.results.append({"name": name, "ok": True, "detail": detail})
        except Exception as exc:  # noqa: BLE001
            self.results.append(
                {"name": name, "ok": False, "detail": f"{type(exc).__name__}: {exc}"}
            )
            raise

    def _scenario_normal(self) -> dict:
        url = self._prepare()
        try:
            result = self._migrate(url)
            checks = verify(url)
            running = self._fetch(
                url,
                "SELECT status, recovery_count, lease_generation, attempt_count, "
                "attempt_count_known FROM chat_turn_jobs WHERE turn_id = 'turn_running'",
            )[0]
            sending = self._fetch(
                url,
                "SELECT status, recovery_count FROM outbound_deliveries "
                "WHERE delivery_id = 'd_sending'",
            )[0]
            assert running == ("queued", 1, 3, 0, False), running
            assert sending == ("unknown", 1), sending
            assert checks["ok"], checks
            return {
                "stages": result["stages"],
                "in_flight_expired": result["in_flight_expired"],
                "verify_ok": checks["ok"],
                "chat_running_mapping": list(running),
                "outbound_sending_mapping": list(sending),
            }
        finally:
            self._drop(url)

    def _scenario_repeat(self) -> dict:
        url = self._prepare()
        try:
            first = self._migrate(url)
            second = self._migrate(url)
            assert second["mode"] == "already_migrated", second
            assert first["mode"] == "migrate"
            return {
                "first_mode": first["mode"],
                "second_mode": second["mode"],
                "versions": sorted(self._versions(url)),
            }
        finally:
            self._drop(url)

    def _scenario_interrupt(self, stage: str) -> dict:
        url = self._prepare()
        try:
            try:
                self._migrate(url, stop_after=stage)
            except MigrationStopped:
                stopped = True
            else:
                stopped = False
            if not stopped:
                raise AssertionError(f"stop_after={stage} did not stop")
            pending = self._fetch(
                url,
                "SELECT counter_migration_version FROM chat_turn_jobs "
                "WHERE turn_id = 'turn_running'",
            )[0][0]
            in_progress = migration_in_progress(url)
            self._migrate(url)
            assert verify(url)["ok"]
            assert self._versions(url) == {A1_MIGRATION_VERSION}
            return {
                "stage": stage,
                "row_version_after_stop": int(pending),
                "in_progress_after_stop": in_progress,
                "final_versions": sorted(self._versions(url)),
            }
        finally:
            self._drop(url)

    def _scenario_rollback(self) -> dict:
        url = self._prepare()
        try:
            try:
                self._migrate(url, stop_after="backfill")
            except MigrationStopped:
                stopped = True
            else:
                stopped = False
            if not stopped:
                raise AssertionError("backfill did not stop")
            stats = run_rollback(url, rehearsal=True, service_stopped=True)
            restored = self._fetch(
                url,
                "SELECT status, attempt_count, counter_migration_version, lease_generation, "
                "recovery_count, legacy_status, attempt_count_known "
                "FROM chat_turn_jobs WHERE turn_id = 'turn_running'",
            )[0]
            assert restored == ("running", 3, 0, 0, 0, None, False), restored
            assert not migration_in_progress(url)
            self._migrate(url)
            assert verify(url)["ok"]
            return {
                "restored_row": list(restored),
                "restored_counts": stats["restored"],
                "in_progress_after_rollback": migration_in_progress(url),
                "remigrate_verify_ok": True,
            }
        finally:
            self._drop(url)

    def _scenario_rollback_after_converge(self) -> dict:
        url = self._prepare()
        try:
            try:
                self._migrate(url, stop_after="converge")
            except MigrationStopped:
                stopped = True
            else:
                stopped = False
            if not stopped:
                raise AssertionError("converge did not stop")
            run_rollback(url, rehearsal=True, service_stopped=True)
            rows = {}
            for table, where in (
                ("chat_turn_jobs", "turn_id = 'turn_running'"),
                ("proactive_chat_jobs", "job_id = 'job_running'"),
            ):
                rows[table] = self._fetch(
                    url,
                    f"SELECT status, lease_expires_at IS NOT NULL, "
                    f"lease_expires_at < NOW() FROM {table} WHERE {where}",
                )[0]
            assert rows["chat_turn_jobs"][0] == "running", rows
            assert rows["proactive_chat_jobs"][0] == "running", rows
            assert rows["chat_turn_jobs"][1] and rows["chat_turn_jobs"][2], rows
            assert rows["proactive_chat_jobs"][1] and rows["proactive_chat_jobs"][2], rows
            return {"restored": {key: list(value) for key, value in rows.items()}}
        finally:
            self._drop(url)

    def _scenario_duplicate_schedule(self) -> dict:
        url = self._prepare()
        try:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(
                    "INSERT INTO proactive_chat_jobs (job_id, schedule_id, user_id, "
                    "scheduled_for, status, attempt_count, lease_expires_at) VALUES "
                    "('job_dup_a', 'sched_dup', 'u_rehearsal', NOW() - INTERVAL '2 minutes', "
                    "'running', 1, NOW() - INTERVAL '1 minute')"
                )
                conn.execute(
                    "INSERT INTO proactive_chat_jobs (job_id, schedule_id, user_id, "
                    "scheduled_for, status, attempt_count, lease_expires_at) VALUES "
                    "('job_dup_b', 'sched_dup', 'u_rehearsal', NOW() - INTERVAL '1 minute', "
                    "'running', 1, NOW() - INTERVAL '1 minute')"
                )
            self._migrate(url)
            rows = self._fetch(
                url,
                "SELECT job_id, status, scheduled_for FROM proactive_chat_jobs "
                "WHERE schedule_id = 'sched_dup' ORDER BY job_id",
            )
            assert [row[1] for row in rows] == ["retry_wait", "retry_wait"], rows
            assert rows[0][2] != rows[1][2], rows
            assert verify(url)["ok"]
            return {
                "statuses": [row[1] for row in rows],
                "scheduled_for_distinct": True,
            }
        finally:
            self._drop(url)

    def _scenario_new_code_rollback_gate(self) -> dict:
        url = self._prepare()
        try:
            try:
                self._migrate(url, stop_after="add_columns")
            except MigrationStopped:
                stopped = True
            else:
                stopped = False
            if not stopped:
                raise AssertionError("add_columns did not stop")
            with psycopg.connect(url) as conn:
                conn.execute(
                    "INSERT INTO chat_turn_jobs (turn_id, user_id, conversation_id, channel, "
                    "status, attempt_count, counter_migration_version, attempt_count_known) "
                    "VALUES ('turn_new_code', 'u_rehearsal', 'conv_rehearsal', 'app_chat', "
                    "'queued', 2, 3, TRUE)"
                )
            try:
                run_rollback(url, rehearsal=True, service_stopped=True)
            except MigrationBlocked:
                row = self._fetch(
                    url,
                    "SELECT attempt_count, lease_generation FROM chat_turn_jobs "
                    "WHERE turn_id = 'turn_new_code'",
                )[0]
                assert tuple(row) == (2, 0), row
                return {"blocked": True, "new_code_row_unchanged": list(row)}
            raise AssertionError("new-code rows did not block rollback")
        finally:
            self._drop(url)

    def _scenario_row_count_drift(self) -> dict:
        url = self._prepare()
        try:
            try:
                self._migrate(url, stop_after="converge")
            except MigrationStopped:
                stopped = True
            else:
                stopped = False
            if not stopped:
                raise AssertionError("converge did not stop")
            baseline = self._fetch(
                url,
                "SELECT state_value FROM a1_migration_state "
                "WHERE state_key = 'a1_fencing_counters_v1_row_baseline'",
            )
            assert baseline, "persisted row baseline missing"
            with psycopg.connect(url) as conn:
                conn.execute(
                    "DELETE FROM chat_turn_jobs WHERE turn_id = 'turn_failed'"
                )
            outcomes = []
            for _ in range(2):
                try:
                    self._migrate(url)
                except SchemaStructureMismatchError:
                    outcomes.append("rejected")
                else:
                    outcomes.append("accepted")
            versions = self._versions(url)
            assert outcomes == ["rejected", "rejected"], outcomes
            assert A1_MIGRATION_VERSION not in versions, versions
            return {
                "persisted_baseline": baseline[0][0],
                "outcomes": outcomes,
                "completion_marker": sorted(versions),
            }
        finally:
            self._drop(url)

    def _scenario_valid_lease(self) -> dict:
        url = self._prepare()
        try:
            with psycopg.connect(url) as conn:
                conn.execute(
                    "UPDATE chat_turn_jobs "
                    "SET lease_expires_at = NOW() + INTERVAL '10 minutes' "
                    "WHERE turn_id = 'turn_running'"
                )
            try:
                self._migrate(url, max_drain_wait=0)
            except MigrationDrainTimeout:
                pass
            else:
                raise AssertionError("valid lease did not block migration")
            attempts = self._fetch(
                url,
                "SELECT attempt_count FROM chat_turn_jobs WHERE turn_id = 'turn_running'",
            )[0][0]
            return {
                "blocked": True,
                "attempt_count_unchanged": int(attempts),
                "in_progress_marker": migration_in_progress(url),
            }
        finally:
            self._drop(url)

    def _scenario_new_code_gate(self) -> dict:
        url = self._prepare()
        try:
            try:
                self._migrate(url, stop_after="add_columns")
            except MigrationStopped:
                stopped = True
            else:
                stopped = False
            if not stopped:
                raise AssertionError("add_columns did not stop")
            with psycopg.connect(url) as conn:
                conn.execute(
                    "INSERT INTO chat_turn_jobs (turn_id, user_id, conversation_id, channel, "
                    "status, attempt_count, counter_migration_version, attempt_count_known) "
                    "VALUES ('turn_new_code', 'u_rehearsal', 'conv_rehearsal', 'app_chat', "
                    "'queued', 1, 3, TRUE)"
                )
            try:
                self._migrate(url)
            except MigrationBlocked:
                return {"blocked": True, "reason": "new-code rows present"}
            raise AssertionError("new-code rows did not block migration")
        finally:
            self._drop(url)


def _render_report(payload: dict) -> str:
    lines = [
        "# A1 迁移隔离演练证据",
        "",
        f"- 生成时间：{payload['generated_at']}",
        f"- 隔离实例：`{payload['database_url']}`",
        f"- 总体结果：{'PASS' if payload['ok'] else 'FAIL'}",
        "",
        "| 场景 | 结果 | 证据摘要 |",
        "| --- | --- | --- |",
    ]
    for result in payload["results"]:
        detail = json.dumps(result["detail"], ensure_ascii=False)
        if len(detail) > 220:
            detail = detail[:217] + "..."
        lines.append(f"| {result['name']} | {'PASS' if result['ok'] else 'FAIL'} | {detail} |")
    lines.extend(
        [
            "",
            "## 已知不精确性",
            "",
            "- 历史 `attempt_count` 统一归零，旧领取次数只看 `legacy_claim_count`；",
            "- `lease_generation` 用旧领取次数近似；",
            "- `recovery_count` 对历史行只是下限。",
            "",
            "## 说明",
            "",
            "- 演练只操作隔离库中的临时数据库，不连接生产库；",
            "- 三个中断场景均验证了「停止 → 重跑 → 收敛 → 完成标记」链路；",
            "- 回滚场景验证了旧计数与旧状态恢复，并能在回滚后重新迁移。",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="A1 migration rehearsal (isolated DB only).")
    parser.add_argument("--database-url", required=True, help="隔离实例连接串")
    parser.add_argument(
        "--report",
        default=str(PROJECT_ROOT / "doc" / "A1_MIGRATION_REHEARSAL.md"),
        help="Markdown 证据输出路径",
    )
    args = parser.parse_args()

    if not _dbname(args.database_url).startswith(ALLOWED_DBNAME_PREFIXES):
        raise SystemExit(
            f"拒绝执行：dbname 必须以 {ALLOWED_DBNAME_PREFIXES} 开头（隔离库白名单）。"
        )

    rehearsal = Rehearsal(args.database_url)
    try:
        payload = rehearsal.run()
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps(
                {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                ensure_ascii=False,
            )
        )
        return 1

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(_render_report(payload), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
