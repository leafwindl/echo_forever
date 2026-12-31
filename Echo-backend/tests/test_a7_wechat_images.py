# ruff: noqa: ARG002
import base64
import json
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import BackgroundTasks, HTTPException
from starlette.datastructures import State  # noqa: F401  (keep Starlette import stable)

from features.agent.domain.entities import AgentTurnResult, ContentPart
from features.agent.domain.trust import UntrustedSource
from features.chat.application import generate_reply as generate_reply_module
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.entities import ChatContext
from features.chat.domain.inbound_images import (
    MAX_INBOUND_IMAGE_BYTES,
    MAX_INBOUND_IMAGE_COUNT,
    InvalidInboundImageError,
    image_attachment_metadata,
    normalize_inbound_image,
    normalize_inbound_images,
)
from features.chat.infrastructure.postgres_repositories import (
    _add_message_attachments,
    _append_history_facts,
    _history_content_parts,
    _render_timestamped_history,
)

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89"
)
PNG_BASE64 = base64.b64encode(PNG_BYTES).decode("ascii")
PNG_DATA_URL = f"data:image/png;base64,{PNG_BASE64}"


class InboundImageValidationTests(unittest.TestCase):
    def test_accepts_png_and_records_mime_size_digest_and_reference(self):
        image = normalize_inbound_image(PNG_BASE64)
        self.assertEqual(image.mime_type, "image/png")
        self.assertEqual(image.size_bytes, len(PNG_BYTES))
        self.assertEqual(image.data_url, PNG_DATA_URL)
        self.assertEqual(len(image.sha256), 64)
        self.assertEqual(
            image.attachment_metadata(),
            {
                "url": PNG_DATA_URL,
                "mime_type": "image/png",
                "size_bytes": len(PNG_BYTES),
                "sha256": image.sha256,
            },
        )

    def test_accepts_existing_canonical_data_url_without_changing_bytes(self):
        self.assertEqual(normalize_inbound_image(PNG_DATA_URL), normalize_inbound_image(PNG_BASE64))

    def test_sniffs_supported_bitmap_formats(self):
        samples = {
            "image/jpeg": b"\xff\xd8\xff\xe0" + b"\x00" * 16,
            "image/gif": b"GIF89a" + b"\x00" * 16,
            "image/webp": b"RIFF" + (12).to_bytes(4, "little") + b"WEBP" + b"VP8 ",
        }
        for mime, payload in samples.items():
            with self.subTest(mime=mime):
                image = normalize_inbound_image(base64.b64encode(payload).decode("ascii"))
                self.assertEqual(image.mime_type, mime)
                self.assertTrue(image.data_url.startswith(f"data:{mime};base64,"))

    def test_rejects_bad_encoding_unsupported_type_and_mime_mismatch(self):
        cases = {
            "not-base64!!": "invalid_image_encoding",
            base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode("ascii"):
                "unsupported_image_type",
            "data:image/jpeg;base64," + PNG_BASE64: "image_mime_mismatch",
            "data:image/svg+xml;base64," + PNG_BASE64: "unsupported_image_type",
            "data:image/png;base64,": "empty_image",
        }
        for raw, expected_code in cases.items():
            with self.subTest(expected_code=expected_code, raw=raw[:24]):
                with self.assertRaises(InvalidInboundImageError) as raised:
                    normalize_inbound_image(raw)
                self.assertEqual(raised.exception.code, expected_code)

    def test_rejects_too_large_and_too_many_images(self):
        oversized = base64.b64encode(
            PNG_BYTES + b"\x00" * (MAX_INBOUND_IMAGE_BYTES + 1)
        ).decode("ascii")
        with self.assertRaises(InvalidInboundImageError) as raised:
            normalize_inbound_image(oversized)
        self.assertEqual(raised.exception.code, "image_too_large")
        with self.assertRaises(InvalidInboundImageError) as raised:
            normalize_inbound_images((PNG_BASE64,) * (MAX_INBOUND_IMAGE_COUNT + 1))
        self.assertEqual(raised.exception.code, "too_many_images")

    def test_remote_image_reference_keeps_metadata_without_claiming_local_bytes(self):
        self.assertEqual(
            image_attachment_metadata("https://cos.example/frame.png"),
            {"url": "https://cos.example/frame.png"},
        )


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.conn.calls.append((sql, params))


