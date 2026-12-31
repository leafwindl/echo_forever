import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TypeVar

from features.agent.domain.delivery import DeliveryItem, build_delivery_items
from features.agent.domain.entities import (
    ContentPart,
    ContextNote,
    ProactiveAction,
    ProactiveDecision,
    SourceReference,
)
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    CHAT_CHANNEL_DEVICE,
    CHAT_CHANNEL_WECHAT,
    CHAT_VISIBILITY_MAIN,
    ChatChannelForbiddenError,
    ChatContextClearResult,
    ChatHistoryPage,
    ChatMessageAcceptance,
    ChatReplyDeliveryResult,
    ChatRequestInProgressError,
    ChatTurnResult,
    ChatValidationError,
    ExternalAssistantDelivery,
    InboundEventConflictError,
)
from features.chat.domain.delivery import UnknownDeliveryReport
from features.chat.domain.inbound_images import (
    InvalidInboundImageError as InvalidInboundImageError,
)
from features.chat.domain.inbound_images import (
    normalize_inbound_images as normalize_inbound_images,
)
from features.chat.application.reap_deliveries import DeliveryReaperRun
from features.chat.infrastructure.container import (
    get_accept_chat_message_use_case,
    get_chat_blocking_runner,
    get_chat_reaper_blocking_runner,
    get_clear_chat_context_use_case,
    get_confirm_chat_delivery_receipt_use_case,
    get_generate_chat_reply_use_case,
    get_list_chat_messages_use_case,
    get_process_pending_chat_deliveries_use_case,
    get_process_pending_chat_turns_use_case,
    get_reap_expired_chat_deliveries_use_case,
    get_send_chat_message_use_case,
)
from features.chat.infrastructure.events import ChatEvent, get_chat_event_broker
from features.chat.infrastructure.postgres_repositories import (
    add_external_assistant_message,
    get_chat_message_detail_for_channel,
    list_recent_assistant_contents,
    resolve_owned_active_conversation,
)
from features.chat.infrastructure.postgres_repositories import (
    # 显式 re-export：供 agent 收敛读取归属状态，不在 public 内写 SQL。
    get_turn_owner_state as get_turn_owner_state,
)
from features.chat.infrastructure.postgres_repositories import (
    list_recent_chat_user_ids as _list_recent_chat_user_ids,
)
from features.chat.interface.schemas import ChatMessageDetailResponse
from features.conversation_events.public import (
    ACTOR_ECHO,
    EVENT_MESSAGE,
    record_conversation_event,
)

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


def clear_chat_context(user_id: str) -> ChatContextClearResult:
    result = get_clear_chat_context_use_case().execute(user_id)
    if result.cancelled_run_ids:
        from features.agent.public import cancel_runs

        cancel_runs(result.cancelled_run_ids, "conversation_cleared")
    return result


def accept_chat_message(
    *,
    user_id: str,
    client_message_id: str,
    message_type: str,
    text: str = "",
    content_parts: tuple[ContentPart, ...] = (),
    message_channel: str = CHAT_CHANNEL_APP,
) -> ChatMessageAcceptance:
    return get_accept_chat_message_use_case().execute(
        user_id=user_id,
        client_message_id=client_message_id,
        message_type=message_type,
        text=text,
        content_parts=content_parts,
        message_channel=message_channel,
    )


async def process_pending_chat_turn_once() -> bool:
    return await get_process_pending_chat_turns_use_case().run_once()


async def process_pending_chat_delivery_once() -> bool:
    """A3：独立投递循环的一步；与生成循环不共享 claim/busy 状态。"""
    return await get_process_pending_chat_deliveries_use_case().run_once()


def reap_expired_chat_deliveries_once() -> DeliveryReaperRun:
    """A2：回收租约过期的 sending，并返回回收后的 unknown 滞留观测。"""
    return get_reap_expired_chat_deliveries_use_case().run_once()


