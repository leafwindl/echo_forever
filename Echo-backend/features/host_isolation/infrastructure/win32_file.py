"""Handle-bound file identity and final commit primitives for Windows.

Approvals bind the checked file object (volume serial + file index) and the
commit operates on that same exclusive handle.  There is no path re-open
between verification and the commit: delete is requested on the checked handle
and overwrite renames that handle to a private backup before creating the new
target with O_EXCL.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import hashlib
import os

from features.host_isolation.domain.policy import AuthorizationError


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


class _FILE_RENAME_INFO(ctypes.Structure):
    _fields_ = [
        ("Flags", w.DWORD),
        ("RootDirectory", w.HANDLE),
        ("FileNameLength", w.DWORD),
        ("FileName", w.WCHAR * 1),
    ]


def _kernel32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    k.CreateFileW.restype = w.HANDLE
    k.GetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION)]
    k.GetFileInformationByHandle.restype = w.BOOL
    k.GetFinalPathNameByHandleW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
    k.GetFinalPathNameByHandleW.restype = w.DWORD
    k.SetFileInformationByHandle.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k.SetFileInformationByHandle.restype = w.BOOL
    return k


def _final_path(k, handle) -> str:
    size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        needed = k.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if needed == 0:
            raise AuthorizationError("source_open_failed", "opened file path cannot be resolved")
        if needed < size:
            break
        size = needed + 1
    raw = buffer.value
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    return os.path.normcase(os.path.normpath(raw))


def _identity(info: _BY_HANDLE_FILE_INFORMATION) -> str:
    index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    return f"{int(info.dwVolumeSerialNumber)}:{index}"


def _open_verified(path: str, allowed_root: str, expected_target: str, *, share: int, delete_access: bool):
    import msvcrt

    k = _kernel32()
    access = 0x80000000 | (0x00010000 if delete_access else 0)
    handle = k.CreateFileW(
        str(path), access, share, None, 3, 0x00200000, None,
    )
    if not handle or handle == w.HANDLE(-1).value:
        err = ctypes.get_last_error()
        raise AuthorizationError(
            "source_open_failed",
            f"authorized file cannot be opened exclusively (error={err})",
        )
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not k.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise AuthorizationError("source_open_failed", "authorized file cannot be inspected")
        if info.dwFileAttributes & 0x400:
            raise AuthorizationError("reparse_point_rejected", "links are not allowed")
        if info.dwFileAttributes & 0x10:
            raise AuthorizationError("not_a_file", "only regular files may be committed")
        if info.nNumberOfLinks > 1:
            raise AuthorizationError("hard_link_rejected", "hard-linked files are not allowed")
        final_path = _final_path(k, handle)
        root_norm = os.path.normcase(os.path.normpath(allowed_root))
        try:
            inside = os.path.commonpath([root_norm, final_path]) == root_norm
        except ValueError:
            inside = False
        if not inside:
            raise AuthorizationError("outside_allowed_root", "file is outside the authorized root")
        if final_path != os.path.normcase(os.path.normpath(expected_target)):
            raise AuthorizationError("target_changed", "file object does not match the approved target")
        return k, handle, info, msvcrt
    except Exception:
        k.CloseHandle(handle)
        raise


def approval_identity(path: str, allowed_root: str, expected_target: str) -> str:
    """Return the stable object identity used inside a single-use approval."""
    k, handle, info, _ = _open_verified(
        path, allowed_root, expected_target, share=0x00000007, delete_access=False,
    )
    try:
        return _identity(info)
    finally:
        k.CloseHandle(handle)


class PinnedFile:
    """Exclusive read handle whose identity is verified and reused for commit."""

    def __init__(self, k, handle, info, msvcrt) -> None:
        self._k = k
        self._win_handle = handle
        self._info = info
        self._identity_value = _identity(info)
        self._osfd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY | getattr(os, "O_BINARY", 0))
        if self._osfd < 0:
            k.CloseHandle(handle)
            raise AuthorizationError("source_open_failed", "file handle cannot be wrapped")
        self._closed = False

    @classmethod
    def open(cls, path: str, allowed_root: str, expected_target: str) -> "PinnedFile":
        # FILE_SHARE_READ only: no writer, deleter or renamer can acquire the
        # target while this handle is pinned.
        k, handle, info, msvcrt = _open_verified(
            path, allowed_root, expected_target, share=0x00000001, delete_access=True,
        )
        return cls(k, handle, info, msvcrt)

    @property
    def identity(self) -> str:
        return self._identity_value

    @property
    def size(self) -> int:
        return (int(self._info.nFileSizeHigh) << 32) | int(self._info.nFileSizeLow)

    def sha256(self) -> str:
        digest = hashlib.sha256()
        os.lseek(self._osfd, 0, os.SEEK_SET)
        with open(self._osfd, "rb", closefd=False) as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def rename_to(self, new_path: str) -> None:
        target = new_path if new_path.startswith("\\\\?\\") else "\\\\?\\" + os.path.abspath(new_path)
        encoded = target.encode("utf-16-le")
        offset = _FILE_RENAME_INFO.FileName.offset
        buffer = ctypes.create_string_buffer(offset + len(encoded) + 2)
        header = ctypes.cast(buffer, ctypes.POINTER(_FILE_RENAME_INFO)).contents
        header.Flags = 0  # never replace an existing path
        header.RootDirectory = None
        header.FileNameLength = len(encoded)
        ctypes.memmove(ctypes.addressof(buffer) + offset, encoded, len(encoded))
        if not self._k.SetFileInformationByHandle(
            self._win_handle, 3, buffer, offset + len(encoded),
        ):
            err = ctypes.get_last_error()
            raise AuthorizationError("commit_failure", f"handle-bound rename failed (error={err})")

    def delete_on_close(self) -> None:
        flags = w.DWORD(0x13)  # DELETE | POSIX_SEMANTICS | IGNORE_READONLY_ATTRIBUTE
        if self._k.SetFileInformationByHandle(
            self._win_handle, 21, ctypes.byref(flags), ctypes.sizeof(flags),
        ):
            return
        legacy = w.BOOL(1)
        if not self._k.SetFileInformationByHandle(
            self._win_handle, 4, ctypes.byref(legacy), ctypes.sizeof(legacy),
        ):
            err = ctypes.get_last_error()
            raise AuthorizationError("commit_failure", f"handle-bound delete failed (error={err})")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                os.close(self._osfd)
            except OSError:
                pass

    def __enter__(self) -> "PinnedFile":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class WindowsFileCommit:
    """Adapter implementing the broker's file-commit port with Win32 handles."""

    def approval_identity(self, path: str, allowed_root: str, expected_target: str) -> str:
        return approval_identity(path, allowed_root, expected_target)

    def pin(self, path: str, allowed_root: str, expected_target: str) -> PinnedFile:
        return PinnedFile.open(path, allowed_root, expected_target)
