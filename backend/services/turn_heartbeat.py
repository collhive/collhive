"""A running chat turn's heartbeat.

While a chat turn runs, ONE background task per turn stamps its prompt's
``messages.heartbeat_at`` at once and then every
``CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS``. ``retry_eligibility`` reads it: a
prompt with no recorded outcome and a fresh heartbeat is still running
somewhere, so its ↻ Retry is refused; a stale one means the process running
it is gone.

The task is independent of everything the turn waits on — a model call's
retry wait, the soft-limit pause, a local relay —
so it keeps beating through all of them. ``backend/api/chat.py`` starts it
where the turn's id and callbacks are set up and stops it in the turn's
``finally``, however the turn ends, and the attempt is then marked ended
(``end_turn_attempt``, also on every exit after a claim that starts no
turn). Stopping sets an event the loop waits on between beats; a beat
is never cancelled mid-statement (that stranded connections in an open
transaction) unless it outlasts
``CHAT_TURN_HEARTBEAT_STOP_TIMEOUT_SECONDS``.

Each beat opens its OWN short session, writes one UPDATE and commits at
once: it never touches the turn's session and never holds a transaction
open between beats (the lesson). Like the fire-and-forget
insert primitives in ``backend/services/audit.py``, it deliberately calls
``AsyncSessionLocal()`` rather than the ``backend.services._session`` seam:
it runs concurrently with the turn, and in tests the seam hands out the
turn's own session, which two tasks must never share
(``backend/tests/integration/conftest.py``'s ``patch_writer_session``
patches ``AsyncSessionLocal`` on this module too).

The stamp is the DATABASE's clock (``clock_timestamp()``), and its age is
read on the database too (``_conversations_persistence.turn_liveness``), so
replicas with skewed clocks agree, and whichever process runs the turn
writes it while any process may read it.

A failed beat is logged and the loop goes on: a heartbeat never fails the
turn. The task copies the turn's context (``asyncio.create_task``), so it
deliberately calls nothing that reads the turn's context variables — no
trace writer, no frame callback: it writes no trace row and sends no frame.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import sqlalchemy as sa

from backend.constants import (
    CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS,
    CHAT_TURN_HEARTBEAT_STOP_TIMEOUT_SECONDS,
)
from backend.db.constants import TurnStatus, TurnWaitReason
from backend.db.models.conversations import Message
from backend.db.session import AsyncSessionLocal
from backend.services import turn_secrets
from backend.services._conversations_crypto import encrypt_message_content

logger = logging.getLogger(__name__)


async def touch_turn_heartbeat(message_id: UUID, claim: UUID) -> bool:
    """Stamp *message_id*'s ``heartbeat_at`` with the database's clock, in
    a session of its own, committed at once. True when the stamp landed; False
    when the claim no longer holds the prompt (the attempt
    was put back on the queue or ended - this runner is superseded). Raises on
    a failed write (the loop below logs it)."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            sa.update(Message)
            # Only this attempt's own claim, while it has not ended: a
            # straggling beat never revives an ended attempt, and an older
            # attempt never refreshes a newer claim.
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
            )
            .values(heartbeat_at=sa.func.clock_timestamp())
        )
        await db.commit()
        if (result.rowcount or 0) == 1:
            return True
        return not await _superseded(db, message_id, claim)


async def _superseded(db, message_id: UUID, claim: UUID) -> bool:
    """True when the prompt exists (visible to this session) under ANOTHER claim:
    the attempt was put back on the queue or taken over. A prompt this session
    cannot see at all (a direct call whose prompt is not committed yet) is not
    "superseded" - there is nobody to have taken it."""
    held = (await db.execute(select_claim(message_id))).first()
    return held is not None and held.heartbeat_claim != claim


def select_claim(message_id: UUID):
    return sa.select(Message.heartbeat_claim).where(Message.id == message_id)


