"""The runner's hub for live views: the limits it re-checks, what it keeps, its viewers, the
pump that joins a relay to a request's window, and the route."""

from __future__ import annotations

import asyncio
import base64

import pytest

from backend import constants
from backend.constants import (
    STREAM_DRAIN_MAX_BYTES,
    STREAM_DRAIN_MAX_RECORDS,
    STREAM_PARSE_BURST_SECONDS,
    STREAM_PARSE_CPU_FRACTION,
    STREAM_PAUSE_MAX_SECONDS,
    STREAM_RAW_BYTES_PER_SECOND,
    STREAM_RECORDS_PER_SECOND,
    STREAM_SPOOL_BACKLOG_FILES,
    STREAM_SPOOL_BACKLOG_FRAMES,
    STREAM_SUBSCRIBER_QUEUE,
    STREAM_SUBSCRIBERS_MAX,
    STREAM_TEXT_MAX_CHARS,
)
from backend.sandbox_runner.schemas import StreamSpec
from backend.sandbox_runner.stream_channel import Record, envelope
from backend.sandbox_runner.stream_hub import (
    BOUNDARY,
    CallStream,
    ParseBudget,
    StreamHub,
    StreamPump,
    multipart_part,
    payload_stream,
    stream_env,
)
from backend.tests.fixtures.stream_channel import jpeg, jpeg_of_size


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def spec(**over) -> StreamSpec:
    base = {
        "call_id": "call-1",
        "max_fps": 10,
        "max_frame_bytes": 64 * 1024,
        "kinds": ["frame", "text"],
    }
    return StreamSpec.model_validate({**base, **over})


def stream(clock=None, window=0, **over) -> CallStream:
    return CallStream(spec(**over), window=window, clock=clock or Clock())


def frame(data: bytes, window: int = 0) -> Record:
    return Record("F", window, data)


def text(line: str, window: int = 0) -> Record:
    return Record("T", window, line.encode())


# --- the limits it re-checks ------------------------------------------------------------


def test_a_call_may_send_its_rate_in_a_second_and_the_rest_is_dropped():
    clock = Clock()
    call = stream(clock, max_fps=5)
    for _ in range(12):
        call.accept(frame(jpeg()))
    assert (call.frames_sent, call.frames_dropped) == (5, 7)  # a second's burst, then dry
    clock.now += 1.0
    for _ in range(12):
        call.accept(frame(jpeg()))
    assert call.frames_sent == 10  # the next second's worth


def test_the_rate_over_a_long_call_never_exceeds_the_setting():
    clock = Clock()
    call = stream(clock, max_fps=10)
    for _ in range(300):  # 30 s of a producer at 30 fps
        clock.now += 1 / 30
        call.accept(frame(jpeg()))
    assert 290 * 10 / 300 <= call.frames_sent <= 10 * 10 + 10 + 1
    assert call.frames_sent + call.frames_dropped == 300


def test_a_frame_over_the_size_a_non_jpeg_and_a_kind_not_allowed_are_dropped():
    call = stream(max_frame_bytes=16 * 1024)
    call.accept(frame(jpeg_of_size(16 * 1024 + 1)))
    call.accept(frame(b"GIF89a" + b"x" * 100))
    call.accept(frame(jpeg_of_size(16 * 1024)))
    assert (call.frames_sent, call.frames_dropped) == (1, 2)
    only_text = stream(kinds=["text"])
    only_text.accept(frame(jpeg()))
    only_text.accept(text("hi"))
    assert (only_text.frames_sent, only_text.frames_dropped, only_text.texts_sent) == (0, 1, 1)


def test_a_setting_above_the_hard_ceilings_is_clamped_to_them():
    call = CallStream(
        StreamSpec.model_construct(
            call_id="x", max_fps=1000, max_frame_bytes=10**9, kinds=["frame", "text"]
        )
    )
    assert (call.max_fps, call.max_frame_bytes) == (30, 2 * 1024 * 1024)
    env = stream_env(call.spec, "/tmp/d")
    assert env["COLLHIVE_STREAM_MAX_FPS"] == "30"
    assert env["COLLHIVE_STREAM_MAX_FRAME_BYTES"] == str(2 * 1024 * 1024)
    assert payload_stream(call.spec, 4)["max_fps"] == 30


def test_a_status_line_is_cleaned_cut_and_its_empty_ones_ignored():
    call = stream()
    call.accept(text("  a\tb\nc\x00d  "))
    assert call.last_text == "a b c d"
    clock = Clock()
    call = stream(clock)
    call.accept(text("é" * (STREAM_TEXT_MAX_CHARS + 50)))
    assert call.last_text == "é" * STREAM_TEXT_MAX_CHARS
    call.accept(text("   "))
    assert call.texts_sent == 1 and call.texts_dropped == 0


def test_a_record_of_another_window_is_ignored_and_window_zero_is_any():
    call = stream(window=3)
    call.accept(frame(jpeg(), window=2))  # a late frame of the request before
    call.accept(frame(jpeg(), window=4))
    assert call.frames_sent == call.frames_dropped == 0
    call.accept(frame(jpeg(), window=3))
    call.accept(text("shell command", window=0))
    assert (call.frames_sent, call.texts_sent) == (1, 1)


