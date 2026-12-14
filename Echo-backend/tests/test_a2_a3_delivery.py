# ruff: noqa: ARG002
"""A2（sending 超时回收 / unknown 分流 / submitted 语义）+ A3（独立投递调度）测试。

集成测试使用隔离 PostgreSQL（临时数据库，测试完删除）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a2_a3_delivery.py -q

未设置环境变量时数据库用例 skip；投递循环隔离用例不依赖数据库，照常运行。
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import psycopg
from psycopg import errors as pg_errors

import db.postgres_connection as postgres_connection
import main as main_module
from db.postgres_schema import init_db
from features.chat.application.deliver_replies import ProcessPendingChatDeliveries
from features.chat.application.reap_deliveries import (
    ConfirmChatDeliveryReceipt,
    ReapExpiredChatDeliveries,
)
from features.chat.domain.delivery import (
    ChatDeliveryOutcome,
    channel_supports_idempotent_retry,
    idempotent_retry_channels,
)
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    CHAT_CHANNEL_WECHAT,
    ChatDeliveryPresentation,
    PreparedChatReply,
)
from features.chat.infrastructure import container as chat_container
from features.chat.infrastructure.async_postgres_repository import (
    PostgresAsyncChatRepository,
)
from shared.config.settings import settings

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


class _RecordingBroker:
    def __init__(self, fail_until: int = 0):
        self.fail_until = fail_until
        self.events: list[tuple[str, object]] = []

    async def publish(self, user_id, event):
        if self.fail_until > 0:
            self.fail_until -= 1
            raise RuntimeError("broker down")
        self.events.append((user_id, event))


class _DeliveryDatabaseTestCase(unittest.TestCase):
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
        self.dbname = f"a2_test_chat_{uuid.uuid4().hex[:12]}"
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

    def _execute(self, *statements: str) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            for statement in statements:
                conn.execute(statement)

    def _fetch(self, sql: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def _insert_delivery(
        self,
        delivery_id: str,
        *,
        channel: str = "wechat",
        turn_id: str | None = None,
        reply_group_id: str | None = None,
        user_id: str = "u_a1",
        status: str = "pending",
        attempt_count: int = 0,
        max_attempts: int = 5,
        recovery_count: int = 0,
        max_recoveries: int = 5,
        lease_generation: int = 0,
        lease_seconds: int | None = None,
        delivered_at: bool = False,
    ) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO outbound_deliveries (
                    delivery_id, turn_id, user_id, channel, reply_group_id, status,
                    attempt_count, max_attempts, recovery_count, max_recoveries,
                    lease_generation, attempt_count_known, counter_migration_version,
                    lease_expires_at, delivered_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, TRUE, 3,
                    CASE WHEN %s::integer IS NULL THEN NULL
                         ELSE NOW() + (%s::integer * INTERVAL '1 second') END,
                    CASE WHEN %s THEN NOW() ELSE NULL END
                )
                """,
                (
                    delivery_id,
                    turn_id or f"turn_{delivery_id}",
                    user_id,
                    channel,
                    reply_group_id or f"rg_{delivery_id}",
                    status,
                    attempt_count,
                    max_attempts,
                    recovery_count,
                    max_recoveries,
                    lease_generation,
                    lease_seconds,
                    lease_seconds or 0,
                    delivered_at,
                ),
            )

    def _delivery_row(self, delivery_id: str) -> dict:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, attempt_count, attempt_count_known, lease_generation, "
                "recovery_count, last_error, delivered_at, lease_expires_at, "
                "next_attempt_at, updated_at "
                "FROM outbound_deliveries WHERE delivery_id = %s",
                (delivery_id,),
            )
            row = cursor.fetchone()
        self.assertIsNotNone(row, f"delivery {delivery_id} not found")
        keys = (
            "status",
            "attempt_count",
            "attempt_count_known",
            "lease_generation",
            "recovery_count",
            "last_error",
            "delivered_at",
            "lease_expires_at",
            "next_attempt_at",
            "updated_at",
        )
        return dict(zip(keys, row, strict=True))

    def _expire_delivery_lease(self, delivery_id: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE delivery_id = %s",
                (delivery_id,),
            )

    def _insert_turn(self, turn_id: str, *, channel: str = "app_chat") -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count, max_attempts,
                    max_recoveries, attempt_count_known, counter_migration_version
                ) VALUES (
                    %s, 'u_a2', 'conv_a2', %s, 'queued', 1, 1,
                    NOW() - INTERVAL '1 second', NOW() + INTERVAL '10 seconds',
                    0, 2, 5, TRUE, 3
                )
                """,
                (turn_id, channel),
            )

    def _complete_turn(self, turn_id: str, channel: str):
        """真实走一次生成完成落库：得到已写消息的回复组 + outbound_deliveries 入队记录。"""
        self._insert_turn(turn_id, channel=channel)
        turn = self.repo.claim_due_turn(300, f"run_{turn_id}")
        self.assertIsNotNone(turn)
        group = self.repo.complete_turn(turn, _reply(f"run_{turn_id}"), _presentation())
        self.assertIsNotNone(group)
        return group

    def _deliveries_use_case(self, *, broker=None, channel_delivery=None, **kwargs):
        return ProcessPendingChatDeliveries(
            repository=self.repo,
            event_broker=broker or _RecordingBroker(),
            lease_seconds=180,
            channel_delivery=channel_delivery,
            retry_delay_seconds=kwargs.get("retry_delay_seconds", 30),
            max_retry_delay_seconds=kwargs.get("max_retry_delay_seconds", 600),
        )


class A2DeliveryReaperTests(_DeliveryDatabaseTestCase):
    def test_expired_sending_without_receipt_becomes_unknown_and_is_not_retried(self):
        self._insert_delivery("dlv_nonidem", channel=CHAT_CHANNEL_WECHAT)
        claimed = self.repo.claim_delivery(180)
        self.assertIsNotNone(claimed)
        generation = int(claimed["lease_generation"])
        self.assertEqual(generation, 1)
        self.assertFalse(self.repo.mark_delivery_submitted("dlv_nonidem", generation + 1))

        self._expire_delivery_lease("dlv_nonidem")
        reaper = ReapExpiredChatDeliveries(
            repository=self.repo,
            idempotent_channels=idempotent_retry_channels(),
            batch_size=50,
        )
        run = reaper.run_once()

        self.assertEqual((run.retried, run.unknown, run.delivered), (0, 1, 0))
        self.assertEqual(run.unknown_report.count, 1)
        self.assertIsNotNone(run.unknown_report.longest_age_seconds)
        row = self._delivery_row("dlv_nonidem")
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["lease_generation"], generation)
        self.assertEqual(row["attempt_count"], 0)
        self.assertEqual(row["recovery_count"], 1)
        self.assertFalse(row["attempt_count_known"])
        self.assertEqual(row["last_error"], "sending_lease_expired")
        self.assertIsNone(row["lease_expires_at"])

        # unknown 不会被投递循环选中，也不会触发任何渠道调用。
        self.assertIsNone(self.repo.claim_delivery(180))
        channel_calls: list[tuple] = []

        async def channel_delivery(*args):
            channel_calls.append(args)
            return True

        deliveries = self._deliveries_use_case(channel_delivery=channel_delivery)
        self.assertFalse(asyncio.run(deliveries.run_once()))
        self.assertEqual(channel_calls, [])

        # 再跑一轮 reaper：unknown 保持原状（updated_at 不变），报表仍能观测到它。
        run_again = reaper.run_once()
        self.assertEqual((run_again.retried, run_again.unknown, run_again.delivered), (0, 0, 0))
        self.assertEqual(run_again.unknown_report.count, 1)
        again = self._delivery_row("dlv_nonidem")
        self.assertEqual(again["status"], "unknown")
        self.assertEqual(again["updated_at"], row["updated_at"])

    def test_idempotent_channel_expired_sending_enters_retry_and_is_reclaimed(self):
        # 当前真实渠道能力：微信桥与 APP SSE 都没有幂等键，未登记渠道默认不支持。
        self.assertFalse(channel_supports_idempotent_retry(CHAT_CHANNEL_WECHAT))
        self.assertFalse(channel_supports_idempotent_retry(CHAT_CHANNEL_APP))
        self.assertFalse(channel_supports_idempotent_retry("fake_idempotent"))
        self.assertEqual(idempotent_retry_channels(), frozenset())

        self._insert_delivery("dlv_idem", channel="fake_idempotent")
        claimed = self.repo.claim_delivery(180)
        self.assertIsNotNone(claimed)
        generation = int(claimed["lease_generation"])
        self.assertEqual(generation, 1)
        self._expire_delivery_lease("dlv_idem")

        reaper = ReapExpiredChatDeliveries(
            repository=self.repo,
            idempotent_channels={"Fake_Idempotent"},
            batch_size=50,
        )
        run = reaper.run_once()

        self.assertEqual((run.retried, run.unknown, run.delivered), (1, 0, 0))
        self.assertEqual(run.unknown_report.count, 0)
        row = self._delivery_row("dlv_idem")
        self.assertEqual(row["status"], "retry")
        self.assertEqual(row["recovery_count"], 1)
        self.assertEqual(row["attempt_count"], 0)
        self.assertFalse(row["attempt_count_known"])
        self.assertEqual(row["last_error"], "sending_lease_expired")
        self.assertIsNone(row["lease_expires_at"])

        reclaimed = self.repo.claim_delivery(180)
        self.assertIsNotNone(reclaimed)
        self.assertEqual(reclaimed["delivery_id"], "dlv_idem")
        self.assertEqual(int(reclaimed["lease_generation"]), generation + 1)
        self.assertTrue(self.repo.mark_delivery_submitted("dlv_idem", generation + 1))
        final = self._delivery_row("dlv_idem")
        self.assertEqual(final["status"], "submitted")
        self.assertEqual(final["attempt_count"], 1)

    def test_reaper_respects_attempt_and_recovery_budgets(self):
        self._insert_delivery(
            "dlv_recovery_budget",
            channel="fake_idempotent",
            recovery_count=4,
            max_recoveries=5,
        )
        self._insert_delivery(
            "dlv_attempt_budget",
            channel="fake_idempotent",
            attempt_count=5,
            max_attempts=5,
        )
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET status = 'sending', lease_generation = 1, "
                "lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE delivery_id IN ('dlv_recovery_budget', 'dlv_attempt_budget')"
            )

        reaper = ReapExpiredChatDeliveries(
            repository=self.repo, idempotent_channels={"fake_idempotent"}, batch_size=50
        )
        run = reaper.run_once()

        self.assertEqual((run.retried, run.unknown, run.delivered), (0, 2, 0))
        recovery = self._delivery_row("dlv_recovery_budget")
        self.assertEqual(recovery["status"], "unknown")
        self.assertEqual(recovery["recovery_count"], 5)
        attempt = self._delivery_row("dlv_attempt_budget")
        self.assertEqual(attempt["status"], "unknown")
        self.assertEqual(attempt["recovery_count"], 1)

    def test_reaper_only_touches_expired_sending(self):
        self._insert_delivery(
            "dlv_live", channel="wechat", status="sending", lease_generation=1, lease_seconds=180
        )
        self._insert_delivery(
            "dlv_submitted", channel="app_chat", status="submitted",
            lease_generation=1, lease_seconds=-60,
        )
        self._insert_delivery(
            "dlv_retry", channel="wechat", status="retry", lease_generation=2, lease_seconds=-60
        )
        self._insert_delivery(
            "dlv_unknown", channel="wechat", status="unknown", lease_generation=1, lease_seconds=None
        )
        self._insert_delivery(
            "dlv_delivered", channel="wechat", status="delivered",
            lease_generation=1, lease_seconds=None, delivered_at=True,
        )
        self._insert_delivery(
            "dlv_failed", channel="wechat", status="failed", lease_generation=3, lease_seconds=-60
        )
        self._insert_delivery(
            "dlv_pending_expired", channel="wechat", status="pending", lease_seconds=-60
        )

        reaper = ReapExpiredChatDeliveries(
            repository=self.repo,
            idempotent_channels={"wechat", "app_chat"},
            batch_size=50,
        )
        run = reaper.run_once()

        self.assertEqual((run.retried, run.unknown, run.delivered), (0, 0, 0))
        self.assertEqual(run.unknown_report.count, 1)
        self.assertEqual(self._delivery_row("dlv_live")["status"], "sending")
        self.assertEqual(self._delivery_row("dlv_submitted")["status"], "submitted")
        self.assertEqual(self._delivery_row("dlv_retry")["status"], "retry")
        self.assertEqual(self._delivery_row("dlv_unknown")["status"], "unknown")
        self.assertEqual(self._delivery_row("dlv_delivered")["status"], "delivered")
        self.assertEqual(self._delivery_row("dlv_failed")["status"], "failed")
        self.assertEqual(self._delivery_row("dlv_pending_expired")["status"], "pending")

    def test_expired_sending_with_receipt_becomes_delivered(self):
        self._insert_delivery("dlv_receipt", channel="wechat")
        claimed = self.repo.claim_delivery(180)
        self.assertIsNotNone(claimed)
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET delivered_at = NOW() - INTERVAL '2 minutes', "
                "lease_expires_at = NOW() - INTERVAL '1 minute' WHERE delivery_id = 'dlv_receipt'"
            )

        reaper = ReapExpiredChatDeliveries(
            repository=self.repo, idempotent_channels=idempotent_retry_channels(), batch_size=50
        )
        run = reaper.run_once()

        self.assertEqual((run.retried, run.unknown, run.delivered), (0, 0, 1))
        row = self._delivery_row("dlv_receipt")
        self.assertEqual(row["status"], "delivered")
        self.assertIsNotNone(row["delivered_at"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertIsNone(row["last_error"])
        self.assertEqual(row["recovery_count"], 0)
        self.assertEqual(run.unknown_report.count, 0)

        run_again = reaper.run_once()
        self.assertEqual((run_again.retried, run_again.unknown, run_again.delivered), (0, 0, 0))
        self.assertEqual(self._delivery_row("dlv_receipt")["status"], "delivered")

    def test_receipt_confirmation_moves_sending_submitted_unknown_to_delivered(self):
        receipt = ConfirmChatDeliveryReceipt(repository=self.repo)
        for delivery_id, status in (
            ("dlv_confirm_sending", "sending"),
            ("dlv_confirm_submitted", "submitted"),
            ("dlv_confirm_unknown", "unknown"),
        ):
            self._insert_delivery(delivery_id, channel="wechat", status=status)
            self.assertTrue(receipt.execute(delivery_id))
            row = self._delivery_row(delivery_id)
            self.assertEqual(row["status"], "delivered")
            self.assertIsNotNone(row["delivered_at"])
            self.assertIsNone(row["lease_expires_at"])
            self.assertIsNone(row["last_error"])
            self.assertFalse(bool(row["lease_expires_at"]))

            # 同一回执重复到达：幂等成功，delivered_at 不被覆盖。
            self.assertTrue(receipt.execute(delivery_id))
            again = self._delivery_row(delivery_id)
            self.assertEqual(again["delivered_at"], row["delivered_at"])

        self.assertFalse(receipt.execute("dlv_missing"))

    def test_unknown_delivery_report_reports_count_and_longest_age(self):
        empty = self.repo.get_unknown_delivery_report()
        self.assertEqual(empty.count, 0)
        self.assertIsNone(empty.oldest_since)
        self.assertIsNone(empty.longest_age_seconds)

        self._insert_delivery("dlv_unknown_old", channel="wechat", status="unknown")
        self._insert_delivery("dlv_unknown_new", channel="wechat", status="unknown")
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET updated_at = NOW() - INTERVAL '120 seconds' "
                "WHERE delivery_id = 'dlv_unknown_old'"
            )

        report = self.repo.get_unknown_delivery_report()
        self.assertEqual(report.count, 2)
        self.assertIsInstance(report.oldest_since, datetime)
        self.assertIsNotNone(report.longest_age_seconds)
        self.assertGreaterEqual(report.longest_age_seconds, 110.0)
        self.assertLess(report.longest_age_seconds, 3600.0)

    def test_status_check_accepts_submitted_and_old_a1_check_is_upgraded(self):
        with self.assertRaises(pg_errors.CheckViolation):
            self._insert_delivery("dlv_bad", channel="wechat", status="bogus")

        # 模拟 A1 已迁移库的旧 CHECK：允许 unknown，但不允许 submitted。
        self._execute(
            "ALTER TABLE outbound_deliveries DROP CONSTRAINT IF EXISTS "
            "outbound_deliveries_status_check",
            "ALTER TABLE outbound_deliveries ADD CONSTRAINT outbound_deliveries_status_check "
            "CHECK (status IN ('pending','sending','delivered','unknown','retry','failed'))",
        )
        with self.assertRaises(pg_errors.CheckViolation):
            self._insert_delivery("dlv_old_check", channel="app_chat", status="submitted")

        init_db(self.url)
        self._insert_delivery("dlv_after_upgrade", channel="app_chat", status="submitted")
        init_db(self.url)
        self._insert_delivery("dlv_after_upgrade_2", channel="wechat", status="submitted")
        with self.assertRaises(pg_errors.CheckViolation):
            self._insert_delivery("dlv_bad_after", channel="wechat", status="bogus")

        constraints = self._fetch(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'outbound_deliveries'::regclass "
            "AND conname = 'outbound_deliveries_status_check'"
        )
        self.assertEqual(len(constraints), 1)
        self.assertIn("submitted", constraints[0][0])

    def test_complete_turn_enqueues_app_delivery_and_sse_publish_marks_submitted(self):
        group = self._complete_turn("turn_app_sse", CHAT_CHANNEL_APP)
        rows = self._fetch(
            "SELECT delivery_id, status, channel FROM outbound_deliveries WHERE turn_id = %s",
            ("turn_app_sse",),
        )
        self.assertEqual(len(rows), 1)
        delivery_id, status, channel = rows[0]
        self.assertEqual((status, channel), ("pending", CHAT_CHANNEL_APP))

        broker = _RecordingBroker()
        channel_calls: list[tuple] = []

        async def channel_delivery(*args):
            channel_calls.append(args)
            return True

        deliveries = self._deliveries_use_case(broker=broker, channel_delivery=channel_delivery)
        self.assertTrue(asyncio.run(deliveries.run_once()))
        self.assertEqual(channel_calls, [])

        self.assertEqual(len(broker.events), 1)
        user_id, event = broker.events[0]
        self.assertEqual(user_id, "u_a2")
        self.assertEqual(event.event, "chat.delivery.created")
        self.assertEqual(event.data["turn_id"], "turn_app_sse")
        self.assertEqual(event.data["reply_group_id"], group.reply_group_id)
        self.assertEqual([message["content"] for message in event.data["messages"]], ["ok"])

        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "submitted")
        self.assertIsNone(row["delivered_at"])
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertIsNone(row["last_error"])

        # submitted 不会被投递循环继续领取，也不被 reaper 改判。
        self.assertIsNone(self.repo.claim_delivery(180))
        reaper = ReapExpiredChatDeliveries(
            repository=self.repo, idempotent_channels=idempotent_retry_channels(), batch_size=50
        )
        run = reaper.run_once()
        self.assertEqual((run.retried, run.unknown, run.delivered), (0, 0, 0))
        self.assertEqual(self._delivery_row(delivery_id)["status"], "submitted")

        # 只有明确回执才能离开 submitted。
        self.assertTrue(ConfirmChatDeliveryReceipt(repository=self.repo).execute(delivery_id))
        delivered = self._delivery_row(delivery_id)
        self.assertEqual(delivered["status"], "delivered")
        self.assertIsNotNone(delivered["delivered_at"])

    def test_app_sse_publish_failure_schedules_retry_then_recovers(self):
        self._complete_turn("turn_app_retry", CHAT_CHANNEL_APP)
        rows = self._fetch(
            "SELECT delivery_id FROM outbound_deliveries WHERE turn_id = 'turn_app_retry'"
        )
        self.assertEqual(len(rows), 1)
        delivery_id = rows[0][0]
        broker = _RecordingBroker(fail_until=1)
        deliveries = self._deliveries_use_case(broker=broker)

        self.assertTrue(asyncio.run(deliveries.run_once()))
        failed = self._delivery_row(delivery_id)
        self.assertEqual(failed["status"], "retry")
        self.assertEqual(failed["last_error"], "app_sse_publish_failed")
        self.assertEqual(failed["attempt_count"], 1)
        self.assertEqual(broker.events, [])
        self.assertIsNone(self.repo.claim_delivery(180))

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE outbound_deliveries SET next_attempt_at = NOW() - INTERVAL '1 second' "
                "WHERE delivery_id = %s",
                (delivery_id,),
            )
        self.assertTrue(asyncio.run(deliveries.run_once()))
        submitted = self._delivery_row(delivery_id)
        self.assertEqual(submitted["status"], "submitted")
        self.assertEqual(len(broker.events), 1)

    def test_channel_delivery_submitted_and_explicit_delivered(self):
        group = self._complete_turn("turn_wx", CHAT_CHANNEL_WECHAT)
        # 同一个回复组再挂一个非 APP 测试渠道，用显式 DELIVERED 结果模拟送达回执。
        self._insert_delivery(
            "dlv_explicit_delivered",
            turn_id="turn_wx",
            user_id="u_a2",
            channel="fake_delivered",
            reply_group_id=group.reply_group_id,
            status="pending",
        )
        calls: list[str] = []

        async def channel_delivery(user_id, channel, prepared, loaded_group):
            calls.append(channel)
            if channel == "fake_delivered":
                return ChatDeliveryOutcome.DELIVERED
            return True

        deliveries = self._deliveries_use_case(channel_delivery=channel_delivery)
        self.assertTrue(asyncio.run(deliveries.run_once()))
        self.assertTrue(asyncio.run(deliveries.run_once()))
        self.assertFalse(asyncio.run(deliveries.run_once()))
        self.assertEqual(sorted(calls), ["fake_delivered", "wechat"])

        rows = self._fetch(
            "SELECT delivery_id, channel FROM outbound_deliveries WHERE turn_id = 'turn_wx'"
        )
        ids = {row[1]: row[0] for row in rows}
        wechat_row = self._delivery_row(ids["wechat"])
        self.assertEqual(wechat_row["status"], "submitted")
        self.assertIsNone(wechat_row["delivered_at"])
        explicit = self._delivery_row(ids["fake_delivered"])
        self.assertEqual(explicit["status"], "delivered")
        self.assertIsNotNone(explicit["delivered_at"])

    def test_channel_delivery_unknown_outcome_is_not_retried_until_receipt(self):
        self._complete_turn("turn_wx_unknown", CHAT_CHANNEL_WECHAT)
        rows = self._fetch(
            "SELECT delivery_id FROM outbound_deliveries WHERE turn_id = 'turn_wx_unknown'"
        )
        self.assertEqual(len(rows), 1)
        delivery_id = rows[0][0]
        calls = 0

        async def channel_delivery(*args):
            nonlocal calls
            calls += 1
            return ChatDeliveryOutcome.UNKNOWN

        deliveries = self._deliveries_use_case(channel_delivery=channel_delivery)
        self.assertTrue(asyncio.run(deliveries.run_once()))
        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["attempt_count"], 1)
        self.assertTrue(row["attempt_count_known"])
        self.assertIsNone(row["lease_expires_at"])
        self.assertIsNone(row["delivered_at"])
        self.assertEqual(row["last_error"], "channel_delivery_unknown")

        # 非幂等渠道结果不确定：不自动重发，reaper 也不会改判它。
        self.assertIsNone(self.repo.claim_delivery(180))
        self.assertFalse(asyncio.run(deliveries.run_once()))
        self.assertEqual(calls, 1)
        run = ReapExpiredChatDeliveries(
            repository=self.repo,
            idempotent_channels=idempotent_retry_channels(),
            batch_size=50,
        ).run_once()
        self.assertEqual((run.retried, run.unknown, run.delivered), (0, 0, 0))
        self.assertEqual(self._delivery_row(delivery_id)["status"], "unknown")

        # 人工或平台确认回执到达后，才允许离开 unknown。
        self.assertTrue(ConfirmChatDeliveryReceipt(repository=self.repo).execute(delivery_id))
        self.assertEqual(self._delivery_row(delivery_id)["status"], "delivered")

    def test_channel_delivery_raised_is_unknown_not_retried(self):
        self._complete_turn("turn_wx_raised", CHAT_CHANNEL_WECHAT)
        rows = self._fetch(
            "SELECT delivery_id FROM outbound_deliveries WHERE turn_id = 'turn_wx_raised'"
        )
        delivery_id = rows[0][0]

        async def channel_delivery(*args):
            raise RuntimeError("bridge timeout after submit")

        deliveries = self._deliveries_use_case(channel_delivery=channel_delivery)
        self.assertTrue(asyncio.run(deliveries.run_once()))
        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["attempt_count"], 1)
        self.assertEqual(row["last_error"], "channel_delivery_raised")
        self.assertIsNone(row["lease_expires_at"])
        self.assertIsNone(self.repo.claim_delivery(180))
        self.assertFalse(asyncio.run(deliveries.run_once()))


class _LoopFakeRepository:
    """投递循环隔离测试用：只模拟 outbound_deliveries 端口。"""

    def __init__(self, count: int):
        self.count = count
        self.claim_leases: list[int] = []

    def claim_delivery(self, lease_seconds: int):
        self.claim_leases.append(lease_seconds)
        if self.count <= 0:
            return None
        self.count -= 1
        return {
            "delivery_id": f"dlv_{self.count}",
            "lease_generation": 1,
            "attempt_count": 0,
            "user_id": "u_loop",
            "channel": "wechat",
            "reply_group_id": "rg_loop",
        }

    def load_reply_group_by_id(self, user_id: str, reply_group_id: str):
        return object()

    def delivery_claim_is_live(self, delivery_id: str, lease_generation: int) -> bool:
        return True

    def mark_delivery_submitted(self, delivery_id: str, lease_generation: int) -> bool:
        return True


class _NoopBroker:
    async def publish(self, user_id, event):
        return None


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.005)


async def _cancel_tasks(tasks: list[asyncio.Task]) -> None:
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, AssertionError):
            raise result
        assert isinstance(result, asyncio.CancelledError), result


def _loop_settings(poll_ms: int = 2, reaper_interval: float = 3600.0) -> SimpleNamespace:
    return SimpleNamespace(
        chat_worker_poll_interval_ms=poll_ms,
        chat_turn_lease_seconds=180,
        chat_delivery_poll_interval_ms=poll_ms,
        chat_delivery_reaper_interval_seconds=reaper_interval,
    )


class A3DeliveryLoopIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_loop_advances_while_generation_loop_is_blocked(self):
        block = asyncio.Event()
        delivery_calls = 0

        async def blocked_turn_once():
            await block.wait()
            return False

        async def delivery_once():
            nonlocal delivery_calls
            delivery_calls += 1
            return False

        with (
            mock.patch.object(main_module, "settings", _loop_settings()),
            mock.patch.object(main_module, "process_pending_chat_turn_once", blocked_turn_once),
            mock.patch.object(main_module, "process_pending_chat_delivery_once", delivery_once),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", lambda: None
            ),
        ):
            turn_task = asyncio.create_task(main_module.run_chat_turn_loop())
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(lambda: delivery_calls >= 3)
                self.assertGreaterEqual(delivery_calls, 3)
                self.assertFalse(turn_task.done())  # 生成循环一直卡在 await 上
            finally:
                await _cancel_tasks([turn_task, delivery_task])

    async def test_delivery_loop_advances_while_generation_loop_raises(self):
        turn_calls = 0
        delivery_calls = 0

        async def failing_turn_once():
            nonlocal turn_calls
            turn_calls += 1
            raise RuntimeError("generation exploded")

        async def delivery_once():
            nonlocal delivery_calls
            delivery_calls += 1
            return False

        with (
            mock.patch.object(main_module, "settings", _loop_settings()),
            mock.patch.object(main_module, "process_pending_chat_turn_once", failing_turn_once),
            mock.patch.object(main_module, "process_pending_chat_delivery_once", delivery_once),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", lambda: None
            ),
        ):
            turn_task = asyncio.create_task(main_module.run_chat_turn_loop())
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(lambda: delivery_calls >= 3 and turn_calls >= 3)
                self.assertGreaterEqual(delivery_calls, 3)
                self.assertFalse(turn_task.done())
                self.assertFalse(delivery_task.done())
            finally:
                await _cancel_tasks([turn_task, delivery_task])

    async def test_reaper_failure_does_not_stop_delivery_loop(self):
        reap_calls = 0
        delivery_calls = 0

        def failing_reap():
            nonlocal reap_calls
            reap_calls += 1
            raise RuntimeError("reaper down")

        async def delivery_once():
            nonlocal delivery_calls
            delivery_calls += 1
            return False

        with (
            mock.patch.object(
                main_module, "settings", _loop_settings(poll_ms=2, reaper_interval=0.01)
            ),
            mock.patch.object(main_module, "process_pending_chat_delivery_once", delivery_once),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", failing_reap
            ),
        ):
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(lambda: delivery_calls >= 3 and reap_calls >= 2)
                self.assertGreaterEqual(delivery_calls, 3)
                self.assertGreaterEqual(reap_calls, 2)
                self.assertFalse(delivery_task.done())
            finally:
                await _cancel_tasks([delivery_task])

    async def test_single_delivery_loop_keeps_one_channel_call_in_flight(self):
        repository = _LoopFakeRepository(count=4)
        active = 0
        max_active = 0
        completed = 0

        async def channel_delivery(user_id, channel, prepared, group):
            nonlocal active, max_active, completed
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.01)
                completed += 1
                return ChatDeliveryOutcome.SUBMITTED
            finally:
                active -= 1

        use_case = ProcessPendingChatDeliveries(
            repository=repository,
            event_broker=_NoopBroker(),
            lease_seconds=7,
            channel_delivery=channel_delivery,
            retry_delay_seconds=3,
        )

        with (
            mock.patch.object(main_module, "settings", _loop_settings(poll_ms=1)),
            mock.patch.object(main_module, "process_pending_chat_delivery_once", use_case.run_once),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", lambda: None
            ),
        ):
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(lambda: completed >= 4)
                self.assertEqual(completed, 4)
                self.assertEqual(max_active, 1)  # 同一时刻最多一个渠道调用在途
            finally:
                await _cancel_tasks([delivery_task])

        self.assertEqual(repository.claim_leases, [7, 7, 7, 7, 7])
        self.assertEqual(max_active, 1)


class A3DatabaseDeliveryLoopTests(unittest.IsolatedAsyncioTestCase):
    """真实 PostgreSQL 上的独立投递循环：生成循环卡住时，pending 记录仍推进到 submitted。"""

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
        self.dbname = f"a3_test_chat_{uuid.uuid4().hex[:12]}"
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

    def _delivery_row(self, delivery_id: str) -> dict:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, delivered_at, attempt_count FROM outbound_deliveries "
                "WHERE delivery_id = %s",
                (delivery_id,),
            )
            row = cursor.fetchone()
        keys = ("status", "delivered_at", "attempt_count")
        return dict(zip(keys, row, strict=True))

    async def test_pending_app_delivery_advances_through_real_loop_while_generation_blocked(self):
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count, max_attempts,
                    max_recoveries, attempt_count_known, counter_migration_version
                ) VALUES (
                    'turn_a3_e2e', 'u_a3', 'conv_a3', 'app_chat', 'queued', 1, 1,
                    NOW() - INTERVAL '1 second', NOW() + INTERVAL '10 seconds',
                    0, 2, 5, TRUE, 3
                )
                """
            )
        turn = self.repo.claim_due_turn(300, "run_a3_e2e")
        self.assertIsNotNone(turn)
        group = self.repo.complete_turn(turn, _reply("run_a3_e2e"), _presentation())
        self.assertIsNotNone(group)
        with psycopg.connect(self.url) as conn:
            delivery_id = conn.execute(
                "SELECT delivery_id FROM outbound_deliveries WHERE turn_id = 'turn_a3_e2e'"
            ).fetchone()[0]

        block = asyncio.Event()

        async def blocked_turn_once():
            await block.wait()
            return False

        with (
            mock.patch.object(main_module, "settings", _loop_settings(poll_ms=5)),
            mock.patch.object(main_module, "process_pending_chat_turn_once", blocked_turn_once),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", lambda: None
            ),
        ):
            turn_task = asyncio.create_task(main_module.run_chat_turn_loop())
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(
                    lambda: self._delivery_row(delivery_id)["status"] == "submitted"
                )
                self.assertFalse(turn_task.done())
                row = self._delivery_row(delivery_id)
                self.assertEqual(row["status"], "submitted")
                self.assertIsNone(row["delivered_at"])
                self.assertEqual(row["attempt_count"], 1)
            finally:
                await _cancel_tasks([turn_task, delivery_task])


