"""Native (Electron / mobile) OIDC broker — backend-brokered auth with CollHive bearer sessions.

Routes:
  GET  /api/auth/native/login    — start PKCE; redirect to IdP; store return_url+platform.
  POST /api/auth/native/exchange — single-use code → bearer session token.
  POST /api/auth/native/logout   — revoke session server-side; return IdP end-session URL.

The IdP redirects back to the SHARED /api/auth/web/callback endpoint.  When the
pending row has return_url set (native), the callback mints a NativeAuthCode and
302-redirects to return_url?code=<uuid>.  The shell then calls /exchange here.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from backend.auth.native_return import validate_return_url_scheme
from backend.auth.oidc import discover
from backend.auth.session import parse_session_token
from backend.services import auth_local as auth_local_service
from backend.services import auth_native as auth_native_service
from backend.services import auth_web as auth_web_service
from backend.services.errors import ConflictError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/native", tags=["auth-native"])

_PKCE_TTL = timedelta(minutes=5)


# ---------------------------------------------------------------------------
# Pydantic models (codegen source)
# ---------------------------------------------------------------------------


class NativeExchangeRequest(BaseModel):
    """Body for POST /api/auth/native/exchange."""

    code: UUID


class NativeExchangeResponse(BaseModel):
    """Returned by POST /api/auth/native/exchange on success."""

    token: str
    expires_at: datetime


class NativeLogoutRequest(BaseModel):
    """Optional body for POST /api/auth/native/logout.

    ``return_url`` is the app's post-logout deep link (e.g. ``collhive://signed-out``
    in standalone builds, ``exp://…/--/signed-out`` in Expo Go).  When valid, it is
    appended to the IdP end-session URL so the IdP can redirect back to the app after
    the SSO session ends.  On invalid scheme the field is silently treated as absent
    (logout is never blocked by a bad return_url).
    """

    return_url: str | None = None


class NativeLogoutResponse(BaseModel):
    """Returned by POST /api/auth/native/logout.

    ``idp_logout_url`` is the IdP end-session URL the caller should open in a
    browser sheet to terminate the SSO session, or ``None`` when OIDC is not
    configured / the discovery document lacks ``end_session_endpoint`` / any
    other error (logout is never blocked).
    """

    idp_logout_url: str | None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/login")
async def native_login(
    return_url: str = "",
    platform: str | None = None,
) -> RedirectResponse:
    """Redirect to the IdP authorize URL for a native shell.

    ``return_url`` must start with collhive:// (or exp:// in non-production).
    The IdP will redirect to /api/auth/web/callback (shared), which will use
    the native branch (return_url present) and 302 to return_url?code=<uuid>.
    """
    if not return_url:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "return_url is required")

    # Allowlist validation — raises 422 on invalid scheme.
    validate_return_url_scheme(return_url)

    settings = await auth_web_service.get_oidc_settings()
    if settings is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "OIDC not configured — set oidc_issuer and oidc_client_id via the Branding page.",
        )

    discovery = await discover(settings.issuer)
    auth_endpoint = discovery.get("authorization_endpoint")
    if not auth_endpoint:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "No authorization_endpoint in OIDC discovery",
        )

    code_verifier = secrets.token_urlsafe(64)
    code_challenge = _pkce_challenge(code_verifier)
    state = await auth_web_service.create_pending_oidc_state(
        code_verifier, _PKCE_TTL, return_url=return_url, platform=platform
    )

    public_url = await auth_web_service.get_public_url_value()
    # Native and web share the SAME registered redirect URI — the shared callback.
    redirect_uri = f"{public_url}/api/auth/web/callback"

    params = {
        "response_type": "code",
        "client_id": settings.client_id,
        "redirect_uri": redirect_uri,
        "scope": settings.scopes,
        "state": str(state),
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    authorize_url = f"{auth_endpoint}?{urlencode(params)}"
    return RedirectResponse(authorize_url, status_code=302)


@router.post("/exchange", response_model=NativeExchangeResponse)
async def native_exchange(body: NativeExchangeRequest) -> NativeExchangeResponse:
    """Exchange a one-time auth code for a bearer session token.

    Single-use: the code row is deleted atomically on first use.
    Expired or missing codes → 401.

    Refuses (409) when ``auth_sources == 'local'`` — the shared callback already refuses to mint the
    auth code in
    that state, but this is the point where the code becomes a real bearer
    session, so it checks again rather than trusting a code minted before
    the tenant switched to ``local``.
    """
    try:
        await auth_local_service.check_sso_login_allowed()
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e

    result = await auth_native_service.exchange_native_code(body.code)
    if result is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired auth code")
    return NativeExchangeResponse(token=result.token, expires_at=result.expires_at)


@router.post("/logout", response_model=NativeLogoutResponse)
async def native_logout(
    request: Request,
    body: NativeLogoutRequest | None = None,
) -> NativeLogoutResponse:
    """Revoke the calling native bearer session server-side.

    The token is read from the Authorization: Bearer header.
    No-ops gracefully if the session is already gone.

    Returns 200 JSON ``{idp_logout_url}`` — the caller should open this URL in a
    browser sheet to terminate the IdP/SSO session when non-null.  Falls back to
    null on any discovery failure so logout is never blocked.

    An optional body ``{return_url}`` may specify a post-logout deep link for the
    IdP to redirect back to after ending the SSO session.  Invalid schemes are
    silently ignored (never a 422).
    """
    from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

    # ── 1. Delete session row (always first, always completes) ───────────────
    bearer = HTTPBearer(auto_error=False)
    credentials: HTTPAuthorizationCredentials | None = await bearer(request)
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")

    session_id = parse_session_token(credentials.credentials)
    if session_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session token")

    revoked = await auth_native_service.revoke_session(session_id)
    if revoked:
        logger.info("Native session revoked: session=%s", session_id)

    # ── 2. Validate optional return_url (silently drop invalid schemes) ───────
    raw_return_url = (body.return_url if body else None) or None
    valid_return_url: str | None = None
    if raw_return_url:
        try:
            validate_return_url_scheme(raw_return_url)
            valid_return_url = raw_return_url
        except Exception:
            logger.debug("native_logout: ignoring invalid return_url scheme: %r", raw_return_url)

    # ── 3. Build IdP end-session URL (best-effort; never blocks logout) ───────
    idp_logout_url: str | None = None
    try:
        settings = await auth_web_service.get_oidc_settings()
        if settings is not None:
            discovery_doc = await discover(settings.issuer)
            end_session_endpoint = discovery_doc.get("end_session_endpoint")
            if end_session_endpoint:
                params: dict[str, str] = {"client_id": settings.client_id}
                if valid_return_url:
                    params["post_logout_redirect_uri"] = valid_return_url
                idp_logout_url = f"{end_session_endpoint}?{urlencode(params)}"
    except Exception:
        logger.warning(
            "native_logout: could not build IdP end-session URL; continuing without it",
            exc_info=True,
        )

    return NativeLogoutResponse(idp_logout_url=idp_logout_url)
