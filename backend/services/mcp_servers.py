"""Service layer for the admin native MCP Servers domain.

Moved verbatim (behavior-preserving) out of ``backend/api/admin/mcp_servers.py``
— mirrors ``backend/services/llm_models.py``'s convention: service functions
are HTTP-agnostic (never import or raise ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so they can be called
directly by either a REST handler (``backend/api/admin/mcp_servers.py``) or an
Admin Control MCP tool (``backend/admin_agent/tools/mcp_servers.py`` /
``mcp_servers_write.py``). Each caller translates a raised ``ServiceError``
into its own transport's error shape.

All validation + guards + the ``write_admin_action`` audit writes live here
now — preserving the exact ``AdminActionType``s and payload shapes the
pre-refactor REST handlers used (``MCP_DISCOVERED`` for create,
``CONFIG_FIX_APPLIED`` for update/delete/enable/disable), so the REST path
and the Admin Control tools produce IDENTICAL ``mcp_servers`` rows AND
IDENTICAL ``audit_admin_actions`` rows regardless of entry path.

``create_mcp_server`` preserves the pre-refactor best-effort manifest fetch
(``_try_refresh_manifest``) — failures are logged, never raised, and never
block the create response. ``delete_mcp_server`` preserves the
skill-reference guard (``ON DELETE RESTRICT`` on ``skills.mcp_server_id``),
surfaced as a ``ConflictError`` instead of letting the DB raise an
``IntegrityError``.

``refresh_manifest``'s upstream ``fetch_manifest`` call is now made from
THIS module, not the router — a caller that mocks the pre-refactor patch
target (``backend.api.admin.mcp_servers.fetch_manifest``) must update it to
``backend.services.mcp_servers.fetch_manifest`` (see
``docs/claude-roles/CLAUDE-CODER.md``'s "patch where imported, not where defined" rule). A
``ManifestFetchError`` (or any other upstream failure) is translated into a
``ValidationError`` with ``status_code=502`` — reusing the existing
``ValidationError`` HTTP-status-hint mechanism (see its docstring) rather
than adding a new ``ServiceError`` subclass for a case with exactly one
caller.

``enable_mcp_server``/``disable_mcp_server`` are NEW in this refactor — the
pre-refactor router had no such endpoints (only ``McpServerCreate.enabled``
at creation time). They're added here because the Admin Control tool surface
for this domain needs them, mirroring
``backend/services/llm_models.py``'s ``enable_model``/``disable_model``
exactly (flip ``enabled``, write a ``CONFIG_FIX_APPLIED`` audit row). New
REST endpoints ``POST /{server_id}/enable`` / ``.../disable`` are added to
``backend/api/admin/mcp_servers.py`` alongside them.

``test_mcp_server`` (``POST /{server_id}/test``, a live connectivity probe)
stays OUT of this service and out of the Admin Control tool surface — it's a
diagnostic action, not a CRUD operation on `mcp_servers`, and an existing
test (``test_mcp_test_endpoint.py``) pins its ``fetch_manifest`` patch target
to the router module; moving it would break that pin for no domain benefit.

Local MCP servers (``backend/api/admin/local_mcp_servers.py``) and API
wrappers (``backend/api/admin/api_wrappers.py``) are separate slices — out
of scope here.

OAuth servers: ``create_mcp_server``/``update_mcp_server``
resolve the OAuth settings before writing anything —
``backend/services/_mcp_oauth_setup.py`` discovers missing endpoints (RFC
9728 + RFC 8414), registers a missing client (RFC 7591) and records which
values were discovered; ``rediscover_oauth`` refreshes only those. See
ARCHITECTURE.md §"OAuth discovery, dynamic client registration and PKCE".

``list_native_servers_for_refresh``/``write_refreshed_manifest`` are the database halves of
``backend/main.py``'s background manifest
refresher — see their section docstring below for the two-phase session
structure they preserve.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    McpAuthType,
    McpCredentialScope,
    McpServerKind,
    ToolAskMode,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import OauthToken
from backend.mcp_client.manifest import (
    ManifestFetchError,
    fetch_manifest,
    manifest_tool_names,
    manifest_tools,
)
from backend.mcp_client.mutating import (
    infer_destructive_for_listing,
    infer_mutating_for_listing,
    reclassify_null_skills_for_server,
)
from backend.mcp_client.tool_resolver import resolve_server_manifest, resolve_server_tools
from backend.schemas.mcp_servers import (
    NEEDS_ADMIN_OAUTH_CONNECT,
    ManifestRefreshResult,
    McpAuthSkipDetail,
    McpOAuthRefusal,
    McpServerCreate,
    McpServerManifest,
    McpServerPatch,
    McpServerResponse,
    OAuthFieldChange,
    OAuthRediscoverResult,
    ToolOut,
)
from backend.services import tool_confirm, user_tool_views
from backend.services._manifest_removals import (
    removed_tools_in_use,
    shared_skills_declaring,
    warn_removed_tools_in_use,
)
from backend.services._mcp_oauth_setup import (
    OAuthPlan,
    StoredOAuth,
    TypedOAuth,
    apply_plan,
    discovery_audit,
    plan_oauth_save,
    plan_rediscover,
    tokens_invalidated_by,
    write_plan_secret,
)
from backend.services._persona_server_refs import (
    shared_persona_counts,
    shared_personas_attaching,
)
from backend.services._personal_skills_cascade import (
    cascade_or_raise_on_personal_skills_for_server,
)
from backend.services._session import session
from backend.services._tenant_config_urls import get_public_url
from backend.services._wrapper_key_rules import check_key_settings, drop_stale_credentials
from backend.services.actor import Actor
from backend.services.credential_crypto import credential_key
from backend.services.errors import ConflictError, NotFoundError, ValidationError
from backend.services.mcp_credentials import (
    AdminAuth,
    admin_oauth_connect_reason,
    is_admin_oauth_token_refused,
    is_per_user_static_server,
    resolve_admin_auth_headers,
    wrapper_needs_key,
)
from backend.services.tool_source_names import (
    check_display_name_free,
    raise_on_display_name_conflict,
    tool_source_label,
)
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)


def _normalize_credential_scope(auth_type: str | None, credential_scope: str) -> str:
    """Force ``credential_scope`` back to the column default when the
    resulting ``auth_type`` isn't ``static_api_key``.

    ``credential_scope``/``credential_scheme``/``credential_header`` are
    only MEANINGFUL for ``auth_type='static_api_key'``, but the schema
    carries no CHECK constraint tying them to it (``McpServerPatch``
    accepts either field independently of the other). Leaving
    ``credential_scope='per_user'`` behind after switching a server AWAY
    from ``static_api_key`` (e.g. to ``oauth`` via ``AuthConfigSection``'s
    normal "Save Auth" button) made that server indistinguishable, to a
    naive ``credential_scope == "per_user" and not has_static_api_key``
    check, from the genuine per-user-static-credential-with-no-shared-key
    shape the per-user credential was built for — and the admin UI's "Remove my
    credential" for that shape calls ``DELETE /api/me/tokens/{id}``, which
    deletes WHATEVER ``oauth_tokens`` row exists for (admin, server) with
    no ``auth_type`` guard of its own. On a real OAuth server that row is
    the admin's actual OAuth access/refresh token.

    Called from both ``create_mcp_server`` and ``update_mcp_server`` so
    the invariant holds regardless of entry path, on any WRITE through
    this service — a row can never persist ``credential_scope='per_user'``
    with a non-static ``auth_type`` as a RESULT of a create or update call.
    This does NOT retroactively fix a row already sitting in the DB when
    this commit lands: that row self-heals
    the next time anything patches it (``update_mcp_server`` re-derives
    from the row's OWN current/new ``auth_type`` every call, regardless of
    what the patch touches), and until then the admin UI's own gate
    (``OwnAdminCredentialInline``'s ``auth_type``/``kind`` check) already
    covers it — no backfill migration is needed.
    """
    if auth_type != McpAuthType.STATIC_API_KEY and credential_scope != McpCredentialScope.SHARED:
        return McpCredentialScope.SHARED
    return credential_scope


PER_USER_KEY_REFUSED = "a per-user server has no shared key; employees enter their own"


def _refuse_key_for_per_user(
    auth_type: str | None, credential_scope: str, static_api_key: str | None
) -> None:
    """Refuse a shared key on a server whose resulting scope is per-user.

    Decision 2026-10-01 (maintainer): a per-user static server has no
    shared key in any scenario — each employee's own credential is sent on
    their calls, and an admin-initiated call (Refresh Manifest, Test
    Connection) uses the acting admin's own credential. Raises
    ``ValidationError`` (422) when a non-empty ``static_api_key`` arrives
    with a resulting ``auth_type=static_api_key`` + ``credential_scope=
    per_user``; called before anything is written, so a refused patch
    changes nothing. *auth_type*/*credential_scope* are the values the row
    WILL have (after ``_normalize_credential_scope``).
    """
    if (
        static_api_key
        and auth_type == McpAuthType.STATIC_API_KEY
        and credential_scope == McpCredentialScope.PER_USER
    ):
        raise ValidationError(PER_USER_KEY_REFUSED, status_code=422)


async def _check_wrapper_key_rules(
    db: AsyncSession, server: McpServer, body: McpServerPatch, new_auth_type: str | None
) -> None:
    """A wrapper's key rules (``_wrapper_key_rules``, shared with the wrapper API) for this patch.

    Refuses before anything is written and replaces ``body.static_api_key`` with the cleaned key.
    """
    wrapper = await db.scalar(select(ApiWrapper).where(ApiWrapper.mcp_server_id == server.id))
    if wrapper is None:
        return
    _scope, cleaned = check_key_settings(
        auth_type=new_auth_type,
        credential_scope=_normalize_credential_scope(
            new_auth_type,
            body.credential_scope if body.credential_scope is not None else server.credential_scope,
        ),
        transport=wrapper.transport,
        token_injection=wrapper.token_injection,
        cli_extra_env=wrapper.cli_extra_env,
        static_api_key=body.static_api_key,
    )
    if body.static_api_key:
        body.static_api_key = cleaned


def mcp_server_to_response(server: McpServer) -> McpServerResponse:
    """Serialize an ``McpServer`` ORM row to its API response shape.

    Returning a Pydantic instance (not the raw ORM row) mirrors
    ``backend/services/llm_models.py``'s ``model_to_response`` convention —
    keeps callers (the REST adapter AND the Admin Control tools) decoupled
    from ORM session/detachment lifetime, and gives the tool surface a
    directly JSON-serializable result.

    ``tool_count`` is set here, the one place every
    ``McpServerResponse`` is built: the number of tools in a native
    server's cached manifest, ``None`` when never fetched and for every
    wrapper or local row.
    """
    response = McpServerResponse.model_validate(server)
    if server.kind == McpServerKind.NATIVE_MCP and server.capability_manifest is not None:
        # A stored manifest that is malformed (not a dict, `tools` not a
        # list) was still fetched: it counts 0, not null — null means
        # "never fetched" to the admin page. Never raises (manifest_tools).
        response.tool_count = len(manifest_tool_names(server.capability_manifest))
    response.needs_key = wrapper_needs_key(server)
    return response


async def _to_response(db: AsyncSession, server: McpServer) -> McpServerResponse:
    """``mcp_server_to_response`` plus ``persona_count``: the shared personas attaching *server*."""
    response = mcp_server_to_response(server)
    response.persona_count = (await shared_persona_counts(db, [server.id])).get(server.id, 0)
    return response


#: Where an execution environment is edited and deleted.
_ENVIRONMENT_ROUTE = "/api/admin/tools/environments/{id}"
_ENVIRONMENT_HINT = (
    "manage it on the Tools page, Environments tab (API {route}; Studio Assistant "
    "update_environment/delete_environment)"
)


def _environment_hint(server: McpServer | McpServerResponse) -> str:
    return _ENVIRONMENT_HINT.format(route=_ENVIRONMENT_ROUTE.format(id=server.id))


def _environment_refusal(
    server: McpServer, action: str, *, status_code: int = 400
) -> ValidationError:
    """The generic routes cannot *action* an execution environment: it has
    no base URL, credentials or fetched manifest of its own."""
    return ValidationError(
        f"{server.display_name!r} is an execution environment: {action} is not available "
        f"here; {_environment_hint(server)}.",
        status_code=status_code,
    )


#: Where a service is edited and deleted.
_SERVICE_ROUTE = "/api/admin/tools/services/{id}"
_SERVICE_HINT = "manage it through its own API {route} (Tools page, Services tab)"


def _service_hint(server: McpServer | McpServerResponse) -> str:
    return _SERVICE_HINT.format(route=_SERVICE_ROUTE.format(id=server.id))


def _service_refusal(server: McpServer, action: str, *, status_code: int = 400) -> ValidationError:
    """The generic routes cannot *action* a service: it has no base URL, shared
    credentials or fetched manifest of its own - its manifest comes
    from its active revision."""
    return ValidationError(
        f"{server.display_name!r} is a service: {action} is not available "
        f"here; {_service_hint(server)}.",
        status_code=status_code,
    )


def _sidecar_refusal(
    server: McpServer, action: str, *, status_code: int = 400
) -> ValidationError | None:
    """The refusal of *action* on a server whose kind has its own API (an
    execution environment, a service), else ``None``."""
    if server.kind == McpServerKind.ENVIRONMENT:
        return _environment_refusal(server, action, status_code=status_code)
    if server.kind == McpServerKind.SERVICE:
        return _service_refusal(server, action, status_code=status_code)
    return None


#: Where the built-in tools server is managed.
_BUILTIN_HINT = (
    "manage it on the Tools page, Built-in tab (API /api/admin/tools/built-in; Studio "
    "Assistant list_builtin_tools/update_builtin_tool_settings). It can be enabled, "
    "disabled and attached to personas, nothing else"
)


def _builtin_refusal(
    server: McpServer | McpServerResponse, action: str, *, status_code: int = 400
) -> ValidationError:
    """The built-in tools server is defined in code: it cannot be created,
    edited or deleted, and has no URL, credentials or fetched manifest."""
    return ValidationError(
        f"{server.display_name!r} is the built-in tools server: {action} is not available "
        f"here; {_BUILTIN_HINT}.",
        status_code=status_code,
    )


def probe_refusal(server: McpServerResponse) -> ValidationError | None:
    """The refusal of a live connectivity probe (``/test``) of *server* when
    it is an execution environment, a service or the built-in tools server (400), else
    ``None``. Pure: the route already holds the server."""
    if server.kind == McpServerKind.BUILTIN:
        return _builtin_refusal(server, "a connection test")
    if server.kind == McpServerKind.SERVICE:
        return ValidationError(
            f"{server.display_name!r} is a service: a connection test is not "
            f"available here; {_service_hint(server)}.",
            status_code=400,
        )
    if server.kind != McpServerKind.ENVIRONMENT:
        return None
    return ValidationError(
        f"{server.display_name!r} is an execution environment: a connection test is not "
        f"available here; {_environment_hint(server)}.",
        status_code=400,
    )


async def _get_server_or_404(db: AsyncSession, server_id: UUID) -> McpServer:
    server = await db.get(McpServer, server_id)
    if server is None:
        raise NotFoundError("MCP server not found")
    return server


def _oauth_conflict(message: str) -> ConflictError:
    """The write phase found the row changed since the OAuth settings were
    resolved — a ``McpOAuthRefusal`` with ``code='oauth_conflict'``."""
    return ConflictError(
        message,
        detail=McpOAuthRefusal(code="oauth_conflict", field=None, message=message).model_dump(),
    )


async def _get_server_for_update_or_404(db: AsyncSession, server_id: UUID) -> McpServer:
    """The row, locked ``FOR UPDATE`` until the transaction ends, re-read from
    the database (the write phase's atomic conflict check)."""
    server = await db.get(McpServer, server_id, with_for_update=True, populate_existing=True)
    if server is None:
        raise NotFoundError("MCP server not found")
    return server


async def list_mcp_servers() -> list[McpServerResponse]:
    """List every registered MCP server, ordered by display name."""
    async with session() as db:
        result = await db.execute(select(McpServer).order_by(func.lower(McpServer.display_name)))
        servers = list(result.scalars().all())
        counts = await shared_persona_counts(db, [s.id for s in servers])
        responses = []
        for server in servers:
            response = mcp_server_to_response(server)
            response.persona_count = counts.get(server.id, 0)
            responses.append(response)
        return responses


async def get_mcp_server(server_id: UUID) -> McpServerResponse:
    """Return a single MCP server by id. Raises ``NotFoundError`` if missing."""
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        return await _to_response(db, server)


async def resolve_mcp_server_auth_headers(
    server_id: UUID, *, acting_user_id: UUID | None = None
) -> AdminAuth:
    """Auth headers for an admin-initiated call against *server_id*.

    Used by the admin's Test connection endpoint (``backend/api/admin/mcp_servers.py``
    stays the one place that calls ``fetch_manifest`` for that diagnostic —
    see that module's docstring — so it needs headers without a full
    service round-trip). Raises ``NotFoundError`` if the server doesn't
    exist. *acting_user_id* is the calling admin's own id —
    see ``backend.services.mcp_credentials.resolve_admin_auth_headers`` for
    what the returned ``AdminAuth`` means (OAuth servers:
    the admin's own token, or ``needs_admin_oauth_connect``).
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        return await resolve_admin_auth_headers(db, server, acting_user_id=acting_user_id)


async def list_mcp_server_tools(server_id: UUID) -> list[ToolOut]:
    """Return the available tools for an MCP server.

    For ``native_mcp`` servers this reads the cached ``capability_manifest``.
    For ``wrapper`` servers this synthesises tools from the
    ``api_wrappers.operations`` list. Returns an empty list (not an error)
    when no manifest or operations are present. Raises ``NotFoundError`` if
    the server doesn't exist.

    Each tool's ``mutating`` is the tool's OWN inferred classification —
    HTTP method for a wrapper, MCP annotations for a native_mcp/local
    server — with no skill context: it is what a NEWLY declared tool with
    no admin override would resolve to. lets the admin
    skill editor show a resolved classification for a candidate tool
    before it is declared on any skill.

    Classification is batched via ``infer_mutating_for_listing`` rather than one ``infer_mutating``
    call per tool: the latter
    re-resolves the server's wrapper/local sibling row on every call, so a
    wrapper or local server with N tools issued N+1 statements to render
    one list. The batched call resolves that sibling row once for the
    whole tool list and returns identical values to what N independent
    ``infer_mutating`` calls would have — see its docstring for why this
    is listing-only and must never be used at dispatch time.

    Each tool's ``used_by`` lists the shared skills declaring
    it on this server, from one grouped query for the whole listing
    (``shared_skills_declaring`` — the same lookup the refresh's
    removed-tools report uses). Personal skills are never included. Its
    ``attached_by`` lists the shared personas
    attaching it (``persona_servers`` — the whole manifest, or by name).
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        tool_map = await resolve_server_tools(db, server)
        sibling: dict = {}  # the wrapper / local row, read once for both classifications
        mutating_by_tool = await infer_mutating_for_listing(
            db, server, list(tool_map.keys()), memo=sibling
        )
        used_by = await shared_skills_declaring(db, server.id, tool_map.keys())
        attached_by = await shared_personas_attaching(db, server.id, tool_map.keys())
        # Each tool's own "Ask before running" and what a call does now.
        ask_modes, ask_default = await tool_confirm.listing_settings(db, server.id)
        destructive_by_tool = await infer_destructive_for_listing(
            db, server, list(tool_map), memo=sibling
        )
        out: list[ToolOut] = []
        for name, meta in tool_map.items():
            own = ask_modes.get(name)
            mutating = mutating_by_tool.get(name)
            destructive = destructive_by_tool.get(name, False)
            if own is not None:
                asks, reason = own == ToolAskMode.ASK, "tool"
            else:
                asks = tool_confirm.default_asks(
                    ask_default, mutating=mutating, destructive=destructive
                )
                reason = "workspace"
            out.append(
                ToolOut(
                    name=name,
                    description=meta.get("description"),
                    input_schema=meta.get("input_schema"),
                    mutating=mutating,
                    used_by=used_by.get(name, []),
                    attached_by=attached_by.get(name, []),
                    ask_mode=own.value if own is not None else "default",
                    destructive=destructive,
                    asks=asks,
                    asks_reason=reason,
                )
            )
        return out


async def get_mcp_server_manifest(server_id: UUID) -> McpServerManifest:
    """Return *server_id*'s manifest as stored, with its refresh time.

    Resolved per kind by ``resolve_server_manifest`` — the same place the
    tool listing above reads — so the raw view and the listing never
    disagree about where a kind keeps its manifest. Raises ``NotFoundError``
    if the server doesn't exist.
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        return McpServerManifest(
            manifest=await resolve_server_manifest(db, server),
            manifest_refreshed_at=server.manifest_refreshed_at,
        )


async def create_mcp_server(actor: Actor, body: McpServerCreate) -> McpServerResponse:
    """Create a new native MCP server, write its audit row, and return it.

    The display name is the server's only name (no stored
    slug); a taken one (case-insensitive, across every tool source) raises
    ``ConflictError`` (409) before anything is written. Best-effort fetches
    the manifest immediately after create — failures are logged, never raised.

    an OAuth server's settings are resolved (discovery,
    registration) BEFORE the write's session is opened — no connection sits
    idle in a transaction during that network I/O — and a refusal (422)
    leaves no row. The id is chosen up front: registration needs this
    server's callback URL.
    """
    server_id = uuid.uuid4()
    display_name = body.display_name.strip()
    if not display_name:
        raise ValidationError("display_name must not be blank")
    plan: OAuthPlan | None = None
    if body.auth_type == McpAuthType.OAUTH:
        async with session() as db:
            # Refuse a taken name before registering anything.
            await check_display_name_free(db, display_name)
            public_url = await _public_url_or_none(db)
        plan = await plan_oauth_save(
            server_id=server_id,
            display_name=display_name,
            base_url=body.base_url,
            public_url=public_url,
            stored=StoredOAuth(),
            typed=TypedOAuth(
                authorize_url=body.oauth_authorize_url,
                token_url=body.oauth_token_url,
                scopes=body.oauth_scopes,
                client_id=body.oauth_client_id,
                client_secret=body.oauth_client_secret,
            ),
        )

    async with session() as db:
        await check_display_name_free(db, display_name)

        data = body.model_dump(exclude={"oauth_client_secret"})
        data["display_name"] = display_name
        # Root cause — see _normalize_credential_scope's
        # own docstring: a server can never be CREATED with credential_scope
        # ='per_user' unless its own auth_type is static_api_key.
        data["credential_scope"] = _normalize_credential_scope(
            data.get("auth_type"), data["credential_scope"]
        )
        server = McpServer(id=server_id, **data)
        if plan is not None:
            apply_plan(server, plan)
        try:
            async with db.begin_nested():
                db.add(server)
                await db.flush()
        except IntegrityError as e:
            raise_on_display_name_conflict(e)
        if plan is not None:
            await write_plan_secret(db, server_id, plan)
        elif body.oauth_client_secret:
            await _store_client_secret(db, server_id, body.oauth_client_secret)
        await db.commit()
        await db.refresh(server)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.MCP_DISCOVERED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "id": str(server.id),
                **{
                    **body.model_dump(exclude={"oauth_client_secret"}),
                    "display_name": display_name,
                },
                **(discovery_audit(plan) if plan is not None else {}),
            },
            tables_written=["mcp_servers"],
        )

        # Best-effort manifest fetch — failures are logged and do not block the response.
        # acting_user_id=actor.id so a per_user server resolves as
        # the creating admin's own stored credential, if any (never a shared key).
        await _try_refresh_manifest(server, db, acting_user_id=actor.id)

        return await _to_response(db, server)


async def update_mcp_server(
    actor: Actor, server_id: UUID, body: McpServerPatch
) -> McpServerResponse:
    """Partially update an MCP server, write its audit row, and return it.

    Preserves the pre-refactor cascade/eager-delete behavior for employee
    OAuth tokens (switching away from ``oauth``, or changing
    ``oauth_scopes``, forces re-consent), the oauth-required-fields
    validation (raises ``ValidationError``) — relaxed: an
    empty endpoint is discovered and an empty client ID registered when the
    server allows it (``_mcp_oauth_setup.plan_oauth_save``) — the
    production https-only validation for oauth endpoint URLs, and the
    pgcrypto secret writes.
    a patch carrying a ``static_api_key`` for a server whose
    resulting scope is per-user is refused (``ValidationError``, 422,
    nothing written), and a server whose resulting state is per-user static
    has any stored shared key removed in the same transaction.
    Raises ``NotFoundError`` if the server doesn't exist, and
    ``ValidationError`` (422) on a blank ``display_name``.

    for a server whose resulting state is oauth the settings are
    resolved (discovery, registration — network I/O) between two sessions,
    never inside the write's transaction; the write then refuses
    (``ConflictError``) if the row changed meanwhile. Stored tokens are
    deleted when the resolved scopes, issuer, token URL or client changed
    (``tokens_invalidated_by``, shared with Re-discover).
    """
    plan: OAuthPlan | None = None
    snapshot: StoredOAuth | None = None
    snapshot_updated_at = None
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        # Every kind: a blank display name is the
        # admin's only label for the server — and an environment's built-in
        # tool descriptions are written from it.
        if body.display_name is not None and not body.display_name.strip():
            raise ValidationError("display_name must not be blank")
        # The built-in server is defined in code. Enable/disable
        # have their own routes; nothing else about it is editable.
        if server.kind == McpServerKind.BUILTIN:
            fields = sorted(f for f in body.model_fields_set if getattr(body, f) is not None)
            if fields:
                raise _builtin_refusal(server, f"changing {', '.join(fields)}", status_code=422)
        # An execution environment keeps no URL or credentials;
        # only its display name may change here (enable/disable have their
        # own routes). Everything else is edited through its own API.
        # A service allows nothing here, its name included: its OAuth
        # settings are entered by hand and saved through its own API.
        if server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.SERVICE):
            allowed = {"display_name"} if server.kind == McpServerKind.ENVIRONMENT else set()
            fields = sorted(
                f for f in body.model_fields_set - allowed if getattr(body, f) is not None
            )
            refusal = _sidecar_refusal(server, f"changing {', '.join(fields)}", status_code=422)
            if fields and refusal is not None:
                raise refusal
        new_auth_type = body.auth_type if body.auth_type is not None else server.auth_type
        # A wrapper's key rules are the wrapper API's (one shared helper).
        if server.kind == McpServerKind.WRAPPER:
            await _check_wrapper_key_rules(db, server, body, new_auth_type)
        if new_auth_type == McpAuthType.OAUTH:
            _refuse_key_for_per_user(
                new_auth_type,
                _normalize_credential_scope(
                    new_auth_type,
                    body.credential_scope
                    if body.credential_scope is not None
                    else server.credential_scope,
                ),
                body.static_api_key,
            )
            snapshot = StoredOAuth.of(server)
            snapshot_updated_at = server.updated_at
            display_name = body.display_name or server.display_name
            base_url = body.base_url or server.base_url
            public_url = await _public_url_or_none(db)
    if snapshot is not None:
        # Resolve the OAuth settings: missing endpoints are
        # discovered, a missing client ID is registered, and what cannot be
        # resolved is refused (422) — before anything is written. With every
        # value present nothing is fetched and the earlier required-fields /
        # https checks apply.
        plan = await plan_oauth_save(
            server_id=server_id,
            display_name=display_name,
            base_url=base_url,
            public_url=public_url,
            stored=snapshot,
            typed=TypedOAuth(
                authorize_url=body.oauth_authorize_url,
                token_url=body.oauth_token_url,
                scopes=body.oauth_scopes,
                client_id=body.oauth_client_id,
                client_secret=body.oauth_client_secret,
            ),
        )

    async with session() as db:
        # Row-locked (FOR UPDATE) before the comparison, so two concurrent
        # writers cannot both see the snapshot's updated_at: the second waits
        # for the first's commit, then sees its change and gets a 409.
        server = await _get_server_for_update_or_404(db, server_id)
        if plan is not None and server.updated_at != snapshot_updated_at:
            raise _oauth_conflict(
                f"{server.display_name!r} was changed while its OAuth settings were being "
                "resolved — reload it and save again"
            )

        # A rename must not take another tool source's display name.
        if body.display_name is not None:
            new_display_name = body.display_name.strip()
            if new_display_name.lower() != server.display_name.lower():
                await check_display_name_free(db, new_display_name, exclude_id=server_id)
            body.display_name = new_display_name

        was_oauth = server.auth_type == McpAuthType.OAUTH
        old_auth_type, old_credential_scope = server.auth_type, server.credential_scope
        # Captured before the patch — see the view cleanup below.
        was_per_user_static = is_per_user_static_server(server)
        old_base_url = server.base_url
        old_credential_shape = (server.credential_scheme, server.credential_header)
        new_auth_type = body.auth_type if body.auth_type is not None else server.auth_type

        # Refuse a shared key for a server that will be per-user,
        # before anything below writes (token deletes included).
        new_credential_scope = _normalize_credential_scope(
            new_auth_type,
            body.credential_scope if body.credential_scope is not None else server.credential_scope,
        )
        _refuse_key_for_per_user(new_auth_type, new_credential_scope, body.static_api_key)

        # Cascade-delete employee OAuth tokens when switching away from oauth.
        switching_away_from_oauth = (
            was_oauth and body.auth_type is not None and body.auth_type != McpAuthType.OAUTH
        )
        if switching_away_from_oauth:
            await db.execute(delete(OauthToken).where(OauthToken.mcp_server_id == server_id))

        # Eager token deletion when oauth_scopes change (force re-consent with new scopes).
        # Skip if already deleted by the switch-away branch above. For an
        # oauth server the rule is Re-discover's: the resolved
        # scopes, issuer, token URL or client changed.
        old_scopes = set(server.oauth_scopes or [])
        if plan is not None and snapshot is not None:
            oauth_tokens_changed = tokens_invalidated_by(snapshot, plan)
        else:
            oauth_tokens_changed = (
                body.oauth_scopes is not None and set(body.oauth_scopes) != old_scopes
            )
        if oauth_tokens_changed and not switching_away_from_oauth:
            await db.execute(delete(OauthToken).where(OauthToken.mcp_server_id == server_id))

        # Apply non-secret fields.
        oauth_fields = (
            "oauth_authorize_url",
            "oauth_token_url",
            "oauth_scopes",
            "oauth_client_id",
        )
        for field in (
            "display_name",
            "base_url",
            "auth_type",
            *oauth_fields,
            "credential_scope",
            "credential_scheme",
            "credential_header",
        ):
            if plan is not None and field in oauth_fields:
                continue
            value = getattr(body, field)
            if value is not None:
                setattr(server, field, value)
        if plan is not None:
            apply_plan(server, plan)
        # A renamed display name hits the unique index at the first flush; do it
        # here so a lost race is a 409, not whichever later statement autoflushes.
        try:
            await db.flush()
        except IntegrityError as e:
            await db.rollback()
            raise_on_display_name_conflict(e)

        # Root cause — same invariant as create_mcp_server,
        # enforced AFTER the patch above is applied (so it catches both an
        # explicit auth_type change in THIS patch and one already sitting on
        # the row from before this fix existed).
        server.credential_scope = _normalize_credential_scope(
            server.auth_type, server.credential_scope
        )
        server.updated_at = datetime.now(UTC)
        # A wrapper: the wrapper API's rule (one helper), on this path too — a per-employee
        # wrapper holds no shared key; a changed auth type or scope removes the employees' keys.
        wrapper_credentials_dropped = (
            await drop_stale_credentials(
                db, server, old_auth_type=old_auth_type, old_scope=old_credential_scope
            )
            if server.kind == McpServerKind.WRAPPER
            else None
        )

        # Employees' tool views (user_mcp_tool_views) follow their
        # credential rows by FK, but switching a per-user static server to a
        # shared credential, to no auth or to OAuth keeps those rows (only the
        # switch AWAY from oauth above deletes them), and a new base URL points
        # the same credentials at another upstream, and a new credential scheme
        # or header sends them differently (a view fetched under a wrong
        # header may list only what the upstream shows unauthenticated). In each case no view still
        # describes what the server offers: drop them; the next dispatch
        # fetches afresh if the server is (again) per-user static.
        if was_per_user_static and (
            not is_per_user_static_server(server)
            or server.base_url != old_base_url
            or (server.credential_scheme, server.credential_header) != old_credential_shape
        ):
            await user_tool_views.delete_views_for_server(db, server_id)

        # Encrypt and store secrets via pgcrypto (only when a non-empty value is
        # supplied — or, for an oauth server, as its resolved plan says: a
        # registered client's secret, or none for a public client).
        dek = credential_key()
        if plan is not None:
            await write_plan_secret(db, server_id, plan)
        elif body.oauth_client_secret:
            await _store_client_secret(db, server_id, body.oauth_client_secret)
        if body.static_api_key:
            await db.execute(
                text(
                    "UPDATE mcp_servers SET static_api_key = "
                    "pgp_sym_encrypt(:key, :dek) WHERE id = :id"
                ),
                {"key": body.static_api_key, "dek": dek, "id": str(server_id)},
            )
        # Decision 2026-10-01: a server whose resulting state is
        # per-user static holds no shared key — cleared in this same
        # transaction on EVERY save, not only on the switch, so a key left on
        # a row from before that decision never survives a save (and a later
        # switch back to Shared cannot turn it on again). A per-user server
        # never uses one (resolve_admin_auth_headers); migration 0112 cleared
        # existing rows once.
        if is_per_user_static_server(server):
            await db.execute(
                text("UPDATE mcp_servers SET static_api_key = NULL WHERE id = :id"),
                {"id": str(server_id)},
            )

        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            raise_on_display_name_conflict(e)
        await db.refresh(server)

        tokens_invalidated = switching_away_from_oauth or oauth_tokens_changed
        wrapper_audit: dict = {}
        if wrapper_credentials_dropped is not None:
            # A wrapper reports the effective settings and how many employee keys were removed.
            tokens_invalidated = wrapper_credentials_dropped
            wrapper_audit = {
                "auth_type": server.auth_type,
                "credential_scope": server.credential_scope,
            }
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "server_id": str(server_id),
                "tokens_invalidated": tokens_invalidated,
                **body.model_dump(
                    exclude_none=True, exclude={"oauth_client_secret", "static_api_key"}
                ),
                **wrapper_audit,
                **(discovery_audit(plan) if plan is not None else {}),
            },
            tables_written=["mcp_servers"],
        )

        return await _to_response(db, server)


async def _public_url_or_none(db: AsyncSession) -> str | None:
    try:
        return await get_public_url(db)
    except RuntimeError:
        return None


async def _store_client_secret(db: AsyncSession, server_id: UUID, secret: str) -> None:
    """Encrypt an admin-entered OAuth client secret onto the row (pgcrypto); no commit."""
    await db.execute(
        text(
            "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt(:secret, :dek)"
            " WHERE id = :id"
        ),
        {"secret": secret, "dek": credential_key(), "id": str(server_id)},
    )


async def rediscover_oauth(actor: Actor, server_id: UUID) -> OAuthRediscoverResult:
    """Re-run OAuth discovery for an OAuth server and update its discovered values.

    Only values discovery (or dynamic client registration) supplied are
    updated; a value the admin entered is never touched. Stored tokens are
    deleted when the scopes, issuer, token endpoint or client changed (each
    user connects again on next use). Audited as ``CONFIG_FIX_APPLIED`` with
    ``action='oauth_rediscovered'`` and the changes — never a secret.

    Raises ``NotFoundError``; ``ValidationError`` 400 when the server does
    not use OAuth, 422 when its settings were never discovered, the issuer
    changed under a typed client, or a registration is refused; 502 when
    discovery fails; ``ConflictError`` when the row changed meanwhile.
    Discovery and registration run between two sessions, never inside the
    write's transaction.
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        if server.kind == McpServerKind.SERVICE:
            # A service's OAuth settings are entered by hand - there
            # is nothing to discover.
            raise _service_refusal(server, "OAuth re-discovery")
        if server.kind != McpServerKind.NATIVE_MCP or server.auth_type != McpAuthType.OAUTH:
            raise ValidationError(
                f"{server.display_name!r} does not use OAuth — there is nothing to discover",
                status_code=400,
            )
        stored = StoredOAuth.of(server)
        snapshot_updated_at = server.updated_at
        display_name, base_url = server.display_name, server.base_url
        public_url = await _public_url_or_none(db)
    plan = await plan_rediscover(server_id, display_name, base_url, public_url, stored)
    tokens_invalidated = tokens_invalidated_by(stored, plan)

    async with session() as db:
        server = await _get_server_for_update_or_404(db, server_id)  # see update_mcp_server
        if server.updated_at != snapshot_updated_at:
            raise _oauth_conflict(
                f"{display_name!r} was changed while it was being re-discovered — try again"
            )
        apply_plan(server, plan)
        server.updated_at = datetime.now(UTC)
        await write_plan_secret(db, server_id, plan)
        if tokens_invalidated:
            await db.execute(delete(OauthToken).where(OauthToken.mcp_server_id == server_id))
        await db.commit()
        await db.refresh(server)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "server_id": str(server_id),
                "action": "oauth_rediscovered",
                "changes": plan.changes,
                "tokens_invalidated": tokens_invalidated,
                **discovery_audit(plan),
            },
            tables_written=["mcp_servers", "oauth_tokens"]
            if tokens_invalidated
            else ["mcp_servers"],
        )
        return OAuthRediscoverResult(
            server=await _to_response(db, server),
            changes=[OAuthFieldChange(**c) for c in plan.changes],
            client_registered=plan.registered is not None,
            tokens_invalidated=tokens_invalidated,
        )


async def delete_mcp_server(actor: Actor, server_id: UUID) -> None:
    """Delete an MCP server and write its audit row.

    Raises ``NotFoundError`` if the server doesn't exist. Raises
    ``ConflictError`` if any NON-personal skill still references this
    server (mirrors the ``ON DELETE RESTRICT`` FK — surfaced as a friendly
    error instead of an ``IntegrityError``). A PERSONAL skill never blocks
    this delete and is never named in the 409.
    Only its ``skill_tools`` rows on THIS server are removed; the skill
    survives with its tools on other servers, or tool-less if this server
    was its only source of tools (see
    ``backend.services._personal_skills_cascade``'s
    ``cascade_or_raise_on_personal_skills_for_server``).
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        if server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.SERVICE):
            # Its own delete audits it as an environment
            # (a service).
            refusal = _sidecar_refusal(server, "deleting it")
            assert refusal is not None
            raise ConflictError(str(refusal))
        if server.kind == McpServerKind.BUILTIN:
            # Defined in code, seeded at boot — disable it instead.
            raise ConflictError(str(_builtin_refusal(server, "deleting it")))

        skills_result = await db.execute(
            select(Skill)
            .join(SkillTool, SkillTool.skill_id == Skill.id)
            .where(SkillTool.mcp_server_id == server_id)
            .distinct()
        )
        blocking_skills = list(skills_result.scalars().all())
        await cascade_or_raise_on_personal_skills_for_server(
            db,
            server_id,
            blocking_skills,
            message_fn=lambda non_personal: (
                f"{len(non_personal)} skill(s) use this server "
                f"({', '.join(repr(s.name) for s in non_personal)}); reassign or delete them first"
            ),
        )

        await db.delete(server)
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"deleted_id": str(server_id)},
            tables_written=["mcp_servers"],
        )


async def refresh_manifest(
    server_id: UUID, *, acting_user_id: UUID | None = None
) -> ManifestRefreshResult:
    """Fetch tools/list live and update the cached capability manifest.

    Raises ``NotFoundError`` if the server doesn't exist. Raises
    ``ValidationError`` (``status_code=502``) if the upstream fetch fails,
    or (``status_code=400``) if auth resolution reports a skip reason —
    see ``acting_user_id`` below. Also backfills any of the server's
    skills still unclassified (``mutating IS NULL``) from the fresh
    manifest's annotations — never overwrites an explicit True/False.
    The result's ``removed_tools_in_use`` lists the tools the
    new manifest dropped that a shared skill or a security profile still
    uses; the manifest is replaced either way.

    *acting_user_id* is the calling admin's own id, passed
    through to ``resolve_admin_auth_headers`` so a ``per_user`` server
    (which never uses a shared key) can resolve as that
    admin's own stored credential instead of unconditionally skipping. ``None`` (the
    background refresher's own path, which never acts as anyone —
    ``list_native_servers_for_refresh`` below) keeps the earlier skip
    behaviour unchanged.
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        if server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.SERVICE):
            # Its manifest is synthesised, never fetched.
            refusal = _sidecar_refusal(server, "a manifest refresh")
            assert refusal is not None
            raise refusal
        if server.kind == McpServerKind.BUILTIN:
            # Its manifest is synthesised from the registry.
            raise _builtin_refusal(server, "a manifest refresh")

        auth = await resolve_admin_auth_headers(db, server, acting_user_id=acting_user_id)
        if auth.skip_reason is not None:
            logger.info(
                "Manifest refresh skipped for %s: %s",
                tool_source_label(server.id, server.display_name),
                auth.skip_reason,
            )
            if auth.needs_admin_oauth_connect:
                raise _oauth_connect_refusal(auth.skip_reason)
            # A temporary IdP failure refreshing the admin's own
            # OAuth token is a 503 (try again), not a bad request.
            raise ValidationError(auth.skip_reason, status_code=503 if auth.transient else 400)

        try:
            manifest = await fetch_manifest(server.base_url, auth_headers=auth.headers)
        except ManifestFetchError as exc:
            if is_admin_oauth_token_refused(server, auth, exc.status_code):
                logger.info(
                    "Manifest refresh for %s: upstream refused the admin's token",
                    tool_source_label(server.id, server.display_name),
                )
                raise _oauth_connect_refusal(
                    admin_oauth_connect_reason(server.display_name)
                ) from exc
            raise ValidationError(f"Manifest fetch failed: {exc}", status_code=502) from exc
        except Exception as exc:
            raise ValidationError(f"Manifest fetch failed: {exc}", status_code=502) from exc

        # Report (never block) removed tools still in use —
        # computed before the write, against the manifest being replaced.
        removed_in_use = await removed_tools_in_use(
            db, server_id, server.capability_manifest, manifest
        )
        server.capability_manifest = manifest
        server.manifest_refreshed_at = datetime.now(UTC)
        server.updated_at = datetime.now(UTC)
        await db.commit()

        # Backfill: re-classify any of this server's skills still unclassified
        # (mutating IS NULL) now that the manifest may carry fresh annotations.
        # Never overwrites an explicit True/False (admin override or prior inference).
        reclassified_count = await reclassify_null_skills_for_server(db, server_id)
        if reclassified_count:
            await db.commit()

        tool_count = len(manifest_tool_names(manifest))
        return ManifestRefreshResult(
            tool_count=tool_count,
            manifest_refreshed_at=server.manifest_refreshed_at,
            reclassified_count=reclassified_count,
            removed_tools_in_use=removed_in_use,
        )


def _oauth_connect_refusal(message: str) -> ValidationError:
    """The refresh's 400 when the admin must (re)connect their own account to
    an OAuth server: a machine-readable ``McpAuthSkipDetail``
    so the admin UI offers Connect."""
    detail = McpAuthSkipDetail(code=NEEDS_ADMIN_OAUTH_CONNECT, message=message).model_dump()
    return ValidationError(message, status_code=400, detail=detail)


async def enable_mcp_server(actor: Actor, server_id: UUID) -> McpServerResponse:
    """Enable an MCP server, write its audit row, and return it.

    Raises ``NotFoundError`` if the server doesn't exist.
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        if (
            server.kind == McpServerKind.SERVICE
            and server.auth_type == McpAuthType.OAUTH
            and not server.oauth_client_id
        ):
            # An imported OAuth service has no client yet: the same
            # refusal as the service's own save.
            from backend.services.tool_services import OAUTH_CLIENT_MISSING_MESSAGE

            raise ValidationError(
                OAUTH_CLIENT_MISSING_MESSAGE,
                detail={
                    "code": "oauth_client_id_required",
                    "field": "enabled",
                    "message": OAUTH_CLIENT_MISSING_MESSAGE,
                },
            )
        server.enabled = True
        server.updated_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(server)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"server_id": str(server_id), "enabled": True},
            tables_written=["mcp_servers"],
        )
        return await _to_response(db, server)


async def disable_mcp_server(actor: Actor, server_id: UUID) -> McpServerResponse:
    """Disable an MCP server, write its audit row, and return it.

    Raises ``NotFoundError`` if the server doesn't exist.
    """
    async with session() as db:
        server = await _get_server_or_404(db, server_id)
        server.enabled = False
        server.updated_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(server)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.CONFIG_FIX_APPLIED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"server_id": str(server_id), "enabled": False},
            tables_written=["mcp_servers"],
        )
        return await _to_response(db, server)


# ---------------------------------------------------------------------------


async def _try_refresh_manifest(
    server: McpServer, db: AsyncSession, *, acting_user_id: UUID | None = None
) -> None:
    """Best-effort manifest fetch — logs on failure, never raises.

    The registration fetch: for an OAuth server it runs as the
    creating admin's own token; with none stored (always the case for a
    server that did not exist a moment ago) it is skipped, and the server
    is created without a manifest — the admin connects their account and
    refreshes it from MCP Servers.
    """
    auth = await resolve_admin_auth_headers(db, server, acting_user_id=acting_user_id)
    if auth.skip_reason is not None:
        logger.info(
            "Manifest fetch skipped for %s: %s",
            tool_source_label(server.id, server.display_name),
            auth.skip_reason,
        )
        return
    try:
        manifest = await fetch_manifest(server.base_url, auth_headers=auth.headers)
        server.capability_manifest = manifest
        server.manifest_refreshed_at = datetime.now(UTC)
        server.updated_at = datetime.now(UTC)
        await db.commit()
        logger.info(
            "Manifest fetched for %s: %d tool(s)",
            tool_source_label(server.id, server.display_name),
            len(manifest_tools(manifest)),
        )
    except Exception:
        logger.warning(
            "Manifest fetch failed for %s — proceeding without manifest",
            tool_source_label(server.id, server.display_name),
        )


# ---------------------------------------------------------------------------
# Background manifest refresher (moved out of backend/main.py)
# ---------------------------------------------------------------------------
#
# `_manifest_refresher`'s deliberate two-phase session structure lives in
# `backend/main.py::_refresh_all_manifests` and must stay there: read the
# server list in ONE session, close it, then do the slow network
# `fetch_manifest()` call per server OUTSIDE any session (so a slow/hanging
# MCP server cannot pin a database connection for the whole sweep), re-opening
# a short session only to write each result back. The two functions below are
# that split's database halves; `fetch_manifest` itself is called from
# `main.py`, never from here.


@dataclass(frozen=True)
class RefreshableServer:
    """A minimal domain value naming one server due for a manifest refresh.

    Deliberately NOT the ORM ``McpServer`` row — it must survive past the
    session that produced it (the whole point of the two-phase split above),
    and an ORM instance would be detached and unsafe to touch once its
    session closes. ``auth_headers``/``skip_reason`` are
    resolved HERE, while the session (and any pgcrypto decrypt it needs) is
    still open — the caller does no DB work of its own before the slow
    network call, preserving the two-phase split.
    """

    id: UUID
    display_name: str
    base_url: str
    # Repr=False — auth_headers carries a DECRYPTED
    # plaintext credential across the session boundary into
    # housekeeping._refresh_all_manifests; nothing logs this object today
    # (grepped every logger.* call in housekeeping.py/mcp_servers.py — only
    # the display name is ever formatted), but the default dataclass repr would
    # print the secret the moment anything ever does (e.g. a future
    # `logger.debug("refreshing %r", server)`). Costs one import, removes
    # the footgun permanently.
    auth_headers: dict[str, str] | None = field(default=None, repr=False)
    skip_reason: str | None = None


async def list_native_servers_for_refresh() -> list[RefreshableServer]:
    """Return every enabled ``native_mcp`` server, as refresh-safe domain values."""
    async with session() as db:
        result = await db.execute(
            select(McpServer).where(
                McpServer.enabled == True,  # noqa: E712
                McpServer.kind == McpServerKind.NATIVE_MCP,
            )
        )
        servers = result.scalars().all()
        refreshable = []
        for s in servers:
            # No acting_user_id — the background refresher never
            # acts as any particular admin/employee; a per_user server always
            # skips (it never uses a stored shared key), and so
            # does an OAuth server (its token is one person's).
            auth = await resolve_admin_auth_headers(db, s)
            refreshable.append(
                RefreshableServer(
                    id=s.id,
                    display_name=s.display_name,
                    base_url=s.base_url,
                    auth_headers=auth.headers,
                    skip_reason=auth.skip_reason,
                )
            )
        return refreshable


async def write_refreshed_manifest(server_id: UUID, manifest: dict) -> None:
    """Write a freshly fetched manifest back to ``server_id``.

    The background refresher's write (``backend.housekeeping``). When the
    new manifest drops tools a shared skill or a security profile still
    uses (the same ``removed_tools_in_use`` the admin refresh
    reports), logs ONE WARNING naming them; the manifest is written
    regardless. A no-op (not an error) if the server was deleted between
    listing and writing — mirrors the pre-refactor ``if s is not None:``
    guard in ``backend/main.py``'s original ``_refresh_all_manifests``.
    """
    async with session() as db:
        s = await db.get(McpServer, server_id)
        if s is None:
            return
        removed_in_use = await removed_tools_in_use(db, server_id, s.capability_manifest, manifest)
        s.capability_manifest = manifest
        s.manifest_refreshed_at = datetime.now(UTC)
        s.updated_at = datetime.now(UTC)
        await db.commit()
        warn_removed_tools_in_use(tool_source_label(s.id, s.display_name), removed_in_use)
