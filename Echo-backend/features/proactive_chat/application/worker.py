from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

from features.agent.domain.delivery import (
    AgentDeliveryPlanError,
    build_delivery_items,
    validate_agent_delivery_segments,
)
from features.agent.domain.entities import AgentRunStatus, AgentToolStatus
from features.chat.application.generate_reply import GenerateChatReply
from features.chat.domain.delivery_timing import DeliveryTimingPolicy
from features.chat.domain.dialogue_style import guard_dialogue_reply
from features.chat.domain.services import ChatRequestGuard
from features.chat.infrastructure.events import ChatEvent, ChatEventBroker
from features.proactive_chat.domain.contact_policy import (
    ContactKind,
    decide_contact,
)
from features.proactive_chat.infrastructure.postgres_repository import (
    PostgresProactiveChatRepository,
    job_run_owner_state,
)

logger = logging.getLogger(__name__)

# Echo 在虚拟机小号上看到的主号联系人名
_WECHAT_NOTIFY_TARGET = "叶子"


def _iso_to_datetime(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


class ProcessProactiveChatJobs:
    def __init__(
        self,
        *,
        repository: PostgresProactiveChatRepository,
        reply_generator: GenerateChatReply,
        request_guard: ChatRequestGuard,
        event_broker: ChatEventBroker,
        timing_policy: DeliveryTimingPolicy,
        lease_seconds: int,
        daily_budget: int = 20,
        allow_spontaneous_jobs: bool = True,
    ):
        self.repository = repository
        self.reply_generator = reply_generator
        self.request_guard = request_guard
        self.event_broker = event_broker
        self.timing_policy = timing_policy
        self.lease_seconds = lease_seconds
        self.daily_budget = daily_budget
        self.allow_spontaneous_jobs = allow_spontaneous_jobs

    async def run_once(self) -> bool:
        # Run ID 在 claim 前生成，由 claim 原子写入队列行；整条链路只用一个 ID。
        run_id = f"run_{uuid.uuid4().hex}"
        job = self.repository.claim_due_job(self.lease_seconds, run_id)
        if job is None:
            if not self.allow_spontaneous_jobs:
                return False
            return self.repository.create_spontaneous_job_if_due()
        # 任何模型调用（含 planner）之前先确认本次领取仍归属本 Run。
        if (
            self.repository.job_run_owner_state(
                job.job_id, run_id, job.lease_generation
            )
            is not None
        ):
            logger.warning(
                "Proactive job lost ownership before execution job_id=%s generation=%s",
                job.job_id,
                job.lease_generation,
            )
            return True
        if job.goal_id is not None:
            return await self._deliver_goal_job(job, run_id)
        if job.schedule_id is None and not self.allow_spontaneous_jobs:
            self.repository.suppress_job(
                job.job_id,
                "presence_owns_spontaneous",
                lease_generation=job.lease_generation,
            )
            return True
        if not self.request_guard.try_acquire(job.user_id):
            self.repository.defer_job_to(
                job.job_id,
                datetime.now(UTC) + timedelta(seconds=1),
                "chat_busy",
                lease_generation=job.lease_generation,
            )
            return True

        try:
            preference, schedule, conversation_id = self.repository.load_job_context(job)
            if job.schedule_id is not None and schedule is None:
                self.repository.suppress_job(
                    job.job_id,
                    "schedule_deleted",
                    lease_generation=job.lease_generation,
                )
                return True
            if schedule is not None and schedule.status != "active":
                self.repository.suppress_job(
                    job.job_id,
                    "schedule_inactive",
                    lease_generation=job.lease_generation,
                )
                return True
            explicit = schedule is not None and schedule.created_by == "user_request"
            decision = decide_contact(
                preference,
                kind=(
                    ContactKind.SPONTANEOUS
                    if schedule is None
                    else ContactKind.SCHEDULE
                ),
                now=datetime.now(UTC),
                schedule_created_by=(
                    schedule.created_by if schedule is not None else None
                ),
            )
            if decision.outcome == "suppress":
                self.repository.suppress_job(
                    job.job_id,
                    decision.reason,
                    lease_generation=job.lease_generation,
                )
                return True
            if self._suppress_changed_spontaneous_job(job, schedule, "before_generation"):
                return True

            now = datetime.now(UTC)
            if decision.outcome == "defer" and decision.defer_until is not None:
                self.repository.defer_job_to(
                    job.job_id,
                    decision.defer_until,
                    decision.reason,
                    lease_generation=job.lease_generation,
                )
                return True

            intent = (
                schedule.intent
                if schedule is not None
                else "Start a natural, low-pressure check-in if it is genuinely appropriate."
            )
            prompt = (
                "This is a system-generated proactive trigger, not an incoming user message. "
                "No current user activity has been observed. Use the following intent as "
                f"internal context only: {intent}. Do not mention schedules, workers, "
                "notifications, or that you were waiting. Do not state or imply that the "
                "user is awake, online, reading, responding, energetic, available, or "
                "currently doing something unless verified by an actual user message. "
                "Phrase uncertain current-state references conditionally, such as asking "
                "them to reply after they wake up or when they are free. "
                "If no natural message is appropriate, return no user-visible text."
            )
            started = time.perf_counter()
            try:
                prepared = await self.reply_generator.prepare(
                    user_id=job.user_id,
                    message=prompt,
                    conversation_id=conversation_id,
                    conversation_mode="proactive",
                    proactive_intent=(schedule.intent if schedule is not None else ""),
                    proactive_force_send=explicit,
                    owner_ref=job.job_id,
                    owner_kind="proactive_job",
                    run_id=run_id,
                    claim_attempt=job.lease_generation,
                    owner_check=lambda: self.repository.job_run_owner_state(
                        job.job_id, run_id, job.lease_generation
                    ),
                )
                validate_agent_delivery_segments(prepared.reply_segments)
            except AgentDeliveryPlanError:
                self.repository.suppress_job(
                    job.job_id,
                    "agent_output_rejected",
                    lease_generation=job.lease_generation,
                )
                logger.warning(
                    "Proactive chat job suppressed job_id=%s reason=agent_output_rejected",
                    job.job_id,
                    exc_info=True,
                )
                return True
            if self._suppress_changed_spontaneous_job(job, schedule, "before_persistence"):
                return True
            # 生成耗时期间用户可能已经关闭自发消息或暂停联系；提交前按最新偏好重新判定，
            # 显式用户日程继续由 decide_contact 的 explicit 分支保护。
            preference, schedule, conversation_id = self.repository.load_job_context(job)
            if job.schedule_id is not None and schedule is None:
                self.repository.suppress_job(
                    job.job_id,
                    "schedule_deleted",
                    lease_generation=job.lease_generation,
                )
                return True
            if schedule is not None and schedule.status != "active":
                self.repository.suppress_job(
                    job.job_id,
                    "schedule_inactive",
                    lease_generation=job.lease_generation,
                )
                return True
            latest_decision = decide_contact(
                preference,
                kind=(
                    ContactKind.SPONTANEOUS
                    if schedule is None
                    else ContactKind.SCHEDULE
                ),
                now=datetime.now(UTC),
                schedule_created_by=(
                    schedule.created_by if schedule is not None else None
                ),
            )
            if latest_decision.outcome == "suppress":
                self.repository.suppress_job(
                    job.job_id,
                    latest_decision.reason,
                    lease_generation=job.lease_generation,
                )
                return True
            if latest_decision.outcome == "defer" and latest_decision.defer_until is not None:
                self.repository.defer_job_to(
                    job.job_id,
                    latest_decision.defer_until,
                    latest_decision.reason,
                    lease_generation=job.lease_generation,
                )
                return True
            duplicate_checker = getattr(self.repository, "has_recent_assistant_content", None)
            if (
                schedule is None
                and callable(duplicate_checker)
                and duplicate_checker(
                    job.user_id,
                    conversation_id,
                    prepared.reply_segments,
                )
            ):
                self.repository.suppress_job(
                    job.job_id,
                    "duplicate_delivery",
                    lease_generation=job.lease_generation,
                )
                logger.info(
                    "Proactive chat job suppressed job_id=%s reason=duplicate_delivery",
                    job.job_id,
                )
                return True
            if not prepared.reply_segments and not prepared.content_parts:
                reason = (
                    (
                        prepared.error_code
                        if prepared.error_code.startswith("planner_")
                        else f"agent_failed:{prepared.error_code}"
                    )
                    if prepared.error_code
                    else "agent_skip"
                )
                self.repository.suppress_job(
                    job.job_id,
                    reason,
                    lease_generation=job.lease_generation,
                )
                logger.warning(
                    "Proactive chat job suppressed job_id=%s reason=%s",
                    job.job_id,
                    reason,
                )
                return True
            delivery_items = build_delivery_items(
                prepared.reply_segments,
                tuple(
                    part
                    for part in prepared.content_parts
                    if part.type == "sticker"
                ),
                prepared.sticker_placement,
            )
            delivery_types = [item.message_type for item in delivery_items]
            presentation = self.timing_policy.build(
                delivery_types=tuple(delivery_types or ["text"]),
                agent_elapsed_ms=int((time.perf_counter() - started) * 1000),
                text_segments=prepared.reply_segments,
            )
            messages = self.repository.persist_delivery(
                job=job,
                preference=preference,
                schedule=schedule,
                conversation_id=conversation_id,
                reply_segments=prepared.reply_segments,
                content_parts=prepared.content_parts,
                sticker_placement=prepared.sticker_placement,
                agent_turn_id=prepared.run_id,
            )
            if not messages:
                return True
            self._record_delivery_events(job.user_id, conversation_id, messages)
            # 主动消息优先走微信：App 侧照常记录，微信是主要触达渠道
            from features.desktop.public import send_wechat_delivery

            try:
                await send_wechat_delivery(
                    user_id=job.user_id,
                    items=delivery_items,
                )
            except Exception:
                logger.warning(
                    "Proactive WeChat delivery failed job_id=%s",
                    job.job_id,
                    exc_info=True,
                )
            await self.event_broker.publish(
                job.user_id,
                ChatEvent(
                    event="chat.delivery.created",
                    data={
                        "turn_id": job.job_id,
                        "reply_group_id": f"proactive_{job.job_id}",
                        "conversation_id": conversation_id,
                        "origin": "proactive",
                        "trigger_id": schedule.schedule_id if schedule else job.job_id,
                        "presentation": {
                            "agent_elapsed_ms": presentation.agent_elapsed_ms,
                            "initial_delay_ms": presentation.initial_delay_ms,
                            "message_delays_ms": list(presentation.message_delays_ms),
                        },
                        "messages": messages,
                    },
                ),
            )
            logger.info(
                "Proactive chat job delivered job_id=%s messages=%s", job.job_id, len(messages)
            )
            return True
        except Exception as exc:
            self.repository.fail_job(job, type(exc).__name__)
            logger.exception("Proactive chat job failed job_id=%s", job.job_id)
            return True
        finally:
            self.request_guard.release(job.user_id)

    @staticmethod
    def _record_delivery_events(
        user_id: str,
        conversation_id: str,
        messages: list[dict[str, object]],
    ) -> None:
        """主动消息不经过聊天用例，这里补写统一事件流。"""
        from features.conversation_events.public import (
            ACTOR_ECHO,
            EVENT_MESSAGE,
            record_conversation_event,
        )

        try:
            for message in messages:
                record_conversation_event(
                    event_type=EVENT_MESSAGE,
                    source="proactive",
                    actor=ACTOR_ECHO,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    content=str(message.get("content") or ""),
                    payload={
                        "message_id": message.get("message_id"),
                        "message_type": message.get("message_type"),
                        "reply_group_id": message.get("reply_group_id"),
                    },
                    source_created_at=_iso_to_datetime(message.get("created_at")),
                )
        except Exception:
            logger.warning("record proactive delivery events failed", exc_info=True)

    async def _deliver_goal_job(self, job, run_id: str) -> bool:
        """投递 presence 产出的目标：文案已经在生成念头时写好，这里只做门禁与投递。"""
        goal = self.repository.get_goal(job.goal_id)
        if goal is None:
            self.repository.suppress_job(
                job.job_id,
                "goal_missing",
                lease_generation=job.lease_generation,
            )
            return True
        if not self.request_guard.try_acquire(job.user_id):
            self.repository.defer_job_to(
                job.job_id,
                datetime.now(UTC) + timedelta(seconds=1),
                "chat_busy",
                lease_generation=job.lease_generation,
            )
            return True

        try:
            preference, _schedule, conversation_id = self.repository.load_job_context(job)
            now = datetime.now(UTC)
            decision = decide_contact(
                preference,
                kind=ContactKind.PRESENCE_GOAL,
                now=now,
            )
            if decision.outcome == "suppress":
                self._settle_goal_suppressed(job, goal, decision.reason)
                return True
            if decision.outcome == "defer" and decision.defer_until is not None:
                self.repository.defer_job_to(
                    job.job_id,
                    decision.defer_until,
                    decision.reason,
                    lease_generation=job.lease_generation,
                )
                return True

            # 三档预算：quiet 1 / standard 6 / active 12（按当日已投递目标计）。
            level = getattr(preference, "proactivity_level", "standard") or "standard"
            budget = self.daily_budget
            if self.repository.count_goals_reported_today(goal.user_id) >= budget:
                self._settle_goal_suppressed(
                    job,
                    goal,
                    "daily_budget",
                    result_summary=f"当日主动预算已用尽（{level}）",
                )
                return True

            has_action = bool(goal.action_intent.strip())
            pure_action = has_action
            action_executed = False
            if has_action:
                (
                    segments,
                    result_status,
                    result_summary,
                    action_executed,
                ) = await self._execute_goal_actions(
                    goal,
                    conversation_id,
                    owner_ref=job.job_id,
                    run_id=run_id,
                    claim_attempt=job.lease_generation,
                )
            else:
                prepared = await self.reply_generator.prepare(
                    user_id=job.user_id,
                    message=goal.intent,
                    conversation_id=conversation_id,
                    conversation_mode="proactive",
                    proactive_intent=goal.intent,
                    proactive_plan=goal.plan,
                    proactive_force_send=True,
                    proactive_skip_planner=True,
                    proactive_brief=goal.intent,
                    owner_ref=job.job_id,
                    owner_kind="proactive_job",
                    run_id=run_id,
                    claim_attempt=job.lease_generation,
                    owner_check=lambda: self.repository.job_run_owner_state(
                        job.job_id, run_id, job.lease_generation
                    ),
                )
                if prepared.error_code:
                    self._settle_goal_suppressed(
                        job, goal, "agent_output_rejected"
                    )
                    logger.info(
                        "Proactive chat job suppressed job_id=%s "
                        "reason=agent_output_rejected code=%s",
                        job.job_id,
                        prepared.error_code,
                    )
                    return True
                segments = prepared.reply_segments
                result_status, result_summary = "success", ""
            # 生成或动作完成后再次读取最新偏好，禁止使用过期视图触发外部投递。
            preference, _schedule, conversation_id = self.repository.load_job_context(job)
            latest_decision = decide_contact(
                preference,
                kind=ContactKind.PRESENCE_GOAL,
                now=datetime.now(UTC),
            )
            if latest_decision.outcome == "suppress":
                if action_executed:
                    return self._finish_executed_action(
                        job,
                        goal,
                        result_status,
                        result_summary,
                        latest_decision.reason,
                    )
                self._settle_goal_suppressed(job, goal, latest_decision.reason)
                return True
            if latest_decision.outcome == "defer" and latest_decision.defer_until is not None:
                if action_executed:
                    return self._finish_executed_action(
                        job,
                        goal,
                        result_status,
                        result_summary,
                        latest_decision.reason,
                    )
                self.repository.defer_job_to(
                    job.job_id,
                    latest_decision.defer_until,
                    latest_decision.reason,
                    lease_generation=job.lease_generation,
                )
                return True
            if pure_action and action_executed and not any(
                segment.strip() for segment in segments
            ):
                # 工具已经产生副作用，只是没有可展示正文；封存结果，不重排也不通知。
                return self._finish_executed_action(
                    job,
                    goal,
                    result_status,
                    result_summary,
                    "empty_reply",
                )
            if pure_action:
                # L0 只写内部历史；L1/L2 才接触用户。
                from features.agent.public import get_action_spec, parse_action_kind

                spec = get_action_spec(parse_action_kind(goal.action_intent))
                tier = spec.tier if spec is not None else 0
                note = " ".join(segment.strip() for segment in segments if segment.strip())
                if not note:
                    note = f"做了{goal.action_intent[:40]}，没有更多细节。"
                # 先做受保护的终态提交，再接触外部渠道；旧 Worker 在此被拒绝。
                if not self.repository.complete_goal_job(
                    job,
                    goal_id=goal.goal_id,
                    result_status=result_status,
                    result_summary=result_summary,
                ):
                    logger.warning(
                        "Proactive goal report rejected, skip delivery "
                        "job_id=%s goal_id=%s",
                        job.job_id,
                        goal.goal_id,
                    )
                    return True
                if tier > 0:
                    from features.chat.public import deliver_external_assistant_message
                    from features.desktop.public import send_wechat_message

                    try:
                        await send_wechat_message(
                            user_id=job.user_id,
                            chat=_WECHAT_NOTIFY_TARGET,
                            text=note,
                        )
                    except Exception:
                        logger.warning("activity delivery failed", exc_info=True)
                    try:
                        await deliver_external_assistant_message(
                            user_id=job.user_id,
                            content=note,
                            idempotency_key=f"agenda_action:{goal.goal_id}",
                            producer="presence",
                            event_source="presence",
                        )
                    except Exception:
                        logger.warning("activity history failed", exc_info=True)
                else:
                    try:
                        from features.chat.public import record_internal_assistant_note

                        record_internal_assistant_note(
                            user_id=job.user_id,
                            conversation_id=conversation_id,
                            content=note,
                            producer="presence",
                            event_source="presence_action",
                        )
                    except Exception:
                        logger.warning("record pure action note failed", exc_info=True)
                logger.info(
                    "Proactive pure action done job_id=%s goal_id=%s status=%s",
                    job.job_id,
                    goal.goal_id,
                    result_status,
                )
                return True
            if not any(segment.strip() for segment in segments):
                self._settle_goal_suppressed(
                    job, goal, "empty_goal", result_summary=result_summary
                )
                return True
            segments = tuple(segment.strip() for segment in segments if segment.strip())

            presentation = self.timing_policy.build(
                delivery_types=("text",),
                agent_elapsed_ms=0,
                text_segments=segments,
            )
            messages = self.repository.persist_delivery(
                job=job,
                preference=preference,
                schedule=None,
                conversation_id=conversation_id,
                reply_segments=segments,
                content_parts=(),
                sticker_placement="after_text",
                agent_turn_id=goal.goal_id,
                goal_result_status=result_status,
                goal_result_summary=result_summary,
            )
            if not messages:
                # 受保护的投递提交被拒，说明本次领取已不属于自己；不得再写 Goal。
                return True
            self._record_delivery_events(job.user_id, conversation_id, messages)
            await self.event_broker.publish(
                job.user_id,
                ChatEvent(
                    event="chat.delivery.created",
                    data={
                        "turn_id": job.job_id,
                        "reply_group_id": f"goal_{job.job_id}",
                        "conversation_id": conversation_id,
                        "origin": "presence",
                        "trigger_id": goal.goal_id,
                        "presentation": {
                            "agent_elapsed_ms": presentation.agent_elapsed_ms,
                            "initial_delay_ms": presentation.initial_delay_ms,
                            "message_delays_ms": list(presentation.message_delays_ms),
                        },
                        "messages": messages,
                    },
                ),
            )
            logger.info(
                "Proactive goal delivered job_id=%s goal_id=%s result=%s",
                job.job_id,
                goal.goal_id,
                result_status,
            )
            return True
        except Exception as exc:
            self.repository.fail_goal_job(
                job,
                goal_id=goal.goal_id,
                error_code=type(exc).__name__,
            )
            logger.exception("Proactive goal job failed job_id=%s", job.job_id)
            return True
        finally:
            self.request_guard.release(job.user_id)

    async def _execute_goal_actions(
        self,
        goal,
        conversation_id: str,
        *,
        owner_ref: str | None = None,
        run_id: str | None = None,
        claim_attempt: int | None = None,
    ) -> tuple[tuple[str, ...], str, str, bool]:
        """给模型一次主动机会：可以照念头做，也可以换个更有理由的动作。

        `action_intent` 只是倾向，不是命令；代码只负责判断结果、兜底和记账。
        """
        from features.agent.public import (
            get_action_spec,
            parse_action_kind,
            run_chat_agent,
        )
        from features.chat.public import build_proactive_writer_messages

        spec = get_action_spec(parse_action_kind(goal.action_intent))
        tool_scope = spec.tool_scope if spec is not None else None
        messages = await build_proactive_writer_messages(
            user_id=goal.user_id,
            conversation_id=conversation_id,
            brief=goal.intent,
            plan=goal.plan,
            action_intent=goal.action_intent,
        )
        if not messages:
            return (), "failed", "主动动作提示缺失", False
        if (
            owner_ref
            and run_id
            and job_run_owner_state(owner_ref, run_id, claim_attempt or 0)
            is not None
        ):
            return (), "failed", "租约已失效", False
        try:
            result = await run_chat_agent(
                user_id=goal.user_id,
                message="根据后端批准的主动聊天安全摘要生成自然正文。",
                messages=messages,
                conversation_id=conversation_id,
                conversation_mode="proactive",
                tools_enabled=True,
                tool_scope=tool_scope,
                owner_ref=owner_ref,
                owner_kind="proactive_job",
                run_id=run_id,
                claim_attempt=claim_attempt,
                owner_check=lambda: job_run_owner_state(
                    owner_ref or "", run_id or "", claim_attempt or 0
                ),
            )
        except Exception as exc:
            return (), "failed", f"主动执行异常：{type(exc).__name__}", False

        segments = result.reply_segments or (
            (result.reply_text,) if result.reply_text.strip() else ()
        )
        # 工具执行结果由服务端写入：COMPLETED 表示动作已经发生（含部分成功）。
        completed_tools = [
            tool_result.tool_name
            for tool_result in result.tool_results
            if tool_result.status == AgentToolStatus.COMPLETED
        ]
        failed_tools = [
            tool_result.tool_name
            for tool_result in result.tool_results
            if tool_result.status in {AgentToolStatus.FAILED, AgentToolStatus.TIMED_OUT}
        ]
        action_executed = bool(completed_tools)
        if result.status != AgentRunStatus.COMPLETED:
            detail = f"主动执行未完成：{result.error_code or 'empty_reply'}"
            if action_executed:
                return (), "partial", detail, True
            return (), "failed", detail, False
        # 工具结果返回后可能已被新 Worker 接管；丢失归属时不得继续交付。
        if (
            job_run_owner_state(owner_ref or "", run_id or "", claim_attempt or 0)
            is not None
        ):
            return (
                (),
                "partial" if action_executed else "failed",
                "租约已失效",
                action_executed,
            )

        guarded_segments: list[str] = []
        for segment in segments:
            cleaned, _violations = guard_dialogue_reply(
                segment,
                goal.intent,
                allow_empty=True,
            )
            if cleaned.strip():
                guarded_segments.append(cleaned.strip())
        if not guarded_segments and not action_executed:
            return (), "failed", "风格检查后为空", False
        if failed_tools:
            return (
                tuple(guarded_segments),
                "partial",
                "部分动作失败：" + ",".join(failed_tools),
                action_executed,
            )
        return tuple(guarded_segments), "success", "", action_executed

    def _finish_executed_action(
        self,
        job,
        goal,
        result_status: str,
        result_summary: str,
        reason: str,
    ) -> bool:
        """动作已经执行：封存结果并跳过本次通知，禁止重排后重复执行。"""
        if not self.repository.complete_goal_job(
            job,
            goal_id=goal.goal_id,
            result_status=result_status,
            result_summary=result_summary,
        ):
            logger.warning(
                "Proactive executed goal report rejected, skip notification "
                "job_id=%s goal_id=%s",
                job.job_id,
                goal.goal_id,
            )
            return True
        logger.info(
            "Proactive action already executed; skip notification "
            "job_id=%s goal_id=%s status=%s reason=%s",
            job.job_id,
            goal.goal_id,
            result_status,
            reason,
        )
        return True

    def _settle_goal_suppressed(
        self, job, goal, reason: str, result_summary: str = ""
    ) -> bool:
        """放弃 Goal：同一事务内 Job suppressed 与 Goal failed，旧 Worker 被拒。"""
        settled = self.repository.suppress_goal_job(
            job,
            goal_id=goal.goal_id,
            reason=reason,
            result_summary=result_summary,
        )
        if not settled:
            logger.warning(
                "Proactive goal suppress-write rejected job_id=%s goal_id=%s",
                job.job_id,
                goal.goal_id,
            )
        return bool(settled)

    def _suppress_changed_spontaneous_job(self, job, schedule, phase: str) -> bool:
        if schedule is not None or not self.repository.spontaneous_job_context_changed(job):
            return False
        self.repository.suppress_job(
            job.job_id,
            "spontaneous_context_changed",
            lease_generation=job.lease_generation,
        )
        logger.info(
            "Proactive chat job suppressed job_id=%s reason=spontaneous_context_changed "
            "phase=%s",
            job.job_id,
            phase,
        )
        return True
