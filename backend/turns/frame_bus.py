"""The live frames of chat turns over the bus.

``backend.bus.Bus`` moves opaque bytes. This module is everything the chat
turns put ABOVE it, so a bus backend stays interchangeable:

- **One delivery path.** Every live conversation frame, every user-channel frame
  and every control message goes through the bus - to sockets of this process
  too. The bus calls back into ``_receive``, which hands the frame to the
  process's own fan-out (``deliver_conv`` / ``deliver_user``, supplied by the
  runner). So each subscriber gets each frame exactly once, in order per
  channel, whichever process published it.
- **Encryption.** A payload is sealed with the conversation owner's key
  (``backend.services.bus_crypto``); the owner's id travels in the clear to
  select it, nothing else of the content does.
- **Sequence numbers.** A stream (a turn, or a process's own publishes on a
  channel) numbers its payloads. A receiver drops a number it has already seen
  and, on a jump, delivers the frame and then sends its watchers a ``resync``
  frame: the client re-reads the conversation and the list (the turn's state is
  the database's - ``active_turn``).
- **Large frames.** A sealed payload over the backend's limit is stored in
  ``bus_payloads`` and the notification points at the row.
- **Coalescing.** ``text_chunk`` frames of a stream are merged into one
  notification, flushed every ``BUS_CHUNK_FLUSH_SECONDS`` or at
  ``BUS_CHUNK_FLUSH_BYTES`` and always before any other frame of the channel,
  so order is never changed.
- **Control messages** (Stop from another process, the local relay) share the
  channels as payloads of kind ``c``; they are handed to the runner's handlers
  in tasks of their own, never inline (a handler may wait on a desktop).

A publish holds a pooled connection only for its one statement and never
across a wait. If the bus cannot be reached, local sockets are
still served directly (the sequence gap then resyncs the others).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from backend.bus import Bus, conv_channel, user_channel
from backend.constants import (
    BUS_CHUNK_FLUSH_BYTES,
    BUS_CHUNK_FLUSH_SECONDS,
)
from backend.services.bus_crypto import BusDecryptError, open_sealed, seal
from backend.services.bus_payloads import load_bus_payload, store_bus_payload
from backend.turns.frames import resync_frame

logger = logging.getLogger(__name__)


def _dumps(value: Any) -> str:
    """Compact JSON, non-ASCII kept as is (CJK and accents weigh 2-3 bytes, not
    the 6 of a ``\\uXXXX`` escape)."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _json_len(value: Any) -> int:
    return len(_dumps(value).encode())


def _aad(version: Any, channel: str, user: Any, sid: Any, n: Any, kind: Any, exclude: Any) -> bytes:
    """The authenticated header of a payload: everything around the sealed body
    that a receiver acts on, so none of it can be altered or replayed elsewhere."""
    return f"{version}|{channel}|{user}|{sid}|{n}|{kind}|{exclude or ''}".encode()


ENVELOPE_VERSION = 1
KIND_FRAME = "f"
KIND_CONTROL = "c"
# (channel, stream) pairs a receiver remembers the last sequence number of.
SEEN_STREAMS_MAX = 4096
# (channel, stream) pairs a sender remembers the last number it used for. A
# turn's stream ends with the turn (`end_stream`); a process's own streams are
# bounded here.
SEQ_STREAMS_MAX = 65536
# What the envelope around the sealed body weighs at most (version, owner id,
# stream id, number, kind, exclude token, field names, quotes).
ENVELOPE_OVERHEAD_BYTES = 260
# Nonce and tag of the sealed body.
SEAL_OVERHEAD_BYTES = 28

DeliverConv = Callable[[UUID, UUID, dict[str, Any], str | None], None]
DeliverUser = Callable[[UUID, dict[str, Any], str | None], None]
ControlConv = Callable[[UUID, UUID, dict[str, Any]], Awaitable[None]]
ControlUser = Callable[[UUID, dict[str, Any]], Awaitable[None]]


@dataclass
class _Waiter:
    """An answer awaited by this process: a one-shot future or a stream of
    messages, accepted only from the channel and owner it was expected on."""

    future: asyncio.Future[dict[str, Any]] | None
    queue: asyncio.Queue[dict[str, Any]] | None
    channel: str
    user_id: UUID


