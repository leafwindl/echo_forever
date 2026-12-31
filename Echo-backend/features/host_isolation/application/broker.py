"""Authorization broker for isolated host operations.

Every concrete worker invocation must flow through ``read_file`` (or the
grant API): the broker authenticates the principal, scopes the target, issues
a single-use grant, consumes it atomically and only then asks the isolated
worker port to execute.
"""
from __future__ import annotations

import logging
import hashlib
import os
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Callable, Protocol

from features.host_isolation.domain.policy import (
    AuditEvent,
    AuthorizationError,
    AuthorizationRequest,
    Grant,
    OperationType,
    Principal,
    CommandPolicy,
    canonicalize_destination,
    canonicalize_target,
    is_reserved_transaction_path,
    match_account_scope,
    operation_digest,
    resolve_account_scope,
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


@dataclass(frozen=True)
class CommandResult:
    exit_code: int
    stdout: str
    stderr: str


class IsolatedCommandPort(Protocol):
    def run(self, program: str, args: tuple[str, ...], *, grant: Grant) -> CommandResult: ...


class AuthorizationBroker:
    def __init__(
        self,
        allowed_root: str,
        worker: IsolatedReadPort,
        *,
        account_scopes: Mapping[str, Sequence[str]],
        write_scopes: Mapping[str, Sequence[str]] | None = None,
        grant_ttl_seconds: float = 30.0,
        max_file_bytes: int = 4 * 1024 * 1024,
        clock: Callable[[], float] = time.time,
        command_worker: IsolatedCommandPort | None = None,
        file_commit: object | None = None,
    ) -> None:
        self._root = allowed_root
        self._account_scopes = {
            user_id: tuple(scopes) for user_id, scopes in account_scopes.items()
        }
        self._write_scopes = {
            user_id: tuple(scopes)
            for user_id, scopes in (write_scopes or {}).items()
        }
        self._worker = worker
        self._ttl = grant_ttl_seconds
        self._max_bytes = max_file_bytes
        self._clock = clock
        self._command_worker = command_worker
        if file_commit is None:
            from features.host_isolation.infrastructure.win32_file import WindowsFileCommit

            file_commit = WindowsFileCommit()
        self._file_commit = file_commit
        recover_transactions = getattr(file_commit, "recover_transactions", None)
        if callable(recover_transactions):
            recover_roots = set()
            for scopes in self._write_scopes.values():
                for scope in scopes:
                    try:
                        recover_roots.add(resolve_account_scope(self._root, scope))
                    except AuthorizationError:
                        continue
            try:
                recover_transactions(self._root, tuple(sorted(recover_roots)))
            except Exception as exc:  # recovery must not take down the host app
                logger.warning("host_isolation.transaction_recovery_failed error=%s", exc)
        self._lock = threading.Lock()
        self._fs_lock = threading.Lock()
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
        if request.operation not in (
            OperationType.READ_FILE,
            OperationType.CREATE_FILE,
            OperationType.OVERWRITE_FILE,
            OperationType.DELETE_FILE,
            OperationType.RUN_COMMAND,
        ):
            self._record("grant", principal.user_id, request.target, False, "unsupported_operation")
            raise AuthorizationError("unsupported_operation", "operation is not authorized")
        user_scopes = self._account_scopes.get(principal.user_id, ())
        if not user_scopes:
            self._record("grant", principal.user_id, request.target, False, "account_not_authorized")
            raise AuthorizationError(
                "account_not_authorized",
                "account is not authorized for host operations",
            )
        if request.operation is OperationType.RUN_COMMAND:
            if not self._write_scopes.get(principal.user_id):
                self._record("grant", principal.user_id, request.target, False, "write_not_authorized")
                raise AuthorizationError(
                    "write_not_authorized",
                    "account lacks explicit permission for host commands",
                )
            try:
                canonical = CommandPolicy.validate(request.target)
            except AuthorizationError as exc:
                self._record("grant", principal.user_id, request.target, False, exc.code)
                raise
            allowed_scope_root = ""
        else:
            try:
                if request.operation is OperationType.CREATE_FILE:
                    canonical = canonicalize_destination(self._root, request.target)
                else:
                    canonical = canonicalize_target(self._root, request.target)
            except AuthorizationError as exc:
                self._record("grant", principal.user_id, request.target, False, exc.code)
                raise
            if is_reserved_transaction_path(self._root, canonical):
                self._record("grant", principal.user_id, request.target, False, "reserved_transaction_path")
                raise AuthorizationError(
                    "reserved_transaction_path",
                    "transaction recovery material is reserved for the commit service",
                )
            try:
                allowed_scope_root = match_account_scope(self._root, canonical, user_scopes)
            except AuthorizationError as exc:
                self._record("grant", principal.user_id, request.target, False, exc.code)
                raise
            if allowed_scope_root is None:
                self._record("grant", principal.user_id, request.target, False, "outside_account_scope")
                raise AuthorizationError(
                    "outside_account_scope",
                    "target is outside this account's authorized scope",
                )
            if request.operation in (
                OperationType.CREATE_FILE,
                OperationType.OVERWRITE_FILE,
                OperationType.DELETE_FILE,
            ):
                write_scopes = self._write_scopes.get(principal.user_id, ())
                if not write_scopes:
                    self._record("grant", principal.user_id, request.target, False, "write_not_authorized")
                    raise AuthorizationError(
                        "write_not_authorized",
                        "account lacks explicit permission for host file mutations",
                    )
                if match_account_scope(self._root, canonical, write_scopes) is None:
                    self._record("grant", principal.user_id, request.target, False, "outside_write_scope")
                    raise AuthorizationError(
                        "outside_write_scope",
                        "target is outside this account's explicit write scope",
                    )
        expected_digest = operation_digest(request.operation.value, canonical, request.payload_digest)
        if request.parameters_digest and request.parameters_digest != expected_digest:
            self._record("grant", principal.user_id, request.target, False, "parameter_mismatch")
            raise AuthorizationError("parameter_mismatch", "parameters digest does not match")
        now = self._clock()
        grant = Grant(
            grant_id=secrets.token_urlsafe(24),
            user_id=principal.user_id,
            conversation_id=request.conversation_id,
            operation=request.operation,
            canonical_target=canonical,
            parameters_digest=expected_digest,
            issued_at=now,
            expires_at=now + self._ttl,
            allowed_root=allowed_scope_root,
            payload_digest=request.payload_digest,
            max_bytes=self._max_bytes,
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

    def _consume_approval(
        self,
        principal: Principal,
        approval_id: str,
        operation: OperationType,
        target: str,
        payload_digest: str,
        *,
        max_bytes: int | None = None,
    ) -> Grant:
        """Consume a pre-issued, exact-operation approval atomically.

        The HTTP approval endpoint issues the grant; execution only consumes
        that same server-side identifier and never mints a replacement grant.
        A replay, changed target/parameters, wrong user, expiry or revocation
        is rejected before consumption/dispatch.
        """
        if not principal.authenticated or not principal.user_id:
            raise AuthorizationError("unauthenticated", "principal is not authenticated")
        user_scopes = self._account_scopes.get(principal.user_id, ())
        if not user_scopes:
            raise AuthorizationError("account_not_authorized", "account is not authorized for host operations")
        write_scopes = self._write_scopes.get(principal.user_id, ())
        if not write_scopes:
            raise AuthorizationError("write_not_authorized", "account lacks explicit elevated permission")
        if operation is not OperationType.RUN_COMMAND:
            if match_account_scope(self._root, target, user_scopes) is None:
                raise AuthorizationError("outside_account_scope", "target is outside this account's authorized scope")
            if match_account_scope(self._root, target, write_scopes) is None:
                raise AuthorizationError("outside_write_scope", "target is outside this account's explicit write scope")
        if max_bytes is not None and max_bytes > self._max_bytes:
            raise AuthorizationError("too_large", "payload exceeds the authorized size limit")
        expected = operation_digest(operation.value, target, payload_digest)
        now = self._clock()
        with self._lock:
            grant = self._grants.get(approval_id)
            if grant is None:
                raise AuthorizationError("unknown_or_replayed", "approval does not exist or was already used")
            if grant.user_id != principal.user_id:
                raise AuthorizationError("principal_mismatch", "approval belongs to another user")
            if grant.revoked:
                raise AuthorizationError("revoked", "approval was revoked")
            if grant.consumed_at is not None or grant.max_uses <= 0:
                raise AuthorizationError("replayed", "approval was already consumed")
            if now > grant.expires_at:
                raise AuthorizationError("expired", "approval expired")
            if grant.operation is not operation:
                raise AuthorizationError("operation_mismatch", "approval operation does not match")
            if grant.canonical_target != target:
                raise AuthorizationError("target_mismatch", "approval target does not match")
            if grant.payload_digest != payload_digest or grant.parameters_digest != expected:
                raise AuthorizationError("parameter_mismatch", "approval parameters do not match")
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

    # ------------------------------------------------------------------
    # Controlled file commits and command execution (A12 P1-03)
    # ------------------------------------------------------------------
    def _authorize_and_consume(
        self,
        principal: Principal,
        operation: OperationType,
        target: str,
        *,
        payload_digest: str = "",
        conversation_id: str = "",
        max_bytes: int | None = None,
    ) -> Grant:
        request = AuthorizationRequest(
            user_id=principal.user_id,
            conversation_id=conversation_id,
            operation=operation,
            target=target,
            payload_digest=payload_digest,
        )
        grant = self.issue_grant(principal, request)
        if max_bytes is not None and max_bytes > self._max_bytes:
            self._record(operation.value, principal.user_id, grant.canonical_target, False, "too_large")
            raise AuthorizationError("too_large", "payload exceeds the authorized size limit")
        return self.consume_grant(grant.grant_id)

    @staticmethod
    def _verify_grant(grant: Grant, operation: OperationType, root: str) -> str:
        if grant.operation is not operation:
            raise AuthorizationError("operation_mismatch", "grant operation does not match")
        if grant.consumed_at is None or grant.max_uses != 0:
            raise AuthorizationError("not_consumed", "grant was not consumed exactly once")
        expected = operation_digest(operation.value, grant.canonical_target, grant.payload_digest)
        if grant.parameters_digest != expected:
            raise AuthorizationError("parameter_mismatch", "grant parameters were modified")
        return grant.canonical_target

    def create_file(
        self, principal: Principal, target: str, data: bytes, *, conversation_id: str = ""
    ) -> str:
        """Only-create commit: never overwrites or follows an existing path."""
        if len(data) > self._max_bytes:
            self._record("create_file", principal.user_id, target, False, "too_large")
            raise AuthorizationError("too_large", "payload exceeds the authorized size limit")
        data_digest = hashlib.sha256(data).hexdigest()
        try:
            grant = self._authorize_and_consume(
                principal, OperationType.CREATE_FILE, target,
                payload_digest=data_digest, conversation_id=conversation_id,
                max_bytes=len(data),
            )
            with self._fs_lock:
                canonical = self._verify_grant(grant, OperationType.CREATE_FILE, self._root)
                guard = getattr(self._file_commit, "assert_no_pending_transaction", None)
                if callable(guard):
                    guard(canonical, self._root)
                actual = canonicalize_destination(self._root, canonical)
                if os.path.normcase(actual) != os.path.normcase(canonical):
                    raise AuthorizationError("target_changed", "destination changed after authorization")
                digest = hashlib.sha256(data).hexdigest()
                if digest != grant.payload_digest:
                    raise AuthorizationError("payload_mismatch", "payload does not match grant")
                scope = match_account_scope(
                    self._root, canonical, self._account_scopes.get(principal.user_id, ())
                )
                if scope is None:
                    raise AuthorizationError("outside_account_scope", "target left account scope")
                write_scopes = self._write_scopes.get(principal.user_id, ())
                if not write_scopes:
                    raise AuthorizationError("write_not_authorized", "account lacks explicit write permission")
                if match_account_scope(self._root, canonical, write_scopes) is None:
                    raise AuthorizationError("outside_write_scope", "target left account write scope")
                fd = os.open(canonical, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                except Exception:
                    try:
                        os.unlink(canonical)
                    except OSError:
                        pass
                    raise
        except AuthorizationError as exc:
            self._record("create_file", principal.user_id, target, False, exc.code)
            raise
        except Exception as exc:
            self._record("create_file", principal.user_id, target, False, "commit_failure")
            raise AuthorizationError("commit_failure", f"controlled commit failed: {exc}") from exc
        self._record("create_file", principal.user_id, grant.canonical_target, True, "executed")
        return grant.canonical_target

    def approve_overwrite(
        self,
        principal: Principal,
        target: str,
        data: bytes,
        expected_sha256: str,
        *,
        conversation_id: str = "",
    ) -> Grant:
        """Issue the single-use approval that an overwrite execution must bind to."""
        if len(data) > self._max_bytes:
            self._record("overwrite_file", principal.user_id, target, False, "too_large")
            raise AuthorizationError("too_large", "payload exceeds the authorized size limit")
        canonical = canonicalize_target(self._root, target)
        identity = self._file_commit.approval_identity(canonical, self._root, canonical)
        data_digest = hashlib.sha256(data).hexdigest()
        payload = f"{expected_sha256.strip().lower()}:{data_digest}:{identity}"
        grant = self.issue_grant(
            principal,
            AuthorizationRequest(
                user_id=principal.user_id,
                conversation_id=conversation_id,
                operation=OperationType.OVERWRITE_FILE,
                target=target,
                payload_digest=payload,
            ),
        )
        return grant

    def _reject_consumed_approval(self, principal: Principal, approval_id: str) -> None:
        """Keep replay reporting stable even after a successful delete/overwrite
        removed the original target, while never disclosing other users' grants."""
        with self._lock:
            existing = self._grants.get(approval_id)
            if (
                existing is not None
                and existing.user_id == principal.user_id
                and (existing.consumed_at is not None or existing.max_uses <= 0)
            ):
                raise AuthorizationError("replayed", "approval was already consumed")

    def approve_delete(
        self,
        principal: Principal,
        target: str,
        expected_sha256: str,
        *,
        conversation_id: str = "",
    ) -> Grant:
        """Issue the single-use approval that a delete execution must bind to."""
        canonical = canonicalize_target(self._root, target)
        identity = self._file_commit.approval_identity(canonical, self._root, canonical)
        return self.issue_grant(
            principal,
            AuthorizationRequest(
                user_id=principal.user_id,
                conversation_id=conversation_id,
                operation=OperationType.DELETE_FILE,
                target=target,
                payload_digest=f"{expected_sha256.strip().lower()}:{identity}",
            ),
        )

    def approve_command(
        self,
        principal: Principal,
        program: str,
        args: Sequence[str] = (),
        *,
        conversation_id: str = "",
    ) -> Grant:
        """Issue the single-use approval bound to one allowlisted command request."""
        try:
            normalized = CommandPolicy.validate(program, tuple(args))
        except AuthorizationError as exc:
            self._record("grant", principal.user_id, program, False, exc.code)
            raise
        payload = hashlib.sha256(("\x1f".join((normalized, *args))).encode("utf-8")).hexdigest()
        return self.issue_grant(
            principal,
            AuthorizationRequest(
                user_id=principal.user_id,
                conversation_id=conversation_id,
                operation=OperationType.RUN_COMMAND,
                target=normalized,
                payload_digest=payload,
            ),
        )

    def overwrite_file(
        self, principal: Principal, target: str, data: bytes, expected_sha256: str,
        *, approval_id: str, conversation_id: str = "",
    ) -> str:
        """Overwrite a pinned file object bound to the pre-issued approval."""
        if len(data) > self._max_bytes:
            self._record("overwrite_file", principal.user_id, target, False, "too_large")
            raise AuthorizationError("too_large", "payload exceeds the authorized size limit")
        data_digest = hashlib.sha256(data).hexdigest()
        try:
            self._reject_consumed_approval(principal, approval_id)
            canonical = canonicalize_target(self._root, target)
            with self._fs_lock:
                guard = getattr(self._file_commit, "assert_no_pending_transaction", None)
                if callable(guard):
                    guard(canonical, self._root)
                pinned = self._file_commit.pin_for_overwrite(canonical, self._root, canonical)
                try:
                    payload = f"{expected_sha256.strip().lower()}:{data_digest}:{pinned.identity}"
                    grant = self._consume_approval(
                        principal, approval_id, OperationType.OVERWRITE_FILE, canonical,
                        payload, max_bytes=len(data),
                    )
                    canonical = self._verify_grant(grant, OperationType.OVERWRITE_FILE, self._root)
                    old_sha, new_sha, _ = grant.payload_digest.split(":", 2)
                    if hashlib.sha256(data).hexdigest() != new_sha:
                        raise AuthorizationError("payload_mismatch", "payload does not match grant")
                    if pinned.sha256() != old_sha:
                        raise AuthorizationError("precondition_failed", "existing content changed")
                    if pinned.size > self._max_bytes:
                        raise AuthorizationError("too_large", "file exceeds the authorized size limit")
                    # The target and its parent chain stay pinned; the
                    # replacement is written through the approved file handle
                    # with a durable, verifiable recovery transaction.
                    pinned.overwrite_with(data, old_sha256=old_sha)
                finally:
                    pinned.close()
        except AuthorizationError as exc:
            self._record("overwrite_file", principal.user_id, target, False, exc.code)
            raise
        except Exception as exc:
            self._record("overwrite_file", principal.user_id, target, False, "commit_failure")
            raise AuthorizationError("commit_failure", f"controlled overwrite failed: {exc}") from exc
        self._record("overwrite_file", principal.user_id, grant.canonical_target, True, "executed")
        return grant.canonical_target

    def delete_file(
        self, principal: Principal, target: str, expected_sha256: str,
        *, approval_id: str, conversation_id: str = "",
    ) -> str:
        try:
            self._reject_consumed_approval(principal, approval_id)
            canonical = canonicalize_target(self._root, target)
            with self._fs_lock:
                guard = getattr(self._file_commit, "assert_no_pending_transaction", None)
                if callable(guard):
                    guard(canonical, self._root)
                pinned = self._file_commit.pin(canonical, self._root, canonical)
                try:
                    payload = f"{expected_sha256.strip().lower()}:{pinned.identity}"
                    grant = self._consume_approval(
                        principal, approval_id, OperationType.DELETE_FILE, canonical,
                        payload,
                    )
                    canonical = self._verify_grant(grant, OperationType.DELETE_FILE, self._root)
                    if pinned.sha256() != grant.payload_digest.split(":", 1)[0]:
                        raise AuthorizationError("precondition_failed", "existing content changed")
                    # Deletes exactly the verified handle, never a re-resolved path.
                    pinned.delete_on_close()
                finally:
                    pinned.close()
        except AuthorizationError as exc:
            self._record("delete_file", principal.user_id, target, False, exc.code)
            raise
        except Exception as exc:
            self._record("delete_file", principal.user_id, target, False, "commit_failure")
            raise AuthorizationError("commit_failure", f"controlled delete failed: {exc}") from exc
        self._record("delete_file", principal.user_id, grant.canonical_target, True, "executed")
        return grant.canonical_target

    def run_command(
        self, principal: Principal, program: str, args: Sequence[str] = (),
        *, approval_id: str, conversation_id: str = "",
    ) -> CommandResult:
        try:
            normalized = CommandPolicy.validate(program, tuple(args))
        except AuthorizationError as exc:
            self._record("run_command", principal.user_id, program, False, exc.code)
            raise
        payload = hashlib.sha256(("\x1f".join((normalized, *args))).encode("utf-8")).hexdigest()
        try:
            self._reject_consumed_approval(principal, approval_id)
            if self._command_worker is None:
                raise AuthorizationError("command_worker_unavailable", "isolated command worker is not configured")
            grant = self._consume_approval(
                principal, approval_id, OperationType.RUN_COMMAND, normalized, payload,
            )
            with self._fs_lock:
                self._verify_grant(grant, OperationType.RUN_COMMAND, self._root)
                result = self._command_worker.run(normalized, tuple(args), grant=grant)
        except AuthorizationError as exc:
            self._record("run_command", principal.user_id, normalized, False, exc.code)
            raise
        except Exception as exc:
            self._record("run_command", principal.user_id, normalized, False, "worker_failure")
            raise AuthorizationError("worker_failure", f"isolated command failed: {exc}") from exc
        self._record("run_command", principal.user_id, normalized, True, f"exit={result.exit_code}")
        return result

    @staticmethod
    def _sha256_file(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
