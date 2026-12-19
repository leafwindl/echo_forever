import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.chat.infrastructure import postgres_repositories


class _FakeCursor:
    def __init__(self, rows=None):
        self.calls: list[tuple[str, tuple | None]] = []
        self.rows = list(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        return {"id": 42}

    def fetchall(self):
        rows = self.rows
        self.rows = []
        return rows


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


class ChatPostgresRepositoryTests(unittest.TestCase):
    def test_any_persisted_user_message_resets_proactive_unanswered_count(self):
        cursor = _FakeCursor()

        with patch.object(postgres_repositories, "ensure_user_identity"):
            postgres_repositories._add_message_record(
                user_id="user-a",
                role="user",
                content="你好，Echo",
                conversation_id=None,
                message_type="voice_asr",
                conn=_FakeConnection(cursor),
                producer="inbound",
                conversation_channel="device_voice",
            )

        reset_calls = [
            (query, params)
            for query, params in cursor.calls
            if "SET consecutive_unanswered = 0" in query
        ]
        self.assertEqual(1, len(reset_calls))
        self.assertEqual(("user-a",), reset_calls[0][1])

    def test_assistant_message_does_not_reset_proactive_unanswered_count(self):
        cursor = _FakeCursor()

        with patch.object(postgres_repositories, "ensure_user_identity"):
            postgres_repositories._add_message_record(
                user_id="user-a",
                role="assistant",
                content="我在。",
                conversation_id=None,
                message_type="voice_reply",
                conn=_FakeConnection(cursor),
                producer="agent",
                conversation_channel="device_voice",
            )

        self.assertFalse(
            any("SET consecutive_unanswered = 0" in query for query, _ in cursor.calls)
        )

    def test_main_chat_page_filters_visibility_before_pagination(self):
        cursor = _FakeCursor()
        connection = _FakeConnection(cursor)

        with patch.object(postgres_repositories, "get_connection", return_value=connection):
            rows, has_more = postgres_repositories.list_messages_page(
                "user-a",
                "conv-a",
                before_id=None,
                after_id=None,
                limit=10,
            )

        self.assertEqual(rows, [])
        self.assertFalse(has_more)
        page_query = next(query for query, _ in cursor.calls if "FROM chat_messages" in query)
        self.assertIn("visibility = 'main_chat'", page_query)


class ChatTurnContractTests(unittest.TestCase):
    """同步回合必须把助手回复关联回触发它的用户消息，且渠道继承。"""

    def test_sync_turn_links_assistant_to_user_message(self):
        from contextlib import contextmanager

        captured: list[dict] = []

        @contextmanager
        def fake_transaction():
            yield object()

        def fake_add_message_record(**kwargs):
            captured.append(kwargs)
            index = len(captured)
            return index * 10, f"msg_{index}"

        with (
            patch.object(postgres_repositories, "transaction", new=fake_transaction),
            patch.object(
                postgres_repositories,
                "_add_message_record",
                new=fake_add_message_record,
            ),
            patch.object(postgres_repositories, "_add_message_attachments"),
            patch.object(postgres_repositories, "_add_context_notes"),
        ):
            postgres_repositories.add_chat_turn(
                user_id="user-a",
                conversation_id="conv-a",
                user_message="你好",
                assistant_reply="在呢",
                conversation_channel="wechat",
            )

        self.assertEqual(len(captured), 2)
        user_call, assistant_call = captured
        self.assertEqual(user_call["producer"], "inbound")
        self.assertEqual(user_call["conversation_channel"], "wechat")
        self.assertEqual(assistant_call["producer"], "agent")
        self.assertEqual(assistant_call["conversation_channel"], "wechat")
        self.assertEqual(assistant_call["in_reply_to_message_id"], 10)

    def test_internal_note_requires_explicit_producer(self):
        from features.chat.public import record_internal_assistant_note

        with self.assertRaises(TypeError):
            record_internal_assistant_note(
                user_id="user-a",
                conversation_id="conv-a",
                content="内部留痕",
            )


class InboundMessageIdempotencyTests(unittest.TestCase):
    def test_existing_channel_event_returns_existing_message_without_insert(self):
        from contextlib import contextmanager
        from unittest.mock import MagicMock

        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {
            "id": 41,
            "conversation_id": "conv-old",
            "role": "user",
            "content": "看图",
        }
        conn.cursor.return_value.__enter__.return_value = cursor

        @contextmanager
        def fake_transaction():
            yield conn

        with (
            patch.object(postgres_repositories, "transaction", new=fake_transaction),
            patch.object(postgres_repositories, "_add_message_record") as add_record,
            patch.object(postgres_repositories, "_add_message_attachments") as add_attachments,
        ):
            result = postgres_repositories.add_inbound_message(
                user_id="user-a",
                conversation_id="conv-new",
                message="看图",
                conversation_channel="wechat",
                client_message_id="event-1",
            )

        self.assertEqual(result, (41, "conv-old", False))
        add_record.assert_not_called()
        add_attachments.assert_not_called()

    def test_new_channel_event_inserts_once_and_returns_created_flag(self):
        from contextlib import contextmanager
        from unittest.mock import MagicMock

        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        conn.cursor.return_value.__enter__.return_value = cursor

        @contextmanager
        def fake_transaction():
            yield conn

        with (
            patch.object(postgres_repositories, "transaction", new=fake_transaction),
            patch.object(
                postgres_repositories,
                "_add_message_record",
                return_value=(77, "msg_77"),
            ) as add_record,
            patch.object(postgres_repositories, "_add_message_attachments") as add_attachments,
        ):
            result = postgres_repositories.add_inbound_message(
                user_id="user-a",
                conversation_id="conv-a",
                message="看图",
                conversation_channel="wechat",
                client_message_id="event-2",
            )

        self.assertEqual(result, (77, "conv-a", True))
        self.assertEqual(add_record.call_args.kwargs["client_message_id"], "event-2")
        add_attachments.assert_called_once()

    def test_reused_client_id_with_different_content_is_rejected(self):
        from contextlib import contextmanager
        from unittest.mock import MagicMock

        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {
            "id": 41,
            "conversation_id": "conv-a",
            "role": "user",
            "content": "原始内容",
        }
        conn.cursor.return_value.__enter__.return_value = cursor

        @contextmanager
        def fake_transaction():
            yield conn

        with patch.object(postgres_repositories, "transaction", new=fake_transaction):
            with self.assertRaises(ValueError):
                postgres_repositories.add_inbound_message(
                    user_id="user-a",
                    conversation_id="conv-a",
                    message="不同内容",
                    conversation_channel="wechat",
                    client_message_id="event-3",
                )

    def test_existing_channel_event_requires_same_attachments(self):
        from contextlib import contextmanager
        from unittest.mock import MagicMock

        from features.agent.domain.entities import ContentPart
        from features.chat.domain.entities import InboundEventConflictError

        conn = MagicMock()
        cursor = MagicMock()
        cursor.fetchone.return_value = {
            "id": 41,
            "message_id": "msg_41",
            "conversation_id": "conv-a",
            "role": "user",
            "content": "看图",
            "message_type": "text",
        }
        conn.cursor.return_value.__enter__.return_value = cursor

        @contextmanager
        def fake_transaction():
            yield conn

        stored_attachment = {
            "type": "image",
            "resource_id": "",
            "position": 0,
            "metadata": {"url": "data:image/png;base64,AAAA"},
        }
        with (
            patch.object(postgres_repositories, "transaction", new=fake_transaction),
            patch.object(
                postgres_repositories,
                "_load_message_attachments",
                return_value={"msg_41": (stored_attachment,)},
            ),
        ):
            same = postgres_repositories.add_inbound_message(
                user_id="user-a",
                conversation_id="conv-a",
                message="看图",
                content_parts=(
                    ContentPart(type="image", url="data:image/png;base64,AAAA"),
                ),
                conversation_channel="wechat",
                client_message_id="event-4",
            )
            self.assertEqual(same, (41, "conv-a", False))
            with self.assertRaises(InboundEventConflictError) as raised:
                postgres_repositories.add_inbound_message(
                    user_id="user-a",
                    conversation_id="conv-a",
                    message="看图",
                    content_parts=(
                        ContentPart(type="image", url="data:image/gif;base64,BBBB"),
                    ),
                    conversation_channel="wechat",
                    client_message_id="event-4",
                )
            self.assertIn("attachments", str(raised.exception))
            with self.assertRaises(InboundEventConflictError):
                postgres_repositories.add_inbound_message(
                    user_id="user-a",
                    conversation_id="conv-a",
                    message="看图",
                    message_type="image",
                    content_parts=(
                        ContentPart(type="image", url="data:image/png;base64,AAAA"),
                    ),
                    conversation_channel="wechat",
                    client_message_id="event-4",
                )


if __name__ == "__main__":
    unittest.main()
