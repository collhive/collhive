"""Read-only Admin Control tools over the native MCP Servers domain.

Mirrors ``backend/admin_agent/tools/skills.py`` / ``llm_models.py`` — this
domain's read tools, one per read endpoint. All four call the shared service layer
(``backend/services/mcp_servers.py``) — never reimplement admin logic — and
are ``mutating=False``, so the confirm-gate in ``wrapper.run_admin_tool`` is
a no-op for them in practice.

Scope: native MCP servers only (the base ``mcp_servers`` table, kind
``native_mcp``). Local MCP servers and API wrappers are separate slices, not
exposed through this tool surface.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.mcp_servers import McpServerManifest, McpServerResponse, ToolOut
from backend.services.actor import Actor
from backend.services.mcp_servers import get_mcp_server as _get_mcp_server_service
from backend.services.mcp_servers import (
    get_mcp_server_manifest as _get_mcp_server_manifest_service,
)
from backend.services.mcp_servers import list_mcp_server_tools as _list_mcp_server_tools_service
from backend.services.mcp_servers import list_mcp_servers as _list_mcp_servers_service


class ListMcpServersInput(BaseModel):
    """No parameters — lists every registered MCP server."""


class GetMcpServerInput(BaseModel):
    server_id: UUID


class ListMcpServerToolsInput(BaseModel):
    server_id: UUID


class GetMcpServerManifestInput(BaseModel):
    server_id: UUID


@admin_tool(
    name="list_mcp_servers",
    mutating=False,
    input_model=ListMcpServersInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "List every registered MCP server, all kinds (native, wrapper, local, "
        "environment, built-in): id, display name, kind, base URL, auth type, "
        "enabled, manifest refresh timestamp. The admin's MCP servers tab shows "
        "native, wrapper and local servers; environments are managed on the "
        "Environments tab and the built-in server on the Built-in tab. Read-only."
    ),
)
async def list_mcp_servers(args: ListMcpServersInput, *, actor: Actor) -> list[McpServerResponse]:
    return await _list_mcp_servers_service()


@admin_tool(
    name="get_mcp_server",
    mutating=False,
    input_model=GetMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) Get full details of one native MCP server by id. Read-only."
    ),
)
async def get_mcp_server(args: GetMcpServerInput, *, actor: Actor) -> McpServerResponse:
    return await _get_mcp_server_service(args.server_id)


@admin_tool(
    name="list_mcp_server_tools",
    mutating=False,
    input_model=ListMcpServerToolsInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "List the tools available on one MCP server (name, description, "
        "input schema, the tool's own inferred mutating classification "
        "— read-only/mutating/unclassified, with no skill context — and "
        "used_by, the shared skills declaring it), as read from its cached "
        "capability manifest. Use this to see what a server can do before "
        "binding a skill to one of its tools, or which skills use a tool. "
        "Also works for an environment's or the built-in server's id (their tools "
        "are synthesised; the admin sees them on the Environments tab's View tools "
        "and the Built-in tab's Input schema). Read-only."
    ),
)
async def list_mcp_server_tools(args: ListMcpServerToolsInput, *, actor: Actor) -> list[ToolOut]:
    return await _list_mcp_server_tools_service(args.server_id)


@admin_tool(
    name="get_mcp_server_manifest",
    mutating=False,
    input_model=GetMcpServerManifestInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Get one MCP server's manifest exactly as stored (the raw tools/list "
        "JSON — a native server's cached manifest, a wrapper's manifest "
        "synthesised from its operations, or a local server's declared "
        "manifest) and when it was last refreshed. manifest is null when "
        "a native server has never been fetched. Read-only."
    ),
)
async def get_mcp_server_manifest(
    args: GetMcpServerManifestInput, *, actor: Actor
) -> McpServerManifest:
    return await _get_mcp_server_manifest_service(args.server_id)
