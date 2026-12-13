"""把 Agent 循环结果翻译成 Run 终态（纯规则）。

背景：`model_loop` 会在"降级成功"时返回 `completed=True` 且带 `error_code`
（例如 `agent_step_limit`）。v2.1.3 要求 completed 时 error_code 为空，
但直接把它判成 failed 会改变 letters / proactive 的既有产品语义。

本模块的规则（保守、不改产品语义）：

- `completed=True`  → Run 状态 `completed`，**落库 error_code 为 None**；
  降级原因仍由 `AgentTurnResult.error_code` 返回给业务方，只进日志不进库。
- `completed=False` → `failed` / `timed_out`，error_code 必须有值。
- `cancelled` / `blocked` 由调用方显式写入，不经过本函数。

这样 `agent_runs.error_code` 的语义是"终态失败原因"，而不是"降级标记"。
"""

from __future__ import annotations

from features.agent.domain.entities import AgentRunStatus

# 协作式取消：循环检测到取消后返回该错误码，运行时不重复写终态。
CANCELLED_ERROR_CODE = "agent_cancelled"


def resolve_run_outcome(
    *,
    completed: bool,
    error_code: str | None,
) -> tuple[AgentRunStatus, str | None]:
    """返回 (run 状态, 落库 error_code)。

    保持既有产品语义：只有 `completed` 与 `failed` 两种自动结果。
    `timed_out` / `blocked` 状态已支持写入，但 A4 不为既有超时/门禁自动映射，
    避免改变 letters / proactive 依赖 `== FAILED` 的判断。
    """
    if completed:
        return AgentRunStatus.COMPLETED, None
    if error_code == CANCELLED_ERROR_CODE:
        return AgentRunStatus.CANCELLED, error_code
    return AgentRunStatus.FAILED, error_code or "unknown_failure"
