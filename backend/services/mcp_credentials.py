"""Static-credential auth-header resolution for MCP servers.

``backend.agents.groups.base::_resolve_auth`` used to return ``None`` for
every ``auth_type=static_api_key`` server ("column not yet in schema — no
injection for v1") — the stored key was decrypted nowhere and no outbound
call ever carried it. This module is the one place that gap is closed, for
every caller that needs a static credential turned into headers:

  - ``resolve_dispatch_auth_headers`` — the CHAT/AUTOMATION dispatch path,
    acting as a specific ``user_id`` (``backend.agents.groups.base``'s
    ``_resolve_auth``). For a ``per_user`` server with no stored credential
    for that user, raises ``CredentialRequired`` — the same shape/role as
    ``backend.oauth.consent.OAuthConsentRequired`` (a control-flow signal
    the caller propagates, never an "error"), but its OWN class: unlike
    OAuth consent it has no authorize-URL/redirect step, only a credential
    form (see ``backend/api/chat.py``'s ``needs_credential`` WS frame).
  - ``resolve_admin_auth_headers`` — every ADMIN-INITIATED call: manifest
    refresh (on create, on-demand, and the background refresher) and the
    admin's Test connection. A ``shared`` server sends its stored key. A
    ``per_user`` server NEVER uses a stored shared key
    (decision 2026-10-01 — a key left on a row from before that decision is
    ignored, and saving a server as per-user removes it): with an
    ``acting_user_id`` (every admin-initiated call EXCEPT the
    background refresher passes the calling admin's own id) it resolves as
    THAT ADMIN's own per-user credential — the exact same ``oauth_tokens``
    row an employee would store via ``PUT /api/me/tokens/{server_id}``,
    since an admin is also just a user. With no ``acting_user_id`` at all
    (the background refresher — it never acts as anyone) — or an
    ``acting_user_id`` whose own credential isn't stored — this returns a
    clear skip reason instead of guessing; the latter case also sets
    ``needs_admin_credential=True`` so a caller can offer "store your own
    credential" rather than just failing.

Neither resolver ever sends a ``per_user`` server's stored shared key:
``resolve_dispatch_auth_headers`` reads only the calling employee's own
credential for ``per_user``, and ``resolve_admin_auth_headers`` only the
acting admin's.

``resolve_dispatch_auth_headers`` returns ``None`` (no headers) for
``auth_type`` other than ``static_api_key`` — the dispatch path's OAuth token
lifecycle is ``backend.oauth.runtime.call_mcp_tool_with_auth``'s.
``resolve_admin_auth_headers`` also handles ``oauth``: a
``native_mcp`` OAuth server is called as the ACTING ADMIN's own OAuth token,
read through ``backend.oauth.runtime.resolve_oauth_token`` — the same token
path dispatch uses, refresh included — and sent as ``Authorization: Bearer``.
With no token stored the result carries ``needs_admin_oauth_connect=True`` so
the admin can connect their own account (the existing consent flow); with no
acting user at all (the background refresher) an OAuth server is skipped.

The credential itself is decrypted via ``backend.services.credential_crypto``
(the SAME pgcrypto ``PGCRYPTO_KEY`` every other platform credential uses) for
the shared case, and via ``backend.identity.tokens.get_user_token`` — the
SAME per-(user, server) ``oauth_tokens`` row/decrypt path OAuth tokens use —
for both the per-user-employee and admin-acting-as-themselves cases.
Neither the plaintext credential nor the built header is ever logged here.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol
from uuid import UUID

from backend.constants import SERVICE_FRESH_CONSENT_WINDOW_SECONDS
from backend.db.constants import McpAuthType, McpCredentialScheme, McpCredentialScope, McpServerKind
from backend.db.models.identity import User
from backend.identity.tokens import OAuthTransientError, get_user_token
from backend.mcp_client.client import McpCallError, build_static_auth_header
from backend.oauth.consent import OAuthConsentRequired
from backend.oauth.runtime import resolve_oauth_token
from backend.services import _identity_tokens
from backend.services.credential_crypto import decrypt_value

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

logger = logging.getLogger(__name__)


class CredentialRequired(Exception):
    """Raised when a per-user static credential is needed but not yet stored.

    Shaped like ``backend.oauth.consent.OAuthConsentRequired`` (same three
    identifying fields) so callers that already know how to propagate that
    signal as "pause this turn, ask to connect" need only add this class
    alongside it — never folded into a generic ``except Exception`` graceful
    handler. Deliberately a SEPARATE class, not a subclass: an
    ``OAuthConsentRequired`` handler unconditionally starts an OAuth
    authorize-URL redirect (``backend.oauth.consent.begin_consent``), which
    makes no sense for a credential this server has no OAuth endpoints for
    at all — see ``backend/api/chat.py``'s dedicated ``needs_credential``
    frame.
    """

    def __init__(self, mcp_server_id: UUID, mcp_server_name: str, credential_scheme: str) -> None:
        super().__init__(f"Credential required for {mcp_server_name!r}")
        self.mcp_server_id = mcp_server_id
        self.mcp_server_name = mcp_server_name
        self.credential_scheme = credential_scheme


def is_per_user_static_server(server: McpServer) -> bool:
    """True when each employee's own static credential is sent on their calls.

    a ``native_mcp`` server with ``auth_type=static_api_key`` and
    ``credential_scope=per_user``. Its ``capability_manifest`` is still the
    one catalogue every employee shares (the admin's), while what an
    employee can actually reach depends on their own credential — so the
    dispatch path never writes that catalogue from an employee's view of
    the server, and a 401/403 on a call is reported as a refusal of that
    employee's credential (``per_user_credential_refused_message``).

    A ``service`` with the same auth settings is one
    too - its credential is the employee's own, and a rejected one
    (``CredentialRejected`` in the shim) is reported through the same refusal.
    It has no tool view to fetch (``has_remote_tool_view`` is False for it).
    """
    return (
        server.kind in (McpServerKind.NATIVE_MCP, McpServerKind.SERVICE)
        and server.auth_type == McpAuthType.STATIC_API_KEY
        and server.credential_scope == McpCredentialScope.PER_USER
    )


def has_remote_tool_view(server: McpServer) -> bool:
    """True when an employee's own ``tools/list`` of *server* can be fetched
    a per-user static ``native_mcp`` server. A service's
     manifest is synthesised from its revision, so it never has one."""
    return server.kind == McpServerKind.NATIVE_MCP and is_per_user_static_server(server)


def per_user_credential_refused_message(
    server_display_name: str, tool_name: str, status_code: int
) -> str | None:
    """The error text for a refused call to a per-user static server, or ``None``.

    when the upstream answers a tool call with 401 or 403, the
    credential it refused is the calling employee's own — so the step, the
    trace and the model are told that, naming the server and the tool,
    instead of a generic "returned 403". Returns ``None`` for any other
    status (the caller keeps its usual text). Built only from the server's
    display name, the tool name and the status code — never from the
    upstream body, the credential or the header built from it.
    """
    if status_code not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return None
    text = (
        f"The server {server_display_name!r} refused the tool {tool_name!r} for the "
        f"employee's own credential (HTTP {status_code})."
    )
    if status_code == HTTPStatus.UNAUTHORIZED:
        text += (
            " The credential may be wrong or expired; the employee can replace it "
            "under Connected Integrations."
        )
    return text


def per_user_credential_refused_employee_message(
    server_display_name: str, tool_name: str, status_code: int
) -> str | None:
    """The same refusal as ``per_user_credential_refused_message``, told to the
    employee in the second person — the ``tool_error`` frame's ``detail`` when
    a refused call ends the chat turn (``backend/api/chat.py``). Unlike the
    third-person text it carries NO HTTP status: what an employee sees in
    standard view has no status, no upstream body and no internal text
    (ARCHITECTURE.md, tool errors). *status_code* still decides the wording
    (401 adds the "wrong or expired" sentence) and ``None`` is returned for
    any status other than 401/403; built from the same three values only.
    """
    if status_code not in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return None
    text = f"{server_display_name} refused {tool_name} for your credential."
    if status_code == HTTPStatus.UNAUTHORIZED:
        text += (
            " Your credential may be wrong or expired; you can replace it under "
            "Connected Integrations."
        )
    return text


class CredentialRefused(McpCallError):
    """A per-user static server refused the calling employee's own credential.

    Raised by ``PersonaSubagent._dispatch_tool_call`` in place of
    the upstream's ``McpCallError`` when a 401/403 from a per-user static
    server (``is_per_user_static_server``) is NOT retried. A subclass of
    ``McpCallError`` so every existing handler keeps catching it; ``str()``
    is ``per_user_credential_refused_message`` (never the upstream body, the
    credential or its header), ``status_code`` is the upstream's, and
    ``employee_message`` is the second-person rendering chat shows the
    employee (no HTTP status — that stays in ``str()``, the detailed tier).
    Defined here, next to both texts: this module already imports
    ``backend.mcp_client.client``, while ``backend.mcp_client.client`` importing a service
    would be a cycle (``mcp_credentials`` imports ``build_static_auth_header``
    from it).
    """

    def __init__(self, server_display_name: str, tool_name: str, status_code: int) -> None:
        message = per_user_credential_refused_message(server_display_name, tool_name, status_code)
        if message is None:
            raise ValueError(f"CredentialRefused needs a 401 or 403, got {status_code}")
        super().__init__(message, status_code=status_code)
        self.server_display_name = server_display_name
        self.tool_name = tool_name

    @property
    def employee_message(self) -> str:
        message = per_user_credential_refused_employee_message(
            self.server_display_name, self.tool_name, self.status_code or 0
        )
        assert message is not None  # status_code is 401/403, checked in __init__
        return message


async def resolve_dispatch_auth_headers(
    db: AsyncSession, user_id: UUID, server: McpServer
) -> dict[str, str] | None:
    """Auth headers for a real tool-dispatch call (chat or automation), as *user_id*.

    Returns ``None`` unchanged for ``auth_type`` other than
    ``static_api_key``. For ``credential_scope="shared"``, decrypts the
    server's own ``static_api_key`` — if none is stored, logs a WARNING and
    returns ``None`` (calls unauthenticated, exactly today's pre-fix
    behaviour for a misconfigured server, never a hard failure). For
    ``credential_scope="per_user"``, reads *user_id*'s own credential from
    ``oauth_tokens``; raises ``CredentialRequired`` if they have none yet —
    never the server's stored shared key, even on a row that still holds
    one.
    Also returns ``None`` for a ``wrapper``/``local`` server — neither dispatch path
    (``dispatch_wrapper_tool``, the
    stdio relay) reads a header built here, so resolving one would just
    prompt a ``per_user`` employee for a credential that gets silently
    discarded.
    """
    if server.auth_type != McpAuthType.STATIC_API_KEY:
        return None
    if server.kind != McpServerKind.NATIVE_MCP:
        # A wrapper/local server's own dispatch path
        # (dispatch_wrapper_tool / the stdio relay) never reads a header
        # built here; resolving one anyway just prompts a per_user employee
        # for a credential that would then be silently discarded. Only a
        # native_mcp server ever actually sends this header.
        return None

    if server.credential_scope == McpCredentialScope.PER_USER:
        credential = await get_user_token(db, user_id, server.id)
        if credential is None:
            raise CredentialRequired(server.id, server.display_name, server.credential_scheme)
        return build_static_auth_header(
            server.credential_scheme, server.credential_header, credential
        )

    credential = await decrypt_value(db, server.static_api_key)
    if credential is None:
        logger.warning(
            "MCP server %r is auth_type=static_api_key (shared) with no key stored — "
            "calling unauthenticated",
            server.display_name,
        )
        return None
    return build_static_auth_header(server.credential_scheme, server.credential_header, credential)


def wrapper_needs_key(server: McpServer) -> bool:
    """True when a wrapper's one shared API key is configured but not stored.

    A ``wrapper`` with ``auth_type=static_api_key`` and ``credential_scope=shared``
    and no key: it cannot be called until an admin sets the key. A per-employee
    wrapper is never "needing a key" for the admin: each employee is asked for their own.
    """
    return (
        server.kind == McpServerKind.WRAPPER
        and server.auth_type == McpAuthType.STATIC_API_KEY
        and server.credential_scope != McpCredentialScope.PER_USER
        and server.static_api_key is None
    )


async def resolve_wrapper_key(db: AsyncSession, user_id: UUID, server: McpServer) -> str | None:
    """The API key a ``static_api_key`` wrapper sends on a call made as *user_id*.

    ``credential_scope="shared"``: the server's own key, decrypted; ``None`` when none is
    stored (the caller refuses the call, it never goes out keyless).
    ``credential_scope="per_user"``: *user_id*'s own credential from ``oauth_tokens``
    (the row an MCP server's per-employee key lives in); raises ``CredentialRequired`` when
    they have none, and never reads a shared key stored before a switch to per-user.
    The result is the key only, never a header: where it goes is the wrapper's own
    token template (``backend.api_wrappers.credential_place``). Never logged.
    """
    if server.credential_scope == McpCredentialScope.PER_USER:
        credential = await get_user_token(db, user_id, server.id)
        if credential is None:
            # A wrapper's key goes in one field (its template says where): single-field scheme.
            raise CredentialRequired(server.id, server.display_name, McpCredentialScheme.HEADER)
        return credential
    return await decrypt_value(db, server.static_api_key)


@dataclass(frozen=True)
class ServiceIdentity:
    """Who a service call runs as: the employee, and
    the credential or OAuth token they own for the service. The secrets are
    excluded from ``repr`` so a log or a traceback that prints this object
    never shows them."""

    user_id: UUID
    email: str
    display_name: str
    credential: dict[str, str] | None = field(default=None, repr=False)
    oauth_token: str | None = field(default=None, repr=False)
    # The service's own secrets: ``context.secrets``. Not the
    # employee's, but they travel and are scrubbed the same way - on stdin only.
    secrets: dict[str, str] = field(default_factory=dict, repr=False)
    # A deleted employee's stub (the ``forget_user`` hook call): ``context.user`` carries only
    # the id, and there is no credential or OAuth token.
    id_only: bool = False
    # The values the employee typed into a secret question for THIS call (the tool's declared
    # secret inputs): already in the call's arguments, here so they are scrubbed from whatever the
    # call returns like any other secret. ``secret_origins`` is the site of each, by input name
    # (``context.secret_origin``).
    typed_secrets: tuple[str, ...] = field(default=(), repr=False)
    secret_origins: dict[str, str] = field(default_factory=dict, repr=False)
    # The subset of ``typed_secrets`` this call was handed as parameters: told to the shim so its
    # own logs and live-view lines scrub them (it already holds them as parameters).
    delivered_secrets: tuple[str, ...] = field(default=(), repr=False)
    # The service's ordinary settings, typed (``context.settings``): not secrets, the admin's
    # values (or the declared defaults), read afresh for each call.
    settings: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def deleted_user(cls, user_id: UUID) -> ServiceIdentity:
        """The identity of a hook call about an employee who no longer exists."""
        return cls(user_id=user_id, email="", display_name="", id_only=True)

    def payload_context(self, call_id: str) -> dict[str, Any]:
        """The ``context`` object of the shim's stdin payload."""
        context: dict[str, Any] = {
            "call_id": call_id,
            "user": (
                {"id": str(self.user_id)}
                if self.id_only
                else {
                    "id": str(self.user_id),
                    "email": self.email,
                    "display_name": self.display_name,
                }
            ),
        }
        if self.credential is not None:
            context["credential"] = dict(self.credential)
        if self.oauth_token is not None:
            context["oauth_token"] = self.oauth_token
        if self.secrets:
            context["secrets"] = dict(self.secrets)
        if self.settings:
            context["settings"] = dict(self.settings)
        if self.secret_origins:
            context["secret_origins"] = dict(self.secret_origins)
        if self.delivered_secrets:
            context["typed_values"] = list(self.delivered_secrets)
        return context


async def resolve_service_identity(
    db: AsyncSession, user_id: UUID, server: McpServer
) -> ServiceIdentity:
    """The employee and their own credential for a ``service`` call.

    No auth: no credential. ``static_api_key`` (always per-user for a service):
    the employee's own stored credential as ``{scheme, value, header_name?}`` -
    the shape the shim reads, with ``value`` the stored string (``user:password``
    for ``basic``); none stored raises ``CredentialRequired``, which the chat
    and automation paths already handle (the ``needs_credential`` frame; a
    failed run). ``oauth``: the employee's token through
    ``resolve_oauth_token`` (refresh included), so a missing or rejected one
    raises ``OAuthConsentRequired`` and a transient failure
    ``OAuthTransientError``. The credential is never logged.
    """
    user = await db.get(User, user_id)
    if user is None:
        raise ValueError(f"user {user_id} not found")
    email, display_name = user.email, user.display_name
    if server.auth_type == McpAuthType.STATIC_API_KEY:
        credential = await get_user_token(db, user_id, server.id)
        if credential is None:
            raise CredentialRequired(server.id, server.display_name, server.credential_scheme)
        document: dict[str, str] = {"scheme": server.credential_scheme, "value": credential}
        if server.credential_scheme == McpCredentialScheme.HEADER:
            document["header_name"] = server.credential_header
        return ServiceIdentity(user_id, email, display_name, credential=document)
    if server.auth_type == McpAuthType.OAUTH:
        token = await resolve_oauth_token(db, user_id, server)
        return ServiceIdentity(user_id, email, display_name, oauth_token=token)
    return ServiceIdentity(user_id, email, display_name)


async def refresh_service_oauth_identity(
    db: AsyncSession, identity: ServiceIdentity, server: McpServer
) -> ServiceIdentity | None:
    """The identity with a freshly refreshed OAuth token, after the service
    rejected the one it had: the stored token is forced to refresh
    once, like ``call_mcp_tool_with_auth`` does on a 401, and the call is tried
    again by the caller.

    ``None`` means "do not try again": the employee consented to this service
    within ``SERVICE_FRESH_CONSENT_WINDOW_SECONDS``, so the token is new and
    asking again would only loop - the rejection is terminal. No refresh token
    held, or the IdP refusing the refresh (``invalid_grant``), raises
    ``OAuthConsentRequired("renewal")`` (consent is the only way forward);
    ``OAuthTransientError`` when the IdP is unreachable."""
    assert identity.oauth_token is not None
    ref_id, ref_name = server.id, server.display_name
    if await _identity_tokens.consent_recorded_since(
        db, identity.user_id, ref_id, SERVICE_FRESH_CONSENT_WINDOW_SECONDS
    ):
        return None
    if not await _identity_tokens.expire_refreshable_token(db, identity.user_id, ref_id):
        raise OAuthConsentRequired(ref_id, ref_name, reason="renewal")
    token = await resolve_oauth_token(db, identity.user_id, server, no_token_reason="renewal")
    return replace(identity, oauth_token=token)


class AdminAuth(NamedTuple):
    """What ``resolve_admin_auth_headers`` resolved for one admin-initiated call.

    ``headers`` to send (``None`` = none), or a human-readable
    ``skip_reason`` when the call must not be made at all. At most one of
    the two machine-readable markers is set, and only alongside a
    ``skip_reason``: ``needs_admin_credential`` (store your own
    per-user static credential) or ``needs_admin_oauth_connect`` (issue
    connect your own account to this OAuth server). ``transient``
    marks a skip caused by a temporary IdP/network failure
    refreshing the admin's OAuth token — the refresh endpoint answers 503.
    """

    headers: dict[str, str] | None
    skip_reason: str | None
    needs_admin_credential: bool = False
    needs_admin_oauth_connect: bool = False
    transient: bool = False


def admin_oauth_connect_reason(display_name: str) -> str:
    """The skip reason when the acting admin must (re)connect their own
    account to an OAuth server — no usable token, or upstream
    refused the one they hold."""
    return (
        f"{display_name!r} uses OAuth — connect your own account to this server "
        "to run this action as yourself."
    )


class _AuthShape(Protocol):
    kind: str
    auth_type: str | None


def is_admin_oauth_token_refused(
    server: _AuthShape, auth: AdminAuth, status_code: int | None
) -> bool:
    """True when upstream answered 401 to the acting admin's own OAuth token.

    A token that has not expired can still be
    revoked upstream (GitHub's OAuth tokens never expire, so revocation is
    the norm). The admin is then offered Connect again, exactly as with no
    token. The stored row is kept, as chat dispatch keeps it on a 401 after
    its retry; reconnecting replaces it (``complete_consent`` deletes and
    re-inserts, and ``begin_own_consent_flow`` records it as a renewal).
    """
    return (
        server.kind == McpServerKind.NATIVE_MCP
        and server.auth_type == McpAuthType.OAUTH
        and auth.headers is not None
        and status_code == HTTPStatus.UNAUTHORIZED
    )


async def _resolve_admin_oauth_headers(
    db: AsyncSession, server: McpServer, acting_user_id: UUID | None
) -> AdminAuth:
    """The ``oauth`` half of ``resolve_admin_auth_headers``.

    Reads the acting admin's own ``oauth_tokens`` row through
    ``resolve_oauth_token`` — the dispatch path's token path, so an expired
    token is refreshed exactly as a chat turn would refresh it (and a
    rejected refresh deletes the stale row and audits it the same way).
    Never logs the token.
    """
    display_name = server.display_name
    if acting_user_id is None:
        return AdminAuth(
            None,
            (
                f"{display_name!r} uses OAuth — skipping (an OAuth token belongs to one "
                "person, not to an unattended refresh; an admin refreshes it as themselves)"
            ),
        )
    try:
        token = await resolve_oauth_token(db, acting_user_id, server)
    except OAuthConsentRequired:
        # The token path may have rolled the session back (a rejected or
        # failed refresh), which expires every loaded row; callers still
        # read the server's attributes after a skip.
        await db.refresh(server)
        return AdminAuth(
            None, admin_oauth_connect_reason(display_name), needs_admin_oauth_connect=True
        )
    except OAuthTransientError as exc:
        await db.refresh(server)
        return AdminAuth(None, str(exc), transient=True)
    return AdminAuth({"Authorization": f"Bearer {token}"}, None)


async def resolve_admin_auth_headers(
    db: AsyncSession, server: McpServer, *, acting_user_id: UUID | None = None
) -> AdminAuth:
    """Auth headers for an ADMIN-INITIATED call (manifest refresh, Test connection).

    Returns an ``AdminAuth`` — ``(headers, skip_reason,
    needs_admin_credential, needs_admin_oauth_connect)``. An ``oauth``
    ``native_mcp`` server authenticates as the acting admin's
    own OAuth token (``_resolve_admin_oauth_headers``); with none stored,
    ``needs_admin_oauth_connect=True``; with no ``acting_user_id`` (the
    background refresher) it is skipped. For ``static_api_key``: a
    ``shared`` server sends its stored key. A ``per_user`` server never
    uses a stored shared key (decision 2026-10-01 — "a key
    stored before a switch to Per-user is never used, in any scenario";
    ``update_mcp_server`` also removes it on that switch, and this covers a
    row from before that change that still holds one). For ``per_user``:
    with no ``acting_user_id`` (the background refresher, it
    never acts as anyone) this returns a plain ``skip_reason`` and
    ``needs_admin_credential=False`` (nobody is "acting" here to store a
    credential against, so telling them to would be misleading). When
    ``acting_user_id`` IS given (the admin refresh endpoint, Test
    connection, the registration fetch), it resolves as that
    admin's OWN per-user credential, read via the SAME ``oauth_tokens``
    path ``resolve_dispatch_auth_headers`` uses (no refresh/expiry logic —
    this is a static credential, not an OAuth token). If the admin has
    none stored, ``needs_admin_credential=True`` — a distinct,
    machine-readable marker (alongside the human-readable reason) the
    admin refresh endpoint/Test connection use to offer "store your own
    credential" instead of just failing.

    No headers and no skip reason for a ``wrapper``/``local`` server, of
    any ``auth_type`` (same reasoning as
    ``resolve_dispatch_auth_headers``), and for a ``shared`` server with no
    key configured — same as before this feature existed: call
    unauthenticated, not an error.
    """
    if server.kind != McpServerKind.NATIVE_MCP:
        return AdminAuth(None, None)
    if server.auth_type == McpAuthType.OAUTH:
        return await _resolve_admin_oauth_headers(db, server, acting_user_id)
    if server.auth_type != McpAuthType.STATIC_API_KEY:
        return AdminAuth(None, None)

    if server.credential_scope != McpCredentialScope.PER_USER:
        credential = await decrypt_value(db, server.static_api_key)
        if credential is None:
            # shared scope, no key configured — same as before this feature existed.
            return AdminAuth(None, None)
        headers = build_static_auth_header(
            server.credential_scheme, server.credential_header, credential
        )
        return AdminAuth(headers, None)

    # per_user: the stored shared key is never used.

    if acting_user_id is not None:
        own_credential = await get_user_token(db, acting_user_id, server.id)
        if own_credential is not None:
            headers = build_static_auth_header(
                server.credential_scheme, server.credential_header, own_credential
            )
            return AdminAuth(headers, None)
        return AdminAuth(
            None,
            (
                f"{server.display_name!r} uses a per-user credential — store your own "
                "credential for this server to run this action as yourself."
            ),
            needs_admin_credential=True,
        )

    return AdminAuth(
        None,
        (
            f"{server.display_name!r} uses a per-user credential — skipping (a "
            "per-user credential belongs to one employee, not to an unattended refresh)"
        ),
    )