def test_a_stream_of_jpegs_is_split_into_frames_each_counted_against_the_rate():
    call = stream(max_fps=30)
    wire = b"".join(jpeg(bytes([i]) * 20) for i in range(1, 6))
    for start in range(0, len(wire), 7):
        call.accept(Record("S", 0, wire[start : start + 7]))
    assert (call.frames_sent, call.frames_dropped) == (5, 0)


# --- what it keeps and tells ------------------------------------------------------------


def test_with_no_viewer_only_the_latest_frame_and_text_and_the_counts_are_kept():
    clock = Clock()
    call = stream(clock, max_fps=30)
    for i in range(20):
        call.accept(frame(jpeg(bytes([i + 1]) * 30)))
        call.accept(text(f"step {i}"))
    summary = call.finish()
    assert call.viewers == 0 and summary.channel == "ok"
    assert (summary.frames_sent, summary.texts_sent) == (20, 20)
    assert base64.b64decode(summary.last_frame) == jpeg(bytes([20]) * 30)
    assert summary.last_text == "step 19"
    assert summary.bytes == sum(len(jpeg(bytes([i + 1]) * 30)) for i in range(20)) + sum(
        len(f"step {i}") for i in range(20)
    )
    assert summary.duration_seconds >= 0


def test_a_summary_of_a_call_that_sent_nothing_has_no_last_frame():
    summary = stream().finish()
    assert (summary.last_frame, summary.last_text, summary.frames_sent) == (None, None, 0)


def test_a_record_after_the_end_is_ignored_and_finish_is_idempotent():
    call = stream()
    call.accept(frame(jpeg()))
    first = call.finish()
    call.accept(frame(jpeg()))
    assert call.finish().frames_sent == first.frames_sent == 1


# --- viewers ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_viewer_starts_with_the_latest_and_gets_what_follows_until_the_end():
    call = stream(max_fps=30)
    call.accept(frame(jpeg(b"\x01")))
    call.accept(text("early"))
    viewer = call.subscribe()
    call.accept(frame(jpeg(b"\x02")))
    call.finish()
    got = []
    while (item := await asyncio.wait_for(viewer.queue.get(), 5)) is not None:
        got.append(item)
    assert got == [("frame", jpeg(b"\x01")), ("text", b"early"), ("frame", jpeg(b"\x02"))]
    assert call.subscribe() is None  # no viewer joins a call that ended


@pytest.mark.asyncio
async def test_a_slow_viewer_loses_its_oldest_items_and_never_holds_the_call_up():
    call = stream(max_fps=30)
    viewer = call.subscribe()
    for i in range(STREAM_SUBSCRIBER_QUEUE * 3):
        call.accept(frame(jpeg(bytes([i + 1]))))
        call.accept(text("t"))  # texts have their own bucket
    items = []
    while not viewer.queue.empty():
        items.append(viewer.queue.get_nowait())
    assert len(items) <= STREAM_SUBSCRIBER_QUEUE + 1
    assert items[-1][0] in ("frame", "text")
    assert call.frames_sent == STREAM_SUBSCRIBER_QUEUE * 3  # the call lost nothing


def test_viewers_per_call_are_bounded_and_leaving_frees_a_place():
    call = stream()
    viewers = [call.subscribe() for _ in range(STREAM_SUBSCRIBERS_MAX)]
    assert all(v is not None for v in viewers)
    assert call.subscribe() is None
    viewers[0].close()
    assert call.subscribe() is not None


def test_a_part_of_the_stream_names_its_type_and_length():
    part = multipart_part("frame", b"\xff\xd8\xff")
    assert part.startswith(
        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: 3\r\n".encode()
    )
    assert part.endswith(b"\r\n\r\n\xff\xd8\xff\r\n")
    assert b"text/plain; charset=utf-8" in multipart_part("text", b"hi")


# --- the hub ----------------------------------------------------------------------------


def test_the_hub_keeps_one_stream_per_call_id_and_a_closed_call_is_gone():
    hub = StreamHub()
    first, second = stream(), stream()
    assert hub.open("sb", first) and not hub.open("sb", second)
    assert hub.open("other", second)
    assert hub.get("sb", "call-1") is first
    assert hub.close("sb", first).channel == "ok"
    assert hub.get("sb", "call-1") is None
    hub.drop_sandbox("other")
    assert hub.get("other", "call-1") is None


# --- the pump over a fake relay ---------------------------------------------------------


class FakeRelay:
    """What the runner reads from a relay, scripted. `answers` is what ringing the bell does."""

    def __init__(self, on_data, on_eof, *, ready=True, answers=True) -> None:
        self.on_data, self.on_eof = on_data, on_eof
        self.flushed = 0
        self.stopped = False
        self.abandoned = False
        self.stop_called = False
        self.answers = answers
        if ready:
            on_data(b"R 0 0\n")

    def emit(self, kind: str, payload: bytes, window: int = 0) -> None:
        self.on_data(envelope(kind, payload, window))

    async def flush(self, window: int = 0) -> None:
        self.flushed += 1
        if self.answers:
            self.on_data(f"E 0 {window}\n".encode())

    async def stop(self) -> None:
        self.stopped = True
        self.stop_called = True

    def abandon(self) -> None:
        self.stopped = True
        self.abandoned = True


