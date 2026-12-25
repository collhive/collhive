"""The turn runner interface.

A chat turn is not owned by the WebSocket that sent the prompt: it is started on
a **turn runner**, which runs it, fans its live frames out to whoever is
watching the conversation, and takes Stop and pause answers from any of them.
This module is the interface and its value types only. One
implementation, ``backend.turns.in_process.InProcessTurnRunner`` (the turn is an
``asyncio`` task on the web process, like an automation's "Run now"). The bus
makes it span processes through the bus (``backend.bus``, via
``backend.turns.frame_bus``): a watch, a Stop or a pause answer on ANY process
reaches the turn, and its frames reach every watcher. Runner workers
moves where the task runs, behind the SAME interface, so nothing here knows a
WebSocket: the engine hands frames to the runner, and the runner hands them to
``FrameSubscriber`` objects (a socket adapter in the chat endpoint).

Everything is addressed by the conversation id and, once the turn has claimed
its prompt, the claim token (``TurnAddress``): a Stop naming a claim
reaches that attempt only, never a newer one.

A PAUSED turn is not a task of the runner at all: it stores its
checkpoint, ends, and is woken up as a NEW attempt (``start`` again) by whoever
answers it. The runner only ever sees it as the end of one turn and the
(queued) start of the next; what a paused conversation shows comes from the
database (``backend.services.paused_turns``).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

from backend.db.constants import ConversationActivity

# What the runner reports about a conversation's turn. ``idle``: none queued or
# running on this runner. (The stored ``messages.turn_status`` is the durable
# twin: queued | running | paused | ended.)
RunnerTurnStatus = Literal["idle", "queued", "running"]

# Why a queued turn waits: every slot of every runner is taken, the user is at
# their limit of running turns, or no chat runner is alive at all
# (the turn stays queued until one returns).
WaitReason = Literal["capacity", "user_limit", "no_runner"]

# Why a PAUSED turn waits (``messages.turn_wait_reason``): the soft tool-call
# limit's question, the desktop app, or an `ask_user` question.
PauseReason = Literal["tool_limit", "desktop", "user_choice", "tool_confirm"]


# A handler of one control message on the user channel (``op``): called with the
# user and the decoded message, in a task of its own (it may wait).
UserControlHandler = Callable[[UUID, dict[str, Any]], Awaitable[None]]


class FrameSubscriber(Protocol):
    """Whoever receives a turn's frames (a socket, in the chat endpoint).

    ``send`` may raise: the runner then drops the subscriber and carries on -
    a viewer going away never affects the turn."""

    async def send(self, frame: dict[str, Any]) -> None: ...


@dataclass(frozen=True)
class TurnAddress:
    """Which turn an operation names: the conversation, and optionally the
    claim token of the attempt (None: whatever attempt is current)."""

    conversation_id: UUID
    claim: UUID | None = None


@dataclass(frozen=True)
class TurnSnapshot:
    """What the runner knows of a conversation's turn right now."""

    conversation_id: UUID
    status: RunnerTurnStatus = "idle"
    wait_reason: WaitReason | None = None
    # The frame `turn_id` of the running turn (what its frames carry), so a
    # client that attaches late can follow them.
    turn_id: str | None = None
    user_message_id: UUID | None = None
    # The answer text a client on screen has so far (the turn's
    # `text_chunk` frames, since the turn began or its last `stream_reset`) - what
    # a page reloaded mid-answer shows at once. Empty while queued, between
    # attempts, or when the process that runs the turn could not be asked.
    text: str = ""
    # What the turn is doing now - the latest `progress` frame's
    # `kind` / `server_name` / `persona_name` (no `type`, no `turn_id`), so a
    # page reloaded or a second tab shows the current line, not the generic
    # one. None before the first frame, after answer text began, and while the
    # process that runs the turn could not be asked.
    progress: dict[str, Any] | None = None
    # The persona step of a chained turn the turn is on (the latest `chain_step` frame's
    # `step`; 0 before any): what ``ActiveTurnOut.chain_step`` reports for a turn of this
    # process, from the same memory as the rest of the snapshot.
    chain_step: int = 0

    def frame(self) -> dict[str, Any]:
        """The ``turn_state`` frame of this snapshot."""
        return {
            "type": "turn_state",
            "conversation_id": str(self.conversation_id),
            "status": self.status,
            "wait_reason": self.wait_reason,
            "turn_id": self.turn_id,
            "user_message_id": str(self.user_message_id) if self.user_message_id else None,
            "text": self.text,
            "progress": self.progress,
        }


