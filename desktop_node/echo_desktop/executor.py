from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from echo_desktop.actions.apps import APP_LABELS, launch_app
from echo_desktop.actions.voice import speak_text
from echo_desktop.approvals import ask_windows_approval
from echo_desktop.protocol import ActionError, Command

Approval = Callable[..., Awaitable[bool]]


async def default_approval(title: str, message: str, *, warning: bool = False) -> bool:
    return await asyncio.to_thread(
        ask_windows_approval,
        title,
        message,
        warning=warning,
    )


def _checked_request(command: Command) -> tuple[str, Callable[[], dict]]:
    # Bind immutable values before awaiting confirmation. Never re-read mutable arguments.
    args = command.arguments
    if command.action == "open_app" and set(args) == {"app"}:
        app = args["app"]
        if app in ("notepad", "calculator"):
            return f"仅本次打开系统{APP_LABELS[app]}？", lambda: launch_app(app)
    if command.action == "speak" and set(args) == {"text", "tts_url"}:
        text, url = args["text"], args["tts_url"]
        if (
            url in ("http://127.0.0.1:18080", "http://localhost:18080")
            and isinstance(text, str)
            and text.strip()
            and len(text) <= 500
            and text.isprintable()
        ):
            return f"仅本次在本机朗读以下内容？\n\n{text}", lambda: speak_text(text, url)
    raise ActionError("unsupported_action", "此操作或目标不在本机允许范围内。")


async def execute_command(
    command: Command,
    *,
    approval: Approval = default_approval,
) -> dict[str, Any]:
    message, perform = _checked_request(command)
    try:
        approved = await asyncio.wait_for(
            approval("Echo Desktop", message, warning=True), timeout=command.timeout_seconds
        )
    except TimeoutError as exc:
        raise ActionError("approval_timeout", "本次确认已过期。") from exc
    if approved is not True:
        raise ActionError("user_denied", "用户拒绝了这次电脑操作。")
    return await asyncio.to_thread(perform)
