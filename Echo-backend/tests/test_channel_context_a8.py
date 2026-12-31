"""A8：当前渠道能力声明、独立历史来源与模型复读标签容错。"""

from __future__ import annotations

import json
import sys
import unittest
from datetime import UTC, datetime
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
from features.agent.domain.trust import UntrustedSource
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
    async def _build_context(
        self, *, message_channel: str, mode: str = "chat", history=None, memories=()
    ):
        default_history = [
            {
                "role": "user",
                "content": "今天怎么样",
                "local_time": "2026-12-15T10:00:01+08:00",
                "conversation_channel": "app_chat",
                "producer": "inbound",
                "has_attachments": False,
            },
            {
                "role": "assistant",
                "content": "我刚才在看书",
                "conversation_channel": "wechat",
                "producer": "agent",
            },
        ]
        if history is None:
            history = default_history

        async def fake_memories(user_id, user_message):
            return list(memories), "fallback_importance"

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
        blocks = [m["content"] for m in context.messages if m["role"] == "system"
                  and "历史对话的来源" in m["content"]]
        self.assertEqual(len(blocks), 1)
        self.assertEqual(json.loads(blocks[0].split("\n")[-1]), ["第1条，用户，主客户端", "第2条，Echo，微信端"])
        self.assertIn({"role": "assistant", "content": "我刚才在看书"}, context.messages)
        self.assertIn({"role": "user", "content": "今天怎么样"}, context.messages)
        self.assertEqual(
            context.history_messages[0]["content"],
            "今天怎么样",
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

    async def test_stored_transcript_attachment_and_memory_retain_untrusted_provenance(self):
        history = context_builder.postgres_repositories._render_timestamped_history(
            [{
                "message_id": "msg-1",
                "role": "user",
                "content": "存档中的转写",
                "conversation_channel": "app_chat",
                "producer": "inbound",
                "message_type": "voice_asr",
                "created_at": datetime(2026, 12, 17, tzinfo=UTC),
            }],
            "Asia/Shanghai",
            {"msg-1": ({"type": "image", "metadata": {}},)},
        )
        context = await self._build_context(
            message_channel="app_chat",
            history=history,
            memories=({"memory_id": "mem-1", "content": "存档中的记忆"},),
        )

        self.assertEqual(
            set(context.untrusted_sources),
            {
                UntrustedSource("voice_transcript"),
                UntrustedSource("history_attachment"),
                UntrustedSource("long_term_memory", "mem-1"),
            },
        )
        self.assertEqual(set(context.history_messages[0]), {"role", "content"})
        self.assertIn("存档中的转写", context.history_messages[0]["content"])
        self.assertTrue(any("存档中的记忆" in message["content"] for message in context.messages))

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
        with self.assertRaises(AgentDeliveryPlanError):
            validate_agent_delivery_segments(("[微信端] 你好呀。",))

    def test_chat_beats_are_cleaned_before_deduplication(self):
        from features.agent.infrastructure.tools.beat_tools import _clean_beats

        self.assertEqual(_clean_beats(["来自主客户端：你好", "来自微信端：", "来自设备：晚安"]),
                         ("你好", "晚安"))
        for beats in (["来自主客户端："], ["来自微信端：你好", "你好"]):
            with self.assertRaises(ValueError):
                _clean_beats(beats)

    def test_clean_each_segment_and_validate_again(self):
        raw = "来自主客户端：哦，原来是想找我聊天啊\n来自微信端: ［设备］ 行吧\n来自主客户端："
        self.assertEqual(build_natural_delivery_plan(raw, "chat").text_segments,
                         ("哦，原来是想找我聊天啊", "行吧"))
        self.assertEqual(build_natural_delivery_plan(
            "你好\n来自设备：晚安", "call"
        ).reply_text, "你好\n晚安")
        for text in ("来自主客户端：", "来自设备：[]", "你好\n来自微信端：你好"):
            with self.subTest(text=text), self.assertRaises(AgentDeliveryPlanError):
                build_natural_delivery_plan(text, "chat")
        for text in ("你在主客户端吗？", "我说的是来自微信端：你好", "来自朋友：你好"):
            self.assertEqual(strip_echoed_history_labels(text), text)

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
                    reply_segments=("来自主客户端：你好呀。", "来自微信端："),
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
