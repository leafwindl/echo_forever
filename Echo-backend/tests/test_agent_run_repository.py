# ruff: noqa: ARG001, ARG002, ARG005
"""A4 集成测试：真实 PostgreSQL（隔离库）。

运行方式（不连接生产库）：

    $env:ECHO_A4_TEST_DATABASE_URL = "<隔离库连接串>"
    python -m pytest Echo-backend/tests/test_agent_run_repository.py -q

未设置该环境变量时整组跳过。覆盖：
- 仓储值域、CAS、幂等创建、分页；
- Chat/Proactive 的真实 claim 原子绑定；
- 重领后旧 Run 收敛、新 Run 保留；
- 真实 clear_context → cancel_runs 取消链路；
- 恢复探针的四种队列事实。
"""

from __future__ import annotations

import asyncio
import os
import threading
import unittest
import uuid

import db.postgres_connection as postgres_connection
import psycopg
from features.agent.application.reap_runs import reap_abandoned_runs
from features.agent.domain.entities import AgentRunStatus
from features.agent.infrastructure.postgres_repository import PostgresAgentRunRepository
from features.chat.infrastructure.async_postgres_repository import (
    PostgresAsyncChatRepository,
)
from features.chat.infrastructure.postgres_repositories import (
    clear_context,
    get_turn_owner_state,
)
from features.proactive_chat.infrastructure.postgres_repository import (
    PostgresProactiveChatRepository,
    get_job_owner_state,
)

TEST_URL_ENV = "ECHO_A4_TEST_DATABASE_URL"


def _owner_probe(owner_kind: str, owner_ref: str, run_id: str) -> bool | None:
    """直接调用生产探针，避免测试复刻导致"接线是否正确"无法验证。"""
    from main import _make_agent_run_owner_probe

    return _make_agent_run_owner_probe()(owner_kind, owner_ref, run_id)


