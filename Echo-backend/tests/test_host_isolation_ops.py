from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from features.host_isolation.application.broker import AuthorizationBroker, CommandResult
from features.host_isolation.domain.policy import AuthorizationError, Principal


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


class _LocalReadWorker:
    def read(self, request) -> bytes:
        return Path(request.relative_path).read_bytes()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class ControlledFileCommitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "work").mkdir()
        self.broker = AuthorizationBroker(
            str(self.root),
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
            write_scopes={"u1": ("work",)},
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

    def test_read_scope_alone_never_grants_write_overwrite_delete_or_command(self) -> None:
        reader = AuthorizationBroker(
            str(self.root),
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
            command_worker=_FakeCommandWorker(),
        )
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"old")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.create_file(self.principal, str(self.root / "work" / "new.txt"), b"new")
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.approve_overwrite(self.principal, str(target), b"new", _sha(b"old"))
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.overwrite_file(
                self.principal, str(target), b"new", _sha(b"old"), approval_id="anything"
            )
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.approve_delete(self.principal, str(target), _sha(b"old"))
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.approve_command(self.principal, "whoami.exe")
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.delete_file(self.principal, str(target), _sha(b"old"), approval_id="anything")
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        with self.assertRaises(AuthorizationError) as ctx:
            reader.run_command(self.principal, "whoami.exe", approval_id="anything")
        self.assertEqual(ctx.exception.code, "write_not_authorized")
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual(reader._command_worker.calls, [])

    def test_write_scope_is_explicit_and_narrower_than_read_scope(self) -> None:
        broker = AuthorizationBroker(
            str(self.root),
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
            write_scopes={"u1": ("work/allowed",)},
        )
        (self.root / "work" / "allowed").mkdir()
        allowed = self.root / "work" / "allowed" / "a.txt"
        denied = self.root / "work" / "b.txt"
        allowed.write_bytes(b"old")
        denied.write_bytes(b"old")
        broker.approve_overwrite(self.principal, str(allowed), b"new", _sha(b"old"))
        with self.assertRaises(AuthorizationError) as ctx:
            broker.approve_overwrite(self.principal, str(denied), b"new", _sha(b"old"))
        self.assertEqual(ctx.exception.code, "outside_write_scope")
        self.assertEqual(denied.read_bytes(), b"old")

    def test_overwrite_requires_matching_preimage_and_leaves_original_on_mismatch(self) -> None:
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"old")
        wrong = self.broker.approve_overwrite(self.principal, str(target), b"new", _sha(b"wrong"))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"new", _sha(b"wrong"), approval_id=wrong.grant_id
            )
        self.assertEqual(ctx.exception.code, "precondition_failed")
        self.assertEqual(target.read_bytes(), b"old")
        grant = self.broker.approve_overwrite(self.principal, str(target), b"new", _sha(b"old"))
        self.broker.overwrite_file(
            self.principal, str(target), b"new", _sha(b"old"), approval_id=grant.grant_id
        )
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(list((self.root / "work").glob("*.tmp")), [])

    def test_overwrite_approval_is_bound_to_target_and_params_and_single_use(self) -> None:
        a = self.root / "work" / "a.txt"
        b = self.root / "work" / "b.txt"
        a.write_bytes(b"old")
        b.write_bytes(b"old")
        grant = self.broker.approve_overwrite(self.principal, str(a), b"new", _sha(b"old"))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(b), b"new", _sha(b"old"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "target_mismatch")
        self.assertEqual(b.read_bytes(), b"old")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(a), b"other", _sha(b"old"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "parameter_mismatch")
        self.assertEqual(a.read_bytes(), b"old")
        self.broker.overwrite_file(
            self.principal, str(a), b"new", _sha(b"old"), approval_id=grant.grant_id
        )
        self.assertEqual(a.read_bytes(), b"new")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(a), b"new", _sha(b"old"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "replayed")
        self.assertEqual(a.read_bytes(), b"new")

    def test_delete_requires_matching_digest(self) -> None:
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"keep")
        wrong = self.broker.approve_delete(self.principal, str(target), _sha(b"other"))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.delete_file(
                self.principal, str(target), _sha(b"other"), approval_id=wrong.grant_id
            )
        self.assertEqual(ctx.exception.code, "precondition_failed")
        self.assertTrue(target.exists())
        grant = self.broker.approve_delete(self.principal, str(target), _sha(b"keep"))
        self.broker.delete_file(
            self.principal, str(target), _sha(b"keep"), approval_id=grant.grant_id
        )
        self.assertFalse(target.exists())
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.delete_file(
                self.principal, str(target), _sha(b"keep"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "replayed")

    def test_delete_rejects_hard_link(self) -> None:
        target = self.root / "work" / "origin.txt"
        target.write_bytes(b"data")
        link = self.root / "work" / "link.txt"
        try:
            link.hardlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("hard links are not available on this filesystem")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.approve_delete(self.principal, str(link), _sha(b"data"))
        self.assertEqual(ctx.exception.code, "hard_link_rejected")
        self.assertTrue(target.exists())
        self.assertTrue(link.exists())

    def test_overwrite_rejects_file_replaced_after_approval(self) -> None:
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"old")
        grant = self.broker.approve_overwrite(self.principal, str(target), b"new", _sha(b"old"))
        replacement = self.root / "work" / "replacement.txt"
        replacement.write_bytes(b"old")
        os.replace(replacement, target)
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"new", _sha(b"old"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "parameter_mismatch")
        self.assertEqual(target.read_bytes(), b"old")
        self.assertFalse((self.root / "work" / "a.txt.bak").exists())

    @unittest.skipUnless(os.name == "nt", "Windows atomic replacement regression")
    def test_overwrite_process_interruption_keeps_old_or_new_and_recovers_staging(self) -> None:
        target = self.root / "work" / "a.txt"
        backend = Path(__file__).resolve().parents[1]
        child = (
            "import hashlib, os, sys\n"
            "from features.host_isolation.application.broker import AuthorizationBroker\n"
            "from features.host_isolation.domain.policy import Principal\n"
            "import features.host_isolation.infrastructure.win32_file as wf\n"
            "mode, target, root = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "class W:\n"
            "    def read(self, request):\n"
            "        return b''\n"
            "broker = AuthorizationBroker(root, W(), account_scopes={'u1': ('work',)}, write_scopes={'u1': ('work',)})\n"
            "principal = Principal(user_id='u1', session_id='s1')\n"
            "old = hashlib.sha256(b'old').hexdigest()\n"
            "grant = broker.approve_overwrite(principal, target, b'new', old)\n"
            "real = wf._replace_file\n"
            "def crash(replacement, destination):\n"
            "    if mode == 'after':\n"
            "        real(replacement, destination)\n"
            "    os._exit(76)\n"
            "wf._replace_file = crash\n"
            "broker.overwrite_file(principal, target, b'new', old, approval_id=grant.grant_id)\n"
        )
        for mode, expected in (("before", b"old"), ("after", b"new")):
            with self.subTest(mode=mode):
                target.write_bytes(b"old")
                env = dict(os.environ)
                env["PYTHONPATH"] = str(backend) + os.pathsep + env.get("PYTHONPATH", "")
                result = subprocess.run(
                    [sys.executable, "-B", "-c", child, mode, str(target), str(self.root)],
                    cwd=str(backend), env=env, capture_output=True, timeout=60,
                )
                self.assertEqual(result.returncode, 76, result.stderr.decode("utf-8", "replace"))
                self.assertEqual(target.read_bytes(), expected)
                work = self.root / "work"
                self.assertEqual(list(work.glob("*.bak")), [])
                self.assertEqual(list(work.glob("*.echo-*.bak")), [])
                if mode == "before":
                    # Interruption before the atomic swap leaves the complete
                    # old file at the target and only a recoverable staging file.
                    self.assertEqual(len(list(work.glob(".echo-*.tmp"))), 1)
                else:
                    self.assertEqual(list(work.glob(".echo-*.tmp")), [])
                # Restarting the broker removes orphan staging without touching
                # the complete file visible at the original path.
                AuthorizationBroker(
                    str(self.root), _NoReadWorker(),
                    account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
                )
                self.assertEqual(target.read_bytes(), expected)
                self.assertEqual(list(work.glob(".echo-*.tmp")), [])
                self.assertEqual(list(work.glob("*.bak")), [])

    def test_startup_recovery_restores_legacy_backup_when_target_is_missing(self) -> None:
        target = self.root / "work" / "a.txt"
        backup = self.root / "work" / f"a.txt.echo-{'a' * 16}.bak"
        backup.write_bytes(b"old")
        self.assertFalse(target.exists())
        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), b"old")
        self.assertFalse(backup.exists())

    def test_delete_rejects_file_replaced_after_approval(self) -> None:
        target = self.root / "work" / "a.txt"
        target.write_bytes(b"keep")
        grant = self.broker.approve_delete(self.principal, str(target), _sha(b"keep"))
        replacement = self.root / "work" / "replacement.txt"
        replacement.write_bytes(b"keep")
        os.replace(replacement, target)
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.delete_file(
                self.principal, str(target), _sha(b"keep"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "parameter_mismatch")
        self.assertEqual(target.read_bytes(), b"keep")


class IsolatedCommandPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        (Path(self._tmp.name) / "work").mkdir()
        self.worker = _FakeCommandWorker()
        self.broker = AuthorizationBroker(
            self._tmp.name,
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
            write_scopes={"u1": ("work",)},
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
                    self.broker.approve_command(self.principal, program, args)
        self.assertEqual(self.worker.calls, [])
        self.assertTrue(any(not e.allowed for e in self.broker.audit_events))

    def test_allowlisted_program_runs_once_after_single_use_approval(self) -> None:
        grant = self.broker.approve_command(self.principal, "whoami.exe")
        result = self.broker.run_command(self.principal, "whoami.exe", approval_id=grant.grant_id)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(self.worker.calls, [("whoami.exe", ())])
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.run_command(self.principal, "whoami.exe", approval_id=grant.grant_id)
        self.assertEqual(ctx.exception.code, "replayed")
        self.assertEqual(self.worker.calls, [("whoami.exe", ())])
        executed = [e for e in self.broker.audit_events if e.allowed and e.action == "run_command"]
        self.assertEqual(len(executed), 1)

    def test_command_approval_is_bound_to_program_and_user(self) -> None:
        grant = self.broker.approve_command(self.principal, "hostname.exe")
        other = Principal("u2", "s2")
        self.broker._account_scopes["u2"] = ("work",)
        self.broker._write_scopes["u2"] = ("work",)
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.run_command(other, "hostname.exe", approval_id=grant.grant_id)
        self.assertEqual(ctx.exception.code, "principal_mismatch")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.run_command(self.principal, "whoami.exe", approval_id=grant.grant_id)
        self.assertEqual(ctx.exception.code, "target_mismatch")
        self.assertEqual(self.worker.calls, [])
        self.broker.run_command(self.principal, "hostname.exe", approval_id=grant.grant_id)
        self.assertEqual(self.worker.calls, [("hostname.exe", ())])

    def test_command_requires_configured_worker_and_authorized_account(self) -> None:
        broker = AuthorizationBroker(
            self._tmp.name,
            _NoReadWorker(),
            account_scopes={"u2": ("work",)},
            write_scopes={"u2": ("work",)},
        )
        with self.assertRaises(AuthorizationError) as ctx:
            broker.approve_command(self.principal, "whoami.exe")
        self.assertEqual(ctx.exception.code, "account_not_authorized")
        no_worker = AuthorizationBroker(
            self._tmp.name,
            _NoReadWorker(),
            account_scopes={"u1": ("work",)},
            write_scopes={"u1": ("work",)},
        )
        grant = no_worker.approve_command(self.principal, "whoami.exe")
        with self.assertRaises(AuthorizationError) as ctx:
            no_worker.run_command(self.principal, "whoami.exe", approval_id=grant.grant_id)
        self.assertEqual(ctx.exception.code, "command_worker_unavailable")
        self.assertEqual(self.worker.calls, [])


class _HttpBrokerFixture(unittest.TestCase):
    def setUp(self) -> None:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from features.host_isolation.interface.router import router
        from shared.interface.dependencies import CurrentUser, get_current_user

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "work").mkdir()
        self.worker = _FakeCommandWorker()
        self.broker = AuthorizationBroker(
            str(self.root),
            _LocalReadWorker(),
            account_scopes={"reader": ("work",), "writer": ("work",)},
            write_scopes={"writer": ("work",)},
            command_worker=self.worker,
        )
        self.current = {"id": "writer"}
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.dependency_overrides[get_current_user] = lambda: CurrentUser(self.current["id"])
        self.settings = SimpleNamespace(
            host_isolation_allowed_root=str(self.root),
            host_isolation_account_scopes_json='{"reader": ["work"], "writer": ["work"]}',
            host_isolation_write_scopes_json='{"writer": ["work"]}',
        )
        self._patches = [
            patch("features.host_isolation.interface.router.settings", self.settings),
            patch(
                "features.host_isolation.interface.router.get_host_isolation_broker",
                return_value=self.broker,
            ),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self._patches])
        self.addCleanup(self._tmp.cleanup)
        self.client = TestClient(self.app)

    def _file(self, name: str = "a.txt") -> Path:
        path = self.root / "work" / name
        if not path.exists():
            path.write_bytes(b"old")
        return path


