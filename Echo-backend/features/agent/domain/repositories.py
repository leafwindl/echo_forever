from typing import Protocol

from features.agent.domain.entities import AgentRunStatus


class AgentRunRepository(Protocol):
    def start(
        self,
        run_id: str,
        user_id: str,
        objective: str,
        trigger_type: str,
        max_steps: int,
        *,
        owner_ref: str | None = None,
        owner_kind: str | None = None,
        budget: dict | None = None,
    ) -> str:
        """幂等创建 Run（`run_id` 由调用方在 claim 前预生成）。"""
        ...

    def record_tool_call(
        self,
        run_id: str,
        tool_name: str,
        arguments: dict,
        output: dict,
        error_code: str | None = None,
        status: str | None = None,
        tool_call_id: str | None = None,
    ) -> None: ...

    def touch_heartbeat(self, run_id: str) -> None:
        """记录执行仍在进行。仅用于观测与告警，不作为 reclaim 依据。"""
        ...

    def finish(
        self,
        run_id: str,
        step_count: int,
        *,
        status: AgentRunStatus,
        error_code: str | None = None,
        cancel_reason: str | None = None,
    ) -> bool:
        """把 Run 收敛到终态；只有当前仍为 running 时才允许写入。

        只接受 completed / failed / timed_out / blocked；取消走 `cancel()`。
        值域非法时抛 ValueError（不静默写错）。
        """
        ...

    def cancel(self, run_id: str, reason: str, step_count: int = 0) -> bool:
        """把仍在 running 的 Run 标记为 cancelled，并记录步数与原因。"""
        ...

    def mark_reaped(self, run_id: str, error_code: str) -> bool:
        """恢复专用：只写终态与错误码，保留 step_count 与 heartbeat。"""
        ...

    def mark_owner_bound(self, run_id: str) -> bool:
        """已废弃：绑定在 claim 时原子写入，不再使用独立标记。"""
        ...

    def update_cancelled_progress(self, run_id: str, step_count: int) -> bool:
        """给已取消的 Run 补记最终执行步数（只增不减）。"""
        ...

    def get_status(self, run_id: str) -> str | None:
        """读取当前状态；不存在返回 None。"""
        ...

    def get_run_state(self, run_id: str) -> dict | None:
        """读取持久化状态（含 owner_bound_at / started_at，供恢复器判定）。"""
        ...

    def list_running(self, after_id: int = 0, limit: int = 200) -> list[dict]:
        """按 id 游标列出仍为 running 的 Run，供启动/周期收敛分页扫描。"""
        ...
