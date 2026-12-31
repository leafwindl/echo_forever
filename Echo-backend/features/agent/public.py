import logging
from collections.abc import Awaitable, Callable, Sequence

from shared.config import settings

from features.agent.infrastructure.tools.bound_long_task import run_bound_start_long_task
from features.agent.application.tool_availability import load_tool_availability
from features.agent.application.confirmations import (
    ConfirmationError,
    get_default_confirmation_service,
    request_confirmation_for_context,
)
from features.agent.domain.action_registry import (
    ACTION_SPECS,
    ActionSpec,
    actions_for_tier,
    get_action_spec,
    parse_action_kind,
    route_action_request,
)
from features.agent.domain.call_routing import route_call_tools
from features.agent.domain.chat_action_routing import ChatActionMode, route_chat_action
from features.agent.domain.entities import AgentTurnResult, ProactiveDecision
from features.agent.domain.long_tasks import LongTask, LongTaskConflict, LongTasksDisabled
from features.agent.domain.tool_selection import (
    ToolSelectionContext,
    select_chat_tool_names,
    select_proactive_tool_names,
)
from features.agent.infrastructure.container import (
    get_call_agent,
    get_chat_agent,
    get_confirmation_executor,
    get_daily_letter_agent,
    get_long_task_service,
    get_proactive_planner,
)

logger = logging.getLogger(__name__)


async def run_chat_agent(
    user_id: str,
    message: str,
    messages: list[dict],
    conversation_id: str | None = None,
    conversation_mode: str = "chat",
    sticker_intent: str = "",
    on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    on_progress_text: Callable[[str], Awaitable[None]] | None = None,
    tools_enabled: bool | None = None,
    tool_scope: tuple[str, ...] | None = None,
    owner_ref: str | None = None,
    owner_kind: str | None = None,
    run_id: str | None = None,
    claim_attempt: int | None = None,
    owner_check: Callable[[], str | None | Awaitable[str | None]] | None = None,
    untrusted_sources: tuple = (),
    untrusted_user_message: bool = False,
) -> AgentTurnResult:
    agent = get_call_agent() if conversation_mode == "call" else get_chat_agent()
    allowed_tool_names: tuple[str, ...] | None = None
    tool_call_limit: int | None = None
    call_route_instruction = ""
    action_mode = ChatActionMode.NONE
    require_tool = False
    effective_tools_enabled = settings.agent_enabled if tools_enabled is None else tools_enabled
    if conversation_mode == "call":
        call_routing_enabled = (
            settings.call_tool_routing_enabled
            if tools_enabled is None
            else bool(tools_enabled)
        )
        route = route_call_tools(
            message,
            web_search_available=(
                call_routing_enabled
                and settings.call_web_search_enabled
                and settings.web_search_enabled
                and bool(settings.web_search_api_key.strip())
            ),
            schedule_tools_available=(
                call_routing_enabled and settings.call_schedule_tools_enabled
            ),
        )
        allowed_tool_names = route.allowed_tool_names
        tool_call_limit = route.maximum_tool_calls
        call_route_instruction = route.instruction
        effective_tools_enabled = bool(route.allowed_tool_names)
    elif conversation_mode in {"chat", "proactive"} and effective_tools_enabled:
        # 设备离线时不宣布对应操作能力，避免模型调用注定失败的设备工具。
        availability = await load_tool_availability(user_id)
        # 外部输入可供理解，不得靠关键词开启用户偏好写入工具。
        selection_context = ToolSelectionContext(
            conversation_mode=conversation_mode,
            trigger_message="" if untrusted_user_message else message,
            desktop_online=availability.desktop_online,
            phone_online=availability.phone_online,
            echo_computer_online=availability.echo_computer_online,
        )
        if conversation_mode == "chat":
            allowed_tool_names = select_chat_tool_names(selection_context)
            if (
                settings.chat_action_routing_enabled
                and availability.echo_computer_online
                and allowed_tool_names is not None
            ):
                route = route_chat_action(message)
                if (
                    route.mode is ChatActionMode.NONE
                    and settings.chat_action_intent_enabled
                ):
                    from features.agent.infrastructure.chat_action_intent import (
                        classify_chat_action,
                    )

                    route = await classify_chat_action(message)
                if route.mode is not ChatActionMode.NONE:
                    available = set(allowed_tool_names)
                    routed = tuple(
                        name for name in route.allowed_tool_names if name in available
                    )
                    if routed:
                        allowed_tool_names = routed
                        action_mode = route.mode
                        require_tool = route.require_tool
                        call_route_instruction = route.instruction
        else:
            allowed_tool_names = select_proactive_tool_names(selection_context)
        if tool_scope is not None:
            scope = set(tool_scope)
            allowed_tool_names = tuple(
                name for name in (allowed_tool_names or ()) if name in scope
            )
        computer_tool_count = sum(
            1 for name in (allowed_tool_names or ()) if name.startswith("computer_")
        )
        logger.info(
            "Agent tool selection mode=%s desktop=%s phone=%s echo_computer=%s "
            "tools=%d computer=%d action=%s require_tool=%s",
            conversation_mode,
            availability.desktop_online,
            availability.phone_online,
            availability.echo_computer_online,
            len(allowed_tool_names or ()),
            computer_tool_count,
            action_mode.value,
            require_tool,
        )
    result = await agent.execute(
        user_id,
        message,
        messages,
        conversation_id=conversation_id,
        conversation_mode=conversation_mode,
        sticker_intent=sticker_intent,
        tools_enabled=effective_tools_enabled,
        on_text_delta=on_text_delta,
        on_progress_text=(
            on_progress_text
            if conversation_mode == "call" and settings.call_progress_speech_enabled
            else None
        ),
        allowed_tool_names=allowed_tool_names,
        tool_call_limit=tool_call_limit,
        call_route_instruction=call_route_instruction,
        require_tool=require_tool,
        owner_ref=owner_ref,
        owner_kind=owner_kind,
        run_id=run_id,
        claim_attempt=claim_attempt,
        owner_check=owner_check,
        untrusted_sources=untrusted_sources,
    )
    if action_mode is not ChatActionMode.NONE:
        logger.info(
            "Agent action route result mode=%s tool_calls=%d",
            action_mode.value,
            len(result.tool_results),
        )
    return result


