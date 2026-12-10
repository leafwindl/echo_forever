"""Part 3：摘要来源 ID 校验与按 ID 回查消息。

覆盖：
- 摘要只能引用本次候选（或旧摘要已有）的来源 ID；
- 越界条目连同内容一起丢弃；
- 空区块移除；
- get_message_by_id 只按 user_id 隔离返回，并带出渠道与 producer。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from features.chat.infrastructure import postgres_repositories as repo
from features.chat.infrastructure.conversation_summary import (
    _allowed_source_ids,
    _sanitize_summary,
)


class SummarySourceTests(unittest.TestCase):
    def test_drops_entry_outside_candidate_set(self):
        summary = (
            "[USER_FACTS]\n"
            "- source_message_id=1 | 用户喜欢猫\n"
            "- source_message_id=99 | 模型编造的事实\n"
            "[/USER_FACTS]"
        )

        cleaned = _sanitize_summary(summary, {1})

        self.assertIn("用户喜欢猫", cleaned)
        self.assertNotIn("99", cleaned)
        self.assertNotIn("模型编造的事实", cleaned)

    def test_keeps_ids_already_present_in_existing_summary(self):
        existing = "[USER_FACTS]\n- source_message_id=5 | 旧事实\n[/USER_FACTS]"

        allowed = _allowed_source_ids(existing, [{"id": 7}, {"id": 8}])

        self.assertEqual(allowed, {5, 7, 8})

    def test_removes_empty_block_after_pruning(self):
        summary = (
            "[USER_FACTS]\n"
            "- source_message_id=99 | 编造\n"
            "[/USER_FACTS]\n"
            "[DORMANT_TOPICS]\n"
            "- source_message_id=1 | 未完成话题\n"
            "[/DORMANT_TOPICS]"
        )

        cleaned = _sanitize_summary(summary, {1})

        self.assertNotIn("[USER_FACTS]", cleaned)
        self.assertIn("[DORMANT_TOPICS]", cleaned)
        self.assertIn("未完成话题", cleaned)

    def test_returns_empty_when_every_entry_dropped(self):
        summary = "[USER_FACTS]\n- source_message_id=99 | x\n[/USER_FACTS]"

        self.assertEqual(_sanitize_summary(summary, {1}), "")


class GetMessageByIdTests(unittest.TestCase):
    def _run(self, row):
        captured: dict[str, object] = {}

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                captured["query"] = query
                captured["params"] = params

            def fetchone(self):
                return row

        class _Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def cursor(self):
                return _Cursor()

        def _no_attachments(*_args, **_kwargs):
            return {}

        with (
            patch.object(repo, "get_connection", new=lambda: _Connection()),
            patch.object(repo, "_load_message_attachments", new=_no_attachments),
        ):
            result = repo.get_message_by_id("user-a", "msg_1")

        return result, captured

    def test_returns_source_fields(self):
        row = {
            "id": 12,
            "message_id": "msg_1",
            "role": "assistant",
            "content": "刚刷到一个视频",
            "message_type": "text",
            "created_at": datetime(2026, 12, 10, 2, 30, tzinfo=UTC),
            "conversation_channel": None,
            "producer": "bili_worker",
            "in_reply_to_message_id": None,
            "agent_turn_id": "",
            "reply_group_id": "",
            "sequence_in_group": 0,
        }

        result, captured = self._run(row)

        self.assertIsNotNone(result)
        self.assertEqual(result["producer"], "bili_worker")
        self.assertIsNone(result["conversation_channel"])
        self.assertEqual(result["internal_id"], 12)
        self.assertEqual(result["content"], "刚刷到一个视频")
        # 查询必须限定 user_id，不能只按 message_id 取。
        self.assertIn("user_id = %s", captured["query"])
        self.assertEqual(captured["params"], ("user-a", "msg_1"))

    def test_returns_none_when_message_missing(self):
        result, _ = self._run(None)

        self.assertIsNone(result)

    def test_blank_message_id_short_circuits(self):
        with patch.object(repo, "get_connection") as connection:
            result = repo.get_message_by_id("user-a", "   ")

        self.assertIsNone(result)
        connection.assert_not_called()


if __name__ == "__main__":
    unittest.main()