async def run_chat_reaper_db_call(func: Callable[[], _T]) -> _T:
    """A2/A3：回收扫描走独立单线程池，共享池满载时仍能推进租约回收。"""
    return await get_chat_reaper_blocking_runner()(func)


def get_unknown_chat_delivery_report() -> UnknownDeliveryReport:
    """A2：unknown 滞留数量与持续时间（最久一条的滞留秒数）。"""
    return get_reap_expired_chat_deliveries_use_case().unknown_report()


def confirm_chat_delivery_receipt(delivery_id: str) -> bool:
    """A2：明确的送达回执使投递转为 delivered（已 delivered 时幂等）。"""
    return get_confirm_chat_delivery_receipt_use_case().execute(delivery_id)


def list_recent_assistant_contents_for_guard(
    user_id: str,
    limit: int = 12,
) -> tuple[str, ...]:
    return list_recent_assistant_contents(user_id, limit)


def list_recent_chat_user_ids(limit: int = 100) -> tuple[str, ...]:
    """Stable read entry for the presence heartbeat's candidate users."""
    return _list_recent_chat_user_ids(limit)


def list_chat_messages(
    user_id: str,
    before_id: int | None = None,
    after_id: int | None = None,
    limit: int = 10,
    channel: str = CHAT_CHANNEL_APP,
) -> ChatHistoryPage:
    return get_list_chat_messages_use_case().execute(
        user_id,
        before_id=before_id,
        after_id=after_id,
        limit=limit,
        channel=channel,
    )


def get_chat_message_detail(
    user_id: str,
    stable_message_id: str,
    *,
    channel: str = CHAT_CHANNEL_APP,
    allowed_channels: tuple[str, ...] | frozenset[str] | None = None,
) -> dict[str, object] | None:
    """当前登录账号回查自己某频道的消息详情（含图片内容，受服务端频道范围约束）。"""
    clean_user_id = user_id.strip()
    clean_message_id = stable_message_id.strip()
    clean_channel = channel.strip() or CHAT_CHANNEL_APP
    if not clean_user_id:
        return None
    if clean_channel not in {
        CHAT_CHANNEL_APP,
        CHAT_CHANNEL_WECHAT,
        CHAT_CHANNEL_DEVICE,
    }:
        raise ChatValidationError("unsupported message channel")
    scope = (
        frozenset({CHAT_CHANNEL_APP})
        if allowed_channels is None
        else frozenset(item.strip() for item in allowed_channels if item.strip())
    )
    if clean_channel not in scope:
        raise ChatChannelForbiddenError(
            "message channel is not authorized for the current session"
        )
    if not clean_message_id:
        return None
    return get_chat_message_detail_for_channel(
        clean_user_id,
        clean_message_id,
        channel=clean_channel,
    )


def get_chat_message_detail_response(
    user_id: str,
    stable_message_id: str,
    *,
    channel: str = CHAT_CHANNEL_APP,
    allowed_channels: tuple[str, ...] | frozenset[str] | None = None,
) -> ChatMessageDetailResponse | None:
    """按已校验的频道范围读取消息，并返回可序列化的详情响应。"""
    detail = get_chat_message_detail(
        user_id,
        stable_message_id,
        channel=channel,
        allowed_channels=allowed_channels,
    )
    if detail is None:
        return None
    return ChatMessageDetailResponse.from_detail(detail)


def build_chat_delivery_items(
    reply_segments: tuple[str, ...],
    content_parts: tuple[ContentPart, ...],
    sticker_placement: str = "after_text",
) -> tuple[DeliveryItem, ...]:
    """Order text and sticker parts for a channel that delivers the reply itself."""
    return build_delivery_items(
        reply_segments,
        tuple(part for part in content_parts if part.type == "sticker"),
        sticker_placement,
    )


