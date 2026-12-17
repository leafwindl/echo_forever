"""Tests for the A12 authorization broker and AppContainer file worker."""
from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from features.host_isolation.application.broker import AuthorizationBroker
from features.host_isolation.domain.policy import (
    AuthorizationError,
    AuthorizationRequest,
    OperationType,
    Principal,
    canonicalize_target,
    parameters_digest,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class CountingWorker:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def read(self, request: object) -> bytes:
        self.calls.append(request)
        return b"isolated:" + str(getattr(request, "relative_path", "")).encode()


class AuthorizationBrokerUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="echo_broker_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "allowed"
        self.root.mkdir()
        self.secret = self.root / "doc.txt"
        self.secret.write_text("hello", encoding="utf-8")
        self.clock = FakeClock()
        self.worker = CountingWorker()
        self.broker = AuthorizationBroker(
            str(self.root),
            self.worker,
            account_scopes={"u1": (".",)},
            grant_ttl_seconds=10.0,
            clock=self.clock,
        )
        self.principal = Principal(user_id="u1", session_id="s1")

    def test_authorized_read_executes_worker_once(self) -> None:
        data = self.broker.read_file(self.principal, str(self.secret), conversation_id="c1")
        self.assertTrue(data.startswith(b"isolated:"))
        self.assertEqual(len(self.worker.calls), 1)
        events = self.broker.audit_events
        self.assertTrue(any(e.action == "read_file" and e.allowed for e in events))

    def test_unauthenticated_principal_is_rejected_with_zero_calls(self) -> None:
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.read_file(Principal(user_id="u1", session_id="s1", authenticated=False), str(self.secret))
        self.assertEqual(ctx.exception.code, "unauthenticated")
        self.assertEqual(self.worker.calls, [])
        self.assertTrue(any(not e.allowed and e.reason == "unauthenticated" for e in self.broker.audit_events))

    def test_request_user_must_match_principal(self) -> None:
        request = AuthorizationRequest(user_id="u2", conversation_id="c1", operation=OperationType.READ_FILE, target=str(self.secret))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.issue_grant(self.principal, request)
        self.assertEqual(ctx.exception.code, "principal_mismatch")
        self.assertEqual(self.worker.calls, [])

    def test_outside_root_is_rejected(self) -> None:
        outside = self.tmp / "outside.txt"
        outside.write_text("nope", encoding="utf-8")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.read_file(self.principal, str(outside))
        self.assertEqual(ctx.exception.code, "outside_allowed_root")
        self.assertEqual(self.worker.calls, [])

    def test_parent_traversal_is_rejected(self) -> None:
        with self.assertRaises(AuthorizationError) as ctx:
            canonicalize_target(str(self.root), str(self.root / ".." / "outside.txt"))
        self.assertEqual(ctx.exception.code, "path_traversal")

    def test_junction_inside_root_is_rejected(self) -> None:
        if os.name != "nt":
            self.skipTest("junction test is Windows-specific")
        outside_dir = self.tmp / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "secret.txt").write_text("nope", encoding="utf-8")
        junction = self.root / "link"
        result = subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside_dir)], capture_output=True)
        if result.returncode != 0:
            self.skipTest("cannot create junction in this environment")
        self.addCleanup(lambda: os.rmdir(junction))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.read_file(self.principal, str(junction / "secret.txt"))
        self.assertEqual(ctx.exception.code, "reparse_point_rejected")
        self.assertEqual(self.worker.calls, [])

    def test_expired_grant_is_rejected(self) -> None:
        grant = self.broker.issue_grant(
            self.principal,
            AuthorizationRequest("u1", "c1", OperationType.READ_FILE, str(self.secret)),
        )
        self.clock.now += 11.0
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.consume_grant(grant.grant_id)
        self.assertEqual(ctx.exception.code, "expired")

    def test_revoked_grant_is_rejected(self) -> None:
        grant = self.broker.issue_grant(
            self.principal,
            AuthorizationRequest("u1", "c1", OperationType.READ_FILE, str(self.secret)),
        )
        self.broker.revoke(grant.grant_id)
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.consume_grant(grant.grant_id)
        self.assertEqual(ctx.exception.code, "revoked")

    def test_replayed_grant_is_rejected(self) -> None:
        grant = self.broker.issue_grant(
            self.principal,
            AuthorizationRequest("u1", "c1", OperationType.READ_FILE, str(self.secret)),
        )
        self.broker.consume_grant(grant.grant_id)
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.consume_grant(grant.grant_id)
        self.assertEqual(ctx.exception.code, "replayed")

    def test_parameter_digest_mismatch_is_rejected(self) -> None:
        request = AuthorizationRequest(
            "u1", "c1", OperationType.READ_FILE, str(self.secret),
            parameters_digest=parameters_digest("read_file", str(self.tmp / "other.txt")),
        )
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.issue_grant(self.principal, request)
        self.assertEqual(ctx.exception.code, "parameter_mismatch")

    def test_concurrent_grant_consumption_succeeds_exactly_once(self) -> None:
        grant = self.broker.issue_grant(
            self.principal,
            AuthorizationRequest("u1", "c1", OperationType.READ_FILE, str(self.secret)),
        )

        def attempt() -> bool:
            try:
                self.broker.consume_grant(grant.grant_id)
                return True
            except AuthorizationError:
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: attempt(), range(8)))
        self.assertEqual(results.count(True), 1)


