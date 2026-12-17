from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from features.host_isolation.application.broker import AuthorizationBroker, CommandResult
from features.host_isolation.domain.policy import AuthorizationError, OperationType, Principal


class _NoReadWorker:
    def __init__(self) -> None:
        self.calls = 0

    def read(self, request):  # pragma: no cover - not used in these tests
        self.calls += 1
        return b""


class _FakeCommandWorker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def run(self, program: str, args: tuple[str, ...]) -> CommandResult:
        self.calls.append((program, args))
        return CommandResult(exit_code=0, stdout="ok", stderr="")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ControlledFileCommitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "work").mkdir()
        self.broker = AuthorizationBroker(
            str(self.root),
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
        )
        self.principal = Principal(user_id="u1", session_id="s1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_is_only_create_and_never_overwrites(self) -> None:
        target = str(self.root / "work" / "a.txt")
        self.broker.create_file(self.principal, target, b"first")
        self.assertEqual(Path(target).read_bytes(), b"first")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.create_file(self.principal, target, b"second")
        self.assertEqual(ctx.exception.code, "already_exists")
        self.assertEqual(Path(target).read_bytes(), b"first")
        self.assertTrue(any(not e.allowed for e in self.broker.audit_events))

    def test_create_requires_authenticated_account_and_scope(self) -> None:
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.create_file(Principal("u1", "s", authenticated=False), str(self.root / "work" / "x"), b"x")
        self.assertEqual(ctx.exception.code, "unauthenticated")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.create_file(self.principal, str(self.root / "work" / ".." / "escape.txt"), b"x")
        self.assertIn(ctx.exception.code, ("path_traversal", "outside_account_scope"))
        self.assertFalse((self.root / "escape.txt").exists())

    def test_overwrite_requires_matching_preimage_and_leaves_original_on_mismatch(self) -> None:
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"old")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(self.principal, str(target), b"new", _sha(b"wrong"))
        self.assertEqual(ctx.exception.code, "precondition_failed")
        self.assertEqual(target.read_bytes(), b"old")
        self.broker.overwrite_file(self.principal, str(target), b"new", _sha(b"old"))
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(list((self.root / "work").glob("*.tmp")), [])

    def test_delete_requires_matching_digest(self) -> None:
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"keep")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.delete_file(self.principal, str(target), _sha(b"other"))
        self.assertEqual(ctx.exception.code, "precondition_failed")
        self.assertTrue(target.exists())
        self.broker.delete_file(self.principal, str(target), _sha(b"keep"))
        self.assertFalse(target.exists())

    def test_delete_rejects_hard_link(self) -> None:
        target = self.root / "work" / "origin.txt"
        target.write_bytes(b"data")
        link = self.root / "work" / "link.txt"
        try:
            link.hardlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("hard links are not available on this filesystem")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.delete_file(self.principal, str(link), _sha(b"data"))
        self.assertEqual(ctx.exception.code, "hard_link_rejected")
        self.assertTrue(target.exists())
        self.assertTrue(link.exists())


class IsolatedCommandPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        (Path(self._tmp.name) / "work").mkdir()
        self.worker = _FakeCommandWorker()
        self.broker = AuthorizationBroker(
            self._tmp.name,
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
            command_worker=self.worker,
        )
        self.principal = Principal(user_id="u1", session_id="s1")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shells_encoded_commands_and_downloads_are_rejected_before_worker(self) -> None:
        cases = [
            ("powershell.exe", ("-EncodedCommand", "AAAA")),
            ("pwsh.exe", ("-c", "Invoke-WebRequest https://example.com")),
            ("cmd.exe", ("/c", "whoami")),
            ("curl.exe", ("https://example.com/file",)),
            ("whoami.exe", ("/all",)),
            ("whoami.exe; calc.exe", ()),
        ]
        for program, args in cases:
            with self.subTest(program=program, args=args):
                with self.assertRaises(AuthorizationError):
                    self.broker.run_command(self.principal, program, args)
        self.assertEqual(self.worker.calls, [])
        self.assertTrue(any(not e.allowed for e in self.broker.audit_events))

    def test_allowlisted_program_runs_once_after_single_use_grant(self) -> None:
        result = self.broker.run_command(self.principal, "whoami.exe")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(self.worker.calls, [("whoami.exe", ())])
        executed = [e for e in self.broker.audit_events if e.allowed and e.action == "run_command"]
        self.assertEqual(len(executed), 1)

    def test_command_requires_configured_worker_and_authorized_account(self) -> None:
        broker = AuthorizationBroker(self._tmp.name, _NoReadWorker(), account_scopes={"u2": ("work",)})
        with self.assertRaises(AuthorizationError) as ctx:
            broker.run_command(self.principal, "whoami.exe")
        self.assertEqual(ctx.exception.code, "account_not_authorized")
        no_worker = AuthorizationBroker(
            self._tmp.name, _NoReadWorker(), account_scopes={"u1": ("work",)}
        )
        with self.assertRaises(AuthorizationError) as ctx:
            no_worker.run_command(self.principal, "whoami.exe")
        self.assertEqual(ctx.exception.code, "command_worker_unavailable")
        self.assertEqual(self.worker.calls, [])


@unittest.skipUnless(os.name == "nt", "AppContainer command worker requires Windows")
class AppContainerCommandIntegrationTests(unittest.TestCase):
    def test_broker_runs_allowlisted_program_inside_real_appcontainer(self) -> None:
        from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker

        tmp = tempfile.mkdtemp(prefix="echo_iso_cmd_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        (Path(tmp) / "work").mkdir()
        worker = AppContainerFileWorker(timeout_seconds=30.0)
        self.addCleanup(worker.close)
        broker = AuthorizationBroker(
            tmp, worker, account_scopes={"u1": ("work",)}, command_worker=worker
        )
        result = broker.run_command(Principal("u1", "s1"), "whoami.exe")
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.stdout.strip())
        executed = [e for e in broker.audit_events if e.allowed and e.action == "run_command"]
        self.assertEqual(len(executed), 1)


if __name__ == "__main__":
    unittest.main()
