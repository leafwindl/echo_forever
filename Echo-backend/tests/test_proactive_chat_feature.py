# ruff: noqa: ARG002, ARG005
import inspect
import sys
import unittest
from datetime import UTC, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, create_autospec, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.agent.application.execute_tool import ToolExecutor
from features.agent.domain.entities import AgentToolCall, AgentToolStatus, ContentPart
from features.agent.domain.tools import ToolExecutionContext, ToolRegistry
from features.agent.infrastructure.tools.schedule_tools import register_schedule_tools
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.entities import PreparedChatReply
from features.proactive_chat.application.worker import ProcessProactiveChatJobs
from features.proactive_chat.domain.entities import (
    ProactiveChatJob,
    ProactiveChatPreferences,
)


class FakeScheduleRepository:
    def __init__(self, *, enabled=True, allow_echo_scheduling=True):
        self.preference = SimpleNamespace(
            enabled=enabled,
            allow_echo_scheduling=allow_echo_scheduling,
            pause_indefinite=False,
            paused_until=None,
        )
        self.created = []

    def get_preferences(self, _user_id):
        return self.preference

    def create_schedule(self, **kwargs):
        self.created.append(kwargs)
        return SimpleNamespace(
            schedule_id="schedule_test",
            created_by=kwargs["created_by"],
            next_run_at=kwargs["local_datetime"].astimezone(UTC),
            timezone=kwargs["timezone"],
            user_visible_label=kwargs["user_visible_label"],
        )

    def list_schedules(self, _user_id):
        return ()

    def delete_schedule(self, _user_id, _schedule_id):
        return True


class ProactiveScheduleToolTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_reminder_is_created_as_user_request(self):
        repository = FakeScheduleRepository(enabled=False)
        registry = ToolRegistry()
        register_schedule_tools(registry, repository)

        result = await ToolExecutor(registry).execute(
            ToolExecutionContext(
                user_id="user_a",
                conversation_id="conv_a",
                trigger_message="明天晚上八点提醒我喝水",
            ),
            AgentToolCall(
                call_id="schedule",
                tool_name="create_chat_schedule",
                arguments={
                    "intent": "提醒用户喝水",
                    "schedule_type": "once",
                    "local_datetime": "2026-08-09T20:00:00+08:00",
                    "timezone": "Asia/Shanghai",
                    "user_visible_label": "喝水提醒",
                },
            ),
        )

        self.assertEqual(result.status, AgentToolStatus.COMPLETED)
        self.assertEqual(repository.created[0]["created_by"], "user_request")
        self.assertEqual(repository.created[0]["conversation_id"], "conv_a")

    async def test_echo_follow_up_requires_user_permission(self):
        repository = FakeScheduleRepository(enabled=True, allow_echo_scheduling=False)
        registry = ToolRegistry()
        register_schedule_tools(registry, repository)

        result = await ToolExecutor(registry).execute(
            ToolExecutionContext(
                user_id="user_a",
                trigger_message="我下午要去面试",
            ),
            AgentToolCall(
                call_id="schedule",
                tool_name="create_chat_schedule",
                arguments={
                    "intent": "面试后问候一次",
                    "schedule_type": "once",
                    "local_datetime": "2026-08-08T20:00:00+08:00",
                    "timezone": "Asia/Shanghai",
                },
            ),
        )

        self.assertEqual(result.status, AgentToolStatus.FAILED)
        self.assertEqual(result.error_code, "echo_scheduling_disabled")
        self.assertEqual(repository.created, [])

    async def test_echo_follow_up_cannot_create_recurring_schedule(self):
        repository = FakeScheduleRepository()
        registry = ToolRegistry()
        register_schedule_tools(registry, repository)

        result = await ToolExecutor(registry).execute(
            ToolExecutionContext(user_id="user_a", trigger_message="我下午要去面试"),
            AgentToolCall(
                call_id="schedule",
                tool_name="create_chat_schedule",
                arguments={
                    "intent": "面试后问候",
                    "schedule_type": "daily",
                    "local_datetime": datetime(2026, 8, 9, 20, tzinfo=UTC).isoformat(),
                    "timezone": "Asia/Shanghai",
                },
            ),
        )

        self.assertEqual(result.status, AgentToolStatus.FAILED)
        self.assertEqual(result.error_code, "echo_can_only_create_once")


