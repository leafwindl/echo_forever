# ruff: noqa: ARG001, ARG002, ARG005
import asyncio
import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.agent.application.execute_tool import ToolExecutor
from features.agent.application.orchestrate_chat import OrchestrateChatWithAgent
from features.agent.application.turn_fallbacks import TurnFallbacks
from features.agent.domain.call_routing import CallToolMode, route_call_tools
from features.agent.domain.entities import (
    AgentModelResponse,
    AgentRunStatus,
    AgentToolCall,
    AgentToolResult,
    AgentToolStatus,
    ToolSpecification,
)
from features.agent.domain.services import (
    AgentModelTimeoutError,
)
from features.agent.domain.tools import ToolDefinition, ToolExecutionContext, ToolRegistry
from features.agent.domain.turn_policy import TurnPolicy
from features.agent.infrastructure.container import get_chat_agent
from features.agent.infrastructure.model import ProviderAgentConversationModel
from features.agent.infrastructure.tools import (
    register_beat_tools,
    register_schedule_tools,
    register_sticker_tools,
    register_web_search_tool,
)
from features.stickers.domain.entities import Sticker
from providers.llm_provider import LLMProviderTimeoutError, OpenAICompatibleLLMProvider
from providers.web_search_provider import WebSearchItem, WebSearchResult
from shared.prompting.renderer import DELIVERY_CHAT_POLICY, DELIVERY_PROACTIVE_POLICY


