from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from features.chat.domain.entities import CHAT_CHANNEL_APP, CHAT_CHANNEL_WECHAT


class ChatDeliveryOutcome(StrEnum):
    """一次渠道调用后、在租约内写回投递记录的结果。"""

    SUBMITTED = "submitted"
    DELIVERED = "delivered"
    RETRY = "retry"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeliveryReapResult:
    """本轮租约回收结果。"""

    retried: int = 0
    unknown: int = 0
    delivered: int = 0


@dataclass(frozen=True)
class UnknownDeliveryReport:
    """unknown 滞留观测：数量与最久一条已经滞留的时长（秒）。"""

    count: int
    oldest_since: datetime | None = None
    longest_age_seconds: float | None = None


# 渠道能力必须来自实际实现，不允许按渠道名假设幂等：
# - wechat：send_wechat_delivery 只返回成功/失败，调用方没有稳定幂等键，
#   也不能按业务投递 ID 查询结果；超时后无法判断是否已经发出。
# - app_chat：ChatEventBroker 是内存 SSE 广播，发布成功只代表交给本进程的订阅者，
#   没有送达回执；重连靠历史补拉。发布前崩溃时无法确认是否已到达。
# 未登记的渠道一律按不支持处理（保守转 unknown），实现了幂等重试后再显式登记。
CHANNEL_IDEMPOTENT_RETRY: dict[str, bool] = {
    CHAT_CHANNEL_WECHAT: False,
    CHAT_CHANNEL_APP: False,
}


def channel_supports_idempotent_retry(channel: str) -> bool:
    return CHANNEL_IDEMPOTENT_RETRY.get(channel.strip().lower(), False)


def idempotent_retry_channels() -> frozenset[str]:
    return frozenset(
        channel
        for channel, supported in CHANNEL_IDEMPOTENT_RETRY.items()
        if supported
    )