async def claim_superseded(message_id: UUID, claim: UUID) -> bool:
    """``_superseded`` in a session of its own."""
    async with AsyncSessionLocal() as db:
        return await _superseded(db, message_id, claim)


async def holds_claim(message_id: UUID, claim: UUID) -> bool:
    """True while *claim* still holds *message_id* and its attempt has not
    ended (a runner checks before it starts work on a claimed row)."""
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(
                sa.select(Message.id).where(
                    Message.id == message_id,
                    Message.heartbeat_claim == claim,
                    Message.heartbeat_ended.is_(False),
                )
            )
        ).first() is not None


async def set_turn_status(message_id: UUID, claim: UUID, status: TurnStatus) -> None:
    """Set *message_id*'s ``turn_status`` in a session of its own,
    committed at once - only while *claim* still holds the prompt and the
    attempt has not ended, so a straggler never moves a newer attempt's state.
    Raises on a failed write."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            sa.update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
            )
            .values(turn_status=status.value)
        )
        await db.commit()


async def set_turn_frame_id(message_id: UUID, claim: UUID, turn_id: str) -> None:
    """Store the ``turn_id`` the attempt's live frames carry on its prompt, so a process that did
    not start the turn can follow it.
    Own short session, committed at once, guarded by the attempt's *claim*."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            sa.update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
            )
            .values(turn_frame_id=turn_id)
        )
        await db.commit()


async def write_turn_checkpoint(
    message_id: UUID, claim: UUID, user_id: UUID, state_json: str
) -> bool:
    """Store the running turn's per-call checkpoint on
    its prompt: *state_json* (a ``ResumeState``), encrypted with the user's
    key, in a session of its own committed at once - never the turn's, which
    must not stay open across a tool call. Guarded by the attempt's *claim*
    like a beat; False when the claim no longer holds the prompt (the turn was
    superseded: it must dispatch nothing more). Raises on a failed write (the
    caller logs it: a checkpoint never fails the turn)."""
    async with AsyncSessionLocal() as db:
        encrypted = await encrypt_message_content(db, state_json, user_id)
        result = await db.execute(
            sa.update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
            )
            .values(turn_checkpoint=encrypted)
        )
        await db.commit()
        if (result.rowcount or 0) == 1:
            return True
        return not await _superseded(db, message_id, claim)


async def mark_chain_step(
    message_id: UUID, claim: UUID, step: int, *, clear_checkpoint: bool = False
) -> None:
    """Record on the prompt *message_id* which step of a chained turn its attempt (holding
    *claim*) is on (``messages.chain_step`` of the prompt; 0 stores NULL), so a reply stored
    outside the turn's own run - a Stop of a paused step, a failed resume - lands in that
    step's bubble. With *clear_checkpoint* the per-call checkpoint goes in the same write: a
    step starts from nothing and must never replay the calls the step before it left there.
    Own short session, committed at once, guarded by the claim."""
    values: dict = {"chain_step": step or None}
    if clear_checkpoint:
        values["turn_checkpoint"] = None
    async with AsyncSessionLocal() as db:
        await db.execute(
            sa.update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
            )
            .values(**values)
        )
        await db.commit()


async def pause_turn_attempt(
    message_id: UUID, claim: UUID, user_id: UUID, state_json: str, reason: TurnWaitReason
) -> bool:
    """Pause the attempt holding *message_id*'s *claim*:
    store its checkpoint (*state_json*, a ``ResumeState`` carrying the pause,
    encrypted with the user's key), set ``turn_status`` to ``paused`` with
    *reason*, and mark the attempt's heartbeat ended - a paused turn has no
    heartbeat, no task and no connection; it is judged by ``turn_status``, never
    by a stamp. In a session of its own, committed at once, guarded by the
    attempt's own claim (a straggler never pauses a newer attempt). True when
    the row was updated. Raises on a failed write (the caller then fails the
    turn instead)."""
    async with AsyncSessionLocal() as db:
        encrypted = await encrypt_message_content(db, state_json, user_id)
        result = await db.execute(
            sa.update(Message)
            .where(
                Message.id == message_id,
                Message.heartbeat_claim == claim,
                Message.heartbeat_ended.is_(False),
            )
            .values(
                turn_status=TurnStatus.PAUSED.value,
                turn_wait_reason=reason.value,
                turn_checkpoint=encrypted,
                # A `user_choice` pause expires from here.
                turn_paused_at=sa.func.clock_timestamp(),
                heartbeat_ended=True,
            )
        )
        await db.commit()
        return (result.rowcount or 0) == 1


