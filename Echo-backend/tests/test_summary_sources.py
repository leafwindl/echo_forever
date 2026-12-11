"""Part 3：摘要来源 ID 校验与按 ID 回查消息。

覆盖：
- 摘要只接受严格格式的条目，等号带空格、数字 ID 等变体一律丢弃；
- 越界条目连同内容一起丢弃，空区块移除；
- 旧摘要引用须经账号与会话校验；
- 回查消息带出渠道与 producer；
- 回查带出图片附件，且附件查询限定账号。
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


class SummaryStrictParsingTests(unittest.TestCase):
    def test_keeps_strict_entry(self):
        summary = "[USER_FACTS]\n- source_message_id=msg_1 | 用户喜欢猫\n[/USER_FACTS]"

        self.assertEqual(
            _sanitize_summary(summary, {"msg_1"}),
            "[USER_FACTS]\n- source_message_id=msg_1 | 用户喜欢猫\n[/USER_FACTS]",
        )

    def test_drops_entry_outside_candidate_set(self):
        summary = (
            "[USER_FACTS]\n"
            "- source_message_id=msg_1 | 用户喜欢猫\n"
            "- source_message_id=msg_99 | 模型编造的事实\n"
            "[/USER_FACTS]"
        )

        cleaned = _sanitize_summary(summary, {"msg_1"})

        self.assertIn("用户喜欢猫", cleaned)
        self.assertNotIn("msg_99", cleaned)
        self.assertNotIn("模型编造的事实", cleaned)

    def test_rejects_spaced_assignment_variant(self):
        summary = "[USER_FACTS]\n- source_message_id = msg_99 | 绕过校验\n[/USER_FACTS]"

        self.assertEqual(_sanitize_summary(summary, {"msg_99"}), "")

    def test_rejects_numeric_message_id(self):
        summary = "[USER_FACTS]\n- source_message_id=99 | 数字主键\n[/USER_FACTS]"

        self.assertEqual(_sanitize_summary(summary, {"msg_99"}), "")

    def test_rejects_entry_without_pipe(self):
        summary = "[USER_FACTS]\n- source_message_id=msg_1 用户喜欢猫\n[/USER_FACTS]"

        self.assertEqual(_sanitize_summary(summary, {"msg_1"}), "")

    def test_removes_empty_block_after_pruning(self):
        summary = (
            "[USER_FACTS]\n"
            "- source_message_id=msg_99 | 编造\n"
            "[/USER_FACTS]\n"
            "[DORMANT_TOPICS]\n"
            "- source_message_id=msg_1 | 未完成话题\n"
            "[/DORMANT_TOPICS]"
        )

        cleaned = _sanitize_summary(summary, {"msg_1"})

        self.assertNotIn("[USER_FACTS]", cleaned)
        self.assertIn("[DORMANT_TOPICS]", cleaned)
        self.assertIn("未完成话题", cleaned)

    def test_ignores_text_outside_known_blocks(self):
        summary = (
            "随便写的结论\n"
            "[USER_FACTS]\n- source_message_id=msg_1 | 事实\n[/USER_FACTS]"
        )

        cleaned = _sanitize_summary(summary, {"msg_1"})

        self.assertNotIn("随便写的结论", cleaned)
        self.assertIn("事实", cleaned)


class SummaryAllowedIdsTests(unittest.TestCase):
    def test_verifies_legacy_ids_before_keeping(self):
        existing = "[USER_FACTS]\n- source_message_id=msg_old | 旧事实\n[/USER_FACTS]"

        with patch.object(
            repo,
            "filter_owned_message_ids",
            return_value={"msg_old"},
        ) as verify:
            allowed = _allowed_source_ids(
                user_id="user-a",
                conversation_id="conv-a",
                existing_summary=existing,
                messages_to_summarize=[{"stable_message_id": "msg_new"}],
            )

        self.assertEqual(allowed, {"msg_new", "msg_old"})
        verify.assert_called_once()
        self.assertEqual(verify.call_args.kwargs["message_ids"], {"msg_old"})

    def test_drops_legacy_ids_owned_by_another_account(self):
        existing = "[USER_FACTS]\n- source_message_id=msg_other | 别人的事实\n[/USER_FACTS]"

        with patch.object(repo, "filter_owned_message_ids", return_value=set()):
            allowed = _allowed_source_ids(
                user_id="user-a",
                conversation_id="conv-a",
                existing_summary=existing,
                messages_to_summarize=[{"stable_message_id": "msg_new"}],
            )

        self.assertEqual(allowed, {"msg_new"})

    def test_skips_verification_when_no_legacy_ids(self):
        with patch.object(repo, "filter_owned_message_ids") as verify:
            allowed = _allowed_source_ids(
                user_id="user-a",
                conversation_id="conv-a",
                existing_summary="",
                messages_to_summarize=[{"stable_message_id": "msg_new"}],
            )

        self.assertEqual(allowed, {"msg_new"})
        verify.assert_not_called()


class GetMessageByIdTests(unittest.TestCase):
    def _run(self, row, attachments=None):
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

        def _fake_attachments(_conn, user_id, _message_ids):
            captured["attachment_user_id"] = user_id
            return attachments or {}

        with (
            patch.object(repo, "get_connection", new=lambda: _Connection()),
            patch.object(repo, "_load_message_attachments", new=_fake_attachments),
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
        # 附件也按同一个账号读取。
        self.assertEqual(captured["attachment_user_id"], "user-a")

    def test_returns_image_attachment_in_content_parts(self):
        row = {
            "id": 12,
            "message_id": "msg_1",
            "role": "assistant",
            "content": "看这个",
            "message_type": "text",
            "created_at": datetime(2026, 12, 10, 2, 30, tzinfo=UTC),
            "conversation_channel": None,
            "producer": "bili_worker",
            "in_reply_to_message_id": None,
            "agent_turn_id": "",
            "reply_group_id": "",
            "sequence_in_group": 0,
        }
        attachments = {
            "msg_1": (
                {
                    "type": "image",
                    "resource_id": "",
                    "position": 0,
                    "metadata": {"url": "https://cos.example/a.jpg"},
                },
            )
        }

        result, _ = self._run(row, attachments=attachments)

        self.assertEqual(len(result["content_parts"]), 1)
        self.assertEqual(result["content_parts"][0].type, "image")
        self.assertEqual(result["content_parts"][0].url, "https://cos.example/a.jpg")

    def test_returns_none_when_message_missing(self):
        result, _ = self._run(None)

        self.assertIsNone(result)

    def test_blank_message_id_short_circuits(self):
        with patch.object(repo, "get_connection") as connection:
            result = repo.get_message_by_id("user-a", "   ")

        self.assertIsNone(result)
        connection.assert_not_called()


class AttachmentOwnershipTests(unittest.TestCase):
    def test_attachment_query_filters_by_user(self):
        captured: dict[str, object] = {}

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                captured["query"] = query
                captured["params"] = params

            def fetchall(self):
                return []

        class _Connection:
            def cursor(self):
                return _Cursor()

        repo._load_message_attachments(_Connection(), "user-a", ["msg_1"])

        self.assertIn("attachment.user_id = %s", captured["query"])
        self.assertIn("sticker.owner_user_id = %s", captured["query"])
        self.assertEqual(captured["params"], ("user-a", ["msg_1"], "user-a"))

    def test_sticker_without_owner_match_is_skipped(self):
        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                pass

            def fetchall(self):
                return [
                    {
                        "message_id": "msg_1",
                        "attachment_type": "sticker",
                        "resource_id": "sticker-other",
                        "position": 0,
                        "metadata": {},
                        "sticker_owned_id": None,
                        "sticker_source": None,
                        "sticker_storage_key": None,
                        "sticker_public_url": None,
                    }
                ]

        class _Connection:
            def cursor(self):
                return _Cursor()

        grouped = repo._load_message_attachments(_Connection(), "user-a", ["msg_1"])

        self.assertEqual(grouped, {})


class HistoryImageContractTests(unittest.TestCase):
    """APP 历史契约只接受 text/sticker，图片只在按 ID 回查时返回。"""

    def _image_attachment(self):
        return (
            {
                "type": "image",
                "resource_id": "",
                "position": 0,
                "metadata": {"url": "https://cos.example/a.jpg"},
            },
        )

    def test_app_history_omits_image_parts(self):
        parts = repo._history_content_parts(self._image_attachment())

        self.assertEqual(parts, ())

    def test_lookup_includes_image_parts(self):
        parts = repo._history_content_parts(
            self._image_attachment(),
            include_images=True,
        )

        self.assertEqual(len(parts), 1)
        self.assertEqual(parts[0].type, "image")
        self.assertEqual(parts[0].url, "https://cos.example/a.jpg")

    def test_sticker_is_returned_in_both_modes(self):
        attachments = (
            {
                "type": "sticker",
                "resource_id": "sticker-1",
                "position": 0,
                "metadata": {"url": "https://cos.example/s.png"},
            },
        )

        self.assertEqual(len(repo._history_content_parts(attachments)), 1)
        self.assertEqual(
            len(repo._history_content_parts(attachments, include_images=True)),
            1,
        )


if __name__ == "__main__":
    unittest.main()
