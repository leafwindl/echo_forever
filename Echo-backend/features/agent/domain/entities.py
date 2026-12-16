from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from features.agent.domain.trust import ContentTrust, EffectClass, UntrustedSource


class AgentToolStatus(StrEnum):
    COMPLETED = "completed"
    NO_RESULT = "no_result"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


class AgentRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    BLOCKED = "blocked"


class ProactiveAction(StrEnum):
    SEND = "send"
    SKIP = "skip"


@dataclass(frozen=True)
class ProactiveDecision:
    action: ProactiveAction
    topic: str = "casual_check_in"
    tone: str = "gentle"
    safe_fact_ids: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""


@dataclass(frozen=True)
class SourceReference:
    title: str
    url: str
    snippet: str = ""
    published_at: str | None = None


@dataclass(frozen=True)
class ContentPart:
    type: str
    text: str = ""
    sticker_id: str = ""
    url: str = ""
    # Place a sticker after this 0-based text segment. -1 keeps legacy
    # before_text/after_text placement for the whole reply.
    after_text_index: int = -1


@dataclass(frozen=True)
class ContextNote:
    """一条要写进对话历史的事实，供以后追问时回答。

    由产出它的工具自己写清楚，不套统一模板：网页写网址，游戏写时长，
    命令写退出码。它只给模型看，不返回客户端。
    """

    text: str


@dataclass(frozen=True)
class AgentToolCall:
    call_id: str
    tool_name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class AgentToolResult:
    call_id: str
    tool_name: str
    status: AgentToolStatus
    arguments: dict[str, Any] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    safe_for_model: str = ""
    content_parts: tuple[ContentPart, ...] = field(default_factory=tuple)
    sources: tuple[SourceReference, ...] = field(default_factory=tuple)
    error_code: str | None = None
    # 工具自己声明交付形态，运行时不认具体工具名。
    published_segments: tuple[str, ...] = field(default_factory=tuple)
    sticker_placement: str | None = None
    # 工具看到的事实，随消息落库，下一轮作为历史上下文的一部分。
    context_notes: tuple[ContextNote, ...] = field(default_factory=tuple)
    # 内容信任级别：默认不可信，只有明确标记可信的后端结果才升级。
    trust: ContentTrust = ContentTrust.UNTRUSTED
    # 产出该结果的不可信来源；模型上下文与后续门禁共享同一份血缘。
    untrusted_sources: tuple[UntrustedSource, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class AgentModelResponse:
    text: str = ""
    tool_calls: tuple[AgentToolCall, ...] = field(default_factory=tuple)
    finish_reason: str = ""
    provider_request_id: str = ""


@dataclass(frozen=True)
class AgentTurnResult:
    status: AgentRunStatus = AgentRunStatus.COMPLETED
    reply_text: str = ""
    sources: tuple[SourceReference, ...] = field(default_factory=tuple)
    content_parts: tuple[ContentPart, ...] = field(default_factory=tuple)
    tool_results: tuple[AgentToolResult, ...] = field(default_factory=tuple)
    run_id: str = ""
    model_steps: int = 0
    error_code: str | None = None
    reply_segments: tuple[str, ...] = field(default_factory=tuple)
    sticker_placement: str = "after_text"
    context_notes: tuple[ContextNote, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ToolSpecification:
    name: str
    description: str
    timeout_seconds: int
    allowed_modes: tuple[str, ...] = ("chat", "call")
    max_calls_per_turn: int = 4
    max_successful_calls_per_turn: int | None = None
    # 副作用分级；未显式声明时由 ToolDefinition 按工具名 fail-closed 解析。
    effect_class: EffectClass | None = None
