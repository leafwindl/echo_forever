"""Trusted-user confirmation for gated high-risk tool effects (P0).

Pending requests are created by the server-side gate, never by model text or
tool output.  Confirming from an authenticated APP request mints a normal
single-use authorization grant and re-runs the same ToolExecutor gate, so the
handler is reached at most once and only for the exact stored effect.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from uuid import uuid4

from features.agent.application.authorization import (
    ToolTrustGate,
    UserAuthorizationService,
    canonical_model_dump,
    get_default_authorization_service,
)
from features.agent.domain.entities import AgentToolCall, AgentToolResult, AgentToolStatus
from features.agent.domain.tools import ToolExecutionContext, ToolRegistry
from features.agent.domain.trust import (
    UNTRUSTED_CONFIRMATION_REQUIRED,
    UntrustedSource,
    effect_digest,
)

DEFAULT_CONFIRMATION_TTL_SECONDS = 600


class _ExecutorLike(Protocol):
    registry: ToolRegistry
    trust_gate: Any

    async def execute(
        self, context: ToolExecutionContext, call: AgentToolCall
    ) -> AgentToolResult: ...


class ConfirmationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PendingConfirmation:
    confirmation_id: str
    user_id: str
    conversation_id: str | None
    conversation_mode: str
    trigger_message: str
    run_id: str
    tool_name: str
    arguments: dict[str, Any]
    effect_type: str
    effect_digest: str
    untrusted_sources: tuple[UntrustedSource, ...]
    created_at: datetime
    expires_at: datetime
    status: str = "pending"
    result_status: str | None = None
    result_error: str | None = None
    result_data: dict[str, Any] = field(default_factory=dict)

    def public_dict(self, now: datetime | None = None) -> dict[str, Any]:
        current = now or datetime.now(UTC)
        effective_status = self.status
        if self.status == "pending" and current >= self.expires_at:
            effective_status = "expired"
        return {
            "confirmation_id": self.confirmation_id,
            "status": effective_status,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "effect_type": self.effect_type,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "result_status": self.result_status,
            "result_error": self.result_error,
            "result_data": self.result_data,
        }


class ConfirmationService:
    def __init__(
        self,
        authorizations: UserAuthorizationService,
        *,
        ttl_seconds: int = DEFAULT_CONFIRMATION_TTL_SECONDS,
        max_items: int = 500,
    ) -> None:
        self.authorizations = authorizations
        self.ttl_seconds = ttl_seconds
        self.max_items = max_items
        self._items: dict[str, PendingConfirmation] = {}
        self._lock = threading.Lock()

    def _expire_locked(self, now: datetime) -> None:
        for key, item in list(self._items.items()):
            if item.status == "pending" and now >= item.expires_at:
                self._items[key] = replace(item, status="expired")
        if len(self._items) > self.max_items:
            keep = sorted(
                self._items.values(),
                key=lambda item: item.created_at,
                reverse=True,
            )[: self.max_items]
            self._items = {item.confirmation_id: item for item in keep}

    def create(
        self,
        *,
        context: ToolExecutionContext,
        tool_name: str,
        arguments: Any,
        effect_type: str,
        digest: str,
    ) -> PendingConfirmation:
        now = datetime.now(UTC)
        dumped = canonical_model_dump(arguments)
        if not isinstance(dumped, dict):
            raise ValueError("confirmation arguments must be an object")
        with self._lock:
            self._expire_locked(now)
            for item in self._items.values():
                if (
                    item.status == "pending"
                    and item.user_id == context.user_id
                    and item.conversation_id == context.conversation_id
                    and item.run_id == context.agent_turn_id
                    and item.tool_name == tool_name
                    and item.effect_type == effect_type
                    and item.effect_digest == digest
                ):
                    return item
            item = PendingConfirmation(
                confirmation_id=f"confirm_{uuid4().hex}",
                user_id=context.user_id,
                conversation_id=context.conversation_id,
                conversation_mode=context.conversation_mode,
                trigger_message=context.trigger_message,
                run_id=context.agent_turn_id,
                tool_name=tool_name,
                arguments=dumped,
                effect_type=effect_type,
                effect_digest=digest,
                untrusted_sources=tuple(context.untrusted_sources),
                created_at=now,
                expires_at=now + timedelta(seconds=self.ttl_seconds),
            )
            self._items[item.confirmation_id] = item
            self._expire_locked(now)
            return item

    def list_for_user(self, user_id: str) -> tuple[PendingConfirmation, ...]:
        now = datetime.now(UTC)
        with self._lock:
            self._expire_locked(now)
            return tuple(
                sorted(
                    (item for item in self._items.values() if item.user_id == user_id),
                    key=lambda item: item.created_at,
                    reverse=True,
                )
            )

    def reject(self, *, user_id: str, confirmation_id: str) -> PendingConfirmation:
        now = datetime.now(UTC)
        with self._lock:
            item = self._items.get(confirmation_id)
            if item is None or item.user_id != user_id:
                raise ConfirmationError("confirmation_not_found", "待确认操作不存在")
            if item.status == "pending" and now >= item.expires_at:
                item = replace(item, status="expired")
                self._items[confirmation_id] = item
            if item.status == "expired":
                raise ConfirmationError("confirmation_expired", "操作确认已过期")
            if item.status != "pending":
                raise ConfirmationError("confirmation_invalid_state", "操作确认已处理")
            item = replace(item, status="rejected")
            self._items[confirmation_id] = item
            return item

    async def confirm(
        self,
        *,
        user_id: str,
        confirmation_id: str,
        executor: _ExecutorLike,
    ) -> PendingConfirmation:
        now = datetime.now(UTC)
        with self._lock:
            item = self._items.get(confirmation_id)
            if item is None or item.user_id != user_id:
                raise ConfirmationError("confirmation_not_found", "待确认操作不存在")
            if item.status == "pending" and now >= item.expires_at:
                item = replace(item, status="expired")
                self._items[confirmation_id] = item
            if item.status == "expired":
                raise ConfirmationError("confirmation_expired", "操作确认已过期")
            if item.status != "pending":
                raise ConfirmationError("confirmation_invalid_state", "操作确认已处理")
            # Claim before any await: concurrent confirms only get here once.
            item = replace(item, status="executing")
            self._items[confirmation_id] = item

        def _finish(status: str, result: Any | None = None, error: str | None = None) -> PendingConfirmation:
            with self._lock:
                updated = replace(
                    item,
                    status=status,
                    result_status=(
                        result.status.value if result is not None else None
                    ),
                    result_error=(
                        result.error_code if result is not None else error
                    ),
                    result_data=dict(result.data) if result is not None else {},
                )
                self._items[confirmation_id] = updated
                return updated

        try:
            definition = executor.registry.get(item.tool_name)
            if definition is None:
                raise ConfirmationError("confirmation_tool_unavailable", "待确认工具不可用")
            arguments = definition.arguments_model.model_validate(item.arguments)
            context = ToolExecutionContext(
                user_id=item.user_id,
                conversation_id=item.conversation_id,
                conversation_mode=item.conversation_mode,
                trigger_message=item.trigger_message,
                agent_turn_id=item.run_id,
                untrusted_sources=item.untrusted_sources,
                is_confirmation_resume=True,
            )
            effect = executor.trust_gate.effect_for(context, item.tool_name, arguments)
            digest = effect_digest(
                user_id=item.user_id,
                conversation_id=item.conversation_id,
                run_id=item.run_id,
                effect_type=effect.effect_type,
                target=effect.target,
                parameters=effect.parameters,
            )
            if effect.effect_type != item.effect_type or digest != item.effect_digest:
                raise ConfirmationError("confirmation_mismatch", "操作目标或参数已变化")
            self.authorizations.issue_grant(
                user_id=item.user_id,
                conversation_id=item.conversation_id,
                run_id=item.run_id,
                effect_type=item.effect_type,
                digest=item.effect_digest,
            )
            call = AgentToolCall(
                call_id=f"confirmed_{item.confirmation_id}",
                tool_name=item.tool_name,
                arguments=item.arguments,
            )
            result = await executor.execute(context, call)
            if result.status == AgentToolStatus.COMPLETED:
                return _finish("confirmed", result=result)
            if result.error_code == UNTRUSTED_CONFIRMATION_REQUIRED:
                return _finish("failed", result=result, error="authorization_not_consumed")
            return _finish("failed", result=result)
        except ConfirmationError as exc:
            _finish("failed", error=exc.code)
            raise
        except Exception as exc:
            _finish("failed", error=type(exc).__name__)
            raise ConfirmationError("confirmation_execution_failed", "操作执行失败") from exc


def request_confirmation_for_context(
    *,
    context: ToolExecutionContext,
    tool_name: str,
    arguments: Any,
    confirmations: ConfirmationService | None = None,
) -> PendingConfirmation:
    """Submit one server-bound operation to the trusted confirmation store."""
    gate = ToolTrustGate(get_default_authorization_service())
    effect = gate.effect_for(context, tool_name, arguments)
    digest = effect_digest(
        user_id=context.user_id,
        conversation_id=context.conversation_id,
        run_id=context.agent_turn_id,
        effect_type=effect.effect_type,
        target=effect.target,
        parameters=effect.parameters,
    )
    return (confirmations or get_default_confirmation_service()).create(
        context=context,
        tool_name=tool_name,
        arguments=arguments,
        effect_type=effect.effect_type,
        digest=digest,
    )


_default_confirmations = ConfirmationService(get_default_authorization_service())


def get_default_confirmation_service() -> ConfirmationService:
    return _default_confirmations


__all__ = [
    "ConfirmationError",
    "ConfirmationService",
    "DEFAULT_CONFIRMATION_TTL_SECONDS",
    "PendingConfirmation",
    "get_default_confirmation_service",
    "request_confirmation_for_context",
]
