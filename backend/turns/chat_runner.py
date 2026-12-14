"""The chat runner: the loop that runs queued chat turns.

A prompt is never run by the process that received it. The receiving process
stores it ``queued`` (``backend.services.turn_queue``), tells the runners
(``queue_channel`` NOTIFY) and returns. A **chat runner** - the in-process one of
a ``PROCESS_ROLE=all`` process, or a ``PROCESS_ROLE=worker`` with ``chat`` in
``WORKER_ROLES`` (``python -m backend.worker``) - claims queued turns from
Postgres whenever it has a free slot, and runs each as an ``asyncio`` task of
its ``InProcessTurnRunner`` (one event loop, one task per turn; a turn holds no
DB connection while it waits on a model, a tool or a sandbox).

- **Wake-ups.** A NOTIFY on the queue channel, a slot freeing, and a poll every
  ``CHAT_RUNNER_POLL_SECONDS`` all make the loop look at the queue: NOTIFY gives
  a fast pickup, the poll guarantees one (a notification reaches only the
  connections listening at that moment).
- **Capacity.** ``CHAT_RUNNER_CONCURRENCY`` slots per runner. The per-user limit
 is the database's count across ALL runners, enforced in the claim.
- **Presence.** The runner beats a ``chat_runners`` row (slots in use, cap) every
  ``CHAT_RUNNER_HEARTBEAT_INTERVAL_SECONDS``; the web tier, health and the
  dashboard read it.
- **Dead turns.** On each poll the runner puts back on the queue the running
  turns whose runner stopped beating (``requeue_dead_turns``).
- **Expired questions.** On each poll the runner also resumes the paused turns
  whose ``ask_user`` question went 24 hours unanswered, as if Skip was pressed
  (``sweep_expired_questions``).
- **Shutdown.** ``stop`` stops claiming, drains the running turns briefly, and
  hands the rest back to the queue with their checkpoints (not counted); then
  removes its presence row.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from functools import partial
from uuid import UUID, uuid4

from backend.activity.process import IDENTITY
from backend.bus import Bus, BusError, get_bus, queue_channel
from backend.constants import (
    CHAT_RUNNER_DRAIN_SECONDS,
    CHAT_RUNNER_HANDBACK_WAIT_SECONDS,
    CHAT_RUNNER_HEARTBEAT_INTERVAL_SECONDS,
    CHAT_RUNNER_POLL_SECONDS,
)
from backend.services.chat_runners import beat_runner, deregister_runner, register_runner
from backend.services.chat_turn import get_user_running_turns_limit
from backend.services.paused_turns import claim_expired_tool_confirms, claim_expired_user_choices
from backend.services.turn_heartbeat import drain_attempt_ends, hand_back_attempt
from backend.services.turn_queue import ClaimedTurn, claim_next_turn, requeue_dead_turns
from backend.turns.in_process import InProcessTurnRunner
from backend.turns.queue_events import announce_dead_turns, queue_resumed_turn
from backend.turns.runner import RunnerClosingError, TurnContext, TurnInProgressError, TurnRequest

logger = logging.getLogger(__name__)

# Runs one claimed turn (the chat endpoint's ``run_claimed_turn``); injected so
# this module does not import the web tier.
RunTurn = Callable[[ClaimedTurn, TurnContext], Awaitable[None]]


class _NoOrigin:
    """The 'socket that sent the prompt' of a claimed turn: there is none."""

    async def send(self, frame: dict) -> None:
        return None


def runner_label() -> str:
    """Host and process id: what the dashboard shows for a runner."""
    return IDENTITY.label


class ChatRunner:
    def __init__(
        self,
        turns: InProcessTurnRunner,
        run_turn: RunTurn,
        *,
        poll_seconds: float = CHAT_RUNNER_POLL_SECONDS,
        heartbeat_seconds: float = CHAT_RUNNER_HEARTBEAT_INTERVAL_SECONDS,
        bus: Bus | None = None,
        label: str | None = None,
    ) -> None:
        self.turns = turns
        self._run_turn = run_turn
        self._poll = poll_seconds
        self._beat_every = heartbeat_seconds
        self._bus = bus
        self.runner_id: UUID = uuid4()
        self.label = label or runner_label()
        self._wake = asyncio.Event()
        self._closing = False
        self._tasks: list[asyncio.Task[None]] = []
        self._subscribed_bus: Bus | None = None
        self._last_sweep = 0.0

    # --- lifecycle ---------------------------------------------------------------

    @property
    def cap(self) -> int:
        return self.turns.capacity

    async def start(self) -> None:
        self._closing = False
        bus = self._bus or get_bus()
        await bus.subscribe(queue_channel(), self._on_wake)
        self._subscribed_bus = bus
        self.turns.slot_listeners.append(self._wake.set)
        self.turns.local_runner_ids.add(self.runner_id)
        await register_runner(self.runner_id, self.label, self.cap)
        self._tasks = [
            asyncio.create_task(self._claim_loop(), name="chat-runner-claim"),
            asyncio.create_task(self._presence_loop(), name="chat-runner-presence"),
        ]
        logger.info(
            "Chat runner %s started: %d slot(s), polling every %.1fs",
            self.label,
            self.cap,
            self._poll,
        )

    async def stop(self, drain_seconds: float = CHAT_RUNNER_DRAIN_SECONDS) -> None:
        """Stop claiming, give the running turns *drain_seconds*, hand the rest
        back to the queue, remove the presence row."""
        self._closing = True
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        if self._subscribed_bus is not None:
            with contextlib.suppress(Exception):
                await self._subscribed_bus.unsubscribe(queue_channel(), self._on_wake)
            self._subscribed_bus = None
        self.turns.local_runner_ids.discard(self.runner_id)
        with contextlib.suppress(ValueError):
            self.turns.slot_listeners.remove(self._wake.set)
        # Cancelled turns hand themselves back in their own finally.
        await self.turns.shutdown(drain_seconds)
        await drain_attempt_ends(timeout=CHAT_RUNNER_HANDBACK_WAIT_SECONDS)
        try:
            await deregister_runner(self.runner_id)
        except Exception:
            logger.warning("Removing the chat runner's presence row failed", exc_info=True)
        logger.info("Chat runner %s stopped", self.label)

    async def _on_wake(self, _raw: bytes) -> None:
        self._wake.set()

    # --- claiming ----------------------------------------------------------------

    async def _claim_loop(self) -> None:
        while not self._closing:
            # Cleared BEFORE the pass: a wake-up that arrives during it makes
            # the next pass start at once.
            self._wake.clear()
            try:
                await self.claim_available()
                if time.monotonic() - self._last_sweep >= self._poll:
                    self._last_sweep = time.monotonic()
                    await self.sweep_dead_turns()
                    await self.sweep_expired_questions()
                    await self.sweep_expired_tool_confirms()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Chat runner claim pass failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll)

    async def claim_available(self) -> int:
        """Claim and start queued turns until the slots are full or nothing is
        claimable. Returns how many were started."""
        started = 0
        while not self._closing and self.turns.running_count < self.cap:
            limit = await get_user_running_turns_limit()
            claimed = await claim_next_turn(self.runner_id, limit)
            if claimed is None:
                break
            if not self._start(claimed):
                # Handed back (its conversation still has a run in flight, or this
                # runner is closing). Claiming again now would race the hand-back's
                # own commit and spin on the same row; the slot listener and the
                # poll bring this runner back for it.
                break
            started += 1
        return started

    def _start(self, claimed: ClaimedTurn) -> bool:
        request = TurnRequest(
            user_id=claimed.user_id,
            conversation_id=claimed.conversation_id,
            origin=_NoOrigin(),
            body=partial(self._run_turn, claimed),
            claimed=True,
            runner_id=self.runner_id,
        )
        try:
            self.turns.start(request)
            return True
        except (TurnInProgressError, RunnerClosingError) as exc:
            # Not started: put it back for another runner (or this one, later),
            # uncounted.
            logger.warning(
                "Chat runner could not start turn %s (%s) - handing it back",
                claimed.message_id,
                type(exc).__name__,
            )
            asyncio.create_task(
                hand_back_attempt(claimed.message_id, claimed.claim, keep_place=True)
            )
            return False

    async def sweep_dead_turns(self) -> None:
        """Put back on the queue the turns whose runner died."""
        outcome = await requeue_dead_turns()
        if outcome:
            await announce_dead_turns(self.turns, outcome)
            self._wake.set()

    async def sweep_expired_questions(self, now=None) -> int:
        """Resume the turns whose ``ask_user`` question nobody answered within
        ``USER_CHOICE_EXPIRY_SECONDS`` (decision 2026-10-29) as if
        Skip was pressed: each is claimed atomically (one runner wins) and queued
        as a new attempt that completes the pending call with ``{declined: true}``.
        Returns how many were queued."""
        queued = 0
        for user_id, claimed in await claim_expired_user_choices(now):
            if await queue_resumed_turn(self.turns, user_id, claimed, "expired", None):
                queued += 1
        if queued:
            self._wake.set()
        return queued

    async def sweep_expired_tool_confirms(self, now=None) -> int:
        """Resume the turns whose tool card nobody answered within
        ``TOOL_CONFIRM_EXPIRY_SECONDS`` as a Decline: each is claimed
        atomically and queued as a new attempt that tells the model the call was
        not run. Returns how many were queued."""
        queued = 0
        for user_id, claimed in await claim_expired_tool_confirms(now):
            if await queue_resumed_turn(self.turns, user_id, claimed, "expired", None):
                queued += 1
        if queued:
            self._wake.set()
        return queued

    # --- presence ----------------------------------------------------------------

    async def _presence_loop(self) -> None:
        while not self._closing:
            try:
                await beat_runner(self.runner_id, self.turns.running_count, self.cap, self.label)
            except asyncio.CancelledError:
                raise
            except BusError:
                pass
            except Exception:
                logger.warning("Chat runner presence beat failed", exc_info=True)
            await asyncio.sleep(self._beat_every)
