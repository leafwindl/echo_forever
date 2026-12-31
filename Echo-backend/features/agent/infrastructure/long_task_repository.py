import hashlib
import json
from uuid import uuid4

from psycopg.types.json import Jsonb

from db.postgres_connection import get_connection, transaction

from features.agent.domain.long_tasks import (
    LongTask,
    LongTaskConflict,
    TaskAction,
    TaskClaim,
    TaskEvidence,
    TaskMaterial,
    TaskStatus,
    TaskSubmission,
    control_transition,
)

_MAX_ACTIVE_TASKS_PER_USER = 8

_TASK_VIEW = """
    SELECT t.task_id, t.conversation_id, t.goal, t.status, t.result,
           t.notify_on_completion, t.created_at, t.updated_at,
           papers.materials, papers.completed, papers.total
    FROM agent_tasks AS t
    CROSS JOIN LATERAL (
        SELECT jsonb_agg(jsonb_build_object(
                   'material_id', s.logical_step_id, 'title', s.title, 'included', s.included
               ) ORDER BY s.step_no) AS materials,
               count(*) FILTER (WHERE s.included AND s.status = 'completed') AS completed,
               count(*) FILTER (WHERE s.included) AS total
        FROM agent_task_steps AS s
        WHERE s.task_id = t.task_id AND s.kind = 'paper'
    ) AS papers
"""


