"""OAuth 2.0 Authorization Code consent flow helpers.

the raw queries this module used to write inline now live in
``backend/services/_oauth_consent.py`` (private, db-taking — see that
module's docstring). This file keeps ALL of the flow orchestration —
state/TTL handling, the IdP HTTP exchange, URL construction, exception
raising, and every commit/delete-on-instance call (which need no
sqlalchemy/model import of their own) — and stays db-taking on purpose:
``begin_consent`` shares the caller's session/transaction, and
``complete_consent`` must keep committing internally on every exit path,
exactly as before.

**The initiating app claims the result.** The callback is
unauthenticated, and ``state`` alone does not tie the browser that COMPLETES
a consent to the user who STARTED it — a forwarded authorize link completed by
someone else used to store their IdP account as the starter's credential. So
``complete_consent`` no longer writes ``oauth_tokens``: it exchanges the code
and keeps the result unclaimed (encrypted) on the pending row, returning a
one-time claim handle that only the completing window receives.
``claim_consent`` — behind an authenticated endpoint — stores the token only
when the caller is the user who started the consent.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlencode
from uuid import UUID

import httpx
from fastapi import HTTPException

from backend.constants import (
    OAUTH_CALLBACK_MESSAGE_TYPE,
    OAUTH_CLAIM_HANDLE_BYTES,
    OAUTH_CLAIM_PARAM,
)
from backend.db.constants import OauthEventType
from backend.oauth.protocol import (
    PKCE_METHOD_S256,
    OAuthTokenResponseError,
    code_challenge_s256,
    needs_client_secret,
    new_code_verifier,
    post_token_request,
    split_scope,
    token_client_auth,
)
from backend.services import _oauth_consent
from backend.services._tenant_config_urls import get_public_url
from backend.services.credential_crypto import credential_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)

_CONSENT_TTL = timedelta(minutes=5)

# Shown on the callback page when the token endpoint's reply
# could not be read (the page prefixes "Could not complete connection: ").
TOKEN_REPLY_UNREADABLE_MESSAGE = "The sign-in provider's reply couldn't be read."


class OAuthConsentRequired(Exception):
    """Raised when OAuth consent is needed for an MCP server."""

    def __init__(
        self,
        mcp_server_id: UUID,
        mcp_server_name: str,
        reason: str = "initial",
    ) -> None:
        super().__init__(f"OAuth consent required for {mcp_server_name!r}")
        self.mcp_server_id = mcp_server_id
        self.mcp_server_name = mcp_server_name
        self.reason = reason


class TokenExchangeFailed(HTTPException):
    """The code exchange yielded no token.

    An ``HTTPException`` (400) like every other ``complete_consent`` failure,
    so the callback renders its ``detail`` — a readable message naming the
    IdP's ``error_description`` / ``error`` when it gave one. ``complete_consent``
    has already logged the failure (server id, HTTP status, IdP error code —
    never the reply body), so the callback does not log the detail again.
    """

    def __init__(self, detail: str, *, status_code: int, error: str | None) -> None:
        super().__init__(400, detail)
        self.idp_status_code = status_code
        self.idp_error = error


def _token_exchange_failure(server_name: str, exc: OAuthTokenResponseError) -> TokenExchangeFailed:
    """The callback-page message for a failed exchange."""
    if exc.kind == "idp_error":
        reason = exc.error_description or exc.error
        suffix = f" ({exc.error})" if exc.error_description else ""
        detail = f"{server_name} refused the sign-in: {reason}{suffix}"
    elif exc.kind == "http_status":
        detail = f"Token exchange failed: IdP returned HTTP {exc.status_code}"
    elif exc.kind == "missing_access_token":
        detail = "Token exchange response missing access_token"
    else:
        detail = TOKEN_REPLY_UNREADABLE_MESSAGE
    return TokenExchangeFailed(detail, status_code=exc.status_code, error=exc.error)


class ConsentClaimRefused(Exception):
    """Raised by ``claim_consent`` when a claim handle stores nothing.

    ``reason`` is ``unknown`` (no completed consent has that handle — never
    issued, already claimed, or reaped), ``expired`` (the consent window
    closed), or ``not_initiator`` (the caller is not the user who started the
    consent). Callers answer all three identically, so a refusal tells the
    caller nothing about someone else's consent; the reason is for logs and
    tests only.
    """

    def __init__(self, reason: Literal["unknown", "expired", "not_initiator"]) -> None:
        super().__init__(f"OAuth consent claim refused ({reason})")
        self.reason = reason


@dataclass(frozen=True)
class ClaimedConsent:
    """What a successful claim stored: the server the token is for."""

    mcp_server_id: UUID
    mcp_server_display_name: str


def claim_handle_sha256(handle: str) -> str:
    """The stored form of a claim handle — the handle itself is never stored."""
    return hashlib.sha256(handle.encode("utf-8")).hexdigest()


_EVENT_TYPE_BY_REASON = {
    "initial": OauthEventType.CONSENT_INITIAL,
    "renewal": OauthEventType.CONSENT_RENEWAL,
    "insufficient_scope": OauthEventType.CONSENT_SCOPE_EXPANSION,
}


def _is_expired(expires_at: datetime) -> bool:
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return datetime.now(UTC) >= expires_at


async def get_server_for_consent(db: AsyncSession, server_id: UUID) -> McpServer | None:
    """Load the ORM ``McpServer`` row a ``begin_consent`` call needs, or None.

    Extracted from ``backend/api/chat.py``'s ``OAuthConsentRequired`` handler
    so the chat WS module writes no queries. Returns the ORM row
    deliberately: ``begin_consent`` (this module, a later slice) takes
    the row on the same session, and the lookup + consent-begin must share
    one session/transaction exactly as before.
    """
    return await _oauth_consent.get_mcp_server(db, server_id)


async def begin_consent(
    db: AsyncSession,
    user_id: uuid.UUID,
    server: McpServer,
    reason: Literal["initial", "renewal", "insufficient_scope"],
    original_request_context: dict,
) -> tuple[str, str]:
    """Insert a consent-pending row and build the IdP authorize URL.

    Takes the user's id, not the ORM row: the chat turn calls
    this after its session may have been rolled back mid-turn, which expires
    every instance the session holds — reading ``user.id`` off an expired row
    on an async session raises ``MissingGreenlet``.

    PKCE: when the server is marked PKCE-capable
    (``oauth_pkce_s256`` — its authorization server advertised ``S256``) a
    fresh RFC 7636 ``code_verifier`` is stored on the pending row and its
    S256 challenge is sent; ``complete_consent`` sends the verifier at the
    exchange. One flow for the chat's ``needs_consent`` and the admin's
    ``connect-my-account`` alike. The verifier never leaves the server and
    is bound to this single-use ``state`` row.

    Returns (authorize_url, state_uuid_str).
    """
    state = uuid.uuid4()
    expires_at = datetime.now(UTC) + _CONSENT_TTL
    # Read before the commit below expires the row's attributes.
    server_id = server.id
    authorize_endpoint = server.oauth_authorize_url
    client_id = server.oauth_client_id
    scopes = list(server.oauth_scopes or [])
    resource = server.oauth_resource
    verifier = new_code_verifier() if server.oauth_pkce_s256 else None

    _oauth_consent.add_consent_pending(
        db,
        state=state,
        user_id=user_id,
        mcp_server_id=server_id,
        original_request_context={
            **original_request_context,
            "reason": reason,
        },
        expires_at=expires_at,
        pkce_code_verifier=verifier,
    )
    await db.commit()

    public_url = await get_public_url(db)
    redirect_uri = f"{public_url}/api/oauth/mcp/{server_id}/callback"

    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(scopes),
        "state": str(state),
    }
    # RFC 8707: a discovered server names its resource.
    if resource:
        params["resource"] = resource
    if verifier is not None:
        params["code_challenge"] = code_challenge_s256(verifier)
        params["code_challenge_method"] = PKCE_METHOD_S256
    # A discovered authorization endpoint may already carry a query string.
    separator = "&" if "?" in (authorize_endpoint or "") else "?"
    authorize_url = f"{authorize_endpoint}{separator}{urlencode(params)}"
    return authorize_url, str(state)


async def complete_consent(
    db: AsyncSession,
    server_id: UUID,
    code: str,
    state_str: str,
) -> str:
    """Validate state, exchange the code, and keep the result UNCLAIMED.

    this does NOT write ``oauth_tokens``. The exchange result
    (tokens, expiry, granted scopes) is encrypted onto the pending row with a
    one-time claim handle's hash, and the handle is returned for the callback
    to hand to the completing window only. ``claim_consent`` stores the token
    once the app that started the consent claims it as its own user.

    Raises HTTPException on any validation or exchange failure. A state whose
    result is already waiting for its claim is refused like an unknown one
    (one exchange per state).
    """
    try:
        state_uuid = uuid.UUID(state_str)
    except ValueError as exc:
        raise HTTPException(400, "Invalid state parameter") from exc

    pending = await _oauth_consent.get_consent_pending(db, state_uuid)
    if pending is None or pending.completed_at is not None:
        raise HTTPException(400, "Invalid or expired state")

    if _is_expired(pending.expires_at):
        await db.delete(pending)
        await db.commit()
        raise HTTPException(400, "Consent state has expired — please try again")

    if pending.mcp_server_id != server_id:
        raise HTTPException(400, "State / server mismatch")

    server = await _oauth_consent.get_mcp_server(db, server_id)
    if server is None:
        raise HTTPException(400, "MCP server not found")

    public_url = await get_public_url(db)
    redirect_uri = f"{public_url}/api/oauth/mcp/{server_id}/callback"

    # Decrypt client secret via pgcrypto. A public client
    # (token_endpoint_auth_method 'none') has none and needs none.
    dek = credential_key()
    client_secret = await _oauth_consent.decrypt_client_secret(db, dek, server_id)
    auth_method = server.oauth_token_endpoint_auth_method
    if needs_client_secret(auth_method) and not client_secret:
        raise HTTPException(500, "MCP server has no client secret configured")
    auth_fields, auth_headers = token_client_auth(
        auth_method, server.oauth_client_id, client_secret
    )

    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        **auth_fields,
    }
    if server.oauth_resource:
        form["resource"] = server.oauth_resource
    # PKCE: the verifier begin_consent stored for this state.
    if pending.pkce_code_verifier:
        form["code_verifier"] = pending.pkce_code_verifier

    # Exchange authorization code for tokens (Accept JSON, read
    # a form-encoded reply too, an ``error`` field is a failure even on 200).
    server_display_name = server.display_name
    try:
        async with httpx.AsyncClient(timeout=15.0) as http:
            token = await post_token_request(http, server.oauth_token_url, form, auth_headers)
    except OAuthTokenResponseError as exc:
        logger.warning(
            "OAuth code exchange failed for server %s: %s, HTTP %s, IdP error %s",
            server_id,
            exc.kind,
            exc.status_code,
            exc.error,
        )
        raise _token_exchange_failure(server_display_name, exc) from None

    token_expires_at = (
        datetime.now(UTC) + timedelta(seconds=token.expires_in) if token.expires_in else None
    )
    granted_scopes = split_scope(token.scope) or (server.oauth_scopes or [])

    result_json = json.dumps(
        {
            "access_token": token.access_token,
            "refresh_token": token.refresh_token,
            "expires_at": token_expires_at.isoformat() if token_expires_at else None,
            "scopes": list(granted_scopes),
        }
    )
    handle = secrets.token_urlsafe(OAUTH_CLAIM_HANDLE_BYTES)
    stored = await _oauth_consent.store_unclaimed_result(
        db,
        state=state_uuid,
        result_json=result_json,
        dek=dek,
        claim_handle_sha256=claim_handle_sha256(handle),
    )
    if not stored:
        # A concurrent callback for the same state completed first.
        await db.rollback()
        raise HTTPException(400, "Invalid or expired state")
    await db.commit()
    return handle


async def claim_consent(db: AsyncSession, handle: str, user_id: UUID) -> ClaimedConsent:
    """Store a completed consent's token for *user_id* — only if they started it.

    The binding invariant: the token lands in ``oauth_tokens``
    only for the pending row's ``user_id``. One transaction, the row locked
    by its handle's hash: an unknown handle (never issued, already claimed,
    reaped) and an expired one are refused; a claim by anyone else is
    refused, the result discarded (the row is deleted — it holds someone's
    IdP account bound to the wrong CollHive user) and recorded as a
    ``consent_claim_refused`` audit event. On success the token is upserted,
    the consent's ``initial``/``renewal``/``scope_expansion`` audit event is
    written (claim time is when a credential is actually stored), and the row
    is consumed. Commits on every exit path that changes a row.

    Raises ``ConsentClaimRefused``.
    """
    pending = await _oauth_consent.lock_pending_by_claim_handle(db, claim_handle_sha256(handle))
    if pending is None:
        raise ConsentClaimRefused("unknown")

    if _is_expired(pending.expires_at):
        await db.delete(pending)
        await db.commit()
        raise ConsentClaimRefused("expired")

    server_id = pending.mcp_server_id
    owner_id = pending.user_id
    server = await _oauth_consent.get_mcp_server(db, server_id)
    if server is None:  # pragma: no cover — the FK cascades the row away
        await db.delete(pending)
        await db.commit()
        raise ConsentClaimRefused("unknown")
    server_name = server.display_name
    server_display_name = server.display_name

    if owner_id != user_id:
        _oauth_consent.add_audit_oauth_event(
            db,
            user_id=owner_id,
            mcp_server_id=server_id,
            mcp_server_name=server_name,
            event_type=OauthEventType.CONSENT_CLAIM_REFUSED,
            payload={"claimant_user_id": str(user_id), "reason": "not_initiator"},
        )
        await db.delete(pending)
        await db.commit()
        raise ConsentClaimRefused("not_initiator")

    dek = credential_key()
    result = json.loads(await _oauth_consent.decrypt_unclaimed_result(db, dek, pending.state))
    expires_at_raw = result.get("expires_at")
    await _oauth_consent.delete_oauth_token_row(db, owner_id, server_id)
    await _oauth_consent.insert_oauth_token_row(
        db,
        user_id=owner_id,
        mcp_server_id=server_id,
        access_token=result["access_token"],
        refresh_token=result.get("refresh_token"),
        dek=dek,
        token_expires_at=datetime.fromisoformat(expires_at_raw) if expires_at_raw else None,
        scopes=list(result.get("scopes") or []),
    )

    reason = (pending.original_request_context or {}).get("reason", "initial")
    _oauth_consent.add_audit_oauth_event(
        db,
        user_id=owner_id,
        mcp_server_id=server_id,
        mcp_server_name=server_name,
        event_type=_EVENT_TYPE_BY_REASON.get(reason, OauthEventType.CONSENT_INITIAL),
    )

    # Consume the pending row (single use).
    await db.delete(pending)
    await db.commit()
    return ClaimedConsent(mcp_server_id=server_id, mcp_server_display_name=server_display_name)


def _js(value: object) -> str:
    """A JSON literal safe to inline in a ``<script>`` block."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _post_to_opener_js(
    server_id: str,
    origins: list[str],
    *,
    success: bool,
    read_handle: bool,
    on_opener_js: str = "",
) -> str:
    """The script that posts the consent result to the window that opened
    this one — once per allowed CollHive origin, NEVER ``*``: a
    browser delivers a message only to an opener whose origin equals the
    target, so a page elsewhere that opened the authorize URL as a popup
    receives nothing. The claim handle, when there is one, is read from this
    page's URL fragment (never rendered into the HTML).

    The fragment (and any query) is stripped from the address bar and
    history FIRST, unconditionally — before the opener check: a forwarded-link tab with no opener
    must not keep
    ``#collhive_claim=…`` where someone could ask for "the URL you landed on".
    The desktop app has already read the URL from its own window's
    navigation by then. *on_opener_js* runs only when there is an opener."""
    if read_handle:
        handle_js = (
            "var h=null;try{h=new URLSearchParams(window.location.hash.slice(1)).get("
            + _js(OAUTH_CLAIM_PARAM)
            + ");}catch(e){}"
        )
        success_js = "!!h"
    else:
        handle_js = "var h=null;"
        success_js = "true" if success else "false"
    return (
        "(function(){"
        "var origins="
        + _js(origins)
        + ";"
        + handle_js
        + "try{history.replaceState(null,'',window.location.pathname);}catch(e){}"
        "if(!window.opener){return;}"
        + on_opener_js
        + "var msg={type:"
        + _js(OAUTH_CALLBACK_MESSAGE_TYPE)
        + ","
        "success:" + success_js + ","
        "server_id:" + _js(server_id) + ","
        "claim_handle:h};"
        "for(var i=0;i<origins.length;i++){"
        "try{window.opener.postMessage(msg,origins[i]);}catch(e){}}"
        "setTimeout(function(){window.close()}," + ("500" if success else "3000") + ");"
        "})();"
    )


