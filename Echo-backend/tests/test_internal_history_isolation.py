# ruff: noqa: ARG002
"""A6：模型历史装配默认排除 visibility='internal' 的回归测试。

覆盖：
- get_history 两个 SQL 分支都在 LIMIT 之前排除 internal，main_chat/wechat_history 照常进入；
- 渠道过滤、游标、删除状态、排序、数量与附件装配行为不变；
- 内部动作留痕走独立系统事实通道，不混进对话历史；
- 其他消费者（get_conversation_messages 等）仍可读取内部记录，DB 记录不被删除；
- 隔离 PostgreSQL 集成测试（未设置 ECHO_A1_TEST_DATABASE_URL 时 skip）。
"""

from __future__ import annotations

import asyncio
import os
import unittest
import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import psycopg

import db.postgres_connection as postgres_connection
from db.postgres_schema import init_db
from features.chat.infrastructure import context_builder
from features.chat.infrastructure import postgres_repositories as repo

NOW = datetime(2026, 12, 15, 2, 0, 0, tzinfo=UTC)
TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")


def _row(
    *,
    id: int,
    message_id: str,
    role: str,
    content: str,
    visibility: str = "main_chat",
    channel: str | None = None,
    producer: str = "agent",
    status: str = "active",
    conversation_id: str = "conv-a",
    user_id: str = "user-a",
    second: int = 0,
) -> dict[str, object]:
    return {
        "id": id,
        "message_id": message_id,
        "user_id": user_id,
        "conversation_id": conversation_id,
        "role": role,
        "content": content,
        "visibility": visibility,
        "status": status,
        "conversation_channel": channel,
        "producer": producer,
        "created_at": NOW.replace(second=second),
    }


def _attachment(
    *,
    message_id: str,
    attachment_type: str,
    metadata: dict[str, object],
    position: int = 0,
    user_id: str = "user-a",
) -> dict[str, object]:
    return {
        "message_id": message_id,
        "user_id": user_id,
        "attachment_type": attachment_type,
        "resource_id": "",
        "position": position,
        "metadata": metadata,
        "sticker_owned_id": None,
        "sticker_source": None,
        "sticker_storage_key": None,
        "sticker_public_url": None,
    }


def _mixed_rows() -> list[dict[str, object]]:
    return [
        _row(
            id=1,
            message_id="msg_main_1",
            role="user",
            content="第一条主对话",
            channel="app_chat",
            producer="inbound",
            second=1,
        ),
        _row(
            id=2,
            message_id="msg_internal_1",
            role="assistant",
            content="内部候选：不应冒充历史",
            channel=None,
            producer="bili_worker",
            visibility="internal",
            second=2,
        ),
        _row(
            id=3,
            message_id="msg_main_2",
            role="assistant",
            content="第二条主对话",
            channel="wechat",
            second=3,
        ),
        _row(
            id=4,
            message_id="msg_internal_2",
            role="assistant",
            content="内部动作：也不应出现",
            channel=None,
            producer="presence",
            visibility="internal",
            second=4,
        ),
        _row(
            id=5,
            message_id="msg_wechat_hist",
            role="user",
            content="微信历史导入",
            channel="wechat",
            producer="inbound",
            visibility="wechat_history",
            second=5,
        ),
        _row(
            id=6,
            message_id="msg_deleted",
            role="user",
            content="已删除主对话",
            channel="app_chat",
            producer="inbound",
            status="deleted",
            second=6,
        ),
    ]


