"""Trust and effect classification for tool content (ADR-031 / S4).

Trust is a property of data provenance, never granted by model text. Unknown
tools and unknown provenance are treated as high risk / untrusted.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ContentTrust(StrEnum):
    TRUSTED = "trusted"
    UNTRUSTED = "untrusted"


class EffectClass(StrEnum):
    OBSERVE = "observe"
    SELF_STATE = "self_state"
    HIGH_RISK = "high_risk"


@dataclass(frozen=True)
class UntrustedSource:
    """Provenance of untrusted content participating in the current turn."""

    source_type: str
    source_ref: str = ""
    tool_call_id: str = ""

    def to_payload(self) -> dict[str, str]:
        return {
            "source_type": self.source_type,
            "source_ref": self.source_ref,
            "tool_call_id": self.tool_call_id,
        }


# Effects whose only consequence is reading data into the model context. They
# may run regardless of untrusted content, but their output is untrusted.
_OBSERVE_TOOLS = frozenset(
    {
        "search_web",
        "bili_browse",
        "wechat_messages",
        "wechat_sessions",
        "phone_status",
        "phone_observe",
        "phone_screenshot",
        "phone_screen_ocr",
        "phone_notifications",
        "desktop_status",
        "desktop_look",
        "desktop_screenshot",
        "computer_screenshot",
        "list_chat_schedules",
    }
)
# Effects that only change Echo-owned state (presentation, companion state or
# companion relationship state) without touching external systems, files,
# devices or other people.
_SELF_STATE_TOOLS = frozenset(
    {
        "emit_chat_beats",
        "send_sticker",
        "adjust_affection",
        "pause_proactive_contact",
        "resume_proactive_contact",
        "request_stage_advance",
        "respond_stage_advance",
    }
)


def resolve_effect_class(tool_name: str) -> EffectClass:
    """Static, fail-closed classification; unlisted tools are HIGH_RISK."""
    name = tool_name.strip()
    if name in _OBSERVE_TOOLS:
        return EffectClass.OBSERVE
    if name in _SELF_STATE_TOOLS:
        return EffectClass.SELF_STATE
    return EffectClass.HIGH_RISK


def canonical_digest(payload: Any) -> str:
    text = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def effect_digest(
    *,
    user_id: str,
    conversation_id: str | None,
    run_id: str,
    effect_type: str,
    target: dict[str, Any] | None = None,
    parameters: dict[str, Any] | None = None,
) -> str:
    """Digest binds the authenticated principal, turn and full concrete effect."""
    return canonical_digest(
        {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "run_id": run_id,
            "effect_type": effect_type,
            "target": target or {},
            "parameters": parameters or {},
        }
    )


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    error_code: str = ""
    reason: str = ""


UNTRUSTED_CONFIRMATION_REQUIRED = "untrusted_high_risk_requires_confirmation"


# Only an affirmative, complete, single-target cancellation command may
# authorize a cancellation without a fresh grant. Questions, hypotheticals,
# negations and multi-step prose stay conservative and require confirmation.
_CANCEL_POLITE_PREFIX = (
    r"(?:请|请你|麻烦|麻烦你|帮我|帮忙|帮我一下|给我|我要|我想|我需要|"
    r"我决定|现在|立即|立刻|马上|直接|就|还是|要)*"
)
_CANCEL_ACTION = r"(?:取消|撤销|删除|删掉|关掉|关闭|停掉|停止|cancel|(?:不用|不要|不需要|不必|别再?)(?:再)?提醒)"
_CANCEL_TRAILING = r"(?:掉|了|吧|啊|呀|哦|嘛|谢谢|谢谢你|麻烦了)*"
_DIRECT_CANCEL_COMMAND = re.compile(
    rf"^{_CANCEL_POLITE_PREFIX}{_CANCEL_ACTION}{_CANCEL_TRAILING}$"
)
_BA_CANCEL_COMMAND = re.compile(
    rf"^(?:麻烦|请)?(?:帮我|帮忙|给我)?[把将].+?{_CANCEL_ACTION}{_CANCEL_TRAILING}$"
)
_TARGET_FIRST_STOP_COMMAND = re.compile(
    rf"^.+?(?:不用|不要|不需要|不必|别再?)(?:再)?提醒(?:我)?{_CANCEL_TRAILING}$"
)
_ACTION_FIRST_TARGET_COMMAND = re.compile(
    rf"^{_CANCEL_POLITE_PREFIX}{_CANCEL_ACTION}(?:掉)?"
    r"(?:(?:我|我的|那个|这个|该|这|那)?[^，,。；;！？?!]{0,30}"
    r"(?:提醒|schedule_[A-Za-z0-9_]+))$"
)
_CANCEL_QUESTION_RE = re.compile(
    r"(?:如何|怎么|怎样|为什么|为何|是否|能否|能不能|可不可以|可不可行|"
    r"要不要|该不该|是不是|有没有|什么|啥|请问|告诉我|想知道|吗|呢|[?？])"
)
_CANCEL_HYPOTHETICAL_RE = re.compile(r"(?:如果|假如|要是|的话|万一|一旦|假设|比如|例如)")
_NEGATED_CANCEL_RE = re.compile(
    r"(?:不要|不想|不愿|不打算|没打算|不准备|不用|不必|无需|不需要|别|不|没|未|勿|莫|非)"
    r"[^。；;，,\n]{0,4}(?:取消|撤销|删除|删掉|关掉|关闭|停掉|停止|cancel)"
)


def message_requests_schedule_cancellation(message: str) -> bool:
    """Accept only a complete, affirmative cancellation command.

    Questions, negations, hypotheticals and multi-clause explanations return
    False and therefore always require a fresh single-use confirmation.
    """
    text = (message or "").strip().casefold()
    if not text or "\n" in text:
        return False
    if _CANCEL_QUESTION_RE.search(text) or _CANCEL_HYPOTHETICAL_RE.search(text):
        return False
    if _NEGATED_CANCEL_RE.search(text):
        return False
    # Trim harmless sentence-ending punctuation only; embedded punctuation is
    # treated as extra prose and falls back to confirmation.
    text = re.sub(r"[。.!！~～\s]+$", "", text).strip()
    if not text or re.search(r"[。；;！？?！\n]", text):
        return False
    # Strip harmless sentence-final particles before matching the command.
    text = re.sub(r"(?:吧|了|呀|啊|哦|嘛|谢谢|谢谢你|麻烦了)+$", "", text).strip()
    if not text:
        return False
    return bool(
        _DIRECT_CANCEL_COMMAND.match(text)
        or _ACTION_FIRST_TARGET_COMMAND.match(text)
        or _BA_CANCEL_COMMAND.match(text)
        or _TARGET_FIRST_STOP_COMMAND.match(text)
    )


def explicitly_cancelled_schedule_ids(
    message: str,
    schedules: Iterable[Any],
) -> tuple[str, ...]:
    """Return the single own schedule a trusted message explicitly cancels.

    The trusted current user message must carry a cancel intent and either
    name the opaque schedule_id or contain exactly one active/paused schedule's
    user-visible label. Ambiguous or generic cancel requests return no implicit
    authorization and therefore require a matching single-use grant.
    """
    text = (message or "").strip().casefold()
    if not message_requests_schedule_cancellation(text):
        return ()
    id_matches: list[str] = []
    label_matches: list[str] = []
    for schedule in schedules:
        status = str(getattr(schedule, "status", "") or "").strip().casefold()
        if status not in {"active", "paused"}:
            continue
        schedule_id = str(getattr(schedule, "schedule_id", "") or "").strip()
        if not schedule_id:
            continue
        if re.search(
            rf"(?<![0-9a-z_]){re.escape(schedule_id.casefold())}(?![0-9a-z_])",
            text,
        ):
            id_matches.append(schedule_id)
            continue
        label = str(getattr(schedule, "user_visible_label", "") or "").strip().casefold()
        if len(label) >= 2 and label in text:
            label_matches.append(schedule_id)
    matches = list(dict.fromkeys(id_matches or label_matches))
    return (matches[0],) if len(matches) == 1 else ()
