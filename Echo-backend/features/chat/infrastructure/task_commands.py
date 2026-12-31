from collections.abc import Awaitable, Callable

from shared.config import settings

from features.chat.domain.task_commands import parse_task_command


_ACTIVE = frozenset({"queued", "running", "pausing", "paused", "blocked"})
_STATUS = {
    "queued": "排队中",
    "running": "进行中",
    "pausing": "正在暂停",
    "paused": "已暂停",
    "completed": "已完成",
    "cancelled": "已取消",
    "blocked": "需要检查",
    "expired": "已过期",
}


class LongTaskConversationCommandsAdapter:
    async def respond(
        self,
        *,
        user_id: str,
        conversation_id: str,
        message: str,
        turn_id: str,
        verify_owner: Callable[[], Awaitable[None]],
    ) -> str | None:
        if not (settings.agent_enabled and settings.long_tasks_enabled):
            return None
        command = parse_task_command(message)
        if command is None:
            return None

        from features.agent.public import (
            control_long_task,
            create_long_task,
            list_long_tasks,
            run_bound_start_long_task,
        )

        if command.action == "need_materials":
            return "请在「长期任务」里提交三份论文摘要，也可以把它们贴在同一条消息里，标题分别用 [A]、[B]、[C] 开头。"

        if command.action == "create":
            await verify_owner()

            async def start() -> str:
                task = await create_long_task(
                    user_id=user_id,
                    goal=command.goal,
                    materials=command.materials,
                    conversation_id=conversation_id,
                    notify_on_completion=command.notify_on_completion,
                    request_id=turn_id,
                )
                return task.task_id

            result = await run_bound_start_long_task(
                user_id=user_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                start=start,
            )
            if not result.data.get("task_id"):
                return "这次没有确认任务已创建。请先在「长期任务」里看一下，避免重复提交。"
            return "已接收论文比较任务。你可以继续聊天，进度和结果都能在「长期任务」里查看。"

        tasks = await list_long_tasks(user_id=user_id, conversation_id=conversation_id)
        active = [task for task in tasks if task.status in _ACTIVE]
        if len(active) > 1:
            return "这段对话有几项长期任务。请打开「长期任务」选中具体那一项。"
        if not active:
            if command.action == "status" and tasks:
                last = tasks[0]
                return f"最近一项任务{_STATUS.get(last.status, '状态已更新')}，请在「长期任务」查看详情。"
            return None
        task = active[0]
        if command.action == "status":
            return f"这项任务{_STATUS.get(task.status, '状态已更新')}，已完成 {task.completed}/{task.total} 份材料。"
        if command.action == "resume" and message.strip("。！! ") == "继续" and task.status not in {"paused", "blocked"}:
            return None

        material_id = None
        action = "pause" if command.action == "clarify" else command.action
        if command.material_index is not None:
            if command.material_index >= len(task.materials):
                return "这项任务没有对应序号的材料，请在任务详情里核对。"
            if task.status != "paused":
                return "请等任务显示已暂停，再排除材料。"
            material_id = task.materials[command.material_index].material_id

        await verify_owner()
        try:
            updated = await control_long_task(
                user_id=user_id,
                task_id=task.task_id,
                action=action,
                material_id=material_id,
                request_id=turn_id,
            )
        except ValueError:
            return "任务状态已变化，请在「长期任务」刷新后核对。"
        if updated is None:
            return "没有找到这项任务，请刷新「长期任务」。"
        if command.action == "clarify":
            return "我先停下这项任务。你想换掉哪份材料？确认后请再说继续。"
        if action == "exclude":
            return "已排除指定材料，任务仍保持暂停。"
        return f"这项任务{_STATUS.get(updated.status, '状态已更新')}。"
