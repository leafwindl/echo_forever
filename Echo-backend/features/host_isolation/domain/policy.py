"""Pure authorization policy for the host isolation boundary.

The broker is the only component that may create grants.  A grant binds the
authenticated principal, a single operation and one normalized target path.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class AuthorizationError(PermissionError):
    """Raised when a principal or request is not authorized."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


HOST_TRANSACTION_DIR_NAME = ".echo-host-isolation-tx"


def is_reserved_transaction_path(root: str, target: str) -> bool:
    """Return whether *target* is service-owned recovery material.

    The recovery directory is reserved at every depth under the configured
    host root. Regular file APIs must never read, approve or mutate it; only
    the commit service may create, verify or clean transaction artifacts.
    """
    try:
        root_norm = os.path.normcase(os.path.normpath(str(Path(root).resolve(strict=True))))
        target_norm = os.path.normcase(os.path.normpath(target))
        relative = os.path.relpath(target_norm, root_norm)
        if relative == ".." or relative.startswith(".." + os.sep) or os.path.isabs(relative):
            return True
    except (OSError, ValueError):
        return True
    reserved = HOST_TRANSACTION_DIR_NAME.casefold()
    return any(part.casefold() == reserved for part in Path(relative).parts)


class OperationType(StrEnum):
    READ_FILE = "read_file"
    CREATE_FILE = "create_file"
    OVERWRITE_FILE = "overwrite_file"
    DELETE_FILE = "delete_file"
    RUN_COMMAND = "run_command"


@dataclass(frozen=True)
class Principal:
    """Identity taken from the authenticated connection, never model output."""

    user_id: str
    session_id: str
    authenticated: bool = True


@dataclass(frozen=True)
class AuthorizationRequest:
    user_id: str
    conversation_id: str
    operation: OperationType
    target: str
    parameters_digest: str = ""
    payload_digest: str = ""


@dataclass
class Grant:
    grant_id: str
    user_id: str
    conversation_id: str
    operation: OperationType
    canonical_target: str
    parameters_digest: str
    issued_at: float
    expires_at: float
    allowed_root: str = ""
    max_uses: int = 1
    consumed_at: float | None = None
    revoked: bool = False
    payload_digest: str = ""
    max_bytes: int = 0


@dataclass(frozen=True)
class AuditEvent:
    action: str
    user_id: str
    target: str
    allowed: bool
    reason: str
    timestamp: float = field(default_factory=time.time)


def _is_reparse_point(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    attributes = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse) or stat.S_ISLNK(info.st_mode)


def canonicalize_target(root: str, target: str) -> str:
    """Return the real target path inside *root* or raise AuthorizationError.

    Every existing component between the allowed root and the target is
    checked for symlinks / junctions.  The broker never follows a link.
    """
    if not target or "\x00" in target:
        raise AuthorizationError("invalid_target", "target is empty or malformed")
    root_path = Path(root).resolve(strict=True)
    candidate = Path(target)
    if not candidate.is_absolute():
        candidate = root_path / candidate
    # Reject explicit traversal segments even if they would normalize inside.
    if any(part == ".." for part in candidate.parts):
        raise AuthorizationError("path_traversal", "parent traversal is forbidden")
    lexical = Path(os.path.abspath(str(candidate)))
    try:
        lexical.relative_to(Path(os.path.abspath(str(root_path))))
    except ValueError:
        raise AuthorizationError("outside_allowed_root", "target escapes allowed root")
    # Walk from the root down to the target and reject links before resolving.
    relative = lexical.relative_to(Path(os.path.abspath(str(root_path))))
    current = Path(os.path.abspath(str(root_path)))
    for part in relative.parts:
        current = current / part
        if _is_reparse_point(current):
            raise AuthorizationError("reparse_point_rejected", "links are not allowed under allowed root")
    resolved = lexical.resolve(strict=True)
    try:
        resolved.relative_to(root_path)
    except ValueError:
        raise AuthorizationError("outside_allowed_root", "resolved target escapes allowed root")
    if not resolved.is_file():
        raise AuthorizationError("not_a_file", "only regular files may be read")
    # A hard link is another path to the same file; an authorized read must
    # not silently expose content outside the allowed root through it.
    try:
        link_count = getattr(os.stat(resolved), "st_nlink", 1)
    except OSError as exc:
        raise AuthorizationError("not_a_file", "target cannot be inspected") from exc
    if link_count > 1:
        raise AuthorizationError("hard_link_rejected", "hard-linked files are not allowed")
    return str(resolved)


