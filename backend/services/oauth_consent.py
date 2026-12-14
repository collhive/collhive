"""Service layer for the employee OAuth consent surfaces.

Owns the queries that ``backend/api/oauth_mcp.py`` used to write inline —
the mobile-return-URL registration/read against ``oauth_consent_pending``
and the consent-declined audit event. The OAuth *flow* itself (authorize-URL
construction, code exchange, token crypto) stays in ``backend/oauth/consent.py``
and ``backend/identity/tokens.py`` — a later slice; this module only
gives the router session-free entry points to it.

``complete_consent_flow`` is a thin session-owning wrapper around
``backend.oauth.consent.complete_consent``, which today raises
``HTTPException`` on validation/exchange failures. That exception passes
through here untranslated — deliberately: converting the oauth module's
errors to domain errors is that change's job, and the router's pre-existing
``except HTTPException`` handling must keep seeing the exact same shapes.

``complete_consent_flow`` returns the one-time claim handle (the
callback no longer stores a token), ``claim_consent_result`` is the
authenticated claim that stores it for the user who started the consent, and
``consent_message_origins`` is the closed set of CollHive origins the callback
pages may post a claim handle to.

``reap_expired_oauth_consent`` is the database half of
``backend/main.py``'s ``_oauth_consent_reaper`` background loop — the
``while True`` / ``asyncio.sleep`` / catch-and-log loop body stays in
``main.py`` (startup-lifecycle concern, not domain logic); only the
``DELETE`` moves here.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid as uuid_module
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm.attributes import flag_modified

from backend.constants import (
    DEFAULT_ADMIN_DOMAIN,
    ENV_ADMIN_DOMAIN,
    OAUTH_CLAIM_REFUSED_CODE,
    env_str,
)
from backend.db.constants import McpAuthType, McpServerKind, OauthEventType
from backend.db.models.configuration import McpServer
from backend.db.models.oauth_consent import OauthConsentPending
from backend.identity.tokens import write_audit_oauth_event
from backend.oauth.consent import (
    ClaimedConsent,
    ConsentClaimRefused,
    begin_consent,
    claim_consent,
    complete_consent,
)
from backend.oauth.discovery import is_production
from backend.services import _identity_tokens
from backend.services._session import session
from backend.services._tenant_config_urls import get_frontend_url, get_public_url
from backend.services.errors import NotFoundError, ValidationError

logger = logging.getLogger(__name__)

_CLAIM_REFUSED_MESSAGE = (
    "This connection could not be finished: it was already used, it expired, or it "
    "was started from another account. Start the connection again."
)


async def register_mobile_return_url(state: UUID, user_id: UUID, return_url: str) -> None:
    """Merge ``mobile_return_url`` into the pending consent row's request context.

    Raises ``NotFoundError`` when the pending row doesn't exist or belongs to
    a different user (the router surfaces both identically as 404 — no
    existence oracle for other users' states).
    """
    async with session() as db:
        pending: OauthConsentPending | None = await db.get(OauthConsentPending, state)
        if pending is None or pending.user_id != user_id:
            raise NotFoundError("Pending consent not found")

        # Merge mobile_return_url into the existing JSONB dict.
        # Reassign to a new dict so SQLAlchemy detects the mutation; flag_modified
        # ensures the column is marked dirty even if the dict identity didn't change.
        pending.original_request_context = {
            **(pending.original_request_context or {}),
            "mobile_return_url": return_url,
        }
        flag_modified(pending, "original_request_context")
        await db.commit()


async def get_mobile_return_url(state_str: str) -> str | None:
    """Return the registered ``mobile_return_url`` for the given state, or None.

    A non-UUID state string returns None (the callback treats it as "no
    mobile return registered" and falls back to the popup HTML pages).
    """
    try:
        state_uuid = uuid_module.UUID(state_str)
    except ValueError:
        return None
    async with session() as db:
        pending: OauthConsentPending | None = await db.get(OauthConsentPending, state_uuid)
        if pending is None:
            return None
        return (pending.original_request_context or {}).get("mobile_return_url")


async def begin_own_consent_flow(server_id: UUID, user_id: UUID) -> tuple[str, str]:
    """Start *user_id*'s own OAuth consent for *server_id* outside a chat turn.

    an admin connects their own account to an OAuth server from
    MCP Servers, so the manifest refresh and Test connection can run as
    them. The same ``begin_consent`` the chat's ``needs_consent`` frame
    uses — same pending row, authorize URL and callback — so the token
    lands as that user's own ``oauth_tokens`` row exactly as an employee's
    does. ``reason`` is ``renewal`` when a token row already exists (a
    reconnect), else ``initial``. Returns ``(authorize_url, state)``.

    Raises ``NotFoundError`` when the server doesn't exist and
    ``ValidationError`` (400) when it is not a native or service OAuth server, or has
    no authorize URL or client ID configured.
    """
    async with session() as db:
        server = await db.get(McpServer, server_id)
        if server is None:
            raise NotFoundError("MCP server not found")
        if (
            server.kind not in (McpServerKind.NATIVE_MCP, McpServerKind.SERVICE)
            or server.auth_type != McpAuthType.OAUTH
        ):
            raise ValidationError(
                f"{server.display_name!r} does not use OAuth — there is no account to connect",
                status_code=400,
            )
        # Never build "None?response_type=…" — an OAuth server
        # without its authorize URL or client ID cannot start a consent.
        if not server.oauth_authorize_url or not server.oauth_client_id:
            raise ValidationError(
                f"{server.display_name!r} has no OAuth authorize URL or client ID "
                "configured — complete its Authentication settings first",
                status_code=400,
            )
        has_row = await _identity_tokens.token_row_exists(db, user_id, server_id)
        return await begin_consent(
            db,
            user_id,
            server,
            "renewal" if has_row else "initial",
            {"source": "admin_mcp_servers"},
        )


async def complete_consent_flow(server_id: UUID, code: str, state: str) -> str:
    """Run the consent completion (state check, code exchange, result kept
    unclaimed) in a session this service owns and return the one-time claim
    handle (nothing is stored in ``oauth_tokens`` here). See the
    module docstring for the error contract —
    ``backend.oauth.consent.complete_consent``'s exceptions pass through
    unchanged."""
    async with session() as db:
        return await complete_consent(db, server_id, code, state)


async def claim_consent_result(handle: str, user_id: UUID) -> ClaimedConsent:
    """Claim a completed consent as *user_id*.

    The token is stored only when *user_id* started the consent. Every
    refusal — unknown, already claimed, expired, or someone else's — raises
    the same ``ValidationError`` (400, ``detail`` ``{code:
    "consent_claim_invalid", message}``), so it reveals nothing about another
    user's consent. A claim by someone other than the initiator is also
    written as a ``consent_claim_refused`` audit event and logged.
    """
    async with session() as db:
        try:
            return await claim_consent(db, handle, user_id)
        except ConsentClaimRefused as exc:
            if exc.reason == "not_initiator":
                logger.warning(
                    "OAuth consent claim refused: user %s claimed a consent another user started",
                    user_id,
                )
            else:
                logger.info("OAuth consent claim refused (%s) for user %s", exc.reason, user_id)
            raise ValidationError(
                _CLAIM_REFUSED_MESSAGE,
                status_code=400,
                detail={"code": OAUTH_CLAIM_REFUSED_CODE, "message": _CLAIM_REFUSED_MESSAGE},
            ) from exc


def _is_loopback(host: str) -> bool:
    """``localhost`` (and ``*.localhost``), 127.0.0.0/8 or ``::1``."""
    bare = host.strip("[]")
    if bare == "localhost" or bare.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def _origin_of(url: str) -> str | None:
    """``scheme://host[:port]`` of an http(s) URL, else None (``*``, ``file://``,
    a bare word — anything that is not a web origin is dropped)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host:  # an IPv6 literal
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        return None
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port and port != default_port else "")


