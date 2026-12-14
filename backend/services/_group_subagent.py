"""Query helpers for the subagent tool-dispatch loop.

Private to ``backend/agents/groups/base.py`` — the module ``PersonaSubagent``
lives in, whose per-call tool wrapper (``_build_skill_tool``/
``_execute_skill_call``) is the safety chokepoint: ``check_skill_access``
(via ``backend.rbac.enforce``, already taking the caller's db session) and the
automation autonomy-ceiling gate run on EVERY tool call in the loop, on the
turn's own session. Every function here takes the CALLER's already-open
``db`` session and never opens one of its own — this loop runs mid-turn (or
mid-automation-run), and opening a second connection here would add a
connection per tool call and could observe a different (and possibly stale)
snapshot of the skill/server tables than the rest of the turn. Mirrors
``backend/services/_rbac_enforce.py``'s established shape for a different
domain.

No precedence/decision logic lives here — every function is a thin, literal
wrapper around one query, unchanged from what used to live inline in
``backend/agents/groups/base.py``. The safety chokepoint itself (RBAC check,
autonomy-ceiling check, attachment-token substitution, the dispatch branch,
audit/trace writes) stays there exactly as before; this module only stops
that file from having to import ``sqlalchemy``/``backend.db.models`` itself.

Do NOT add a function here that opens its own session (``async with
backend.services._session.session() as db: ...``) — that would be a
DIFFERENT connection from the one the tool-dispatch chokepoint is holding.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.personas import Persona, PersonaSkill
from backend.db.models.platform import SystemConfig
from backend.services._persona_scope import persona_usable
from backend.services.effective_access import connected_persona_ids

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_system_config(db: AsyncSession) -> SystemConfig | None:
    """Wraps the original ``run()``'s ``db.get(SystemConfig, 1)``."""
    return await db.get(SystemConfig, 1)


async def get_persona(db: AsyncSession, persona_id: UUID) -> Persona | None:
    return await db.get(Persona, persona_id)


async def get_skill(db: AsyncSession, skill_id: UUID) -> Skill | None:
    return await db.get(Skill, skill_id)


async def persona_offers_skill(
    db: AsyncSession, user_id: UUID, persona_id: UUID, skill: Skill
) -> bool:
    """Whether *persona_id* offers *skill* to *user_id* — the registration
    check of a persona-scoped run: a run is only ever built for
    a skill its persona actually offers. A shared skill is offered through
    ``persona_skills``; a personal skill only by its home
    persona and only to its owner."""
    if skill.owner_user_id is not None:
        return skill.owner_user_id == user_id and skill.owner_persona_id == persona_id
    result = await db.execute(
        select(PersonaSkill.id).where(
            PersonaSkill.persona_id == persona_id, PersonaSkill.skill_id == skill.id
        )
    )
    return result.scalar_one_or_none() is not None


async def get_mcp_server(db: AsyncSession, server_id: UUID) -> McpServer | None:
    """Wraps the original ``_get_server``/``_resolve``'s ``db.get(McpServer, ...)``."""
    return await db.get(McpServer, server_id)


async def get_local_mcp_server(db: AsyncSession, server_id: UUID) -> LocalMcpServer | None:
    """Wraps the original ``_execute_skill_call``'s local-dispatch sidecar lookup."""
    return await db.get(LocalMcpServer, server_id)


async def declared_tools_for_skill(db: AsyncSession, skill_id: UUID) -> list[SkillTool]:
    """Return *skill_id*'s ``skill_tools`` rows, oldest first.

    Deliberately a fresh query, not a cached/memoized read — called both when
    building the turn's tool set AND, again, inside the per-call chokepoint's
    declared-set gate, for the same reason ``check_skill_access`` is
    re-checked on every call rather than hoisted out of the loop: the
    declared set can change mid-turn.

    Returns ``[]`` for a skill with no declared rows — there is no legacy
    single-binding fallback (``Skill`` no longer carries any
    tool binding of its own, so ``skill_tools`` is the sole source). A skill
    with zero rows contributes zero registered pydantic-ai ``Tool``s in
    ``run()`` (see ``PersonaSubagent._declared_tools``).
    """
    result = await db.execute(
        select(SkillTool)
        .where(SkillTool.skill_id == skill_id)
        .order_by(SkillTool.created_at, SkillTool.id)
    )
    return list(result.scalars().all())


async def declaring_shared_skills(
    db: AsyncSession, user_id: UUID, mcp_server_id: UUID, mcp_tool: str
) -> list[Skill]:
    """Enabled skills that declare ``(mcp_server_id, mcp_tool)`` and are
    offered by a persona *user_id* is connected to and that is enabled — the
    strictest-classification basis for a PERSONAL skill's declared tool
    (the capability basis
    itself is the home persona's attached tools, checked per call in
    ``PersonaSubagent._check_dispatch_guards``).

    Backs ``_mutating_for_call``'s strictest-classification resolution for a
        personal skill's declared tool: the resolved value is the
        strictest across every row this returns that the owner can still
        reach.

    Never returns a personal skill (it has no ``persona_skills`` row).
    """
    result = await db.execute(
        select(Skill)
        .join(SkillTool, SkillTool.skill_id == Skill.id)
        .join(PersonaSkill, PersonaSkill.skill_id == Skill.id)
        .join(Persona, Persona.id == PersonaSkill.persona_id)
        .where(
            Persona.id.in_(connected_persona_ids(user_id)),
            persona_usable(),
            Skill.enabled.is_(True),
            SkillTool.mcp_server_id == mcp_server_id,
            SkillTool.mcp_tool == mcp_tool,
        )
        .distinct()
    )
    return list(result.scalars().all())