class A3ContainerWiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        chat_container.reset_generate_chat_reply_use_case_for_tests()

    def tearDown(self):
        chat_container.reset_generate_chat_reply_use_case_for_tests()

    def test_delivery_and_reaper_use_cases_use_their_own_limits(self):
        deliveries = chat_container.get_process_pending_chat_deliveries_use_case()
        reaper = chat_container.get_reap_expired_chat_deliveries_use_case()
        self.assertEqual(deliveries.lease_seconds, settings.chat_delivery_lease_seconds)
        self.assertEqual(deliveries.retry_delay_seconds, settings.chat_delivery_retry_delay_seconds)
        self.assertEqual(
            deliveries.max_retry_delay_seconds, settings.chat_delivery_retry_max_delay_seconds
        )
        self.assertEqual(reaper.batch_size, settings.chat_delivery_reap_batch_size)
        self.assertEqual(reaper.idempotent_channels, frozenset())
        self.assertIs(
            chat_container.get_process_pending_chat_deliveries_use_case(), deliveries
        )

    async def test_unregistered_channel_is_not_called(self):
        outcome = await chat_container.deliver_reply_to_channel(
            "u_loop", "unregistered_channel", None, object()
        )
        self.assertEqual(outcome, ChatDeliveryOutcome.RETRY)

    async def test_wechat_bridge_outcomes_stay_conservative(self):
        group = SimpleNamespace(
            messages=[SimpleNamespace(content="hi", content_parts=(), sources=())]
        )

        async def send_ok(*, user_id, items):
            return True

        async def send_failed(*, user_id, items):
            return False

        async def send_raised(*, user_id, items):
            raise RuntimeError("bridge timeout")

        with mock.patch(
            "features.desktop.public.send_wechat_delivery", new=send_ok
        ):
            outcome = await chat_container.deliver_reply_to_channel(
                "u_loop", "wechat", None, group
            )
        self.assertEqual(outcome, ChatDeliveryOutcome.SUBMITTED)

        with mock.patch(
            "features.desktop.public.send_wechat_delivery", new=send_failed
        ):
            outcome = await chat_container.deliver_reply_to_channel(
                "u_loop", "wechat", None, group
            )
        self.assertEqual(outcome, ChatDeliveryOutcome.UNKNOWN)

        with mock.patch(
            "features.desktop.public.send_wechat_delivery", new=send_raised
        ):
            outcome = await chat_container.deliver_reply_to_channel(
                "u_loop", "wechat", None, group
            )
        self.assertEqual(outcome, ChatDeliveryOutcome.UNKNOWN)

        # 没有任何可发送内容 = 确定没有调用桥 = 可安全重试。
        calls = 0

        async def send_should_not_be_called(*, user_id, items):
            nonlocal calls
            calls += 1
            return True

        with mock.patch(
            "features.desktop.public.send_wechat_delivery",
            new=send_should_not_be_called,
        ):
            outcome = await chat_container.deliver_reply_to_channel(
                "u_loop", "wechat", None, SimpleNamespace(messages=[])
            )
        self.assertEqual(outcome, ChatDeliveryOutcome.RETRY)
        self.assertEqual(calls, 0)


if __name__ == "__main__":
    unittest.main()
