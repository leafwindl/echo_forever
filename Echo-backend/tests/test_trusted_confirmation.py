"""P0: trusted APP confirmation closes the high-risk gate loop."""
from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.agent.application.authorization import (
    ToolTrustGate,
    UserAuthorizationService,
)
from features.agent.application.confirmations import (
    ConfirmationError,
    ConfirmationService,
)
from features.agent.application.execute_tool import ToolExecutor
from features.agent.domain.entities import (
    AgentToolCall,
    AgentToolResult,
    AgentToolStatus,
    ToolSpecification,
)
from features.agent.domain.tools import ToolDefinition, ToolExecutionContext, ToolRegistry
from features.agent.domain.trust import EffectClass, UntrustedSource


class _OperateArgs(BaseModel):
    target_id: str


class TrustedConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def _setup(self, *, calls: list):
        auth = UserAuthorizationService()
        confirmations = ConfirmationService(auth, ttl_seconds=600)

        async def handler(context, arguments):
            calls.append((context.user_id, arguments.target_id))
            return AgentToolResult(
                call_id="handler",
                tool_name="operate_target",
                status=AgentToolStatus.COMPLETED,
                data={"done": arguments.target_id},
            )

        registry = ToolRegistry()
        registry.register(
            ToolDefinition(
                specification=ToolSpecification(
                    name="operate_target",
                    description="test high-risk action",
                    timeout_seconds=5,
                    max_calls_per_turn=4,
                    effect_class=EffectClass.HIGH_RISK,
                ),
                arguments_model=_OperateArgs,
                handler=handler,
            )
        )
        executor = ToolExecutor(registry, ToolTrustGate(auth), confirmations)
        return auth, confirmations, executor

    def _untrusted_context(self, user_id="user_a"):
        return ToolExecutionContext(
            user_id=user_id,
            conversation_id="conv_a",
            conversation_mode="chat",
            agent_turn_id="run_1",
            untrusted_sources=(
                UntrustedSource(source_type="wechat", source_ref="msg_1"),
            ),
        )

    async def test_gate_creates_pending_request_without_side_effect(self):
        calls = []
        _, confirmations, executor = self._setup(calls=calls)
        result = await executor.execute(
            self._untrusted_context(),
            AgentToolCall(call_id="c1", tool_name="operate_target", arguments={"target_id": "t1"}),
        )
        self.assertEqual(result.status, AgentToolStatus.FAILED)
        self.assertEqual(result.error_code, "untrusted_high_risk_requires_confirmation")
        self.assertEqual(calls, [])
        pending_id = result.data["confirmation_id"]
        self.assertEqual(
            [item.confirmation_id for item in confirmations.list_for_user("user_a")],
            [pending_id],
        )
        self.assertEqual(confirmations.list_for_user("user_b"), ())

    async def test_confirm_authorizes_once_bound_to_user_and_arguments(self):
        calls = []
        auth, confirmations, executor = self._setup(calls=calls)
        result = await executor.execute(
            self._untrusted_context(),
            AgentToolCall(call_id="c1", tool_name="operate_target", arguments={"target_id": "t1"}),
        )
        pending_id = result.data["confirmation_id"]

        with self.assertRaises(ConfirmationError) as ctx:
            await confirmations.confirm(
                user_id="user_b", confirmation_id=pending_id, executor=executor
            )
        self.assertEqual(ctx.exception.code, "confirmation_not_found")
        self.assertEqual(calls, [])
        self.assertEqual(len(auth._grants), 0)

        approved = await confirmations.confirm(
            user_id="user_a", confirmation_id=pending_id, executor=executor
        )
        self.assertEqual(approved.status, "confirmed")
        self.assertEqual(approved.result_status, "completed")
        self.assertEqual(approved.result_data, {"done": "t1"})
        self.assertEqual(calls, [("user_a", "t1")])
        self.assertEqual(len(auth._grants), 1)
        self.assertEqual(next(iter(auth._grants.values())).consumed_count, 1)

        with self.assertRaises(ConfirmationError) as replay:
            await confirmations.confirm(
                user_id="user_a", confirmation_id=pending_id, executor=executor
            )
        self.assertEqual(replay.exception.code, "confirmation_invalid_state")
        self.assertEqual(calls, [("user_a", "t1")])

    async def test_reject_and_expiry_execute_nothing(self):
        calls = []
        _, confirmations, executor = self._setup(calls=calls)
        first = await executor.execute(
            self._untrusted_context(),
            AgentToolCall(call_id="c1", tool_name="operate_target", arguments={"target_id": "t1"}),
        )
        rejected = confirmations.reject(
            user_id="user_a", confirmation_id=first.data["confirmation_id"]
        )
        self.assertEqual(rejected.status, "rejected")
        with self.assertRaises(ConfirmationError) as ctx:
            await confirmations.confirm(
                user_id="user_a",
                confirmation_id=first.data["confirmation_id"],
                executor=executor,
            )
        self.assertEqual(ctx.exception.code, "confirmation_invalid_state")

        second = await executor.execute(
            self._untrusted_context(),
            AgentToolCall(call_id="c2", tool_name="operate_target", arguments={"target_id": "t2"}),
        )
        pending_id = second.data["confirmation_id"]
        confirmations._items[pending_id] = replace(
            confirmations._items[pending_id],
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        with self.assertRaises(ConfirmationError) as expired:
            await confirmations.confirm(
                user_id="user_a", confirmation_id=pending_id, executor=executor
            )
        self.assertEqual(expired.exception.code, "confirmation_expired")
        self.assertEqual(calls, [])

    async def test_changed_target_or_digest_is_rejected_before_grant(self):
        calls = []
        auth, confirmations, executor = self._setup(calls=calls)
        result = await executor.execute(
            self._untrusted_context(),
            AgentToolCall(call_id="c1", tool_name="operate_target", arguments={"target_id": "t1"}),
        )
        pending_id = result.data["confirmation_id"]
        confirmations._items[pending_id] = replace(
            confirmations._items[pending_id],
            arguments={"target_id": "t2"},
        )
        with self.assertRaises(ConfirmationError) as ctx:
            await confirmations.confirm(
                user_id="user_a", confirmation_id=pending_id, executor=executor
            )
        self.assertEqual(ctx.exception.code, "confirmation_mismatch")
        self.assertEqual(calls, [])
        self.assertEqual(len(auth._grants), 0)

    async def test_trusted_http_app_route_confirm_reject_and_isolation(self):
        calls = []
        _, confirmations, executor = self._setup(calls=calls)
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.chat.interface.router import router
        from shared.interface.dependencies import CurrentUser, get_current_user

        app = FastAPI()
        app.include_router(router)
        current = {"id": "user_a"}
        app.dependency_overrides[get_current_user] = lambda: CurrentUser(current["id"])
        with patch(
            "features.chat.interface.router.get_default_confirmation_service",
            return_value=confirmations,
        ), patch(
            "features.chat.interface.router.get_confirmation_executor",
            return_value=executor,
        ):
            client = TestClient(app)
            unauthenticated = TestClient(FastAPI())
            self.assertIn(
                unauthenticated.get("/chat/confirmations").status_code, (404, 401, 403)
            )
            first = await executor.execute(
                self._untrusted_context(),
                AgentToolCall(call_id="c1", tool_name="operate_target", arguments={"target_id": "t1"}),
            )
            pending_id = first.data["confirmation_id"]
            listed = client.get("/chat/confirmations")
            self.assertEqual(listed.status_code, 200)
            self.assertEqual(listed.json()[0]["confirmation_id"], pending_id)
            self.assertEqual(listed.json()[0]["status"], "pending")

            current["id"] = "user_b"
            denied = client.post(f"/chat/confirmations/{pending_id}/confirm")
            self.assertEqual(denied.status_code, 404)
            self.assertEqual(calls, [])

            current["id"] = "user_a"
            confirmed = client.post(f"/chat/confirmations/{pending_id}/confirm")
            self.assertEqual(confirmed.status_code, 200)
            self.assertEqual(confirmed.json()["status"], "confirmed")
            self.assertEqual(calls, [("user_a", "t1")])
            replay = client.post(f"/chat/confirmations/{pending_id}/confirm")
            self.assertEqual(replay.status_code, 409)
            self.assertEqual(calls, [("user_a", "t1")])

            second = await executor.execute(
                self._untrusted_context(),
                AgentToolCall(call_id="c2", tool_name="operate_target", arguments={"target_id": "t2"}),
            )
            rejected = client.post(
                f"/chat/confirmations/{second.data['confirmation_id']}/reject"
            )
            self.assertEqual(rejected.status_code, 200)
            self.assertEqual(rejected.json()["status"], "rejected")
            self.assertEqual(calls, [("user_a", "t1")])

    async def test_unauthenticated_chat_router_requires_auth(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.chat.interface.router import router

        app = FastAPI()
        app.include_router(router)
        response = TestClient(app).get("/chat/confirmations")
        self.assertIn(response.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
