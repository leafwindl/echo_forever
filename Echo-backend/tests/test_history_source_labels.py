"""Part 2：历史来源标签与 API DTO 字段语义。

覆盖：
- 有对话渠道的消息用渠道标签；
- 自主消息（渠道 NULL）用 producer 标签，不误归到 APP/微信；
- 正文与来源分离；
- DTO 暴露 conversation_channel / producer。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from shared.prompting.history_sources import history_source_label
from features.chat.domain.entities import ChatHistoryMessage
from features.chat.infrastructure.postgres_repositories import (
    _render_timestamped_history,
)
from features.chat.interface.router import _history_message_response


def _row(
    *,
    message_id: str = "msg_1",
    role: str = "user",
    content: str = "你好",
    channel: str | None = "wechat",
    producer: str = "inbound",
) -> dict[str, object]:
    return {
        "message_id": message_id,
        "role": role,
        "content": content,
        "created_at": datetime(2026, 12, 10, 2, 30, tzinfo=UTC),
        "conversation_channel": channel,
        "producer": producer,
    }


class HistorySourceLabelTests(unittest.TestCase):
    def test_app_channel_uses_channel_label(self):
        self.assertEqual(
            history_source_label(_row(channel="app_chat")),
            "主客户端",
        )

    def test_wechat_channel_uses_channel_label(self):
        self.assertEqual(
            history_source_label(_row(channel="wechat")),
            "微信端",
        )

    def test_device_voice_uses_chinese_label(self):
        self.assertEqual(
            history_source_label(_row(channel="device_voice")),
            "设备",
        )

    def test_autonomous_bili_message_uses_producer_label(self):
        label = history_source_label(
            _row(role="assistant", channel=None, producer="bili_worker")
        )
        self.assertEqual(label, "B站自主")

    def test_autonomous_presence_message_uses_producer_label(self):
        label = history_source_label(
            _row(role="assistant", channel=None, producer="presence")
        )
        self.assertEqual(label, "主动活动")

    def test_autonomous_message_never_falls_back_to_app_channel(self):
        label = history_source_label(
            _row(role="assistant", channel=None, producer="proactive")
        )
        self.assertNotIn("主客户端", label)
        self.assertEqual(label, "主动消息")


class HistoryRenderTests(unittest.TestCase):
    def test_render_separates_channel_label(self):
        rendered = _render_timestamped_history([_row()], "Asia/Shanghai")

        self.assertEqual(len(rendered), 1)
        self.assertEqual(rendered[0]["content"], "你好")
        self.assertEqual(rendered[0]["role"], "user")

    def test_render_keeps_autonomous_message_out_of_channels(self):
        rendered = _render_timestamped_history(
            [_row(role="assistant", channel=None, producer="bili_worker", content="刚刷到")],
            "Asia/Shanghai",
        )

        self.assertEqual(rendered[0]["content"], "刚刷到")
        self.assertEqual(rendered[0]["producer"], "bili_worker")

    def test_only_clean_agent_history(self):
        text = "来自主客户端：来自微信端：你好"
        rows = [_row(content=text), _row(role="assistant", producer="agent", content=text)]
        history = _render_timestamped_history(rows, "Asia/Shanghai")
        self.assertEqual([m["content"] for m in history], [text, "你好"])
        self.assertEqual(history_source_label(_row(channel="untrusted")), "未知")

    def test_render_without_any_source_leaves_content(self):
        row = _row()
        row["conversation_channel"] = None
        row["producer"] = ""

        rendered = _render_timestamped_history([row], "Asia/Shanghai")

        self.assertEqual(rendered[0]["content"], "你好")


class HistoryResponseTests(unittest.TestCase):
    def test_response_exposes_channel_and_producer(self):
        message = ChatHistoryMessage(
            message_id=1,
            role="assistant",
            message_type="text",
            content="刚刷到",
            content_parts=(),
            created_at=datetime(2026, 12, 10, 2, 30, tzinfo=UTC),
            conversation_channel=None,
            producer="bili_worker",
        )

        response = _history_message_response(message)

        self.assertIsNone(response.conversation_channel)
        self.assertEqual(response.producer, "bili_worker")

    def test_response_keeps_channel_for_reply(self):
        message = ChatHistoryMessage(
            message_id=2,
            role="assistant",
            message_type="text",
            content="在呢",
            content_parts=(),
            created_at=datetime(2026, 12, 10, 2, 31, tzinfo=UTC),
            conversation_channel="wechat",
            producer="agent",
        )

        response = _history_message_response(message)

        self.assertEqual(response.conversation_channel, "wechat")
        self.assertEqual(response.producer, "agent")


class LoadBatchQueryTests(unittest.TestCase):
    """Worker 领取批次时，SQL 必须取到行映射器需要的列。"""

    def test_batch_query_selects_new_columns(self):
        captured: list[str] = []

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, *_args):
                captured.append(query)

            def fetchall(self):
                return []

            def fetchone(self):
                return None

        class _Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def cursor(self):
                return _Cursor()

        from features.chat.domain.entities import ChatTurnJob, ChatTurnStatus
        from features.chat.infrastructure import async_postgres_repository as async_repo

        turn = ChatTurnJob(
            turn_id="turn_1",
            user_id="user-a",
            conversation_id="conv-a",
            status=ChatTurnStatus.RUNNING,
            input_first_message_id=1,
            input_last_message_id=1,
            message_count=1,
            character_count=2,
            attempt_count=0,
            max_attempts=3,
        )

        with patch.object(async_repo, "get_connection", new=lambda: _Connection()):
            async_repo.PostgresAsyncChatRepository().load_batch(turn)

        join_query = next(query for query in captured if "FROM chat_messages" in query)
        self.assertIn("conversation_channel", join_query)
        self.assertIn("producer", join_query)


class RealtimePayloadTests(unittest.TestCase):
    """实时推送与重连补历史的字段必须一致。"""

    def test_reply_group_payload_includes_source_fields(self):
        from features.chat.application.deliver_replies import reply_group_payload
        from features.chat.domain.entities import (
            ChatDeliveryPresentation,
            ChatReplyGroup,
        )

        message = ChatHistoryMessage(
            message_id=1,
            role="assistant",
            message_type="text",
            content="刚刷到",
            content_parts=(),
            created_at=datetime(2026, 12, 10, 2, 30, tzinfo=UTC),
            conversation_channel=None,
            producer="bili_worker",
        )
        group = ChatReplyGroup(
            turn_id="turn_1",
            reply_group_id="group_1",
            conversation_id="conv-a",
            messages=(message,),
            presentation=ChatDeliveryPresentation(
                agent_elapsed_ms=0,
                initial_delay_ms=0,
                message_delays_ms=(0,),
            ),
        )

        payload = reply_group_payload(group)

        self.assertIsNone(payload["messages"][0]["conversation_channel"])
        self.assertEqual(payload["messages"][0]["producer"], "bili_worker")


if __name__ == "__main__":
    unittest.main()
