from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from features.agent.public import run_bound_start_long_task
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.task_commands import parse_task_command


@pytest.mark.parametrize(
    ("message", "action"),
    [
        ("晚上吃什么？", None),
        ("她说先暂停。", None),
        ("不要暂停任务", None),
        ("先暂停。", "pause"),
        ("第二篇先排除", "exclude"),
        ("先等等，可能要换材料。", "clarify"),
        ("读到哪了？", "status"),
        ("继续。", "resume"),
        ("不用做了，取消", "cancel"),
        ("比较这三篇论文的研究动机，整理好告诉我。", "need_materials"),
    ],
)
def test_only_explicit_current_utterances_route_to_tasks(message, action):
    result = parse_task_command(message)
    assert (result.action if result else None) == action


def test_creation_uses_only_ordered_explicit_materials_from_one_message():
    goal = "比较这三篇论文的研究动机，整理好告诉我。"
    materials = "[A] 召回\n漏报成本\n[B] 采样\n电量\n[C] 专注\n打断成本"
    task = parse_task_command(goal + "\n" + materials)
    assert task is not None
    assert task.action == "create"
    assert task.goal == goal
    assert task.notify_on_completion
    assert task.materials == (("A · 召回", "漏报成本"), ("B · 采样", "电量"), ("C · 专注", "打断成本"))
    assert parse_task_command(goal + "\n" + materials.replace("[B]", "[C]")).action == "need_materials"
    second = parse_task_command("先排除第二篇")
    assert second is not None and second.material_index == 1


def test_bound_tool_runs_user_authorized_callback_once():
    import asyncio

    start = AsyncMock(return_value="task_example")
    result = asyncio.run(run_bound_start_long_task(
        user_id="owner", conversation_id="conversation", turn_id="turn", start=start
    ))
    assert result.tool_name == "start_long_task"
    assert result.data == {"task_id": "task_example"}
    start.assert_awaited_once()


def test_task_commands_require_a_single_trusted_app_message_and_claimed_turn():
    import asyncio

    class OrdinaryChatReached(Exception):
        pass

    adapter = SimpleNamespace(respond=AsyncMock(return_value="已暂停。"))
    context_provider = SimpleNamespace(build_context=AsyncMock(side_effect=OrdinaryChatReached))
    generator = GenerateChatReply(
        conversation_repository=None,
        context_provider=context_provider,
        summary_updater=None,
        memory_scheduler=None,
        long_task_commands=adapter,
    )
    common = {
        "user_id": "owner",
        "message": "先暂停",
        "conversation_id": "conversation",
        "owner_kind": "chat_turn",
        "owner_ref": "turn",
        "owner_check": AsyncMock(return_value=None),
    }
    assert asyncio.run(generator.prepare(**common)).reply == "已暂停。"
    adapter.respond.assert_awaited_once()
    for restriction in (
        {"message_channel": "wechat"},
        {"allow_task_commands": False},
        {"owner_ref": None},
    ):
        with pytest.raises(OrdinaryChatReached):
            asyncio.run(generator.prepare(**(common | restriction)))
    adapter.respond.assert_awaited_once()
