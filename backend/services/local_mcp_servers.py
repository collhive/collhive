"""Service layer for the admin local MCP Servers domain.

Moved verbatim (behavior-preserving) out of
``backend/api/admin/local_mcp_servers.py`` — mirrors
``backend/services/mcp_servers.py``'s convention: service functions are
HTTP-agnostic (never import or raise ``fastapi.HTTPException``, only
``backend.services.errors.ServiceError`` subclasses) so they can be called
directly by either a REST handler (``backend/api/admin/local_mcp_servers.py``)
or an Admin Control MCP tool
(``backend/admin_agent/tools/local_mcp_servers.py`` /
``local_mcp_servers_write.py``). Each caller translates a raised
``ServiceError`` into its own transport's error shape.

A local server is **dual-table**: a base ``mcp_servers`` row (``kind='local'``,
``base_url=NULL``) plus a ``local_mcp_servers`` sidecar (``id ==
mcp_servers.id``) holding the launch config (``command``/``args``/``env``) and
the admin-declared tool manifest. ``create_local_mcp_server`` writes BOTH rows
in one transaction (flush the base row to get its id, then add the sidecar,
then commit once) — preserving the pre-refactor atomicity. All validation +
guards + the ``write_admin_action`` audit writes live here now — preserving
the exact ``AdminActionType``s (``LOCAL_SERVER_CREATED`` /
``LOCAL_SERVER_UPDATED`` / ``LOCAL_SERVER_DELETED`` /
``LOCAL_SERVER_TOOLS_PROMOTED``) and payload shapes the pre-refactor REST
handlers used, so the REST path and the Admin Control tools produce IDENTICAL
``mcp_servers``/``local_mcp_servers`` rows AND IDENTICAL
``audit_admin_actions`` rows regardless of entry path.

``delete_local_mcp_server`` preserves the skill-reference guard (deleting the
parent ``mcp_servers`` row cascades to ``local_mcp_servers``, but a
referencing ``skills`` row blocks it first) — surfaced as a ``ConflictError``.

``update_local_mcp_server`` preserves the ``declared_manifest`` -> parent
``capability_manifest`` sync (so ``tool_resolver.py`` keeps working without a
separate refresh) and the mutating-skill backfill
(``reclassify_null_skills_for_server``) when the manifest changes.

``promote_discovered_manifest`` preserves the relay-discovered-manifest
promotion flow (``discovered_manifest`` -> ``declared_manifest``), including
its own backfill. It has no Admin Control tool exposure (not in
scope per the task spec) but stays here since Part 1 is a behavior-preserving
move of the ENTIRE pre-refactor router.

Native MCP servers (``backend/api/admin/mcp_servers.py``) and API wrappers
(``backend/api/admin/api_wrappers.py``) are separate slices — out of scope
here.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import AdminActionStatus, AdminActionType, McpServerKind
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.mcp_client.manifest import manifest_tools
from backend.mcp_client.mutating import reclassify_null_skills_for_server
from backend.schemas.local_mcp_servers import (
    DiscoveredManifestResponse,
    LocalMcpServerCreate,
    LocalMcpServerPatch,
    LocalMcpServerResponse,
    RelayTargetResponse,
)
from backend.services._personal_skills_cascade import (
    cascade_or_raise_on_personal_skills_for_server,
)
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.tool_source_names import (
    check_display_name_free,
    raise_on_display_name_conflict,
)
from backend.telemetry.writer import write_admin_action


def _build_response(local: LocalMcpServer, server: McpServer) -> LocalMcpServerResponse:
    return LocalMcpServerResponse(
        id=local.id,
        mcp_server_id=server.id,
        display_name=server.display_name,
        command=local.command,
        args=local.args or [],
        env=local.env or None,
        declared_manifest=local.declared_manifest,
        discovered_manifest=local.discovered_manifest,
        discovered_at=local.discovered_at,
        discovered_by_user_id=local.discovered_by_user_id,
        enabled=server.enabled,
        created_at=local.created_at,
        updated_at=local.updated_at,
    )


async def _get_local_or_404(db: AsyncSession, local_server_id: UUID) -> LocalMcpServer:
    local = await db.get(LocalMcpServer, local_server_id)
    if local is None:
        raise NotFoundError("Local MCP server not found")
    return local


async def _get_linked_server_or_404(db: AsyncSession, local: LocalMcpServer) -> McpServer:
    server = await db.get(McpServer, local.id)
    if server is None:
        raise NotFoundError("Linked MCP server record not found")
    return server


async def list_local_mcp_servers() -> list[LocalMcpServerResponse]:
    """List every registered local MCP server, ordered by display name."""
    async with session() as db:
        result = await db.execute(
            select(LocalMcpServer)
            .join(McpServer, LocalMcpServer.id == McpServer.id)
            .order_by(func.lower(McpServer.display_name))
        )
        locals_ = result.scalars().all()
        out = []
        for local in locals_:
            server = await db.get(McpServer, local.id)
            if server is not None:
                out.append(_build_response(local, server))
        return out


async def get_local_mcp_server(local_server_id: UUID) -> LocalMcpServerResponse:
    """Return a single local MCP server by id. Raises ``NotFoundError`` if missing."""
    async with session() as db:
        local = await _get_local_or_404(db, local_server_id)
        server = await _get_linked_server_or_404(db, local)
        return _build_response(local, server)


async def create_local_mcp_server(
    actor: Actor, body: LocalMcpServerCreate
) -> LocalMcpServerResponse:
    """Create a local MCP server, writing BOTH rows (``mcp_servers`` +
    ``local_mcp_servers``) in one transaction, and write its audit row.

    Raises ``ValidationError`` if ``command`` or ``display_name`` is blank.
    Raises ``ConflictError`` if the display name is taken by any tool source
    (the display name is the only name).
    """
    async with session() as db:
        command = body.command.strip()
        if not command:
            raise ValidationError("command must not be blank")
        display_name = body.display_name.strip()
        if not display_name:
            raise ValidationError("display_name must not be blank")
        await check_display_name_free(db, display_name)

        # Write mcp_servers row (kind='local', base_url=NULL).
        server = McpServer(
            display_name=display_name,
            base_url=None,
            kind=McpServerKind.LOCAL,
            auth_type=None,
            enabled=body.enabled,
            capability_manifest=body.declared_manifest,
        )
        try:
            async with db.begin_nested():
                db.add(server)
                await db.flush()  # get server.id before writing sidecar
        except IntegrityError as e:
            raise_on_display_name_conflict(e)

        # Write local_mcp_servers sidecar.
        local = LocalMcpServer(
            id=server.id,
            command=command,
            args=body.args,
            env=body.env,
            declared_manifest=body.declared_manifest,
        )
        db.add(local)
        await db.commit()
        await db.refresh(server)
        await db.refresh(local)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.LOCAL_SERVER_CREATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "local_server_id": str(local.id),
                "mcp_server_id": str(server.id),
                "display_name": display_name,
                "command": command,
            },
            tables_written=["mcp_servers", "local_mcp_servers"],
        )

        return _build_response(local, server)


async def update_local_mcp_server(
    actor: Actor, local_server_id: UUID, body: LocalMcpServerPatch
) -> LocalMcpServerResponse:
    """Partially update a local MCP server, write its audit row, and return it.

    Preserves the pre-refactor ``declared_manifest`` -> parent
    ``capability_manifest`` sync and the mutating-skill backfill when the
    manifest changes (never overwrites an explicit True/False). Raises
    ``NotFoundError`` if the server doesn't exist. Raises ``ValidationError``
    if ``command`` is provided but blank.
    """
    async with session() as db:
        local = await _get_local_or_404(db, local_server_id)
        server = await _get_linked_server_or_404(db, local)

        now = datetime.now(UTC)

        # Apply mcp_servers fields.
        if body.display_name is not None:
            new_display_name = body.display_name.strip()
            if not new_display_name:
                raise ValidationError("display_name must not be blank")
            if new_display_name.lower() != server.display_name.lower():
                await check_display_name_free(db, new_display_name, exclude_id=server.id)
            server.display_name = new_display_name
        if body.enabled is not None:
            server.enabled = body.enabled
        server.updated_at = now

        # Apply local_mcp_servers fields.
        if body.command is not None:
            command = body.command.strip()
            if not command:
                raise ValidationError("command must not be blank")
            local.command = command
        if body.args is not None:
            local.args = body.args
        if body.env is not None:
            local.env = body.env
        manifest_changed = body.declared_manifest is not None
        if manifest_changed:
            local.declared_manifest = body.declared_manifest
            # Keep capability_manifest on the parent in sync so tool_resolver works.
            server.capability_manifest = body.declared_manifest
            server.manifest_refreshed_at = now
        local.updated_at = now

        try:
            await db.commit()
        except IntegrityError as e:
            await db.rollback()
            raise_on_display_name_conflict(e)

        # Backfill: a declared_manifest edit may add annotations that classify
        # skills still stuck at mutating IS NULL. Never overwrites an explicit
        # True/False (admin override or prior inference).
        if manifest_changed:
            reclassified_count = await reclassify_null_skills_for_server(db, local_server_id)
            if reclassified_count:
                await db.commit()

        await db.refresh(server)
        await db.refresh(local)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.LOCAL_SERVER_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "local_server_id": str(local_server_id),
                **body.model_dump(exclude_unset=True),
            },
            tables_written=["mcp_servers", "local_mcp_servers"],
        )

        return _build_response(local, server)


async def delete_local_mcp_server(actor: Actor, local_server_id: UUID) -> None:
    """Delete a local MCP server and write its audit row.

    Raises ``NotFoundError`` if the server doesn't exist. Raises
    ``ConflictError`` if any NON-personal skill still references this
    server. A PERSONAL skill never blocks this delete and is never named
    in the 409. Only its ``skill_tools`` rows
    on THIS server are removed; the skill survives with its tools on other
    servers, or tool-less if this server was its only source of tools
    (see ``backend.services._personal_skills_cascade``'s
    ``cascade_or_raise_on_personal_skills_for_server``). Deleting the
    parent ``mcp_servers`` row cascades to ``local_mcp_servers``.
    """
    async with session() as db:
        local = await _get_local_or_404(db, local_server_id)
        server = await _get_linked_server_or_404(db, local)

        skills_result = await db.execute(
            select(Skill)
            .join(SkillTool, SkillTool.skill_id == Skill.id)
            .where(SkillTool.mcp_server_id == local_server_id)
            .distinct()
        )
        blocking_skills = list(skills_result.scalars().all())
        await cascade_or_raise_on_personal_skills_for_server(
            db,
            local_server_id,
            blocking_skills,
            message_fn=lambda non_personal: (
                f"{len(non_personal)} skill(s) use this server "
                f"({', '.join(repr(s.name) for s in non_personal)}); reassign or delete them first"
            ),
        )

        # Deleting the parent mcp_servers row cascades to local_mcp_servers.
        await db.delete(server)
        await db.commit()

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.LOCAL_SERVER_DELETED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "deleted_local_server_id": str(local_server_id),
            },
            tables_written=["mcp_servers", "local_mcp_servers"],
        )


async def promote_discovered_manifest(
    actor: Actor, local_server_id: UUID
) -> LocalMcpServerResponse:
    """Promote the relay-discovered manifest to the authoritative declared_manifest.

    Copies ``discovered_manifest`` into ``declared_manifest`` (the field that
    ``tool_resolver.py`` reads) and syncs ``mcp_servers.capability_manifest``
    so the tool resolver works without a separate refresh.

    Raises ``NotFoundError`` if the server doesn't exist or has no
    ``discovered_manifest`` yet.
    """
    async with session() as db:
        local = await _get_local_or_404(db, local_server_id)
        server = await _get_linked_server_or_404(db, local)
        if local.discovered_manifest is None:
            raise NotFoundError(
                "No discovered manifest available to promote; call report-tools first"
            )

        now = datetime.now(UTC)

        # Promote: copy discovered → declared (the authoritative source).
        local.declared_manifest = local.discovered_manifest
        local.updated_at = now

        # Keep capability_manifest on the parent in sync so tool_resolver works.
        server.capability_manifest = local.discovered_manifest
        server.manifest_refreshed_at = now
        server.updated_at = now

        await db.commit()

        # Backfill: the promoted manifest may carry annotations that classify
        # skills still stuck at mutating IS NULL. Never overwrites an explicit
        # True/False (admin override or prior inference).
        reclassified_count = await reclassify_null_skills_for_server(db, local_server_id)
        if reclassified_count:
            await db.commit()

        await db.refresh(server)
        await db.refresh(local)

        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.LOCAL_SERVER_TOOLS_PROMOTED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "local_server_id": str(local_server_id),
                "promoted_tool_count": len(manifest_tools(local.declared_manifest)),
            },
            tables_written=["mcp_servers", "local_mcp_servers"],
        )

        return _build_response(local, server)


# ---------------------------------------------------------------------------
# Employee-facing relay support — NOT admin-gated. These back
# backend/api/local_mcp_servers.py (the Electron relay's tool-discovery
# lifecycle); the router enforces only authenticated-employee access.
# ---------------------------------------------------------------------------


async def list_relay_targets() -> list[RelayTargetResponse]:
    """Return launch configs for all enabled local MCP servers.

    v1: returns all enabled local servers regardless of which user is
    requesting. The admin-vetted set is safe to over-return here —
    discovered_manifest is a non-authoritative proposal and the relay
    only uses this to know what to spawn.
    """
    async with session() as db:
        result = await db.execute(
            select(LocalMcpServer)
            .join(McpServer, LocalMcpServer.id == McpServer.id)
            .where(McpServer.kind == McpServerKind.LOCAL)
            .where(McpServer.enabled.is_(True))
        )
        locals_ = result.scalars().all()
        out = []
        for local in locals_:
            server = await db.get(McpServer, local.id)
            if server is not None:
                out.append(
                    RelayTargetResponse(
                        id=local.id,
                        display_name=server.display_name,
                        command=local.command,
                        args=local.args or [],
                        env=local.env or None,
                    )
                )
        return out


async def report_discovered_tools(
    local_server_id: UUID, tools: list[dict[str, Any]], user_id: UUID
) -> DiscoveredManifestResponse:
    """Store the relay-reported MCP tools/list as a discovery proposal.

    Does NOT touch ``declared_manifest`` — the authoritative manifest that
    tool_resolver.py reads. An admin must call the promote endpoint
    (``promote_discovered_manifest`` above) to copy the discovered manifest
    into declared_manifest.

    Raises ``NotFoundError`` when the sidecar row doesn't exist or the linked
    ``mcp_servers`` row is missing / not ``kind='local'`` (both surfaced
    identically, matching the pre-refactor route's two 404 branches).
    """
    async with session() as db:
        local = await db.get(LocalMcpServer, local_server_id)
        if local is None:
            raise NotFoundError("Local MCP server not found")
        server = await db.get(McpServer, local.id)
        if server is None or server.kind != McpServerKind.LOCAL:
            raise NotFoundError("Local MCP server not found")

        now = datetime.now(UTC)
        manifest: dict[str, Any] = {"tools": tools}
        local.discovered_manifest = manifest
        local.discovered_at = now
        local.discovered_by_user_id = user_id

        await db.commit()
        await db.refresh(local)

        return DiscoveredManifestResponse(
            id=local.id,
            discovered_manifest=local.discovered_manifest,
            discovered_at=local.discovered_at,
            discovered_by_user_id=local.discovered_by_user_id,
        )
