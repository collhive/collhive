"""The steps of a chained turn, read back from what is stored.

A chat turn can be answered by several of the conversation's personas in turn, each in its own
assistant message (``messages.chain_step``: NULL for the first bubble, 1, 2, ... for the
next). Nothing about the chain lives anywhere but those messages and the trace rows of the
steps that wrote them, so a Retry, a Continue, an answered pause and a runner that took the turn
over all find where the chain stands the same way: ``load_chain_state``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import AuditStatus, TraceEventType
from backend.db.models.conversations import Message
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.services._conversations_crypto import try_decrypt_message_content

logger = logging.getLogger(__name__)

_FAILED_STATUSES = {AuditStatus.ERROR, AuditStatus.RBAC_DENIED}


@dataclass(frozen=True)
class ChainAnswer:
    """One finished step: the persona that wrote it and its text."""

    step: int
    persona_id: UUID | None
    persona_name: str | None
    text: str
    # The stored message's sequence (the history's rolling summary is kept by sequence).
    sequence: int = 0


@dataclass(frozen=True)
class ChainState:
    """Where a prompt's chain stands.

    ``step`` is the step the NEXT run of the prompt is: 0 for a prompt with no reply; the
    failed (or cut-off) step again when the latest reply is one - a Retry or a Continue
    repeats that step only; otherwise the step after the latest answer. ``answers`` are the
    finished steps before it, in order (a step that was retried counts once, by its latest
    good answer). ``failed_persona_id`` is the persona the failed step had routed to, when it
    got that far."""

    step: int = 0
    answers: tuple[ChainAnswer, ...] = field(default_factory=tuple)
    failed_persona_id: UUID | None = None

    @property
    def used_persona_ids(self) -> frozenset[UUID]:
        return frozenset(a.persona_id for a in self.answers if a.persona_id is not None)


async def _routed_personas(
    db: AsyncSession, audit_event_ids: list[UUID]
) -> dict[UUID, tuple[UUID | None, str | None]]:
    """Each audit event's routed persona ``(id, name)`` (its ``group_routed`` row)."""
    if not audit_event_ids:
        return {}
    rows = (
        await db.execute(
            select(AgentTraceEvent.audit_event_id, AgentTraceEvent.payload)
            .where(
                AgentTraceEvent.audit_event_id.in_(audit_event_ids),
                AgentTraceEvent.event_type == TraceEventType.GROUP_ROUTED.value,
            )
            .order_by(AgentTraceEvent.sequence)
        )
    ).all()
    out: dict[UUID, tuple[UUID | None, str | None]] = {}
    for audit_id, payload in rows:
        payload = payload or {}
        try:
            persona_id = UUID(str(payload["persona_id"])) if payload.get("persona_id") else None
        except ValueError:
            persona_id = None
        out[audit_id] = (persona_id, payload.get("persona_name"))
    return out


async def load_chain_state(
    db: AsyncSession, conversation_id: UUID, prompt: Message, user_id: UUID
) -> ChainState:
    """The chain state of *prompt* (a user message). See ``ChainState``."""
    replies = (
        await db.execute(
            select(
                Message.id,
                Message.sequence,
                Message.chain_step,
                Message.content,
                Message.cut_off,
                Message.audit_event_id,
                AuditEvent.status,
            )
            .outerjoin(AuditEvent, AuditEvent.id == Message.audit_event_id)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.sequence > prompt.sequence,
            )
            .order_by(Message.sequence)
        )
    ).all()
    if not replies:
        return ChainState()
    # The latest reply of each step, in step order.
    latest: dict[int, tuple] = {}
    for reply in replies:
        latest[reply.chain_step or 0] = reply
    last = replies[-1]
    last_step = last.chain_step or 0
    last_failed = last.status in _FAILED_STATUSES or bool(last.cut_off)
    step = last_step if last_failed else last_step + 1
    finished = [latest[s] for s in sorted(latest) if s < step]
    personas = await _routed_personas(
        db, [r.audit_event_id for r in [*finished, last] if r.audit_event_id is not None]
    )
    answers: list[ChainAnswer] = []
    for reply in finished:
        if reply.status in _FAILED_STATUSES:
            continue
        text = await try_decrypt_message_content(db, reply.content, user_id)
        if text is None:
            logger.warning(
                "A step answer of conversation %s can no longer be read", conversation_id
            )
            continue
        persona_id, persona_name = personas.get(reply.audit_event_id, (None, None))
        answers.append(
            ChainAnswer(
                step=reply.chain_step or 0,
                persona_id=persona_id,
                persona_name=persona_name,
                text=text,
                sequence=reply.sequence,
            )
        )
    failed_persona = personas.get(last.audit_event_id, (None, None))[0] if last_failed else None
    return ChainState(step=step, answers=tuple(answers), failed_persona_id=failed_persona)
