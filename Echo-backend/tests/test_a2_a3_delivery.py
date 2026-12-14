# ruff: noqa: ARG002
"""A2（sending 超时回收 / unknown 分流 / submitted 语义）+ A3（独立投递调度）测试。

集成测试使用隔离 PostgreSQL（临时数据库，测试完删除）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a2_a3_delivery.py -q

未设置环境变量时数据库用例 skip；投递循环隔离用例不依赖数据库，照常运行。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import threading
import time
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import psycopg
from psycopg import errors as pg_errors

import db.postgres_connection as postgres_connection
import main as main_module
from db.postgres_schema import init_db
from features.chat.application.deliver_replies import ProcessPendingChatDeliveries
from features.chat.application.blocking import run_in_thread
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.application.process_turns import ProcessPendingChatTurns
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
from features.chat.infrastructure.blocking import ThreadPoolBlockingRunner
from features.chat.infrastructure.events import (
    ChatEvent,
    ChatEventBroker,
    get_chat_event_broker,
)
from features.proactive_chat.domain.entities import ScheduleOwnerLostError
from features.proactive_chat.infrastructure.postgres_repository import (
    PostgresProactiveChatRepository,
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
    def __init__(self, fail_until: int = 0, accepted: bool = True):
        self.fail_until = fail_until
        self.accepted = accepted
        self.events: list[tuple[str, object]] = []

    async def publish(self, user_id, event):
        if self.fail_until > 0:
            self.fail_until -= 1
            raise RuntimeError("broker down")
        self.events.append((user_id, event))
        return self.accepted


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

    def test_app_delivery_without_receiving_subscriber_is_not_submitted_and_retries(self):
        self._complete_turn("turn_no_sub", "app_chat")
        with psycopg.connect(self.url) as conn:
            delivery_id = conn.execute(
                "SELECT delivery_id FROM outbound_deliveries WHERE turn_id = 'turn_no_sub'"
            ).fetchone()[0]

        broker = get_chat_event_broker()
        deliveries = self._deliveries_use_case(broker=broker, retry_delay_seconds=0)

        # 零订阅者：实时事件没有被任何队列接收，不能记为 submitted。
        self.assertTrue(asyncio.run(deliveries.run_once()))
        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "retry")
        self.assertIsNone(row["delivered_at"])
        self.assertEqual(row["last_error"], "app_sse_no_subscribers")
        self.assertEqual(row["attempt_count"], 1)

        # 有订阅者后重试：事件真实写入队列，才记 submitted。
        async def receive_then_retry():
            async with broker.subscribe("u_a2") as queue:
                accepted = await deliveries.run_once()
                event = await asyncio.wait_for(queue.get(), timeout=1.0)
                return accepted, event

        accepted, event = asyncio.run(receive_then_retry())
        self.assertTrue(accepted)
        self.assertEqual(event.event, "chat.delivery.created")
        row = self._delivery_row(delivery_id)
        self.assertEqual(row["status"], "submitted")
        self.assertIsNone(row["delivered_at"])
        self.assertEqual(row["attempt_count"], 2)
        self.assertIsNone(row["last_error"])


class ReminderWriteBoundaryTests(_DeliveryDatabaseTestCase):
    """提醒创建写入边界：在同一个 Turn 行上校验领取状态、代次与租约。"""

    def _insert_running_turn(
        self,
        turn_id: str,
        *,
        run_id: str,
        generation: int = 1,
        lease_seconds: int = 120,
    ) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count, max_attempts,
                    max_recoveries, attempt_count_known, counter_migration_version,
                    lease_generation, agent_run_id, lease_expires_at, started_at
                ) VALUES (
                    %s, 'u_remind', 'conv_remind', 'app_chat', 'running', 1, 1,
                    NOW() - INTERVAL '1 second', NOW() + INTERVAL '10 seconds',
                    0, 2, 5, TRUE, 3,
                    %s, %s, NOW() + (%s * INTERVAL '1 second'), NOW()
                )
                """,
                (turn_id, generation, run_id, lease_seconds),
            )

    def _create_reminder(self, **claim):
        return PostgresProactiveChatRepository().create_schedule(
            user_id="u_remind",
            conversation_id="conv_remind",
            created_by="user_request",
            schedule_type="once",
            intent="带伞",
            user_visible_label="带伞",
            local_datetime=datetime.now(UTC) + timedelta(minutes=10),
            timezone="Asia/Shanghai",
            **claim,
        )

    def _counts(self) -> tuple[int, int]:
        schedules = self._fetch(
            "SELECT COUNT(*) FROM chat_schedules WHERE user_id = 'u_remind'"
        )[0][0]
        jobs = self._fetch(
            "SELECT COUNT(*) FROM proactive_chat_jobs WHERE user_id = 'u_remind'"
        )[0][0]
        return schedules, jobs

    def _turn_lock_is_waited_by_other_session(self) -> bool:
        with psycopg.connect(self.url, autocommit=True) as probe:
            row = probe.execute(
                "SELECT 1 FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state = 'active' AND wait_event_type = 'Lock' "
                "AND query LIKE '%FROM chat_turn_jobs%' AND query LIKE '%FOR UPDATE%' "
                "LIMIT 1"
            ).fetchone()
        return row is not None

    def test_valid_claim_creates_schedule_and_pending_job(self):
        self._insert_running_turn(
            "turn_valid", run_id="run_valid", generation=2, lease_seconds=120
        )
        schedule = self._create_reminder(
            claim_turn_id="turn_valid",
            claim_run_id="run_valid",
            claim_lease_generation=2,
        )
        self.assertIsNotNone(schedule.schedule_id)
        self.assertEqual(self._counts(), (1, 1))

    def test_lease_expiring_while_waiting_for_row_lock_creates_nothing(self):
        """另一事务只锁 Turn 行不改行：等锁跨过数据库到期点后写入必须被拒绝。"""
        turn_id = "turn_wait_expire"
        self._insert_running_turn(
            turn_id, run_id="run_wait_expire", lease_seconds=3
        )
        outcome: dict[str, object] = {}

        def write_reminder():
            try:
                self._create_reminder(
                    claim_turn_id=turn_id,
                    claim_run_id="run_wait_expire",
                    claim_lease_generation=1,
                )
            except BaseException as exc:  # noqa: BLE001 - 线程内记录异常供主线程断言
                outcome["error"] = exc
            else:
                outcome["error"] = None

        with psycopg.connect(self.url) as holder:
            holder.execute(
                "SELECT turn_id FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
                (turn_id,),
            )
            worker = threading.Thread(target=write_reminder, daemon=True)
            worker.start()
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if self._turn_lock_is_waited_by_other_session():
                        break
                    self.assertTrue(
                        worker.is_alive(), "worker returned before blocking on the row lock"
                    )
                    time.sleep(0.01)
                else:
                    self.fail("worker did not block on the chat_turn_jobs row lock")

                # 持有行锁的事务不改行，只让数据库时间走过 lease_expires_at。
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    expired = self._fetch(
                        "SELECT lease_expires_at <= clock_timestamp() FROM chat_turn_jobs "
                        "WHERE turn_id = %s",
                        (turn_id,),
                    )[0][0]
                    if expired:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("turn lease did not expire while waiting on the row lock")
                # worker 仍阻塞在行锁上，此时等锁已跨过数据库到期点。
                self.assertTrue(worker.is_alive())
                self.assertEqual(outcome, {})
            finally:
                holder.commit()
        worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())
        error = outcome.get("error")
        self.assertIsInstance(error, ScheduleOwnerLostError)
        self.assertEqual(str(error), "owner_lease_expired")
        self.assertEqual(self._counts(), (0, 0))

    def test_delivery_and_reaper_advance_while_reminder_write_waits_for_row_lock(self):
        """提醒写入在真实 Turn 行锁上等锁时，投递与 Reaper 仍独立推进。"""
        asyncio.run(self._assert_reminder_lock_isolation())

    async def _assert_reminder_lock_isolation(self):
        turn_id = "turn_remind_lock"
        run_id = "run_remind_lock"
        self._insert_running_turn(turn_id, run_id=run_id, lease_seconds=120)
        generator = GenerateChatReply(
            conversation_repository=SimpleNamespace(),
            context_provider=SimpleNamespace(),
            summary_updater=SimpleNamespace(),
            memory_scheduler=SimpleNamespace(),
            schedule_repository=PostgresProactiveChatRepository(),
            offload=chat_container.get_chat_blocking_runner(),
        )

        async def owner_check():
            return None

        delivery_repo = _LoopFakeRepository(count=2)
        delivered_channels: list[str] = []

        async def channel_delivery(user_id, channel, prepared, group):
            delivered_channels.append(channel)
            return ChatDeliveryOutcome.SUBMITTED

        delivery_case = ProcessPendingChatDeliveries(
            repository=delivery_repo,
            event_broker=_NoopBroker(),
            lease_seconds=7,
            channel_delivery=channel_delivery,
            retry_delay_seconds=3,
            offload=chat_container.get_chat_blocking_runner(),
        )
        reaped = 0

        def reap_once():
            nonlocal reaped
            reaped += 1

        with psycopg.connect(self.url) as holder:
            holder.execute(
                "SELECT turn_id FROM chat_turn_jobs WHERE turn_id = %s FOR UPDATE",
                (turn_id,),
            )
            prepare_task = asyncio.create_task(
                generator.prepare(
                    user_id="u_remind",
                    message="10分钟后提醒我带伞",
                    conversation_id="conv_remind",
                    owner_ref=turn_id,
                    owner_kind="chat_turn",
                    run_id=run_id,
                    claim_attempt=1,
                    owner_check=owner_check,
                )
            )
            delivery_task = None
            reaper_task = None
            try:
                await _wait_until(
                    lambda: self._turn_lock_is_waited_by_other_session(), timeout=5.0
                )
                self.assertFalse(prepare_task.done())
                with (
                    mock.patch.object(
                        main_module,
                        "settings",
                        _loop_settings(poll_ms=1, reaper_interval=0.01),
                    ),
                    mock.patch.object(
                        main_module,
                        "process_pending_chat_delivery_once",
                        delivery_case.run_once,
                    ),
                    mock.patch.object(
                        main_module,
                        "reap_expired_chat_deliveries_once",
                        reap_once,
                    ),
                ):
                    delivery_task = asyncio.create_task(
                        main_module.run_chat_delivery_loop()
                    )
                    reaper_task = asyncio.create_task(
                        main_module.run_chat_delivery_reaper_loop()
                    )
                    await _wait_until(
                        lambda: len(delivery_repo.submitted_ids) >= 2 and reaped >= 2,
                        timeout=2.0,
                    )
                # 提醒写入仍阻塞在真实行锁上，投递与回收已各自推进。
                self.assertFalse(prepare_task.done())
                self.assertEqual(
                    sorted(delivery_repo.submitted_ids), ["dlv_0", "dlv_1"]
                )
                self.assertGreaterEqual(len(delivered_channels), 2)
                self.assertGreaterEqual(reaped, 2)
            finally:
                holder.commit()
                if delivery_task is not None and reaper_task is not None:
                    await _cancel_tasks([delivery_task, reaper_task])
            try:
                reply = await asyncio.wait_for(prepare_task, timeout=5.0)
            except BaseException:
                if not prepare_task.done():
                    prepare_task.cancel()
                    await asyncio.gather(prepare_task, return_exceptions=True)
                raise
        self.assertIn("已经帮你设置好了", reply.reply)
        self.assertEqual(reply.run_id, run_id)
        self.assertEqual(self._counts(), (1, 1))

    def test_claim_guard_rejects_cancelled_turn_and_creates_nothing(self):
        self._insert_running_turn("turn_cancel", run_id="run_cancel")
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE chat_turn_jobs SET status = 'cancelled', "
                "error_code = 'conversation_cleared' WHERE turn_id = 'turn_cancel'"
            )
        with self.assertRaises(ScheduleOwnerLostError):
            self._create_reminder(
                claim_turn_id="turn_cancel",
                claim_run_id="run_cancel",
                claim_lease_generation=1,
            )
        self.assertEqual(self._counts(), (0, 0))

    def test_claim_guard_rejects_stale_generation_expired_lease_and_reassigned_run(self):
        turn_id = "turn_guard"
        self._insert_running_turn(
            turn_id, run_id="run_guard", generation=2, lease_seconds=120
        )
        with self.assertRaises(ScheduleOwnerLostError):
            self._create_reminder(
                claim_turn_id=turn_id,
                claim_run_id="run_guard",
                claim_lease_generation=1,
            )
        self.assertEqual(self._counts(), (0, 0))

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (turn_id,),
            )
        with self.assertRaises(ScheduleOwnerLostError):
            self._create_reminder(
                claim_turn_id=turn_id,
                claim_run_id="run_guard",
                claim_lease_generation=2,
            )
        self.assertEqual(self._counts(), (0, 0))

        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() + INTERVAL '1 minute', "
                "agent_run_id = 'run_other' WHERE turn_id = %s",
                (turn_id,),
            )
        with self.assertRaises(ScheduleOwnerLostError):
            self._create_reminder(
                claim_turn_id=turn_id,
                claim_run_id="run_guard",
                claim_lease_generation=2,
            )
        self.assertEqual(self._counts(), (0, 0))

        with self.assertRaises(ScheduleOwnerLostError):
            self._create_reminder(
                claim_turn_id="turn_missing",
                claim_run_id="run_guard",
                claim_lease_generation=1,
            )
        self.assertEqual(self._counts(), (0, 0))


