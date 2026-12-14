"""Service layer for the employee web app's (apps/web) OIDC/PKCE flow.

Backs ``backend/api/auth_web.py``. Each route in that router does several
DISCRETE database steps interleaved with external HTTP calls to the IdP
(``backend.auth.oidc.discover``, the token-endpoint POST) — those external
calls and every bit of redirect/cookie-building logic deliberately STAY in
the router (several characterization tests patch ``backend.api.auth_web.discover``
and ``backend.api.auth_web.httpx.AsyncClient`` directly, which only works if
the router calls them itself). Only the raw database reads/writes move here,
one session-owning function per step — matching the commit boundaries the
pre-refactor handler already had, so this is a connection-topology change
(several short sessions instead of one ``Depends(get_db)`` held for the whole
request — the "several services, several MVCC snapshots" cost
``docs/claude-roles/CLAUDE-CODER.md`` documents as accepted), not a behavior change.

Two of these functions (``get_oidc_settings``/``create_pending_oidc_state``)
are reused directly by ``backend/api/auth_native.py`` — the native login flow
does the identical PKCE-state dance, just with ``return_url``/``platform``
set. Shared here rather than duplicated.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from backend.auth.oidc import OidcSettings, load_oidc_settings
from backend.db.constants import UserRole
from backend.services import _auth_shared
from backend.services._session import session
from backend.services._tenant_config_urls import get_frontend_url, get_public_url
from backend.services.errors import NotFoundError, ValidationError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PendingOidcState:
    """The DB-backed half of an in-flight PKCE dance."""

    code_verifier: str
    return_url: str | None
    platform: str | None


@dataclass(frozen=True)
class UpsertedUser:
    id: UUID
    email: str


@dataclass(frozen=True)
class WebSessionResult:
    id: UUID
    csrf_token: UUID


async def get_oidc_settings() -> OidcSettings | None:
    async with session() as db:
        return await load_oidc_settings(db)


async def get_public_url_value() -> str:
    async with session() as db:
        return await get_public_url(db)


async def get_frontend_url_value() -> str:
    async with session() as db:
        return await get_frontend_url(db)


async def create_pending_oidc_state(
    code_verifier: str,
    ttl: timedelta,
    *,
    return_url: str | None = None,
    platform: str | None = None,
) -> UUID:
    """Insert an ``oidc_pending_web`` row and return its state UUID."""
    state = uuid4()
    async with session() as db:
        await _auth_shared.create_oidc_pending(
            db,
            state=state,
            code_verifier=code_verifier,
            expires_at=datetime.now(UTC) + ttl,
            return_url=return_url,
            platform=platform,
        )
        await db.commit()
    return state


async def load_pending_oidc_state(state: UUID) -> PendingOidcState:
    """Load the pending PKCE state, or raise.

    Raises ``NotFoundError`` ("Invalid or expired state") when no such state
    exists, or ``ValidationError`` ("OIDC state expired — please try again",
    deleting the row first) when it has expired — two DISTINCT messages,
    matching the pre-refactor handler exactly.
    """
    async with session() as db:
        pending = await _auth_shared.get_oidc_pending(db, state)
        if pending is None:
            raise NotFoundError("Invalid or expired state")

        now = datetime.now(UTC)
        expires = pending.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if now >= expires:
            await db.delete(pending)
            await db.commit()
            raise ValidationError("OIDC state expired — please try again", status_code=400)

        return PendingOidcState(
            code_verifier=pending.code_verifier,
            return_url=pending.return_url,
            platform=pending.platform,
        )


async def delete_pending_oidc_state(state: UUID) -> None:
    """Unconditionally delete the pending row (regardless of exchange outcome).

    Mirrors the pre-refactor handler's ordering: called right after the IdP
    token-exchange HTTP call, before the response status is even checked, so
    the PKCE state can never be replayed against the IdP.
    """
    async with session() as db:
        await _auth_shared.delete_oidc_pending(db, state)
        await db.commit()


async def upsert_sso_user(sub: str, email: str, display_name: str) -> UpsertedUser:
    """Find-or-create the user for an IdP ``sub`` claim, on ONE session.

    Existing user (matched by ``sso_subject``): opportunistically refreshes
    ``email``/``display_name`` from non-empty CHANGED claims, skipping the
    email refresh (with a WARN) when the new email already belongs to a
    different user.

    New user: requires a non-blank ``email`` claim — raises ``ValidationError``
    (HTTP 400) otherwise — and is created with ``role='user'``; an admin promotes them from the
    Users page.
    """
    async with session() as db:
        user = await _auth_shared.get_user_by_sso_subject(db, sub)
        if user is not None:
            now = datetime.now(UTC)
            user.last_seen_at = now
            user.last_login_at = now
            if email and email != user.email:
                collision = await _auth_shared.get_user_by_email_excluding_subject(db, email, sub)
                if collision is not None:
                    logger.warning(
                        "Skipping email refresh for user sub=%s: "
                        "email %r already belongs to another user",
                        sub,
                        email,
                    )
                else:
                    user.email = email
            if display_name and display_name != user.display_name:
                user.display_name = display_name
            await db.commit()
            return UpsertedUser(id=user.id, email=user.email)

        # New user — validate that the IdP supplied a usable email address.
        if not email or not email.strip():
            raise ValidationError(
                "The identity provider did not supply an email for this user. "
                "Set an email on the IdP user (and ensure the 'email' scope is enabled "
                "for the client), then sign in again.",
                status_code=400,
            )

        user = await _auth_shared.create_user(
            db,
            email=email,
            display_name=display_name or email.split("@")[0],
            sso_subject=sub,
            role=UserRole.USER,
        )
        # This JIT-provisioning create IS this user's first successful
        # login — set last_login_at here too, not only on
        # a RETURNING user's login above.
        user.last_login_at = datetime.now(UTC)
        await db.commit()
        return UpsertedUser(id=user.id, email=user.email)


async def get_or_create_dev_admin_user() -> UpsertedUser:
    """Session-owning wrapper for the dev-bypass admin user (``/dev-login``).

    ``backend.auth.dev.get_or_create_dev_admin`` stays ``db``-taking (it is
    also called from within ``get_current_user``'s and
    ``authenticate_admin_ws``'s own already-open sessions) — this wrapper is
    the one caller that has no session of its own to hand it.
    """
    from backend.auth.dev import get_or_create_dev_admin

    async with session() as db:
        user = await get_or_create_dev_admin(db)
        return UpsertedUser(id=user.id, email=user.email)


async def mint_native_auth_code(user_id: UUID, platform: str | None) -> UUID:
    """Mint a single-use NativeAuthCode for the shared-callback native branch."""
    from backend.constants import NATIVE_AUTH_CODE_TTL_SECONDS

    async with session() as db:
        auth_code = await _auth_shared.create_native_auth_code(
            db,
            user_id=user_id,
            platform=platform,
            expires_at=datetime.now(UTC) + timedelta(seconds=NATIVE_AUTH_CODE_TTL_SECONDS),
        )
        await db.commit()
        return auth_code.code


async def create_web_session(user_id: UUID, *, absolute_ttl: timedelta) -> WebSessionResult:
    """Create a cookie-transport ``WebSession`` row (the web-flow session)."""
    async with session() as db:
        now = datetime.now(UTC)
        web_session = await _auth_shared.create_web_session(
            db,
            id=uuid4(),
            user_id=user_id,
            csrf_token=uuid4(),
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + absolute_ttl,
        )
        await db.commit()
        return WebSessionResult(id=web_session.id, csrf_token=web_session.csrf_token)


async def delete_session_by_cookie(cookie: str) -> None:
    """Best-effort session delete at logout — parses, looks up, deletes.

    Mirrors the pre-refactor handler's broad ``except Exception: pass``:
    logout must never fail because the cookie was malformed or the session
    row was already gone.
    """
    try:
        session_id_str = cookie.rsplit(".", 1)[0]
        session_id = UUID(session_id_str)
    except Exception:
        return
    try:
        async with session() as db:
            await _auth_shared.delete_web_session_by_id(db, session_id)
    except Exception:
        pass