async def run_daily_letter_agent(
    user_id: str,
    objective: str,
    messages: list[dict],
) -> AgentTurnResult:
    """Run the shared Agent core with the restricted daily-letter policy."""
    return await get_daily_letter_agent().execute(
        user_id,
        objective,
        messages,
        conversation_mode="daily_letter",
        tools_enabled=False,
    )


def cancel_runs(run_ids: object, reason: str) -> int:
    """把仍在 running 的 Run 标记为取消；返回实际取消数量。

    供既有用户操作（清空上下文）把取消事实传到 Run；不做 asyncio 硬杀。
    """
    from features.agent.infrastructure.postgres_repository import (
        PostgresAgentRunRepository,
    )

    repository = PostgresAgentRunRepository()
    cancelled = 0
    for run_id in run_ids or ():
        run_id = str(run_id or "").strip()
        if not run_id:
            continue
        try:
            if repository.cancel(run_id, reason):
                cancelled += 1
        except Exception:
            logger.warning("Cancel agent run failed run_id=%s", run_id, exc_info=True)
    return cancelled


async def plan_proactive_message(
    planner_facts: dict[str, object],
    *,
    force_send: bool = False,
) -> ProactiveDecision:
    return await get_proactive_planner().decide(
        planner_facts,
        force_send=force_send,
    )


def long_tasks_available() -> bool:
    return settings.agent_enabled and settings.long_tasks_enabled


def _long_task_service():
    if not long_tasks_available():
        raise LongTasksDisabled("Long tasks are disabled")
    return get_long_task_service()


async def create_long_task(
    *,
    user_id: str,
    goal: str,
    materials: Sequence[tuple[str, str]],
    conversation_id: str | None = None,
    notify_on_completion: bool = True,
    request_id: str | None = None,
) -> LongTask:
    """Create an explicitly authorized, read-only comparison of supplied paper text."""
    return await _long_task_service().create(
        user_id=user_id,
        goal=goal,
        materials=materials,
        conversation_id=conversation_id,
        notify_on_completion=notify_on_completion,
        request_id=request_id,
    )


async def list_long_tasks(
    *, user_id: str, conversation_id: str | None = None
) -> tuple[LongTask, ...]:
    return await _long_task_service().list(user_id, conversation_id)


async def get_long_task(*, user_id: str, task_id: str) -> LongTask | None:
    return await _long_task_service().get(user_id, task_id)


async def control_long_task(
    *,
    user_id: str,
    task_id: str,
    action: str,
    material_id: str | None = None,
    request_id: str | None = None,
) -> LongTask | None:
    return await _long_task_service().control(
        user_id=user_id, task_id=task_id, action=action, material_id=material_id,
        request_id=request_id,
    )


__all__ = [
    "ACTION_SPECS",
    "ActionSpec",
    "AgentTurnResult",
    "LongTask",
    "LongTaskConflict",
    "LongTasksDisabled",
    "ProactiveDecision",
    "actions_for_tier",
    "get_action_spec",
    "parse_action_kind",
    "route_action_request",
    "plan_proactive_message",
    "run_chat_agent",
    "run_daily_letter_agent",
    "run_bound_start_long_task",
    "create_long_task",
    "list_long_tasks",
    "get_long_task",
    "control_long_task",
    "long_tasks_available",
]
