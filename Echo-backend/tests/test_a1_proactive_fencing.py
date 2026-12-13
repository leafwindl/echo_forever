# ruff: noqa: ARG002
"""A1-4 Proactive 全链路 Fencing 集成测试（隔离 PostgreSQL）。

运行方式（不连接生产库）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a1_proactive_fencing.py -q

覆盖：claim 只 +generation、旧 generation/过期租约拒绝、崩溃不消耗
attempt_count、恢复上限、业务失败计数、让位不计数、persist_delivery
锁等待与时钟偏差。
"""

from __future__ import annotations

import os
import threading
import time
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from unittest import mock

import db.postgres_connection as postgres_connection
import psycopg
from db.postgres_schema import init_db
from features.proactive_chat.domain.entities import ProactiveChatPreferences
from features.proactive_chat.infrastructure import postgres_repository as proactive_module
from features.proactive_chat.infrastructure.postgres_repository import (
    PostgresProactiveChatRepository,
)

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")
_REAL_DATETIME = datetime


class _SlowDatetime(_REAL_DATETIME):
    """模拟 Worker 时钟落后 PostgreSQL 500ms。"""

    @classmethod
    def now(cls, tz=None):
        return _REAL_DATETIME.now(tz) - timedelta(milliseconds=500)


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


def _preferences(user_id: str) -> ProactiveChatPreferences:
    return ProactiveChatPreferences(
        user_id=user_id,
        enabled=True,
        allow_echo_scheduling=True,
        allow_spontaneous_chat=True,
        timezone="Asia/Shanghai",
        quiet_start=dtime(23, 0),
        quiet_end=dtime(7, 0),
        explicit_reminder_quiet_policy="defer",
        notification_preview=False,
    )


class _FencingTestCase(unittest.TestCase):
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
        self.dbname = f"a1_test_pro_{uuid.uuid4().hex[:12]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        self._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: self.url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        init_db(self.url)
        self.repo = PostgresProactiveChatRepository()

    def tearDown(self):
        postgres_connection.get_database_url = self._original_get_database_url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    # ---------- helpers ----------

    def _insert_job(
        self,
        job_id: str,
        *,
        status: str = "pending",
        attempt_count: int = 0,
        max_attempts: int = 2,
        max_recoveries: int = 5,
        lease_seconds: int | None = None,
        schedule_id: str | None = None,
        goal_id: str | None = None,
    ) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO proactive_chat_jobs (
                    job_id, schedule_id, goal_id, user_id, conversation_id, scheduled_for,
                    status, attempt_count, max_attempts, max_recoveries,
                    attempt_count_known, counter_migration_version
                ) VALUES (
                    %s, %s, %s, 'u_a1', 'conv_a1', NOW() - INTERVAL '1 second',
                    %s, %s, %s, %s, TRUE, 3
                )
                """,
                (
                    job_id,
                    schedule_id,
                    goal_id,
                    status,
                    attempt_count,
                    max_attempts,
                    max_recoveries,
                ),
            )
            if lease_seconds is not None:
                conn.execute(
                    "UPDATE proactive_chat_jobs SET lease_expires_at = "
                    "NOW() + (%s * INTERVAL '1 second') WHERE job_id = %s",
                    (lease_seconds, job_id),
                )

    def _row(self, job_id: str) -> dict:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, attempt_count, attempt_count_known, lease_generation, "
                "recovery_count, error_code FROM proactive_chat_jobs WHERE job_id = %s",
                (job_id,),
            )
            row = cursor.fetchone()
        keys = (
            "status", "attempt_count", "attempt_count_known", "lease_generation",
            "recovery_count", "error_code",
        )
        return dict(zip(keys, row, strict=True))

    def _expire_lease(self, job_id: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE proactive_chat_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE job_id = %s",
                (job_id,),
            )

    def _insert_goal(self, goal_id: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO proactive_goals (goal_id, user_id, trigger_type, intent)
                VALUES (%s, 'u_a1', 'manual', '问问近况')
                """,
                (goal_id,),
            )

    def _goal_status(self, goal_id: str) -> str:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM proactive_goals WHERE goal_id = %s",
                (goal_id,),
            )
            return str(cursor.fetchone()[0])

    def _messages(self) -> int:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM chat_messages WHERE user_id = 'u_a1'")
            return int(cursor.fetchone()[0])


