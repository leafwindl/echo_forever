"""微信等外部渠道入站图片的校验与规范化。

入站图片只接受常见位图的真实字节，不信任客户端声明的扩展名或 MIME。
校验后的图片以规范 data URL 保存为可回查引用，元数据单独记录 MIME、大小和摘要。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Sequence
from dataclasses import dataclass

from features.chat.domain.entities import ChatValidationError

MAX_INBOUND_IMAGE_COUNT = 4
MAX_INBOUND_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_BASE64_LENGTH = ((MAX_INBOUND_IMAGE_BYTES + 2) // 3) * 4

_SUPPORTED_IMAGE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)


class InvalidInboundImageError(ChatValidationError):
    """入站图片编码、类型或大小不合法。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"invalid inbound image: {code}")


@dataclass(frozen=True)
class InboundImage:
    mime_type: str
    size_bytes: int
    sha256: str
    data_url: str

    def attachment_metadata(self) -> dict[str, object]:
        return {
            "url": self.data_url,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


def sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _split_declared_mime(raw: str) -> tuple[str | None, str]:
    stripped = raw.strip()
    if not stripped.lower().startswith("data:"):
        return None, stripped
    header, separator, payload = stripped[5:].partition(",")
    if not separator:
        raise InvalidInboundImageError("invalid_data_url")
    parts = [part.strip().lower() for part in header.split(";")]
    declared_mime = parts[0] if parts else ""
    if "base64" not in parts[1:]:
        raise InvalidInboundImageError("invalid_data_url")
    return declared_mime, payload


def normalize_inbound_image(raw: str) -> InboundImage:
    if not isinstance(raw, str):
        raise InvalidInboundImageError("invalid_image_encoding")
    declared_mime, payload = _split_declared_mime(raw)
    compact = "".join(payload.split())
    if not compact:
        raise InvalidInboundImageError("empty_image")
    if len(compact) > _MAX_BASE64_LENGTH:
        raise InvalidInboundImageError("image_too_large")
    remainder = len(compact) % 4
    if remainder == 1:
        raise InvalidInboundImageError("invalid_image_encoding")
    if remainder:
        compact += "=" * (4 - remainder)
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidInboundImageError("invalid_image_encoding") from exc
    if not decoded:
        raise InvalidInboundImageError("empty_image")
    if len(decoded) > MAX_INBOUND_IMAGE_BYTES:
        raise InvalidInboundImageError("image_too_large")
    sniffed_mime = sniff_image_mime(decoded)
    if sniffed_mime is None or sniffed_mime not in _SUPPORTED_IMAGE_MIMES:
        raise InvalidInboundImageError("unsupported_image_type")
    if declared_mime is not None:
        if declared_mime not in _SUPPORTED_IMAGE_MIMES:
            raise InvalidInboundImageError("unsupported_image_type")
        if declared_mime != sniffed_mime:
            raise InvalidInboundImageError("image_mime_mismatch")
    canonical = base64.b64encode(decoded).decode("ascii")
    return InboundImage(
        mime_type=sniffed_mime,
        size_bytes=len(decoded),
        sha256=hashlib.sha256(decoded).hexdigest(),
        data_url=f"data:{sniffed_mime};base64,{canonical}",
    )


def normalize_inbound_images(images: Sequence[str]) -> tuple[InboundImage, ...]:
    if len(images) > MAX_INBOUND_IMAGE_COUNT:
        raise InvalidInboundImageError("too_many_images")
    return tuple(normalize_inbound_image(image) for image in images)


def image_attachment_metadata(url: str) -> dict[str, object]:
    """为要持久化的图片附件生成元数据。

    只有 data URL 需要重新校验；历史存在的远程图片引用保持原样，
    不把不透明网络地址误当作已验证的本地图片。
    """
    if not isinstance(url, str) or not url.strip():
        return {"url": ""}
    if url.lstrip().lower().startswith("data:"):
        return normalize_inbound_image(url).attachment_metadata()
    return {"url": url}


def render_image_history_note(metadata: dict[str, object]) -> str:
    mime_type = str(metadata.get("mime_type") or metadata.get("mime") or "").strip()
    raw_size = metadata.get("size_bytes", metadata.get("size"))
    try:
        size_bytes = int(raw_size) if raw_size is not None else None
    except (TypeError, ValueError):
        size_bytes = None
    if mime_type and size_bytes is not None and size_bytes >= 0:
        return f"收到一张图片（{mime_type}，{size_bytes} 字节）"
    if mime_type:
        return f"收到一张图片（{mime_type}）"
    return "收到一张图片"
