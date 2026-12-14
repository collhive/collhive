"""Mutating Admin Control tools over the local MCP Servers domain.

Three ``mutating=True`` tools, each a thin adapter over the write service
(``backend.services.local_mcp_servers``) — this module reimplements NO write
logic itself, only translates between the tool-call shape and the service's
``(actor, local_server_id?, ...) -> output`` signature. Mirrors
``backend/admin_agent/tools/mcp_servers_write.py`` exactly. Every call to any
of these three tools is routed through ``wrapper.run_admin_tool``'s confirm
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
``create_local_mcp_server`` reuses ``LocalMcpServerCreate`` directly
(identical shape to the REST body) — no adapter needed.

``update_local_mcp_server`` needs the target id alongside the partial patch
BUT is a single flat tool-call schema (an LLM-facing tool call gets ONE
arguments object, not a nested one) — ``UpdateLocalMcpServerInput`` is
``LocalMcpServerPatch`` plus a required ``local_server_id``. The handler
splits the two back apart using ``args.model_fields_set`` (Pydantic tracks
exactly which fields were supplied at validation time, independent of
default values) so the ``LocalMcpServerPatch`` handed to the service
preserves the same "only these fields change" partial-update semantics as an
``exclude_unset=True`` REST PATCH.

``delete_local_mcp_server`` needs only the target ``local_server_id``.

``create_local_mcp_server`` navigates to ``/admin/tools/mcp-servers`` on success —
local servers were unified into the MCP Servers page, so this reuses
the existing ``AdminPage.MCP_SERVERS`` route (same as
``create_mcp_server``'s ``on_success_ui``).

Scope: local MCP servers only. Native MCP servers and API wrappers are
separate slices, not exposed through this tool surface.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.local_mcp_servers import (
    LocalMcpServerCreate,
    LocalMcpServerPatch,
    LocalMcpServerResponse,
)
from backend.services.actor import Actor
from backend.services.local_mcp_servers import (
    create_local_mcp_server as _create_local_mcp_server,
)
from backend.services.local_mcp_servers import (
    delete_local_mcp_server as _delete_local_mcp_server,
)
from backend.services.local_mcp_servers import (
    update_local_mcp_server as _update_local_mcp_server,
)


class UpdateLocalMcpServerInput(LocalMcpServerPatch):
    """``LocalMcpServerPatch`` plus the target local-server id — see the module docstring."""

    local_server_id: UUID


class DeleteLocalMcpServerInput(BaseModel):
    local_server_id: UUID


@admin_tool(
    name="create_local_mcp_server",
    mutating=True,
    input_model=LocalMcpServerCreate,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.MCP_SERVERS],
        focus=Ref("result.id"),
    ),
    description=(
        "(Tools page, MCP servers tab.) "
        "Register a new local (stdio) MCP server (display_name — its only name, "
        "unique across every tool source; launch command/args/"
        "env, admin-declared tool manifest). Local servers are spawned by "
        "the Electron relay on an employee's machine — they have no base "
        "URL. MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, the server is NOT created. "
        "Use when the admin asks to add/register a new local/stdio MCP "
        "server. Not for HTTP-reachable native MCP servers or API wrappers "
        "— those are managed elsewhere."
    ),
)
async def create_local_mcp_server(
    args: LocalMcpServerCreate, *, actor: Actor
) -> LocalMcpServerResponse:
    return await _create_local_mcp_server(actor, args)


@admin_tool(
    name="update_local_mcp_server",
    mutating=True,
    input_model=UpdateLocalMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Update an existing local MCP server by its local-server id. Only "
        "the fields you provide are changed; omitted fields are left as-is. "
        "Updating declared_manifest also refreshes the linked MCP server's "
        "cached capability manifest and backfills the mutating/read-only "
        "classification of any of its skills that don't have one yet. "
        "MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is changed."
    ),
)
async def update_local_mcp_server(
    args: UpdateLocalMcpServerInput, *, actor: Actor
) -> LocalMcpServerResponse:
    patch = LocalMcpServerPatch(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name != "local_server_id"
        }
    )
    return await _update_local_mcp_server(actor, args.local_server_id, patch)


@admin_tool(
    name="delete_local_mcp_server",
    mutating=True,
    input_model=DeleteLocalMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Delete a local MCP server by its local-server id. Fails if any "
        "skill still uses this server — reassign or delete those skills "
        "first. MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_local_mcp_server(
    args: DeleteLocalMcpServerInput, *, actor: Actor
) -> dict[str, object]:
    await _delete_local_mcp_server(actor, args.local_server_id)
    return {"deleted": True, "local_server_id": str(args.local_server_id)}
