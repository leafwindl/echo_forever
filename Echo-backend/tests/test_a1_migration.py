# ruff: noqa: ARG002
"""A1-2 迁移工具集成测试：真实 PostgreSQL（隔离库）。

运行方式（不连接生产库）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a1_migration.py -q

测试只在库名以 ``echo_a1_test`` / ``a1_test`` 开头的隔离实例内创建临时库；
每个用例独立建库、删库，不触碰既有业务库。
"""

from __future__ import annotations

import os
import threading
import unittest
import uuid
from unittest import mock

import psycopg
from db import a1_fencing_counters as migration_module
from db.a1_fencing_counters import (
    MIGRATION_LOCK_KEY,
    MigrationBlocked,
    MigrationDrainTimeout,
    MigrationError,
    MigrationStopped,
    migration_in_progress,
    run_migration,
    run_rollback,
    verify,
)
from db.postgres_schema import (
    A1_MIGRATION_VERSION,
    MigrationInProgressError,
    SchemaStructureMismatchError,
    prepare_schema_startup,
)

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")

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


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


class _MigrationTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_url = os.environ.get(TEST_URL_ENV, "").strip()
        if not cls.admin_url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; integration test skipped")
        if not _dbname_of(cls.admin_url).startswith(ALLOWED_DBNAME_PREFIXES):
            raise unittest.SkipTest(
                f"{TEST_URL_ENV} dbname must start with {ALLOWED_DBNAME_PREFIXES}; "
                "refusing to run against a non-isolated database"
            )

    def setUp(self):
        self.dbname = f"a1_test_mig_{uuid.uuid4().hex[:12]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        self._create_legacy_schema()
        self._seed_legacy_rows()

    def tearDown(self):
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    # ---------- helpers ----------

    def _create_legacy_schema(self) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            for statement in LEGACY_SCHEMA_SQL:
                conn.execute(statement)

    def _seed_legacy_rows(self) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            for turn_id, status, attempts, lease in CHAT_ROWS:
                conn.execute(
                    """
                    INSERT INTO chat_turn_jobs (
                        turn_id, user_id, conversation_id, channel, status,
                        attempt_count, lease_expires_at
                    ) VALUES (%s, 'u_a1', 'conv_a1', 'app_chat', %s, %s,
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
                    ) VALUES (%s, 'u_a1', NOW() - INTERVAL '1 second', %s, %s,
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
                    ) VALUES (%s, 'turn_a1', 'u_a1', 'wechat', 'rg_a1', %s, %s,
                        CASE WHEN %s = 'expired' THEN NOW() - INTERVAL '1 minute' END)
                    """,
                    (delivery_id, status, attempts, lease),
                )

    def _migrate(self, **kwargs):
        options = {
            "service_stopped": True,
            "rehearsal": True,
            "wait_for_drain": False,
        }
        options.update(kwargs)
        return run_migration(self.url, **options)

    def _fetch(self, sql: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def _fetch_one(self, sql: str, params: tuple = ()) -> tuple | None:
        rows = self._fetch(sql, params)
        return rows[0] if rows else None

    def _chat(self, turn_id: str) -> dict:
        row = self._fetch_one(
            "SELECT status, attempt_count, attempt_count_known, lease_generation, "
            "recovery_count, legacy_status, legacy_claim_count, counter_migration_version "
            "FROM chat_turn_jobs WHERE turn_id = %s",
            (turn_id,),
        )
        keys = (
            "status", "attempt_count", "attempt_count_known", "lease_generation",
            "recovery_count", "legacy_status", "legacy_claim_count",
            "counter_migration_version",
        )
        return dict(zip(keys, row, strict=True))

    def _proactive(self, job_id: str) -> dict:
        row = self._fetch_one(
            "SELECT status, attempt_count, attempt_count_known, lease_generation, "
            "recovery_count, legacy_status, legacy_claim_count, counter_migration_version "
            "FROM proactive_chat_jobs WHERE job_id = %s",
            (job_id,),
        )
        keys = (
            "status", "attempt_count", "attempt_count_known", "lease_generation",
            "recovery_count", "legacy_status", "legacy_claim_count",
            "counter_migration_version",
        )
        return dict(zip(keys, row, strict=True))

    def _outbound(self, delivery_id: str) -> dict:
        row = self._fetch_one(
            "SELECT status, attempt_count, attempt_count_known, lease_generation, "
            "recovery_count, legacy_status, legacy_claim_count, counter_migration_version "
            "FROM outbound_deliveries WHERE delivery_id = %s",
            (delivery_id,),
        )
        keys = (
            "status", "attempt_count", "attempt_count_known", "lease_generation",
            "recovery_count", "legacy_status", "legacy_claim_count",
            "counter_migration_version",
        )
        return dict(zip(keys, row, strict=True))

    def _versions(self) -> set[str]:
        rows = self._fetch("SELECT version FROM schema_migrations")
        return {str(row[0]) for row in rows}


class HappyPathMigrationTests(_MigrationTestCase):
    def test_migrates_legacy_rows_with_expected_mapping(self):
        result = self._migrate()

        self.assertEqual(result["mode"], "migrate")
        self.assertIn("mark_done", result["stages"])
        self.assertTrue(verify(self.url)["ok"])
        self.assertEqual(self._versions(), {A1_MIGRATION_VERSION})

        collecting = self._chat("turn_collecting")
        self.assertEqual(collecting["legacy_status"], "collecting")
        self.assertEqual(collecting["lease_generation"], 0)
        self.assertEqual(collecting["recovery_count"], 0)
        self.assertEqual(collecting["attempt_count"], 0)
        self.assertFalse(collecting["attempt_count_known"])

        queued = self._chat("turn_queued")
        self.assertEqual(queued["lease_generation"], 1)
        self.assertEqual(queued["legacy_claim_count"], 1)

        running = self._chat("turn_running")
        self.assertEqual(running["status"], "queued")
        self.assertEqual(running["recovery_count"], 1)
        self.assertEqual(running["lease_generation"], 3)
        self.assertEqual(running["attempt_count"], 0)
        self.assertFalse(running["attempt_count_known"])

        self.assertEqual(self._chat("turn_completed")["status"], "completed")
        self.assertEqual(self._chat("turn_failed")["status"], "failed")

        job_running = self._proactive("job_running")
        self.assertEqual(job_running["status"], "retry_wait")
        self.assertEqual(job_running["recovery_count"], 1)

        delivery_sending = self._outbound("d_sending")
        self.assertEqual(delivery_sending["status"], "unknown")
        self.assertEqual(delivery_sending["recovery_count"], 1)
        self.assertEqual(self._outbound("d_failed")["legacy_claim_count"], 5)

    def test_second_run_is_idempotent(self):
        self._migrate()
        before = self._fetch_one("SELECT count(*) FROM chat_turn_jobs")

        result = self._migrate()

        self.assertEqual(result["mode"], "already_migrated")
        self.assertEqual(self._versions(), {A1_MIGRATION_VERSION})
        self.assertEqual(self._fetch_one("SELECT count(*) FROM chat_turn_jobs"), before)
        self.assertEqual(self._chat("turn_running")["status"], "queued")

    def test_outbound_check_allows_unknown_after_migration(self):
        self._migrate()

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "INSERT INTO outbound_deliveries (delivery_id, turn_id, user_id, channel, "
                "reply_group_id, status) VALUES "
                "('d_new_unknown', 't', 'u', 'wechat', 'rg', 'unknown')"
            )