def opener(holder: list, **kw):
    async def open_(on_data, on_eof):
        holder.append(FakeRelay(on_data, on_eof, **kw))
        return holder[-1]

    return open_


@pytest.mark.asyncio
async def test_a_pump_hands_a_windows_records_over_and_closes_only_after_the_drain():
    hub, relays = StreamHub(clock=Clock()), []
    pump = StreamPump(hub, "sb")
    assert await pump.start(opener(relays))
    window = pump.open_window(spec(max_fps=30))
    assert hub.get("sb", "call-1") is window
    relays[0].emit("F", jpeg())
    relays[0].emit("T", b"working")
    summary = await pump.close_window()
    assert relays[0].flushed == 1
    assert (summary.frames_sent, summary.texts_sent) == (1, 1)
    assert hub.get("sb", "call-1") is None


@pytest.mark.asyncio
async def test_records_between_requests_and_of_an_old_window_are_dropped():
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))
    relays[0].emit("F", jpeg(), window=0)  # no request in flight: nobody to show it to
    first = pump.open_window(spec(call_id="r1", max_fps=30))
    relays[0].emit("F", jpeg(), window=pump.window_id)
    first_summary = await pump.close_window()
    relays[0].emit("F", jpeg(), window=pump.window_id)  # the first request's late frame
    second = pump.open_window(spec(call_id="r2", max_fps=30))
    relays[0].emit("F", jpeg(b"\x09"), window=first.window)  # still the first's window
    relays[0].emit("F", jpeg(b"\x0a"), window=second.window)
    second_summary = await pump.close_window()
    assert first_summary.frames_sent == 1 and second_summary.frames_sent == 1
    assert base64.b64decode(second_summary.last_frame) == jpeg(b"\x0a")


@pytest.mark.asyncio
async def test_a_relay_that_never_says_ready_is_given_up_after_the_wait(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RELAY_READY_SECONDS", 0.05)
    relays = []
    pump = StreamPump(StreamHub(), "sb")
    assert not await pump.start(opener(relays, ready=False))
    assert relays[0].stopped


@pytest.mark.asyncio
async def test_a_relay_that_cannot_start_is_not_an_error_of_the_call():
    async def failing(on_data, on_eof):
        raise OSError("no")

    assert not await StreamPump(StreamHub(), "sb").start(failing)


@pytest.mark.asyncio
async def test_a_channel_that_breaks_its_format_ends_the_stream_but_keeps_what_it_had():
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))
    relays[0].emit("F", jpeg())
    relays[0].on_data(b"garbage that is no record\n")
    relays[0].emit("F", jpeg())  # after the break: ignored
    summary = await pump.close_window()
    assert (summary.channel, summary.frames_sent) == ("broken", 1)
    assert not pump.alive


@pytest.mark.asyncio
async def test_the_drain_is_bounded_when_the_relay_does_not_answer(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RELAY_DRAIN_SECONDS", 0.05)
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays, answers=False))
    pump.open_window(spec(max_fps=30))
    relays[0].emit("T", b"last")
    summary = await asyncio.wait_for(pump.close_window(), 5)
    assert summary.last_text == "last"


@pytest.mark.asyncio
async def test_two_calls_with_one_id_in_a_sandbox_do_not_share_a_stream():
    hub, relays = StreamHub(), []
    pump_a, pump_b = StreamPump(hub, "sb"), StreamPump(hub, "sb")
    await pump_a.start(opener(relays))
    await pump_b.start(opener(relays))
    assert pump_a.open_window(spec()) is not None
    assert pump_b.open_window(spec()) is None


@pytest.mark.asyncio
async def test_what_the_relay_hands_over_while_the_window_closes_still_counts():
    """The last frames of a call are written just before it exits and reach the runner after
    the exec has ended: the window stays open until the relay's end answer."""
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))
    relay = relays[0]

    async def late_flush(window: int) -> None:
        relay.emit("F", jpeg(b"\x07"))
        relay.emit("T", b"the last line")
        relay.on_data(f"E 0 {window}\n".encode())

    relay.flush = late_flush
    summary = await pump.close_window()
    assert (summary.frames_sent, summary.last_text) == (1, "the last line")


def test_a_call_that_used_its_share_of_the_loop_has_its_frame_chunks_dropped_unread():
    clock = Clock()
    hub = StreamHub(clock=clock)
    budget = ParseBudget(hub, lambda now: STREAM_PARSE_CPU_FRACTION)
    call = CallStream(spec(max_fps=30), window=0, clock=clock, budget=budget)
    wire = jpeg()
    call.accept(Record("S", 0, wire))
    assert call.frames_sent == 1
    budget.charge(STREAM_PARSE_BURST_SECONDS + 0.01)  # the share is gone
    call.accept(Record("S", 0, wire))
    assert call.frames_sent == 1 and call.frames_dropped == 1
    clock.now += 1.0  # a second refills it (a fraction of a second's CPU, the burst at most)
    call.accept(Record("S", 0, wire))
    assert call.frames_sent == 2