class _FakeConnection:
    def __init__(self):
        self.calls = []

    def cursor(self):
        return _FakeCursor(self)


class AttachmentPersistenceTests(unittest.TestCase):
    def test_add_message_attachments_stores_validated_image_metadata(self):
        image = normalize_inbound_image(PNG_BASE64)
        conn = _FakeConnection()
        _add_message_attachments(
            conn,
            "user-1",
            "msg-1",
            (ContentPart(type="image", url=image.data_url),),
            0,
        )
        self.assertEqual(len(conn.calls), 1)
        sql, params = conn.calls[0]
        self.assertIn("INSERT INTO chat_message_attachments", sql)
        metadata = json.loads(params[5])
        self.assertEqual(metadata, image.attachment_metadata())
        self.assertEqual(metadata["url"], PNG_DATA_URL)

    def test_history_uses_image_summary_not_base64_and_keeps_lookup_reference(self):
        image = normalize_inbound_image(PNG_BASE64)
        attachment = {"type": "image", "metadata": image.attachment_metadata()}
        rendered = _append_history_facts(
            "（微信）文件传输助手 给你发来图片",
            (attachment,),
        )
        self.assertIn("收到一张图片（image/png，", rendered)
        self.assertIn(f"{len(PNG_BYTES)} 字节", rendered)
        self.assertNotIn(PNG_BASE64, rendered)
        self.assertNotIn("data:image", rendered)

        history = _render_timestamped_history(
            [
                {
                    "message_id": "msg-1",
                    "role": "user",
                    "content": "看图",
                    "created_at": datetime(2026, 12, 19, 9, 0, tzinfo=UTC),
                    "conversation_channel": "wechat",
                    "producer": "inbound",
                }
            ],
            "Asia/Shanghai",
            attachments={"msg-1": (attachment,)},
        )
        self.assertEqual(history[0]["conversation_channel"], "wechat")
        self.assertTrue(history[0]["content"].startswith("看图"))
        self.assertIn("[图片] 收到一张图片", history[0]["content"])
        self.assertNotIn(PNG_BASE64, history[0]["content"])

        lookup_parts = _history_content_parts((attachment,), include_images=True)
        self.assertEqual(len(lookup_parts), 1)
        self.assertEqual(lookup_parts[0].type, "image")
        self.assertEqual(lookup_parts[0].url, PNG_DATA_URL)
        self.assertEqual(_history_content_parts((attachment,), include_images=False), ())


class _CaptureConversationRepository:
    def __init__(self):
        self.turns = []
        self.appended = []
        self.ensure_calls = []

    def ensure_conversation(self, user_id, conversation_id):
        self.ensure_calls.append((user_id, conversation_id))
        return conversation_id or "conv-fake"

    def add_chat_turn(self, **kwargs):
        self.turns.append(kwargs)
        return 101, 102

    def append_assistant_turn(self, **kwargs):
        self.appended.append(kwargs)
        return kwargs["user_message_id"], 202


class _CaptureContextProvider:
    def __init__(self):
        self.calls = []

    async def build_context(self, user_id, user_message, conversation_id, conversation_mode, **kwargs):
        self.calls.append(
            {
                "user_id": user_id,
                "message": user_message,
                "conversation_id": conversation_id,
                "conversation_mode": conversation_mode,
                **kwargs,
            }
        )
        return ChatContext(
            messages=[{"role": "user", "content": user_message}],
            history_messages=[],
        )


class _StaticAgentOrchestrator:
    def __init__(self):
        self.sources = ()

    async def run(self, user_id, message, messages, *, untrusted_sources=(), **kwargs):
        self.sources = untrusted_sources
        return AgentTurnResult(reply_text="看到了", reply_segments=("看到了",))


class WeChatImageTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_execute_persists_wechat_image_to_user_turn(self):
        repository = _CaptureConversationRepository()
        provider = _CaptureContextProvider()
        agent = _StaticAgentOrchestrator()
        use_case = GenerateChatReply(
            conversation_repository=repository,
            context_provider=provider,
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=agent,
        )
        expected = normalize_inbound_image(PNG_BASE64)
        with patch.object(generate_reply_module, "record_conversation_event"):
            result = await use_case.execute(
                user_id="user-1",
                message="（微信）文件传输助手 给你发来图片",
                conversation_id="conv-1",
                user_images=(PNG_BASE64,),
                message_channel="wechat",
                memory_enabled=False,
            )
        self.assertEqual(provider.calls[0]["images"], (expected.data_url,))
        self.assertEqual(
            agent.sources,
            (UntrustedSource("external_message", "wechat"), UntrustedSource("attachment", "image")),
        )
        self.assertEqual(len(repository.turns), 1)
        turn = repository.turns[0]
        self.assertEqual(turn["conversation_channel"], "wechat")
        self.assertEqual(
            turn["user_content_parts"],
            (ContentPart(type="image", url=expected.data_url),),
        )
        self.assertEqual(result.reply, "看到了")

    async def test_current_app_transcript_and_attachment_reach_agent(self):
        agent = _StaticAgentOrchestrator()
        use_case = GenerateChatReply(
            conversation_repository=_CaptureConversationRepository(),
            context_provider=_CaptureContextProvider(),
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=agent,
        )
        with patch.object(generate_reply_module, "record_conversation_event"):
            await use_case.execute(
                user_id="user-1",
                message="看一下这条消息",
                conversation_id="conv-1",
                user_message_type="voice_asr",
                user_content_parts=(ContentPart(type="sticker", sticker_id="stk-one"),),
                memory_enabled=False,
            )
        self.assertEqual(
            agent.sources,
            (UntrustedSource("voice_transcript"), UntrustedSource("attachment", "sticker")),
        )

    async def test_invalid_image_is_rejected_before_any_repository_write(self):
        repository = _CaptureConversationRepository()
        provider = _CaptureContextProvider()
        use_case = GenerateChatReply(
            conversation_repository=repository,
            context_provider=provider,
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=_StaticAgentOrchestrator(),
        )
        with self.assertRaises(InvalidInboundImageError) as raised:
            await use_case.execute(
                user_id="user-1",
                message="看图",
                conversation_id="conv-1",
                user_images=("not-base64!!",),
                message_channel="wechat",
                memory_enabled=False,
            )
        self.assertEqual(raised.exception.code, "invalid_image_encoding")
        self.assertEqual(repository.ensure_calls, [])
        self.assertEqual(repository.turns, [])
        self.assertEqual(provider.calls, [])

    async def test_execute_does_not_duplicate_images_already_in_content_parts(self):
        repository = _CaptureConversationRepository()
        provider = _CaptureContextProvider()
        use_case = GenerateChatReply(
            conversation_repository=repository,
            context_provider=provider,
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=_StaticAgentOrchestrator(),
        )
        expected = normalize_inbound_image(PNG_BASE64)
        existing = (ContentPart(type="image", url=expected.data_url),)
        with patch.object(generate_reply_module, "record_conversation_event"):
            await use_case.execute(
                user_id="user-1",
                message="看图",
                conversation_id="conv-1",
                user_content_parts=existing,
                user_images=(PNG_BASE64,),
                memory_enabled=False,
            )
        self.assertEqual(repository.turns[0]["user_content_parts"], existing)

    async def test_existing_inbound_message_appends_reply_without_duplicate_user_turn(self):
        repository = _CaptureConversationRepository()
        provider = _CaptureContextProvider()
        use_case = GenerateChatReply(
            conversation_repository=repository,
            context_provider=provider,
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=_StaticAgentOrchestrator(),
        )
        image = normalize_inbound_image(PNG_BASE64)
        with patch.object(generate_reply_module, "record_conversation_event"):
            result = await use_case.execute(
                user_id="user-1",
                message="（微信）文件传输助手 给你发来图片",
                conversation_id="conv-1",
                user_images=(PNG_BASE64,),
                message_channel="wechat",
                memory_enabled=False,
                existing_user_message_id=77,
            )
        self.assertEqual(result.reply, "看到了")
        self.assertEqual(repository.turns, [])
        self.assertEqual(len(repository.appended), 1)
        appended = repository.appended[0]
        self.assertEqual(appended["user_message_id"], 77)
        self.assertEqual(appended["conversation_id"], "conv-1")
        self.assertEqual(appended["assistant_reply"], "看到了")
        self.assertEqual(appended["conversation_channel"], "wechat")
        self.assertEqual(provider.calls[0]["history_before_message_id"], 77)
        self.assertEqual(provider.calls[0]["images"], (image.data_url,))


class WeChatEventRouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_router_rejects_invalid_image_before_background_dispatch(self):
        from types import SimpleNamespace

        from features.desktop.interface.router import wechat_event

        background = BackgroundTasks()
        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ):
            with self.assertRaises(HTTPException) as raised:
                await wechat_event(
                    {"chat": "文件传输助手", "content": "看图", "images": ["not-base64!!"], "local_id": 101},
                    background,
                )
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(background.tasks, [])

    async def test_router_accepts_valid_image_and_hands_canonical_reference_to_relay(self):
        from types import SimpleNamespace

        from features.desktop.interface.router import wechat_event

        background = BackgroundTasks()
        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ), patch(
            "features.desktop.interface.router.persist_wechat_inbound_message",
            new=AsyncMock(return_value=(77, "conv-wechat-1", True)),
        ) as persist:
            result = await wechat_event(
                {"chat": "文件传输助手", "content": "看图", "images": [PNG_BASE64], "local_id": 101},
                background,
            )
        self.assertEqual(result, {"ok": True})
        persist.assert_awaited_once()
        self.assertEqual(persist.await_args.kwargs["user_id"], "user-1")
        self.assertEqual(persist.await_args.kwargs["chat"], "文件传输助手")
        self.assertEqual(persist.await_args.kwargs["images"], (PNG_DATA_URL,))
        self.assertEqual(len(background.tasks), 1)
        task = background.tasks[0]
        self.assertEqual(task.kwargs["images"], (PNG_DATA_URL,))
        self.assertEqual(task.kwargs["user_id"], "user-1")
        self.assertEqual(task.kwargs["existing_user_message_id"], 77)
        self.assertEqual(task.kwargs["conversation_id"], "conv-wechat-1")
        self.assertFalse(task.kwargs["use_async_queue"])

    async def test_router_persists_before_background_dispatch(self):
        from types import SimpleNamespace

        from features.desktop.interface.router import wechat_event

        background = BackgroundTasks()
        observed_background_sizes = []

        async def persist_then_return(**_kwargs):
            observed_background_sizes.append(len(background.tasks))
            return 88, "conv-wechat-2", True

        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ), patch(
            "features.desktop.interface.router.persist_wechat_inbound_message",
            side_effect=persist_then_return,
        ):
            result = await wechat_event(
                {"chat": "文件传输助手", "content": "看图", "images": [PNG_BASE64], "local_id": 101},
                background,
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(observed_background_sizes, [0])
        self.assertEqual(len(background.tasks), 1)
        self.assertEqual(background.tasks[0].kwargs["existing_user_message_id"], 88)

    async def test_router_does_not_dispatch_again_when_event_retry_is_existing(self):
        from types import SimpleNamespace

        from features.desktop.interface.router import wechat_event

        background = BackgroundTasks()
        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ), patch(
            "features.desktop.interface.router.persist_wechat_inbound_message",
            new=AsyncMock(return_value=(77, "conv-wechat-1", False)),
        ):
            result = await wechat_event(
                {"chat": "文件传输助手", "content": "看图", "images": [PNG_BASE64], "local_id": 101},
                background,
            )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(background.tasks, [])

    async def test_router_returns_503_and_keeps_background_empty_when_persist_fails(self):
        from types import SimpleNamespace

        from features.desktop.interface.router import wechat_event

        background = BackgroundTasks()
        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ), patch(
            "features.desktop.interface.router.persist_wechat_inbound_message",
            new=AsyncMock(side_effect=RuntimeError("database unavailable")),
        ):
            with self.assertRaises(HTTPException) as raised:
                await wechat_event(
                    {"chat": "文件传输助手", "content": "看图", "images": [PNG_BASE64], "local_id": 101},
                    background,
                )
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.detail, "chat persistence unavailable, retry later")
        self.assertEqual(background.tasks, [])

    async def test_router_rejects_events_without_reliable_identifier(self):
        from types import SimpleNamespace

        from features.desktop.interface.router import wechat_event

        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ):
            for payload in (
                {"chat": "文件传输助手", "content": "看图", "images": [PNG_BASE64]},
                {
                    "chat": "文件传输助手",
                    "content": "看另一个图",
                    "images": [PNG_BASE64],
                    "local_id": "not-an-int",
                },
                {
                    "chat": "文件传输助手",
                    "content": "看另一个图",
                    "images": [PNG_BASE64],
                    "created_at": "not-an-iso-time",
                },
            ):
                background = BackgroundTasks()
                with self.assertRaises(HTTPException) as raised:
                    await wechat_event(payload, background)
                self.assertEqual(raised.exception.status_code, 400)
                self.assertEqual(background.tasks, [])

    async def test_router_returns_409_when_same_event_has_different_attachments(self):
        from types import SimpleNamespace

        from features.chat.public import InboundEventConflictError
        from features.desktop.interface.router import wechat_event

        background = BackgroundTasks()
        with patch(
            "features.desktop.interface.router.authenticate_desktop_node",
            return_value=SimpleNamespace(user_id="user-1"),
        ), patch(
            "features.desktop.interface.router.persist_wechat_inbound_message",
            new=AsyncMock(
                side_effect=InboundEventConflictError(
                    "client_message_id cannot be reused with different attachments"
                )
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                await wechat_event(
                    {
                        "chat": "文件传输助手",
                        "content": "看图",
                        "images": [PNG_BASE64],
                        "local_id": 106,
                    },
                    background,
                )
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(background.tasks, [])

    async def test_persist_helper_records_wechat_image_content_part(self):
        from features.agent.domain.entities import ContentPart
        from features.desktop.application import wechat_events

        with patch.object(
            wechat_events,
            "record_inbound_message",
            return_value=(44, "conv-wechat-3", True),
        ) as record:
            result = await wechat_events.persist_wechat_inbound_message(
                user_id="user-1",
                chat="文件传输助手",
                content="看图",
                local_id="local-1",
                images=(PNG_DATA_URL,),
            )
        self.assertEqual(result, (44, "conv-wechat-3", True))
        record.assert_called_once()
        kwargs = record.call_args.kwargs
        self.assertEqual(kwargs["user_id"], "user-1")
        self.assertEqual(kwargs["message_channel"], "wechat")
        self.assertEqual(
            kwargs["client_message_id"],
            wechat_events._wechat_client_message_id("文件传输助手", "local-1", "看图", None),
        )
        self.assertEqual(
            kwargs["content_parts"],
            (ContentPart(type="image", url=PNG_DATA_URL),),
        )


class ChatMessageDetailTests(unittest.TestCase):
    def test_public_lookup_validates_channel_and_scopes_user(self):
        from features.chat import public as chat_public
        from features.chat.domain.entities import (
            ChatChannelForbiddenError,
            ChatValidationError,
        )

        with patch.object(
            chat_public,
            "get_chat_message_detail_for_channel",
            return_value={"message_id": "msg_1"},
        ) as lookup:
            result = chat_public.get_chat_message_detail(
                " user-1 ",
                " msg_1 ",
                channel="wechat",
                allowed_channels=("app_chat", "wechat"),
            )
        self.assertEqual(result, {"message_id": "msg_1"})
        lookup.assert_called_once_with("user-1", "msg_1", channel="wechat")
        with self.assertRaises(ChatChannelForbiddenError):
            chat_public.get_chat_message_detail("user-1", "msg_1", channel="wechat")
        with self.assertRaises(ChatChannelForbiddenError):
            chat_public.get_chat_message_detail(
                "user-1",
                "msg_1",
                channel="wechat",
                allowed_channels=("app_chat",),
            )
        with self.assertRaises(ChatValidationError):
            chat_public.get_chat_message_detail("user-1", "msg_1", channel="unknown")

    def test_detail_route_requires_authentication_and_returns_image_part(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.agent.domain.entities import (
            ContentPart as DomainContentPart,
            SourceReference,
        )
        from features.chat.interface import router as chat_router
        from features.chat.domain.entities import ChatChannelForbiddenError
        from shared.interface.dependencies import CurrentUser, get_current_user

        app = FastAPI()
        app.include_router(chat_router.router)
        detail = {
            "message_id": "msg_img",
            "role": "user",
            "message_type": "text",
            "content": "看图",
            "content_parts": [
                DomainContentPart(type="text", text="看图"),
                DomainContentPart(type="image", url=PNG_DATA_URL),
            ],
            "sources": [
                SourceReference(
                    title="来源",
                    url="https://example.com/a",
                    snippet="片段",
                    published_at="2026-12-19T09:00:00+00:00",
                )
            ],
            "conversation_channel": "wechat",
            "producer": "inbound",
            "created_at": "2026-12-19T10:00:00+00:00",
        }
        def lookup_detail(_user_id, message_id, *, channel, allowed_channels):
            if channel not in allowed_channels:
                raise ChatChannelForbiddenError("message channel is not authorized")
            if message_id == "msg_img" and channel == "wechat" and _user_id == "user-1":
                return detail
            return None

        with patch.object(
            chat_router,
            "get_chat_message_detail",
            side_effect=lookup_detail,
        ) as lookup:
            client = TestClient(app)
            unauth = client.get("/chat/messages/msg_img?channel=wechat")
            self.assertEqual(unauth.status_code, 401)

            app.dependency_overrides[get_current_user] = lambda: CurrentUser(
                user_id="user-1", readable_channels=("app_chat",)
            )
            forbidden = client.get("/chat/messages/msg_img?channel=wechat")
            self.assertEqual(forbidden.status_code, 403)
            lookup.assert_called_once()
            self.assertEqual(
                lookup.call_args.kwargs["allowed_channels"], ("app_chat",)
            )

            app.dependency_overrides[get_current_user] = lambda: CurrentUser(
                user_id="user-1", readable_channels=("app_chat", "wechat")
            )
            ok = client.get("/chat/messages/msg_img?channel=wechat")
            self.assertEqual(ok.status_code, 200)
            payload = ok.json()
            self.assertEqual(payload["message_id"], "msg_img")
            self.assertEqual(payload["content_parts"][0]["text"], "看图")
            self.assertEqual(payload["content_parts"][1]["type"], "image")
            self.assertEqual(payload["content_parts"][1]["url"], PNG_DATA_URL)
            self.assertEqual(payload["sources"][0]["title"], "来源")
            self.assertEqual(payload["sources"][0]["snippet"], "片段")

            missing = client.get("/chat/messages/msg_other?channel=wechat")
            self.assertEqual(missing.status_code, 404)

            app.dependency_overrides[get_current_user] = lambda: CurrentUser(
                user_id="other-user", readable_channels=("app_chat", "wechat")
            )
            other_account = client.get("/chat/messages/msg_img?channel=wechat")
            self.assertEqual(other_account.status_code, 404)


if __name__ == "__main__":
    unittest.main()
