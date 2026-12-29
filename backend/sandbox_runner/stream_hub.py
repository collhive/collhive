"""The runner's hub for the live views of the calls in flight.

`CallStream` is one call's (or one session request's) stream: it re-checks every record it is
given against the call's limits (the call's own settings clamped to the hard ceilings, a JPEG's
magic bytes, the rate, the text length) and drops what is over them, keeps ONLY the latest frame
and the latest status line and the counts - never a backlog - and fans each accepted record out
to its viewers. With no viewer it costs nothing but those counters.

`StreamHub` finds a call's stream by sandbox and call id (the route), and `StreamPump` joins a
relay (`stream_channel`) to the stream of the request in flight: it parses what the relay
writes, hands records to the current window, and closes a window only after the relay has handed
over everything written before the request ended. A kept process (a session) has one pump for its
whole life and one window per request: records that arrive between requests, or carry another
request's window, are dropped.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol

from backend.constants import (
    SECRET_SCRUB_MARKER,
    STREAM_DEMAND_WAITING_FRACTION,
    STREAM_DIR_PREFIX,
    STREAM_DRAIN_MAX_BYTES,
    STREAM_DRAIN_MAX_RECORDS,
    STREAM_DRAIN_SLACK_BYTES,
    STREAM_ENDED_REMEMBER_MAX,
    STREAM_ENDED_REMEMBER_SECONDS,
    STREAM_ENV,
    STREAM_ENV_KINDS,
    STREAM_ENV_MAX_FPS,
    STREAM_ENV_MAX_FRAME_BYTES,
    STREAM_LATEST_SLOT_FRAMES,
    STREAM_MAX_FPS_MAX,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_MULTIPART_BOUNDARY,
    STREAM_NEW_RELAY_SECONDS,
    STREAM_PARSE_BURST_SECONDS,
    STREAM_PARSE_CPU_FRACTION,
    STREAM_RAW_BYTES_PER_SECOND,
    STREAM_RECORDS_PER_SECOND,
    STREAM_RELAY_DRAIN_SECONDS,
    STREAM_RELAY_READY_SECONDS,
    STREAM_RESTART_WAIT_SECONDS,
    STREAM_SHARE_BURST_SECONDS,
    STREAM_SHARE_FLOOR_FRACTION,
    STREAM_SPOOL_BACKLOG_FRAMES,
    STREAM_SUBSCRIBER_QUEUE,
    STREAM_SUBSCRIBERS_MAX,
    STREAM_TEXT_MAX_CHARS,
    STREAM_USAGE_WINDOW_SECONDS,
)
from backend.sandbox_runner.schemas import StreamSpec, StreamSummary
from backend.sandbox_runner.stream_channel import (
    JpegSplitter,
    Record,
    RecordParser,
    StreamProtocolError,
)

logger = logging.getLogger(__name__)

_JPEG_MAGIC = b"\xff\xd8\xff"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")

# One item of a viewer's queue: ("frame", jpeg) or ("text", line).
Item = tuple[str, bytes]


class _Bucket:
    """A token bucket: *rate* a second, a burst of up to one second's worth (the exec stream
    delivers in pieces, so frames written evenly can arrive together)."""

    def __init__(
        self, rate: float, clock: Callable[[], float], capacity: float | None = None
    ) -> None:
        self.rate = rate
        self._capacity = max(rate, 1.0) if capacity is None else capacity
        self._tokens = self._capacity
        self._clock = clock
        self._at = clock()

    def take(self, cost: float = 1.0) -> bool:
        now = self._clock()
        self._tokens = min(self._capacity, self._tokens + (now - self._at) * self.rate)
        self._at = now
        if self._tokens >= cost:
            self._tokens -= cost
            return True
        return False


class _Usage:
    """What a relay used lately: an exponentially decaying total over a window."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._value = 0.0
        self._at = clock()

    def add(self, amount: float, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        self._decay(now)
        self._value += amount

    def rate(self, now: float | None = None) -> float:
        """Per second, over the recent window."""
        now = self._clock() if now is None else now
        self._decay(now)
        return self._value / STREAM_USAGE_WINDOW_SECONDS

    def _decay(self, now: float) -> None:
        if now > self._at:
            self._value *= math.exp(-(now - self._at) / STREAM_USAGE_WINDOW_SECONDS)
            self._at = now


class FairBucket:
    """A relay's share of a runner-wide total a second, as a token bucket charged for everything
    read. `charge` returns how long the relay must be left unread so that its share has
    refilled (0 for a poll: nothing charged): it is never refused. A relay starts with nothing,
    so reading is paid for from the first piece."""

    def __init__(self, hub: StreamHub, share: Callable[[float], float]) -> None:
        self._share = share
        self._tokens = 0.0
        self._at = hub.clock()

    def charge(self, cost: float, now: float) -> float:
        share = self._share(now)
        self._tokens = min(
            share * STREAM_SHARE_BURST_SECONDS, self._tokens + (now - self._at) * share
        )
        self._at = now
        self._tokens -= cost
        return max(0.0, -self._tokens) / share


class ParseBudget:
    """The loop time one relay may use: its share of the runner's STREAM_PARSE_CPU_FRACTION of a
    core (max-min fair between the relays, see `StreamHub.share`). The seconds of work (the loop
    thread's CPU time) are charged after the fact, down to one burst of debt; `spent` says the
    share is used up, and the caller then drops what costs work."""

    def __init__(self, hub: StreamHub, share: Callable[[float], float]) -> None:
        self._hub = hub
        self._share = share
        self._tokens = STREAM_PARSE_BURST_SECONDS
        self._at = hub.clock()

    def _refill(self) -> None:
        now = self._hub.clock()
        self._tokens = min(
            STREAM_PARSE_BURST_SECONDS, self._tokens + (now - self._at) * self._share(now)
        )
        self._at = now

    def exhausted(self) -> bool:
        """Spent as of the last use (no refill: the hub reads this while it divides the shares)."""
        return self._tokens <= 0.0

    def spent(self) -> bool:
        self._refill()
        return self._tokens <= 0.0

    def charge(self, seconds: float) -> None:
        self._tokens = max(-STREAM_PARSE_BURST_SECONDS, self._tokens - seconds)


class Subscription:
    """One viewer: a short queue of the newest items; `None` is the end of the call."""

    def __init__(self, stream: CallStream) -> None:
        self._stream = stream
        self.queue: asyncio.Queue[Item | None] = asyncio.Queue(STREAM_SUBSCRIBER_QUEUE + 1)

    def push(self, item: Item | None) -> None:
        # The live view shows the newest: a viewer that falls behind loses its oldest items.
        while self.queue.full():
            self.queue.get_nowait()
        self.queue.put_nowait(item)

    def close(self) -> None:
        self._stream.unsubscribe(self)


class CallStream:
    def __init__(
        self,
        spec: StreamSpec,
        *,
        window: int = 0,
        clock: Callable[[], float] = time.monotonic,
        budget: ParseBudget | None = None,
    ) -> None:
        self.spec = spec
        self.window = window
        self.max_fps = min(spec.max_fps, STREAM_MAX_FPS_MAX)
        self.max_frame_bytes = min(spec.max_frame_bytes, STREAM_MAX_FRAME_BYTES_MAX)
        self.kinds = frozenset(spec.kinds)
        self._clock = clock
        self._started = clock()
        self._frame_rate = _Bucket(self.max_fps, clock)
        self._text_rate = _Bucket(self.max_fps, clock)
        self._splitter = JpegSplitter(self.max_frame_bytes)
        self._budget = budget
        self._viewers: list[Subscription] = []
        self._finished = False
        self.frames_sent = 0
        self.frames_dropped = 0
        self.texts_sent = 0
        self.texts_dropped = 0
        self.bytes = 0
        self.last_frame: bytes | None = None  # the newest frame pushed to viewers
        # The newest valid frame, rate-limited or not (one candidate, a max-size frame at most):
        # what the summary reports, so a burst never leaves an earlier frame as "the last".
        self.newest_frame: bytes | None = None
        self.last_text: str | None = None
        self.broken = False
        # The values the call was given as secrets (its per-call env): a text line that holds one
        # shows ``[secret]`` instead, before it is kept or sent anywhere. A frame is the tool's own
        # picture and is not read.
        self.scrub: tuple[str, ...] = ()

    # -- the records of the call --

    def accept(self, record: Record) -> None:
        """Apply the call's limits to one record; what passes becomes the latest and goes to
        the viewers. A record of another window, or after the end, is ignored."""
        if self._finished or record.window not in (0, self.window):
            return
        if record.kind == "F":
            self._frame(record.data)
        elif record.kind == "S":
            if self._budget is not None and self._budget.spent():
                # The call has used its share of the runner's loop: this chunk is not split.
                self.frames_dropped += 1
                return
            before = self._splitter.dropped
            for frame in self._splitter.feed(record.data):
                self._frame(frame)
            self.frames_dropped += self._splitter.dropped - before
        elif record.kind == "T":
            self._text(record.data)

    def drop(self, record: Record) -> None:
        """A record of this window the runner has no loop time left to handle."""
        if self._finished or record.window not in (0, self.window):
            return
        if record.kind in ("F", "S"):
            self.frames_dropped += 1
        elif record.kind == "T":
            self.texts_dropped += 1

    def _frame(self, data: bytes) -> None:
        if (
            "frame" not in self.kinds
            or not data.startswith(_JPEG_MAGIC)
            or len(data) > self.max_frame_bytes
        ):
            self.frames_dropped += 1
            return
        self.newest_frame = data
        if not self._frame_rate.take():
            self.frames_dropped += 1  # valid, kept as the newest, but not pushed to viewers
            return
        self.frames_sent += 1
        self.bytes += len(data)
        self.last_frame = data
        self._publish(("frame", data))

    def _text(self, data: bytes) -> None:
        line = _CONTROL.sub(" ", data.decode("utf-8", errors="replace")).strip()
        if not line:
            return
        for value in sorted(self.scrub, key=len, reverse=True):
            line = line.replace(value, SECRET_SCRUB_MARKER)
        if "text" not in self.kinds or not self._text_rate.take():
            self.texts_dropped += 1
            return
        line = line[:STREAM_TEXT_MAX_CHARS]
        self.texts_sent += 1
        self.bytes += len(line.encode())
        self.last_text = line
        self._publish(("text", line.encode()))

    # -- the viewers --

    def subscribe(self) -> Subscription | None:
        """A viewer, started with the latest frame and status line. None when the call has its
        viewers at once already (or has ended)."""
        if self._finished or len(self._viewers) >= STREAM_SUBSCRIBERS_MAX:
            return None
        viewer = Subscription(self)
        if self.last_frame is not None:
            viewer.push(("frame", self.last_frame))
        if self.last_text is not None:
            viewer.push(("text", self.last_text.encode()))
        self._viewers.append(viewer)
        return viewer

    def unsubscribe(self, viewer: Subscription) -> None:
        if viewer in self._viewers:
            self._viewers.remove(viewer)

    @property
    def viewers(self) -> int:
        return len(self._viewers)

    def _publish(self, item: Item) -> None:
        for viewer in self._viewers:
            viewer.push(item)

    # -- the end --

    def finish(self) -> StreamSummary:
        """End the stream (its viewers see the end) and report what it carried. Idempotent."""
        if not self._finished:
            self._finished = True
            for viewer in self._viewers:
                viewer.push(None)
            self._viewers.clear()
        return StreamSummary(
            channel="broken" if self.broken else "ok",
            frames_sent=self.frames_sent,
            frames_dropped=self.frames_dropped,
            texts_sent=self.texts_sent,
            texts_dropped=self.texts_dropped,
            bytes=self.bytes,
            duration_seconds=max(self._clock() - self._started, 0.0),
            last_frame=(
                base64.b64encode(self.newest_frame).decode("ascii")
                if self.newest_frame is not None
                else None
            ),
            last_text=self.last_text,
        )


_TOTALS = {
    "raw": float(STREAM_RAW_BYTES_PER_SECOND),
    "records": float(STREAM_RECORDS_PER_SECOND),
    "cpu": STREAM_PARSE_CPU_FRACTION,
}


class StreamHub:
    """The streams of the calls in flight, by sandbox and call id."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._streams: dict[tuple[str, str], CallStream] = {}
        self.clock = clock
        self._pumps: set[StreamPump] = set()
        self._tables: dict[str, tuple[float, dict[StreamPump, float]]] = {}
        # Calls that are over, by (sandbox, call id) -> when: bounded in number and in time, so
        # a viewer that arrives late learns "ended" (410), not "not started yet" (404).
        self._ended: OrderedDict[tuple[str, str], float] = OrderedDict()

    def attach(self, pump: StreamPump) -> None:
        self._pumps.add(pump)

    def detach(self, pump: StreamPump) -> None:
        self._pumps.discard(pump)

    def share(self, pump: StreamPump, resource: str, now: float) -> float:
        """*pump*'s share of a runner-wide *resource* (`raw`, `records`, `cpu`): max-min fair
        (water-filling). A relay that uses less than an equal share frees the rest for the ones
        that want more, so a trickle costs what it uses, not a whole share; a relay that is
        paused, or new, wants everything it can get. Recomputed four times a second."""
        total = _TOTALS[resource]
        at, table = self._tables.get(resource, (-math.inf, {}))
        if not 0 <= now - at < 0.25 or pump not in table:
            table = self._waterfill(resource, total, now)
            self._tables[resource] = (now, table)
        return table.get(pump, total / (len(self._pumps) + 1))

    def _waterfill(self, resource: str, total: float, now: float) -> dict[StreamPump, float]:
        """Max-min fair, and work-conserving: the grants add up to *total* whenever any relay
        wants more. A floor per relay is taken out of the total first (not added on top), then
        the rest is shared by demand; what the satisfied relays leave is handed on, in a second
        pass, to those still hungry (so many trickles cannot idle the runner)."""
        pumps = list(self._pumps)
        if not pumps:
            return {}
        floor = min(total * STREAM_SHARE_FLOOR_FRACTION, total / len(pumps))
        wants = sorted(
            (max(pump.demand(resource, now) - floor, 0.0), index)
            for index, pump in enumerate(pumps)
        )
        left, remaining = len(wants), total - floor * len(pumps)
        out: dict[StreamPump, float] = {}
        for extra, index in wants:
            grant = min(extra, remaining / left)
            out[pumps[index]] = floor + grant
            remaining -= grant
            left -= 1
        # Second pass: when every demand is met and some is left (nobody hungry), it is shared
        # equally, so the grants always add up to the total and a relay that starts asking for
        # more is not held to a stale estimate until the next recomputation.
        if remaining > 1e-9:
            bonus = remaining / len(pumps)
            out = {pump: grant + bonus for pump, grant in out.items()}
        return out

    def open(self, sandbox_id: str, stream: CallStream) -> bool:
        """Register *stream*; False when the sandbox already has a call in flight with its id."""
        key = (sandbox_id, stream.spec.call_id)
        if key in self._streams:
            return False
        self._streams[key] = stream
        self._ended.pop(key, None)  # a call id that runs again is not over
        return True

    def get(self, sandbox_id: str, call_id: str) -> CallStream | None:
        return self._streams.get((sandbox_id, call_id))

    def close(self, sandbox_id: str, stream: CallStream) -> StreamSummary:
        key = (sandbox_id, stream.spec.call_id)
        if self._streams.get(key) is stream:
            del self._streams[key]
        self.note_ended(sandbox_id, stream.spec.call_id)
        return stream.finish()

    def note_ended(self, sandbox_id: str, call_id: str) -> None:
        """Remember that this call is over (also one that ran with no channel at all)."""
        key = (sandbox_id, call_id)
        self._ended.pop(key, None)
        self._ended[key] = self.clock()
        while len(self._ended) > STREAM_ENDED_REMEMBER_MAX:
            self._ended.popitem(last=False)

    def was_ended(self, sandbox_id: str, call_id: str) -> bool:
        """Whether the call ended recently (and is not in flight now)."""
        key = (sandbox_id, call_id)
        at = self._ended.get(key)
        if at is None or key in self._streams:
            return False
        if self.clock() - at > STREAM_ENDED_REMEMBER_SECONDS:
            del self._ended[key]
            return False
        return True

    def drop_sandbox(self, sandbox_id: str) -> None:
        """The sandbox is gone: every call of it ends."""
        for key in [k for k in self._streams if k[0] == sandbox_id]:
            self._streams.pop(key).finish()
            self.note_ended(*key)


class StreamRelay(Protocol):
    """The exec a pump reads: the Docker one (`docker_backend`), or a fake."""

    async def flush(self, window: int) -> None:
        """Ring the end name (the relay answers `E <window>` after everything written before)."""

    async def stop(self) -> None:
        """Stop the relay and remove its directory."""

    def abandon(self) -> None:
        """Let go of its stream; the caller's uid cleanup stops the process."""


# The first callback takes a piece of the relay's output and returns how long to leave it unread.
RelayOpener = Callable[[Callable[[bytes], float], Callable[[], None]], Awaitable[StreamRelay]]


class StreamPump:
    """A relay joined to the stream of the request in flight (see the module docstring)."""

    def __init__(
        self,
        hub: StreamHub,
        sandbox_id: str,
        *,
        work_clock: Callable[[], float] = time.thread_time,
    ) -> None:
        self._hub = hub
        self._sandbox_id = sandbox_id
        self._relay: StreamRelay | None = None
        self._parser = RecordParser()
        self._clock = hub.clock
        # The CPU time of the loop thread, not the wall time: a pause (the garbage collector,
        # another process taking the core) is not what this relay cost.
        self._work_clock = work_clock
        self._budget = ParseBudget(hub, lambda now: hub.share(self, "cpu", now))
        self._used = {name: _Usage(self._clock) for name in _TOTALS}
        self._raw_share = FairBucket(hub, lambda now: hub.share(self, "raw", now))
        self._records_share = FairBucket(hub, lambda now: hub.share(self, "records", now))
        self._born = -math.inf
        self._waiting = _Usage(self._clock)  # seconds it was made to wait, over the last window
        self._owed_until = -math.inf  # when the reader may read again
        # The end-of-call drain reads past the debt, up to this many bytes (None: not draining).
        self._drain_left: int | None = None
        self._drain_records_left = 0
        self._end_window = -1  # the window whose end answer `close_window` is waiting for
        self._stopper: asyncio.Task | None = None
        self._attached = False
        self._ready = asyncio.Event()
        self._end = asyncio.Event()
        self._eof = False
        self._broken = False
        self._window: CallStream | None = None
        self._windows = 0

    @property
    def alive(self) -> bool:
        return self._relay is not None and not self._eof and not self._broken

    async def start(self, opener: RelayOpener) -> bool:
        """Start the relay and wait for it to say it is ready. False (nothing left running)
        when it cannot start or is silent: the call then runs with no channel."""
        self._born = self._clock()
        self._attach()  # its first bytes are charged to a share of its own
        try:
            self._relay = await opener(self._on_data, self._on_eof)
        except Exception as exc:  # noqa: BLE001 - a call must never fail for its channel
            self._detach()
            if _is_gone(exc):
                raise
            logger.warning("the stream relay could not start: %r", exc)
            return False
        try:
            await asyncio.wait_for(self._ready.wait(), STREAM_RELAY_READY_SECONDS)
        except TimeoutError:
            pass
        if self._ready.is_set() and self.alive:
            return True
        # Not stopped by its directory's removal: a relay that never got ready may have been
        # refused a directory that is not its own.
        self.abandon()
        return False

    def open_window(self, spec: StreamSpec) -> CallStream | None:
        """Start the stream of the next request. None when the sandbox has a call with this id
        in flight already (the request then runs with no stream)."""
        self._windows += 1
        stream = CallStream(spec, window=self._windows, clock=self._clock, budget=self._budget)
        if not self._hub.open(self._sandbox_id, stream):
            return None
        self._window = stream
        return stream

    @property
    def window_id(self) -> int:
        return self._windows

    async def close_window(self) -> StreamSummary | None:
        """End the request's stream after the relay has handed over what was written before it
        (bounded), and report it."""
        stream = self._window
        if stream is None:
            return None
        try:
            if self.alive and self._relay is not None:
                # The window stays open while the relay hands over what was written before the
                # request ended; the end answer (tagged with this window, so a late one of an
                # earlier request cannot end this wait) comes after all of it. The debt the
                # reader owes (every read leaves some) must not hide the call's last records, so
                # during the drain the reader is told not to wait. That keeps the caps
                # meaningful because the drain is a one-off per call, bounded in time by
                # STREAM_RELAY_DRAIN_SECONDS, in bytes by the call's own spool backlog and in
                # records by STREAM_DRAIN_MAX_RECORDS (a flood of tiny records is not free
                # either); what it reads is still charged to the share afterwards.
                self._end.clear()
                self._drain_left = min(
                    STREAM_DRAIN_MAX_BYTES,
                    (STREAM_SPOOL_BACKLOG_FRAMES + STREAM_LATEST_SLOT_FRAMES)
                    * stream.max_frame_bytes
                    + STREAM_DRAIN_SLACK_BYTES,
                )
                self._drain_records_left = STREAM_DRAIN_MAX_RECORDS
                self._end_window = stream.window
                try:
                    # ONE bound for the flush and the wait for the end answer: a call that stops
                    # its own relay (so the bell fills) delays its response by at most this.
                    await asyncio.wait_for(
                        self._drain(self._relay, stream.window), STREAM_RELAY_DRAIN_SECONDS
                    )
                except Exception as exc:  # noqa: BLE001 - the drain is best effort
                    if _is_gone(exc):
                        raise
        finally:
            self._drain_left = None
            self._drain_records_left = 0
            self._window = None
        stream.broken = self._broken
        return self._hub.close(self._sandbox_id, stream)

    def demand(self, resource: str, now: float) -> float:
        """What this relay wants of a runner-wide *resource* a second: everything while it is
        new, or hungry (it was kept waiting for at least STREAM_DEMAND_WAITING_FRACTION of the
        last window, or has used its share of the CPU, so it would read more if it could), else
        a little over what it has been using. A trickle's occasional small debt is not hunger."""
        hungry = (
            self._waiting.rate(now) >= STREAM_DEMAND_WAITING_FRACTION or self._budget.exhausted()
        )
        if hungry or now - self._born < STREAM_NEW_RELAY_SECONDS:
            return math.inf
        return (
            1.25 * self._used[resource].rate(now) + _TOTALS[resource] * STREAM_SHARE_FLOOR_FRACTION
        )

    async def _drain(self, relay: StreamRelay, window: int) -> None:
        await relay.flush(window)
        await self._end.wait()

    def _attach(self) -> None:
        if not self._attached:
            self._attached = True
            self._hub.attach(self)

    def _detach(self) -> None:
        if self._attached:
            self._attached = False
            self._hub.detach(self)

    async def stop(self) -> None:
        self._detach()
        relay, self._relay = self._relay, None
        if relay is not None:
            try:
                await relay.stop()
            except Exception:  # noqa: BLE001 - what the uid cleanup does not do, the sandbox end does
                logger.debug("stopping the stream relay failed", exc_info=True)

    def abandon(self) -> None:
        self._detach()
        relay, self._relay = self._relay, None
        if relay is not None:
            relay.abandon()
        stream, self._window = self._window, None
        if stream is not None:
            self._hub.close(self._sandbox_id, stream)

    # -- what the relay writes --

    def _on_eof(self) -> None:
        self._eof = True
        self._ready.set()
        self._end.set()

    def _break(self, why: str) -> None:
        """Close the channel: what it sent so far stands, the rest is never read (its record
        framing is gone once anything is discarded, so there is no resynchronising). The relay's
        stream is let go at once (nothing more is read) and the relay is stopped as the call's
        own identity, so it does not sit blocked on a stream nobody reads."""
        logger.warning("the stream channel was closed: %s", why)
        self._broken = True
        self._parser = RecordParser()
        self._detach()
        relay, self._relay = self._relay, None
        if relay is not None:
            relay.abandon()
            self._stopper = asyncio.ensure_future(self._stop_quietly(relay))
        self._ready.set()
        self._end.set()

    @staticmethod
    async def _stop_quietly(relay: StreamRelay) -> None:
        try:
            await relay.stop()
        except Exception:  # noqa: BLE001 - what the uid cleanup does not, the sandbox end does
            logger.debug("stopping the closed stream relay failed", exc_info=True)

    @property
    def broken(self) -> bool:
        return self._broken

    async def restart(self, opener: RelayOpener) -> bool:
        """A relay for a pump whose channel was closed (a kept process: its environment names
        the same directory, so the process need not restart). Waits for the old relay's stop,
        which removes the directory. False when the new relay cannot start."""
        if self._stopper is not None:
            # The old relay's directory is removed by its stop; a request does not wait long for
            # a stuck one (it runs without the live view, and the restart is tried again later).
            try:
                await asyncio.wait_for(asyncio.shield(self._stopper), STREAM_RESTART_WAIT_SECONDS)
            except TimeoutError:
                return False
            self._stopper = None
        self._parser = RecordParser()
        self._ready = asyncio.Event()
        self._end = asyncio.Event()
        self._eof = False
        self._broken = False
        return await self.start(opener)

    def _on_data(self, data: bytes) -> float:
        """Take one piece of the relay's output (an empty one polls). Returns how long the reader
        should leave the relay unread (seconds): never a close for load, only for malformed
        data. The reader sleeps that long, asks again with an empty piece, and reads only when
        the answer is 0."""
        if self._broken:
            return 0.0
        now = self._clock()
        # Charged before any parsing, against this relay's max-min fair share of each total.
        pause = self._raw_share.charge(len(data), now)
        count = 0
        if data:
            self._used["raw"].add(len(data), now)
            started = self._work_clock()
            try:
                count = self._handle(data)
            finally:
                spent = self._work_clock() - started
                self._budget.charge(spent)
                self._used["cpu"].add(spent, now)
            self._used["records"].add(count, now)
        pause = max(pause, self._records_share.charge(count, now))
        self._owed_until = now + pause
        if pause > 0.0:
            self._waiting.add(min(pause, STREAM_USAGE_WINDOW_SECONDS), now)
        if self._drain_left is not None and self._drain_left > 0 and self._drain_records_left > 0:
            # The end-of-call drain: read now, owe the debt afterwards (see close_window).
            self._drain_left -= len(data)
            self._drain_records_left -= count
            return 0.0
        return 0.0 if self._broken else pause

    def _handle(self, data: bytes) -> int:
        """The number of records *data* completed."""
        try:
            records = self._parser.feed(data)
        except StreamProtocolError as exc:
            self._break(str(exc))
            return 0
        over = self._budget.spent()  # the share of the loop is used up: drop what costs work
        for record in records:
            if record.kind == "R":
                self._ready.set()
            elif record.kind == "E":
                if record.window == self._end_window:
                    self._end.set()
            elif self._window is not None:
                if over:
                    self._window.drop(record)
                else:
                    self._window.accept(record)
        return len(records)


def _is_gone(exc: BaseException) -> bool:
    """Whether *exc* says the sandbox went away (which the caller handles as it does for the
    call itself) rather than a channel that only failed."""
    from pydantic_ai.workspaces import WorkspaceUnavailableError

    return isinstance(exc, WorkspaceUnavailableError)


def stream_directory(key: str) -> str:
    """The channel directory of a call: *key* is a service call's uid or an environment
    command's call id (both safe path text), then a random suffix chosen here: the path is not
    guessable, so another call of the sandbox cannot create it first and deny this one its live
    view. The call learns it from its environment."""
    return f"{STREAM_DIR_PREFIX}{key}-{secrets.token_hex(8)}"


def stream_env(spec: StreamSpec, directory: str) -> dict[str, str]:
    """What a call that may stream is told: where its channel is and the limits it is held to.
    A call that may not stream gets none of these."""
    return {
        STREAM_ENV: directory,
        STREAM_ENV_MAX_FPS: str(min(spec.max_fps, STREAM_MAX_FPS_MAX)),
        STREAM_ENV_MAX_FRAME_BYTES: str(min(spec.max_frame_bytes, STREAM_MAX_FRAME_BYTES_MAX)),
        STREAM_ENV_KINDS: ",".join(spec.kinds),
    }


def payload_stream(spec: StreamSpec, window: int) -> dict[str, object]:
    """The `stream` key of a service call's document: the limits of THIS request and its window,
    which a shim reads (a kept process cannot be told by its environment, fixed at its start)."""
    return {
        "max_fps": min(spec.max_fps, STREAM_MAX_FPS_MAX),
        "max_frame_bytes": min(spec.max_frame_bytes, STREAM_MAX_FRAME_BYTES_MAX),
        "kinds": list(spec.kinds),
        "window": window,
    }


# `GET /sandboxes/{id}/calls/{call_id}/stream`: multipart/x-mixed-replace, a part per item.
BOUNDARY = STREAM_MULTIPART_BOUNDARY
MULTIPART_TYPE = f"multipart/x-mixed-replace; boundary={BOUNDARY}"
STREAM_VIEWERS_FULL_CODE = "stream_viewers_full"
STREAM_ENDED_CODE = "stream_ended"


def multipart_part(kind: str, data: bytes) -> bytes:
    """One part: a frame is `image/jpeg`, a status line `text/plain; charset=utf-8`."""
    content_type = "image/jpeg" if kind == "frame" else "text/plain; charset=utf-8"
    head = f"--{BOUNDARY}\r\nContent-Type: {content_type}\r\nContent-Length: {len(data)}\r\n\r\n"
    return head.encode("ascii") + data + b"\r\n"


async def stream_parts(viewer: Subscription) -> AsyncIterator[bytes]:
    """The body of the stream route: the parts as they come, until the call ends (or the
    viewer goes away, which cancels this and unregisters it)."""
    try:
        while True:
            item = await viewer.queue.get()
            if item is None:
                yield f"--{BOUNDARY}--\r\n".encode("ascii")
                return
            yield multipart_part(*item)
    finally:
        viewer.close()
