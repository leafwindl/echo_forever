from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.presence.application.presence_service import PresenceService
from features.presence.domain.entities import (
    PresenceContext,
    PresenceMessage,
    PresenceState,
)
from features.presence.domain.ports import PresenceContactPermission
from features.proactive_chat.application.worker import ProcessProactiveChatJobs
from features.proactive_chat.domain.contact_policy import (
    ContactKind,
    decide_contact,
)
from features.proactive_chat.domain.entities import (
    ProactiveChatJob,
    ProactiveChatPreferences,
)
from features.proactive_chat import public as proactive_public
from tests.test_presence_feature import FakeGenerator, FakeRepository
from features.chat.domain.entities import PreparedChatReply

NOW = datetime(2026, 8, 10, 14, 30, tzinfo=UTC)


def _prefs(**overrides) -> ProactiveChatPreferences:
    values = {
        "user_id": "user_a",
        "enabled": True,
        "allow_echo_scheduling": True,
        "allow_spontaneous_chat": True,
        "timezone": "UTC",
        "quiet_start": time(14, 0),
        "quiet_end": time(15, 0),
        "explicit_reminder_quiet_policy": "honor",
        "notification_preview": False,
    }
    values.update(overrides)
    return ProactiveChatPreferences(**values)


class ContactPolicyMatrixTests(unittest.TestCase):
    def test_master_switch_blocks_all_self_initiated_kinds(self):
        pref = _prefs(enabled=False, quiet_start=time(0, 0), quiet_end=time(0, 0))
        for kind, creator in (
            (ContactKind.SPONTANEOUS, None),
            (ContactKind.PRESENCE_GOAL, None),
            (ContactKind.SCHEDULE, "echo_agent"),
            (ContactKind.SCHEDULE, "system_policy"),
        ):
            decision = decide_contact(
                pref, kind=kind, now=NOW, schedule_created_by=creator
            )
            self.assertEqual(decision.outcome, "suppress")
            self.assertEqual(decision.reason, "proactive_disabled")

    def test_master_switch_on_and_spontaneous_off_blocks_natural_paths(self):
        pref = _prefs(allow_spontaneous_chat=False, quiet_start=time(0, 0), quiet_end=time(0, 0))
        for kind, creator in (
            (ContactKind.SPONTANEOUS, None),
            (ContactKind.PRESENCE_GOAL, None),
        ):
            decision = decide_contact(
                pref, kind=kind, now=NOW, schedule_created_by=creator
            )
            self.assertEqual(decision.reason, "spontaneous_disabled")
        echo_decision = decide_contact(
            pref,
            kind=ContactKind.SCHEDULE,
            now=NOW,
            schedule_created_by="echo_agent",
        )
        self.assertEqual(echo_decision.outcome, "suppress")
        self.assertEqual(echo_decision.reason, "spontaneous_disabled")
        for creator in ("system_policy", None):
            policy_decision = decide_contact(
                pref,
                kind=ContactKind.SCHEDULE,
                now=NOW,
                schedule_created_by=creator,
            )
            self.assertEqual(policy_decision.outcome, "suppress")
            self.assertEqual(policy_decision.reason, "spontaneous_disabled")
        explicit = decide_contact(
            pref,
            kind=ContactKind.SCHEDULE,
            now=NOW,
            schedule_created_by="user_request",
        )
        self.assertEqual(explicit.outcome, "send")
        allowed = decide_contact(
            _prefs(allow_spontaneous_chat=True, quiet_start=time(0, 0), quiet_end=time(0, 0)),
            kind=ContactKind.SCHEDULE,
            now=NOW,
            schedule_created_by="echo_agent",
        )
        self.assertEqual(allowed.outcome, "send")

    def test_echo_scheduling_toggle_only_blocks_echo_schedule(self):
        pref = _prefs(allow_echo_scheduling=False, quiet_start=time(0, 0), quiet_end=time(0, 0))
        echo = decide_contact(
            pref, kind=ContactKind.SCHEDULE, now=NOW, schedule_created_by="echo_agent"
        )
        self.assertEqual(echo.reason, "echo_scheduling_disabled")
        for kind in (ContactKind.SPONTANEOUS, ContactKind.PRESENCE_GOAL):
            self.assertEqual(decide_contact(pref, kind=kind, now=NOW).outcome, "send")
        explicit = decide_contact(
            pref, kind=ContactKind.SCHEDULE, now=NOW, schedule_created_by="user_request"
        )
        self.assertEqual(explicit.outcome, "send")

    def test_pause_and_unanswered_block_self_initiated_but_not_explicit_reminder(self):
        for pref in (
            _prefs(pause_indefinite=True, quiet_start=time(0, 0), quiet_end=time(0, 0)),
            _prefs(consecutive_unanswered=2, quiet_start=time(0, 0), quiet_end=time(0, 0)),
        ):
            for kind, creator in (
                (ContactKind.SPONTANEOUS, None),
                (ContactKind.PRESENCE_GOAL, None),
                (ContactKind.SCHEDULE, "echo_agent"),
            ):
                decision = decide_contact(
                    pref, kind=kind, now=NOW, schedule_created_by=creator
                )
                self.assertEqual(decision.outcome, "suppress")
            explicit = decide_contact(
                pref,
                kind=ContactKind.SCHEDULE,
                now=NOW,
                schedule_created_by="user_request",
            )
            self.assertEqual(explicit.outcome, "send")

    def test_quiet_hours_defer_self_initiated_and_honor_explicit_reminder(self):
        pref = _prefs()
        for kind, creator in (
            (ContactKind.SPONTANEOUS, None),
            (ContactKind.PRESENCE_GOAL, None),
            (ContactKind.SCHEDULE, "echo_agent"),
        ):
            decision = decide_contact(
                pref, kind=kind, now=NOW, schedule_created_by=creator
            )
            self.assertEqual(decision.outcome, "defer")
            self.assertEqual(decision.reason, "quiet_hours")
            self.assertEqual(decision.defer_until, datetime(2026, 8, 10, 15, 0, tzinfo=UTC))
        explicit = decide_contact(
            pref, kind=ContactKind.SCHEDULE, now=NOW, schedule_created_by="user_request"
        )
        self.assertEqual(explicit.outcome, "send")
        defer_explicit = decide_contact(
            _prefs(explicit_reminder_quiet_policy="defer"),
            kind=ContactKind.SCHEDULE,
            now=NOW,
            schedule_created_by="user_request",
        )
        self.assertEqual(defer_explicit.outcome, "defer")


