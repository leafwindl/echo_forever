"""Authorization broker for isolated host operations.

Every concrete worker invocation must flow through ``read_file`` (or the
grant API): the broker authenticates the principal, scopes the target, issues
a single-use grant, consumes it atomically and only then asks the isolated
worker port to execute.
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from features.host_isolation.domain.policy import (
    AuditEvent,
    AuthorizationError,
    AuthorizationRequest,
    Grant,
    OperationType,
    Principal,
    canonicalize_target,
    parameters_digest,
    target_within_account_scopes,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IsolatedReadRequest:
    """Staging view handed to an isolated worker (never the original path)."""

    staging_root: str
    relative_path: str
    max_bytes: int
    nonce: str
    expires_at: float


class IsolatedReadPort(Protocol):
    def read(self, request: IsolatedReadRequest) -> bytes: ...


class AuthorizationBroker:
    def __init__(
        self,
        allowed_root: str,
        worker: IsolatedReadPort,
        *,
        account_scopes: Mapping[str, Sequence[str]],
        grant_ttl_seconds: float = 30.0,
        max_file_bytes: int = 4 * 1024 * 1024,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._root = allowed_root
        self._account_scopes = {
            user_id: tuple(scopes) for user_id, scopes in account_scopes.items()
        }
        self._worker = worker
        self._ttl = grant_ttl_seconds
        self._max_bytes = max_file_bytes
        self._clock = clock
        self._lock = threading.Lock()
        self._grants: dict[str, Grant] = {}
        self._audit: list[AuditEvent] = []

    @property
    def audit_events(self) -> tuple[AuditEvent, ...]:
        with self._lock:
            return tuple(self._audit)

    def _record(self, action: str, user_id: str, target: str, allowed: bool, reason: str) -> None:
        event = AuditEvent(action, user_id, target, allowed, reason, self._clock())
        with self._lock:
            self._audit.append(event)
        log = logger.info if allowed else logger.warning
        log("host_isolation.%s user=%s target=%s allowed=%s reason=%s", action, user_id, target, allowed, reason)

    def issue_grant(self, principal: Principal, request: AuthorizationRequest) -> Grant:
        if not principal.authenticated or not principal.user_id:
            self._record("grant", principal.user_id, request.target, False, "unauthenticated")
            raise AuthorizationError("unauthenticated", "principal is not authenticated")
        if request.user_id != principal.user_id:
            self._record("grant", principal.user_id, request.target, False, "principal_mismatch")
            raise AuthorizationError("principal_mismatch", "request user does not match principal")
        if request.operation not in (OperationType.READ_FILE,):
            self._record("grant", principal.user_id, request.target, False, "unsupported_operation")
            raise AuthorizationError("unsupported_operation", "operation is not authorized")
        user_scopes = self._account_scopes.get(principal.user_id, ())
        if not user_scopes:
            self._record("grant", principal.user_id, request.target, False, "account_not_authorized")
            raise AuthorizationError(
                "account_not_authorized",
                "account is not authorized for host file reads",
            )
        try:
            canonical = canonicalize_target(self._root, request.target)
        except AuthorizationError as exc:
            self._record("grant", principal.user_id, request.target, False, exc.code)
            raise
        if not target_within_account_scopes(self._root, canonical, user_scopes):
            self._record("grant", principal.user_id, request.target, False, "outside_account_scope")
            raise AuthorizationError(
                "outside_account_scope",
                "target is outside this account's authorized scope",
            )
        if parameters_digest(request.operation, canonical) != request.parameters_digest and request.parameters_digest:
            self._record("grant", principal.user_id, request.target, False, "parameter_mismatch")
            raise AuthorizationError("parameter_mismatch", "parameters digest does not match")
        now = self._clock()
        try:
            resolved_root = str(Path(self._root).resolve(strict=True))
        except OSError as exc:
            self._record("grant", principal.user_id, request.target, False, "allowed_root_unavailable")
            raise AuthorizationError("allowed_root_unavailable", "allowed root is unavailable") from exc
        grant = Grant(
            grant_id=secrets.token_urlsafe(24),
            user_id=principal.user_id,
            conversation_id=request.conversation_id,
            operation=request.operation,
            canonical_target=canonical,
            parameters_digest=parameters_digest(request.operation, canonical),
            issued_at=now,
            expires_at=now + self._ttl,
            allowed_root=resolved_root,
        )
        with self._lock:
            self._grants[grant.grant_id] = grant
        self._record("grant", principal.user_id, canonical, True, "issued")
        return grant

    def consume_grant(self, grant_id: str) -> Grant:
        now = self._clock()
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is None:
                raise AuthorizationError("unknown_or_replayed", "grant does not exist or was already used")
            if grant.revoked:
                raise AuthorizationError("revoked", "grant was revoked")
            if grant.consumed_at is not None or grant.max_uses <= 0:
                raise AuthorizationError("replayed", "grant was already consumed")
            if now > grant.expires_at:
                raise AuthorizationError("expired", "grant expired")
            grant.consumed_at = now
            grant.max_uses -= 1
            return grant

    def revoke(self, grant_id: str) -> None:
        with self._lock:
            grant = self._grants.get(grant_id)
            if grant is not None:
                grant.revoked = True

    def read_file(self, principal: Principal, target: str, *, conversation_id: str = "") -> bytes:
        """Authorize and read one file through the isolated worker."""
        request = AuthorizationRequest(
            user_id=principal.user_id,
            conversation_id=conversation_id,
            operation=OperationType.READ_FILE,
            target=target,
        )
        try:
            grant = self.issue_grant(principal, request)
        except AuthorizationError:
            raise
        try:
            grant = self.consume_grant(grant.grant_id)
        except AuthorizationError as exc:
            self._record("read_file", principal.user_id, target, False, exc.code)
            raise
        try:
            data = self._dispatch(grant)
        except AuthorizationError as exc:
            self._record("read_file", principal.user_id, grant.canonical_target, False, exc.code)
            raise
        except Exception as exc:  # worker failures must be visible and closed
            self._record("read_file", principal.user_id, grant.canonical_target, False, "worker_failure")
            raise AuthorizationError("worker_failure", f"isolated worker failed: {exc}") from exc
        self._record("read_file", principal.user_id, grant.canonical_target, True, "executed")
        return data

    def _dispatch(self, grant: Grant) -> bytes:
        # Separate hook keeps grant consumption strictly before any staging
        # and worker execution; tests can observe zero worker calls on denial.
        return self._execute_with_worker(grant)

    def _execute_with_worker(self, grant: Grant) -> bytes:
        worker = self._worker
        if hasattr(worker, "read_for_grant"):
            return worker.read_for_grant(
                grant,
                max_bytes=self._max_bytes,
            )
        return worker.read(
            IsolatedReadRequest(
                staging_root="",
                relative_path=grant.canonical_target,
                max_bytes=self._max_bytes,
                nonce=grant.grant_id,
                expires_at=grant.expires_at,
            )
        )