class InterruptionRecoveryTests(_MigrationTestCase):
    def test_resume_after_snapshot_interruption(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="snapshot")

        self.assertIn("a1_fencing_counters_v1_in_progress", self._versions())
        self.assertEqual(self._chat("turn_running")["counter_migration_version"], 1)
        self.assertEqual(self._chat("turn_running")["status"], "running")

        self._migrate()
        self.assertEqual(self._chat("turn_running")["status"], "queued")
        self.assertEqual(self._versions(), {A1_MIGRATION_VERSION})

    def test_resume_after_backfill_interruption(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="backfill")

        backfilled = self._chat("turn_running")
        self.assertEqual(backfilled["counter_migration_version"], 2)
        self.assertEqual(backfilled["attempt_count"], 0)
        self.assertEqual(backfilled["lease_generation"], 3)

        self._migrate()
        self.assertEqual(self._chat("turn_running")["counter_migration_version"], 3)

    def test_resume_after_converge_interruption(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="converge")

        converged = self._chat("turn_running")
        self.assertEqual(converged["counter_migration_version"], 3)
        self.assertEqual(converged["status"], "queued")
        self.assertNotIn(A1_MIGRATION_VERSION, self._versions())
        self.assertTrue(migration_in_progress(self.url))

        self._migrate()
        self.assertEqual(self._versions(), {A1_MIGRATION_VERSION})
        self.assertFalse(migration_in_progress(self.url))


