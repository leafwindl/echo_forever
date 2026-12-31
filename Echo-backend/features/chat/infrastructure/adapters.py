import threading
from collections.abc import Awaitable, Callable

from shared.config import settings
from shared.security.content_provenance import UntrustedSource

from features.agent.domain.entities import ContentPart, SourceReference
from features.agent.domain.services import ProactiveDecisionPlanner
from features.agent.public import plan_proactive_message, run_chat_agent
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    CHAT_VISIBILITY_MAIN,
    ChatContext,
    ChatHistoryMessage,
    ChatReplyDeliveryResult,
    ChatRequestClaim,
    ChatRequestClaimStatus,
    MemoryExtractionScheduleResult,
)
from features.chat.domain.repositories import (
    ChatContextRepository,
    ChatConversationRepository,
    ChatHistoryRepository,
    ChatRequestResultRepository,
)
from features.chat.domain.services import (
    ChatAgentOrchestrator,
    ChatContextProvider,
    ChatRequestGuard,
    ChatVoiceReplySynthesizer,
    ConversationSummaryUpdater,
    MemoryExtractionScheduler,
    RelationshipTurnRecorder,
)
from features.chat.infrastructure import postgres_repositories
from features.chat.infrastructure.context_builder import build_chat_context
from features.chat.infrastructure.conversation_summary import maybe_update_conversation_summary
from features.memory.public import schedule_memory_extraction
from features.persona.public import get_persona
from features.relationship.public import record_relationship_turn


class ChatAgentOrchestratorAdapter(ChatAgentOrchestrator):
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
        untrusted_sources: tuple[UntrustedSource, ...] = (),
        untrusted_user_message: bool = False,
    ):
        return await run_chat_agent(
            user_id,
            message,
            messages,
            conversation_id=conversation_id,
            conversation_mode=conversation_mode,
            sticker_intent=sticker_intent,
            on_text_delta=on_text_delta,
            on_progress_text=on_progress_text,
            tools_enabled=tools_enabled,
            owner_ref=owner_ref,
            owner_kind=owner_kind,
            run_id=run_id,
            claim_attempt=claim_attempt,
            owner_check=owner_check,
            untrusted_sources=untrusted_sources,
            untrusted_user_message=untrusted_user_message,
        )


class ProactiveDecisionPlannerAdapter(ProactiveDecisionPlanner):
    async def decide(
        self,
        planner_facts: dict[str, object],
        *,
        force_send: bool = False,
    ):
        return await plan_proactive_message(
            planner_facts,
            force_send=force_send,
        )


class InMemoryChatRequestGuard(ChatRequestGuard):
    _lock = threading.Lock()
    _active_user_ids: set[str] = set()

    def try_acquire(self, user_id: str) -> bool:
        if not settings.enable_chat_request_serialization:
            return True

        clean_user_id = user_id.strip()
        if not clean_user_id:
            return True

        with self._lock:
            if clean_user_id in self._active_user_ids:
                return False
            self._active_user_ids.add(clean_user_id)
            return True

    def release(self, user_id: str) -> None:
        if not settings.enable_chat_request_serialization:
            return

        clean_user_id = user_id.strip()
        if not clean_user_id:
            return

        with self._lock:
            self._active_user_ids.discard(clean_user_id)


