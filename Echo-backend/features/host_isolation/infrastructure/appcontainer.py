"""Windows AppContainer worker for staged reads and allowlisted commands.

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
import hashlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from features.host_isolation.application.broker import CommandResult, IsolatedReadRequest
from features.host_isolation.domain.policy import (
    AuthorizationError,
    CommandPolicy,
    Grant,
    OperationType,
    operation_digest,
)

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
    _fields_ = [
        ("nLength", w.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", w.BOOL),
    ]


_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_PROCESS_CREATION_FLAGS = (
    0x08000000 | 0x00080000 | 0x00000400
)  # NO_WINDOW, EXTENDED_STARTUPINFO, UNICODE_ENVIRONMENT


class _JobLimits(ctypes.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [
        ("times", ctypes.c_int64 * 2),
        ("flags", w.DWORD),
        ("working_sets", ctypes.c_size_t * 2),
        ("active", w.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", w.DWORD),
        ("scheduling", w.DWORD),
        ("io", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


class AppContainerFileWorker:
    """Isolated read port: stages a copy and reads it inside AppContainer."""

    def __init__(self, *, timeout_seconds: float = 20.0) -> None:
        if os.name != "nt":
            raise RuntimeError("AppContainerFileWorker requires Windows")
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa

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
        self._script = script
        self._load_api()

    # ---- Win32 plumbing -------------------------------------------------
    def _load_api(self) -> None:
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._userenv = ctypes.WinDLL("userenv", use_last_error=True)
        self._userenv.CreateAppContainerProfile.argtypes = [
            w.LPCWSTR,
            w.LPCWSTR,
            w.LPCWSTR,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.POINTER(_PSID),
        ]
        self._userenv.CreateAppContainerProfile.restype = ctypes.c_long
        self._userenv.DeleteAppContainerProfile.argtypes = [w.LPCWSTR]
        self._userenv.DeleteAppContainerProfile.restype = ctypes.c_long
        self._advapi32.ConvertSidToStringSidW.argtypes = [_PSID, ctypes.POINTER(w.LPWSTR)]
        self._advapi32.ConvertSidToStringSidW.restype = w.BOOL
        self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            w.LPCWSTR,
            w.DWORD,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(w.DWORD),
        ]
        self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
        self._advapi32.FreeSid.argtypes = [_PSID]
        self._kernel32.InitializeProcThreadAttributeList.argtypes = [
            ctypes.c_void_p,
            w.DWORD,
            w.DWORD,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self._kernel32.InitializeProcThreadAttributeList.restype = w.BOOL
        self._kernel32.UpdateProcThreadAttribute.argtypes = [
            ctypes.c_void_p,
            w.DWORD,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        self._kernel32.UpdateProcThreadAttribute.restype = w.BOOL
        self._kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
        self._kernel32.CreateProcessW.argtypes = [
            w.LPCWSTR,
            w.LPWSTR,
            ctypes.c_void_p,
            ctypes.c_void_p,
            w.BOOL,
            w.DWORD,
            ctypes.c_void_p,
            w.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOEXW),
            ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        self._kernel32.CreateProcessW.restype = w.BOOL
        self._kernel32.CreatePipe.argtypes = [
            ctypes.POINTER(w.HANDLE),
            ctypes.POINTER(w.HANDLE),
            ctypes.POINTER(_SECURITY_ATTRIBUTES),
            w.DWORD,
        ]
        self._kernel32.CreatePipe.restype = w.BOOL
        self._kernel32.SetHandleInformation.argtypes = [w.HANDLE, w.DWORD, w.DWORD]
        self._kernel32.SetHandleInformation.restype = w.BOOL
        self._kernel32.WriteFile.argtypes = [
            w.HANDLE,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.POINTER(w.DWORD),
            ctypes.c_void_p,
        ]
        self._kernel32.WriteFile.restype = w.BOOL
        self._kernel32.ReadFile.argtypes = [
            w.HANDLE,
            ctypes.c_void_p,
            w.DWORD,
            ctypes.POINTER(w.DWORD),
            ctypes.c_void_p,
        ]
        self._kernel32.ReadFile.restype = w.BOOL
        self._kernel32.CloseHandle.argtypes = [w.HANDLE]
        self._kernel32.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        self._kernel32.WaitForSingleObject.restype = w.DWORD
        self._kernel32.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
        self._kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
        self._kernel32.CreateJobObjectW.restype = w.HANDLE
        self._kernel32.SetInformationJobObject.argtypes = [
            w.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            w.DWORD,
        ]
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p
        self._kernel32.CreateDirectoryW.argtypes = [w.LPCWSTR, ctypes.POINTER(_SECURITY_ATTRIBUTES)]
        self._kernel32.CreateDirectoryW.restype = w.BOOL
        system = ctypes.create_unicode_buffer(32768)
        if not 0 < self._kernel32.GetSystemDirectoryW(system, len(system)) < len(system):
            raise RuntimeError("cannot resolve system directory")
        self._system = Path(system.value)

    @contextmanager
    def _profile(self) -> Iterator[_PSID]:
        # A distinct SID prevents one launch from reading another launch's staged input.
        name = f"EchoFileWorker-{os.getpid()}-{secrets.token_hex(12)}"
        sid = _PSID()
        hr = self._userenv.CreateAppContainerProfile(
            name, name, "Echo isolated worker", None, 0, ctypes.byref(sid)
        )
        if hr != 0:
            raise RuntimeError(f"cannot create AppContainer profile: 0x{hr & 0xFFFFFFFF:08x}")
        try:
            yield sid
        finally:
            self._advapi32.FreeSid(sid)
            hr = self._userenv.DeleteAppContainerProfile(name)
            if hr != 0:
                logger.warning(
                    "failed to delete AppContainer profile %s: 0x%08x", name, hr & 0xFFFFFFFF
                )

    def _grant_read(self, directory: str, sid: _PSID) -> None:
        sid_string = w.LPWSTR()
        if not self._advapi32.ConvertSidToStringSidW(sid, ctypes.byref(sid_string)):
            raise RuntimeError(f"ConvertSidToStringSidW failed: {ctypes.get_last_error()}")
        try:
            ace = f"*{sid_string.value}:(OI)(CI)(RX)"
        finally:
            self._kernel32.LocalFree(sid_string)
        result = subprocess.run(
            [str(self._system / "icacls.exe"), directory, "/grant", ace],
            capture_output=True,
            text=True,
            check=False,
            timeout=self._timeout,
        )
        if result.returncode != 0:
            raise RuntimeError(f"icacls grant failed: {result.stdout} {result.stderr}")

    @contextmanager
    def _staging_directory(self) -> Iterator[Path]:
        path = Path(tempfile.gettempdir()) / f"echo_iso_{secrets.token_hex(16)}"
        descriptor = ctypes.c_void_p()
        # A protected DACL starts with owner access, independent of the temp parent's ACL.
        if not self._advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            "D:P(A;OICI;FA;;;OW)",
            1,
            ctypes.byref(descriptor),
            None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            security = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), descriptor, False)
            if not self._kernel32.CreateDirectoryW(str(path), ctypes.byref(security)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self._kernel32.LocalFree(descriptor)
        try:
            yield path
        finally:
            shutil.rmtree(path, ignore_errors=True)

    # ---- Worker protocol ------------------------------------------------
    def _sign(self, payload: dict[str, Any]) -> dict[str, str]:
        payload_bytes = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        signature = self._private_key.sign(
            payload_bytes, self._padding.PKCS1v15(), self._hashes.SHA256()
        )
        return {
            "payload": base64.b64encode(payload_bytes).decode("ascii"),
            "signature": base64.b64encode(signature).decode("ascii"),
        }

    def _run_process(
        self,
        request: dict[str, Any] | str,
        cwd: str,
        *,
        read_staging: bool = False,
    ) -> tuple[int, str, str]:
        dispatch = secrets.token_hex(24)
        script = self._script.replace("__DISPATCH__", dispatch)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        # A raw envelope cannot be rebound to the fresh launch challenge.
        envelope_json = (
            request
            if isinstance(request, str)
            else json.dumps(self._sign({**request, "dispatch": dispatch}))
        )
        executable = str(self._system / "WindowsPowerShell" / "v1.0" / "powershell.exe")
        command = subprocess.list2cmdline(
            [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
        )
        # Windows resolves the profile using LOCALAPPDATA in the supplied environment.
        worker_env = {
            "LOCALAPPDATA": os.environ["LOCALAPPDATA"],
            "Path": str(self._system),
            "SystemRoot": str(self._system.parent),
            "windir": str(self._system.parent),
        }
        environment = ctypes.create_unicode_buffer(
            "\0".join(f"{key}={worker_env[key]}" for key in sorted(worker_env, key=str.upper))
            + "\0"
        )
        max_bytes = request.get("max_bytes", 0) if isinstance(request, dict) else 0
        stdout_limit = 64 * 1024 + 4 * ((max_bytes + 2) // 3)

        with self._profile() as sid, ExitStack() as resources:
            if read_staging:
                self._grant_read(cwd, sid)
            job = w.HANDLE(self._kernel32.CreateJobObjectW(None, None))
            if job.value is None:
                raise ctypes.WinError(ctypes.get_last_error())
            resources.callback(self._close, job)
            limits = _JobLimits(
                flags=0x2000 | 0x08, active=6
            )  # Kill on close, active process limit.
            if not self._kernel32.SetInformationJobObject(
                job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
            ):
                raise ctypes.WinError(ctypes.get_last_error())

            with ExitStack() as setup:
                stdin_read, stdin_write = self._pipe(setup, resources, child_reads=True)
                stdout_read, stdout_write = self._pipe(setup, resources, child_reads=False)
                stderr_read, stderr_write = self._pipe(setup, resources, child_reads=False)
                process = self._start_process(
                    setup,
                    executable,
                    command,
                    environment,
                    cwd,
                    sid,
                    job.value,
                    stdin_read,
                    stdout_write,
                    stderr_write,
                )
                resources.callback(self._kernel32.CloseHandle, process.hProcess)
                self._kernel32.CloseHandle(process.hThread)

            return self._exchange(
                process.hProcess,
                job,
                stdin_write,
                stdout_read,
                stderr_read,
                envelope_json.encode("utf-8"),
                stdout_limit,
            )

    def _close(self, handle: w.HANDLE) -> None:
        if handle.value is not None:
            self._kernel32.CloseHandle(handle)
            handle.value = None

    def _pipe(
        self, setup: ExitStack, resources: ExitStack, *, child_reads: bool
    ) -> tuple[w.HANDLE, w.HANDLE]:
        security = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
        read, write = w.HANDLE(), w.HANDLE()
        if not self._kernel32.CreatePipe(
            ctypes.byref(read), ctypes.byref(write), ctypes.byref(security), 0
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        child, parent = (read, write) if child_reads else (write, read)
        setup.callback(self._close, child)
        resources.callback(self._close, parent)
        if not self._kernel32.SetHandleInformation(parent, 1, 0):  # HANDLE_FLAG_INHERIT
            raise ctypes.WinError(ctypes.get_last_error())
        return read, write

    def _start_process(
        self,
        setup: ExitStack,
        executable: str,
        command: str,
        environment: Any,
        cwd: str,
        sid: _PSID,
        job: int,
        stdin: w.HANDLE,
        stdout: w.HANDLE,
        stderr: w.HANDLE,
    ) -> _PROCESS_INFORMATION:
        size = ctypes.c_size_t()
        self._kernel32.InitializeProcThreadAttributeList(None, 3, 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        if not self._kernel32.InitializeProcThreadAttributeList(
            attributes, 3, 0, ctypes.byref(size)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        setup.callback(self._kernel32.DeleteProcThreadAttributeList, attributes)
        # Call CreateProcess while these backing objects are live. The OS assigns the
        # job before the initial thread runs and inherits only the listed pipe ends.
        capabilities = _SECURITY_CAPABILITIES(sid, None, 0, 0)
        pipe_handles = (w.HANDLE * 3)(stdin.value, stdout.value, stderr.value)
        jobs = (w.HANDLE * 1)(job)
        for key, value in (
            (_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, capabilities),
            (_PROC_THREAD_ATTRIBUTE_HANDLE_LIST, pipe_handles),
            (_PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs),
        ):
            if not self._kernel32.UpdateProcThreadAttribute(
                attributes,
                0,
                key,
                ctypes.byref(value),
                ctypes.sizeof(value),
                None,
                None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
        startup = _STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(startup)
        startup.StartupInfo.dwFlags = 0x100  # STARTF_USESTDHANDLES
        startup.StartupInfo.hStdInput = stdin
        startup.StartupInfo.hStdOutput = stdout
        startup.StartupInfo.hStdError = stderr
        startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
        process = _PROCESS_INFORMATION()
        if not self._kernel32.CreateProcessW(
            executable,
            ctypes.create_unicode_buffer(command),
            None,
            None,
            True,
            _PROCESS_CREATION_FLAGS,
            environment,
            cwd,
            ctypes.byref(startup),
            ctypes.byref(process),
        ):
            raise RuntimeError(f"CreateProcessW(AppContainer) failed: {ctypes.get_last_error()}")
        return process

    def _exchange(
        self,
        process: int,
        job: w.HANDLE,
        stdin: w.HANDLE,
        stdout: w.HANDLE,
        stderr: w.HANDLE,
        request: bytes,
        stdout_limit: int,
    ) -> tuple[int, str, str]:
        outputs: dict[str, bytearray] = {}
        errors: list[str] = []

        def write_input() -> None:
            try:
                written = w.DWORD()
                if self._kernel32.WriteFile(
                    stdin, request, len(request), ctypes.byref(written), None
                ):
                    if written.value != len(request):
                        errors.append("incomplete request")
                elif ctypes.get_last_error() not in (
                    109,
                    232,
                ):  # Worker may close stdin on early rejection.
                    errors.append("request write failed")
            finally:
                self._close(stdin)

        def read_pipe(handle: w.HANDLE, key: str, limit: int) -> None:
            output = bytearray()
            outputs[key] = output
            buffer = ctypes.create_string_buffer(65536)
            read = w.DWORD()
            while self._kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
                if not read.value:
                    return
                # Drain excess output to avoid blocking the worker.
                output.extend(buffer[: min(read.value, max(0, limit + 1 - len(output)))])
            if ctypes.get_last_error() not in (109, 232):
                errors.append(f"{key} read failed")

        threads = [
            threading.Thread(target=write_input, daemon=True),
            threading.Thread(target=read_pipe, args=(stdout, "stdout", stdout_limit), daemon=True),
            threading.Thread(target=read_pipe, args=(stderr, "stderr", 64 * 1024), daemon=True),
        ]
        started = []
        exit_code = w.DWORD()
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
            wait = self._kernel32.WaitForSingleObject(process, int(self._timeout * 1000))
            if wait == 0x102:
                raise AuthorizationError("worker_timeout", "isolated worker timed out")
            if wait != 0 or not self._kernel32.GetExitCodeProcess(process, ctypes.byref(exit_code)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            # Terminate remaining descendants before joining readers that need EOF.
            self._close(job)
            self._kernel32.WaitForSingleObject(process, 3000)
            for thread in started:
                thread.join(timeout=3.0)
        if any(thread.is_alive() for thread in started):
            raise AuthorizationError("worker_protocol_error", "worker pipes did not close")
        if errors or len(outputs["stdout"]) > stdout_limit or len(outputs["stderr"]) > 64 * 1024:
            raise AuthorizationError(
                "worker_protocol_error", "worker IPC failed or exceeded its output limit"
            )
        return (
            exit_code.value,
            outputs["stdout"].decode("utf-8-sig", errors="replace"),
            outputs["stderr"].decode("utf-8", errors="replace"),
        )

    def _execute_envelope(
        self,
        envelope: dict[str, Any],
        cwd: str,
        *,
        read_staging: bool = False,
    ) -> dict[str, Any]:
        exit_code, stdout, _ = self._run_process(envelope, cwd, read_staging=read_staging)
        try:
            parsed = json.loads(stdout.strip())
        except Exception as exc:
            raise AuthorizationError(
                "worker_protocol_error", f"invalid worker response (exit={exit_code})"
            ) from exc
        if not isinstance(parsed, dict):
            raise AuthorizationError("worker_protocol_error", "worker output is not a JSON object")
        if exit_code != 0 and parsed.get("ok") is True:
            raise AuthorizationError(
                "worker_protocol_error", f"worker exited after reporting success (exit={exit_code})"
            )
        return parsed

    def run_raw(self, envelope_json: str) -> dict[str, Any]:
        """Launch the worker with an arbitrary envelope (used by direct-call tests)."""
        exit_code, stdout, stderr = self._run_process(envelope_json, str(self._system))
        try:
            return json.loads(stdout.strip())
        except Exception:
            return {
                "ok": False,
                "error": f"protocol_error exit={exit_code} {stdout[:200]} {stderr[:200]}",
            }

    @staticmethod
    def _grant_payload(grant: Grant, operation: OperationType) -> dict[str, Any]:
        if (
            grant.operation != operation
            or grant.revoked
            or grant.consumed_at is None
            or grant.max_uses != 0
        ):
            raise AuthorizationError("invalid_grant", "missing consumed broker grant")
        if grant.expires_at <= time.time():
            raise AuthorizationError("grant_expired", "grant expired")
        if grant.parameters_digest != operation_digest(
            operation.value, grant.canonical_target, grant.payload_digest
        ):
            raise AuthorizationError("parameter_mismatch", "invalid broker parameters")
        return {
            "nonce": grant.grant_id,
            "user_id": grant.user_id,
            "operation": operation.value,
            "expires_at": grant.expires_at,
            "parameters_digest": grant.parameters_digest,
        }

    def read_for_grant(self, grant: Grant, *, max_bytes: int) -> bytes:
        payload = self._grant_payload(grant, OperationType.READ_FILE)
        if not grant.allowed_root or not 0 < max_bytes <= grant.max_bytes:
            raise AuthorizationError("invalid_scope", "invalid read scope")
        source = Path(grant.canonical_target)
        # Verify and read through one handle; the staging copy is written from
        # these verified bytes, never re-opened from the original path.
        verified_bytes = _read_verified_source(
            str(source),
            max_bytes,
            allowed_root=str(getattr(grant, "allowed_root", "")),
            expected_target=str(source),
        )
        with self._staging_directory() as staging:
            staging_root = str(staging)
            input_dir = staging / "input"
            input_dir.mkdir()
            staged_name = "target.bin"
            with open(input_dir / staged_name, "wb") as staged:
                staged.write(verified_bytes)
            result = self._execute_envelope(
                {
                    **payload,
                    "root": staging_root,
                    "relative_path": f"input/{staged_name}",
                    "max_bytes": max_bytes,
                },
                staging_root,
                read_staging=True,
            )
            if not result.get("ok"):
                code = str(result.get("error", "worker_denied"))
                if code.startswith("worker_error") or code.startswith("worker_protocol"):
                    raise AuthorizationError("worker_failure", code)
                raise AuthorizationError(code, f"isolated worker rejected request: {code}")
            if result.get("appcontainer") is not True:
                raise AuthorizationError(
                    "not_appcontainer", "worker did not confirm AppContainer execution"
                )
            try:
                return base64.b64decode(str(result["content"]), validate=True)
            except Exception as exc:
                raise AuthorizationError(
                    "worker_protocol_error", "worker returned malformed content"
                ) from exc

    def read(self, request: IsolatedReadRequest) -> bytes:  # noqa: ARG002
        raise AuthorizationError(
            "direct_read_refused", "worker must be invoked through the authorization broker"
        )

    def run(self, program: str, args: tuple[str, ...], *, grant: Grant) -> CommandResult:
        normalized = CommandPolicy.validate(program, args)
        payload = self._grant_payload(grant, OperationType.RUN_COMMAND)
        digest = hashlib.sha256(("\x1f".join((normalized, *args))).encode("utf-8")).hexdigest()
        if grant.canonical_target != normalized or grant.payload_digest != digest:
            raise AuthorizationError("parameter_mismatch", "invalid command parameters")
        result = self._execute_envelope(
            {**payload, "program": normalized, "args": args}, str(self._system)
        )
        if not result.get("ok") or result.get("appcontainer") is not True:
            raise AuthorizationError("worker_denied", str(result.get("error", "command rejected")))
        return CommandResult(
            exit_code=result["exit_code"], stdout=result["stdout"], stderr=result["stderr"]
        )