@dataclass
class _Item:
    """One thing to publish on a channel."""

    kind: str
    user_id: UUID
    sid: str
    body: dict[str, Any]
    exclude: str | None = None
    # Where a local fallback delivers it when the bus cannot be reached.
    conversation_id: UUID | None = None

    def is_chunk(self) -> bool:
        return self.kind == KIND_FRAME and self.body.get("type") == "text_chunk"

    def merges_with(self, other: _Item) -> bool:
        return (
            self.is_chunk()
            and other.is_chunk()
            and self.sid == other.sid
            and self.exclude == other.exclude
            and self.body.get("turn_id") == other.body.get("turn_id")
            # Chunks that carry an offset merge only when one continues the other,
            # and the merged frame keeps the first offset.
            and (
                "offset" not in self.body
                or self.body["offset"] + len(str(self.body.get("content", "")))
                == other.body.get("offset")
            )
        )


@dataclass
class _Outbound:
    """The ordered sender of one channel: a queue and the task draining it."""

    fb: FrameBus
    channel: str
    queue: asyncio.Queue[_Item] = field(default_factory=asyncio.Queue)
    pending: int = 0
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    carry: _Item | None = None

    def __post_init__(self) -> None:
        self.idle.set()

    def put(self, item: _Item) -> None:
        self.pending += 1
        self.idle.clear()
        self.queue.put_nowait(item)
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())

    def _done(self, count: int) -> None:
        self.pending -= count
        if self.pending <= 0:
            self.pending = 0
            self.idle.set()

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        # Runs while something waits, then ends (no task idles forever; the next
        # `put` starts it again).
        while self.carry is not None or not self.queue.empty():
            item = self.carry
            self.carry = None
            if item is None:
                item = self.queue.get_nowait()
            count = 1
            if item.is_chunk():
                deadline = loop.time() + BUS_CHUNK_FLUSH_SECONDS
                budget = self.fb.chunk_budget
                while _json_len(item.body) < budget:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        nxt = await asyncio.wait_for(self.queue.get(), remaining)
                    except TimeoutError:
                        break
                    merged = None
                    if item.merges_with(nxt):
                        merged = _Item(
                            item.kind,
                            item.user_id,
                            item.sid,
                            {
                                **item.body,
                                "content": str(item.body.get("content", ""))
                                + str(nxt.body.get("content", "")),
                            },
                            item.exclude,
                            item.conversation_id,
                        )
                    if merged is not None and _json_len(merged.body) <= budget:
                        item = merged
                        count += 1
                    else:
                        # Another frame flushes the chunks first, in order - and a
                        # chunk that would not fit the notification waits for the next.
                        self.carry = nxt
                        break
            try:
                await self.fb._send(self.channel, item)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Publishing on %s failed", self.channel)
            finally:
                self._done(count)
        # Idle: forget this sender (the next `put` makes a new one).
        if self.fb._outbound.get(self.channel) is self:
            del self.fb._outbound[self.channel]