class TurnContext(Protocol):
    """What a running turn body is given (the engine's whole view of the
    runner). The body never touches a socket."""

    user_id: UUID

    # True when the turn may PAUSE (a real runner turn); a direct call has no
    # runner to hand a paused turn back to, so it never asks.
    can_pause: bool

    # True for a turn a chat runner claimed from the database queue:
    # if the process is shut down while it runs, it is handed back to the queue
    # (kept checkpoint, not counted) instead of ended.
    hands_back: bool

    # The runner that claimed it, else None (a direct call).
    runner_id: UUID | None

    # An object with ``async send_json(frame)`` that never raises: the legacy
    # "websocket" the engine's frame helpers take, backed by ``send``.
    sink: Any

    # True once Stop was requested for this turn.
    @property
    def stop_requested(self) -> bool: ...

    # Why the turn paused (``pause`` was called), else None.
    @property
    def paused_reason(self) -> PauseReason | None: ...

    async def send(self, frame: dict[str, Any]) -> None:
        """Fan *frame* out to the turn's subscribers."""

    def bind_conversation(self, conversation_id: UUID) -> None:
        """The turn's conversation is known (created or loaded): register it,
        so watchers find it and a second prompt is refused."""

    def bind_prompt(self, user_message_id: UUID, claim: UUID, turn_id: str) -> None:
        """The prompt is stored and claimed: the attempt's address and the id
        its frames carry."""

    async def acquire_slot(self, user_limit: int) -> None:
        """Wait (status ``queued``) until the process has a free slot and the
        user is under *user_limit* running turns; then count as running."""

    @property
    def stop_pending(self) -> bool:
        """A Stop reached the turn while it was only storing its outcome (it
        was refused then); if the outcome is a pause, the paused turn is
        stopped."""
        ...

    def pause(self, reason: PauseReason, announce: bool = True) -> None:
        """The turn is paused (its state is stored): release its slot and the
        per-user count at once and let the conversation start a new attempt;
        the task ends right after. From here the closing ``turn_state`` frame
        says ``paused`` instead of ``idle`` - unless *announce* is False (a Stop
        or a newer attempt already took the stored pause: the old task then
        sends no state frame at all)."""

    def set_outcome(self, activity: ConversationActivity | None) -> None:
        """How the turn ended, for the user channel's closing
        ``conversation_activity`` frame (ready, failed or stopped); ``None``:
        read it from the database (a Continue, whose outcome is the rows').
        A turn with a stored prompt that sets none is read the same way; one
        with neither says nothing."""

    def begin_step(self) -> None:
        """A step of a chained turn begins (the turn already ran, and finished, a step
        before it): a Stop is taken again, which ``begin_finishing`` of the step before had
        started refusing."""

    def note_chain_step(self, step: int) -> None:
        """The step of a chained turn this attempt runs (0: the first persona, or a turn that
        is not chained), noted as every step starts - a resumed or reclaimed step has no
        `chain_step` frame - so the turn's snapshot names it."""

    def begin_finishing(self) -> None:
        """The model run is over and the turn now only stores its outcome:
        from here a Stop is refused (``stop`` returns False) and never
        cancels, so the outcome is stored whole and the client simply gets the
        finished answer. A Stop already requested but not yet delivered is
        withdrawn (the answer finished first)."""


TurnBody = Callable[[TurnContext], Awaitable[None]]


@dataclass(frozen=True)
class TurnRequest:
    user_id: UUID
    # None for the first prompt of a new conversation (the id is bound by the
    # body once the conversation exists).
    conversation_id: UUID | None
    # The socket that sent the prompt: it receives the turn's frames even
    # before it watches the conversation.
    origin: FrameSubscriber
    body: TurnBody
    # True: the attempt was claimed from the database queue, which
    # already enforced the user's limit and this process's free slot - it
    # holds its slot from the start and never waits in memory. False: a direct
    # start (tests, a body run outside the queue): ``acquire_slot`` waits.
    claimed: bool = False
    # The chat runner that claimed it (claimed turns only).
    runner_id: UUID | None = None


class TurnInProgressError(Exception):
    """The conversation already has a turn queued or running."""


class RunnerClosingError(Exception):
    """The process is shutting down: no new turn starts."""


