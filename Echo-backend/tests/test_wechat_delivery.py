# ruff: noqa: ARG002
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.agent.domain.entities import ContentPart, SourceReference
from features.chat.public import build_chat_delivery_items, compose_reply_text
from features.desktop.application.desktop_service import DesktopService
from features.desktop.application.node_hub import DesktopNodeHub
from features.desktop.application import wechat_events
from features.desktop.application.remote_command import RemoteCommandResult
from features.desktop.domain.entities import DesktopNode, DesktopOfflineError


class ComposeReplyTextTests(unittest.TestCase):
    def test_source_link_is_appended_to_last_segment(self):
        segments = compose_reply_text(
            ("喏，这个挺好看",),
            (SourceReference(title="视频A", url="https://www.bilibili.com/video/BV1xx"),),
        )

        self.assertEqual(segments[-1], "喏，这个挺好看\n链接：https://www.bilibili.com/video/BV1xx")

    def test_no_sources_keeps_segments_unchanged(self):
        segments = compose_reply_text(("就一句话",), ())

        self.assertEqual(segments, ("就一句话",))

    def test_duplicate_urls_are_deduped(self):
        source = SourceReference(title="视频A", url="https://example.com/v")
        segments = compose_reply_text(("看这个",), (source, source))

        self.assertEqual(segments[-1].count("链接："), 1)

    def test_empty_segments_become_link_only(self):
        segments = compose_reply_text(
            (),
            (SourceReference(title="视频A", url="https://example.com/v"),),
        )

        self.assertEqual(segments, ("链接：https://example.com/v",))


def _sticker_part(
    sticker_id: str = "stk_a",
    url: str = "https://api.example.com/static/stickers/a.png",
    index: int = 0,
) -> ContentPart:
    return ContentPart(
        type="sticker",
        sticker_id=sticker_id,
        url=url,
        after_text_index=index,
    )


def _sequence_body(command: str) -> dict:
    body = command.split("-Body '", 1)[1].rsplit("' -TimeoutSec", 1)[0]
    return json.loads(body)


class WechatDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_build_chat_delivery_items_interleaves_text_and_sticker(self):
        items = build_chat_delivery_items(
            ("第一句", "第二句"),
            (_sticker_part(index=0),),
            "after_text",
        )

        self.assertEqual([item.message_type for item in items], ["text", "sticker", "text"])
        self.assertEqual(items[1].parts[0].sticker_id, "stk_a")

    def test_sticker_suffix_ignores_signed_query(self):
        url = (
            "https://bucket.cos.ap-guangzhou.myqcloud.com/echo/a.JPG"
            "?sign=q-sign-algorithm%3Dsha1"
        )

        self.assertEqual(wechat_events._sticker_suffix(url), ".jpg")

    def test_sticker_filename_is_ascii_and_stable(self):
        first = wechat_events._sticker_filename("stk_a", "https://x/a.png")
        second = wechat_events._sticker_filename("stk_a", "https://x/a.png?sign=1")

        self.assertEqual(first, second)
        self.assertRegex(first, r"^stk_[0-9a-f]{16}\.png$")

    def test_sticker_download_command_uses_vm_images_dir(self):
        command = wechat_events._sticker_download_command(
            "https://x/a.png",
            "stk_0123456789abcdef.png",
        )

        self.assertIn("C:\\EchoComputer\\images\\stk_0123456789abcdef.png", command)
        self.assertIn("$ErrorActionPreference='Stop'", command)

    async def test_delivery_sends_text_and_image_in_order(self):
        remote = AsyncMock(
            side_effect=[
                RemoteCommandResult(True, "1234"),
                RemoteCommandResult(True, '{"ok": true, "results": []}'),
            ]
        )
        items = build_chat_delivery_items(("图来了",), (_sticker_part(),), "after_text")

        with patch.object(wechat_events, "run_remote_command", remote):
            ok = await wechat_events.send_wechat_delivery(
                service=object(),
                user_id="user_1",
                items=items,
            )

        self.assertTrue(ok)
        self.assertEqual(remote.await_count, 2)
        body = _sequence_body(remote.await_args_list[-1].kwargs["command"])
        self.assertEqual(body["items"][0], {"type": "text", "text": "图来了"})
        self.assertEqual(body["items"][1]["type"], "image")
        self.assertTrue(body["items"][1]["path"].startswith("stk_"))

    async def test_download_failure_degrades_to_text(self):
        remote = AsyncMock(
            side_effect=[
                RemoteCommandResult(False, "boom"),
                RemoteCommandResult(True, '{"ok": true, "results": []}'),
            ]
        )
        items = build_chat_delivery_items(("先说话",), (_sticker_part(),), "after_text")

        with patch.object(wechat_events, "run_remote_command", remote):
            ok = await wechat_events.send_wechat_delivery(
                service=object(),
                user_id="user_1",
                items=items,
            )

        self.assertTrue(ok)
        body = _sequence_body(remote.await_args_list[-1].kwargs["command"])
        self.assertEqual(body["items"], [{"type": "text", "text": "先说话"}])

    async def test_only_first_sticker_is_sent(self):
        remote = AsyncMock(
            side_effect=[
                RemoteCommandResult(True, "1234"),
                RemoteCommandResult(True, '{"ok": true, "results": []}'),
            ]
        )
        parts = (
            _sticker_part("stk_a", "https://x/a.png", index=0),
            _sticker_part("stk_b", "https://x/b.png", index=1),
        )
        items = build_chat_delivery_items(("第一句", "第二句"), parts, "after_text")

        with patch.object(wechat_events, "run_remote_command", remote):
            ok = await wechat_events.send_wechat_delivery(
                service=object(),
                user_id="user_1",
                items=items,
            )

        self.assertTrue(ok)
        self.assertEqual(remote.await_count, 2)
        body = _sequence_body(remote.await_args_list[-1].kwargs["command"])
        images = [item for item in body["items"] if item["type"] == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual(
            images[0]["path"],
            wechat_events._sticker_filename("stk_a", "https://x/a.png"),
        )

    async def test_gif_is_skipped(self):
        remote = AsyncMock(return_value=RemoteCommandResult(True, '{"ok": true}'))
        items = build_chat_delivery_items(
            ("嗨",),
            (_sticker_part(url="https://x/a.gif"),),
            "after_text",
        )

        with patch.object(wechat_events, "run_remote_command", remote):
            ok = await wechat_events.send_wechat_delivery(
                service=object(),
                user_id="user_1",
                items=items,
            )

        self.assertTrue(ok)
        self.assertEqual(remote.await_count, 1)
        body = _sequence_body(remote.await_args.kwargs["command"])
        self.assertEqual(body["items"], [{"type": "text", "text": "嗨"}])

    async def test_gif_only_delivery_is_not_sent(self):
        remote = AsyncMock()
        items = build_chat_delivery_items(
            (),
            (_sticker_part(url="https://x/a.gif"),),
            "after_text",
        )

        with patch.object(wechat_events, "run_remote_command", remote):
            ok = await wechat_events.send_wechat_delivery(
                service=object(),
                user_id="user_1",
                items=items,
            )

        self.assertFalse(ok)
        remote.assert_not_awaited()

    async def test_bridge_rejection_is_failure(self):
        remote = AsyncMock(return_value=RemoteCommandResult(True, '{"ok": false}'))
        items = build_chat_delivery_items(("嗨",), (), "after_text")

        with patch.object(wechat_events, "run_remote_command", remote):
            ok = await wechat_events.send_wechat_delivery(
                service=object(),
                user_id="user_1",
                items=items,
            )

        self.assertFalse(ok)

    def test_bridge_sequence_command_carries_items(self):
        command = wechat_events._bridge_send_sequence_command(
            [
                {"type": "text", "text": "嗨"},
                {"type": "image", "path": "stk_0123456789abcdef.png"},
            ]
        )

        self.assertIn("/send_sequence", command)
        self.assertEqual(
            _sequence_body(command)["items"],
            [
                {"type": "text", "text": "嗨"},
                {"type": "image", "path": "stk_0123456789abcdef.png"},
            ],
        )


class WechatBridgeRetrySafetyTests(unittest.IsolatedAsyncioTestCase):
    """走真实 send_wechat_delivery + run_remote_command 链：结果不明绝不重发。"""

    @staticmethod
    async def _instant_sleep(_seconds):
        return None

    async def test_result_unknown_after_job_submitted_is_not_resubmitted(self):
        class OfflineAfterSubmit:
            def __init__(self):
                self.actions: list[str] = []

            async def execute(self, **kwargs):
                self.actions.append(kwargs["action"])
                if kwargs["action"] == "exec":
                    return SimpleNamespace(data={"job_id": "job_1"})
                raise DesktopOfflineError()

        service = OfflineAfterSubmit()
        items = build_chat_delivery_items(("只发一次",), (), "after_text")

        with patch.object(asyncio, "sleep", WechatBridgeRetrySafetyTests._instant_sleep):
            ok = await wechat_events.send_wechat_delivery(
                service=service,
                user_id="user_1",
                items=items,
            )

        self.assertFalse(ok)
        # 首次 exec 已成功提交（拿到 job_id），查询结果时节点离线：
        # 第一次的 send_sequence 可能已执行，绝不能再次提交。
        self.assertEqual(service.actions, ["exec", "job_result"])

    async def test_submit_offline_before_any_job_id_is_retried_and_then_succeeds(self):
        class FlakySubmit:
            def __init__(self):
                self.actions: list[str] = []
                self.exec_calls = 0

            async def execute(self, **kwargs):
                self.actions.append(kwargs["action"])
                if kwargs["action"] == "exec":
                    self.exec_calls += 1
                    if self.exec_calls == 1:
                        raise DesktopOfflineError()  # 提交前离线：什么都没发出去
                    return SimpleNamespace(data={"job_id": "job_2"})
                return SimpleNamespace(
                    data={"status": "done", "output": '{"ok": true}', "exit_code": 0}
                )

        service = FlakySubmit()
        items = build_chat_delivery_items(("重试后送达",), (), "after_text")

        with patch.object(asyncio, "sleep", WechatBridgeRetrySafetyTests._instant_sleep):
            ok = await wechat_events.send_wechat_delivery(
                service=service,
                user_id="user_1",
                items=items,
            )

        self.assertTrue(ok)
        self.assertEqual(service.actions.count("exec"), 2)
        self.assertEqual(service.actions.count("job_result"), 1)

    async def test_node_disconnect_after_exec_received_is_not_resubmitted(self):
        """真实 Hub+Service：exec 已发到节点、job_id 回执前断线，只提交一次且按 unknown 处理。"""
        node = DesktopNode(
            node_id="dnode_1",
            user_id="user_1",
            name="测试电脑",
            capabilities=("exec",),
            owner_type="echo",
        )
        hub = DesktopNodeHub()
        sent: list[dict] = []

        class RecordingRepository:
            def __init__(self):
                self.finished: list[tuple[str, str | None]] = []

            def record_action_start(self, **kwargs):
                return None

            def record_action_finish(self, **kwargs):
                self.finished.append((kwargs["status"], kwargs["error_code"]))

        class HealthyReconnectChannel:
            node_id = node.node_id
            user_id = node.user_id
            capabilities = node.capabilities

            async def send(self, payload):
                sent.append(payload)
                if payload["action"] == "exec":
                    data = {"job_id": 9001}
                else:
                    data = {
                        "status": "done",
                        "output": '{"ok": true}',
                        "exit_code": 0,
                    }
                hub.handle_message(
                    node,
                    {
                        "type": "result",
                        "command_id": payload["command_id"],
                        "data": data,
                    },
                )

            async def close(self):
                return None

        reconnect = HealthyReconnectChannel()

        class DisconnectingChannel:
            node_id = node.node_id
            user_id = node.user_id
            capabilities = node.capabilities

            async def send(self, payload):
                sent.append(payload)
                # 节点已收到命令，但在回执带 job_id 返回前断线并立即重连。
                hub.unregister(node, self)
                hub.register(node, reconnect)

            async def close(self):
                return None

        hub.register(node, DisconnectingChannel())
        repository = RecordingRepository()
        service = DesktopService(
            repository=repository,
            hub=hub,
            management=SimpleNamespace(),
            command_timeout_seconds=5,
        )
        items = build_chat_delivery_items(("只发一次",), (), "after_text")

        with patch.object(asyncio, "sleep", WechatBridgeRetrySafetyTests._instant_sleep):
            ok = await wechat_events.send_wechat_delivery(
                service=service,
                user_id="user_1",
                items=items,
            )

        self.assertFalse(ok)
        exec_payloads = [payload for payload in sent if payload["action"] == "exec"]
        self.assertEqual(len(exec_payloads), 1)
        self.assertIn("/send_sequence", exec_payloads[0]["arguments"]["command"])
        self.assertIn(("failed", "desktop_outcome_unknown"), repository.finished)

    async def test_offline_before_send_is_retried_and_recovers_with_real_hub(self):
        """真实 Hub+Service：选节点时离线（尚未调用 channel.send）可安全重试并恢复。"""
        node = DesktopNode(
            node_id="dnode_2",
            user_id="user_1",
            name="测试电脑",
            capabilities=("exec",),
            owner_type="echo",
        )
        hub = DesktopNodeHub()
        sent: list[dict] = []

        class Channel:
            node_id = node.node_id
            user_id = node.user_id
            capabilities = node.capabilities

            async def send(self, payload):
                sent.append(payload)
                if payload["action"] == "exec":
                    data = {"job_id": "9002"}
                else:
                    data = {
                        "status": "done",
                        "output": '{"ok": true}',
                        "exit_code": 0,
                    }
                hub.handle_message(
                    node,
                    {
                        "type": "result",
                        "command_id": payload["command_id"],
                        "data": data,
                    },
                )

            async def close(self):
                return None

        channel = Channel()

        async def attach_node_on_retry(_seconds):
            if not hub.is_online("user_1"):
                hub.register(node, channel)

        service = DesktopService(
            repository=SimpleNamespace(
                record_action_start=lambda **kwargs: None,
                record_action_finish=lambda **kwargs: None,
            ),
            hub=hub,
            management=SimpleNamespace(),
            command_timeout_seconds=5,
        )
        items = build_chat_delivery_items(("重连后发送",), (), "after_text")

        with patch.object(asyncio, "sleep", attach_node_on_retry):
            ok = await wechat_events.send_wechat_delivery(
                service=service,
                user_id="user_1",
                items=items,
            )

        self.assertTrue(ok)
        exec_payloads = [payload for payload in sent if payload["action"] == "exec"]
        self.assertEqual(len(exec_payloads), 1)
        self.assertIn("/send_sequence", exec_payloads[0]["arguments"]["command"])


if __name__ == "__main__":
    unittest.main()
