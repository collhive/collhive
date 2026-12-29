"""The chat runner queue.

A chat turn's attempt is a ``messages`` row (its PROMPT) in the state machine
``queued -> running -> ended`` (or ``paused``). ``queued`` is a real
queue every runner reads from:

- **Enqueue** (``enqueue_attempt``): once the prompt is stored and claimed
  (``heartbeat_claim``), the receiving process writes ``turn_request`` (what a
  runner needs besides the prompt) and ``turn_queued_at``. A queued attempt WITH
  its request is waiting for a runner and is alive however old its heartbeat:
  nothing beats it until a runner takes it. One WITHOUT a request is still
  being stored; if its intake process dies it goes stale like a running turn
  and is ended (``requeue_dead_turns``).
- **Claim** (``claim_next_turn``): a runner takes the oldest queued attempt,
  one user at a time, when it has a free slot. The take is one guarded
  ``UPDATE`` over a ``FOR UPDATE SKIP LOCKED`` row, so two runners never get one
  attempt; the user's running-turns limit is counted from the
  database across ALL runners inside a transaction holding that user's
  advisory lock, so two runners claiming for the same user serialise. A user
  at their limit is skipped, never blocking another user's queued turn.
- **Auto-continue** (``requeue_dead_turns``): a running attempt
  whose heartbeat is older than ``CHAT_TURN_DEAD_AFTER_SECONDS`` lost its
  runner. One guarded ``UPDATE`` puts it back on the queue under a NEW claim
  (so a straggler's writes are ignored), keeping its checkpoint - the call in
  flight is already recorded as ``CALL_LOST_RESULT`` there, never sent again -
  at most ``CHAT_TURN_MAX_AUTO_CONTINUES`` times (counted on the prompt);
  beyond that it ends failed, checkpoint kept (Continue and Retry). Whichever
  process notices does it; exactly one wins.
- **Hand-back** (``hand_back_turn``): a runner shutting down returns the turns
  it did not finish. Not counted.
- **Stop while queued** (``end_queued_turn``).

Every function opens sessions of its own and commits at once.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import select, update

from backend.constants import (
    CHAT_RUNNER_CLAIM_WINDOW,
    CHAT_TURN_DEAD_AFTER_SECONDS,
    CHAT_TURN_MAX_AUTO_CONTINUES,
)
from backend.db.constants import TurnStatus
from backend.db.models.conversations import Conversation, Message
from backend.services import turn_secrets
from backend.services._session import session
from backend.services.paused_turns import EndedPause, _read_state

logger = logging.getLogger(__name__)


# --- the states, as SQL ---------------------------------------------------------


def waiting_clause():
    """A queued attempt with its request stored and not ended: waiting for a
    runner. Alive however old its heartbeat."""
    return sa.and_(
        Message.turn_status == TurnStatus.QUEUED.value,
        Message.turn_request.is_not(None),
        Message.heartbeat_ended.is_(False),
    )


def _beat_age_ok(fresh: bool):
    cutoff = sa.func.clock_timestamp() - timedelta(seconds=CHAT_TURN_DEAD_AFTER_SECONDS)
    return Message.heartbeat_at >= cutoff if fresh else Message.heartbeat_at < cutoff


def live_clause():
    """A turn some process holds: waiting in the queue, or queued/running with a
    fresh heartbeat (an intake in progress, a running turn)."""
    return sa.or_(
        waiting_clause(),
        sa.and_(
            Message.turn_status.in_((TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)),
            Message.heartbeat_ended.is_(False),
            _beat_age_ok(True),
        ),
    )


def dead_clause():
    """A turn whose process died: queued/running, not ended, heartbeat past the
    dead-after bound - and not waiting in the queue (nothing beats a queued
    attempt)."""
    return sa.and_(
        Message.turn_status.in_((TurnStatus.QUEUED.value, TurnStatus.RUNNING.value)),
        Message.heartbeat_ended.is_(False),
        _beat_age_ok(False),
        sa.not_(waiting_clause()),
    )


def user_scope(user_id: UUID | None, conversation_id: UUID | None) -> tuple:
    clauses: list = [Message.role == "user", Message.automation_run_id.is_(None)]
    if conversation_id is not None:
        clauses.append(Message.conversation_id == conversation_id)
    if user_id is not None:
        clauses.append(
            Message.conversation_id.in_(
                select(Conversation.id).where(Conversation.user_id == user_id)
            )
        )
    return tuple(clauses)


def _continued_request():
    """``turn_request`` with ``continued: true`` WHEN this attempt wrote a
    checkpoint: it was put back after its runner died or stopped, so it resumes
    from that checkpoint (a plain prompt or Retry never reads one, and an attempt
    that never wrote one starts fresh)."""
    base = sa.func.coalesce(Message.turn_request, sa.text("'{}'::jsonb"))
    return sa.case(
        (
            Message.turn_checkpoint.is_not(None),
            base.op("||")(sa.text("""'{"continued": true}'::jsonb""")),
        ),
        else_=base,
    )


# --- enqueue --------------------------------------------------------------------


async def enqueue_attempt(message_id: UUID, claim: UUID, request: dict[str, Any]) -> bool:
    """Put the claimed attempt of *message_id* on the queue: store *request* and
    the queue time. Only while *claim* still holds the prompt and the attempt has
    not ended. True when stored (then wake the runners)."""
    async with session() as db:
        result = await db.execute(
            update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
                Message.turn_status == TurnStatus.QUEUED.value,
            )
            .values(
                turn_request=request,
                turn_queued_at=sa.func.clock_timestamp(),
                turn_runner_id=None,
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return (result.rowcount or 0) == 1


# --- claim ----------------------------------------------------------------------


@dataclass(frozen=True)
class ClaimedTurn:
    """An attempt a runner took: it is ``running`` under *claim*."""

    message_id: UUID
    conversation_id: UUID
    user_id: UUID
    claim: UUID
    request: dict[str, Any] = field(default_factory=dict)
    # The frame id of the attempt before it was put back (a requeued or handed
    # back turn keeps it, so a client that followed it follows the rest).
    frame_id: str | None = None
    requeues: int = 0


def _user_lock_key(user_id: UUID) -> str:
    return f"chat-turns:{user_id}"


async def user_running_count(db, user_id: UUID) -> int:
    """How many turns of *user_id* are running right now, across all runners
    (fresh heartbeat; a paused turn is not running)."""
    return (
        await db.execute(
            select(sa.func.count())
            .select_from(Message)
            .where(
                *user_scope(user_id, None),
                Message.turn_status == TurnStatus.RUNNING.value,
                Message.heartbeat_ended.is_(False),
                _beat_age_ok(True),
            )
        )
    ).scalar_one()


def claimable_candidates(user_limit: int):
    """The waiting attempts a runner could take right now, as a SELECT
    (``id``, ``conversation_id``, ``user_id``, ``queued_at``, ``rank``): each
    user contributes at most (limit - running) of them, oldest first, so a user
    at their limit contributes none. Also what "stalled" is judged on (a user
    waiting on their OWN limit is not a stall)."""
    queued_at = sa.func.coalesce(Message.turn_queued_at, Message.created_at)
    running = (
        select(Conversation.user_id.label("user_id"), sa.func.count().label("n"))
        .select_from(Message)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Message.role == "user",
            Message.turn_status == TurnStatus.RUNNING.value,
            Message.heartbeat_ended.is_(False),
            _beat_age_ok(True),
        )
        .group_by(Conversation.user_id)
        .subquery("running")
    )
    ranked = (
        select(
            Message.id.label("id"),
            Message.conversation_id.label("conversation_id"),
            Conversation.user_id.label("user_id"),
            queued_at.label("queued_at"),
            sa.func.row_number()
            .over(partition_by=Conversation.user_id, order_by=(queued_at, Message.id))
            .label("rank"),
        )
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(Message.role == "user", waiting_clause())
        .subquery("ranked")
    )
    return (
        select(ranked.c.id, ranked.c.conversation_id, ranked.c.user_id, ranked.c.queued_at)
        .select_from(ranked)
        .outerjoin(running, running.c.user_id == ranked.c.user_id)
        .where(ranked.c.rank <= user_limit - sa.func.coalesce(running.c.n, 0))
    )


async def claim_next_turn(runner_id: UUID, user_limit: int) -> ClaimedTurn | None:
    """Take the oldest queued attempt whose user is under *user_limit* running
    turns; None when there is none. The caller has a free slot."""
    candidate = claimable_candidates(user_limit).subquery("candidate")
    async with session() as db:
        # Not locked: the claim below decides.
        candidates = (
            await db.execute(
                select(candidate.c.id, candidate.c.conversation_id, candidate.c.user_id)
                .order_by(candidate.c.queued_at, candidate.c.id)
                .limit(CHAT_RUNNER_CLAIM_WINDOW)
            )
        ).all()
    for cand in candidates:
        claimed = await _try_claim(runner_id, cand.id, cand.user_id, user_limit)
        if claimed is not None:
            return claimed
    return None


async def oldest_claimable_wait(db, user_limit: int) -> float | None:
    """Seconds the oldest CLAIMABLE waiting attempt has waited (None: none is).
    A user waiting behind their own running-turns limit is not claimable."""
    candidate = claimable_candidates(user_limit).subquery("candidate")
    return (
        await db.execute(
            select(
                sa.func.max(
                    sa.func.extract("epoch", sa.func.clock_timestamp() - candidate.c.queued_at)
                )
            )
        )
    ).scalar_one()


async def _try_claim(
    runner_id: UUID, message_id: UUID, user_id: UUID, user_limit: int
) -> ClaimedTurn | None:
    async with session() as db:
        # Two runners claiming for one user serialise here, so the count below
        # sees the other's committed claim: the limit holds across runners.
        await db.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": _user_lock_key(user_id)},
        )
        if await user_running_count(db, user_id) >= user_limit:
            await db.rollback()
            return None
        row = (
            await db.execute(
                update(Message)
                .where(
                    Message.id.in_(
                        select(Message.id)
                        .where(Message.id == message_id, waiting_clause())
                        .with_for_update(skip_locked=True)
                    ),
                    waiting_clause(),
                )
                .values(
                    turn_status=TurnStatus.RUNNING.value,
                    turn_wait_reason=None,
                    heartbeat_at=sa.func.clock_timestamp(),
                    turn_runner_id=runner_id,
                )
                .returning(
                    Message.id,
                    Message.conversation_id,
                    Message.heartbeat_claim,
                    Message.turn_request,
                    Message.turn_frame_id,
                    Message.turn_requeues,
                )
                .execution_options(synchronize_session=False)
            )
        ).first()
        await db.commit()
    if row is None:
        return None
    return ClaimedTurn(
        message_id=row.id,
        conversation_id=row.conversation_id,
        user_id=user_id,
        claim=row.heartbeat_claim,
        request=dict(row.turn_request or {}),
        frame_id=row.turn_frame_id,
        requeues=row.turn_requeues,
    )


# --- a runner died / a runner stops ----------------------------------------------


@dataclass(frozen=True)
class DeadTurn:
    message_id: UUID
    conversation_id: UUID
    user_id: UUID


@dataclass(frozen=True)
class DeadTurns:
    requeued: list[DeadTurn] = field(default_factory=list)
    # Ended failed: out of automatic continues, or nothing to run again.
    failed: list[DeadTurn] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.requeued or self.failed)


async def _with_users(db, rows) -> list[DeadTurn]:
    if not rows:
        return []
    owners = dict(
        (
            await db.execute(
                select(Conversation.id, Conversation.user_id).where(
                    Conversation.id.in_([r.conversation_id for r in rows])
                )
            )
        ).all()
    )
    return [DeadTurn(r.id, r.conversation_id, owners[r.conversation_id]) for r in rows]


async def requeue_dead_turns_in(db, scope: tuple) -> DeadTurns:
    """``requeue_dead_turns`` inside the caller's transaction (not committed)."""
    requeueable = sa.and_(
        Message.turn_status == TurnStatus.RUNNING.value,
        Message.turn_request.is_not(None),
        Message.turn_requeues < CHAT_TURN_MAX_AUTO_CONTINUES,
    )
    requeued_rows = (
        await db.execute(
            update(Message)
            .where(
                Message.id.in_(
                    select(Message.id)
                    .where(*scope, dead_clause(), requeueable)
                    .with_for_update(skip_locked=True)
                ),
                dead_clause(),
                requeueable,
            )
            .values(
                turn_status=TurnStatus.QUEUED.value,
                turn_requeues=Message.turn_requeues + 1,
                # A new claim: the dead runner's straggling writes are ignored.
                heartbeat_claim=sa.func.gen_random_uuid(),
                heartbeat_at=sa.func.clock_timestamp(),
                heartbeat_ended=False,
                turn_queued_at=sa.func.clock_timestamp(),
                turn_runner_id=None,
                turn_wait_reason=None,
                turn_request=_continued_request(),
            )
            .returning(Message.id, Message.conversation_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    failed_rows = (
        await db.execute(
            update(Message)
            .where(
                Message.id.in_(
                    select(Message.id)
                    .where(*scope, dead_clause())
                    .with_for_update(skip_locked=True)
                ),
                dead_clause(),
            )
            .values(
                turn_status=TurnStatus.ENDED.value,
                turn_wait_reason=None,
                heartbeat_ended=True,
                turn_runner_id=None,
                # The turn failed for good: the secrets typed for it go.
                **turn_secrets.clear_statement(),
            )
            .returning(Message.id, Message.conversation_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    outcome = DeadTurns(
        requeued=await _with_users(db, requeued_rows),
        failed=await _with_users(db, failed_rows),
    )
    for dead in outcome.requeued:
        logger.warning(
            "Chat turn %s of conversation %s lost its runner - put back on the queue "
            "from its checkpoint",
            dead.message_id,
            dead.conversation_id,
        )
    for dead in outcome.failed:
        logger.warning(
            "Chat turn %s of conversation %s lost its runner and is out of automatic "
            "continues - ended failed (Continue and Retry offered)",
            dead.message_id,
            dead.conversation_id,
        )
    return outcome


async def requeue_dead_turns(
    *, user_id: UUID | None = None, conversation_id: UUID | None = None
) -> DeadTurns:
    """Put back on the queue the running turns whose runner died, from their
    checkpoint, at most ``CHAT_TURN_MAX_AUTO_CONTINUES`` times; end the rest of
    the dead ones failed (checkpoint kept). Scoped to one user and/or
    conversation, or everything. Safe to call from any process at any time:
    each death is acted on by exactly one caller (the guarded UPDATEs re-check
    the dead predicate under the row lock). The caller announces the outcome
    (``backend.turns.announce``)."""
    async with session() as db:
        outcome = await requeue_dead_turns_in(db, user_scope(user_id, conversation_id))
        await db.commit()
    return outcome


async def hand_back_turn(message_id: UUID, claim: UUID, *, keep_place: bool = False) -> bool:
    """A runner shutting down returns its unfinished attempt to the queue: kept
    checkpoint, a new claim, NOT counted toward the automatic-continue limit.
    Guarded by the attempt's own *claim*. *keep_place*: an attempt that never
    started keeps its original queue time (its place in line). True when handed
    back."""
    values = dict(
        turn_status=TurnStatus.QUEUED.value,
        heartbeat_claim=sa.func.gen_random_uuid(),
        heartbeat_at=sa.func.clock_timestamp(),
        turn_runner_id=None,
        turn_request=_continued_request(),
    )
    if not keep_place:
        values["turn_queued_at"] = sa.func.clock_timestamp()
    async with session() as db:
        result = await db.execute(
            update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
                Message.turn_status == TurnStatus.RUNNING.value,
                Message.turn_request.is_not(None),
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        return (result.rowcount or 0) == 1


# --- stop while queued ------------------------------------------------------------


async def end_queued_turn(user_id: UUID, conversation_id: UUID) -> EndedPause | None:
    """Stop for an attempt still waiting in the queue: atomically ``queued`` ->
    ``ended`` (None when none waits - a runner took it first, and the Stop goes
    to that runner). The checkpoint of a resumed attempt is returned (and
    cleared) for the stopped reply, like a paused turn's."""
    scope = user_scope(user_id, conversation_id)
    async with session() as db:
        checkpoint = (
            await db.execute(
                select(Message.turn_checkpoint)
                .where(*scope, waiting_clause())
                .order_by(Message.sequence.desc())
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        row = (
            await db.execute(
                update(Message)
                .where(
                    Message.id.in_(
                        select(Message.id).where(*scope, waiting_clause()).with_for_update()
                    ),
                    waiting_clause(),
                )
                .values(
                    turn_status=TurnStatus.ENDED.value,
                    turn_wait_reason=None,
                    turn_checkpoint=None,
                    heartbeat_ended=True,
                    **turn_secrets.clear_statement(),
                )
                .returning(Message.id, Message.sequence)
                .execution_options(synchronize_session=False)
            )
        ).first()
        await db.commit()
        if row is None:
            return None
        state = await _read_state(db, user_id, checkpoint)
        if state is not None and state.pause is not None:
            from dataclasses import replace

            state = replace(state, pause=None)
        return EndedPause(
            message_id=row.id,
            conversation_id=conversation_id,
            sequence=row.sequence,
            state=state,
        )


# --- why a queued turn waits ------------------------------------------------------


async def queued_wait_reasons(user_ids: Iterable[UUID]) -> dict[UUID, str]:
    """Why each user's queued turn waits, in a fixed number of reads however many
    users: ``no_runner`` when no chat runner is alive, else ``user_limit`` for a
    user whose running turns fill their limit, else ``capacity`` (every runner's
    slots are taken), all from the database. The one place the rule lives."""
    from backend.services.chat_runners import alive_runner_count
    from backend.services.chat_turn import get_user_running_turns_limit

    ids = set(user_ids)
    if not ids:
        return {}
    if await alive_runner_count() == 0:
        return dict.fromkeys(ids, "no_runner")
    limit = await get_user_running_turns_limit()
    async with session() as db:
        running = dict(
            (
                await db.execute(
                    select(Conversation.user_id, sa.func.count())
                    .select_from(Message)
                    .join(Conversation, Conversation.id == Message.conversation_id)
                    .where(
                        Message.role == "user",
                        Message.automation_run_id.is_(None),
                        Conversation.user_id.in_(ids),
                        Message.turn_status == TurnStatus.RUNNING.value,
                        Message.heartbeat_ended.is_(False),
                        _beat_age_ok(True),
                    )
                    .group_by(Conversation.user_id)
                )
            ).all()
        )
    return {u: "user_limit" if running.get(u, 0) >= limit else "capacity" for u in ids}


async def queued_wait_reason(user_id: UUID) -> str:
    """One user's reason: ``queued_wait_reasons`` for a single user."""
    return (await queued_wait_reasons([user_id]))[user_id]
