"""Employee-facing endpoints for local MCP server relay support.

These endpoints are NOT admin-only: any authenticated employee can call them.
They support the Electron relay's tool-discovery lifecycle:

  1. GET  /api/local-mcp-servers/relay-targets
       Returns launch config for all enabled local servers so the relay can
       spawn them.  v1: returns ALL enabled local servers (admin-vetted list;
       discovered_manifest is non-authoritative so over-returning is safe).

  2. POST /api/local-mcp-servers/{id}/report-tools
       The relay pushes the live MCP tools/list response after spawning a
       server.  Stored as discovered_manifest — a proposal only; does NOT
       affect tool resolution until an admin promotes it.

Queries live in ``backend.services.local_mcp_servers``; this
router only authenticates, translates ``NotFoundError`` → 404, and logs.
"""

import logging
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from backend.auth.dual import get_current_user_dual
from backend.schemas.local_mcp_servers import DiscoveredManifestResponse, RelayTargetResponse
from backend.services.actor import Actor
from backend.services.errors import NotFoundError
from backend.services.local_mcp_servers import (
    list_relay_targets as list_relay_targets_service,
)
from backend.services.local_mcp_servers import report_discovered_tools

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/local-mcp-servers", tags=["local-mcp-servers"])


class ReportToolsRequest(BaseModel):
    """Body for the report-tools endpoint.

    Expected to match the MCP tools/list response shape:
    ``{"tools": [...]}`` where each tool is the raw MCP ToolInfo object.
    """

    tools: list[dict[str, Any]]


@router.get("/relay-targets", response_model=list[RelayTargetResponse])
async def list_relay_targets(
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> list[RelayTargetResponse]:
    """Return launch configs for all enabled local MCP servers.

    v1: returns all enabled local servers regardless of which user is
    requesting.  The admin-vetted set is safe to over-return here —
    discovered_manifest is a non-authoritative proposal and the relay
    only uses this to know what to spawn.
    """
    return await list_relay_targets_service()


@router.post(
    "/{local_server_id}/report-tools",
    response_model=DiscoveredManifestResponse,
)
async def report_tools(
    local_server_id: UUID,
    body: ReportToolsRequest,
    user: Annotated[Actor, Depends(get_current_user_dual)],
) -> DiscoveredManifestResponse:
    """Store the relay-reported MCP tools/list as a discovery proposal.

    Does NOT touch ``declared_manifest`` — the authoritative manifest that
    tool_resolver.py reads.  An admin must call the promote endpoint to
    copy the discovered manifest into declared_manifest.
    """
    try:
        result = await report_discovered_tools(local_server_id, body.tools, user.id)
    except NotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    logger.info(
        "Relay reported %d tools for local server %s (user %s)",
        len(body.tools),
        local_server_id,
        user.id,
    )
    return result
