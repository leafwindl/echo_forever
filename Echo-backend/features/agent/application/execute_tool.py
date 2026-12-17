from __future__ import annotations

import asyncio

from pydantic import ValidationError

from features.agent.domain.entities import (
    AgentToolCall,
    AgentToolResult,
    AgentToolStatus,
)
from features.agent.domain.tools import ToolExecutionContext, ToolRegistry
from features.agent.application.authorization import (
    ToolTrustGate,
    get_default_authorization_service,
)
from features.agent.application.confirmations import (
    ConfirmationService,
    get_default_confirmation_service,
)
from features.agent.domain.trust import (
    UNTRUSTED_CONFIRMATION_REQUIRED,
    UntrustedSource,
    effect_digest,
)


class ToolExecutor:
    def __init__(
        self,
        registry: ToolRegistry,
        trust_gate: ToolTrustGate | None = None,
        confirmations: ConfirmationService | None = None,
    ):
        self.registry = registry
        self.trust_gate = trust_gate or ToolTrustGate(get_default_authorization_service())
        self.confirmations = confirmations or get_default_confirmation_service()

    async def execute(
        self,
        context: ToolExecutionContext,
        call: AgentToolCall,
    ) -> AgentToolResult:
        definition = self.registry.get(call.tool_name)
        if definition is None:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code="unknown_tool",
            )
        matching_results = tuple(
            result
            for result in context.prior_results
            if result.tool_name == call.tool_name and result.arguments == call.arguments
        )
        if matching_results:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code="duplicate_tool_call",
            )
        if context.conversation_mode not in definition.specification.allowed_modes:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code="tool_not_allowed_in_mode",
            )
        successful_call_limit = definition.specification.max_successful_calls_per_turn
        successful_call_count = sum(
            result.tool_name == call.tool_name and result.status == AgentToolStatus.COMPLETED
            for result in context.prior_results
        )
        if successful_call_limit is not None and successful_call_count >= successful_call_limit:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code="tool_success_limit",
            )
        previous_call_count = sum(
            result.tool_name == call.tool_name
            for result in context.prior_results
        )
        if previous_call_count >= definition.specification.max_calls_per_turn:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code="tool_call_limit",
            )
        try:
            arguments = definition.arguments_model.model_validate(call.arguments)
        except ValidationError:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code="invalid_tool_arguments",
            )
        decision = self.trust_gate.evaluate(
            context=context,
            call=call,
            effect_class=definition.effect_class,
            arguments=arguments,
        )
        if not decision.allowed:
            pending_data: dict = {}
            if (
                decision.error_code == UNTRUSTED_CONFIRMATION_REQUIRED
                and not context.is_confirmation_resume
            ):
                effect = self.trust_gate.effect_for(context, call.tool_name, arguments)
                digest = effect_digest(
                    user_id=context.user_id,
                    conversation_id=context.conversation_id,
                    run_id=context.agent_turn_id,
                    effect_type=effect.effect_type,
                    target=effect.target,
                    parameters=effect.parameters,
                )
                pending = self.confirmations.create(
                    context=context,
                    tool_name=call.tool_name,
                    arguments=arguments,
                    effect_type=effect.effect_type,
                    digest=digest,
                )
                pending_data = {
                    "confirmation_id": pending.confirmation_id,
                    "confirmation_status": "pending",
                    "expires_at": pending.expires_at.isoformat(),
                }
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                data=pending_data,
                error_code=decision.error_code
                or "untrusted_high_risk_requires_confirmation",
            )
        try:
            result = await asyncio.wait_for(
                definition.handler(context, arguments),
                timeout=definition.specification.timeout_seconds,
            )
        except TimeoutError:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.TIMED_OUT,
                arguments=call.arguments,
                error_code="tool_timeout",
            )
        except Exception as exc:
            return AgentToolResult(
                call_id=call.call_id,
                tool_name=call.tool_name,
                status=AgentToolStatus.FAILED,
                arguments=call.arguments,
                error_code=type(exc).__name__,
            )
        untrusted_sources = tuple(
            source
            if source.tool_call_id
            else UntrustedSource(
                source_type=source.source_type,
                source_ref=source.source_ref,
                tool_call_id=call.call_id,
            )
            for source in result.untrusted_sources
        )
        return AgentToolResult(
            call_id=call.call_id,
            tool_name=call.tool_name,
            status=result.status,
            arguments=call.arguments,
            data=result.data,
            safe_for_model=result.safe_for_model,
            content_parts=result.content_parts,
            sources=result.sources,
            error_code=result.error_code,
            published_segments=result.published_segments,
            sticker_placement=result.sticker_placement,
            context_notes=result.context_notes,
            trust=result.trust,
            untrusted_sources=untrusted_sources,
        )
