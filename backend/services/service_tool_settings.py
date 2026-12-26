"""A service's per-tool settings - the ONE owner of ``service_tool_settings``.

Live settings, like the network allowlist: not versioned, applied from the next call,
audited (``service_tool_settings_updated``, the tool's name with the setting before and
after) and kept across versions by tool NAME. A tool with no row is enabled with the
server's own classification. The pure half (the effective flags) is
``backend.environments.service_tool_settings``; every reader of a service's tools goes
through ``load_settings`` + ``apply_settings`` (``service_revisions.published_tools``, the
admin response, the dispatch info).

A ``stdio_mcp`` service has the switch, the two flag overrides and the description. A CODE
service's tools are its author's and carry their flags in the code: its one setting is
``live_view`` (the tool streams a live view while it runs - on or off, over the definition's
``stream.tools``; null follows the definition). A stdio MCP service has no live view.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import SERVICE_MCP_TOOL_DESCRIPTION_MAX_CHARS
from backend.db.constants import AdminActionStatus, AdminActionType, McpServerKind, ServiceRuntime
from backend.db.models.configuration import McpServer
from backend.db.models.services import Service, ServiceRevision, ServiceToolSetting
from backend.environments.service_tool_settings import (
    DEFAULT_SETTING,
    ToolSetting,
    conflicting,
)
from backend.environments.service_validation import ServiceDefinitionError, check_live_view
from backend.schemas.service_stream import stream_tool_names, streaming_tools
from backend.schemas.tool_services import (
    ServiceRefusal,
    ServiceToolSettingBody,
    ServiceToolSettingResponse,
)
from backend.services import service_revisions
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.telemetry.writer import write_admin_action

_NOT_FOUND = "Service not found"


def _refusal(code: str, field: str, message: str) -> ValidationError:
    return ValidationError(
        message,
        detail=ServiceRefusal(code=code, field=field, message=message).model_dump(),  # type: ignore[arg-type]
    )


def _setting(row: ServiceToolSetting) -> ToolSetting:
    return ToolSetting(
        enabled=row.enabled,
        read_only=row.read_only,
        destructive=row.destructive,
        description=row.description,
        live_view=row.live_view,
    )


async def load_many(
    db: AsyncSession, service_ids: Sequence[UUID]
) -> dict[UUID, dict[str, ToolSetting]]:
    """Each service's settings by tool name (empty for a service with none) - one query."""
    out: dict[UUID, dict[str, ToolSetting]] = {sid: {} for sid in service_ids}
    if not service_ids:
        return out
    rows = await db.execute(
        select(ServiceToolSetting).where(ServiceToolSetting.service_id.in_(list(service_ids)))
    )
    for row in rows.scalars().all():
        out[row.service_id][row.tool_name] = _setting(row)
    return out


async def load(db: AsyncSession, service_id: UUID) -> dict[str, ToolSetting]:
    return (await load_many(db, [service_id]))[service_id]


_UNSET: Any = object()


def _revision_streams(
    daemons: Any,
    stream: Any,
    overrides: Mapping[str, bool | None],
    tools: Any = None,
) -> bool:
    """A version streams over daemons: it has daemons and a tool streams (its ``stream.tools``
    with the admin's switches applied; *tools*, when given, are the names the version has, so a
    switch kept for a tool it lacks counts for nothing)."""
    if not daemons:
        return False
    names = streaming_tools(stream_tool_names(stream), overrides)
    if tools is not None:
        have = {t["name"] for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)}
        names &= have
    return bool(names)