def parse_account_scopes(raw: str) -> dict[str, tuple[str, ...]]:
    """Parse the per-account scope ACL (JSON: {user_id: [relative_path, ...]}).

    Empty configuration grants nobody access. Paths are relative to the
    configured allowed root; absolute paths and traversal are rejected.
    """
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise AuthorizationError("host_isolation_config_invalid", "account scope ACL is not valid JSON") from exc
    if not isinstance(value, dict):
        raise AuthorizationError("host_isolation_config_invalid", "account scope ACL must be an object")
    scopes: dict[str, tuple[str, ...]] = {}
    for user_id, entries in value.items():
        if not isinstance(user_id, str) or not user_id.strip():
            raise AuthorizationError("host_isolation_config_invalid", "account id must be a non-empty string")
        if not isinstance(entries, list) or not entries:
            raise AuthorizationError("host_isolation_config_invalid", "account scopes must be a non-empty list")
        cleaned: list[str] = []
        for entry in entries:
            if not isinstance(entry, str) or not entry.strip() or "\x00" in entry:
                raise AuthorizationError("host_isolation_config_invalid", "scope path is malformed")
            normalized = entry.strip().replace("\\", "/")
            if normalized.startswith("/") or ":" in normalized:
                raise AuthorizationError("host_isolation_config_invalid", "scope path must be relative")
            parts = normalized.split("/")
            if any(part == ".." for part in parts):
                raise AuthorizationError("host_isolation_config_invalid", "scope path traversal is forbidden")
            parts = [part for part in parts if part not in ("", ".")]
            cleaned.append("/".join(parts) or ".")
        scopes[user_id.strip()] = tuple(dict.fromkeys(cleaned))
    return scopes


def _scope_parts(scope: str) -> tuple[str, ...]:
    if not isinstance(scope, str) or not scope.strip() or "\x00" in scope:
        raise AuthorizationError("invalid_scope", "account scope is malformed")
    normalized = scope.strip().replace("\\", "/")
    if normalized.startswith("/") or ":" in normalized:
        raise AuthorizationError("invalid_scope", "account scope must be relative")
    parts = normalized.split("/")
    if any(part == ".." for part in parts):
        raise AuthorizationError("invalid_scope", "account scope traversal is forbidden")
    return tuple(part for part in parts if part not in ("", "."))


def resolve_account_scope(root: str, scope: str) -> str:
    """Return the verified physical directory for one configured account scope.

    Never calls ``resolve()`` on the scope path: a Junction or symlink anywhere
    between the configured root and the scope directory is rejected, so one
    account cannot inherit another account's directory by reparse point.
    """
    try:
        root_path = Path(root).resolve(strict=True)
    except OSError as exc:
        raise AuthorizationError("allowed_root_unavailable", "allowed root is unavailable") from exc
    current = root_path
    for part in _scope_parts(scope):
        current = current / part
        try:
            info = os.lstat(current)
        except OSError as exc:
            raise AuthorizationError("scope_unavailable", "account scope directory is unavailable") from exc
        attributes = getattr(info, "st_file_attributes", 0)
        reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if (attributes & reparse) or stat.S_ISLNK(info.st_mode):
            raise AuthorizationError(
                "scope_reparse_point_rejected",
                "account scope path contains a reparse point",
            )
        if not stat.S_ISDIR(info.st_mode):
            raise AuthorizationError("scope_not_directory", "account scope must be a directory")
    try:
        current.relative_to(root_path)
    except ValueError as exc:
        raise AuthorizationError("invalid_scope", "account scope escapes allowed root") from exc
    return str(current)


