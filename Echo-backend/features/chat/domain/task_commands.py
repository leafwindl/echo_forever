"""Recognize explicit task requests in the current trusted APP message."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class TaskCommand:
    action: str
    goal: str = ""
    materials: tuple[tuple[str, str], ...] = ()
    material_index: int | None = None
    notify_on_completion: bool = False


_SHORT_COMMANDS = {
    "读到哪了": "status",
    "做到哪了": "status",
    "任务进度": "status",
    "查看任务进度": "status",
    "先暂停": "pause",
    "等一下先别做了": "pause",
    "暂停任务": "pause",
    "把那个暂停": "pause",
    "继续": "resume",
    "继续任务": "resume",
    "取消任务": "cancel",
    "不用做了取消": "cancel",
}
_MATERIAL_LABEL = re.compile(r"^\[([ABC])\][ \t]*(\S[^\n]*)$", re.MULTILINE)
_EXCLUDE = re.compile(r"(?:先)?(?:排除|去掉)第([一二三123])篇|第([一二三123])篇(?:先)?排除")
_CLARIFY = re.compile(r"(?:先等等|等一下|先停一下)(?:材料可能要换|可能要换材料)")


def parse_task_command(message: str) -> TaskCommand | None:
    first, _, rest = message.strip().partition("\n")
    if re.fullmatch(r"(?:请|帮我)?比较(?:这|下面)?三(?:篇|份)(?:论文|摘要)(?:的)?(?:研究)?动机.{0,120}", first):
        matches = list(_MATERIAL_LABEL.finditer(rest))
        if [item.group(1) for item in matches] != ["A", "B", "C"] or rest[:matches[0].start()].strip():
            return TaskCommand("need_materials")
        materials = tuple(
            (
                match.group(1) + " · " + match.group(2).strip(),
                rest[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(rest)].strip(),
            )
            for index, match in enumerate(matches)
        )
        if not all(text for _, text in materials):
            return TaskCommand("need_materials")
        return TaskCommand("create", first, materials, notify_on_completion="告诉我" in first)

    if rest or len(first) > 35:
        return None
    command = re.sub(r"[，。！？、!?\s]", "", first)
    if command in _SHORT_COMMANDS:
        return TaskCommand(_SHORT_COMMANDS[command])
    match = _EXCLUDE.fullmatch(command)
    if match is not None:
        number = match.group(1) or match.group(2)
        index = {"一": 0, "二": 1, "三": 2, "1": 0, "2": 1, "3": 2}[number]
        return TaskCommand("exclude", material_index=index)
    if _CLARIFY.fullmatch(command):
        return TaskCommand("clarify")
    return None
