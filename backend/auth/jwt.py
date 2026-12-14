from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Annotated

import jwt
from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from backend.auth.dev import get_or_create_dev_admin
from backend.auth.oidc import discover, get_jwks_client, load_oidc_settings
from backend.auth.session import load_and_renew_session, parse_session_token
from backend.constants import (
    DEFAULT_DEV_AUTH_BYPASS,
    ENV_DEV_AUTH_BYPASS,
    dev_auth_token,
    env_bool,
)
from backend.db.constants import UserRole
from backend.services import _auth_shared
from backend.services._session import session
from backend.services.actor import Actor

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.identity import User

logger = logging.getLogger(__name__)

# auto_error=False so missing Authorization header falls through to cookie auth
# instead of immediately returning 401.
_bearer = HTTPBearer(auto_error=False)


async def validate_token(token: str, db: AsyncSession) -> dict:
    """Validate a raw JWT string against the tenant-configured OIDC provider.

    Reads issuer, JWKS URI (via discovery), and audience from tenant_config.
    Raises HTTPException(401) if OIDC is not configured or the token is invalid.
    """
    exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )

    settings = await load_oidc_settings(db)
    if settings is None:
        logger.debug("JWT validation failed: OIDC not configured in tenant_config")
        raise exc

    try:
        discovery = await discover(settings.issuer)
    except Exception:
        logger.debug("JWT validation failed: OIDC discovery error", exc_info=True)
        raise exc from None

    jwks_uri = discovery.get("jwks_uri")
    if not jwks_uri:
        logger.debug("JWT validation failed: no jwks_uri in discovery document")
        raise exc

    client = get_jwks_client(jwks_uri)

    try:
        signing_key = client.get_signing_key_from_jwt(token)
    except Exception:
        logger.debug("JWT signing key lookup failed", exc_info=True)
        raise exc from None

    return jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256"],
        issuer=settings.issuer,
        audience=settings.audience,
    )


async def resolve_idp_user(token: str, db: AsyncSession) -> User:
    """The legacy IdP-JWT bearer fallback, for HTTP and both WebSockets.

    token -> validated claims -> ``sub`` -> the user, refusing (``ValueError``,
    callers treat every message alike) when ``auth_sources`` is ``local``, the
    token does not validate, it has no ``sub``, or the user is missing or
    inactive. One resolver so the three bearer paths cannot drift again. Still
    to come with the fallback's removal: it has no logout or
    ``credential_version`` revocation.
    """
    if not await _auth_shared.sso_login_allowed(db):
        raise ValueError("SSO sign-in is disabled (auth_sources is 'local')")
    try:
        claims = await validate_token(token, db)
    except Exception:
        raise ValueError("Token validation failed") from None
    subject = claims.get("sub")
    if not subject:
        raise ValueError("Missing sub claim")
    user = await _auth_shared.get_user_by_sso_subject(db, subject)
    if user is None or not user.active:
        raise ValueError("User not found or inactive")
    return user


def _warn_if_dev_token_with_bypass_disabled(token: str) -> None:
    """Log a clear WARNING when the dev token arrives but DEV_AUTH_BYPASS is off.

    Saves operators from debugging silent 401s caused by bypass being enabled
    in only one of the backend / Electron processes.
    """
    bypass_enabled = env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)
    if bypass_enabled:
        return
    dev_token = dev_auth_token()
    if token == dev_token:
        logger.warning(
            "Received dev token but DEV_AUTH_BYPASS=true is not set in this backend's "
            "environment. Set DEV_AUTH_BYPASS=true in backend/.env.dev and restart the backend "
            "to enable dev sign-in."
        )


async def authenticate_admin_ws(token: str | None) -> Actor:
    """Authenticate a WS bearer token and require the resolved user to be an admin.

    Moved from ``backend/api/admin/agent_ws.py::_authenticate_admin`` so the WS route imports no
    SQLAlchemy — this function owns its
    session (the seam) and returns a frozen ``Actor``, mirroring
    ``get_current_user``'s boundary contract.

    A faithful duplication of ``chat.py::_auth``'s bearer-token branch (there
    is no cookie/CSRF path here — the admin portal never uses one), PLUS the
    same admin-role gate ``backend.api.admin.deps.get_admin_user`` enforces on
    every HTTP admin route. Raises ``ValueError`` on ANY failure — missing
    token, invalid/expired token, unknown user, or a non-admin role. Callers
    MUST treat every exception identically (reject the connection); this
    function never returns a non-admin actor. Deliberately NOT unified with
    ``chat.py::_auth`` — changing this function must not be able to change
    ``/ws/chat``'s auth behavior.
    """
    if not token:
        raise ValueError("Missing auth credentials")

    async with session() as db:
        bypass_enabled = env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)
        dev_token = dev_auth_token()
        if bypass_enabled and token == dev_token:
            logger.warning(
                "DEV AUTH BYPASS used — admin agent WebSocket authenticated as dev admin"
            )
            user = await get_or_create_dev_admin(db)
        else:
            _warn_if_dev_token_with_bypass_disabled(token)

            # (1) Try CollHive session token first.
            session_id = parse_session_token(token)
            if session_id is not None:
                try:
                    _, user = await load_and_renew_session(token, db, check_csrf=False)
                except Exception:
                    raise ValueError("Session validation failed") from None
            else:
                # (2) Fall back to IdP-JWT (removed).
                user = await resolve_idp_user(token, db)

        actor = await Actor.for_user(db, user)  # role is the EFFECTIVE one
        if actor.role != UserRole.ADMIN:
            raise ValueError("Admin access required")
        return actor


