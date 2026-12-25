"""The runner's hub for live views: the limits it re-checks, what it keeps, its viewers, the
pump that joins a relay to a request's window, and the route."""

from __future__ import annotations

import asyncio
import base64

import pytest

from backend.constants import (
    STREAM_ACTIVE_SECONDS,
    STREAM_PARSE_BURST_SECONDS,
    STREAM_RAW_BYTES_PER_SECOND,
    STREAM_RECORDS_PER_SECOND,
    STREAM_SUBSCRIBER_QUEUE,
    STREAM_SUBSCRIBERS_MAX,
    STREAM_TEXT_MAX_CHARS,
)
from backend.sandbox_runner.schemas import StreamSpec
from backend.sandbox_runner.stream_channel import Record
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
        self.on_data(f"{kind} {len(payload)} {window}\n".encode() + payload)

    async def flush(self) -> None:
        self.flushed += 1
        if self.answers:
            self.on_data(b"E 0 0\n")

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
    hub, relays = StreamHub(), []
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

    async def late_flush() -> None:
        relay.emit("F", jpeg(b"\x07"))
        relay.emit("T", b"the last line")
        relay.on_data(b"E 0 0\n")

    relay.flush = late_flush
    summary = await pump.close_window()
    assert (summary.frames_sent, summary.last_text) == (1, "the last line")


def test_a_call_that_used_its_share_of_the_loop_has_its_frame_chunks_dropped_unread():
    clock = Clock()
    hub = StreamHub(clock=clock)
    budget = ParseBudget(hub)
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

    async def hang():
        await asyncio.sleep(60)

    relays[0].flush = hang
    relays[0].emit("T", b"before")
    summary = await asyncio.wait_for(pump.close_window(), 2)
    assert summary.texts_sent == 1 and hub.get("sb", "call-1") is None


WORST_SPLIT_BYTES_PER_SECOND = 2.0e6  # measured: the splitter's slowest shape (constants.py)
HONEST_FRAME_SECONDS = 0.001  # what handling one honest 2 MiB frame costs the loop (about)


class Loop:
    """A simulated runner: a wall clock and the loop thread's CPU time, advanced by what the code
    is told it cost, so the limits are tested without timing anything."""

    def __init__(self, monkeypatch) -> None:
        self.wall = 1000.0
        self.work = 0.0
        self.records_admitted = 0
        loop = self

        from backend.sandbox_runner import stream_hub

        real_feed = stream_hub.JpegSplitter.feed
        real_frame = stream_hub.CallStream._frame
        real_admit = stream_hub.StreamPump._admit_record

        def costly(splitter, data):
            loop.work += len(data) / WORST_SPLIT_BYTES_PER_SECOND
            return real_feed(splitter, data)

        def frame(call, data):
            loop.work += HONEST_FRAME_SECONDS
            return real_frame(call, data)

        def admit(pump):
            ok = real_admit(pump)
            loop.records_admitted += ok
            return ok

        monkeypatch.setattr(stream_hub.JpegSplitter, "feed", costly)
        monkeypatch.setattr(stream_hub.CallStream, "_frame", frame)
        monkeypatch.setattr(stream_hub.StreamPump, "_admit_record", admit)
        self.hub = StreamHub(clock=lambda: self.wall)

    def pump(self, name):
        return StreamPump(self.hub, name, work_clock=lambda: self.work)


async def started(loop, name, **spec_over):
    relays = []
    pump = loop.pump(name)
    await pump.start(opener(relays))
    window = pump.open_window(spec(call_id=name, **spec_over))
    return pump, relays, window


def frame_record(data: bytes, window: int) -> bytes:
    return f"F {len(data)} {window}\n".encode() + data


