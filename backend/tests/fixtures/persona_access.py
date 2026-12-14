"""Test helpers for the persona-connection access model.

A user reaches a skill only through a persona they are connected to
(``user_personas``) that offers it (``persona_skills``), filtered by their
security profile. There are no skill groups: a persona carries its own
model and ``enabled`` flag. A PERSONAL skill is the exception to
"offers it": it has no ``persona_skills`` row and lives on its home persona
(``make_personal_skill``).
Everything here runs on the caller's own session and only ``flush``es, so
it lands in the test's rolled-back transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.configuration import Skill
from backend.db.models.conversations import Conversation, ConversationPersona
from backend.db.models.model_settings import PersonaModelEntry
from backend.db.models.personas import (
    Persona,
    PersonaAutomation,
    PersonaServer,
    PersonaSkill,
    UserPersona,
)
from backend.db.models.providers import LlmModel, LlmProvider


async def any_model_id(db: AsyncSession) -> UUID:
    """Some ``llm_models`` id the test already created — for a persona the
    test does not care about the model of."""
    model_id = (await db.execute(select(LlmModel.id).limit(1))).scalar_one_or_none()
    assert model_id is not None, "create an llm_models row before a persona"
    return model_id


async def ensure_model_id(db: AsyncSession) -> UUID:
    """Some ``llm_models`` id — an existing one, else a fresh provider +
    model (no credential), for a test that needs a persona but never calls
    a model."""
    model_id = (await db.execute(select(LlmModel.id).limit(1))).scalar_one_or_none()
    if model_id is not None:
        return model_id
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"persona-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier="persona-model", display_name="Persona Model"
    )
    db.add(model)
    await db.flush()
    return model.id


async def make_persona(
    db: AsyncSession,
    *,
    model_id: UUID | None = None,
    name: str | None = None,
    enabled: bool = True,
    backup_model_id: UUID | None = None,
    prompt: str = "",
    description: str | None = None,
    icon_url: str | None = None,
) -> Persona:
    """A persona, flushed, with its model list: *model_id*
    (defaults to any existing model) as entry 1 and, when given,
    *backup_model_id* as entry 2."""
    persona = Persona(
        name=name or f"persona-{uuid.uuid4().hex[:12]}",
        enabled=enabled,
        prompt=prompt,
        description=description,
        icon_url=icon_url,
    )
    db.add(persona)
    await db.flush()
    first = model_id if model_id is not None else await any_model_id(db)
    await set_persona_models(
        db, persona.id, first, *([backup_model_id] if backup_model_id is not None else [])
    )
    return persona


async def persona_model_id(db: AsyncSession, persona_id: UUID) -> UUID | None:
    """The model of *persona_id*'s first list entry (what the
    ``personas.model_id`` column was) — ``None`` for an empty list or a chain
    first."""
    return (
        await db.execute(
            select(PersonaModelEntry.model_id)
            .where(PersonaModelEntry.persona_id == persona_id)
            .order_by(PersonaModelEntry.position)
            .limit(1)
        )
    ).scalar_one_or_none()


async def set_persona_models(
    db: AsyncSession, persona_id: UUID, *entries: UUID | tuple[str, UUID]
) -> None:
    """Replace *persona_id*'s WHOLE model list: each entry a
    model id, or ``("chain", chain_id)``; entry 1 is the first choice.
    Flushed, rows written directly."""
    await db.execute(delete(PersonaModelEntry).where(PersonaModelEntry.persona_id == persona_id))
    for position, entry in enumerate(entries):
        if isinstance(entry, tuple):
            db.add(PersonaModelEntry(persona_id=persona_id, position=position, chain_id=entry[1]))
        else:
            db.add(PersonaModelEntry(persona_id=persona_id, position=position, model_id=entry))
    await db.flush()


async def set_persona_backups(
    db: AsyncSession, persona_id: UUID, entries: list[UUID | tuple[str, UUID]]
) -> None:
    """Replace everything AFTER *persona_id*'s first choice:
    the persona's entry 1 stays, *entries* follow it — each a model id,
    or ``("chain", chain_id)``. Flushed, rows written directly."""
    first = (
        await db.execute(
            select(PersonaModelEntry.model_id, PersonaModelEntry.chain_id)
            .where(PersonaModelEntry.persona_id == persona_id)
            .order_by(PersonaModelEntry.position)
            .limit(1)
        )
    ).first()
    head: list[UUID | tuple[str, UUID]] = []
    if first is not None:
        head = [first.model_id if first.model_id is not None else ("chain", first.chain_id)]
    await set_persona_models(db, persona_id, *head, *entries)


async def make_home_persona(
    db: AsyncSession, user_id: UUID, *, model_id: UUID | None = None
) -> Persona:
    """A persona *user_id* is connected to — the home persona their personal
    skills (``make_personal_skill`` / ``own_skill``) live on."""
    persona = await make_persona(db, model_id=model_id)
    await connect(db, user_id, persona.id)
    return persona


async def own_automation_persona_id(db: AsyncSession, user_id: UUID) -> UUID:
    """The persona an employee's own automation can be created on:
    *user_id*'s first connected, enabled persona, else a fresh one
    they are connected to."""
    existing = (
        await db.execute(
            select(Persona.id)
            .join(UserPersona, UserPersona.persona_id == Persona.id)
            .where(UserPersona.user_id == user_id, Persona.enabled.is_(True))
            .order_by(Persona.created_at, Persona.id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    persona = Persona(name=f"persona-{uuid.uuid4().hex[:12]}", prompt="")
    db.add(persona)
    await db.flush()
    await connect(db, user_id, persona.id)
    return persona.id


async def own_skill(db: AsyncSession, skill: Skill, user_id: UUID, persona_id: UUID) -> Skill:
    """Turn the already-flushed *skill* into *user_id*'s PERSONAL skill on
    home persona *persona_id*."""
    skill.owner_user_id = user_id
    skill.owner_persona_id = persona_id
    await db.flush()
    return skill


async def make_personal_skill(
    db: AsyncSession,
    user_id: UUID,
    persona_id: UUID,
    *,
    name: str | None = None,
    display_name: str = "Personal skill",
    description: str | None = None,
    enabled: bool = True,
) -> Skill:
    """A PERSONAL skill owned by *user_id* on home persona
    *persona_id*, flushed — no ``persona_skills`` row, no connection made."""
    skill = Skill(
        name=name or f"p-{user_id.hex[:8]}-{uuid.uuid4().hex[:8]}",
        display_name=display_name,
        description=description,
        enabled=enabled,
        owner_user_id=user_id,
        owner_persona_id=persona_id,
    )
    db.add(skill)
    await db.flush()
    return skill


async def offer_skill(db: AsyncSession, persona_id: UUID, skill_id: UUID) -> None:
    """Attach *skill_id* to *persona_id* (idempotent)."""
    existing = (
        await db.execute(
            select(PersonaSkill.id).where(
                PersonaSkill.persona_id == persona_id, PersonaSkill.skill_id == skill_id
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(PersonaSkill(persona_id=persona_id, skill_id=skill_id))
        await db.flush()


async def attach_server(
    db: AsyncSession,
    persona_id: UUID,
    server_id: UUID,
    tool_names: list[str] | None = None,
) -> None:
    """Attach MCP server *server_id* to *persona_id* (``persona_servers``)
    — ``tool_names`` None = every tool the manifest publishes,
    a list = exactly those. Replaces an existing attachment."""
    existing = await db.get(PersonaServer, (persona_id, server_id))
    if existing is None:
        db.add(PersonaServer(persona_id=persona_id, mcp_server_id=server_id, tool_names=tool_names))
    else:
        existing.tool_names = tool_names
    await db.flush()


async def offer_automation(db: AsyncSession, persona_id: UUID, automation_id: UUID) -> None:
    """Attach blueprint *automation_id* to *persona_id* (idempotent) — the
    governing link for automations."""
    existing = (
        await db.execute(
            select(PersonaAutomation.id).where(
                PersonaAutomation.persona_id == persona_id,
                PersonaAutomation.automation_id == automation_id,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(PersonaAutomation(persona_id=persona_id, automation_id=automation_id))
        await db.flush()


async def offer_blueprint(
    db: AsyncSession,
    automation_id: UUID,
    *user_ids: UUID,
    persona_id: UUID | None = None,
) -> Persona:
    """Offer admin blueprint *automation_id* through *persona_id* (a fresh
    shared persona when omitted) and connect every one of *user_ids* to it
    — what a user needs to see and enable the blueprint, and to keep its
    instance running. Returns the persona."""
    if persona_id is None:
        persona = await make_persona(db, model_id=await ensure_model_id(db))
    else:
        persona = await db.get(Persona, persona_id)
        assert persona is not None, f"persona {persona_id} does not exist"
    await offer_automation(db, persona.id, automation_id)
    for user_id in user_ids:
        await connect(db, user_id, persona.id)
    return persona


async def connect(db: AsyncSession, user_id: UUID, persona_id: UUID) -> None:
    """Connect *user_id* to *persona_id* (idempotent)."""
    existing = (
        await db.execute(
            select(UserPersona.id).where(
                UserPersona.user_id == user_id, UserPersona.persona_id == persona_id
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        db.add(UserPersona(user_id=user_id, persona_id=persona_id))
        await db.flush()


async def grant_via_persona(
    db: AsyncSession,
    *,
    user_id: UUID,
    skill_id: UUID | None = None,
    skill_ids: list[UUID] | None = None,
    persona_id: UUID | None = None,
    model_id: UUID | None = None,
) -> Persona:
    """The equivalent of a legacy role GRANT: offer *skill_id* (and/or
    every id in *skill_ids*) via *persona_id* — a fresh shared persona when
    omitted, on *model_id* (default: any model) — and connect *user_id* to
    it. Returns the persona."""
    if persona_id is None:
        persona = await make_persona(db, model_id=model_id)
    else:
        persona = await db.get(Persona, persona_id)
        assert persona is not None, f"persona {persona_id} does not exist"
    for sid in [*([skill_id] if skill_id is not None else []), *(skill_ids or [])]:
        await offer_skill(db, persona.id, sid)
    await connect(db, user_id, persona.id)
    return persona


async def conversation_selecting(
    db: AsyncSession, user_id: UUID, *persona_ids: UUID
) -> Conversation:
    """A conversation owned by *user_id* whose persona selection is
    *persona_ids*, in that order — what a first chat frame persists."""
    conversation = Conversation(user_id=user_id)
    db.add(conversation)
    await db.flush()
    for position, pid in enumerate(persona_ids):
        db.add(
            ConversationPersona(conversation_id=conversation.id, persona_id=pid, position=position)
        )
    await db.flush()
    return conversation


@contextmanager
def patch_selection(persona: Any, skill: Any | None = None) -> Iterator[None]:
    """For ``Supervisor.run`` tests that mock the database: the
    conversation's live selection is *persona* alone, offering *skill*
    (defaults to *persona* itself, for a fake that stands in for both)."""
    offer = (skill if skill is not None else persona, persona)
    with (
        patch(
            "backend.agents.supervisor._supervisor.live_selection",
            new=AsyncMock(return_value=[persona]),
        ),
        patch(
            "backend.agents.supervisor._supervisor.offers_for_personas",
            new=AsyncMock(return_value=[offer]),
        ),
    ):
        yield


async def ask_never(db: AsyncSession) -> None:
    """Set the workspace "Ask before a tool runs" to ``never``. A
    test whose turn calls write or unclassified tools to exercise something else
    (a Stop mid-call, a resume) opts out of the card this way; the default
    (``write_tools``) would pause its turn on the first one."""
    from sqlalchemy import text

    await db.execute(
        text(
            "INSERT INTO system_config (id, platform_version, ask_before_tool) "
            "VALUES (1, 'test', 'never') "
            "ON CONFLICT (id) DO UPDATE SET ask_before_tool = 'never'"
        )
    )
