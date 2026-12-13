from __future__ import annotations

import json
import uuid

from db.postgres_connection import get_connection, transaction

from features.agent.domain.entities import AgentRunStatus

# 允许通过 finish() 写入的终态。取消有独立入口，避免误用。
_FINISH_STATUSES = frozenset(
    {
        AgentRunStatus.COMPLETED,
        AgentRunStatus.FAILED,
        AgentRunStatus.TIMED_OUT,
        AgentRunStatus.BLOCKED,
    }
)
_ERROR_REQUIRED_STATUSES = frozenset(
    {AgentRunStatus.FAILED, AgentRunStatus.TIMED_OUT, AgentRunStatus.BLOCKED}
)


def _validate_finish(status: AgentRunStatus, error_code: str | None) -> None:
    if status not in _FINISH_STATUSES:
        raise ValueError(f"finish() only accepts terminal statuses, got {status}")
    if status is AgentRunStatus.COMPLETED and error_code:
        raise ValueError("completed run must not carry error_code")
    if status in _ERROR_REQUIRED_STATUSES and not (error_code or "").strip():
        raise ValueError(f"{status} run requires a non-empty error_code")


class PostgresAgentRunRepository:
    """agent_runs 的持久化实现。

    只记录执行事实，不拥有租约：没有 lease_generation / lease_expires_at。
    heartbeat_at 仅用于观测与告警，不作为 reclaim 依据。
    """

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
        """幂等创建 Run。

        `run_id` 由 Worker 在 claim 前预生成并贯穿整条链路；同一 ID 重复创建
        只会在归属一致时视为成功，避免同一次领取产生第二个 Run。
        """
        if not run_id:
            raise ValueError("start() requires a pre-generated run_id")
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO agent_runs (
                    run_id, user_id, trigger_type, status, objective, max_steps,
                    started_at, heartbeat_at, owner_ref, owner_kind, budget_json
                ) VALUES (%s, %s, %s, 'running', %s, %s, NOW(), NOW(), %s, %s, %s::jsonb)
                ON CONFLICT (run_id) DO NOTHING
                """,
                (
                    run_id,
                    user_id,
                    trigger_type,
                    objective[:500],
                    max_steps,
                    owner_ref,
                    owner_kind,
                    json.dumps(budget or {}, ensure_ascii=False),
                ),
            )
            if cursor.rowcount == 1:
                return run_id
            cursor.execute(
                "SELECT owner_ref, owner_kind FROM agent_runs WHERE run_id = %s",
                (run_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise RuntimeError(f"agent run missing after conflict: {run_id}")
        if owner_ref and owner_kind and (
            str(row["owner_ref"] or "") != owner_ref
            or str(row["owner_kind"] or "") != owner_kind
        ):
            raise ValueError(f"agent run owner conflict: {run_id}")
        return run_id

    def record_tool_call(
        self,
        run_id: str,
        tool_name: str,
        arguments: dict,
        output: dict,
        error_code: str | None = None,
        status: str | None = None,
        tool_call_id: str | None = None,
    ) -> None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO agent_tool_calls (
                    tool_call_id, run_id, tool_name, status, input_summary,
                    output_summary, error_code, started_at, finished_at
                ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, NOW(), NOW())
                """,
                (
                    tool_call_id or f"tool_{uuid.uuid4().hex}",
                    run_id,
                    tool_name,
                    status or ("failed" if error_code else "completed"),
                    json.dumps(arguments, ensure_ascii=False),
                    json.dumps(output, ensure_ascii=False),
                    error_code,
                ),
            )

    def touch_heartbeat(self, run_id: str) -> None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_runs SET heartbeat_at = NOW()
                WHERE run_id = %s AND status = 'running'
                """,
                (run_id,),
            )

    def finish(
        self,
        run_id: str,
        step_count: int,
        *,
        status: AgentRunStatus,
        error_code: str | None = None,
        cancel_reason: str | None = None,
    ) -> bool:
        """CAS：只有仍为 running 的 Run 才能进入终态，避免 complete 与 fail 双写。"""
        _validate_finish(status, error_code)
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_runs
                SET status = %s,
                    step_count = %s,
                    error_code = %s,
                    cancel_reason = COALESCE(%s, cancel_reason),
                    heartbeat_at = NOW(),
                    finished_at = NOW()
                WHERE run_id = %s AND status = 'running'
                """,
                (
                    str(status),
                    max(step_count, 0),
                    error_code,
                    (cancel_reason[:200] if cancel_reason else None),
                    run_id,
                ),
            )
            return cursor.rowcount == 1

    def cancel(self, run_id: str, reason: str, step_count: int = 0) -> bool:
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("cancel() requires a non-empty reason")
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_runs
                SET status = 'cancelled',
                    cancel_reason = %s,
                    step_count = GREATEST(step_count, %s),
                    heartbeat_at = NOW(),
                    finished_at = NOW()
                WHERE run_id = %s AND status = 'running'
                """,
                (reason[:200], max(step_count, 0), run_id),
            )
            return cursor.rowcount == 1

    def mark_reaped(self, run_id: str, error_code: str) -> bool:
        """恢复专用：只写终态与错误码，保留 step_count 与最后观测心跳。"""
        error_code = (error_code or "").strip()
        if not error_code:
            raise ValueError("mark_reaped() requires a non-empty error_code")
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_runs
                SET status = 'failed', error_code = %s, finished_at = NOW()
                WHERE run_id = %s AND status = 'running'
                """,
                (error_code[:120], run_id),
            )
            return cursor.rowcount == 1

    def mark_owner_bound(self, run_id: str) -> bool:
        """已废弃：绑定改为 claim 时原子写入，不再使用独立标记。"""
        del run_id
        return False

    def update_cancelled_progress(self, run_id: str, step_count: int) -> bool:
        """给已取消的 Run 补记最终执行步数；只增不减。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_runs
                SET step_count = GREATEST(step_count, %s)
                WHERE run_id = %s AND status = 'cancelled'
                """,
                (max(step_count, 0), run_id),
            )
            return cursor.rowcount == 1

    def get_status(self, run_id: str) -> str | None:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM agent_runs WHERE run_id = %s",
                (run_id,),
            )
            row = cursor.fetchone()
        return str(row["status"]) if row else None

    def get_run_state(self, run_id: str) -> dict | None:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, error_code, cancel_reason, step_count,
                       owner_ref, owner_kind, started_at
                FROM agent_runs WHERE run_id = %s
                """,
                (run_id,),
            )
            row = cursor.fetchone()
        return dict(row) if row else None

    def list_running(self, after_id: int = 0, limit: int = 200) -> list[dict]:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, run_id, user_id, owner_kind, owner_ref, started_at, heartbeat_at
                FROM agent_runs
                WHERE status = 'running' AND id > %s
                ORDER BY id ASC
                LIMIT %s
                """,
                (max(after_id, 0), limit),
            )
            return [dict(row) for row in cursor.fetchall()]
