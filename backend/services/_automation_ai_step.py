"""Query helpers for the ai_step Source dispatch.

Private to ``backend/automations/ai_step_dispatch.py`` — mirrors the
established shape of ``backend/services/_supervisor.py`` /
``backend/services/_group_subagent.py`` (each caller module gets its own
thin, literal wrapper module rather than importing another module's
"private" one, even where the underlying query is a duplicate one-liner —
see those two modules' own ``get_system_config`` for the precedent). Every
function here takes the CALLER's already-open ``db`` session and never
opens one of its own — the ai_step dispatch runs mid-automation-run on a
session the runner owns.

No decision logic lives here — thin wrappers only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import Row, select

from backend.db.models.configuration import Skill
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaSkill
from backend.db.models.platform import SystemConfig
from backend.services._persona_scope import first_usable_persona as _first_usable_persona
from backend.services.effective_access import connected_persona_ids, effective_flags

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_system_config(db: AsyncSession) -> SystemConfig | None:
    """Wraps ``db.get(SystemConfig, 1)`` — same singleton row every other
    caller reads."""
    return await db.get(SystemConfig, 1)


async def get_skill_by_id(db: AsyncSession, skill_id: UUID) -> Skill | None:
    """Resolve a ``library_skill`` ai_step's ``source_skill_id``."""
    return await db.get(Skill, skill_id)


async def get_skill_enabled(db: AsyncSession, skill_id: UUID) -> bool | None:
    """Fresh, identity-map-bypassing read of a skill's ``enabled`` flag.

    A plain column-scalar ``SELECT``, never ``skill.enabled`` off an
    already-loaded ``db.get()`` object:
    ``db.get()`` short-circuits on the session's IDENTITY MAP, and the
    scheduler opens ONE session (``expire_on_commit=False``) per batch of
    due automations, so a skill loaded early in a batch would keep
    reading ``enabled=True`` after an admin disables it mid-batch. A
    column ``SELECT`` always re-queries (under the default READ COMMITTED
    isolation, each statement gets its own snapshot). Returns ``None`` if
    the skill no longer exists.
    """
    result = await db.execute(select(Skill.enabled).where(Skill.id == skill_id))
    return result.scalar_one_or_none()


async def connected_personas_offering_skill(
    db: AsyncSession, user_id: UUID, skill_id: UUID
) -> list[Row[tuple[UUID, str, bool]]]:
    """``(id, name, enabled)`` for every persona *user_id* is connected to
     that offers *skill_id*, enabled or not, in picker order
     (``Persona.created_at, Persona.id``) — the pinned-skill gate's input.
    ``enabled`` is the persona's own flag
    read as a column scalar so it is fresh on a long-lived
     scheduler session (see ``get_skill_enabled``). A PERSONAL skill
     is offered by its home persona to its owner only — another
     user's returns no row."""
    shared = (
        select(Persona.id, Persona.name, Persona.enabled, Persona.created_at)
        .join(PersonaSkill, PersonaSkill.persona_id == Persona.id)
        .where(Persona.id.in_(connected_persona_ids(user_id)), PersonaSkill.skill_id == skill_id)
    )
    personal = (
        select(Persona.id, Persona.name, Persona.enabled, Persona.created_at)
        .join(Skill, Skill.owner_persona_id == Persona.id)
        .where(
            Persona.id.in_(connected_persona_ids(user_id)),
            Skill.id == skill_id,
            Skill.owner_user_id == user_id,
        )
    )
    union = shared.union(personal).subquery()
    result = await db.execute(
        select(union.c.id, union.c.name, union.c.enabled).order_by(union.c.created_at, union.c.id)
    )
    return list(result.all())


async def get_persona(db: AsyncSession, persona_id: UUID) -> Persona | None:
    """An AI step's run persona — its name labels the
    step's result, its model resolves the step-limit summary's model."""
    return await db.get(Persona, persona_id)


async def get_persona_enabled(db: AsyncSession, persona_id: UUID) -> bool | None:
    """Fresh column read of a persona's ``enabled`` flag (see
    ``get_skill_enabled`` for why never off a loaded object). ``None`` when
    the persona no longer exists."""
    result = await db.execute(select(Persona.enabled).where(Persona.id == persona_id))
    return result.scalar_one_or_none()


async def first_usable_persona(db: AsyncSession, user_id: UUID) -> tuple[UUID, str] | None:
    """The persona a ``free_prompt`` step of *user_id*'s own automation runs
    as — ``_persona_scope.first_usable_persona``:
    their first connected, usable persona in picker order, fresh."""
    return await _first_usable_persona(db, user_id)


async def owner_detail_level(db: AsyncSession, owner_id: UUID) -> str | None:
    """The OWNER's effective answer detail level (their own, else their top group's; None =
    not set) - what a step's answering prompts carry, resolved once per step. None too for an
    owner who no longer exists (the step's own gates refuse that)."""
    # A fresh read, not `db.get`: the session's identity map may hold a row loaded before an
    # admin changed the level, and a later step of the run must see the change.
    owner = (
        await db.execute(
            select(User).where(User.id == owner_id).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if owner is None:
        return None
    return (await effective_flags(db, owner)).detail_level