class ClaimAndOwnerTests(_FencingTestCase):
    def test_claim_only_bumps_generation(self):
        self._insert_job("job_claim")

        claimed = self.repo.claim_due_job(300, "run_a1")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.lease_generation, 1)
        self.assertEqual(claimed.attempt_count, 0)

    def test_owner_state_detects_generation_and_expired_lease(self):
        self._insert_job("job_owner")
        claimed = self.repo.claim_due_job(300, "run_owner")

        self.assertIsNone(
            self.repo.job_run_owner_state(
                "job_owner", "run_owner", claimed.lease_generation
            )
        )
        self.assertEqual(
            self.repo.job_run_owner_state(
                "job_owner", "run_owner", claimed.lease_generation + 1
            ),
            "owner_reassigned",
        )
        self._expire_lease("job_owner")
        self.assertEqual(
            self.repo.job_run_owner_state(
                "job_owner", "run_owner", claimed.lease_generation
            ),
            "owner_lease_expired",
        )


class StaleGenerationWriteTests(_FencingTestCase):
    def test_old_generation_cannot_suppress_defer_or_fail(self):
        self._insert_job("job_stale")
        old_job = self.repo.claim_due_job(300, "run_old")
        self._expire_lease("job_stale")
        new_job = self.repo.claim_due_job(300, "run_new")
        self.assertEqual(new_job.lease_generation, 2)

        self.assertFalse(
            self.repo.suppress_job("job_stale", "old", old_job.lease_generation)
        )
        self.assertFalse(
            self.repo.defer_job_to(
                "job_stale",
                datetime.now(UTC) + timedelta(seconds=10),
                "old",
                old_job.lease_generation,
            )
        )
        self.assertFalse(self.repo.fail_job(old_job, "old_worker"))
        self.assertEqual(self._row("job_stale")["status"], "running")

        self.assertTrue(
            self.repo.suppress_job("job_stale", "new", new_job.lease_generation)
        )
        row = self._row("job_stale")
        self.assertEqual(row["status"], "suppressed")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])

    def test_expired_lease_rejects_writes_before_reclaim(self):
        self._insert_job("job_lease")
        job = self.repo.claim_due_job(300, "run_lease")
        self._expire_lease("job_lease")

        self.assertFalse(
            self.repo.suppress_job("job_lease", "late", job.lease_generation)
        )
        self.assertFalse(
            self.repo.defer_job_to(
                "job_lease",
                datetime.now(UTC) + timedelta(seconds=10),
                "late",
                job.lease_generation,
            )
        )
        self.assertFalse(self.repo.fail_job(job, "late"))
        self.assertEqual(self._row("job_lease")["status"], "running")

    def test_stale_generation_cannot_write_goal_terminal_state(self):
        self._insert_goal("goal_stale")
        self._insert_job("job_goal_stale", goal_id="goal_stale")
        old_job = self.repo.claim_due_job(300, "run_old")
        self._expire_lease("job_goal_stale")
        new_job = self.repo.claim_due_job(300, "run_new")

        self.assertFalse(
            self.repo.complete_goal_job(
                old_job, goal_id="goal_stale", result_status="success"
            )
        )
        self.assertFalse(
            self.repo.fail_goal_job(
                old_job, goal_id="goal_stale", error_code="late"
            )
        )
        self.assertFalse(
            self.repo.suppress_goal_job(
                old_job, goal_id="goal_stale", reason="late"
            )
        )
        self.assertEqual(self._goal_status("goal_stale"), "pending")

        self.assertTrue(
            self.repo.complete_goal_job(
                new_job, goal_id="goal_stale", result_status="success"
            )
        )
        self.assertEqual(self._goal_status("goal_stale"), "reported")
        self.assertEqual(self._row("job_goal_stale")["status"], "succeeded")

    def test_expired_lease_rejects_goal_write_before_reclaim(self):
        self._insert_goal("goal_lease")
        self._insert_job("job_goal_lease", goal_id="goal_lease")
        job = self.repo.claim_due_job(300, "run_lease")
        self._expire_lease("job_goal_lease")

        self.assertFalse(
            self.repo.complete_goal_job(
                job, goal_id="goal_lease", result_status="success"
            )
        )
        self.assertFalse(
            self.repo.fail_goal_job(job, goal_id="goal_lease", error_code="late")
        )
        self.assertFalse(
            self.repo.suppress_goal_job(
                job, goal_id="goal_lease", reason="late"
            )
        )
        self.assertEqual(self._goal_status("goal_lease"), "pending")

    def test_recovered_but_unclaimed_goal_job_cannot_settle_goal(self):
        self._insert_goal("goal_recovered")
        self._insert_job("job_goal_recovered", goal_id="goal_recovered")
        old_job = self.repo.claim_due_job(300, "run_old")
        self.assertTrue(
            self.repo.defer_job_to(
                "job_goal_recovered",
                datetime.now(UTC) + timedelta(seconds=30),
                "quiet_hours",
                old_job.lease_generation,
            )
        )

        self.assertFalse(
            self.repo.complete_goal_job(
                old_job, goal_id="goal_recovered", result_status="success"
            )
        )
        self.assertFalse(
            self.repo.fail_goal_job(
                old_job, goal_id="goal_recovered", error_code="late"
            )
        )
        self.assertEqual(self._goal_status("goal_recovered"), "pending")
        self.assertEqual(
            self._row("job_goal_recovered")["status"], "pending"
        )