class _DatabaseTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ.get(TEST_URL_ENV, "").strip()
        if not url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; integration test skipped")
        cls.url = url
        cls._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: url
        from db.postgres_schema import build_postgres_schema_sql

        with psycopg.connect(url, autocommit=True) as conn:
            for statement in build_postgres_schema_sql():
                conn.execute(statement)

    @classmethod
    def tearDownClass(cls):
        postgres_connection.get_database_url = cls._original_get_database_url

    def _read_run(self, run_id):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, error_code, cancel_reason, step_count,
                       owner_ref, owner_kind, budget_json
                FROM agent_runs WHERE run_id = %s
                """,
                (run_id,),
            )
            return cursor.fetchone()


class AgentRunRepositoryTests(_DatabaseTestCase):
    def setUp(self):
        self.repository = PostgresAgentRunRepository()
        self.created_runs: list[str] = []

    def tearDown(self):
        if not self.created_runs:
            return
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM agent_tool_calls WHERE run_id = ANY(%s)",
                (self.created_runs,),
            )
            cursor.execute(
                "DELETE FROM agent_runs WHERE run_id = ANY(%s)", (self.created_runs,)
            )
            conn.commit()

    def _start(self, run_id=None, **kwargs):
        run_id = run_id or f"run_a4test_{uuid.uuid4().hex[:12]}"
        self.repository.start(run_id, "u_a4_test", "objective", "chat", 6, **kwargs)
        self.created_runs.append(run_id)
        return run_id

    def test_start_records_running_owner_and_budget(self):
        run_id = self._start(
            owner_ref="turn_1",
            owner_kind="chat_turn",
            budget={"max_steps": 6, "max_tool_calls": 4},
        )
        row = self._read_run(run_id)
        self.assertEqual(row[0], "running")
        self.assertEqual(row[4], "turn_1")
        self.assertEqual(row[5], "chat_turn")
        self.assertEqual(row[6]["max_steps"], 6)

    def test_start_is_idempotent_for_same_run_id(self):
        run_id = self._start(owner_ref="turn_idem", owner_kind="chat_turn")
        # 同 ID 重复创建：幂等，不新增行
        self.repository.start(
            run_id, "u_a4_test", "objective", "chat", 6,
            owner_ref="turn_idem", owner_kind="chat_turn",
        )
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM agent_runs WHERE run_id = %s", (run_id,))
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_start_rejects_owner_conflict(self):
        run_id = self._start(owner_ref="turn_a", owner_kind="chat_turn")
        with self.assertRaises(ValueError):
            self.repository.start(
                run_id, "u_a4_test", "objective", "chat", 6,
                owner_ref="turn_b", owner_kind="chat_turn",
            )

    def test_finish_completed_clears_error_code(self):
        run_id = self._start()
        self.assertTrue(
            self.repository.finish(run_id, 3, status=AgentRunStatus.COMPLETED)
        )
        row = self._read_run(run_id)
        self.assertEqual(row[0], "completed")
        self.assertIsNone(row[1])
        self.assertEqual(row[3], 3)

    def test_finish_is_cas_only_once(self):
        run_id = self._start()
        self.assertTrue(
            self.repository.finish(run_id, 1, status=AgentRunStatus.COMPLETED)
        )
        self.assertFalse(
            self.repository.finish(
                run_id, 1, status=AgentRunStatus.FAILED, error_code="late_fail"
            )
        )
        self.assertEqual(self._read_run(run_id)[0], "completed")

    def test_finish_rejects_non_terminal_status(self):
        run_id = self._start()
        with self.assertRaises(ValueError):
            self.repository.finish(run_id, 1, status=AgentRunStatus.RUNNING)
        with self.assertRaises(ValueError):
            self.repository.finish(run_id, 1, status=AgentRunStatus.PENDING)
        self.assertEqual(self._read_run(run_id)[0], "running")

    def test_finish_rejects_completed_with_error_code(self):
        run_id = self._start()
        with self.assertRaises(ValueError):
            self.repository.finish(
                run_id, 1, status=AgentRunStatus.COMPLETED, error_code="boom"
            )

    def test_finish_rejects_failed_without_error_code(self):
        run_id = self._start()
        with self.assertRaises(ValueError):
            self.repository.finish(run_id, 1, status=AgentRunStatus.FAILED)

    def test_cancel_rejects_empty_reason(self):
        run_id = self._start()
        with self.assertRaises(ValueError):
            self.repository.cancel(run_id, "   ")
        self.assertEqual(self._read_run(run_id)[0], "running")

    def test_cancel_sets_reason_and_keeps_steps(self):
        run_id = self._start()
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE agent_runs SET step_count = 5 WHERE run_id = %s", (run_id,)
            )
            conn.commit()
        self.assertTrue(self.repository.cancel(run_id, "conversation_cleared"))
        row = self._read_run(run_id)
        self.assertEqual(row[0], "cancelled")
        self.assertEqual(row[2], "conversation_cleared")
        self.assertEqual(row[3], 5)
        self.assertFalse(self.repository.cancel(run_id, "again"))

    def test_update_cancelled_progress_only_increases(self):
        run_id = self._start()
        self.repository.cancel(run_id, "conversation_cleared", 0)
        self.assertTrue(self.repository.update_cancelled_progress(run_id, 3))
        self.assertEqual(self._read_run(run_id)[3], 3)
        self.assertTrue(self.repository.update_cancelled_progress(run_id, 1))
        self.assertEqual(self._read_run(run_id)[3], 3)

    def test_mark_reaped_preserves_progress_and_heartbeat(self):
        run_id = self._start()
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE agent_runs
                SET step_count = 4, heartbeat_at = NOW() - INTERVAL '1 hour'
                WHERE run_id = %s
                """,
                (run_id,),
            )
            conn.commit()
        self.assertTrue(self.repository.mark_reaped(run_id, "owner_terminated"))
        row = self._read_run(run_id)
        self.assertEqual(row[0], "failed")
        self.assertEqual(row[1], "owner_terminated")
        self.assertEqual(row[3], 4)

    def test_status_lookup_and_missing(self):
        run_id = self._start()
        self.assertEqual(self.repository.get_status(run_id), "running")
        self.assertIsNone(self.repository.get_status("run_missing_a4"))

    def test_list_running_cursor_pagination(self):
        first = self._start()
        second = self._start()
        third = self._start()
        batch = self.repository.list_running(after_id=0, limit=500)
        ids = {row["run_id"] for row in batch}
        self.assertTrue({first, second, third} <= ids)
        self.assertEqual(self.repository.list_running(after_id=10**12, limit=10), [])

    def test_check_constraint_rejects_unknown_status(self):
        with (
            psycopg.connect(self.url) as conn,
            conn.cursor() as cursor,
            self.assertRaises(psycopg.errors.CheckViolation),
        ):
            cursor.execute(
                "INSERT INTO agent_runs (run_id,user_id,trigger_type,status) "
                "VALUES (%s,'u1','chat','bogus')",
                (f"run_bad_{uuid.uuid4().hex[:8]}",),
            )

    def test_schema_reapply_preserves_rows(self):
        run_id = self._start(owner_ref="turn_keep", owner_kind="chat_turn")
        from db.postgres_schema import build_postgres_schema_sql

        with psycopg.connect(self.url, autocommit=True) as conn:
            for statement in build_postgres_schema_sql():
                conn.execute(statement)
        self.assertEqual(self._read_run(run_id)[0], "running")

    def test_two_connections_race_for_terminal_state(self):
        run_id = self._start()
        barrier = threading.Barrier(2)
        results: list[bool] = []

        def attempt(status, error_code):
            repository = PostgresAgentRunRepository()
            barrier.wait()
            results.append(
                repository.finish(run_id, 1, status=status, error_code=error_code)
            )

        threads = [
            threading.Thread(target=attempt, args=(AgentRunStatus.COMPLETED, None)),
            threading.Thread(
                target=attempt, args=(AgentRunStatus.FAILED, "late_fail")
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [False, True])


class ChatClaimBindingTests(_DatabaseTestCase):
    """Chat 的 claim 原子写入 agent_run_id，恢复器只凭队列行判定。"""

    def setUp(self):
        self.user_id = f"u_a4chat_{uuid.uuid4().hex[:10]}"
        self.turn_id = f"turn_a4chat_{uuid.uuid4().hex[:10]}"
        self.run_ids: list[str] = []
        self.repository = PostgresAgentRunRepository()
        self.chat = PostgresAsyncChatRepository()
        self._insert_turn("collecting")

    def tearDown(self):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM agent_tool_calls WHERE run_id = ANY(%s)", (self.run_ids,)
            )
            cursor.execute(
                "DELETE FROM agent_runs WHERE run_id = ANY(%s)", (self.run_ids,)
            )
            cursor.execute(
                "DELETE FROM chat_messages WHERE user_id = %s", (self.user_id,)
            )
            cursor.execute(
                "DELETE FROM chat_turn_jobs WHERE turn_id = %s", (self.turn_id,)
            )
            conn.commit()

    def _insert_turn(self, status: str):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count
                ) VALUES (
                    %s, %s, 'conv_a4chat', 'app_chat', %s, 1, 1,
                    NOW() - INTERVAL '1 second', NOW() + INTERVAL '10 seconds', 0
                )
                """,
                (self.turn_id, self.user_id, status),
            )
            conn.commit()

    def _claim(self, run_id: str):
        return self.chat.claim_due_turn(300, run_id)

    def _start(self, run_id: str):
        self.repository.start(
            run_id, self.user_id, "objective", "chat", 6,
            owner_ref=self.turn_id, owner_kind="chat_turn",
        )
        self.run_ids.append(run_id)
        return run_id

    def _reap(self):
        return reap_abandoned_runs(
            PostgresAgentRunRepository(), owner_active=_owner_probe, page_size=500
        )

    def test_claim_writes_run_id_and_attempt(self):
        run_id = f"run_a4c_{uuid.uuid4().hex[:10]}"
        claimed = self._claim(run_id)
        self.assertIsNotNone(claimed)
        state = get_turn_owner_state(self.turn_id)
        self.assertEqual(state[0], "running")
        self.assertEqual(state[2], run_id)
        self.assertEqual(claimed.lease_generation, 1)
        self.assertEqual(claimed.attempt_count, 0)

    def test_reclaimed_turn_keeps_old_run_until_reaped(self):
        old_run = self._start(f"run_a4c_old_{uuid.uuid4().hex[:8]}")
        self._claim(old_run)
        # 模拟租约过期后被回收并重领
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (self.turn_id,),
            )
            conn.commit()
        new_run = f"run_a4c_new_{uuid.uuid4().hex[:8]}"
        claimed = self._claim(new_run)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.lease_generation, 2)
        self.assertEqual(claimed.attempt_count, 0)
        self._start(new_run)

        self._reap()
        self.assertEqual(self._read_run(old_run)[0], "failed")
        self.assertEqual(self._read_run(old_run)[1], "owner_terminated")
        self.assertEqual(self._read_run(new_run)[0], "running")

    def test_new_run_without_row_is_not_reaped(self):
        """claim 已写 run_id 但 Run 行尚未创建：恢复器无行可处理，不误杀。"""
        run_id = f"run_a4c_pending_{uuid.uuid4().hex[:8]}"
        self._claim(run_id)
        stats = self._reap()
        self.assertEqual(stats["reaped_owner_terminated"], 0)
        # Run 行仍不存在，也不伪造
        self.assertIsNone(self.repository.get_status(run_id))

    def test_cancelled_turn_reaps_bound_run(self):
        run_id = self._start(f"run_a4c_cancel_{uuid.uuid4().hex[:8]}")
        self._claim(run_id)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turn_jobs SET status = 'cancelled' WHERE turn_id = %s",
                (self.turn_id,),
            )
            conn.commit()
        self._reap()
        self.assertEqual(self._read_run(run_id)[0], "failed")

    def test_expired_lease_keeps_run(self):
        run_id = self._start(f"run_a4c_exp_{uuid.uuid4().hex[:8]}")
        self._claim(run_id)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (self.turn_id,),
            )
            conn.commit()
        self._reap()
        self.assertEqual(self._read_run(run_id)[0], "running")

    def test_current_claim_can_complete_turn(self):
        """合法领取（含提醒确认这类无 Agent 的回复）必须能正常完成 Turn。"""
        from features.chat.domain.entities import (
            ChatDeliveryPresentation,
            PreparedChatReply,
        )

        run_id = f"run_a4c_ok_{uuid.uuid4().hex[:8]}"
        turn = self._claim(run_id)
        self.assertIsNotNone(turn)
        self._start(run_id)
        prepared = PreparedChatReply(
            reply="好，已经帮你设置好了：带伞。",
            reply_segments=("好，已经帮你设置好了：带伞。",),
            run_id=run_id,
        )
        presentation = ChatDeliveryPresentation(
            agent_elapsed_ms=1, initial_delay_ms=0, message_delays_ms=(0,)
        )
        group = self.chat.complete_turn(turn, prepared, presentation)
        self.assertIsNotNone(group)
        self.assertEqual(get_turn_owner_state(self.turn_id)[0], "completed")

    def test_old_worker_cannot_complete_new_claim(self):
        """P0：旧 Worker 迟到完成不得覆盖新领取的 Run 绑定。"""
        from features.chat.domain.entities import (
            ChatDeliveryPresentation,
            PreparedChatReply,
        )

        old_run = f"run_a4c_old_{uuid.uuid4().hex[:8]}"
        old_turn = self._claim(old_run)
        self.assertIsNotNone(old_turn)
        self._start(old_run)

        # 租约过期后新 Worker 重领
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (self.turn_id,),
            )
            conn.commit()
        new_run = f"run_a4c_new_{uuid.uuid4().hex[:8]}"
        new_turn = self._claim(new_run)
        self.assertIsNotNone(new_turn)
        self._start(new_run)

        prepared = PreparedChatReply(
            reply="旧回复",
            reply_segments=("旧回复",),
            run_id=old_run,
        )
        presentation = ChatDeliveryPresentation(
            agent_elapsed_ms=1, initial_delay_ms=0, message_delays_ms=(0,)
        )
        group = self.chat.complete_turn(old_turn, prepared, presentation)
        self.assertIsNone(group)

        state = get_turn_owner_state(self.turn_id)
        self.assertEqual(state[2], new_run)
        self.assertEqual(state[0], "running")
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM chat_messages WHERE agent_turn_id = %s",
                (self.turn_id,),
            )
            self.assertEqual(cursor.fetchone()[0], 0)

    def test_old_worker_cannot_fail_new_claim(self):
        """旧 Worker 迟到失败不得改变新领取的状态。"""
        old_run = f"run_a4c_oldf_{uuid.uuid4().hex[:8]}"
        old_turn = self._claim(old_run)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (self.turn_id,),
            )
            conn.commit()
        new_run = f"run_a4c_newf_{uuid.uuid4().hex[:8]}"
        self._claim(new_run)
        self.assertFalse(
            self.chat.fail_turn(self.turn_id, "old_worker", old_turn.lease_generation)
        )
        self.assertEqual(get_turn_owner_state(self.turn_id)[0], "running")

    def test_clear_context_cancels_running_run_end_to_end(self):
        from features.agent.public import cancel_runs

        run_id = self._start(f"run_a4c_clear_{uuid.uuid4().hex[:8]}")
        self._claim(run_id)
        _deleted, _reset, run_ids = clear_context(self.user_id)
        self.assertIn(run_id, run_ids)
        self.assertGreaterEqual(cancel_runs(run_ids, "conversation_cleared"), 1)
        row = self._read_run(run_id)
        self.assertEqual(row[0], "cancelled")
        self.assertEqual(row[2], "conversation_cleared")

    def test_owner_check_detects_reassignment(self):
        run_id = self._start(f"run_a4c_probe_{uuid.uuid4().hex[:8]}")
        claimed = self._claim(run_id)
        self.assertIsNone(
            self.chat.turn_run_owner_state(self.turn_id, run_id, claimed.lease_generation)
        )
        self.assertEqual(
            self.chat.turn_run_owner_state(
                self.turn_id, "run_other", claimed.lease_generation
            ),
            "owner_reassigned",
        )
        self.assertEqual(
            self.chat.turn_run_owner_state(
                self.turn_id, run_id, claimed.lease_generation + 1
            ),
            "owner_reassigned",
        )


class ProactiveClaimBindingTests(_DatabaseTestCase):
    """Proactive 与 Chat 对称：claim 写 agent_run_id，保留自己的状态机语义。"""

    def setUp(self):
        self.user_id = f"u_a4pro_{uuid.uuid4().hex[:10]}"
        self.job_id = f"job_a4pro_{uuid.uuid4().hex[:10]}"
        self.run_ids: list[str] = []
        self.repository = PostgresAgentRunRepository()
        self.proactive = PostgresProactiveChatRepository()
        self._insert_job()

    def tearDown(self):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM agent_runs WHERE run_id = ANY(%s)", (self.run_ids,)
            )
            cursor.execute(
                "DELETE FROM proactive_chat_jobs WHERE job_id = %s", (self.job_id,)
            )
            conn.commit()

    def _insert_job(self):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO proactive_chat_jobs (
                    job_id, user_id, conversation_id, scheduled_for, status, attempt_count
                ) VALUES (%s, %s, 'conv_a4pro', NOW() - INTERVAL '1 second', 'pending', 0)
                """,
                (self.job_id, self.user_id),
            )
            conn.commit()

    def test_claim_writes_run_id(self):
        run_id = f"run_a4p_{uuid.uuid4().hex[:10]}"
        claimed = self.proactive.claim_due_job(300, run_id)
        self.assertIsNotNone(claimed)
        state = get_job_owner_state(self.job_id)
        self.assertEqual(state[0], "running")
        self.assertEqual(state[2], run_id)
        self.assertEqual(claimed.lease_generation, 1)
        self.assertEqual(claimed.attempt_count, 0)

    def test_old_claim_cannot_fail_new_claim(self):
        """旧领取的迟到失败不得改变新领取的终态。"""
        old_job = self.proactive.claim_due_job(300, "run_a4p_oldf")
        self.assertIsNotNone(old_job)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE proactive_chat_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE job_id = %s",
                (self.job_id,),
            )
            conn.commit()
        new_job = self.proactive.claim_due_job(300, "run_a4p_newf")
        self.assertEqual(new_job.lease_generation, 2)
        self.assertEqual(new_job.attempt_count, 0)

        self.proactive.fail_job(old_job, "old_worker")
        self.assertEqual(get_job_owner_state(self.job_id)[0], "running")

        self.proactive.fail_job(new_job, "new_worker")
        self.assertEqual(get_job_owner_state(self.job_id)[0], "retry_wait")

    def test_old_claim_cannot_persist_delivery(self):
        """旧领取的迟到交付必须零消息、零状态变更。"""
        from datetime import time as dtime

        from features.proactive_chat.domain.entities import ProactiveChatPreferences

        old_job = self.proactive.claim_due_job(300, "run_a4p_oldd")
        self.assertIsNotNone(old_job)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE proactive_chat_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE job_id = %s",
                (self.job_id,),
            )
            conn.commit()
        self.proactive.claim_due_job(300, "run_a4p_newd")

        preferences = ProactiveChatPreferences(
            user_id=self.user_id,
            enabled=True,
            allow_echo_scheduling=True,
            allow_spontaneous_chat=True,
            timezone="Asia/Shanghai",
            quiet_start=dtime(23, 0),
            quiet_end=dtime(7, 0),
            explicit_reminder_quiet_policy="defer",
            notification_preview=False,
        )
        before = self._message_count()
        messages = self.proactive.persist_delivery(
            job=old_job,
            preference=preferences,
            schedule=None,
            conversation_id="conv_a4pro",
            reply_segments=("旧 Worker 的迟到消息",),
            content_parts=(),
            sticker_placement="after_text",
            agent_turn_id=old_job.job_id,
        )
        self.assertEqual(messages, [])
        self.assertEqual(self._message_count(), before)
        self.assertEqual(get_job_owner_state(self.job_id)[0], "running")

    def _message_count(self):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM chat_messages WHERE user_id = %s", (self.user_id,)
            )
            return cursor.fetchone()[0]

    def test_old_claim_cannot_suppress_new_claim(self):
        """旧领取的迟到压制/失败不得影响新领取。"""
        self.assertIsNotNone(self.proactive.claim_due_job(300, "run_a4p_oldx"))
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE proactive_chat_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE job_id = %s",
                (self.job_id,),
            )
            conn.commit()
        claimed = self.proactive.claim_due_job(300, "run_a4p_newx")
        self.assertEqual(claimed.lease_generation, 2)

        # 旧领取（generation=1）压制应被拒绝
        self.proactive.suppress_job(self.job_id, "old_worker", lease_generation=1)
        self.assertEqual(get_job_owner_state(self.job_id)[0], "running")
        # 新领取（generation=2）可以压制
        self.proactive.suppress_job(self.job_id, "new_worker", lease_generation=2)
        self.assertEqual(get_job_owner_state(self.job_id)[0], "suppressed")

    def test_reclaim_updates_run_and_old_run_is_reaped(self):
        old_run = f"run_a4p_old_{uuid.uuid4().hex[:8]}"
        self.proactive.claim_due_job(300, old_run)
        self.repository.start(
            old_run, self.user_id, "objective", "proactive", 6,
            owner_ref=self.job_id, owner_kind="proactive_job",
        )
        self.run_ids.append(old_run)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE proactive_chat_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE job_id = %s",
                (self.job_id,),
            )
            conn.commit()
        new_run = f"run_a4p_new_{uuid.uuid4().hex[:8]}"
        claimed = self.proactive.claim_due_job(300, new_run)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.lease_generation, 2)
        self.repository.start(
            new_run, self.user_id, "objective", "proactive", 6,
            owner_ref=self.job_id, owner_kind="proactive_job",
        )
        self.run_ids.append(new_run)

        reap_abandoned_runs(
            PostgresAgentRunRepository(), owner_active=_owner_probe, page_size=500
        )
        self.assertEqual(self._read_run(old_run)[0], "failed")
        self.assertEqual(self._read_run(new_run)[0], "running")


