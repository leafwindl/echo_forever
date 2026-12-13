# ruff: noqa: ARG002
"""A1-3 Chat 全链路 Fencing 集成测试（隔离 PostgreSQL）。

运行方式（不连接生产库）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a1_chat_fencing.py -q

覆盖：claim 只 +generation、旧 generation/过期租约写回拒绝、崩溃不消耗
attempt_count、恢复上限、业务失败计数、让位不计数、投递 fencing。
"""

from __future__ import annotations

import os
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta
from unittest import mock

import db.postgres_connection as postgres_connection
import psycopg
from db.postgres_schema import init_db
from features.chat.domain.entities import (
    ChatDeliveryPresentation,
    PreparedChatReply,
)
from features.chat.infrastructure import async_postgres_repository
from features.chat.infrastructure import postgres_repositories
from features.chat.infrastructure.async_postgres_repository import (
    PostgresAsyncChatRepository,
)

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


def _presentation() -> ChatDeliveryPresentation:
    return ChatDeliveryPresentation(
        agent_elapsed_ms=1,
        initial_delay_ms=0,
        message_delays_ms=(0,),
    )


def _reply(run_id: str, text: str = "ok") -> PreparedChatReply:
    return PreparedChatReply(reply=text, reply_segments=(text,), run_id=run_id)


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
        self.dbname = f"a1_test_chat_{uuid.uuid4().hex[:12]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        self._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: self.url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        init_db(self.url)
        self.repo = PostgresAsyncChatRepository()

    def tearDown(self):
        postgres_connection.get_database_url = self._original_get_database_url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    # ---------- helpers ----------

    def _insert_turn(
        self,
        turn_id: str,
        *,
        status: str = "queued",
        attempt_count: int = 0,
        max_attempts: int = 2,
        max_recoveries: int = 5,
        lease_seconds: int | None = None,
        conversation_id: str = "conv_a1",
        channel: str = "app_chat",
    ) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count, max_attempts,
                    max_recoveries, attempt_count_known, counter_migration_version
                ) VALUES (
                    %s, 'u_a1', %s, %s, %s, 1, 1,
                    NOW() - INTERVAL '1 second', NOW() + INTERVAL '10 seconds',
                    %s, %s, %s, TRUE, 3
                )
                """,
                (
                    turn_id,
                    conversation_id,
                    channel,
                    status,
                    attempt_count,
                    max_attempts,
                    max_recoveries,
                ),
            )
            if lease_seconds is not None:
                conn.execute(
                    "UPDATE chat_turn_jobs SET lease_expires_at = "
                    "NOW() + (%s * INTERVAL '1 second') WHERE turn_id = %s",
                    (lease_seconds, turn_id),
                )

    def _insert_delivery(
        self,
        delivery_id: str,
        *,
        turn_id: str,
        attempt_count: int = 0,
        max_attempts: int = 5,
        status: str = "pending",
    ) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO outbound_deliveries (
                    delivery_id, turn_id, user_id, channel, reply_group_id,
                    status, attempt_count, max_attempts, attempt_count_known,
                    counter_migration_version
                ) VALUES (%s, %s, 'u_a1', 'wechat', 'rg_a1', %s, %s, %s, TRUE, 3)
                """,
                (delivery_id, turn_id, status, attempt_count, max_attempts),
            )

    def _row(self, turn_id: str) -> dict:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, attempt_count, attempt_count_known, lease_generation, "
                "recovery_count, error_code FROM chat_turn_jobs WHERE turn_id = %s",
                (turn_id,),
            )
            row = cursor.fetchone()
        keys = (
            "status", "attempt_count", "attempt_count_known", "lease_generation",
            "recovery_count", "error_code",
        )
        return dict(zip(keys, row, strict=True))

    def _expire_lease(self, turn_id: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (turn_id,),
            )

    def _delivery_row(self, delivery_id: str) -> dict:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, attempt_count, attempt_count_known, lease_generation "
                "FROM outbound_deliveries WHERE delivery_id = %s",
                (delivery_id,),
            )
            row = cursor.fetchone()
        keys = ("status", "attempt_count", "attempt_count_known", "lease_generation")
        return dict(zip(keys, row, strict=True))


