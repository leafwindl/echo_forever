"""Trusted APP confirmation closes both explicit-reminder paths.

The fast path and the model tool path must submit the same server-bound
create_chat_schedule operation; confirming it from an authenticated APP request
must execute the real schedule handler exactly once, including when autonomous
Echo scheduling is disabled.
"""

from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shared.security import TokenService


def _bearer(tokens: TokenService, user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens.issue_token(user_id)}"}


class _MemoryScheduleRepository:
    def __init__(self) -> None:
        self.created: list[dict] = []
        self.schedules: dict[str, SimpleNamespace] = {}

    def get_preferences(self, _user_id: str):
        return SimpleNamespace(enabled=False, allow_echo_scheduling=False)

    def create_schedule(self, **kwargs):
        self.created.append(dict(kwargs))
        schedule = SimpleNamespace(
            schedule_id=f"schedule_{len(self.created)}",
            user_visible_label=kwargs.get("user_visible_label", ""),
            intent=kwargs.get("intent", ""),
            created_by=kwargs.get("created_by", ""),
            status="active",
            next_run_at=datetime.now(UTC),
            timezone=kwargs.get("timezone", "Asia/Shanghai"),
        )
        self.schedules[schedule.schedule_id] = schedule
        return schedule

    def list_schedules(self, _user_id: str):
        return tuple(self.schedules.values())

    def delete_schedule(self, _user_id: str, schedule_id: str) -> bool:
        return self.schedules.pop(schedule_id, None) is not None


class TrustedReminderConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def _setup(self):
        from features.agent.application.authorization import (
            ToolTrustGate,
            UserAuthorizationService,
        )
        from features.agent.application.confirmations import ConfirmationService
        from features.agent.application.execute_tool import ToolExecutor
        from features.agent.domain.tools import ToolRegistry
        from features.agent.infrastructure.tools.schedule_tools import (
            register_schedule_tools,
        )

        repo = _MemoryScheduleRepository()
        registry = ToolRegistry()
        register_schedule_tools(registry, repo)
        auth = UserAuthorizationService()
        confirmations = ConfirmationService(auth)
        executor = ToolExecutor(registry, ToolTrustGate(auth), confirmations)
        return repo, auth, confirmations, executor

    async def test_external_fast_reminder_creates_pending_then_one_schedule_via_app_api(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from features.agent.domain.trust import UNTRUSTED_CONFIRMATION_REQUIRED
        from features.chat.application.generate_reply import GenerateChatReply
        from features.chat.interface.router import router

        repo, _auth, confirmations, executor = self._setup()
        use_case = GenerateChatReply(
            conversation_repository=None,
            context_provider=None,
            summary_updater=None,
            memory_scheduler=None,
            schedule_repository=repo,
            confirmation_service=confirmations,
        )

        prepared = await use_case.prepare(
            user_id="user_a",
            message="5分钟后提醒我喝水",
            conversation_id="conv_a",
            conversation_mode="chat",
            message_channel="wechat",
            run_id="run_fast",
        )
        self.assertEqual(prepared.error_code, UNTRUSTED_CONFIRMATION_REQUIRED)
        self.assertEqual(prepared.reply, "")
        self.assertEqual(repo.created, [])
        pending = confirmations.list_for_user("user_a")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].status, "pending")
        self.assertEqual(pending[0].tool_name, "create_chat_schedule")
        self.assertEqual(pending[0].arguments["intent"], "喝水")
        self.assertEqual(pending[0].conversation_id, "conv_a")
        self.assertIn(
            "external_message",
            {source.source_type for source in pending[0].untrusted_sources},
        )

        app = FastAPI()
        app.include_router(router)
        tokens = TokenService(secret="test-reminder-confirmation", expires_in=60)
        owner = _bearer(tokens, "user_a")
        with (
            patch("shared.interface.dependencies._token_service", return_value=tokens),
            patch(
                "features.chat.interface.router.get_default_confirmation_service",
                return_value=confirmations,
            ),
            patch(
                "features.chat.interface.router.get_confirmation_executor", return_value=executor
            ),
        ):
            client = TestClient(app)
            self.assertEqual(client.get("/chat/confirmations").status_code, 401)
            listed = client.get("/chat/confirmations", headers=owner)
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(listed.json()[0]["confirmation_id"], pending[0].confirmation_id)
            self.assertEqual(listed.json()[0]["status"], "pending")

            denied = client.post(
                f"/chat/confirmations/{pending[0].confirmation_id}/confirm",
                headers=_bearer(tokens, "user_b"),
            )
            self.assertEqual(denied.status_code, 404)
            self.assertEqual(repo.created, [])

            confirmed = client.post(
                f"/chat/confirmations/{pending[0].confirmation_id}/confirm",
                headers=owner,
            )
            self.assertEqual(confirmed.status_code, 200)
            self.assertEqual(confirmed.json()["status"], "confirmed")
            self.assertEqual(confirmed.json()["result_status"], "completed")
            self.assertEqual(len(repo.created), 1)
            created = repo.created[0]
            self.assertEqual(created["user_id"], "user_a")
            self.assertEqual(created["conversation_id"], "conv_a")
            self.assertEqual(created["created_by"], "user_request")
            self.assertEqual(created["schedule_type"], "once")
            self.assertEqual(created["intent"], "喝水")

            replayed = client.post(
                f"/chat/confirmations/{pending[0].confirmation_id}/confirm",
                headers=owner,
            )
            self.assertEqual(replayed.status_code, 409)
            self.assertEqual(len(repo.created), 1)

    async def test_tool_path_confirmed_reminder_keeps_explicit_user_semantics(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from features.agent.domain.entities import AgentToolCall, AgentToolStatus
        from features.agent.domain.tools import ToolExecutionContext
        from features.agent.domain.trust import (
            UNTRUSTED_CONFIRMATION_REQUIRED,
            UntrustedSource,
        )
        from features.chat.interface.router import router

        repo, auth, confirmations, executor = self._setup()
        context = ToolExecutionContext(
            user_id="user_a",
            conversation_id="conv_a",
            conversation_mode="chat",
            trigger_message="每天提醒我喝水",
            agent_turn_id="run_tool",
            untrusted_sources=(
                UntrustedSource(source_type="external_message", source_ref="wechat"),
            ),
        )
        result = await executor.execute(
            context,
            AgentToolCall(
                call_id="call_create",
                tool_name="create_chat_schedule",
                arguments={
                    "intent": "喝水",
                    "schedule_type": "daily",
                    "local_datetime": "2026-12-18T09:00:00+08:00",
                    "timezone": "Asia/Shanghai",
                    "user_visible_label": "喝水",
                },
            ),
        )
        self.assertEqual(result.status, AgentToolStatus.FAILED)
        self.assertEqual(result.error_code, UNTRUSTED_CONFIRMATION_REQUIRED)
        self.assertEqual(repo.created, [])
        pending_id = result.data["confirmation_id"]
        self.assertEqual(
            confirmations.list_for_user("user_a")[0].trigger_message,
            "每天提醒我喝水",
        )

        app = FastAPI()
        app.include_router(router)
        tokens = TokenService(secret="test-reminder-confirmation", expires_in=60)
        owner = _bearer(tokens, "user_a")
        with (
            patch("shared.interface.dependencies._token_service", return_value=tokens),
            patch(
                "features.chat.interface.router.get_default_confirmation_service",
                return_value=confirmations,
            ),
            patch(
                "features.chat.interface.router.get_confirmation_executor", return_value=executor
            ),
        ):
            client = TestClient(app)
            approved = client.post(
                f"/chat/confirmations/{pending_id}/confirm",
                headers=owner,
            )
            self.assertEqual(approved.status_code, 200)
            self.assertEqual(approved.json()["status"], "confirmed")
            self.assertEqual(approved.json()["result_status"], "completed")
            replay = client.post(
                f"/chat/confirmations/{pending_id}/confirm",
                headers=owner,
            )
            self.assertEqual(replay.status_code, 409)
        self.assertEqual(len(repo.created), 1)
        created = repo.created[0]
        self.assertEqual(created["created_by"], "user_request")
        self.assertEqual(created["schedule_type"], "daily")
        self.assertEqual(created["intent"], "喝水")
        self.assertEqual(len(auth._grants), 1)
        self.assertEqual(next(iter(auth._grants.values())).consumed_count, 1)


if __name__ == "__main__":
    unittest.main()
