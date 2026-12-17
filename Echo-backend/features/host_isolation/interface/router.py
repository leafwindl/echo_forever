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


@router.post("/read")
def read_isolated_file(
    body: ReadFileRequest,
    current_user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, str]:
    """Authenticated entry for the A12 broker; identity comes from the token,
    never from request/model fields. Empty root disables the endpoint."""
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
    try:
        scopes = parse_account_scopes(scopes_json)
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
    try:
        data = get_host_isolation_broker(root, scopes_json).read_file(principal, body.path)
    except AuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc
    return {"content_base64": base64.b64encode(data).decode("ascii")}
