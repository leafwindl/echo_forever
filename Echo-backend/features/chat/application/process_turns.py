from __future__ import annotations

import logging
import time
import uuid

from features.agent.domain.delivery import build_delivery_items
from features.chat.application.blocking import BlockingRunner, run_in_thread
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.delivery_timing import DeliveryTimingPolicy
from features.chat.domain.entities import CHAT_CHANNEL_APP
from features.chat.domain.input_sources import input_sources
from features.chat.domain.repositories import ChatTurnRepository
from features.chat.domain.services import ChatRequestGuard
from features.chat.infrastructure.events import ChatEvent, ChatEventBroker
from features.conversation_events.public import (
    ACTOR_ECHO,
    ACTOR_USER,
    EVENT_MESSAGE,
    record_conversation_event,
)

logger = logging.getLogger(__name__)


class ProcessPendingChatTurns:
    def __init__(
        self,
        *,
        repository: ChatTurnRepository,
        reply_generator: GenerateChatReply,
        request_guard: ChatRequestGuard,
        event_broker: ChatEventBroker,
        timing_policy: DeliveryTimingPolicy,
        lease_seconds: int,
        offload: BlockingRunner | None = None,
    ):
        self.repository = repository
        self.reply_generator = reply_generator
        self.request_guard = request_guard
        self.event_broker = event_broker
        self.timing_policy = timing_policy
        self.lease_seconds = lease_seconds
        self._offload = offload or run_in_thread

    async def run_once(self) -> bool:
        # Run ID 在 claim 前生成，由 claim 原子写入队列行；整条链路只用一个 ID。
        run_id = f"run_{uuid.uuid4().hex}"
        turn = await self._offload(
            lambda: self.repository.claim_due_turn(self.lease_seconds, run_id)
        )
        if turn is None:
            return False
        if not self.request_guard.try_acquire(turn.user_id):
            await self._offload(
                lambda: self.repository.reschedule_turn(
                    turn.turn_id, 250, turn.lease_generation
                )
            )
            return True

        await self._publish_app_event(
            turn,
            ChatEvent(
                event="chat.typing.started",
                data={
                    "turn_id": turn.turn_id,
                    "conversation_id": turn.conversation_id,
                },
            ),
        )
        started_at = time.perf_counter()
        completed_owner = False
        failed_owner = False
        try:
            batch = await self._offload(lambda: self.repository.load_batch(turn))

            async def _owner_check() -> str | None:
                # 归属查询是同步仓储调用，必须离事件循环：否则运行期检查会卡住投递/回收。
                return await self._offload(
                    lambda: self.repository.turn_run_owner_state(
                        turn.turn_id, run_id, turn.lease_generation
                    )
                )

            # A batch may include more than one attachment or channel. Never
            # infer provenance from the first message or the rendered text.
            messages = getattr(batch, "messages", ())
            sources = tuple(
                source
                for item in messages
                for source in input_sources(
                    item.conversation_channel or "",
                    item.message_type,
                    tuple(part.type for part in item.content_parts),
                )
            )
            if not messages:
                sources = input_sources("", "text")
            prepared = await self.reply_generator.prepare(
                user_id=turn.user_id,
                message=batch.combined_content,
                conversation_id=turn.conversation_id,
                conversation_mode="chat",
                message_channel=turn.channel,
                inbound_sources=sources,
                sticker_intent=batch.sticker_intent,
                history_before_message_id=turn.input_first_message_id,
                owner_ref=turn.turn_id,
                owner_kind="chat_turn",
                run_id=run_id,
                claim_attempt=turn.lease_generation,
                # 启动确认与运行期归属检查：队列行是唯一事实源。
                owner_check=_owner_check,
                allow_task_commands=len(messages) == 1,
            )
            elapsed_ms = int((time.perf_counter() - started_at) * 1000)
            delivery_types = [
                item.message_type
                for item in build_delivery_items(
                    prepared.reply_segments,
                    tuple(
                        part
                        for part in prepared.content_parts
                        if part.type == "sticker" and part.sticker_id
                    ),
                    prepared.sticker_placement,
                )
            ]
            if not delivery_types:
                delivery_types.append("text")
            presentation = self.timing_policy.build(
                delivery_types=tuple(delivery_types),
                agent_elapsed_ms=elapsed_ms,
                text_segments=prepared.reply_segments,
            )
            group = await self._offload(
                lambda: self.repository.complete_turn(turn, prepared, presentation)
            )
            if group is None:
                return True
            completed_owner = True
            await self._offload(lambda: self._record_turn_events(turn, batch, group))
            try:
                await self.reply_generator.finalize_persisted_turn(
                    user_id=turn.user_id,
                    conversation_id=turn.conversation_id,
                    user_message=batch.combined_content,
                    assistant_reply=prepared.reply,
                    source_message_id=turn.input_last_message_id,
                )
            except Exception:
                logger.warning(
                    "Queued chat post-processing failed turn_id=%s",
                    turn.turn_id,
                    exc_info=True,
                )
            # APP 回复的实时发布归独立投递循环（outbound_deliveries），
            # 生成循环只负责产出并落库，不因投递或事件发布阻塞。
            logger.info(
                "Queued chat turn completed turn_id=%s message_count=%s deliveries=%s "
                "duration_ms=%s",
                turn.turn_id,
                turn.message_count,
                len(group.messages),
                elapsed_ms,
            )
            return True
        except Exception as exc:
            error_code = type(exc).__name__[:120]
            # 只有本次领取仍持有 Turn 时，失败事件才有效；旧 owner 不得
            # 用失败事件或 typing 收尾覆盖新领取。
            failed_owner = await self._offload(
                lambda: self.repository.fail_turn(
                    turn.turn_id, error_code, turn.lease_generation
                )
            )
            logger.exception("Queued chat turn failed turn_id=%s", turn.turn_id)
            if failed_owner:
                await self._publish_app_event(
                    turn,
                    ChatEvent(
                        event="chat.turn.failed",
                        data={
                            "turn_id": turn.turn_id,
                            "conversation_id": turn.conversation_id,
                            "error_code": error_code,
                        },
                    ),
                )
            return True
        finally:
            self.request_guard.release(turn.user_id)
            if completed_owner or failed_owner:
                await self._publish_app_event(
                    turn,
                    ChatEvent(
                        event="chat.typing.stopped",
                        data={
                            "turn_id": turn.turn_id,
                            "conversation_id": turn.conversation_id,
                        },
                    ),
                )

    async def _publish_app_event(self, turn, event: ChatEvent) -> None:
        """实时事件只发给 APP 渠道，微信回复不进入 APP 的实时流。"""
        if turn.channel != CHAT_CHANNEL_APP:
            return
        await self.event_broker.publish(turn.user_id, event)

    @staticmethod
    def _record_turn_events(turn, batch, group) -> None:
        """把队列处理完的一轮写进统一事件流；失败只记日志。"""
        try:
            record_conversation_event(
                event_type=EVENT_MESSAGE,
                source=turn.channel,
                actor=ACTOR_USER,
                user_id=turn.user_id,
                conversation_id=turn.conversation_id,
                turn_id=turn.turn_id,
                content=batch.combined_content,
                payload={
                    "turn_id": turn.turn_id,
                    "message_count": turn.message_count,
                    "message_id": turn.input_last_message_id,
                },
            )
            for message in group.messages:
                record_conversation_event(
                    event_type=EVENT_MESSAGE,
                    source=turn.channel,
                    actor=ACTOR_ECHO,
                    user_id=turn.user_id,
                    conversation_id=turn.conversation_id,
                    turn_id=turn.turn_id,
                    content=message.content,
                    payload={
                        "message_id": message.message_id,
                        "message_type": message.message_type,
                        "sequence_in_group": message.sequence_in_group,
                    },
                )
        except Exception:
            logger.warning("record queued chat events failed", exc_info=True)
