"""Display-name uniqueness for tool sources (decision 2026-10-20).

A tool source is an ``mcp_servers`` row of ANY kind (MCP server, local server,
API wrapper, execution environment, the built-in tools). It has no stored
slug: it is identified by its id and labelled by its display name, and that
display name is unique case-insensitively across every kind (migration 0142's
``ux_mcp_servers_display_name_lower``), like personas and security profiles.

``check_display_name_free`` is the primary gate (a clear 409 before any write);
the unique index is the backstop for two requests racing past that SELECT, and
``raise_on_display_name_conflict`` translates that violation into the same 409.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.configuration import McpServer
from backend.services.errors import ConflictError

DISPLAY_NAME_UNIQUE_INDEX = "ux_mcp_servers_display_name_lower"
DISPLAY_NAME_TAKEN_MESSAGE = "A tool source with that name already exists."


async def check_display_name_free(
    db: AsyncSession, display_name: str, *, exclude_id: UUID | None = None
) -> None:
    """Raise ``ConflictError`` (409) when another tool source already has
    *display_name* (case-insensitive). *exclude_id* is the row being renamed."""
    stmt = select(McpServer.id).where(func.lower(McpServer.display_name) == display_name.lower())
    if exclude_id is not None:
        stmt = stmt.where(McpServer.id != exclude_id)
    if (await db.execute(stmt)).first() is not None:
        raise ConflictError(DISPLAY_NAME_TAKEN_MESSAGE)


def raise_on_display_name_conflict(exc: IntegrityError) -> None:
    """Translate a race-lost display-name index violation into the same 409;
    re-raises any OTHER ``IntegrityError`` unchanged."""
    # Imported here: ``_automations_shared`` imports services that import this
    # module (for ``tool_source_label``), so a top-level import would cycle.
    from backend.services._automations_shared import integrity_error_constraint_name

    if integrity_error_constraint_name(exc) == DISPLAY_NAME_UNIQUE_INDEX:
        raise ConflictError(DISPLAY_NAME_TAKEN_MESSAGE) from exc
    raise exc


def tool_source_label(server_id: UUID, display_name: str) -> str:
    """The id plus the current display name — what a log line or diagnostic
    names a tool source by (no slug exists to print instead)."""
    return f"{display_name!r} [{server_id}]"
