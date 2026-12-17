from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from features.agent.domain.entities import (
    AgentToolResult,
    AgentToolStatus,
    ToolSpecification,
)
from features.agent.domain.trust import ContentTrust, UntrustedSource
from features.agent.domain.tools import ToolDefinition, ToolExecutionContext, ToolRegistry
from features.proactive_chat.infrastructure.postgres_repository import (
    PostgresProactiveChatRepository,
)


class CreateChatScheduleArguments(BaseModel):
    intent: str = Field(min_length=1, max_length=500)
    schedule_type: Literal["once", "daily", "weekly"] = "once"
    local_datetime: datetime
    timezone: str = Field(default="Asia/Shanghai", min_length=1, max_length=80)
    user_visible_label: str = Field(default="", max_length=100)


class ListChatSchedulesArguments(BaseModel):
    include_inactive: bool = False


class CancelChatScheduleArguments(BaseModel):
    schedule_id: str = Field(min_length=1, max_length=128)


def _is_explicit_user_request(message: str) -> bool:
    return bool(
        re.search(
            r"提醒(?:我)?|叫我|喊我|设(?:置)?(?:一个)?(?:提醒|闹钟|定时)|"
            r"到时候.{0,6}(?:提醒|问我|叫我)|记得.{0,6}(?:提醒|叫我)",
            message,
        )
    )


def register_schedule_tools(
    registry: ToolRegistry,
    repository: PostgresProactiveChatRepository | None = None,
) -> None:
    schedules = repository or PostgresProactiveChatRepository()

    async def create_handler(
        context: ToolExecutionContext, arguments: BaseModel
    ) -> AgentToolResult:
        parsed = CreateChatScheduleArguments.model_validate(arguments)
        # 可信用户确认后的显式提醒授权与原始直接指令走同一合法语义；
        # 模型/工具结果不能伪造 is_confirmation_resume，它只由确认服务设置。
        explicit = context.is_confirmation_resume or _is_explicit_user_request(
            context.trigger_message
        )
        creator = "user_request" if explicit else "echo_agent"
        preference = schedules.get_preferences(context.user_id)
        if creator == "echo_agent" and (
            not preference.enabled or not preference.allow_echo_scheduling
        ):
            payload = {"created": False, "reason": "echo_scheduling_disabled"}
            return AgentToolResult(
                call_id="",
                tool_name="create_chat_schedule",
                status=AgentToolStatus.FAILED,
                data=payload,
                safe_for_model=json.dumps(payload, ensure_ascii=False),
                error_code="echo_scheduling_disabled",
            )
        if creator == "echo_agent" and parsed.schedule_type != "once":
            payload = {"created": False, "reason": "echo_can_only_create_once"}
            return AgentToolResult(
                call_id="",
                tool_name="create_chat_schedule",
                status=AgentToolStatus.FAILED,
                data=payload,
                safe_for_model=json.dumps(payload, ensure_ascii=False),
                error_code="echo_can_only_create_once",
            )
        try:
            schedule = schedules.create_schedule(
                user_id=context.user_id,
                conversation_id=context.conversation_id,
                created_by=creator,
                schedule_type=parsed.schedule_type,
                intent=parsed.intent,
                user_visible_label=parsed.user_visible_label,
                local_datetime=parsed.local_datetime,
                timezone=parsed.timezone,
            )
        except ValueError as exc:
            payload = {"created": False, "reason": str(exc)}
            return AgentToolResult(
                call_id="",
                tool_name="create_chat_schedule",
                status=AgentToolStatus.FAILED,
                data=payload,
                safe_for_model=json.dumps(payload, ensure_ascii=False),
                error_code="invalid_schedule",
            )
        payload = {
            "created": True,
            "schedule_id": schedule.schedule_id,
            "created_by": schedule.created_by,
            "next_run_at": schedule.next_run_at.isoformat(),
            "timezone": schedule.timezone,
            "label": schedule.user_visible_label,
        }
        return AgentToolResult(
            call_id="",
            tool_name="create_chat_schedule",
            status=AgentToolStatus.COMPLETED,
            data=payload,
            safe_for_model=json.dumps(payload, ensure_ascii=False),
        )

    async def list_handler(context: ToolExecutionContext, arguments: BaseModel) -> AgentToolResult:
        parsed = ListChatSchedulesArguments.model_validate(arguments)
        items = schedules.list_schedules(context.user_id)
        if not parsed.include_inactive:
            items = tuple(item for item in items if item.status in {"active", "paused"})
        payload = {
            "schedules": [
                {
                    "schedule_id": item.schedule_id,
                    "status": item.status,
                    "next_run_at": item.next_run_at.isoformat(),
                    "timezone": item.timezone,
                }
                for item in items[:20]
            ],
            # 用户可写自由文本不是服务端事实：单独列出，只能作为不可信内容进入上下文。
            "untrusted_schedule_text": [
                {
                    "schedule_id": item.schedule_id,
                    "label": item.user_visible_label,
                    "intent": item.intent,
                }
                for item in items[:20]
                if item.user_visible_label or item.intent
            ],
        }
        untrusted_sources = tuple(
            UntrustedSource(
                source_type="schedule_user_text",
                source_ref=item.schedule_id,
            )
            for item in items[:20]
            if item.user_visible_label or item.intent
        )
        return AgentToolResult(
            call_id="",
            tool_name="list_chat_schedules",
            status=AgentToolStatus.COMPLETED,
            # 只有服务端归属/结构化字段可信；自由文本随 untrusted_sources 单独计数。
            trust=ContentTrust.TRUSTED,
            untrusted_sources=untrusted_sources,
            data=payload,
            safe_for_model=json.dumps(payload, ensure_ascii=False),
        )

    async def cancel_handler(
        context: ToolExecutionContext, arguments: BaseModel
    ) -> AgentToolResult:
        parsed = CancelChatScheduleArguments.model_validate(arguments)
        cancelled = schedules.delete_schedule(context.user_id, parsed.schedule_id.strip())
        payload = {"cancelled": cancelled, "schedule_id": parsed.schedule_id.strip()}
        return AgentToolResult(
            call_id="",
            tool_name="cancel_chat_schedule",
            status=AgentToolStatus.COMPLETED if cancelled else AgentToolStatus.NO_RESULT,
            data=payload,
            safe_for_model=json.dumps(payload, ensure_ascii=False),
        )

    registry.register(
        ToolDefinition(
            specification=ToolSpecification(
                name="create_chat_schedule",
                description=(
                    "创建用户可见的定时提醒；时间含糊时先问清。"
                ),
                timeout_seconds=5,
                allowed_modes=("chat", "call"),
                max_calls_per_turn=1,
                max_successful_calls_per_turn=1,
            ),
            arguments_model=CreateChatScheduleArguments,
            handler=create_handler,
        )
    )
    registry.register(
        ToolDefinition(
            specification=ToolSpecification(
                name="list_chat_schedules",
                description="列出用户可见的定时提醒和回访。",
                timeout_seconds=5,
                allowed_modes=("chat", "call"),
                max_calls_per_turn=1,
            ),
            arguments_model=ListChatSchedulesArguments,
            handler=list_handler,
        )
    )
    registry.register(
        ToolDefinition(
            specification=ToolSpecification(
                name="cancel_chat_schedule",
                description="按 list_chat_schedules 返回的 schedule_id 取消一条提醒。",
                timeout_seconds=5,
                allowed_modes=("chat", "call"),
                max_calls_per_turn=1,
            ),
            arguments_model=CancelChatScheduleArguments,
            handler=cancel_handler,
        )
    )
