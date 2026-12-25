"""Part 4：跨渠道历史记录集成测试。

产品场景：
- 同一用户在不同渠道留下消息，历史渲染要能区分发生地；
- 自主消息（B 站、主动活动）不属于任何对话渠道；
- 按渠道过滤时排除自主消息，默认查询仍能看到它们；
- 摘要里的来源 ID 能直接用于按 ID 回查原消息。

这里把「查询 → 行映射 → 渲染」串起来验证，数据库用可路由的假游标代替。
"""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from features.chat.infrastructure import postgres_repositories as repo
from features.chat.infrastructure.conversation_summary import _extract_summary_ids

HISTORY_SQL_MARKER = "FROM chat_messages"


def _row(
    *,
    message_id: str,
    role: str,
    content: str,
    channel: str | None,
    producer: str,
    second: int = 0,
) -> dict[str, object]:
    return {
        "message_id": message_id,
        "role": role,
        "content": content,
        "created_at": datetime(2026, 12, 10, 2, 30, second, tzinfo=UTC),
        "conversation_channel": channel,
        "producer": producer,
    }


class _RoutingCursor:
    """按 SQL 内容返回数据，区分历史查询和附件查询。"""

    def __init__(self, history_rows):
        self.history_rows = list(history_rows)
        self.calls: list[tuple[str, tuple | None]] = []
        self._current = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self._current = query
        self.calls.append((query, params))

    def fetchall(self):
        if "FROM chat_message_attachments" in self._current:
            return []
        return self.history_rows


class _RoutingConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


def _run_history(rows, **kwargs):
    cursor = _RoutingCursor(rows)
    connection = _RoutingConnection(cursor)
    with patch.object(repo, "get_connection", new=lambda: connection):
        rendered = repo.get_history("user-a", timezone_name="Asia/Shanghai", **kwargs)
    history_calls = [call for call in cursor.calls if HISTORY_SQL_MARKER in call[0]]
    return rendered, history_calls


class CrossChannelHistoryTests(unittest.TestCase):
    def _mixed_rows(self):
        return [
            _row(
                message_id="msg_w1",
                role="user",
                content="微信里的研究问题",
                channel="wechat",
                producer="inbound",
                second=1,
            ),
            _row(
                message_id="msg_w2",
                role="assistant",
                content="微信里的回复",
                channel="wechat",
                producer="agent",
                second=2,
            ),
            _row(
                message_id="msg_a1",
                role="user",
                content="APP 里的追问",
                channel="app_chat",
                producer="inbound",
                second=3,
            ),
            _row(
                message_id="msg_b1",
                role="assistant",
                content="B 站刷到的视频",
                channel=None,
                producer="bili_worker",
                second=4,
            ),
        ]

    def test_renders_each_message_with_its_own_origin(self):
        rendered, _ = _run_history(self._mixed_rows())

        self.assertEqual(
            {m["content"]: m["conversation_channel"] for m in rendered},
            {
                "微信里的研究问题": "wechat",
                "微信里的回复": "wechat",
                "APP 里的追问": "app_chat",
                "B 站刷到的视频": "",
            },
        )
        contents = [message["content"] for message in rendered]
        self.assertIn("微信里的研究问题", contents)
        self.assertIn("微信里的回复", contents)
        self.assertIn("APP 里的追问", contents)
        self.assertIn("B 站刷到的视频", contents)

    def test_autonomous_message_is_not_attributed_to_app(self):
        rendered, _ = _run_history(self._mixed_rows())

        bili = next(m for m in rendered if "B 站刷到的视频" in m["content"])
        self.assertNotIn("主客户端", bili["content"])
        self.assertNotIn("微信端", bili["content"])

    def test_default_query_keeps_all_channels(self):
        rendered, calls = _run_history(self._mixed_rows())

        query, _ = calls[0]
        self.assertNotIn("conversation_channel = %s", query)
        self.assertEqual(len(rendered), 4)

    def test_channel_filter_is_pushed_into_sql(self):
        rendered, calls = _run_history(self._mixed_rows(), channel="wechat")

        query, params = calls[0]
        self.assertIn("conversation_channel = %s", query)
        self.assertIn("wechat", params)
        # 假游标不模拟过滤，这里只验证过滤被下推到 SQL 且参数正确。
        self.assertEqual(len(rendered), 4)

    def test_channel_filter_combines_with_cursor(self):
        _, calls = _run_history(
            self._mixed_rows(),
            channel="app_chat",
            before_message_id=42,
        )

        query, params = calls[0]
        self.assertIn("AND id < %s", query)
        self.assertIn("conversation_channel = %s", query)
        self.assertIn("app_chat", params)
        self.assertIn(42, params)


class SummaryLookupChainTests(unittest.TestCase):
    """摘要保存的引用必须能直接作为按 ID 回查的入参。"""

    def test_summary_ids_use_stable_message_id_format(self):
        summary = (
            "[USER_FACTS]\n"
            "- source_message_id=msg_abc123 | 用户在微信聊过研究计划\n"
            "[/USER_FACTS]"
        )

        ids = _extract_summary_ids(summary)

        self.assertEqual(ids, {"msg_abc123"})
        # 与 chat_messages.message_id 的取值格式一致，可直接用于回查。
        self.assertRegex(next(iter(ids)), r"^msg_[A-Za-z0-9]+$")

    def test_lookup_query_uses_stable_id_and_owner(self):
        captured: dict[str, object] = {}

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                captured.setdefault("query", query)
                captured.setdefault("params", params)

            def fetchone(self):
                return None

        class _Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def cursor(self):
                return _Cursor()

        with patch.object(repo, "get_connection", new=lambda: _Connection()):
            result = repo.get_message_by_id("user-a", "msg_abc123")

        self.assertIsNone(result)
        self.assertIn("message_id = %s", captured["query"])
        self.assertIn("user_id = %s", captured["query"])
        self.assertEqual(captured["params"], ("user-a", "msg_abc123"))


if __name__ == "__main__":
    unittest.main()
