"""A conversation's live turn, from the database.

The turn runner knows only the turns of its own process. The database knows all
of them: a chat turn's prompt row says ``queued`` or ``running``, and a fresh
heartbeat proves the attempt is alive on SOME process. That is what lets
any process answer ``watch`` and the read API's ``active_turn`` for a turn that
runs elsewhere, refuse a second prompt for a conversation whose turn runs
elsewhere, and decide whether a Stop has anyone to reach.

Everything is scoped to the owner: a conversation of somebody else matches
nothing. A turn whose process died (heartbeat older than the dead-after bound) is
not live. A paused turn is not live here - it holds no task
(``backend.services.paused_turns``).
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from backend.db.constants import TurnStatus
from backend.db.models.conversations import Conversation, Message
from backend.services._session import session
from backend.services.turn_queue import live_clause


@dataclass(frozen=True)
class LiveTurn:
    """The conversation's queued or running turn (some process holds it)."""

    message_id: UUID
    conversation_id: UUID
    status: str  # "queued" | "running"
    # The ``turn_id`` its live frames carry; None for an attempt that has not
    # bound its frame id yet.
    turn_id: str | None
    # The chat runner that claimed it (None while queued): lets a process tell its
    # own turn from another's.
    runner_id: UUID | None = None
    # The persona step of a chained turn the attempt is on (``messages.chain_step`` of the
    # prompt, read in the same query as the row; 0 for the first persona).
    chain_step: int = 0


async def read_live_turn(user_id: UUID, conversation_id: UUID) -> LiveTurn | None:
    """The turn of *user_id*'s conversation that waits in the queue, or runs
    with a fresh heartbeat, or None. "Fresh" is ``CHAT_TURN_DEAD_AFTER_SECONDS``
    (two beats and a margin) - shorter than the stale bound, which stays the
    rule for prompts stored: a turn whose runner died is not live
    here (``turn_queue.requeue_dead_turns`` puts it back, or ends it), so a
    Stop, a watch and a new prompt are not held by it."""
    async with session() as db:
        row = (
            await db.execute(
                select(
                    Message.id,
                    Message.turn_status,
                    Message.turn_frame_id,
                    Message.turn_runner_id,
                    Message.chain_step,
                )
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.conversation_id == conversation_id,
                    Conversation.user_id == user_id,
                    Message.role == "user",
                    Message.automation_run_id.is_(None),
                    Message.turn_status.in_((TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)),
                    live_clause(),
                )
                .order_by(Message.sequence.desc())
                .limit(1)
            )
        ).first()
    if row is None:
        return None
    return LiveTurn(
        message_id=row.id,
        conversation_id=conversation_id,
        status=row.turn_status,
        turn_id=row.turn_frame_id,
        runner_id=row.turn_runner_id,
        chain_step=row.chain_step or 0,
    )


async def conversation_has_live_turn(user_id: UUID, conversation_id: UUID) -> bool:
    return await read_live_turn(user_id, conversation_id) is not None
