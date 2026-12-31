import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Sequence

from shared.prompting.renderer import (
    LONG_TASK_PAPER_COMPARISON_POLICY,
    LONG_TASK_PAPER_EVIDENCE_POLICY,
)

from features.agent.domain.long_tasks import (
    MAX_MATERIAL_TEXT_LENGTH,
    MAX_MATERIAL_TITLE_LENGTH,
    MAX_TASK_GOAL_LENGTH,
    MAX_TASK_ID_LENGTH,
    MAX_TASK_MATERIALS,
    LongTask,
    LongTaskRepository,
    TaskAction,
    TaskClaim,
    TaskSubmission,
)
from features.agent.domain.services import AgentConversationModel

logger = logging.getLogger(__name__)


def _validated_text(value: str, field: str, limit: int) -> str:
    clean = value.strip()
    if not clean or len(clean) > limit or "\x00" in clean:
        raise ValueError(f"{field} must contain 1–{limit} valid characters")
    return clean


class LongTaskService:
    def __init__(self, repository: LongTaskRepository):
        self.repository = repository

    async def create(
        self,
        *,
        user_id: str,
        goal: str,
        materials: Sequence[tuple[str, str]],
        conversation_id: str | None,
        notify_on_completion: bool,
        request_id: str | None,
    ) -> LongTask:
        if not 1 <= len(materials) <= MAX_TASK_MATERIALS:
            raise ValueError(f"A task requires 1–{MAX_TASK_MATERIALS} materials")
        submission = TaskSubmission(
            user_id=user_id,
            conversation_id=conversation_id,
            goal=_validated_text(goal, "Goal", MAX_TASK_GOAL_LENGTH),
            materials=tuple(
                (
                    _validated_text(title, "Material title", MAX_MATERIAL_TITLE_LENGTH),
                    _validated_text(source, "Material text", MAX_MATERIAL_TEXT_LENGTH),
                )
                for title, source in materials
            ),
            notify_on_completion=notify_on_completion,
            request_id=(
                _validated_text(request_id, "Request ID", MAX_TASK_ID_LENGTH)
                if request_id is not None
                else None
            ),
        )
        return await asyncio.to_thread(self.repository.create, submission)

    async def list(self, user_id: str, conversation_id: str | None) -> tuple[LongTask, ...]:
        return tuple(await asyncio.to_thread(self.repository.list, user_id, conversation_id))

    async def get(self, user_id: str, task_id: str) -> LongTask | None:
        return await asyncio.to_thread(self.repository.get, user_id, task_id)

    async def control(
        self,
        *,
        user_id: str,
        task_id: str,
        action: str,
        material_id: str | None,
        request_id: str | None,
    ) -> LongTask | None:
        command = TaskAction(action)
        if (command is TaskAction.EXCLUDE) != (material_id is not None):
            raise ValueError("Material ID is required only when excluding a paper")
        if material_id is not None:
            material_id = _validated_text(material_id, "Material ID", MAX_TASK_ID_LENGTH)
        if request_id is not None:
            request_id = _validated_text(request_id, "Request ID", MAX_TASK_ID_LENGTH)
        return await asyncio.to_thread(
            self.repository.control, user_id, task_id, command, material_id, request_id
        )


TaskCompletionDelivery = Callable[[str, str | None, str], Awaitable[None]]


