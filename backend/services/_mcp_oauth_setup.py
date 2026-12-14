"""OAuth settings on save and Re-discover for native MCP servers.

Private to ``backend/services/mcp_servers.py``. The planning functions
(``plan_oauth_save``, ``plan_rediscover``) take no database session at all:
they do the network I/O, and the caller runs them BEFORE opening the
session/transaction its write uses, so no connection sits idle in a
transaction during discovery or registration. ``write_plan_secret`` takes
the CALLER's session and never opens one (the ``_oauth_consent.py`` shape).
The protocol itself — RFC 9728 / RFC 8414
discovery and RFC 7591 registration, with their security rules — lives in
``backend/oauth/discovery.py``; this module decides what is stored.

**On save** (``plan_oauth_save``), for a server whose resulting
``auth_type`` is ``oauth``:

1. The admin's values are merged over the stored ones. In a patch, ``None``
   keeps a value and ``""`` (or ``[]`` for scopes) clears it. A typed value
   equal to the stored one keeps its provenance, so a form that echoes back
   discovered values does not turn them into manual ones; a different typed
   value is manual from then on (dropped from ``oauth_discovered_fields``).
2. Discovery runs only when the authorize URL, the token URL or the client
   ID is still empty; it fills ONLY the empty ones (and the scopes, when the
   admin gave none). A typed value always wins. With every value present
   nothing is fetched — the manual path is unchanged.
3. With no client ID, CollHive registers itself (RFC 7591) when the
   authorization server offers a ``registration_endpoint``; otherwise the
   save is refused: "doesn't support self-registration — enter a Client ID
   and secret".
4. A client ID the admin entered needs a secret, as — unless
   discovery shows the server does PKCE S256 AND offers ``none``, in which
   case a client ID without a secret is a public client. A typed
   confidential client authenticates with the discovered method
   (``client_secret_post``, else ``client_secret_basic``), else as before.
5. **A stored secret never crosses an issuer change.** When the issuer
   discovery finds differs from the stored one, a typed client is refused
   (422) unless its secret is typed again in the same save — or the result
   is a valid public client (no secret, PKCE S256 and ``none`` offered) —
   so a secret is never sent to a token endpoint of a server it was not
   entered for; a registered client is registered again instead. A FIRST
   discovery (no stored issuer) follows the issuer it finds: there is no
   earlier server to protect the credentials from.
6. Registration runs LAST, after every other check, so a refused save
   leaves no orphan client; at most one registration per save.

**Re-discover** (``plan_rediscover``) re-runs discovery for a server whose
settings were discovered before and updates only the discovered values —
refused, with nothing applied, when the issuer changed under a typed client.

Both report token invalidation through one rule
(``tokens_invalidated_by``): the scopes, issuer, token URL, client or
resource changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import text

from backend.db.constants import McpOauthClientAuthMethod, McpOauthDiscoveredField
from backend.oauth import discovery
from backend.oauth.discovery import (
    DiscoveredOAuth,
    OAuthDiscoveryError,
    OAuthInternalAddressError,
    RegisteredClient,
)
from backend.schemas.mcp_servers import McpOAuthRefusal
from backend.services.credential_crypto import credential_key
from backend.services.errors import ValidationError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer

_F = McpOauthDiscoveredField
_SECRET_METHODS = (
    McpOauthClientAuthMethod.CLIENT_SECRET_POST,
    McpOauthClientAuthMethod.CLIENT_SECRET_BASIC,
)
# The earlier message, kept verbatim for the manual path.
_MANUAL_REQUIRED = "OAuth requires authorize_url, token_url, client_id, and client_secret"


@dataclass(frozen=True)
class StoredOAuth:
    """A server's OAuth settings as plain values (the empty state for a create)."""

    authorize_url: str | None = None
    token_url: str | None = None
    scopes: list[str] | None = None
    client_id: str | None = None
    has_secret: bool = False
    auth_method: str = McpOauthClientAuthMethod.CLIENT_SECRET_POST
    pkce_s256: bool = False
    issuer: str | None = None
    resource: str | None = None
    discovered_at: datetime | None = None
    discovered_fields: frozenset[str] = frozenset()

    @classmethod
    def of(cls, server: McpServer) -> StoredOAuth:
        return cls(
            authorize_url=server.oauth_authorize_url or None,
            token_url=server.oauth_token_url or None,
            scopes=list(server.oauth_scopes) if server.oauth_scopes is not None else None,
            client_id=server.oauth_client_id or None,
            has_secret=server.oauth_client_secret is not None,
            auth_method=server.oauth_token_endpoint_auth_method
            or McpOauthClientAuthMethod.CLIENT_SECRET_POST,
            pkce_s256=bool(server.oauth_pkce_s256),
            issuer=server.oauth_issuer,
            resource=server.oauth_resource,
            discovered_at=server.oauth_discovered_at,
            discovered_fields=frozenset(server.oauth_discovered_fields or []),
        )


