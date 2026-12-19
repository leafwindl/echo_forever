from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from features.proactive_chat.domain.entities import ProactiveChatPreferences


class ContactKind(StrEnum):
    SCHEDULE = "schedule"
    SPONTANEOUS = "spontaneous"
    PRESENCE_GOAL = "presence_goal"


@dataclass(frozen=True)
class ContactDecision:
    outcome: str
    reason: str
    defer_until: datetime | None = None


def is_quiet(preference: ProactiveChatPreferences, now: datetime) -> bool:
    timezone = getattr(preference, "timezone", None)
    start = getattr(preference, "quiet_start", None)
    end = getattr(preference, "quiet_end", None)
    if not timezone or start is None or end is None:
        return False
    local = now.astimezone(ZoneInfo(timezone)).time()
    if start == end:
        return False
    return start <= local < end if start < end else local >= start or local < end


def quiet_end_after(preference: ProactiveChatPreferences, now: datetime) -> datetime:
    zone = ZoneInfo(preference.timezone)
    local_now = now.astimezone(zone)
    target_day = local_now.date()
    if (
        preference.quiet_start > preference.quiet_end
        and local_now.time() >= preference.quiet_start
    ):
        target_day += timedelta(days=1)
    local_target = datetime.combine(target_day, preference.quiet_end, tzinfo=zone)
    if local_target <= local_now:
        local_target += timedelta(days=1)
    return local_target.astimezone(UTC)


def decide_contact(
    preference: ProactiveChatPreferences,
    *,
    kind: ContactKind,
    now: datetime,
    schedule_created_by: str | None = None,
) -> ContactDecision:
    """所有主动联系路径共用的偏好判定；显式用户日程不视为自发消息。"""
    explicit = (
        kind is ContactKind.SCHEDULE
        and schedule_created_by == "user_request"
    )
    if not preference.enabled and not explicit:
        return ContactDecision("suppress", "proactive_disabled")
    allow_spontaneous = getattr(preference, "allow_spontaneous_chat", True)
    allow_echo = getattr(preference, "allow_echo_scheduling", True)
    if kind in {ContactKind.SPONTANEOUS, ContactKind.PRESENCE_GOAL} and not (
        allow_spontaneous
    ):
        return ContactDecision("suppress", "spontaneous_disabled")
    if (
        kind is ContactKind.SCHEDULE
        and schedule_created_by != "user_request"
        and not allow_spontaneous
    ):
        return ContactDecision("suppress", "spontaneous_disabled")
    if (
        kind is ContactKind.SCHEDULE
        and schedule_created_by == "echo_agent"
        and not allow_echo
    ):
        return ContactDecision("suppress", "echo_scheduling_disabled")
    if not explicit:
        paused_until = getattr(preference, "paused_until", None)
        if getattr(preference, "pause_indefinite", False) or (
            paused_until is not None and paused_until > now
        ):
            return ContactDecision("suppress", "proactive_paused")
        if getattr(preference, "consecutive_unanswered", 0) >= 2:
            return ContactDecision("suppress", "unanswered_pause")
    if is_quiet(preference, now) and not (
        explicit
        and getattr(preference, "explicit_reminder_quiet_policy", "honor") == "honor"
    ):
        return ContactDecision(
            "defer", "quiet_hours", quiet_end_after(preference, now)
        )
    return ContactDecision("send", "allowed")
