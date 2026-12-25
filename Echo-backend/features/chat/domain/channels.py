from __future__ import annotations

import json
from dataclasses import dataclass

from shared.prompting.history_sources import CHANNEL_LABELS

from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    CHAT_CHANNEL_DEVICE,
    CHAT_CHANNEL_WECHAT,
)


@dataclass(frozen=True)
class ChannelCapability:
    """服务端声明的当前渠道能力；模型不根据历史消息样式猜测渠道。"""

    channel: str
    label: str
    transport: str
    reply_media: tuple[str, ...]
    inbound_media: tuple[str, ...]
    voice_output: bool
    guidance: str
    max_stickers: int | None = None


_CHANNEL_CAPABILITIES: dict[str, ChannelCapability] = {
    CHAT_CHANNEL_APP: ChannelCapability(
        channel=CHAT_CHANNEL_APP,
        label=CHANNEL_LABELS[CHAT_CHANNEL_APP],
        transport="APP 聊天界面",
        reply_media=("text_segments", "sticker"),
        inbound_media=("text", "image", "sticker"),
        voice_output=False,
        guidance=(
            "在主客户端聊天中，使用自然分段文本和表情包；历史图片只是上下文记录，"
            "不要依赖当前端未声明的按钮、卡片或语音展示能力。"
        ),
    ),
    CHAT_CHANNEL_WECHAT: ChannelCapability(
        channel=CHAT_CHANNEL_WECHAT,
        label=CHANNEL_LABELS[CHAT_CHANNEL_WECHAT],
        transport="微信桥接聊天",
        reply_media=("text_segments", "sticker"),
        inbound_media=("text", "image"),
        voice_output=False,
        max_stickers=1,
        guidance=(
            "当前回复经微信桥发送：使用自然分段文本；表情包会按图片发送，一轮回复只发第一张。"
            "不要依赖语音播报、Markdown 表格、按钮或卡片。"
        ),
    ),
    CHAT_CHANNEL_DEVICE: ChannelCapability(
        channel=CHAT_CHANNEL_DEVICE,
        label=CHANNEL_LABELS[CHAT_CHANNEL_DEVICE],
        transport="设备语音通话（call 模式）",
        reply_media=("spoken_text",),
        inbound_media=("voice_transcript",),
        voice_output=True,
        max_stickers=0,
        guidance=(
            "当前是设备语音通话：回复会被语音合成播报，使用口语化短句；"
            "不要输出表情包、Markdown 表格或依赖屏幕展示的内容。"
        ),
    ),
}


def resolve_channel_capability(channel: str | None) -> ChannelCapability:
    clean = (channel or "").strip()
    if clean in _CHANNEL_CAPABILITIES:
        return _CHANNEL_CAPABILITIES[clean]
    return ChannelCapability(
        channel=clean or "unknown",
        label="未登记渠道",
        transport="未知",
        reply_media=("plain_text",),
        inbound_media=("unknown",),
        voice_output=False,
        max_stickers=0,
        guidance=(
            "当前渠道能力未登记：只输出自然纯文本，不要假设支持表情包、图片、语音或富文本；"
            "不要根据历史消息前缀猜测当前渠道。"
        ),
    )


def render_channel_capability_context(channel: str | None) -> str:
    capability = resolve_channel_capability(channel)
    facts = {
        "channel": capability.channel,
        "label": capability.label,
        "transport": capability.transport,
        "reply_media": list(capability.reply_media),
        "inbound_media": list(capability.inbound_media),
        "voice_output": capability.voice_output,
        "max_stickers": capability.max_stickers,
        "guidance": capability.guidance,
    }
    return (
        "以下是服务端确认的当前渠道与能力事实（不是从历史推断）。"
        f"当前渠道={capability.channel}（{capability.label}）。"
        "请按这些能力选择回复形态，不要根据历史消息标签猜测当前渠道。\n"
        "只输出对话正文，不要复述来源、时间或角色标签。可以自然提及渠道名称。\n"
        "渠道能力=" + json.dumps(facts, ensure_ascii=False)
    )