# The end writes in flight (kept referenced until done, so one shielded from
# a cancelled turn is never garbage-collected mid-write).
_ending: set[asyncio.Task[Any]] = set()


async def _write_end(
    message_id: UUID, claim: UUID, keep_checkpoint: bool = False, only_if_running: bool = False
) -> None:
    try:
        async with AsyncSessionLocal() as db:
            values: dict[str, object] = {
                "heartbeat_ended": True,
                "turn_status": TurnStatus.ENDED.value,
                "turn_wait_reason": None,
                # The prompt no longer names a step in flight (a later writer must not
                # inherit it). Paused and handed-back attempts keep it: they resume the
                # step; so do the Stop-of-a-paused/queued-turn transitions, whose reply is
                # stored right after and reads it - every attempt sets it again as it starts.
                "chain_step": None,
                # The turn is over: the secrets the employee typed for it go with it.
                **turn_secrets.clear_statement(),
            }
            if not keep_checkpoint:
                # The attempt is over - its checkpoint is no
                # longer needed (an error reply holds the set as its own
                # `resume_state`; an answer needs none).
                values["turn_checkpoint"] = None
            stmt = sa.update(Message).where(
                # This attempt's own claim only: an older attempt ending
                # late never ends a newer claim.
                Message.id == message_id,
                Message.heartbeat_claim == claim,
            )
            if only_if_running:
                # A paused (or already ended) attempt keeps its state.
                stmt = stmt.where(Message.turn_status == TurnStatus.RUNNING.value)
            await db.execute(stmt.values(**values))
            await db.commit()
    except Exception:
        # A lost end only leaves the attempt "running" until its stamp goes
        # stale (CHAT_TURN_HEARTBEAT_STALE_SECONDS) — the crash path.
        logger.warning("Turn attempt end write failed for message %s", message_id, exc_info=True)


async def end_turn_attempt(
    message_id: UUID, claim: UUID, *, keep_checkpoint: bool = False, only_if_running: bool = False
) -> None:
    """Mark the attempt holding *message_id*'s claim ended:
    written on EVERY exit of a claimed attempt — the turn's own end, right
    after its heartbeat stops, and a refusal or failure between the claim
    and the turn's start — so ↻ Retry is offered at once and the read says
    it is not running. Its own short session, committed at once; a failure
    is logged, never raised; shielded from a cancellation of the caller
    (the write completes in its own task, the cancellation still
    propagates). Guarded by the attempt's *claim* token. A process that
    dies writes none: its stamp goes stale.

    ends the attempt's ``turn_status`` too and clears its per-call
    checkpoint - except with *keep_checkpoint*, for a turn the process
    abandoned while shutting down: it is over, but Continue stays offered
    from the checkpoint. With *only_if_running* a paused or already ended attempt is left as
    it is (the wrapper of a chained turn closes a step that left without doing it)."""
    task = asyncio.create_task(_write_end(message_id, claim, keep_checkpoint, only_if_running))
    _ending.add(task)
    task.add_done_callback(_ending.discard)
    await asyncio.shield(task)


async def _write_hand_back(message_id: UUID, claim: UUID, keep_place: bool = False) -> bool:
    from backend.services.turn_queue import hand_back_turn

    try:
        return await hand_back_turn(message_id, claim, keep_place=keep_place)
    except Exception:
        # A lost hand-back leaves the attempt "running" until its stamp goes
        # stale; another runner then puts it back.
        logger.warning("Turn hand-back write failed for message %s", message_id, exc_info=True)
        return False


