"""Regression tests for the five P1 review findings."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.chat.infrastructure.context_builder import _history_untrusted_sources
from features.chat.infrastructure.postgres_repositories import _render_timestamped_history
from features.desktop.application.desktop_service import DesktopService
from features.desktop.domain.entities import DesktopActionError
from features.host_isolation.domain.policy import AuthorizationError, canonicalize_target


class A13ReviewFixTests(unittest.TestCase):
    def test_history_rendering_keeps_structured_provenance(self):
        rows = [
            {
                "message_id": "m1",
                "role": "user",
                "content": "hello",
                "created_at": datetime.now(UTC),
                "conversation_channel": "wechat",
                "producer": "inbound",
            }
        ]
        rendered = _render_timestamped_history(rows, "Asia/Shanghai")
        self.assertEqual(rendered[0]["conversation_channel"], "wechat")
        self.assertEqual(rendered[0]["producer"], "inbound")
        self.assertFalse(rendered[0]["has_attachments"])

    def test_missing_provenance_is_untrusted(self):
        sources = _history_untrusted_sources("", "", False)
        self.assertEqual(sources[0].source_type, "history_message")
        self.assertEqual(sources[0].source_ref, "unknown")

    def test_native_app_history_trusted_but_attachment_untrusted(self):
        self.assertEqual(_history_untrusted_sources("app_chat", "inbound", False), [])
        self.assertEqual(_history_untrusted_sources("app_chat", "agent", False), [])
        attached = _history_untrusted_sources("app_chat", "inbound", True)
        self.assertEqual([s.source_type for s in attached], ["history_attachment"])
        self.assertEqual(
            _history_untrusted_sources("wechat", "inbound", False)[0].source_ref,
            "wechat",
        )


class A12ReviewFixTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_dsh_host_entry_is_closed_before_dispatch(self):
        service = DesktopService(object(), object(), object(), 5)
        with self.assertRaises(DesktopActionError) as ctx:
            await service.execute(
                user_id="u1",
                action="dsh_task",
                arguments={"instruction": "run anything"},
            )
        self.assertEqual(ctx.exception.code, "host_execution_requires_broker")

    def test_hard_link_is_rejected_by_canonicalize(self):
        tmp = Path(tempfile.mkdtemp(prefix="echo_hardlink_test_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        root = tmp / "allowed"
        root.mkdir()
        original = root / "original.txt"
        original.write_text("secret", encoding="utf-8")
        alias = root / "alias.txt"
        try:
            os.link(original, alias)
        except OSError:
            self.skipTest("hard links unavailable on this filesystem")
        with self.assertRaises(AuthorizationError) as ctx:
            canonicalize_target(str(root), str(alias))
        self.assertEqual(ctx.exception.code, "hard_link_rejected")

    def test_isolation_http_entry_uses_authenticated_principal(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from features.host_isolation.interface.router import router
        from shared.interface.dependencies import CurrentUser, get_current_user

        seen = {}

        class FakeBroker:
            def read_file(self, principal, path):
                seen["principal"] = principal
                seen["path"] = path
                return b"isolated"

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_current_user] = lambda: CurrentUser("token-user")
        with patch(
            "features.host_isolation.interface.router.settings",
            SimpleNamespace(host_isolation_allowed_root="/allowed"),
        ), patch(
            "features.host_isolation.interface.router.get_host_isolation_broker",
            return_value=FakeBroker(),
        ):
            response = TestClient(app).post(
                "/api/host-isolation/read", json={"path": "/allowed/doc.txt"}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen["principal"].user_id, "token-user")
        self.assertTrue(seen["principal"].authenticated)
        self.assertEqual(seen["path"], "/allowed/doc.txt")

    def test_isolation_http_entry_requires_authentication(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from features.host_isolation.interface.router import router

        app = FastAPI()
        app.include_router(router)
        response = TestClient(app).post(
            "/api/host-isolation/read", json={"path": "/allowed/doc.txt"}
        )
        self.assertIn(response.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
