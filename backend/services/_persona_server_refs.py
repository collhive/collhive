"""Which shared personas attach a server's tools
— db-taking helpers for the MCP Servers page: each tool's
``attached_by`` and each server's ``persona_count``.

Private, on the caller's session (the shape of ``_manifest_removals``).
Personal skills are never listed on these admin surfaces.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, select

from backend.db.models.personas import Persona, PersonaServer
from backend.schemas.mcp_servers import ToolPersonaRef

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def shared_personas_attaching(
    db: AsyncSession, server_id: UUID, tools: Collection[str]
) -> dict[str, list[ToolPersonaRef]]:
    """``{tool: [shared persona, ...]}`` for each of *tools* (the server's
    current tool listing) that a shared persona attaches on *server_id* —
    by following the manifest (``tool_names`` NULL: every listed tool) or by
    naming it. A tool no persona attaches is absent; personas are sorted by
    name. One statement."""
    if not tools:
        return {}
    rows = (
        await db.execute(
            select(Persona.id, Persona.name, PersonaServer.tool_names)
            .join(PersonaServer, PersonaServer.persona_id == Persona.id)
            .where(PersonaServer.mcp_server_id == server_id)
            .order_by(func.lower(Persona.name), Persona.id)
        )
    ).all()
    wanted = set(tools)
    by_tool: dict[str, list[ToolPersonaRef]] = {}
    for persona_id, name, names in rows:
        reached = wanted if names is None else wanted.intersection(names)
        ref = ToolPersonaRef(persona_id=persona_id, name=name)
        for tool in reached:
            by_tool.setdefault(tool, []).append(ref)
    return by_tool


async def shared_persona_counts(db: AsyncSession, server_ids: Collection[UUID]) -> dict[UUID, int]:
    """``{server_id: number of shared personas attaching it}``; a server no
    shared persona attaches is absent. One grouped statement."""
    if not server_ids:
        return {}
    rows = await db.execute(
        select(PersonaServer.mcp_server_id, func.count())
        .join(Persona, Persona.id == PersonaServer.persona_id)
        .where(PersonaServer.mcp_server_id.in_(set(server_ids)))
        .group_by(PersonaServer.mcp_server_id)
    )
    return dict(rows.all())