@dataclass(frozen=True)
class TypedOAuth:
    """What the admin sent. ``None`` = keep; ``""`` / ``[]`` = clear."""

    authorize_url: str | None = None
    token_url: str | None = None
    scopes: list[str] | None = None
    client_id: str | None = None
    client_secret: str | None = None


@dataclass
class OAuthPlan:
    """The OAuth values a save or Re-discover writes. Holds a registered
    client's secret in memory only until ``write_plan`` encrypts it."""

    authorize_url: str | None
    token_url: str | None
    scopes: list[str] | None
    client_id: str | None
    auth_method: str
    pkce_s256: bool
    issuer: str | None
    resource: str | None
    discovered_at: datetime | None
    discovered_fields: list[str]
    secret_action: Literal["keep", "set", "clear"] = "keep"
    secret_value: str | None = None
    discovered: DiscoveredOAuth | None = None
    registered: RegisteredClient | None = None
    changes: list[dict] = field(default_factory=list)


def _ordered(fields: set[str]) -> list[str]:
    return [f.value for f in _F if f.value in fields]


def _merge_str(
    name: str, stored: str | None, typed: str | None, discovered: set[str]
) -> str | None:
    if typed is None:
        return stored
    value = typed.strip()
    if not value:
        discovered.discard(name)
        return None
    if value != stored:
        discovered.discard(name)
    return value


def _merge_scopes(
    stored: list[str] | None, typed: list[str] | None, discovered: set[str]
) -> list[str] | None:
    if typed is None:
        return stored
    if not typed:
        discovered.discard(_F.SCOPES)
        return []
    if set(typed) != set(stored or []):
        discovered.discard(_F.SCOPES)
        return list(typed)
    return stored


def _issuer_changed_message(new_issuer: str) -> str:
    return (
        f"the authorization server changed to {new_issuer} — re-enter the Client ID and "
        "secret for it, or clear them to register"
    )


def _issuer_changed(new_issuer: str) -> ValidationError:
    return refusal("oauth_issuer_changed", _issuer_changed_message(new_issuer), field="client_id")


def tokens_invalidated_by(stored: StoredOAuth, plan: OAuthPlan) -> bool:
    """Whether stored tokens must be deleted: the scopes, issuer, token URL,
    client or resource (the tokens' audience) changed. The one rule for a
    save and a Re-discover."""
    return (
        set(plan.scopes or []) != set(stored.scopes or [])
        or plan.issuer != stored.issuer
        or plan.token_url != stored.token_url
        or plan.client_id != stored.client_id
        or plan.resource != stored.resource
    )


def refusal(
    code: str, message: str, *, field: str | None = None, status_code: int = 422
) -> ValidationError:
    """A refused OAuth save or Re-discover: the message for a
    tool caller (``str(exc)``) and a ``McpOAuthRefusal`` ``{code, field,
    message}`` as the REST body's ``detail`` — the form maps on ``code`` and
    ``field``, never on the English text."""
    detail = McpOAuthRefusal.model_validate(
        {"code": code, "field": field, "message": message}
    ).model_dump()
    return ValidationError(message, status_code=status_code, detail=detail)


