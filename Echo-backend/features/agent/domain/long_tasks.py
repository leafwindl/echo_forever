from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

MAX_TASK_GOAL_LENGTH = 500
MAX_TASK_MATERIALS = 8
MAX_MATERIAL_TITLE_LENGTH = 200
MAX_MATERIAL_TEXT_LENGTH = 12_000
MAX_TASK_ID_LENGTH = 160


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSING = "pausing"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    BLOCKED = "blocked"
    EXPIRED = "expired"


class TaskAction(StrEnum):
    PAUSE = "pause"
    EXCLUDE = "exclude"
    RESUME = "resume"
    CANCEL = "cancel"


class LongTaskConflict(ValueError):
    """The command is incompatible with the current task state."""


class LongTasksDisabled(RuntimeError):
    """Long tasks are disabled in this process."""


@dataclass(frozen=True)
class TaskMaterial:
    material_id: str
    title: str
    included: bool


@dataclass(frozen=True)
class LongTask:
    task_id: str
    conversation_id: str | None
    goal: str
    status: TaskStatus
    materials: tuple[TaskMaterial, ...]
    completed: int
    total: int
    result: str | None
    notify_on_completion: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class TaskSubmission:
    user_id: str
    conversation_id: str | None
    goal: str
    materials: tuple[tuple[str, str], ...]
    notify_on_completion: bool
    request_id: str | None


@dataclass(frozen=True)
class TaskEvidence:
    material_id: str
    title: str
    quote: str | None


@dataclass(frozen=True)
class TaskClaim:
    task_id: str
    user_id: str
    conversation_id: str | None
    generation: int
    goal: str
    logical_step_id: str | None = None
    source_text: str | None = None
    evidence: tuple[TaskEvidence, ...] = ()
    notification_key: str | None = None


class LongTaskRepository(Protocol):
    def create(self, submission: TaskSubmission) -> LongTask: ...

    def list(self, user_id: str, conversation_id: str | None) -> Sequence[LongTask]: ...

    def get(self, user_id: str, task_id: str) -> LongTask | None: ...

    def control(
        self,
        user_id: str,
        task_id: str,
        action: TaskAction,
        material_id: str | None,
        request_id: str | None,
    ) -> LongTask | None: ...

    def claim(self, lease_seconds: int) -> TaskClaim | None: ...

    def complete_step(self, claim: TaskClaim, *, quote: str | None, result: str | None) -> bool:
        ...

    def fail_step(self, claim: TaskClaim, error_code: str) -> bool: ...

    def finish_notification(self, claim: TaskClaim, *, delivered: bool) -> bool: ...


def control_transition(
    status: TaskStatus, action: TaskAction, *, has_live_step: bool
) -> TaskStatus:
    if action is TaskAction.PAUSE:
        if status in (TaskStatus.PAUSED, TaskStatus.PAUSING):
            return status
        if status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            return TaskStatus.PAUSING if has_live_step else TaskStatus.PAUSED
    if action is TaskAction.EXCLUDE and status in (TaskStatus.PAUSED, TaskStatus.PAUSING):
        return TaskStatus.PAUSING if has_live_step else TaskStatus.PAUSED
    if action is TaskAction.RESUME:
        if status in (TaskStatus.QUEUED, TaskStatus.RUNNING):
            return status
        if status in (TaskStatus.PAUSED, TaskStatus.BLOCKED):
            return TaskStatus.QUEUED
    if action is TaskAction.CANCEL and status not in (TaskStatus.COMPLETED, TaskStatus.EXPIRED):
        return TaskStatus.CANCELLED
    raise LongTaskConflict(f"Cannot {action} a {status} task")
