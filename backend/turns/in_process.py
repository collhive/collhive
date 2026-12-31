"""The in-process turn runner.

Runs each chat turn as an ``asyncio`` task on this process - the same precedent
as an automation's "Run now" (``backend/automations/manual_run.py``) - detached
from the WebSocket that sent the prompt. A registry built like
``backend/api/relay_registry.py`` maps a conversation to its running turn and
to the subscribers (sockets) watching it:

- ``start`` creates the task and registers the turn (before any await, so a
  second prompt for the same conversation is refused atomically);
- the turn publishes frames through its ``TurnContext``; the runner fans them
  out to the origin socket and every watcher of the conversation, dropping a
  subscriber whose send fails - a viewer going away never touches the turn;
- ``stop`` cancels the turn's task on behalf of its owner; the body decides what
  Stop means for what it had done (``backend/api/chat.py``);
- capacity: ``CHAT_RUNNER_CONCURRENCY`` slots per process and a per-user limit
  of running turns. A turn over either waits in an in-process FIFO
  with status ``queued`` and starts, in order, as a slot frees. A PAUSED turn
  stores its state and calls ``pause``: its slot and per-user count
  are released at once, its task ends, and whoever answers it starts a new
  attempt through ``start`` like any prompt.

The bus: the turn itself still runs on THIS process, but nothing it
says is delivered directly. Every frame - a conversation's live frames and the
user channel - is published on the bus (``backend.turns.frame_bus``) and comes
back to this process's own fan-out through the bus's listener, exactly as it
reaches every other process: one ordering path, each subscriber getting each
frame once. A socket on ANY process that watches the conversation therefore
follows a turn that runs here, and a Stop from any process reaches it as a
control message on the conversation's channel. A process subscribes a
conversation's channel only while one of its sockets watches it or one of its
turns runs it; the user channel while it has a socket of the user.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import Counter
from collections.abc import Callable
from typing import Any
from uuid import UUID, uuid4

from backend.activity.holder import Holder, HolderKind, holder_scope, update_turn_holder
from backend.bus import Bus, BusError, get_bus
from backend.constants import (
    BUS_CONTROL_ACK_TIMEOUT_SECONDS,
    BUS_DELIVERY_BARRIER_SECONDS,
    BUS_SUBSCRIBER_OUTBOX_SIZE,
    CHAT_RUNNER_CONCURRENCY,
    CHAT_TURN_LIVENESS_INTERVAL_SECONDS,
)
from backend.db.constants import ConversationActivity
from backend.telemetry.writer import track_background_write
from backend.turns.frame_bus import FrameBus
from backend.turns.frames import activity_frame
from backend.turns.runner import (
    FrameSubscriber,
    PauseReason,
    RunnerClosingError,
    TurnAddress,
    TurnBody,
    TurnInProgressError,
    TurnRequest,
    TurnSnapshot,
    UserControlHandler,
    WaitReason,
)

logger = logging.getLogger(__name__)

# A subscriber that does not take a frame within this long is dropped (a dead
# peer must not stall the turn, which sends from its own task).
SUBSCRIBER_SEND_TIMEOUT_SECONDS = 10.0

# A Stop that no process answered is asked again this many times in all, this
# long apart, while the database still says the turn runs (a runner that claimed
# it a moment ago may not have its task registered yet).
STOP_ASK_ATTEMPTS = 3
STOP_ASK_RETRY_SECONDS = 0.25


class _Pump:
    """One socket as the runner feeds it: a bounded outbox and the task that
    drains it, in order. Whatever delivers a frame (the bus listener's fan-out)
    only ever ``put_nowait``s, so a slow or dead socket can never hold up a turn
    or another socket; one that falls this far behind, or fails a send, is
    dropped (its client reloads on reconnect). The task runs while frames wait
    and ends when the outbox is empty."""

    def __init__(self, runner: InProcessTurnRunner, target: FrameSubscriber):
        self.runner = runner
        self.target = target
        self.outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue(BUS_SUBSCRIBER_OUTBOX_SIZE)
        self.task: asyncio.Task[None] | None = None

    def offer(self, frame: dict[str, Any]) -> None:
        try:
            self.outbox.put_nowait(frame)
        except asyncio.QueueFull:
            self.runner._drop_subscriber(self.target, close=True)
            return
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        try:
            while not self.outbox.empty():
                frame = self.outbox.get_nowait()
                await asyncio.wait_for(self.target.send(frame), SUBSCRIBER_SEND_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self.runner._drop_subscriber(self.target, close=True)
        except Exception:
            self.runner._drop_subscriber(self.target)


class _Sink:
    """The ``send_json`` object the engine's frame helpers take in place of a
    WebSocket: delivers through the turn, and never raises."""

    def __init__(self, turn: _Turn) -> None:
        self._turn = turn

    async def send_json(self, frame: dict[str, Any]) -> None:
        await self._turn.send(frame)


class _Turn:
    """One running (or queued) turn: its task, address, state and the
    ``TurnContext`` its body is given."""

    def __init__(self, runner: InProcessTurnRunner, request: TurnRequest) -> None:
        self.runner = runner
        self.user_id = request.user_id
        self.origin = request.origin
        self.body: TurnBody = request.body
        self.conversation_id: UUID | None = request.conversation_id
        self.user_message_id: UUID | None = None
        self.claim: UUID | None = None
        self.turn_id: str | None = None
        self.status: str = "queued"
        self.wait_reason: WaitReason | None = None
        self.user_limit: int = 1
        self.slot_held = False
        # A turn claimed from the database queue has no socket that sent it:
        # its frames reach whoever watches the conversation.
        self.origin_gone = request.claimed
        self.claimed = request.claimed
        self.runner_id = request.runner_id
        self.can_pause = True
        self.paused_reason: PauseReason | None = None
        # The turn paused but a Stop/answer took the
        # stored pause first - its task only winds down, saying nothing.
        self.superseded = False
        # A newer attempt or a Stop took this paused turn's place: its task
        # announces no activity of its own any more.
        self.replaced = False
        self.stop_pending = False
        # How the body says the turn ended (user channel's closing frame).
        self.outcome: ConversationActivity | None = None
        # The body asked for the closing activity to be read from the database
        # (a Continue: no prompt of its own, and its outcome is whatever the
        # rows say).
        self.read_outcome = False
        # Cancelled by a shutdown, not a Stop: the turn keeps its checkpoint.
        self.abandoned = False
        self.sink = _Sink(self)
        # The numbering stream of this attempt's frames on the bus, and whether
        # this process already follows the conversation's channel for it.
        self.stream_id = uuid4().hex
        self.following = False
        # The answer text published so far - exactly what a client on
        # screen has (see `note_frame`). One answer per running turn in memory,
        # the same the client already holds; not capped.
        self.text_so_far = ""
        # The latest `progress` frame's payload (see `note_frame`).
        self.progress: dict[str, Any] | None = None
        # The persona step of a chained turn in flight (see `note_frame`).
        self.chain_step = 0
        # The name of the persona that answers (its `routed` frame), for a notification's text.
        self.persona_name: str | None = None
        self.task: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._finishing = False

    # --- TurnContext -----------------------------------------------------

    @property
    def hands_back(self) -> bool:
        return self.claimed

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    async def send(self, frame: dict[str, Any]) -> None:
        await self.runner._fan_out(self, frame)

    def note_frame(self, frame: dict[str, Any]) -> None:
        """Keep the answer text as the turn publishes it: only
        `text_chunk` frames add to it - text a tool round holds back, and a
        consulted persona's text, is never published, so is never kept - and a
        `stream_reset` discards it, as it discards the client's."""
        kind = frame.get("type")
        if kind == "chain_step":
            # The next persona of a chained turn: a new bubble, its own text and line.
            self.text_so_far = ""
            self.progress = None
            self.chain_step = int(frame.get("step") or 0)
        if kind == "routed" and frame.get("persona_name"):
            self.persona_name = str(frame["persona_name"])
        if kind in ("response", "error"):
            # The answer is complete and stored: its text is no longer "so far". Kept, a
            # client that reads the conversation before the next step's `chain_step` frame
            # (or before the turn's task has ended) was handed the finished text as the
            # running turn's snapshot and drew it a second time.
            self.text_so_far = ""
            self.progress = None
        if kind == "text_chunk":
            self.text_so_far += str(frame.get("content") or "")
        elif kind == "stream_reset":
            self.text_so_far = ""
        # The progress line follows the same frames the client's
        # does - set by a `progress` frame, gone once answer text streams or is
        # reset (the client clears it on exactly these).
        if kind == "progress":
            self.progress = {
                k: frame[k] for k in ("kind", "server_name", "persona_name") if k in frame
            }
        elif kind in ("text_chunk", "stream_reset"):
            self.progress = None

    def bind_conversation(self, conversation_id: UUID) -> None:
        self.runner._bind(self, conversation_id)
        update_turn_holder(conversation_id=conversation_id)

    def bind_prompt(self, user_message_id: UUID, claim: UUID, turn_id: str) -> None:
        self.user_message_id = user_message_id
        self.claim = claim
        self.turn_id = turn_id
        update_turn_holder(turn_id=user_message_id)

    async def acquire_slot(self, user_limit: int) -> None:
        await self.runner._acquire(self, user_limit)

    def pause(self, reason: PauseReason, announce: bool = True) -> None:
        if announce:
            self.paused_reason = reason
            # The dot goes out NOW, synchronously, before anything can take the
            # pause: from here a Stop, an answer or a desktop resume may publish
            # its own transition, and a later publish from this turn's closing
            # code (after up to 10 s per slow watcher) would land on top of it.
            self.runner._announce(self, ConversationActivity.NEEDS_INPUT)
        else:
            self.superseded = True
        self.runner._release_slot(self)

    def set_outcome(self, activity: ConversationActivity | None) -> None:
        if activity is None:
            self.read_outcome = True
        else:
            self.outcome = activity

    def begin_step(self) -> None:
        self._finishing = False
        self.stop_pending = False

    def note_chain_step(self, step: int) -> None:
        self.chain_step = step

    def begin_finishing(self) -> None:
        self._finishing = True
        task = self.task
        if self._stop_requested and task is not None and task.cancelling():
            # A Stop landed in the same loop turn the run returned in: its cancel
            # is not delivered yet. The answer finished first - withdraw it.
            task.uncancel()
            self._stop_requested = False

    # --- helpers -----------------------------------------------------------

    def snapshot(self) -> TurnSnapshot:
        assert self.conversation_id is not None
        return TurnSnapshot(
            conversation_id=self.conversation_id,
            status="running" if self.status == "running" else "queued",
            wait_reason=self.wait_reason if self.status == "queued" else None,
            turn_id=self.turn_id,
            user_message_id=self.user_message_id,
            text=self.text_so_far if self.status == "running" else "",
            progress=self.progress if self.status == "running" else None,
            chain_step=self.chain_step,
        )


class InProcessTurnRunner:
    """``TurnRunner`` for turns that run on this process (their frames, Stop and
    the rest travel over the bus, so any process can watch and steer them)."""

    def __init__(
        self, concurrency: int = CHAT_RUNNER_CONCURRENCY, *, bus: Bus | None = None
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self._cap = concurrency
        self._bus = bus
        self._frame_bus: FrameBus | None = None
        self._turns: set[_Turn] = set()
        # Everything is keyed by (user, conversation): a prompt that names
        # somebody else's conversation id registers under ITS caller's key, so
        # it never blocks, shows up in, or fans out to the owner's turn.
        self._by_conversation: dict[tuple[UUID, UUID], _Turn] = {}
        self._watchers: dict[tuple[UUID, UUID], list[FrameSubscriber]] = {}
        # The user channel: user -> the sockets on it.
        self._user_subs: dict[UUID, list[FrameSubscriber]] = {}
        # One pump (outbox + sender) per socket, by identity.
        self._pumps: dict[int, _Pump] = {}
        self._user_control: dict[str, UserControlHandler] = {}
        self._background: set[asyncio.Task[None]] = set()
        self._running = 0
        self._running_by_user: Counter[UUID] = Counter()
        self._waiters: list[tuple[_Turn, asyncio.Future[None]]] = []
        self._closing = False
        # Called (synchronously) whenever a slot is given back: the chat runner
        # wakes to claim another turn.
        self.slot_listeners: list[Callable[[], None]] = []
        # The ids of the chat runners of this process: a queued turn
        # claimed by one of them runs here.
        self.local_runner_ids: set[UUID] = set()

    # --- the bus -------------------------------------------------------------

    @property
    def frame_bus(self) -> FrameBus:
        """This process's frames-over-the-bus layer, created on first use on
        the process's bus (``backend.bus.get_bus()``)."""
        if self._frame_bus is None:
            self._frame_bus = FrameBus(
                self._bus or get_bus(),
                deliver_conv=self._deliver_conv,
                deliver_user=self._deliver_user,
                on_conv_control=self._on_conv_control,
                on_user_control=self._on_user_control,
            )
        return self._frame_bus

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _token(self, subscriber: FrameSubscriber) -> str:
        return f"{self.frame_bus.process_id}:{id(subscriber)}"

    def _is_excluded(self, subscriber: FrameSubscriber, exclude: str | None) -> bool:
        return exclude is not None and exclude == self._token(subscriber)

    def _pump_for(self, subscriber: FrameSubscriber) -> _Pump:
        pump = self._pumps.get(id(subscriber))
        if pump is None or pump.target is not subscriber:
            pump = self._pumps[id(subscriber)] = _Pump(self, subscriber)
        return pump

    def _drop_subscriber(self, subscriber: FrameSubscriber, *, close: bool = False) -> None:
        """A socket failed, fell behind or closed: it receives nothing more.
        A turn it sent goes on without it. A socket dropped for being SLOW is also
        closed (1011), so its client reconnects and re-reads instead of showing a
        stream that silently stopped."""
        if close:
            closer = getattr(subscriber, "close", None)
            if closer is not None:
                self._spawn(self._close_subscriber(closer))
        for user_id, conversation_id in list(self._watchers):
            self.unwatch(user_id, conversation_id, subscriber)
        for turn in self._turns:
            if turn.origin is subscriber:
                turn.origin_gone = True
        for user_id, subs in list(self._user_subs.items()):
            if subscriber in subs:
                subs.remove(subscriber)
                if not subs:
                    del self._user_subs[user_id]
                self._spawn(self.frame_bus.unwant_user(user_id, ("socket", id(subscriber))))
        pump = self._pumps.pop(id(subscriber), None)
        if pump is not None and pump.target is subscriber:
            current = asyncio.current_task()
            if pump.task is not None and pump.task is not current and not pump.task.done():
                pump.task.cancel()

    async def _close_subscriber(self, closer: Any) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(closer(1011), 5.0)

    def _deliver_conv(
        self, user_id: UUID, conversation_id: UUID, frame: dict[str, Any], exclude: str | None
    ) -> None:
        """A conversation frame came off the bus: to the sockets of this
        process watching it, and to the origin of its turn running here."""
        recipients: list[FrameSubscriber] = list(self._watchers.get((user_id, conversation_id), []))
        for turn in self._turns:
            if (
                turn.user_id == user_id
                and turn.conversation_id == conversation_id
                and not turn.origin_gone
                and turn.origin not in recipients
            ):
                recipients.append(turn.origin)
        for subscriber in recipients:
            if not self._is_excluded(subscriber, exclude):
                self._pump_for(subscriber).offer(frame)

    def _deliver_user(self, user_id: UUID, frame: dict[str, Any], exclude: str | None) -> None:
        for subscriber in list(self._user_subs.get(user_id, [])):
            if not self._is_excluded(subscriber, exclude):
                self._pump_for(subscriber).offer(frame)

    async def _on_conv_control(
        self, user_id: UUID, conversation_id: UUID, msg: dict[str, Any]
    ) -> None:
        """A control message for the conversation's turn, from any process."""
        rid = msg.get("rid")
        if msg.get("op") == "snapshot":
            # Another process asks for the text so far of the turn
            # this process runs. Answered only by the process that runs THAT
            # turn (the conversation's running turn, with this turn id); any
            # other stays silent, and the asker falls back to "writing...".
            turn = self._by_conversation.get((user_id, conversation_id))
            if (
                turn is not None
                and isinstance(rid, str)
                and turn.status == "running"
                and turn.paused_reason is None
                and not turn.superseded
                and turn.turn_id is not None
                and turn.turn_id == msg.get("turn_id")
            ):
                self.frame_bus.reply_conv(
                    user_id,
                    conversation_id,
                    rid,
                    {
                        "turn_id": turn.turn_id,
                        "text": turn.text_so_far,
                        "progress": turn.progress,
                    },
                )
            return
        if msg.get("op") != "stop":
            return
        claim = None
        if msg.get("claim"):
            with contextlib.suppress(ValueError):
                claim = UUID(str(msg["claim"]))
        stopped = self._stop_local(user_id, conversation_id, claim)
        if stopped is not None and isinstance(rid, str):
            self.frame_bus.reply_conv(user_id, conversation_id, rid, {"ok": stopped})

    async def _on_user_control(self, user_id: UUID, msg: dict[str, Any]) -> None:
        handler = self._user_control.get(str(msg.get("op")))
        if handler is not None:
            await handler(user_id, msg)

    # --- control messages on the user channel (the local relay) -----------

    def register_user_control(self, op: str, handler: UserControlHandler) -> None:
        self._user_control[op] = handler

    def send_user_control(self, user_id: UUID, msg: dict[str, Any]) -> None:
        self.frame_bus.control_user(user_id, msg)

    @property
    def process_id(self) -> str:
        return self.frame_bus.process_id

    def expect_reply(self, key: str, user_id: UUID) -> asyncio.Future[dict[str, Any]]:
        return self.frame_bus.expect(key, user_id)

    def expect_stream(self, key: str, user_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        return self.frame_bus.expect_stream(key, user_id)

    def forget_reply(self, key: str) -> None:
        self.frame_bus.forget(key)

    async def pin_user(self, user_id: UUID, holder: Any) -> None:
        await self.frame_bus.want_user(user_id, ("pin", holder))

    async def unpin_user(self, user_id: UUID, holder: Any) -> None:
        await self.frame_bus.unwant_user(user_id, ("pin", holder))

    # --- introspection (tests, and the future activity page) -----------

    @property
    def capacity(self) -> int:
        """The slot cap of this process's runner."""
        return self._cap

    @property
    def running_count(self) -> int:
        return self._running

    @property
    def queued_count(self) -> int:
        return len(self._waiters)

    async def wait_idle(self, timeout: float = 30.0) -> None:
        """Wait until no turn is queued or running (tests; a graceful stop)."""
        tasks = [t.task for t in self._turns if t.task is not None and not t.task.done()]
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    def running_for(self, user_id: UUID) -> int:
        return self._running_by_user[user_id]

    # --- TurnRunner ---------------------------------------------------------

    def start(self, request: TurnRequest) -> None:
        if self._closing:
            raise RunnerClosingError("the server is shutting down")
        key = (request.user_id, request.conversation_id)
        existing = self._by_conversation.get(key) if request.conversation_id is not None else None
        if existing is not None and (existing.paused_reason is not None or existing.superseded):
            # A turn that paused is already stored as paused: its task is only
            # finishing, so the conversation is free for its next attempt - and
            # the old task announces nothing more.
            existing.replaced = True
            del self._by_conversation[key]
            existing = None
        if existing is not None:
            raise TurnInProgressError(str(request.conversation_id))
        turn = _Turn(self, request)
        self._turns.add(turn)
        if request.conversation_id is not None:
            self._by_conversation[key] = turn
        if request.claimed:
            # The queue claim already checked the user's limit and this
            # process's free slot: the turn holds its slot from here.
            turn.user_limit = 0
            self._grant(turn)
        turn.task = asyncio.create_task(self._run(turn))
        turn.task.add_done_callback(lambda _t, turn=turn: self._cleanup(turn))

    async def watch(
        self, user_id: UUID, conversation_id: UUID, subscriber: FrameSubscriber
    ) -> TurnSnapshot:
        watchers = self._watchers.setdefault((user_id, conversation_id), [])
        if subscriber not in watchers:
            watchers.append(subscriber)
        # Follow the channel BEFORE the caller reads the state, so no frame falls
        # between the state it reads and the frames it then receives.
        await self.frame_bus.want_conv(conversation_id, user_id, ("watch", id(subscriber)))
        return self.snapshot(user_id, conversation_id)

    def unwatch(self, user_id: UUID, conversation_id: UUID, subscriber: FrameSubscriber) -> None:
        key = (user_id, conversation_id)
        watchers = self._watchers.get(key)
        if watchers is None:
            return
        with contextlib.suppress(ValueError):
            watchers.remove(subscriber)
        if not watchers:
            del self._watchers[key]
        self._spawn(self.frame_bus.unwant_conv(conversation_id, ("watch", id(subscriber))))

    def unsubscribe(self, subscriber: FrameSubscriber) -> None:
        self._drop_subscriber(subscriber)

    # --- the user channel ---------------------------

    async def subscribe_user(self, user_id: UUID, subscriber: FrameSubscriber) -> None:
        subs = self._user_subs.setdefault(user_id, [])
        if subscriber not in subs:
            subs.append(subscriber)
        await self.frame_bus.want_user(user_id, ("socket", id(subscriber)))

    def publish_user(
        self, user_id: UUID, frame: dict[str, Any], *, exclude: FrameSubscriber | None = None
    ) -> None:
        try:
            fb = self.frame_bus
        except BusError:
            # A process that runs no chat and started no bus (a worker): nobody
            # of this process's follows the user channel; there is nothing to say.
            logger.debug("publish_user dropped: no bus in this process")
            return
        token = self._token(exclude) if exclude is not None else None
        fb.publish_user(user_id, frame, exclude=token)

    def _announce(self, turn: _Turn, activity: ConversationActivity) -> None:
        if turn.conversation_id is not None:
            self.publish_user(turn.user_id, activity_frame(turn.conversation_id, activity))
            self._notify_device(turn, activity)

    def _notify_device(self, turn: _Turn, activity: ConversationActivity | None) -> None:
        """A phone or desktop notification for the turn's end or pause, from a task of its own: a
        slow or failing push service never delays the turn (``push_notifications`` catches
        everything it raises). The dot is unchanged; this adds the notification on top of it."""
        if turn.conversation_id is None:
            return
        from backend.services import push_notifications as push

        if activity is ConversationActivity.READY:
            kind = push.PushKind.ANSWER
        elif activity is ConversationActivity.FAILED:
            kind = push.PushKind.FAILED
        elif activity is ConversationActivity.NEEDS_INPUT:
            kind = push.kind_of_pause(turn.paused_reason)
        else:
            return
        if kind is None:
            return
        task = asyncio.create_task(
            push.notify_turn(turn.user_id, turn.conversation_id, kind, turn.persona_name)
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        # Shutdown and every test's teardown await it like an audit write: it holds a database
        # session, which must not be cancelled inside a transaction.
        track_background_write(task)

    def supersede_paused(self, user_id: UUID, conversation_id: UUID) -> None:
        turn = self._by_conversation.get((user_id, conversation_id))
        if turn is not None and turn.paused_reason is not None:
            turn.replaced = True

    def _stop_local(self, user_id: UUID, conversation_id: UUID, claim: UUID | None) -> bool | None:
        """Stop the turn THIS process runs for the conversation. None: this
        process has none (another may); otherwise whether the Stop was taken."""
        turn = self._by_conversation.get((user_id, conversation_id))
        if turn is None:
            return None
        if claim is not None and turn.claim is not None and claim != turn.claim:
            return False
        if turn.task is None or turn.task.done() or turn._finishing:
            if turn.task is not None and not turn.task.done() and turn._finishing:
                # A Stop while the turn only stores its outcome is refused - but
                # remembered, in case that outcome is a pause.
                turn.stop_pending = True
            return False
        if turn.paused_reason is not None:
            return False
        if not turn._stop_requested:
            turn._stop_requested = True
            turn.task.cancel()
        return True

    async def stop(self, address: TurnAddress, *, requested_by: UUID) -> bool:
        stopped = self._stop_local(requested_by, address.conversation_id, address.claim)
        if stopped is not None:
            return stopped
        # Not a turn of this process. If the database says one runs (or waits)
        # for the conversation, another process owns it: ask it over the bus.
        from backend.services.active_turns import read_live_turn

        live = await read_live_turn(requested_by, address.conversation_id)
        if live is None:
            return False
        # A runner that claimed the turn a moment ago may not have registered
        # its task yet (or the owner's LISTEN is mid-reconnect): ask again a
        # couple of times while the database still says it runs.
        for attempt in range(STOP_ASK_ATTEMPTS):
            reply = await self.frame_bus.request_conv(
                requested_by,
                address.conversation_id,
                {"op": "stop", "claim": str(address.claim) if address.claim else None},
                BUS_CONTROL_ACK_TIMEOUT_SECONDS,
            )
            if reply is not None:
                return bool(reply.get("ok"))
            if attempt + 1 < STOP_ASK_ATTEMPTS:
                await asyncio.sleep(STOP_ASK_RETRY_SECONDS)
                if await read_live_turn(requested_by, address.conversation_id) is None:
                    return False
        return False

    async def ask_state(
        self,
        user_id: UUID,
        conversation_id: UUID,
        turn_id: str | None,
        runner_id: UUID | None = None,
    ) -> tuple[str, dict[str, Any] | None] | None:
        if turn_id is None:
            return None
        if runner_id is not None and runner_id in self.local_runner_ids:
            # This process runs it: its own message would be ignored, and the
            # local snapshot already said what it knows.
            return None
        # One attempt: a late joiner must not wait long, and "writing..." with no
        # text is an acceptable answer.
        reply = await self.frame_bus.request_conv(
            user_id,
            conversation_id,
            {"op": "snapshot", "turn_id": turn_id},
            BUS_CONTROL_ACK_TIMEOUT_SECONDS,
        )
        if reply is None or reply.get("turn_id") != turn_id:
            return None
        text = reply.get("text")
        if not isinstance(text, str):
            return None
        progress = reply.get("progress")
        return text, progress if isinstance(progress, dict) else None

    async def publish(
        self,
        user_id: UUID,
        conversation_id: UUID,
        frame: dict[str, Any],
        *,
        exclude: FrameSubscriber | None = None,
    ) -> None:
        self.frame_bus.publish_conv(
            user_id,
            conversation_id,
            frame,
            exclude=self._token(exclude) if exclude is not None else None,
        )

    def snapshot(self, user_id: UUID, conversation_id: UUID) -> TurnSnapshot:
        turn = self._by_conversation.get((user_id, conversation_id))
        if turn is None or turn.paused_reason is not None or turn.superseded:
            return TurnSnapshot(conversation_id=conversation_id)
        return turn.snapshot()

    async def shutdown(self, drain_seconds: float) -> None:
        self._closing = True
        try:
            await self._drain(drain_seconds)
        finally:
            # The closing-activity reads of ended turns hold a connection while
            # they run: none outlives the runner.
            background = list(self._background)
            for task in background:
                task.cancel()
            if background:
                await asyncio.gather(*background, return_exceptions=True)
            pump_tasks = [p.task for p in self._pumps.values() if p.task is not None]
            for task in pump_tasks:
                task.cancel()
            await asyncio.gather(*pump_tasks, return_exceptions=True)
            self._pumps.clear()
            self._user_subs.clear()
            self._watchers.clear()
            if self._frame_bus is not None:
                await self._frame_bus.close()

    async def _drain(self, drain_seconds: float) -> None:
        tasks = [t.task for t in self._turns if t.task is not None and not t.task.done()]
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=drain_seconds)
        if not pending:
            return
        logger.warning(
            "chat turn drain: %d turn(s) still running after %.1fs - cancelling them "
            "(each keeps its checkpoint and offers Continue)",
            len(pending),
            drain_seconds,
        )
        for task in pending:
            task.cancel()
        await asyncio.wait(pending, timeout=0.5)

    # --- internals ----------------------------------------------------------

    async def _follow(self, turn: _Turn) -> None:
        """Follow the turn's conversation channel (its own frames come back
        through it to the origin socket, and a Stop arrives on it)."""
        if turn.conversation_id is not None and not turn.following:
            turn.following = True
            await self.frame_bus.want_conv(
                turn.conversation_id, turn.user_id, ("turn", turn.stream_id)
            )

    async def _liveness(self, turn: _Turn) -> None:
        """While the turn lives, tell its followers so (a small frame each beat):
        a client following a turn it did not start re-reads the conversation when
        these stop, which is how it learns the process running it died."""
        while True:
            await asyncio.sleep(CHAT_TURN_LIVENESS_INTERVAL_SECONDS)
            if (
                turn.conversation_id is not None
                and turn.user_message_id is not None
                and turn.paused_reason is None
                and not turn.superseded
            ):
                self.frame_bus.publish_conv(
                    turn.user_id,
                    turn.conversation_id,
                    {
                        "type": "turn_alive",
                        "conversation_id": str(turn.conversation_id),
                        "turn_id": turn.turn_id,
                    },
                    sid=turn.stream_id,
                )

    async def _run(self, turn: _Turn) -> None:
        # Whose work holds the connections and calls of this task.
        with holder_scope(
            Holder(
                kind=HolderKind.TURN,
                user_id=turn.user_id,
                conversation_id=turn.conversation_id,
                turn_id=turn.user_message_id,
                label="chat turn",
            )
        ):
            await self._run_as_holder(turn)

    async def _run_as_holder(self, turn: _Turn) -> None:
        alive = asyncio.create_task(self._liveness(turn))
        try:
            await self._follow(turn)
            await turn.body(turn)
        except asyncio.CancelledError:
            if not turn.stop_requested:
                turn.abandoned = True
                raise
            # A Stop the body did not handle itself: the turn just ends.
            task = asyncio.current_task()
            if task is not None:
                while task.cancelling():
                    task.uncancel()
        except Exception:
            logger.exception("Unhandled exception in a chat turn")
            await self._fan_out(
                turn,
                {
                    "type": "error",
                    "code": "internal_error",
                    "detail": "An unexpected error occurred processing your request.",
                },
            )
        finally:
            alive.cancel()
            if turn.paused_reason is not None and turn.conversation_id is not None:
                # The socket that sent the prompt keeps following the
                # conversation while it waits (another device may answer).
                if not turn.origin_gone:
                    await self.watch(turn.user_id, turn.conversation_id, turn.origin)
            handed_back = turn.abandoned and turn.claimed
            if turn.conversation_id is not None and not turn.superseded and not handed_back:
                # (A claimed turn cancelled by a shutdown goes back on the queue:
                # whoever takes it next says what it is doing.)
                with contextlib.suppress(Exception):
                    await self._fan_out(
                        turn,
                        {
                            "type": "turn_state",
                            "conversation_id": str(turn.conversation_id),
                            "status": "paused" if turn.paused_reason else "idle",
                            "wait_reason": turn.paused_reason,
                            "turn_id": turn.turn_id,
                            "user_message_id": (
                                str(turn.user_message_id) if turn.user_message_id else None
                            ),
                            "text": "",
                        },
                    )
                self._announce_end(turn)
            await self._settle(turn)

    async def _settle(self, turn: _Turn) -> None:
        """Everything the turn published has reached this process's sockets
        before its task ends (its origin socket never misses the closing frames)."""
        # A turn cancelled by a shutdown has no time to wait for deliveries: the
        # shutdown's own budget bounds it.
        timeout = 0.2 if (turn.abandoned or self._closing) else BUS_DELIVERY_BARRIER_SECONDS
        with contextlib.suppress(Exception):
            if turn.conversation_id is not None:
                await self.frame_bus.settle(
                    conversation_id=turn.conversation_id, sid=turn.stream_id, timeout=timeout
                )
                self.frame_bus.end_stream(turn.stream_id)
            await self.frame_bus.settle(user_id=turn.user_id, timeout=timeout)

    def _announce_end(self, turn: _Turn) -> None:
        """The user channel's closing ``conversation_activity`` of a turn: paused
        (needs input), or the outcome the body set; with none set, the activity
        is read from the database in a task of its own (the turn's task is not
        held up by it). A turn cancelled by a shutdown says nothing (it keeps
        its checkpoint and the next process reports it)."""
        if turn.abandoned or turn.replaced or turn.conversation_id is None:
            return
        if turn.paused_reason is not None:
            return  # announced by `pause`, when it happened
        if turn.outcome is not None:
            self._announce(turn, turn.outcome)
        elif turn.read_outcome or turn.user_message_id is not None:
            # A stored prompt whose body set no outcome (it crashed): the rows
            # say how it ended.
            self._spawn(self._announce_from_database(turn))

    async def _announce_from_database(self, turn: _Turn) -> None:
        from backend.services.conversation_activity import conversation_activity

        assert turn.conversation_id is not None
        try:
            activity = await conversation_activity(turn.user_id, turn.conversation_id, runner=False)
        except Exception:
            logger.warning("Reading a conversation's activity failed", exc_info=True)
            return
        newer = self._by_conversation.get((turn.user_id, turn.conversation_id))
        if newer is not None and newer is not turn:
            return  # a newer turn already owns the dot
        self.publish_user(turn.user_id, activity_frame(turn.conversation_id, activity))
        self._notify_device(turn, activity)

    def _cleanup(self, turn: _Turn) -> None:
        self._turns.discard(turn)
        conversation_freed = False
        if (
            turn.conversation_id is not None
            and self._by_conversation.get((turn.user_id, turn.conversation_id)) is turn
        ):
            del self._by_conversation[(turn.user_id, turn.conversation_id)]
            conversation_freed = True
        self._waiters = [(t, f) for t, f in self._waiters if t is not turn]
        slot_was_held = turn.slot_held
        self._release_slot(turn)
        if conversation_freed and not slot_was_held:
            # A paused turn gave its slot back earlier; its conversation is only
            # free now. An attempt a runner claimed for it and handed back is
            # claimable again, so wake the runners.
            for listener in self.slot_listeners:
                listener()
        if turn.following and turn.conversation_id is not None and not self._closing:
            self._spawn(self.frame_bus.unwant_conv(turn.conversation_id, ("turn", turn.stream_id)))

    def _release_slot(self, turn: _Turn) -> None:
        """Give back the turn's slot and per-user count (if it holds them) and
        start whoever was waiting for them."""
        if turn.slot_held:
            turn.slot_held = False
            self._running -= 1
            self._running_by_user[turn.user_id] -= 1
            if self._running_by_user[turn.user_id] <= 0:
                del self._running_by_user[turn.user_id]
            for listener in self.slot_listeners:
                listener()
        self._pump()

    def _bind(self, turn: _Turn, conversation_id: UUID) -> None:
        if turn.conversation_id is None:
            turn.conversation_id = conversation_id
            self._by_conversation[(turn.user_id, conversation_id)] = turn

    async def _fan_out(self, turn: _Turn, frame: dict[str, Any]) -> None:
        # The single place a turn's frames are published: the kept text follows.
        turn.note_frame(frame)
        if turn.conversation_id is None:
            # The conversation does not exist yet: only the socket that sent
            # the prompt can be told (no other process can be watching it).
            if not turn.origin_gone:
                self._pump_for(turn.origin).offer(frame)
            return
        await self._follow(turn)
        self.frame_bus.publish_conv(turn.user_id, turn.conversation_id, frame, sid=turn.stream_id)

    # --- capacity ----------------------------------------------

    def _wait_reason(self, turn: _Turn) -> WaitReason:
        if self._running_by_user[turn.user_id] >= turn.user_limit:
            return "user_limit"
        return "capacity"

    def _can_start(self, turn: _Turn) -> bool:
        return self._running < self._cap and self._running_by_user[turn.user_id] < turn.user_limit

    def _grant(self, turn: _Turn) -> None:
        turn.slot_held = True
        turn.status = "running"
        turn.wait_reason = None
        self._running += 1
        self._running_by_user[turn.user_id] += 1

    def _pump(self) -> None:
        """Start waiting turns, in order, that now fit."""
        for entry in list(self._waiters):
            turn, future = entry
            if future.done():
                self._waiters.remove(entry)
            elif self._can_start(turn):
                self._grant(turn)
                self._waiters.remove(entry)
                future.set_result(None)

    async def _state_frame(self, turn: _Turn) -> None:
        if turn.conversation_id is not None:
            await self._fan_out(turn, turn.snapshot().frame())

    async def _acquire(self, turn: _Turn, user_limit: int) -> None:
        if turn.claimed:
            # Claimed from the queue: the slot and the user's count are already
            # held (`start`); only the clients are told it is running now.
            self._announce(turn, ConversationActivity.BUSY)
            await self._state_frame(turn)
            return
        turn.user_limit = max(1, user_limit)
        # Queued or running, the dot is the same.
        self._announce(turn, ConversationActivity.BUSY)
        if self._can_start(turn):
            self._grant(turn)
            await self._state_frame(turn)
            return
        turn.status = "queued"
        turn.wait_reason = self._wait_reason(turn)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((turn, future))
        await self._state_frame(turn)
        try:
            await future
        except asyncio.CancelledError:
            self._waiters = [(t, f) for t, f in self._waiters if f is not future]
            raise
        await self._state_frame(turn)