class HangingToolCancellationTests(unittest.IsolatedAsyncioTestCase):
    """必验项：工具挂起时走真实公开清空入口。"""

    @classmethod
    def setUpClass(cls):
        url = os.environ.get(TEST_URL_ENV, "").strip()
        if not url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; hanging tool test skipped")
        cls.url = url
        cls._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: url
        from db.postgres_schema import build_postgres_schema_sql

        with psycopg.connect(url, autocommit=True) as conn:
            for statement in build_postgres_schema_sql():
                conn.execute(statement)

    @classmethod
    def tearDownClass(cls):
        postgres_connection.get_database_url = cls._original_get_database_url

    async def asyncSetUp(self):
        self.user_id = f"u_a4hang_{uuid.uuid4().hex[:10]}"
        self.turn_id = f"turn_a4hang_{uuid.uuid4().hex[:10]}"
        self.run_id = f"run_a4hang_{uuid.uuid4().hex[:10]}"
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count,
                    lease_generation, agent_run_id, lease_expires_at
                ) VALUES (
                    %s, %s, 'conv_a4hang', 'app_chat', 'running', 1, 1,
                    NOW(), NOW() + INTERVAL '10 seconds', 1, 1, %s,
                    NOW() + INTERVAL '5 minutes'
                )
                """,
                (self.turn_id, self.user_id, self.run_id),
            )
            conn.commit()

    async def asyncTearDown(self):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM agent_tool_calls WHERE run_id = %s", (self.run_id,)
            )
            cursor.execute("DELETE FROM agent_runs WHERE run_id = %s", (self.run_id,))
            cursor.execute(
                "DELETE FROM chat_turn_jobs WHERE turn_id = %s", (self.turn_id,)
            )
            conn.commit()

    def _read_run(self, run_id):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, error_code, cancel_reason, step_count "
                "FROM agent_runs WHERE run_id = %s",
                (run_id,),
            )
            return cursor.fetchone()

    async def test_clear_context_during_hanging_tool(self):
        from features.agent.application.execute_tool import ToolExecutor
        from features.agent.application.orchestrate_chat import OrchestrateChatWithAgent
        from features.agent.domain.entities import (
            AgentModelResponse,
            AgentToolCall,
            AgentToolResult,
            AgentToolStatus,
            ToolSpecification,
        )
        from features.agent.domain.tools import ToolDefinition, ToolRegistry
        from features.agent.infrastructure.postgres_repository import (
            PostgresAgentRunRepository,
        )
        from pydantic import BaseModel

        class _NoArgs(BaseModel):
            pass

        tool_started = asyncio.Event()
        tool_release = asyncio.Event()
        other_calls: list[str] = []

        async def slow_handler(context, arguments):
            tool_started.set()
            await tool_release.wait()
            return AgentToolResult(
                call_id="c1",
                tool_name="slow_tool",
                status=AgentToolStatus.COMPLETED,
                data={"ok": True},
                safe_for_model="ok",
            )

        async def other_handler(context, arguments):
            other_calls.append("other")
            return AgentToolResult(
                call_id="c2",
                tool_name="other_tool",
                status=AgentToolStatus.COMPLETED,
                data={},
                safe_for_model="ok",
            )

        registry = ToolRegistry()
        for name, handler in (("slow_tool", slow_handler), ("other_tool", other_handler)):
            registry.register(
                ToolDefinition(
                    specification=ToolSpecification(
                        name=name,
                        description="test tool",
                        timeout_seconds=30,
                        allowed_modes=("chat",),
                    ),
                    arguments_model=_NoArgs,
                    handler=handler,
                )
            )

        class _TwoToolModel:
            async def complete(self, messages, tools, *, structured_output=False, tool_choice="auto"):
                return AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(call_id="c1", tool_name="slow_tool", arguments={}),
                        AgentToolCall(call_id="c2", tool_name="other_tool", arguments={}),
                    )
                )

        orchestrator = OrchestrateChatWithAgent(
            repository=PostgresAgentRunRepository(),
            model=_TwoToolModel(),
            registry=registry,
            executor=ToolExecutor(registry),
            max_steps=6,
            max_tool_calls=4,
            run_timeout_seconds=45,
        )
        chat_repository = PostgresAsyncChatRepository()
        task = asyncio.create_task(
            orchestrator.execute(
                "u_a4hang",
                "执行",
                [{"role": "user", "content": "执行"}],
                conversation_mode="chat",
                run_id=self.run_id,
                claim_attempt=1,
                owner_ref=self.turn_id,
                owner_kind="chat_turn",
                owner_check=lambda: chat_repository.turn_run_owner_state(
                    self.turn_id, self.run_id, 1
                ),
            )
        )
        await asyncio.wait_for(tool_started.wait(), timeout=5)

        # 工具执行中：走真实公开清空入口
        from features.agent.public import cancel_runs

        _deleted, _reset, run_ids = clear_context(self.user_id)
        self.assertIn(self.run_id, run_ids)
        cancel_runs(run_ids, "conversation_cleared")
        tool_release.set()

        result = await asyncio.wait_for(task, timeout=10)
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(other_calls, [])
        row = self._read_run(self.run_id)
        self.assertEqual(row[0], "cancelled")
        self.assertEqual(row[2], "conversation_cleared")


class ConcurrencyAndCrashTests(unittest.TestCase):
    """真实并发领取与真实进程崩溃恢复（独立子进程）。"""

    @classmethod
    def setUpClass(cls):
        url = os.environ.get(TEST_URL_ENV, "").strip()
        if not url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; concurrency test skipped")
        cls.url = url
        cls._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: url
        from db.postgres_schema import build_postgres_schema_sql

        with psycopg.connect(url, autocommit=True) as conn:
            for statement in build_postgres_schema_sql():
                conn.execute(statement)

    @classmethod
    def tearDownClass(cls):
        postgres_connection.get_database_url = cls._original_get_database_url

    def setUp(self):
        self.user_id = f"u_a4race_{uuid.uuid4().hex[:10]}"
        self.turn_id = f"turn_a4race_{uuid.uuid4().hex[:10]}"
        self.run_ids: list[str] = []
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    collect_until, collect_deadline, attempt_count
                ) VALUES (%s, %s, 'conv_a4race', 'app_chat', 'collecting', 1, 1,
                          NOW() - INTERVAL '1 second', NOW() + INTERVAL '10 seconds', 0)
                """,
                (self.turn_id, self.user_id),
            )
            conn.commit()

    def tearDown(self):
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM agent_tool_calls WHERE run_id = ANY(%s)", (self.run_ids,)
            )
            cursor.execute(
                "DELETE FROM agent_runs WHERE run_id = ANY(%s)", (self.run_ids,)
            )
            cursor.execute(
                "DELETE FROM chat_turn_jobs WHERE turn_id = %s", (self.turn_id,)
            )
            conn.commit()

    def test_concurrent_claim_has_single_winner(self):
        """两个真实连接同时 claim 同一个 Turn：只有一个成功。"""
        barrier = threading.Barrier(2)
        results: list[str | None] = []

        def attempt(index: int):
            chat = PostgresAsyncChatRepository()
            barrier.wait()
            claimed = chat.claim_due_turn(300, f"run_a4race_{index}")
            results.append(claimed.turn_id if claimed else None)

        threads = [
            threading.Thread(target=attempt, args=(1,)),
            threading.Thread(target=attempt, args=(2,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        winners = [item for item in results if item is not None]
        self.assertEqual(len(winners), 1)

    def test_process_crash_then_restart_recovery(self):
        """真实子进程领取+创建 Run 后崩溃；重启后恢复器收敛，不误杀有效 Run。"""
        import subprocess
        import sys
        import textwrap

        run_id = f"run_a4crash_{uuid.uuid4().hex[:10]}"
        self.run_ids.append(run_id)
        child = textwrap.dedent(
            """
            import os, sys
            sys.path.insert(0, "Echo-backend")
            import db.postgres_connection as pc
            pc.get_database_url = lambda: os.environ["A4_DB_URL"]
            from features.chat.infrastructure.async_postgres_repository import PostgresAsyncChatRepository
            from features.agent.infrastructure.postgres_repository import PostgresAgentRunRepository
            chat = PostgresAsyncChatRepository()
            run_id = os.environ["A4_RUN_ID"]
            turn = chat.claim_due_turn(300, run_id)
            assert turn is not None, "claim failed"
            PostgresAgentRunRepository().start(
                run_id, os.environ["A4_USER_ID"], "objective", "chat", 6,
                owner_ref=turn.turn_id, owner_kind="chat_turn",
            )
            os._exit(1)  # 模拟进程崩溃：不写终态
            """
        )
        env = {
            **os.environ,
            "A4_DB_URL": self.url,
            "A4_RUN_ID": run_id,
            "A4_USER_ID": self.user_id,
        }
        completed = subprocess.run(
            [sys.executable, "-c", child],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertNotEqual(completed.returncode, 0, completed.stderr[-500:])

        # 崩溃后：Run 与 Turn 都仍是 running（租约未过期）
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT status FROM agent_runs WHERE run_id = %s", (run_id,))
            self.assertEqual(cursor.fetchone()[0], "running")
            cursor.execute(
                "SELECT status FROM chat_turn_jobs WHERE turn_id = %s", (self.turn_id,)
            )
            self.assertEqual(cursor.fetchone()[0], "running")

        # 重启恢复：租约仍有效 → 保留，不误杀
        after_restart = reap_abandoned_runs(
            PostgresAgentRunRepository(), owner_active=_owner_probe, page_size=500
        )
        self.assertEqual(after_restart["reaped_owner_terminated"], 0)
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute("SELECT status FROM agent_runs WHERE run_id = %s", (run_id,))
            self.assertEqual(cursor.fetchone()[0], "running")

        # 租约过期后队列回收（真实 claim 的回收 SQL 会把 Turn 改回 queued）
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "UPDATE chat_turn_jobs SET lease_expires_at = NOW() - INTERVAL '1 minute' "
                "WHERE turn_id = %s",
                (self.turn_id,),
            )
            conn.commit()
        PostgresAsyncChatRepository().claim_due_turn(300, f"{run_id}_next")
        reap_abandoned_runs(
            PostgresAgentRunRepository(), owner_active=_owner_probe, page_size=500
        )
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status, error_code FROM agent_runs WHERE run_id = %s", (run_id,)
            )
            row = cursor.fetchone()
        self.assertEqual(row[0], "failed")
        self.assertEqual(row[1], "owner_terminated")


if __name__ == "__main__":
    unittest.main()