class HostIsolationHttpTests(_HttpBrokerFixture):
    def test_read_only_scope_keeps_read_but_cannot_mutate_or_run_commands(self) -> None:
        target = self._file()
        self.current["id"] = "reader"
        read = self.client.post("/api/host-isolation/read", json={"path": str(target)})
        self.assertEqual(read.status_code, 200)
        self.assertEqual(base64.b64decode(read.json()["content_base64"]), b"old")
        create = self.client.post(
            "/api/host-isolation/files",
            json={"path": str(self.root / "work" / "new.txt"), "content_base64": _b64(b"new")},
        )
        self.assertEqual(create.status_code, 403)
        self.assertEqual(create.json()["detail"]["code"], "write_not_authorized")
        approval = self.client.post(
            "/api/host-isolation/files/overwrite-approvals",
            json={
                "path": str(target),
                "content_base64": _b64(b"new"),
                "expected_sha256": _sha(b"old"),
            },
        )
        self.assertEqual(approval.status_code, 403)
        self.assertEqual(approval.json()["detail"]["code"], "write_not_authorized")
        overwrite = self.client.put(
            "/api/host-isolation/files",
            json={
                "path": str(target),
                "content_base64": _b64(b"new"),
                "expected_sha256": _sha(b"old"),
                "approval_id": "not-issued",
            },
        )
        self.assertEqual(overwrite.status_code, 403)
        self.assertEqual(overwrite.json()["detail"]["code"], "write_not_authorized")
        delete = self.client.post(
            "/api/host-isolation/files/delete",
            json={
                "path": str(target),
                "expected_sha256": _sha(b"old"),
                "approval_id": "not-issued",
            },
        )
        self.assertEqual(delete.status_code, 403)
        self.assertEqual(delete.json()["detail"]["code"], "write_not_authorized")
        command = self.client.post(
            "/api/host-isolation/commands",
            json={"program": "hostname.exe", "args": [], "approval_id": "not-issued"},
        )
        self.assertEqual(command.status_code, 403)
        self.assertEqual(command.json()["detail"]["code"], "write_not_authorized")
        self.assertEqual(target.read_bytes(), b"old")
        self.assertFalse((self.root / "work" / "new.txt").exists())
        self.assertEqual(self.worker.calls, [])

    def test_overwrite_approval_executes_once_and_binds_target_and_content(self) -> None:
        a = self._file("a.txt")
        b = self._file("b.txt")
        response = self.client.post(
            "/api/host-isolation/files/overwrite-approvals",
            json={
                "path": str(a),
                "content_base64": _b64(b"new"),
                "expected_sha256": _sha(b"old"),
            },
        )
        self.assertEqual(response.status_code, 200)
        approval_id = response.json()["approval_id"]
        mismatch = self.client.put(
            "/api/host-isolation/files",
            json={
                "path": str(b),
                "content_base64": _b64(b"new"),
                "expected_sha256": _sha(b"old"),
                "approval_id": approval_id,
            },
        )
        self.assertEqual(mismatch.status_code, 403)
        self.assertEqual(mismatch.json()["detail"]["code"], "target_mismatch")
        self.assertEqual(b.read_bytes(), b"old")
        payload = {
            "path": str(a),
            "content_base64": _b64(b"new"),
            "expected_sha256": _sha(b"old"),
            "approval_id": approval_id,
        }
        executed = self.client.put("/api/host-isolation/files", json=payload)
        self.assertEqual(executed.status_code, 200)
        self.assertEqual(a.read_bytes(), b"new")
        replay = self.client.put("/api/host-isolation/files", json=payload)
        self.assertEqual(replay.status_code, 403)
        self.assertEqual(replay.json()["detail"]["code"], "replayed")
        self.assertEqual(a.read_bytes(), b"new")

    def test_delete_approval_executes_once_and_replay_is_denied(self) -> None:
        target = self._file()
        issued = self.client.post(
            "/api/host-isolation/files/delete-approvals",
            json={"path": str(target), "expected_sha256": _sha(b"old")},
        )
        self.assertEqual(issued.status_code, 200)
        approval_id = issued.json()["approval_id"]
        payload = {
            "path": str(target),
            "expected_sha256": _sha(b"old"),
            "approval_id": approval_id,
        }
        executed = self.client.post("/api/host-isolation/files/delete", json=payload)
        self.assertEqual(executed.status_code, 200)
        self.assertFalse(target.exists())
        replay = self.client.post("/api/host-isolation/files/delete", json=payload)
        self.assertEqual(replay.status_code, 403)
        self.assertEqual(replay.json()["detail"]["code"], "replayed")

    def test_command_approval_is_single_use_and_bound_to_same_request(self) -> None:
        no_approval = self.client.post(
            "/api/host-isolation/commands", json={"program": "hostname.exe", "args": []}
        )
        self.assertEqual(no_approval.status_code, 422)
        issued = self.client.post(
            "/api/host-isolation/commands/approvals",
            json={"program": "hostname.exe", "args": []},
        )
        self.assertEqual(issued.status_code, 200)
        approval_id = issued.json()["approval_id"]
        changed = self.client.post(
            "/api/host-isolation/commands",
            json={"program": "whoami.exe", "args": [], "approval_id": approval_id},
        )
        self.assertEqual(changed.status_code, 403)
        self.assertEqual(changed.json()["detail"]["code"], "target_mismatch")
        payload = {"program": "hostname.exe", "args": [], "approval_id": approval_id}
        first = self.client.post("/api/host-isolation/commands", json=payload)
        self.assertEqual(first.status_code, 200)
        second = self.client.post("/api/host-isolation/commands", json=payload)
        self.assertEqual(second.status_code, 403)
        self.assertEqual(second.json()["detail"]["code"], "replayed")
        self.assertEqual(self.worker.calls, [("hostname.exe", ())])

    def test_disallowed_command_never_issues_approval_or_dispatches(self) -> None:
        issued = self.client.post(
            "/api/host-isolation/commands/approvals",
            json={"program": "powershell.exe", "args": ["-EncodedCommand", "AAAA"]},
        )
        self.assertEqual(issued.status_code, 403)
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
            tmp,
            worker,
            account_scopes={"u1": ("work",)},
            write_scopes={"u1": ("work",)},
            command_worker=worker,
        )
        principal = Principal("u1", "s1")
        grant = broker.approve_command(principal, "whoami.exe")
        result = broker.run_command(principal, "whoami.exe", approval_id=grant.grant_id)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.stdout.strip())
        executed = [e for e in broker.audit_events if e.allowed and e.action == "run_command"]
        self.assertEqual(len(executed), 1)


if __name__ == "__main__":
    unittest.main()
