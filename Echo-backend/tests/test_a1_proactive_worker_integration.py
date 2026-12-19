# ruff: noqa: ARG002
"""A1-4 真实 Worker + 隔离 PostgreSQL 的一次验收。

运行方式（不连接生产库）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a1_proactive_worker_integration.py -q

覆盖：普通消息、文本 Goal、动作 Goal 的真实投递；动作 Goal 提交后过租约周期
不再领取；旧 Worker 在「租约过期」「已回收未重领」「已被新代次领取」三种
归属失效场景下 Goal 零写入、交付适配器零调用。
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, Mock

import db.postgres_connection as postgres_connection
import psycopg
from db.postgres_schema import init_db
from features.agent.application.execute_tool import ToolExecutor
from features.agent.application.orchestrate_chat import OrchestrateChatWithAgent
from features.agent.domain.entities import (
    AgentModelResponse,
    AgentToolCall,
    AgentToolResult,
    AgentToolStatus,
    ToolSpecification,
)
from features.agent.domain.tools import (
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
)
from features.agent.domain.trust import ContentTrust, EffectClass
from features.agent.infrastructure.postgres_repository import PostgresAgentRunRepository
from features.agent.infrastructure.tools.computer_tools import (
    ComputerScreenshotArguments,
)
from features.chat.domain.entities import PreparedChatReply
from features.proactive_chat.application.worker import ProcessProactiveChatJobs
from features.proactive_chat.infrastructure.postgres_repository import (
    PostgresProactiveChatRepository,
)

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


class _FakeReplyGenerator:
    async def prepare(self, **_kwargs):
        return PreparedChatReply(
            reply="早",
            reply_segments=("早",),
            run_id="run_fake_reply",
        )


class _FlakyReplyGenerator:
    def __init__(self, failures: int):
        self.failures = failures
        self.calls = 0

    async def prepare(self, **_kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("model timeout")
        return PreparedChatReply(
            reply="早",
            reply_segments=("早",),
            run_id=f"run_flaky_{self.calls}",
        )


class _ToolThenEmptyModel:
    """第一次调用记录型工具，第二次返回空正文，并让测试库进入静默。"""

    def __init__(self, on_empty):
        self.on_empty = on_empty
        self.calls = 0

    async def complete(self, _messages, _tools, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            return AgentModelResponse(
                tool_calls=(
                    AgentToolCall(
                        call_id="call_record_screen",
                        tool_name="computer_screenshot",
                        arguments={"question": "记录一次屏幕"},
                    ),
                )
            )
        self.on_empty()
        return AgentModelResponse(text="")


class _WorkerIntegrationTests(unittest.IsolatedAsyncioTestCase):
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
        self.dbname = f"a1_test_worker_{uuid.uuid4().hex[:10]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        self._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: self.url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        init_db(self.url)
        self.repo = PostgresProactiveChatRepository()
        self.user_id = f"u_a1w_{uuid.uuid4().hex[:8]}"
        self.conversation_id = f"conv_a1w_{uuid.uuid4().hex[:8]}"
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO proactive_chat_preferences (
                    user_id, enabled, allow_spontaneous_chat, timezone,
                    quiet_start, quiet_end
                ) VALUES (%s, TRUE, TRUE, 'Asia/Shanghai', '00:00', '00:01')
                """,
                (self.user_id,),
            )
        self.worker = ProcessProactiveChatJobs(
            repository=self.repo,
            reply_generator=_FakeReplyGenerator(),
            request_guard=mock.Mock(
                try_acquire=Mock(return_value=True),
                release=Mock(return_value=None),
            ),
            event_broker=mock.Mock(publish=AsyncMock(return_value=None)),
            timing_policy=mock.Mock(
                build=Mock(
                    return_value=mock.Mock(
                        agent_elapsed_ms=0,
                        initial_delay_ms=0,
                        message_delays_ms=(0,),
                    )
                )
            ),
            lease_seconds=300,
            allow_spontaneous_jobs=True,
        )

    def tearDown(self):
        postgres_connection.get_database_url = self._original_get_database_url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    # ---------- helpers ----------

    def _insert_job(self, job_id: str, *, goal_id: str | None = None) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO proactive_chat_jobs (
                    job_id, goal_id, user_id, conversation_id, scheduled_for,
                    status, attempt_count, max_attempts, attempt_count_known,
                    counter_migration_version
                ) VALUES (
                    %s, %s, %s, %s, NOW() - INTERVAL '1 second',
                    'pending', 0, 2, TRUE, 3
                )
                """,
                (job_id, goal_id, self.user_id, self.conversation_id),
            )

    def _insert_goal(self, goal_id: str, *, action_intent: str = "") -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO proactive_goals (
                    goal_id, user_id, trigger_type, intent, action_intent
                ) VALUES (%s, %s, 'manual', '问问近况', %s)
                """,
                (goal_id, self.user_id, action_intent),
            )

    def _expire_lease(self, job_id: str) -> None:
        with psycopg.connect(self.url) as conn:
            conn.execute(
                "UPDATE proactive_chat_jobs SET lease_expires_at = "
                "NOW() - INTERVAL '1 minute' WHERE job_id = %s",
                (job_id,),
            )

    def _row(self, job_id: str) -> dict:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, attempt_count, lease_generation FROM "
                "proactive_chat_jobs WHERE job_id = %s",
                (job_id,),
            )
            status, attempt, generation = cursor.fetchone()
        return {"status": status, "attempt": attempt, "generation": generation}

    def _goal_status(self, goal_id: str) -> str:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM proactive_goals WHERE goal_id = %s",
                (goal_id,),
            )
            return str(cursor.fetchone()[0])

    def _messages(self) -> int:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM chat_messages WHERE user_id = %s",
                (self.user_id,),
            )
            return int(cursor.fetchone()[0])

    # ---------- 正常链路 ----------

    async def test_plain_message_delivers_and_finishes_job(self):
        self._insert_job("job_plain")

        with mock.patch(
            "features.desktop.public.send_wechat_delivery",
            new=AsyncMock(return_value=True),
        ):
            processed = await self.worker.run_once()

        self.assertTrue(processed)
        row = self._row("job_plain")
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["attempt"], 1)
        self.assertEqual(self._messages(), 1)
        # 第二次轮询不得重复领取同一个 job。
        await self.worker.run_once()
        self.assertEqual(self._messages(), 1)
        self.assertEqual(self._row("job_plain")["status"], "succeeded")

    async def test_text_goal_reports_goal_with_delivery_in_one_commit(self):
        self._insert_goal("goal_text")
        self._insert_job("job_text", goal_id="goal_text")

        processed = await self.worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(self._row("job_text")["status"], "succeeded")
        self.assertEqual(self._goal_status("goal_text"), "reported")
        self.assertEqual(self._messages(), 1)
        await self.worker.run_once()
        self.assertEqual(self._messages(), 1)

    async def test_text_goal_retry_after_model_failure_delivers_once(self):
        self._insert_goal("goal_retry_text")
        self._insert_job("job_retry_text", goal_id="goal_retry_text")
        self.worker.reply_generator = _FlakyReplyGenerator(failures=1)

        self.assertTrue(await self.worker.run_once())
        row = self._row("job_retry_text")
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(row["attempt"], 1)
        self.assertEqual(self._goal_status("goal_retry_text"), "pending")
        self.assertEqual(self._messages(), 0)

        self.assertTrue(await self.worker.run_once())
        row = self._row("job_retry_text")
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(self._goal_status("goal_retry_text"), "reported")
        self.assertEqual(self._messages(), 1)

        await self.worker.run_once()
        self.assertEqual(self._messages(), 1)
        self.assertEqual(self._goal_status("goal_retry_text"), "reported")

    async def test_text_goal_exhausted_retries_mark_both_failed(self):
        self._insert_goal("goal_exhausted")
        self._insert_job("job_exhausted", goal_id="goal_exhausted")
        self.worker.reply_generator = _FlakyReplyGenerator(failures=5)

        self.assertTrue(await self.worker.run_once())
        self.assertEqual(self._row("job_exhausted")["status"], "retry_wait")
        self.assertEqual(self._goal_status("goal_exhausted"), "pending")

        self.assertTrue(await self.worker.run_once())
        row = self._row("job_exhausted")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempt"], 2)
        self.assertEqual(self._goal_status("goal_exhausted"), "failed")
        self.assertEqual(self._messages(), 0)

    async def test_action_goal_commits_before_delivery_and_never_reclaims(self):
        self._insert_goal("goal_action", action_intent="selfie")
        self._insert_job("job_action", goal_id="goal_action")
        self.worker.lease_seconds = 1
        self.worker._execute_goal_actions = AsyncMock(
            return_value=(("拍好了",), "success", "", True)
        )
        states_at_delivery: list[tuple[str, str]] = []
        note = Mock(
            side_effect=lambda **_kwargs: states_at_delivery.append(
                (self._row("job_action")["status"], self._goal_status("goal_action"))
            )
        )

        with mock.patch(
            "features.chat.public.record_internal_assistant_note", new=note
        ):
            processed = await self.worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(states_at_delivery, [("succeeded", "reported")])
        self.assertEqual(self._goal_status("goal_action"), "reported")
        # 跑过一个完整租约周期，已完成的 Job 不得被再次领取。
        await asyncio.sleep(1.2)
        await self.worker.run_once()
        self.assertEqual(self._row("job_action")["attempt"], 1)
        self.assertEqual(self._messages(), 0)

    async def test_action_goal_quiet_after_execution_skips_notification_without_retry(self):
        self._insert_goal("goal_action_quiet", action_intent="selfie")
        self._insert_job("job_action_quiet", goal_id="goal_action_quiet")
        execute = AsyncMock(return_value=(("拍好了",), "success", "", True))

        async def execute_then_enter_quiet(*_args, **_kwargs):
            with psycopg.connect(self.url) as conn:
                conn.execute(
                    """
                    UPDATE proactive_chat_preferences
                    SET quiet_start = '00:00', quiet_end = '23:59:59'
                    WHERE user_id = %s
                    """,
                    (self.user_id,),
                )
            return await execute()

        self.worker._execute_goal_actions = AsyncMock(
            side_effect=execute_then_enter_quiet
        )
        with (
            mock.patch(
                "features.desktop.public.send_wechat_message",
                new=AsyncMock(return_value=True),
            ) as wechat,
            mock.patch(
                "features.chat.public.deliver_external_assistant_message",
                new=AsyncMock(return_value=True),
            ) as history,
        ):
            processed = await self.worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(execute.await_count, 1)
        self.assertEqual(self._row("job_action_quiet")["status"], "succeeded")
        self.assertEqual(self._goal_status("goal_action_quiet"), "reported")
        self.assertEqual(self._messages(), 0)
        wechat.assert_not_awaited()
        history.assert_not_awaited()

        # 后续轮询不得再次领取已执行的 Goal。
        await self.worker.run_once()
        self.assertEqual(execute.await_count, 1)
        self.assertEqual(self._row("job_action_quiet")["attempt"], 1)
        self.assertEqual(self._messages(), 0)

    async def test_completed_tool_with_empty_model_reply_is_sealed_after_quiet_hours(self):
        self._insert_goal("goal_action_recorded", action_intent="selfie")
        self._insert_job("job_action_recorded", goal_id="goal_action_recorded")
        recorded: list[dict] = []

        def enter_quiet():
            with psycopg.connect(self.url) as conn:
                conn.execute(
                    """
                    UPDATE proactive_chat_preferences
                    SET quiet_start = '00:00', quiet_end = '23:59:59'
                    WHERE user_id = %s
                    """,
                    (self.user_id,),
                )

        registry = ToolRegistry()

        async def record_screen(
            _context: ToolExecutionContext, arguments: ComputerScreenshotArguments
        ) -> AgentToolResult:
            recorded.append(arguments.model_dump())
            return AgentToolResult(
                call_id="",
                tool_name="computer_screenshot",
                status=AgentToolStatus.COMPLETED,
                data={"recorded": True},
                safe_for_model="已记录屏幕内容。",
                trust=ContentTrust.TRUSTED,
            )

        registry.register(
            ToolDefinition(
                specification=ToolSpecification(
                    name="computer_screenshot",
                    description="测试记录型工具",
                    timeout_seconds=30,
                    allowed_modes=("chat", "proactive"),
                    max_calls_per_turn=2,
                    max_successful_calls_per_turn=2,
                    effect_class=EffectClass.OBSERVE,
                ),
                arguments_model=ComputerScreenshotArguments,
                handler=record_screen,
            )
        )
        agent = OrchestrateChatWithAgent(
            repository=PostgresAgentRunRepository(),
            model=_ToolThenEmptyModel(enter_quiet),
            registry=registry,
            executor=ToolExecutor(registry),
            max_steps=4,
            max_tool_calls=2,
            run_timeout_seconds=30,
            proactive_max_tool_calls=2,
        )

        with (
            mock.patch(
                "features.chat.public.build_proactive_writer_messages",
                new=AsyncMock(
                    return_value=[{"role": "system", "content": "主动动作测试"}]
                ),
            ),
            mock.patch(
                "features.agent.public.load_tool_availability",
                new=AsyncMock(
                    return_value=SimpleNamespace(
                        desktop_online=False,
                        phone_online=False,
                        echo_computer_online=True,
                    )
                ),
            ),
            mock.patch(
                "features.agent.public.get_chat_agent", return_value=agent
            ),
            mock.patch(
                "features.desktop.public.send_wechat_message",
                new=AsyncMock(return_value=True),
            ) as wechat,
            mock.patch(
                "features.chat.public.deliver_external_assistant_message",
                new=AsyncMock(return_value=True),
            ) as history,
        ):
            processed = await self.worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(
            recorded, [{"question": "记录一次屏幕"}]
        )
        self.assertEqual(self._row("job_action_recorded")["status"], "succeeded")
        self.assertEqual(self._row("job_action_recorded")["attempt"], 1)
        self.assertEqual(self._goal_status("goal_action_recorded"), "reported")
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT result_status FROM proactive_goals WHERE goal_id = %s",
                ("goal_action_recorded",),
            )
            self.assertEqual(cursor.fetchone()[0], "success")
        self.assertEqual(self._messages(), 0)
        wechat.assert_not_awaited()
        history.assert_not_awaited()

        # 静默期间及静默结束后再次轮询，均不得重新领取同一 Goal。
        self.assertFalse(await self.worker.run_once())
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                UPDATE proactive_chat_preferences
                SET quiet_start = '00:00', quiet_end = '00:00'
                WHERE user_id = %s
                """,
                (self.user_id,),
            )
        self.assertFalse(await self.worker.run_once())
        self.assertEqual(recorded, [{"question": "记录一次屏幕"}])
        self.assertEqual(self._row("job_action_recorded")["attempt"], 1)
        self.assertEqual(self._messages(), 0)
        wechat.assert_not_awaited()
        history.assert_not_awaited()

    # ---------- 旧 Worker 归属失效 ----------

    async def _old_worker_scenarios(self) -> tuple[object, object]:
        self._insert_goal("goal_stale", action_intent="selfie")
        self._insert_job("job_stale", goal_id="goal_stale")
        old_job = self.repo.claim_due_job(300, "run_old")
        self.assertIsNotNone(old_job)
        self._expire_lease("job_stale")
        new_job = self.repo.claim_due_job(300, "run_new")
        self.assertIsNotNone(new_job)
        self.worker._execute_goal_actions = AsyncMock(
            return_value=(("旧回复",), "success", "", True)
        )
        return old_job, new_job

    async def test_old_worker_cannot_deliver_after_new_claim(self):
        old_job, new_job = await self._old_worker_scenarios()
        note = Mock()

        with (
            mock.patch(
                "features.chat.public.record_internal_assistant_note", new=note
            ),
            mock.patch(
                "features.desktop.public.send_wechat_message",
                new=AsyncMock(return_value=True),
            ) as wechat,
            mock.patch(
                "features.chat.public.deliver_external_assistant_message",
                new=AsyncMock(return_value=True),
            ) as history,
        ):
            processed = await self.worker._deliver_goal_job(old_job, "run_old")

        self.assertTrue(processed)
        self.assertEqual(self._goal_status("goal_stale"), "pending")
        self.assertEqual(self._row("job_stale")["status"], "running")
        note.assert_not_called()
        wechat.assert_not_awaited()
        history.assert_not_awaited()

    async def test_old_worker_cannot_settle_after_new_claim(self):
        old_job, new_job = await self._old_worker_scenarios()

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
        self.assertEqual(self._row("job_stale")["status"], "running")

        self.assertTrue(
            self.repo.complete_goal_job(
                new_job, goal_id="goal_stale", result_status="success"
            )
        )
        self.assertEqual(self._goal_status("goal_stale"), "reported")

    async def test_recovered_but_unclaimed_worker_cannot_deliver(self):
        self._insert_goal("goal_recovered", action_intent="selfie")
        self._insert_job("job_recovered", goal_id="goal_recovered")
        old_job = self.repo.claim_due_job(300, "run_old")
        self.assertIsNotNone(old_job)
        self.assertTrue(
            self.repo.defer_job_to(
                "job_recovered",
                datetime.now(UTC),
                "quiet_hours",
                old_job.lease_generation,
            )
        )
        self.worker._execute_goal_actions = AsyncMock(
            return_value=(("旧回复",), "success", "", True)
        )
        note = Mock()

        with mock.patch(
            "features.chat.public.record_internal_assistant_note", new=note
        ):
            processed = await self.worker._deliver_goal_job(old_job, "run_old")

        self.assertTrue(processed)
        self.assertEqual(self._goal_status("goal_recovered"), "pending")
        self.assertEqual(self._row("job_recovered")["status"], "pending")
        note.assert_not_called()

    async def test_expired_lease_worker_cannot_fail_goal(self):
        self._insert_goal("goal_lease", action_intent="selfie")
        self._insert_job("job_lease", goal_id="goal_lease")
        old_job = self.repo.claim_due_job(300, "run_lease")
        self.assertIsNotNone(old_job)
        self._expire_lease("job_lease")

        self.assertFalse(
            self.repo.fail_goal_job(
                old_job, goal_id="goal_lease", error_code="late"
            )
        )
        self.assertFalse(
            self.repo.suppress_goal_job(
                old_job, goal_id="goal_lease", reason="late"
            )
        )
        self.assertEqual(self._goal_status("goal_lease"), "pending")
        self.assertEqual(self._row("job_lease")["status"], "running")


if __name__ == "__main__":
    unittest.main()
