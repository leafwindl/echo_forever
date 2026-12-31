from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from features.desktop.interface.router import router


def test_shared_screenshot(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "desktop_node"))
    from echo_desktop.config import DesktopConfig
    from echo_desktop.screenshot import ask_screenshot

    app = FastAPI()
    app.include_router(router)
    path = tmp_path / "chart.png"
    Image.new("RGB", (32, 32), "blue").save(path)
    config = DesktopConfig("http://testserver", "node", "name", "test-token")
    vision = AsyncMock(return_value="蓝色")
    with (
        TestClient(app) as client,
        patch("features.desktop.interface.router.authenticate_desktop_node") as auth,
        patch("features.desktop.infrastructure.screenshot.describe_desktop_image", vision),
        patch("echo_desktop.screenshot.httpx.post", side_effect=client.post) as post,
    ):
        for node in (None, SimpleNamespace(owner_type="echo")):
            auth.return_value = node
            with pytest.raises(ValueError, match="配对"):
                ask_screenshot(config, path, "颜色？")
        auth.return_value = SimpleNamespace(owner_type="user", user_id="test-screenshot")
        assert client.post("/desktop/shared-screenshot", json={
            "image_base64": "invalid", "question": "颜色？"
        }).status_code == 422
        vision.assert_not_awaited()
        assert ask_screenshot(config, path, "颜色？") == "蓝色"
        auth.assert_called_with("test-token")
        assert vision.await_args.kwargs["mime_type"] == "image/png"
        assert "静态截图" in vision.await_args.kwargs["question"]
        path.write_bytes(b"private text")
        post.reset_mock()
        with pytest.raises(ValueError):
            ask_screenshot(config, path, "颜色？")
        vision.assert_awaited_once()
        post.assert_not_called()
