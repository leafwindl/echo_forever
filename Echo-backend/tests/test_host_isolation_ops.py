from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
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

    def run(self, program: str, args: tuple[str, ...], *, grant) -> CommandResult:
        assert grant.consumed_at is not None and grant.canonical_target == program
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

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_overwrite_process_interruption_preserves_ambiguous_target(self) -> None:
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
            "if mode == 'before_write':\n"
            "    def crash(self, data):\n"
            "        os._exit(76)\n"
            "    wf.PinnedFile._write_contents = crash\n"
            "elif mode == 'mid_write':\n"
            "    def crash(self, data):\n"
            "        os.lseek(self._osfd, 0, os.SEEK_SET)\n"
            "        os.write(self._osfd, data[:1])\n"
            "        os._exit(76)\n"
            "    wf.PinnedFile._write_contents = crash\n"
            "else:\n"
            "    def crash(tx_dir):\n"
            "        os._exit(77)\n"
            "    wf._cleanup_tx = crash\n"
            "broker.overwrite_file(principal, target, b'new', old, approval_id=grant.grant_id)\n"
        )
        cases = (
            ("before_write", b"old", 76, True),
            ("after_write_before_cleanup", b"new", 77, True),
            ("mid_write", b"nld", 76, False),
        )
        for mode, visible_before_restart, returncode, settles_without_rewrite in cases:
            with self.subTest(mode=mode):
                target.write_bytes(b"old")
                env = dict(os.environ)
                env["PYTHONPATH"] = str(backend) + os.pathsep + env.get("PYTHONPATH", "")
                result = subprocess.run(
                    [sys.executable, "-B", "-c", child, mode, str(target), str(self.root)],
                    cwd=str(backend), env=env, capture_output=True, timeout=60,
                )
                self.assertEqual(result.returncode, returncode, result.stderr.decode("utf-8", "replace"))
                self.assertEqual(target.read_bytes(), visible_before_restart)
                tx_root = self.root / ".echo-host-isolation-tx"
                tx_dirs = [entry for entry in tx_root.iterdir() if entry.is_dir()]
                self.assertEqual(len(tx_dirs), 1)
                tx_dir = tx_dirs[0]
                self.assertEqual((tx_dir / "backup.bin").read_bytes(), b"old")
                self.assertEqual((tx_dir / "staging.bin").read_bytes(), b"new")
                manifest = json.loads((tx_dir / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(manifest["magic"], "echo-host-isolation-tx/v1")
                self.assertEqual(manifest["old_sha256"], _sha(b"old"))
                self.assertEqual(manifest["new_sha256"], _sha(b"new"))
                self.assertEqual(manifest["target"], str(target.resolve()))
                # Restarting the broker never rewrites the target. It only drops
                # the bundle when the target already equals old or new bytes.
                AuthorizationBroker(
                    str(self.root), _NoReadWorker(),
                    account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
                )
                self.assertEqual(target.read_bytes(), visible_before_restart)
                if settles_without_rewrite:
                    self.assertEqual(list(tx_root.iterdir()), [])
                else:
                    self.assertEqual(len(tx_dirs), 1)
                    self.assertEqual((tx_dirs[0] / "backup.bin").read_bytes(), b"old")
                    self.assertEqual((tx_dirs[0] / "staging.bin").read_bytes(), b"new")
                    # Ambiguous partial bytes may be a later user save; the
                    # unresolved bundle keeps further Broker commits blocked.
                    later_grant = self.broker.approve_overwrite(
                        self.principal, str(target), b"newer", _sha(visible_before_restart)
                    )
                    with self.assertRaises(AuthorizationError) as ctx:
                        self.broker.overwrite_file(
                            self.principal, str(target), b"newer", _sha(visible_before_restart),
                            approval_id=later_grant.grant_id,
                        )
                    self.assertEqual(ctx.exception.code, "pending_transaction")
                self.assertEqual(sorted(p.name for p in (self.root / "work").iterdir()), ["a.txt"])
                # Keep the shared root clean for the next subtest.
                for entry in tx_root.iterdir():
                    for child in entry.iterdir():
                        child.unlink()
                    entry.rmdir()
                tx_root.rmdir()

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_overwrite_api_failure_restores_or_keeps_recoverable_bundle(self) -> None:
        import features.host_isolation.infrastructure.win32_file as wf

        target = self.root / "work" / "a.txt"
        tx_root = self.root / ".echo-host-isolation-tx"
        original = wf.PinnedFile._write_contents

        target.write_bytes(b"old")
        calls = {"count": 0}

        def transient_failure(self, data):
            calls["count"] += 1
            if calls["count"] == 1:
                os.lseek(self._osfd, 0, os.SEEK_SET)
                os.write(self._osfd, data[:1])
                raise OSError("injected write failure")
            return original(self, data)

        grant = self.broker.approve_overwrite(self.principal, str(target), b"new", _sha(b"old"))
        with patch.object(wf.PinnedFile, "_write_contents", transient_failure):
            with self.assertRaises(AuthorizationError) as ctx:
                self.broker.overwrite_file(
                    self.principal, str(target), b"new", _sha(b"old"), approval_id=grant.grant_id
                )
        self.assertEqual(ctx.exception.code, "commit_failure")
        self.assertEqual(calls["count"], 2)
        self.assertEqual(target.read_bytes(), b"old")
        self.assertFalse(tx_root.exists() and any(tx_root.iterdir()))

        target.write_bytes(b"original-old")
        replacement = b"replacement-new"
        calls["count"] = 0

        def persistent_failure(self, data):
            calls["count"] += 1
            os.lseek(self._osfd, 0, os.SEEK_SET)
            os.write(self._osfd, data[: len(data) // 2])
            raise OSError("injected persistent Api failure")

        grant = self.broker.approve_overwrite(
            self.principal, str(target), replacement, _sha(b"original-old")
        )
        with patch.object(wf.PinnedFile, "_write_contents", persistent_failure):
            with self.assertRaises(AuthorizationError) as ctx:
                self.broker.overwrite_file(
                    self.principal, str(target), replacement, _sha(b"original-old"),
                    approval_id=grant.grant_id,
                )
        self.assertEqual(ctx.exception.code, "commit_failure")
        self.assertEqual(calls["count"], 2)
        self.assertNotEqual(target.read_bytes(), b"original-old")
        self.assertNotEqual(target.read_bytes(), replacement)
        interrupted = target.read_bytes()
        tx_dirs = [entry for entry in tx_root.iterdir() if entry.is_dir()]
        self.assertEqual(len(tx_dirs), 1)
        self.assertEqual((tx_dirs[0] / "backup.bin").read_bytes(), b"original-old")
        self.assertEqual((tx_dirs[0] / "staging.bin").read_bytes(), replacement)
        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), interrupted)
        self.assertEqual(len([entry for entry in tx_root.iterdir() if entry.is_dir()]), 1)
        blocked = self.broker.approve_overwrite(
            self.principal, str(target), b"after-restart", _sha(interrupted)
        )
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"after-restart", _sha(interrupted),
                approval_id=blocked.grant_id,
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        self.assertEqual(target.read_bytes(), interrupted)

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_startup_recovery_never_touches_user_backup_or_staging_like_files(self) -> None:
        work = self.root / "work"
        target = work / "report.txt"
        target.write_bytes(b"current")
        user_backup = work / f"report.txt.echo-{'a' * 16}.bak"
        user_backup.write_bytes(b"precious-old-backup")
        user_stage = work / ".echo-1234567890abcdef.tmp"
        user_stage.write_bytes(b"user-stage")
        orphan = work / "draft.txt"
        orphan_backup = work / f"draft.txt.echo-{'b' * 16}.bak"
        orphan_backup.write_bytes(b"only-copy")
        partial = work / "broken.txt"
        partial.write_bytes(b"partial")
        partial_backup = work / f"broken.txt.echo-{'c' * 16}.bak"
        partial_backup.write_bytes(b"complete-old")

        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), b"current")
        self.assertEqual(user_backup.read_bytes(), b"precious-old-backup")
        self.assertEqual(user_stage.read_bytes(), b"user-stage")
        self.assertFalse(orphan.exists())
        self.assertEqual(orphan_backup.read_bytes(), b"only-copy")
        self.assertEqual(partial.read_bytes(), b"partial")
        self.assertEqual(partial_backup.read_bytes(), b"complete-old")
        self.assertFalse((self.root / ".echo-host-isolation-tx").exists())

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_startup_recovery_requires_matching_hash_and_owned_target(self) -> None:
        import features.host_isolation.infrastructure.win32_file as wf

        work = self.root / "work"
        target = work / "broken.txt"
        old, new = b"original", b"replacement"
        # A genuine interrupted forward write: new[:4] + old[4:].
        interrupted = new[:4] + old[4:]
        target.write_bytes(interrupted)
        tx_root = self.root / ".echo-host-isolation-tx"
        tx_root.mkdir()
        tx_dir = tx_root / ("a" * 32)
        tx_dir.mkdir()
        (tx_dir / "backup.bin").write_bytes(b"tampered")
        (tx_dir / "staging.bin").write_bytes(new)
        manifest = {
            "magic": "echo-host-isolation-tx/v1",
            "version": 1,
            "txn_id": "a" * 32,
            "target": str(target.resolve()),
            "old_identity": wf.approval_identity(str(target), str(self.root), str(target.resolve())),
            "old_sha256": _sha(old),
            "new_sha256": _sha(new),
        }
        (tx_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), interrupted)
        self.assertTrue(tx_dir.is_dir())
        self.assertEqual((tx_dir / "backup.bin").read_bytes(), b"tampered")

        (tx_dir / "backup.bin").write_bytes(old)
        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), interrupted)
        self.assertTrue(tx_dir.is_dir())

        outside = self.root / "outside"
        outside.mkdir()
        outside_target = outside / "secret.txt"
        outside_target.write_bytes(b"outside-old")
        outside_tx = tx_root / ("b" * 32)
        outside_tx.mkdir()
        (outside_tx / "backup.bin").write_bytes(b"outside-old")
        (outside_tx / "staging.bin").write_bytes(b"outside-new")
        outside_manifest = {
            "magic": "echo-host-isolation-tx/v1",
            "version": 1,
            "txn_id": "b" * 32,
            "target": str(outside_target.resolve()),
            "old_identity": wf.approval_identity(
                str(outside_target), str(outside), str(outside_target.resolve())
            ),
            "old_sha256": _sha(b"outside-old"),
            "new_sha256": _sha(b"outside-new"),
        }
        (outside_tx / "manifest.json").write_text(json.dumps(outside_manifest), encoding="utf-8")
        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(outside_target.read_bytes(), b"outside-old")
        self.assertTrue(outside_tx.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_startup_recovery_preserves_unattributable_later_content_and_blocks_commits(self) -> None:
        import features.host_isolation.infrastructure.win32_file as wf

        work = self.root / "work"
        target = work / "a.txt"
        tx_root = self.root / ".echo-host-isolation-tx"
        old, new = b"original-old", b"replacement-new"
        # Longer than both artifacts and sharing the old prefix + new suffix:
        # a later successful update must not be mistaken for a rollback mix.
        later = old + new
        target.write_bytes(old)
        old_identity = wf.approval_identity(str(target), str(self.root), str(target.resolve()))
        tx_dir = tx_root / ("c" * 32)
        tx_dir.mkdir(parents=True)
        (tx_dir / "backup.bin").write_bytes(old)
        (tx_dir / "staging.bin").write_bytes(new)
        manifest = {
            "magic": "echo-host-isolation-tx/v1",
            "version": 1,
            "txn_id": "c" * 32,
            "target": str(target.resolve()),
            "old_identity": old_identity,
            "old_sha256": _sha(old),
            "new_sha256": _sha(new),
        }
        (tx_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        # Simulate a later successful update that existed before this transaction
        # guard was deployed; startup recovery must not roll it back.
        target.write_bytes(later)
        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), later)
        self.assertTrue(tx_dir.is_dir())
        grant = self.broker.approve_overwrite(self.principal, str(target), b"newer", _sha(later))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"newer", _sha(later), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        self.assertEqual(target.read_bytes(), later)
        delete_grant = self.broker.approve_delete(self.principal, str(target), _sha(later))
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.delete_file(
                self.principal, str(target), _sha(later), approval_id=delete_grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        self.assertTrue(target.exists())
        self.assertTrue(tx_dir.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_startup_recovery_preserves_later_color_only_edit(self) -> None:
        import features.host_isolation.infrastructure.win32_file as wf

        work = self.root / "work"
        target = work / "status.txt"
        old = "蓝色\n待处理".encode("utf-8")
        new = "金色\n已发货".encode("utf-8")
        later = "金色\n待处理".encode("utf-8")
        target.write_bytes(old)
        tx_root = self.root / ".echo-host-isolation-tx"

        def fail_before_write(self, data):
            raise OSError("injected failure before any target bytes changed")

        grant = self.broker.approve_overwrite(self.principal, str(target), new, _sha(old))
        with patch.object(wf.PinnedFile, "_write_contents", fail_before_write):
            with self.assertRaises(AuthorizationError) as ctx:
                self.broker.overwrite_file(
                    self.principal, str(target), new, _sha(old), approval_id=grant.grant_id
                )
        self.assertEqual(ctx.exception.code, "commit_failure")
        self.assertEqual(target.read_bytes(), old)
        tx_dirs = [entry for entry in tx_root.iterdir() if entry.is_dir()]
        self.assertEqual(len(tx_dirs), 1)
        tx_dir = tx_dirs[0]

        # Equivalent to an ordinary editor saving only the colour field: the
        # result has the shape of a forward-write prefix plus old suffix.
        with open(target, "r+b") as handle:
            handle.write(later)
            handle.truncate(len(later))
        self.assertEqual(target.read_bytes(), later)

        with self.assertLogs(
            "features.host_isolation.infrastructure.win32_file", level="WARNING"
        ) as logs:
            restarted = AuthorizationBroker(
                str(self.root), _NoReadWorker(),
                account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
            )
        self.assertTrue(any("transaction_recovery_conflict" in line for line in logs.output))
        self.assertEqual(target.read_bytes(), later)
        self.assertTrue(tx_dir.is_dir())
        self.assertEqual((tx_dir / "backup.bin").read_bytes(), old)
        self.assertEqual((tx_dir / "staging.bin").read_bytes(), new)

        later_grant = restarted.approve_overwrite(self.principal, str(target), b"next", _sha(later))
        with self.assertRaises(AuthorizationError) as ctx:
            restarted.overwrite_file(
                self.principal, str(target), b"next", _sha(later), approval_id=later_grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        delete_grant = restarted.approve_delete(self.principal, str(target), _sha(later))
        with self.assertRaises(AuthorizationError) as ctx:
            restarted.delete_file(
                self.principal, str(target), _sha(later), approval_id=delete_grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        self.assertEqual(target.read_bytes(), later)
        self.assertTrue(tx_dir.is_dir())

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_failed_first_overwrite_preserves_bundle_and_blocks_later_commits(self) -> None:
        import features.host_isolation.infrastructure.win32_file as wf

        work = self.root / "work"
        target = work / "a.txt"
        tx_root = self.root / ".echo-host-isolation-tx"
        old, new = b"original", b"replacement"
        target.write_bytes(old)

        def persistent_failure(self, data):
            os.lseek(self._osfd, 0, os.SEEK_SET)
            os.write(self._osfd, data[: len(data) // 2])
            raise OSError("injected persistent write failure")

        first = self.broker.approve_overwrite(self.principal, str(target), new, _sha(old))
        with patch.object(wf.PinnedFile, "_write_contents", persistent_failure):
            with self.assertRaises(AuthorizationError) as ctx:
                self.broker.overwrite_file(
                    self.principal, str(target), new, _sha(old), approval_id=first.grant_id
                )
        self.assertEqual(ctx.exception.code, "commit_failure")
        interrupted = target.read_bytes()
        self.assertNotIn(interrupted, (old, new))
        tx_dirs = [entry for entry in tx_root.iterdir() if entry.is_dir()]
        self.assertEqual(len(tx_dirs), 1)

        second = self.broker.approve_overwrite(
            self.principal, str(target), b"later-success", _sha(interrupted)
        )
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"later-success", _sha(interrupted),
                approval_id=second.grant_id,
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        self.assertEqual(target.read_bytes(), interrupted)
        self.assertEqual(len([entry for entry in tx_root.iterdir() if entry.is_dir()]), 1)

        AuthorizationBroker(
            str(self.root), _NoReadWorker(),
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )
        self.assertEqual(target.read_bytes(), interrupted)
        self.assertEqual(len([entry for entry in tx_root.iterdir() if entry.is_dir()]), 1)
        after_restart = self.broker.approve_overwrite(
            self.principal, str(target), b"after-restart", _sha(interrupted)
        )
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"after-restart", _sha(interrupted),
                approval_id=after_restart.grant_id,
            )
        self.assertEqual(ctx.exception.code, "pending_transaction")
        self.assertEqual(target.read_bytes(), interrupted)

    @unittest.skipUnless(os.name == "nt", "Windows file transaction regression")
    def test_transaction_material_is_reserved_from_regular_file_apis(self) -> None:
        work = self.root / "work"
        tx_root = self.root / ".echo-host-isolation-tx"
        tx_dir = tx_root / ("d" * 32)
        tx_dir.mkdir(parents=True)
        backup = tx_dir / "backup.bin"
        backup.write_bytes(b"recovery-secret")
        worker = _NoReadWorker()
        broker = AuthorizationBroker(
            str(self.root), worker,
            account_scopes={"u1": ("work",)}, write_scopes={"u1": ("work",)},
        )

        with self.assertRaises(AuthorizationError) as ctx:
            broker.read_file(self.principal, str(backup))
        self.assertEqual(ctx.exception.code, "reserved_transaction_path")
        self.assertEqual(worker.calls, 0)
        with self.assertRaises(AuthorizationError) as ctx:
            broker.approve_delete(self.principal, str(backup), _sha(b"recovery-secret"))
        self.assertEqual(ctx.exception.code, "reserved_transaction_path")
        with self.assertRaises(AuthorizationError) as ctx:
            broker.approve_overwrite(self.principal, str(backup), b"x", _sha(b"recovery-secret"))
        self.assertEqual(ctx.exception.code, "reserved_transaction_path")
        with self.assertRaises(AuthorizationError) as ctx:
            broker.create_file(self.principal, str(tx_dir / "new.bin"), b"x")
        self.assertEqual(ctx.exception.code, "reserved_transaction_path")
        self.assertEqual(backup.read_bytes(), b"recovery-secret")
        self.assertFalse((tx_dir / "new.bin").exists())
        self.assertTrue(any(
            event.action == "grant" and not event.allowed
            and event.reason == "reserved_transaction_path"
            for event in broker.audit_events
        ))

    def test_overwrite_rejects_parent_directory_replaced_after_approval(self) -> None:
        work = self.root / "work"
        parent = work / "sub"
        parent.mkdir()
        target = parent / "a.txt"
        target.write_bytes(b"old")
        grant = self.broker.approve_overwrite(self.principal, str(target), b"new", _sha(b"old"))
        original = work / "sub-original"
        parent.rename(original)
        parent.mkdir()
        target.write_bytes(b"old")
        with self.assertRaises(AuthorizationError) as ctx:
            self.broker.overwrite_file(
                self.principal, str(target), b"new", _sha(b"old"), approval_id=grant.grant_id
            )
        self.assertEqual(ctx.exception.code, "parameter_mismatch")
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual((original / "a.txt").read_bytes(), b"old")
        tx_root = self.root / ".echo-host-isolation-tx"
        self.assertFalse(tx_root.exists() and any(tx_root.iterdir()))

    @unittest.skipUnless(os.name == "nt", "Windows file locking regression")
    def test_overwrite_pins_target_and_parent_directories_during_commit(self) -> None:
        import features.host_isolation.infrastructure.win32_file as wf

        work = self.root / "work"
        sub = work / "sub"
        sub.mkdir()
        target = sub / "a.txt"
        target.write_bytes(b"old")
        other = work / "other.txt"
        other.write_bytes(b"untouched")
        grant = self.broker.approve_overwrite(self.principal, str(target), b"new", _sha(b"old"))
        real_verify = wf.PinnedFile._verify_locks
        paused = threading.Event()
        release = threading.Event()
        verify_calls = {"count": 0}

        def pause_before_write(self):
            verify_calls["count"] += 1
            real_verify(self)
            if verify_calls["count"] == 2:
                paused.set()
                if not release.wait(10):
                    raise RuntimeError("test pause timed out")

        outcome = {}

        def commit():
            try:
                self.broker.overwrite_file(
                    self.principal, str(target), b"new", _sha(b"old"), approval_id=grant.grant_id
                )
            except BaseException as exc:
                outcome["error"] = exc

        replacement = work / "replacement.txt"
        replacement.write_bytes(b"attacker")
        with patch.object(wf.PinnedFile, "_verify_locks", pause_before_write):
            thread = threading.Thread(target=commit, daemon=True)
            thread.start()
            self.assertTrue(paused.wait(10), "commit never reached the pinned write phase")
            self.assertEqual(target.read_bytes(), b"old")
            with self.assertRaises(OSError):
                os.replace(replacement, target)
            with self.assertRaises(OSError):
                os.rename(sub, work / "sub-moved")
            with self.assertRaises(OSError):
                os.rename(work, self.root / "work-moved")
            with self.assertRaises(OSError):
                fd = os.open(target, os.O_WRONLY)
                os.close(fd)
            self.assertEqual(target.read_bytes(), b"old")
            self.assertEqual(replacement.read_bytes(), b"attacker")
            release.set()
            thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome)
        self.assertEqual(target.read_bytes(), b"new")
        self.assertEqual(replacement.read_bytes(), b"attacker")
        self.assertEqual(other.read_bytes(), b"untouched")
        self.assertTrue(sub.is_dir())
        self.assertTrue(work.is_dir())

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
    def test_signed_bearer_routes_to_real_appcontainer(self) -> None:
        from fastapi.testclient import TestClient
        from features.host_isolation.infrastructure.container import get_host_isolation_broker
        from main import create_app
        from shared.config import settings
        from shared.interface.dependencies import _token_service

        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="echo_bearer_iso_")))
        root = temp / "host"
        work = root / "work"
        work.mkdir(parents=True)
        file = work / "input.txt"
        sample = "Echo 隔离读取验收\n".encode()
        file.write_bytes(sample)
        outside = temp / "outside.txt"
        outside.write_bytes(b"outside test scope")
        scopes = json.dumps({"trial-owner": ["work"], "trial-peer": ["work"]})
        self.enterContext(patch.multiple(
            settings,
            auth_token_secret=secrets.token_urlsafe(48),
            auth_token_expires_seconds=300,
            auth_jwt_previous_keys_json="",
            host_isolation_allowed_root=str(root),
            host_isolation_account_scopes_json=scopes,
            host_isolation_write_scopes_json=scopes,
        ))
        # The production middleware and routes run in-process. No application lifespan
        # is needed for this path because token verification and the broker are local.
        client = TestClient(create_app())
        self.addCleanup(client.close)
        self.addCleanup(get_host_isolation_broker.cache_clear)
        tokens = _token_service()
        owner = {"Authorization": f"Bearer {tokens.issue_token('trial-owner')}"}
        peer = {"Authorization": f"Bearer {tokens.issue_token('trial-peer')}"}
        outsider = {"Authorization": f"Bearer {tokens.issue_token('trial-outsider')}"}
        other_signer = replace(tokens, secret=secrets.token_urlsafe(48))
        wrong_key = {"Authorization": f"Bearer {other_signer.issue_token('trial-owner')}"}
        base = "/api/host-isolation"
        read_body = {"path": str(file), "user_id": "trial-owner"}

        missing = client.post(f"{base}/read", json=read_body)
        self.assertEqual(missing.status_code, 401)
        invalid = client.post(f"{base}/read", json=read_body, headers=wrong_key)
        self.assertEqual(invalid.status_code, 401)
        denied = client.post(f"{base}/read", json=read_body, headers=outsider)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "account_not_authorized")
        denied = client.post(f"{base}/read", json={"path": str(outside)}, headers=owner)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "outside_allowed_root")
        read = client.post(f"{base}/read", json=read_body, headers=owner)
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(base64.b64decode(read.json()["content_base64"]), sample)

        denied = client.post(
            f"{base}/commands/approvals", json={"program": "whoami.exe", "args": ["/all"]},
            headers=owner,
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "command_arguments_not_allowed")
        request = {"program": "whoami.exe", "args": []}
        denied = client.post(
            f"{base}/commands", json={**request, "approval_id": "not-issued"}, headers=owner,
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "unknown_or_replayed")
        approved = client.post(f"{base}/commands/approvals", json=request, headers=owner)
        self.assertEqual(approved.status_code, 200, approved.text)
        request["approval_id"] = approved.json()["approval_id"]
        denied = client.post(f"{base}/commands", json=request, headers=peer)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "principal_mismatch")
        executed = client.post(f"{base}/commands", json=request, headers=owner)
        self.assertEqual(executed.status_code, 200, executed.text)
        self.assertEqual(executed.json()["exit_code"], 0)
        self.assertTrue(executed.json()["stdout"].strip())
        denied = client.post(f"{base}/commands", json=request, headers=owner)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "replayed")

        broker = get_host_isolation_broker(str(root), scopes, scopes)
        successful_runs = [
            (event.action, event.user_id, event.reason) for event in broker.audit_events
            if event.allowed and event.action in {"read_file", "run_command"}
        ]
        self.assertEqual(successful_runs, [
            ("read_file", "trial-owner", "executed"),
            ("run_command", "trial-owner", "exit=0"),
        ])
        self.assertEqual(file.read_bytes(), sample)
        self.assertEqual(outside.read_bytes(), b"outside test scope")

    def test_broker_runs_allowlisted_program_inside_real_appcontainer(self) -> None:
        from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker

        tmp = tempfile.mkdtemp(prefix="echo_iso_cmd_")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        (Path(tmp) / "work").mkdir()
        worker = AppContainerFileWorker(timeout_seconds=30.0)
        broker = AuthorizationBroker(
            tmp,
            worker,
            account_scopes={"u1": ("work",)},
            write_scopes={"u1": ("work",)},
            command_worker=worker,
        )
        principal = Principal("u1", "s1")
        grant = broker.approve_command(principal, "whoami.exe")
        sign = worker._sign
        captured_envelopes = []

        def capture_envelope(payload):
            envelope = sign(payload)
            captured_envelopes.append(json.dumps(envelope))
            return envelope

        with patch.object(worker, "_sign", side_effect=capture_envelope):
            result = broker.run_command(principal, "whoami.exe", approval_id=grant.grant_id)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.stdout.strip())
        self.assertEqual(
            worker.run_raw(captured_envelopes[0]), {"ok": False, "error": "wrong_dispatch"},
        )
        executed = [e for e in broker.audit_events if e.allowed and e.action == "run_command"]
        self.assertEqual(len(executed), 1)


if __name__ == "__main__":
    unittest.main()
