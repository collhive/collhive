"""Built-in tools: the server row, their settings and the admin view.

The library itself (names, schemas, handlers) is code
(``backend/builtin_tools``); this module owns the database half:

- ``ensure_builtin_server`` — the ONE ``mcp_servers`` row of kind ``builtin``,
  seeded at boot. Idempotent; it never touches an existing row's ``enabled``
  flag (an admin's disable survives a restart). Found by its kind (a partial
  unique index allows at most one), never by name.
- ``get_settings`` — a tool's validated settings on the CALLER's session (the
  dispatch loop's), defaults when no row is stored or the stored value no
  longer validates (logged).
- ``list_builtin_tools`` / ``update_builtin_tool_settings`` — the Built-in tab
  and the Admin Assistant's tools. Enabling and disabling the server and
  attaching it to personas use the generic MCP-server and persona routes; the
  server and its tools cannot be created, edited or deleted
  (``backend.services.mcp_servers`` refuses).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.builtin_tools.registry import ALWAYS_ON_TOOLS, REGISTRY
from backend.constants import BUILTIN_SERVER_DISPLAY_NAME
from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    BuiltinTool,
    McpServerKind,
)
from backend.db.models.configuration import BuiltinToolSetting, McpServer
from backend.db.models.personas import Persona, PersonaServer
from backend.schemas.builtin_tools import (
    AlwaysOnToolResponse,
    BuiltinToolResponse,
    BuiltinToolsResponse,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.tool_source_names import tool_source_label
from backend.telemetry.writer import write_admin_action

logger = logging.getLogger(__name__)


def _like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def ensure_builtin_server(db: AsyncSession) -> McpServer:
    """The built-in server's row, created when missing. Commits only when it
    creates."""
    existing = (
        await db.execute(select(McpServer).where(McpServer.kind == McpServerKind.BUILTIN))
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    # Display names are unique across every tool source, so an
    # admin-made source already called "Built-in tools" must not stop the seed.
    taken = {
        n.lower()
        for n in (
            await db.execute(
                select(McpServer.display_name).where(
                    McpServer.display_name.ilike(f"{_like_escape(BUILTIN_SERVER_DISPLAY_NAME)}%")
                )
            )
        )
        .scalars()
        .all()
    }
    display_name = BUILTIN_SERVER_DISPLAY_NAME
    n = 2
    while display_name.lower() in taken:
        display_name = f"{BUILTIN_SERVER_DISPLAY_NAME} ({n})"
        n += 1
    now = datetime.now(UTC)
    values = {
        "display_name": display_name,
        "base_url": None,
        "kind": McpServerKind.BUILTIN,
        "auth_type": None,
        "enabled": True,
        "capability_manifest": None,
        "manifest_refreshed_at": now,
    }
    # `ON CONFLICT DO NOTHING` on the one-builtin-row index: two processes
    # booting together both succeed, one creates.
    await db.execute(
        pg_insert(McpServer)
        .values(**values)
        .on_conflict_do_nothing(
            index_elements=[McpServer.kind],
            index_where=sa.text(f"kind = '{McpServerKind.BUILTIN}'"),
        )
    )
    await db.commit()
    created = (
        await db.execute(select(McpServer).where(McpServer.kind == McpServerKind.BUILTIN))
    ).scalar_one()
    logger.info(
        "Built-in tools server ready: %s", tool_source_label(created.id, created.display_name)
    )
    return created


async def _builtin_server_or_404(db: AsyncSession) -> McpServer:
    server = (
        await db.execute(select(McpServer).where(McpServer.kind == McpServerKind.BUILTIN))
    ).scalar_one_or_none()
    if server is None:
        raise NotFoundError("The built-in tools server does not exist yet")
    return server


async def get_settings(db: AsyncSession, tool: BuiltinTool) -> BaseModel:
    """*tool*'s settings, validated; its defaults when none are stored or the
    stored object no longer validates. The tool must have a settings model."""
    model = REGISTRY[tool].settings_model
    if model is None:
        raise ValueError(f"{tool.value} has no settings")
    row = await db.get(BuiltinToolSetting, tool.value)
    if row is None:
        return model()
    try:
        return model.model_validate(row.settings or {})
    except PydanticValidationError:
        logger.warning("Stored settings of built-in tool %s are invalid; using defaults", tool)
        return model()


async def _persona_counts(db: AsyncSession, server: McpServer) -> dict[str, int]:
    """``{tool: number of personas attaching it}`` — the whole server (NULL
    ``tool_names``) or naming the tool. Every persona counts: since migration
    0139 all personas are shared (none is private to an employee)."""
    rows = (
        await db.execute(
            select(PersonaServer.tool_names)
            .join(Persona, Persona.id == PersonaServer.persona_id)
            .where(PersonaServer.mcp_server_id == server.id)
        )
    ).all()
    counts: dict[str, int] = {}
    for tool in BuiltinTool:
        counts[tool.value] = sum(1 for (names,) in rows if names is None or tool.value in names)
    return counts


async def _response(db: AsyncSession, server: McpServer) -> BuiltinToolsResponse:
    counts = await _persona_counts(db, server)
    tools: list[BuiltinToolResponse] = []
    for tool in BuiltinTool:
        spec = REGISTRY[tool]
        settings: dict = {}
        schema = None
        if spec.settings_model is not None:
            settings = (await get_settings(db, tool)).model_dump()
            schema = spec.settings_model.model_json_schema()
        tools.append(
            BuiltinToolResponse(
                name=tool.value,
                description=spec.description,
                read_only=spec.read_only,
                persona_count=counts[tool.value],
                settings=settings,
                settings_schema=schema,
            )
        )
    return BuiltinToolsResponse(
        server_id=server.id,
        display_name=server.display_name,
        enabled=server.enabled,
        tools=tools,
        always_on_tools=[
            AlwaysOnToolResponse(
                name=spec.name,
                description=spec.description,
                availability=spec.availability,
                input_schema=spec.input_schema,
            )
            for spec in ALWAYS_ON_TOOLS
        ],
    )


async def list_builtin_tools() -> BuiltinToolsResponse:
    """The built-in server, its enabled state and every tool with its
    settings and the personas using it."""
    async with session() as db:
        server = await ensure_builtin_server(db)
        return await _response(db, server)


async def update_builtin_tool_settings(
    actor: Actor, tool: str, settings: dict
) -> BuiltinToolsResponse:
    """Replace *tool*'s settings with *settings* (the whole object).

    Raises ``NotFoundError`` for a name that is not a built-in tool or a tool
    with no settings, and ``ValidationError`` (422) when *settings* does not
    validate (unknown keys and out-of-range values included), with nothing
    written. Writes one ``builtin_tool_settings_updated`` audit row."""
    try:
        member = BuiltinTool(tool)
    except ValueError as exc:
        raise NotFoundError(f"{tool!r} is not a built-in tool") from exc
    model = REGISTRY[member].settings_model
    if model is None:
        raise NotFoundError(f"{tool} has no settings")
    try:
        validated = model.model_validate(settings)
    except PydanticValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first["loc"]) or "settings"
        raise ValidationError(f"{field}: {first['msg']}") from exc

    async with session() as db:
        server = await ensure_builtin_server(db)
        previous = (await get_settings(db, member)).model_dump()
        new = validated.model_dump()
        insert = pg_insert(BuiltinToolSetting).values(tool=member.value, settings=new)
        await db.execute(
            insert.on_conflict_do_update(
                index_elements=[BuiltinToolSetting.tool],
                set_={"settings": insert.excluded.settings, "updated_at": func.now()},
            )
        )
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.BUILTIN_TOOL_SETTINGS_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"tool": member.value, "previous": previous, "settings": new},
            tables_written=["builtin_tool_settings"],
        )
        return await _response(db, server)


async def offered_builtin_tools(user_id: UUID, persona_id: UUID) -> frozenset[str]:
    """The built-in tools the persona's run can actually call for *user_id*: the ones the
    persona attaches (``persona_servers`` of the built-in server) that the user's security
    profile does not deny (``suggest_save_as`` offers a skill or an automation
    only when the matching create tool is in this set - no dead end). Empty unless the
    user reaches the persona."""
    from backend.rbac.enforce import attached_tools_for_persona, denied_tools

    async with session() as db:
        server = (
            await db.execute(select(McpServer).where(McpServer.kind == McpServerKind.BUILTIN))
        ).scalar_one_or_none()
        if server is None:
            return frozenset()
        attached = await attached_tools_for_persona(user_id, persona_id, db)
        names = attached.get(server.id, set())
        denied = await denied_tools(user_id, [(server.id, n) for n in names], db)
        return frozenset(n for n in names if (server.id, n) not in denied)


async def offered_builtin_tools_in_selection(
    user_id: UUID, persona_id: UUID, conversation_id: UUID | None
) -> tuple[frozenset[str], int]:
    """``(tools, personas)``: the built-in tools EVERY persona that may answer the next turn
    offers to *user_id*, and how many personas that is. The answering persona
    is *persona_id*; with *conversation_id* the conversation's whole live selection counts
    too, because the chip's click is an ordinary message that the Supervisor routes again:
    whichever persona it picks must be able to act. One persona selected (or no
    conversation): exactly ``offered_builtin_tools(persona_id)``."""
    from backend.services._supervisor import live_selection

    ids = [persona_id]
    if conversation_id is not None:
        async with session() as db:
            ids += [p.id for p in await live_selection(db, conversation_id, user_id)]
    ids = list(dict.fromkeys(ids))
    offered: frozenset[str] | None = None
    for pid in ids:
        mine = await offered_builtin_tools(user_id, pid)
        offered = mine if offered is None else offered & mine
    return offered or frozenset(), len(ids)
