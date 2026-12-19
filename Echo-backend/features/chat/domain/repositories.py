from typing import Protocol
from collections.abc import Collection

from features.agent.domain.entities import ContentPart, ContextNote
from features.chat.domain.delivery import DeliveryReapResult, UnknownDeliveryReport
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    CHAT_VISIBILITY_MAIN,
    ChatBatchInput,
    ChatDeliveryPresentation,
    ChatHistoryMessage,
    ChatMessageAcceptance,
    ChatReplyDeliveryResult,
    ChatReplyGroup,
    ChatRequestClaim,
    ChatTurnJob,
    PreparedChatReply,
)


class ChatConversationRepository(Protocol):
    def ensure_conversation(self, user_id: str, conversation_id: str | None) -> str: ...

    def get_or_create_active_conversation(self, user_id: str) -> str: ...

    def add_chat_turn(
        self,
        user_id: str,
        conversation_id: str,
        user_message: str,
        assistant_reply: str,
        user_message_type: str,
        assistant_message_type: str,
        user_content_parts: tuple[ContentPart, ...] = (),
        assistant_content_parts: tuple[ContentPart, ...] = (),
        conversation_channel: str = CHAT_CHANNEL_APP,
        visibility: str = CHAT_VISIBILITY_MAIN,
        context_notes: tuple[ContextNote, ...] = (),
    ) -> tuple[int, int]: ...

    def add_inbound_message(
        self,
        *,
        user_id: str,
        conversation_id: str,
        message: str,
        message_type: str = "text",
        content_parts: tuple[ContentPart, ...] = (),
        conversation_channel: str = CHAT_CHANNEL_APP,
        visibility: str = CHAT_VISIBILITY_MAIN,
        client_message_id: str | None = None,
    ) -> tuple[int, str, bool]: ...

    def append_assistant_turn(
        self,
        *,
        user_id: str,
        conversation_id: str,
        user_message_id: int,
        assistant_reply: str,
        assistant_message_type: str = "text",
        assistant_content_parts: tuple[ContentPart, ...] = (),
        conversation_channel: str = CHAT_CHANNEL_APP,
        visibility: str = CHAT_VISIBILITY_MAIN,
        context_notes: tuple[ContextNote, ...] = (),
    ) -> tuple[int, int]: ...

    def count_user_messages(self, user_id: str, conversation_id: str) -> int: ...

    def list_recent_user_messages(
        self,
        user_id: str,
        conversation_id: str,
        limit: int,
    ) -> tuple[tuple[int, str], ...]: ...


class ChatContextRepository(Protocol):
    def clear_context(self, user_id: str) -> tuple[int, int, tuple[str, ...]]: ...


class ChatHistoryRepository(Protocol):
    def get_or_create_active_conversation(self, user_id: str) -> str: ...

    def list_messages_page(
        self,
        user_id: str,
        conversation_id: str,
        before_id: int | None,
        after_id: int | None,
        limit: int,
        channel: str = "app_chat",
    ) -> tuple[tuple[ChatHistoryMessage, ...], bool]: ...


class ChatIntakeRepository(Protocol):
    def accept_message(
        self,
        *,
        user_id: str,
        client_message_id: str,
        message_type: str,
        content: str,
        content_parts: tuple[ContentPart, ...],
        quiet_window_ms: int,
        maximum_window_ms: int,
        maximum_batch_messages: int,
        maximum_batch_characters: int,
        maximum_queued_messages: int,
        message_channel: str = "app_chat",
    ) -> ChatMessageAcceptance: ...


class ChatTurnRepository(Protocol):
    def claim_due_turn(self, lease_seconds: int, run_id: str) -> ChatTurnJob | None:
        """原子领取：同时写入本次领取身份与 Run 归属（`agent_run_id`）。"""
        ...

    def turn_run_owner_state(
        self,
        turn_id: str,
        run_id: str,
        lease_generation: int,
    ) -> str | None:
        """启动确认与运行期归属检查；None 表示仍有效。"""
        ...

    def load_batch(self, turn: ChatTurnJob) -> ChatBatchInput: ...

    def complete_turn(
        self,
        turn: ChatTurnJob,
        reply: PreparedChatReply,
        presentation: ChatDeliveryPresentation,
    ) -> ChatReplyGroup | None: ...



    def claim_delivery(self, lease_seconds: int) -> dict[str, object] | None: ...

    def delivery_claim_is_live(
        self, delivery_id: str, lease_generation: int
    ) -> bool: ...

    def mark_delivery_delivered(
        self, delivery_id: str, lease_generation: int
    ) -> bool: ...

    def mark_delivery_retry(
        self,
        delivery_id: str,
        error_code: str,
        delay_seconds: int,
        lease_generation: int,
    ) -> bool: ...

    def mark_delivery_submitted(
        self, delivery_id: str, lease_generation: int
    ) -> bool: ...

    def mark_delivery_unknown(
        self, delivery_id: str, error_code: str, lease_generation: int
    ) -> bool: ...

    def confirm_delivery_delivered(self, delivery_id: str) -> bool: ...

    def reap_expired_deliveries(
        self,
        idempotent_channels: Collection[str],
        batch_size: int,
    ) -> DeliveryReapResult: ...

    def get_unknown_delivery_report(self) -> UnknownDeliveryReport: ...

    def load_reply_group_by_id(
        self, user_id: str, reply_group_id: str
    ) -> ChatReplyGroup | None: ...

    def mark_delivery_failed(
        self, turn_id: str, error_code: str, lease_generation: int
    ) -> bool: ...

    def claim_delivery_retry_turn(self, lease_seconds: int) -> ChatTurnJob | None: ...

    def load_reply_group(self, turn: ChatTurnJob) -> ChatReplyGroup | None: ...

    def mark_delivery_completed(
        self, turn_id: str, lease_generation: int
    ) -> bool: ...

    def fail_turn(
        self, turn_id: str, error_code: str, lease_generation: int
    ) -> bool: ...

    def reschedule_turn(
        self, turn_id: str, delay_ms: int, lease_generation: int
    ) -> bool: ...

    def has_running_turn(self, user_id: str, conversation_id: str) -> bool: ...


class ChatRequestResultRepository(Protocol):
    def claim(
        self,
        user_id: str,
        request_id: str,
        request_fingerprint: str,
    ) -> ChatRequestClaim: ...

    def complete(
        self,
        user_id: str,
        request_id: str,
        request_fingerprint: str,
        result: ChatReplyDeliveryResult,
    ) -> None: ...

    def abandon(self, user_id: str, request_id: str, request_fingerprint: str) -> None: ...