def _public_task(row: dict) -> LongTask:
    return LongTask(
        task_id=row["task_id"],
        conversation_id=row["conversation_id"],
        goal=row["goal"],
        status=TaskStatus(row["status"]),
        materials=tuple(TaskMaterial(**item) for item in row["materials"]),
        completed=row["completed"],
        total=row["total"],
        result=row["result"],
        notify_on_completion=row["notify_on_completion"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _get_task(cursor, user_id: str, task_id: str) -> LongTask | None:
    cursor.execute(_TASK_VIEW + " WHERE t.user_id = %s AND t.task_id = %s", (user_id, task_id))
    row = cursor.fetchone()
    return _public_task(row) if row is not None else None


def _close_run(cursor, row: dict, status: str, error_code: str | None = None) -> None:
    if row["active_run_id"] is None:
        return
    cursor.execute(
        """
        UPDATE agent_runs SET status = %s, error_code = %s,
               step_count = CASE WHEN %s = 'completed' THEN 1 ELSE 0 END,
               cancel_reason = CASE WHEN %s = 'cancelled' THEN %s ELSE NULL END,
               finished_at = NOW()
        WHERE run_id = %s AND owner_kind = 'task' AND owner_ref = %s AND status = 'running'
        """,
        (status, error_code, status, status, error_code, row["active_run_id"], row["task_id"]),
    )


def _stop_task(cursor, row: dict, status: TaskStatus, reason: str | None = None) -> None:
    cursor.execute(
        """
        UPDATE agent_tasks SET status = %s, active_run_id = NULL, lease_expires_at = NULL,
               error_code = %s, lease_generation = lease_generation + 1, updated_at = NOW()
        WHERE task_id = %s AND lease_generation = %s AND status = %s
        """,
        (status, reason, row["task_id"], row["lease_generation"], row["status"]),
    )
    _close_run(cursor, row, "cancelled", reason or "task_paused")


class PostgresLongTaskRepository:
    def create(self, submission: TaskSubmission) -> LongTask:
        task_id = uuid4().hex
        fingerprint = hashlib.sha256(
            json.dumps(
                [
                    submission.conversation_id,
                    submission.goal,
                    submission.materials,
                    submission.notify_on_completion,
                ],
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"agent-long-task-create:{submission.user_id}",),
            )
            if submission.request_id is not None:
                cursor.execute(
                    "SELECT task_id, request_fingerprint FROM agent_tasks "
                    "WHERE user_id = %s AND request_id = %s",
                    (submission.user_id, submission.request_id),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != fingerprint:
                        raise LongTaskConflict("Request ID belongs to a different task submission")
                    replay = _get_task(cursor, submission.user_id, existing["task_id"])
                    if replay is None:
                        raise RuntimeError("Task disappeared during replay")
                    return replay
            cursor.execute(
                "SELECT count(*) AS active_count FROM agent_tasks WHERE user_id = %s "
                "AND status IN ('queued', 'running', 'pausing', 'paused', 'blocked') "
                "AND expires_at > NOW()",
                (submission.user_id,),
            )
            if cursor.fetchone()["active_count"] >= _MAX_ACTIVE_TASKS_PER_USER:
                raise LongTaskConflict("有多项任务尚未完成。请先完成或取消其中一项。")
            cursor.execute(
                """
                INSERT INTO agent_tasks (
                    task_id, user_id, conversation_id, goal, request_id, request_fingerprint,
                    notify_on_completion, notification_key
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    task_id,
                    submission.user_id,
                    submission.conversation_id,
                    submission.goal,
                    submission.request_id,
                    fingerprint,
                    submission.notify_on_completion,
                    f"long-task:{task_id}:completion" if submission.notify_on_completion else None,
                ),
            )
            cursor.executemany(
                """
                INSERT INTO agent_task_steps
                    (logical_step_id, task_id, step_no, kind, title, source_text)
                VALUES (%s, %s, %s, 'paper', %s, %s)
                """,
                [
                    (uuid4().hex, task_id, index, title, source_text)
                    for index, (title, source_text) in enumerate(submission.materials)
                ],
            )
            cursor.execute(
                """
                INSERT INTO agent_task_steps (logical_step_id, task_id, step_no, kind)
                VALUES (%s, %s, %s, 'comparison')
                """,
                (uuid4().hex, task_id, len(submission.materials)),
            )
            created = _get_task(cursor, submission.user_id, task_id)
            if created is None:
                raise RuntimeError("Task disappeared during submission")
            return created

    def get(self, user_id: str, task_id: str) -> LongTask | None:
        with get_connection() as conn, conn.cursor() as cursor:
            return _get_task(cursor, user_id, task_id)

    def list(self, user_id: str, conversation_id: str | None) -> tuple[LongTask, ...]:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                _TASK_VIEW
                + """
                WHERE t.user_id = %s AND (%s::text IS NULL OR t.conversation_id = %s)
                ORDER BY t.updated_at DESC, t.task_id DESC LIMIT 100
                """,
                (user_id, conversation_id, conversation_id),
            )
            return tuple(_public_task(row) for row in cursor.fetchall())

    def control(
        self,
        user_id: str,
        task_id: str,
        action: TaskAction,
        material_id: str | None,
        request_id: str | None,
    ) -> LongTask | None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT *, lease_expires_at > NOW() AS has_live_step, expires_at <= NOW() AS expired
                FROM agent_tasks WHERE user_id = %s AND task_id = %s FOR UPDATE
                """,
                (user_id, task_id),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            command = [action.value, material_id]
            requests = row["control_requests"]
            if request_id is not None and request_id in requests:
                if requests[request_id] != command:
                    raise LongTaskConflict("Request ID belongs to a different task command")
                return _get_task(cursor, user_id, task_id)
            old_status = TaskStatus(row["status"])
            state = control_transition(
                TaskStatus.EXPIRED if row["expired"] else old_status,
                action,
                has_live_step=bool(row["has_live_step"]),
            )
            changed_scope = action is TaskAction.EXCLUDE and self._exclude(cursor, task_id, material_id)
            if state != old_status and state in (TaskStatus.PAUSED, TaskStatus.CANCELLED):
                _stop_task(cursor, row, state, "user_cancelled" if state == TaskStatus.CANCELLED else None)
                old_status = state
            retry_blocked = state is TaskStatus.QUEUED and old_status is TaskStatus.BLOCKED
            if retry_blocked:
                cursor.execute(
                    "UPDATE agent_task_steps SET failure_count = 0 "
                    "WHERE task_id = %s AND status = 'pending'",
                    (task_id,),
                )
            if request_id is not None:
                requests[request_id] = command
            cursor.execute(
                """
                UPDATE agent_tasks SET status = %s, control_requests = %s,
                       available_at = CASE WHEN %s = 'queued' THEN NOW() ELSE available_at END,
                       plan_version = plan_version + %s,
                       recovery_count = CASE WHEN %s THEN 0 ELSE recovery_count END,
                       error_code = CASE WHEN %s THEN NULL ELSE error_code END,
                       updated_at = NOW()
                WHERE task_id = %s AND user_id = %s AND status = %s
                """,
                (
                    state, Jsonb(requests), state, int(changed_scope), retry_blocked, retry_blocked,
                    task_id, user_id, old_status,
                ),
            )
            return _get_task(cursor, user_id, task_id)

    def _exclude(self, cursor, task_id: str, material_id: str | None) -> bool:
        cursor.execute(
            """
            SELECT logical_step_id, included FROM agent_task_steps
            WHERE task_id = %s AND kind = 'paper'
            """,
            (task_id,),
        )
        materials = {item["logical_step_id"]: item["included"] for item in cursor.fetchall()}
        if material_id not in materials:
            raise LongTaskConflict("Material is outside this task")
        if not materials[material_id]:
            return False
        if sum(materials.values()) <= 1:
            raise LongTaskConflict("A task needs at least one included material")
        cursor.execute(
            """
            UPDATE agent_task_steps SET included = FALSE
            WHERE task_id = %s AND logical_step_id = %s AND included
            """,
            (task_id, material_id),
        )
        return True

    def claim(self, lease_seconds: int) -> TaskClaim | None:
        with transaction() as conn, conn.cursor() as cursor:
            self._reconcile_expiry(cursor)
            cursor.execute(
                """
                SELECT * FROM agent_tasks
                WHERE ((status IN ('queued', 'running') AND expires_at > NOW())
                     OR (status = 'completed' AND notify_on_completion AND notified_at IS NULL))
                  AND available_at <= NOW()
                  AND (lease_expires_at IS NULL OR (
                      status = 'completed' AND lease_expires_at <= NOW()
                  ))
                ORDER BY available_at, created_at LIMIT 1 FOR UPDATE SKIP LOCKED
                """,
            )
            row = cursor.fetchone()
            if row is None:
                return None
            generation = row["lease_generation"] + 1
            notification = row["status"] == "completed"
            run_id = None if notification else f"task:{row['task_id']}:{generation}"
            cursor.execute(
                """
                UPDATE agent_tasks SET status = %s, lease_generation = %s,
                       lease_expires_at = NOW() + make_interval(secs => %s), active_run_id = %s,
                       updated_at = CASE WHEN status = 'queued' THEN NOW() ELSE updated_at END
                WHERE task_id = %s AND lease_generation = %s AND status = %s
                """,
                (
                    "completed" if notification else "running", generation, lease_seconds, run_id,
                    row["task_id"], row["lease_generation"], row["status"],
                ),
            )
            base = (row["task_id"], row["user_id"], row["conversation_id"], generation, row["goal"])
            if notification:
                return TaskClaim(*base, notification_key=row["notification_key"])
            step, evidence = self._next_step(cursor, row["task_id"])
            cursor.execute(
                """
                INSERT INTO agent_runs (
                    run_id, user_id, trigger_type, trigger_id, status, objective, max_steps,
                    started_at, heartbeat_at, owner_ref, owner_kind
                ) VALUES (%s, %s, 'user_task', %s, 'running', %s, 1, NOW(), NOW(), %s, 'task')
                """,
                (run_id, row["user_id"], step["logical_step_id"], step["kind"], row["task_id"]),
            )
            return TaskClaim(
                *base, logical_step_id=step["logical_step_id"], source_text=step["source_text"],
                evidence=evidence,
            )

    def _next_step(self, cursor, task_id: str) -> tuple[dict, tuple[TaskEvidence, ...]]:
        cursor.execute(
            """
            SELECT logical_step_id, kind, source_text FROM agent_task_steps
            WHERE task_id = %s AND status = 'pending' AND included ORDER BY step_no LIMIT 1
            """,
            (task_id,),
        )
        step = cursor.fetchone()
        if step is None:
            raise RuntimeError("Runnable task is missing a pending step")
        if step["kind"] == "paper":
            return step, ()
        cursor.execute(
            """
            SELECT logical_step_id, title, observation->>'safe_for_model' AS quote
            FROM agent_task_steps WHERE task_id = %s AND kind = 'paper'
              AND included AND status = 'completed' ORDER BY step_no
            """,
            (task_id,),
        )
        return step, tuple(
            TaskEvidence(row["logical_step_id"], row["title"], row["quote"])
            for row in cursor.fetchall()
        )

    def _reconcile_expiry(self, cursor) -> None:
        cursor.execute(
            """
            SELECT *, expires_at <= NOW() AS expired FROM agent_tasks
            WHERE (status IN ('queued', 'running', 'pausing', 'paused', 'blocked')
                    AND expires_at <= NOW())
               OR (status = 'running' AND lease_expires_at <= NOW())
               OR (status = 'pausing' AND (lease_expires_at IS NULL OR lease_expires_at <= NOW()))
            ORDER BY LEAST(expires_at, lease_expires_at) LIMIT 20 FOR UPDATE SKIP LOCKED
            """,
        )
        for row in cursor.fetchall():
            if row["expired"]:
                _stop_task(cursor, row, TaskStatus.EXPIRED, "task_expired")
            elif row["status"] == "pausing":
                _stop_task(cursor, row, TaskStatus.PAUSED)
            else:
                cursor.execute(
                    """
                    UPDATE agent_tasks SET recovery_count = recovery_count + 1,
                           status = CASE WHEN recovery_count + 1 >= max_recoveries
                                         THEN 'blocked' ELSE 'queued' END,
                           error_code = CASE WHEN recovery_count + 1 >= max_recoveries
                                             THEN 'recovery_exhausted' ELSE NULL END,
                           active_run_id = NULL, lease_expires_at = NULL, updated_at = NOW(),
                           available_at = NOW()
                    WHERE task_id = %s AND status = 'running' AND lease_generation = %s
                    """,
                    (row["task_id"], row["lease_generation"]),
                )
                _close_run(cursor, row, "failed", "task_lease_expired")

    def _owned_step(self, cursor, claim: TaskClaim) -> dict | None:
        cursor.execute(
            """
            SELECT * FROM agent_tasks WHERE task_id = %s AND lease_generation = %s
              AND status IN ('running', 'pausing') AND lease_expires_at > NOW()
              AND expires_at > NOW() AND active_run_id IS NOT NULL FOR UPDATE
            """,
            (claim.task_id, claim.generation),
        )
        row = cursor.fetchone()
        if row is not None and row["status"] == "pausing":
            _stop_task(cursor, row, TaskStatus.PAUSED)
            return None
        return row

    def complete_step(self, claim: TaskClaim, *, quote: str | None, result: str | None) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            row = self._owned_step(cursor, claim)
            if row is None:
                return False
            observation = {
                "status": "completed",
                "safe_for_model": quote,
                "data_keys": ["quote"] if quote else [],
                "error_code": None,
            }
            cursor.execute(
                """
                UPDATE agent_task_steps SET status = 'completed', observation = %s
                WHERE task_id = %s AND logical_step_id = %s AND status = 'pending' AND included
                """,
                (Jsonb(observation), claim.task_id, claim.logical_step_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Owned task step changed before completion")
            self._release_step(cursor, claim, status="completed" if result is not None else "running",
                               result=result)
            _close_run(cursor, row, "completed")
            return True

    def fail_step(self, claim: TaskClaim, error_code: str) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            row = self._owned_step(cursor, claim)
            if row is None:
                return False
            observation = {
                "status": "failed", "safe_for_model": None, "data_keys": [],
                "error_code": error_code,
            }
            cursor.execute(
                """
                UPDATE agent_task_steps SET failure_count = failure_count + 1, observation = %s
                WHERE task_id = %s AND logical_step_id = %s AND status = 'pending' AND included
                RETURNING failure_count
                """,
                (Jsonb(observation), claim.task_id, claim.logical_step_id),
            )
            step = cursor.fetchone()
            if step is None:
                raise RuntimeError("Owned task step changed before failure handling")
            blocked = step["failure_count"] >= row["max_attempts"]
            self._release_step(cursor, claim, status="blocked" if blocked else "running",
                               delay_seconds=2 ** step["failure_count"], error_code=error_code)
            _close_run(cursor, row, "failed", error_code)
            return True

    def _release_step(
        self, cursor, claim: TaskClaim, *, status: str, result: str | None = None,
        delay_seconds: int = 0, error_code: str | None = None,
    ) -> None:
        cursor.execute(
            """
            UPDATE agent_tasks SET status = %s, result = %s, error_code = %s,
                   active_run_id = NULL, lease_expires_at = NULL, updated_at = NOW(),
                   attempt_count = attempt_count + 1,
                   available_at = NOW() + make_interval(secs => %s)
            WHERE task_id = %s AND status = 'running' AND lease_generation = %s
            """,
            (status, result, error_code, delay_seconds, claim.task_id, claim.generation),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Task lease changed before step release")

    def finish_notification(self, claim: TaskClaim, *, delivered: bool) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_tasks SET notified_at = CASE WHEN %s THEN NOW() ELSE NULL END,
                       notification_attempts = notification_attempts + 1, lease_expires_at = NULL,
                       available_at = NOW()
                                      + make_interval(secs => 2 ^ LEAST(8, notification_attempts))
                WHERE task_id = %s AND status = 'completed' AND lease_generation = %s
                  AND lease_expires_at > NOW() AND notify_on_completion AND notified_at IS NULL
                  AND notification_key = %s
                """,
                (delivered, claim.task_id, claim.generation, claim.notification_key),
            )
            return cursor.rowcount == 1

    def owner_state(self, task_id: str) -> tuple[str, bool, str | None] | None:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_expires_at <= NOW() AS expired, active_run_id
                FROM agent_tasks WHERE task_id = %s
                """,
                (task_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        # The model call is still owned while a pause is awaiting the checkpoint.
        return (
            "running" if row["status"] == "pausing" else row["status"],
            bool(row["expired"]),
            row["active_run_id"],
        )