class ClaimAndOwnerTests(_FencingTestCase):
    def test_claim_only_bumps_generation(self):
        self._insert_turn("turn_claim")

        claimed = self.repo.claim_due_turn(300, "run_a1")

        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.lease_generation, 1)
        self.assertEqual(claimed.attempt_count, 0)
        row = self._row("turn_claim")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["lease_generation"], 1)
        self.assertEqual(row["attempt_count"], 0)

    def test_owner_state_detects_generation_and_expired_lease(self):
        self._insert_turn("turn_owner")
        claimed = self.repo.claim_due_turn(300, "run_owner")
        self.assertIsNone(
            self.repo.turn_run_owner_state("turn_owner", "run_owner", claimed.lease_generation)
        )
        self.assertEqual(
            self.repo.turn_run_owner_state(
                "turn_owner", "run_owner", claimed.lease_generation + 1
            ),
            "owner_reassigned",
        )
        self.assertEqual(
            self.repo.turn_run_owner_state("turn_owner", "run_other", claimed.lease_generation),
            "owner_reassigned",
        )
        self._expire_lease("turn_owner")
        self.assertEqual(
            self.repo.turn_run_owner_state("turn_owner", "run_owner", claimed.lease_generation),
            "owner_lease_expired",
        )


class StaleGenerationWriteTests(_FencingTestCase):
    def test_old_generation_cannot_complete_fail_or_reschedule(self):
        self._insert_turn("turn_stale")
        old_turn = self.repo.claim_due_turn(300, "run_old")
        self.assertIsNotNone(old_turn)

        self._expire_lease("turn_stale")
        new_turn = self.repo.claim_due_turn(300, "run_new")
        self.assertIsNotNone(new_turn)
        self.assertEqual(new_turn.lease_generation, 2)

        self.assertIsNone(
            self.repo.complete_turn(old_turn, _reply("run_old"), _presentation())
        )
        self.assertFalse(self.repo.fail_turn("turn_stale", "old_worker", old_turn.lease_generation))
        self.assertFalse(
            self.repo.reschedule_turn("turn_stale", 250, old_turn.lease_generation)
        )
        self.assertEqual(self._row("turn_stale")["status"], "running")

        group = self.repo.complete_turn(new_turn, _reply("run_new"), _presentation())
        self.assertIsNotNone(group)
        row = self._row("turn_stale")
        self.assertEqual(row["status"], "completed")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])

    def test_expired_lease_rejects_writes_before_reclaim(self):
        self._insert_turn("turn_lease")
        turn = self.repo.claim_due_turn(300, "run_lease")
        self.assertIsNotNone(turn)
        self._expire_lease("turn_lease")

        # generation 仍然匹配，但租约已失效：所有 owner 回写必须被拒。
        self.assertIsNone(self.repo.complete_turn(turn, _reply("run_lease"), _presentation()))
        self.assertFalse(self.repo.fail_turn("turn_lease", "late", turn.lease_generation))
        self.assertFalse(self.repo.reschedule_turn("turn_lease", 250, turn.lease_generation))
        self.assertEqual(self._row("turn_lease")["status"], "running")


class RecoveryAndBudgetTests(_FencingTestCase):
    def test_crash_recovery_does_not_consume_attempt_count(self):
        self._insert_turn("turn_crash")
        self.repo.claim_due_turn(300, "run_first")
        self._expire_lease("turn_crash")

        second = self.repo.claim_due_turn(300, "run_second")

        self.assertIsNotNone(second)
        self.assertEqual(second.lease_generation, 2)
        row = self._row("turn_crash")
        self.assertEqual(row["recovery_count"], 1)
        self.assertEqual(row["attempt_count"], 0)
        self.assertTrue(row["attempt_count_known"])

    def test_recovery_limit_fails_turn(self):
        self._insert_turn("turn_recovery", max_recoveries=1)
        self.repo.claim_due_turn(300, "run_r1")
        self._expire_lease("turn_recovery")

        self.assertIsNone(self.repo.claim_due_turn(300, "run_r2"))

        row = self._row("turn_recovery")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error_code"], "recovery_exhausted")
        self.assertEqual(row["attempt_count"], 0)

    def test_business_failure_consumes_attempt_count(self):
        self._insert_turn("turn_fail")
        turn = self.repo.claim_due_turn(300, "run_fail")
        self.assertIsNotNone(turn)

        self.assertTrue(self.repo.fail_turn("turn_fail", "provider_timeout", turn.lease_generation))

        row = self._row("turn_fail")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])

    def test_reschedule_does_not_consume_attempt_count(self):
        self._insert_turn("turn_resched")
        turn = self.repo.claim_due_turn(300, "run_resched")
        self.assertIsNotNone(turn)

        self.assertTrue(
            self.repo.reschedule_turn("turn_resched", 0, turn.lease_generation)
        )

        row = self._row("turn_resched")
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["attempt_count"], 0)
        again = self.repo.claim_due_turn(300, "run_resched_2")
        self.assertIsNotNone(again)
        self.assertEqual(again.lease_generation, 2)


