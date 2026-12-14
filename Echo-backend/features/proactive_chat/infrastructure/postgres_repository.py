from __future__ import annotations

import json
import logging
import random
import uuid
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from db.postgres_connection import get_connection, transaction

from features.agent.domain.delivery import build_delivery_items
from features.agent.domain.entities import ContentPart
from features.auth.public import ensure_user_identity
from features.chat.infrastructure import postgres_repositories
from features.proactive_chat.domain.entities import (
    ChatSchedule,
    ProactiveChatJob,
    ProactiveChatPreferences,
    ProactiveGoal,
    ScheduleOwnerLostError,
)

logger = logging.getLogger(__name__)

_SLOT_SECONDS = 30 * 60
_MAX_ACCUMULATED_SECONDS = 7 * 24 * 60 * 60
_SLOT_PROBABILITIES = {
    1: 0.10,
    2: 0.15,
    3: 0.20,
    4: 0.30,
    5: 0.40,
    6: 0.50,
}


def _slot_probability(slot: int, consecutive_unanswered: int) -> float:
    if slot <= 0 or consecutive_unanswered >= 2:
        return 0.0
    if slot <= 6:
        probability = _SLOT_PROBABILITIES[slot]
    else:
        probability = min(0.90, 0.50 + 0.05 * (slot - 6))
    if consecutive_unanswered == 1:
        probability /= 4
    return probability


def _timezone(value: str) -> str:
    clean = value.strip() or "Asia/Shanghai"
    try:
        ZoneInfo(clean)
    except Exception as exc:
        raise ValueError("timezone must be a valid IANA timezone") from exc
    return clean


def _normalize_delivery_text(value: str) -> str:
    return " ".join(value.split()).strip()


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("local_datetime must include a timezone offset")
    return value.astimezone(UTC)


def _preference(row) -> ProactiveChatPreferences:
    return ProactiveChatPreferences(
        user_id=str(row["user_id"]),
        enabled=bool(row["enabled"]),
        allow_echo_scheduling=bool(row["allow_echo_scheduling"]),
        allow_spontaneous_chat=bool(row["allow_spontaneous_chat"]),
        timezone=str(row["timezone"]),
        quiet_start=row["quiet_start"],
        quiet_end=row["quiet_end"],
        explicit_reminder_quiet_policy=str(row["explicit_reminder_quiet_policy"]),
        notification_preview=bool(row["notification_preview"]),
        cycle_started_at=row["cycle_started_at"],
        allowed_contact_seconds=int(row["allowed_contact_seconds"]),
        last_accounted_at=row["last_accounted_at"],
        last_evaluated_slot=int(row["last_evaluated_slot"]),
        last_slot_result=str(row["last_slot_result"]) if row["last_slot_result"] else None,
        paused_until=row["paused_until"],
        pause_indefinite=bool(row["pause_indefinite"]),
        last_proactive_at=row["last_proactive_at"],
        consecutive_unanswered=int(row["consecutive_unanswered"]),
        proactivity_level=str(row["proactivity_level"] or "standard"),
    )