class ReadOnlyPaperComparison:
    def __init__(self, model: AgentConversationModel):
        self.model = model

    async def _read_json(self, instructions: str, payload: dict) -> dict:
        response = await self.model.complete(
            [
                {"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            (),
            structured_output=True,
            tool_choice="none",
        )
        if response.tool_calls:
            raise ValueError("Unexpected tool call from a paper comparison step")
        output = json.loads(response.text or "")
        if not isinstance(output, dict):
            raise ValueError("Expected a JSON object from the paper comparison model")
        return output

    async def evidence(self, *, goal: str, source: str) -> str | None:
        output = await self._read_json(
            LONG_TASK_PAPER_EVIDENCE_POLICY,
            {"comparison_goal": goal, "untrusted_paper_text": source},
        )
        quote = output["quote"]
        if quote is None:
            return None
        if not isinstance(quote, str) or not quote.strip() or len(quote) > 500:
            raise ValueError("Invalid evidence quote")
        # Models sometimes normalize space or newline runs in otherwise literal quotations.
        quote = " ".join(quote.split())
        if quote not in " ".join(source.split()):
            raise ValueError("Evidence quote did not occur in the authorized material")
        return quote

    async def compare(self, claim: TaskClaim) -> str:
        evidence = claim.evidence
        if any(paper.quote for paper in evidence):
            output = await self._read_json(
                LONG_TASK_PAPER_COMPARISON_POLICY,
                {
                    "response_language": "zh" if re.search(r"[\u3400-\u9fff]", claim.goal) else "en",
                    "untrusted_evidence": [
                        {"title": paper.title, "quote": paper.quote} for paper in evidence
                    ],
                },
            )
            comparison = output["comparison"]
            if not isinstance(comparison, str):
                raise ValueError("Invalid paper comparison")
            comparison = _validated_text(comparison, "Comparison", 2_000)
        else:
            comparison = "当前纳入的材料中没有足够的研究动机引文可供比较。"
        sources = "\n".join(
            f"- {paper.title} · {paper.quote or '材料未提供足够的研究动机依据'}"
            for paper in evidence
        )
        return f"{comparison}\n\n论文依据\n{sources}"


class LongTaskWorker:
    def __init__(
        self,
        repository: LongTaskRepository,
        comparison: ReadOnlyPaperComparison,
        deliver_completion: TaskCompletionDelivery,
        *,
        operation_timeout_seconds: float = 30,
        lease_seconds: int = 45,
    ):
        self.repository = repository
        self.comparison = comparison
        self.deliver_completion = deliver_completion
        self.operation_timeout_seconds = operation_timeout_seconds
        self.lease_seconds = lease_seconds

    async def run_once(self) -> bool:
        claim = await asyncio.to_thread(self.repository.claim, self.lease_seconds)
        if claim is None:
            return False
        if claim.notification_key is not None:
            await self._notify(claim, claim.notification_key)
        else:
            await self._execute_step(claim)
        return True

    async def _notify(self, claim: TaskClaim, key: str) -> None:
        delivered = False
        try:
            async with asyncio.timeout(self.operation_timeout_seconds):
                await self.deliver_completion(claim.user_id, claim.conversation_id, key)
            delivered = True
        except Exception as error:
            logger.warning(
                "Long task completion delivery will retry task_id=%s error_type=%s",
                claim.task_id,
                type(error).__name__,
            )
        await asyncio.to_thread(self.repository.finish_notification, claim, delivered=delivered)

    async def _execute_step(self, claim: TaskClaim) -> None:
        try:
            async with asyncio.timeout(self.operation_timeout_seconds):
                if claim.source_text is None:
                    quote, result = None, await self.comparison.compare(claim)
                else:
                    quote = await self.comparison.evidence(goal=claim.goal, source=claim.source_text)
                    result = None
        except TimeoutError:
            await asyncio.to_thread(self.repository.fail_step, claim, "model_timeout")
        except Exception as error:
            logger.warning(
                "Paper comparison step failed task_id=%s logical_step_id=%s error_type=%s",
                claim.task_id,
                claim.logical_step_id,
                type(error).__name__,
            )
            await asyncio.to_thread(self.repository.fail_step, claim, "paper_comparison_failed")
        else:
            await asyncio.to_thread(self.repository.complete_step, claim, quote=quote, result=result)

    async def run(self) -> None:
        while True:
            try:
                if await self.run_once():
                    continue
            except Exception as error:
                logger.warning("Long task worker retry error_type=%s", type(error).__name__)
            await asyncio.sleep(1)