class _WorkerRepository:
    def __init__(
        self,
        *,
        job,
        preference,
        schedule=None,
        goal=None,
        preference_after_generation=None,
    ):
        self.job = job
        self.preference = preference
        self.schedule = schedule
        self.goal = goal
        self.preference_after_generation = preference_after_generation
        self.load_calls = 0
        self.persisted: list[dict[str, object]] = []
        self.suppressed: list[tuple[str, str]] = []
        self.goal_suppressed: list[tuple[str, str]] = []

    def claim_due_job(self, _lease_seconds, _run_id):
        return self.job

    def job_run_owner_state(self, _job_id, _run_id, _lease_generation):
        return None

    def load_job_context(self, _job):
        self.load_calls += 1
        if self.load_calls > 1 and self.preference_after_generation is not None:
            return self.preference_after_generation, self.schedule, "conversation_a"
        return self.preference, self.schedule, "conversation_a"

    def count_goals_reported_today(self, _user_id):
        return 0

    def persist_delivery(self, **kwargs):
        self.persisted.append(kwargs)
        return []

    def spontaneous_job_context_changed(self, _job):
        return False

    def suppress_job(self, job_id, reason, lease_generation=None):
        self.suppressed.append((job_id, reason))

    def get_goal(self, _goal_id):
        return self.goal

    def suppress_goal_job(self, job, *, goal_id, reason, result_summary=""):
        self.goal_suppressed.append((goal_id, reason))
        return True


def _job(*, job_id="job_a", schedule_id=None, goal_id=None) -> ProactiveChatJob:
    return ProactiveChatJob(
        job_id=job_id,
        schedule_id=schedule_id,
        goal_id=goal_id,
        user_id="user_a",
        conversation_id="conversation_a",
        scheduled_for=NOW,
        status="running",
        attempt_count=1,
        max_attempts=2,
        lease_generation=1,
    )