def hostile_chunk(window: int, size=64 * 1024) -> bytes:
    wire = b"\xff\xd8" + b"\xff\xe0\x00\x02" * ((size - 2) // 4)
    return f"S {len(wire)} {window}\n".encode() + wire


@pytest.mark.asyncio
@pytest.mark.parametrize("others", [0, 3, 9, 19, 49])
async def test_an_honest_stream_at_its_largest_settings_is_never_closed_by_load(
    monkeypatch, others
):
    loop = Loop(monkeypatch)
    pump, relays, window = await started(
        loop, "honest", max_fps=30, max_frame_bytes=2 * 1024 * 1024
    )
    idle = []
    for index in range(others):  # other relays, each active (a line a second)
        other, other_relays, _ = await started(loop, f"o{index}")
        idle.append((other, other_relays))
    frame = jpeg_of_size(2 * 1024 * 1024)
    seconds = 20
    for _ in range(seconds):
        for tick in range(30):
            loop.wall += 1 / 30
            data = frame_record(frame, pump.window_id)
            for start in range(0, len(data), 64 * 1024):
                relays[0].on_data(data[start : start + 64 * 1024])
            if tick == 0:
                for other, other_relays in idle:
                    other_relays[0].emit("T", b"x", other.window_id)
    assert pump.alive and not pump.broken  # degraded under load, never closed
    delivered = window.frames_sent / (seconds * 30)
    # Its share of the loop is 10 % / the active relays; a frame costs about 0.1 % of a second.
    if others == 0:
        assert delivered >= 0.9
    elif others <= 9:
        assert delivered >= 0.2
    assert window.frames_sent + window.frames_dropped == seconds * 30


@pytest.mark.asyncio
async def test_hostile_relays_together_stay_under_the_runner_wide_caps(monkeypatch):
    loop = Loop(monkeypatch)
    count, seconds = 20, 10
    pumps = [
        await started(loop, f"h{i}", max_fps=30, max_frame_bytes=2 * 1024 * 1024)
        for i in range(count)
    ]
    passed_bytes = 0
    tiny = b"T 1 1\nx" * 2000
    for _ in range(seconds * 10):
        loop.wall += 0.1
        for index, (pump, relays, _) in enumerate(pumps):
            if not pump.alive:
                continue
            # Each offers about 100 MiB/s of raw bytes, half of it a flood of tiny records.
            piece = tiny if index % 2 else hostile_chunk(pump.window_id)
            for _ in range(160 if index % 2 == 0 else 700):
                if not pump.alive:
                    break
                relays[0].on_data(piece)
                passed_bytes += len(piece)
    cap_bytes = STREAM_RAW_BYTES_PER_SECOND * seconds + STREAM_RAW_BYTES_PER_SECOND
    cap_records = STREAM_RECORDS_PER_SECOND * seconds + STREAM_RECORDS_PER_SECOND
    assert passed_bytes <= 2 * cap_bytes  # (a relay at its fair share is let through)
    assert loop.records_admitted <= 2 * cap_records
    assert sum(1 for pump, _, _ in pumps if pump.broken) >= count // 2  # the floods are closed


@pytest.mark.asyncio
async def test_an_honest_stream_is_served_beside_hostile_relays(monkeypatch):
    loop = Loop(monkeypatch)
    honest, honest_relays, window = await started(
        loop, "honest", max_fps=10, max_frame_bytes=64 * 1024
    )
    hostile = [
        await started(loop, f"h{i}", max_fps=30, max_frame_bytes=2 * 1024 * 1024) for i in range(15)
    ]
    frame = jpeg()
    for tick in range(20 * 20):
        loop.wall += 0.05
        for pump, relays, _ in hostile:
            if pump.alive:
                for _ in range(40):
                    relays[0].on_data(hostile_chunk(pump.window_id))
        if tick % 2 == 0:
            honest_relays[0].on_data(frame_record(frame, honest.window_id))
    assert honest.alive and not honest.broken
    assert window.frames_sent >= 20 * 10 * 0.5


@pytest.mark.asyncio
async def test_a_closed_relay_is_stopped_and_nothing_more_is_read_from_it(monkeypatch):
    loop = Loop(monkeypatch)
    pump, relays, _ = await started(loop, "bad")
    relays[0].on_data(b"this is not a record\n")
    assert pump.broken and relays[0].abandoned  # its stream is let go of at once
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert relays[0].stop_called  # and the relay process is stopped as the call's identity
    before = loop.records_admitted
    relays[0].on_data(b"T 1 1\nx" * 100)  # whatever still arrives is not looked at
    assert loop.records_admitted == before and loop.hub.active_relays() == 1


@pytest.mark.asyncio
async def test_idle_relays_do_not_shrink_anyones_share(monkeypatch):
    loop = Loop(monkeypatch)
    busy, busy_relays, _ = await started(loop, "busy")
    idle = [await started(loop, f"i{n}") for n in range(30)]
    loop.wall += 0.3
    assert loop.hub.active_relays() == 31  # all just started
    loop.wall += STREAM_ACTIVE_SECONDS + 1
    busy_relays[0].emit("T", b"x", busy.window_id)  # the only one delivering bytes
    loop.wall += 0.3  # (the count is refreshed four times a second)
    assert loop.hub.active_relays() == 1 and all(p.alive for p, _, _ in idle)
    busy_relays[0].emit("T", b"x", busy.window_id)
    idle[0][1][0].emit("T", b"x", idle[0][0].window_id)
    loop.wall += 0.3
    assert loop.hub.active_relays() == 2


@pytest.mark.asyncio
async def test_a_relay_that_floods_tiny_records_or_raw_bytes_is_closed_early(
    monkeypatch,
):
    hub, relays = StreamHub(clock=lambda: 1000.0), []
    pump = StreamPump(hub, "sb")
    await pump.start(opener(relays))
    pump.open_window(spec(max_fps=30))
    tiny = b"T 1 0\nx" * 100  # 100 records a piece
    pieces = 0
    while pump.alive and pieces < 1000:
        relays[0].on_data(tiny)
        pieces += 1
    # About a second's burst and the same again (a lone relay is within its fair share until its
    # recent use is over the whole cap) got through, not a flood.
    assert not pump.alive and pieces * 100 <= 3 * STREAM_RECORDS_PER_SECOND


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
