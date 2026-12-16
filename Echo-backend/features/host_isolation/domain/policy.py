"""Pure authorization policy for the host isolation boundary.

The broker is the only component that may create grants.  A grant binds the
authenticated principal, a single operation and one normalized target path.
"""
from __future__ import annotations

import hashlib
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


class OperationType(StrEnum):
    READ_FILE = "read_file"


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
    max_uses: int = 1
    consumed_at: float | None = None
    revoked: bool = False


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


def parameters_digest(operation: str, target: str) -> str:
    return hashlib.sha256(f"{operation}\x00{target}".encode("utf-8")).hexdigest()