async def check_live_view_rule(
    db: AsyncSession,
    service: Service,
    *,
    daemons: Any = _UNSET,
    stream: Any = _UNSET,
    overrides: Mapping[str, bool | None] | None = None,
    daemon_safe: bool | None = None,
    published: ServiceRevision | None = _UNSET,
) -> None:
    """The ONE daemon rule: a tool that streams over a shared daemon needs the statement
    (``stream_daemon_safe``). Judged on BOTH versions that can run: the draft (*daemons* and
    *stream*, the service's own unless given) and the published revision (or *published*, one
    about to become it), with the admin's switches applied (*overrides*, else the stored ones).
    Raises ``ServiceDefinitionError``: ``live_view_unsupported`` for a stdio service that
    streams, ``stream_daemons_unsafe`` otherwise."""
    if overrides is None:
        overrides = {n: t.live_view for n, t in (await load(db, service.id)).items()}
    safe = service.stream_daemon_safe if daemon_safe is None else daemon_safe
    d_daemons = service.daemons if daemons is _UNSET else daemons
    d_stream = service.stream if stream is _UNSET else stream
    named = set(stream_tool_names(d_stream))
    draft_names = streaming_tools(named, overrides)
    # A switch kept for a tool the draft no longer has streams nothing (skipped when the draft's
    # tools are not known yet). What the definition names always counts: the build checks it.
    state = (await service_revisions.revision_states(db, [service]))[service.id]
    # A fallback draft (the new code is not built yet, an older version's tools are shown) says
    # nothing about the tools the new code brings: unknown, so judged now, not only at publish.
    draft_tools = (
        state.draft.tools
        if state.draft is not None and state.draft.tools and not state.using_previous
        else None
    )
    if draft_tools is not None:
        have = {t["name"] for t in draft_tools if isinstance(t, dict) and "name" in t}
        draft_names = {n for n in draft_names if n in named or n in have}
    draft_streams = bool(draft_names)
    check_live_view(
        runtime=service.runtime,
        streams=draft_streams,
        has_daemons=bool(d_daemons),
        daemon_safe=safe,
    )
    if published is _UNSET:
        published = (
            await db.get(ServiceRevision, service.published_revision_id)
            if service.published_revision_id is not None
            else None
        )
    if (
        published is not None
        and not safe
        and _revision_streams(published.daemons, published.stream, overrides, published.tools)
    ):
        raise ServiceDefinitionError(
            "stream_daemons_unsafe",
            "stream_daemon_safe",
            "The published version streams a live view over its daemons; keep "
            "stream_daemon_safe on (a daemon is shared by every employee), or switch the live "
            "view off first.",
        )


async def has_daemons_anywhere(db: AsyncSession, service: Service) -> bool:
    """The service's draft or published version has daemons: the live view's statement may be
    needed (shown by the admin page)."""
    return bool(service.daemons) or bool(await service_revisions.published_daemons(db, service))


async def _service_or_404(db: AsyncSession, service_id: UUID) -> Service:
    service = await db.get(Service, service_id)
    server = await db.get(McpServer, service_id) if service is not None else None
    if service is None or server is None or server.kind != McpServerKind.SERVICE:
        raise NotFoundError(_NOT_FOUND)
    return service


async def _known_tools(db: AsyncSession, service: Service) -> dict[str, dict]:
    """The tools the admin can see in the service (the draft's and the published
    version's), by name - the draft's entry wins."""
    state = (await service_revisions.revision_states(db, [service]))[service.id]
    known: dict[str, dict] = {}
    for revision in (state.published, state.draft):
        for tool in revision.tools if revision is not None and revision.tools else []:
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                known[tool["name"]] = tool
    return known


async def list_settings(service_id: UUID) -> list[ServiceToolSettingResponse]:
    """The rows that exist (a tool without one has the defaults). ``NotFoundError``."""
    async with session() as db:
        await _service_or_404(db, service_id)
        rows = await db.execute(
            select(ServiceToolSetting)
            .where(ServiceToolSetting.service_id == service_id)
            .order_by(ServiceToolSetting.tool_name)
        )
        return [_response(r) for r in rows.scalars().all()]


def _response(row: ServiceToolSetting) -> ServiceToolSettingResponse:
    return ServiceToolSettingResponse(
        tool_name=row.tool_name,
        enabled=row.enabled,
        read_only=row.read_only,
        destructive=row.destructive,
        description=row.description,
        live_view=row.live_view,
        updated_at=row.updated_at,
        updated_by=row.updated_by,
    )


def _audit_view(setting: ToolSetting) -> dict[str, object]:
    return {
        "enabled": setting.enabled,
        "read_only": setting.read_only,
        "destructive": setting.destructive,
        "description": setting.description,
        "live_view": setting.live_view,
    }


