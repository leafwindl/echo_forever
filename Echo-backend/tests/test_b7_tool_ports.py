import ast
import runpy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

import pytest
from features.agent.application.execute_tool import ToolExecutor
from features.agent.domain.entities import AgentToolCall, AgentToolStatus
from features.agent.domain.tools import ToolExecutionContext
from features.agent.infrastructure.container import _build_chat_registry
from features.proactive_chat import public

ROOT = Path(__file__).resolve().parents[2]
CHECKS = runpy.run_path(str(ROOT / "scripts/check_architecture.py"))
check_imports = CHECKS["check_agent_tool_imports"]


@pytest.mark.parametrize(
    "source",
    [
        "from features.desktop.domain.entities import DesktopError",
        "import os, features.desktop.infrastructure.container as wired",
        "from features.proactive_chat.public import get_proactive_repository as preferences",
        "from features.desktop.public import get_desktop_service as service",
        "from features.chat.public import *",
        "from ....chat.infrastructure import postgres_repositories",
        "from features import chat",
        "def register():\n    from features.chat.public import PostgresChatRepository",
    ],
)
def test_reject_internal_or_storage_imports(source):
    assert check_imports(ast.parse(source), "example.py")


def test_allow_named_public_contract_and_agent_domain():
    source = (
        "from features.agent.domain.tools import ToolDefinition\n"
        "from features.proactive_chat.public import ChatSchedules, SchedulePort\n"
        "from ....desktop.public import DesktopError"
    )
    assert check_imports(ast.parse(source), "example.py") == []


def test_reject_infrastructure_alias_in_public_exports(tmp_path, monkeypatch):
    feature = tmp_path / "example_feature"
    feature.mkdir()
    (feature / "public.py").write_text(
        "from features.example_feature.infrastructure import StorageAdapter as records\n"
        "__all__ = ['records']\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(check_imports.__globals__, "FEATURES_ROOT", tmp_path)
    source = "from features.example_feature.public import records"
    assert check_imports(ast.parse(source), "example.py")


class DefaultChatToolTests(IsolatedAsyncioTestCase):
    async def test_default_chat_schedule_and_contact_tools_preserve_user_scope(self):
        store = Mock()
        run_at = datetime(2030, 1, 1, 9, tzinfo=UTC)
        schedule = SimpleNamespace(
            schedule_id="item",
            created_by="user_request",
            next_run_at=run_at,
            timezone="UTC",
            user_visible_label="meeting",
            intent="meeting",
            status="active",
        )
        store.create_schedule.return_value = schedule
        store.list_schedules.return_value = (schedule,)
        store.delete_schedule.return_value = True
        store.pause_spontaneous.return_value = SimpleNamespace(
            pause_indefinite=True,
            paused_until=None,
        )
        store.resume_spontaneous.return_value = SimpleNamespace(pause_indefinite=False)
        context = ToolExecutionContext(
            user_id="owner",
            conversation_id="thread",
            trigger_message="提醒我开会",
        )
        arguments = {
            "local_datetime": run_at.isoformat(),
            "timezone": "UTC",
            "intent": "meeting",
            "user_visible_label": "meeting",
        }
        with patch.object(public, "get_proactive_repository", return_value=store) as get_store:
            executor = ToolExecutor(_build_chat_registry())
            get_store.assert_not_called()
            create = await executor.execute(
                context, AgentToolCall("create", "create_chat_schedule", arguments)
            )
            listed = await executor.execute(
                context, AgentToolCall("list", "list_chat_schedules", {})
            )
            cancel = await executor.execute(
                context, AgentToolCall("cancel", "cancel_chat_schedule", {"schedule_id": "item"})
            )
            pause = await executor.execute(
                context, AgentToolCall("pause", "pause_proactive_contact", {"indefinite": True})
            )
            resume = await executor.execute(
                context, AgentToolCall("resume", "resume_proactive_contact", {})
            )

        assert create.status is AgentToolStatus.COMPLETED
        assert create.data["schedule_id"] == "item"
        assert listed.status is AgentToolStatus.COMPLETED
        assert listed.data["schedules"][0]["schedule_id"] == "item"
        assert listed.untrusted_sources[0].source_ref == "item"
        assert cancel.status is AgentToolStatus.COMPLETED
        assert pause.data == {"paused": True, "pause_indefinite": True, "paused_until": None}
        assert resume.data == {"resumed": True, "pause_indefinite": False}
        store.get_preferences.assert_called_once_with("owner")
        store.create_schedule.assert_called_once_with(
            user_id="owner",
            conversation_id="thread",
            created_by="user_request",
            schedule_type="once",
            intent="meeting",
            user_visible_label="meeting",
            local_datetime=run_at,
            timezone="UTC",
        )
        store.list_schedules.assert_called_once_with("owner")
        store.delete_schedule.assert_called_once_with("owner", "item")
        store.pause_spontaneous.assert_called_once_with("owner", until=None, indefinite=True)
        store.resume_spontaneous.assert_called_once_with("owner")