def _worker(repo) -> tuple[ProcessProactiveChatJobs, SimpleNamespace]:
    generator = SimpleNamespace(
        prepare=AsyncMock(
            return_value=PreparedChatReply(reply="", reply_segments=(), error_code=None)
        )
    )
    worker = ProcessProactiveChatJobs(
        repository=repo,
        reply_generator=generator,
        request_guard=SimpleNamespace(
            try_acquire=lambda _user_id: True,
            release=lambda _user_id: None,
        ),
        event_broker=SimpleNamespace(publish=AsyncMock()),
        timing_policy=SimpleNamespace(),
        lease_seconds=30,
    )
    return worker, generator


class ProactivePreferenceEnforcementTests(unittest.IsolatedAsyncioTestCase):
    async def test_spontaneous_job_is_suppressed_when_spontaneous_preferences_off(self):
        pref = _prefs(allow_spontaneous_chat=False)
        repo = _WorkerRepository(job=_job(), preference=pref)
        worker, generator = _worker(repo)

        await worker.run_once()

        self.assertEqual(repo.suppressed, [("job_a", "spontaneous_disabled")])
        generator.prepare.assert_not_awaited()

    async def test_goal_job_is_suppressed_before_generation_when_spontaneous_off(self):
        goal = SimpleNamespace(goal_id="goal_a", intent="问候一下", action_intent="", plan="")
        pref = _prefs(allow_spontaneous_chat=False)
        repo = _WorkerRepository(job=_job(goal_id="goal_a"), preference=pref, goal=goal)
        worker, generator = _worker(repo)

        await worker.run_once()

        self.assertEqual(repo.goal_suppressed, [("goal_a", "spontaneous_disabled")])
        generator.prepare.assert_not_awaited()

    async def test_echo_schedule_obeys_enabled_and_echo_switches(self):
        schedule = SimpleNamespace(
            schedule_id="schedule_a", created_by="echo_agent", intent="问候", status="active"
        )
        cases = (
            (_prefs(enabled=False), "proactive_disabled"),
            (_prefs(allow_echo_scheduling=False), "echo_scheduling_disabled"),
        )
        for pref, reason in cases:
            repo = _WorkerRepository(
                job=_job(schedule_id="schedule_a"), preference=pref, schedule=schedule
            )
            worker, generator = _worker(repo)
            await worker.run_once()
            self.assertEqual(repo.suppressed, [("job_a", reason)])
            generator.prepare.assert_not_awaited()

    async def test_explicit_user_schedule_still_reaches_generation_when_master_off(self):
        schedule = SimpleNamespace(
            schedule_id="schedule_a", created_by="user_request", intent="提醒喝水", status="active"
        )
        pref = _prefs(enabled=False, pause_indefinite=True)
        repo = _WorkerRepository(
            job=_job(schedule_id="schedule_a"), preference=pref, schedule=schedule
        )
        worker, generator = _worker(repo)

        await worker.run_once()

        generator.prepare.assert_awaited_once()
        self.assertIn(("job_a", "agent_skip"), repo.suppressed)

    async def test_preference_disabled_during_generation_suppresses_before_persist(self):
        pref = _prefs(quiet_start=time(0, 0), quiet_end=time(0, 0))
        later_pref = _prefs(
            allow_spontaneous_chat=False,
            quiet_start=time(0, 0),
            quiet_end=time(0, 0),
        )
        repo = _WorkerRepository(
            job=_job(),
            preference=pref,
            preference_after_generation=later_pref,
        )
        worker, generator = _worker(repo)
        generator.prepare.return_value = PreparedChatReply(
            reply="问候", reply_segments=("问候",), error_code=None
        )

        await worker.run_once()

        generator.prepare.assert_awaited_once()
        self.assertGreaterEqual(repo.load_calls, 2)
        self.assertEqual(repo.suppressed, [("job_a", "spontaneous_disabled")])
        self.assertEqual(repo.persisted, [])

    async def test_echo_schedule_disabled_during_generation_is_suppressed(self):
        schedule = SimpleNamespace(
            schedule_id="schedule_a", created_by="echo_agent", intent="问候", status="active"
        )
        pref = _prefs(allow_spontaneous_chat=True, quiet_start=time(0, 0), quiet_end=time(0, 0))
        later_pref = _prefs(
            allow_spontaneous_chat=False,
            quiet_start=time(0, 0),
            quiet_end=time(0, 0),
        )
        repo = _WorkerRepository(
            job=_job(schedule_id="schedule_a"),
            preference=pref,
            schedule=schedule,
            preference_after_generation=later_pref,
        )
        worker, generator = _worker(repo)
        generator.prepare.return_value = PreparedChatReply(
            reply="问候", reply_segments=("问候",), error_code=None
        )

        await worker.run_once()

        self.assertEqual(repo.suppressed, [("job_a", "spontaneous_disabled")])
        self.assertEqual(repo.persisted, [])

    async def test_goal_suppressed_when_spontaneous_disabled_during_generation(self):
        goal = SimpleNamespace(
            goal_id="goal_a",
            user_id="user_a",
            intent="问候一下",
            action_intent="",
            plan="",
        )
        pref = _prefs(quiet_start=time(0, 0), quiet_end=time(0, 0))
        later_pref = _prefs(
            allow_spontaneous_chat=False,
            quiet_start=time(0, 0),
            quiet_end=time(0, 0),
        )
        repo = _WorkerRepository(
            job=_job(goal_id="goal_a"),
            preference=pref,
            goal=goal,
            preference_after_generation=later_pref,
        )
        worker, generator = _worker(repo)
        generator.prepare.return_value = PreparedChatReply(
            reply="问候", reply_segments=("问候",), error_code=None
        )

        await worker.run_once()

        generator.prepare.assert_awaited_once()
        self.assertEqual(repo.goal_suppressed, [("goal_a", "spontaneous_disabled")])
        self.assertEqual(repo.persisted, [])