async def set_setting(
    actor: Actor, service_id: UUID, tool_name: str, body: ServiceToolSettingBody
) -> ServiceToolSettingResponse:
    """Set the whole setting of one tool (``enabled`` and the two overrides; null = the
    server's annotation) and its live view. The all-default setting removes the row. Audited when
    it changes. ``NotFoundError`` (404); ``ValidationError`` (422): ``tool_settings_unsupported``
    (a code service may set only ``live_view``), ``live_view_unsupported`` (a stdio MCP service
    has none), ``tool_not_found`` (no version of it lists the tool), ``tool_flags_conflict`` (the
    overrides make it read-only and destructive), ``stream_daemons_unsafe`` (a live view on a
    service with daemons needs ``stream_daemon_safe``)."""
    description = body.description.strip() if body.description is not None else None
    if description is not None and (
        len(description) > SERVICE_MCP_TOOL_DESCRIPTION_MAX_CHARS or "\x00" in description
    ):
        raise _refusal(
            "tool_description_invalid",
            "description",
            f"The description is at most {SERVICE_MCP_TOOL_DESCRIPTION_MAX_CHARS} characters "
            "and holds no NUL character.",
        )
    new = ToolSetting(
        enabled=body.enabled,
        read_only=body.read_only,
        destructive=body.destructive,
        description=description or None,
        live_view=body.live_view,
    )
    async with session() as db:
        service = await _service_or_404(db, service_id)
        if service.runtime != ServiceRuntime.STDIO_MCP:
            if (
                not new.enabled
                or new.read_only is not None
                or new.destructive is not None
                or new.description is not None
            ):
                raise _refusal(
                    "tool_settings_unsupported",
                    "tool_name",
                    "A tool of a service you wrote carries its flags in the code: the one "
                    "setting here is its live view.",
                )
        elif new.live_view is not None:
            raise _refusal(
                "live_view_unsupported",
                "live_view",
                "A service that runs an existing MCP server has no live view.",
            )
        known = await _known_tools(db, service)
        tool = known.get(tool_name)
        if tool is None:
            raise _refusal(
                "tool_not_found",
                "tool_name",
                f"No version of this service lists a tool called {tool_name!r}.",
            )
        if conflicting(tool, new):
            raise _refusal(
                "tool_flags_conflict",
                "read_only",
                "A tool cannot be both read-only and destructive: the server calls it "
                f"{'destructive' if tool.get('destructive') else 'read-only'}, so change both "
                "settings together.",
            )
        if new.live_view is not False:
            # On, or back to following the definition (which may name the tool): a service with
            # daemons asks for the statement first, judged on the draft and the published version
            # alike. The helper decides whether anything streams.
            overrides = {n: t.live_view for n, t in (await load(db, service_id)).items()}
            overrides[tool_name] = new.live_view
            try:
                await check_live_view_rule(db, service, overrides=overrides)
            except ServiceDefinitionError as exc:
                raise _refusal(exc.code, "live_view", exc.message) from exc
        existing = (
            await db.execute(
                select(ServiceToolSetting).where(
                    ServiceToolSetting.service_id == service_id,
                    ServiceToolSetting.tool_name == tool_name,
                )
            )
        ).scalar_one_or_none()
        before = _setting(existing) if existing is not None else DEFAULT_SETTING
        now = datetime.now(UTC)
        if new.is_default:
            if existing is not None:
                await db.execute(
                    delete(ServiceToolSetting).where(
                        ServiceToolSetting.service_id == service_id,
                        ServiceToolSetting.tool_name == tool_name,
                    )
                )
            row = ServiceToolSetting(
                service_id=service_id,
                tool_name=tool_name,
                enabled=True,
                updated_at=now,
                updated_by=actor.id,
            )
        else:
            # An upsert: two concurrent saves of one tool both succeed (the last wins).
            values = {
                "enabled": new.enabled,
                "read_only": new.read_only,
                "destructive": new.destructive,
                "description": new.description,
                "live_view": new.live_view,
                "updated_at": now,
                "updated_by": actor.id,
            }
            await db.execute(
                pg_insert(ServiceToolSetting)
                .values(service_id=service_id, tool_name=tool_name, **values)
                .on_conflict_do_update(index_elements=["service_id", "tool_name"], set_=values)
            )
            row = (
                await db.execute(
                    select(ServiceToolSetting)
                    .where(
                        ServiceToolSetting.service_id == service_id,
                        ServiceToolSetting.tool_name == tool_name,
                    )
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
        await db.commit()
        response = _response(row)
    if before != new:
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.SERVICE_TOOL_SETTINGS_UPDATED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "service_id": str(service_id),
                "tool": tool_name,
                "before": _audit_view(before),
                "after": _audit_view(new),
            },
            tables_written=["service_tool_settings"],
        )
    return response
