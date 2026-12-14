"""OIDC redirect auth for the employee web app (apps/web).

Routes:
  GET  /api/auth/web/login    — redirect to IdP authorize URL (PKCE)
  GET  /api/auth/web/callback — receive IdP code, create session, set cookie/code, redirect
  POST /api/auth/web/logout   — delete session row, clear cookies, return 200 LogoutResponse

The callback is SHARED between web and native flows:
  - Web  (pending.return_url IS NULL)  → set HttpOnly cookie, redirect to frontend.
  - Native (pending.return_url IS NOT NULL) → mint NativeAuthCode, 302 {return_url}?code=<uuid>.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from datetime import timedelta
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

import httpx
import jwt as pyjwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from backend.api.me import MeResponse, build_me_response
from backend.auth.native_return import validate_return_url_scheme
from backend.auth.oidc import discover, get_jwks_client
from backend.auth.session import (
    _COOKIE_NAME,
    _CSRF_COOKIE_NAME,
    _SESSION_IDLE_TTL,
    _is_secure,
    build_cookie_value,
    get_current_user_from_session,
)
from backend.constants import DEFAULT_DEV_AUTH_BYPASS, ENV_DEV_AUTH_BYPASS, env_bool
from backend.oauth.protocol import TOKEN_REQUEST_HEADERS
from backend.services import auth_local as auth_local_service
from backend.services import auth_web as auth_web_service
from backend.services import me as me_service
from backend.services.actor import Actor
from backend.services.auth_web import UpsertedUser, WebSessionResult
from backend.services.errors import (
    ConflictError,
    NotFoundError,
    ValidationError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/web", tags=["auth-web"])

_PKCE_TTL = timedelta(minutes=5)
_SESSION_ABSOLUTE_TTL = timedelta(hours=24)


# ---------------------------------------------------------------------------
# Pydantic models (codegen source)
# ---------------------------------------------------------------------------


class LogoutResponse(BaseModel):
    """Returned by POST /api/auth/web/logout.

    ``idp_logout_url`` is the IdP end-session URL to redirect the browser to
    after clearing the local session, or ``None`` when OIDC is not configured /
    the discovery document lacks ``end_session_endpoint``.
    """

    idp_logout_url: str | None


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def _decode_id_token(id_token: str, jwks_uri: str, issuer: str, client_id: str) -> dict:
    """Validate an OIDC ID-token.  Audience is always client_id per OIDC spec."""
    client = get_jwks_client(jwks_uri)
    signing_key = client.get_signing_key_from_jwt(id_token)
    return pyjwt.decode(
        id_token,
        signing_key.key,
        algorithms=["RS256", "ES256"],
        issuer=issuer,
        audience=client_id,
    )


def _session_response(email: str, web_session: WebSessionResult, redirect_to: str) -> Response:
    """Set cookies for *web_session* and return a redirect response."""
    is_secure = _is_secure()
    max_age = int(_SESSION_IDLE_TTL.total_seconds())

    response = RedirectResponse(url=redirect_to, status_code=302)
    response.set_cookie(
        _COOKIE_NAME,
        build_cookie_value(web_session.id),
        httponly=True,
        samesite="lax",
        secure=is_secure,
        max_age=max_age,
    )
    response.set_cookie(
        _CSRF_COOKIE_NAME,
        str(web_session.csrf_token),
        httponly=False,
        samesite="lax",
        secure=is_secure,
        max_age=max_age,
    )
    logger.info("Web session created: user=%s session=%s", email, web_session.id)
    return response


@router.get("/login")
async def login_redirect() -> Response:
    """Redirect to the IdP authorize URL (OIDC only).

    When OIDC is not configured, redirects to the frontend login page with an
    ``error=oidc_not_configured`` query parameter so the user sees a friendly
    message rather than an opaque HTTP error.

    Refuses (409) when ``auth_sources == 'local'`` — a direct navigation here must not reach the IdP
    when the tenant has SSO turned off, even though the login pages already hide the
    button that would normally link here.
    """
    try:
        await auth_local_service.check_sso_login_allowed()
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e

    settings = await auth_web_service.get_oidc_settings()
    if settings is None:
        frontend = await auth_web_service.get_frontend_url_value()
        login_page = f"{frontend}/login?error=oidc_not_configured"
        return RedirectResponse(login_page, status_code=302)

    try:
        discovery = await discover(settings.issuer)
    except HTTPException:
        frontend = await auth_web_service.get_frontend_url_value()
        login_page = f"{frontend}/login?error=oidc_unavailable"
        return RedirectResponse(login_page, status_code=302)

    auth_endpoint = discovery.get("authorization_endpoint")
    if not auth_endpoint:
        frontend = await auth_web_service.get_frontend_url_value()
        login_page = f"{frontend}/login?error=oidc_unavailable"
        return RedirectResponse(login_page, status_code=302)

    code_verifier = secrets.token_urlsafe(64)
    code_challenge = _pkce_challenge(code_verifier)
    state = await auth_web_service.create_pending_oidc_state(code_verifier, _PKCE_TTL)

    public_url = await auth_web_service.get_public_url_value()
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


@router.get("/dev-login")
async def dev_login() -> Response:
    """Dev-bypass login endpoint.

    Returns 404 unless ``DEV_AUTH_BYPASS=true``.  When enabled, mints a dev
    admin session and redirects to the frontend root — the same behaviour that
    ``/login`` used to have before it became OIDC-only.

    The startup guard already refuses ``DEV_AUTH_BYPASS=true`` when
    ``ENVIRONMENT=production``, so this endpoint is never reachable in
    production.
    """
    bypass = env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)
    if not bypass:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")

    user = await auth_web_service.get_or_create_dev_admin_user()
    logger.warning("DEV AUTH BYPASS — web session created for dev admin")
    frontend = await auth_web_service.get_frontend_url_value()
    web_session = await auth_web_service.create_web_session(
        user.id, absolute_ttl=_SESSION_ABSOLUTE_TTL
    )
    return _session_response(user.email, web_session, f"{frontend}/")


@router.get("/callback")
async def callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> Response:
    """Receive the IdP authorization code redirect, exchange for tokens, create session.

    Refuses (409) when ``auth_sources == 'local'`` — defense in depth alongside the same check on
    ``/login`` above: even if a pending OIDC state was somehow created before the
    tenant switched to ``local``, the callback itself still refuses to mint
    a session or a native auth code.
    """
    try:
        await auth_local_service.check_sso_login_allowed()
    except ConflictError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e

    if error:
        detail = error_description or error
        logger.warning("OIDC callback error: %s", detail)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"OIDC error: {detail}")

    if not code or not state:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing code or state")

    try:
        state_uuid = UUID(state)
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid state") from None

    try:
        pending = await auth_web_service.load_pending_oidc_state(state_uuid)
    except NotFoundError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e

    settings = await auth_web_service.get_oidc_settings()
    if settings is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "OIDC not configured")

    discovery = await discover(settings.issuer)
    token_endpoint = discovery.get("token_endpoint")
    jwks_uri = discovery.get("jwks_uri")
    if not token_endpoint or not jwks_uri:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Incomplete OIDC discovery")

    public_url = await auth_web_service.get_public_url_value()
    redirect_uri = f"{public_url}/api/auth/web/callback"

    async with httpx.AsyncClient(timeout=15.0) as http:
        resp = await http.post(
            token_endpoint,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": settings.client_id,
                "code_verifier": pending.code_verifier,
            },
            # Ask for JSON, as every token-endpoint call does.
            headers=TOKEN_REQUEST_HEADERS,
        )

    await auth_web_service.delete_pending_oidc_state(state_uuid)

    if resp.status_code >= 400:
        logger.warning("OIDC token exchange failed: HTTP %s", resp.status_code)
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Token exchange failed: IdP returned HTTP {resp.status_code}",
        )

    token_data = resp.json()
    id_token = token_data.get("id_token", "")
    if not id_token:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No id_token in token response")

    try:
        claims = _decode_id_token(id_token, jwks_uri, settings.issuer, settings.client_id)
    except Exception:
        logger.exception("id_token validation failed")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "id_token validation failed") from None

    sub = claims.get("sub")
    if not sub:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Missing sub claim in id_token")

    email = claims.get("email", "")
    display_name = claims.get("name", "") or claims.get("preferred_username", "")

    try:
        user: UpsertedUser = await auth_web_service.upsert_sso_user(sub, email, display_name)
    except ValidationError as e:
        raise HTTPException(e.status_code, str(e)) from e

    # ── Branch: native flow vs web flow ──────────────────────────────────────
    # pending.return_url is set by native login; web login leaves it NULL.
    # `or None` normalises an empty string to the web branch defensively —
    # restored from the pre-refactor handler.
    # Unreachable today (native_login 422s on an empty return_url, the
    # web path stores NULL, and validate_return_url_scheme("") 422s too) but
    # it is one token and it fails closed either way.
    return_url = pending.return_url or None

    if return_url is not None:
        # Native flow: mint a one-time code and 302 to return_url?code=<uuid>.
        # Defense in depth: re-validate scheme before redirecting.
        validate_return_url_scheme(return_url)
        platform = pending.platform

        auth_code = await auth_web_service.mint_native_auth_code(user.id, platform)

        separator = "&" if "?" in return_url else "?"
        redirect_target = f"{return_url}{separator}code={auth_code}"
        logger.info(
            "Native auth code minted: user=%s platform=%s code=%s",
            user.email,
            platform,
            auth_code,
        )
        return RedirectResponse(url=redirect_target, status_code=302)

    # Web flow (byte-identical to before).
    frontend = await auth_web_service.get_frontend_url_value()
    web_session = await auth_web_service.create_web_session(
        user.id, absolute_ttl=_SESSION_ABSOLUTE_TTL
    )
    return _session_response(user.email, web_session, f"{frontend}/")


@router.get("/me", response_model=MeResponse)
async def web_me(
    actor: Annotated[Actor, Depends(get_current_user_from_session)],
) -> MeResponse:
    """Web-session equivalent of /api/me. Same response shape, cookie+CSRF auth."""
    # The auth dependency returns a frozen `Actor`; this route
    # needs `created_at`/`last_seen_at` and performs a write, so the service
    # loads the caller fresh by `actor.id` — same pattern as /api/me.
    try:
        profile = await me_service.touch_last_seen_and_get_profile(actor.id)
    except NotFoundError as e:  # pragma: no cover - the caller authenticated moments ago
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(e)) from e
    return build_me_response(profile)


@router.post("/logout", response_model=LogoutResponse)
async def logout(request: Request) -> Response:
    """Clear the session cookie and delete the session row.

    Returns 200 JSON ``{idp_logout_url}`` — the caller should redirect the
    browser to ``idp_logout_url`` when non-null so the IdP also terminates the
    SSO session.  Falls back to null on any discovery failure so logout is
    never blocked.
    """
    # ── 1. Delete session row ────────────────────────────────────────────────
    cookie = request.cookies.get(_COOKIE_NAME)
    if cookie:
        await auth_web_service.delete_session_by_cookie(cookie)

    # ── 2. Build IdP end-session URL (best-effort; never blocks logout) ──────
    idp_logout_url: str | None = None
    try:
        settings = await auth_web_service.get_oidc_settings()
        if settings is not None:
            discovery_doc = await discover(settings.issuer)
            end_session_endpoint = discovery_doc.get("end_session_endpoint")
            if end_session_endpoint:
                # post_logout_redirect_uri must point to the FRONTEND /signed-out
                # page.  get_frontend_url_value returns frontend_url when set
                # (cross-origin deployments), falling back to public_url
                # (same-origin).
                frontend_origin = await auth_web_service.get_frontend_url_value()
                params = urlencode(
                    {
                        "client_id": settings.client_id,
                        "post_logout_redirect_uri": f"{frontend_origin}/signed-out",
                    }
                )
                idp_logout_url = f"{end_session_endpoint}?{params}"
    except Exception:
        logger.warning("Could not build IdP end-session URL; continuing without it", exc_info=True)

    # ── 3. Clear cookies and return ──────────────────────────────────────────
    body = LogoutResponse(idp_logout_url=idp_logout_url).model_dump()
    response = JSONResponse(content=body, status_code=status.HTTP_200_OK)
    response.delete_cookie(_COOKIE_NAME, path="/")
    response.delete_cookie(_CSRF_COOKIE_NAME, path="/")
    return response
