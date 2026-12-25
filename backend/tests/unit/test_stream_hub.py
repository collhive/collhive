"""The runner's hub for live views: the limits it re-checks, what it keeps, its viewers, the
pump that joins a relay to a request's window, and the route."""

from __future__ import annotations

import asyncio
import base64

import pytest

from backend.constants import (
    STREAM_SUBSCRIBER_QUEUE,
    STREAM_SUBSCRIBERS_MAX,
    STREAM_TEXT_MAX_CHARS,
)
from backend.sandbox_runner.schemas import StreamSpec
from backend.sandbox_runner.stream_channel import Record
from backend.sandbox_runner.stream_hub import (
    BOUNDARY,
    CallStream,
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

    def abandon(self) -> None:
        self.stopped = True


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


def test_a_call_may_not_make_the_runner_parse_more_than_its_budget():
    clock = Clock()
    call = stream(clock, max_fps=1, max_frame_bytes=16 * 1024)  # 16 KiB a second of input
    wire = jpeg()
    for _ in range(40):
        call.accept(Record("S", 0, wire * 100))  # 40 x ~600 bytes+ of chunks, no time passes
    over = call.frames_dropped
    assert over > 0 and call.frames_sent <= 1
    clock.now += 1.0
    call.accept(Record("S", 0, wire))  # budget back after a second
    assert call.frames_dropped == over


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
