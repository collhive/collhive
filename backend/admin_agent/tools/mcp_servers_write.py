"""Mutating Admin Control tools over the native MCP Servers domain.

Six ``mutating=True`` tools, each a thin adapter over the write service
(``backend.services.mcp_servers``) — this module reimplements NO write logic
itself, only translates between the tool-call shape and the service's
``(actor, server_id?, ...) -> output`` signature. Mirrors
``backend/admin_agent/tools/llm_models_write.py`` exactly. Every call to any
of these six tools is routed through ``wrapper.run_admin_tool``'s confirm
gate (never invoked directly): a mutating tool call is BLOCKED until an
explicit admin ``approved=True`` decision, whether that comes from a
``confirm_cb`` round-trip (the WS transport,
``backend.api.admin.agent_ws``) or (non-interactive callers only)
``confirmed=True`` passed directly.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ConflictError`` / ``ValidationError``) are NOT caught here — the wrapper's
step 3 already maps any ``ServiceError`` to a clean ``error``
``AdminToolResult``, so catching it again here would be redundant.

Input models
------------
``create_mcp_server`` reuses ``McpServerCreate`` directly (identical shape to
the REST body) — no adapter needed.

``update_mcp_server`` needs the target id alongside the partial patch BUT is
a single flat tool-call schema (an LLM-facing tool call gets ONE arguments
object, not a nested one) — ``UpdateMcpServerInput`` is ``McpServerPatch``
plus a required ``server_id``. The handler splits the two back apart using
``args.model_fields_set`` (Pydantic tracks exactly which fields were supplied
at validation time, independent of default values) so the ``McpServerPatch``
handed to the service preserves the same "only these fields change"
partial-update semantics as an ``exclude_unset=True`` REST PATCH.

``delete_mcp_server``/``enable_mcp_server``/``disable_mcp_server``/
``refresh_mcp_server_manifest`` each need only the target ``server_id``.

Scope: native MCP servers only. Local MCP servers and API wrappers are
separate slices, not exposed through this tool surface.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.mcp_servers import (
    ManifestRefreshResult,
    McpServerCreate,
    McpServerPatch,
    McpServerResponse,
)
from backend.services.actor import Actor
from backend.services.mcp_servers import create_mcp_server as _create_mcp_server
from backend.services.mcp_servers import delete_mcp_server as _delete_mcp_server
from backend.services.mcp_servers import disable_mcp_server as _disable_mcp_server
from backend.services.mcp_servers import enable_mcp_server as _enable_mcp_server
from backend.services.mcp_servers import refresh_manifest as _refresh_manifest
from backend.services.mcp_servers import update_mcp_server as _update_mcp_server


class UpdateMcpServerInput(McpServerPatch):
    """``McpServerPatch`` plus the target server id — see the module docstring."""

    server_id: UUID


class DeleteMcpServerInput(BaseModel):
    server_id: UUID


class EnableMcpServerInput(BaseModel):
    server_id: UUID


class DisableMcpServerInput(BaseModel):
    server_id: UUID


class RefreshMcpServerManifestInput(BaseModel):
    server_id: UUID


@admin_tool(
    name="create_mcp_server",
    mutating=True,
    # A secret typed into the chat: the trace keeps its length only.
    secret_args=("oauth_client_secret",),
    input_model=McpServerCreate,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.MCP_SERVERS],
        focus=Ref("result.id"),
    ),
    description=(
        "(Tools page, MCP servers tab.) "
        "Register a new native MCP server (display_name — its only name, unique "
        "across every tool source, case-insensitive; base URL; auth type: "
        "auth_type is one of 'none', 'static_api_key' or 'oauth', or omitted "
        "for no auth). For auth_type='static_api_key', credential_scope ('shared', the "
        "default — one tenant-wide key, or 'per_user' — each employee "
        "enters their own), credential_scheme ('bearer' default, 'basic', "
        "or 'header'), and credential_header (default 'Authorization') "
        "control how the stored key becomes an HTTP header. For "
        "auth_type='oauth', the oauth_authorize_url/oauth_token_url/"
        "oauth_scopes/oauth_client_id fields may be omitted: they are "
        "discovered from the server and a client is registered when it "
        "supports that (otherwise the create is refused, asking for a client "
        "ID and secret). Best-effort "
        "fetches its tool manifest immediately after creation. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in "
        "the panel; if declined, the server is NOT created. Use when the "
        "admin asks to add/register a new MCP server. Not for local "
        "(stdio) MCP servers or API wrappers — those are managed "
        "elsewhere."
    ),
)
async def create_mcp_server(args: McpServerCreate, *, actor: Actor) -> McpServerResponse:
    return await _create_mcp_server(actor, args)


@admin_tool(
    name="update_mcp_server",
    mutating=True,
    secret_args=("static_api_key", "oauth_client_secret"),
    input_model=UpdateMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Update an existing native MCP server by id. Only the fields you "
        "provide are changed; omitted fields are left as-is. Changing "
        "auth_type away from 'oauth', or changing oauth_scopes, revokes any "
        "employees' existing OAuth tokens for this server (forces "
        "re-consent). credential_scope/credential_scheme/credential_header "
        "control a static_api_key server's header shape — see "
        "create_mcp_server's description for the values. Any update that "
        "leaves a server with auth_type='static_api_key' and "
        "credential_scope='per_user' removes its stored static_api_key (a "
        "per-user server has no shared key; employees enter their own), and "
        "an update that sends a static_api_key while the resulting "
        "credential_scope is 'per_user' is refused. MUTATING — this "
        "call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def update_mcp_server(args: UpdateMcpServerInput, *, actor: Actor) -> McpServerResponse:
    patch = McpServerPatch(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name != "server_id"
        }
    )
    return await _update_mcp_server(actor, args.server_id, patch)


@admin_tool(
    name="delete_mcp_server",
    mutating=True,
    input_model=DeleteMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Delete a native MCP server by id. Fails if any skill still uses "
        "this server — reassign or delete those skills first. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is deleted."
    ),
)
async def delete_mcp_server(args: DeleteMcpServerInput, *, actor: Actor) -> dict[str, object]:
    await _delete_mcp_server(actor, args.server_id)
    return {"deleted": True, "server_id": str(args.server_id)}


@admin_tool(
    name="enable_mcp_server",
    mutating=True,
    input_model=EnableMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Enable a native MCP server by id, making its tools available for "
        "skills again. MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is "
        "changed."
    ),
)
async def enable_mcp_server(args: EnableMcpServerInput, *, actor: Actor) -> McpServerResponse:
    return await _enable_mcp_server(actor, args.server_id)


@admin_tool(
    name="disable_mcp_server",
    mutating=True,
    input_model=DisableMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Disable a native MCP server by id, without deleting it. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def disable_mcp_server(args: DisableMcpServerInput, *, actor: Actor) -> McpServerResponse:
    return await _disable_mcp_server(actor, args.server_id)


@admin_tool(
    name="refresh_mcp_server_manifest",
    mutating=True,
    input_model=RefreshMcpServerManifestInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Fetch a native MCP server's tool list live and update its cached "
        "capability manifest. Also backfills the mutating/read-only "
        "classification of any of the server's skills that don't have one "
        "yet, from the manifest's annotations. MUTATING (it writes to the "
        "server row and possibly skill rows) — this call is blocked until "
        "the admin explicitly confirms it in the panel; if declined, "
        "nothing is changed."
    ),
)
async def refresh_mcp_server_manifest(
    args: RefreshMcpServerManifestInput, *, actor: Actor
) -> ManifestRefreshResult:
    # acting_user_id=actor.id — parity with
    # the REST endpoint (backend/api/admin/mcp_servers.py): without this, an
    # admin asking the assistant to refresh a per_user server got the 400
    # skip while the button beside it succeeded.
    return await _refresh_manifest(args.server_id, acting_user_id=actor.id)
