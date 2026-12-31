"""Tests for the A12 authorization broker and AppContainer file worker."""
from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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
        from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker

        self.tmp = Path(tempfile.mkdtemp(prefix="echo_iso_test_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "allowed"
        self.root.mkdir()
        self.worker = AppContainerFileWorker(timeout_seconds=30.0)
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
        result = self.worker.run_raw(envelope)
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("error"), "invalid_signature")

    def test_real_worker_rejects_signed_request_outside_its_staging_scope(self) -> None:
        staging = self.tmp / "staging"
        staging.mkdir()
        payload = {
            "nonce": "scope-test",
            "user_id": "u1",
            "parameters_digest": "a" * 64,
            "expires_at": time.time() + 60,
            "operation": "read_file",
            "root": str(staging),
            "relative_path": "input/unapproved.bin",
            "max_bytes": 1024,
        }
        result = self.worker._execute_envelope(payload, str(staging), read_staging=True)
        self.assertEqual(result, {"ok": False, "error": "invalid_scope"})

    def test_appcontainer_and_descendants_enforce_file_access_in_the_os(self) -> None:
        import msvcrt

        outside = self.root / "private.txt"
        outside.write_bytes(b"private")
        staging = self.enterContext(self.worker._staging_directory())
        staged = staging / "authorized.txt"
        staged.write_bytes(b"authorized")
        marker_size = 21337
        marker = self.root / "broker-handle.bin"
        marker.write_bytes(b"M" * marker_size)
        stream = self.enterContext(marker.open("rb"))
        marker_handle = msvcrt.get_osfhandle(stream.fileno())
        os.set_handle_inheritable(marker_handle, True)
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            connection, _ = listener.accept()
            connection.close()
        # The probe runs through the production launcher and checks OS access directly.
        # It requests access to test files and closes any handle without changing bytes.
        probe = r"""
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class IsolationProbe {
    [DllImport("kernel32.dll")]
    static extern IntPtr GetCurrentProcess();
    [DllImport("kernel32.dll")]
    static extern bool CloseHandle(IntPtr handle);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool IsProcessInJob(IntPtr process, IntPtr job, out bool member);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool GetFileSizeEx(IntPtr handle, out long size);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
    [DllImport("advapi32.dll", SetLastError = true)]
    static extern bool GetTokenInformation(IntPtr token, int kind, out uint value,
                                           uint size, out uint used);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr CreateFile(string path, uint access, uint share, IntPtr security,
                                    uint disposition, uint flags, IntPtr template);
    public static bool Restricted() {
        IntPtr token;
        if (!OpenProcessToken(GetCurrentProcess(), 8, out token)) {
            throw new System.ComponentModel.Win32Exception();
        }
        try {
            uint value;
            uint used;
            if (!GetTokenInformation(token, 29, out value, 4, out used)) {
                throw new System.ComponentModel.Win32Exception();
            }
            return value == 1;
        } finally { CloseHandle(token); }
    }
    public static bool InJob() {
        bool member;
        if (!IsProcessInJob(GetCurrentProcess(), IntPtr.Zero, out member)) {
            throw new System.ComponentModel.Win32Exception();
        }
        return member;
    }
    public static int Access(string path, uint requested) {
        IntPtr handle = CreateFile(path, requested, 7, IntPtr.Zero, 3, 128, IntPtr.Zero);
        if (handle == new IntPtr(-1)) return Marshal.GetLastWin32Error();
        CloseHandle(handle);
        return 0;
    }
    public static bool HasBrokerHandle(long handle, long expectedSize) {
        long size;
        return GetFileSizeEx(new IntPtr(handle), out size) && size == expectedSize;
    }
}
'@
$client = [Net.Sockets.TcpClient]::new()
$loopbackConnected = $false
try {
    $pending = $client.BeginConnect('127.0.0.1', __PORT__, $null, $null)
    try {
        if ($pending.AsyncWaitHandle.WaitOne(1000)) {
            $client.EndConnect($pending)
            $loopbackConnected = $true
        }
    } finally {
        $pending.AsyncWaitHandle.Close()
    }
} catch {
    if ($_.Exception.GetBaseException() -isnot [Net.Sockets.SocketException]) { throw }
} finally {
    $client.Dispose()
}
$result = @{
    restricted = [IsolationProbe]::Restricted()
    in_job = [IsolationProbe]::InJob()
    staged_read = [IsolationProbe]::Access('__STAGED__', 2147483648)
    staged_write = [IsolationProbe]::Access('__STAGED__', 1073741824)
    staged_delete = [IsolationProbe]::Access('__STAGED__', 65536)
    outside_read = [IsolationProbe]::Access('__OUTSIDE__', 2147483648)
    outside_write = [IsolationProbe]::Access('__OUTSIDE__', 1073741824)
    outside_delete = [IsolationProbe]::Access('__OUTSIDE__', 65536)
    host_env_inherited = [bool]$env:ECHO_TEST_HOST_ONLY
    broker_handle_inherited = [IsolationProbe]::HasBrokerHandle(__HANDLE__, __SIZE__)
    loopback_connected = $loopbackConnected
}
$depth = [int]$env:ECHO_TEST_PROBE_DEPTH
if ($depth -lt 2) {
    $env:ECHO_TEST_PROBE_DEPTH = [string]($depth + 1)
    $encoded = [Environment]::GetCommandLineArgs()[-1]
    $process = New-Object Diagnostics.Process
    $process.StartInfo.FileName = [IO.Path]::Combine($PSHOME, 'powershell.exe')
    $process.StartInfo.Arguments = '-NoProfile -NonInteractive -EncodedCommand ' + $encoded
    $process.StartInfo.UseShellExecute = $false
    $process.StartInfo.RedirectStandardOutput = $true
    [void]$process.Start()
    $child = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    if ($process.ExitCode -ne 0) { throw 'child probe failed' }
    $result.child = $child | ConvertFrom-Json
}
[Console]::Write(($result | ConvertTo-Json -Compress -Depth 6))
"""
        for field, value in {
            "STAGED": str(staged).replace("'", "''"),
            "OUTSIDE": str(outside).replace("'", "''"),
            "PORT": str(port),
            "HANDLE": str(marker_handle),
            "SIZE": str(marker_size),
        }.items():
            probe = probe.replace(f"__{field}__", value)
        self.worker._script = probe
        with patch.dict(os.environ, {"ECHO_TEST_HOST_ONLY": "sentinel"}):
            exit_code, stdout, stderr = self.worker._run_process(
                "", str(staging), read_staging=True,
            )
        self.assertEqual(exit_code, 0, stderr)
        expected = {
            "restricted": True, "in_job": True,
            "staged_read": 0, "staged_write": 5, "staged_delete": 5,
            "outside_read": 5, "outside_write": 5, "outside_delete": 5,
            "host_env_inherited": False,
            "broker_handle_inherited": False,
            "loopback_connected": False,
        }
        child = {**expected, "child": expected}
        self.assertEqual(json.loads(stdout), {**expected, "child": child})
        self.assertEqual(select.select([listener], [], [], 0.1)[0], [])
        self.assertEqual(staged.read_bytes(), b"authorized")
        self.assertEqual(outside.read_bytes(), b"private")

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