def _discovery_refusal(exc: OAuthDiscoveryError, *, status_code: int = 422) -> ValidationError:
    internal = isinstance(exc, OAuthInternalAddressError)
    return refusal(
        "oauth_internal_address" if internal else "oauth_discovery_failed",
        f"OAuth discovery failed: {exc}",
        field="authorize_url",
        status_code=status_code,
    )


async def _discover(base_url: str | None, display_name: str) -> DiscoveredOAuth:
    if not base_url:
        raise refusal(
            "oauth_discovery_failed",
            f"{display_name!r} has no URL to discover OAuth settings from — "
            "enter the authorize and token URLs manually",
            field="authorize_url",
        )
    try:
        return await discovery.discover(base_url)
    except OAuthDiscoveryError as exc:
        raise _discovery_refusal(exc) from exc


def _redirect_uri(public_url: str | None, server_id: UUID) -> str:
    if not public_url:
        raise refusal(
            "oauth_public_url_missing",
            "Dynamic client registration needs CollHive's callback URL — set the Public URL "
            "in Branding first, or enter a Client ID and secret",
            field="client_id",
        )
    return f"{public_url}/api/oauth/mcp/{server_id}/callback"


def _check_registrable(display_name: str, found: DiscoveredOAuth) -> str:
    """Refuse before registering what cannot be registered; return the method to ask for."""
    if not found.registration_endpoint:
        raise refusal(
            "oauth_no_registration",
            f"{display_name!r}'s authorization server ({found.issuer}) doesn't support "
            "self-registration — enter a Client ID and secret",
            field="client_id",
        )
    try:
        return discovery.choose_registration_auth_method(found)
    except OAuthDiscoveryError as exc:
        raise refusal("oauth_no_supported_auth_method", str(exc), field="client_id") from exc


async def _register(
    display_name: str,
    found: DiscoveredOAuth,
    *,
    method: str,
    redirect_uri: str,
    base_url: str | None,
) -> RegisteredClient:
    assert found.registration_endpoint is not None  # checked by _check_registrable
    try:
        registered = await discovery.register_client(
            found.registration_endpoint,
            redirect_uri=redirect_uri,
            auth_method=method,
            trusted_host=urlsplit(base_url or "").hostname,
        )
    except OAuthDiscoveryError as exc:
        raise refusal(
            "oauth_registration_failed",
            f"Dynamic client registration failed: {exc}",
            field="client_id",
        ) from exc
    if registered.token_endpoint_auth_method == McpOauthClientAuthMethod.NONE and not (
        discovery.allows_public_client(found)
    ):
        raise refusal(
            "oauth_public_client_not_allowed",
            f"{display_name!r}'s authorization server registered a public client but does "
            "not offer one with PKCE S256 — enter a Client ID and secret",
            field="client_id",
        )
    return registered


def _apply_registration(plan: OAuthPlan, registered: RegisteredClient) -> None:
    plan.registered = registered
    plan.client_id = registered.client_id
    plan.auth_method = registered.token_endpoint_auth_method
    if registered.client_secret:
        plan.secret_action, plan.secret_value = "set", registered.client_secret
    else:
        plan.secret_action, plan.secret_value = "clear", None


def _check_https(plan: OAuthPlan) -> None:
    if not discovery.is_production():
        return
    for field_name, url in (("authorize_url", plan.authorize_url), ("token_url", plan.token_url)):
        if url and not url.startswith("https://"):
            raise refusal(
                "oauth_https_required",
                f"OAuth {field_name} must be https:// in production",
                field=field_name,
            )


