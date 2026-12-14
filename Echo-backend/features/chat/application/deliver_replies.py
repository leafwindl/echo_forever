from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from features.chat.domain.delivery import ChatDeliveryOutcome
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    ChatReplyGroup,
    PreparedChatReply,
)
from features.chat.domain.repositories import ChatTurnRepository
from features.chat.infrastructure.events import ChatEvent, ChatEventBroker

logger = logging.getLogger(__name__)

ChannelDelivery = Callable[
    [str, str, PreparedChatReply | None, ChatReplyGroup],
    Awaitable[ChatDeliveryOutcome | bool],
]


def reply_group_payload(group: ChatReplyGroup) -> dict[str, object]:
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


class ProcessPendingChatDeliveries:
    """独立投递循环：每次最多领取一条待投递记录，与生成循环不共享执行状态。

    投递成功只回写 transport 层已经接受的事实：
    - APP SSE 发布成功 / 渠道仅返回 ok：submitted（无送达回执，不再自动重发）；
    - 渠道明确返回送达回执：delivered；
    - 只有渠道明确声明“确定未发出且可安全重试”（RETRY）才进入 retry / failed；
    - 调用抛异常或渠道无法确认是否已发出：unknown，绝不自动重发。
    unknown 不会被 claim_delivery 选中，只能通过人工核对或回执确认离开。
    """

    def __init__(
        self,
        *,
        repository: ChatTurnRepository,
        event_broker: ChatEventBroker,
        lease_seconds: int,
        channel_delivery: ChannelDelivery | None = None,
        retry_delay_seconds: int = 30,
        max_retry_delay_seconds: int = 600,
    ):
        self.repository = repository
        self.event_broker = event_broker
        self.lease_seconds = lease_seconds
        self.channel_delivery = channel_delivery
        self.retry_delay_seconds = retry_delay_seconds
        self.max_retry_delay_seconds = max_retry_delay_seconds

    async def run_once(self) -> bool:
        delivery = self.repository.claim_delivery(self.lease_seconds)
        if delivery is None:
            return False
        delivery_id = str(delivery["delivery_id"])
        lease_generation = int(delivery["lease_generation"])
        attempt_count = int(delivery.get("attempt_count") or 0)
        user_id = str(delivery["user_id"])
        channel = str(delivery["channel"])
        group = self.repository.load_reply_group_by_id(
            user_id,
            str(delivery["reply_group_id"]),
        )
        if group is None:
            self._schedule_retry(
                delivery_id, "reply_group_missing", lease_generation, attempt_count
            )
            logger.warning("Delivery reply group missing delivery_id=%s", delivery_id)
            return True
        # 读取回复组期间租约可能过期；发起任何外部调用前必须重新确认。
        if not self.repository.delivery_claim_is_live(delivery_id, lease_generation):
            logger.warning(
                "Delivery claim expired before channel call delivery_id=%s", delivery_id
            )
            return True
        if channel == CHAT_CHANNEL_APP:
            await self._deliver_to_app(
                delivery_id, lease_generation, attempt_count, user_id, group
            )
            return True
        outcome = ChatDeliveryOutcome.RETRY
        error_code = "channel_delivery_failed"
        if self.channel_delivery is None:
            error_code = "channel_delivery_unavailable"
        else:
            try:
                outcome = self._normalize_outcome(
                    await self.channel_delivery(user_id, channel, None, group)
                )
            except Exception:
                logger.warning(
                    "Delivery raised delivery_id=%s", delivery_id, exc_info=True
                )
                outcome = ChatDeliveryOutcome.UNKNOWN
                error_code = "channel_delivery_raised"
        if outcome is ChatDeliveryOutcome.SUBMITTED:
            self.repository.mark_delivery_submitted(delivery_id, lease_generation)
            logger.info(
                "Delivery submitted delivery_id=%s channel=%s", delivery_id, channel
            )
        elif outcome is ChatDeliveryOutcome.DELIVERED:
            self.repository.mark_delivery_delivered(delivery_id, lease_generation)
            logger.info(
                "Delivery delivered delivery_id=%s channel=%s", delivery_id, channel
            )
        elif outcome is ChatDeliveryOutcome.UNKNOWN:
            self.repository.mark_delivery_unknown(
                delivery_id,
                error_code
                if error_code != "channel_delivery_failed"
                else "channel_delivery_unknown",
                lease_generation,
            )
            logger.warning(
                "Delivery outcome unknown, manual verification required "
                "delivery_id=%s channel=%s",
                delivery_id,
                channel,
            )
        else:
            self._schedule_retry(
                delivery_id, error_code, lease_generation, attempt_count
            )
            logger.warning(
                "Delivery retry scheduled delivery_id=%s channel=%s",
                delivery_id,
                channel,
            )
        return True

    async def _deliver_to_app(
        self,
        delivery_id: str,
        lease_generation: int,
        attempt_count: int,
        user_id: str,
        group: ChatReplyGroup,
    ) -> None:
        try:
            await self.event_broker.publish(
                user_id,
                ChatEvent(
                    event="chat.delivery.created",
                    data=reply_group_payload(group),
                ),
            )
        except Exception:
            logger.warning(
                "App SSE publish raised delivery_id=%s", delivery_id, exc_info=True
            )
            self._schedule_retry(
                delivery_id,
                "app_sse_publish_failed",
                lease_generation,
                attempt_count,
            )
            return
        # SSE 写入成功只代表已提交给本进程的事件流，不代表客户端已收到。
        if self.repository.mark_delivery_submitted(delivery_id, lease_generation):
            logger.info("Delivery submitted delivery_id=%s channel=app_chat", delivery_id)
        else:
            logger.warning(
                "Delivery submitted writeback lost lease delivery_id=%s", delivery_id
            )

    def _schedule_retry(
        self,
        delivery_id: str,
        error_code: str,
        lease_generation: int,
        attempt_count: int,
    ) -> None:
        delay_seconds = min(
            self.retry_delay_seconds * (2 ** min(max(attempt_count, 0), 5)),
            self.max_retry_delay_seconds,
        )
        self.repository.mark_delivery_retry(
            delivery_id, error_code, delay_seconds, lease_generation
        )

    @staticmethod
    def _normalize_outcome(raw: ChatDeliveryOutcome | bool | str) -> ChatDeliveryOutcome:
        """只有明确可重试才返回 RETRY；布尔失败无法证明未发出，保守按 UNKNOWN。"""
        if isinstance(raw, ChatDeliveryOutcome):
            return raw
        if raw is True:
            return ChatDeliveryOutcome.SUBMITTED
        if raw is False:
            return ChatDeliveryOutcome.UNKNOWN
        if isinstance(raw, str):
            try:
                return ChatDeliveryOutcome(raw)
            except ValueError:
                return ChatDeliveryOutcome.UNKNOWN
        return ChatDeliveryOutcome.UNKNOWN