_P = "font-family:sans-serif;padding:24px"
_P_MUTED = "font-family:sans-serif;padding:0 24px;color:#555"


def render_oauth_done(server_id: str, origins: list[str]) -> str:
    """The page the callback redirects to on success.

    Holds no secret: the claim handle is in the URL fragment the callback
    redirected to (``#collhive_claim=…``), which never reaches a server; the
    script strips it from the address bar first. A popup (web chat, admin)
    posts it to its opener — restricted to *origins* — shows "Signed in" and
    closes; the desktop app's own window reads it from the URL and closes. A
    tab nobody opened (a forwarded link) keeps the default copy: nothing was
    connected, close the tab — plus the "update the app" hint for an app too
    old to claim. The result then expires unclaimed.
    """
    show_opener = (
        "document.getElementById('collhive-no-opener').hidden=true;"
        "document.getElementById('collhive-opener').hidden=false;"
    )
    script = _post_to_opener_js(
        server_id, origins, success=True, read_handle=True, on_opener_js=show_opener
    )
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='referrer' content='no-referrer'><title>CollHive</title></head><body>"
        f"<div id='collhive-opener' hidden><p style='{_P}'>Signed in. Returning to CollHive…</p>"
        "</div>"
        "<div id='collhive-no-opener'>"
        f"<p style='{_P}'>This sign-in wasn't started from this browser's CollHive window. "
        "Nothing was connected. Close this tab.</p>"
        f"<p style='{_P_MUTED}'>If you were connecting from the CollHive desktop app and it asks "
        "you to connect again, update the app and try again.</p>"
        "</div>"
        "<script>" + script + "</script>"
        "</body></html>"
    )


def render_oauth_error(message: str, server_id: str = "", origins: list[str] | None = None) -> str:
    escaped = html.escape(message)
    script = _post_to_opener_js(server_id, list(origins or []), success=False, read_handle=False)
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>"
        f"<p style='font-family:sans-serif;padding:24px;color:#c00'>"
        f"Could not complete connection: {escaped}</p>"
        "<p style='font-family:sans-serif;padding:0 24px'>"
        "You can close this window and try again.</p>"
        "<script>" + script + "</script>"
        "</body></html>"
    )