async def get_current_user(
    request: Request,
    response: Response,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Actor:
    """FastAPI dependency — validates Bearer JWT or session cookie.

    Opens its OWN session rather than taking ``Depends(get_db)``.
    FastAPI holds a yielded dependency session open until the response is sent,
    so every request was checking out TWO pooled connections at once — this one
    for the whole request, plus whatever the route's service opened on top.
    Against the default pool (``pool_size=5 + max_overflow=10``) that is
    hold-and-wait at 15 concurrent requests, resolving only when the 30s
    ``pool_timeout`` expires into a burst of 500s.

    ``test_connection_per_request.py`` pins this at one — for user routes AND
    admin routes: ``backend/api/admin/deps.py``'s ``get_admin_user`` is a pure
    check on the returned ``Actor`` with no session of its own.

    **Returns an ``Actor``** (``backend/services/actor.py``), never an ORM
    ``User``. Every auth path — dev bypass, CollHive session token, IdP-JWT,
    session cookie — loads the caller's ``User`` inside this function's
    session and builds the frozen value object before the session closes, so
    nothing ORM escapes this boundary. (Earlier this returned a
    DETACHED ``User``, whose mutate-and-commit-elsewhere failure mode was
    SILENT — the write was discarded and the request returned 200. That hazard
    is now structurally gone at this boundary.) A route that needs fields
    beyond the ``Actor`` (e.g. ``created_at``) loads fresh state in its own
    session by ``actor.id`` — see ``backend/api/me.py``.

    Both write paths below (``get_or_create_dev_admin`` and
    ``load_and_renew_session``) commit internally, so the sliding-renewal write
    is durable regardless of this session's lifecycle.

    Bearer branch ordering:
      1. Dev-bypass (unchanged).
      2. CollHive session token — if the credential parses as {uuid}.{64-hex},
         verify HMAC, load session (cookie or bearer transport), sliding renewal.
         Malformed-but-session-shaped tokens fall through safely to (3).
      3. IdP-JWT validation (Electron's existing tokens kept working until removed).

    Falls back to the employee web app's session cookie when no Authorization header is present.
    """
    async with session() as db:
        # ── Bearer / dev-bypass path ──────────────────────────────────────────
        if credentials is not None:
            bypass_enabled = env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS)
            dev_token = dev_auth_token()
            if bypass_enabled and credentials.credentials == dev_token:
                logger.warning("DEV AUTH BYPASS used — request authenticated as dev admin")
                dev_user = await get_or_create_dev_admin(db)
                return await Actor.for_user(db, dev_user)

            _warn_if_dev_token_with_bypass_disabled(credentials.credentials)

            # ── (2) CollHive session token ──────────────────────────────────────
            # Quick parse: does it look like {uuid}.{64-hex}?
            # Falls through to IdP-JWT if not session-shaped or HMAC fails.
            session_id = parse_session_token(credentials.credentials)
            if session_id is not None:
                user = None
                try:
                    # load_and_renew_session raises HTTPException on any failure.
                    # NO CSRF check on bearer path.
                    _, user = await load_and_renew_session(
                        credentials.credentials, db, check_csrf=False
                    )
                except HTTPException:
                    # Session not found, expired, or user inactive — raise immediately.
                    raise
                except Exception:
                    # Unexpected error — log and fall through to IdP-JWT for resilience.
                    logger.debug(
                        "CollHive session validation raised unexpectedly; "
                        "falling through to IdP-JWT",
                        exc_info=True,
                    )
                if user is not None:
                    logger.debug("Authenticated user=%s via=collhive-session", user.email)
                    return await Actor.for_user(db, user)

            # ── (3) IdP-JWT fallback (removed) ─────────────────────────
            exc = HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token",
                headers={"WWW-Authenticate": "Bearer"},
            )

            try:
                user = await resolve_idp_user(credentials.credentials, db)
            except Exception:
                logger.debug("IdP-JWT authentication failed", exc_info=True)
                raise exc from None

            logger.debug("Authenticated user=%s via=jwt", user.email)
            return await Actor.for_user(db, user)

        # ── Session cookie path (employee web app) ─────────────────────────────
        from backend.auth.session import _get_current_user_from_session_core

        return await _get_current_user_from_session_core(request, response, db)
