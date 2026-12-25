"""The steps of a chained turn, read back from what is stored.

A chat turn can be answered by several of the conversation's personas in turn, each in its own
assistant message (``messages.chain_step``: NULL for the first bubble, 1, 2, ... for the
next). Nothing about the chain lives anywhere but those messages (and ``messages.chain_persona_id``,
the persona that wrote each), so a Retry, a Continue, an answered pause and a runner that took
the turn over all find where the chain stands the same way: ``load_chain_state``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.constants import AuditStatus
from backend.db.models.conversations import Message
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona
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
    # A later step (``chain_step`` >= 1) has a stored reply: the prompt is in a chain that
    # began, so a run that can no longer be chained closes the step rather than re-answer.
    closing: bool = False
    # A reply names the persona of a chained step (``chain_persona_id`` is stored only for
    # chainable turns): the prompt's replies are a chain's, not a single persona's answer plus
    # whatever else landed in the conversation after the prompt (an automation's delivery).
    chained: bool = False

    @property
    def used_persona_ids(self) -> frozenset[UUID]:
        return frozenset(a.persona_id for a in self.answers if a.persona_id is not None)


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
                Message.chain_persona_id,
                AuditEvent.status,
                Persona.name.label("persona_name"),
            )
            .outerjoin(AuditEvent, AuditEvent.id == Message.audit_event_id)
            .outerjoin(Persona, Persona.id == Message.chain_persona_id)
            .where(
                Message.conversation_id == conversation_id,
                Message.role == "assistant",
                Message.sequence > prompt.sequence,
                # A reply of a turn: not an automation's delivery, and no row written by no turn
                # (every reply a turn stores carries its audit row).
                Message.automation_run_id.is_(None),
                Message.audit_event_id.is_not(None),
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
        if not text:
            continue  # a step the router ended (stored only to end a Retry): no answer
        answers.append(
            ChainAnswer(
                step=reply.chain_step or 0,
                persona_id=reply.chain_persona_id,
                persona_name=reply.persona_name,
                text=text,
                sequence=reply.sequence,
            )
        )
    failed_persona = last.chain_persona_id if last_failed else None
    return ChainState(
        step=step,
        answers=tuple(answers),
        failed_persona_id=failed_persona,
        closing=any((r.chain_step or 0) >= 1 for r in replies),
        chained=any(r.chain_persona_id is not None for r in replies),
    )


async def user_is_active(db: AsyncSession, user_id: UUID) -> bool:
    """Whether the user may still use CollHive (a chain checks it before each step: an employee
    deactivated while a chained turn runs gets no further persona's answer)."""
    return bool(
        (await db.execute(select(User.active).where(User.id == user_id))).scalar_one_or_none()
    )


async def live_persona_count(db: AsyncSession, conversation_id: UUID, user_id: UUID) -> int:
    """How many of the conversation's selected personas the user can still reach (a turn is
    chained only with two or more)."""
    from backend.services import _supervisor

    return len(await _supervisor.live_selection(db, conversation_id, user_id))


async def prompt_step_marker(db: AsyncSession, prompt_id: UUID) -> int:
    """The step a prompt's attempt is on (``messages.chain_step`` of the prompt; a pause keeps
    it), read fresh from the database - never from an ORM row another read may have cached."""
    value = (
        await db.execute(
            select(Message.chain_step)
            .where(Message.id == prompt_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    return value or 0
