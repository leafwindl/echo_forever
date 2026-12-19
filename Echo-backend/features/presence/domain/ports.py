from __future__ import annotations

from datetime import datetime
from typing import Protocol

from dataclasses import dataclass

from features.presence.domain.entities import (
    AgendaItem,
    PresenceContext,
    PresenceMemory,
    PresenceState,
    PresenceThought,
    ThoughtDraft,
)


class PresenceRepository(Protocol):
    def get_or_create_state(self, user_id: str) -> PresenceState: ...

    def save_state(self, state: PresenceState) -> None: ...

    def recent_thoughts(self, user_id: str, limit: int) -> list[PresenceThought]: ...

    def add_thought(self, thought: PresenceThought) -> None: ...

    def record_event(
        self,
        *,
        user_id: str,
        event_type: str,
        detail: dict,
        now: datetime,
    ) -> None: ...

    def ensure_agenda(
        self,
        user_id: str,
        items: tuple[tuple[str, str, str], ...],
    ) -> None: ...

    def pick_agenda_item(
        self,
        user_id: str,
        action_kinds: tuple[str, ...],
    ) -> AgendaItem | None: ...


class PresenceContextSource(Protocol):
    async def load(self, user_id: str, limit: int) -> PresenceContext: ...

    def recent_user_ids(self, limit: int) -> tuple[str, ...]: ...


class PresenceMemorySource(Protocol):
    async def recall(self, user_id: str, query: str) -> PresenceMemory | None: ...


class PresenceThoughtGenerator(Protocol):
    async def generate(
        self,
        *,
        state: PresenceState,
        context: PresenceContext,
        memory: PresenceMemory | None,
        recent_thoughts: tuple[PresenceThought, ...],
        now: datetime,
    ) -> ThoughtDraft: ...


class PresenceQuietHours(Protocol):
    def is_quiet(self, user_id: str, now: datetime) -> bool: ...

    def can_send_spontaneous(self, user_id: str, now: datetime) -> bool: ...


@dataclass(frozen=True)
class PresenceContactPermission:
    allowed: bool
    reason: str


class PresenceContactPolicy(Protocol):
    """统一联系策略在 presence 侧的只读端口。"""

    def check_spontaneous(self, user_id: str, now: datetime) -> PresenceContactPermission: ...


class PresenceMemoryWriter(Protocol):
    async def remember(self, *, user_id: str, text: str, salience: float) -> str | None: ...


class PresenceGoalCreator(Protocol):
    """把一次主动意图交给统一投递通道，返回目标 id。

    presence 不再直接写聊天消息：投递（推送、重试、并发保护）由 proactive job
    通道统一负责。
    """

    def create_goal(
        self,
        *,
        user_id: str,
        intent: str,
        trigger_type: str = "presence",
        trigger_ref: str = "",
        action_intent: str = "",
        plan: str = "",
    ) -> str: ...
