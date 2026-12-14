"""Query helpers for the access chokepoint (re-keyed onto persona
connections).

Private to ``backend/rbac/enforce.py`` — the module ``check_skill_access``
lives in, which the tool-dispatch wrapper (``backend/agents/groups/
base.py``) calls before EVERY tool invocation. Every function here takes the
CALLER's already-open ``db`` session and never opens one of its own: these
checks run on the turn's own session, mid-turn, and must observe that
transaction — opening a second connection here would add a connection per
tool call and could observe a different (and possibly stale) snapshot of the
persona/skill/connection tables than the rest of the turn. Mirrors
``backend/services/_auth_shared.py``'s established shape (private, db-taking,
no session ownership) for a different domain.

The access predicate: a user reaches a skill iff one of the personas
the user is CONNECTED to (``user_personas``) OFFERS it (``persona_skills``),
the skill is enabled, and the persona is enabled (``personas.enabled``).
A PERSONAL skill (``skills.owner_user_id`` and
``skills.owner_persona_id``, no ``persona_skills`` row) is reached iff the
user is its owner AND is connected to its home persona and that persona is
enabled — otherwise it is dormant (unlisted, not invocable). There are no role
grants (the roles tables were dropped) and no skill groups.

The security-profile layer adds the loaders at
the bottom: ``load_profile_rules`` reads the user's profile, its two
lists (servers, tools) and the CURRENT manifest of every server a tool entry names, into a
pure ``backend.rbac.profile_rules.ProfileRules`` the gate evaluates.

Do NOT add a function here that opens its own session (``async with
backend.services._session.session() as db: ...``) — that would be a
DIFFERENT connection from the one the tool-dispatch chokepoint is holding.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, or_, select

from backend.db.constants import McpAuthType, McpCredentialScope, McpServerKind, ProfileEffect
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.credentials import UserMcpToolView
from backend.db.models.personas import Persona, PersonaServer, PersonaSkill
from backend.db.models.security_profiles import (
    SecurityProfile,
    SecurityProfileServer,
    SecurityProfileTool,
)
from backend.mcp_client.tool_resolver import resolve_server_tools
from backend.rbac.profile_rules import ProfileRules, ToolRef
from backend.services._persona_scope import persona_usable
from backend.services.effective_access import connected_persona_ids, effective_profile_id

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession


def _offers_query(user_id: UUID) -> Select:
    """``(Skill, Persona)`` for every skill *user_id* reaches through a
    persona they are connected to — enabled skill, enabled persona. Two
    kinds, one statement: a shared skill through its ``persona_skills`` row,
    and the caller's OWN personal skill through its home persona
    (``skills.owner_persona_id`` — a personal skill has no ``persona_skills``
    row, so the outer join leaves it NULL and the coalesce falls to the home
    persona; another user's personal skill is excluded by the owner term).

    Ordered persona-first (``Persona.created_at, Persona.id`` — the
    employee picker's own order), then by attachment order within the
    persona (``PersonaSkill.created_at``, or the skill's own for a personal
    one; ``Skill.name`` as the tie-break, since one transaction's
    attachments share a ``created_at``), so every caller that dedupes on the
    skill keeps a deterministic "first persona that offers it".
    """
    return (
        select(Skill, Persona)
        .outerjoin(PersonaSkill, PersonaSkill.skill_id == Skill.id)
        .join(Persona, Persona.id == func.coalesce(PersonaSkill.persona_id, Skill.owner_persona_id))
        .where(
            Persona.id.in_(connected_persona_ids(user_id)),
            Skill.enabled.is_(True),
            persona_usable(),
            or_(Skill.owner_user_id.is_(None), Skill.owner_user_id == user_id),
        )
        .order_by(
            Persona.created_at,
            Persona.id,
            func.coalesce(PersonaSkill.created_at, Skill.created_at),
            Skill.name,
            Skill.id,
        )
    )


async def connected_offers(db: AsyncSession, user_id: UUID) -> list[tuple[Skill, Persona]]:
    """Every ``(skill, persona)`` offer reachable by *user_id* — see
    ``_offers_query``. A skill offered by two connected personas appears
    twice, once per persona, in persona order."""
    result = await db.execute(_offers_query(user_id))
    return [(row[0], row[1]) for row in result.all()]


async def connected_offers_for_skills(
    db: AsyncSession, user_id: UUID, skill_ids: Collection[UUID]
) -> list[tuple[Skill, Persona]]:
    """``connected_offers`` narrowed to *skill_ids* — one statement, for the
    per-call gate and the batched dispatchability check."""
    if not skill_ids:
        return []
    result = await db.execute(_offers_query(user_id).where(Skill.id.in_(set(skill_ids))))
    return [(row[0], row[1]) for row in result.all()]


async def connected_enabled_personas(db: AsyncSession, user_id: UUID) -> list[Persona]:
    """The usable personas *user_id* is connected to, in picker order
    (``Persona.created_at, Persona.id``)."""
    result = await db.execute(
        select(Persona)
        .where(Persona.id.in_(connected_persona_ids(user_id)), persona_usable())
        .order_by(Persona.created_at, Persona.id)
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# Security profiles
# ---------------------------------------------------------------------------


async def declared_tool_pairs(
    db: AsyncSession, skill_ids: Collection[UUID]
) -> dict[UUID, list[ToolRef]]:
    """``{skill_id: [(mcp_server_id, mcp_tool), ...]}`` from ``skill_tools``
    for every id in *skill_ids* (a skill with no declared tool maps to
    ``[]``) — one statement."""
    out: dict[UUID, list[ToolRef]] = {sid: [] for sid in skill_ids}
    if not skill_ids:
        return out
    result = await db.execute(
        select(SkillTool.skill_id, SkillTool.mcp_server_id, SkillTool.mcp_tool)
        .where(SkillTool.skill_id.in_(set(skill_ids)))
        .order_by(SkillTool.created_at, SkillTool.mcp_tool)
    )
    for skill_id, server_id, tool in result.all():
        out.setdefault(skill_id, []).append((server_id, tool))
    return out


async def user_profile_id(db: AsyncSession, user_id: UUID) -> UUID | None:
    """The user's EFFECTIVE security profile (direct, else their groups';
    ``effective_access.effective_profile_id``) — read as a column scalar so a
    long-lived session (the scheduler's) never hands back a stale identity-
    map value."""
    result = await db.execute(select(effective_profile_id(user_id)))
    return result.scalar_one_or_none()


async def current_manifest_names(
    db: AsyncSession, server_ids: Collection[UUID]
) -> dict[UUID, frozenset[str]]:
    """The tool names in each server's CURRENT manifest (native: the cached
    ``capability_manifest``; wrapper: its operations; local: the declared
    manifest; environment: synthesised by
    ``backend.mcp_client.tool_resolver.resolve_server_tools``). A
    missing server maps to an empty set. Rows are re-read
    (``populate_existing``) so a refresh committed elsewhere is seen."""
    out: dict[UUID, frozenset[str]] = {sid: frozenset() for sid in server_ids}
    if not server_ids:
        return out
    result = await db.execute(
        select(McpServer)
        .where(McpServer.id.in_(set(server_ids)))
        .execution_options(populate_existing=True)
    )
    for server in result.scalars().all():
        out[server.id] = frozenset(await resolve_server_tools(db, server))
    return out


async def load_rules_for_profiles(
    db: AsyncSession, profile_ids: Collection[UUID] | None = None
) -> dict[UUID, ProfileRules]:
    """``ProfileRules`` for each profile in *profile_ids* (every profile when
    ``None``) — three statements plus one manifest read per server named by
    a tool entry, whatever the number of profiles."""
    stmt = select(
        SecurityProfile.id,
        SecurityProfile.name,
        SecurityProfile.restrict_servers,
    )
    if profile_ids is not None:
        if not profile_ids:
            return {}
        stmt = stmt.where(SecurityProfile.id.in_(set(profile_ids)))
    rows = (await db.execute(stmt)).all()
    names = {pid: name for pid, name, _rs in rows}
    restrict = {pid: bool(rs) for pid, _n, rs in rows}
    if not names:
        return {}
    ids = set(names)

    server_allow: dict[UUID, set[UUID]] = {pid: set() for pid in ids}
    server_deny: dict[UUID, set[UUID]] = {pid: set() for pid in ids}
    for pid, server_id, effect in (
        await db.execute(
            select(
                SecurityProfileServer.profile_id,
                SecurityProfileServer.mcp_server_id,
                SecurityProfileServer.effect,
            ).where(SecurityProfileServer.profile_id.in_(ids))
        )
    ).all():
        (server_allow if effect == ProfileEffect.ALLOW else server_deny)[pid].add(server_id)

    tool_allow: dict[UUID, dict[UUID, set[str]]] = {pid: {} for pid in ids}
    tool_deny: dict[UUID, set[ToolRef]] = {pid: set() for pid in ids}
    tool_servers: set[UUID] = set()
    for pid, server_id, tool, effect in (
        await db.execute(
            select(
                SecurityProfileTool.profile_id,
                SecurityProfileTool.mcp_server_id,
                SecurityProfileTool.mcp_tool,
                SecurityProfileTool.effect,
            ).where(SecurityProfileTool.profile_id.in_(ids))
        )
    ).all():
        tool_servers.add(server_id)
        if effect == ProfileEffect.ALLOW:
            tool_allow[pid].setdefault(server_id, set()).add(tool)
        else:
            tool_deny[pid].add((server_id, tool))

    manifests = await current_manifest_names(db, tool_servers)
    return {
        pid: ProfileRules(
            profile_id=pid,
            profile_name=names[pid],
            # Explicit, never inferred from the allow rows.
            restrict_servers=restrict[pid],
            server_allow=frozenset(server_allow[pid]),
            server_deny=frozenset(server_deny[pid]),
            tool_allow={sid: frozenset(t) for sid, t in tool_allow[pid].items()},
            tool_deny=frozenset(tool_deny[pid]),
            manifests={
                sid: manifests.get(sid, frozenset())
                for sid in set(tool_allow[pid]) | {s for s, _ in tool_deny[pid]}
            },
        )
        for pid in ids
    }


async def load_profile_rules(db: AsyncSession, user_id: UUID) -> ProfileRules | None:
    """*user_id*'s security profile as ``ProfileRules``, or ``None`` when
    the user has no profile (nothing is narrowed)."""
    profile_id = await user_profile_id(db, user_id)
    if profile_id is None:
        return None
    return (await load_rules_for_profiles(db, [profile_id])).get(profile_id)


# ---------------------------------------------------------------------------
# Per-user tool views
# ---------------------------------------------------------------------------


async def per_user_tool_views(
    db: AsyncSession, user_id: UUID, server_ids: Collection[UUID]
) -> dict[UUID, frozenset[str]]:
    """``{mcp_server_id: tool names}`` for each of *user_id*'s tool views
    (``user_mcp_tool_views``) on a server in *server_ids* that is STILL a
    per-user static server (``native_mcp`` + ``static_api_key`` +
    ``per_user`` — the same predicate as
    ``backend.services.mcp_credentials.is_per_user_static_server``). A server
    with no view, or whose view no longer applies because the server changed
    shape, is absent. One statement."""
    if not server_ids:
        return {}
    result = await db.execute(
        select(UserMcpToolView.mcp_server_id, UserMcpToolView.tool_names)
        .join(McpServer, McpServer.id == UserMcpToolView.mcp_server_id)
        .where(
            UserMcpToolView.user_id == user_id,
            UserMcpToolView.mcp_server_id.in_(set(server_ids)),
            McpServer.kind == McpServerKind.NATIVE_MCP,
            McpServer.auth_type == McpAuthType.STATIC_API_KEY,
            McpServer.credential_scope == McpCredentialScope.PER_USER,
        )
    )
    return {server_id: frozenset(names or ()) for server_id, names in result.all()}


# ---------------------------------------------------------------------------
# Persona-attached servers
# ---------------------------------------------------------------------------


async def connected_persona_servers(
    db: AsyncSession, user_id: UUID
) -> list[tuple[UUID, list[str] | None]]:
    """``(mcp_server_id, tool_names)`` for every ``persona_servers`` row of a
    persona *user_id* is connected to and may use (enabled), on an ENABLED server. A
    server attached by two personas appears twice. One statement."""
    result = await db.execute(
        select(PersonaServer.mcp_server_id, PersonaServer.tool_names)
        .join(Persona, Persona.id == PersonaServer.persona_id)
        .join(McpServer, McpServer.id == PersonaServer.mcp_server_id)
        .where(
            persona_usable(),
            McpServer.enabled.is_(True),
            Persona.id.in_(connected_persona_ids(user_id)),
        )
    )
    return [(server_id, names) for server_id, names in result.all()]


async def connected_usable_persona(
    db: AsyncSession, user_id: UUID, persona_id: UUID
) -> Persona | None:
    """*persona_id* when *user_id* is connected to it (``user_personas``) and
    may use it (enabled), else ``None`` — the persona half of the
    tool-level gate. One statement."""
    result = await db.execute(
        select(Persona).where(
            Persona.id == persona_id,
            persona_usable(),
            Persona.id.in_(connected_persona_ids(user_id)),
        )
    )
    return result.scalar_one_or_none()


async def persona_server_rows(
    db: AsyncSession, persona_id: UUID
) -> list[tuple[UUID, list[str] | None]]:
    """``(mcp_server_id, tool_names)`` for each of *persona_id*'s
    ``persona_servers`` rows on an ENABLED server, oldest attachment first
    (``created_at``, the server id as the tie-break). Says nothing about
    whether the persona is usable — callers pair it with
    ``connected_usable_persona``. One statement."""
    result = await db.execute(
        select(PersonaServer.mcp_server_id, PersonaServer.tool_names)
        .join(McpServer, McpServer.id == PersonaServer.mcp_server_id)
        .where(PersonaServer.persona_id == persona_id, McpServer.enabled.is_(True))
        .order_by(PersonaServer.created_at, PersonaServer.mcp_server_id)
    )
    return [(server_id, names) for server_id, names in result.all()]


async def persona_server_rows_for(
    db: AsyncSession, persona_ids: Collection[UUID]
) -> dict[UUID, list[tuple[UUID, list[str] | None]]]:
    """``persona_server_rows`` for several personas at once — ``{persona_id:
    [(mcp_server_id, tool_names), ...]}``, enabled servers only, oldest
    attachment first. A persona with no row maps to ``[]``. One statement."""
    out: dict[UUID, list[tuple[UUID, list[str] | None]]] = {pid: [] for pid in persona_ids}
    if not persona_ids:
        return out
    result = await db.execute(
        select(PersonaServer.persona_id, PersonaServer.mcp_server_id, PersonaServer.tool_names)
        .join(McpServer, McpServer.id == PersonaServer.mcp_server_id)
        .where(PersonaServer.persona_id.in_(set(persona_ids)), McpServer.enabled.is_(True))
        .order_by(PersonaServer.created_at, PersonaServer.mcp_server_id)
    )
    for persona_id, server_id, names in result.all():
        out.setdefault(persona_id, []).append((server_id, names))
    return out


async def persona_offers_enabled_skill(
    db: AsyncSession, user_id: UUID, persona_id: UUID, skill_id: UUID
) -> bool:
    """Whether *persona_id* offers *skill_id* to *user_id* and the skill is
    enabled — the invoked-skill clause of the tool-level gate. A shared skill
    is offered through ``persona_skills``; a personal skill only
    by its home persona and only to its owner. Says nothing about the
    persona's own usability."""
    shared = await db.execute(
        select(PersonaSkill.id)
        .join(Skill, Skill.id == PersonaSkill.skill_id)
        .where(
            PersonaSkill.persona_id == persona_id,
            PersonaSkill.skill_id == skill_id,
            Skill.enabled.is_(True),
        )
    )
    if shared.scalar_one_or_none() is not None:
        return True
    personal = await db.execute(
        select(Skill.id).where(
            Skill.id == skill_id,
            Skill.owner_persona_id == persona_id,
            Skill.owner_user_id == user_id,
            Skill.enabled.is_(True),
        )
    )
    return personal.scalar_one_or_none() is not None