class RollbackTests(_MigrationTestCase):
    def test_rollback_restores_legacy_counts_and_states(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="backfill")

        stats = run_rollback(self.url, rehearsal=True, service_stopped=True)

        self.assertEqual(stats["mode"], "rollback")
        running = self._chat("turn_running")
        self.assertEqual(running["attempt_count"], 3)
        self.assertEqual(running["status"], "running")
        self.assertFalse(running["attempt_count_known"])
        self.assertEqual(running["lease_generation"], 0)
        self.assertEqual(running["recovery_count"], 0)
        self.assertIsNone(running["legacy_status"])
        self.assertEqual(running["counter_migration_version"], 0)
        lease = self._fetch_one(
            "SELECT lease_expires_at FROM chat_turn_jobs WHERE turn_id = 'turn_running'"
        )[0]
        self.assertIsNotNone(lease)
        self.assertFalse(migration_in_progress(self.url))
        self.assertEqual(self._versions(), set())
        self.assertEqual(
            self._fetch_one("SELECT count(*) FROM a1_migration_state")[0], 0
        )

        # 回滚后可重新完整迁移。
        self._migrate()
        self.assertEqual(self._chat("turn_running")["status"], "queued")

    def test_rollback_is_refused_after_completion_marker(self):
        self._migrate()
        with self.assertRaises(MigrationBlocked):
            run_rollback(self.url, rehearsal=True, service_stopped=True)

    def test_rollback_requires_service_stopped(self):
        with self.assertRaises(MigrationError):
            run_rollback(self.url, rehearsal=True, service_stopped=False)

    def test_rollback_refuses_new_code_rows(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="add_columns")

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "INSERT INTO chat_turn_jobs (turn_id, user_id, conversation_id, channel, "
                "status, attempt_count, counter_migration_version, attempt_count_known) "
                "VALUES ('turn_new_code', 'u_a1', 'conv_a1', 'app_chat', 'queued', 2, 3, TRUE)"
            )

        with self.assertRaises(MigrationBlocked):
            run_rollback(self.url, rehearsal=True, service_stopped=True)

        state = self._fetch_one(
            "SELECT attempt_count, lease_generation FROM chat_turn_jobs "
            "WHERE turn_id = 'turn_new_code'"
        )
        self.assertEqual(tuple(state), (2, 0))

    def test_rollback_after_converge_restores_recoverable_lease(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="converge")

        run_rollback(self.url, rehearsal=True, service_stopped=True)

        for table, where in (
            ("chat_turn_jobs", "turn_id = 'turn_running'"),
            ("proactive_chat_jobs", "job_id = 'job_running'"),
        ):
            row = self._fetch_one(
                f"SELECT status, lease_expires_at IS NOT NULL, "
                f"lease_expires_at < NOW() FROM {table} WHERE {where}"
            )
            self.assertEqual(row[0], "running", table)
            self.assertTrue(row[1], f"{table}: lease must exist")
            self.assertTrue(row[2], f"{table}: lease must be expired")

    def test_rollback_waits_for_migration_lock(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="backfill")

        lock_conn = psycopg.connect(self.url, autocommit=True)
        lock_conn.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_KEY,))
        outcome: dict[str, object] = {}

        def worker() -> None:
            try:
                run_rollback(self.url, rehearsal=True, service_stopped=True)
                outcome["ok"] = True
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(0.5)
        self.assertTrue(thread.is_alive(), "rollback must wait for migration lock")

        lock_conn.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_KEY,))
        lock_conn.close()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome)


