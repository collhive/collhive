"""Pydantic schemas for the admin local MCP Servers API (local MCP
servers domain).

Moved out of ``backend/api/admin/local_mcp_servers.py`` (behavior-preserving
refactor) so the shared service layer (``backend.services.local_mcp_servers``)
and the REST adapter — and the Admin Control MCP tools
(``backend/admin_agent/tools/local_mcp_servers.py`` /
``local_mcp_servers_write.py``) — can all import them without a circular
import. Mirrors ``backend/schemas/mcp_servers.py``'s shape/structure. Class
names are preserved verbatim from the pre-refactor inline versions
(``LocalMcpServerCreate``, ``LocalMcpServerPatch``, ``LocalMcpServerResponse``)
so the OpenAPI component names — and therefore the generated TypeScript
types — are byte-identical; this is a pure move, not a schema-shape change.

Scope note: this covers only local MCP servers (dual-table: a base
``mcp_servers`` row, ``kind='local'``, ``base_url=NULL``, plus a
``local_mcp_servers`` sidecar). Native MCP servers
(``backend/api/admin/mcp_servers.py``) and API wrappers
(``backend/api/admin/api_wrappers.py``) are separate slices with their own
schemas — untouched here.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from backend.schemas._tool_source_create import RefusesNameField


class LocalMcpServerCreate(RefusesNameField):
    # display_name is the only name; a stray ``name`` is a 422.
    display_name: str
    command: str
    args: list[str] = []
    env: dict[str, str] | None = None
    declared_manifest: dict[str, Any]
    enabled: bool = True


class LocalMcpServerPatch(BaseModel):
    display_name: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    declared_manifest: dict[str, Any] | None = None
    enabled: bool | None = None


# RelayTargetResponse + DiscoveredManifestResponse moved verbatim out of
# backend/api/local_mcp_servers.py so the service layer can build
# them. Class names AND docstrings are preserved byte-for-byte — the OpenAPI
# component names and descriptions (and therefore the generated TypeScript)
# must not change.


class RelayTargetResponse(BaseModel):
    """Launch config for a single local MCP server.

    Returned by relay-targets; contains everything the Electron relay needs
    to spawn the stdio process — no secrets, all admin-declared.
    """

    id: UUID
    display_name: str
    command: str
    args: list[str]
    env: dict[str, str] | None


class DiscoveredManifestResponse(BaseModel):
    """Response for the report-tools endpoint."""

    id: UUID
    discovered_manifest: dict[str, Any]
    discovered_at: datetime
    discovered_by_user_id: UUID


class LocalMcpServerResponse(BaseModel):
    id: UUID
    mcp_server_id: UUID
    display_name: str
    command: str
    args: list[str]
    env: dict[str, str] | None
    declared_manifest: dict[str, Any]
    # Relay-reported discovery proposal fields (null until first report-tools call).
    discovered_manifest: dict[str, Any] | None = None
    discovered_at: datetime | None = None
    discovered_by_user_id: UUID | None = None
    enabled: bool
    created_at: datetime
    updated_at: datetime