class LockWaitLeaseTests(_FencingTestCase):
    def test_complete_rejects_when_lease_expires_while_waiting_for_row_lock(self):
        self._insert_turn("turn_lock")
        turn = self.repo.claim_due_turn(1, "run_lock")
        self.assertIsNotNone(turn)

        holder = psycopg.connect(self.url)
        try:
            with holder.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
                    ("turn_lock",),
                )
            result: dict = {}

            def worker() -> None:
                try:
                    result["group"] = self.repo.complete_turn(
                        turn, _reply("run_lock"), _presentation()
                    )
                except Exception as exc:  # noqa: BLE001
                    result["error"] = exc

            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(1.5)  # 租约 TTL=1s，等待期间已真实过期
            holder.commit()
            thread.join(10)

            self.assertFalse(thread.is_alive())
            self.assertNotIn("error", result)
            self.assertIsNone(result.get("group"))
            with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM chat_messages WHERE agent_turn_id = %s",
                    ("turn_lock",),
                )
                self.assertEqual(cursor.fetchone()[0], 0)
            self.assertEqual(self._row("turn_lock")["status"], "running")
        finally:
            holder.close()


class SingleUpdateLockWaitTests(_FencingTestCase):
    """单条回写也必须先锁行再校验：锁等待跨过租约到期点后必须拒绝。"""

    def _run_with_held_lock(self, lock_sql, lock_params, action) -> object:
        holder = psycopg.connect(self.url)
        try:
            with holder.cursor() as cursor:
                cursor.execute(lock_sql, lock_params)
            result: dict = {}

            def worker() -> None:
                result["value"] = action()

            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(1.2)
            holder.commit()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            return result.get("value")
        finally:
            holder.close()

    def test_fail_turn_rejects_when_lease_expires_during_lock_wait(self):
        self._insert_turn("turn_fail_lock")
        turn = self.repo.claim_due_turn(1, "run_fail_lock")
        self.assertIsNotNone(turn)

        value = self._run_with_held_lock(
            "SELECT 1 FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
            ("turn_fail_lock",),
            lambda: self.repo.fail_turn(
                "turn_fail_lock", "late", turn.lease_generation
            ),
        )

        self.assertFalse(value)
        row = self._row("turn_fail_lock")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["attempt_count"], 0)

    def test_reschedule_turn_rejects_when_lease_expires_during_lock_wait(self):
        self._insert_turn("turn_resched_lock")
        turn = self.repo.claim_due_turn(1, "run_resched_lock")
        self.assertIsNotNone(turn)

        value = self._run_with_held_lock(
            "SELECT 1 FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
            ("turn_resched_lock",),
            lambda: self.repo.reschedule_turn(
                "turn_resched_lock", 250, turn.lease_generation
            ),
        )

        self.assertFalse(value)
        self.assertEqual(self._row("turn_resched_lock")["status"], "running")

    def test_delivery_delivered_rejects_when_lease_expires_during_lock_wait(self):
        self._insert_delivery("dlv_lock", turn_id="turn_dlv_lock")
        delivery = self.repo.claim_delivery(1)
        self.assertIsNotNone(delivery)

        value = self._run_with_held_lock(
            "SELECT 1 FROM outbound_deliveries WHERE delivery_id = %s FOR UPDATE",
            ("dlv_lock",),
            lambda: self.repo.mark_delivery_delivered(
                "dlv_lock", int(delivery["lease_generation"])
            ),
        )

        self.assertFalse(value)
        row = self._delivery_row("dlv_lock")
        self.assertEqual(row["status"], "sending")
        self.assertEqual(row["attempt_count"], 0)


_REAL_DATETIME = datetime


class _SlowDatetime(_REAL_DATETIME):
    """模拟 Worker 时钟落后 PostgreSQL 500ms。"""

    @classmethod
    def now(cls, tz=None):
        return _REAL_DATETIME.now(tz) - timedelta(milliseconds=500)