@pytest.mark.asyncio
async def test_a_relay_whose_flush_hangs_delays_the_close_by_the_drain_bound_only(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RELAY_DRAIN_SECONDS", 0.05)
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))

    async def hang(window):
        await asyncio.sleep(60)

    relays[0].flush = hang
    relays[0].emit("T", b"before")
    summary = await asyncio.wait_for(pump.close_window(), 2)
    assert summary.texts_sent == 1 and hub.get("sb", "call-1") is None


WORST_SPLIT_BYTES_PER_SECOND = 2.0e6  # measured: the splitter's slowest shape (constants.py)
HONEST_FRAME_SECONDS = 0.001  # what handling one honest 2 MiB frame costs the loop (about)
PIECE = 64 * 1024  # what one read of the exec stream returns, at most
MIB = 1024 * 1024


class Loop:
    """A simulated runner: a wall clock and the loop thread's CPU time, advanced by what the code
    is told it cost, so the limits are tested without timing anything."""

    def __init__(self, monkeypatch) -> None:
        self.wall = 1000.0
        self.work = 0.0
        loop = self

        from backend.sandbox_runner import stream_hub

        real_feed = stream_hub.JpegSplitter.feed
        real_frame = stream_hub.CallStream._frame

        def costly(splitter, data):
            loop.work += len(data) / WORST_SPLIT_BYTES_PER_SECOND
            return real_feed(splitter, data)

        def frame(call, data):
            loop.work += HONEST_FRAME_SECONDS
            return real_frame(call, data)

        monkeypatch.setattr(stream_hub.JpegSplitter, "feed", costly)
        monkeypatch.setattr(stream_hub.CallStream, "_frame", frame)
        self.hub = StreamHub(clock=lambda: self.wall)
        self.entries: list[Entry] = []

    def pump(self, name):
        return StreamPump(self.hub, name, work_clock=lambda: self.work)

    async def add(self, name, source, **spec_over) -> Entry:
        relays = []
        pump = self.pump(name)
        await pump.start(opener(relays))
        window = pump.open_window(spec(call_id=name, **spec_over))
        entry = Entry(pump, relays[0], window, source)
        entry.frame_bytes = window_max_frame(spec_over)
        self.entries.append(entry)
        return entry

    def run(self, seconds: float, step: float = 0.01) -> None:
        """Advance the runner: each step every tool writes what it produces (nothing is added
        past the spool's backlog: its writers drop), and every relay that is not paused is read."""
        for _ in range(round(seconds / step)):
            self.wall += step
            for entry in self.entries:
                if entry.source is not None:
                    for record in entry.source(entry, self.wall):
                        if entry.has_room():
                            entry.pending.append(memoryview(record))
                        else:
                            entry.written_off += 1
            for entry in self.entries:
                entry.read(self.wall)


class Entry:
    """One tool and its relay, the reader modelled exactly as `DockerStreamRelay._read`: a piece
    is handed over, and while the pump answers with a pause the reader sleeps at most
    STREAM_PAUSE_MAX_SECONDS, asks again with an empty piece, and reads only on an answer of 0."""

    def __init__(self, pump, relay, window, source) -> None:
        self.pump, self.relay, self.window, self.source = pump, relay, window, source
        self.pending: list[memoryview] = []
        self.wake_at = 0.0
        self.polling = False
        self.bytes_read = 0
        self.records_read = 0
        self.written_off = 0
        self.frame_bytes = 64 * 1024

    def has_room(self) -> bool:
        """What the writers check: not past a few frames' worth of bytes, nor too many files."""
        waiting = sum(len(piece) for piece in self.pending)
        return (
            len(self.pending) < STREAM_SPOOL_BACKLOG_FILES
            and waiting < STREAM_SPOOL_BACKLOG_FRAMES * self.frame_bytes
        )

    def read(self, now: float) -> None:
        while now >= self.wake_at and self.pump.alive:
            if self.polling:
                pause = self.relay.on_data(b"") or 0.0
                if pause:
                    self.wake_at = now + min(pause, STREAM_PAUSE_MAX_SECONDS)
                    return
                self.polling = False
            if not self.pending:
                return
            head = self.pending[0]
            piece, rest = bytes(head[:PIECE]), head[PIECE:]
            if len(rest):
                self.pending[0] = rest
            else:
                self.pending.pop(0)
                self.records_read += 1
            self.bytes_read += len(piece)
            pause = self.relay.on_data(piece) or 0.0
            if pause:
                self.polling = True
                self.wake_at = now + min(pause, STREAM_PAUSE_MAX_SECONDS)


def window_max_frame(spec_over: dict) -> int:
    return spec_over.get("max_frame_bytes", 64 * 1024)