def compose_reply_text(
    reply_segments: tuple[str, ...],
    sources: tuple[SourceReference, ...],
) -> tuple[str, ...]:
    """把来源链接确定性地附在最后一条回复后面。

    纯文本通道（微信）没有可点击的来源卡片，链接必须进正文；
    不能指望模型主动转述。APP 有自己的条目也走这里，保持一处口径。
    """
    links: list[str] = []
    seen: set[str] = set()
    for source in sources:
        url = source.url.strip()
        if not url or url in seen:
            continue
        seen.add(url)
        links.append(f"链接：{url}")
    if not links:
        return reply_segments
    if not reply_segments:
        return ("\n".join(links),)
    segments = list(reply_segments)
    segments[-1] = f"{segments[-1]}\n" + "\n".join(links)
    return tuple(segments)


async def generate_chat_reply(
    user_id: str,
    message: str,
    conversation_id: str | None = None,
    user_message_type: str = "text",
    assistant_message_type: str = "text",
    conversation_mode: str = "chat",
    sticker_intent: str = "",
    user_content_parts: tuple[ContentPart, ...] = (),
    user_images: tuple[str, ...] = (),
    on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    on_progress_text: Callable[[str], Awaitable[None]] | None = None,
    tools_enabled: bool | None = None,
    message_channel: str = CHAT_CHANNEL_APP,
    message_visibility: str = CHAT_VISIBILITY_MAIN,
    speaker_role: str | None = None,
    speaker_confidence: float = 0.0,
    speaker_name: str | None = None,
    memory_enabled: bool = True,
    source_created_at: datetime | None = None,
    existing_user_message_id: int | None = None,
) -> ChatTurnResult:
    use_case = get_generate_chat_reply_use_case()
    return await use_case.execute(
        user_id=user_id,
        message=message,
        conversation_id=conversation_id,
        user_message_type=user_message_type,
        assistant_message_type=assistant_message_type,
        conversation_mode=conversation_mode,
        sticker_intent=sticker_intent,
        user_content_parts=user_content_parts,
        user_images=user_images,
        on_text_delta=on_text_delta,
        on_progress_text=on_progress_text,
        tools_enabled=tools_enabled,
        message_channel=message_channel,
        message_visibility=message_visibility,
        speaker_role=speaker_role,
        speaker_confidence=speaker_confidence,
        speaker_name=speaker_name,
        memory_enabled=memory_enabled,
        source_created_at=source_created_at,
        existing_user_message_id=existing_user_message_id,
    )


def record_inbound_message(
    *,
    user_id: str,
    message: str,
    message_type: str = "text",
    content_parts: tuple[ContentPart, ...] = (),
    message_channel: str = CHAT_CHANNEL_APP,
    conversation_id: str | None = None,
    client_message_id: str | None = None,
) -> tuple[int, str, bool]:
    """同步保存已接收的用户消息（含附件），返回 (message_id, conversation_id, created)。"""
    use_case = get_generate_chat_reply_use_case()
    repository = use_case.conversation_repository
    resolved_conversation_id = (
        repository.ensure_conversation(user_id, conversation_id)
        if conversation_id
        else repository.get_or_create_active_conversation(user_id)
    )
    return repository.add_inbound_message(
        user_id=user_id,
        conversation_id=resolved_conversation_id,
        message=message,
        message_type=message_type,
        content_parts=content_parts,
        conversation_channel=message_channel,
        client_message_id=client_message_id,
    )