class ClockSkewLockWaitTests(_FencingTestCase):
    """Worker 时钟偏差时，最终 UPDATE 必须用数据库时钟拒绝过期写入。"""

    def _run_with_held_lock(self, lock_sql, lock_params, action) -> object:
        holder = psycopg.connect(self.url)
        try:
            with holder.cursor() as cursor:
                cursor.execute(lock_sql, lock_params)
            result: dict = {}

            def worker() -> None:
                result["value"] = action()

            thread = threading.Thread(target=worker)
            thread.start()
            time.sleep(1.2)
            holder.commit()
            thread.join(10)
            self.assertFalse(thread.is_alive())
            return result.get("value")
        finally:
            holder.close()

    def test_fail_turn_rejects_under_clock_skew(self):
        self._insert_turn("turn_skew_fail")
        turn = self.repo.claim_due_turn(1, "run_skew_fail")
        self.assertIsNotNone(turn)

        with mock.patch.object(async_postgres_repository, "datetime", _SlowDatetime):
            value = self._run_with_held_lock(
                "SELECT 1 FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
                ("turn_skew_fail",),
                lambda: self.repo.fail_turn(
                    "turn_skew_fail", "late", turn.lease_generation
                ),
            )

        self.assertFalse(value)
        row = self._row("turn_skew_fail")
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["attempt_count"], 0)

    def test_reschedule_turn_rejects_under_clock_skew(self):
        self._insert_turn("turn_skew_resched")
        turn = self.repo.claim_due_turn(1, "run_skew_resched")
        self.assertIsNotNone(turn)

        with mock.patch.object(async_postgres_repository, "datetime", _SlowDatetime):
            value = self._run_with_held_lock(
                "SELECT 1 FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
                ("turn_skew_resched",),
                lambda: self.repo.reschedule_turn(
                    "turn_skew_resched", 250, turn.lease_generation
                ),
            )

        self.assertFalse(value)
        self.assertEqual(self._row("turn_skew_resched")["status"], "running")

    def test_delivery_delivered_rejects_under_clock_skew(self):
        self._insert_delivery("dlv_skew_delivered", turn_id="turn_skew_delivered")
        delivery = self.repo.claim_delivery(1)
        self.assertIsNotNone(delivery)

        with mock.patch.object(async_postgres_repository, "datetime", _SlowDatetime):
            value = self._run_with_held_lock(
                "SELECT 1 FROM outbound_deliveries WHERE delivery_id = %s FOR UPDATE",
                ("dlv_skew_delivered",),
                lambda: self.repo.mark_delivery_delivered(
                    "dlv_skew_delivered", int(delivery["lease_generation"])
                ),
            )

        self.assertFalse(value)
        row = self._delivery_row("dlv_skew_delivered")
        self.assertEqual(row["status"], "sending")
        self.assertEqual(row["attempt_count"], 0)

    def test_delivery_retry_rejects_under_clock_skew(self):
        self._insert_delivery("dlv_skew_retry", turn_id="turn_skew_retry")
        delivery = self.repo.claim_delivery(1)
        self.assertIsNotNone(delivery)

        with mock.patch.object(async_postgres_repository, "datetime", _SlowDatetime):
            value = self._run_with_held_lock(
                "SELECT 1 FROM outbound_deliveries WHERE delivery_id = %s FOR UPDATE",
                ("dlv_skew_retry",),
                lambda: self.repo.mark_delivery_retry(
                    "dlv_skew_retry",
                    "channel_failed",
                    30,
                    int(delivery["lease_generation"]),
                ),
            )

        self.assertFalse(value)
        row = self._delivery_row("dlv_skew_retry")
        self.assertEqual(row["status"], "sending")
        self.assertEqual(row["attempt_count"], 0)


class OutboxMigrationContractTests(_FencingTestCase):
    def test_completed_wechat_turn_inserts_migrated_outbound_row(self):
        self._insert_turn("turn_outbox", channel="wechat")
        turn = self.repo.claim_due_turn(300, "run_outbox")
        self.assertIsNotNone(turn)

        group = self.repo.complete_turn(turn, _reply("run_outbox"), _presentation())
        self.assertIsNotNone(group)

        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT attempt_count_known, counter_migration_version, status "
                "FROM outbound_deliveries WHERE turn_id = 'turn_outbox'"
            )
            row = cursor.fetchone()
        self.assertEqual(tuple(row), (True, 3, "pending"))