def frame_record(data: bytes, window: int) -> bytes:
    return envelope("F", data, window)


def frames_at(fps: int, size: int):
    """A tool that writes *fps* frames of *size* bytes a second."""
    frame = jpeg_of_size(size)
    state = {"next": 0.0}

    def source(entry, now):
        out = []
        while state["next"] <= now:
            state["next"] = max(state["next"], now - 1) + 1 / fps
            out.append(frame_record(frame, entry.pump.window_id))
        return out

    return source


def flood(size=PIECE):
    """A tool (or a program of its own) writing records as fast as it can."""
    wire = b"\xff\xd8" + b"\xff\xe0\x00\x02" * ((size - 2) // 4)

    def source(entry, now):
        return [envelope("S", wire, entry.pump.window_id)] * 8

    return source


def trickle(every=4.0):
    state = {"next": 0.0}

    def source(entry, now):
        if now < state["next"]:
            return []
        state["next"] = now + every
        return [envelope("T", b"x", entry.pump.window_id)]

    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("honest", [2, 3])
async def test_several_honest_streams_at_their_largest_settings_are_slowed_never_closed(
    monkeypatch, honest
):
    loop = Loop(monkeypatch)
    entries = [
        await loop.add(f"honest{n}", frames_at(30, 2 * MIB), max_fps=30, max_frame_bytes=2 * MIB)
        for n in range(honest)
    ]
    seconds = 20
    loop.run(seconds)
    assert all(e.pump.alive and not e.pump.broken for e in entries)
    total = sum(e.bytes_read for e in entries)
    # Together within the cap (and one burst and a piece each): the rest waited in the sandbox
    # and was dropped by the writers, which never blocked.
    assert total <= STREAM_RAW_BYTES_PER_SECOND * (seconds + 0.5) + honest * PIECE
    for entry in entries:
        assert entry.window.frames_sent > 0 and entry.written_off > 0


@pytest.mark.asyncio
async def test_a_default_stream_beside_trickles_and_floods_is_never_closed_or_starved(
    monkeypatch,
):
    loop = Loop(monkeypatch)
    honest = await loop.add("honest", frames_at(10, 200 * 1024), max_fps=10, max_frame_bytes=MIB)
    for n in range(20):  # another tenant keeps relays "alive" with a byte every few seconds
        await loop.add(f"trickle{n}", trickle(), max_fps=1)
    floods = [await loop.add(f"flood{n}", flood(), max_fps=30) for n in range(3)]
    seconds = 20
    loop.run(seconds)
    assert honest.pump.alive and not honest.pump.broken
    assert all(e.pump.alive for e in loop.entries)  # nobody is closed for load, floods included
    assert honest.window.frames_sent >= seconds * 10 * 0.9  # and the honest one is served
    total = sum(e.bytes_read for e in loop.entries)
    assert total <= STREAM_RAW_BYTES_PER_SECOND * (seconds + 0.5) + len(loop.entries) * PIECE
    assert sum(e.bytes_read for e in floods) > 0


@pytest.mark.asyncio
async def test_one_relay_that_drains_as_fast_as_it_can_does_not_exceed_the_cap_with_the_others(
    monkeypatch,
):
    loop = Loop(monkeypatch)
    greedy = await loop.add("greedy", flood(), max_fps=30)
    fair = [
        await loop.add(f"fair{n}", frames_at(10, 512 * 1024), max_fps=10, max_frame_bytes=MIB)
        for n in range(9)
    ]  # 5 MiB/s each, under the 6.4 MiB/s share
    seconds = 20
    loop.run(seconds)
    total = greedy.bytes_read + sum(e.bytes_read for e in fair)
    assert total <= STREAM_RAW_BYTES_PER_SECOND * (seconds + 0.5) + 10 * PIECE
    assert all(e.pump.alive for e in loop.entries)
    for entry in fair:  # the ones under their share are not slowed by the greedy one
        assert entry.window.frames_sent >= seconds * 10 * 0.9


@pytest.mark.asyncio
async def test_a_new_relay_has_no_free_burst(monkeypatch):
    loop = Loop(monkeypatch)
    for n in range(3):
        await loop.add(f"busy{n}", flood(), max_fps=30)
    loop.run(5)  # three active relays: each one's share is a third of the cap
    fresh = await loop.add("fresh", flood(), max_fps=30)
    before = fresh.bytes_read
    loop.run(1.0)
    share = STREAM_RAW_BYTES_PER_SECOND / 4  # the fresh one becomes the fourth
    assert fresh.bytes_read - before <= share * 1.5 + PIECE  # not its whole first second at once
    # And floods closed and begun again, one after another, average the cap, no more.
    busy_before = sum(e.bytes_read for e in loop.entries if e.pump.alive)
    seconds, serial_bytes = 10, 0
    for n in range(20):
        again = await loop.add(f"again{n}", flood(), max_fps=30)
        loop.run(seconds / 20)
        again.pump.abandon()
        loop.entries.remove(again)
        serial_bytes += again.bytes_read
    alive_bytes = sum(e.bytes_read for e in loop.entries if e.pump.alive) - busy_before
    assert serial_bytes + alive_bytes <= STREAM_RAW_BYTES_PER_SECOND * (seconds + 0.5) + 25 * PIECE


@pytest.mark.asyncio
async def test_malformed_data_still_closes_a_relay_and_it_is_stopped_and_not_read(monkeypatch):
    loop = Loop(monkeypatch)
    bad = await loop.add("bad", None)
    bad.relay.on_data(b"this is not a record\n")
    assert bad.pump.broken and bad.relay.abandoned  # its stream is let go of at once
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert bad.relay.stop_called  # and the relay process is stopped as the call's identity
    assert bad.relay.on_data(b"T 1 1\nx" * 100) in (0, 0.0, None)  # whatever arrives is ignored


@pytest.mark.asyncio
async def test_idle_and_trickling_relays_do_not_shrink_anyones_share(monkeypatch):
    loop = Loop(monkeypatch)
    busy = await loop.add("busy", frames_at(30, 512 * 1024), max_fps=30, max_frame_bytes=MIB)
    for n in range(30):
        await loop.add(f"idle{n}", None)
    for n in range(10):
        await loop.add(f"trickle{n}", trickle(), max_fps=1)
    loop.run(3)  # 41 new relays each want everything for their first second
    settled = busy.window.frames_sent
    loop.run(7)
    assert busy.pump.alive
    # Settled, the idle ones and the trickles cost what they use (nothing): 15 MiB/s of the
    # 64 MiB/s cap is unslowed.
    assert busy.window.frames_sent - settled >= 7 * 30 * 0.98


def test_the_registry_of_relays_empties_when_pumps_stop():
    async def go():
        hub, relays = StreamHub(), []
        pump = StreamPump(hub, "sb")
        await pump.start(opener(relays))
        assert len(hub._pumps) == 1  # noqa: SLF001
        await pump.stop()
        pump.abandon()
        return len(hub._pumps)  # noqa: SLF001

    assert asyncio.run(go()) == 0


@pytest.mark.asyncio
async def test_a_restart_does_not_wait_long_for_a_stuck_stop(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RESTART_WAIT_SECONDS", 0.05)
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))

    async def stuck():
        await asyncio.sleep(60)

    relays[0].stop = stuck
    relays[0].on_data(b"not a record\n")
    assert pump.broken
    assert await asyncio.wait_for(pump.restart(opener(relays)), 2) is False  # tried again later