def match_account_scope(
    root: str,
    canonical_target: str,
    scopes: tuple[str, ...],
) -> str | None:
    """Return the verified account scope directory containing canonical_target."""
    if not scopes:
        return None
    try:
        root_resolved = os.path.normcase(os.path.normpath(str(Path(root).resolve(strict=True))))
    except OSError:
        return None
    target_norm = os.path.normcase(os.path.normpath(canonical_target))
    for scope in scopes:
        try:
            scope_path = resolve_account_scope(root, scope)
        except AuthorizationError as exc:
            if exc.code == "scope_unavailable":
                continue
            raise
        scope_norm = os.path.normcase(os.path.normpath(scope_path))
        try:
            if os.path.commonpath([root_resolved, scope_norm]) != root_resolved:
                continue
            if os.path.commonpath([scope_norm, target_norm]) == scope_norm:
                return scope_path
        except ValueError:
            continue
    return None


def target_within_account_scopes(
    root: str,
    canonical_target: str,
    scopes: tuple[str, ...],
) -> bool:
    """Compatibility wrapper; raises on invalid scopes and returns bool match."""
    return match_account_scope(root, canonical_target, scopes) is not None


def parameters_digest(operation: str, target: str) -> str:
    return hashlib.sha256(f"{operation}\x00{target}".encode("utf-8")).hexdigest()


def operation_digest(operation: str, target: str, payload_digest: str = "") -> str:
    """Bind the operation, canonical target and any payload/precondition digest."""
    if not payload_digest:
        return parameters_digest(operation, target)
    return hashlib.sha256(
        f"{operation}\x00{target}\x00{payload_digest}".encode("utf-8")
    ).hexdigest()


def canonicalize_destination(root: str, target: str) -> str:
    """Return a verified *non-existing* file path under an authorized scope.

    Used by only-create commits. The parent must exist as a real directory and
    no component may be a reparse point; the destination itself must not exist
    (not even as a dangling link), otherwise creation is refused.
    """
    if not target or "\x00" in target:
        raise AuthorizationError("invalid_target", "target is empty or malformed")
    root_path = Path(root).resolve(strict=True)
    candidate = Path(target)
    if not candidate.is_absolute():
        candidate = root_path / candidate
    if any(part == ".." for part in candidate.parts):
        raise AuthorizationError("path_traversal", "parent traversal is forbidden")
    lexical = Path(os.path.abspath(str(candidate)))
    try:
        relative = lexical.relative_to(Path(os.path.abspath(str(root_path))))
    except ValueError:
        raise AuthorizationError("outside_allowed_root", "target escapes allowed root")
    if not relative.parts:
        raise AuthorizationError("invalid_target", "destination must name a file")
    current = Path(os.path.abspath(str(root_path)))
    for part in relative.parts[:-1]:
        current = current / part
        if _is_reparse_point(current):
            raise AuthorizationError("reparse_point_rejected", "links are not allowed under allowed root")
        if not current.is_dir():
            raise AuthorizationError("parent_unavailable", "destination parent directory is unavailable")
    destination = current / relative.parts[-1]
    if _is_reparse_point(destination) or os.path.lexists(destination):
        raise AuthorizationError("already_exists", "destination already exists")
    try:
        destination.relative_to(root_path)
    except ValueError:
        raise AuthorizationError("outside_allowed_root", "resolved target escapes allowed root")
    return str(destination)


class CommandPolicy:
    """Program-level command allowlist for the isolated command worker.

    Shells and script hosts are deliberately absent: arguments can never turn
    an allowed program into a shell, downloader, or alias-based bypass.
    """

    ALLOWED: dict[str, tuple[str, ...]] = {
        "whoami.exe": (),
        "hostname.exe": (),
    }

    @classmethod
    def validate(cls, program: str, args: tuple[str, ...] | list[str] = ()) -> str:
        normalized = (program or "").strip().lower()
        if normalized and not normalized.endswith(".exe"):
            normalized += ".exe"
        if normalized not in cls.ALLOWED:
            raise AuthorizationError("command_not_allowed", "program is not in the command allowlist")
        allowed_args = cls.ALLOWED[normalized]
        normalized_args = tuple(args)
        if normalized_args != allowed_args:
            raise AuthorizationError("command_arguments_not_allowed", "arguments are not allowed for this program")
        if any(any(ch in arg for ch in "&|;><`$()'\"" + "\r\n\x00") for arg in normalized_args):
            raise AuthorizationError("command_arguments_not_allowed", "arguments contain shell metacharacters")
        return normalized
