from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from features.agent.domain.delivery import build_delivery_items
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.delivery_timing import DeliveryTimingPolicy
from features.chat.domain.entities import CHAT_CHANNEL_APP, ChatReplyGroup, PreparedChatReply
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
        channel_delivery: (
            Callable[[str, str, PreparedChatReply, ChatReplyGroup], Awaitable[bool]] | None
        ) = None,
    ):
        self.repository = repository
        self.reply_generator = reply_generator
        self.request_guard = request_guard
        self.event_broker = event_broker
        self.timing_policy = timing_policy
        self.lease_seconds = lease_seconds
        self.channel_delivery = channel_delivery

    async def run_once(self) -> bool:
        # Run ID 在 claim 前生成，由 claim 原子写入队列行；整条链路只用一个 ID。
        run_id = f"run_{uuid.uuid4().hex}"
        turn = self.repository.claim_due_turn(self.lease_seconds, run_id)
        if turn is None:
            return await self._deliver_once()
        if not self.request_guard.try_acquire(turn.user_id):
            self.repository.reschedule_turn(turn.turn_id, 250, turn.lease_generation)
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
            batch = self.repository.load_batch(turn)
            prepared = await self.reply_generator.prepare(
                user_id=turn.user_id,
                message=batch.combined_content,
                conversation_id=turn.conversation_id,
                conversation_mode="chat",
                sticker_intent=batch.sticker_intent,
                history_before_message_id=turn.input_first_message_id,
                owner_ref=turn.turn_id,
                owner_kind="chat_turn",
                run_id=run_id,
                claim_attempt=turn.lease_generation,
                # 启动确认与运行期归属检查：队列行是唯一事实源。
                owner_check=lambda: self.repository.turn_run_owner_state(
                    turn.turn_id, run_id, turn.lease_generation
                ),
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
            group = self.repository.complete_turn(turn, prepared, presentation)
            if group is None:
                return True
            completed_owner = True
            self._record_turn_events(turn, batch, group)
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
            await self._publish_app_event(
                turn,
                ChatEvent(
                    event="chat.delivery.created",
                    data=self._reply_group_payload(group),
                ),
            )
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
            failed_owner = self.repository.fail_turn(
                turn.turn_id, error_code, turn.lease_generation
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

    async def _deliver_to_channel(
        self,
        turn,
        group: ChatReplyGroup,
    ) -> bool:
        """把队列里生成的回复投递回来源渠道。

        APP 走 SSE（上面已经发布），其余渠道由注入的投递端口处理。
        返回 False 表示需要重试投递。
        """
        if self.channel_delivery is None:
            return True
        channel = turn.channel
        if not channel or channel == CHAT_CHANNEL_APP:
            return True
        try:
            ok = bool(await self.channel_delivery(turn.user_id, channel, None, group))
            logger.info(
                "Channel delivery dispatched channel=%s turn_id=%s ok=%s",
                channel,
                turn.turn_id,
                ok,
            )
            return ok
        except Exception:
            logger.warning(
                "Channel delivery failed channel=%s turn_id=%s",
                channel,
                turn.turn_id,
                exc_info=True,
            )
            return False

    async def _deliver_once(self) -> bool:
        """领取一条待投递记录并投递；与生成任务使用独立状态和租约。"""
        delivery = self.repository.claim_delivery(self.lease_seconds)
        if delivery is None:
            return False
        delivery_id = str(delivery["delivery_id"])
        lease_generation = int(delivery["lease_generation"])
        group = self.repository.load_reply_group_by_id(
            str(delivery["user_id"]),
            str(delivery["reply_group_id"]),
        )
        if group is None:
            self.repository.mark_delivery_retry(
                delivery_id, "reply_group_missing", 30, lease_generation
            )
            logger.warning("Delivery reply group missing delivery_id=%s", delivery_id)
            return True
        # 读取回复组期间租约可能过期；发起任何渠道调用前必须重新确认。
        if not self.repository.delivery_claim_is_live(delivery_id, lease_generation):
            logger.warning(
                "Delivery claim expired before channel call delivery_id=%s", delivery_id
            )
            return True
        ok = False
        if self.channel_delivery is not None:
            try:
                ok = bool(
                    await self.channel_delivery(
                        str(delivery["user_id"]),
                        str(delivery["channel"]),
                        None,
                        group,
                    )
                )
            except Exception:
                logger.warning("Delivery raised delivery_id=%s", delivery_id, exc_info=True)
        if ok:
            self.repository.mark_delivery_delivered(delivery_id, lease_generation)
            logger.info("Delivery succeeded delivery_id=%s", delivery_id)
        else:
            self.repository.mark_delivery_retry(
                delivery_id, "channel_delivery_failed", 30, lease_generation
            )
            logger.warning("Delivery retry scheduled delivery_id=%s", delivery_id)
        return True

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

    @staticmethod
    def _reply_group_payload(group) -> dict[str, object]:
        return {
            "turn_id": group.turn_id,
            "reply_group_id": group.reply_group_id,
            "conversation_id": group.conversation_id,
            "presentation": {
                "agent_elapsed_ms": group.presentation.agent_elapsed_ms,
                "initial_delay_ms": group.presentation.initial_delay_ms,
                "message_delays_ms": list(group.presentation.message_delays_ms),
            },
            "messages": [
                {
                    "message_id": message.message_id,
                    "stable_message_id": message.stable_message_id,
                    "client_message_id": message.client_message_id,
                    "role": message.role,
                    "message_type": message.message_type,
                    "content": message.content,
                    "content_parts": [
                        {
                            "type": part.type,
                            "text": part.text,
                            "sticker_id": part.sticker_id,
                            "url": part.url,
                        }
                        for part in message.content_parts
                    ],
                    "sources": [
                        {
                            "title": source.title,
                            "url": source.url,
                            "snippet": source.snippet,
                            "published_at": source.published_at,
                        }
                        for source in message.sources
                    ],
                    "agent_turn_id": message.agent_turn_id,
                    "reply_group_id": message.reply_group_id,
                    "sequence_in_group": message.sequence_in_group,
                    "in_reply_to_message_id": message.in_reply_to_message_id,
                    "conversation_channel": message.conversation_channel,
                    "producer": message.producer,
                    "created_at": message.created_at.isoformat(),
                }
                for message in group.messages
            ],
        }