def tiny(per_tick=100):
    """A tool (or a program of its own) writing the smallest records it can, as fast as it can."""

    def source(entry, now):
        return [envelope("T", b"x", entry.pump.window_id)] * per_tick

    return source


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 4, 16, 32])
async def test_floods_of_tiny_records_together_stay_within_the_runners_record_cap(
    monkeypatch, count
):
    loop = Loop(monkeypatch)
    floods = [await loop.add(f"tiny{n}", tiny(), max_fps=30) for n in range(count)]
    seconds = 10
    loop.run(seconds)
    total = sum(e.records_read for e in floods)
    assert all(e.pump.alive and not e.pump.broken for e in floods)
    # One burst and one in-flight piece (about 2000 records) of each at most over the rate.
    assert total <= STREAM_RECORDS_PER_SECOND * (seconds + 0.5) + count * 2200  # noqa: E501
    # and the cap is really used (one relay is limited by the 64 files its writers may leave)
    assert total > STREAM_RECORDS_PER_SECOND * seconds * (0.5 if count > 1 else 0.3)


@pytest.mark.asyncio
async def test_an_honest_stream_beside_fifty_trickles_and_a_flood_is_served_and_the_cap_used(
    monkeypatch,
):
    loop = Loop(monkeypatch)
    honest = await loop.add("honest", frames_at(30, 512 * 1024), max_fps=30, max_frame_bytes=MIB)
    for n in range(50):
        await loop.add(f"trickle{n}", trickle(), max_fps=1)
    greedy = await loop.add("greedy", flood(), max_fps=30, max_frame_bytes=2 * MIB)
    loop.run(3)
    settled, greedy_settled = honest.window.frames_sent, greedy.bytes_read
    seconds = 10
    loop.run(seconds)
    # The honest stream (15 MiB/s) is whole: the trickles cost nothing, and the flood gets the
    # rest of the cap, not a share of it split 52 ways.
    assert honest.window.frames_sent - settled >= seconds * 30 * 0.98
    flooded = greedy.bytes_read - greedy_settled
    assert flooded >= (STREAM_RAW_BYTES_PER_SECOND - 20 * MIB) * seconds * 0.8