class FrameBus:
    def __init__(
        self,
        bus: Bus,
        *,
        deliver_conv: DeliverConv,
        deliver_user: DeliverUser,
        on_conv_control: ControlConv,
        on_user_control: ControlUser,
        process_id: str | None = None,
    ) -> None:
        self.bus = bus
        self.process_id = process_id or uuid4().hex
        # The stream of this process's own publishes that no turn owns.
        self._generation = 0
        self.process_sid = f"p{self.process_id}"
        self._deliver_conv = deliver_conv
        self._deliver_user = deliver_user
        self._on_conv_control = on_conv_control
        self._on_user_control = on_user_control
        self._outbound: dict[str, _Outbound] = {}
        self._seq: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._seen: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._progress = asyncio.Condition()
        self._sub_lock = asyncio.Lock()
        self._conv_holders: dict[UUID, set[Any]] = {}
        self._conv_user: dict[UUID, UUID] = {}
        self._user_holders: dict[UUID, set[Any]] = {}
        self._callbacks: dict[str, Callable[[bytes], Awaitable[None]]] = {}
        self._waiters: dict[str, _Waiter] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        bus.add_gap_listener(self._on_gap)

    @property
    def chunk_budget(self) -> int:
        """The most one merged ``text_chunk`` frame's JSON may weigh so its sealed
        envelope still fits one notification (so CJK, accents and newlines stay
        inline instead of spilling into ``bus_payloads``)."""
        fits = (self.bus.max_payload_bytes - ENVELOPE_OVERHEAD_BYTES) * 3 // 4 - SEAL_OVERHEAD_BYTES
        return max(256, min(BUS_CHUNK_FLUSH_BYTES, fits))

    # --- subscriptions -----------------------------------------------------------

    def _callback_for(self, channel: str) -> Callable[[bytes], Awaitable[None]]:
        callback = self._callbacks.get(channel)
        if callback is None:

            async def callback(raw: bytes, channel: str = channel) -> None:
                await self._receive(channel, raw)

            self._callbacks[channel] = callback
        return callback

    async def want_conv(self, conversation_id: UUID, user_id: UUID, holder: Any) -> None:
        """Follow the conversation's channel while *holder* (any hashable: a
        socket, a turn, a pending request) wants it; returns once the
        subscription is in effect."""
        async with self._sub_lock:
            if self._closed:
                return
            holders = self._conv_holders.setdefault(conversation_id, set())
            first = not holders
            holders.add(holder)
            self._conv_user[conversation_id] = user_id
            if first:
                channel = conv_channel(conversation_id)
                await self.bus.subscribe(channel, self._callback_for(channel))

    async def unwant_conv(self, conversation_id: UUID, holder: Any) -> None:
        async with self._sub_lock:
            holders = self._conv_holders.get(conversation_id)
            if holders is None or holder not in holders:
                return
            holders.discard(holder)
            if holders:
                return
            del self._conv_holders[conversation_id]
            self._conv_user.pop(conversation_id, None)
            channel = conv_channel(conversation_id)
            callback = self._callbacks.pop(channel, None)
            if callback is not None:
                await self.bus.unsubscribe(channel, callback)
            self._forget_streams(channel)

    async def want_user(self, user_id: UUID, holder: Any) -> None:
        async with self._sub_lock:
            if self._closed:
                return
            holders = self._user_holders.setdefault(user_id, set())
            first = not holders
            holders.add(holder)
            if first:
                channel = user_channel(user_id)
                await self.bus.subscribe(channel, self._callback_for(channel))

    async def unwant_user(self, user_id: UUID, holder: Any) -> None:
        async with self._sub_lock:
            holders = self._user_holders.get(user_id)
            if holders is None or holder not in holders:
                return
            holders.discard(holder)
            if holders:
                return
            del self._user_holders[user_id]
            channel = user_channel(user_id)
            callback = self._callbacks.pop(channel, None)
            if callback is not None:
                await self.bus.unsubscribe(channel, callback)
            self._forget_streams(channel)

    def follows_conv(self, conversation_id: UUID) -> bool:
        return bool(self._conv_holders.get(conversation_id))

    def _forget_streams(self, channel: str) -> None:
        for key in [k for k in self._seen if k[0] == channel]:
            del self._seen[key]

    # --- publishing ----------------------------------------------------------------

    def _outbound_for(self, channel: str) -> _Outbound:
        out = self._outbound.get(channel)
        if out is None:
            out = self._outbound[channel] = _Outbound(self, channel)
        return out

    def publish_conv(
        self,
        user_id: UUID,
        conversation_id: UUID,
        frame: dict[str, Any],
        *,
        sid: str | None = None,
        exclude: str | None = None,
    ) -> None:
        """Queue *frame* for the conversation's watchers on every process."""
        self._outbound_for(conv_channel(conversation_id)).put(
            _Item(
                KIND_FRAME,
                user_id,
                sid or self.process_sid,
                frame,
                exclude,
                conversation_id,
            )
        )

    def publish_user(
        self, user_id: UUID, frame: dict[str, Any], *, exclude: str | None = None
    ) -> None:
        """Queue *frame* for every socket of the user on every process."""
        self._outbound_for(user_channel(user_id)).put(
            _Item(KIND_FRAME, user_id, self.process_sid, frame, exclude)
        )

    def control_conv(
        self, user_id: UUID, conversation_id: UUID, msg: dict[str, Any], *, sid: str | None = None
    ) -> None:
        self._outbound_for(conv_channel(conversation_id)).put(
            _Item(
                KIND_CONTROL,
                user_id,
                sid or self.process_sid,
                {**msg, "from": self.process_id},
                None,
                conversation_id,
            )
        )

    def control_user(self, user_id: UUID, msg: dict[str, Any]) -> None:
        self._outbound_for(user_channel(user_id)).put(
            _Item(KIND_CONTROL, user_id, self.process_sid, {**msg, "from": self.process_id})
        )

    def _next_seq(self, channel: str, sid: str) -> int:
        n = self._seq.get((channel, sid), 0) + 1
        self._seq[(channel, sid)] = n
        self._seq.move_to_end((channel, sid))
        evicted_process_stream = False
        while len(self._seq) > SEQ_STREAMS_MAX:
            (_channel, old_sid), _n = self._seq.popitem(last=False)
            evicted_process_stream = evicted_process_stream or old_sid.startswith("p")
        if evicted_process_stream:
            # A process stream forgotten would restart at 1 and be dropped as a
            # duplicate by receivers that remember it: start a new stream instead.
            self._generation += 1
            self.process_sid = f"p{self.process_id}g{self._generation}"
        return n

    def _mark_seen(self, channel: str, sid: str, n: int) -> None:
        key = (channel, sid)
        self._seen[key] = max(self._seen.get(key, 0), n)
        self._seen.move_to_end(key)
        while len(self._seen) > SEEN_STREAMS_MAX:
            self._seen.popitem(last=False)

    async def _send(self, channel: str, item: _Item) -> None:
        if item.sid.startswith("p") and item.sid != self.process_sid:
            item.sid = self.process_sid  # a process stream that was renewed meanwhile
        n = self._next_seq(channel, item.sid)
        delivered_locally = False
        if not self.bus.connected:
            # The bus cannot deliver (its LISTEN connection is down, or a pooler
            # swallows it): this process's own sockets are served directly, once,
            # and a loopback that still arrives is dropped as already seen.
            self._mark_seen(channel, item.sid, n)
            self._deliver_local(item)
            delivered_locally = True
        try:
            payload = await self._build(channel, item, n)
            await self.bus.publish(channel, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # The bus (or the large-frame store) cannot be reached: everyone else
            # resyncs on the next frame's sequence gap.
            logger.warning("Bus publish on %s failed (%s)", channel, exc)
            if not delivered_locally:
                self._mark_seen(channel, item.sid, n)
                self._deliver_local(item)

    def _deliver_local(self, item: _Item) -> None:
        if item.kind != KIND_FRAME:
            return
        if item.conversation_id is not None:
            self._deliver_conv(item.user_id, item.conversation_id, item.body, item.exclude)
        else:
            self._deliver_user(item.user_id, item.body, item.exclude)

    async def _build(self, channel: str, item: _Item, n: int) -> bytes:
        aad = _aad(ENVELOPE_VERSION, channel, item.user_id, item.sid, n, item.kind, item.exclude)
        sealed = seal(item.user_id, _dumps(item.body).encode(), aad)
        head: dict[str, Any] = {
            "v": ENVELOPE_VERSION,
            "u": str(item.user_id),
            "s": item.sid,
            "n": n,
            "k": item.kind,
        }
        if item.exclude:
            head["x"] = item.exclude
        raw = _dumps({**head, "d": base64.b64encode(sealed).decode("ascii")}).encode()
        if len(raw) <= self.bus.max_payload_bytes:
            return raw
        # Too large for one notification: the sealed bytes go to a row and the
        # notification points at it.
        payload_id = await store_bus_payload(sealed)
        return _dumps({**head, "p": str(payload_id)}).encode()

    # --- receiving -------------------------------------------------------------------

    async def _receive(self, channel: str, raw: bytes) -> None:
        try:
            env = json.loads(raw)
            user_id = UUID(env["u"])
            sid = str(env["s"])
            n = int(env["n"])
            kind = env["k"]
            exclude = env.get("x")
            version = env.get("v")
            if channel.startswith("user_") and UUID(channel[len("user_") :]) != user_id:
                raise ValueError("a user channel carries only its own user's payloads")
        except (ValueError, KeyError, TypeError):
            logger.warning("A malformed bus envelope on %s was dropped", channel)
            return
        key = (channel, sid)
        last = self._seen.get(key)
        if last is not None and n <= last:
            return  # a duplicate
        sealed: bytes | None
        try:
            if "p" in env:
                sealed = await load_bus_payload(UUID(env["p"]))
            else:
                sealed = base64.b64decode(env["d"])
        except Exception:
            logger.warning("A bus payload on %s could not be read", channel, exc_info=True)
            sealed = None
        body: dict[str, Any] | None = None
        if sealed is not None:
            try:
                body = json.loads(
                    open_sealed(
                        user_id, sealed, _aad(version, channel, user_id, sid, n, kind, exclude)
                    )
                )
            except (BusDecryptError, ValueError):
                # Not what a sender of ours sealed (tampered header, wrong key):
                # dropped, and it does not move the stream's sequence.
                logger.warning("A bus payload on %s does not open; dropped", channel)
                return
        last = self._seen.get(key)
        if last is not None and n <= last:
            return
        # A stored frame whose row is gone still used its number: a gap.
        gap = body is None or (last is not None and n > last + 1)
        self._mark_seen(channel, sid, n)
        try:
            if body is not None:
                self._dispatch(channel, user_id, kind, body, exclude)
            if gap:
                self._resync_channel(channel, user_id)
        finally:
            async with self._progress:
                self._progress.notify_all()

    def _dispatch(
        self, channel: str, user_id: UUID, kind: str, body: dict[str, Any], exclude: str | None
    ) -> None:
        is_conv = channel.startswith("conv_")
        conversation_id = UUID(channel[len("conv_") :]) if is_conv else None
        if kind == KIND_FRAME:
            if conversation_id is not None:
                self._deliver_conv(user_id, conversation_id, body, exclude)
            else:
                self._deliver_user(user_id, body, exclude)
            return
        # A control message from another process (what this process sent itself
        # comes back through the bus too and is of no interest): an answer to a
        # request of this process resolves its waiter; anything else is a request
        # for this process's handlers.
        if body.get("from") == self.process_id:
            return
        rid = body.get("rid")
        waiter = self._waiters.get(rid) if isinstance(rid, str) else None
        if waiter is not None:
            # Only an answer on the channel and from the owner it was expected on.
            if waiter.channel == channel and waiter.user_id == user_id:
                if waiter.queue is not None:
                    waiter.queue.put_nowait(body)
                elif waiter.future is not None and not waiter.future.done():
                    waiter.future.set_result(body)
            return
        handler: Awaitable[None] = (
            self._on_conv_control(user_id, conversation_id, body)
            if conversation_id is not None
            else self._on_user_control(user_id, body)
        )
        self._spawn(handler)

    def _spawn(self, coro: Awaitable[None]) -> None:
        async def _guard() -> None:
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("A bus control handler failed")

        task = asyncio.create_task(_guard())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _resync_channel(self, channel: str, user_id: UUID) -> None:
        if channel.startswith("conv_"):
            conversation_id = UUID(channel[len("conv_") :])
            self._deliver_conv(user_id, conversation_id, resync_frame(conversation_id), None)
        else:
            self._deliver_user(user_id, resync_frame(None), None)

    def _on_gap(self) -> None:
        """The bus reconnected: anything may have been missed. Every follower
        re-reads (the turn's state is the database's). The seen marks are KEPT: a
        frame served straight to this process's sockets while the bus was down is
        marked, and its own NOTIFY can still land after the new LISTEN - dropping
        the mark would deliver it a second time. A frame genuinely
        missed shows as a sequence jump on the stream's next one: one more resync."""
        for conversation_id, user_id in list(self._conv_user.items()):
            self._deliver_conv(user_id, conversation_id, resync_frame(conversation_id), None)
        for user_id in list(self._user_holders):
            self._deliver_user(user_id, resync_frame(None), None)

    def end_stream(self, sid: str) -> None:
        """A stream (a finished turn) will publish no more: forget its numbering."""
        for key in [k for k in self._seq if k[1] == sid]:
            del self._seq[key]

    # --- requests (a control message and its answer) ---------------------------------

    def expect(
        self, key: str, user_id: UUID, conversation_id: UUID | None = None
    ) -> asyncio.Future[dict[str, Any]]:
        """A future resolved by the next control message whose ``rid`` is *key*
        - an answer addressed to this process, accepted only on the user's
        channel (or the conversation's) and carrying that user's key."""
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        channel = conv_channel(conversation_id) if conversation_id else user_channel(user_id)
        self._waiters[key] = _Waiter(fut, None, channel, user_id)
        return fut

    def expect_stream(self, key: str, user_id: UUID) -> asyncio.Queue[dict[str, Any]]:
        """Every control message with ``rid`` *key* from now on (keepalives and
        a final answer), on the user's channel only."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._waiters[key] = _Waiter(None, queue, user_channel(user_id), user_id)
        return queue

    def forget(self, key: str) -> None:
        waiter = self._waiters.pop(key, None)
        if waiter is not None and waiter.future is not None and not waiter.future.done():
            waiter.future.cancel()

    async def request_conv(
        self, user_id: UUID, conversation_id: UUID, msg: dict[str, Any], timeout: float
    ) -> dict[str, Any] | None:
        """Send *msg* to the conversation's channel and wait for the first
        answer (``None`` when no process answers within *timeout*)."""
        rid = uuid4().hex
        fut = self.expect(rid, user_id, conversation_id)
        holder = ("request", rid)
        try:
            await self.want_conv(conversation_id, user_id, holder)
            self.control_conv(user_id, conversation_id, {**msg, "rid": rid})
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            return None
        finally:
            self.forget(rid)
            await self.unwant_conv(conversation_id, holder)

    def reply_conv(
        self, user_id: UUID, conversation_id: UUID, rid: str, body: dict[str, Any]
    ) -> None:
        self.control_conv(user_id, conversation_id, {**body, "op": "reply", "rid": rid})

    # --- settling ----------------------------------------------------------------------

    async def settle(
        self,
        *,
        conversation_id: UUID | None = None,
        user_id: UUID | None = None,
        sid: str | None = None,
        timeout: float,
    ) -> None:
        """Wait until everything queued for the channel has been published and,
        where this process follows the channel, delivered back to it - so the
        frames of a finished turn have reached its sockets before its task ends."""
        if conversation_id is not None:
            channel = conv_channel(conversation_id)
            followed = self.follows_conv(conversation_id)
        elif user_id is not None:
            channel = user_channel(user_id)
            followed = bool(self._user_holders.get(user_id))
        else:
            raise ValueError("settle needs a conversation or a user")
        sid = sid or self.process_sid
        out = self._outbound.get(channel)

        async def _wait() -> None:
            if out is not None:
                await out.idle.wait()
            if not followed or not self.bus.connected:
                return
            target = self._seq.get((channel, sid), 0)
            async with self._progress:
                await self._progress.wait_for(
                    lambda: (self._seen.get((channel, sid)) or 0) >= target
                )

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(_wait(), timeout)

    async def close(self) -> None:
        self._closed = True
        self.bus.remove_gap_listener(self._on_gap)
        tasks = [o.task for o in self._outbound.values() if o.task is not None]
        tasks.extend(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for waiter in self._waiters.values():
            if waiter.future is not None and not waiter.future.done():
                waiter.future.cancel()
        self._waiters.clear()
        async with self._sub_lock:
            for conversation_id in list(self._conv_holders):
                channel = conv_channel(conversation_id)
                callback = self._callbacks.pop(channel, None)
                if callback is not None:
                    with contextlib.suppress(Exception):
                        await self.bus.unsubscribe(channel, callback)
            for user_id in list(self._user_holders):
                channel = user_channel(user_id)
                callback = self._callbacks.pop(channel, None)
                if callback is not None:
                    with contextlib.suppress(Exception):
                        await self.bus.unsubscribe(channel, callback)
            self._conv_holders.clear()
            self._user_holders.clear()