async def send_chat_message(
    user_id: str,
    message: str,
    conversation_mode: str = "chat",
    user_message_type: str = "text",
    sticker_intent: str = "",
    user_content_parts: tuple[ContentPart, ...] = (),
    request_id: str = "",
    on_text_delta: Callable[[str], Awaitable[None]] | None = None,
    on_progress_text: Callable[[str], Awaitable[None]] | None = None,
    synthesize_voice: bool = True,
    tools_enabled: bool | None = None,
    message_channel: str = CHAT_CHANNEL_APP,
    message_visibility: str = CHAT_VISIBILITY_MAIN,
    speaker_role: str | None = None,
    speaker_confidence: float = 0.0,
    speaker_name: str | None = None,
    memory_enabled: bool = True,
) -> ChatReplyDeliveryResult:
    use_case = get_send_chat_message_use_case()
    return await use_case.execute(
        user_id=user_id,
        message=message,
        conversation_mode=conversation_mode,
        user_message_type=user_message_type,
        sticker_intent=sticker_intent,
        user_content_parts=user_content_parts,
        request_id=request_id,
        on_text_delta=on_text_delta,
        on_progress_text=on_progress_text,
        synthesize_voice=synthesize_voice,
        tools_enabled=tools_enabled,
        message_channel=message_channel,
        message_visibility=message_visibility,
        speaker_role=speaker_role,
        speaker_confidence=speaker_confidence,
        speaker_name=speaker_name,
        memory_enabled=memory_enabled,
    )


async def build_proactive_writer_messages(
    *,
    user_id: str,
    conversation_id: str,
    brief: str,
    plan: str = "",
    action_intent: str = "",
    sticker_intent: str = "",
) -> list[dict[str, str]]:
    """给需要工具执行的主动动作准备与 writer 相同的提示层。"""
    from features.chat.application.generate_reply import GenerateChatReply
    from features.chat.infrastructure.context_builder import build_chat_context

    context = await build_chat_context(
        user_id=user_id,
        user_message=brief or "主动消息",
        conversation_id=conversation_id,
        conversation_mode="proactive",
        message_channel="app_chat",
    )
    if not context.proactive_writer_messages:
        return []
    decision = ProactiveDecision(
        action=ProactiveAction.SEND,
        topic="share_presence" if brief.strip() else "casual_check_in",
        tone="gentle",
        safe_fact_ids=("task_intent", "current_day_period"),
        reason="presence_action",
    )
    messages = GenerateChatReply._build_proactive_writer_turn(
        context.proactive_writer_messages,
        dict(context.proactive_safe_facts),
        decision,
        brief=brief.strip()[:800],
        plan=plan.strip()[:400],
    )
    if action_intent.strip():
        messages.append(
            {
                "role": "system",
                "content": f"本轮需要执行的动作：{action_intent.strip()[:160]}。",
            }
        )
    if sticker_intent.strip():
        messages.append(
            {
                "role": "system",
                "content": f"当前可用的表情语义：{sticker_intent.strip()}。",
            }
        )
    return messages


def record_internal_assistant_note(
    *,
    user_id: str,
    conversation_id: str,
    content: str,
    producer: str,
    event_source: str = "",
) -> int:
    """记录一次纯动作的结果：不进客户端展示，但会进聊天上下文。

    producer 是消息产生者（新模型），event_source 是事件流来源（既有合同），
    两者独立；未显式给出事件来源时沿用 producer。
    """
    from features.chat.infrastructure.postgres_repositories import (
        add_internal_assistant_note,
    )

    message_id = add_internal_assistant_note(
        user_id=user_id,
        conversation_id=conversation_id,
        content=content,
        producer=producer,
    )
    try:
        record_conversation_event(
            event_type=EVENT_MESSAGE,
            source=event_source or producer,
            actor=ACTOR_ECHO,
            user_id=user_id,
            conversation_id=conversation_id,
            content=content,
            payload={
                "message_id": message_id,
                "message_type": "text",
                "visibility": "internal",
            },
        )
    except Exception:
        logger.warning("record internal assistant event failed", exc_info=True)
    return message_id


async def generate_proactive_action(
    *,
    user_id: str,
    conversation_id: str,
    instruction: str,
    tool_scope: tuple[str, ...] | None = None,
):
    """让 Agent 在主动场景里执行一次动作（可调用工具），并返回模型结果。"""
    from features.agent.public import run_chat_agent

    return await run_chat_agent(
        user_id=user_id,
        message=instruction,
        messages=[
            {
                "role": "system",
                "content": "这是一次主动动作，不是用户发来的新消息。",
            }
        ],
        conversation_id=conversation_id,
        conversation_mode="proactive",
        tools_enabled=True,
        tool_scope=tool_scope,
    )