@pytest.mark.asyncio
async def test_a_reader_asks_again_after_every_capped_sleep_and_reads_only_when_the_debt_is_paid():
    clock = Clock()
    hub, relays = StreamHub(clock=clock), []
    pump = StreamPump(hub, "sb", work_clock=lambda: 0.0)
    await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))
    # A debt far over the cap on one piece: the answer stays above zero for many capped sleeps.
    pause = pump._on_data(envelope("T", b"x"))  # noqa: SLF001
    big = jpeg_of_size(MIB)
    pause = pump._on_data(envelope("F", big) * 200)  # noqa: SLF001
    assert pause > STREAM_PAUSE_MAX_SECONDS
    slept = 0.0
    while pause:
        step = min(pause, STREAM_PAUSE_MAX_SECONDS)
        slept += step
        clock.now += step
        pause = pump._on_data(b"")  # noqa: SLF001
    assert slept >= 200 * MIB / STREAM_RAW_BYTES_PER_SECOND * 0.8  # the whole debt was waited out


@pytest.mark.asyncio
async def test_a_late_end_answer_of_an_earlier_window_does_not_end_the_next_drain():
    hub, relays = StreamHub(), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))
    relay = relays[0]
    first = pump.window_id

    async def never(window):
        pass

    relay.flush = never
    task = asyncio.ensure_future(pump.close_window())
    await asyncio.sleep(0.05)
    assert not task.done()  # waiting for its own window's end
    relay.on_data(f"E 0 {first - 1}\n".encode())  # an answer of an earlier request
    await asyncio.sleep(0.05)
    assert not task.done()
    relay.on_data(f"E 0 {first}\n".encode())
    await asyncio.wait_for(task, 2)


def _fake_pumps(hub, count, demand):
    class P:
        def __init__(self, want):
            self.want = want

        def demand(self, resource, now):
            return self.want

    pumps = [P(demand) for _ in range(count)]
    hub._pumps.update(pumps)  # noqa: SLF001
    return pumps


@pytest.mark.parametrize("resource", ["raw", "records", "cpu"])
@pytest.mark.parametrize("count", [1, 32, 200])
def test_the_shares_never_add_up_to_more_than_the_total(resource, count):
    from backend.sandbox_runner.stream_hub import _TOTALS

    hub = StreamHub(clock=lambda: 0.0)
    pumps = _fake_pumps(hub, count, float("inf"))
    grants = [hub.share(p, resource, 0.0) for p in pumps]
    assert sum(grants) <= _TOTALS[resource] * (1 + 1e-9)
    assert sum(grants) >= _TOTALS[resource] * 0.999


def test_trickles_do_not_idle_the_runner_while_one_relay_is_hungry():
    from backend.sandbox_runner.stream_hub import _TOTALS

    hub = StreamHub(clock=lambda: 0.0)
    trickles = _fake_pumps(hub, 200, 19 * 1024 * 1.25)
    (hungry,) = _fake_pumps(hub, 1, float("inf"))
    total = _TOTALS["raw"]
    assert hub.share(hungry, "raw", 0.0) >= total * 0.75
    assert sum(hub.share(p, "raw", 0.0) for p in [*trickles, hungry]) <= total * (1 + 1e-9)


def test_the_hub_remembers_ended_calls_for_a_while_and_only_so_many():
    now = [0.0]
    hub = StreamHub(clock=lambda: now[0])
    hub.note_ended("sb", "old")
    assert (
        hub.was_ended("sb", "old")
        and not hub.was_ended("sb", "never")
        and not hub.was_ended("other", "old")
    )
    # Time limit: forgotten after the window.
    now[0] = constants.STREAM_ENDED_REMEMBER_SECONDS + 1
    assert not hub.was_ended("sb", "old")
    # Count limit: the oldest are evicted first.
    for i in range(constants.STREAM_ENDED_REMEMBER_MAX + 10):
        hub.note_ended("sb", f"call-{i}")
    assert not hub.was_ended("sb", "call-0") and hub.was_ended("sb", "call-100")
    assert hub.was_ended("sb", f"call-{constants.STREAM_ENDED_REMEMBER_MAX + 9}")
    assert len(hub._ended) == constants.STREAM_ENDED_REMEMBER_MAX  # noqa: SLF001


def test_a_call_in_flight_is_not_ended_and_closing_it_records_the_end():
    hub = StreamHub()
    stream = CallStream(spec(call_id="c1"), window=1, clock=hub.clock)
    assert hub.open("sb", stream)
    hub.note_ended("sb", "c1")
    assert not hub.was_ended("sb", "c1")  # still in flight
    hub.close("sb", stream)
    assert hub.was_ended("sb", "c1")


