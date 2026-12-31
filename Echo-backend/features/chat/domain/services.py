from collections.abc import Awaitable, Callable
from typing import Protocol

from features.agent.domain.entities import AgentTurnResult
from features.chat.domain.entities import ChatContext, MemoryExtractionScheduleResult


class ChatContextProvider(Protocol):
    async def build_context(
        self,
        user_id: str,
        user_message: str,
        conversation_id: str,
        conversation_mode: str,
        history_before_message_id: int | None = None,
        speaker_role: str | None = None,
        memory_enabled: bool = True,
        message_channel: str = "app_chat",
        images: tuple[str, ...] = (),
    ) -> ChatContext: ...


class LongTaskConversationCommands(Protocol):
    async def respond(
        self,
        *,
        user_id: str,
        conversation_id: str,
        message: str,
        turn_id: str,
        verify_owner: Callable[[], Awaitable[None]],
    ) -> str | None: ...


class ChatAgentOrchestrator(Protocol):
    async def run(
        self,
        user_id: str,
        message: str,
        messages: list[dict],
        conversation_id: str | None = None,
        conversation_mode: str = "chat",
        sticker_intent: str = "",
        on_text_delta: Callable[[str], Awaitable[None]] | None = None,
        on_progress_text: Callable[[str], Awaitable[None]] | None = None,
        tools_enabled: bool | None = None,
        owner_ref: str | None = None,
        owner_kind: str | None = None,
        run_id: str | None = None,
        claim_attempt: int | None = None,
        owner_check: Callable[[], str | None | Awaitable[str | None]] | None = None,
        untrusted_sources: tuple = (),
        untrusted_user_message: bool = False,
    ) -> AgentTurnResult: ...


class ConversationSummaryUpdater(Protocol):
    async def maybe_update_summary(self, user_id: str, conversation_id: str) -> bool: ...


class MemoryExtractionScheduler(Protocol):
    def schedule(
        self,
        user_id: str,
        user_message: str,
        assistant_reply: str,
        source_message_id: int,
        candidate_user_messages: tuple[tuple[int, str], ...],
        force_batch_review: bool,
    ) -> MemoryExtractionScheduleResult: ...


class RelationshipTurnRecorder(Protocol):
    def record(
        self,
        user_id: str,
        user_message: str,
        source_message_id: int,
    ) -> bool: ...


class ChatVoiceReplySynthesizer(Protocol):
    async def synthesize_reply(self, reply: str) -> tuple[str, ...]: ...


class ChatRequestGuard(Protocol):
    def try_acquire(self, user_id: str) -> bool: ...

    def release(self, user_id: str) -> None: ...
