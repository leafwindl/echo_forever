import base64
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image

from echo_desktop.config import DesktopConfig


def ask_screenshot(config: DesktopConfig, path: Path, question: str) -> str:
    """Send one explicitly selected file; never capture the active display."""
    if len(question) > 220:
        raise ValueError("问题请控制在 220 字以内。")
    limit = 5 * 1024 * 1024
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("截图不能超过 5 MB。")
    try:
        with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
            image.verify()
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("请选择有效的 PNG、JPEG 或 WebP 截图。") from exc
    response = httpx.post(
        config.server_url.rstrip("/") + "/desktop/shared-screenshot",
        headers={"Authorization": f"Bearer {config.token}"},
        json={"image_base64": base64.b64encode(data).decode("ascii"), "question": question},
        timeout=90,
        follow_redirects=False,
    )
    if response.status_code == 403:
        raise ValueError("请重新配对个人电脑。")
    if response.status_code == 422:
        raise ValueError("请选择有效的 PNG、JPEG 或 WebP 截图。")
    response.raise_for_status()
    return response.json()["reply"]