class _DeletedScheduleRepository:
    def __init__(self):
        self.job = ProactiveChatJob(
            job_id="job_deleted",
            schedule_id="schedule_deleted",
            user_id="user_a",
            conversation_id="conversation_a",
            scheduled_for=datetime(2026, 8, 8, 12, tzinfo=UTC),
            status="running",
            attempt_count=1,
            max_attempts=2,
            lease_generation=1,
        )
        self.suppressed = []

    def claim_due_job(self, _lease_seconds, run_id):
        self.last_claim_run_id = run_id
        return self.job

    def job_run_owner_state(self, _job_id, _run_id, _lease_generation):
        return None

    def load_job_context(self, _job):
        return SimpleNamespace(enabled=True), None, "conversation_a"

    def suppress_job(self, job_id, reason, lease_generation=None):
        self.suppressed.append((job_id, reason))


class _DueSpontaneousJobRepository:
    def __init__(self, *, context_changes=()):
        self.job = ProactiveChatJob(
            job_id="job_due",
            schedule_id=None,
            user_id="user_a",
            conversation_id="conversation_a",
            scheduled_for=datetime(2026, 8, 10, 12, tzinfo=UTC),
            status="running",
            attempt_count=1,
            max_attempts=2,
            lease_generation=1,
        )
        self.preference = SimpleNamespace(
            enabled=True,
            allow_spontaneous_chat=True,
            allow_echo_scheduling=True,
            consecutive_unanswered=0,
            pause_indefinite=False,
            paused_until=None,
        )
        self.suppressed = []
        self.context_changes = list(context_changes)
        self.duplicate_delivery = False

    def claim_due_job(self, _lease_seconds, run_id):
        self.last_claim_run_id = run_id
        return self.job

    def job_run_owner_state(self, _job_id, _run_id, _lease_generation):
        return None

    def load_job_context(self, _job):
        return self.preference, None, "conversation_a"

    def is_quiet(self, _preference, _now):
        return False

    def spontaneous_job_context_changed(self, _job):
        return self.context_changes.pop(0) if self.context_changes else False

    def has_recent_assistant_content(self, _user_id, _conversation_id, _segments):
        return self.duplicate_delivery

    def suppress_job(self, job_id, reason, lease_generation=None):
        self.suppressed.append((job_id, reason))


class _DueExplicitScheduleRepository(_DueSpontaneousJobRepository):
    def __init__(self):
        super().__init__()
        self.job = ProactiveChatJob(
            job_id="job_explicit",
            schedule_id="schedule_explicit",
            user_id="user_a",
            conversation_id="conversation_a",
            scheduled_for=datetime(2026, 8, 10, 12, tzinfo=UTC),
            status="running",
            attempt_count=1,
            max_attempts=2,
            lease_generation=1,
        )
        self.schedule = SimpleNamespace(
            schedule_id="schedule_explicit",
            created_by="user_request",
            intent="提醒用户喝水",
            status="active",
        )

    def load_job_context(self, _job):
        return self.preference, self.schedule, "conversation_a"


class ProactiveWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_schedule_job_is_suppressed_without_generating_reply(self):
        repository = _DeletedScheduleRepository()
        reply_generator = SimpleNamespace(prepare=AsyncMock())
        guard = SimpleNamespace(
            try_acquire=lambda _user_id: True,
            release=lambda _user_id: None,
        )
        broker = SimpleNamespace(publish=AsyncMock())
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=broker,
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(repository.suppressed, [("job_deleted", "schedule_deleted")])
        reply_generator.prepare.assert_not_awaited()
        broker.publish.assert_not_awaited()

    async def test_failed_agent_result_is_suppressed_without_delivery(self):
        repository = _DueSpontaneousJobRepository()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(
                return_value=PreparedChatReply(
                    reply="",
                    reply_segments=(),
                    error_code="llm_output_truncated",
                )
            )
        )
        guard = SimpleNamespace(try_acquire=lambda _user_id: True, release=lambda _user_id: None)
        broker = SimpleNamespace(publish=AsyncMock())
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=broker,
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(
            repository.suppressed,
            [("job_due", "agent_failed:llm_output_truncated")],
        )
        broker.publish.assert_not_awaited()

    async def test_failed_planner_result_keeps_specific_error_code_without_delivery(self):
        repository = _DueSpontaneousJobRepository()
        repository.persist_delivery = Mock()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(
                return_value=PreparedChatReply(
                    reply="",
                    reply_segments=(),
                    error_code="planner_output_invalid",
                )
            )
        )
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=SimpleNamespace(
                try_acquire=lambda _user_id: True,
                release=lambda _user_id: None,
            ),
            event_broker=SimpleNamespace(publish=AsyncMock()),
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(repository.suppressed, [("job_due", "planner_output_invalid")])
        repository.persist_delivery.assert_not_called()

    async def test_internal_control_output_is_suppressed_before_persistence(self):
        repository = _DueSpontaneousJobRepository()
        repository.persist_delivery = Mock()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(
                return_value=PreparedChatReply(
                    reply="（本条消息为系统生成，无实际文本内容）",
                    reply_segments=("（本条消息为系统生成，无实际文本内容）",),
                )
            )
        )
        guard = SimpleNamespace(try_acquire=lambda _user_id: True, release=lambda _user_id: None)
        broker = SimpleNamespace(publish=AsyncMock())
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=broker,
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(repository.suppressed, [("job_due", "agent_output_rejected")])
        repository.persist_delivery.assert_not_called()
        broker.publish.assert_not_awaited()

    async def test_changed_spontaneous_context_is_suppressed_before_generation(self):
        repository = _DueSpontaneousJobRepository(context_changes=(True,))
        reply_generator = SimpleNamespace(prepare=AsyncMock())
        guard = SimpleNamespace(try_acquire=lambda _user_id: True, release=lambda _user_id: None)
        broker = SimpleNamespace(publish=AsyncMock())
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=broker,
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(
            repository.suppressed,
            [("job_due", "spontaneous_context_changed")],
        )
        reply_generator.prepare.assert_not_awaited()
        broker.publish.assert_not_awaited()

    async def test_context_change_during_generation_is_suppressed_before_persistence(self):
        repository = _DueSpontaneousJobRepository(context_changes=(False, True))
        repository.persist_delivery = Mock()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(
                return_value=PreparedChatReply(
                    reply="Good morning",
                    reply_segments=("Good morning",),
                )
            )
        )
        guard = SimpleNamespace(try_acquire=lambda _user_id: True, release=lambda _user_id: None)
        broker = SimpleNamespace(publish=AsyncMock())
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=broker,
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(
            repository.suppressed,
            [("job_due", "spontaneous_context_changed")],
        )
        repository.persist_delivery.assert_not_called()
        broker.publish.assert_not_awaited()

    async def test_proactive_prompt_forbids_assuming_current_user_activity(self):
        repository = _DueSpontaneousJobRepository()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(return_value=PreparedChatReply(reply="", reply_segments=()))
        )
        guard = SimpleNamespace(try_acquire=lambda _user_id: True, release=lambda _user_id: None)
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=SimpleNamespace(publish=AsyncMock()),
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        await worker.run_once()

        prompt = reply_generator.prepare.await_args.kwargs["message"]
        self.assertIn("not an incoming user message", prompt)
        self.assertIn("awake, online, reading", prompt)
        self.assertIn("return no user-visible text", prompt)
        self.assertNotIn("text_segments", prompt)
        prepare_kwargs = reply_generator.prepare.await_args.kwargs
        self.assertEqual("", prepare_kwargs["proactive_intent"])
        self.assertFalse(prepare_kwargs["proactive_force_send"])

    async def test_explicit_schedule_forces_send_plan_with_approved_intent(self):
        repository = _DueExplicitScheduleRepository()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(return_value=PreparedChatReply(reply="", reply_segments=()))
        )
        guard = SimpleNamespace(try_acquire=lambda _user_id: True, release=lambda _user_id: None)
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=guard,
            event_broker=SimpleNamespace(publish=AsyncMock()),
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        await worker.run_once()

        prepare_kwargs = reply_generator.prepare.await_args.kwargs
        self.assertEqual("提醒用户喝水", prepare_kwargs["proactive_intent"])
        self.assertTrue(prepare_kwargs["proactive_force_send"])

    async def test_duplicate_spontaneous_delivery_is_suppressed_before_persistence(self):
        repository = _DueSpontaneousJobRepository()
        repository.duplicate_delivery = True
        repository.persist_delivery = Mock()
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(
                return_value=PreparedChatReply(
                    reply="晚上好，有空聊聊吗？",
                    reply_segments=("晚上好，有空聊聊吗？",),
                )
            )
        )
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=SimpleNamespace(
                try_acquire=lambda _user_id: True,
                release=lambda _user_id: None,
            ),
            event_broker=SimpleNamespace(publish=AsyncMock()),
            timing_policy=SimpleNamespace(),
            lease_seconds=30,
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(repository.suppressed, [("job_due", "duplicate_delivery")])
        repository.persist_delivery.assert_not_called()

    async def test_delivery_items_include_sticker_for_wechat(self):
        repository = _DueSpontaneousJobRepository()
        repository.persist_delivery = Mock(
            return_value=[
                {
                    "message_id": "msg_proactive",
                    "message_type": "text",
                    "content": "给你看个表情",
                    "reply_group_id": "group_proactive",
                }
            ]
        )
        sticker = ContentPart(
            type="sticker",
            sticker_id="stk_a",
            url="https://api.example.com/static/stickers/a.png",
            after_text_index=0,
        )
        reply_generator = SimpleNamespace(
            prepare=AsyncMock(
                return_value=PreparedChatReply(
                    reply="给你看个表情",
                    reply_segments=("给你看个表情",),
                    content_parts=(sticker,),
                    sticker_placement="after_text",
                )
            )
        )
        worker = ProcessProactiveChatJobs(
            repository=repository,
            reply_generator=reply_generator,
            request_guard=SimpleNamespace(
                try_acquire=lambda _user_id: True,
                release=lambda _user_id: None,
            ),
            event_broker=SimpleNamespace(publish=AsyncMock()),
            timing_policy=SimpleNamespace(
                build=lambda **_kwargs: SimpleNamespace(
                    agent_elapsed_ms=0,
                    initial_delay_ms=0,
                    message_delays_ms=(0,),
                )
            ),
            lease_seconds=30,
        )

        with patch(
            "features.desktop.public.send_wechat_delivery",
            new=AsyncMock(return_value=True),
        ) as delivery:
            processed = await worker.run_once()

        self.assertTrue(processed)
        delivery.assert_awaited_once()
        items = delivery.await_args.kwargs["items"]
        self.assertEqual([item.message_type for item in items], ["text", "sticker"])
        self.assertEqual(items[1].parts[0].sticker_id, "stk_a")