class _Connection:
    def __init__(self, cursor: _RoutingHistoryCursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class _RoutingHistoryCursor:
    """按当前 SQL 文本做最小语义模拟：过滤 → 排序 → LIMIT。

    只有 SQL 真带上了对应条件，数据才会被过滤；漏写过滤条件时用例会直接失败。
    """

    def __init__(self, rows, attachments=None):
        self._rows = list(rows)
        self._attachments = list(attachments or [])
        self.calls: list[tuple[str, object]] = []
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self._last = query
        self.calls.append((query, params))

    def fetchall(self):
        query = self._last
        params = list(self.calls[-1][1] or ())
        if "FROM chat_message_attachments" in query:
            clean_ids = list(params[1])
            return [
                row
                for row in self._attachments
                if row["user_id"] == params[0]
                and row["message_id"] in clean_ids
            ]

        internal_only = "AND visibility = 'internal'" in query
        excludes_internal = "AND visibility <> 'internal'" in query
        if internal_only:
            user_id, conversation_id, after = params[0], params[1], params[2]
            idx = 3
        elif "AND conversation_id = %s" in query:
            user_id, conversation_id, after = params[0], params[1], params[2]
            idx = 3
        else:
            user_id, conversation_id, after = params[0], None, params[1]
            idx = 2
        before = None
        if "AND id < %s" in query:
            before = params[idx]
            idx += 1
        channel = None
        if "conversation_channel = %s" in query:
            channel = params[idx]
            idx += 1
        excluded_producers: list[str] = []
        if "AND producer <> ALL(%s::text[])" in query:
            excluded_producers = list(params[idx] or ())
            idx += 1
        limit = int(params[idx])

        matched = []
        for row in self._rows:
            if row["user_id"] != user_id:
                continue
            if conversation_id is not None and row["conversation_id"] != conversation_id:
                continue
            if row["id"] <= int(after):
                continue
            if before is not None and row["id"] >= int(before):
                continue
            if "status = 'active'" in query and row["status"] != "active":
                continue
            if internal_only and row["visibility"] != "internal":
                continue
            if excludes_internal and row["visibility"] == "internal":
                continue
            if channel is not None and row["conversation_channel"] != channel:
                continue
            if excluded_producers and str(row.get("producer") or "") in excluded_producers:
                continue
            matched.append(row)
        # SQL 是 ORDER BY id DESC LIMIT，Python 侧再 reverse；这里模拟 SQL 的输出顺序。
        matched.sort(key=lambda row: row["id"], reverse=True)
        return matched[:limit]


def _run_history(rows, attachments=None, **kwargs):
    cursor = _RoutingHistoryCursor(rows, attachments)
    connection = _Connection(cursor)
    with patch.object(repo, "get_connection", new=lambda: connection):
        rendered = repo.get_history("user-a", timezone_name="Asia/Shanghai", **kwargs)
    return rendered, cursor


def _run_internal_notes(rows, **kwargs):
    cursor = _RoutingHistoryCursor(rows)
    connection = _Connection(cursor)
    with patch.object(repo, "get_connection", new=lambda: connection):
        notes = repo.get_internal_context_notes(
            "user-a",
            kwargs.pop("conversation_id", "conv-a"),
            timezone_name="Asia/Shanghai",
            **kwargs,
        )
    return notes, cursor


class HistoryVisibilityTests(unittest.TestCase):
    def test_history_excludes_internal_before_limit_without_conversation(self):
        rows = _mixed_rows()
        rendered, cursor = _run_history(rows, limit=3)
        query, params = cursor.calls[0]
        self.assertIn("FROM chat_messages", query)
        self.assertIn("AND visibility <> 'internal'", query)
        self.assertNotIn("AND conversation_id = %s", query)
        self.assertEqual(
            [m["content"] for m in rendered],
            [
                "来自主客户端：第一条主对话",
                "来自微信端：第二条主对话",
                "来自微信端：微信历史导入",
            ],
        )
        self.assertEqual([m["role"] for m in rendered], ["user", "assistant", "user"])
        self.assertEqual(params, ["user-a", 0, 3])
        for message in rendered:
            self.assertNotIn("内部候选", message["content"])
            self.assertNotIn("内部动作", message["content"])
            self.assertNotIn("已删除主对话", message["content"])

    def test_history_excludes_internal_before_limit_with_conversation(self):
        rows = _mixed_rows()
        rendered, cursor = _run_history(rows, conversation_id="conv-a", limit=2)
        query, params = cursor.calls[0]
        self.assertIn("AND visibility <> 'internal'", query)
        self.assertIn("AND conversation_id = %s", query)
        self.assertEqual(
            [m["content"] for m in rendered],
            ["来自微信端：第二条主对话", "来自微信端：微信历史导入"],
        )
        self.assertEqual(params, ["user-a", "conv-a", 0, 2])

    def test_channel_cursor_and_status_filters_stay_intact(self):
        rows = _mixed_rows()
        rendered, cursor = _run_history(rows, channel="wechat", limit=5)
        query, params = cursor.calls[0]
        self.assertIn("AND visibility <> 'internal'", query)
        self.assertIn("AND conversation_channel = %s", query)
        self.assertEqual(
            [m["content"] for m in rendered],
            ["来自微信端：第二条主对话", "来自微信端：微信历史导入"],
        )
        self.assertEqual(params, ["user-a", 0, "wechat", 5])

        rendered, cursor = _run_history(rows, before_message_id=4, limit=5)
        query, params = cursor.calls[0]
        self.assertIn("AND visibility <> 'internal'", query)
        self.assertIn("AND id < %s", query)
        self.assertEqual(
            [m["content"] for m in rendered],
            ["来自主客户端：第一条主对话", "来自微信端：第二条主对话"],
        )
        self.assertEqual(params, ["user-a", 0, 4, 5])

    def test_attachments_only_loaded_for_visible_rows(self):
        rows = _mixed_rows()
        attachments = [
            _attachment(
                message_id="msg_main_2",
                attachment_type="context_note",
                metadata={"text": "可见来源事实"},
            ),
            _attachment(
                message_id="msg_wechat_hist",
                attachment_type="source",
                metadata={"title": "来源A", "url": "https://example.test/a"},
            ),
            _attachment(
                message_id="msg_internal_2",
                attachment_type="context_note",
                metadata={"text": "内部附件泄露"},
            ),
        ]
        rendered, cursor = _run_history(rows, attachments=attachments, limit=10)
        self.assertEqual(len(rendered), 3)
        self.assertTrue(any("[事实] 可见来源事实" in m["content"] for m in rendered))
        self.assertTrue(
            any("[来源] 来源A https://example.test/a" in m["content"] for m in rendered)
        )
        for message in rendered:
            self.assertNotIn("内部附件泄露", message["content"])
            self.assertNotIn("内部候选", message["content"])
        attachment_call = next(
            call for call in cursor.calls if "FROM chat_message_attachments" in call[0]
        )
        self.assertEqual(
            set(attachment_call[1][1]),
            {"msg_main_1", "msg_main_2", "msg_wechat_hist"},
        )


class InternalContextNotesReaderTests(unittest.TestCase):
    def test_only_internal_records_are_returned_in_ascending_order(self):
        notes, cursor = _run_internal_notes(_mixed_rows())
        query, params = cursor.calls[0]
        self.assertIn("AND visibility = 'internal'", query)
        self.assertIn("AND producer <> ALL(%s::text[])", query)
        self.assertIn("AND conversation_id = %s", query)
        self.assertEqual(params[-2], ["bili_worker"])
        self.assertEqual(
            [n["content"] for n in notes],
            ["内部动作：也不应出现"],
        )
        self.assertEqual([n["producer"] for n in notes], ["presence"])
        self.assertEqual(
            [n["local_time"] for n in notes],
            ["2026-12-15T10:00:04+08:00"],
        )
        for note in notes:
            self.assertNotIn("内部候选", note["content"])

    def test_limit_and_cursors_apply_to_internal_records(self):
        rows = _mixed_rows()
        notes, _cursor = _run_internal_notes(rows, limit=1)
        self.assertEqual([n["content"] for n in notes], ["内部动作：也不应出现"])
        notes, _cursor = _run_internal_notes(rows, before_message_id=4, limit=5)
        self.assertEqual([n["content"] for n in notes], [])
        notes, _cursor = _run_internal_notes(rows, after_message_id=3, limit=5)
        self.assertEqual([n["content"] for n in notes], ["内部动作：也不应出现"])

    def test_empty_conversation_id_skips_query(self):
        with patch.object(
            repo,
            "get_connection",
            side_effect=AssertionError("no query expected"),
        ):
            self.assertEqual(repo.get_internal_context_notes("user-a", "  "), [])


class InternalContextRenderingTests(unittest.TestCase):
    def test_render_helper_empty_inputs(self):
        self.assertEqual(context_builder._render_internal_context_notes([]), "")
        self.assertEqual(
            context_builder._render_internal_context_notes(
                [{"content": "   ", "local_time": "2026-12-15T10:00:02+08:00"}]
            ),
            "",
        )

    def test_render_helper_marks_facts_as_non_dialogue(self):
        text = context_builder._render_internal_context_notes(
            [{"content": "内部候选", "local_time": "2026-12-15T10:00:02+08:00"}]
        )
        self.assertIn("不是 Echo 对用户发送或说过的话", text)
        self.assertIn("不要当作历史对话复述", text)
        self.assertIn("[2026-12-15T10:00:02+08:00] 内部候选", text)

    def test_render_helper_skips_external_source_producers(self):
        text = context_builder._render_internal_context_notes(
            [
                {
                    "content": "刚刷到的B站候选：\n- 外部标题（frame: 1，url: https://example.test/bili）",
                    "local_time": "2026-12-15T10:00:02+08:00",
                    "producer": "bili_worker",
                },
                {
                    "content": "做了巡查，没有更多细节。",
                    "local_time": "2026-12-15T10:00:04+08:00",
                    "producer": "presence",
                },
            ]
        )
        self.assertNotIn("B站候选", text)
        self.assertNotIn("外部标题", text)
        self.assertIn("做了巡查，没有更多细节。", text)


class BuildContextInternalChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_builder_puts_internal_notes_in_system_channel_not_history(self):
        history = [
            {
                "role": "user",
                "content": "[主客户端] 第一条主对话",
                "local_time": "2026-12-15T10:00:01+08:00",
            },
            {
                "role": "assistant",
                "content": "[微信端] 第二条主对话",
                "local_time": "2026-12-15T10:00:03+08:00",
            },
        ]
        internal_notes = [
            {
                "content": "内部候选：不应冒充历史",
                "local_time": "2026-12-15T10:00:02+08:00",
                "producer": "presence",
            },
            {
                "content": "刚刷到的B站候选：\n- 外部标题（frame: 1，url: https://example.test/bili）",
                "local_time": "2026-12-15T10:00:03+08:00",
                "producer": "bili_worker",
            },
        ]
        captured: dict[str, object] = {}

        async def fake_memories(user_id, user_message):
            return [], "fallback_importance"

        def fake_get_history(*args, **kwargs):
            captured["history_args"] = (args, kwargs)
            return [dict(message) for message in history]

        def fake_get_internal_notes(*args, **kwargs):
            captured["internal_args"] = (args, kwargs)
            return [dict(note) for note in internal_notes]

        with (
            patch.object(
                context_builder, "_load_long_term_memories", new=fake_memories
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_user_timezone",
                new=lambda user_id, fallback: "Asia/Shanghai",
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_conversation_summary",
                new=lambda user_id, conversation_id: {
                    "summary": "",
                    "summary_message_id": 0,
                },
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_history",
                new=fake_get_history,
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_internal_context_notes",
                new=fake_get_internal_notes,
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_conversation_timing",
                new=lambda *args, **kwargs: None,
            ),
            patch.object(context_builder, "get_persona", new=lambda user_id: None),
            patch.object(context_builder, "get_user_profile", new=lambda user_id: None),
            patch.object(
                context_builder,
                "get_relationship_context",
                new=lambda **kwargs: None,
            ),
        ):
            context = await context_builder.build_chat_context(
                user_id="user-a",
                user_message="现在呢",
                conversation_id="conv-a",
                history_before_message_id=42,
            )

        self.assertEqual(
            [m["content"] for m in context.history_messages],
            ["[主客户端] 第一条主对话", "[微信端] 第二条主对话"],
        )
        for message in context.history_messages:
            self.assertNotIn("内部候选：不应冒充历史", message["content"])

        internal_messages = [
            m
            for m in context.messages
            if m.get("role") == "system"
            and "内部候选：不应冒充历史" in str(m.get("content") or "")
        ]
        self.assertEqual(len(internal_messages), 1)
        internal_content = str(internal_messages[0]["content"])
        self.assertTrue(
            internal_content.startswith(context_builder.INTERNAL_CONTEXT_NOTES_GUIDANCE)
        )
        self.assertIn("[2026-12-15T10:00:02+08:00] 内部候选：不应冒充历史", internal_content)

        internal_index = context.messages.index(internal_messages[0])
        for message in context.messages:
            self.assertNotIn("B站候选", str(message.get("content") or ""))
            self.assertNotIn("外部标题", str(message.get("content") or ""))
        first_history_index = next(
            index
            for index, message in enumerate(context.messages)
            if message.get("content") == "[主客户端] 第一条主对话"
        )
        self.assertLess(internal_index, first_history_index)

        history_args, history_kwargs = captured["history_args"]
        internal_args, internal_kwargs = captured["internal_args"]
        self.assertEqual(history_kwargs["conversation_id"], "conv-a")
        self.assertEqual(internal_args[0], history_args[0])
        self.assertEqual(internal_args[1], "conv-a")
        self.assertEqual(
            internal_kwargs["after_message_id"], history_kwargs["after_message_id"]
        )
        self.assertEqual(
            internal_kwargs["before_message_id"], history_kwargs["before_message_id"]
        )

    async def test_context_builder_skips_internal_notes_when_memory_disabled(self):
        async def fake_memories(user_id, user_message):
            return [], "fallback_importance"

        with (
            patch.object(
                context_builder, "_load_long_term_memories", new=fake_memories
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_user_timezone",
                new=lambda user_id, fallback: "Asia/Shanghai",
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_history",
                new=lambda *args, **kwargs: [],
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_internal_context_notes",
                side_effect=AssertionError("internal notes must not be read"),
            ),
            patch.object(context_builder, "get_persona", new=lambda user_id: None),
            patch.object(context_builder, "get_user_profile", new=lambda user_id: None),
            patch.object(
                context_builder,
                "get_relationship_context",
                new=lambda **kwargs: None,
            ),
        ):
            context = await context_builder.build_chat_context(
                user_id="user-a",
                user_message="现在呢",
                conversation_id="conv-a",
                memory_enabled=False,
            )
        self.assertEqual(context.history_messages, [])
        for message in context.messages:
            self.assertNotIn("内部动作留痕", str(message.get("content") or ""))


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


class InternalHistoryPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_url = os.environ.get(TEST_URL_ENV, "").strip()
        if not cls.admin_url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; integration test skipped")
        if not _dbname_of(cls.admin_url).startswith(ALLOWED_DBNAME_PREFIXES):
            raise unittest.SkipTest(
                f"{TEST_URL_ENV} dbname must start with {ALLOWED_DBNAME_PREFIXES}; "
                "refusing non-isolated database"
            )

    def setUp(self):
        self.dbname = f"a6_test_chat_{uuid.uuid4().hex[:12]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        self._original_get_database_url = postgres_connection.get_database_url
        postgres_connection.get_database_url = lambda: self.url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')
        init_db(self.url)

    def tearDown(self):
        postgres_connection.get_database_url = self._original_get_database_url
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    def _fetch(self, sql: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def test_internal_notes_are_isolated_from_history_and_preserved_in_database(self):
        user_id = "user_a6"
        conversation_id = "conv_a6"
        repo.add_chat_turn(
            user_id=user_id,
            conversation_id=conversation_id,
            user_message="第一条用户消息",
            assistant_reply="第一条助手回复",
        )
        repo.add_internal_assistant_note(
            user_id=user_id,
            conversation_id=conversation_id,
            content="刚刷到的B站候选：- 视频A",
            producer="bili_worker",
        )
        repo.add_internal_assistant_note(
            user_id=user_id,
            conversation_id=conversation_id,
            content="做了巡查，没有更多细节。",
            producer="presence",
        )
        repo.add_chat_turn(
            user_id=user_id,
            conversation_id=conversation_id,
            user_message="第二条用户消息",
            assistant_reply="第二条助手回复",
            conversation_channel="wechat",
        )

        # 有 conversation_id 的分支：internal 不冒充历史，四类可见消息按时间升序返回。
        history = repo.get_history(user_id, limit=20, conversation_id=conversation_id)
        contents = [m["content"] for m in history]
        self.assertEqual(len(contents), 4)
        self.assertEqual(
            [m["role"] for m in history], ["user", "assistant", "user", "assistant"]
        )
        self.assertTrue(contents[0].endswith("第一条用户消息"))
        self.assertTrue(contents[1].endswith("第一条助手回复"))
        self.assertTrue(contents[2].endswith("第二条用户消息"))
        self.assertTrue(contents[3].endswith("第二条助手回复"))
        for content in contents:
            self.assertNotIn("B站候选", content)
            self.assertNotIn("没有更多细节", content)

        # 过滤发生在 LIMIT 之前：最近 2 条可见历史仍是用户+助手，不含 internal。
        limited = repo.get_history(user_id, limit=2, conversation_id=conversation_id)
        self.assertEqual([m["role"] for m in limited], ["user", "assistant"])
        self.assertTrue(limited[0]["content"].endswith("第二条用户消息"))
        self.assertTrue(limited[1]["content"].endswith("第二条助手回复"))

        # 未指定 conversation_id 的默认分支同样排除 internal。
        all_history = repo.get_history(user_id, limit=20)
        self.assertEqual(len(all_history), 4)
        for message in all_history:
            self.assertNotIn("B站候选", message["content"])
            self.assertNotIn("没有更多细节", message["content"])

        # 独立系统事实通道：只返回可信内部动作留痕；外部来源的 B 站候选不进入 system。
        notes = repo.get_internal_context_notes(user_id, conversation_id)
        self.assertEqual([n["content"] for n in notes], ["做了巡查，没有更多细节。"])
        self.assertEqual([n["producer"] for n in notes], ["presence"])
        self.assertTrue(all(n["local_time"] for n in notes))

        # DB 中的 internal 记录未被删除/修改。
        rows = self._fetch(
            """
            SELECT message_id, visibility, status, content
            FROM chat_messages
            WHERE user_id = %s AND visibility = 'internal'
            ORDER BY id
            """,
            (user_id,),
        )
        self.assertEqual(len(rows), 2)
        self.assertEqual({row[1] for row in rows}, {"internal"})
        self.assertEqual({row[2] for row in rows}, {"active"})

        # 其他消费者合法读取内部记录的行为不变。
        conversation_messages = repo.get_conversation_messages(user_id, conversation_id)
        self.assertEqual(len(conversation_messages), 6)
        self.assertTrue(
            any("刚刷到的B站候选" in str(m["content"]) for m in conversation_messages)
        )
        visible_messages = repo.get_conversation_messages(
            user_id, conversation_id, exclude_internal=True
        )
        self.assertEqual(len(visible_messages), 4)
        for message in visible_messages:
            self.assertNotIn("B站候选", str(message["content"]))
            self.assertNotIn("没有更多细节", str(message["content"]))

        # 摘要来源回查同样排除 internal（内部稳定 ID 不能成为合法引用来源）。
        all_ids = {
            row[0]
            for row in self._fetch(
                "SELECT message_id FROM chat_messages WHERE user_id = %s", (user_id,)
            )
        }
        internal_ids = {row[0] for row in rows}
        owned = repo.filter_owned_message_ids(
            user_id=user_id, conversation_id=conversation_id, message_ids=all_ids
        )
        self.assertEqual(len(owned), 4)
        self.assertEqual(owned & internal_ids, set())

        recent_assistant = repo.list_recent_assistant_contents(user_id, limit=10)
        self.assertIn("做了巡查，没有更多细节。", recent_assistant)
        for row in rows:
            message = repo.get_message_by_id(user_id, str(row[0]))
            self.assertIsNotNone(message)
            self.assertEqual(str(message["content"]), str(row[3]))

    def test_summary_candidates_and_existing_summary_exclude_internal_sources(self):
        from features.chat.infrastructure import conversation_summary

        class _SummaryLLM:
            def __init__(self):
                self.messages = []

            async def chat_completion(self, messages, **options):
                self.messages.append(messages)
                return (
                    "[USER_FACTS]\n"
                    f"- source_message_id={visible_ids[0]} | 用户喜欢主对话里的内容。\n"
                    f"- source_message_id={internal_ids[0]} | 内部候选被采纳。\n"
                    "[/USER_FACTS]\n"
                    "[DORMANT_TOPICS]\n"
                    f"- source_message_id={internal_ids[1]} | 内部留痕被采纳。\n"
                    "[/DORMANT_TOPICS]"
                )

        user_id = "user_a6_summary"
        conversation_id = "conv_a6_summary"
        repo.ensure_conversation(user_id, conversation_id)
        repo.add_chat_turn(
            user_id=user_id,
            conversation_id=conversation_id,
            user_message="第一条可见用户消息",
            assistant_reply="第一条可见助手回复",
        )
        first_id = repo.add_internal_assistant_note(
            user_id=user_id,
            conversation_id=conversation_id,
            content="刚刷到的B站候选：\n- 内部候选不应进摘要",
            producer="bili_worker",
        )
        second_id = repo.add_internal_assistant_note(
            user_id=user_id,
            conversation_id=conversation_id,
            content="内部动作：不应进摘要",
            producer="presence",
        )
        for index in range(2, 5):
            repo.add_chat_turn(
                user_id=user_id,
                conversation_id=conversation_id,
                user_message=f"第{index}条可见用户消息",
                assistant_reply=f"第{index}条可见助手回复",
            )
        all_rows = self._fetch(
            """
            SELECT id, message_id, visibility, role, content
            FROM chat_messages
            WHERE user_id = %s AND conversation_id = %s
            ORDER BY id
            """,
            (user_id, conversation_id),
        )
        visible_ids = [str(row[1]) for row in all_rows if row[2] != "internal"]
        internal_ids = [str(row[1]) for row in all_rows if row[2] == "internal"]
        self.assertEqual(len(visible_ids), 8)
        self.assertEqual(len(internal_ids), 2)
        # 旧摘要里已经引用了两条内部记录 + 一条仍存在的可见记录。
        polluted_summary = (
            "[USER_FACTS]\n"
            f"- source_message_id={internal_ids[0]} | 旧摘要里的B站外部标题。\n"
            f"- source_message_id={internal_ids[1]} | 旧摘要里的内部动作。\n"
            f"- source_message_id={visible_ids[0]} | 旧摘要里的可见事实。\n"
            "[/USER_FACTS]"
        )
        repo.update_conversation_summary(
            user_id=user_id,
            conversation_id=conversation_id,
            summary=polluted_summary,
            summary_message_id=int(all_rows[0][0]),
        )
        provider = _SummaryLLM()
        with (
            patch.object(conversation_summary, "get_llm_provider", return_value=provider),
            patch.object(
                conversation_summary.settings, "conversation_summary_trigger_messages", 3
            ),
            patch.object(
                conversation_summary.settings, "conversation_summary_keep_recent_messages", 0
            ),
            patch.object(conversation_summary.settings, "conversation_summary_temperature", 0.1),
            patch.object(conversation_summary.settings, "conversation_summary_max_tokens", 1200),
        ):
            updated = asyncio.run(
                conversation_summary.maybe_update_conversation_summary(
                    user_id, conversation_id
                )
            )

        self.assertTrue(updated)
        prompt = provider.messages[0][1]["content"]
        self.assertNotIn("旧摘要里的B站外部标题", prompt)
        self.assertNotIn("旧摘要里的内部动作", prompt)
        self.assertIn("旧摘要里的可见事实", prompt)
        self.assertNotIn("内部候选不应进摘要", prompt)
        self.assertNotIn("内部动作：不应进摘要", prompt)
        self.assertIn("第一条可见助手回复", prompt)
        self.assertIn("第4条可见助手回复", prompt)
        self.assertNotIn(internal_ids[0], prompt)
        self.assertNotIn(internal_ids[1], prompt)

        state = repo.get_conversation_summary(user_id, conversation_id)
        stored = str(state["summary"])
        self.assertIn(visible_ids[0], stored)
        self.assertIn("用户喜欢主对话里的内容。", stored)
        self.assertNotIn(internal_ids[0], stored)
        self.assertNotIn(internal_ids[1], stored)
        self.assertNotIn("内部候选被采纳", stored)
        self.assertNotIn("内部留痕被采纳", stored)
        self.assertEqual(int(state["summary_message_id"]), int(all_rows[-1][0]))

        # 数据库中的两条 internal 记录保持原样（摘要只更新 conversations.summary）。
        preserved = self._fetch(
            "SELECT id FROM chat_messages WHERE user_id = %s AND visibility = 'internal' ORDER BY id",
            (user_id,),
        )
        self.assertEqual([row[0] for row in preserved], [first_id, second_id])

    def test_reply_context_sanitizes_polluted_stored_summary_without_advancing_cursor(self):
        from features.chat.infrastructure import conversation_summary

        user_id = "user_a6_reply_summary"
        conversation_id = "conv_a6_reply_summary"
        repo.ensure_conversation(user_id, conversation_id)
        repo.add_chat_turn(
            user_id=user_id,
            conversation_id=conversation_id,
            user_message="在准备考试",
            assistant_reply="需要我帮你整理资料吗",
        )
        repo.add_internal_assistant_note(
            user_id=user_id,
            conversation_id=conversation_id,
            content="内部动作留痕：INTERNAL_RAW_NOTE",
            producer="presence",
        )
        rows = self._fetch(
            """
            SELECT id, message_id, visibility
            FROM chat_messages
            WHERE user_id = %s AND conversation_id = %s
            ORDER BY id
            """,
            (user_id, conversation_id),
        )
        visible_ids = [str(row[1]) for row in rows if row[2] != "internal"]
        internal_ids = [str(row[1]) for row in rows if row[2] == "internal"]
        self.assertEqual(len(visible_ids), 2)
        self.assertEqual(len(internal_ids), 1)
        cursor = int(rows[-1][0])
        polluted_summary = (
            "[USER_FACTS]\n"
            f"- source_message_id={internal_ids[0]} | 旧摘要内部事实 INTERNAL_FACT_MARKER。\n"
            f"- source_message_id={visible_ids[0]} | 旧摘要可见事实 VISIBLE_FACT_MARKER。\n"
            "[/USER_FACTS]"
        )
        repo.update_conversation_summary(
            user_id=user_id,
            conversation_id=conversation_id,
            summary=polluted_summary,
            summary_message_id=cursor,
        )

        # 游标已在已有消息末尾：摘要更新不会触发，已落库旧摘要原文与游标保持不变。
        self.assertFalse(
            asyncio.run(
                conversation_summary.maybe_update_conversation_summary(user_id, conversation_id)
            )
        )
        stored = repo.get_conversation_summary(user_id, conversation_id)
        self.assertEqual(str(stored["summary"]), polluted_summary)
        self.assertEqual(int(stored["summary_message_id"]), cursor)

        async def fake_memories(user_id, user_message):
            return [], "fallback_importance"

        with (
            patch.object(context_builder, "_load_long_term_memories", new=fake_memories),
            patch.object(context_builder, "get_persona", new=lambda user_id: None),
            patch.object(context_builder, "get_user_profile", new=lambda user_id: None),
            patch.object(context_builder, "get_relationship_context", new=lambda **kwargs: None),
        ):
            chat_context = asyncio.run(
                context_builder.build_chat_context(
                    user_id=user_id,
                    user_message="接着说吧",
                    conversation_id=conversation_id,
                )
            )
            proactive_context = asyncio.run(
                context_builder.build_chat_context(
                    user_id=user_id,
                    user_message="主动关心一下",
                    conversation_id=conversation_id,
                    conversation_mode="proactive",
                )
            )

        chat_text = "\n".join(str(message.get("content") or "") for message in chat_context.messages)
        self.assertNotIn("INTERNAL_FACT_MARKER", chat_text)
        self.assertIn("VISIBLE_FACT_MARKER", chat_text)
        self.assertNotIn("INTERNAL_FACT_MARKER", chat_context.conversation_summary)
        self.assertIn("VISIBLE_FACT_MARKER", chat_context.conversation_summary)
        # 内部原始记录（INTERNAL_RAW_NOTE）未被删除或改写。
        preserved = self._fetch(
            "SELECT id FROM chat_messages WHERE user_id = %s AND visibility = 'internal' ORDER BY id",
            (user_id,),
        )
        self.assertEqual(len(preserved), 1)

        proactive_text = "\n".join(
            str(message.get("content") or "")
            for message in proactive_context.proactive_writer_messages
        )
        self.assertNotIn("INTERNAL_FACT_MARKER", proactive_text)
        self.assertIn("VISIBLE_FACT_MARKER", proactive_text)
        self.assertNotIn("INTERNAL_FACT_MARKER", proactive_context.conversation_summary)
        self.assertIn("VISIBLE_FACT_MARKER", proactive_context.conversation_summary)

        # 读取时清洗不写库：旧摘要原文与游标保持不变。
        after = repo.get_conversation_summary(user_id, conversation_id)
        self.assertEqual(str(after["summary"]), polluted_summary)
        self.assertEqual(int(after["summary_message_id"]), cursor)


if __name__ == "__main__":
    unittest.main()