def _manual_client_method(
    stored: StoredOAuth, plan: OAuthPlan, found: DiscoveredOAuth | None, has_secret: bool
) -> str:
    """The token-endpoint auth method for a client ID the admin entered."""
    if has_secret:
        if found is not None:
            method = discovery.choose_confidential_auth_method(found.token_endpoint_auth_methods)
            if method is None:
                raise refusal(
                    "oauth_no_supported_auth_method",
                    f"authorization server {found.issuer} offers no client-secret "
                    "authentication CollHive supports",
                    field="client_secret",
                )
            return method
        return (
            plan.auth_method
            if plan.auth_method in _SECRET_METHODS
            else (McpOauthClientAuthMethod.CLIENT_SECRET_POST)
        )
    # No secret: a public client, only with PKCE S256 and ``none`` offered.
    if found is not None:
        public_ok = discovery.allows_public_client(found)
    else:
        public_ok = stored.auth_method == McpOauthClientAuthMethod.NONE and plan.pkce_s256
    if not public_ok:
        raise refusal("oauth_client_secret_required", _MANUAL_REQUIRED, field="client_secret")
    return McpOauthClientAuthMethod.NONE


async def plan_oauth_save(
    *,
    server_id: UUID,
    display_name: str,
    base_url: str | None,
    public_url: str | None,
    stored: StoredOAuth,
    typed: TypedOAuth,
) -> OAuthPlan:
    """Resolve the OAuth values to store for a save — see the module docstring.

    Takes no session: run it before opening the write's transaction.
    *public_url* is ``tenant_config.public_url`` (None when unset), needed
    only to register. Raises ``ValidationError`` (422) when a needed value
    can be neither discovered nor registered; nothing is written here.
    """
    discovered = set(stored.discovered_fields)
    authorize = _merge_str(_F.AUTHORIZE_URL, stored.authorize_url, typed.authorize_url, discovered)
    token = _merge_str(_F.TOKEN_URL, stored.token_url, typed.token_url, discovered)
    scopes = _merge_scopes(stored.scopes, typed.scopes, discovered)
    client_was_registered = _F.CLIENT_ID in discovered
    client_id = _merge_str(_F.CLIENT_ID, stored.client_id, typed.client_id, discovered)
    secret_typed = bool(typed.client_secret)
    has_secret = stored.has_secret or secret_typed
    # The admin entered a client ID other than the stored one in THIS save.
    client_id_retyped = client_id is not None and client_id != stored.client_id
    plan = OAuthPlan(
        authorize_url=authorize,
        token_url=token,
        scopes=scopes,
        client_id=client_id,
        auth_method=stored.auth_method,
        pkce_s256=stored.pkce_s256,
        issuer=stored.issuer,
        resource=stored.resource,
        discovered_at=stored.discovered_at,
        discovered_fields=[],
    )
    if secret_typed:
        # A secret the admin typed makes the client theirs.
        discovered.discard(_F.CLIENT_ID)
        plan.secret_action, plan.secret_value = "set", typed.client_secret
    elif client_was_registered and _F.CLIENT_ID not in discovered and client_id:
        # A typed client ID replaced a registered one: the registered secret
        # belongs to that other client.
        has_secret = False
        plan.secret_action = "clear"

    found: DiscoveredOAuth | None = None
    register = False
    if not (authorize and token and client_id):
        try:
            found = await _discover(base_url, display_name)
        except ValidationError as exc:
            if authorize and token:
                # Only the client is missing: say what the admin can do.
                raise refusal(
                    "oauth_no_registration",
                    f"{display_name!r} has no Client ID and CollHive cannot register one "
                    f"({exc}) — enter a Client ID and secret",
                    field="client_id",
                ) from exc
            raise
        plan.discovered = found
        if not plan.authorize_url:
            plan.authorize_url = found.authorization_endpoint
            discovered.add(_F.AUTHORIZE_URL)
        if not plan.token_url:
            plan.token_url = found.token_endpoint
            discovered.add(_F.TOKEN_URL)
        if not plan.scopes and found.scopes_supported:
            plan.scopes = list(found.scopes_supported)
            discovered.add(_F.SCOPES)
        # A first discovery (no stored issuer) follows the issuer it finds,
        # typed client included — there is no earlier server to protect the
        # credentials from, and the admin asked for discovery in this save.
        issuer_changed = stored.issuer is not None and found.issuer != stored.issuer
        if issuer_changed and client_id and _F.CLIENT_ID not in discovered and not secret_typed:
            # A stored secret never crosses an issuer change: it was entered
            # for the old authorization server. Only a public client (no
            # secret at all, PKCE S256 + `none` offered) of a client ID the
            # admin entered for the new server — or one that never had a
            # secret — may go on without a secret typed in this save.
            public_ok = discovery.allows_public_client(found) and (
                client_id_retyped or not stored.has_secret
            )
            if not public_ok:
                raise _issuer_changed(found.issuer)
            has_secret = False
            if stored.has_secret:
                plan.secret_action = "clear"
        plan.issuer = found.issuer
        plan.resource = found.resource
        plan.discovered_at = datetime.now(UTC)
        plan.pkce_s256 = found.pkce_s256
        # No client, or a registered client of another authorization server.
        register = not client_id or (_F.CLIENT_ID in discovered and issuer_changed)

    method = ""
    redirect_uri = ""
    if register:
        assert found is not None
        method = _check_registrable(display_name, found)
        redirect_uri = _redirect_uri(public_url, server_id)
        discovered.add(_F.CLIENT_ID)
    elif _F.CLIENT_ID not in discovered:
        plan.auth_method = _manual_client_method(stored, plan, found, has_secret)

    plan.discovered_fields = _ordered(discovered)
    _check_https(plan)
    if register:
        # Last: every other check has passed, so a refused save leaves no
        # orphan client behind. One registration per save attempt.
        assert found is not None
        registered = await _register(
            display_name, found, method=method, redirect_uri=redirect_uri, base_url=base_url
        )
        _apply_registration(plan, registered)
    return plan