class ChatConversationRepositoryAdapter(ChatConversationRepository):
    def ensure_conversation(self, user_id: str, conversation_id: str | None) -> str:
        return postgres_repositories.ensure_conversation(user_id, conversation_id)

    def get_or_create_active_conversation(self, user_id: str) -> str:
        return postgres_repositories.get_or_create_active_conversation(user_id)

    def add_chat_turn(
        self,
        user_id: str,
        conversation_id: str,
        user_message: str,
        assistant_reply: str,
        user_message_type: str,
        assistant_message_type: str,
        user_content_parts=(),
        assistant_content_parts=(),
        conversation_channel: str = CHAT_CHANNEL_APP,
        visibility: str = CHAT_VISIBILITY_MAIN,
        context_notes=(),
    ) -> tuple[int, int]:
        return postgres_repositories.add_chat_turn(
            user_id=user_id,
            conversation_id=conversation_id,
            user_message=user_message,
            assistant_reply=assistant_reply,
            user_message_type=user_message_type,
            assistant_message_type=assistant_message_type,
            user_content_parts=user_content_parts,
            assistant_content_parts=assistant_content_parts,
            conversation_channel=conversation_channel,
            visibility=visibility,
            context_notes=context_notes,
        )

    def count_user_messages(self, user_id: str, conversation_id: str) -> int:
        return postgres_repositories.count_user_messages(user_id, conversation_id)

    def add_inbound_message(
        self,
        *,
        user_id: str,
        conversation_id: str,
        message: str,
        message_type: str = "text",
        content_parts=(),
        conversation_channel: str = CHAT_CHANNEL_APP,
        visibility: str = CHAT_VISIBILITY_MAIN,
        client_message_id: str | None = None,
    ) -> tuple[int, str, bool]:
        return postgres_repositories.add_inbound_message(
            user_id=user_id,
            conversation_id=conversation_id,
            message=message,
            message_type=message_type,
            content_parts=content_parts,
            conversation_channel=conversation_channel,
            visibility=visibility,
            client_message_id=client_message_id,
        )

    def append_assistant_turn(
        self,
        *,
        user_id: str,
        conversation_id: str,
        user_message_id: int,
        assistant_reply: str,
        assistant_message_type: str = "text",
        assistant_content_parts=(),
        conversation_channel: str = CHAT_CHANNEL_APP,
        visibility: str = CHAT_VISIBILITY_MAIN,
        context_notes=(),
    ) -> tuple[int, int]:
        return postgres_repositories.append_assistant_turn(
            user_id=user_id,
            conversation_id=conversation_id,
            user_message_id=user_message_id,
            assistant_reply=assistant_reply,
            assistant_message_type=assistant_message_type,
            assistant_content_parts=assistant_content_parts,
            conversation_channel=conversation_channel,
            visibility=visibility,
            context_notes=context_notes,
        )

    def list_recent_user_messages(
        self,
        user_id: str,
        conversation_id: str,
        limit: int,
    ) -> tuple[tuple[int, str], ...]:
        return postgres_repositories.list_recent_user_messages(user_id, conversation_id, limit)


class ChatContextRepositoryAdapter(ChatContextRepository):
    def clear_context(self, user_id: str) -> tuple[int, int]:
        return postgres_repositories.clear_context(user_id)


class ChatHistoryRepositoryAdapter(ChatHistoryRepository):
    def get_or_create_active_conversation(self, user_id: str) -> str:
        return postgres_repositories.get_or_create_active_conversation(user_id)

    def list_messages_page(
        self,
        user_id: str,
        conversation_id: str,
        before_id: int | None,
        after_id: int | None,
        limit: int,
        channel: str = "app_chat",
    ) -> tuple[tuple[ChatHistoryMessage, ...], bool]:
        rows, has_more = postgres_repositories.list_messages_page(
            user_id,
            conversation_id,
            before_id,
            after_id,
            limit,
            channel=channel,
        )
        return (
            tuple(ChatHistoryMessage(**row) for row in rows),
            has_more,
        )


