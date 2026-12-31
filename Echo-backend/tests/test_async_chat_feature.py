# ruff: noqa: ARG002, ARG005
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from features.agent.domain.delivery import (
    AgentDeliveryPlanError,
    build_delivery_items,
    build_natural_delivery_plan,
    validate_agent_delivery_segments,
)
from features.agent.domain.entities import ContentPart
from features.agent.domain.trust import UntrustedSource
from features.chat.application.accept_message import AcceptChatMessage, ChatIntakePolicy
from features.chat.application.deliver_replies import ProcessPendingChatDeliveries
from features.chat.application.process_turns import ProcessPendingChatTurns
from features.chat.domain.delivery import ChatDeliveryOutcome
from features.chat.domain.delivery_timing import DeliveryTimingPolicy
from features.chat.domain.entities import (
    ChatAcceptedTurn,
    ChatBatchInput,
    ChatHistoryMessage,
    ChatMessageAcceptance,
    ChatQueueFullError,
    ChatReplyGroup,
    ChatTurnJob,
    ChatTurnStatus,
    ChatValidationError,
    PreparedChatReply,
)
from features.chat.infrastructure import async_postgres_repository


def _message(message_id: int, role: str, content: str) -> ChatHistoryMessage:
    return ChatHistoryMessage(
        message_id=message_id,
        stable_message_id=f"msg-{message_id}",
        role=role,
        message_type="text",
        content=content,
        content_parts=(),
        created_at=datetime(2026, 8, 6, 8, message_id, tzinfo=UTC),
    )


def _intake_policy() -> ChatIntakePolicy:
    return ChatIntakePolicy(
        message_max_chars=10000,
        quiet_window_ms=2500,
        maximum_window_ms=10000,
        maximum_batch_messages=20,
        maximum_batch_characters=6000,
        maximum_queued_messages=20,
    )


def _timing_policy() -> DeliveryTimingPolicy:
    return DeliveryTimingPolicy(
        followup_text_delay_ms=1200,
        final_text_delay_ms=2000,
        sticker_delay_ms=1000,
    )