async def plan_rediscover(
    server_id: UUID,
    display_name: str,
    base_url: str | None,
    public_url: str | None,
    stored: StoredOAuth,
) -> OAuthPlan:
    """Re-run discovery; update ONLY the discovered values (no session — see above).

    ``plan.changes`` lists each value that changed. A registered client is
    registered again only when the issuer changed; a typed client is never
    carried to a new issuer — that is refused (422) with nothing applied.
    Raises ``ValidationError`` when the settings were never discovered (422)
    or discovery fails (502).
    """
    if stored.discovered_at is None:
        raise refusal(
            "oauth_not_discovered",
            f"{display_name!r}'s OAuth settings were entered manually — clear the "
            "authorize and token URLs and save to discover them",
        )
    if not base_url:
        raise refusal("oauth_discovery_failed", f"{display_name!r} has no URL")
    try:
        found = await discovery.discover(base_url)
    except OAuthDiscoveryError as exc:
        raise _discovery_refusal(exc, status_code=502) from exc

    fields = stored.discovered_fields
    issuer_changed = found.issuer != stored.issuer
    client_registered = _F.CLIENT_ID in fields
    if issuer_changed and not client_registered and stored.client_id:
        # A typed client ID and secret must
        # never follow discovered endpoints to another authorization server.
        raise _issuer_changed(found.issuer)

    plan = OAuthPlan(
        authorize_url=stored.authorize_url,
        token_url=stored.token_url,
        scopes=stored.scopes,
        client_id=stored.client_id,
        auth_method=stored.auth_method,
        pkce_s256=found.pkce_s256,
        issuer=found.issuer,
        resource=found.resource,
        discovered_at=datetime.now(UTC),
        discovered_fields=_ordered(set(fields)),
        discovered=found,
    )

    def change(name: str, old: object, new: object) -> None:
        plan.changes.append({"field": name, "old": old, "new": new})

    if _F.AUTHORIZE_URL in fields and found.authorization_endpoint != stored.authorize_url:
        change("authorize_url", stored.authorize_url, found.authorization_endpoint)
        plan.authorize_url = found.authorization_endpoint
    if _F.TOKEN_URL in fields and found.token_endpoint != stored.token_url:
        change("token_url", stored.token_url, found.token_endpoint)
        plan.token_url = found.token_endpoint
    if (
        _F.SCOPES in fields
        and found.scopes_supported
        and set(found.scopes_supported) != set(stored.scopes or [])
    ):
        change("scopes", stored.scopes, list(found.scopes_supported))
        plan.scopes = list(found.scopes_supported)
    if issuer_changed:
        change("issuer", stored.issuer, found.issuer)
    if found.resource != stored.resource:
        change("resource", stored.resource, found.resource)
    if found.pkce_s256 != stored.pkce_s256:
        change("pkce_s256", stored.pkce_s256, found.pkce_s256)

    register = client_registered and issuer_changed
    method = redirect_uri = ""
    if register:
        method = _check_registrable(display_name, found)
        redirect_uri = _redirect_uri(public_url, server_id)
    elif plan.auth_method == McpOauthClientAuthMethod.NONE and not discovery.allows_public_client(
        found
    ):
        raise refusal(
            "oauth_public_client_not_allowed",
            f"{display_name!r}'s authorization server no longer offers a public client with "
            "PKCE S256, which its client needs — enter a Client ID and secret",
            field="client_secret",
        )
    _check_https(plan)
    if register:
        registered = await _register(
            display_name, found, method=method, redirect_uri=redirect_uri, base_url=base_url
        )
        change("client_id", stored.client_id, registered.client_id)
        _apply_registration(plan, registered)
    return plan


