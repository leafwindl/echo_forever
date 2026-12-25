"""Fixed channel vocabulary shared by context rendering and reply validation."""
import re

CHANNEL_LABELS = {
    "app_chat": "主客户端",
    "wechat": "微信端",
    "device_voice": "设备",
}

# 自主消息没有对话渠道，用 producer 标签说明它由谁发起；
# 有渠道的消息一律用渠道标签，避免把自主消息误归到 APP/微信。
_PRODUCER_HISTORY_LABELS = {
    "bili_worker": "B站自主",
    "presence": "主动活动",
    "proactive": "主动消息",
    "system": "系统",
}


def history_source_label(row) -> str:
    channel = str(row.get("conversation_channel") or "").strip()
    if channel:
        return CHANNEL_LABELS.get(channel, "未知")
    producer = str(row.get("producer") or "").strip()
    return _PRODUCER_HISTORY_LABELS.get(producer, "未知")


_LABEL = "|".join(map(re.escape, (*CHANNEL_LABELS.values(), *_PRODUCER_HISTORY_LABELS.values())))
_ECHOED_HISTORY_LABEL = re.compile(
    rf"^\s*(?:[\[［]\s*(?:{_LABEL})\s*[\]］]|来自\s*(?:{_LABEL})\s*[:：])\s*"
)


def strip_echoed_history_labels(text: str) -> str:
    """去掉模型复读的历史来源标签；当前渠道由服务端能力块声明。"""
    return "\n".join(_strip_line_prefix(line) for line in text.split("\n"))


def _strip_line_prefix(line: str) -> str:
    while match := _ECHOED_HISTORY_LABEL.match(line):
        line = line[match.end():]
    return line
