"""A8：当前渠道能力声明、历史来源前缀与模型复读标签容错。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.agent.domain.delivery import (
    AgentDeliveryPlanError,
    build_natural_delivery_plan,
    strip_echoed_history_labels,
    validate_agent_delivery_segments,
)
from features.agent.domain.entities import AgentTurnResult
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.channels import (
    render_channel_capability_context,
    resolve_channel_capability,
)
from features.chat.domain.entities import ChatContext
from features.chat.infrastructure import context_builder


class ChannelCapabilityTests(unittest.TestCase):
    def test_known_channels_declare_distinct_capabilities(self):
        app = resolve_channel_capability("app_chat")
        wechat = resolve_channel_capability("wechat")
        device = resolve_channel_capability("device_voice")

        self.assertIn("sticker", app.reply_media)
        self.assertFalse(app.voice_output)
        self.assertIn("sticker", wechat.reply_media)
        self.assertEqual(wechat.max_stickers, 1)
        self.assertIn("image", wechat.inbound_media)
        self.assertEqual(device.reply_media, ("spoken_text",))
        self.assertTrue(device.voice_output)
        self.assertEqual(device.max_stickers, 0)

    def test_unknown_channel_is_conservative_plain_text(self):
        capability = resolve_channel_capability("new_channel")

        self.assertEqual(capability.channel, "new_channel")
        self.assertEqual(capability.reply_media, ("plain_text",))
        self.assertEqual(capability.label, "未登记渠道")
        self.assertIn("不要假设", capability.guidance)

    def test_context_block_exposes_channel_and_structured_capabilities(self):
        text = render_channel_capability_context("wechat")

        self.assertIn("当前渠道=wechat（微信端）", text)
        payload = json.loads(text.split("渠道能力=", 1)[1])
        self.assertEqual(payload["channel"], "wechat")
        self.assertEqual(payload["max_stickers"], 1)
        self.assertIn("guidance", payload)


class ChannelContextAssemblyTests(unittest.IsolatedAsyncioTestCase):
    async def _build_context(self, *, message_channel: str, mode: str = "chat"):
        history = [
            {
                "role": "user",
                "content": "来自主客户端：今天怎么样",
                "local_time": "2026-12-15T10:00:01+08:00",
                "conversation_channel": "app_chat",
                "producer": "inbound",
                "has_attachments": False,
            }
        ]

        async def fake_memories(user_id, user_message):
            return [], "fallback_importance"

        with (
            patch.object(context_builder, "_load_long_term_memories", new=fake_memories),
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
                new=lambda *args, **kwargs: [dict(item) for item in history],
            ),
            patch.object(
                context_builder.postgres_repositories,
                "get_internal_context_notes",
                new=lambda *args, **kwargs: [],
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
            return await context_builder.build_chat_context(
                user_id="user-a",
                user_message="现在呢",
                conversation_id="conv-a",
                conversation_mode=mode,
                message_channel=message_channel,
            )

    async def test_context_declares_current_channel_not_history_labels(self):
        context = await self._build_context(message_channel="wechat")

        self.assertEqual(context.message_channel, "wechat")
        channel_blocks = [
            str(message.get("content") or "")
            for message in context.messages
            if message.get("role") == "system"
            and "以下是服务端确认的当前渠道与能力事实" in str(message.get("content") or "")
        ]
        self.assertEqual(len(channel_blocks), 1)
        self.assertIn("当前渠道=wechat（微信端）", channel_blocks[0])
        payload = json.loads(channel_blocks[0].split("渠道能力=", 1)[1])
        self.assertEqual(payload["channel"], "wechat")
        self.assertEqual(payload["max_stickers"], 1)
        # 历史中的来源标签仍保留自身溯源，不被当前渠道覆盖。
        self.assertEqual(
            context.history_messages[0]["content"],
            "来自主客户端：今天怎么样",
        )

    async def test_device_voice_context_declares_spoken_text_only(self):
        context = await self._build_context(message_channel="device_voice")

        blocks = [
            str(message.get("content") or "")
            for message in context.messages
            if "以下是服务端确认的当前渠道与能力事实" in str(message.get("content") or "")
        ]
        payload = json.loads(blocks[0].split("渠道能力=", 1)[1])
        self.assertEqual(payload["channel"], "device_voice")
        self.assertEqual(payload["reply_media"], ["spoken_text"])
        self.assertTrue(payload["voice_output"])

    async def test_proactive_writer_messages_carry_channel_capability(self):
        context = await self._build_context(message_channel="app_chat", mode="proactive")

        writer_blocks = [
            str(message.get("content") or "")
            for message in context.proactive_writer_messages
            if "以下是服务端确认的当前渠道与能力事实" in str(message.get("content") or "")
        ]
        self.assertEqual(len(writer_blocks), 1)
        self.assertIn("当前渠道=app_chat（主客户端）", writer_blocks[0])


class EchoedLabelAndProtocolTests(unittest.TestCase):
    def test_strips_echoed_history_label_before_delivery(self):
        self.assertEqual(
            strip_echoed_history_labels("[微信端] 你好呀。"),
            "你好呀。",
        )
        self.assertEqual(
            strip_echoed_history_labels("[主客户端] [微信端] 你好呀。"),
            "你好呀。",
        )

    def test_plan_accepts_echoed_channel_label_and_natural_brackets(self):
        self.assertEqual(
            build_natural_delivery_plan("[微信端] 你好呀。", "chat").text_segments,
            ("你好呀。",),
        )
        self.assertEqual(
            build_natural_delivery_plan("[主客户端] 你好呀。", "proactive").text_segments,
            ("你好呀。",),
        )
        self.assertEqual(
            build_natural_delivery_plan("[笑] 你好呀。", "chat").text_segments,
            ("[笑] 你好呀。",),
        )
        self.assertEqual(
            build_natural_delivery_plan("[微信端] 你好。", "call").text_segments,
            ("你好。",),
        )
        validate_agent_delivery_segments(("[微信端] 你好呀。", "[笑] 你好呀。"))

    def test_still_rejects_json_arrays_and_structural_markers(self):
        invalid_outputs = (
            "[]",
            '["one", "two"]',
            '[{"text_segments":["one"]}]',
            "[消息时间 2026-08-13T09:00:00+08:00] 早上好。",
            "[来源] 某条外部标题",
            "[事实] 某条内部事实",
        )
        for raw in invalid_outputs:
            with self.subTest(raw=raw), self.assertRaises(AgentDeliveryPlanError):
                build_natural_delivery_plan(raw, "chat")
        with self.assertRaises(AgentDeliveryPlanError):
            validate_agent_delivery_segments(("[]",))


class PrepareWithEchoedLabelTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_cleans_echoed_label_instead_of_failing_turn(self):
        class Provider:
            async def build_context(self, *_args, **_kwargs):
                return ChatContext(
                    messages=[{"role": "user", "content": "你好"}],
                    history_messages=[],
                )

        class Orchestrator:
            async def run(
                self,
                user_id,
                message,
                messages,
                conversation_mode="chat",
                sticker_intent="",
            ):
                return AgentTurnResult(
                    reply_text="[微信端] 你好呀。",
                    reply_segments=("[微信端] 你好呀。",),
                )

        use_case = GenerateChatReply(
            conversation_repository=None,
            context_provider=Provider(),
            summary_updater=None,
            memory_scheduler=None,
            agent_orchestrator=Orchestrator(),
        )
        prepared = await use_case.prepare(
            user_id="user-a",
            message="你好",
            conversation_id="conv-a",
            conversation_mode="chat",
            message_channel="wechat",
        )

        self.assertIsNone(prepared.error_code)
        self.assertEqual(prepared.reply_segments, ("你好呀。",))
        self.assertEqual(prepared.reply, "你好呀。")


if __name__ == "__main__":
    unittest.main()