class _LoopFakeRepository:
    """投递循环隔离测试用：只模拟 outbound_deliveries 端口。"""

    def __init__(self, count: int):
        self.count = count
        self.claim_leases: list[int] = []
        self.claimed_ids: list[str] = []
        self.submitted_ids: list[str] = []
        self._lock = threading.Lock()

    def claim_delivery(self, lease_seconds: int):
        with self._lock:
            if self.count <= 0:
                return None
            self.count -= 1
            delivery_id = f"dlv_{self.count}"
            self.claim_leases.append(lease_seconds)
            self.claimed_ids.append(delivery_id)
            return {
                "delivery_id": delivery_id,
                "lease_generation": 1,
                "attempt_count": 0,
                "user_id": "u_loop",
                "channel": "wechat",
                "reply_group_id": delivery_id,
            }

    def load_reply_group_by_id(self, user_id: str, reply_group_id: str):
        return SimpleNamespace(reply_group_id=reply_group_id)

    def delivery_claim_is_live(self, delivery_id: str, lease_generation: int) -> bool:
        return True

    def mark_delivery_submitted(self, delivery_id: str, lease_generation: int) -> bool:
        with self._lock:
            self.submitted_ids.append(delivery_id)
        return True


class _NoopBroker:
    async def publish(self, user_id, event):
        return True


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