async def hand_back_attempt(message_id: UUID, claim: UUID, *, keep_place: bool = False) -> bool:
    """A runner shutting down returns the attempt holding *message_id*'s *claim*
    to the runner queue: its checkpoint is kept, it gets
    a new claim, and the hand-off is NOT counted toward the automatic-continue
    limit. Written in a task of its own and shielded from a cancellation of the
    caller (the turn is being cancelled when it runs). True when handed back."""
    task = asyncio.create_task(_write_hand_back(message_id, claim, keep_place))
    _ending.add(task)
    task.add_done_callback(lambda t: _ending.discard(t))
    return await asyncio.shield(task)


async def drain_attempt_ends(timeout: float) -> None:
    """Wait (at most *timeout*) for the end and hand-back writes in flight - a
    shutdown must not dispose the engine under a turn that is handing itself
    back."""
    pending = [t for t in _ending if not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)


@dataclass(frozen=True)
class TurnHeartbeat:
    """One turn's running heartbeat: its task, and the event that stops it."""

    task: asyncio.Task[None]
    stop: asyncio.Event


async def _beat(
    message_id: UUID,
    claim: UUID,
    interval_seconds: float,
    stop: asyncio.Event,
    owner: asyncio.Task | None,
    on_lost: Callable[[], None] | None = None,
) -> None:
    # The loop lives no longer than the task that started it (the turn): a
    # missed stop can never beat forever.
    while not stop.is_set() and (owner is None or not owner.done()):
        try:
            if (await touch_turn_heartbeat(message_id, claim)) is False and not stop.is_set():
                # The claim was taken (a runner that missed
                # its beats was judged dead and the turn put back on the queue):
                # this turn is superseded and must stop at once.
                logger.warning("Turn %s lost its claim - stopping it", message_id)
                if on_lost is not None:
                    on_lost()
                return
        except Exception:
            # Never the turn's failure: the next beat tries again, and a
            # heartbeat lost for longer only makes ↻ Retry available early.
            logger.warning("Turn heartbeat write failed for message %s", message_id, exc_info=True)
        # The interval, or until the turn ends — whichever comes first.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)


def start_turn_heartbeat(
    message_id: UUID,
    claim: UUID,
    *,
    interval_seconds: float = CHAT_TURN_HEARTBEAT_INTERVAL_SECONDS,
    on_lost: Callable[[], None] | None = None,
) -> TurnHeartbeat:
    """Start the turn's heartbeat for its prompt *message_id*, under the
    attempt's *claim* token; the caller
    stops it with ``stop_turn_heartbeat`` when the turn ends. Should it
    miss, the loop still ends within one interval of the calling task
    (the turn) finishing."""
    stop = asyncio.Event()
    owner = asyncio.current_task()
    return TurnHeartbeat(
        task=asyncio.create_task(_beat(message_id, claim, interval_seconds, stop, owner, on_lost)),
        stop=stop,
    )


async def stop_turn_heartbeat(heartbeat: TurnHeartbeat) -> None:
    """Stop the turn's heartbeat, so no beat lands after the turn.

    The loop is asked to stop rather than cancelled: a beat in flight
    finishes its one short UPDATE and commit (cancelling it mid-statement
    could strand its connection), then the loop exits. Waited for at most
    ``CHAT_TURN_HEARTBEAT_STOP_TIMEOUT_SECONDS``; a beat stuck past that (a
    database that does not answer) is cancelled, so the turn's end is never
    held up by it. Never raises the task's own outcome; a cancellation of
    the CALLER still propagates, and cancels the task on its way out."""
    heartbeat.stop.set()
    try:
        await asyncio.wait({heartbeat.task}, timeout=CHAT_TURN_HEARTBEAT_STOP_TIMEOUT_SECONDS)
    finally:
        if not heartbeat.task.done():
            heartbeat.task.cancel()
