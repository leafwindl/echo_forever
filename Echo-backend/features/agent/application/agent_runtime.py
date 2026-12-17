"""一次 Agent turn 的运行入口。

runtime 只做四件事：装配输入（policy）、驱动循环（loop）、记账并翻译结果
（repository + AgentTurnResult）、在循环前后维护 Run 的执行事实。
它不认识具体工具，也不认识具体模式——模式差异全部落在 `TurnProfile` 里。

A4 两阶段启动（见 doc/A4_BINDING_REDESIGN.md）：

1. Worker 在 claim 前预生成 `run_id`，claim 时把 `agent_run_id` 与领取身份
   （`claim_attempt`）原子写入所属队列行；
2. runtime 用同一个 `run_id` 幂等创建 `agent_runs` 行；
3. 创建后执行**启动确认**：所属队列仍 running、仍指向本 Run、领取身份一致、
   租约有效；任一失败立即收敛，零模型、零工具；
4. 运行期在模型/工具边界继续做同样的归属检查，协作式停止。

`agent_runs` 不拥有租约；`ClaimIdentity` 是 A1 `lease_generation` 的临时替代。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from features.agent.application.model_loop import ModelToolLoop
from features.agent.domain.entities import AgentRunStatus, AgentTurnResult
from features.agent.domain.repositories import AgentRunRepository
from features.agent.domain.trust import UntrustedSource
from features.agent.domain.run_outcome import resolve_run_outcome
from features.agent.domain.turn_policy import TurnPolicy

logger = logging.getLogger(__name__)

# owner_check 的返回值语义（None 表示归属仍有效）。
OWNER_MISSING = "owner_missing"
OWNER_NOT_RUNNING = "owner_not_running"
OWNER_REASSIGNED = "owner_reassigned"
OWNER_LEASE_EXPIRED = "owner_lease_expired"


@dataclass(frozen=True)
class AgentTurn:
    user_id: str
    message: str
    messages: list[dict]
    conversation_id: str | None = None
    conversation_mode: str = "chat"
    sticker_intent: str = ""
    tools_enabled: bool = True
    allowed_tool_names: tuple[str, ...] | None = None
    tool_call_limit: int | None = None
    call_route_instruction: str = ""
    require_tool: bool = False
    on_text_delta: Callable[[str], Awaitable[None]] | None = None
    on_progress_text: Callable[[str], Awaitable[None]] | None = None
    # 执行归属：由调用方提供，用于启动收敛时判断所属队列是否仍然有效。
    owner_ref: str | None = None
    owner_kind: str | None = None
    # 预生成的 Run ID；为空时由 runtime 生成（无队列的同步路径）。
    run_id: str | None = None
    # 本次领取身份快照（A1 会替换为 lease_generation）。
    claim_attempt: int | None = None
    # 启动确认 + 运行期归属检查；返回 None 表示仍有效，否则返回失效原因。
    owner_check: Callable[[], str | None | Awaitable[str | None]] | None = None
    # 本轮已确认不可信的来源（来自消息渠道/外部历史/上下文血缘）。
    untrusted_sources: tuple[UntrustedSource, ...] = ()
    # 服务端推导的可信用户显式取消日程范围。
    trusted_cancel_schedule_ids: tuple[str, ...] = ()


def _persisted_status(state: dict | None) -> AgentRunStatus | None:
    if not state:
        return None
    try:
        return AgentRunStatus(str(state.get("status") or ""))
    except ValueError:
        return None


def _owner_matches(
    state: dict | None,
    owner_ref: str | None,
    owner_kind: str | None,
) -> bool:
    if not state:
        return False
    if not owner_ref or not owner_kind:
        return True
    return (
        str(state.get("owner_ref") or "") == owner_ref
        and str(state.get("owner_kind") or "") == owner_kind
    )


class AgentTurnRuntime:
    def __init__(
        self,
        *,
        repository: AgentRunRepository,
        loop: ModelToolLoop,
        policy: TurnPolicy,
        run_timeout_seconds: int,
    ):
        self.repository = repository
        self.loop = loop
        self.policy = policy
        self.run_timeout_seconds = run_timeout_seconds

    def _start_run(
        self,
        run_id: str,
        turn: AgentTurn,
        budget: dict,
        profile,
    ) -> bool:
        """幂等创建 Run；提交结果不确定时用同一个 run_id 查回或重试。"""
        try:
            self.repository.start(
                run_id,
                turn.user_id,
                turn.message,
                turn.conversation_mode,
                profile.max_steps,
                owner_ref=turn.owner_ref,
                owner_kind=turn.owner_kind,
                budget=budget,
            )
            return True
        except Exception:
            logger.warning("Agent run start failed run_id=%s", run_id, exc_info=True)

        state = self._read_state(run_id)
        if _owner_matches(state, turn.owner_ref, turn.owner_kind):
            return True
        try:
            # 同 ID 重试一次；仓储实现保证 ON CONFLICT 幂等。
            self.repository.start(
                run_id,
                turn.user_id,
                turn.message,
                turn.conversation_mode,
                profile.max_steps,
                owner_ref=turn.owner_ref,
                owner_kind=turn.owner_kind,
                budget=budget,
            )
            return True
        except Exception:
            logger.warning(
                "Agent run start retry failed run_id=%s", run_id, exc_info=True
            )
            return False

    def _read_state(self, run_id: str) -> dict | None:
        try:
            return self.repository.get_run_state(run_id)
        except Exception:
            logger.warning(
                "Agent run state read failed run_id=%s", run_id, exc_info=True
            )
            return None

    async def run(self, turn: AgentTurn) -> AgentTurnResult:
        profile = self.policy.profile(
            conversation_mode=turn.conversation_mode,
            tool_call_limit=turn.tool_call_limit,
        )
        budget = {
            "max_steps": profile.max_steps,
            "max_tool_calls": profile.max_tool_calls,
            "run_timeout_seconds": self.run_timeout_seconds,
        }
        run_id = turn.run_id or f"run_{uuid.uuid4().hex}"

        if not self._start_run(run_id, turn, budget, profile):
            # 无法确认 Run 已创建：不执行任何模型/工具，交由调用方收尾。
            return AgentTurnResult(
                status=AgentRunStatus.FAILED,
                run_id=run_id,
                error_code="run_create_failed",
            )

        stop_reason: str | None = None
        executed_steps = 0
        owner_check_suspended = False

        async def _owner_lost() -> str | None:
            """返回 None 表示归属仍有效；否则返回失效原因。"""
            nonlocal owner_check_suspended
            owner_check_suspended = False
            if turn.owner_check is None:
                return None
            try:
                reason = turn.owner_check()
                # 回调可以是同步的归属查询（如主动消息 Worker），也可以返回 Awaitable
                # （如聊天 Worker 把同步仓储查询放到受限线程池后返回的协程）。
                if inspect.isawaitable(reason):
                    owner_check_suspended = True
                    reason = await reason
                return reason
            except Exception:
                logger.warning(
                    "Agent run owner check failed run_id=%s", run_id, exc_info=True
                )
                # 无法确认归属时保守停止，不产生新副作用。
                return "owner_check_failed"

        def _state_stop_reason(stored: dict | None) -> str | None:
            if stored is None:
                # 无法确认 Run 仍是 running：保守停止，不产生新副作用。
                return "run_state_unavailable"
            status = str(stored.get("status") or "")
            if status == AgentRunStatus.CANCELLED.value:
                return "agent_cancelled"
            if status and status != AgentRunStatus.RUNNING.value:
                # 已被恢复器/并发请求终结：立即停止，最终以持久化终态为准。
                return "run_terminated"
            return None

        async def _is_cancelled() -> bool:
            nonlocal stop_reason
            state_reason = _state_stop_reason(self._read_state(run_id))
            if state_reason is not None:
                stop_reason = stop_reason or state_reason
                return True
            reason = await _owner_lost()
            if reason is not None:
                stop_reason = f"owner_lost:{reason}"
                return True
            if owner_check_suspended:
                # 归属查询挂起过：它返回的“仍有效”可能取自取消完成之前。
                # 放行下一次模型/工具调用前同步重读权威状态；这里不再 await，
                # 返回 False 之后并发取消无法再插入模型或工具调用之前。
                state_reason = _state_stop_reason(self._read_state(run_id))
                if state_reason is not None:
                    stop_reason = stop_reason or state_reason
                    return True
            return False

        # 启动确认：必须在任何模型/工具调用之前完成。
        startup_reason = await _owner_lost()
        if startup_reason is not None:
            self._finish_safely(
                run_id, 0, AgentRunStatus.FAILED, f"startup_aborted_{startup_reason}"
            )
            logger.info(
                "Agent run startup aborted run_id=%s reason=%s", run_id, startup_reason
            )
            return AgentTurnResult(
                status=AgentRunStatus.FAILED,
                run_id=run_id,
                error_code=f"startup_aborted_{startup_reason}",
            )

        try:
            messages = self.policy.initial_messages(
                messages=turn.messages,
                conversation_mode=turn.conversation_mode,
                message=turn.message,
                sticker_intent=turn.sticker_intent,
                call_route_instruction=turn.call_route_instruction,
            )
            deadline = asyncio.get_running_loop().time() + self.run_timeout_seconds
            outcome = await self.loop.run(
                user_id=turn.user_id,
                message=turn.message,
                conversation_id=turn.conversation_id,
                conversation_mode=turn.conversation_mode,
                profile=profile,
                messages=messages,
                run_id=run_id,
                deadline=deadline,
                tools_enabled=turn.tools_enabled,
                allowed_tool_names=turn.allowed_tool_names,
                require_tool=turn.require_tool,
                on_text_delta=turn.on_text_delta,
                on_progress_text=turn.on_progress_text,
                is_cancelled=_is_cancelled,
                untrusted_sources=turn.untrusted_sources,
                trusted_cancel_schedule_ids=turn.trusted_cancel_schedule_ids,
            )
            executed_steps = outcome.model_steps + outcome.tool_calls
            return self._finalize(run_id, outcome, executed_steps, stop_reason)
        except asyncio.CancelledError:
            # 父协程/服务中断：与用户取消区分；只在自己仍是 owner 时写中断终态。
            self._finish_safely(
                run_id, executed_steps, AgentRunStatus.FAILED, "run_interrupted"
            )
            raise
        except Exception as exc:
            # 消息装配、循环外异常等：必须留下执行事实，再把异常交给调用方。
            self._finish_safely(
                run_id, executed_steps, AgentRunStatus.FAILED, type(exc).__name__
            )
            raise

    def _finish_safely(
        self,
        run_id: str,
        steps: int,
        status: AgentRunStatus,
        error_code: str,
    ) -> None:
        try:
            self.repository.finish(
                run_id,
                steps,
                status=status,
                error_code=error_code,
            )
        except Exception:
            logger.warning(
                "Agent run terminal write failed run_id=%s status=%s",
                run_id,
                status,
                exc_info=True,
            )

    def _finalize(
        self,
        run_id: str,
        outcome,
        executed_steps: int,
        stop_reason: str | None,
    ) -> AgentTurnResult:
        if outcome.completed and outcome.error_code:
            # 降级交付：Run 记为 completed，但原因必须可观测。
            logger.warning(
                "Agent run completed with degraded reason run_id=%s reason=%s",
                run_id,
                outcome.error_code,
            )
        status, final_error = resolve_run_outcome(
            completed=outcome.completed,
            error_code=outcome.error_code,
        )
        stored = self._read_state(run_id) or {}
        stored_status = str(stored.get("status") or "")

        if status is AgentRunStatus.CANCELLED:
            if stored_status == AgentRunStatus.RUNNING.value:
                reason = (stop_reason or "agent_cancelled")[:200]
                try:
                    self.repository.cancel(run_id, reason, executed_steps)
                except Exception:
                    logger.warning(
                        "Agent run cancel write failed run_id=%s", run_id, exc_info=True
                    )
            elif stored_status == AgentRunStatus.CANCELLED.value:
                # 已在真实入口被取消：补记协作退出时实际执行的步数。
                try:
                    self.repository.update_cancelled_progress(run_id, executed_steps)
                except Exception:
                    logger.warning(
                        "Agent run cancelled progress update failed run_id=%s",
                        run_id,
                        exc_info=True,
                    )
            else:
                # 已被恢复器或并发请求终结：不交付本地产物，以持久化事实为准。
                return self._loser_result(run_id, outcome, stored)

            logger.info(
                "Agent run cancelled run_id=%s reason=%s steps=%s",
                run_id,
                stop_reason,
                executed_steps,
            )
            return AgentTurnResult(
                status=AgentRunStatus.CANCELLED,
                reply_text="",
                content_parts=(),
                tool_results=outcome.tool_results,
                run_id=run_id,
                model_steps=outcome.model_steps,
                error_code=final_error,
                reply_segments=(),
                sticker_placement=outcome.sticker_placement,
                context_notes=outcome.context_notes,
            )

        wrote = self.repository.finish(
            run_id,
            executed_steps,
            status=status,
            error_code=final_error,
        )
        if not wrote:
            # 已不是 owner（被取消或被恢复接管）：以持久化事实为准，且不交付本地产物。
            persisted = self._read_state(run_id)
            logger.info(
                "Agent run terminal write skipped run_id=%s stored_status=%s",
                run_id,
                _persisted_status(persisted),
            )
            return self._loser_result(run_id, outcome, persisted or {})

        return AgentTurnResult(
            status=status,
            reply_text=outcome.text,
            sources=outcome.sources,
            content_parts=outcome.content_parts,
            tool_results=outcome.tool_results,
            run_id=run_id,
            model_steps=outcome.model_steps,
            error_code=final_error,
            reply_segments=outcome.segments,
            sticker_placement=outcome.sticker_placement,
            context_notes=outcome.context_notes,
        )

    def _loser_result(
        self, run_id: str, outcome, persisted: dict
    ) -> AgentTurnResult:
        return AgentTurnResult(
            status=_persisted_status(persisted) or AgentRunStatus.CANCELLED,
            reply_text="",
            content_parts=(),
            tool_results=outcome.tool_results,
            run_id=run_id,
            model_steps=outcome.model_steps,
            error_code=persisted.get("error_code"),
            reply_segments=(),
            sticker_placement=outcome.sticker_placement,
            context_notes=outcome.context_notes,
        )
