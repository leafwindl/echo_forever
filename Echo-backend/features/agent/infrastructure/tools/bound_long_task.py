from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ConfigDict

from features.agent.application.execute_tool import ToolExecutor
from features.agent.domain.entities import AgentToolCall, AgentToolResult, AgentToolStatus, ToolSpecification
from features.agent.domain.tools import ToolDefinition, ToolExecutionContext, ToolRegistry
from features.agent.domain.trust import EffectClass


class _BoundArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def run_bound_start_long_task(
    *,
    user_id: str,
    conversation_id: str,
    turn_id: str,
    start: Callable[[], Awaitable[str]],
) -> AgentToolResult:
    """Run the task tool using only inputs already bound by the trusted APP adapter."""
    name = "start_long_task"

    async def handle(_context: ToolExecutionContext, _: BaseModel) -> AgentToolResult:
        task_id = await start()
        return AgentToolResult(
            call_id="",
            tool_name=name,
            status=AgentToolStatus.COMPLETED,
            data={"task_id": task_id},
        )

    registry = ToolRegistry()
    registry.register(ToolDefinition(
        specification=ToolSpecification(
            name=name,
            description="创建用户在当前 APP 消息中明确委托的只读论文比较任务。",
            timeout_seconds=10,
            allowed_modes=("chat",),
            max_calls_per_turn=1,
            effect_class=EffectClass.SELF_STATE,
        ),
        arguments_model=_BoundArguments,
        handler=handle,
    ))
    return await ToolExecutor(registry).execute(
        ToolExecutionContext(
            user_id=user_id,
            conversation_id=conversation_id,
            conversation_mode="chat",
            agent_turn_id=turn_id,
        ),
        AgentToolCall(call_id=turn_id, tool_name=name, arguments={}),
    )