class FakeIntakeRepository:
    def __init__(self):
        self.calls = []
        self.error = None

    def accept_message(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return ChatMessageAcceptance(
            conversation_id="conv-1",
            message=_message(1, "user", str(kwargs["content"])),
            turn=ChatAcceptedTurn("turn-1", ChatTurnStatus.COLLECTING),
        )


class AcceptChatMessageTests(unittest.TestCase):
    def test_accepts_text_and_passes_queue_limits(self):
        repository = FakeIntakeRepository()

        result = AcceptChatMessage(repository, _intake_policy()).execute(
            user_id=" user-1 ",
            client_message_id="00000000-0000-4000-8000-000000000001",
            message_type="text",
            text=" hello ",
        )

        self.assertEqual(result.message.content, "hello")
        call = repository.calls[0]
        self.assertEqual(call["user_id"], "user-1")
        self.assertGreater(call["maximum_queued_messages"], 0)

    def test_validates_sticker_shape_and_client_id(self):
        use_case = AcceptChatMessage(FakeIntakeRepository(), _intake_policy())
        with self.assertRaises(ChatValidationError):
            use_case.execute(
                user_id="user-1",
                client_message_id="not-a-uuid",
                message_type="text",
                text="hello",
            )
        with self.assertRaises(ChatValidationError):
            use_case.execute(
                user_id="user-1",
                client_message_id="00000000-0000-4000-8000-000000000002",
                message_type="sticker",
            )

        result = use_case.execute(
            user_id="user-1",
            client_message_id="00000000-0000-4000-8000-000000000003",
            message_type="sticker",
            content_parts=(
                ContentPart(type="sticker", sticker_id="stk-wave", url="https://test/stk"),
            ),
        )
        self.assertEqual(result.conversation_id, "conv-1")

    def test_preserves_queue_full_error(self):
        repository = FakeIntakeRepository()
        repository.error = ChatQueueFullError("full")
        with self.assertRaises(ChatQueueFullError):
            AcceptChatMessage(repository, _intake_policy()).execute(
                user_id="user-1",
                client_message_id="00000000-0000-4000-8000-000000000004",
                message_type="text",
                text="hello",
            )


class AgentDeliveryPlanTests(unittest.TestCase):
    def test_builds_natural_segments_from_blank_lines(self):
        plan = build_natural_delivery_plan(
            "先休息一下。\n\n等状态回来再继续。",
            "chat",
        )

        self.assertEqual(plan.text_segments, ("先休息一下。", "等状态回来再继续。"))
        self.assertEqual(plan.sticker_placement, "after_text")

    def test_builds_natural_segments_from_single_line_breaks(self):
        plan = build_natural_delivery_plan(
            "先听完汇报再整理意见。\n下午慢慢处理。",
            "chat",
        )

        self.assertEqual(
            plan.text_segments,
            ("先听完汇报再整理意见。", "下午慢慢处理。"),
        )

    def test_preserves_more_than_three_natural_paragraphs(self):
        paragraphs = tuple(f"第{index}个独立想法。" for index in range(1, 5))
        plan = build_natural_delivery_plan("\n\n".join(paragraphs), "chat")

        self.assertEqual(plan.text_segments, paragraphs)

    def test_merges_only_paragraphs_beyond_the_ten_message_safety_limit(self):
        paragraphs = tuple(f"第{index}个独立想法。" for index in range(1, 13))
        plan = build_natural_delivery_plan("\n\n".join(paragraphs), "chat")

        self.assertEqual(len(plan.text_segments), 10)
        self.assertEqual(plan.text_segments[:9], paragraphs[:9])
        self.assertEqual(plan.text_segments[9], "\n\n".join(paragraphs[9:]))

    def test_splits_long_natural_reply_at_sentence_boundaries(self):
        sentences = tuple(f"这是第{index}句完整的话。" for index in range(1, 41))
        raw = "".join(sentences)
        plan = build_natural_delivery_plan(raw, "chat")

        self.assertGreater(len(plan.text_segments), 1)
        self.assertLessEqual(len(plan.text_segments), 10)
        self.assertTrue(all(segment.endswith("。") for segment in plan.text_segments))
        self.assertEqual("".join(plan.text_segments), raw)

    def test_short_conversational_beats_need_no_minimum_length(self):
        plan = build_natural_delivery_plan("那就找呀。\n\n这理由我还挺喜欢的 (｡•̀ᴗ-)✧", "chat")
        self.assertEqual(len(plan.text_segments), 2)
        self.assertTrue(plan.text_segments[1].endswith("(｡•̀ᴗ-)✧"))

    def test_sticker_can_be_interleaved_between_text_beats(self):
        items = build_delivery_items(
            ("第一句。", "第二句。", "第三句。"),
            (
                ContentPart(
                    type="sticker",
                    sticker_id="sticker-1",
                    url="https://example.com/1.jpg",
                    after_text_index=1,
                ),
            ),
            "after_text",
        )

        self.assertEqual(
            [item.message_type for item in items],
            ["text", "text", "sticker", "text"],
        )
        self.assertEqual(items[2].parts[0].sticker_id, "sticker-1")

    def test_short_multi_sentence_split_preserves_every_character(self):
        raw = "今天终于把项目修好了。刚才还说要删掉它呢。现在又开始得意了。不过这一下，确实该开心。这一路真的辛苦你了。"
        with patch(
            "features.agent.domain.delivery._NATURAL_SHORT_SPLIT_PERCENT",
            100,
        ):
            plan = build_natural_delivery_plan(raw, "chat")

        self.assertGreater(len(plan.text_segments), 1)
        self.assertLessEqual(len(plan.text_segments), 6)
        self.assertEqual("".join(plan.text_segments), raw)

    def test_technical_layout_is_not_a_series_of_chat_bubbles(self):
        examples = (
            "可以这样试：\n1. 保留原文件。\n2. 修改配置。\n3. 重新运行。",
            "参考这段：\n```python\nfor i in range(3):\n    print(i)\n```\n再看输出。",
            "对比如下：\n| 名称 | 值 |\n| --- | --- |\n| A | 1 |",
        )
        for raw in examples:
            with self.subTest(raw=raw):
                self.assertEqual((raw,), build_natural_delivery_plan(raw, "chat").text_segments)

    def test_long_reply_preserves_url_quoted_speech_and_symbolic_face(self):
        protected = "“" + "真的！？" * 55 + "”"
        raw = "前面说完。" * 28 + protected + "后面再聊。" * 20 + "(?_?)"
        plan = build_natural_delivery_plan(raw, "chat")
        self.assertEqual("".join(plan.text_segments), raw)
        self.assertTrue(any(protected in segment for segment in plan.text_segments))
        self.assertTrue(plan.text_segments[-1].endswith("(?_?)"))
        url_reply = "说明。" * 70 + "https://example.test/?q=hello!&next=2"
        self.assertEqual((url_reply,), build_natural_delivery_plan(url_reply, "chat").text_segments)

    def test_natural_delivery_rejects_internal_markers_and_protocol_fragments(self):
        invalid_outputs = (
            "[消息时间 2026-08-13T09:00:00+08:00] 早上好。",
            "（本条消息为系统生成，无实际文本内容）",
            "［本条消息的可信结构化附件］ 开心",
            "后端批准的主动聊天写作简报：温和问候",
            "唯一允许使用的事实：当前是晚上",
            '回复是 {"text_segments":["你好"]}',
        )

        for raw in invalid_outputs:
            with self.subTest(raw=raw), self.assertRaises(AgentDeliveryPlanError):
                build_natural_delivery_plan(raw, "chat")

    def test_natural_delivery_allows_sticker_only_after_success(self):
        plan = build_natural_delivery_plan(
            "",
            "chat",
            sticker_placement="before_text",
            allow_empty=True,
        )

        self.assertEqual(plan.text_segments, ())
        self.assertEqual(plan.sticker_placement, "before_text")

    def test_call_mode_rejects_protocol_output(self):
        invalid_outputs = (
            '{"text_segments":["one","two"]}',
            "[消息时间 2026-08-16T10:00:00+08:00]\n你好。",
        )

        for raw in invalid_outputs:
            with self.subTest(raw=raw), self.assertRaises(AgentDeliveryPlanError):
                build_natural_delivery_plan(raw, "call")

    def test_chat_rejects_json_and_markdown_instead_of_parsing_them(self):
        invalid_outputs = (
            "{}",
            "[]",
            '["one", "two"]',
            '{"text_segments":["one"],"sticker_placement":"after_text"}',
            '```json\n{"text_segments":["one"]}\n```',
        )

        for raw in invalid_outputs:
            with self.subTest(raw=raw), self.assertRaises(AgentDeliveryPlanError):
                build_natural_delivery_plan(raw, "chat")

    def test_persistence_gate_rejects_protocol_fragments(self):
        with self.assertRaises(AgentDeliveryPlanError):
            validate_agent_delivery_segments(
                ('hello {"text_segments":["hello"]}',),
            )

    def test_rejects_internal_proactive_control_text(self):
        invalid_segments = (
            "（本条消息为系统生成，无实际文本内容）",
            "This is a system-generated proactive trigger, not an incoming user message.",
        )

        for segment in invalid_segments:
            with self.subTest(segment=segment), self.assertRaises(AgentDeliveryPlanError):
                validate_agent_delivery_segments((segment,))

    def test_proactive_mode_accepts_explicit_empty_delivery(self):
        plan = build_natural_delivery_plan(
            "",
            "proactive",
            allow_empty=True,
        )

        self.assertEqual(plan.text_segments, ())


class DeliveryTimingPolicyTests(unittest.TestCase):
    def test_delivery_uses_content_length_and_short_sticker_transition(self):
        policy = _timing_policy()
        presentation = policy.build(
            delivery_types=("text", "text", "sticker", "text"),
            agent_elapsed_ms=10_000,
            text_segments=("来啦。", "这理由我喜欢。", "再聊一会儿。"),
        )

        self.assertEqual(presentation.initial_delay_ms, 0)
        self.assertEqual(presentation.message_delays_ms, (0, 408, 400, 384))
        self.assertEqual(presentation.agent_elapsed_ms, 10_000)

    def test_sticker_first_is_revealed_immediately(self):
        presentation = _timing_policy().build(
            delivery_types=("sticker", "text"),
            agent_elapsed_ms=0,
        )

        self.assertEqual(presentation.message_delays_ms, (0, 1200))

    def test_longer_message_waits_more_but_total_wait_is_bounded(self):
        policy = _timing_policy()
        short = policy.build(
            delivery_types=("text", "text"), agent_elapsed_ms=0, text_segments=("好。", "好呀。")
        )
        long = policy.build(
            delivery_types=("text", "text"),
            agent_elapsed_ms=0,
            text_segments=("好。", "完整的详细回答。" * 20),
        )
        self.assertLess(short.message_delays_ms[1], long.message_delays_ms[1])
        many = policy.build(delivery_types=("text",) * 6, agent_elapsed_ms=0)
        self.assertLessEqual(sum(many.message_delays_ms), 3000)


class FakeTurnRepository:
    def __init__(self, turn, batch):
        self.turn = turn
        self.batch = batch
        self.rescheduled = []
        self.failed = []
        self.completed = []
        self.return_group = True

    def claim_due_turn(self, _lease_seconds, run_id):
        self.last_claim_run_id = run_id
        turn, self.turn = self.turn, None
        return turn

    def turn_run_owner_state(self, _turn_id, _run_id, _lease_generation):
        return None

    def load_batch(self, _turn):
        return self.batch

    def complete_turn(self, turn, reply, presentation, conversation_channel=None):
        del conversation_channel
        self.completed.append((turn, reply, presentation))
        if not self.return_group:
            return None
        messages = tuple(
            _message(index + 10, "assistant", segment)
            for index, segment in enumerate(reply.reply_segments)
        )
        return ChatReplyGroup(
            turn_id=turn.turn_id,
            reply_group_id="reply-1",
            conversation_id=turn.conversation_id,
            messages=messages,
            presentation=presentation,
        )

    def claim_delivery(self, _lease_seconds):
        queue = getattr(self, "delivery_queue", [])
        return queue.pop(0) if queue else None

    def delivery_claim_is_live(self, _delivery_id, _lease_generation):
        return getattr(self, "delivery_claim_live", True)

    def mark_delivery_delivered(self, delivery_id, lease_generation):
        self.delivery_delivered_calls = getattr(self, "delivery_delivered_calls", [])
        self.delivery_delivered_calls.append(delivery_id)
        return True

    def mark_delivery_submitted(self, delivery_id, lease_generation):
        self.delivery_submitted_calls = getattr(self, "delivery_submitted_calls", [])
        self.delivery_submitted_calls.append(delivery_id)
        return True

    def mark_delivery_unknown(self, delivery_id, error_code, lease_generation):
        self.delivery_unknown_calls = getattr(self, "delivery_unknown_calls", [])
        self.delivery_unknown_calls.append((delivery_id, error_code))
        return True

    def mark_delivery_retry(
        self, delivery_id, error_code, delay_seconds, lease_generation
    ):
        self.delivery_retry_calls = getattr(self, "delivery_retry_calls", [])
        self.delivery_retry_calls.append((delivery_id, error_code, delay_seconds))
        return True

    def load_reply_group_by_id(self, user_id, reply_group_id):
        del user_id, reply_group_id
        return getattr(self, "reply_group", None)

    def mark_delivery_failed(self, turn_id, error_code, lease_generation):
        self.delivery_failed_calls = getattr(self, "delivery_failed_calls", [])
        self.delivery_failed_calls.append((turn_id, error_code))
        return True

    def claim_delivery_retry_turn(self, _lease_seconds):
        return None

    def load_reply_group(self, _turn):
        return None

    def mark_delivery_completed(self, turn_id, lease_generation):
        self.delivery_completed_calls = getattr(self, "delivery_completed_calls", [])
        self.delivery_completed_calls.append(turn_id)
        return True

    def fail_turn(self, turn_id, error_code, lease_generation=None):
        self.failed.append((turn_id, error_code))
        return getattr(self, "fail_returns", True)

    def reschedule_turn(self, turn_id, delay_ms, lease_generation=None):
        self.rescheduled.append((turn_id, delay_ms))
        return True


class FakeReplyGenerator:
    def __init__(self, prepared=None, error=None):
        self.prepared = prepared
        self.error = error
        self.finalized = []
        self.prepared_calls = []

    async def prepare(self, **_kwargs):
        self.prepared_calls.append(_kwargs)
        if self.error is not None:
            raise self.error
        return self.prepared

    async def finalize_persisted_turn(self, **kwargs):
        self.finalized.append(kwargs)


class FakeGuard:
    def __init__(self, available=True):
        self.available = available
        self.released = []

    def try_acquire(self, _user_id):
        return self.available

    def release(self, user_id):
        self.released.append(user_id)


class FakeEventBroker:
    def __init__(self, *, accepted: bool = True):
        self.events = []
        self.accepted = accepted

    async def publish(self, user_id, event):
        self.events.append((user_id, event))
        return self.accepted


def _turn_fixture(channel: str = "app_chat") -> ChatTurnJob:
    return ChatTurnJob(
        channel=channel,
        turn_id="turn-1",
        user_id="user-1",
        conversation_id="conv-1",
        status=ChatTurnStatus.RUNNING,
        input_first_message_id=1,
        input_last_message_id=2,
        message_count=2,
        character_count=10,
        attempt_count=1,
        max_attempts=2,
        lease_generation=1,
    )


class ProcessPendingChatTurnsTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_channel_reaches_prepare_for_queued_wechat(self):
        worker, _repository, generator, _guard, _broker = self._build(
            turn_channel="wechat"
        )
        await worker.run_once()
        self.assertEqual(generator.prepared_calls[0]["message_channel"], "wechat")

    async def test_every_message_contributes_provenance_in_a_mixed_batch(self):
        worker, repository, generator, _guard, _broker = self._build()
        batch = repository.batch
        repository.batch = replace(
            batch,
            messages=(
                replace(batch.messages[0], conversation_channel="app_chat"),
                replace(
                    _message(2, "user", "收到的外部消息"),
                    conversation_channel="wechat",
                ),
                replace(
                    _message(3, "user", "转写结果"),
                    conversation_channel="app_chat",
                    message_type="voice_asr",
                    content_parts=(ContentPart(type="sticker", sticker_id="stk-one"),),
                ),
            ),
        )

        self.assertTrue(await worker.run_once())

        self.assertEqual(
            generator.prepared_calls[0]["inbound_sources"],
            (
                UntrustedSource("external_message", "wechat"),
                UntrustedSource("voice_transcript"),
                UntrustedSource("attachment", "sticker"),
            ),
        )

    def _build(
        self,
        *,
        guard_available=True,
        generator_error=None,
        turn_channel="app_chat",
    ):
        turn = _turn_fixture(turn_channel)
        batch = ChatBatchInput(
            turn=turn,
            messages=(_message(1, "user", "hello"),),
            combined_content="hello",
        )
        repository = FakeTurnRepository(turn, batch)
        generator = FakeReplyGenerator(
            prepared=PreparedChatReply(
                reply="one\ntwo",
                reply_segments=("one", "two"),
            ),
            error=generator_error,
        )
        guard = FakeGuard(guard_available)
        broker = FakeEventBroker()
        worker = ProcessPendingChatTurns(
            repository=repository,
            reply_generator=generator,
            request_guard=guard,
            event_broker=broker,
            timing_policy=_timing_policy(),
            lease_seconds=180,
        )
        return worker, repository, generator, guard, broker

    async def test_multiple_stickers_receive_separate_delivery_timings(self):
        for placement in ("before_text", "after_text"):
            with self.subTest(placement=placement):
                worker, repository, generator, _, _ = self._build()
                generator.prepared = PreparedChatReply(
                    reply="好耶",
                    reply_segments=("好耶",),
                    sticker_placement=placement,
                    content_parts=tuple(
                        ContentPart(type="sticker", sticker_id=sid)
                        for sid in ("stk_one", "stk_two")
                    ),
                )
                await worker.run_once()
                presentation = repository.completed[0][2]
                types = (
                    ("sticker", "sticker", "text")
                    if placement == "before_text"
                    else ("text", "sticker", "sticker")
                )
                expected = _timing_policy().build(
                    delivery_types=types, agent_elapsed_ms=0, text_segments=("好耶",)
                )
                self.assertEqual(presentation.message_delays_ms, expected.message_delays_ms)

    async def test_completes_one_turn_and_keeps_delivery_for_delivery_loop(self):
        worker, repository, generator, guard, broker = self._build()

        self.assertTrue(await worker.run_once())

        self.assertEqual(len(repository.completed), 1)
        self.assertEqual(len(generator.finalized), 1)
        self.assertEqual(guard.released, ["user-1"])
        # A2/A3：生成循环只发 typing 事件，投递记录留给独立投递循环。
        self.assertEqual(
            [event.event for _, event in broker.events],
            ["chat.typing.started", "chat.typing.stopped"],
        )
        self.assertEqual(
            getattr(repository, "delivery_submitted_calls", []), []
        )
        self.assertEqual(
            getattr(repository, "delivery_delivered_calls", []), []
        )


    async def test_generation_defers_channel_delivery(self):
        worker, _, _, _, broker = self._build(turn_channel="wechat")

        self.assertTrue(await worker.run_once())

        # 生成阶段不投递；投递记录已随事务写入，由独立领取处理。
        self.assertEqual(broker.events, [])

    async def test_app_turn_generation_does_not_publish_delivery(self):
        worker, _, _, _, broker = self._build(turn_channel="app_chat")

        await worker.run_once()

        self.assertNotIn(
            "chat.delivery.created",
            [event.event for _, event in broker.events],
        )

    async def test_busy_guard_reschedules_without_starting_agent(self):
        worker, repository, generator, guard, broker = self._build(guard_available=False)

        self.assertTrue(await worker.run_once())

        self.assertEqual(repository.rescheduled, [("turn-1", 250)])
        self.assertEqual(repository.completed, [])
        self.assertEqual(generator.finalized, [])
        self.assertEqual(guard.released, [])
        self.assertEqual(broker.events, [])

    async def test_failure_is_recorded_and_does_not_publish_delivery(self):
        worker, repository, _, guard, broker = self._build(
            generator_error=RuntimeError("model failed")
        )

        self.assertTrue(await worker.run_once())

        self.assertEqual(repository.failed, [("turn-1", "RuntimeError")])
        self.assertEqual(guard.released, ["user-1"])
        self.assertEqual(
            [event.event for _, event in broker.events],
            ["chat.typing.started", "chat.turn.failed", "chat.typing.stopped"],
        )


    async def test_old_owner_failure_does_not_publish_events(self):
        worker, repository, _, guard, broker = self._build(
            generator_error=RuntimeError("late failure")
        )
        repository.fail_returns = False

        self.assertTrue(await worker.run_once())

        self.assertEqual(repository.failed, [("turn-1", "RuntimeError")])
        self.assertEqual(
            [event.event for _, event in broker.events], ["chat.typing.started"]
        )
        self.assertEqual(guard.released, ["user-1"])


class ProcessPendingChatDeliveriesTests(unittest.IsolatedAsyncioTestCase):
    def _build(
        self,
        *,
        channel="wechat",
        channel_delivery=None,
        attempt_count=0,
        broker_error=None,
        broker_accepted=True,
    ):
        turn = _turn_fixture(channel)
        batch = ChatBatchInput(
            turn=turn,
            messages=(_message(1, "user", "hello"),),
            combined_content="hello",
        )
        repository = FakeTurnRepository(turn, batch)
        repository.reply_group = repository.complete_turn(
            turn,
            PreparedChatReply(reply="one", reply_segments=("one",)),
            _timing_policy().build(
                delivery_types=("text",), agent_elapsed_ms=0, text_segments=("one",)
            ),
        )
        repository.delivery_queue = [
            {
                "delivery_id": "dlv_1",
                "turn_id": "turn-1",
                "user_id": "user-1",
                "channel": channel,
                "reply_group_id": "reply_fake",
                "status": "sending",
                "attempt_count": attempt_count,
                "max_attempts": 5,
                "lease_generation": 1,
            }
        ]
        broker = FakeEventBroker(accepted=broker_accepted)
        if broker_error is not None:
            async def _fail_publish(_user_id, _event):
                raise broker_error

            broker.publish = _fail_publish
        worker = ProcessPendingChatDeliveries(
            repository=repository,
            event_broker=broker,
            lease_seconds=180,
            channel_delivery=channel_delivery,
            retry_delay_seconds=30,
            max_retry_delay_seconds=600,
        )
        return worker, repository, broker

    async def test_no_due_delivery_returns_false(self):
        worker, repository, _ = self._build()
        repository.delivery_queue = []

        self.assertFalse(await worker.run_once())

    async def test_channel_ok_is_submitted_not_delivered(self):
        calls = []

        async def delivery(_user_id, channel, _prepared, group):
            calls.append((channel, len(group.messages)))
            return True

        worker, repository, _ = self._build(channel_delivery=delivery)

        self.assertTrue(await worker.run_once())

        self.assertEqual(calls, [("wechat", 1)])
        self.assertEqual(repository.delivery_submitted_calls, ["dlv_1"])
        self.assertEqual(getattr(repository, "delivery_delivered_calls", []), [])

    async def test_delivery_receipt_marks_delivered(self):
        async def delivery(_user_id, _channel, _prepared, _group):
            return ChatDeliveryOutcome.DELIVERED

        worker, repository, _ = self._build(channel_delivery=delivery)

        self.assertTrue(await worker.run_once())

        self.assertEqual(repository.delivery_delivered_calls, ["dlv_1"])
        self.assertEqual(
            getattr(repository, "delivery_submitted_calls", []), []
        )

    async def test_delivery_failure_schedules_exponential_backoff(self):
        async def delivery(_user_id, _channel, _prepared, _group):
            return ChatDeliveryOutcome.RETRY

        worker, repository, _ = self._build(
            channel_delivery=delivery, attempt_count=2
        )

        self.assertTrue(await worker.run_once())

        self.assertEqual(
            repository.delivery_retry_calls,
            [("dlv_1", "channel_delivery_failed", 120)],
        )
        self.assertEqual(
            getattr(repository, "delivery_submitted_calls", []), []
        )

    async def test_delivery_exception_marks_unknown_without_retry(self):
        async def delivery(_user_id, _channel, _prepared, _group):
            raise RuntimeError("bridge unavailable")

        worker, repository, _ = self._build(channel_delivery=delivery)

        self.assertTrue(await worker.run_once())

        self.assertEqual(
            repository.delivery_unknown_calls,
            [("dlv_1", "channel_delivery_raised")],
        )
        self.assertEqual(getattr(repository, "delivery_retry_calls", []), [])
        self.assertEqual(getattr(repository, "delivery_submitted_calls", []), [])

    async def test_missing_reply_group_schedules_retry(self):
        worker, repository, _ = self._build()
        repository.reply_group = None

        self.assertTrue(await worker.run_once())

        self.assertEqual(
            repository.delivery_retry_calls,
            [("dlv_1", "reply_group_missing", 30)],
        )

    async def test_expired_delivery_claim_skips_channel_call(self):
        calls = []

        async def delivery(_user_id, _channel, _prepared, _group):
            calls.append("called")
            return True

        worker, repository, _ = self._build(channel_delivery=delivery)
        repository.reply_group = object()
        repository.delivery_claim_live = False

        self.assertTrue(await worker.run_once())

        self.assertEqual(calls, [])
        self.assertEqual(getattr(repository, "delivery_retry_calls", []), [])
        self.assertEqual(
            getattr(repository, "delivery_submitted_calls", []), []
        )
        self.assertEqual(getattr(repository, "delivery_delivered_calls", []), [])

    async def test_app_sse_publish_success_marks_submitted(self):
        calls = []

        async def delivery(_user_id, _channel, _prepared, _group):
            calls.append("channel")
            return ChatDeliveryOutcome.DELIVERED

        worker, repository, broker = self._build(
            channel="app_chat", channel_delivery=delivery
        )

        self.assertTrue(await worker.run_once())

        self.assertEqual(calls, [])
        events = [event for _, event in broker.events]
        self.assertEqual([event.event for event in events], ["chat.delivery.created"])
        self.assertEqual(len(events[0].data["messages"]), 1)
        self.assertEqual(repository.delivery_submitted_calls, ["dlv_1"])
        self.assertEqual(getattr(repository, "delivery_delivered_calls", []), [])

    async def test_app_sse_publish_failure_schedules_retry(self):
        worker, repository, _ = self._build(
            channel="app_chat", broker_error=RuntimeError("broker closed")
        )

        self.assertTrue(await worker.run_once())

        self.assertEqual(
            repository.delivery_retry_calls,
            [("dlv_1", "app_sse_publish_failed", 30)],
        )
        self.assertEqual(
            getattr(repository, "delivery_submitted_calls", []), []
        )

    async def test_app_sse_without_receiving_subscriber_schedules_retry(self):
        worker, repository, _ = self._build(
            channel="app_chat", broker_accepted=False
        )

        self.assertTrue(await worker.run_once())

        self.assertEqual(
            repository.delivery_retry_calls,
            [("dlv_1", "app_sse_no_subscribers", 30)],
        )
        self.assertEqual(
            getattr(repository, "delivery_submitted_calls", []), []
        )


class ChatStickerPersistenceTests(unittest.TestCase):
    def test_every_sticker_is_saved_in_its_own_message(self):
        for placement in ("before_text", "after_text"):
            with self.subTest(placement=placement):
                cursor = MagicMock()
                cursor.__enter__.return_value = cursor
                cursor.fetchone.side_effect = [
                    {
                        "status": "running",
                        "lease_generation": 1,
                        "agent_run_id": "",
                        "lease_expires_at": datetime.now(UTC) + timedelta(minutes=5),
                    },
                    *[{"created_at": datetime.now(UTC)} for _ in range(3)],
                ]
                cursor.rowcount = 1
                conn = MagicMock()
                conn.cursor.return_value = cursor
                parts = tuple(
                    ContentPart(type="sticker", sticker_id=sid) for sid in ("stk_one", "stk_two")
                )
                reply = PreparedChatReply(
                    reply="好耶",
                    reply_segments=("好耶",),
                    content_parts=parts,
                    sticker_placement=placement,
                )
                types = (
                    ("sticker", "sticker", "text")
                    if placement == "before_text"
                    else ("text", "sticker", "sticker")
                )
                presentation = _timing_policy().build(
                    delivery_types=types, agent_elapsed_ms=0, text_segments=reply.reply_segments
                )
                repo = async_postgres_repository.postgres_repositories
                with (
                    patch.object(async_postgres_repository, "transaction") as tx,
                    patch.object(
                        repo,
                        "_add_message_record",
                        side_effect=[(10, "msg10"), (11, "msg11"), (12, "msg12")],
                    ) as save,
                    patch.object(repo, "_add_message_attachments") as attach,
                    patch.object(repo, "_add_source_attachments"),
                ):
                    tx.return_value.__enter__.return_value = conn
                    group = async_postgres_repository.PostgresAsyncChatRepository().complete_turn(
                        _turn_fixture(), reply, presentation
                    )
                self.assertEqual([m.message_type for m in group.messages], list(types))
                self.assertEqual(
                    [p.sticker_id for m in group.messages for p in m.content_parts],
                    ["stk_one", "stk_two"],
                )
                self.assertEqual(save.call_count, 3)
                self.assertEqual(
                    [c.args[3] for c in attach.call_args_list if c.args[3]],
                    [(parts[0],), (parts[1],)],
                )
                self.assertEqual(len(group.presentation.message_delays_ms), 3)


class ChannelBatchIsolationTests(unittest.TestCase):
    """APP 与微信交错发送时，批次必须按渠道隔离。"""

    def test_batch_lookup_and_insert_carry_channel(self):
        from features.chat.infrastructure.async_postgres_repository import (
            PostgresAsyncChatRepository,
        )

        captured: list[tuple[str, tuple | None]] = []

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, query, params=None):
                captured.append((query, params))

            def fetchone(self):
                return None

        class _Connection:
            def cursor(self):
                return _Cursor()

        PostgresAsyncChatRepository()._append_or_create_turn(
            conn=_Connection(),
            user_id="user-a",
            conversation_id="conv-a",
            channel="wechat",
            message_id=1,
            character_count=2,
            quiet_window_ms=2500,
            maximum_window_ms=10000,
            maximum_batch_messages=8,
            maximum_batch_characters=6000,
        )

        lookup_sql, lookup_params = captured[0]
        self.assertIn("AND channel = %s", lookup_sql)
        self.assertIn("wechat", lookup_params)

        insert_sql, insert_params = captured[1]
        self.assertIn("channel", insert_sql)
        self.assertIn("wechat", insert_params)


if __name__ == "__main__":
    unittest.main()