class PreflightTests(_MigrationTestCase):
    def test_valid_lease_blocks_migration_without_wait(self):
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() + INTERVAL '10 minutes' "
                "WHERE turn_id = 'turn_running'"
            )

        with self.assertRaises(MigrationDrainTimeout):
            self._migrate(max_drain_wait=0)

        # 未进入 add_columns/snapshot：旧列保持原值，窗口标记已写入。
        legacy_row = self._fetch_one(
            "SELECT attempt_count FROM chat_turn_jobs WHERE turn_id = 'turn_running'"
        )
        self.assertEqual(legacy_row[0], 3)
        self.assertTrue(migration_in_progress(self.url))

    def test_expired_lease_is_migrated(self):
        result = self._migrate()

        self.assertEqual(result["in_flight_expired"], 3)
        self.assertEqual(self._chat("turn_running")["status"], "queued")

    def test_new_code_rows_block_migration(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="add_columns")

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "INSERT INTO chat_turn_jobs (turn_id, user_id, conversation_id, channel, "
                "status, attempt_count, counter_migration_version, attempt_count_known) "
                "VALUES ('turn_new_code', 'u_a1', 'conv_a1', 'app_chat', 'queued', 1, 3, TRUE)"
            )

        with self.assertRaises(MigrationBlocked):
            self._migrate()

    def test_in_progress_blocks_startup(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="snapshot")

        with (
            psycopg.connect(self.url) as conn,
            conn.cursor() as cursor,
            self.assertRaises(MigrationInProgressError),
        ):
            prepare_schema_startup(cursor)

        self._migrate()
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            self.assertEqual(prepare_schema_startup(cursor), "migrated")

    def test_migration_keeps_duplicate_schedule_times_unique(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO proactive_chat_jobs (job_id, schedule_id, user_id, "
                "scheduled_for, status, attempt_count, lease_expires_at) VALUES "
                "('job_dup_a', 'sched_dup', 'u_a1', NOW() - INTERVAL '2 minutes', "
                "'running', 1, NOW() - INTERVAL '1 minute')"
            )
            conn.execute(
                "INSERT INTO proactive_chat_jobs (job_id, schedule_id, user_id, "
                "scheduled_for, status, attempt_count, lease_expires_at) VALUES "
                "('job_dup_b', 'sched_dup', 'u_a1', NOW() - INTERVAL '1 minute', "
                "'running', 1, NOW() - INTERVAL '1 minute')"
            )

        result = self._migrate()

        self.assertIn("converge", result["stages"])
        rows = self._fetch(
            "SELECT job_id, status, scheduled_for FROM proactive_chat_jobs "
            "WHERE schedule_id = 'sched_dup' ORDER BY job_id"
        )
        self.assertEqual([row[1] for row in rows], ["retry_wait", "retry_wait"])
        self.assertNotEqual(rows[0][2], rows[1][2])
        self.assertTrue(verify(self.url)["ok"])

    def test_row_count_drift_within_first_run_is_rejected(self):
        original = migration_module._stage_converge

        def converge_and_delete(url, stats):
            original(url, stats)
            with psycopg.connect(url) as conn:
                conn.execute(
                    "DELETE FROM chat_turn_jobs WHERE turn_id = 'turn_failed'"
                )

        with (
            mock.patch.object(
                migration_module, "_stage_converge", converge_and_delete
            ),
            self.assertRaises(SchemaStructureMismatchError),
        ):
            self._migrate()

        self.assertNotIn(A1_MIGRATION_VERSION, self._versions())
        self.assertTrue(migration_in_progress(self.url))

    def test_row_count_drift_blocks_marker_on_first_run_and_retry(self):
        with self.assertRaises(MigrationStopped):
            self._migrate(stop_after="converge")

        baseline = self._fetch_one(
            "SELECT state_value FROM a1_migration_state "
            "WHERE state_key = 'a1_fencing_counters_v1_row_baseline'"
        )
        self.assertIsNotNone(baseline)

        with psycopg.connect(self.url) as conn:
            conn.execute("DELETE FROM chat_turn_jobs WHERE turn_id = 'turn_failed'")

        for _ in range(2):
            with self.assertRaises(SchemaStructureMismatchError):
                self._migrate()
            self.assertNotIn(A1_MIGRATION_VERSION, self._versions())
            self.assertTrue(migration_in_progress(self.url))


if __name__ == "__main__":
    unittest.main()