class _PresencePolicy:
    def __init__(self, allowed: bool, reason: str):
        self.allowed = allowed
        self.reason = reason

    def check_spontaneous(self, user_id, now):
        return PresenceContactPermission(self.allowed, self.reason)


class _PresenceContext:
    async def load(self, user_id, limit):
        last = NOW.replace(hour=8)
        return PresenceContext(
            messages=(PresenceMessage(role="user", content="今天有点累", created_at=last),),
            last_user_message_at=last,
            last_user_text="今天有点累",
            recent_assistant_text="先歇一会儿吧",
        )

    def recent_user_ids(self, limit):
        return ("user_a",)


class PresencePreferenceGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_policy_stops_thoughts_agenda_and_goal_creation(self):
        for reason in ("proactive_disabled", "spontaneous_disabled", "proactive_paused"):
            repo = FakeRepository(PresenceState(user_id="user_a"))
            generator = FakeGenerator()
            service = PresenceService(
                repository=repo,
                context_source=_PresenceContext(),
                memory_source=SimpleNamespace(recall=AsyncMock()),
                thought_generator=generator,
                goal_creator=SimpleNamespace(create_goal=AsyncMock()),
                memory_writer=SimpleNamespace(remember=AsyncMock()),
                quiet_hours=SimpleNamespace(
                    is_quiet=lambda _u, _n: False,
                    can_send_spontaneous=lambda _u, _n: False,
                ),
                contact_policy=_PresencePolicy(False, reason),
                memory_salience_threshold=0.7,
                context_messages=8,
                max_candidate_users=20,
            )

            result = await service.tick("user_a", now=NOW)

            self.assertEqual(result.decision, "skipped")
            self.assertEqual(result.reason, reason)
            self.assertEqual(repo.thoughts, [])
            self.assertEqual(generator.calls, 0)
            self.assertEqual(repo.agenda, [])
            service.goal_creator.create_goal.assert_not_called()
            service.memory_writer.remember.assert_not_awaited()

    async def test_public_goal_entry_blocks_when_preference_off(self):
        fake_repo = SimpleNamespace(
            get_preferences=lambda _uid: _prefs(
                allow_spontaneous_chat=False, quiet_start=time(0, 0), quiet_end=time(0, 0)
            ),
            create_goal=AsyncMock(side_effect=AssertionError("must not create goal")),
        )
        with patch.object(proactive_public, "get_proactive_repository", return_value=fake_repo):
            result = proactive_public.create_proactive_goal(
                user_id="user_a", intent="自然问候"
            )
        self.assertEqual(result, "")
        fake_repo.create_goal.assert_not_called()
