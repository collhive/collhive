"""SQL building blocks for "which personas may this user use" and "which
skills are personal" (re-keyed).

Private, db-layer helpers shared by the access chokepoint
(``_rbac_enforce``), the Supervisor's persona queries (``_supervisor``), the
subagent's dispatch queries (``_group_subagent``) and the admin/employee
services — one definition, so the predicates the gate, the listings and the
router apply can never drift apart. Nothing here opens a session.

- A persona is **usable** when it is enabled. Being connected
  (``user_personas``) is a separate join each caller makes. (The
  per-employee private persona and its "owner only" term were retired.)
- A skill is **personal** when ``skills.owner_user_id`` is set (always
  together with ``skills.owner_persona_id``, its home persona — a CHECK
  enforces both-or-neither). A personal skill never has a ``persona_skills``
  row, so no reader of ``persona_skills`` can leak one; each path that
  should see the caller's own personal skills adds them deliberately
  (``personal_offers_for``). Personal skills stay hidden from every admin
  skill surface.
- A blueprint is **offered to** a user when a persona they are connected to,
  and that is usable by them, offers it (``persona_automations``) — the
  governing link for automations, the twin of ``persona_skills`` for skills.
  The employee blueprint listing, the enable check and the
  run-time gate on an existing instance all read this one predicate.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import select

from backend.db.models.configuration import Skill
from backend.db.models.personas import Persona, PersonaAutomation, PersonaSkill
from backend.services.effective_access import connected_persona_ids

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Select
    from sqlalchemy.ext.asyncio import AsyncSession


def persona_usable() -> ColumnElement[bool]:
    """An enabled persona."""
    return Persona.enabled.is_(True)


def blueprints_offered_to(user_id: UUID) -> Select:
    """``SELECT automation_id`` of every blueprint offered by an enabled
    persona *user_id* is connected to. Use it as an ``IN``
    subquery."""
    return (
        select(PersonaAutomation.automation_id)
        .join(Persona, Persona.id == PersonaAutomation.persona_id)
        .where(persona_usable(), Persona.id.in_(connected_persona_ids(user_id)))
    )


def personal_skill_ids() -> Select:
    """``SELECT id`` of every personal skill (any owner)."""
    return select(Skill.id).where(Skill.owner_user_id.is_not(None))


def skill_is_shared() -> ColumnElement[bool]:
    """``Skill`` is not personal — the admin library's filter (personal
    skills are hidden from admins)."""
    return Skill.owner_user_id.is_(None)


async def personal_skill_owners(db: AsyncSession, skill_ids: Collection[UUID]) -> dict[UUID, UUID]:
    """``{skill_id: owner_user_id}`` for every skill in *skill_ids* that is
    personal; a shared skill is absent."""
    if not skill_ids:
        return {}
    result = await db.execute(
        select(Skill.id, Skill.owner_user_id).where(
            Skill.owner_user_id.is_not(None), Skill.id.in_(set(skill_ids))
        )
    )
    return {skill_id: owner for skill_id, owner in result.all()}


async def is_personal_skill(db: AsyncSession, skill_id: UUID) -> bool:
    return skill_id in await personal_skill_owners(db, [skill_id])


async def blueprint_run_persona(
    db: AsyncSession, blueprint_id: UUID, user_id: UUID
) -> tuple[UUID, str] | None:
    """``(id, name)`` of the persona an instance of *blueprint_id* owned by
    *user_id* runs under (every admin blueprint): the FIRST persona, in the owner's picker order
    (``Persona.created_at, Persona.id`` — the order ``GET /api/personas``
    lists them), that offers the blueprint (``persona_automations``) among
    those *user_id* is connected to and may use — the listing's own
    predicate (``blueprints_offered_to``). ``None`` when no such persona
    exists (the owner no longer reaches the blueprint). Columns only, so it
    is fresh on a long-lived scheduler session. One blueprint's form of
    ``blueprint_run_personas``."""
    return (await blueprint_run_personas(db, [blueprint_id], user_id)).get(blueprint_id)


async def blueprint_run_personas(
    db: AsyncSession, blueprint_ids: Collection[UUID], user_id: UUID
) -> dict[UUID, tuple[UUID, str]]:
    """``blueprint_run_persona`` for many blueprints in one statement — a
    blueprint *user_id* reaches through no persona is absent."""
    if not blueprint_ids:
        return {}
    result = await db.execute(
        select(PersonaAutomation.automation_id, Persona.id, Persona.name)
        .join(PersonaAutomation, PersonaAutomation.persona_id == Persona.id)
        .where(
            PersonaAutomation.automation_id.in_(set(blueprint_ids)),
            persona_usable(),
            Persona.id.in_(connected_persona_ids(user_id)),
        )
        .order_by(PersonaAutomation.automation_id, Persona.created_at, Persona.id)
    )
    out: dict[UUID, tuple[UUID, str]] = {}
    for blueprint_id, persona_id, name in result.all():
        out.setdefault(blueprint_id, (persona_id, name))
    return out


async def first_usable_persona(db: AsyncSession, user_id: UUID) -> tuple[UUID, str] | None:
    """``(id, name)`` of the first persona, in *user_id*'s picker order,
    that they are connected to and may use — the persona a ``free_prompt``
    step of their OWN automation runs as (an
    employee-composed step runs as a persona like every other; a
    ``free_prompt`` step names no skill to pick one by). ``None`` when they
    reach no persona at all. Columns only (fresh on a scheduler session)."""
    result = await db.execute(
        select(Persona.id, Persona.name)
        .where(persona_usable(), Persona.id.in_(connected_persona_ids(user_id)))
        .order_by(Persona.created_at, Persona.id)
        .limit(1)
    )
    row = result.first()
    return (row.id, row.name) if row is not None else None


async def first_offering_personas(
    db: AsyncSession, user_id: UUID, skill_ids: Collection[UUID]
) -> dict[UUID, tuple[UUID, str]]:
    """``{skill_id: (persona_id, name)}`` — for each skill in *skill_ids*,
    the first persona, in *user_id*'s picker order, that they are connected
    to, may use and that offers it: the persona a ``library_skill`` step of
    their OWN automation runs as (``ai_step_dispatch.run_library_skill_step``'s
    pick). For a PERSONAL skill that is its home
    persona, and only for its owner. A skill no
    such persona offers is absent. Two statements."""
    if not skill_ids:
        return {}
    result = await db.execute(
        select(PersonaSkill.skill_id, Persona.id, Persona.name)
        .join(Persona, Persona.id == PersonaSkill.persona_id)
        .where(
            PersonaSkill.skill_id.in_(set(skill_ids)),
            persona_usable(),
            Persona.id.in_(connected_persona_ids(user_id)),
        )
        .order_by(PersonaSkill.skill_id, Persona.created_at, Persona.id)
    )
    out: dict[UUID, tuple[UUID, str]] = {}
    for skill_id, persona_id, name in result.all():
        out.setdefault(skill_id, (persona_id, name))
    personal = await db.execute(
        select(Skill.id, Persona.id, Persona.name)
        .join(Persona, Persona.id == Skill.owner_persona_id)
        .where(
            Skill.id.in_(set(skill_ids)),
            Skill.owner_user_id == user_id,
            persona_usable(),
            Persona.id.in_(connected_persona_ids(user_id)),
        )
    )
    for skill_id, persona_id, name in personal.all():
        out.setdefault(skill_id, (persona_id, name))
    return out


async def persona_reach(
    db: AsyncSession, user_id: UUID, persona_ids: Collection[UUID]
) -> dict[UUID, tuple[str, bool]]:
    """``{persona_id: (name, reachable)}`` for each persona in *persona_ids*
    that exists — *reachable* is "*user_id* is connected to it and it is
    enabled" (``persona_usable``), the one rule an employee's own automation
    answers to (dormant when false). One statement, columns only
    (fresh on a long-lived scheduler session). A persona that no longer
    exists is absent."""
    if not persona_ids:
        return {}
    connected = Persona.id.in_(connected_persona_ids(user_id))
    result = await db.execute(
        select(Persona.id, Persona.name, Persona.enabled, connected).where(
            Persona.id.in_(set(persona_ids))
        )
    )
    return {pid: (name, bool(enabled) and bool(conn)) for pid, name, enabled, conn in result.all()}


async def own_automation_skill_offered(
    db: AsyncSession, persona_id: UUID, skill_ids: Collection[UUID]
) -> set[UUID]:
    """The subset of *skill_ids* that *persona_id* offers through
    ``persona_skills`` — the shared half of what an own automation's skill
    step may use. A personal skill never has a
    ``persona_skills`` row, so it is never in the result."""
    if not skill_ids:
        return set()
    result = await db.execute(
        select(PersonaSkill.skill_id).where(
            PersonaSkill.persona_id == persona_id, PersonaSkill.skill_id.in_(set(skill_ids))
        )
    )
    return set(result.scalars().all())
