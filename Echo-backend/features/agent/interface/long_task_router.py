import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, status
from pydantic import BaseModel, ConfigDict, Field
from shared.interface.dependencies import CurrentUser, get_current_user

from features.agent.domain.long_tasks import (
    MAX_MATERIAL_TEXT_LENGTH,
    MAX_MATERIAL_TITLE_LENGTH,
    MAX_TASK_GOAL_LENGTH,
    MAX_TASK_ID_LENGTH,
    MAX_TASK_MATERIALS,
    TaskAction,
    TaskStatus,
)
from features.agent.public import (
    LongTask,
    LongTaskConflict,
    control_long_task,
    create_long_task,
    get_long_task,
    list_long_tasks,
    long_tasks_available,
)

_TaskId = Annotated[str, Path(min_length=1, max_length=MAX_TASK_ID_LENGTH)]
_User = Annotated[CurrentUser, Depends(get_current_user)]
_IdempotencyKey = Annotated[
    str | None, Header(alias="Idempotency-Key", min_length=1, max_length=MAX_TASK_ID_LENGTH)
]


class PaperMaterialRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=MAX_MATERIAL_TITLE_LENGTH)
    text: str = Field(min_length=1, max_length=MAX_MATERIAL_TEXT_LENGTH)


class CreateLongTaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=MAX_TASK_GOAL_LENGTH)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=MAX_TASK_ID_LENGTH)
    materials: list[PaperMaterialRequest] = Field(min_length=1, max_length=MAX_TASK_MATERIALS)
    notify_on_completion: bool = True


class LongTaskControlRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: TaskAction
    material_id: str | None = Field(default=None, min_length=1, max_length=MAX_TASK_ID_LENGTH)


class TaskMaterialResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    material_id: str
    title: str
    included: bool


class TaskProgressResponse(BaseModel):
    completed: int
    total: int


class LongTaskResponse(BaseModel):
    task_id: str
    goal: str
    status: TaskStatus
    materials: list[TaskMaterialResponse]
    progress: TaskProgressResponse
    result: str | None
    notify_on_completion: bool
    created_at: datetime
    updated_at: datetime


class LongTaskListResponse(BaseModel):
    items: list[LongTaskResponse]


def _task_response(task: LongTask | None) -> LongTaskResponse:
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    return LongTaskResponse(
        task_id=task.task_id,
        goal=task.goal,
        status=task.status,
        materials=[TaskMaterialResponse.model_validate(item) for item in task.materials],
        progress=TaskProgressResponse(completed=task.completed, total=task.total),
        result=task.result,
        notify_on_completion=task.notify_on_completion,
        created_at=task.created_at,
        updated_at=task.updated_at,
    )


def _require_long_tasks() -> None:
    if not long_tasks_available():
        raise HTTPException(status_code=503, detail="Long tasks are disabled")


def create_long_task_router(resolve_conversation: Callable[..., str | None]) -> APIRouter:
    router = APIRouter(prefix="/agent/tasks", tags=["agent-tasks"])

    @router.get("")
    async def list_tasks(current_user: _User) -> LongTaskListResponse:
        _require_long_tasks()
        tasks = await list_long_tasks(user_id=current_user.user_id)
        return LongTaskListResponse(items=[_task_response(task) for task in tasks])

    @router.post("", status_code=status.HTTP_201_CREATED)
    async def create_task(
        payload: CreateLongTaskRequest, current_user: _User, request_id: _IdempotencyKey = None
    ) -> LongTaskResponse:
        _require_long_tasks()
        try:
            conversation_id = await asyncio.to_thread(
                resolve_conversation,
                user_id=current_user.user_id,
                conversation_id=payload.conversation_id,
            )
            if conversation_id is None:
                raise HTTPException(status_code=404, detail="Conversation not found")
            task = await create_long_task(
                user_id=current_user.user_id,
                goal=payload.goal,
                materials=tuple((item.title, item.text) for item in payload.materials),
                conversation_id=conversation_id,
                notify_on_completion=payload.notify_on_completion,
                request_id=request_id,
            )
        except LongTaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _task_response(task)

    @router.get("/{task_id}")
    async def read_task(task_id: _TaskId, current_user: _User) -> LongTaskResponse:
        _require_long_tasks()
        return _task_response(await get_long_task(user_id=current_user.user_id, task_id=task_id))

    @router.post("/{task_id}/control")
    async def control_task(
        task_id: _TaskId,
        payload: LongTaskControlRequest,
        current_user: _User,
        request_id: _IdempotencyKey = None,
    ) -> LongTaskResponse:
        _require_long_tasks()
        try:
            task = await control_long_task(
                user_id=current_user.user_id,
                task_id=task_id,
                action=payload.action,
                material_id=payload.material_id,
                request_id=request_id,
            )
        except LongTaskConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _task_response(task)

    return router
