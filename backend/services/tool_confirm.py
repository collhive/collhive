"""Ask before a tool runs: the per-tool setting and what "Default" means.

Every tool of every kind (MCP, local, wrapper, environment, service, built-in) is
a tool of an ``mcp_servers`` row, so one table - ``tool_ask_settings``, keyed by
``(mcp_server_id, mcp_tool)`` - holds the admin's own choice for a tool: ``ask``
or ``dont_ask``. A tool with no row is on **Default** and follows the workspace
setting ``system_config.ask_before_tool``:

  ``write_tools``       ask for anything not classified read-only (unclassified
                        included);
  ``destructive_only``  ask for a tool classified destructive (MCP
                        ``destructiveHint``, an HTTP ``DELETE`` operation, or the
                        built-in / environment / service tool's own flag);
  ``never``             ask for nothing.

``decide_ask`` is the one place that rule lives; the engine
(``backend.agents.tool_confirm``) calls it per call, and the admin listing calls
it per tool, so what the page says and what a turn does cannot drift.

Tool names are manifest names and can drift. A setting is never pruned when its
tool leaves the manifest: it is inert while the tool is absent and applies again
if the tool returns (the ``security_profile_tools`` precedent). The listing shows
only current tools; ``set_tool_ask_mode`` refuses a tool the server does not
currently list.

Every function takes the caller's open ``db`` except the admin write, which owns
its session like the other admin services.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    AskBeforeTool,
    ToolAskMode,
)
from backend.db.models.configuration import McpServer, ToolAskSetting
from backend.db.models.platform import SystemConfig
from backend.mcp_client.manifest import manifest_tools
from backend.mcp_client.mutating import infer_destructive
from backend.mcp_client.tool_resolver import resolve_server_manifest, resolve_server_tools
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.errors import NotFoundError, ValidationError
from backend.services.tool_ask_grants import has_active_grant
from backend.telemetry.writer import write_admin_action

#: What the API calls a tool with no row of its own.
DEFAULT_MODE = "default"
AskModeValue = Literal["default", "ask", "dont_ask"]

#: Why a tool asks (or not): its own setting, or the workspace default.
AskSource = Literal["tool", "user", "workspace", "forced"]


@dataclass(frozen=True)
class AskDecision:
    """Whether a call to one tool asks the employee first, and why."""

    ask: bool
    source: AskSource


async def workspace_default(db: AsyncSession) -> AskBeforeTool:
    """The workspace "Ask before a tool runs" setting. A missing singleton row
    (a test that seeds none) reads as the shipped default, ``write_tools``."""
    row = await db.get(SystemConfig, 1)
    if row is None:
        return AskBeforeTool.WRITE_TOOLS
    try:
        return AskBeforeTool(row.ask_before_tool)
    except ValueError:
        return AskBeforeTool.WRITE_TOOLS


async def tool_own_mode(db: AsyncSession, mcp_server_id: UUID, mcp_tool: str) -> ToolAskMode | None:
    """The tool's own stored setting, or ``None`` (Default)."""
    stored = (
        await db.execute(
            select(ToolAskSetting.mode).where(
                ToolAskSetting.mcp_server_id == mcp_server_id,
                ToolAskSetting.mcp_tool == mcp_tool,
            )
        )
    ).scalar_one_or_none()
    return ToolAskMode(stored) if stored is not None else None


async def tool_own_modes(db: AsyncSession, mcp_server_id: UUID) -> dict[str, ToolAskMode]:
    """Every stored setting of *mcp_server_id*'s tools, current or not."""
    rows = (
        await db.execute(
            select(ToolAskSetting.mcp_tool, ToolAskSetting.mode).where(
                ToolAskSetting.mcp_server_id == mcp_server_id
            )
        )
    ).all()
    return {r.mcp_tool: ToolAskMode(r.mode) for r in rows}


def default_asks(default: AskBeforeTool, *, mutating: bool | None, destructive: bool) -> bool:
    """What the workspace default says about a tool of this classification:
    *mutating* ``False`` read-only, ``True`` a write, ``None`` unclassified."""
    if default == AskBeforeTool.WRITE_TOOLS:
        return mutating is not False
    if default == AskBeforeTool.DESTRUCTIVE_ONLY:
        return destructive
    return False


async def decide_ask(
    db: AsyncSession,
    mcp_server_id: UUID,
    mcp_tool: str,
    *,
    mutating: bool | None,
    user_id: UUID | None,
    force_ask: bool = False,
) -> AskDecision:
    """Whether a call to *mcp_tool* on *mcp_server_id* asks the employee first.

    *mutating* is the tool's classification for THIS call (``False`` read-only,
    ``True`` a write, ``None`` unclassified) - the caller resolves it, because a
    skill's own declared override is part of it (``_mutating_for_call``). The
    tool's own setting wins over the workspace default either way; the
    destructive flag is only read when the default needs it.

    The order: the tool's admin ``ask`` asks; its admin ``dont_ask``
    does not; then *user_id*'s own "don't ask again" grant for the tool - in force only
    while their effective security profile allows it - does not ask (source ``user``);
    else the workspace default. *user_id* is ``None`` for a caller with no employee
    chatting (the admin listing, an automation's per-step approvals): the user layer
    is then skipped, so a chat grant never changes what an automation step needs.

    *force_ask* is the one rule above all of those: a call
    the built-in tool itself marks as one that lets tools run unattended (a non-empty
    ``approve_tools``, ``BuiltinToolSpec.forces_ask``) ALWAYS asks, whatever the
    tool's own setting, the workspace default (even ``never``) or any grant says
    (source ``forced``). Nothing configurable can switch it off."""
    if force_ask:
        return AskDecision(True, "forced")
    own = await tool_own_mode(db, mcp_server_id, mcp_tool)
    if own == ToolAskMode.ASK:
        return AskDecision(True, "tool")
    if own == ToolAskMode.DONT_ASK:
        return AskDecision(False, "tool")
    if user_id is not None and await has_active_grant(db, user_id, mcp_server_id, mcp_tool):
        return AskDecision(False, "user")
    default = await workspace_default(db)
    destructive = (
        await infer_destructive(db, mcp_server_id, mcp_tool)
        if default == AskBeforeTool.DESTRUCTIVE_ONLY
        else False
    )
    return AskDecision(
        default_asks(default, mutating=mutating, destructive=destructive), "workspace"
    )


