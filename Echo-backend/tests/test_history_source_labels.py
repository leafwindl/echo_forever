"""Part 2：历史来源标签与 API DTO 字段语义。

覆盖：
- 有对话渠道的消息用渠道标签；
- 自主消息（渠道 NULL）用 producer 标签，不误归到 APP/微信；
- 渲染结果带标签；
- DTO 暴露 conversation_channel / producer。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from features.chat.domain.entities import ChatHistoryMessage
from features.chat.infrastructure.postgres_repositories import (
    _history_source_label,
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
            _history_source_label(_row(channel="app_chat")),
            "主客户端",
        )

    def test_wechat_channel_uses_channel_label(self):
        self.assertEqual(
            _history_source_label(_row(channel="wechat")),
            "微信端",
        )

    def test_device_voice_keeps_its_channel_name(self):
        self.assertEqual(
            _history_source_label(_row(channel="device_voice")),
            "device_voice",
        )

    def test_autonomous_bili_message_uses_producer_label(self):
        label = _history_source_label(
            _row(role="assistant", channel=None, producer="bili_worker")
        )
        self.assertEqual(label, "B站自主")

    def test_autonomous_presence_message_uses_producer_label(self):
        label = _history_source_label(
            _row(role="assistant", channel=None, producer="presence")
        )
        self.assertEqual(label, "主动活动")

    def test_autonomous_message_never_falls_back_to_app_channel(self):
        label = _history_source_label(
            _row(role="assistant", channel=None, producer="proactive")
        )
        self.assertNotIn("主客户端", label)
        self.assertEqual(label, "主动消息")


class HistoryRenderTests(unittest.TestCase):
    def test_render_prefixes_channel_label(self):
        rendered = _render_timestamped_history([_row()], "Asia/Shanghai")

        self.assertEqual(len(rendered), 1)
        self.assertEqual(rendered[0]["content"], "[微信端] 你好")
        self.assertEqual(rendered[0]["role"], "user")

    def test_render_keeps_autonomous_message_out_of_channels(self):
        rendered = _render_timestamped_history(
            [_row(role="assistant", channel=None, producer="bili_worker", content="刚刷到")],
            "Asia/Shanghai",
        )

        self.assertTrue(rendered[0]["content"].startswith("[B站自主]"))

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


if __name__ == "__main__":
    unittest.main()