class DeliveryFencingTests(_FencingTestCase):
    def test_delivery_writes_require_current_generation_and_lease(self):
        self._insert_delivery("dlv_a", turn_id="turn_dlv_a")
        delivery = self.repo.claim_delivery(300)
        self.assertIsNotNone(delivery)
        delivery_id = str(delivery["delivery_id"])
        generation = int(delivery["lease_generation"])
        self.assertEqual(generation, 1)
        self.assertEqual(delivery["attempt_count"], 0)

        self.assertFalse(self.repo.mark_delivery_delivered(delivery_id, generation + 1))
        self.assertFalse(self.repo.mark_delivery_retry(delivery_id, "x", 1, generation + 1))
        self.assertTrue(self.repo.mark_delivery_delivered(delivery_id, generation))

        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "delivered")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])

    def test_delivery_retry_exhausts_budget(self):
        self._insert_delivery("dlv_b", turn_id="turn_dlv_b", max_attempts=1)
        delivery = self.repo.claim_delivery(300)
        self.assertIsNotNone(delivery)
        delivery_id = str(delivery["delivery_id"])

        self.assertTrue(
            self.repo.mark_delivery_retry(
                delivery_id, "channel_failed", 30, int(delivery["lease_generation"])
            )
        )

        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempt_count"], 1)

    def test_expired_delivery_lease_rejects_write(self):
        self._insert_delivery("dlv_c", turn_id="turn_dlv_c")
        delivery = self.repo.claim_delivery(300)
        self.assertIsNotNone(delivery)
        delivery_id = str(delivery["delivery_id"])
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE delivery_id = %s",
                (delivery_id,),
            )

        self.assertFalse(
            self.repo.mark_delivery_delivered(
                delivery_id, int(delivery["lease_generation"])
            )
        )

    def test_delivery_claim_liveness_requires_live_lease(self):
        self._insert_delivery("dlv_live", turn_id="turn_dlv_live")
        delivery = self.repo.claim_delivery(300)
        self.assertIsNotNone(delivery)
        generation = int(delivery["lease_generation"])
        self.assertTrue(self.repo.delivery_claim_is_live("dlv_live", generation))

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE delivery_id = 'dlv_live'"
            )
        self.assertFalse(self.repo.delivery_claim_is_live("dlv_live", generation))


class UserAuthorityTests(_FencingTestCase):
    """A1-15：用户权威操作不校验 generation，旧 Worker 不能覆盖其结果。"""

    def test_clear_context_cancels_live_turn_and_blocks_old_worker(self):
        self._insert_turn("turn_clear")
        turn = self.repo.claim_due_turn(300, "run_clear")
        self.assertIsNotNone(turn)
        self.assertEqual(turn.lease_generation, 1)

        _deleted, _reset, cancelled = postgres_repositories.clear_context("u_a1")

        self.assertIn("run_clear", cancelled)
        row = self._row("turn_clear")
        self.assertEqual(row["status"], "cancelled")
        self.assertEqual(row["error_code"], "conversation_cleared")
        self.assertEqual(row["lease_generation"], 1)  # 保留代次，便于审计

        self.assertIsNone(
            self.repo.complete_turn(turn, _reply("run_clear"), _presentation())
        )
        self.assertFalse(
            self.repo.fail_turn("turn_clear", "old_worker", turn.lease_generation)
        )
        self.assertFalse(
            self.repo.reschedule_turn("turn_clear", 250, turn.lease_generation)
        )
        self.assertEqual(self._row("turn_clear")["status"], "cancelled")
        self.assertIsNone(self.repo.claim_due_turn(300, "run_late"))

    def test_clear_context_cancels_turn_with_expired_lease(self):
        # 用户清空上下文不受租约是否有效影响；旧 Worker 恢复后仍不能写回。
        self._insert_turn("turn_clear_expired")
        turn = self.repo.claim_due_turn(300, "run_clear_expired")
        self.assertIsNotNone(turn)
        self._expire_lease("turn_clear_expired")

        _deleted, _reset, cancelled = postgres_repositories.clear_context("u_a1")

        self.assertIn("run_clear_expired", cancelled)
        self.assertEqual(self._row("turn_clear_expired")["status"], "cancelled")
        self.assertIsNone(
            self.repo.complete_turn(
                turn, _reply("run_clear_expired"), _presentation()
            )
        )
        self.assertFalse(
            self.repo.fail_turn(
                "turn_clear_expired", "old_worker", turn.lease_generation
            )
        )


if __name__ == "__main__":
    unittest.main()