async def set_tool_ask_mode(
    actor: Actor, server_id: UUID, mcp_tool: str, mode: AskModeValue
) -> tuple[AskModeValue, AskModeValue]:
    """Set *mcp_tool*'s own "Ask before running" on *server_id* (an admin
    action; the REST route and the Admin Assistant's ``set_tool_ask_mode`` share
    it). ``default`` removes the row. Returns ``(previous, new)``.

    Raises ``NotFoundError`` for an unknown server or a tool the server does not
    list now, ``ValidationError`` for a mode outside the three. Writes one
    ``tool_ask_mode_changed`` audit row; an unchanged setting writes nothing."""
    if mode not in (DEFAULT_MODE, ToolAskMode.ASK.value, ToolAskMode.DONT_ASK.value):
        raise ValidationError("mode must be one of: default, ask, dont_ask.")
    async with session() as db:
        server = await db.get(McpServer, server_id)
        if server is None:
            raise NotFoundError("MCP server not found")
        if mcp_tool not in await resolve_server_tools(db, server):
            raise NotFoundError(f"{mcp_tool!r} is not a tool of this server")
        previous_own = await tool_own_mode(db, server_id, mcp_tool)
        previous: AskModeValue = previous_own.value if previous_own is not None else DEFAULT_MODE  # type: ignore[assignment]
        if previous == mode:
            return previous, mode
        if mode == DEFAULT_MODE:
            await db.execute(
                delete(ToolAskSetting).where(
                    ToolAskSetting.mcp_server_id == server_id, ToolAskSetting.mcp_tool == mcp_tool
                )
            )
        else:
            insert = pg_insert(ToolAskSetting).values(
                mcp_server_id=server_id, mcp_tool=mcp_tool, mode=mode
            )
            await db.execute(
                insert.on_conflict_do_update(
                    index_elements=[ToolAskSetting.mcp_server_id, ToolAskSetting.mcp_tool],
                    set_={"mode": insert.excluded.mode, "updated_at": func.now()},
                )
            )
        await db.commit()
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.TOOL_ASK_MODE_CHANGED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "mcp_server_id": str(server_id),
                "server": server.display_name,
                "tool": mcp_tool,
                "previous": previous,
                "mode": mode,
            },
            tables_written=["tool_ask_settings"],
        )
        return previous, mode


async def tool_label(db: AsyncSession, mcp_server_id: UUID, mcp_tool: str) -> str:
    """The tool's display label for the card: its manifest ``title`` (or
    ``annotations.title``), else its name. Never raises."""
    try:
        server = await db.get(McpServer, mcp_server_id)
        if server is None:
            return mcp_tool
        entry = next(
            (
                t
                for t in manifest_tools(await resolve_server_manifest(db, server))
                if t["name"] == mcp_tool
            ),
            None,
        )
        if entry is None:
            return mcp_tool
        annotations = entry.get("annotations")
        for candidate in (
            entry.get("title"),
            annotations.get("title") if isinstance(annotations, dict) else None,
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    except Exception:
        pass
    return mcp_tool


async def tool_with_server_label(db: AsyncSession, mcp_server_id: UUID, mcp_tool: str) -> str:
    """``"Server: Tool label"`` - how a card names a tool of another server it is about to
    approve. Just the label when the server is gone. Never raises."""
    label = await tool_label(db, mcp_server_id, mcp_tool)
    try:
        server = await db.get(McpServer, mcp_server_id)
    except Exception:
        return label
    return f"{server.display_name}: {label}" if server is not None else label


async def listing_settings(
    db: AsyncSession, mcp_server_id: UUID
) -> tuple[dict[str, ToolAskMode], AskBeforeTool]:
    """One server's stored per-tool settings AND the workspace default in a single
    statement (the admin tool listing): the singleton ``system_config`` row
    outer-joined to the server's ``tool_ask_settings``. A missing singleton reads as the
    shipped default."""
    rows = (
        await db.execute(
            select(SystemConfig.ask_before_tool, ToolAskSetting.mcp_tool, ToolAskSetting.mode)
            .select_from(SystemConfig)
            .outerjoin(
                ToolAskSetting,
                and_(
                    ToolAskSetting.mcp_server_id == mcp_server_id,
                ),
            )
            .where(SystemConfig.id == 1)
        )
    ).all()
    if not rows:
        return {}, AskBeforeTool.WRITE_TOOLS
    try:
        default = AskBeforeTool(rows[0].ask_before_tool)
    except ValueError:
        default = AskBeforeTool.WRITE_TOOLS
    return {r.mcp_tool: ToolAskMode(r.mode) for r in rows if r.mcp_tool is not None}, default