class RecoveryAndBudgetTests(_FencingTestCase):
    def test_crash_recovery_does_not_consume_attempt_count(self):
        self._insert_job("job_crash")
        self.repo.claim_due_job(300, "run_first")
        self._expire_lease("job_crash")

        second = self.repo.claim_due_job(300, "run_second")

        self.assertIsNotNone(second)
        self.assertEqual(second.lease_generation, 2)
        row = self._row("job_crash")
        self.assertEqual(row["recovery_count"], 1)
        self.assertEqual(row["attempt_count"], 0)

    def test_recovery_limit_fails_job(self):
        self._insert_job("job_recovery", max_recoveries=1)
        self.repo.claim_due_job(300, "run_r1")
        self._expire_lease("job_recovery")

        self.assertIsNone(self.repo.claim_due_job(300, "run_r2"))

        row = self._row("job_recovery")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "recovery_exhausted")
        self.assertEqual(row["attempt_count"], 0)

    def test_business_failure_consumes_attempt_count(self):
        self._insert_job("job_fail", max_attempts=2)
        first = self.repo.claim_due_job(300, "run_f1")
        self.assertTrue(self.repo.fail_job(first, "provider_timeout"))

        row = self._row("job_fail")
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE proactive_chat_jobs SET scheduled_for = NOW() - INTERVAL '1 second' "
                "WHERE job_id = 'job_fail'"
            )
        second = self.repo.claim_due_job(300, "run_f2")
        self.assertIsNotNone(second)
        self.assertTrue(self.repo.fail_job(second, "provider_timeout"))

        row = self._row("job_fail")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempt_count"], 2)

    def test_defer_does_not_consume_attempt_count(self):
        self._insert_job("job_defer")
        job = self.repo.claim_due_job(300, "run_defer")

        self.assertTrue(
            self.repo.defer_job_to(
                "job_defer",
                datetime.now(UTC) + timedelta(seconds=5),
                "quiet_hours",
                job.lease_generation,
            )
        )

        row = self._row("job_defer")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempt_count"], 0)

    def test_exhausted_pending_job_is_converged_instead_of_claimed(self):
        self._insert_job("job_exhausted", attempt_count=2, max_attempts=2)

        self.assertIsNone(self.repo.claim_due_job(300, "run_never"))

        row = self._row("job_exhausted")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "attempt_exhausted")


