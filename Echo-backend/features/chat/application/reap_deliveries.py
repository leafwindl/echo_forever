from __future__ import annotations

import logging
from collections.abc import Collection
from dataclasses import dataclass

from features.chat.domain.delivery import UnknownDeliveryReport
from features.chat.domain.repositories import ChatTurnRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DeliveryReaperRun:
    """一轮回收的结果，附带回收后的 unknown 滞留观测。"""

    retried: int
    unknown: int
    delivered: int
    unknown_report: UnknownDeliveryReport


class ReapExpiredChatDeliveries:
    """回收租约过期的 sending：有回执→delivered，幂等渠道→retry，其余→unknown。"""

    def __init__(
        self,
        *,
        repository: ChatTurnRepository,
        idempotent_channels: Collection[str],
        batch_size: int = 50,
    ):
        self.repository = repository
        self.idempotent_channels = frozenset(
            str(channel).strip().lower() for channel in idempotent_channels
        )
        self.batch_size = batch_size

    def run_once(self) -> DeliveryReaperRun:
        result = self.repository.reap_expired_deliveries(
            self.idempotent_channels, self.batch_size
        )
        report = self.repository.get_unknown_delivery_report()
        if result.retried or result.unknown or result.delivered or report.count:
            logger.warning(
                "Chat delivery reaper recovered_to_retry=%s recovered_to_unknown=%s "
                "recovered_to_delivered=%s unknown_count=%s "
                "longest_unknown_age_seconds=%s",
                result.retried,
                result.unknown,
                result.delivered,
                report.count,
                report.longest_age_seconds,
            )
        return DeliveryReaperRun(
            retried=result.retried,
            unknown=result.unknown,
            delivered=result.delivered,
            unknown_report=report,
        )

    def unknown_report(self) -> UnknownDeliveryReport:
        return self.repository.get_unknown_delivery_report()


class ConfirmChatDeliveryReceipt:
    """明确的送达回执：外部事实，使投递进入 delivered（已 delivered 时幂等）。"""

    def __init__(self, *, repository: ChatTurnRepository):
        self.repository = repository

    def execute(self, delivery_id: str) -> bool:
        confirmed = self.repository.confirm_delivery_delivered(delivery_id)
        if confirmed:
            logger.info("Chat delivery receipt confirmed delivery_id=%s", delivery_id)
        return confirmed
