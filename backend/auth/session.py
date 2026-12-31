"""Session validation for the employee web app (cookie) and native (bearer) sessions.

Cookie format: "{session_id}.{hmac_sha256(session_id, signing_key)}"
Bearer format: same string — stored in Authorization: Bearer header or sent as the WS first
frame (or, deprecated, the WS ?token= param).

The session_id is a UUID.  The signature uses the WEB_SESSION_SIGNING_KEY env var.
Token format is identical for cookie and bearer; HMAC provides integrity without
storing secrets server-side.

Cookie name: ``collhive_web_session`` (one name only; the old alias was
removed).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import HTTPException, Request, Response, status

from backend.constants import (
    BEARER_SESSION_SLIDING_DAYS,
    DEFAULT_WEB_SESSION_SIGNING_KEY,
    ENV_ENVIRONMENT,
    ENV_WEB_SESSION_SIGNING_KEY,
    env_str,
)
from backend.db.constants import SessionTransport
from backend.services import _auth_shared
from backend.services._session import session as _seam_session
from backend.services.actor import Actor

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.identity import User, WebSession

logger = logging.getLogger(__name__)

# Cookie (web) sessions use a 12-hour idle TTL.
_SESSION_IDLE_TTL = timedelta(hours=12)
# Bearer (native) sessions use the configured sliding window.
_BEARER_SESSION_SLIDING_TTL = timedelta(days=BEARER_SESSION_SLIDING_DAYS)

_COOKIE_NAME = "collhive_web_session"
_CSRF_COOKIE_NAME = "collhive_csrf"


def _signing_key() -> str:
    return env_str(ENV_WEB_SESSION_SIGNING_KEY, DEFAULT_WEB_SESSION_SIGNING_KEY)


def build_cookie_value(session_id: UUID) -> str:
    """Build the signed token string for *session_id*.

    Used for both cookie values and bearer tokens — the format is identical.
    """
    sig = hmac.new(
        _signing_key().encode(),
        str(session_id).encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"{session_id}.{sig}"


# Public alias so callers don't need to know the internal name.
build_bearer_token = build_cookie_value


def _verify_signature(session_id_str: str, sig: str) -> bool:
    expected = hmac.new(
        _signing_key().encode(),
        session_id_str.encode(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def parse_session_token(token: str) -> UUID | None:
    """Parse and verify a session token string.

    Returns the session UUID on success, or None if the token does not match
    the expected format or the HMAC is invalid.  Never raises — callers use
    the None return to fall through to the next auth branch.
    """
    try:
        session_id_str, sig = token.rsplit(".", 1)
        # Quick format check: sig should be 64 hex chars (SHA-256 hex digest).
        if len(sig) != 64:
            return None
        session_id = UUID(session_id_str)
    except (ValueError, AttributeError):
        return None

    if not _verify_signature(session_id_str, sig):
        return None

    return session_id


async def load_and_renew_session(
    token: str,
    db: AsyncSession,
    csrf_to_check: str | None = None,
    check_csrf: bool = False,
) -> tuple[WebSession, User]:
    """Parse the token, verify HMAC, load+validate the session row, slide last_active_at.

    Transport-agnostic:
    - cookie (transport='cookie'): 12-hour idle window, CSRF enforced when check_csrf=True.
    - bearer (transport='bearer'): 30-day sliding window, NO CSRF check.

    Raises HTTPException(401/403) on any validation failure.
    """
    try:
        session_id_str, sig = token.rsplit(".", 1)
        session_id = UUID(session_id_str)
    except (ValueError, AttributeError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Malformed session token") from None

    if not _verify_signature(session_id_str, sig):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session signature")

    web_session = await _auth_shared.get_web_session(db, session_id)
    if web_session is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session not found")

    now = datetime.now(UTC)

    absolute = web_session.absolute_expires_at
    if absolute.tzinfo is None:
        absolute = absolute.replace(tzinfo=UTC)
    if now >= absolute:
        await _auth_shared.delete_web_session(db, web_session)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired")

    last_active = web_session.last_active_at
    if last_active.tzinfo is None:
        last_active = last_active.replace(tzinfo=UTC)

    # Idle-window check depends on transport.
    is_bearer = web_session.transport == SessionTransport.BEARER
    idle_ttl = _BEARER_SESSION_SLIDING_TTL if is_bearer else _SESSION_IDLE_TTL
    if now >= last_active + idle_ttl:
        await _auth_shared.delete_web_session(db, web_session)
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session idle timeout")

    # CSRF is only enforced on cookie sessions; bearer sessions never carry a CSRF token.
    if check_csrf and not is_bearer:
        if csrf_to_check != str(web_session.csrf_token):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid CSRF token")

    # Load the user BEFORE committing the renewal: the
    # commit is then this function's LAST database operation, so the caller's
    # session has no open transaction and its pooled connection goes back to
    # the pool when we return. The old order (commit, then db.get(User))
    # re-checked the connection out for a post-commit SELECT and left that
    # transaction open — a caller that then triggered a service-layer read
    # (e.g. the chat capability gate's seam session) held TWO pooled
    # connections at once, the exact hold-and-wait hazard the one-connection-per-request
    # rule exists to remove (pinned by test_connection_per_request.py).
    # expire_on_commit=False keeps the returned rows' attributes readable.
    user = await _auth_shared.renew_session_and_load_user(db, web_session, now)

    if user is None or not user.active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not found or inactive")

    # Credential-version staleness check: a password change
    # (setup or self-service) bumps users.credential_version — this session's
    # OWN snapshot, taken at mint time, no longer matches, so it is revoked
    # immediately rather than waiting for its idle/absolute timeout. A no-op
    # comparison for every SSO session (nothing ever bumps an oidc user's
    # credential_version) and for every session from before local accounts (both sides default
    # to 1).
    if web_session.credential_version != user.credential_version:
        await _auth_shared.delete_web_session(db, web_session)
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Session invalidated — credentials changed. Please sign in again.",
        )

    return web_session, user


# Keep the old private name as an alias so existing callers keep working without change.
_load_and_renew_session = load_and_renew_session


async def _get_current_user_from_session_core(
    request: Request, response: Response, db: AsyncSession
) -> Actor:
    """The actual cookie-auth logic, running on a CALLER-SUPPLIED session.

    Shared by the two callers that need different session-ownership shapes:
    ``get_current_user_from_session`` below (a bare FastAPI dependency, which
    owns its session) and ``backend/auth/jwt.py``'s ``get_current_user`` cookie
    fallback (which already owns a session for the whole request and must not
    open a second one — see ``test_connection_per_request.py``).
    """
    cookie = request.cookies.get(_COOKIE_NAME)
    if not cookie:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing session cookie")

    csrf_header = request.headers.get("X-CollHive-Csrf")
    check_csrf = request.method not in ("GET", "HEAD", "OPTIONS")

    web_session, user = await load_and_renew_session(
        cookie, db, csrf_to_check=csrf_header, check_csrf=check_csrf
    )
    actor = await Actor.for_user(db, user)

    is_secure = _is_secure()
    response.set_cookie(
        _COOKIE_NAME,
        build_cookie_value(web_session.id),
        httponly=True,
        samesite="lax",
        secure=is_secure,
        max_age=int(_SESSION_IDLE_TTL.total_seconds()),
    )
    response.set_cookie(
        _CSRF_COOKIE_NAME,
        str(web_session.csrf_token),
        httponly=False,
        samesite="lax",
        secure=is_secure,
        max_age=int(_SESSION_IDLE_TTL.total_seconds()),
    )

    logger.debug("Session auth: user=%s session=%s", user.email, web_session.id)
    return actor


async def get_current_user_from_session(
    request: Request,
    response: Response,
) -> Actor:
    """FastAPI dependency — validates the session cookie and CSRF on mutating requests.

    Opens its OWN session via the service-layer seam rather than
    taking ``Depends(get_db)`` — mirrors ``get_current_user``'s boundary
    contract (one connection per request; see that function's docstring in
    ``backend/auth/jwt.py``). Returns an ``Actor``, never an ORM
    ``User``.
    """
    async with _seam_session() as db:
        return await _get_current_user_from_session_core(request, response, db)


async def validate_ws_session(
    cookie_value: str,
    csrf_param: str | None,
    db: AsyncSession,
) -> User:
    """Validate session for a WebSocket upgrade (no Response object available)."""
    _, user = await load_and_renew_session(
        cookie_value, db, csrf_to_check=csrf_param, check_csrf=True
    )
    return user


def _is_secure() -> bool:
    return env_str(ENV_ENVIRONMENT, "").lower() in ("production", "prod")