class PersistDeliveryTests(_FencingTestCase):
    def test_persist_delivery_increments_attempt_and_succeeds(self):
        self._insert_job("job_persist")
        job = self.repo.claim_due_job(300, "run_persist")

        messages = self.repo.persist_delivery(
            job=job,
            preference=_preferences("u_a1"),
            schedule=None,
            conversation_id="conv_a1",
            reply_segments=("hello",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id="run_persist",
        )

        self.assertEqual(len(messages), 1)
        row = self._row("job_persist")
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])

    def test_stale_generation_cannot_persist_delivery(self):
        self._insert_job("job_persist_stale")
        old_job = self.repo.claim_due_job(300, "run_old")
        self._expire_lease("job_persist_stale")
        self.repo.claim_due_job(300, "run_new")
        before = self._messages()

        messages = self.repo.persist_delivery(
            job=old_job,
            preference=_preferences("u_a1"),
            schedule=None,
            conversation_id="conv_a1",
            reply_segments=("late",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id="run_old",
        )

        self.assertEqual(messages, [])
        self.assertEqual(self._messages(), before)

    def test_stale_generation_cannot_persist_goal_delivery(self):
        self._insert_goal("goal_persist_stale")
        self._insert_job("job_persist_goal", goal_id="goal_persist_stale")
        old_job = self.repo.claim_due_job(300, "run_old")
        self._expire_lease("job_persist_goal")
        self.repo.claim_due_job(300, "run_new")
        before = self._messages()

        messages = self.repo.persist_delivery(
            job=old_job,
            preference=_preferences("u_a1"),
            schedule=None,
            conversation_id="conv_a1",
            reply_segments=("late",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id="run_old",
            goal_result_status="success",
        )

        self.assertEqual(messages, [])
        self.assertEqual(self._messages(), before)
        self.assertEqual(self._goal_status("goal_persist_stale"), "pending")

    def test_goal_failure_consumes_one_attempt(self):
        self._insert_goal("goal_fail")
        self._insert_job("job_goal_fail", goal_id="goal_fail", max_attempts=2)
        job = self.repo.claim_due_job(300, "run_fail")

        self.assertTrue(
            self.repo.fail_goal_job(
                job, goal_id="goal_fail", error_code="provider_timeout"
            )
        )

        row = self._row("job_goal_fail")
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(row["attempt_count"], 1)
        self.assertEqual(self._goal_status("goal_fail"), "pending")

    def test_goal_failure_exhausts_budget_marks_both_failed(self):
        self._insert_goal("goal_fail_end")
        self._insert_job("job_goal_fail_end", goal_id="goal_fail_end", max_attempts=2)
        first = self.repo.claim_due_job(300, "run_end_1")
        self.assertTrue(
            self.repo.fail_goal_job(
                first, goal_id="goal_fail_end", error_code="provider_timeout"
            )
        )
        second = self.repo.claim_due_job(300, "run_end_2")
        self.assertEqual(second.lease_generation, first.lease_generation + 1)
        self.assertTrue(
            self.repo.fail_goal_job(
                second, goal_id="goal_fail_end", error_code="provider_timeout"
            )
        )

        row = self._row("job_goal_fail_end")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempt_count"], 2)
        self.assertEqual(self._goal_status("goal_fail_end"), "failed")

    def test_retry_after_goal_failure_delivers_once(self):
        self._insert_goal("goal_retry")
        self._insert_job("job_goal_retry", goal_id="goal_retry", max_attempts=2)
        first = self.repo.claim_due_job(300, "run_retry_1")
        self.assertTrue(
            self.repo.fail_goal_job(
                first, goal_id="goal_retry", error_code="provider_timeout"
            )
        )
        self.assertEqual(self._goal_status("goal_retry"), "pending")

        second = self.repo.claim_due_job(300, "run_retry_2")
        messages = self.repo.persist_delivery(
            job=second,
            preference=_preferences("u_a1"),
            schedule=None,
            conversation_id="conv_a1",
            reply_segments=("hello",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id="run_retry_2",
            goal_result_status="success",
        )

        self.assertEqual(len(messages), 1)
        row = self._row("job_goal_retry")
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["attempt_count"], 2)
        self.assertEqual(self._goal_status("goal_retry"), "reported")

        late = self.repo.persist_delivery(
            job=first,
            preference=_preferences("u_a1"),
            schedule=None,
            conversation_id="conv_a1",
            reply_segments=("late",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id="run_retry_1",
            goal_result_status="success",
        )
        self.assertEqual(late, [])
        self.assertEqual(self._messages(), 1)

    def test_expired_lease_cannot_persist_delivery(self):
        self._insert_job("job_persist_lease")
        job = self.repo.claim_due_job(300, "run_lease")
        self._expire_lease("job_persist_lease")
        before = self._messages()

        messages = self.repo.persist_delivery(
            job=job,
            preference=_preferences("u_a1"),
            schedule=None,
            conversation_id="conv_a1",
            reply_segments=("late",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id="run_lease",
        )

        self.assertEqual(messages, [])
        self.assertEqual(self._messages(), before)


class LockAndClockWaitTests(_FencingTestCase):
    def _run_with_held_lock(self, lock_sql, params, action) -> dict:
        holder = psycopg.connect(self.url)
        try:
            with holder.cursor() as cursor:
                cursor.execute(lock_sql, params)
            result: dict = {}

            def worker() -> None:
                try:
                    result["value"] = action()
                except Exception as exc:  # noqa: BLE001
                    result["error"] = exc

            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(1.2)
            holder.commit()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            return result
        finally:
            holder.close()

    def test_fail_job_rejects_under_clock_skew(self):
        self._insert_job("job_skew_fail")
        job = self.repo.claim_due_job(1, "run_skew_fail")

        with mock.patch.object(proactive_module, "datetime", _SlowDatetime):
            result = self._run_with_held_lock(
                "SELECT 1 FROM proactive_chat_jobs WHERE job_id = %s FOR UPDATE",
                ("job_skew_fail",),
                lambda: self.repo.fail_job(job, "late"),
            )

        self.assertFalse(result.get("value"))
        self.assertNotIn("error", result)
        row = self._row("job_skew_fail")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["attempt_count"], 0)

    def test_suppress_job_rejects_under_clock_skew(self):
        self._insert_job("job_skew_suppress")
        job = self.repo.claim_due_job(1, "run_skew_suppress")

        with mock.patch.object(proactive_module, "datetime", _SlowDatetime):
            result = self._run_with_held_lock(
                "SELECT 1 FROM proactive_chat_jobs WHERE job_id = %s FOR UPDATE",
                ("job_skew_suppress",),
                lambda: self.repo.suppress_job(
                    "job_skew_suppress", "late", job.lease_generation
                ),
            )

        self.assertFalse(result.get("value"))
        self.assertNotIn("error", result)
        self.assertEqual(self._row("job_skew_suppress")["status"], "running")

    def test_persist_delivery_rejects_under_clock_skew(self):
        self._insert_job("job_skew_persist")
        job = self.repo.claim_due_job(1, "run_skew_persist")
        before = self._messages()

        with mock.patch.object(proactive_module, "datetime", _SlowDatetime):
            result = self._run_with_held_lock(
                "SELECT 1 FROM proactive_chat_jobs WHERE job_id = %s FOR UPDATE",
                ("job_skew_persist",),
                lambda: self.repo.persist_delivery(
                    job=job,
                    preference=_preferences("u_a1"),
                    schedule=None,
                    conversation_id="conv_a1",
                    reply_segments=("late",),
                    content_parts=(),
                    sticker_placement="after_text",
                    agent_turn_id="run_skew_persist",
                ),
            )

        self.assertIn("error", result)
        self.assertIsInstance(result["error"], RuntimeError)
        self.assertEqual(self._messages(), before)


class UserAuthorityTests(_FencingTestCase):
    """A1-15：用户删除 schedule 不校验 generation，旧 Worker 不能覆盖其结果。"""

    def _insert_schedule(self, schedule_id: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO chat_schedules (
                    schedule_id, user_id, created_by, schedule_type, intent, next_run_at
                ) VALUES (%s, 'u_a1', 'user_request', 'once', 'test', NOW())
                """,
                (schedule_id,),
            )

    def _schedule_count(self, schedule_id: str) -> int:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM chat_schedules WHERE schedule_id = %s",
                (schedule_id,),
            )
            return int(cursor.fetchone()[0])

    def test_delete_schedule_suppresses_live_job_and_blocks_old_worker(self):
        self._insert_schedule("sch_del")
        self._insert_job("job_del", status="pending", schedule_id="sch_del")
        job = self.repo.claim_due_job(300, "run_old")
        self.assertIsNotNone(job)
        self.assertEqual(job.lease_generation, 1)

        self.assertTrue(self.repo.delete_schedule("u_a1", "sch_del"))

        row = self._row("job_del")
        self.assertEqual(row["status"], "suppressed")
        self.assertEqual(row["error_code"], "schedule_deleted")
        self.assertEqual(self._schedule_count("sch_del"), 0)

        self.assertFalse(
            self.repo.suppress_job("job_del", "old", job.lease_generation)
        )
        self.assertFalse(
            self.repo.defer_job_to(
                "job_del",
                datetime.now(UTC) + timedelta(seconds=10),
                "old",
                job.lease_generation,
            )
        )
        self.assertFalse(self.repo.fail_job(job, "old_worker"))
        self.assertIsNone(self.repo.claim_due_job(300, "run_late"))
        self.assertEqual(self._row("job_del")["status"], "suppressed")

    def test_delete_schedule_suppresses_retry_wait_job(self):
        self._insert_schedule("sch_retry")
        self._insert_job("job_retry", status="retry_wait", schedule_id="sch_retry")

        self.assertTrue(self.repo.delete_schedule("u_a1", "sch_retry"))

        self.assertEqual(self._row("job_retry")["status"], "suppressed")
        self.assertEqual(self._schedule_count("sch_retry"), 0)


if __name__ == "__main__":
    unittest.main()
