"""Read-only lookups the employee-chat WebSocket turn loop needs.

``backend/api/chat.py`` is the most delicate file in the product: its turn
loop deliberately still holds one ``AsyncSession`` for the whole turn (via
the service seam) because ``Supervisor.run``, ``backend/conversations/
persistence.py`` and ``backend/oauth/consent.py`` — all later service-layer slices —
take a ``db`` parameter today. What COULD move out cleanly is the handful of
small configuration/identity reads the turn loop wrote inline; they live
here so ``chat.py`` imports no SQLAlchemy and no models.

Each function opens its own short-lived session and reads committed state
(``system_config`` / ``llm_models`` / ``tenant_config`` / ``roles``) that the
chat turn never writes, so moving these reads off the turn's held session
changes no observable behavior — the default transaction isolation is READ
COMMITTED either way. Cost: up to two extra pool checkouts per turn
(role-name resolve + detailed-view gate), an accepted cost.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.constants import (
    DEFAULT_CHAT_MAX_PERSONAS_PER_TURN,
    DEFAULT_CHAT_USER_RUNNING_TURNS_LIMIT,
)
from backend.db.constants import DetailedViewMode
from backend.db.models.platform import SystemConfig
from backend.db.models.tenant import TenantConfig
from backend.rbac.enforce import get_connected_personas
from backend.services import _supervisor, model_settings
from backend.services._session import session
from backend.services.environment_sessions import personas_attaching_file_tools


async def get_answering_modalities(
    user_id: UUID,
    *,
    conversation_id: UUID | None,
    persona_ids: list[UUID],
    skill_id: UUID | None,
) -> list[str] | None:
    """The modalities the models that may ANSWER this turn declare, unioned
    (a persona answers its own turns, so
    the attachment gate checks persona models, no longer the Supervisor's).

    Candidates: the conversation's live selection (*conversation_id* given)
    or the first turn's *persona_ids* the user may use; with *skill_id*,
    only the candidates offering that enabled skill, each on the skill's
    model override when set. A candidate's model is the first enabled model of its list
    (the override's when it has one, else the persona's). ``None`` when the gate cannot apply (no
    candidate with a model) — the turn proceeds and fails later, as before.
    The gate refuses only when NO candidate model declares a modality; the
    run that answers re-checks its own model (``PersonaSubagent.run``)."""
    async with session() as db:
        if conversation_id is not None:
            personas = await _supervisor.live_selection(db, conversation_id, user_id)
        else:
            usable = {p.id: p for p in await get_connected_personas(user_id, db)}
            personas = [usable[pid] for pid in persona_ids if pid in usable]
        # A candidate's model is the first enabled model of its
        # expanded list — the skill's own list when it has one, else the
        # persona's (``model_settings.first_usable_model``).
        modalities: set[str] = set()
        if skill_id is not None:
            offering = await _supervisor.offers_for_personas(
                db, user_id, [p.id for p in personas], skill_id=skill_id
            )
            owner_sets = [
                [
                    model_settings.SettingOwner.skill(skill.id),
                    model_settings.SettingOwner.persona(persona.id),
                ]
                for skill, persona in offering
            ]
        else:
            owner_sets = [[model_settings.SettingOwner.persona(p.id)] for p in personas]
        found_model = False
        for owners in owner_sets:
            first = await model_settings.first_usable_model(db, owners)
            if first is not None:
                found_model = True
                modalities.update(first.modalities)
        # ``None`` when the gate cannot apply (no candidate with a usable
        # model) — the turn proceeds and fails later, as before.
        return sorted(modalities) if found_model else None


async def conversation_files_allowed(
    user_id: UUID, *, conversation_id: UUID | None, persona_ids: list[UUID]
) -> bool:
    """Whether this turn may carry sandbox-only files and see the
    conversation's earlier attachments: at least one candidate persona — the conversation's live
    selection (*conversation_id* given) or the first turn's *persona_ids* the user may
    use — attaches an enabled execution environment or an enabled service (a
    tool that can take the files). The server decides;
    the client's ``accepts_sandbox_files`` only mirrors it."""
    async with session() as db:
        if conversation_id is not None:
            personas = await _supervisor.live_selection(db, conversation_id, user_id)
        else:
            usable = {p.id: p for p in await get_connected_personas(user_id, db)}
            personas = [usable[pid] for pid in persona_ids if pid in usable]
        return bool(await personas_attaching_file_tools(db, user_id, [p.id for p in personas]))


async def get_detailed_view_mode() -> str:
    """Return ``tenant_config.detailed_view_mode``, or ``DEFAULT_OFF`` if the
    tenant row doesn't exist (pre-seed deployments) — the original fallback."""
    async with session() as db:
        result = await db.execute(select(TenantConfig).limit(1))
        cfg = result.scalar_one_or_none()
        return cfg.detailed_view_mode if cfg else DetailedViewMode.DEFAULT_OFF


async def get_chat_max_personas_per_turn(db: AsyncSession) -> int:
    """``system_config.chat_max_personas_per_turn``: the most personas that may answer one
    chat turn (1 = chaining off). The default when the singleton row is missing. Read through
    the turn's own ``db``: a turn holds one pooled connection, and a read that opened a second
    session beside it would hold two."""
    value = (
        await db.execute(select(SystemConfig.chat_max_personas_per_turn).limit(1))
    ).scalar_one_or_none()
    return value if value is not None else DEFAULT_CHAT_MAX_PERSONAS_PER_TURN


async def get_user_running_turns_limit() -> int:
    """``system_config.chat_user_running_turns_limit``: how many chat turns one user may have
    running at once. The default
    when the singleton row is missing (a test that did not seed it)."""
    async with session() as db:
        value = (
            await db.execute(select(SystemConfig.chat_user_running_turns_limit).limit(1))
        ).scalar_one_or_none()
        return value if value is not None else DEFAULT_CHAT_USER_RUNNING_TURNS_LIMIT