def _loop_settings(
    poll_ms: int = 2, reaper_interval: float = 3600.0, max_concurrency: int = 1
) -> SimpleNamespace:
    return SimpleNamespace(
        chat_worker_poll_interval_ms=poll_ms,
        chat_turn_lease_seconds=180,
        chat_delivery_poll_interval_ms=poll_ms,
        chat_delivery_reaper_interval_seconds=reaper_interval,
        chat_delivery_max_concurrency=max_concurrency,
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

    async def test_reaper_loop_runs_independently_when_channel_call_hangs_and_fails(self):
        started = asyncio.Event()
        reap_calls = 0

        def failing_reap():
            nonlocal reap_calls
            reap_calls += 1
            raise RuntimeError("reaper down")

        async def hanging_delivery_once():
            started.set()
            await asyncio.Event().wait()
            return False

        with (
            mock.patch.object(
                main_module, "settings", _loop_settings(reaper_interval=0.01)
            ),
            mock.patch.object(
                main_module, "process_pending_chat_delivery_once", hanging_delivery_once
            ),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", failing_reap
            ),
        ):
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            reaper_task = asyncio.create_task(main_module.run_chat_delivery_reaper_loop())
            try:
                await _wait_until(lambda: started.is_set() and reap_calls >= 3)
                self.assertFalse(delivery_task.done())  # 渠道调用仍悬挂在 await 上
                self.assertFalse(reaper_task.done())
                self.assertGreaterEqual(reap_calls, 3)
            finally:
                await _cancel_tasks([delivery_task, reaper_task])

    async def test_single_worker_loop_consumes_each_delivery_once_with_lease(self):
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
        ):
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(
                    lambda: completed >= 4 and len(repository.submitted_ids) >= 4
                )
                self.assertEqual(completed, 4)
                self.assertEqual(max_active, 1)  # 同一时刻最多一个渠道调用在途
            finally:
                await _cancel_tasks([delivery_task])

        # 四条任务各领取一次，使用投递配置的租约；空轮询次数不断言（随调度时序变化）。
        self.assertEqual(
            sorted(repository.claimed_ids), ["dlv_0", "dlv_1", "dlv_2", "dlv_3"]
        )
        self.assertEqual(repository.claim_leases, [7, 7, 7, 7])
        self.assertEqual(len(repository.submitted_ids), 4)
        self.assertEqual(max_active, 1)

    async def test_delivery_loop_advances_while_generation_blocks_in_sync_repository(self):
        claim_entered = threading.Event()
        release_claim = threading.Event()
        claim_entered_at: list[float] = []

        class BlockingTurnRepository:
            def claim_due_turn(self, *args, **kwargs):
                claim_entered_at.append(time.monotonic())
                claim_entered.set()
                release_claim.wait(timeout=5)
                return None

        turn_case = ProcessPendingChatTurns(
            repository=BlockingTurnRepository(),
            reply_generator=SimpleNamespace(),
            request_guard=SimpleNamespace(),
            event_broker=_NoopBroker(),
            timing_policy=SimpleNamespace(),
            lease_seconds=180,
            offload=run_in_thread,
        )

        repository = _LoopFakeRepository(count=3)
        submitted_at: list[float] = []

        async def channel_delivery(user_id, channel, prepared, group):
            submitted_at.append(time.monotonic())
            return ChatDeliveryOutcome.SUBMITTED

        delivery_case = ProcessPendingChatDeliveries(
            repository=repository,
            event_broker=_NoopBroker(),
            lease_seconds=7,
            channel_delivery=channel_delivery,
            retry_delay_seconds=3,
        )

        with (
            mock.patch.object(main_module, "settings", _loop_settings(poll_ms=1)),
            mock.patch.object(
                main_module, "process_pending_chat_turn_once", turn_case.run_once
            ),
            mock.patch.object(
                main_module, "process_pending_chat_delivery_once", delivery_case.run_once
            ),
        ):
            turn_task = asyncio.create_task(main_module.run_chat_turn_loop())
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await _wait_until(lambda: bool(claim_entered_at) and claim_entered.is_set())
                await _wait_until(lambda: len(submitted_at) >= 3, timeout=1.0)
                self.assertFalse(turn_task.done())
                self.assertFalse(release_claim.is_set())  # 生成线程仍阻塞在同步仓储里
                # 投递是在生成同步阻塞期间完成的，而不是等它返回之后。
                self.assertLess(submitted_at[0] - claim_entered_at[0], 1.0)
            finally:
                release_claim.set()
                await _cancel_tasks([turn_task, delivery_task])
        self.assertEqual(len(submitted_at), 3)

    async def test_delivery_loop_advances_other_deliveries_while_one_channel_call_hangs(self):
        repository = _LoopFakeRepository(count=2)
        hanging: list[str] = []
        finished: list[str] = []
        first_started = asyncio.Event()
        release = asyncio.Event()

        async def channel_delivery(user_id, channel, prepared, group):
            delivery_id = group.reply_group_id
            if not hanging:
                hanging.append(delivery_id)
                first_started.set()
                await release.wait()
                return ChatDeliveryOutcome.SUBMITTED
            finished.append(delivery_id)
            return ChatDeliveryOutcome.SUBMITTED

        use_case = ProcessPendingChatDeliveries(
            repository=repository,
            event_broker=_NoopBroker(),
            lease_seconds=7,
            channel_delivery=channel_delivery,
            retry_delay_seconds=3,
        )

        with (
            mock.patch.object(
                main_module, "settings", _loop_settings(poll_ms=1, max_concurrency=2)
            ),
            mock.patch.object(
                main_module, "process_pending_chat_delivery_once", use_case.run_once
            ),
        ):
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            try:
                await asyncio.wait_for(first_started.wait(), timeout=2.0)
                hanging_id = hanging[0]
                await _wait_until(lambda: len(finished) >= 1, timeout=1.0)
                self.assertEqual(finished.count(hanging_id), 0)
                self.assertEqual(repository.claimed_ids.count(hanging_id), 1)
                self.assertEqual(repository.claimed_ids.count(finished[0]), 1)
                self.assertNotIn(hanging_id, repository.submitted_ids)
                self.assertIn(finished[0], repository.submitted_ids)
            finally:
                release.set()
                await _cancel_tasks([delivery_task])

    async def test_delivery_and_reaper_advance_while_generation_owner_check_blocks(self):
        """真实 Chat Worker：owner_check 的同步仓储查询阻塞时，投递与回收仍在推进。"""
        owner_check_entered = threading.Event()
        release_owner_check = threading.Event()

        class OwnerCheckBlockingRepository:
            def __init__(self):
                self.claimed = False

            def claim_due_turn(self, lease_seconds, run_id):
                if self.claimed:
                    return None
                self.claimed = True
                return SimpleNamespace(
                    turn_id="turn_owner",
                    user_id="u_owner",
                    conversation_id="conv_owner",
                    channel="app_chat",
                    input_first_message_id=1,
                    input_last_message_id=1,
                    message_count=1,
                    lease_generation=1,
                )

            def load_batch(self, turn):
                return SimpleNamespace(combined_content="hello", sticker_intent="none")

            def turn_run_owner_state(self, turn_id, run_id, lease_generation):
                owner_check_entered.set()
                release_owner_check.wait(timeout=5)
                return None

            def complete_turn(self, turn, prepared, presentation):
                return None

            def fail_turn(self, turn_id, error_code, lease_generation):
                return False

        class ReplyGeneratorProbe:
            async def prepare(self, **kwargs):
                # 生产 Agent 也是通过 owner_check 回调查询归属。
                reason = kwargs["owner_check"]()
                if inspect.isawaitable(reason):
                    reason = await reason
                self.reason = reason
                return _reply("run_owner")

        async def publish(user_id, event):
            return True

        class Guard:
            def try_acquire(self, user_id):
                return True

            def release(self, user_id):
                return None

        shared_runner = chat_container.get_chat_blocking_runner()
        generator = ReplyGeneratorProbe()
        turn_case = ProcessPendingChatTurns(
            repository=OwnerCheckBlockingRepository(),
            reply_generator=generator,
            request_guard=Guard(),
            event_broker=SimpleNamespace(publish=publish),
            timing_policy=SimpleNamespace(build=lambda **kwargs: object()),
            lease_seconds=180,
            offload=shared_runner,
        )

        delivery_repo = _LoopFakeRepository(count=2)
        submitted_at: list[float] = []

        async def channel_delivery(user_id, channel, prepared, group):
            submitted_at.append(time.monotonic())
            return ChatDeliveryOutcome.SUBMITTED

        delivery_case = ProcessPendingChatDeliveries(
            repository=delivery_repo,
            event_broker=_NoopBroker(),
            lease_seconds=7,
            channel_delivery=channel_delivery,
            retry_delay_seconds=3,
            offload=shared_runner,
        )
        reaped = 0

        def reap_once():
            nonlocal reaped
            reaped += 1

        with (
            mock.patch.object(
                main_module,
                "settings",
                _loop_settings(poll_ms=1, reaper_interval=0.01),
            ),
            mock.patch.object(
                main_module, "process_pending_chat_turn_once", turn_case.run_once
            ),
            mock.patch.object(
                main_module, "process_pending_chat_delivery_once", delivery_case.run_once
            ),
            mock.patch.object(
                main_module, "reap_expired_chat_deliveries_once", reap_once
            ),
        ):
            turn_task = asyncio.create_task(main_module.run_chat_turn_loop())
            delivery_task = asyncio.create_task(main_module.run_chat_delivery_loop())
            reaper_task = asyncio.create_task(main_module.run_chat_delivery_reaper_loop())
            try:
                await _wait_until(owner_check_entered.is_set)
                await _wait_until(
                    lambda: len(submitted_at) >= 2 and reaped >= 2, timeout=1.0
                )
                # 生成仍卡在 owner_check 的同步查询上，投递与回收已各自完成。
                self.assertFalse(release_owner_check.is_set())
                self.assertFalse(turn_task.done())
                self.assertFalse(delivery_task.done())
                self.assertFalse(reaper_task.done())
                self.assertGreaterEqual(len(submitted_at), 2)
                self.assertGreaterEqual(reaped, 2)
                self.assertEqual(
                    sorted(delivery_repo.submitted_ids), ["dlv_0", "dlv_1"]
                )
            finally:
                release_owner_check.set()
                await _cancel_tasks([turn_task, delivery_task, reaper_task])

    async def test_reaper_loop_advances_when_shared_chat_pool_is_saturated(self):
        """共享池四个线程全被占用时，独立 Reaper 仍能开始并完成扫描。"""
        shared = chat_container.get_chat_blocking_runner()
        self.assertEqual(shared.max_workers, settings.chat_db_max_workers)
        release = threading.Event()
        all_busy = threading.Event()
        lock = threading.Lock()
        active = 0

        def occupy():
            nonlocal active
            with lock:
                active += 1
                if active >= shared.max_workers:
                    all_busy.set()
            release.wait(timeout=5)

        occupy_tasks = [
            asyncio.create_task(shared(occupy)) for _ in range(shared.max_workers)
        ]
        queued_started = threading.Event()
        queued_task = None
        reaper_task = None
        reaped = 0

        def reap_once():
            nonlocal reaped
            reaped += 1

        try:
            await _wait_until(all_busy.is_set, timeout=2.0)
            queued_task = asyncio.create_task(shared(lambda: queued_started.set()))
            await asyncio.sleep(0.02)
            self.assertFalse(queued_started.is_set())
            with (
                mock.patch.object(
                    main_module, "settings", _loop_settings(reaper_interval=0.01)
                ),
                mock.patch.object(
                    main_module, "reap_expired_chat_deliveries_once", reap_once
                ),
            ):
                reaper_task = asyncio.create_task(
                    main_module.run_chat_delivery_reaper_loop()
                )
                await _wait_until(lambda: reaped >= 2, timeout=1.0)
                self.assertGreaterEqual(reaped, 2)
                # 共享池里的排队任务仍未开始（池确实满载），Reaper 已完成多轮扫描。
                self.assertFalse(queued_started.is_set())
                self.assertFalse(reaper_task.done())
        finally:
            if reaper_task is not None and not reaper_task.done():
                reaper_task.cancel()
                await asyncio.gather(reaper_task, return_exceptions=True)
            release.set()
            results = await asyncio.gather(*occupy_tasks, return_exceptions=True)
            for result in results:
                self.assertNotIsInstance(result, BaseException)
            if queued_task is not None:
                await queued_task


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
        chat_container.reset_generate_chat_reply_use_case_for_tests()

    def tearDown(self):
        chat_container.reset_generate_chat_reply_use_case_for_tests()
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

        broker = get_chat_event_broker()
        self.assertIs(chat_container.get_process_pending_chat_deliveries_use_case().event_broker, broker)
        async with broker.subscribe("u_a3") as queue:
            with (
                mock.patch.object(main_module, "settings", _loop_settings(poll_ms=5)),
                mock.patch.object(main_module, "process_pending_chat_turn_once", blocked_turn_once),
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
                    event = await asyncio.wait_for(queue.get(), timeout=1.0)
                    self.assertEqual(event.event, "chat.delivery.created")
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
        self.assertIs(deliveries.event_broker, get_chat_event_broker())
        self.assertIs(
            chat_container.get_process_pending_chat_deliveries_use_case(), deliveries
        )

    def test_chat_blocking_runner_is_shared_between_generation_and_delivery(self):
        runner = chat_container.get_chat_blocking_runner()
        self.assertIsInstance(runner, ThreadPoolBlockingRunner)
        self.assertEqual(runner.max_workers, settings.chat_db_max_workers)
        self.assertIs(chat_container.get_chat_blocking_runner(), runner)
        turns = chat_container.get_process_pending_chat_turns_use_case()
        deliveries = chat_container.get_process_pending_chat_deliveries_use_case()
        reply_generator = chat_container.get_generate_chat_reply_use_case()
        self.assertIs(turns._offload, runner)
        self.assertIs(deliveries._offload, runner)
        self.assertIs(reply_generator._offload, runner)
        self.assertGreaterEqual(settings.chat_delivery_max_concurrency, 1)
        self.assertGreaterEqual(settings.chat_db_max_workers, 1)

    def test_reaper_uses_dedicated_single_thread_runner(self):
        shared = chat_container.get_chat_blocking_runner()
        reaper = chat_container.get_chat_reaper_blocking_runner()
        self.assertIsInstance(reaper, ThreadPoolBlockingRunner)
        self.assertIsNot(reaper, shared)
        self.assertEqual(reaper.max_workers, 1)
        self.assertIs(chat_container.get_chat_reaper_blocking_runner(), reaper)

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


class ChatEventBrokerDeliveryReceiptTests(unittest.IsolatedAsyncioTestCase):
    """APP SSE 写入回执：只有事件真实进入至少一个队列才返回 True。"""

    async def test_publish_without_subscriber_returns_false(self):
        broker = ChatEventBroker()
        event = ChatEvent(event="chat.delivery.created", data={"turn_id": "t1"})
        self.assertFalse(await broker.publish("u_nobody", event))

    async def test_publish_with_subscriber_returns_true_and_enqueues_once(self):
        broker = ChatEventBroker()
        event = ChatEvent(event="chat.delivery.created", data={"turn_id": "t1"})
        async with broker.subscribe("u_sub") as queue:
            self.assertTrue(await broker.publish("u_sub", event))
            self.assertEqual(queue.get_nowait(), event)
        # 订阅退出后不再有接收者。
        self.assertFalse(await broker.publish("u_sub", event))


if __name__ == "__main__":
    unittest.main()
