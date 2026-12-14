"""An employee's "approve and don't ask again" grants.

A grant is the rule "this user is not shown the ask-before-running card for this
tool", any arguments, until it is revoked. ``decide_ask``
(``backend.services.tool_confirm``) reads it per call, after the admin's own
per-tool setting and before the workspace default. A grant changes only whether a
card appears: RBAC, the security profile's allow / deny lists and the user's tool
view are still checked on every call, and an automation never reads it.

Two things switch a grant off without deleting it:

* the user's EFFECTIVE security profile (their own, else their highest-precedence
  group's - ``effective_access.effective_profile_id``) has
  ``allow_dont_ask_again`` false: the grants are kept but ignored, and work again
  if the setting is turned back on; no profile means allowed;
* the tool's admin setting is ``ask``: the admin always wins.

Every grant and revoke writes a ``tool_ask_granted`` / ``tool_ask_revoked`` trace row
(user, server id, tool, source ``card | settings | admin``); an admin revoke also
writes ``audit_admin_actions``. A grant from the card is written inside the resumed
turn (``grant_from_card``, which gets the turn's audit id); a revoke outside a turn
writes its own ``audit_tool_calls`` row for the trace row to belong to.
"""

from __future__ import annotations

import logging
import uuid
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import (
    AdminActionStatus,
    AdminActionType,
    ToolAskGrantSource,
    ToolAskMode,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, ToolAskSetting, UserToolAskGrant
from backend.db.models.identity import User
from backend.db.models.security_profiles import SecurityProfile
from backend.schemas.tool_ask_grants import InactiveReason, ToolAskGrantOut
from backend.services._session import session
from backend.services.actor import Actor
from backend.services.effective_access import effective_profile_id
from backend.services.errors import NotFoundError
from backend.telemetry.writer import write_admin_action, write_trace_event

logger = logging.getLogger(__name__)

#: The trace row's actor.
_ACTOR = "tool_ask_grants"


async def profile_allows_dont_ask_again(db: AsyncSession, user_id: UUID) -> bool:
    """Whether the user's effective security profile lets them choose "don't ask
    again" (and keeps their grants in force). No profile: allowed."""
    profile_id = (await db.execute(select(effective_profile_id(user_id)))).scalar_one()
    if profile_id is None:
        return True
    allowed = (
        await db.execute(
            select(SecurityProfile.allow_dont_ask_again).where(SecurityProfile.id == profile_id)
        )
    ).scalar_one_or_none()
    return True if allowed is None else bool(allowed)


async def has_active_grant(
    db: AsyncSession, user_id: UUID, mcp_server_id: UUID, mcp_tool: str
) -> bool:
    """Whether the user has a grant for the tool AND their effective profile allows
    it - what ``decide_ask`` reads. Two cheap reads, the grant first."""
    granted = (
        await db.execute(
            select(UserToolAskGrant.id).where(
                UserToolAskGrant.user_id == user_id,
                UserToolAskGrant.mcp_server_id == mcp_server_id,
                UserToolAskGrant.mcp_tool == mcp_tool,
            )
        )
    ).first()
    return granted is not None and await profile_allows_dont_ask_again(db, user_id)


async def _admin_ask_tools(
    db: AsyncSession, server_ids: set[UUID] | None = None, tool: tuple[UUID, str] | None = None
) -> set[tuple[UUID, str]]:
    """The (server, tool) pairs whose admin mode is ``ask`` - for one pair, or every
    pair on *server_ids*."""
    stmt = select(ToolAskSetting.mcp_server_id, ToolAskSetting.mcp_tool).where(
        ToolAskSetting.mode == ToolAskMode.ASK.value
    )
    if tool is not None:
        stmt = stmt.where(
            ToolAskSetting.mcp_server_id == tool[0], ToolAskSetting.mcp_tool == tool[1]
        )
    elif server_ids is not None:
        stmt = stmt.where(ToolAskSetting.mcp_server_id.in_(server_ids))
    return {(r[0], r[1]) for r in (await db.execute(stmt)).all()}


async def dont_ask_again_blocker(
    db: AsyncSession,
    user_id: UUID,
    mcp_server_id: UUID,
    mcp_tool: str,
    *,
    profile_ok: bool | None = None,
    ask_tools: set[tuple[UUID, str]] | None = None,
) -> InactiveReason | None:
    """Why "don't ask again" does not apply to the tool for this user, or ``None``
    when it does: the tool's admin mode is ``ask`` (checked first, as ``decide_ask``
    does) or the effective profile forbids it. The one rule: the card's single-tool
    path and ``list_grants`` both go through it; the listing passes the profile
    allowance and the admin-Ask set it read once (*profile_ok*, *ask_tools*)."""
    if ask_tools is None:
        ask_tools = await _admin_ask_tools(db, tool=(mcp_server_id, mcp_tool))
    if (mcp_server_id, mcp_tool) in ask_tools:
        return "admin_ask"
    if profile_ok is None:
        profile_ok = await profile_allows_dont_ask_again(db, user_id)
    return None if profile_ok else "profile"


async def dont_ask_again_offered(
    db: AsyncSession, user_id: UUID, mcp_server_id: UUID, mcp_tool: str
) -> bool:
    """Whether the card may offer "don't ask again" (and a grant is in force): the
    effective profile allows it and the tool's admin mode is not ``ask``."""
    return await dont_ask_again_blocker(db, user_id, mcp_server_id, mcp_tool) is None


def _payload(
    user_id: UUID, server_id: UUID, server_name: str, tool: str, source: ToolAskGrantSource
) -> dict[str, str]:
    return {
        "user_id": str(user_id),
        "mcp_server_id": str(server_id),
        "server": server_name,
        "tool": tool,
        "source": source.value,
    }


async def grant_from_card(
    user_id: UUID,
    mcp_server_id: UUID,
    mcp_tool: str,
    *,
    audit_event_id: UUID,
    sequence: int,
) -> bool:
    """Record the grant behind an "Approve and don't ask again" answer, inside the
    resumed turn (before the approved call runs). Refused quietly - logged, no grant,
    the call just runs as a plain Approve - when the effective profile disallows it or
    the tool's admin mode is ``ask``. Idempotent (a requeued attempt finds the row).
    Returns whether a NEW grant was written (the caller then advances its trace
    sequence: one ``tool_ask_granted`` row was written)."""
    async with session() as db:
        if not await dont_ask_again_offered(db, user_id, mcp_server_id, mcp_tool):
            logger.info(
                "Don't-ask-again refused (profile or admin Ask): user=%s server=%s tool=%s",
                user_id,
                mcp_server_id,
                mcp_tool,
            )
            return False
        server = await db.get(McpServer, mcp_server_id)
        if server is None:
            return False
        created = (
            await db.execute(
                pg_insert(UserToolAskGrant)
                .values(
                    id=uuid.uuid4(), user_id=user_id, mcp_server_id=mcp_server_id, mcp_tool=mcp_tool
                )
                .on_conflict_do_nothing(constraint="uq_user_tool_ask_grants_user_tool")
                .returning(UserToolAskGrant.id)
            )
        ).first()
        await db.commit()
        if created is None:
            return False
        write_trace_event(
            audit_event_id,
            sequence,
            TraceEventType.TOOL_ASK_GRANTED,
            _ACTOR,
            _payload(
                user_id, mcp_server_id, server.display_name, mcp_tool, ToolAskGrantSource.CARD
            ),
        )
        return True


def _write_revoked(
    grant_id: UUID,
    user_id: UUID,
    actor_user_id: UUID,
    server_id: UUID,
    server_name: str,
    tool: str,
    source: ToolAskGrantSource,
) -> None:
    """A revoke outside a turn: one ``tool_ask_revoked`` trace row parented on the
    grant's own id (the ``environment_sessions`` precedent: ``audit_trace_events`` has no
    FK, and no ``audit_tool_calls`` row is written - a revoke is not a tool call and must
    not show in the employee tool-call audit or its stats). The row's actor is who
    revoked: ``user`` (settings) or ``admin`` with ``actor_user_id`` in the payload."""
    write_trace_event(
        grant_id,
        0,
        TraceEventType.TOOL_ASK_REVOKED,
        "admin" if source == ToolAskGrantSource.ADMIN else "user",
        {
            **_payload(user_id, server_id, server_name, tool, source),
            "grant_id": str(grant_id),
            "actor_user_id": str(actor_user_id),
        },
    )


async def _grants(
    db: AsyncSession, user_id: UUID, grant_id: UUID | None = None
) -> list[tuple[UserToolAskGrant, str]]:
    stmt = (
        select(UserToolAskGrant, McpServer.display_name)
        .join(McpServer, McpServer.id == UserToolAskGrant.mcp_server_id)
        .where(UserToolAskGrant.user_id == user_id)
        .order_by(McpServer.display_name, UserToolAskGrant.mcp_tool, UserToolAskGrant.id)
    )
    if grant_id is not None:
        stmt = stmt.where(UserToolAskGrant.id == grant_id)
    return [(g, name) for g, name in (await db.execute(stmt)).all()]


async def list_grants(user_id: UUID) -> list[ToolAskGrantOut]:
    """The user's grants, by server then tool, each marked ``active`` - false while the
    effective profile forbids "don't ask again" or the tool's admin mode is ``ask``
    (the same rule that decides whether the card offers the choice)."""
    async with session() as db:
        out: list[ToolAskGrantOut] = []
        rows = await _grants(db, user_id)
        profile_ok = await profile_allows_dont_ask_again(db, user_id)
        ask_tools = await _admin_ask_tools(db, {g.mcp_server_id for g, _ in rows})
        for g, name in rows:
            blocker = await dont_ask_again_blocker(
                db,
                user_id,
                g.mcp_server_id,
                g.mcp_tool,
                profile_ok=profile_ok,
                ask_tools=ask_tools,
            )
            out.append(
                ToolAskGrantOut(
                    id=g.id,
                    mcp_server_id=g.mcp_server_id,
                    server_name=name,
                    mcp_tool=g.mcp_tool,
                    created_at=g.created_at,
                    active=blocker is None,
                    inactive_reason=blocker,
                )
            )
        return out


async def _user_role(db: AsyncSession, user_id: UUID) -> str | None:
    return (await db.execute(select(User.role).where(User.id == user_id))).scalar_one_or_none()


async def revoke_grant(
    user_id: UUID, grant_id: UUID, *, source: ToolAskGrantSource = ToolAskGrantSource.SETTINGS
) -> None:
    """Revoke one of *user_id*'s own grants. ``NotFoundError`` (404) for an unknown
    grant or another user's - never revealing which."""
    async with session() as db:
        rows = await _grants(db, user_id, grant_id)
        if not rows:
            raise NotFoundError("Grant not found")
        grant, server_name = rows[0]
        await db.execute(delete(UserToolAskGrant).where(UserToolAskGrant.id == grant.id))
        await db.commit()
        _write_revoked(
            grant.id, user_id, user_id, grant.mcp_server_id, server_name, grant.mcp_tool, source
        )


async def revoke_all(
    user_id: UUID, *, source: ToolAskGrantSource = ToolAskGrantSource.SETTINGS
) -> int:
    """Revoke every grant of *user_id*; returns how many (one trace row each)."""
    async with session() as db:
        rows = await _grants(db, user_id)
        if not rows:
            return 0
        await db.execute(delete(UserToolAskGrant).where(UserToolAskGrant.user_id == user_id))
        await db.commit()
        for grant, server_name in rows:
            _write_revoked(
                grant.id, user_id, user_id, grant.mcp_server_id, server_name, grant.mcp_tool, source
            )
        return len(rows)


async def list_user_grants(user_id: UUID) -> list[ToolAskGrantOut]:
    """An admin's view of a user's grants. ``NotFoundError`` for an unknown user."""
    async with session() as db:
        if await _user_role(db, user_id) is None:
            raise NotFoundError("User not found")
    return await list_grants(user_id)


async def admin_revoke_grant(actor: Actor, user_id: UUID, grant_id: UUID) -> None:
    """An admin revokes one of a user's grants (Users page): the ``tool_ask_revoked``
    trace row (source ``admin``) and an ``audit_admin_actions`` row. 404 for an unknown
    user or a grant that is not that user's."""
    async with session() as db:
        email = (
            await db.execute(select(User.email).where(User.id == user_id))
        ).scalar_one_or_none()
        if email is None:
            raise NotFoundError("User not found")
        rows = await _grants(db, user_id, grant_id)
        if not rows:
            raise NotFoundError("Grant not found")
        grant, server_name = rows[0]
        await db.execute(delete(UserToolAskGrant).where(UserToolAskGrant.id == grant.id))
        await db.commit()
        _write_revoked(
            grant.id,
            user_id,
            actor.id,
            grant.mcp_server_id,
            server_name,
            grant.mcp_tool,
            ToolAskGrantSource.ADMIN,
        )
        write_admin_action(
            admin_user_id=actor.id,
            action_type=AdminActionType.TOOL_ASK_GRANT_REVOKED,
            status=AdminActionStatus.CONFIRMED,
            confirmed_payload={
                "user_id": str(user_id),
                "email": email,
                "mcp_server_id": str(grant.mcp_server_id),
                "server": server_name,
                "tool": grant.mcp_tool,
            },
            tables_written=["user_tool_ask_grants"],
        )
