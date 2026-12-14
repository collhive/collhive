"""Read-only Admin Control tools over the local MCP Servers domain.

Mirrors ``backend/admin_agent/tools/mcp_servers.py`` — this domain's read
tools. Both call the shared service layer
(``backend/services/local_mcp_servers.py``) — never reimplement admin logic —
and are ``mutating=False``, so the confirm-gate in ``wrapper.run_admin_tool``
is a no-op for them in practice.

Scope: local MCP servers only (dual-table: a base ``mcp_servers`` row,
``kind='local'``, plus a ``local_mcp_servers`` sidecar). Native MCP servers
and API wrappers are separate slices, not exposed through this tool surface.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.local_mcp_servers import LocalMcpServerResponse
from backend.services.actor import Actor
from backend.services.local_mcp_servers import (
    get_local_mcp_server as _get_local_mcp_server_service,
)
from backend.services.local_mcp_servers import (
    list_local_mcp_servers as _list_local_mcp_servers_service,
)


class ListLocalMcpServersInput(BaseModel):
    """No parameters — lists every registered local MCP server."""


class GetLocalMcpServerInput(BaseModel):
    local_server_id: UUID


@admin_tool(
    name="list_local_mcp_servers",
    mutating=False,
    input_model=ListLocalMcpServersInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "List every registered local (stdio) MCP server (id, linked MCP "
        "server id/name, display name, launch command/args/env, declared "
        "tool manifest, enabled). Local servers are spawned by the Electron "
        "relay on an employee's machine, not reachable over HTTP. Read-only."
    ),
)
async def list_local_mcp_servers(
    args: ListLocalMcpServersInput, *, actor: Actor
) -> list[LocalMcpServerResponse]:
    return await _list_local_mcp_servers_service()


@admin_tool(
    name="get_local_mcp_server",
    mutating=False,
    input_model=GetLocalMcpServerInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Get full details of one local MCP server by its local-server id. Read-only."
    ),
)
async def get_local_mcp_server(
    args: GetLocalMcpServerInput, *, actor: Actor
) -> LocalMcpServerResponse:
    return await _get_local_mcp_server_service(args.local_server_id)