def _signature_generator(prepared):
    """按真实 GenerateChatReply.prepare 签名校验关键字，传错参数名即 TypeError。"""
    generator = create_autospec(GenerateChatReply, instance=True)
    generator.prepare.return_value = prepared
    return generator


class _GoalRepository:
    def __init__(self, *, job):
        self.job = job
        self.goal = SimpleNamespace(
            goal_id=job.goal_id,
            user_id=job.user_id,
            intent="问问面试结果",
            action_intent="",
            plan="",
        )
        self.suppressed = []
        self.failed = []
        self.persisted = False
        self.enabled = True
        self.suppress_accepted = True
        self.goal_settle_accepted = True
        self.goal_reports: list[tuple[str, str]] = []
        self.goal_suppressed: list[tuple[str, str]] = []
        self.goal_failures: list[tuple[str, str]] = []
        self.deferred: list[tuple[str, str]] = []
        self.messages = [
            {
                "message_id": "msg_goal",
                "message_type": "text",
                "content": "面试顺利吗？",
                "reply_group_id": "group_goal",
            }
        ]

    def claim_due_job(self, _lease_seconds, run_id):
        return self.job

    def job_run_owner_state(self, _job_id, _run_id, _lease_generation):
        return None

    def get_goal(self, _goal_id):
        return self.goal

    def load_job_context(self, _job):
        return (
            SimpleNamespace(
                enabled=self.enabled,
                pause_indefinite=False,
                paused_until=None,
            ),
            None,
            "conversation_a",
        )

    def is_quiet(self, _preference, _now):
        return False

    def count_goals_reported_today(self, _user_id):
        return 0

    def persist_delivery(self, **_kwargs):
        self.persisted = True
        if _kwargs.get("goal_result_status") is not None:
            if not self.goal_settle_accepted:
                return []
            self.goal_reports.append(
                (_kwargs["job"].goal_id, _kwargs["goal_result_status"])
            )
        return self.messages

    def complete_goal_job(
        self,
        job,
        *,
        goal_id=None,
        result_status="success",
        result_summary="",
    ):
        if not self.goal_settle_accepted:
            return False
        self.goal_reports.append((goal_id or job.goal_id, result_status))
        return True

    def fail_goal_job(self, job, *, goal_id, error_code, result_summary=""):
        self.goal_failures.append((goal_id, error_code))
        return self.goal_settle_accepted

    def suppress_goal_job(self, job, *, goal_id, reason, result_summary=""):
        if not self.suppress_accepted:
            return False
        self.goal_suppressed.append((goal_id, reason))
        return True

    def suppress_job(self, job_id, reason, lease_generation=None):
        self.suppressed.append((job_id, reason))
        return self.suppress_accepted

    def defer_job_to(self, job_id, defer_until, reason, lease_generation=None):
        self.deferred.append((job_id, reason))
        return True

    def fail_job(self, job, error_code):
        self.failed.append((job.job_id, error_code))
        return True