def _schedule(row) -> ChatSchedule:
    rule = row["recurrence_rule"] or {}
    if isinstance(rule, str):
        rule = json.loads(rule)
    return ChatSchedule(
        schedule_id=str(row["schedule_id"]),
        user_id=str(row["user_id"]),
        conversation_id=str(row["conversation_id"]) if row["conversation_id"] else None,
        created_by=str(row["created_by"]),
        schedule_type=str(row["schedule_type"]),
        intent=str(row["intent"]),
        user_visible_label=str(row["user_visible_label"] or ""),
        timezone=str(row["timezone"]),
        next_run_at=row["next_run_at"],
        recurrence_rule=dict(rule),
        status=str(row["status"]),
        run_count=int(row["run_count"]),
        max_runs=int(row["max_runs"]) if row["max_runs"] is not None else None,
        last_run_at=row["last_run_at"],
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def _goal(row) -> ProactiveGoal:
    return ProactiveGoal(
        goal_id=str(row["goal_id"]),
        user_id=str(row["user_id"]),
        trigger_type=str(row["trigger_type"]),
        intent=str(row["intent"] or ""),
        status=str(row["status"]),
        trigger_ref=str(row["trigger_ref"] or ""),
        action_intent=str(row["action_intent"] or ""),
        plan=str(row.get("plan") or ""),
        result_status=str(row["result_status"] or ""),
        result_summary=str(row["result_summary"] or ""),
        created_at=row.get("created_at"),
        reported_at=row.get("reported_at"),
    )


class PostgresProactiveChatRepository:
    def job_run_owner_state(
        self, job_id: str, run_id: str, lease_generation: int
    ) -> str | None:
        """本次领取是否仍归属该 Run；None 表示仍有效。"""
        return job_run_owner_state(job_id, run_id, lease_generation)

    def get_preferences(self, user_id: str) -> ProactiveChatPreferences:
        with transaction() as conn:
            ensure_user_identity(user_id=user_id, conn=conn)
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO proactive_chat_preferences (user_id)
                    VALUES (%s)
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    (user_id,),
                )
                cursor.execute(
                    "SELECT * FROM proactive_chat_preferences WHERE user_id = %s",
                    (user_id,),
                )
                row = cursor.fetchone()
        return _preference(row)

    def save_preferences(
        self,
        user_id: str,
        *,
        enabled: bool,
        allow_echo_scheduling: bool,
        allow_spontaneous_chat: bool,
        timezone: str,
        quiet_start: time,
        quiet_end: time,
        explicit_reminder_quiet_policy: str,
        notification_preview: bool,
    ) -> ProactiveChatPreferences:
        policy = explicit_reminder_quiet_policy.strip().lower()
        if policy not in {"honor", "defer"}:
            raise ValueError("explicit_reminder_quiet_policy must be honor or defer")
        timezone = _timezone(timezone)
        with transaction() as conn:
            ensure_user_identity(user_id=user_id, conn=conn)
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO proactive_chat_preferences (
                        user_id, enabled, allow_echo_scheduling,
                        allow_spontaneous_chat, timezone,
                        quiet_start, quiet_end, explicit_reminder_quiet_policy,
                        notification_preview
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET
                        enabled = EXCLUDED.enabled,
                        allow_echo_scheduling = EXCLUDED.allow_echo_scheduling,
                        allow_spontaneous_chat = EXCLUDED.allow_spontaneous_chat,
                        timezone = EXCLUDED.timezone,
                        quiet_start = EXCLUDED.quiet_start,
                        quiet_end = EXCLUDED.quiet_end,
                        explicit_reminder_quiet_policy = EXCLUDED.explicit_reminder_quiet_policy,
                        notification_preview = EXCLUDED.notification_preview,
                        updated_at = NOW()
                    RETURNING *
                    """,
                    (
                        user_id,
                        enabled,
                        allow_echo_scheduling,
                        allow_spontaneous_chat,
                        timezone,
                        quiet_start,
                        quiet_end,
                        policy,
                        notification_preview,
                    ),
                )
                row = cursor.fetchone()
        return _preference(row)

    def pause_spontaneous(
        self,
        user_id: str,
        *,
        until: datetime | None,
        indefinite: bool,
    ) -> ProactiveChatPreferences:
        if not indefinite and until is None:
            raise ValueError("paused_until is required unless pause_indefinite")
        self.get_preferences(user_id)
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE proactive_chat_preferences
                SET paused_until = %s, pause_indefinite = %s,
                    last_accounted_at = %s, updated_at = NOW()
                WHERE user_id = %s
                RETURNING *
                """,
                (until, indefinite, datetime.now(UTC), user_id),
            )
            row = cursor.fetchone()
        if row is None:
            preference = self.get_preferences(user_id)
            return preference
        return _preference(row)

    def resume_spontaneous(self, user_id: str) -> ProactiveChatPreferences:
        self.get_preferences(user_id)
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE proactive_chat_preferences
                SET paused_until = NULL, pause_indefinite = FALSE,
                    cycle_started_at = %s, allowed_contact_seconds = 0,
                    last_accounted_at = %s, last_evaluated_slot = 0,
                    last_slot_result = NULL, updated_at = NOW()
                WHERE user_id = %s
                RETURNING *
                """,
                (datetime.now(UTC), datetime.now(UTC), user_id),
            )
            row = cursor.fetchone()
        if row is None:
            preference = self.get_preferences(user_id)
            return preference
        return _preference(row)

    def reset_user_state(self, user_id: str) -> None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM chat_schedules WHERE user_id = %s",
                (user_id,),
            )
            cursor.execute(
                "DELETE FROM proactive_chat_jobs WHERE user_id = %s",
                (user_id,),
            )
            cursor.execute(
                "DELETE FROM proactive_chat_preferences WHERE user_id = %s",
                (user_id,),
            )

    def list_schedules(self, user_id: str) -> tuple[ChatSchedule, ...]:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM chat_schedules schedule
                WHERE schedule.user_id = %s
                  AND (
                    schedule.status IN ('cancelled', 'completed')
                    OR (
                      schedule.schedule_type = 'once'
                      AND schedule.next_run_at < NOW() - CASE
                        WHEN schedule.created_by = 'user_request'
                          THEN INTERVAL '30 minutes'
                        ELSE INTERVAL '60 minutes'
                      END
                      AND NOT EXISTS (
                        SELECT 1
                        FROM proactive_chat_jobs job
                        WHERE job.schedule_id = schedule.schedule_id
                          AND job.status IN ('pending', 'retry_wait', 'running')
                      )
                    )
                  )
                """,
                (user_id,),
            )
            cursor.execute(
                """
                SELECT * FROM chat_schedules
                WHERE user_id = %s AND status IN ('active', 'paused')
                ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END,
                         next_run_at ASC, id ASC
                """,
                (user_id,),
            )
            rows = cursor.fetchall()
        return tuple(_schedule(row) for row in rows)

    def get_schedule(self, user_id: str, schedule_id: str) -> ChatSchedule | None:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM chat_schedules WHERE user_id = %s AND schedule_id = %s",
                (user_id, schedule_id),
            )
            row = cursor.fetchone()
        return _schedule(row) if row else None

    def create_schedule(
        self,
        *,
        user_id: str,
        conversation_id: str | None,
        created_by: str,
        schedule_type: str,
        intent: str,
        user_visible_label: str,
        local_datetime: datetime,
        timezone: str,
        recurrence_rule: dict[str, object] | None = None,
        claim_turn_id: str | None = None,
        claim_run_id: str | None = None,
        claim_lease_generation: int | None = None,
    ) -> ChatSchedule:
        clean_intent = intent.strip()
        if not clean_intent:
            raise ValueError("intent is required")
        kind = schedule_type.strip().lower()
        if kind not in {"once", "daily", "weekly"}:
            raise ValueError("schedule_type must be once, daily, or weekly")
        if created_by not in {"user_request", "echo_agent", "system_policy"}:
            raise ValueError("invalid schedule creator")
        zone = _timezone(timezone)
        next_run_at = _as_utc(local_datetime)
        if next_run_at <= datetime.now(UTC):
            raise ValueError("schedule time must be in the future")
        schedule_id = f"schedule_{uuid.uuid4().hex}"
        max_runs = 1 if kind == "once" else None
        with transaction() as conn:
            ensure_user_identity(user_id=user_id, conn=conn)
            with conn.cursor() as cursor:
                if claim_turn_id is not None:
                    self._require_turn_claim(
                        cursor,
                        turn_id=claim_turn_id,
                        run_id=claim_run_id,
                        lease_generation=claim_lease_generation,
                    )
                cursor.execute(
                    """
                    INSERT INTO chat_schedules (
                        schedule_id, user_id, conversation_id, created_by, schedule_type,
                        intent, user_visible_label, timezone, next_run_at, recurrence_rule,
                        max_runs
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    RETURNING *
                    """,
                    (
                        schedule_id,
                        user_id,
                        conversation_id,
                        created_by,
                        kind,
                        clean_intent,
                        user_visible_label.strip(),
                        zone,
                        next_run_at,
                        json.dumps(recurrence_rule or {}, ensure_ascii=False),
                        max_runs,
                    ),
                )
                row = cursor.fetchone()
                self._insert_job(cursor, schedule_id, user_id, conversation_id, next_run_at)
        return _schedule(row)

    @staticmethod
    def _require_turn_claim(
        cursor,
        *,
        turn_id: str,
        run_id: str | None,
        lease_generation: int | None,
    ) -> None:
        """与 clear_context 在同一 Turn 行上串行，校验本次领取仍有效后才允许写入。"""
        if lease_generation is None or not run_id:
            raise ScheduleOwnerLostError("owner_missing")
        cursor.execute(
            """
            SELECT status, lease_generation, agent_run_id
            FROM chat_turn_jobs
            WHERE turn_id = %s
            FOR UPDATE
            """,
            (turn_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise ScheduleOwnerLostError("owner_missing")
        if str(row["status"]) != "running":
            raise ScheduleOwnerLostError("owner_not_running")
        if int(row["lease_generation"]) != int(lease_generation):
            raise ScheduleOwnerLostError("owner_reassigned")
        if str(row["agent_run_id"] or "") != run_id:
            raise ScheduleOwnerLostError("owner_reassigned")
        # 取得行锁后再用单独语句按数据库当前时间复核租约：与 FOR UPDATE 写在同一条
        # SELECT 里的表达式可能按等锁前的快照求值，另一事务只锁行不改行时，
        # 等锁跨过到期点仍会返回旧的 true。独立语句（READ COMMITTED）拿新快照，
        # 且此时本事务已持有该行锁，判定结果不会被并发修改。
        cursor.execute(
            """
            SELECT (lease_expires_at IS NOT NULL AND lease_expires_at > clock_timestamp())
                       AS lease_valid
            FROM chat_turn_jobs
            WHERE turn_id = %s
            """,
            (turn_id,),
        )
        lease_row = cursor.fetchone()
        if lease_row is None or not bool(lease_row["lease_valid"]):
            raise ScheduleOwnerLostError("owner_lease_expired")

    def update_schedule(
        self,
        user_id: str,
        schedule_id: str,
        *,
        status: str | None = None,
        user_visible_label: str | None = None,
        local_datetime: datetime | None = None,
        timezone: str | None = None,
    ) -> ChatSchedule | None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM chat_schedules WHERE user_id = %s AND schedule_id = %s FOR UPDATE",
                (user_id, schedule_id),
            )
            current = cursor.fetchone()
            if current is None:
                return None
            next_status = status.strip().lower() if status is not None else str(current["status"])
            if next_status not in {"active", "paused", "cancelled"}:
                raise ValueError("status must be active, paused, or cancelled")
            next_timezone = (
                _timezone(timezone) if timezone is not None else str(current["timezone"])
            )
            next_run_at = (
                _as_utc(local_datetime) if local_datetime is not None else current["next_run_at"]
            )
            if local_datetime is not None and next_run_at <= datetime.now(UTC):
                raise ValueError("schedule time must be in the future")
            label = (
                user_visible_label.strip()
                if user_visible_label is not None
                else str(current["user_visible_label"] or "")
            )
            cursor.execute(
                """
                    UPDATE chat_schedules
                    SET status = %s, user_visible_label = %s, timezone = %s,
                        next_run_at = %s, updated_at = NOW()
                    WHERE schedule_id = %s
                    RETURNING *
                    """,
                (next_status, label, next_timezone, next_run_at, schedule_id),
            )
            row = cursor.fetchone()
            if next_status != "active":
                cursor.execute(
                    """
                        UPDATE proactive_chat_jobs
                        SET status = 'suppressed', updated_at = NOW()
                        WHERE schedule_id = %s AND status IN ('pending', 'retry_wait')
                        """,
                    (schedule_id,),
                )
            elif local_datetime is not None or str(current["status"]) != "active":
                if local_datetime is not None:
                    cursor.execute(
                        """
                            UPDATE proactive_chat_jobs
                            SET status = 'suppressed', updated_at = NOW()
                            WHERE schedule_id = %s AND status IN ('pending', 'retry_wait')
                            """,
                        (schedule_id,),
                    )
                self._insert_job(
                    cursor,
                    schedule_id,
                    user_id,
                    str(current["conversation_id"]) if current["conversation_id"] else None,
                    next_run_at,
                )
        return _schedule(row)

    def delete_schedule(self, user_id: str, schedule_id: str) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT schedule_id FROM chat_schedules
                WHERE user_id = %s AND schedule_id = %s
                FOR UPDATE
                """,
                (user_id, schedule_id),
            )
            if cursor.fetchone() is None:
                return False
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'suppressed', error_code = 'schedule_deleted',
                    lease_expires_at = NULL, updated_at = NOW()
                WHERE schedule_id = %s
                  AND status IN ('pending', 'retry_wait', 'running')
                """,
                (schedule_id,),
            )
            cursor.execute(
                "DELETE FROM chat_schedules WHERE user_id = %s AND schedule_id = %s",
                (user_id, schedule_id),
            )
        return True

    def claim_due_job(self, lease_seconds: int, run_id: str) -> ProactiveChatJob | None:
        """原子领取：同一条 UPDATE 写入租约代次与 Run 归属。

        A1：claim 只递增 ``lease_generation``；崩溃恢复由 ``recovery_count``
        单独预算，业务失败才消耗 ``attempt_count``。
        """
        with transaction() as conn, conn.cursor() as cursor:
            # 1) 已耗尽但仍在可领取态的僵尸行收敛。
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'failed',
                    error_code = CASE
                        WHEN recovery_count >= max_recoveries THEN 'recovery_exhausted'
                        ELSE 'attempt_exhausted'
                    END,
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE status IN ('pending', 'retry_wait')
                  AND (attempt_count >= max_attempts OR recovery_count >= max_recoveries)
                """
            )
            # 2) 租约过期回收：崩溃不消耗业务尝试次数，也不改 scheduled_for
            #    （同一 schedule 的多个到期任务会撞唯一约束）。
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = CASE
                        WHEN recovery_count + 1 >= max_recoveries
                          OR attempt_count >= max_attempts THEN 'failed'
                        ELSE 'retry_wait'
                    END,
                    error_code = CASE
                        WHEN recovery_count + 1 >= max_recoveries THEN 'recovery_exhausted'
                        WHEN attempt_count >= max_attempts THEN 'attempt_exhausted'
                        ELSE 'worker_lease_expired'
                    END,
                    recovery_count = recovery_count + 1,
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE status = 'running'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at < clock_timestamp()
                """
            )
            # 3) 选行：预算条件保证耗尽行不再被领取。
            cursor.execute(
                """
                SELECT * FROM proactive_chat_jobs
                WHERE status IN ('pending', 'retry_wait')
                  AND scheduled_for <= clock_timestamp()
                  AND (lease_expires_at IS NULL OR lease_expires_at < clock_timestamp())
                  AND attempt_count < max_attempts
                  AND recovery_count < max_recoveries
                ORDER BY scheduled_for ASC, id ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """
            )
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'running',
                    lease_generation = lease_generation + 1,
                    lease_expires_at = clock_timestamp() + (%s * INTERVAL '1 second'),
                    agent_run_id = %s,
                    updated_at = clock_timestamp()
                WHERE job_id = %s
                RETURNING *
                """,
                (lease_seconds, run_id, row["job_id"]),
            )
            claimed = cursor.fetchone()
        return ProactiveChatJob(
            job_id=str(claimed["job_id"]),
            schedule_id=str(claimed["schedule_id"]) if claimed["schedule_id"] else None,
            user_id=str(claimed["user_id"]),
            conversation_id=str(claimed["conversation_id"]) if claimed["conversation_id"] else None,
            scheduled_for=claimed["scheduled_for"],
            status=str(claimed["status"]),
            attempt_count=int(claimed["attempt_count"]),
            max_attempts=int(claimed["max_attempts"]),
            goal_id=str(claimed["goal_id"]) if claimed.get("goal_id") else None,
            lease_generation=int(claimed["lease_generation"]),
        )

    def create_goal(
        self,
        *,
        user_id: str,
        trigger_type: str,
        intent: str,
        trigger_ref: str = "",
        action_intent: str = "",
        plan: str = "",
        scheduled_for: datetime | None = None,
    ) -> ProactiveGoal | None:
        """写入一次主动意图，并立刻创建一个只属于它的投递 job。

        同一用户在 48 小时内已有相同意图时返回 None，避免重复打扰。
        """
        goal_id = f"goal_{uuid.uuid4().hex}"
        now = datetime.now(UTC)
        conversation_id = postgres_repositories.get_or_create_active_conversation(user_id)
        with transaction() as conn, conn.cursor() as cursor:
            ensure_user_identity(user_id=user_id, conn=conn)
            cursor.execute(
                """
                SELECT 1 FROM proactive_goals
                WHERE user_id = %s
                  AND created_at > NOW() - INTERVAL '48 hours'
                  AND (
                        (trigger_ref <> '' AND trigger_type = %s AND trigger_ref = %s)
                     OR (trigger_ref = '' AND intent = %s)
                  )
                LIMIT 1
                """,
                (user_id, trigger_type, trigger_ref[:200], intent[:500]),
            )
            if cursor.fetchone() is not None:
                return None
            cursor.execute(
                """
                INSERT INTO proactive_goals (
                    goal_id, user_id, trigger_type, trigger_ref, intent,
                    action_intent, plan
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (
                    goal_id,
                    user_id,
                    trigger_type,
                    trigger_ref[:200],
                    intent[:500],
                    action_intent[:2000],
                    plan[:2000],
                ),
            )
            row = cursor.fetchone()
            self._insert_job(
                cursor,
                None,
                user_id,
                conversation_id,
                scheduled_for or now,
                goal_id=goal_id,
            )
        return _goal(row)

    def recent_reported_goals(self, user_id: str, limit: int = 3) -> list[dict]:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT intent, result_status, result_summary, reported_at
                FROM proactive_goals
                WHERE user_id = %s AND reported_at IS NOT NULL
                ORDER BY reported_at DESC
                LIMIT %s
                """,
                (user_id, limit),
            )
            return [dict(row) for row in cursor.fetchall()]

    def pending_goals(self, user_id: str, limit: int = 3) -> list[dict]:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT intent, action_intent, plan, created_at
                FROM proactive_goals
                WHERE user_id = %s AND status = 'pending'
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (user_id, limit),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_goal(self, goal_id: str) -> ProactiveGoal | None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM proactive_goals WHERE goal_id = %s",
                (goal_id,),
            )
            row = cursor.fetchone()
        return _goal(row) if row is not None else None

    def count_goals_reported_today(self, user_id: str) -> int:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT count(*) AS goal_count FROM proactive_goals
                WHERE user_id = %s AND status = 'reported'
                  AND created_at >= CURRENT_DATE
                """,
                (user_id,),
            )
            row = cursor.fetchone()
        return int(row["goal_count"]) if row is not None else 0

    def _lock_goal_job_claim(
        self, cursor, job_id: str, lease_generation: int
    ) -> dict[str, object] | None:
        """锁定 Goal job 的当前领取。

        只认 ``running``、代次匹配、且租约由 PostgreSQL 时钟判定有效的行：
        已过期、已回收为 retry_wait、已被新代次领取的旧 Worker 一律拿不到锁。
        """
        cursor.execute(
            """
            SELECT status, lease_generation, lease_expires_at,
                   attempt_count, max_attempts,
                   (lease_expires_at IS NOT NULL
                    AND lease_expires_at > clock_timestamp()) AS lease_valid
            FROM proactive_chat_jobs
            WHERE job_id = %s
            FOR UPDATE
            """,
            (job_id,),
        )
        current = cursor.fetchone()
        if current is None:
            return None
        if str(current["status"]) != "running":
            return None
        if int(current["lease_generation"]) != max(int(lease_generation), 0):
            return None
        if not bool(current["lease_valid"]):
            return None
        return dict(current)

    def _lock_pending_goal(self, cursor, goal_id: str) -> bool:
        cursor.execute(
            "SELECT status FROM proactive_goals WHERE goal_id = %s FOR UPDATE",
            (goal_id,),
        )
        row = cursor.fetchone()
        return row is not None and str(row["status"]) == "pending"

    def complete_goal_job(
        self,
        job: ProactiveChatJob,
        *,
        goal_id: str,
        result_status: str,
        result_summary: str = "",
    ) -> bool:
        """动作 Goal 的终态提交：同一事务内完成 Job succeeded 与 Goal reported。

        提交成功后调用方才允许接触外部交付渠道；旧 Worker 在这里被拒绝。
        """
        if job.goal_id is None or str(job.goal_id) != str(goal_id):
            return False
        with transaction() as conn, conn.cursor() as cursor:
            if self._lock_goal_job_claim(cursor, job.job_id, job.lease_generation) is None:
                return False
            if not self._lock_pending_goal(cursor, goal_id):
                return False
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'succeeded', attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE, lease_expires_at = NULL,
                    error_code = NULL, updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (job.job_id, max(int(job.lease_generation), 0)),
            )
            if cursor.rowcount != 1:
                return False
            cursor.execute(
                """
                UPDATE proactive_goals
                SET status = 'reported', reported_at = clock_timestamp(),
                    result_status = %s, result_summary = %s
                WHERE goal_id = %s AND status = 'pending'
                """,
                (result_status, result_summary[:2000], goal_id),
            )
            return cursor.rowcount == 1

    def fail_goal_job(
        self,
        job: ProactiveChatJob,
        *,
        goal_id: str,
        error_code: str,
        result_summary: str = "",
    ) -> bool:
        """业务失败的受保护收尾：Job 按预算重试或终止。

        Job 还有业务预算时进入 retry_wait，Goal 保持 pending，下一次领取继续执行；
        预算耗尽时 Job 与 Goal 一起进入终态 failed。
        """
        if job.goal_id is None or str(job.goal_id) != str(goal_id):
            return False
        with transaction() as conn, conn.cursor() as cursor:
            current = self._lock_goal_job_claim(
                cursor, job.job_id, job.lease_generation
            )
            if current is None:
                return False
            if not self._lock_pending_goal(cursor, goal_id):
                return False
            new_attempt = int(current["attempt_count"]) + 1
            ended = new_attempt >= int(current["max_attempts"])
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET attempt_count = %s, status = %s, error_code = %s,
                    attempt_count_known = TRUE, lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (
                    new_attempt,
                    "failed" if ended else "retry_wait",
                    error_code[:120],
                    job.job_id,
                    max(int(job.lease_generation), 0),
                ),
            )
            if cursor.rowcount != 1:
                return False
            if not ended:
                return True
            cursor.execute(
                """
                UPDATE proactive_goals
                SET status = 'failed', result_status = 'failed', result_summary = %s
                WHERE goal_id = %s AND status = 'pending'
                """,
                (result_summary[:2000], goal_id),
            )
            return cursor.rowcount == 1

    def suppress_goal_job(
        self,
        job: ProactiveChatJob,
        *,
        goal_id: str,
        reason: str,
        result_summary: str = "",
    ) -> bool:
        """业务放弃的受保护收尾：Job suppressed 与 Goal failed 原子提交。"""
        if job.goal_id is None or str(job.goal_id) != str(goal_id):
            return False
        with transaction() as conn, conn.cursor() as cursor:
            if self._lock_goal_job_claim(cursor, job.job_id, job.lease_generation) is None:
                return False
            if not self._lock_pending_goal(cursor, goal_id):
                return False
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'suppressed', error_code = %s,
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE, lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (reason[:120], job.job_id, max(int(job.lease_generation), 0)),
            )
            if cursor.rowcount != 1:
                return False
            cursor.execute(
                """
                UPDATE proactive_goals
                SET status = 'failed', result_status = 'failed', result_summary = %s
                WHERE goal_id = %s AND status = 'pending'
                """,
                ((result_summary or reason)[:2000], goal_id),
            )
            return cursor.rowcount == 1

    def create_spontaneous_job_if_due(self) -> bool:
        now = datetime.now(UTC)
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                    SELECT pref.*,
                           (
                             SELECT MAX(message.created_at)
                             FROM chat_messages message
                             WHERE message.user_id = pref.user_id
                               AND message.role = 'user'
                               AND message.status = 'active'
                           ) AS last_user_at
                    FROM proactive_chat_preferences pref
                    WHERE pref.enabled = TRUE
                      AND pref.allow_spontaneous_chat = TRUE
                      AND pref.consecutive_unanswered < 2
                      AND NOT EXISTS (
                          SELECT 1 FROM proactive_chat_jobs recent_failure
                          WHERE recent_failure.user_id = pref.user_id
                            AND recent_failure.schedule_id IS NULL
                            AND recent_failure.updated_at > NOW() - INTERVAL '10 minutes'
                    AND (
                        recent_failure.status = 'failed'
                        OR (
                            recent_failure.status = 'suppressed'
                            AND (
                                recent_failure.error_code = 'agent_skip'
                                OR recent_failure.error_code = 'agent_output_rejected'
                                OR recent_failure.error_code = 'duplicate_delivery'
                                OR recent_failure.error_code LIKE 'agent_failed:%'
                                OR recent_failure.error_code LIKE 'planner_%'
                            )
                                )
                            )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM proactive_chat_jobs job
                          WHERE job.user_id = pref.user_id
                            AND job.schedule_id IS NULL
                            AND job.status IN ('pending', 'retry_wait', 'running')
                      )
                    ORDER BY pref.last_proactive_at NULLS FIRST, pref.updated_at ASC
                    LIMIT 40
                    FOR UPDATE SKIP LOCKED
                    """
            )
            rows = cursor.fetchall()
            for row in rows:
                preference = _preference(row)
                last_user_at = row["last_user_at"]
                if preference.pause_indefinite or (
                    preference.paused_until is not None and preference.paused_until > now
                ):
                    self._touch_cycle_accounting(cursor, preference.user_id, now)
                    continue
                if last_user_at is not None and (
                    preference.cycle_started_at is None
                    or last_user_at > preference.cycle_started_at
                ):
                    self._reset_cycle(cursor, preference.user_id, now)
                    continue
                if self.is_quiet(preference, now):
                    self._touch_cycle_accounting(cursor, preference.user_id, now)
                    continue

                accounted = max(preference.allowed_contact_seconds, 0)
                if preference.last_accounted_at is not None:
                    accounted += max(
                        0, int((now - preference.last_accounted_at).total_seconds())
                    )
                accounted = min(accounted, _MAX_ACCUMULATED_SECONDS)
                slot = accounted // _SLOT_SECONDS
                if slot < 1 or slot <= preference.last_evaluated_slot:
                    self._update_cycle_accounting(
                        cursor,
                        preference.user_id,
                        accounted,
                        now,
                        preference.last_evaluated_slot,
                        preference.last_slot_result,
                    )
                    continue

                probability = _slot_probability(slot, preference.consecutive_unanswered)
                hit = probability > 0 and random.random() < probability
                self._update_cycle_accounting(
                    cursor,
                    preference.user_id,
                    accounted,
                    now,
                    slot,
                    "hit" if hit else "miss",
                )
                if not hit:
                    continue
                conversation_id = postgres_repositories.get_or_create_active_conversation(
                    str(row["user_id"]), conn=conn
                )
                self._insert_job(cursor, None, str(row["user_id"]), conversation_id, now)
                return True
        return False

    def _touch_cycle_accounting(self, cursor, user_id: str, now: datetime) -> None:
        cursor.execute(
            """
            UPDATE proactive_chat_preferences
            SET last_accounted_at = %s, updated_at = NOW()
            WHERE user_id = %s
            """,
            (now, user_id),
        )

    def _reset_cycle(self, cursor, user_id: str, now: datetime) -> None:
        cursor.execute(
            """
            UPDATE proactive_chat_preferences
            SET cycle_started_at = %s, allowed_contact_seconds = 0,
                last_accounted_at = %s, last_evaluated_slot = 0,
                last_slot_result = NULL, consecutive_unanswered = 0,
                updated_at = NOW()
            WHERE user_id = %s
            """,
            (now, now, user_id),
        )

    def _update_cycle_accounting(
        self,
        cursor,
        user_id: str,
        accounted_seconds: int,
        now: datetime,
        slot: int,
        result: str | None,
    ) -> None:
        cursor.execute(
            """
            UPDATE proactive_chat_preferences
            SET allowed_contact_seconds = %s, last_accounted_at = %s,
                last_evaluated_slot = %s, last_slot_result = %s,
                updated_at = NOW()
            WHERE user_id = %s
            """,
            (accounted_seconds, now, slot, result, user_id),
        )

    def has_recent_assistant_content(
        self,
        user_id: str,
        conversation_id: str,
        segments: tuple[str, ...],
    ) -> bool:
        candidates = {
            _normalize_delivery_text(segment)
            for segment in segments
            if _normalize_delivery_text(segment)
        }
        if not candidates:
            return False
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT content
                FROM chat_messages
                WHERE user_id = %s
                  AND conversation_id = %s
                  AND role = 'assistant'
                  AND status = 'active'
                  AND created_at > NOW() - INTERVAL '24 hours'
                ORDER BY id DESC
                LIMIT 48
                """,
                (user_id, conversation_id),
            )
            recent_contents = cursor.fetchall()
        return any(
            _normalize_delivery_text(str(row["content"] or "")) in candidates
            for row in recent_contents
        )

    def load_job_context(
        self,
        job: ProactiveChatJob,
    ) -> tuple[ProactiveChatPreferences, ChatSchedule | None, str]:
        preference = self.get_preferences(job.user_id)
        schedule = self.get_schedule(job.user_id, job.schedule_id) if job.schedule_id else None
        conversation_id = (
            job.conversation_id
            or postgres_repositories.get_or_create_active_conversation(job.user_id)
        )
        return preference, schedule, conversation_id

    def spontaneous_job_context_changed(self, job: ProactiveChatJob) -> bool:
        """Return whether a user message arrived after this spontaneous job was created."""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM proactive_chat_jobs current_job
                    JOIN chat_messages message
                      ON message.user_id = current_job.user_id
                     AND message.role = 'user'
                     AND message.status = 'active'
                     AND message.created_at > current_job.created_at
                    WHERE current_job.job_id = %s
                      AND current_job.user_id = %s
                      AND current_job.schedule_id IS NULL
                ) AS context_changed
                """,
                (job.job_id, job.user_id),
            )
            row = cursor.fetchone()
        return bool(row and row["context_changed"])

    def suppress_job(
        self, job_id: str, reason: str, lease_generation: int
    ) -> bool:
        """只允许本次领取压制自己的 job；旧 Worker 迟到不得影响新领取。

        压制属于业务放弃，结束一次业务尝试；先锁行再校验。
        """
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at
                FROM proactive_chat_jobs
                WHERE job_id = %s
                FOR UPDATE
                """,
                (job_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or current["lease_expires_at"] is None
                or current["lease_expires_at"] <= datetime.now(UTC)
            ):
                return False
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'suppressed', error_code = %s,
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    lease_expires_at = NULL, updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (reason[:120], job_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def defer_job_to(
        self,
        job_id: str,
        run_at: datetime,
        reason: str,
        lease_generation: int,
    ) -> bool:
        """只允许本次领取推迟自己的 job；让位不消耗业务尝试次数。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at
                FROM proactive_chat_jobs
                WHERE job_id = %s
                FOR UPDATE
                """,
                (job_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or current["lease_expires_at"] is None
                or current["lease_expires_at"] <= datetime.now(UTC)
            ):
                return False
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'pending', scheduled_for = %s, error_code = %s,
                    lease_expires_at = NULL, updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (run_at, reason[:120], job_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def fail_job(self, job: ProactiveChatJob, error_code: str) -> bool:
        """业务失败：消耗一次 attempt_count，按新值决定重试或终止。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       attempt_count, max_attempts
                FROM proactive_chat_jobs
                WHERE job_id = %s
                FOR UPDATE
                """,
                (job.job_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(job.lease_generation), 0)
                or current["lease_expires_at"] is None
                or current["lease_expires_at"] <= datetime.now(UTC)
            ):
                return False
            new_attempt = int(current["attempt_count"]) + 1
            ended = new_attempt >= int(current["max_attempts"])
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET attempt_count = %s,
                    attempt_count_known = TRUE,
                    status = %s,
                    error_code = %s,
                    scheduled_for = CASE
                        WHEN %s THEN scheduled_for
                        ELSE clock_timestamp() + INTERVAL '30 seconds'
                    END,
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (
                    new_attempt,
                    "failed" if ended else "retry_wait",
                    error_code[:120],
                    ended,
                    job.job_id,
                    max(int(job.lease_generation), 0),
                ),
            )
            updated = cursor.rowcount == 1
            if updated and ended and job.schedule_id:
                cursor.execute(
                    """
                    DELETE FROM chat_schedules
                    WHERE schedule_id = %s AND schedule_type = 'once'
                    """,
                    (job.schedule_id,),
                )
            return updated

    def persist_delivery(
        self,
        *,
        job: ProactiveChatJob,
        preference: ProactiveChatPreferences,
        schedule: ChatSchedule | None,
        conversation_id: str,
        reply_segments: tuple[str, ...],
        content_parts: tuple[ContentPart, ...],
        sticker_placement: str,
        agent_turn_id: str,
        goal_result_status: str | None = None,
        goal_result_summary: str = "",
    ) -> list[dict[str, object]]:
        now = datetime.now(UTC)
        group_id = f"proactive_{job.job_id}"
        messages: list[dict[str, object]] = []
        sequence = 0
        with transaction() as conn:
            ensure_user_identity(user_id=job.user_id, conn=conn)
            cursor = conn.cursor()
            # 先锁定并验证当前领取：旧 Worker 不得写消息或通知。
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM proactive_chat_jobs
                WHERE job_id = %s
                FOR UPDATE
                """,
                (job.job_id,),
            )
            current_job = cursor.fetchone()
            if (
                current_job is None
                or str(current_job["status"]) != "running"
                or int(current_job["lease_generation"]) != int(job.lease_generation)
                or not bool(current_job["lease_valid"])
                or current_job["lease_expires_at"] is None
                or current_job["lease_expires_at"] <= datetime.now(UTC)
            ):
                logger.warning(
                    "Proactive delivery rejected: claim no longer valid job_id=%s",
                    job.job_id,
                )
                return []
            if job.goal_id is not None and goal_result_status is not None:
                if not self._lock_pending_goal(cursor, job.goal_id):
                    raise RuntimeError("Proactive goal already finished")
                cursor.execute(
                    """
                    UPDATE proactive_goals
                    SET status = 'reported', reported_at = clock_timestamp(),
                        result_status = %s, result_summary = %s
                    WHERE goal_id = %s AND status = 'pending'
                    """,
                    (goal_result_status, goal_result_summary[:2000], job.goal_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Proactive goal lost its pending state")
            if schedule is not None:
                cursor.execute(
                    """
                    SELECT status FROM chat_schedules
                    WHERE user_id = %s AND schedule_id = %s
                    FOR UPDATE
                    """,
                    (job.user_id, schedule.schedule_id),
                )
                current_schedule = cursor.fetchone()
                if current_schedule is None or str(current_schedule["status"]) != "active":
                    cursor.execute(
                        """
                        UPDATE proactive_chat_jobs
                        SET status = 'suppressed', error_code = 'schedule_inactive',
                            attempt_count = attempt_count + 1,
                            attempt_count_known = TRUE,
                            lease_expires_at = NULL, updated_at = clock_timestamp()
                        WHERE job_id = %s AND status = 'running'
                          AND lease_generation = %s
                          AND lease_expires_at IS NOT NULL
                          AND lease_expires_at > clock_timestamp()
                        """,
                        (job.job_id, job.lease_generation),
                    )
                    return []

            def insert_message(
                content: str, message_type: str, parts: tuple[ContentPart, ...]
            ) -> None:
                nonlocal sequence
                message_id, stable_id = postgres_repositories._add_message_record(
                    user_id=job.user_id,
                    role="assistant",
                    content=content,
                    conversation_id=conversation_id,
                    message_type=message_type,
                    conn=conn,
                    agent_turn_id=agent_turn_id or job.job_id,
                    reply_group_id=group_id,
                    sequence_in_group=sequence,
                    producer="proactive",
                    conversation_channel=None,
                )
                postgres_repositories._add_message_attachments(
                    conn, job.user_id, stable_id, parts, 0 if not content else 1
                )
                messages.append(
                    {
                        "message_id": message_id,
                        "stable_message_id": stable_id,
                        "client_message_id": "",
                        "role": "assistant",
                        "message_type": message_type,
                        "content": content,
                        "content_parts": [
                            {
                                "type": part.type,
                                "text": part.text,
                                "sticker_id": part.sticker_id,
                                "url": part.url,
                            }
                            for part in parts
                        ],
                        "sources": [],
                        "agent_turn_id": agent_turn_id or job.job_id,
                        "reply_group_id": group_id,
                        "sequence_in_group": sequence,
                        "in_reply_to_message_id": None,
                        "conversation_channel": None,
                        "producer": "proactive",
                        "created_at": now.isoformat(),
                    }
                )
                sequence += 1

            stickers = tuple(
                part for part in content_parts if part.type == "sticker"
            )
            for item in build_delivery_items(
                tuple(segment.strip() for segment in reply_segments if segment.strip()),
                stickers,
                sticker_placement,
            ):
                insert_message(item.content, item.message_type, item.parts)
            if not messages:
                insert_message("", "text", ())

            first_message_id = str(messages[0]["stable_message_id"])
            body = "\n".join(reply_segments).strip() if preference.notification_preview else ""
            notification_id = f"notification_{uuid.uuid4().hex}"
            cursor.execute(
                """
                INSERT INTO notification_outbox (
                    notification_id, user_id, message_id, notification_type,
                    body_policy, body, payload
                ) VALUES (%s, %s, %s, 'proactive_message', %s, %s, %s::jsonb)
                """,
                (
                    notification_id,
                    job.user_id,
                    first_message_id,
                    "preview" if preference.notification_preview else "hidden",
                    body[:240],
                    json.dumps(
                        {
                            "schema_version": "1",
                            "type": "proactive_message",
                            "route": "chat",
                            "notification_id": notification_id,
                            "entity_id": first_message_id,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            cursor.execute(
                """
                UPDATE proactive_chat_jobs
                SET status = 'succeeded', message_id = %s,
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    lease_expires_at = NULL,
                    error_code = NULL, updated_at = clock_timestamp()
                WHERE job_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (first_message_id, job.job_id, job.lease_generation),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Proactive delivery lost its claim")
            self._mark_preference_delivery(cursor, preference, now)
            if schedule is not None:
                self._advance_schedule(cursor, schedule, now)
        return messages

    def is_quiet(self, preference: ProactiveChatPreferences, now: datetime) -> bool:
        local = now.astimezone(ZoneInfo(preference.timezone)).time()
        start, end = preference.quiet_start, preference.quiet_end
        if start == end:
            return False
        return start <= local < end if start < end else local >= start or local < end

    def quiet_end_after(self, preference: ProactiveChatPreferences, now: datetime) -> datetime:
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

    def _insert_job(
        self,
        cursor,
        schedule_id: str | None,
        user_id: str,
        conversation_id: str | None,
        scheduled_for: datetime,
        goal_id: str | None = None,
    ) -> None:
        cursor.execute(
            """
            INSERT INTO proactive_chat_jobs (
                job_id, schedule_id, goal_id, user_id, conversation_id, scheduled_for,
                attempt_count_known, counter_migration_version
            ) VALUES (%s, %s, %s, %s, %s, %s, TRUE, 3)
            ON CONFLICT (schedule_id, scheduled_for) DO UPDATE SET
                status = 'pending',
                error_code = NULL,
                lease_expires_at = NULL,
                attempt_count = 0,
                attempt_count_known = TRUE,
                recovery_count = 0,
                counter_migration_version = 3,
                updated_at = NOW()
            """,
            (
                f"proactive_job_{uuid.uuid4().hex}",
                schedule_id,
                goal_id,
                user_id,
                conversation_id,
                scheduled_for,
            ),
        )

    def _mark_preference_delivery(
        self, cursor, preference: ProactiveChatPreferences, now: datetime
    ) -> None:
        cursor.execute(
            """
            UPDATE proactive_chat_preferences
            SET last_proactive_at = %s,
                consecutive_unanswered = consecutive_unanswered + 1,
                cycle_started_at = %s, allowed_contact_seconds = 0,
                last_accounted_at = %s, last_evaluated_slot = 0,
                last_slot_result = NULL, updated_at = NOW()
            WHERE user_id = %s
            """,
            (now, now, now, preference.user_id),
        )

    def _advance_schedule(self, cursor, schedule: ChatSchedule, now: datetime) -> None:
        if schedule.schedule_type == "once":
            cursor.execute(
                "DELETE FROM chat_schedules WHERE schedule_id = %s",
                (schedule.schedule_id,),
            )
            return
        delta = timedelta(days=1 if schedule.schedule_type == "daily" else 7)
        next_run_at = schedule.next_run_at + delta
        while next_run_at <= now:
            next_run_at += delta
        cursor.execute(
            """
            UPDATE chat_schedules
            SET run_count = run_count + 1, last_run_at = %s, next_run_at = %s,
                updated_at = NOW()
            WHERE schedule_id = %s
            """,
            (now, next_run_at, schedule.schedule_id),
        )
        self._insert_job(
            cursor, schedule.schedule_id, schedule.user_id, schedule.conversation_id, next_run_at
        )


