"""Windows AppContainer worker launcher for the isolated file-read loop.

The worker runs as a real AppContainer process (TokenIsAppContainer=1).
Only a per-request staging directory containing a copy of the authorized file
is ACL-readable by the AppContainer SID.  Requests are signed by the broker's
in-memory RSA key; the public key is embedded into the encoded worker script,
so a forged envelope (or direct invocation) is rejected inside the worker.
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as w
import json
import logging
import os
import secrets
import subprocess
import tempfile
import threading
import time
import shutil
from pathlib import Path
from typing import Any

from features.host_isolation.domain.policy import AuthorizationError

logger = logging.getLogger(__name__)


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", w.DWORD), ("dwHighDateTime", w.DWORD)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", w.DWORD),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", w.DWORD),
        ("nFileSizeHigh", w.DWORD),
        ("nFileSizeLow", w.DWORD),
        ("nNumberOfLinks", w.DWORD),
        ("nFileIndexHigh", w.DWORD),
        ("nFileIndexLow", w.DWORD),
    ]


def _final_path_from_handle(kernel32: Any, handle: Any) -> str:
    """Return the normalized final path of an already-opened handle."""
    kernel32.GetFinalPathNameByHandleW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    kernel32.GetFinalPathNameByHandleW.restype = w.DWORD
    buffer_size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(buffer_size)
        needed = kernel32.GetFinalPathNameByHandleW(handle, buffer, buffer_size, 0)
        if needed == 0:
            raise AuthorizationError("source_open_failed", "opened source path cannot be resolved")
        if needed < buffer_size:
            break
        buffer_size = needed + 1
    raw = buffer.value
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    return os.path.normcase(os.path.normpath(raw))


def _read_verified_source(
    path: str,
    max_bytes: int,
    *,
    allowed_root: str,
    expected_target: str | None = None,
) -> bytes:
    """Open the source without following a final reparse point and read the
    verified handle itself, so the bytes cannot be swapped between check/copy.
    Before any byte is read, the opened object's own final path is checked to
    stay under the grant's allowed root (and at the authorized target), which
    defeats parent-directory swaps between canonicalization and open.
    """
    if not allowed_root:
        raise AuthorizationError("grant_root_missing", "grant has no authorized root")
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE,
    ]
    kernel32.CreateFileW.restype = w.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        w.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    kernel32.GetFileInformationByHandle.restype = w.BOOL
    kernel32.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel32.CreateFileW(
        str(path),
        0x80000000,  # GENERIC_READ
        0x00000001,  # FILE_SHARE_READ: no writer can replace content mid-read
        None,
        3,  # OPEN_EXISTING
        0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
        None,
    )
    if not handle or handle == w.HANDLE(-1).value:
        raise AuthorizationError("source_open_failed", "authorized source cannot be opened")
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise AuthorizationError("source_open_failed", "authorized source cannot be inspected")
        if info.dwFileAttributes & 0x400:
            raise AuthorizationError("reparse_point_rejected", "links are not allowed")
        if info.dwFileAttributes & 0x10:
            raise AuthorizationError("not_a_file", "only regular files may be read")
        if info.nNumberOfLinks > 1:
            raise AuthorizationError("hard_link_rejected", "hard-linked files are not allowed")
        size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
        if size > max_bytes:
            raise AuthorizationError("file_too_large", "file exceeds configured read limit")
        final_path = _final_path_from_handle(kernel32, handle)
        root_norm = os.path.normcase(os.path.normpath(allowed_root))
        try:
            inside_root = os.path.commonpath([root_norm, final_path]) == root_norm
        except ValueError:
            inside_root = False
        if not inside_root:
            raise AuthorizationError(
                "source_outside_allowed_root",
                "opened object is no longer inside the authorized root",
            )
        if expected_target is not None:
            target_norm = os.path.normcase(os.path.normpath(expected_target))
            if final_path != target_norm:
                raise AuthorizationError(
                    "source_path_mismatch",
                    "opened object does not match the authorized target",
                )
        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | os.O_BINARY)
        handle = None  # fd now owns the handle
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise AuthorizationError("file_too_large", "file exceeds configured read limit")
        return data
    finally:
        if handle:
            kernel32.CloseHandle(handle)

_PSID = ctypes.c_void_p
_SECURITY_CAPABILITIES = type(
    "SECURITY_CAPABILITIES",
    (ctypes.Structure,),
    {
        "_fields_": [
            ("AppContainerSid", _PSID),
            ("Capabilities", ctypes.c_void_p),
            ("CapabilityCount", w.DWORD),
            ("Reserved", w.DWORD),
        ]
    },
)


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("lpReserved", w.LPWSTR),
        ("lpDesktop", w.LPWSTR),
        ("lpTitle", w.LPWSTR),
        ("dwX", w.DWORD),
        ("dwY", w.DWORD),
        ("dwXSize", w.DWORD),
        ("dwYSize", w.DWORD),
        ("dwXCountChars", w.DWORD),
        ("dwYCountChars", w.DWORD),
        ("dwFillAttribute", w.DWORD),
        ("dwFlags", w.DWORD),
        ("wShowWindow", w.WORD),
        ("cbReserved2", w.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", w.HANDLE),
        ("hStdOutput", w.HANDLE),
        ("hStdError", w.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", w.HANDLE),
        ("hThread", w.HANDLE),
        ("dwProcessId", w.DWORD),
        ("dwThreadId", w.DWORD),
    ]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", w.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", w.BOOL)]


class AppContainerFileWorker:
    """Isolated read port: stages a copy and reads it inside AppContainer."""

    def __init__(self, *, timeout_seconds: float = 20.0) -> None:
        if os.name != "nt":
            raise RuntimeError("AppContainerFileWorker requires Windows")
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import padding, rsa
        from cryptography.hazmat.primitives import hashes

        self._padding = padding
        self._hashes = hashes
        self._timeout = timeout_seconds
        self._private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public_numbers = self._private_key.public_key().public_numbers()
        modulus = public_numbers.n.to_bytes((public_numbers.n.bit_length() + 7) // 8, "big")
        exponent = public_numbers.e.to_bytes((public_numbers.e.bit_length() + 7) // 8, "big")
        template = (Path(__file__).with_name("file_worker.ps1")).read_text(encoding="utf-8")
        script = template.replace("__MODULUS__", base64.b64encode(modulus).decode("ascii")).replace(
            "__EXPONENT__", base64.b64encode(exponent).decode("ascii")
        )
        self._encoded_script = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        self._profile_name = f"EchoFileWorker-{os.getpid()}-{secrets.token_hex(4)}"
        self._sid: Any = None
        self._sid_string: str = ""
        self._profile_created = False
        self._load_api()

    # ---- Win32 plumbing -------------------------------------------------
    def _load_api(self) -> None:
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._userenv = ctypes.WinDLL("userenv", use_last_error=True)
        self._userenv.CreateAppContainerProfile.argtypes = [
            w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, ctypes.c_void_p, w.DWORD, ctypes.POINTER(_PSID)
        ]
        self._userenv.CreateAppContainerProfile.restype = ctypes.c_long
        self._userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [w.LPCWSTR, ctypes.POINTER(_PSID)]
        self._userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
        self._userenv.DeleteAppContainerProfile.argtypes = [w.LPCWSTR]
        self._userenv.DeleteAppContainerProfile.restype = ctypes.c_long
        self._advapi32.ConvertSidToStringSidW.argtypes = [_PSID, ctypes.POINTER(w.LPWSTR)]
        self._advapi32.ConvertSidToStringSidW.restype = w.BOOL
        self._advapi32.FreeSid.argtypes = [_PSID]
        self._kernel32.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)
        ]
        self._kernel32.InitializeProcThreadAttributeList.restype = w.BOOL
        self._kernel32.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p, w.DWORD, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p
        ]
        self._kernel32.UpdateProcThreadAttribute.restype = w.BOOL
        self._kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        self._kernel32.CreateProcessW.argtypes = [
            w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL, w.DWORD, ctypes.c_void_p,
            w.LPCWSTR, ctypes.POINTER(_STARTUPINFOEXW), ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        self._kernel32.CreateProcessW.restype = w.BOOL
        self._kernel32.CreatePipe.argtypes = [
            ctypes.POINTER(w.HANDLE), ctypes.POINTER(w.HANDLE), ctypes.POINTER(_SECURITY_ATTRIBUTES), w.DWORD
        ]
        self._kernel32.CreatePipe.restype = w.BOOL
        self._kernel32.SetHandleInformation.argtypes = [w.HANDLE, w.DWORD, w.DWORD]
        self._kernel32.SetHandleInformation.restype = w.BOOL
        self._kernel32.WriteFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        self._kernel32.WriteFile.restype = w.BOOL
        self._kernel32.ReadFile.argtypes = [w.HANDLE, ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.c_void_p]
        self._kernel32.ReadFile.restype = w.BOOL
        self._kernel32.CloseHandle.argtypes = [w.HANDLE]
        self._kernel32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        self._kernel32.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        self._kernel32.TerminateProcess.argtypes = [w.HANDLE, w.UINT]

    def _ensure_profile(self) -> None:
        if self._sid_string:
            return
        sid = _PSID()
        hr = self._userenv.CreateAppContainerProfile(self._profile_name, self._profile_name, "Echo isolated file worker", None, 0, ctypes.byref(sid))
        if hr == 0:
            self._profile_created = True
        else:
            hr = self._userenv.DeriveAppContainerSidFromAppContainerName(self._profile_name, ctypes.byref(sid))
            if hr != 0:
                raise RuntimeError(f"cannot create AppContainer profile: 0x{hr & 0xFFFFFFFF:08x}")
        self._sid = sid
        sid_string = w.LPWSTR()
        if not self._advapi32.ConvertSidToStringSidW(sid, ctypes.byref(sid_string)):
            raise RuntimeError(f"ConvertSidToStringSidW failed: {ctypes.get_last_error()}")
        self._sid_string = sid_string.value

    def _grant_read(self, directory: str) -> None:
        self._ensure_profile()
        result = subprocess.run(
            ["icacls", directory, "/grant", f"*{self._sid_string}:(OI)(CI)(RX)"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"icacls grant failed: {result.stdout} {result.stderr}")

    def close(self) -> None:
        if self._profile_created:
            try:
                self._userenv.DeleteAppContainerProfile(self._profile_name)
            except Exception:
                logger.warning("failed to delete AppContainer profile %s", self._profile_name)
            self._profile_created = False
        if self._sid is not None:
            try:
                self._advapi32.FreeSid(self._sid)
            except Exception:
                pass
            self._sid = None
        self._sid_string = ""

    # ---- Worker protocol ------------------------------------------------
    def _sign(self, payload: dict[str, Any]) -> dict[str, str]:
        payload_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        signature = self._private_key.sign(payload_bytes, self._padding.PKCS1v15(), self._hashes.SHA256())
        return {
            "payload": base64.b64encode(payload_bytes).decode("ascii"),
            "signature": base64.b64encode(signature).decode("ascii"),
        }

    def _run_process(
        self,
        envelope_json: str,
        cwd: str,
        *,
        command_override: str | None = None,
        stdin_data: bytes | None = None,
    ) -> tuple[int, str, str]:
        self._ensure_profile()
        attr_size = ctypes.c_size_t()
        self._kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr = ctypes.create_string_buffer(attr_size.value)
        if not self._kernel32.InitializeProcThreadAttributeList(attr, 1, 0, ctypes.byref(attr_size)):
            raise RuntimeError(f"InitializeProcThreadAttributeList failed: {ctypes.get_last_error()}")
        secured = _SECURITY_CAPABILITIES(self._sid, None, 0, 0)
        if not self._kernel32.UpdateProcThreadAttribute(attr, 0, 0x00020009, ctypes.byref(secured), ctypes.sizeof(secured), None, None):
            raise RuntimeError(f"UpdateProcThreadAttribute failed: {ctypes.get_last_error()}")
        security = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        stdin_read, stdin_write = w.HANDLE(), w.HANDLE()
        stdout_read, stdout_write = w.HANDLE(), w.HANDLE()
        stderr_read, stderr_write = w.HANDLE(), w.HANDLE()
        for r_handle, w_handle in ((stdin_read, stdin_write), (stdout_read, stdout_write), (stderr_read, stderr_write)):
            if not self._kernel32.CreatePipe(ctypes.byref(r_handle), ctypes.byref(w_handle), ctypes.byref(security), 0):
                raise RuntimeError(f"CreatePipe failed: {ctypes.get_last_error()}")
        # Parent ends must not leak into the child.
        for handle in (stdin_write, stdout_read, stderr_read):
            self._kernel32.SetHandleInformation(handle, 0x1, 0)
        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        startup.StartupInfo.dwFlags = 0x100
        startup.StartupInfo.hStdInput = stdin_read
        startup.StartupInfo.hStdOutput = stdout_write
        startup.StartupInfo.hStdError = stderr_write
        startup.lpAttributeList = ctypes.cast(attr, ctypes.c_void_p)
        process_info = _PROCESS_INFORMATION()
        command = command_override or (
            "powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass "
            f"-EncodedCommand {self._encoded_script}"
        )
        command_buffer = ctypes.create_unicode_buffer(command)
        created = self._kernel32.CreateProcessW(
            None, command_buffer, None, None, True, 0x00080000, None, cwd,
            ctypes.byref(startup), ctypes.byref(process_info),
        )
        last_error = ctypes.get_last_error()
        for handle in (stdin_read, stdout_write, stderr_write):
            self._kernel32.CloseHandle(handle)
        self._kernel32.DeleteProcThreadAttributeList(attr)
        if not created:
            for handle in (stdin_write, stdout_read, stderr_read):
                self._kernel32.CloseHandle(handle)
            raise RuntimeError(f"CreateProcessW(AppContainer) failed: {last_error}")
        outputs = {"stdout": b"", "stderr": b""}

        def write_input() -> None:
            data = stdin_data if stdin_data is not None else envelope_json.encode("utf-8")
            written = w.DWORD(0)
            if self._kernel32.WriteFile(stdin_write, data, len(data), ctypes.byref(written), None) is False:
                pass
            self._kernel32.CloseHandle(stdin_write)

        def read_pipe(handle: w.HANDLE, key: str) -> None:
            chunks: list[bytes] = []
            buffer = ctypes.create_string_buffer(65536)
            read = w.DWORD(0)
            while self._kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
                if read.value == 0:
                    break
                chunks.append(buffer.raw[: read.value])
            outputs[key] = b"".join(chunks)
            self._kernel32.CloseHandle(handle)

        threads = [
            threading.Thread(target=write_input, daemon=True),
            threading.Thread(target=read_pipe, args=(stdout_read, "stdout"), daemon=True),
            threading.Thread(target=read_pipe, args=(stderr_read, "stderr"), daemon=True),
        ]
        for thread in threads:
            thread.start()
        wait = self._kernel32.WaitForSingleObject(process_info.hProcess, int(self._timeout * 1000))
        exit_code = w.DWORD(0)
        if wait != 0:
            self._kernel32.TerminateProcess(process_info.hProcess, 1)
            self._kernel32.WaitForSingleObject(process_info.hProcess, 3000)
        self._kernel32.GetExitCodeProcess(process_info.hProcess, ctypes.byref(exit_code))
        for thread in threads:
            thread.join(timeout=5.0)
        self._kernel32.CloseHandle(process_info.hThread)
        self._kernel32.CloseHandle(process_info.hProcess)
        return exit_code.value, outputs["stdout"].decode("utf-8-sig", errors="replace"), outputs["stderr"].decode("utf-8", errors="replace")

    def _execute_envelope(self, envelope: dict[str, str], staging_root: str) -> dict[str, Any]:
        exit_code, stdout, stderr = self._run_process(json.dumps(envelope, separators=(",", ":")), staging_root)
        try:
            parsed = json.loads(stdout.strip())
        except Exception as exc:
            raise AuthorizationError("worker_protocol_error", f"invalid worker output (exit={exit_code}): {stdout[:200]} {stderr[:200]}") from exc
        if not isinstance(parsed, dict):
            raise AuthorizationError("worker_protocol_error", "worker output is not a JSON object")
        return parsed

    def run_raw(self, envelope_json: str, staging_root: str) -> dict[str, Any]:
        """Launch the worker with an arbitrary envelope (used by direct-call tests)."""
        self._grant_read(staging_root)
        exit_code, stdout, stderr = self._run_process(envelope_json, staging_root)
        try:
            return json.loads(stdout.strip())
        except Exception:
            return {"ok": False, "error": f"protocol_error exit={exit_code} {stdout[:200]} {stderr[:200]}"}

    def read_for_grant(self, grant: Any, *, max_bytes: int) -> bytes:
        source = Path(grant.canonical_target)
        # Verify and read through one handle; the staging copy is written from
        # these verified bytes, never re-opened from the original path.
        verified_bytes = _read_verified_source(
            str(source),
            max_bytes,
            allowed_root=str(getattr(grant, "allowed_root", "")),
            expected_target=str(source),
        )
        staging_root = tempfile.mkdtemp(prefix="echo_iso_")
        try:
            input_dir = Path(staging_root) / "input"
            input_dir.mkdir()
            staged_name = "target.bin"
            with open(input_dir / staged_name, "wb") as staged:
                staged.write(verified_bytes)
            self._grant_read(staging_root)
            envelope = self._sign(
                {
                    "nonce": grant.grant_id,
                    "expires_at": grant.expires_at,
                    "root": staging_root,
                    "relative_path": f"input/{staged_name}",
                    "max_bytes": max_bytes,
                }
            )
            result = self._execute_envelope(envelope, staging_root)
            if not result.get("ok"):
                code = str(result.get("error", "worker_denied"))
                if code.startswith("worker_error") or code.startswith("worker_protocol"):
                    raise AuthorizationError("worker_failure", code)
                raise AuthorizationError(code, f"isolated worker rejected request: {code}")
            if result.get("appcontainer") is not True:
                raise AuthorizationError("not_appcontainer", "worker did not confirm AppContainer execution")
            try:
                return base64.b64decode(str(result["content"]), validate=True)
            except Exception as exc:
                raise AuthorizationError("worker_protocol_error", "worker returned malformed content") from exc
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)

    def read(self, request: Any) -> bytes:  # pragma: no cover - protocol fallback
        raise AuthorizationError("direct_read_refused", "worker must be invoked through the authorization broker")

    def run(self, program: str, args: tuple[str, ...]) -> Any:
        """Run one program from the broker's allowlist inside AppContainer.

        No shell is involved: the executable path is fixed under System32 and
        the command line contains only pre-validated arguments.
        """
        from features.host_isolation.application.broker import CommandResult

        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        executable = os.path.join(system_root, "System32", program)
        if not os.path.isfile(executable):
            raise AuthorizationError("command_unavailable", "allowlisted program is unavailable")
        command_line = f'"{executable}"'
        if args:
            command_line += " " + subprocess.list2cmdline(list(args))
        exit_code, stdout, stderr = self._run_process(
            "", system_root, command_override=command_line, stdin_data=b""
        )
        return CommandResult(exit_code=exit_code, stdout=stdout, stderr=stderr)