def _goal_job(goal_id: str = "goal_1") -> ProactiveChatJob:
    return ProactiveChatJob(
        job_id="job_goal",
        goal_id=goal_id,
        schedule_id=None,
        user_id="user_a",
        conversation_id="conversation_a",
        scheduled_for=datetime(2026, 8, 10, 12, tzinfo=UTC),
        status="running",
        attempt_count=0,
        max_attempts=3,
        lease_generation=1,
    )


def _worker(repository, reply_generator) -> ProcessProactiveChatJobs:
    return ProcessProactiveChatJobs(
        repository=repository,
        reply_generator=reply_generator,
        request_guard=SimpleNamespace(
            try_acquire=lambda _user_id: True,
            release=lambda _user_id: None,
        ),
        event_broker=SimpleNamespace(publish=AsyncMock()),
        timing_policy=SimpleNamespace(
            build=lambda **_kwargs: SimpleNamespace(
                agent_elapsed_ms=0,
                initial_delay_ms=0,
                message_delays_ms=(0,),
            )
        ),
        lease_seconds=30,
    )


class A1ProactiveWorkerFencingTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_message_uses_claim_attempt_name(self):
        repository = _DueSpontaneousJobRepository()
        repository.persist_delivery = Mock(return_value=[{"message_id": "msg_a"}])
        reply_generator = _signature_generator(
            PreparedChatReply(reply="早", reply_segments=("早",))
        )
        worker = _worker(repository, reply_generator)

        with patch(
            "features.desktop.public.send_wechat_delivery",
            new=AsyncMock(return_value=True),
        ):
            processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(reply_generator.prepare.await_args.kwargs["claim_attempt"], 1)
        repository.persist_delivery.assert_called_once()

    async def test_goal_text_uses_claim_attempt_name(self):
        repository = _GoalRepository(job=_goal_job())
        reply_generator = _signature_generator(
            PreparedChatReply(reply="面试顺利吗？", reply_segments=("面试顺利吗？",))
        )
        worker = _worker(repository, reply_generator)

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertTrue(repository.persisted)
        self.assertEqual(reply_generator.prepare.await_args.kwargs["claim_attempt"], 1)
        self.assertEqual(repository.goal_reports, [("goal_1", "success")])

    def test_action_entry_keeps_claim_attempt_parameter(self):
        parameters = inspect.signature(
            ProcessProactiveChatJobs._execute_goal_actions
        ).parameters
        self.assertIn("claim_attempt", parameters)
        self.assertNotIn("lease_generation", parameters)

    async def test_old_worker_rejected_goal_failure_write_does_not_touch_goal(self):
        repository = _GoalRepository(job=_goal_job())
        repository.enabled = False
        repository.suppress_accepted = False
        reply_generator = _signature_generator(
            PreparedChatReply(reply="x", reply_segments=("x",))
        )
        worker = _worker(repository, reply_generator)

        processed = await worker.run_once()

        self.assertTrue(processed)
        self.assertEqual(repository.goal_suppressed, [])
        self.assertEqual(repository.goal_failures, [])
        self.assertFalse(repository.persisted)

    async def test_rejected_goal_report_blocks_external_delivery(self):
        repository = _GoalRepository(job=_goal_job(goal_id="goal_action"))
        repository.goal.action_intent = "查天气"
        repository.complete_goal_job = Mock(return_value=False)
        reply_generator = _signature_generator(
            PreparedChatReply(reply="x", reply_segments=("x",))
        )
        worker = _worker(repository, reply_generator)
        worker._execute_goal_actions = AsyncMock(
            return_value=(("今天晴朗",), "success", "", True)
        )

        with (
            patch(
                "features.desktop.public.send_wechat_message",
                new=AsyncMock(return_value=True),
            ) as wechat,
            patch(
                "features.chat.public.deliver_external_assistant_message",
                new=AsyncMock(return_value=True),
            ) as history,
        ):
            processed = await worker.run_once()

        self.assertTrue(processed)
        repository.complete_goal_job.assert_called_once()
        wechat.assert_not_awaited()
        history.assert_not_awaited()

    async def test_executed_action_seals_result_instead_of_deferring_quiet_goal(self):
        repository = _GoalRepository(job=_goal_job(goal_id="goal_action"))
        repository.goal.action_intent = "查天气"
        repository.goal_reports.clear()
        initial = SimpleNamespace(
            enabled=True,
            pause_indefinite=False,
            paused_until=None,
        )
        quiet = ProactiveChatPreferences(
            user_id="user_a",
            enabled=True,
            allow_echo_scheduling=True,
            allow_spontaneous_chat=True,
            timezone="UTC",
            quiet_start=time(0, 0),
            quiet_end=time(23, 59, 59, 999999),
            explicit_reminder_quiet_policy="honor",
            notification_preview=False,
        )
        repository.load_job_context = Mock(
            side_effect=[
                (initial, None, "conversation_a"),
                (quiet, None, "conversation_a"),
            ]
        )
        reply_generator = _signature_generator(
            PreparedChatReply(reply="x", reply_segments=("x",))
        )
        worker = _worker(repository, reply_generator)
        worker._execute_goal_actions = AsyncMock(
            return_value=((), "success", "", True)
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        worker._execute_goal_actions.assert_awaited_once()
        self.assertEqual(repository.goal_reports, [("goal_action", "success")])
        self.assertEqual(repository.goal_suppressed, [])
        self.assertEqual(repository.deferred, [])
        self.assertFalse(repository.persisted)
        repository.load_job_context.assert_called()

    async def test_executed_action_is_not_rescheduled_when_proactive_disabled_later(self):
        repository = _GoalRepository(job=_goal_job(goal_id="goal_action_disabled"))
        repository.goal.action_intent = "查天气"
        initial = SimpleNamespace(
            enabled=True,
            pause_indefinite=False,
            paused_until=None,
        )
        disabled = SimpleNamespace(
            enabled=False,
            pause_indefinite=False,
            paused_until=None,
        )
        repository.load_job_context = Mock(
            side_effect=[
                (initial, None, "conversation_a"),
                (disabled, None, "conversation_a"),
            ]
        )
        reply_generator = _signature_generator(
            PreparedChatReply(reply="x", reply_segments=("x",))
        )
        worker = _worker(repository, reply_generator)
        worker._execute_goal_actions = AsyncMock(
            return_value=((), "success", "", True)
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        worker._execute_goal_actions.assert_awaited_once()
        self.assertEqual(repository.goal_reports, [("goal_action_disabled", "success")])
        self.assertEqual(repository.goal_suppressed, [])
        self.assertEqual(repository.deferred, [])
        self.assertFalse(repository.persisted)

    async def test_unexecuted_action_still_defers_quiet_goal(self):
        repository = _GoalRepository(job=_goal_job(goal_id="goal_action_unexecuted"))
        repository.goal.action_intent = "selfie"
        initial = SimpleNamespace(
            enabled=True,
            pause_indefinite=False,
            paused_until=None,
        )
        quiet = ProactiveChatPreferences(
            user_id="user_a",
            enabled=True,
            allow_echo_scheduling=True,
            allow_spontaneous_chat=True,
            timezone="UTC",
            quiet_start=time(0, 0),
            quiet_end=time(23, 59, 59, 999999),
            explicit_reminder_quiet_policy="honor",
            notification_preview=False,
        )
        repository.load_job_context = Mock(
            side_effect=[
                (initial, None, "conversation_a"),
                (quiet, None, "conversation_a"),
            ]
        )
        reply_generator = _signature_generator(
            PreparedChatReply(reply="x", reply_segments=("x",))
        )
        worker = _worker(repository, reply_generator)
        worker._execute_goal_actions = AsyncMock(
            return_value=((), "failed", "主动执行未完成：empty_reply", False)
        )

        processed = await worker.run_once()

        self.assertTrue(processed)
        worker._execute_goal_actions.assert_awaited_once()
        self.assertEqual(repository.goal_reports, [])
        self.assertEqual(repository.deferred, [("job_goal", "quiet_hours")])
        self.assertFalse(repository.persisted)


if __name__ == "__main__":
    unittest.main()
