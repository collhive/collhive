"""Service layer for a persona's attached MCP servers (``persona_servers``).

HTTP-agnostic, like ``backend/services/personas.py``: called by the REST
handlers (``backend/api/admin/personas.py``) and the Admin Control tools
(``backend/admin_agent/tools/personas.py`` / ``personas_write.py``).

Semantics (2026-10-02): ``tool_names`` NULL = every tool the
server's manifest publishes, following the manifest; a list = exactly those
names, strict against manifest drift. An empty list is refused (422 —
detach instead), and a list may name only tools in the server's CURRENT
manifest (422 naming the unknown ones). A DISABLED server may be attached:
it is excluded at read time (``backend.rbac.enforce.attached_tools_for_user``),
like a disabled skill.

These rows are live grants: a persona's own run
registers every tool it attaches, for every connected user, narrowed only
by their security profile and their own per-user tool view
(``backend.rbac.enforce.attached_tools_for_persona`` /
``check_tool_access``).

Writes are audited in ``audit_admin_actions`` like skill attach/detach:
``persona_server_attached`` (new row), ``persona_server_updated`` (a
different ``tool_names`` replaces the stored one) and
``persona_server_detached``. Setting the same ``tool_names`` again is a
no-op with no audit row (attach idempotency, as for skills).

Exception (decision 2026-10-21): for the ``builtin`` kind
``tool_names`` is never NULL. Attaching "all" (``None``) stores the explicit
list of the built-in tools that exist at that moment (the ``BuiltinTool``
registry), so a built-in tool added later is never granted automatically —
the admin ticks it. Every write goes through ``set_persona_server``, which
is where the expansion happens.
"""

from __future__ import annotations

from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import AdminActionStatus, AdminActionType, BuiltinTool, McpServerKind
from backend.db.models.configuration import McpServer
from backend.db.models.personas import Persona, PersonaServer
from backend.mcp_client.tool_resolver import resolve_server_tools
from backend.schemas.personas import PersonaAttachableServer, PersonaServerItem
from backend.services import automation_approval_sync as approval_sync
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action


async def _persona_or_404(db: AsyncSession, persona_id: UUID) -> Persona:
    persona = await db.get(Persona, persona_id)
    if persona is None:
        raise NotFoundError("Persona not found")
    return persona


async def _manifest_names(db: AsyncSession, server: McpServer) -> list[str]:
    """The tool names in *server*'s CURRENT manifest, sorted (native: the
    cached ``capability_manifest``; wrapper: its operations; local: the
    declared manifest; environment: synthesised from its tools and the
    built-ins). Never raises."""
    return sorted(await resolve_server_tools(db, server))


async def _item(
    db: AsyncSession, server: McpServer, tool_names: list[str] | None
) -> PersonaServerItem:
    manifest = await _manifest_names(db, server)
    if tool_names is None:
        effective = manifest
    else:
        effective = sorted(set(tool_names) & set(manifest))
    return PersonaServerItem(
        mcp_server_id=server.id,
        display_name=server.display_name,
        kind=server.kind,
        enabled=server.enabled,
        credential_scope=server.credential_scope,
        tool_names=None if tool_names is None else sorted(tool_names),
        manifest_tool_names=manifest,
        effective_tool_names=effective,
    )


async def list_persona_servers(persona_id: UUID) -> list[PersonaServerItem]:
    """The servers attached to *persona_id*, by display name. Raises
    ``NotFoundError`` when the persona does not exist."""
    async with session() as db:
        await _persona_or_404(db, persona_id)
        rows = (
            await db.execute(
                select(PersonaServer.tool_names, McpServer)
                .join(McpServer, McpServer.id == PersonaServer.mcp_server_id)
                .where(PersonaServer.persona_id == persona_id)
                .order_by(func.lower(McpServer.display_name), McpServer.id)
            )
        ).all()
        return [await _item(db, server, names) for names, server in rows]


async def list_attachable_servers(persona_id: UUID) -> list[PersonaAttachableServer]:
    """The ENABLED servers not yet attached to *persona_id*, by display
    name, each with its manifest's tool names. Raises ``NotFoundError`` when
    the persona does not exist."""
    async with session() as db:
        await _persona_or_404(db, persona_id)
        attached = select(PersonaServer.mcp_server_id).where(PersonaServer.persona_id == persona_id)
        servers = (
            (
                await db.execute(
                    select(McpServer)
                    .where(McpServer.enabled.is_(True), McpServer.id.not_in(attached))
                    .order_by(func.lower(McpServer.display_name), McpServer.id)
                )
            )
            .scalars()
            .all()
        )
        out: list[PersonaAttachableServer] = []
        for server in servers:
            names = await _manifest_names(db, server)
            out.append(
                PersonaAttachableServer(
                    mcp_server_id=server.id,
                    display_name=server.display_name,
                    kind=server.kind,
                    credential_scope=server.credential_scope,
                    tool_count=len(names),
                    tool_names=names,
                )
            )
        return out


