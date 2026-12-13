# ruff: noqa: ARG001, ARG002, ARG005
"""A4 单元测试：Run 终态规则与恢复器（不依赖数据库）。

恢复器语义（doc/A4_BINDING_REDESIGN.md §6）：
- 只以队列事实为准，不按 Run 年龄/heartbeat 杀；
- 无归属 → 保留 + 人工清单；
- 租约过期/无法判定 → 保留。
"""

from __future__ import annotations

import unittest

from features.agent.application.reap_runs import reap_abandoned_runs
from features.agent.domain.entities import AgentRunStatus
from features.agent.domain.run_outcome import CANCELLED_ERROR_CODE, resolve_run_outcome


class ResolveRunOutcomeTests(unittest.TestCase):
    def test_completed_without_error_is_completed(self):
        status, error = resolve_run_outcome(completed=True, error_code=None)
        self.assertIs(status, AgentRunStatus.COMPLETED)
        self.assertIsNone(error)

    def test_completed_with_error_code_stays_completed_and_clears_error(self):
        status, error = resolve_run_outcome(
            completed=True, error_code="agent_step_limit"
        )
        self.assertIs(status, AgentRunStatus.COMPLETED)
        self.assertIsNone(error)

    def test_failed_without_error_gets_unknown_failure(self):
        status, error = resolve_run_outcome(completed=False, error_code=None)
        self.assertIs(status, AgentRunStatus.FAILED)
        self.assertEqual(error, "unknown_failure")

    def test_failed_keeps_error_code(self):
        status, error = resolve_run_outcome(
            completed=False, error_code="llm_output_malformed"
        )
        self.assertIs(status, AgentRunStatus.FAILED)
        self.assertEqual(error, "llm_output_malformed")

    def test_cancelled_maps_to_cancelled(self):
        status, error = resolve_run_outcome(
            completed=False, error_code=CANCELLED_ERROR_CODE
        )
        self.assertIs(status, AgentRunStatus.CANCELLED)
        self.assertEqual(error, CANCELLED_ERROR_CODE)


class FakeRunRepository:
    """最小内存替身：只实现收敛路径用到的方法。"""

    def __init__(self, rows):
        self.rows = []
        for index, row in enumerate(rows, start=1):
            row = dict(row)
            row["id"] = index
            self.rows.append(row)
        self.reaped = []
        self.reap_error = None

    def list_running(self, after_id=0, limit=200):
        return [row for row in self.rows if row["id"] > after_id][:limit]

    def mark_reaped(self, run_id, error_code):
        if self.reap_error is not None:
            raise self.reap_error
        self.reaped.append((run_id, error_code))
        return True


class ReapAbandonedRunsTests(unittest.TestCase):
    def _row(self, run_id, *, owner_kind=None, owner_ref=None):
        return {
            "run_id": run_id,
            "user_id": "u_test",
            "owner_kind": owner_kind,
            "owner_ref": owner_ref,
        }

    def test_active_owner_is_kept(self):
        repo = FakeRunRepository(
            [self._row("r1", owner_kind="chat_turn", owner_ref="t1")]
        )
        stats = reap_abandoned_runs(
            repo, owner_active=lambda kind, ref, run_id: True
        )
        self.assertEqual(stats["kept"], 1)
        self.assertEqual(repo.reaped, [])

    def test_terminated_owner_is_reaped(self):
        repo = FakeRunRepository(
            [self._row("r2", owner_kind="chat_turn", owner_ref="t2")]
        )
        stats = reap_abandoned_runs(
            repo, owner_active=lambda kind, ref, run_id: False
        )
        self.assertEqual(stats["reaped_owner_terminated"], 1)
        self.assertEqual(repo.reaped, [("r2", "owner_terminated")])

    def test_unknown_owner_is_kept(self):
        repo = FakeRunRepository(
            [self._row("r3", owner_kind="chat_turn", owner_ref="t3")]
        )
        stats = reap_abandoned_runs(
            repo, owner_active=lambda kind, ref, run_id: None
        )
        self.assertEqual(stats["kept"], 1)
        self.assertEqual(repo.reaped, [])

    def test_ownerless_run_goes_to_review_not_killed(self):
        """无归属不得依据时间/heartbeat 直接失败。"""
        repo = FakeRunRepository([self._row("r4")])
        stats = reap_abandoned_runs(repo, owner_active=lambda k, r, run: False)
        self.assertEqual(stats["needs_review"], 1)
        self.assertEqual(stats["reaped_owner_terminated"], 0)
        self.assertEqual(repo.reaped, [])

    def test_reap_is_idempotent(self):
        repo = FakeRunRepository(
            [self._row("r6", owner_kind="chat_turn", owner_ref="t6")]
        )
        first = reap_abandoned_runs(repo, owner_active=lambda k, r, run: False)
        repo.rows = []
        second = reap_abandoned_runs(repo, owner_active=lambda k, r, run: False)
        self.assertEqual(first["reaped_owner_terminated"], 1)
        self.assertEqual(second["reaped_owner_terminated"], 0)
        self.assertEqual(len(repo.reaped), 1)

    def test_pagination_scans_beyond_first_page(self):
        """第 201 条之后的行也必须被扫描（游标分页，不饿死）。"""
        rows = [
            self._row(f"keep_{index}", owner_kind="chat_turn", owner_ref="t")
            for index in range(200)
        ]
        rows.append(self._row("late", owner_kind="chat_turn", owner_ref="t_late"))
        repo = FakeRunRepository(rows)
        seen = {"t_late": False}

        def probe(kind, ref, run_id):
            if ref == "t_late":
                seen["t_late"] = True
                return False
            return True

        stats = reap_abandoned_runs(repo, owner_active=probe, page_size=50)
        self.assertEqual(stats["scanned"], 201)
        self.assertTrue(seen["t_late"])
        self.assertEqual(repo.reaped, [("late", "owner_terminated")])

    def test_single_row_failure_does_not_abort_batch(self):
        repo = FakeRunRepository([self._row("r_fail", owner_kind="chat_turn", owner_ref="t")])
        repo.reap_error = RuntimeError("db down")
        stats = reap_abandoned_runs(repo, owner_active=lambda k, r, run: False)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(stats["reaped_owner_terminated"], 0)


if __name__ == "__main__":
    unittest.main()
