"""Handle-bound file identity and recoverable in-place commits for Windows.

Approvals bind both the checked file object and its parent directory object.
Overwrite pins the target exclusively (share-read only) and opens every
directory from the allowed root down to the parent without delete sharing, so
neither the target nor its parent chain can be renamed or swapped during the
commit. The final write is performed through the pinned target handle itself;
no path is re-resolved for the critical operation.

Before touching the target, a complete old copy, a complete new copy and a
JSON manifest are durably written under a service-managed transaction
directory (``<allowed_root>/.echo-host-isolation-tx/<txn>/``). If the process
or the write fails midway, startup recovery restores the complete old content
only when the manifest, artifact hashes, target identity and configured write
scope all verify. Anything unverifiable -- including legacy files in user
directories -- is left untouched.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import hashlib
import json
import logging
import os
import re
import secrets
import stat

from features.host_isolation.domain.policy import (
    HOST_TRANSACTION_DIR_NAME,
    AuthorizationError,
    is_reserved_transaction_path,
)

logger = logging.getLogger(__name__)

_TX_DIR_NAME = HOST_TRANSACTION_DIR_NAME
_TX_MAGIC = "echo-host-isolation-tx/v1"
_TX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_INVALID_HANDLE = w.HANDLE(-1).value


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
    k.FlushFileBuffers.argtypes = [w.HANDLE]
    k.FlushFileBuffers.restype = w.BOOL
    k.CloseHandle.argtypes = [w.HANDLE]
    k.CloseHandle.restype = w.BOOL
    return k


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _valid_handle(handle) -> bool:
    return bool(handle) and handle != _INVALID_HANDLE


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
    return _norm(raw)


def _identity(info: _BY_HANDLE_FILE_INFORMATION) -> str:
    index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
    return f"{int(info.dwVolumeSerialNumber)}:{index}"


def _open_verified(
    path: str,
    allowed_root: str,
    expected_target: str,
    *,
    share: int,
    delete_access: bool,
    write_access: bool = False,
):
    import msvcrt

    k = _kernel32()
    access = 0x80000000
    if write_access:
        access |= 0x40000000
    if delete_access:
        access |= 0x00010000
    handle = k.CreateFileW(str(path), access, share, None, 3, 0x00200000, None)
    if not _valid_handle(handle):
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
        root_norm = _norm(allowed_root)
        try:
            inside = os.path.commonpath([root_norm, final_path]) == root_norm
        except ValueError:
            inside = False
        if not inside:
            raise AuthorizationError("outside_allowed_root", "file is outside the authorized root")
        if final_path != _norm(expected_target):
            raise AuthorizationError("target_changed", "file object does not match the approved target")
        if is_reserved_transaction_path(allowed_root, final_path):
            raise AuthorizationError(
                "reserved_transaction_path",
                "transaction recovery material is reserved for the commit service",
            )
        return k, handle, info, msvcrt
    except Exception:
        k.CloseHandle(handle)
        raise


def _open_directory(k, path: str, share: int):
    handle = k.CreateFileW(str(path), 0x80000000, share, None, 3, 0x02000000, None)
    if not _valid_handle(handle):
        err = ctypes.get_last_error()
        raise AuthorizationError(
            "source_open_failed",
            f"authorized directory cannot be opened (error={err})",
        )
    try:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not k.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise AuthorizationError("source_open_failed", "authorized directory cannot be inspected")
        attrs = int(info.dwFileAttributes)
        if attrs & 0x400:
            raise AuthorizationError("reparse_point_rejected", "links are not allowed")
        if not attrs & 0x10:
            raise AuthorizationError("not_a_directory", "parent path must be a directory")
        if _final_path(k, handle) != _norm(path):
            raise AuthorizationError("target_changed", "directory does not match the approved parent")
        return handle, info
    except Exception:
        k.CloseHandle(handle)
        raise


def _close_dir_handles(k, entries) -> None:
    for entry in entries:
        try:
            k.CloseHandle(entry[0])
        except Exception:
            pass


def _pin_directory_chain(k, allowed_root: str, expected_target: str):
    root_abs = os.path.abspath(allowed_root)
    target_abs = os.path.normpath(os.path.abspath(expected_target))
    parent = os.path.dirname(target_abs)
    root_norm = _norm(root_abs)
    parent_norm = _norm(parent)
    try:
        inside = os.path.commonpath([root_norm, parent_norm]) == root_norm
    except ValueError:
        inside = False
    if not inside:
        raise AuthorizationError("outside_allowed_root", "parent directory is outside the authorized root")
    rel = os.path.relpath(parent, root_abs)
    chain = []
    current = root_abs
    if rel == ".":
        chain.append(current)
    elif rel.startswith("..") or os.path.isabs(rel):
        raise AuthorizationError("outside_allowed_root", "parent directory is outside the authorized root")
    else:
        for part in rel.split(os.sep):
            current = os.path.join(current, part)
            chain.append(current)
    handles = []
    try:
        for directory in chain:
            # FILE_SHARE_READ | FILE_SHARE_WRITE (no DELETE) blocks renaming or
            # deleting this directory while the commit is in flight.
            handle, info = _open_directory(k, directory, 0x00000003)
            handles.append((handle, _identity(info), _norm(directory)))
        return handles
    except Exception:
        _close_dir_handles(k, handles)
        raise


def approval_identity(path: str, allowed_root: str, expected_target: str) -> str:
    """Return the stable file + parent-directory identity used in an approval."""
    k, handle, info, _ = _open_verified(
        path, allowed_root, expected_target, share=0x00000007, delete_access=False,
    )
    parent = os.path.dirname(os.path.normpath(os.path.abspath(expected_target)))
    try:
        file_identity = _identity(info)
        dir_handle, dir_info = _open_directory(k, parent, 0x00000007)
        try:
            return f"{file_identity}|{_identity(dir_info)}"
        finally:
            k.CloseHandle(dir_handle)
    finally:
        k.CloseHandle(handle)


class PinnedFile:
    """Exclusively pinned file and parent chain whose objects are reused for commit."""

    def __init__(
        self,
        k,
        handle,
        info,
        msvcrt,
        allowed_root: str,
        expected_target: str,
        dir_handles,
        *,
        writable: bool,
    ) -> None:
        self._k = k
        self._win_handle = handle
        self._info = info
        self._file_identity_value = _identity(info)
        self._identity_value = f"{self._file_identity_value}|{dir_handles[-1][1]}"
        self._allowed_root = allowed_root
        self._expected_target = expected_target
        self._dir_handles = dir_handles
        self._closed = False
        try:
            fd = msvcrt.open_osfhandle(
                int(handle),
                (os.O_RDWR if writable else os.O_RDONLY) | getattr(os, "O_BINARY", 0),
            )
        except Exception:
            raise
        if fd < 0:
            raise AuthorizationError("source_open_failed", "file handle cannot be wrapped")
        self._osfd = fd

    @classmethod
    def open(
        cls, path: str, allowed_root: str, expected_target: str, *, writable: bool = False,
    ) -> "PinnedFile":
        k, handle, info, msvcrt = _open_verified(
            path,
            allowed_root,
            expected_target,
            share=0x00000001,
            delete_access=not writable,
            write_access=writable,
        )
        try:
            dir_handles = _pin_directory_chain(k, allowed_root, expected_target)
        except Exception:
            k.CloseHandle(handle)
            raise
        try:
            return cls(
                k, handle, info, msvcrt, allowed_root, expected_target, dir_handles,
                writable=writable,
            )
        except Exception:
            k.CloseHandle(handle)
            _close_dir_handles(k, dir_handles)
            raise

    @property
    def identity(self) -> str:
        return self._identity_value

    @property
    def file_identity(self) -> str:
        return self._file_identity_value

    @property
    def size(self) -> int:
        return (int(self._info.nFileSizeHigh) << 32) | int(self._info.nFileSizeLow)

    def sha256(self) -> str:
        digest = hashlib.sha256()
        os.lseek(self._osfd, 0, os.SEEK_SET)
        while True:
            chunk = os.read(self._osfd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()

    def read_all(self) -> bytes:
        os.lseek(self._osfd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(self._osfd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    def _verify_locks(self) -> None:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not self._k.GetFileInformationByHandle(self._win_handle, ctypes.byref(info)):
            raise AuthorizationError("target_changed", "pinned handle is no longer valid")
        attrs = int(info.dwFileAttributes)
        if attrs & 0x400 or attrs & 0x10 or info.nNumberOfLinks > 1:
            raise AuthorizationError("target_changed", "pinned target attributes changed")
        if _identity(info) != self._file_identity_value:
            raise AuthorizationError("target_changed", "pinned file identity changed")
        for handle, expected_identity, expected_path in self._dir_handles:
            if _final_path(self._k, handle) != expected_path:
                raise AuthorizationError("target_changed", "parent directory path changed")
            dir_info = _BY_HANDLE_FILE_INFORMATION()
            if not self._k.GetFileInformationByHandle(handle, ctypes.byref(dir_info)):
                raise AuthorizationError("target_changed", "pinned parent handle is no longer valid")
            if _identity(dir_info) != expected_identity:
                raise AuthorizationError("target_changed", "parent directory identity changed")
            dattrs = int(dir_info.dwFileAttributes)
            if not dattrs & 0x10 or dattrs & 0x400:
                raise AuthorizationError("target_changed", "parent directory attributes changed")

    def _write_contents(self, data: bytes) -> None:
        os.lseek(self._osfd, 0, os.SEEK_SET)
        offset = 0
        view = memoryview(data)
        while offset < len(data):
            written = os.write(self._osfd, view[offset:])
            if written <= 0:
                raise OSError("short write while committing file")
            offset += written
        os.ftruncate(self._osfd, len(data))
        os.fsync(self._osfd)

    def overwrite_with(self, data: bytes, *, old_sha256: str | None = None) -> None:
        """Overwrite the pinned object in place with a durable recovery bundle."""
        if _pending_transaction_for(self._allowed_root, self._expected_target) is not None:
            raise AuthorizationError(
                "pending_transaction",
                "target has an unresolved recovery transaction",
            )
        old_bytes = self.read_all()
        old_digest = hashlib.sha256(old_bytes).hexdigest()
        if old_sha256 is not None and old_digest != old_sha256.strip().lower():
            raise AuthorizationError("precondition_failed", "existing content changed before commit")
        new_digest = hashlib.sha256(data).hexdigest()
        self._verify_locks()
        try:
            tx_dir = _prepare_transaction(
                self._allowed_root,
                self._expected_target,
                self.identity,
                old_digest,
                new_digest,
                old_bytes,
                data,
            )
        except AuthorizationError:
            raise
        except Exception as exc:
            raise AuthorizationError("commit_failure", f"transaction preparation failed: {exc}") from exc
        try:
            self._verify_locks()
        except Exception:
            _cleanup_tx(tx_dir)
            raise
        try:
            self._write_contents(data)
            if self.sha256() != new_digest:
                raise AuthorizationError("commit_failure", "written content does not match new digest")
        except Exception as exc:
            rolled_back = False
            try:
                self._verify_locks()
                self._write_contents(old_bytes)
                rolled_back = self.sha256() == old_digest
            except Exception:
                rolled_back = False
            if rolled_back:
                _cleanup_tx(tx_dir)
                raise AuthorizationError(
                    "commit_failure", "overwrite failed and original content was restored",
                ) from exc
            raise AuthorizationError(
                "commit_failure", "overwrite failed; recoverable transaction retained",
            ) from exc
        _cleanup_tx(tx_dir)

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
            _close_dir_handles(self._k, self._dir_handles)

    def __enter__(self) -> "PinnedFile":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def _tx_root(allowed_root: str) -> str:
    return os.path.join(os.path.abspath(allowed_root), _TX_DIR_NAME)


def _pending_transaction_for(allowed_root: str, target: str) -> str | None:
    """Return an unresolved service transaction that owns *target*, if any."""
    tx_root = _tx_root(allowed_root)
    if not os.path.lexists(tx_root):
        return None
    if _is_reparse_or_symlink(tx_root) or not os.path.isdir(tx_root):
        raise AuthorizationError("commit_failure", "transaction root is not a regular directory")
    target_norm = _norm(target)
    try:
        entries = list(os.scandir(tx_root))
    except OSError as exc:
        raise AuthorizationError(
            "commit_failure", f"transaction state cannot be inspected: {exc}"
        ) from exc
    for entry in entries:
        if not _TX_ID_RE.fullmatch(entry.name):
            continue
        if _is_reparse_or_symlink(entry.path):
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        manifest_path = os.path.join(entry.path, "manifest.json")
        if _is_reparse_or_symlink(manifest_path):
            continue
        try:
            if os.path.getsize(manifest_path) > 65536:
                continue
            with open(manifest_path, "rb") as handle:
                raw = handle.read(65537)
            if len(raw) > 65536:
                continue
            manifest = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        if manifest.get("magic") != _TX_MAGIC or manifest.get("version") != 1:
            continue
        if manifest.get("txn_id") != entry.name:
            continue
        recorded = manifest.get("target")
        if not isinstance(recorded, str) or not os.path.isabs(recorded):
            continue
        if _norm(recorded) == target_norm:
            return entry.path
    return None


def _is_reparse_or_symlink(path: str) -> bool:
    try:
        lst = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(lst.st_mode):
        return True
    return bool(getattr(lst, "st_file_attributes", 0) & 0x400)


def _ensure_tx_root(root: str) -> str:
    tx_root = _tx_root(root)
    if os.path.lexists(tx_root):
        if _is_reparse_or_symlink(tx_root) or not os.path.isdir(tx_root):
            raise AuthorizationError("commit_failure", "transaction root is not a regular directory")
        return tx_root
    try:
        os.makedirs(tx_root, exist_ok=False)
    except FileExistsError:
        pass
    if _is_reparse_or_symlink(tx_root) or not os.path.isdir(tx_root):
        raise AuthorizationError("commit_failure", "transaction root is not a regular directory")
    return tx_root


def _write_durable_file(path: str, data: bytes) -> None:
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
        0o600,
    )
    try:
        offset = 0
        view = memoryview(data)
        while offset < len(data):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise OSError("short write while preparing transaction")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)


def _flush_directory(path: str) -> None:
    try:
        k = _kernel32()
        handle = k.CreateFileW(str(path), 0x40000000, 0x00000007, None, 3, 0x02000000, None)
        if _valid_handle(handle):
            try:
                k.FlushFileBuffers(handle)
            finally:
                k.CloseHandle(handle)
    except Exception:
        pass


def _prepare_transaction(
    allowed_root: str,
    target: str,
    old_identity: str,
    old_sha: str,
    new_sha: str,
    old_bytes: bytes,
    new_bytes: bytes,
) -> str:
    tx_root = _ensure_tx_root(allowed_root)
    txn_id = secrets.token_hex(16)
    tx_dir = os.path.join(tx_root, txn_id)
    os.mkdir(tx_dir)
    try:
        _write_durable_file(os.path.join(tx_dir, "backup.bin"), old_bytes)
        _write_durable_file(os.path.join(tx_dir, "staging.bin"), new_bytes)
        manifest = {
            "magic": _TX_MAGIC,
            "version": 1,
            "txn_id": txn_id,
            "target": target,
            "old_identity": old_identity,
            "old_sha256": old_sha,
            "new_sha256": new_sha,
        }
        payload = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8")
        temp_manifest = os.path.join(tx_dir, "manifest.json.new")
        _write_durable_file(temp_manifest, payload)
        os.replace(temp_manifest, os.path.join(tx_dir, "manifest.json"))
        _flush_directory(tx_dir)
        return tx_dir
    except Exception:
        _cleanup_tx(tx_dir)
        raise


def _cleanup_tx(tx_dir: str) -> bool:
    for name in ("backup.bin", "staging.bin", "manifest.json.new", "manifest.json"):
        try:
            os.unlink(os.path.join(tx_dir, name))
        except FileNotFoundError:
            continue
        except OSError:
            return False
    try:
        os.rmdir(tx_dir)
        return True
    except OSError:
        return False


def _read_artifact(path: str, expected_sha: str) -> bytes | None:
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_size > 64 * 1024 * 1024:
            return None
        with open(path, "rb") as handle:
            data = handle.read()
        if hashlib.sha256(data).hexdigest() != expected_sha:
            return None
        return data
    except OSError:
        return None


def _artifact_valid(path: str, expected_sha: str) -> bool:
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_size > 64 * 1024 * 1024:
            return False
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest() == expected_sha
    except OSError:
        return False


def _common_prefix_len(left: bytes, right: bytes) -> int:
    limit = min(len(left), len(right))
    index = 0
    while index < limit and left[index] == right[index]:
        index += 1
    return index


def _common_suffix_len(left: bytes, right: bytes) -> int:
    limit = min(len(left), len(right))
    matched = 0
    while matched < limit and left[-1 - matched] == right[-1 - matched]:
        matched += 1
    return matched


def _is_own_partial_state(old: bytes, new: bytes, current: bytes) -> bool:
    """Whether *current* is an attributable mix of this transaction's old/new data.

    A crash during the forward write can leave ``new[:j] + old[j:]``. A failed
    in-place rollback (or a crash during startup recovery) writes old bytes
    over such a prefix and leaves ``old[:k] + new[k:j] + old[j:]``. Anything
    else -- for example a later successful update -- is not ours to overwrite.
    """
    if current == old or current == new:
        return True
    old_len, new_len, cur_len = len(old), len(new), len(current)
    if cur_len > old_len:
        # Forward write beyond the old length: new[:cur_len].
        if cur_len <= new_len and current == new[:cur_len]:
            return True
        # Rollback prefix over a longer new-prefix state: old[:k] + new[k:].
        # That state has exactly the new length; a later, differently sized
        # update must be preserved rather than attributed to this transaction.
        if cur_len != new_len:
            return False
        prefix_old = _common_prefix_len(current, old)
        suffix_new = _common_suffix_len(current, new)
        low = max(0, cur_len - suffix_new)
        high = min(prefix_old, old_len, cur_len)
        return low <= high
    if cur_len < old_len:
        if cur_len == new_len:
            prefix_old = _common_prefix_len(current, old)
            suffix_new = _common_suffix_len(current, new)
            low = max(0, cur_len - suffix_new)
            high = min(prefix_old, cur_len)
            if low <= high:
                return True
        # A rollback that grew a previously truncated-new file to an old prefix.
        return cur_len > new_len and old.startswith(current)
    # cur_len == old_len: forward partial, or rollback prefix over it.
    prefix_new = _common_prefix_len(current, new)
    suffix_old = _common_suffix_len(current, old)
    low = max(0, cur_len - suffix_old)
    high = min(prefix_new, new_len, cur_len)
    if low <= high:
        return True
    prefix_old = _common_prefix_len(current, old)
    j_low = max(0, old_len - suffix_old)
    j_high = min(old_len, new_len)
    if j_low > j_high:
        return False
    suffix_new_prefix = 0
    for j in range(1, j_high + 1):
        if current[j - 1] == new[j - 1]:
            suffix_new_prefix += 1
        else:
            suffix_new_prefix = 0
        if j < j_low:
            continue
        k_min = j - suffix_new_prefix
        k_max = min(j, prefix_old, old_len)
        if k_min <= k_max:
            return True
    return False


def _recover_one_transaction(allowed_root: str, tx_dir: str, write_roots: tuple[str, ...]) -> None:
    manifest_path = os.path.join(tx_dir, "manifest.json")
    if _is_reparse_or_symlink(manifest_path):
        return
    with open(manifest_path, "rb") as handle:
        raw = handle.read(65537)
    if len(raw) > 65536:
        return
    manifest = json.loads(raw.decode("utf-8"))
    if not isinstance(manifest, dict):
        return
    if manifest.get("magic") != _TX_MAGIC or manifest.get("version") != 1:
        return
    txn_id = manifest.get("txn_id")
    target = manifest.get("target")
    old_identity = manifest.get("old_identity")
    old_sha = manifest.get("old_sha256")
    new_sha = manifest.get("new_sha256")
    if not isinstance(txn_id, str) or not _TX_ID_RE.fullmatch(txn_id):
        return
    if txn_id != os.path.basename(tx_dir):
        return
    if not isinstance(target, str) or not os.path.isabs(target):
        return
    if not isinstance(old_identity, str) or "|" not in old_identity:
        return
    if not isinstance(old_sha, str) or not _SHA_RE.fullmatch(old_sha):
        return
    if not isinstance(new_sha, str) or not _SHA_RE.fullmatch(new_sha):
        return
    target_norm = _norm(target)
    inside = False
    for write_root in write_roots:
        try:
            if os.path.commonpath([write_root, target_norm]) == write_root:
                inside = True
                break
        except ValueError:
            continue
    if not inside:
        return
    backup_path = os.path.join(tx_dir, "backup.bin")
    staging_path = os.path.join(tx_dir, "staging.bin")
    if _is_reparse_or_symlink(backup_path) or _is_reparse_or_symlink(staging_path):
        return
    backup_bytes = _read_artifact(backup_path, old_sha)
    staging_bytes = _read_artifact(staging_path, new_sha)
    if backup_bytes is None or staging_bytes is None:
        return
    try:
        pinned = PinnedFile.open(target, allowed_root, target, writable=True)
    except AuthorizationError:
        return
    try:
        if pinned.identity != old_identity:
            return
        current_bytes = pinned.read_all()
        if current_bytes == backup_bytes or current_bytes == staging_bytes:
            _cleanup_tx(tx_dir)
            return
        if not _is_own_partial_state(backup_bytes, staging_bytes, current_bytes):
            logger.warning(
                "host_isolation.transaction_recovery_preserved target=%s txn=%s",
                target,
                txn_id,
            )
            return
        pinned._verify_locks()
        pinned._write_contents(backup_bytes)
        if pinned.sha256() == old_sha:
            _cleanup_tx(tx_dir)
    except Exception:
        return
    finally:
        pinned.close()


def recover_transactions(allowed_root: str, write_roots) -> None:
    """Recover only verifiable service transactions; never scan user files by name."""
    root = os.path.abspath(allowed_root)
    tx_root = _tx_root(root)
    if not os.path.lexists(tx_root):
        return
    if _is_reparse_or_symlink(tx_root) or not os.path.isdir(tx_root):
        return
    roots = tuple(_norm(os.path.abspath(item)) for item in write_roots)
    if not roots:
        return
    with os.scandir(tx_root) as entries:
        for entry in entries:
            if not _TX_ID_RE.fullmatch(entry.name):
                continue
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if _is_reparse_or_symlink(entry.path):
                    continue
                _recover_one_transaction(root, entry.path, roots)
            except Exception as exc:
                logger.warning("host_isolation.transaction_recovery_failed error=%s", exc)


class WindowsFileCommit:
    """Adapter implementing the broker's file-commit port with Win32 handles."""

    def approval_identity(self, path: str, allowed_root: str, expected_target: str) -> str:
        return approval_identity(path, allowed_root, expected_target)

    def pin(self, path: str, allowed_root: str, expected_target: str) -> PinnedFile:
        return PinnedFile.open(path, allowed_root, expected_target, writable=False)

    def pin_for_overwrite(self, path: str, allowed_root: str, expected_target: str) -> PinnedFile:
        return PinnedFile.open(path, allowed_root, expected_target, writable=True)

    def recover_transactions(self, allowed_root: str, write_roots) -> None:
        recover_transactions(allowed_root, write_roots)

    def assert_no_pending_transaction(self, target: str, allowed_root: str) -> None:
        if _pending_transaction_for(allowed_root, target) is not None:
            raise AuthorizationError(
                "pending_transaction",
                "target has an unresolved recovery transaction",
            )
