from __future__ import annotations

import base64
import os
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from features.host_isolation.domain.policy import (
    AuthorizationError,
    Principal,
    parse_account_scopes,
)
from features.host_isolation.infrastructure.container import get_host_isolation_broker
from shared.config import settings
from shared.interface.dependencies import CurrentUser, get_current_user

router = APIRouter(prefix="/api/host-isolation", tags=["host-isolation"])


class ReadFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class WriteFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    content_base64: str = Field(max_length=12_000_000)


class OverwriteFileRequest(WriteFileRequest):
    expected_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    approval_id: str = Field(min_length=1, max_length=256)


class DeleteFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    expected_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    approval_id: str = Field(min_length=1, max_length=256)


class RunCommandRequest(BaseModel):
    program: str = Field(min_length=1, max_length=128)
    args: list[str] = Field(default_factory=list, max_length=8)
    approval_id: str = Field(min_length=1, max_length=256)


class ApproveOverwriteRequest(WriteFileRequest):
    expected_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class ApproveDeleteRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    expected_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class ApproveCommandRequest(BaseModel):
    program: str = Field(min_length=1, max_length=128)
    args: list[str] = Field(default_factory=list, max_length=8)


def _trusted_principal_and_broker(current_user: CurrentUser):
    """Resolve the caller identity from the bearer token and build the broker."""
    root = settings.host_isolation_allowed_root.strip()
    if not root:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "host_isolation_not_configured"},
        )
    if os.name != "nt":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "host_isolation_unsupported_platform"},
        )
    scopes_json = getattr(settings, "host_isolation_account_scopes_json", "")
    write_scopes_json = getattr(settings, "host_isolation_write_scopes_json", "")
    try:
        scopes = parse_account_scopes(scopes_json)
        parse_account_scopes(write_scopes_json)
    except AuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    if current_user.user_id not in scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "account_not_authorized"},
        )
    principal = Principal(
        user_id=current_user.user_id,
        session_id="bearer-token",
        authenticated=True,
    )
    return principal, get_host_isolation_broker(root, scopes_json, write_scopes_json)


def _to_http(exc: AuthorizationError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": exc.code, "message": str(exc)},
    )


def _decode_content(body: WriteFileRequest) -> bytes:
    try:
        return base64.b64decode(body.content_base64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "invalid_content", "message": "content_base64 is malformed"},
        ) from exc


def _approval_response(issued) -> dict[str, object]:
    return {"approval_id": issued.grant_id, "expires_at": issued.expires_at}


@router.post("/read")
def read_isolated_file(
    body: ReadFileRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, str]:
    """Authenticated entry for the A12 broker; identity comes from the token,
    never from request/model fields. Empty root disables the endpoint."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        data = broker.read_file(principal, body.path)
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return {"content_base64": base64.b64encode(data).decode("ascii")}


@router.post("/files")
def create_isolated_file(
    body: WriteFileRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, str]:
    """Explicit trusted-user only-create; never overwrites an existing path."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        path = broker.create_file(principal, body.path, _decode_content(body))
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return {"path": path}


@router.put("/files")
def overwrite_isolated_file(
    body: OverwriteFileRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, str]:
    """Explicit trusted-user overwrite bound to the expected old content."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        path = broker.overwrite_file(
            principal,
            body.path,
            _decode_content(body),
            body.expected_sha256,
            approval_id=body.approval_id,
        )
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return {"path": path}


@router.post("/files/delete")
def delete_isolated_file(
    body: DeleteFileRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, str]:
    """Explicit trusted-user delete bound to the expected content digest."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        path = broker.delete_file(
            principal,
            body.path,
            body.expected_sha256,
            approval_id=body.approval_id,
        )
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return {"path": path}


@router.post("/commands")
def run_isolated_command(
    body: RunCommandRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, object]:
    """Explicit trusted-user command execution through the program allowlist."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        result = broker.run_command(
            principal,
            body.program,
            tuple(body.args),
            approval_id=body.approval_id,
        )
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return {"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr}


@router.post("/files/overwrite-approvals")
def approve_isolated_overwrite(
    body: ApproveOverwriteRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, object]:
    """Trusted-user approval issuance bound to exact target, old and new content."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        grant = broker.approve_overwrite(
            principal, body.path, _decode_content(body), body.expected_sha256
        )
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return _approval_response(grant)


@router.post("/files/delete-approvals")
def approve_isolated_delete(
    body: ApproveDeleteRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, object]:
    """Trusted-user approval issuance bound to exact target and expected content."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        grant = broker.approve_delete(principal, body.path, body.expected_sha256)
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return _approval_response(grant)


@router.post("/commands/approvals")
def approve_isolated_command(
    body: ApproveCommandRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, object]:
    """Trusted-user approval issuance bound to one allowlisted command request."""
    principal, broker = _trusted_principal_and_broker(current_user)
    try:
        grant = broker.approve_command(principal, body.program, tuple(body.args))
    except AuthorizationError as exc:
        raise _to_http(exc) from exc
    return _approval_response(grant)
