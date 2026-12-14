"""Query helpers for the Supervisor's turn dispatch (re-keyed
onto personas).

Private to ``backend/agents/supervisor.py`` — the module ``Supervisor.run``
lives in. It runs the chat-policy guard, picks the answering persona (the
one live-selected persona, the invoked skill's offering persona, or the
closed-set-enum persona routing), all on the turn's own already-open
session. Every
function here takes the CALLER's ``db`` and never opens one of its own —
opening a second connection here would observe a different (and possibly
stale) snapshot of the persona/skill/model tables than the rest of the turn,
and this runs mid-turn on a session the caller owns. Mirrors
``backend/services/_rbac_enforce.py``'s established shape.

No decision logic lives here — every function is a thin wrapper around one
query. The routing and policy logic stays in ``supervisor.py``; this
module only stops that file from having to import
``sqlalchemy``/``backend.db.models`` itself.

Do NOT add a function here that opens its own session — that would be a
DIFFERENT connection from the one the turn is holding.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import func, or_, select

from backend.db.models.configuration import Skill
from backend.db.models.conversations import ConversationPersona
from backend.db.models.personas import Persona, PersonaSkill
from backend.db.models.platform import SystemConfig
from backend.services._persona_scope import persona_usable
from backend.services.effective_access import connected_persona_ids

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def get_system_config(db: AsyncSession) -> SystemConfig | None:
    """Wraps the original ``run()``'s ``db.get(SystemConfig, 1)``."""
    return await db.get(SystemConfig, 1)


async def get_skill(db: AsyncSession, skill_id: UUID) -> Skill | None:
    """The invoked skill's row — read only to resolve its model override
    for a step-limit summary."""
    return await db.get(Skill, skill_id)


async def live_selection(db: AsyncSession, conversation_id: UUID, user_id: UUID) -> list[Persona]:
    """The conversation's selected personas that still count, in selection
    order (``ConversationPersona.position`` — the only column recording it).

    A selected persona drops out when *user_id* is no longer connected to
    it (``user_personas``) or it is disabled (``personas.enabled``) — the
    domain model's "if a selected persona is later
    disconnected from the user or disabled, it drops out of the set". An
    empty result means the conversation has nothing to route to.
    """
    result = await db.execute(
        select(Persona)
        .join(ConversationPersona, ConversationPersona.persona_id == Persona.id)
        .where(
            ConversationPersona.conversation_id == conversation_id,
            persona_usable(),
            Persona.id.in_(connected_persona_ids(user_id)),
        )
        .order_by(ConversationPersona.position)
    )
    return list(result.scalars().all())


async def has_selection(db: AsyncSession, conversation_id: UUID) -> bool:
    """Whether *conversation_id* has any ``conversation_personas`` row —
    distinguishes "never selected" from "every selected persona dropped
    out" for the ``persona_required`` copy."""
    result = await db.execute(
        select(ConversationPersona.id)
        .where(ConversationPersona.conversation_id == conversation_id)
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def offers_for_personas(
    db: AsyncSession, user_id: UUID, persona_ids: list[UUID], *, skill_id: UUID | None = None
) -> list[tuple[Skill, Persona]]:
    """``(skill, persona)`` for every enabled skill the personas in
    *persona_ids* offer to *user_id*, in the order of *persona_ids* and then
    attachment order within each persona (``PersonaSkill.created_at``,
    ``Skill.name`` as the tie-break; a personal skill sorts by its own
    ``created_at``). Shared skills come from ``persona_skills``; *user_id*'s
    OWN personal skills from their home persona
    (``skills.owner_persona_id``) — another user's never.

    The caller passes the LIVE selection (``live_selection``), so the
    connection and persona-enabled halves of the access predicate are
    already applied; this adds the skill half. *skill_id* narrows the
    result to one skill — "which selected persona offers the skill the
    employee invoked" (``Supervisor.run``; ``chat_turn``'s pre-check).
    """
    if not persona_ids:
        return []
    stmt = (
        select(Skill, Persona)
        .outerjoin(PersonaSkill, PersonaSkill.skill_id == Skill.id)
        .join(Persona, Persona.id == func.coalesce(PersonaSkill.persona_id, Skill.owner_persona_id))
        .where(
            Persona.id.in_(persona_ids),
            Skill.enabled.is_(True),
            or_(Skill.owner_user_id.is_(None), Skill.owner_user_id == user_id),
        )
        .order_by(func.coalesce(PersonaSkill.created_at, Skill.created_at), Skill.name, Skill.id)
    )
    if skill_id is not None:
        stmt = stmt.where(Skill.id == skill_id)
    rows = [(row[0], row[1]) for row in (await db.execute(stmt)).all()]
    rank = {pid: i for i, pid in enumerate(persona_ids)}
    # Stable sort: attachment order is kept within each persona.
    rows.sort(key=lambda r: rank[r[1].id])
    return rows