class SequenceAgentModel:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def complete(
        self,
        messages,
        tools,
        *,
        structured_output=False,
        tool_choice="auto",
    ):
        self.calls.append(
            {
                "messages": list(messages),
                "tools": tuple(tools),
                "structured_output": structured_output,
                "tool_choice": tool_choice,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class FakeAgentRunRepository:
    def __init__(self):
        self.tool_calls = []
        self.finishes = []
        self.finish_statuses = []
        self.heartbeats = []
        self.cancelled = []
        self.started_kwargs = {}
        self.status = "running"
        self.finish_returns = True
        self.bound = False
        self.cancelled_progress = None
        self.fail_start = False
        self.injected_state = None
        self.state_unavailable = False

    def start(
        self,
        run_id,
        user_id,
        objective,
        trigger_type,
        max_steps,
        *,
        owner_ref=None,
        owner_kind=None,
        budget=None,
    ):
        if self.fail_start:
            raise TimeoutError("start timeout")
        self.started = (user_id, objective, trigger_type, max_steps)
        self.started_run_id = run_id
        self.started_kwargs = {
            "owner_ref": owner_ref,
            "owner_kind": owner_kind,
            "budget": budget,
        }
        self.status = "running"
        return run_id

    def record_tool_call(
        self,
        run_id,
        tool_name,
        arguments,
        output,
        error_code=None,
        status=None,
        tool_call_id=None,
    ):
        self.tool_calls.append(
            {
                "run_id": run_id,
                "tool_name": tool_name,
                "arguments": arguments,
                "output": output,
                "error_code": error_code,
                "status": status,
                "tool_call_id": tool_call_id,
            }
        )

    def touch_heartbeat(self, run_id):
        self.heartbeats.append(run_id)

    def finish(
        self,
        run_id,
        step_count,
        *,
        status=None,
        error_code=None,
        cancel_reason=None,
    ):
        self.finishes.append((run_id, step_count, error_code))
        self.finish_statuses.append(str(status) if status is not None else None)
        self.status = str(status) if status is not None else self.status
        return self.finish_returns

    def cancel(self, run_id, reason, step_count=0):
        self.cancelled.append((run_id, reason))
        self.status = "cancelled"
        return True

    def mark_reaped(self, run_id, error_code):
        self.status = "failed"
        return True

    def mark_owner_bound(self, run_id):
        self.bound = True
        return True

    def update_cancelled_progress(self, run_id, step_count):
        self.cancelled_progress = step_count
        return True

    def get_status(self, run_id):
        return self.status

    def get_run_state(self, run_id):
        if self.state_unavailable:
            return None
        if self.injected_state is not None:
            return self.injected_state
        return {
            "status": self.status,
            "error_code": None,
            "cancel_reason": None,
            "step_count": 0,
            "owner_bound_at": datetime.now(UTC),
            "started_at": datetime.now(UTC),
        }

    def list_running(self, after_id=0, limit=200):
        return []


class FakeWebSearch:
    def __init__(self, results=()):
        self.results = tuple(results)
        self.requests = []

    async def search(self, request):
        self.requests.append(request)
        return WebSearchResult(
            results=self.results,
            retrieved_at="2026-08-05T12:00:00+00:00",
        )


def _sticker(sticker_id="stk_happy"):
    return Sticker(
        sticker_id=sticker_id,
        owner_type="echo",
        source="uploaded",
        url="https://example.test/happy.png",
        content_type="image/png",
        description="一只小狗在笑",
        semantic_tags=("开心",),
        status="active",
        created_at=datetime.now(UTC),
    )


def _tool_names(descriptions):
    return [item["function"]["name"] for item in descriptions]


def _delivery(*segments, placement="after_text"):
    del placement
    return "\n\n".join(segments)


def _build_orchestrator(
    model,
    search=lambda _user_id, _query, _limit: [],
    send=lambda _user_id, _sticker_id: None,
    web_search=None,
    max_steps=6,
    max_tool_calls=4,
    run_timeout_seconds=45,
):
    repository = FakeAgentRunRepository()
    registry = ToolRegistry()
    register_sticker_tools(registry, search=search, send=send)
    register_beat_tools(registry)
    register_web_search_tool(registry, web_search or FakeWebSearch())
    return (
        OrchestrateChatWithAgent(
            repository=repository,
            model=model,
            registry=registry,
            executor=ToolExecutor(registry),
            max_steps=max_steps,
            max_tool_calls=max_tool_calls,
            run_timeout_seconds=run_timeout_seconds,
        ),
        repository,
        registry,
    )


class AgentDomainTests(unittest.TestCase):
    def test_tool_registry_hides_sticker_tools_in_call_mode(self):
        _, _, registry = _build_orchestrator(SequenceAgentModel([AgentModelResponse(text="你好")]))

        self.assertIn("send_sticker", _tool_names(registry.model_descriptions("chat")))
        self.assertNotIn("send_sticker", _tool_names(registry.model_descriptions("call")))
        self.assertNotIn("search_stickers", _tool_names(registry.model_descriptions("call")))

    def test_call_router_keeps_normal_dialogue_on_fast_path(self):
        route = route_call_tools(
            "今天有点累，陪我聊会儿",
            web_search_available=True,
            schedule_tools_available=True,
        )

        self.assertEqual(route.mode, CallToolMode.FAST_CHAT)
        self.assertEqual(route.allowed_tool_names, ())

    def test_call_router_exposes_only_requested_search_capability(self):
        route = route_call_tools(
            "帮我查一下今天有什么新闻",
            web_search_available=True,
            schedule_tools_available=True,
        )

        self.assertEqual(route.mode, CallToolMode.WEB_SEARCH)
        self.assertEqual(route.allowed_tool_names, ("search_web",))
        self.assertEqual(route.maximum_tool_calls, 1)

    def test_call_router_never_pretends_disabled_search_is_available(self):
        route = route_call_tools(
            "搜索一下最新消息",
            web_search_available=False,
            schedule_tools_available=True,
        )

        self.assertEqual(route.mode, CallToolMode.WEB_SEARCH)
        self.assertEqual(route.allowed_tool_names, ())
        self.assertIn("不要用模型内部知识冒充搜索结果", route.instruction)

    def test_call_router_only_exposes_schedule_list_on_the_first_manage_step(self):
        route = route_call_tools(
            "取消我明天的提醒",
            web_search_available=True,
            schedule_tools_available=True,
        )

        self.assertEqual(route.mode, CallToolMode.SCHEDULE_MANAGE)
        self.assertEqual(route.allowed_tool_names, ("list_chat_schedules",))
        self.assertEqual(route.maximum_tool_calls, 2)

    def test_tool_registry_filters_call_tools_by_route(self):
        _, _, registry = _build_orchestrator(SequenceAgentModel([AgentModelResponse(text="你好")]))

        descriptions = registry.model_descriptions("call", ("search_web",))

        self.assertEqual(_tool_names(descriptions), ["search_web"])

    def test_initial_messages_keeps_safety_first(self):
        messages = TurnPolicy(max_steps=6, max_tool_calls=4).initial_messages(
            messages=[
                {"role": "system", "content": "safety-first"},
                {"role": "user", "content": "hi"},
            ],
            conversation_mode="chat",
            call_route_instruction="route-hint",
        )

        self.assertEqual("safety-first", messages[0]["content"])
        self.assertEqual("route-hint", messages[1]["content"])
        self.assertEqual("hi", messages[2]["content"])

    def test_sticker_policy_has_no_elapsed_turn_quota(self):
        messages = TurnPolicy(max_steps=6, max_tool_calls=4).initial_messages(
            messages=[{"role": "user", "content": "今天心情不错"}],
            conversation_mode="chat",
            sticker_intent="",
        )

        self.assertEqual("今天心情不错", messages[0]["content"])
        self.assertNotIn("主动表情包优先窗口", messages[0]["content"])
        self.assertIn("send_sticker", DELIVERY_CHAT_POLICY)
        self.assertIn("after_text_index", DELIVERY_CHAT_POLICY)

    def test_proactive_mode_forbids_assuming_current_user_activity(self):
        messages = TurnPolicy(max_steps=6, max_tool_calls=4).initial_messages(
            messages=[{"role": "system", "content": "internal proactive trigger"}],
            conversation_mode="proactive",
            sticker_intent="",
        )

        self.assertEqual("internal proactive trigger", messages[0]["content"])
        self.assertIn("不是用户消息", DELIVERY_PROACTIVE_POLICY)
        self.assertIn("不推断用户当前是否醒着", DELIVERY_PROACTIVE_POLICY)


class AgentProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_agent_model_disables_thinking_and_uses_its_token_budget(self):
        class RecordingProvider:
            def __init__(self):
                self.kwargs = None

            async def chat_completion_message(self, **kwargs):
                self.kwargs = kwargs
                return type(
                    "Response",
                    (),
                    {
                        "content": "done",
                        "tool_calls": (),
                        "finish_reason": "stop",
                        "request_id": "req_test",
                    },
                )()

        provider = RecordingProvider()
        with patch(
            "features.agent.infrastructure.model.get_llm_provider",
            return_value=provider,
        ):
            await ProviderAgentConversationModel(
                max_tokens=1000,
                temperature=0.1,
                disable_thinking=True,
            ).complete(
                messages=[{"role": "user", "content": "你好"}],
                tools=(),
            )

        self.assertEqual(provider.kwargs["max_tokens"], 1000)
        self.assertEqual(provider.kwargs["temperature"], 0.1)
        self.assertIsNone(provider.kwargs["response_format"])
        self.assertEqual(provider.kwargs["thinking"], {"type": "disabled"})

    async def test_agent_model_forwards_a_named_native_tool_choice(self):
        class RecordingProvider:
            def __init__(self):
                self.kwargs = None

            async def chat_completion_message(self, **kwargs):
                self.kwargs = kwargs
                return type(
                    "Response",
                    (),
                    {
                        "content": "",
                        "tool_calls": (),
                        "finish_reason": "tool_calls",
                        "request_id": "req_tool_choice",
                    },
                )()

        provider = RecordingProvider()
        tool_choice = {
            "type": "function",
            "function": {"name": "send_sticker"},
        }
        with patch(
            "features.agent.infrastructure.model.get_llm_provider",
            return_value=provider,
        ):
            await ProviderAgentConversationModel().complete(
                messages=[{"role": "user", "content": "发一个表情包"}],
                tools=(),
                tool_choice=tool_choice,
            )

        self.assertEqual(provider.kwargs["tool_choice"], tool_choice)

    async def test_structured_agent_output_still_disables_thinking(self):
        class RecordingProvider:
            def __init__(self):
                self.kwargs = None

            async def chat_completion_message(self, **kwargs):
                self.kwargs = kwargs
                return type(
                    "Response",
                    (),
                    {
                        "content": "{}",
                        "tool_calls": (),
                        "finish_reason": "stop",
                        "request_id": "req_test",
                    },
                )()

        provider = RecordingProvider()
        with patch(
            "features.agent.infrastructure.model.get_llm_provider",
            return_value=provider,
        ):
            await ProviderAgentConversationModel(max_tokens=2500).complete(
                messages=[{"role": "user", "content": "写信"}],
                tools=(),
                structured_output=True,
            )

        self.assertEqual(provider.kwargs["max_tokens"], 2500)
        self.assertEqual(provider.kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(provider.kwargs["thinking"], {"type": "disabled"})

    def test_chat_agent_container_uses_dedicated_budget_and_disables_thinking(self):
        get_chat_agent.cache_clear()
        try:
            agent = get_chat_agent()
            model = agent.runtime.loop.model
            self.assertEqual(model.max_tokens, 1800)
            self.assertTrue(model.disable_thinking)
        finally:
            get_chat_agent.cache_clear()

    async def test_provider_sends_native_json_response_format(self):
        class RecordingResponse:
            headers = {}

            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return {
                    "id": "req_json",
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": (
                                    '{"text_segments":["你好"],"sticker_placement":"after_text"}'
                                )
                            },
                        }
                    ],
                }

        class RecordingClient:
            def __init__(self):
                self.payload = None

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                del exc_type, exc, traceback

            async def post(self, url, headers, json):
                del url, headers
                self.payload = json
                return RecordingResponse()

        client = RecordingClient()
        with patch(
            "providers.llm_provider.httpx.AsyncClient",
            return_value=client,
        ):
            await OpenAICompatibleLLMProvider().chat_completion_message(
                messages=[{"role": "user", "content": "你好"}],
                response_format={"type": "json_object"},
                thinking={"type": "disabled"},
            )

        self.assertEqual(client.payload["response_format"], {"type": "json_object"})
        self.assertEqual(client.payload["thinking"], {"type": "disabled"})

    async def test_provider_streams_text_deltas_and_reassembles_tool_calls(self):
        class StreamingResponse:
            headers = {"x-request-id": "req_stream"}
            status_code = 200

            def raise_for_status(self):
                return None

            async def aiter_lines(self):
                yield (
                    'data: {"id":"req_stream","choices":'
                    '[{"delta":{"content":"你好"},"finish_reason":null}]}'
                )
                yield 'data: {"choices":[{"delta":{"content":"，Echo"},"finish_reason":null}]}'
                yield (
                    'data: {"choices":[{"delta":{"tool_calls":'
                    '[{"index":0,"id":"call_1","function":{"name":"get_time",'
                    '"arguments":"{\\"zone\\":\\"Asia/Shanghai\\"}"}}]},'
                    '"finish_reason":"tool_calls"}]}'
                )
                yield "data: [DONE]"

        class StreamContext:
            async def __aenter__(self):
                return StreamingResponse()

            async def __aexit__(self, exc_type, exc, traceback):
                del exc_type, exc, traceback

        class StreamingClient:
            def __init__(self, *_args, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                del exc_type, exc, traceback

            def stream(self, *_args, **_kwargs):
                return StreamContext()

        deltas = []

        async def record_delta(text):
            deltas.append(text)

        with patch("providers.llm_provider.httpx.AsyncClient", StreamingClient):
            result = await OpenAICompatibleLLMProvider().stream_chat_completion_message(
                messages=[{"role": "user", "content": "你好"}],
                on_text_delta=record_delta,
            )

        self.assertEqual(deltas, ["你好", "，Echo"])
        self.assertEqual(result.content, "你好，Echo")
        self.assertEqual(result.request_id, "req_stream")
        self.assertEqual(result.tool_calls[0].name, "get_time")
        self.assertEqual(result.tool_calls[0].arguments["zone"], "Asia/Shanghai")

    async def test_http_timeout_is_preserved_as_provider_timeout(self):
        class TimeoutClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                del exc_type, exc, traceback

            async def post(self, url, headers, json):
                del headers, json
                raise httpx.ReadTimeout("provider timeout", request=httpx.Request("POST", url))

        with (
            patch(
                "providers.llm_provider.httpx.AsyncClient",
                return_value=TimeoutClient(),
            ),
            self.assertRaises(LLMProviderTimeoutError),
        ):
            await OpenAICompatibleLLMProvider().chat_completion_message(
                messages=[{"role": "user", "content": "你好"}],
            )

    async def test_provider_timeout_is_mapped_to_agent_model_timeout(self):
        class TimeoutProvider:
            async def chat_completion_message(self, **kwargs):
                del kwargs
                raise LLMProviderTimeoutError("provider timeout")

        with (
            patch(
                "features.agent.infrastructure.model.get_llm_provider",
                return_value=TimeoutProvider(),
            ),
            self.assertRaises(AgentModelTimeoutError),
        ):
            await ProviderAgentConversationModel().complete(
                messages=[{"role": "user", "content": "你好"}],
                tools=(),
            )


class AgentOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    def test_completed_schedule_side_effect_has_deterministic_confirmation(self):
        created = AgentToolResult(
            call_id="schedule",
            tool_name="create_chat_schedule",
            status=AgentToolStatus.COMPLETED,
            data={"created": True, "label": "十一点半叫我"},
        )
        cancelled = AgentToolResult(
            call_id="cancel",
            tool_name="cancel_chat_schedule",
            status=AgentToolStatus.COMPLETED,
            data={"cancelled": True},
        )

        self.assertEqual(
            TurnFallbacks().confirmation_for_completed_tool([created]),
            "好，已经帮你设置好了：十一点半叫我。",
        )
        self.assertEqual(
            TurnFallbacks().confirmation_for_completed_tool([cancelled]),
            "好，这个提醒已经取消了。",
        )

    async def test_emit_chat_beats_becomes_the_final_reply_without_extra_model_call(
        self,
    ):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    text="",
                    tool_calls=(
                        AgentToolCall(
                            call_id="beats-1",
                            tool_name="emit_chat_beats",
                            arguments={"beats": ["第一句。", "第二句。", "第三句。"]},
                        ),
                    ),
                )
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="随便聊聊",
            messages=[{"role": "user", "content": "随便聊聊"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(
            result.reply_segments,
            ("第一句。", "第二句。", "第三句。"),
        )
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][0], repository.started_run_id)

    async def test_daily_letter_truncation_fails_without_repeating_empty_calls(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    text="",
                    finish_reason="length",
                    provider_request_id="req_truncated",
                )
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model, max_steps=2)

        result = await orchestrator.execute(
            user_id="user_a",
            message="Generate daily letter",
            messages=[{"role": "user", "content": "写信"}],
            conversation_mode="daily_letter",
            tools_enabled=False,
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "llm_output_truncated")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][1:], (1, "llm_output_truncated"))

    async def test_normal_chat_and_tools_share_one_agent_runtime(self):
        model = SequenceAgentModel([AgentModelResponse(text=_delivery("今天听起来心情不错。"))])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="今天心情不错",
            messages=[{"role": "user", "content": "今天心情不错"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "今天听起来心情不错。")
        self.assertEqual(result.content_parts, ())
        self.assertIn("emit_chat_beats", _tool_names(model.calls[0]["tools"]))
        self.assertEqual(repository.tool_calls, [])
        self.assertEqual(repository.finishes[0][2], None)

    async def test_model_can_choose_sticker_send_and_finish_in_same_runtime(self):
        sticker = _sticker()
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_send",
                            tool_name="send_sticker",
                            arguments={
                                "intent": "开心有感染力",
                                "placement": "before_text",
                            },
                        ),
                    )
                ),
                AgentModelResponse(text=_delivery("这个笑得很有感染力，给你。")),
            ]
        )
        searches = []
        sends = []

        def search(user_id, query, limit):
            searches.append((user_id, query, limit))
            return [sticker]

        def send(user_id, sticker_id):
            sends.append((user_id, sticker_id))
            return sticker

        orchestrator, repository, _ = _build_orchestrator(
            model,
            search=search,
            send=send,
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="给我发一个开心的表情包",
            messages=[
                {"role": "assistant", "content": "我没有发送图片的能力。"},
                {"role": "user", "content": "给我发一个开心的表情包"},
            ],
        )

        self.assertEqual(result.reply_text, "这个笑得很有感染力，给你。")
        self.assertEqual(result.content_parts[0].sticker_id, sticker.sticker_id)
        self.assertEqual(result.sticker_placement, "before_text")
        self.assertEqual(searches, [("user_a", "开心", 3)])
        self.assertEqual(sends, [("user_a", sticker.sticker_id)])
        self.assertEqual([call["status"] for call in repository.tool_calls], ["completed"])
        self.assertEqual(
            model.calls[0]["tool_choice"],
            "auto",
        )
        final_messages = model.calls[-1]["messages"]
        self.assertEqual(final_messages[-1]["role"], "tool")
        self.assertIn("attached_to_current_reply", final_messages[-1]["content"])
        self.assertEqual("assistant", model.calls[0]["messages"][0]["role"])

    async def test_no_tool_call_is_forced_or_synthesized_when_model_chooses_text(self):
        model = SequenceAgentModel([AgentModelResponse(text="想要什么样的表情？")])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="给我来个表情包",
            messages=[{"role": "user", "content": "给我来个表情包"}],
        )

        self.assertEqual(result.reply_text, "想要什么样的表情？")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(model.calls[0]["tool_choice"], "auto")
        self.assertEqual(repository.tool_calls, [])

    async def test_unbacked_sticker_claim_is_rewritten_once_before_delivery(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(text="（附上一张安静的表情包）今晚就慢一点。"),
                AgentModelResponse(text="今晚就慢一点，我陪你安静一会儿。"),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="今天有点累",
            messages=[{"role": "user", "content": "今天有点累"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "今晚就慢一点，我陪你安静一会儿。")
        self.assertEqual(result.content_parts, ())
        self.assertEqual(model.calls[1]["tools"], ())
        self.assertIn("没有成功的发送凭证", model.calls[1]["messages"][-1]["content"])
        self.assertEqual(repository.tool_calls, [])

    async def test_repeated_unbacked_sticker_claim_uses_deterministic_safe_reply(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(text="这张给你。"),
                AgentModelResponse(text="再附上一张给你。"),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="今天有点累",
            messages=[{"role": "user", "content": "今天有点累"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "我在，继续和你说。")
        self.assertEqual(result.content_parts, ())

    async def test_high_level_send_no_result_returns_to_same_model(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_send",
                            tool_name="send_sticker",
                            arguments={
                                "intent": "困惑",
                            },
                        ),
                    )
                ),
                AgentModelResponse(text=_delivery("这次没找到语义合适的，我先不乱发。")),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="发个困惑的表情包",
            messages=[{"role": "user", "content": "发个困惑的表情包"}],
        )

        self.assertEqual(result.reply_text, "这次没找到语义合适的，我先不乱发。")
        self.assertEqual(result.content_parts, ())
        self.assertEqual(repository.tool_calls[0]["status"], "no_result")

    async def test_no_result_attempts_share_the_technical_execution_budget(self):
        registry = ToolRegistry()
        register_sticker_tools(registry, search=lambda *_: [])
        executor = ToolExecutor(registry)
        prior_results = []
        for index in range(5):
            result = await executor.execute(
                ToolExecutionContext(user_id="user_a", prior_results=tuple(prior_results)),
                AgentToolCall(
                    call_id=f"send_{index}",
                    tool_name="send_sticker",
                    arguments={"intent": f"intent_{index}"},
                ),
            )
            prior_results.append(result)
        self.assertEqual([r.status for r in prior_results[:4]], [AgentToolStatus.NO_RESULT] * 4)
        self.assertEqual(prior_results[-1].error_code, "tool_call_limit")

    async def test_no_match_does_not_send_an_unrelated_image(self):
        searches, sends = [], []

        def search(_user_id, query, _limit):
            searches.append(query)
            return [] if query else [_sticker()]

        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="send", tool_name="send_sticker", arguments={"intent": "困惑"}
                        ),
                    )
                ),
                AgentModelResponse(text="没找到合适的，我先用文字说。"),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(
            model, search=search, send=lambda *args: sends.append(args)
        )
        result = await orchestrator.execute(
            user_id="user_a", message="发个困惑的表情包", messages=[]
        )
        self.assertEqual(result.content_parts, ())
        self.assertEqual(searches, ["困惑"])
        self.assertEqual(sends, [])
        self.assertEqual(repository.tool_calls[0]["status"], "no_result")

    async def test_call_mode_rejects_sticker_tool_even_if_model_hallucinates_it(self):
        sent = []
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_bad",
                            tool_name="send_sticker",
                            arguments={
                                "intent": "开心",
                            },
                        ),
                    )
                ),
                AgentModelResponse(text="通话里先继续说话，图片不会发送。"),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(
            model,
            send=lambda _user_id, sticker_id: sent.append(sticker_id),
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="发个表情包",
            messages=[{"role": "user", "content": "发个表情包"}],
            conversation_mode="call",
        )

        self.assertNotIn("send_sticker", _tool_names(model.calls[0]["tools"]))
        self.assertEqual(result.content_parts, ())
        self.assertEqual(sent, [])
        self.assertEqual(repository.tool_calls[0]["error_code"], "tool_not_allowed_in_mode")

    async def test_long_sticker_intent_falls_back_to_embedded_keyword(self):
        sticker = _sticker()
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_sticker",
                            tool_name="send_sticker",
                            arguments={
                                "intent": "开心得意，准备斗嘴的调皮表情",
                                "placement": "after_text",
                            },
                        ),
                    )
                ),
                AgentModelResponse(text=_delivery("给你一张。")),
            ]
        )
        queries = []

        def search(_user_id, query, _limit):
            queries.append(query)
            return [sticker] if query == "开心" else []

        orchestrator, _, _ = _build_orchestrator(
            model,
            search=search,
            send=lambda _user_id, _sticker_id: sticker,
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="来张表情包",
            messages=[{"role": "user", "content": "来张表情包"}],
        )

        self.assertEqual(result.content_parts[0].sticker_id, sticker.sticker_id)
        self.assertIn("开心", queries)

    async def test_sticker_can_be_positioned_between_emitted_beats(self):
        sticker = _sticker()
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_sticker",
                            tool_name="send_sticker",
                            arguments={
                                "intent": "开心",
                                "placement": "after_text",
                                "after_text_index": 1,
                            },
                        ),
                        AgentToolCall(
                            call_id="call_beats",
                            tool_name="emit_chat_beats",
                            arguments={"beats": ["第一句。", "第二句。", "第三句。"]},
                        ),
                    )
                ),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(
            model,
            search=lambda _user_id, _query, _limit: [sticker],
            send=lambda _user_id, _sticker_id: sticker,
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="来斗嘴",
            messages=[{"role": "user", "content": "来斗嘴"}],
        )

        self.assertEqual(result.reply_segments, ("第一句。", "第二句。", "第三句。"))
        self.assertEqual(result.content_parts[0].after_text_index, 1)
        self.assertEqual(result.content_parts[0].sticker_id, sticker.sticker_id)

    async def test_model_can_send_stickers_on_consecutive_chat_turns(self):
        sticker = _sticker()
        model = SequenceAgentModel(
            [
                response
                for _ in range(2)
                for response in (
                    AgentModelResponse(
                        tool_calls=(
                            AgentToolCall(
                                call_id="send",
                                tool_name="send_sticker",
                                arguments={"intent": "开心"},
                            ),
                        )
                    ),
                    AgentModelResponse(text="嘿嘿。"),
                )
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(
            model, search=lambda *_: [sticker], send=lambda *_: sticker
        )
        first = await orchestrator.execute(user_id="user_a", message="今天不错", messages=[])
        second = await orchestrator.execute(user_id="user_a", message="再开心一下", messages=[])
        self.assertEqual(first.content_parts[0].sticker_id, sticker.sticker_id)
        self.assertEqual(second.content_parts[0].sticker_id, sticker.sticker_id)
        self.assertEqual([r["status"] for r in repository.tool_calls], ["completed"] * 2)

    async def test_send_tool_only_sends_top_ranked_search_result(self):
        allowed = _sticker("stk_allowed")
        sent = []
        registry = ToolRegistry()
        register_sticker_tools(
            registry,
            search=lambda _user_id, _query, _limit: [allowed],
            send=lambda _user_id, sticker_id: sent.append(sticker_id) or allowed,
        )
        executor = ToolExecutor(registry)

        result = await executor.execute(
            ToolExecutionContext(user_id="user_a"),
            AgentToolCall(
                call_id="tool_test",
                tool_name="send_sticker",
                arguments={
                    "intent": "开心",
                },
            ),
        )

        self.assertEqual(result.status, AgentToolStatus.COMPLETED)
        self.assertEqual(result.data["sticker_id"], allowed.sticker_id)
        self.assertEqual(sent, [allowed.sticker_id])

    async def test_failed_send_can_retry_with_a_different_semantic_intent(self):
        sticker = _sticker()
        sent = []
        registry = ToolRegistry()
        register_sticker_tools(
            registry,
            search=lambda _user_id, _query, _limit: [sticker],
            send=lambda _user_id, sticker_id: (
                sent.append(sticker_id) or (None if len(sent) == 1 else sticker)
            ),
        )
        executor = ToolExecutor(registry)

        failed_send = await executor.execute(
            ToolExecutionContext(user_id="user_a"),
            AgentToolCall(
                call_id="send_first",
                tool_name="send_sticker",
                arguments={
                    "intent": "开心",
                },
            ),
        )
        retried_send = await executor.execute(
            ToolExecutionContext(
                user_id="user_a",
                prior_results=(failed_send,),
            ),
            AgentToolCall(
                call_id="send_second",
                tool_name="send_sticker",
                arguments={
                    "intent": "鼓励",
                },
            ),
        )

        self.assertEqual(failed_send.error_code, "sticker_unavailable")
        self.assertEqual(retried_send.status, AgentToolStatus.COMPLETED)
        self.assertEqual(sent, [sticker.sticker_id, sticker.sticker_id])

    async def test_two_distinct_stickers_are_collected_in_one_reply(self):
        stickers = {
            intent: _sticker(sticker_id)
            for intent, sticker_id in (("开心", "stk_first"), ("庆祝", "stk_second"))
        }
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=tuple(
                        AgentToolCall(
                            call_id=f"send_{i}",
                            tool_name="send_sticker",
                            arguments={"intent": intent},
                        )
                        for i, intent in enumerate(stickers)
                    )
                ),
                AgentModelResponse(text="一起庆祝！"),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(
            model,
            search=lambda _u, intent, _n: [stickers[intent]],
            send=lambda _u, sid: next(s for s in stickers.values() if s.sticker_id == sid),
        )
        result = await orchestrator.execute(user_id="user_a", message="今天真棒", messages=[])
        self.assertEqual([p.sticker_id for p in result.content_parts], ["stk_first", "stk_second"])
        self.assertEqual([r["status"] for r in repository.tool_calls], ["completed"] * 2)

    async def test_executor_rejects_duplicate_tool_call(self):
        sticker = _sticker()
        searches = []
        registry = ToolRegistry()

        def search(user_id, query, limit):
            searches.append((user_id, query, limit))
            return [sticker]

        register_sticker_tools(
            registry,
            search=search,
            send=lambda _user_id, _sticker_id: sticker,
        )
        executor = ToolExecutor(registry)
        call = AgentToolCall(
            call_id="tool_first",
            tool_name="send_sticker",
            arguments={
                "intent": "开心",
            },
        )
        first = await executor.execute(ToolExecutionContext(user_id="user_a"), call)
        duplicate = await executor.execute(
            ToolExecutionContext(user_id="user_a", prior_results=(first,)),
            AgentToolCall(
                call_id="tool_second",
                tool_name="send_sticker",
                arguments=call.arguments,
            ),
        )

        self.assertEqual(first.status, AgentToolStatus.COMPLETED)
        self.assertEqual(duplicate.error_code, "duplicate_tool_call")
        self.assertEqual(searches, [("user_a", "开心", 3)])

    async def test_web_search_sources_are_authoritative_tool_output(self):
        web = FakeWebSearch(
            [
                WebSearchItem(
                    title="来源一",
                    canonical_url="https://example.test/source",
                    snippet="可靠摘要",
                )
            ]
        )
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_web",
                            tool_name="search_web",
                            arguments={"query": "最新消息", "limit": 1},
                        ),
                    )
                ),
                AgentModelResponse(text=_delivery("根据刚查到的来源，情况是这样。")),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(model, web_search=web)

        result = await orchestrator.execute(
            user_id="user_a",
            message="查一下最新消息",
            messages=[{"role": "user", "content": "查一下最新消息"}],
        )

        self.assertEqual(result.sources[0].url, "https://example.test/source")
        self.assertEqual(web.requests[0].query, "最新消息")

    async def test_call_search_reports_progress_once_then_streams_without_tools(self):
        web = FakeWebSearch(
            [
                WebSearchItem(
                    title="来源一",
                    canonical_url="https://example.test/source",
                    snippet="可靠摘要",
                )
            ]
        )
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_web",
                            tool_name="search_web",
                            arguments={"query": "今天的新闻", "limit": 1},
                        ),
                    )
                ),
                AgentModelResponse(text="今天比较受关注的是这件事。"),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(model, web_search=web)
        progress = []

        async def record_progress(text):
            progress.append(text)

        result = await orchestrator.execute(
            user_id="user_a",
            message="帮我查一下今天的新闻",
            messages=[{"role": "user", "content": "帮我查一下今天的新闻"}],
            conversation_mode="call",
            allowed_tool_names=("search_web",),
            tool_call_limit=1,
            on_progress_text=record_progress,
        )

        self.assertEqual(progress, ["好，我查一下。"])
        self.assertEqual(_tool_names(model.calls[0]["tools"]), ["search_web"])
        self.assertEqual(model.calls[1]["tools"], ())
        self.assertEqual(result.reply_text, "今天比较受关注的是这件事。")

    async def test_call_search_no_result_cannot_claim_that_results_were_found(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_web_empty",
                            tool_name="search_web",
                            arguments={"query": "不存在的消息", "limit": 1},
                        ),
                    )
                ),
                AgentModelResponse(text="我查到了，确实有这条消息。"),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(model, web_search=FakeWebSearch())

        result = await orchestrator.execute(
            user_id="user_a",
            message="帮我查一下这条消息",
            messages=[{"role": "user", "content": "帮我查一下这条消息"}],
            conversation_mode="call",
            allowed_tool_names=("search_web",),
            tool_call_limit=1,
        )

        self.assertEqual(
            result.reply_text,
            "这次没有查到可靠的结果，我们可以换个说法再试试。",
        )

    async def test_call_search_failure_cannot_claim_that_search_succeeded(self):
        class FailingWebSearch:
            async def search(self, request):
                del request
                raise RuntimeError("provider unavailable")

        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_web_failed",
                            tool_name="search_web",
                            arguments={"query": "今天的新闻", "limit": 1},
                        ),
                    )
                ),
                AgentModelResponse(text="搜索成功，今天有很多新闻。"),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(
            model,
            web_search=FailingWebSearch(),
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="帮我查一下今天的新闻",
            messages=[{"role": "user", "content": "帮我查一下今天的新闻"}],
            conversation_mode="call",
            allowed_tool_names=("search_web",),
            tool_call_limit=1,
        )

        self.assertEqual(result.reply_text, "这次联网查询没有完成，稍后再试试吧。")

    async def test_call_cancel_is_only_exposed_after_listing_owned_schedules(self):
        class ScheduleRepository:
            def __init__(self):
                self.deleted = []

            def list_schedules(self, user_id):
                self.listed_user_id = user_id
                return (
                    SimpleNamespace(
                        schedule_id="schedule_owned",
                        user_visible_label="明天的提醒",
                        intent="提醒我带伞",
                        status="active",
                        next_run_at=datetime(2026, 8, 17, 0, 0, tzinfo=UTC),
                        timezone="Asia/Shanghai",
                    ),
                )

            def delete_schedule(self, user_id, schedule_id):
                self.deleted.append((user_id, schedule_id))
                return user_id == "user_a" and schedule_id == "schedule_owned"

        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_list",
                            tool_name="list_chat_schedules",
                            arguments={"include_inactive": False},
                        ),
                    )
                ),
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="call_cancel",
                            tool_name="cancel_chat_schedule",
                            arguments={"schedule_id": "schedule_owned"},
                        ),
                    )
                ),
                AgentModelResponse(text="好，这个提醒已经取消了。"),
            ]
        )
        from features.agent.application.authorization import (
            ToolTrustGate,
            UserAuthorizationService,
        )
        from features.agent.domain.trust import effect_digest

        schedule_repository = ScheduleRepository()
        registry = ToolRegistry()
        register_schedule_tools(registry, schedule_repository)
        authorizations = UserAuthorizationService()
        gate = ToolTrustGate(authorizations)
        definition = registry.get("cancel_chat_schedule")
        self.assertIsNotNone(definition)
        context = ToolExecutionContext(
            user_id="user_a",
            conversation_id="conv_a",
            agent_turn_id="run_cancel_test",
        )
        arguments = definition.arguments_model.model_validate(
            {"schedule_id": "schedule_owned"}
        )
        effect = gate.effect_for(context, "cancel_chat_schedule", arguments)
        authorizations.issue_grant(
            user_id="user_a",
            conversation_id="conv_a",
            run_id="run_cancel_test",
            effect_type=effect.effect_type,
            digest=effect_digest(
                user_id="user_a",
                conversation_id="conv_a",
                run_id="run_cancel_test",
                effect_type=effect.effect_type,
                target=effect.target,
                parameters=effect.parameters,
            ),
        )
        orchestrator = OrchestrateChatWithAgent(
            repository=FakeAgentRunRepository(),
            model=model,
            registry=registry,
            executor=ToolExecutor(registry, gate),
            max_steps=4,
            max_tool_calls=2,
            run_timeout_seconds=45,
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="取消我明天的提醒",
            messages=[{"role": "user", "content": "取消我明天的提醒"}],
            conversation_mode="call",
            allowed_tool_names=("list_chat_schedules",),
            tool_call_limit=2,
            conversation_id="conv_a",
            run_id="run_cancel_test",
        )

        self.assertEqual(_tool_names(model.calls[0]["tools"]), ["list_chat_schedules"])
        self.assertEqual(_tool_names(model.calls[1]["tools"]), ["cancel_chat_schedule"])
        self.assertEqual(model.calls[2]["tools"], ())
        self.assertEqual(schedule_repository.listed_user_id, "user_a")
        self.assertEqual(schedule_repository.deleted, [("user_a", "schedule_owned")])
        self.assertEqual(result.reply_text, "好，这个提醒已经取消了。")

    async def test_call_route_rejects_registered_but_unadvertised_tool(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="unexpected_schedule",
                            tool_name="create_chat_schedule",
                            arguments={
                                "intent": "看看新闻",
                                "local_datetime": "2026-07-29T16:00:00+08:00",
                                "timezone": "Asia/Shanghai",
                            },
                        ),
                    )
                ),
                AgentModelResponse(text="这次没有执行额外操作。"),
            ]
        )
        orchestrator, _, _ = _build_orchestrator(model)
        progress = []

        async def record_progress(text):
            progress.append(text)

        result = await orchestrator.execute(
            user_id="user_a",
            message="查一下今天的新闻",
            messages=[{"role": "user", "content": "查一下今天的新闻"}],
            conversation_mode="call",
            allowed_tool_names=("search_web",),
            tool_call_limit=1,
            on_progress_text=record_progress,
        )

        self.assertEqual(progress, [])
        self.assertEqual(result.tool_results[0].error_code, "tool_not_allowed_for_route")
        # 通话模式下失败的工具调用会走确定性兜底，不采用模型原文。
        self.assertEqual(result.reply_text, "这个提醒这次没有设置成功，我们再确认一下时间吧。")

    async def test_model_failure_never_uses_a_separate_reply_model(self):
        model = SequenceAgentModel([ValueError("model unavailable")])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="你好",
            messages=[{"role": "user", "content": "你好"}],
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.reply_text, "刚才这次回复没有完成，再和我说一次好吗？")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][2], "ValueError")

    async def test_proactive_model_failure_is_not_delivered_as_a_user_retry(self):
        model = SequenceAgentModel([ValueError("model unavailable")])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="A proactive message is due.",
            messages=[{"role": "user", "content": "A proactive message is due."}],
            conversation_mode="proactive",
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.reply_text, "")
        self.assertEqual(result.reply_segments, ())
        self.assertEqual(result.content_parts, ())
        self.assertEqual(result.error_code, "ValueError")
        self.assertEqual(repository.finishes[0][2], "ValueError")

    async def test_proactive_empty_natural_output_completes_as_a_silent_skip(self):
        model = SequenceAgentModel([AgentModelResponse(text="", finish_reason="stop")])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="A proactive message is due.",
            messages=[{"role": "system", "content": "internal proactive trigger"}],
            conversation_mode="proactive",
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "")
        self.assertEqual(result.reply_segments, ())
        self.assertEqual(result.content_parts, ())
        self.assertIsNone(result.error_code)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][2], None)

    async def test_proactive_truncated_empty_output_stays_silent_without_retry(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(text="", finish_reason="length"),
                AgentModelResponse(text="", finish_reason="length"),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="A proactive message is due.",
            messages=[{"role": "user", "content": "A proactive message is due."}],
            conversation_mode="proactive",
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.reply_text, "")
        self.assertEqual(result.reply_segments, ())
        self.assertEqual(result.error_code, "llm_output_truncated")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][2], "llm_output_truncated")

    async def test_chat_truncated_empty_output_retries_and_recovers(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    text="",
                    finish_reason="length",
                    provider_request_id="req_empty",
                ),
                AgentModelResponse(text=_delivery("这次正常回复了。")),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="你好",
            messages=[{"role": "user", "content": "你好"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "这次正常回复了。")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(model.calls[1]["tools"], ())
        self.assertEqual(repository.finishes[0][2], None)

    async def test_protocol_output_is_failed_without_leaking_protocol_fragment(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(text='{"text_segments'),
                AgentModelResponse(text='{"text_segments'),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="hello",
            messages=[{"role": "user", "content": "hello"}],
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "llm_output_malformed")
        self.assertNotIn("text_segments", result.reply_text)
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(model.calls[1]["tools"], ())
        self.assertEqual(repository.finishes[0][2], "llm_output_malformed")

    async def test_exact_legacy_json_is_rejected_and_repaired_as_natural_text(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    text='{"text_segments":["hello"],"sticker_placement":"after_text"}'
                ),
                AgentModelResponse(text=_delivery("hello")),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="hello",
            messages=[{"role": "user", "content": "hello"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "hello")
        self.assertEqual(len(model.calls), 2)
        self.assertFalse(model.calls[0]["structured_output"])
        self.assertFalse(model.calls[1]["structured_output"])
        self.assertEqual(model.calls[1]["tools"], ())
        self.assertEqual("hello", model.calls[0]["messages"][0]["content"])
        self.assertEqual(repository.finishes[0][2], None)

    async def test_metadata_prefixed_reply_is_recovered_without_another_model_call(self):
        leaked_output = "[消息时间 2026-08-13T09:12:35+08:00 周四 上午]\n我也想再睡会儿。"
        model = SequenceAgentModel(
            [
                AgentModelResponse(text=leaked_output),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="我还想再睡一会儿",
            messages=[
                {
                    "role": "system",
                    "content": ("[会话时间边界] 上一段消息结束于昨晚，本段开始于今早。"),
                },
                {
                    "role": "assistant",
                    "content": ("[消息时间 2026-08-13T09:00:00+08:00 周四 上午]\n早上好。"),
                },
                {"role": "user", "content": "我还想再睡一会儿"},
            ],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "我也想再睡会儿。")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][2], None)

    async def test_proactive_metadata_prefixed_control_text_is_never_recovered(self):
        leaked_output = (
            "[消息时间 2026-08-13T09:12:35+08:00 周四 上午]\n（本条消息为系统生成，无实际文本内容）"
        )
        model = SequenceAgentModel(
            [
                AgentModelResponse(text=leaked_output),
                AgentModelResponse(text=leaked_output),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="A proactive message is due.",
            messages=[{"role": "system", "content": "internal proactive trigger"}],
            conversation_mode="proactive",
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.reply_text, "")
        self.assertEqual(result.reply_segments, ())
        self.assertEqual(result.error_code, "llm_output_malformed")
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][2], "llm_output_malformed")

    async def test_proactive_initial_context_strips_history_time_metadata(self):
        model = SequenceAgentModel([AgentModelResponse(text=_delivery("有空的时候来聊聊。"))])
        orchestrator, _, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="A proactive message is due.",
            messages=[
                {
                    "role": "system",
                    "content": "[会话时间边界] 上一段对话已经结束。",
                },
                {
                    "role": "assistant",
                    "content": "[消息时间 2026-08-13T09:00:00+08:00 周四 上午]\n早上好。",
                },
                {"role": "system", "content": "internal proactive trigger"},
            ],
            conversation_mode="proactive",
        )

        contents = [str(message.get("content") or "") for message in model.calls[0]["messages"]]
        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertFalse(any("[消息时间" in content for content in contents))
        self.assertFalse(any("[会话时间边界" in content for content in contents))
        self.assertIn("早上好。", contents)

    async def test_kaomoji_and_emotional_beats_survive_agent_delivery(self):
        first = "这句夸得我有点得意了 (￣▽￣)"
        second = "你眼光还挺好。"
        model = SequenceAgentModel([AgentModelResponse(text=first + "\n\n" + second)])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="你刚刚那句好可爱。",
            messages=[{"role": "user", "content": "你刚刚那句好可爱。"}],
        )

        self.assertEqual(result.reply_segments, (first, second))
        self.assertIn("(￣▽￣)", result.reply_text)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(repository.finishes[0][2], None)

    async def test_natural_reply_does_not_require_json_or_retry(self):
        natural_output = "那就再眯一会儿。"
        model = SequenceAgentModel([AgentModelResponse(text=natural_output)])
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="我还想再睡一会儿",
            messages=[
                {
                    "role": "system",
                    "content": ("[会话时间边界] 上一段消息结束于昨晚，本段开始于今早。"),
                },
                {
                    "role": "assistant",
                    "content": ("[消息时间 2026-08-13T09:00:00+08:00 周四 上午]\n早上好。"),
                },
                {"role": "user", "content": "我还想再睡一会儿"},
            ],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, natural_output)
        self.assertEqual(len(model.calls), 1)
        self.assertFalse(model.calls[0]["structured_output"])
        self.assertEqual(repository.finishes[0][2], None)

    async def test_proactive_protocol_output_failure_is_silent(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(text='{"text_segments'),
                AgentModelResponse(text='{"text_segments'),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="A proactive message is due.",
            messages=[{"role": "system", "content": "internal proactive trigger"}],
            conversation_mode="proactive",
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.reply_text, "")
        self.assertEqual(result.reply_segments, ())
        self.assertEqual(result.content_parts, ())
        self.assertEqual(result.error_code, "llm_output_malformed")
        self.assertEqual(repository.finishes[0][2], "llm_output_malformed")

    async def test_llm_timeout_is_retried_once_and_can_recover(self):
        model = SequenceAgentModel(
            [
                AgentModelTimeoutError("provider timed out"),
                AgentModelResponse(text=_delivery("刚才慢了一下，现在好了。")),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="你好",
            messages=[{"role": "user", "content": "你好"}],
        )

        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(result.reply_text, "刚才慢了一下，现在好了。")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(repository.finishes[0][2], None)

    async def test_llm_timeout_is_recorded_after_one_retry(self):
        model = SequenceAgentModel(
            [
                AgentModelTimeoutError("first timeout"),
                AgentModelTimeoutError("second timeout"),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)

        result = await orchestrator.execute(
            user_id="user_a",
            message="你好",
            messages=[{"role": "user", "content": "你好"}],
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "llm_timeout")
        self.assertEqual(len(model.calls), 2)
        self.assertEqual(repository.finishes[0][2], "llm_timeout")

    async def test_agent_timeout_never_executes_side_effect_tool(self):
        class SlowModel:
            async def complete(self, messages, tools, *, structured_output=False):
                del messages, tools, structured_output
                await asyncio.sleep(0.05)
                return AgentModelResponse(text="不会到这里")

        sent = []
        orchestrator, repository, _ = _build_orchestrator(
            SlowModel(),
            send=lambda _user_id, sticker_id: sent.append(sticker_id),
            run_timeout_seconds=0.01,
        )

        result = await orchestrator.execute(
            user_id="user_a",
            message="来一张开心的",
            messages=[{"role": "user", "content": "来一张开心的"}],
        )

        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "agent_timeout")
        self.assertEqual(sent, [])
        self.assertEqual(repository.finishes[0][2], "agent_timeout")


class _CancelAfterResponse(SequenceAgentModel):
    """在模型返回后把 Run 标记为 cancelled，用于验证协作式取消。"""

    def __init__(self, responses):
        super().__init__(responses)
        self.repository = None

    async def complete(self, messages, tools, *, structured_output=False, tool_choice="auto"):
        response = await super().complete(
            messages,
            tools,
            structured_output=structured_output,
            tool_choice=tool_choice,
        )
        if self.repository is not None:
            self.repository.status = "cancelled"
        return response


class _NoArgs(BaseModel):
    pass


def _register_cancel_tool(registry, repository):
    async def handler(context, arguments):
        repository.status = "cancelled"
        return AgentToolResult(
            call_id="cancel_self",
            tool_name="cancel_self",
            status=AgentToolStatus.COMPLETED,
            data={},
            safe_for_model="cancelled",
        )

    registry.register(
        ToolDefinition(
            specification=ToolSpecification(
                name="cancel_self",
                description="test-only cancel trigger",
                timeout_seconds=5,
                allowed_modes=("chat",),
            ),
            arguments_model=_NoArgs,
            handler=handler,
        )
    )


class AgentRunLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_run_records_owner_and_budget(self):
        orchestrator, repository, _ = _build_orchestrator(
            SequenceAgentModel([AgentModelResponse(text="好")])
        )
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_abc",
            owner_kind="chat_turn",
        )
        self.assertEqual(repository.started_kwargs["owner_ref"], "turn_abc")
        self.assertEqual(repository.started_kwargs["owner_kind"], "chat_turn")
        self.assertEqual(repository.started_kwargs["budget"]["max_steps"], 6)
        self.assertEqual(repository.finish_statuses, ["completed"])
        self.assertEqual(result.status, AgentRunStatus.COMPLETED)

    async def test_completed_finish_has_no_error_code(self):
        orchestrator, repository, _ = _build_orchestrator(
            SequenceAgentModel([AgentModelResponse(text="好")])
        )
        await orchestrator.execute("u1", "在吗", [{"role": "user", "content": "在吗"}])
        self.assertEqual(repository.finishes[0][2], None)

    async def test_heartbeat_touched_during_execution(self):
        orchestrator, repository, _ = _build_orchestrator(
            SequenceAgentModel([AgentModelResponse(text="好")])
        )
        await orchestrator.execute("u1", "在吗", [{"role": "user", "content": "在吗"}])
        self.assertGreaterEqual(len(repository.heartbeats), 1)

    async def test_cancel_before_tool_skips_execution(self):
        model = _CancelAfterResponse(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="c1",
                            tool_name="search_web",
                            arguments={"query": "x"},
                        ),
                    )
                ),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)
        model.repository = repository
        result = await orchestrator.execute(
            "u1", "查一下", [{"role": "user", "content": "查一下"}]
        )
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(result.error_code, "agent_cancelled")
        self.assertEqual(repository.tool_calls, [])
        self.assertEqual(repository.finish_statuses, [])
        self.assertEqual(len(model.calls), 1)

    async def test_cancel_after_tool_stops_remaining_calls(self):
        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="c1", tool_name="cancel_self", arguments={}
                        ),
                        AgentToolCall(
                            call_id="c2",
                            tool_name="search_web",
                            arguments={"query": "y"},
                        ),
                    )
                ),
            ]
        )
        orchestrator, repository, registry = _build_orchestrator(model)
        _register_cancel_tool(registry, repository)
        result = await orchestrator.execute(
            "u1", "查", [{"role": "user", "content": "查"}]
        )
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        executed = [item["tool_name"] for item in repository.tool_calls]
        self.assertEqual(executed, ["cancel_self"])
        self.assertEqual(repository.finish_statuses, [])
        # F11：协作退出后把实际步数补记到已取消的 Run（步数 = 模型步 + 已执行工具调用）。
        self.assertGreaterEqual(repository.cancelled_progress, 1)

    async def test_timeout_finishes_as_failed_with_error_code(self):
        orchestrator, repository, _ = _build_orchestrator(
            SequenceAgentModel([TimeoutError(), TimeoutError()])
        )
        result = await orchestrator.execute(
            "u1", "在吗", [{"role": "user", "content": "在吗"}]
        )
        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertIn(result.error_code, {"agent_timeout", "llm_timeout"})
        self.assertEqual(repository.finish_statuses, ["failed"])
        self.assertEqual(repository.finishes[0][2], result.error_code)

    async def test_message_assembly_failure_leaves_terminal_state(self):
        """F04：start 之后的循环外异常也必须留下终态。"""
        orchestrator, repository, _ = _build_orchestrator(
            SequenceAgentModel([AgentModelResponse(text="不该走到这里")])
        )
        with (
            patch.object(
                orchestrator.runtime.policy,
                "initial_messages",
                side_effect=ValueError("assembly boom"),
            ),
            self.assertRaises(ValueError),
        ):
            await orchestrator.execute(
                "u1", "在吗", [{"role": "user", "content": "在吗"}]
            )
        self.assertEqual(repository.finish_statuses, ["failed"])
        self.assertEqual(repository.finishes[0][2], "ValueError")

    async def test_parent_cancellation_leaves_terminal_state(self):
        """F04：父协程中断与用户取消区分，仍写中断终态后重新抛出。"""

        class _CancelledModel:
            def __init__(self):
                self.calls = 0

            async def complete(self, messages, tools, **kwargs):
                self.calls += 1
                raise asyncio.CancelledError()

        orchestrator, repository, _ = _build_orchestrator(_CancelledModel())
        with self.assertRaises(asyncio.CancelledError):
            await orchestrator.execute(
                "u1", "在吗", [{"role": "user", "content": "在吗"}]
            )
        self.assertEqual(repository.finish_statuses, ["failed"])
        self.assertEqual(repository.finishes[0][2], "run_interrupted")

    async def test_terminal_write_loser_does_not_deliver_local_content(self):
        """F06：CAS 输给取消/恢复时，不交付本地产物，以持久化事实为准。"""
        orchestrator, repository, _ = _build_orchestrator(
            SequenceAgentModel([AgentModelResponse(text="本地产物")])
        )
        repository.finish_returns = False
        repository.status = "failed"
        result = await orchestrator.execute(
            "u1", "在吗", [{"role": "user", "content": "在吗"}]
        )
        self.assertEqual(result.reply_text, "")
        self.assertEqual(result.reply_segments, ())

    async def test_run_create_failure_aborts_before_any_model_call(self):
        """绑定后创建失败：零模型、零工具，返回 run_create_failed。"""
        model = SequenceAgentModel([AgentModelResponse(text="不该走到这里")])
        orchestrator, repository, _ = _build_orchestrator(model)
        repository.fail_start = True
        repository.injected_state = None
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_create_fail",
            owner_kind="chat_turn",
            run_id="run_create_fail",
            claim_attempt=1,
            owner_check=lambda: None,
        )
        self.assertEqual(result.error_code, "run_create_failed")
        self.assertEqual(model.calls, [])

    async def test_run_create_timeout_with_existing_row_continues(self):
        """创建成功但响应超时：用原 run_id 查回后继续，不重复创建。"""
        model = SequenceAgentModel([AgentModelResponse(text="好")])
        orchestrator, repository, _ = _build_orchestrator(model)
        repository.fail_start = True
        repository.injected_state = {
            "status": "running",
            "owner_ref": "turn_timeout",
            "owner_kind": "chat_turn",
        }
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_timeout",
            owner_kind="chat_turn",
            run_id="run_create_timeout",
            claim_attempt=1,
            owner_check=lambda: None,
        )
        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(len(model.calls), 1)

    async def test_model_timeout_retry_stops_when_owner_lost(self):
        """P2：模型超时重试前必须复查归属，不得发起第二次模型调用。"""
        calls = {"count": 0}

        def owner_check():
            calls["count"] += 1
            return None if calls["count"] <= 2 else "owner_reassigned"

        model = SequenceAgentModel(
            [AgentModelTimeoutError("timeout"), AgentModelResponse(text="不该走到这里")]
        )
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_retry_lost",
            owner_kind="chat_turn",
            run_id="run_retry_lost",
            claim_attempt=1,
            owner_check=owner_check,
        )
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(len(model.calls), 1)

    async def test_run_state_unavailable_stops_loop(self):
        """Run 状态读取失败时保守停止，不继续模型调用。"""
        model = SequenceAgentModel([AgentModelResponse(text="不该走到这里")])
        orchestrator, repository, _ = _build_orchestrator(model)
        repository.state_unavailable = True
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_state_unavailable",
            owner_kind="chat_turn",
            run_id="run_state_unavailable",
            claim_attempt=1,
            owner_check=lambda: None,
        )
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(model.calls, [])

    async def test_startup_check_failure_aborts_before_any_model_call(self):
        """启动确认失败：零模型、零工具，Run 立即收敛。"""
        model = SequenceAgentModel([AgentModelResponse(text="不该走到这里")])
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_gone",
            owner_kind="chat_turn",
            run_id="run_startup_fail",
            claim_attempt=1,
            owner_check=lambda: "owner_not_running",
        )
        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "startup_aborted_owner_not_running")
        self.assertEqual(model.calls, [])
        self.assertEqual(repository.finish_statuses, ["failed"])

    async def test_startup_check_exception_aborts_before_any_model_call(self):
        """启动确认抛异常：同样中止，不记为 completed。"""

        def boom():
            raise TimeoutError("owner check timeout")

        model = SequenceAgentModel([AgentModelResponse(text="不该走到这里")])
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_check_fail",
            owner_kind="chat_turn",
            run_id="run_check_exc",
            claim_attempt=1,
            owner_check=boom,
        )
        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "startup_aborted_owner_check_failed")
        self.assertEqual(model.calls, [])
        self.assertEqual(repository.finish_statuses, ["failed"])

    async def test_owner_lost_during_loop_stops_before_next_tool(self):
        """运行期归属失效：循环头停止，不再发起模型/工具调用。"""
        calls = {"count": 0}

        def owner_check():
            calls["count"] += 1
            # 启动确认（第 1 次）通过，循环内第 2 次开始失效。
            return None if calls["count"] <= 2 else "owner_reassigned"

        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="c1",
                            tool_name="search_web",
                            arguments={"query": "x"},
                        ),
                    )
                ),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_lost",
            owner_kind="chat_turn",
            run_id="run_owner_lost",
            claim_attempt=1,
            owner_check=owner_check,
        )
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(repository.tool_calls, [])

    async def test_startup_check_success_allows_execution(self):
        model = SequenceAgentModel([AgentModelResponse(text="好")])
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_ok",
            owner_kind="chat_turn",
            run_id="run_startup_ok",
            claim_attempt=1,
            owner_check=lambda: None,
        )
        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(repository.started_run_id, "run_startup_ok")
        self.assertEqual(len(model.calls), 1)

    async def test_async_owner_check_stops_loop_before_next_tool(self):
        """A3：异步 owner_check（离事件循环查询）同样在运行期失效时停止执行。"""
        calls = {"count": 0}

        async def owner_check():
            await asyncio.sleep(0)
            calls["count"] += 1
            return None if calls["count"] <= 2 else "owner_reassigned"

        model = SequenceAgentModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="c1",
                            tool_name="search_web",
                            arguments={"query": "x"},
                        ),
                    )
                ),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_async_lost",
            owner_kind="chat_turn",
            run_id="run_async_owner_lost",
            claim_attempt=1,
            owner_check=owner_check,
        )
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(repository.tool_calls, [])

    async def test_async_owner_check_exception_aborts_before_any_model_call(self):
        async def boom():
            await asyncio.sleep(0)
            raise TimeoutError("owner check timeout")

        model = SequenceAgentModel([AgentModelResponse(text="不该走到这里")])
        orchestrator, repository, _ = _build_orchestrator(model)
        result = await orchestrator.execute(
            "u1",
            "在吗",
            [{"role": "user", "content": "在吗"}],
            owner_ref="turn_async_check_fail",
            owner_kind="chat_turn",
            run_id="run_async_check_exc",
            claim_attempt=1,
            owner_check=boom,
        )
        self.assertEqual(result.status, AgentRunStatus.FAILED)
        self.assertEqual(result.error_code, "startup_aborted_owner_check_failed")
        self.assertEqual(model.calls, [])
        self.assertEqual(repository.finish_statuses, ["failed"])

    async def test_stale_owner_check_result_cannot_execute_tool_after_clear_context(self):
        """取消已完成但 owner_check 返回挂起前读到的“仍有效”：不得再执行工具。"""
        entered = asyncio.Event()
        release = asyncio.Event()
        holder = {"tool_call_ready": False}

        async def owner_check():
            if not holder["tool_call_ready"]:
                return None
            # 挂起前读到的旧快照仍然“归属有效”；恢复时取消已经完成。
            entered.set()
            await release.wait()
            return None

        class _ProbeModel(SequenceAgentModel):
            async def complete(self, messages, tools, **kwargs):
                response = await super().complete(messages, tools, **kwargs)
                holder["tool_call_ready"] = True
                return response

        probe = _ProbeModel(
            [
                AgentModelResponse(
                    tool_calls=(
                        AgentToolCall(
                            call_id="c1",
                            tool_name="search_web",
                            arguments={"query": "x"},
                        ),
                    )
                ),
            ]
        )
        orchestrator, repository, _ = _build_orchestrator(probe)
        task = asyncio.create_task(
            orchestrator.execute(
                "u1",
                "在吗",
                [{"role": "user", "content": "在吗"}],
                owner_ref="turn_stale_owner",
                owner_kind="chat_turn",
                run_id="run_stale_owner",
                claim_attempt=1,
                owner_check=owner_check,
            )
        )
        await entered.wait()
        # 模拟 clear_context 在 owner_check 挂起期间完成取消（权威状态已为 cancelled）。
        repository.cancel("run_stale_owner", "conversation_cleared")
        release.set()
        result = await asyncio.wait_for(task, timeout=5)
        self.assertEqual(result.status, AgentRunStatus.CANCELLED)
        self.assertEqual(len(probe.calls), 1)
        self.assertEqual(repository.tool_calls, [])

    async def test_async_owner_check_valid_keeps_normal_execution(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def owner_check():
            entered.set()
            await release.wait()
            return None

        model = SequenceAgentModel([AgentModelResponse(text="好")])
        orchestrator, repository, _ = _build_orchestrator(model)
        task = asyncio.create_task(
            orchestrator.execute(
                "u1",
                "在吗",
                [{"role": "user", "content": "在吗"}],
                owner_ref="turn_async_ok",
                owner_kind="chat_turn",
                run_id="run_async_ok",
                claim_attempt=1,
                owner_check=owner_check,
            )
        )
        await entered.wait()
        release.set()
        result = await asyncio.wait_for(task, timeout=5)
        self.assertEqual(result.status, AgentRunStatus.COMPLETED)
        self.assertEqual(len(model.calls), 1)


class ClearContextCancellationTests(unittest.TestCase):
    def test_clear_context_cancels_linked_runs(self):
        from features.chat import public as chat_public
        from features.chat.domain.entities import ChatContextClearResult

        fake_result = ChatContextClearResult(1, 1, ("run_x", "run_y"))
        with patch.object(
            chat_public, "get_clear_chat_context_use_case"
        ) as use_case_getter:
            use_case_getter.return_value.execute.return_value = fake_result
            with patch(
                "features.agent.public.cancel_runs", return_value=2
            ) as cancel_runs:
                result = chat_public.clear_chat_context("u1")
        cancel_runs.assert_called_once_with(("run_x", "run_y"), "conversation_cleared")
        self.assertEqual(result.cancelled_run_ids, ("run_x", "run_y"))

    def test_clear_context_without_runs_skips_cancel(self):
        from features.chat import public as chat_public
        from features.chat.domain.entities import ChatContextClearResult

        fake_result = ChatContextClearResult(1, 1, ())
        with patch.object(
            chat_public, "get_clear_chat_context_use_case"
        ) as use_case_getter:
            use_case_getter.return_value.execute.return_value = fake_result
            with patch("features.agent.public.cancel_runs") as cancel_runs:
                chat_public.clear_chat_context("u1")
        cancel_runs.assert_not_called()


if __name__ == "__main__":
    unittest.main()
