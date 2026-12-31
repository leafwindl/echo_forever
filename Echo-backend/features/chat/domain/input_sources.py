"""Derive provenance from server-side message structure, never from the text."""

from shared.security.content_provenance import UntrustedSource

from features.chat.domain.entities import CHAT_CHANNEL_APP


def input_sources(
    channel: str,
    message_type: str,
    attachment_types: tuple[str, ...] = (),
) -> tuple[UntrustedSource, ...]:
    sources = []
    if channel != CHAT_CHANNEL_APP:
        sources.append(UntrustedSource("external_message", channel or "unknown"))
    return tuple(sources) + media_sources(message_type, attachment_types)


def media_sources(
    message_type: str, attachment_types: tuple[str, ...] = ()
) -> tuple[UntrustedSource, ...]:
    sources = []
    for kind in (message_type, *attachment_types):
        if kind == "text":
            continue
        if kind in {"voice_asr", "voice", "audio"}:
            sources.append(UntrustedSource("voice_transcript"))
        elif kind in {"video", "video_subtitle", "subtitle"}:
            sources.append(UntrustedSource("video_subtitle"))
        else:
            sources.append(UntrustedSource("attachment", kind or "unknown"))
    return tuple(dict.fromkeys(sources))
