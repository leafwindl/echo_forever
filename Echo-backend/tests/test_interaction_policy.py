import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from features.desktop.application.node_hub import DesktopNodeHub
from features.desktop.domain.entities import DesktopActionError, DesktopNode
from features.desktop.interface.router import _WebSocketChannel


def test_only_current_paired_node_can_complete_an_approved_command():
    asyncio.run(_check_only_current_paired_node())


async def _check_only_current_paired_node():
    hub = DesktopNodeHub()
    node = DesktopNode("pc", "owner", "test")
    socket = AsyncMock()
    channel = _WebSocketChannel(socket, node)
    hub.register(node, channel)

    async def run(action, arguments):
        return await hub.execute(
            user_id="owner", action=action, arguments=arguments, timeout_seconds=2
        )

    with pytest.raises(DesktopActionError):
        await run("open_app", {"app": "notepad"})
    channel.capabilities = ("local_confirmation_v1", "open_app", "speak")
    for action, args in (
        ("open_app", {"app": "notepad", "path": "other"}),
        ("speak", {"text": "hello", "tts_url": "https://example.invalid"}),
        ("screen_capture", {}), ("dsh_task", {}), ("exec", {}),
    ):
        with pytest.raises(DesktopActionError):
            await run(action, args)
    socket.send_json.assert_not_awaited()
    task = asyncio.create_task(run("open_app", {"app": "notepad"}))
    await asyncio.sleep(0)
    sent = socket.send_json.await_args.args[0]
    reply = {"type": "result", "command_id": sent["command_id"], "data": {"ok": False}}
    hub.handle_message(replace(node, user_id="other"), reply, channel)
    hub.handle_message(node, reply, _WebSocketChannel(socket, node))
    hub.handle_message(node, dict(reply, data={"ok": True}), channel)
    assert (await task).data == {"ok": True}
