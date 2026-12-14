"""Local (email + password) account endpoints.

Routes:
  POST /api/auth/local/login   — email + password -> a session, in either
                                  transport shape (see below).
  POST /api/auth/local/setup   — one-time token (in the BODY, not the URL —
                                  see LocalSetupRequest below) -> set the
                                  first password.
  POST /api/auth/me/password   — change own password (requires current).

``local_login`` mints the SAME ``web_sessions`` row shape the SSO flows use
— never a second session mechanism. The caller picks the shape with
``transport`` in the request body: ``"cookie"`` sets the identical
HttpOnly session + CSRF cookies ``backend/api/auth_web.py``'s
``_session_response`` sets (the employee web app's own convention),
``"bearer"`` returns a JSON token exactly like
``POST /api/auth/native/exchange``'s response (the admin portal / Electron /
mobile's own convention).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from backend.auth.jwt import get_current_user
from backend.auth.session import (
    _COOKIE_NAME,
    _CSRF_COOKIE_NAME,
    _SESSION_IDLE_TTL,
    _is_secure,
    build_cookie_value,
)
from backend.constants import MIN_LOCAL_PASSWORD_LENGTH
from backend.db.constants import SessionTransport
from backend.services import auth_local as auth_local_service
from backend.services.actor import Actor
from backend.services.errors import ValidationError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth-local"])


# ---------------------------------------------------------------------------
# Pydantic models (codegen source)
# ---------------------------------------------------------------------------


class LocalLoginRequest(BaseModel):
    email: str
    password: str
    transport: Literal["cookie", "bearer"] = "cookie"
    platform: str | None = None


class LocalLoginResponse(BaseModel):
    """Returned by POST /api/auth/local/login.

    ``token``/``expires_at`` are populated only when ``transport="bearer"``;
    for ``transport="cookie"`` the session is conveyed via Set-Cookie
    headers instead and both fields are null.
    """

    transport: Literal["cookie", "bearer"]
    token: str | None = None
    expires_at: datetime | None = None


class LocalSetupRequest(BaseModel):
    """Body for POST /api/auth/local/setup.

    ``token`` travels in the BODY, never the URL path — a path segment lands in every access-log
    line and
    every exception-handler log line by construction
    (``backend/middleware/logging.py``), so a setup token in the URL was
    written to durable logs on every single attempt, valid or not. The
    Next.js setup PAGE still carries the token in ITS OWN url (that's the
    one-time link itself, e.g. ``/setup/{token}``) — only the call this
    page makes to the backend moved the token into the body.
    """

    token: str
    password: str = Field(min_length=MIN_LOCAL_PASSWORD_LENGTH)


class LocalSetupResponse(BaseModel):
    ok: bool = True


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=MIN_LOCAL_PASSWORD_LENGTH)


class ChangePasswordResponse(BaseModel):
    ok: bool = True


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/local/login", response_model=LocalLoginResponse)
async def local_login(body: LocalLoginRequest, request: Request) -> Response:
    try:
        result = await auth_local_service.local_login(
            email=body.email,
            password=body.password,
            transport=body.transport,
            platform=body.platform,
            client_ip=_client_ip(request),
        )
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e

    if result.transport == SessionTransport.BEARER:
        payload = LocalLoginResponse(
            transport="bearer", token=result.token, expires_at=result.expires_at
        )
        return Response(
            content=payload.model_dump_json(),
            media_type="application/json",
            status_code=status.HTTP_200_OK,
        )

    # Cookie transport — set the identical cookie pair the SSO web flow sets.
    is_secure = _is_secure()
    max_age = int(_SESSION_IDLE_TTL.total_seconds())
    payload = LocalLoginResponse(transport="cookie")
    response = Response(
        content=payload.model_dump_json(),
        media_type="application/json",
        status_code=status.HTTP_200_OK,
    )
    response.set_cookie(
        _COOKIE_NAME,
        build_cookie_value(result.session_id),
        httponly=True,
        samesite="lax",
        secure=is_secure,
        max_age=max_age,
    )
    response.set_cookie(
        _CSRF_COOKIE_NAME,
        str(result.csrf_token),
        httponly=False,
        samesite="lax",
        secure=is_secure,
        max_age=max_age,
    )
    return response


@router.post("/local/setup", response_model=LocalSetupResponse)
async def local_setup(body: LocalSetupRequest) -> LocalSetupResponse:
    try:
        await auth_local_service.setup_password(token=body.token, password=body.password)
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e
    return LocalSetupResponse()


@router.post("/me/password", response_model=ChangePasswordResponse)
async def change_own_password(
    body: ChangePasswordRequest,
    actor: Annotated[Actor, Depends(get_current_user)],
) -> ChangePasswordResponse:
    try:
        await auth_local_service.change_own_password(
            user_id=actor.id,
            current_password=body.current_password,
            new_password=body.new_password,
        )
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e
    return ChangePasswordResponse()