class PostgresChatRequestResultRepositoryAdapter(ChatRequestResultRepository):
    def claim(
        self,
        user_id: str,
        request_id: str,
        request_fingerprint: str,
    ) -> ChatRequestClaim:
        status, payload = postgres_repositories.claim_chat_request(
            user_id,
            request_id,
            request_fingerprint,
        )
        result = self._result_from_payload(payload) if payload is not None else None
        return ChatRequestClaim(status=ChatRequestClaimStatus(status), result=result)

    def complete(
        self,
        user_id: str,
        request_id: str,
        request_fingerprint: str,
        result: ChatReplyDeliveryResult,
    ) -> None:
        postgres_repositories.complete_chat_request(
            user_id,
            request_id,
            request_fingerprint,
            {
                "reply": result.reply,
                "audio_urls": list(result.audio_urls),
                "user_message_id": result.user_message_id,
                "assistant_message_id": result.assistant_message_id,
                "conversation_id": result.conversation_id,
                "sources": [vars(source) for source in result.sources],
                "content_parts": [vars(part) for part in result.content_parts],
            },
        )

    def abandon(self, user_id: str, request_id: str, request_fingerprint: str) -> None:
        postgres_repositories.abandon_chat_request(
            user_id,
            request_id,
            request_fingerprint,
        )

    @staticmethod
    def _result_from_payload(payload: dict[str, object]) -> ChatReplyDeliveryResult:
        return ChatReplyDeliveryResult(
            reply=str(payload.get("reply") or ""),
            audio_urls=tuple(str(url) for url in payload.get("audio_urls") or []),
            sources=tuple(
                SourceReference(**item)
                for item in payload.get("sources") or []
                if isinstance(item, dict)
            ),
            content_parts=tuple(
                ContentPart(**item)
                for item in payload.get("content_parts") or []
                if isinstance(item, dict)
            ),
            user_message_id=(
                int(payload["user_message_id"])
                if payload.get("user_message_id") is not None
                else None
            ),
            assistant_message_id=(
                int(payload["assistant_message_id"])
                if payload.get("assistant_message_id") is not None
                else None
            ),
            conversation_id=str(payload.get("conversation_id") or ""),
        )


class ChatContextProviderAdapter(ChatContextProvider):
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
    ) -> ChatContext:
        context = await build_chat_context(
            user_id,
            user_message,
            conversation_id=conversation_id,
            conversation_mode=conversation_mode,
            history_before_message_id=history_before_message_id,
            speaker_role=speaker_role,
            memory_enabled=memory_enabled,
            message_channel=message_channel,
            images=images,
        )
        return context


class ConversationSummaryUpdaterAdapter(ConversationSummaryUpdater):
    async def maybe_update_summary(self, user_id: str, conversation_id: str) -> bool:
        return await maybe_update_conversation_summary(user_id, conversation_id)


class MemoryExtractionSchedulerAdapter(MemoryExtractionScheduler):
    def schedule(
        self,
        user_id: str,
        user_message: str,
        assistant_reply: str,
        source_message_id: int,
        candidate_user_messages: tuple[tuple[int, str], ...],
        force_batch_review: bool,
    ) -> MemoryExtractionScheduleResult:
        result = schedule_memory_extraction(
            user_id=user_id,
            user_message=user_message,
            assistant_reply=assistant_reply,
            source_message_id=source_message_id,
            candidate_user_messages=candidate_user_messages,
            force_batch_review=force_batch_review,
        )
        return MemoryExtractionScheduleResult(
            should_extract=result.should_extract,
            reason=result.reason,
            job_id=result.job_id,
        )


class RelationshipTurnRecorderAdapter(RelationshipTurnRecorder):
    def record(
        self,
        user_id: str,
        user_message: str,
        source_message_id: int,
    ) -> bool:
        try:
            preferences = get_persona(user_id)
            record_relationship_turn(
                user_id=user_id,
                user_message=user_message,
                source_message_id=source_message_id,
                relationship_pace=(
                    preferences.relationship_pace if preferences.enabled else "natural"
                ),
            )
            return True
        except Exception:
            return False


class VoiceReplySynthesizerAdapter(ChatVoiceReplySynthesizer):
    async def synthesize_reply(self, reply: str) -> tuple[str, ...]:
        from features.voice.public import synthesize_voice_reply

        result = await synthesize_voice_reply(reply)
        return result.audio_urls