def get_job_owner_state(job_id: str) -> tuple[str, bool, str] | None:
    """只读：job 状态、租约是否过期、当前绑定的 run_id（供恢复器判定）。"""
    if not job_id:
        return None
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT status,
                   (lease_expires_at IS NOT NULL AND lease_expires_at < NOW())
                       AS lease_expired,
                   agent_run_id
            FROM proactive_chat_jobs
            WHERE job_id = %s
            """,
            (job_id,),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return (
        str(row["status"]),
        bool(row["lease_expired"]),
        str(row["agent_run_id"] or ""),
    )


def job_run_owner_state(
    job_id: str,
    run_id: str,
    lease_generation: int,
) -> str | None:
    """启动确认与运行期归属检查；None 表示仍有效。

    领取身份来自 ``lease_generation``（每次 claim 递增），租约用数据库实时
    时钟判断；旧领取的迟到写入会被 generation/租约双重拒绝。
    """
    if not job_id:
        return "owner_missing"
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT status, lease_generation, agent_run_id,
                   (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
                       AS lease_expired
            FROM proactive_chat_jobs
            WHERE job_id = %s
            """,
            (job_id,),
        )
        row = cursor.fetchone()
    if row is None:
        return "owner_missing"
    if str(row["status"]) != "running":
        return "owner_not_running"
    if int(row["lease_generation"]) != int(lease_generation):
        return "owner_reassigned"
    if str(row["agent_run_id"] or "") != run_id:
        return "owner_reassigned"
    if bool(row["lease_expired"]):
        return "owner_lease_expired"
    return None