@unittest.skipUnless(os.name == "nt", "AppContainer file worker requires Windows")
class AppContainerFileWorkerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker
        except Exception as exc:  # pragma: no cover
            self.skipTest(f"worker infrastructure unavailable: {exc}")
        self.tmp = Path(tempfile.mkdtemp(prefix="echo_iso_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "allowed"
        self.root.mkdir()
        self.worker = AppContainerFileWorker(timeout_seconds=30.0)
        self.addCleanup(self.worker.close)
        self.principal = Principal(user_id="u1", session_id="s1")

    def test_broker_reads_file_through_real_appcontainer(self) -> None:
        content = "隔离读取 hello AppContainer\n".encode("utf-8")
        target = self.root / "doc.txt"
        target.write_bytes(content)
        broker = AuthorizationBroker(
            str(self.root), self.worker, account_scopes={"u1": (".",)}, grant_ttl_seconds=30.0
        )
        data = broker.read_file(self.principal, str(target), conversation_id="c1")
        self.assertEqual(data, content)
        events = broker.audit_events
        self.assertTrue(any(e.action == "read_file" and e.allowed and e.reason == "executed" for e in events))

    def test_outside_root_read_is_rejected_before_worker(self) -> None:
        outside = self.tmp / "outside.txt"
        outside.write_text("nope", encoding="utf-8")
        broker = AuthorizationBroker(
            str(self.root), self.worker, account_scopes={"u1": (".",)}, grant_ttl_seconds=30.0
        )
        with self.assertRaises(AuthorizationError) as ctx:
            broker.read_file(self.principal, str(outside))
        self.assertEqual(ctx.exception.code, "outside_allowed_root")

    def test_forged_envelope_is_rejected_by_worker(self) -> None:
        staging = self.tmp / "staging"
        (staging / "input").mkdir(parents=True)
        (staging / "input" / "target.bin").write_bytes(b"secret")
        payload = {
            "nonce": "forged-nonce",
            "expires_at": time.time() + 60,
            "root": str(staging),
            "relative_path": "input/target.bin",
            "max_bytes": 1024,
        }
        envelope = json.dumps(
            {
                "payload": base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii"),
                "signature": base64.b64encode(b"forged-signature").decode("ascii"),
            }
        )
        result = self.worker.run_raw(envelope, str(staging))
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "invalid_signature")

    def test_direct_worker_script_refuses_non_appcontainer_token(self) -> None:
        script = Path(__file__).resolve().parents[1] / "features" / "host_isolation" / "infrastructure" / "file_worker.ps1"
        result = subprocess.run(
            [
                "powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive",
                "-ExecutionPolicy", "Bypass", "-File", str(script),
            ],
            input="{}", capture_output=True, text=True, timeout=30,
        )
        self.assertIn("not_appcontainer", result.stdout)
        self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