class TurnRunner(Protocol):
    """Start, watch, stop and answer-a-pause, by conversation and claim."""

    def start(self, request: TurnRequest) -> None:
        """Run the turn. Raises ``TurnInProgressError`` when the conversation
        has one, ``RunnerClosingError`` during shutdown."""

    async def watch(
        self, user_id: UUID, conversation_id: UUID, subscriber: FrameSubscriber
    ) -> TurnSnapshot:
        """Subscribe *subscriber* to the frames of *user_id*'s turn in the
        conversation (the caller has checked the user owns it) - a turn that
        runs on ANY process (the process follows the conversation's
        bus channel, and has done so when this returns). Returns what THIS
        process knows of the turn; the caller reads the rest from the
        database (``backend.services.active_turns``). Everything is scoped to
        the user: another user's turn that names the same conversation id is a
        different turn."""

    def unwatch(
        self, user_id: UUID, conversation_id: UUID, subscriber: FrameSubscriber
    ) -> None: ...

    def unsubscribe(self, subscriber: FrameSubscriber) -> None:
        """Drop *subscriber* everywhere (its socket closed). Never affects a
        turn."""

    async def stop(self, address: TurnAddress, *, requested_by: UUID) -> bool:
        """Cancel the conversation's turn (queued or running) on behalf of its
        owner, wherever it runs: a turn of another process is reached with a
        control message on the conversation's channel and the answer awaited.
        False when there is none (or *requested_by* is not its owner, or the
        claim does not match, or no process answered). A paused turn has no
        task: stopping it is a database transition (``backend.api.chat_pauses``)."""

    async def ask_state(
        self,
        user_id: UUID,
        conversation_id: UUID,
        turn_id: str | None,
        runner_id: UUID | None = None,
    ) -> tuple[str, dict[str, Any] | None] | None:
        """The text written so far by the turn *turn_id* of the conversation, and
         its latest progress line, which runs on ANOTHER process
        asked once over the bus, from the process that runs it.
         ``(text, progress or None)``, or ``None`` when nobody answers within the
         short timeout (it died, or the turn is between attempts) or the answer
         names another turn - the caller then shows "writing..." with no text.
         A turn held by one of THIS process's chat runners (*runner_id*) is not
         asked about: this process's own snapshot is authoritative."""

    async def publish(
        self,
        user_id: UUID,
        conversation_id: UUID,
        frame: dict[str, Any],
        *,
        exclude: FrameSubscriber | None = None,
    ) -> None:
        """Send *frame* to every watcher of *user_id*'s conversation (but
        *exclude*), for a change that has no turn of its own to carry it (a
        paused turn stopped by its owner)."""

    def snapshot(self, user_id: UUID, conversation_id: UUID) -> TurnSnapshot: ...

    def supersede_paused(self, user_id: UUID, conversation_id: UUID) -> None:
        """A stored pause was taken over (Stop, a new prompt): the paused turn's
        task, if it is still winding down, announces nothing more."""

    async def subscribe_user(self, user_id: UUID, subscriber: FrameSubscriber) -> None:
        """Subscribe *subscriber* (a socket) to the USER CHANNEL of *user_id*
        conversation activity, the seen marker and
        sidebar changes of all their conversations. Every chat socket does this
        on connect (the caller has authenticated it as that user). The user's
        channel on the bus is followed from here on. Dropped by ``unsubscribe``."""

    def publish_user(
        self, user_id: UUID, frame: dict[str, Any], *, exclude: FrameSubscriber | None = None
    ) -> None:
        """Send *frame* to every user-channel subscriber of *user_id* - and no
        one else. Never blocks and never raises: each subscriber has its own
        bounded outbox and sender; one that is slow, dead or full is dropped,
        and the caller (a turn) carries on."""

    # --- the user channel as a control line between processes (the local relay) ---

    def register_user_control(self, op: str, handler: UserControlHandler) -> None:
        """Handle control messages ``op`` that any process sends on a user's
        channel (this process follows it while it has a socket of the user)."""

    def send_user_control(self, user_id: UUID, msg: dict[str, Any]) -> None:
        """Send a control message on *user_id*'s channel to every process."""

    @property
    def process_id(self) -> str:
        """This process's id on the bus (what an answer is addressed to)."""
        ...

    def expect_reply(self, key: str, user_id: UUID) -> asyncio.Future[dict[str, Any]]:
        """A future resolved by the next control message on *user_id*'s channel
        whose ``rid`` is *key*."""
        ...

    def expect_stream(self, key: str, user_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        """Every control message on *user_id*'s channel whose ``rid`` is *key*
        (keepalives and a final answer)."""
        ...

    def forget_reply(self, key: str) -> None: ...

    async def pin_user(self, user_id: UUID, holder: Any) -> None:
        """Follow *user_id*'s channel until ``unpin_user`` (a turn that
        expects an answer on it, with no socket of the user on this process)."""

    async def unpin_user(self, user_id: UUID, holder: Any) -> None: ...

    async def shutdown(self, drain_seconds: float) -> None:
        """Stop accepting turns, give running ones *drain_seconds* to finish,
        then cancel the rest (they keep their checkpoint, like a crash)."""
