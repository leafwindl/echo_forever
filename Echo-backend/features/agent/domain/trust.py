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


_CANCEL_INTENT_MARKERS = (
    "取消",
    "撤销",
    "删掉",
    "删除",
    "关掉",
    "关闭",
    "停掉",
    "停止",
    "不用提醒",
    "不要提醒",
    "别提醒",
    "别再提醒",
    "cancel",
)
_CANCEL_NEGATIONS = (
    "不要取消",
    "别取消",
    "不用取消",
    "不要删",
    "别删",
    "不用删",
    "不要关",
    "别关",
    "不用关",
)


def message_requests_schedule_cancellation(message: str) -> bool:
    """Cheap lexical gate before looking up schedules for an explicit cancel."""
    text = (message or "").strip().casefold()
    if not text or any(neg in text for neg in _CANCEL_NEGATIONS):
        return False
    return any(marker in text for marker in _CANCEL_INTENT_MARKERS)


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
