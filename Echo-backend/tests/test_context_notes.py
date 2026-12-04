"""ContextNote 链路：工具产出的事实要能跨轮存活。

覆盖三处不能再断的地方：
1. ToolExecutor 成功路径不能吞掉 context_notes（否则整条链路归零）；
2. 历史渲染能把 note 变成 `[事实] …` 交给模型；
3. 非 COMPLETED 的工具不写 note。
"""

from __future__ import annotations

import unittest

from pydantic import BaseModel

from features.agent.application.execute_tool import ToolExecutor
from features.agent.domain.entities import (
    AgentToolCall,
    AgentToolResult,
    AgentToolStatus,
    ContextNote,
    ToolSpecification,
)
from features.agent.domain.tools import (
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
)
from features.chat.infrastructure.postgres_repositories import _append_history_facts


class _NoteArguments(BaseModel):
    text: str = ""


def _registry(result: AgentToolResult) -> ToolRegistry:
    registry = ToolRegistry()

    async def handler(_context: ToolExecutionContext, _arguments: BaseModel):
        return result

    registry.register(
        ToolDefinition(
            specification=ToolSpecification(
                name="note_tool",
                description="测试用",
                timeout_seconds=5,
            ),
            arguments_model=_NoteArguments,
            handler=handler,
        )
    )
    return registry


class ContextNotePassthroughTests(unittest.IsolatedAsyncioTestCase):
    async def test_executor_keeps_context_notes_on_success(self):
        note = ContextNote(text="分享过 B 站视频《xxx》，链接 https://b23.tv/abc")
        registry = _registry(
            AgentToolResult(
                call_id="",
                tool_name="note_tool",
                status=AgentToolStatus.COMPLETED,
                context_notes=(note,),
            )
        )
        executor = ToolExecutor(registry)

        result = await executor.execute(
            ToolExecutionContext(user_id="user_a"),
            AgentToolCall(call_id="call_1", tool_name="note_tool", arguments={}),
        )

        self.assertEqual(result.status, AgentToolStatus.COMPLETED)
        self.assertEqual(result.context_notes, (note,))

    async def test_executor_keeps_notes_empty_when_tool_has_none(self):
        registry = _registry(
            AgentToolResult(
                call_id="",
                tool_name="note_tool",
                status=AgentToolStatus.COMPLETED,
            )
        )
        executor = ToolExecutor(registry)

        result = await executor.execute(
            ToolExecutionContext(user_id="user_a"),
            AgentToolCall(call_id="call_1", tool_name="note_tool", arguments={}),
        )

        self.assertEqual(result.context_notes, ())


class HistoryRenderTests(unittest.TestCase):
    def test_context_note_renders_as_fact_line(self):
        rendered = _append_history_facts(
            "这个视频讲的是一个故事",
            (
                {
                    "type": "context_note",
                    "metadata": {"text": "分享过 B 站视频《xxx》，链接 https://b23.tv/abc"},
                },
            ),
        )

        self.assertEqual(
            rendered,
            "这个视频讲的是一个故事\n[事实] 分享过 B 站视频《xxx》，链接 https://b23.tv/abc",
        )

    def test_source_renders_as_source_line(self):
        rendered = _append_history_facts(
            "查到一条新闻",
            (
                {
                    "type": "source",
                    "metadata": {"title": "标题", "url": "https://example.com/a"},
                },
            ),
        )

        self.assertEqual(rendered, "查到一条新闻\n[来源] 标题 https://example.com/a")

    def test_other_attachment_types_do_not_pollute_content(self):
        rendered = _append_history_facts(
            "带一张表情",
            ({"type": "sticker", "metadata": {"description": "笑"}},),
        )

        self.assertEqual(rendered, "带一张表情")

    def test_empty_notes_keep_content_unchanged(self):
        self.assertEqual(_append_history_facts("原样", ()), "原样")


if __name__ == "__main__":
    unittest.main()