@pytest.mark.asyncio
async def test_the_last_frame_written_while_the_relay_owes_its_debt_is_still_the_kept_one():
    """Every read leaves a debt, so the reader is often paused when the call ends. The records
    the tool already wrote are still handed over: the last frame is the final one."""
    clock = Clock()
    hub, relays = StreamHub(clock=clock), []
    pump = StreamPump(hub, "sb", work_clock=lambda: 0.0)
    assert await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30, max_frame_bytes=512 * 1024))
    pump._on_data(envelope("F", jpeg(b"\x01"), pump.window_id))  # noqa: SLF001
    pump._on_data(envelope("F", jpeg_of_size(MIB)) * 200)  # noqa: SLF001 - a debt far past the call's end
    assert pump._on_data(b"") > 0, "the reader is paused"  # noqa: SLF001
    final = jpeg(b"\x07")

    async def flush_with_last_frame(window: int = 0) -> None:
        relays[0].flushed += 1
        # A full backlog the tool wrote (3 frames of the largest size and 60 lines), read only
        # now: the reader is asked past its debt.
        for _ in range(3):
            assert relays[0].on_data(envelope("F", jpeg_of_size(512 * 1024), window)) == 0.0
        for _ in range(60):
            assert relays[0].on_data(envelope("T", b"x", window)) == 0.0
        assert relays[0].on_data(envelope("F", final, window)) == 0.0
        relays[0].on_data(f"E 0 {window}\n".encode())

    relays[0].flush = flush_with_last_frame  # type: ignore[method-assign]
    summary = await pump.close_window()
    assert relays[0].flushed == 1
    assert summary.frames_sent >= 2
    assert base64.b64decode(summary.last_frame) == final


@pytest.mark.asyncio
async def test_a_drain_that_is_never_answered_stops_at_its_bound(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RELAY_DRAIN_SECONDS", 0.05)
    hub, relays = StreamHub(clock=Clock()), []
    pump = StreamPump(hub, "sb")
    assert await pump.start(opener(relays, answers=False))
    pump.open_window(spec())
    relays[0].emit("F", jpeg())
    started = asyncio.get_running_loop().time()
    summary = await pump.close_window()
    assert asyncio.get_running_loop().time() - started < 1
    assert summary.frames_sent == 1  # what arrived is reported
    assert hub.get("sb", "call-1") is None


@pytest.mark.asyncio
async def test_the_drain_reads_past_the_debt_only_up_to_the_calls_own_backlog(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RELAY_DRAIN_SECONDS", 0.05)
    hub, relays = StreamHub(clock=Clock()), []
    pump = StreamPump(hub, "sb", work_clock=lambda: 0.0)
    assert await pump.start(opener(relays, answers=False))
    pump.open_window(spec())  # 64 KiB frames: a backlog of 4 of them plus the slack
    pump._on_data(envelope("F", jpeg_of_size(MIB)) * 200)  # noqa: SLF001 - a debt far past the end
    answers: list[float] = []
    piece = envelope("F", jpeg_of_size(MIB))

    async def flood_flush(window: int = 0) -> None:
        for _ in range(20):
            answers.append(relays[0].on_data(piece))

    relays[0].flush = flood_flush  # type: ignore[method-assign]
    await pump.close_window()
    assert len([a for a in answers if a == 0.0]) <= 2  # the first piece spends the byte budget
    assert answers[-1] > 0.0


@pytest.mark.asyncio
async def test_a_flood_of_tiny_records_in_the_drain_is_bounded_by_the_record_cap(monkeypatch):
    monkeypatch.setattr("backend.sandbox_runner.stream_hub.STREAM_RELAY_DRAIN_SECONDS", 0.05)
    hub, relays = StreamHub(clock=Clock()), []
    pump = StreamPump(hub, "sb", work_clock=lambda: 0.0)
    assert await pump.start(opener(relays, answers=False))
    pump.open_window(spec())
    pump._on_data(envelope("F", jpeg_of_size(MIB)) * 200)  # noqa: SLF001
    tiny = envelope("T", b"x")
    answers: list[float] = []

    async def flood_flush(window: int = 0) -> None:
        for _ in range(STREAM_DRAIN_MAX_RECORDS * 4):
            answers.append(relays[0].on_data(tiny))

    relays[0].flush = flood_flush  # type: ignore[method-assign]
    await pump.close_window()
    free = [a for a in answers if a == 0.0]
    assert len(free) <= STREAM_DRAIN_MAX_RECORDS
    assert len(tiny) * len(free) < STREAM_DRAIN_MAX_BYTES  # it was the records that ran out
    assert answers[-1] > 0.0  # then the debt is honoured again


def test_the_kept_frame_is_the_newest_valid_one_even_when_the_rate_limit_dropped_it():
    clock = Clock()
    window = CallStream(spec(max_fps=30), clock=clock)
    frames = [jpeg(bytes([i])) for i in range(31)]
    for frame in frames:
        window.accept(Record("F", 0, frame))
    assert window.frames_sent == 30  # the 31st was not pushed to viewers
    assert window.last_frame == frames[29]
    assert base64.b64decode(window.finish().last_frame) == frames[30]


@pytest.mark.asyncio
async def test_a_drained_backlog_longer_than_the_rate_keeps_its_final_frame():
    hub, relays = StreamHub(clock=Clock()), []
    pump = StreamPump(hub, "sb", work_clock=lambda: 0.0)
    assert await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))
    frames = [jpeg(bytes([i])) for i in range(40)]

    async def flush_backlog(window: int = 0) -> None:
        relays[0].flushed += 1
        for frame in frames:
            relays[0].on_data(envelope("F", frame, window))
        relays[0].on_data(f"E 0 {window}\n".encode())

    relays[0].flush = flush_backlog  # type: ignore[method-assign]
    summary = await pump.close_window()
    assert base64.b64decode(summary.last_frame) == frames[-1]