async def consent_message_origins(extra_origins: Iterable[str] = ()) -> list[str]:
    """The CollHive origins a consent callback page may post a claim handle to.

    the page posts once per origin here and NEVER to ``*``, so
    only a CollHive window can receive the handle. Derived from server-side
    configuration only, never from the request: ``tenant_config.public_url``
    (the backend's own origin), ``tenant_config.frontend_url`` (the employee
    web app), the admin portal (``ADMIN_DOMAIN`` with ``public_url``'s
    scheme), and *extra_origins* — the backend's resolved CORS allowlist,
    whose origins already make credentialed API calls (it carries
    ``ADMIN_PORTAL_ORIGIN``/``WEB_ALLOWED_ORIGIN`` and the local dev
    origins). Only http(s) origins survive; order kept, duplicates dropped.
    In production a loopback origin (``localhost``, 127.0.0.0/8, ``::1``) is
    dropped too: a bare-metal install with no
    ``CORS_ALLOW_ORIGINS`` falls back to the dev defaults, and a page on the
    viewer's own machine is never a CollHive frontend there.
    """
    candidates: list[str] = []
    try:
        async with session() as db:
            public_url = await get_public_url(db)
            candidates.extend([public_url, await get_frontend_url(db)])
    except RuntimeError:
        public_url = None
    admin_domain = env_str(ENV_ADMIN_DOMAIN, DEFAULT_ADMIN_DOMAIN)
    if admin_domain and public_url:
        candidates.append(f"{urlsplit(public_url).scheme}://{admin_domain.strip()}")
    candidates.extend(extra_origins)
    drop_loopback = is_production()
    origins: list[str] = []
    for candidate in candidates:
        origin = _origin_of(candidate)
        if not origin or origin in origins:
            continue
        if drop_loopback and _is_loopback(urlsplit(origin).hostname or ""):
            continue
        origins.append(origin)
    return origins


async def record_consent_declined(
    server_id: UUID, user_id: UUID, payload: dict[str, Any] | None = None
) -> None:
    """Write the CONSENT_DECLINED audit event for an existing MCP server.

    Raises ``NotFoundError`` when the server doesn't exist. The audit write
    itself (``write_audit_oauth_event``) commits internally and never raises.
    """
    async with session() as db:
        server = await db.get(McpServer, server_id)
        if server is None:
            raise NotFoundError("MCP server not found")
        await write_audit_oauth_event(
            db,
            user_id,
            server_id,
            server.display_name,
            OauthEventType.CONSENT_DECLINED,
            payload,
        )


async def reap_expired_oauth_consent() -> int:
    """Delete every expired ``oauth_consent_pending`` row. Returns the count removed."""
    async with session() as db:
        result = await db.execute(
            text("DELETE FROM oauth_consent_pending WHERE expires_at < NOW()")
        )
        await db.commit()
        return result.rowcount
