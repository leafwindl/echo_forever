"""Server-side trust gate for high-risk tool effects (ADR-031 / A13).

Grants are issued only by trusted server/user-confirmation code. Model text or
tool output can never mint a grant. Grants are bound to the concrete effect
and single-use; missing confirmation fails closed.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import BaseModel

from features.agent.domain.entities import AgentToolCall
from features.agent.domain.trust import (
    UNTRUSTED_CONFIRMATION_REQUIRED,
    EffectClass,
    PolicyDecision,
    UntrustedSource,
    effect_digest,
)

logger = logging.getLogger(__name__)

DEFAULT_GRANT_TTL_SECONDS = 120


@dataclass(frozen=True)
class UserAuthorizationGrant:
    grant_id: str
    user_id: str
    conversation_id: str | None
    run_id: str
    effect_type: str
    effect_digest: str
    issued_at: datetime
    expires_at: datetime
    max_uses: int = 1
    consumed_count: int = 0
    revoked: bool = False


@dataclass(frozen=True)
class EffectRequest:
    effect_type: str
    target: dict[str, Any]
    parameters: dict[str, Any]


class UserAuthorizationService:
    """In-process trusted confirmation store (fail-closed restart = grants lost)."""

    def __init__(self) -> None:
        self._grants: dict[str, UserAuthorizationGrant] = {}
        self._lock = threading.Lock()

    def issue_grant(
        self,
        *,
        user_id: str,
        conversation_id: str | None,
        run_id: str,
        effect_type: str,
        digest: str,
        ttl_seconds: int = DEFAULT_GRANT_TTL_SECONDS,
        now: datetime | None = None,
    ) -> UserAuthorizationGrant:
        if not user_id:
            raise ValueError("grant requires authenticated user_id")
        if ttl_seconds <= 0:
            raise ValueError("grant ttl must be positive")
        issued_at = now or datetime.now(UTC)
        grant = UserAuthorizationGrant(
            grant_id=uuid4().hex,
            user_id=user_id,
            conversation_id=conversation_id,
            run_id=run_id,
            effect_type=effect_type,
            effect_digest=digest,
            issued_at=issued_at,
            expires_at=issued_at + timedelta(seconds=ttl_seconds),
        )
        with self._lock:
            self._grants[grant.grant_id] = grant
        logger.info(
            "authorization grant issued user_id=%s conversation_id=%s run_id=%s "
            "effect_type=%s grant_id=%s",
            user_id,
            conversation_id,
            run_id,
            effect_type,
            grant.grant_id,
        )
        return grant

    def consume_grant(
        self,
        *,
        user_id: str,
        conversation_id: str | None,
        run_id: str,
        effect_type: str,
        digest: str,
        now: datetime | None = None,
    ) -> str | None:
        """Atomically consume one matching grant; returns grant_id or None."""
        current = now or datetime.now(UTC)
        with self._lock:
            for grant_id, grant in list(self._grants.items()):
                if (
                    grant.revoked
                    or grant.consumed_count >= grant.max_uses
                    or current >= grant.expires_at
                ):
                    continue
                if (
                    grant.user_id == user_id
                    and grant.conversation_id == conversation_id
                    and grant.run_id == run_id
                    and grant.effect_type == effect_type
                    and grant.effect_digest == digest
                ):
                    updated = replace(grant, consumed_count=grant.consumed_count + 1)
                    self._grants[grant_id] = updated
                    return grant_id
        return None

    def revoke_user_grants(self, user_id: str) -> int:
        """User disables authorization: every outstanding grant is invalidated."""
        with self._lock:
            revoked = 0
            for grant_id, grant in list(self._grants.items()):
                if grant.user_id == user_id and not grant.revoked:
                    self._grants[grant_id] = replace(grant, revoked=True)
                    revoked += 1
            return revoked


def canonical_model_dump(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return value


class ToolTrustGate:
    """Evaluates tool effects against untrusted-turn provenance and grants."""

    def __init__(self, authorizations: UserAuthorizationService) -> None:
        self.authorizations = authorizations

    def effect_for(
        self,
        context: Any,
        tool_name: str,
        arguments: Any,
    ) -> EffectRequest:
        dumped = canonical_model_dump(arguments)
        if not isinstance(dumped, dict):
            dumped = {"value": dumped}
        return EffectRequest(
            effect_type=f"tool:{tool_name}",
            target={
                "user_id": context.user_id,
                "conversation_id": context.conversation_id,
            },
            parameters=dumped,
        )

    def evaluate(
        self,
        *,
        context: Any,
        call: AgentToolCall,
        effect_class: EffectClass,
        arguments: Any,
    ) -> PolicyDecision:
        sources: tuple[UntrustedSource, ...] = getattr(
            context, "untrusted_sources", ()
        )
        if effect_class != EffectClass.HIGH_RISK or not sources:
            return PolicyDecision(allowed=True)
        if call.tool_name == "cancel_chat_schedule":
            schedule_id = str(getattr(arguments, "schedule_id", "") or "").strip()
            explicitly_trusted = tuple(
                getattr(context, "trusted_cancel_schedule_ids", ()) or ()
            )
            if schedule_id and schedule_id in explicitly_trusted:
                logger.info(
                    "authorization allowed user_id=%s conversation_id=%s run_id=%s "
                    "tool=%s explicit_trusted_cancel=true",
                    context.user_id,
                    context.conversation_id,
                    context.agent_turn_id,
                    call.tool_name,
                )
                return PolicyDecision(allowed=True)
        effect = self.effect_for(context, call.tool_name, arguments)
        digest = effect_digest(
            user_id=context.user_id,
            conversation_id=context.conversation_id,
            run_id=context.agent_turn_id,
            effect_type=effect.effect_type,
            target=effect.target,
            parameters=effect.parameters,
        )
        grant_id = self.authorizations.consume_grant(
            user_id=context.user_id,
            conversation_id=context.conversation_id,
            run_id=context.agent_turn_id,
            effect_type=effect.effect_type,
            digest=digest,
        )
        if grant_id is None:
            logger.warning(
                "authorization denied reason=untrusted_high_risk_requires_confirmation "
                "user_id=%s conversation_id=%s run_id=%s tool=%s sources=%s",
                context.user_id,
                context.conversation_id,
                context.agent_turn_id,
                call.tool_name,
                sorted({source.source_type for source in sources}),
            )
            return PolicyDecision(
                allowed=False,
                error_code=UNTRUSTED_CONFIRMATION_REQUIRED,
                reason="untrusted content cannot authorize a high-risk effect",
            )
        logger.info(
            "authorization allowed user_id=%s conversation_id=%s run_id=%s tool=%s "
            "grant_id=%s",
            context.user_id,
            context.conversation_id,
            context.agent_turn_id,
            call.tool_name,
            grant_id,
        )
        return PolicyDecision(allowed=True)


_default_authorizations = UserAuthorizationService()


def get_default_authorization_service() -> UserAuthorizationService:
    """Process-wide store used by tool execution and trusted confirmation paths."""
    return _default_authorizations


__all__ = [
    "EffectRequest",
    "ToolTrustGate",
    "UserAuthorizationGrant",
    "UserAuthorizationService",
    "canonical_model_dump",
    "effect_digest",
    "get_default_authorization_service",
]