def apply_plan(server: McpServer, plan: OAuthPlan) -> None:
    """Set the plan's non-secret values on the ORM row (no flush, no commit)."""
    server.oauth_authorize_url = plan.authorize_url
    server.oauth_token_url = plan.token_url
    server.oauth_scopes = plan.scopes
    server.oauth_client_id = plan.client_id
    server.oauth_token_endpoint_auth_method = plan.auth_method
    server.oauth_pkce_s256 = plan.pkce_s256
    server.oauth_issuer = plan.issuer
    server.oauth_resource = plan.resource
    server.oauth_discovered_at = plan.discovered_at
    server.oauth_discovered_fields = plan.discovered_fields


async def write_plan_secret(db: AsyncSession, server_id: UUID, plan: OAuthPlan) -> None:
    """Encrypt (pgcrypto) or clear the client secret as the plan says; no commit."""
    if plan.secret_action == "set" and plan.secret_value:
        await db.execute(
            text(
                "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt(:secret, :dek)"
                " WHERE id = :id"
            ),
            {"secret": plan.secret_value, "dek": credential_key(), "id": str(server_id)},
        )
    elif plan.secret_action == "clear":
        await db.execute(
            text("UPDATE mcp_servers SET oauth_client_secret = NULL WHERE id = :id"),
            {"id": str(server_id)},
        )
    plan.secret_value = None


def discovery_audit(plan: OAuthPlan) -> dict:
    """The audit payload's OAuth part — never a secret."""
    payload: dict = {}
    if plan.discovered is not None:
        payload["oauth_discovery"] = {
            "issuer": plan.discovered.issuer,
            "resource_metadata_url": plan.discovered.resource_metadata_url,
            "discovered_fields": plan.discovered_fields,
            "pkce_s256": plan.pkce_s256,
        }
    if plan.registered is not None:
        payload["oauth_client_registered"] = {
            "client_id": plan.registered.client_id,
            "registration_endpoint": plan.discovered.registration_endpoint
            if plan.discovered
            else None,
            "token_endpoint_auth_method": plan.registered.token_endpoint_auth_method,
            "has_client_secret": plan.registered.client_secret is not None,
        }
    return payload
