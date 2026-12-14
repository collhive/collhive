"""Conversation persona-selection helpers.

Private, db-taking (shape) — mirrors
``backend/services/_conversations_persistence.py``'s docstring exactly: every
function here takes the CALLER's already-open ``db`` session and never opens
one of its own. ``backend/api/chat.py`` holds ONE session across the whole
chat turn and these helpers must land in that same transaction — a function
here that opened its own session would silently write the selection on a
DIFFERENT connection from the one the turn's ``conversation_created`` frame
and first-turn persistence use.

Two responsibilities, kept separate:

  * ``resolve_validated_persona_selection`` — read-only. Validates a list of
    persona ids against the SAME rule ``GET /api/personas`` applies:
    a persona is selectable only when the caller is
    CONNECTED to it (``user_personas``) and it is enabled
    (``backend.rbac.enforce.get_connected_personas``). Returns ``None`` on
    ANY invalid/unreachable id — the caller rejects the WHOLE frame with
    ``invalid_input`` rather than silently dropping the bad entries (see
    the explicit call-out: "A persona outside that set on the frame
    -> invalid_input, never a silent drop.").
  * ``persist_conversation_personas`` — write-only. Inserts the
    ``conversation_personas`` rows for an already-validated selection.
    De-dupes while preserving order (a client sending the same id twice
    would otherwise violate ``uq_conversation_personas_conversation_persona``
    for no reason worth surfacing as an error).

Both are called from the first-turn branch in ``backend/api/chat.py``
(the frame that creates the conversation, i.e. no ``conversation_id`` on the
incoming frame) — a later turn's ``persona_ids`` (if a client sends one
anyway) is deliberately IGNORED, not validated/persisted/rejected. See
``backend/api/chat.py``'s ``_process_turn`` docstring note for why: a
client that naively echoes its last-known selection back on every send
should not be punished for a field the server was always going to ignore.

The one way to change an existing conversation's selection is the explicit
re-pick (``backend/services/conversations.py``'s
``repick_conversation_personas`` via ``replace_conversation_personas``
below), allowed only while the conversation has no persona the caller can
still reach (``selection_state`` is not ``live``) — a conversation with a
usable persona keeps its selection fixed — and never on an automation's
monitoring conversation (``is_monitoring_conversation``), which stays read
only.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models.automations import AutomationInstance
from backend.db.models.conversations import ConversationPersona
from backend.db.models.personas import Persona
from backend.rbac.enforce import get_connected_personas
from backend.schemas.conversations import ConversationPersonaChip
from backend.services.environment_sessions import (
    personas_attaching_environment,
    personas_attaching_file_tools,
)


async def resolve_validated_persona_selection(
    db: AsyncSession, user_id: UUID, persona_ids: list[UUID]
) -> list[Persona] | None:
    """Return the ``Persona`` rows for *persona_ids*, in the order given, iff
    EVERY id is a persona the caller is connected to and that is enabled —
    the same set ``GET /api/personas`` lists.

    Returns ``None`` (not a partial list) the instant one id fails — the
    caller must reject the whole frame, never dispatch a subset of what the
    client asked to select. An empty *persona_ids* returns ``[]``; the
    caller refuses an empty selection itself (``persona_required``).
    """
    if not persona_ids:
        return []

    reachable = {p.id: p for p in await get_connected_personas(user_id, db)}

    ordered: list[Persona] = []
    seen: set[UUID] = set()
    for pid in persona_ids:
        if pid in seen:
            continue  # de-dupe a repeated id in the client's own list
        seen.add(pid)
        persona = reachable.get(pid)
        if persona is None:
            return None
        ordered.append(persona)
    return ordered


async def persist_conversation_personas(
    db: AsyncSession, conversation_id: UUID, personas: list[Persona]
) -> None:
    """Insert one ``conversation_personas`` row per persona in *personas*
    (already validated by ``resolve_validated_persona_selection``), IN LIST
    ORDER — ``position`` is set from the list index, the
    only durable record of the client's selection order (every row in this
    call shares one transaction-constant ``created_at``, and a UUIDv4 ``id``
    carries no ordering either).

    A no-op (no commit) when *personas* is empty (the chat turn refuses an
    empty selection before calling this).
    """
    if not personas:
        return
    for position, persona in enumerate(personas):
        db.add(
            ConversationPersona(
                conversation_id=conversation_id, persona_id=persona.id, position=position
            )
        )
    await db.commit()


async def replace_conversation_personas(
    db: AsyncSession, conversation_id: UUID, personas: list[Persona]
) -> None:
    """Replace *conversation_id*'s whole selection with *personas* (already
    validated by ``resolve_validated_persona_selection``) in ONE transaction
    — the re-pick. The old rows are deleted and flushed before
    the new positions are inserted, so re-selecting a persona that was part
    of the dropped-out selection cannot trip
    ``uq_conversation_personas_conversation_persona``. Commits (through
    ``persist_conversation_personas``)."""
    await db.execute(
        delete(ConversationPersona).where(ConversationPersona.conversation_id == conversation_id)
    )
    await db.flush()
    await persist_conversation_personas(db, conversation_id, personas)


async def personas_by_conversation(
    db: AsyncSession, user_id: UUID, conversation_ids: list[UUID]
) -> dict[UUID, list[ConversationPersonaChip]]:
    """Batched persona-chip lookup for a page of conversations (backs
    ``ConversationSummary.personas`` — the conversation-list chips). One
    query for the whole page, not one per conversation — mirrors
    ``backend/services/personas.py::_build_skill_summaries``'s batching
    discipline for the same reason (avoiding an N+1 across the list).

    Returns only conversation ids that have at least one selected persona;
    a conversation absent from the returned dict has none (the caller
    should default to ``[]``).

    Ordered by ``ConversationPersona.position`` — NOT
    ``created_at``: every row inserted by one call to
    ``persist_conversation_personas`` shares the same transaction-constant
    ``now()``, so ``created_at`` alone cannot recover the client's selection
    order (and a UUIDv4 ``id`` gives no ordering at all). ``position`` is
    the only column that actually records it.

    ``available`` (see
    ``ConversationPersonaChip``'s own docstring) is computed here against
    *user_id*'s CURRENT connected, enabled personas — one extra query
    (``get_connected_personas``), not one per persona — so a persona that
    has since been disabled or disconnected still appears in the selection
    (never silently dropped) but flagged as no longer routing:
    it has dropped out of the conversation's routing set.
    """
    if not conversation_ids:
        return {}

    reachable_ids = {p.id for p in await get_connected_personas(user_id, db)}

    rows = (
        await db.execute(
            select(
                ConversationPersona.conversation_id,
                Persona.id,
                Persona.name,
                Persona.icon_url,
            )
            .join(Persona, ConversationPersona.persona_id == Persona.id)
            .where(ConversationPersona.conversation_id.in_(conversation_ids))
            .order_by(ConversationPersona.position)
        )
    ).all()

    # Which of them attach an execution environment.
    with_environment = await personas_attaching_environment(db, user_id, {row[1] for row in rows})
    with_file_tools = await personas_attaching_file_tools(db, user_id, {row[1] for row in rows})
    out: dict[UUID, list[ConversationPersonaChip]] = {}
    for conversation_id, persona_id, name, icon_url in rows:
        out.setdefault(conversation_id, []).append(
            ConversationPersonaChip(
                id=persona_id,
                name=name,
                icon_url=icon_url,
                available=persona_id in reachable_ids,
                attaches_environment=persona_id in with_environment,
                attaches_file_tools=persona_id in with_file_tools,
            )
        )
    return out


async def is_monitoring_conversation(db: AsyncSession, conversation_id: UUID) -> bool:
    """True when *conversation_id* is an automation instance's MONITORING
    conversation (``automation_instances.conversation_id``) — the run record
    the engine appends every run to. It has no persona selection and is read
    only: it takes no replies and cannot be re-picked (decision
    2026-09-29), unlike an unpinned chat-delivery thread."""
    result = await db.execute(
        select(AutomationInstance.id)
        .where(AutomationInstance.conversation_id == conversation_id)
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def selection_state(
    db: AsyncSession, user_id: UUID, conversation_id: UUID
) -> Literal["live", "never_selected", "dropped_out"]:
    """Whether *conversation_id* still has a persona *user_id* can talk to
    ``live`` when at least one selected
     persona is still connected and enabled; ``never_selected`` when the
     conversation has no ``conversation_personas`` row at all; ``dropped_out``
     when it had a selection and every persona in it is gone. Lets the chat
     turn refuse such a conversation BEFORE persisting the user's message."""
    selected = set(
        (
            await db.execute(
                select(ConversationPersona.persona_id).where(
                    ConversationPersona.conversation_id == conversation_id
                )
            )
        )
        .scalars()
        .all()
    )
    if not selected:
        return "never_selected"
    reachable = {p.id for p in await get_connected_personas(user_id, db)}
    return "live" if selected & reachable else "dropped_out"
