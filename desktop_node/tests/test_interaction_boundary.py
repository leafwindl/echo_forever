import unittest
from unittest.mock import AsyncMock, patch

from echo_desktop.client import NodeRuntime
from echo_desktop.config import DesktopConfig
from echo_desktop.executor import execute_command
from echo_desktop.protocol import ActionError, Command


class InteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_auto_approval_cannot_bypass_local_decision(self):
        runtime = NodeRuntime(DesktopConfig("http://localhost", "pc", "PC", "token", True))
        with (
            patch("echo_desktop.client.default_approval", AsyncMock(return_value=False)) as approve,
            patch("echo_desktop.executor.launch_app") as launch,
        ):
            for target in ("other:1", "pc:1", "pc:1"):
                with self.assertRaises(ActionError):
                    await runtime._execute(Command(target, "open_app", {"app": "notepad"}))
            approve.assert_awaited_once()
            launch.assert_not_called()

    async def test_only_confirmed_snapshot_can_run(self):
        args = {"app": "notepad"}

        async def accept(*_, **kwargs):
            args["app"] = "calculator"
            return True

        with patch("echo_desktop.executor.launch_app") as launch:
            await execute_command(Command("1", "open_app", args), approval=accept)
            launch.assert_called_once_with("notepad")

    async def test_unverifiable_targets_never_prompt_or_dispatch(self):
        approve = AsyncMock(return_value=True)
        for action, args in [
            ("open_app", {"app": "notepad", "args": "x"}),
            ("open_app", {"app": "netease_cloud_music"}),
            ("speak", {"text": "test", "tts_url": "http://example.invalid"}),
            ("dsh_task", {"instruction": "test"}),
            ("screen_capture", {}), ("camera_capture", {}), ("notepad_write", {}),
            ("media_control", {}), ("music_search_play", {}),
        ]:
            with self.assertRaises(ActionError):
                await execute_command(Command("c", action, args), approval=approve)
        approve.assert_not_awaited()