def resolve_long_task_conversation(*, user_id: str, conversation_id: str | None = None) -> str | None:
    return resolve_owned_active_conversation(user_id, conversation_id)


async def deliver_external_assistant_message(
    *,
    user_id: str,
    content: str,
    idempotency_key: str,
    producer: str,
    event_source: str = "",
    content_parts: tuple[ContentPart, ...] = (),
    context_notes: tuple[ContextNote, ...] = (),
    origin_conversation_id: str | None = None,
) -> ExternalAssistantDelivery:
    delivery = add_external_assistant_message(
        user_id=user_id,
        content=content,
        idempotency_key=idempotency_key,
        producer=producer,
        content_parts=content_parts,
        context_notes=context_notes,
        origin_conversation_id=origin_conversation_id,
    )
    if delivery.replayed:
        return delivery
    message = delivery.message
    try:
        record_conversation_event(
            event_type=EVENT_MESSAGE,
            source=event_source or producer,
            actor=ACTOR_ECHO,
            user_id=user_id,
            conversation_id=delivery.conversation_id,
            content=message.content,
            payload={
                "message_id": message.message_id,
                "message_type": message.message_type,
            },
            source_created_at=message.created_at,
        )
    except Exception:
        logger.warning("record external assistant event failed", exc_info=True)
    await get_chat_event_broker().publish(
        user_id,
        ChatEvent(
            event="chat.delivery.created",
            data={
                "turn_id": "",
                "reply_group_id": message.reply_group_id,
                "conversation_id": delivery.conversation_id,
                "origin": producer,
                "presentation": {
                    "agent_elapsed_ms": 0,
                    "initial_delay_ms": 0,
                    "message_delays_ms": [0],
                },
                "messages": [
                    {
                        "message_id": message.message_id,
                        "stable_message_id": message.stable_message_id,
                        "client_message_id": message.client_message_id,
                        "role": message.role,
                        "message_type": message.message_type,
                        "content": message.content,
                        "content_parts": [],
                        "sources": [],
                        "agent_turn_id": message.agent_turn_id,
                        "reply_group_id": message.reply_group_id,
                        "sequence_in_group": message.sequence_in_group,
                        "in_reply_to_message_id": message.in_reply_to_message_id,
                        "conversation_channel": message.conversation_channel,
                        "producer": message.producer,
                        "created_at": message.created_at.isoformat(),
                    }
                ],
            },
        ),
    )
    return delivery


__all__ = [
    "CHAT_CHANNEL_WECHAT",
    "ChatChannelForbiddenError",
    "ChatContextClearResult",
    "ChatHistoryPage",
    "ChatMessageAcceptance",
    "ChatReplyDeliveryResult",
    "ChatRequestInProgressError",
    "ChatTurnResult",
    "ChatValidationError",
    "DeliveryItem",
    "DeliveryReaperRun",
    "ExternalAssistantDelivery",
    "InboundEventConflictError",
    "UnknownDeliveryReport",
    "build_chat_delivery_items",
    "compose_reply_text",
    "clear_chat_context",
    "confirm_chat_delivery_receipt",
    "deliver_external_assistant_message",
    "resolve_long_task_conversation",
    "accept_chat_message",
    "build_proactive_writer_messages",
    "generate_chat_reply",
    "generate_proactive_action",
    "list_chat_messages",
    "list_recent_chat_user_ids",
    "get_unknown_chat_delivery_report",
    "process_pending_chat_delivery_once",
    "process_pending_chat_turn_once",
    "reap_expired_chat_deliveries_once",
    "record_internal_assistant_note",
    "run_chat_reaper_db_call",
    "send_chat_message",
]