async def set_persona_server(
    actor: Actor, persona_id: UUID, server_id: UUID, tool_names: list[str] | None
) -> PersonaServerItem:
    """Attach *server_id* to *persona_id*, or replace its attachment.

    *tool_names* ``None`` attaches every tool, following the manifest; a
    list attaches exactly those names (deduplicated); for a ``builtin``
    server ``None`` is expanded to the current built-in tools (see the
    module docstring). Raises
    ``NotFoundError`` when the persona or the server does not exist, and
    ``ValidationError`` (422) on an empty list or a name not in the
    server's current manifest (naming every such name). Setting what is
    already stored changes nothing and writes no audit row — checked FIRST,
    before the manifest, so re-setting a stored list a manifest refresh has
    drifted from is still a no-op; only a changed value is validated. The
    write is an upsert, so a concurrent attach of the same pair never fails
    on the primary key.
    """
    names: list[str] | None = None
    if tool_names is not None:
        names = sorted(set(tool_names))
        if not names:
            raise ValidationError(
                "tool_names must name at least one tool — detach the server instead"
            )

    async with session() as db:
        persona = await _persona_or_404(db, persona_id)
        server = await db.get(McpServer, server_id)
        if server is None:
            raise NotFoundError("MCP server not found")
        if server.kind == McpServerKind.BUILTIN and names is None:
            names = sorted(t.value for t in BuiltinTool)

        # The stored value FIRST (locked for the rest of the transaction):
        # re-setting what is stored is a no-op — no manifest check, so a
        # stored list a manifest refresh has drifted from still re-sets.
        stored = (
            await db.execute(
                select(PersonaServer.tool_names)
                .where(
                    PersonaServer.persona_id == persona_id,
                    PersonaServer.mcp_server_id == server_id,
                )
                .with_for_update()
            )
        ).first()
        previous = None if stored is None or stored[0] is None else sorted(stored[0])
        if stored is not None and previous == names:
            return await _item(db, server, names)

        if names is not None:
            manifest = set(await _manifest_names(db, server))
            unknown = [n for n in names if n not in manifest]
            if unknown:
                raise ValidationError(
                    f"Not in the manifest of {server.display_name!r}: {', '.join(unknown)}"
                )

        # An upsert, so two concurrent first attaches of one pair never hit
        # the primary key: the later one updates instead — and only when it
        # changes something (no row returned = a concurrent writer already
        # stored this value: a no-op, no audit row).
        insert = pg_insert(PersonaServer).values(
            persona_id=persona_id, mcp_server_id=server_id, tool_names=names
        )
        upsert = insert.on_conflict_do_update(
            index_elements=[PersonaServer.persona_id, PersonaServer.mcp_server_id],
            set_={"tool_names": insert.excluded.tool_names},
            where=PersonaServer.tool_names.is_distinct_from(insert.excluded.tool_names),
        ).returning(sa.literal_column("(xmax = 0)").label("inserted"))
        written = (await db.execute(upsert)).first()
        # A tool that left an own automation step's reach loses its approval.
        cleared = await approval_sync.clear_unreachable(db, persona_id)
        await db.commit()
        approval_sync.audit(cleared, reason=approval_sync.REASON_TOOL_REMOVED)
        if written is None:
            return await _item(db, server, names)

        if written.inserted:
            action = AdminActionType.PERSONA_SERVER_ATTACHED
            payload_extra: dict[str, object] = {}
        else:
            action = AdminActionType.PERSONA_SERVER_UPDATED
            # Unknown when a concurrent first attach inserted the row after
            # this transaction's read — omitted rather than guessed.
            payload_extra = {"previous_tool_names": previous} if stored is not None else {}

        write_admin_action(
            admin_user_id=actor.id,
            action_type=action,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "persona_id": str(persona.id),
                "mcp_server_id": str(server_id),
                "tool_names": names,
                **payload_extra,
            },
            tables_written=["persona_servers"],
        )
        return await _item(db, server, names)


async def detach_persona_server(actor: Actor, persona_id: UUID, server_id: UUID) -> None:
    """Detach *server_id* from *persona_id*. Raises ``NotFoundError`` when
    the persona does not exist or the server is not attached to it."""
    async with session() as db:
        await _persona_or_404(db, persona_id)
        row = await db.get(PersonaServer, (persona_id, server_id))
        if row is None:
            raise NotFoundError("This MCP server is not attached to this persona")
        await db.delete(row)
        await db.flush()
        cleared = await approval_sync.clear_unreachable(db, persona_id)
        await db.commit()
        approval_sync.audit(cleared, reason=approval_sync.REASON_TOOL_REMOVED)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.PERSONA_SERVER_DETACHED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={"persona_id": str(persona_id), "mcp_server_id": str(server_id)},
            tables_written=["persona_servers"],
        )
