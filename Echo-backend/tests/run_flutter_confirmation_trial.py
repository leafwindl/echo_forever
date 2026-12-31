"""Run the Flutter confirmation screen against a loopback FastAPI instance."""

import asyncio
import json
import secrets
import socket
import sys
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from features.agent.domain.entities import AgentToolCall
from features.agent.domain.tools import ToolExecutionContext
from features.agent.domain.trust import UNTRUSTED_CONFIRMATION_REQUIRED, UntrustedSource
from features.chat.interface.router import router
from shared.config import settings
from shared.interface.dependencies import _token_service
from test_trusted_reminder_confirmation import TrustedReminderConfirmationTests


async def prepare(executor, confirmations):
    ids = {}
    for label in ("approved", "rejected", "expired"):
        context = ToolExecutionContext(
            user_id="flutter_trial",
            conversation_id="test",
            trigger_message="帮我设置提醒",
            agent_turn_id=label,
            untrusted_sources=(UntrustedSource(source_type="external_message", source_ref="wechat"),),
        )
        result = await executor.execute(
            context,
            AgentToolCall(
                call_id=label,
                tool_name="create_chat_schedule",
                arguments={
                    "intent": f"trial-{label}",
                    "user_visible_label": f"trial-{label}",
                    "local_datetime": "2037-01-01T09:00:00",
                },
            ),
        )
        assert result.error_code == UNTRUSTED_CONFIRMATION_REQUIRED
        ids[label] = result.data["confirmation_id"]
    item = confirmations._items[ids["expired"]]
    confirmations._items[item.confirmation_id] = replace(
        item, expires_at=datetime.now(UTC) - timedelta(seconds=1)
    )
    return ids


def main() -> int:
    repo, _, confirmations, executor = TrustedReminderConfirmationTests()._setup()
    ids = asyncio.run(prepare(executor, confirmations))
    assert not repo.created
    app = FastAPI()
    app.include_router(router)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off"))
    with (
        socket.socket() as listener,
        patch("features.chat.interface.router.get_default_confirmation_service", return_value=confirmations),
        patch("features.chat.interface.router.get_confirmation_executor", return_value=executor),
        patch.object(settings, "auth_token_secret", secrets.token_urlsafe(48)),
    ):
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            print(json.dumps({
                **ids,
                "url": f"http://127.0.0.1:{listener.getsockname()[1]}",
                "owner": _token_service().issue_token("flutter_trial"),
                "other": _token_service().issue_token("flutter_stranger"),
            }), flush=True)
            if sys.stdin.readline().strip() == "verify":
                assert [entry["intent"] for entry in repo.created] == ["trial-approved"]
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
