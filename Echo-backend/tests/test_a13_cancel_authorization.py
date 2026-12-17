"""A13-03 end-to-end cancellation authorization regressions.

These tests start at GenerateChatReply.prepare, pass the prepared untrusted
sources through a stand-in orchestrator, and execute the real schedule tool via
ToolExecutor / ToolTrustGate against an in-memory schedule repository.
"""

from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class A13CancelAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def _build(self):
        from features.agent.application.authorization import (
            ToolTrustGate,
            UserAuthorizationService,
        )
        from features.agent.application.execute_tool import ToolExecutor
        from features.agent.domain.tools import ToolRegistry
        from features.agent.domain.trust import UntrustedSource
        from features.agent.infrastructure.tools.schedule_tools import register_schedule_tools

        class MemoryScheduleRepository:
            def __init__(self):
                self.schedules = {
                    "schedule_owned": SimpleNamespace(
                        schedule_id="schedule_owned",
                        user_visible_label="到家",
                        intent="提醒我带伞",
                        status="active",
                        next_run_at=datetime(2026, 8, 17, 0, 0, tzinfo=UTC),
                        timezone="Asia/Shanghai",
                    ),
                    "schedule_weekly": SimpleNamespace(
                        schedule_id="schedule_weekly",
                        user_visible_label="每周复盘",
                        intent="提醒我复盘",
                        status="active",
                        next_run_at=datetime(2026, 8, 18, 0, 0, tzinfo=UTC),
                        timezone="Asia/Shanghai",
                    ),
                }
                self.deleted: list[tuple[str, str]] = []

            def list_schedules(self, user_id):
                if user_id != "user_a":
                    return ()
                return tuple(self.schedules.values())

            def delete_schedule(self, user_id, schedule_id):
                if user_id != "user_a" or schedule_id not in self.schedules:
                    return False
                self.deleted.append((user_id, schedule_id))
                del self.schedules[schedule_id]
                return True

        repo = MemoryScheduleRepository()
        registry = ToolRegistry()
        register_schedule_tools(registry, repo)
        service = UserAuthorizationService()
        gate = ToolTrustGate(service)
        executor = ToolExecutor(registry, gate)
        device_context = UntrustedSource(
            source_type="device_context",
            source_ref="ocr",
        )
        return repo, registry, service, gate, executor, device_context

    def _issue_cancel_grant(self, *, registry, service, gate, arguments: dict):
        from features.agent.domain.tools import ToolExecutionContext
        from features.agent.domain.trust import effect_digest

        definition = registry.get("cancel_chat_schedule")
        parsed = definition.arguments_model.model_validate(arguments)
        context = ToolExecutionContext(
            user_id="user_a",
            conversation_id="conv_a",
            agent_turn_id="run_1",
        )
        effect = gate.effect_for(context, "cancel_chat_schedule", parsed)
        digest = effect_digest(
            user_id=context.user_id,
            conversation_id=context.conversation_id,
            run_id=context.agent_turn_id,
            effect_type=effect.effect_type,
            target=effect.target,
            parameters=effect.parameters,
        )
        return service.issue_grant(
            user_id="user_a",
            conversation_id="conv_a",
            run_id="run_1",
            effect_type=effect.effect_type,
            digest=digest,
        )

    async def _prepare_and_cancel(
        self,
        *,
        executor,
        message: str,
        message_channel: str,
        speaker_role: str | None,
        target_schedule_id: str,
        context_sources=(),
        run_id: str = "run_1",
    ):
        from features.agent.domain.entities import AgentToolCall
        from features.agent.domain.tools import ToolExecutionContext
        from features.chat.application.generate_reply import GenerateChatReply

        captured: dict = {}

        class Provider:
            async def build_context(
                self, user_id, text, conversation_id, conversation_mode, **kwargs
            ):
                return SimpleNamespace(
                    messages=[{"role": "user", "content": text}],
                    untrusted_sources=tuple(context_sources),
                    pause_followup_questions=False,
                    suppress_repeated_greeting=False,
                    temporal_context={},
                )

        class Orchestrator:
            result = None

            async def run(
                self,
                user_id,
                text,
                messages,
                conversation_id=None,
                conversation_mode="chat",
                run_id=None,
                untrusted_sources=(),
                **kwargs,
            ):
                captured.update(kwargs)
                captured["conversation_mode"] = conversation_mode
                captured["run_id"] = run_id
                captured["untrusted_sources"] = tuple(untrusted_sources)
                context = ToolExecutionContext(
                    user_id=user_id,
                    conversation_id=conversation_id or "conv_a",
                    conversation_mode=conversation_mode,
                    agent_turn_id=run_id or "run_1",
                    trigger_message=text,
                    untrusted_sources=tuple(untrusted_sources),
                )
                self.result = await executor.execute(
                    context,
                    AgentToolCall(
                        call_id="cancel_from_prepare",
                        tool_name="cancel_chat_schedule",
                        arguments={"schedule_id": target_schedule_id},
                    ),
                )
                return SimpleNamespace(
                    reply_text="好的",
                    reply_segments=("好的",),
                    sources=(),
                    content_parts=(),
                    sticker_placement=None,
                    run_id=run_id or "run_1",
                    error_code=None,
                    context_notes=(),
                )

        orchestrator = Orchestrator()
        use_case = GenerateChatReply(
            conversation_repository=None,
            context_provider=Provider(),
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=orchestrator,
            schedule_repository=None,
        )
        await use_case.prepare(
            user_id="user_a",
            message=message,
            conversation_id="conv_a",
            conversation_mode="chat",
            message_channel=message_channel,
            speaker_role=speaker_role,
            run_id=run_id,
        )
        return captured, orchestrator.result

    async def test_owner_voice_cancel_without_grant_is_rejected_with_zero_deletes(self):
        from features.agent.domain.entities import AgentToolStatus
        from features.agent.domain.trust import UNTRUSTED_CONFIRMATION_REQUIRED

        for message in ("取消到家", "到家了", "到家", "取消我明天的提醒"):
            with self.subTest(message=message):
                repo, _registry, _service, _gate, executor, device_context = self._build()
                captured, result = await self._prepare_and_cancel(
                    executor=executor,
                    message=message,
                    message_channel="device_voice",
                    speaker_role="owner",
                    context_sources=(device_context,),
                    target_schedule_id="schedule_owned",
                )
                self.assertNotIn("trusted_cancel_schedule_ids", captured)
                self.assertEqual(
                    {source.source_type for source in captured["untrusted_sources"]},
                    {"external_message", "device_context"},
                )
                self.assertEqual(result.status, AgentToolStatus.FAILED)
                self.assertEqual(result.error_code, UNTRUSTED_CONFIRMATION_REQUIRED)
                self.assertEqual(repo.deleted, [])
                self.assertEqual(
                    set(repo.schedules), {"schedule_owned", "schedule_weekly"}
                )

    async def test_matching_grant_cancels_only_target_schedule_once(self):
        from features.agent.domain.entities import AgentToolStatus

        repo, registry, service, gate, executor, device_context = self._build()
        self._issue_cancel_grant(
            registry=registry,
            service=service,
            gate=gate,
            arguments={"schedule_id": "schedule_owned"},
        )
        captured, result = await self._prepare_and_cancel(
            executor=executor,
            message="取消到家",
            message_channel="device_voice",
            speaker_role="owner",
            context_sources=(device_context,),
            target_schedule_id="schedule_owned",
        )
        self.assertEqual(
            {source.source_type for source in captured["untrusted_sources"]},
            {"external_message", "device_context"},
        )
        self.assertEqual(result.status, AgentToolStatus.COMPLETED)
        self.assertEqual(repo.deleted, [("user_a", "schedule_owned")])
        self.assertEqual(set(repo.schedules), {"schedule_weekly"})

    async def test_grant_wrong_target_and_replay_are_rejected_with_zero_extra_deletes(self):
        from features.agent.domain.entities import AgentToolStatus
        from features.agent.domain.trust import UNTRUSTED_CONFIRMATION_REQUIRED

        repo, registry, service, gate, executor, device_context = self._build()
        self._issue_cancel_grant(
            registry=registry,
            service=service,
            gate=gate,
            arguments={"schedule_id": "schedule_owned"},
        )

        # Same grant, another owned schedule: digest mismatch, no deletion.
        _captured, wrong_target = await self._prepare_and_cancel(
            executor=executor,
            message="取消到家",
            message_channel="device_voice",
            speaker_role="owner",
            context_sources=(device_context,),
            target_schedule_id="schedule_weekly",
        )
        self.assertEqual(wrong_target.status, AgentToolStatus.FAILED)
        self.assertEqual(wrong_target.error_code, UNTRUSTED_CONFIRMATION_REQUIRED)
        self.assertEqual(repo.deleted, [])
        self.assertEqual(
            set(repo.schedules), {"schedule_owned", "schedule_weekly"}
        )

        # The mismatched attempt did not consume the grant; the bound target works once.
        _captured, allowed = await self._prepare_and_cancel(
            executor=executor,
            message="取消到家",
            message_channel="device_voice",
            speaker_role="owner",
            context_sources=(device_context,),
            target_schedule_id="schedule_owned",
        )
        self.assertEqual(allowed.status, AgentToolStatus.COMPLETED)
        self.assertEqual(repo.deleted, [("user_a", "schedule_owned")])
        self.assertEqual(set(repo.schedules), {"schedule_weekly"})

        # Consumed grant replayed for the same target: rejected before handler.
        _captured, replay = await self._prepare_and_cancel(
            executor=executor,
            message="取消到家",
            message_channel="device_voice",
            speaker_role="owner",
            context_sources=(device_context,),
            target_schedule_id="schedule_owned",
        )
        self.assertEqual(replay.status, AgentToolStatus.FAILED)
        self.assertEqual(replay.error_code, UNTRUSTED_CONFIRMATION_REQUIRED)
        self.assertEqual(repo.deleted, [("user_a", "schedule_owned")])
        self.assertEqual(set(repo.schedules), {"schedule_weekly"})

    async def test_trusted_direct_app_instruction_still_cancels_without_grant(self):
        from features.agent.domain.entities import AgentToolStatus

        repo, _registry, _service, _gate, executor, _device_context = self._build()
        captured, result = await self._prepare_and_cancel(
            executor=executor,
            message="取消到家",
            message_channel="app_chat",
            speaker_role=None,
            target_schedule_id="schedule_owned",
        )
        self.assertEqual(captured["untrusted_sources"], ())
        self.assertEqual(result.status, AgentToolStatus.COMPLETED)
        self.assertEqual(repo.deleted, [("user_a", "schedule_owned")])
        self.assertEqual(set(repo.schedules), {"schedule_weekly"})
