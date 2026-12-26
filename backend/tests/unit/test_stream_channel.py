"""The live-view channel's wire: the record parser, the JPEG splitter, and the real relay and
`collhive-stream` scripts run on the host (several writers at once, a dead relay, no channel)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess

import pytest

from backend.constants import (
    STREAM_HEADER_MAX_BYTES,
    STREAM_MAX_FRAME_BYTES_MAX,
    STREAM_RECORD_MAX_BYTES,
    STREAM_SPOOL_BACKLOG_FILES,
    STREAM_SPOOL_BACKLOG_FRAMES,
)
from backend.sandbox_runner.stream_channel import (
    RELAY_SCRIPT,
    JpegSplitter,
    Record,
    RecordParser,
    StreamProtocolError,
    envelope,
)
from backend.tests.fixtures.stream_channel import APP0, LocalRelay, jpeg, jpeg_of_size

# --- the parser -------------------------------------------------------------------------


def _record(kind: str, payload: bytes, window: int = 0) -> bytes:
    """What the relay writes: R and E as lines, a record of a spool file in an envelope."""
    if kind in ("R", "E"):
        return f"{kind} {len(payload)} {window}\n".encode() + payload
    return envelope(kind, payload, window)


def test_the_parser_reads_records_split_at_any_byte():
    wire = (
        _record("R", b"")
        + _record("F", jpeg(), 3)
        + _record("T", "héllo".encode())
        + _record("E", b"")
    )
    for step in (1, 2, 3, 7, len(wire)):
        parser = RecordParser()
        records: list[Record] = []
        for start in range(0, len(wire), step):
            records += parser.feed(wire[start : start + step])
        assert [(r.kind, r.window) for r in records] == [("R", 0), ("F", 3), ("T", 0), ("E", 0)]
        assert records[1].data == jpeg() and records[2].data.decode() == "héllo"


def test_a_truncated_record_waits_and_never_yields_half_a_record():
    wire = _record("F", jpeg())
    parser = RecordParser()
    assert parser.feed(wire[:-1]) == []
    assert parser.feed(wire[-1:])[0].data == jpeg()


@pytest.mark.parametrize(
    "wire",
    [
        b"X 1 0\nA",  # unknown kind
        b"F -1 0\n",  # not a number
        b"F 1\nA",  # missing field
        b"F 1 0 0\nA",  # extra field
        b"T 99999 0\n",  # larger than a text may be
        b"R 1 0\nA",  # a ready with a body
        f"F {STREAM_MAX_FRAME_BYTES_MAX + 1} 0\n".encode(),  # larger than a frame may be
        b"F " + b"9" * 40,  # no end of header within the limit
        b"F 12345678901 0\n",  # a number of absurd length
    ],
)
def test_a_record_that_breaks_the_format_is_refused(wire):
    with pytest.raises(StreamProtocolError):
        RecordParser().feed(wire)


def test_garbage_between_records_is_a_broken_channel():
    parser = RecordParser()
    parser.feed(_record("T", b"a"))
    with pytest.raises(StreamProtocolError):
        parser.feed(b"not a header\n")


def test_the_header_limit_leaves_room_for_the_widest_header():
    widest = f"F {STREAM_MAX_FRAME_BYTES_MAX} 4294967295\n"
    assert len(widest) <= STREAM_HEADER_MAX_BYTES


# --- the JPEG splitter ------------------------------------------------------------------


def test_the_splitter_cuts_concatenated_jpegs_whatever_the_piece_size():
    frames = [jpeg(bytes([i]) * 50 + b"\xff\x00" + b"\xff\xd3") for i in range(1, 6)]
    wire = b"".join(frames)
    for step in (1, 5, 64, len(wire)):
        splitter = JpegSplitter(100_000)
        found: list[bytes] = []
        for start in range(0, len(wire), step):
            found += splitter.feed(wire[start : start + step])
        assert found == frames and splitter.dropped == 0


def test_an_embedded_thumbnail_does_not_end_the_frame_early():
    thumbnail = b"\xff\xd8\xff\xdb\x00\x04\x00\x00\xff\xd9"  # its own SOI ... EOI
    app1 = b"\xff\xe1" + (len(thumbnail) + 2).to_bytes(2, "big") + thumbnail
    frame = jpeg(app1=app1)
    assert JpegSplitter(100_000).feed(frame + frame) == [frame, frame]


def test_the_splitter_resynchronises_after_garbage_and_a_bad_frame():
    good = jpeg()
    bad = b"\xff\xd8\xff\x00\x00\x00 not a jpeg at all"  # a marker with length 0
    splitter = JpegSplitter(100_000)
    found = splitter.feed(b"noise" + bad + good + b"tail")
    assert found == [good]
    assert splitter.dropped >= 1


def test_a_frame_over_the_limit_is_dropped_and_the_next_one_passes():
    big = jpeg_of_size(4000)
    small = jpeg()
    splitter = JpegSplitter(2000)
    found = []
    for start in range(0, len(big + small), 500):
        found += splitter.feed((big + small)[start : start + 500])
    assert found == [small]
    assert splitter.dropped >= 1


def test_a_start_marker_split_across_pieces_is_not_lost():
    frame = jpeg()
    splitter = JpegSplitter(100_000)
    assert splitter.feed(b"xx" + frame[:1]) == []
    assert splitter.feed(frame[1:]) == [frame]
    assert APP0  # the fixture is what the tests above frame


# --- the real scripts, on the host ------------------------------------------------------


def _run(relay: LocalRelay, *args: str, stdin: bytes | None = None, env=None):
    return subprocess.run(
        [f"{relay.directory}/bin/collhive-stream", *args],
        input=stdin,
        capture_output=True,
        env={**relay.env, **(env or {})},
        timeout=30,
        check=False,
    )


@pytest.mark.asyncio
async def test_the_relay_is_ready_and_writes_its_client_command(tmp_path):
    async with LocalRelay(tmp_path / "ch") as relay:
        client = relay.directory / "bin" / "collhive-stream"
        assert os.access(client, os.X_OK)
        assert oct(os.stat(relay.directory).st_mode & 0o777) == "0o700"
        assert (relay.directory / "bell").exists()


@pytest.mark.asyncio
async def test_the_relay_refuses_a_directory_that_already_exists(tmp_path):
    (tmp_path / "ch").mkdir()
    relay = LocalRelay(tmp_path / "ch")
    process = await asyncio.create_subprocess_exec(
        "/bin/sh", "-c", RELAY_SCRIPT, "sh", str(relay.directory), stdout=subprocess.PIPE
    )
    assert await asyncio.wait_for(process.wait(), 10) == 1
    assert (await process.stdout.read()) == b""


@pytest.mark.asyncio
async def test_a_frame_a_text_and_a_stream_of_frames_arrive_in_order(tmp_path):
    async with LocalRelay(tmp_path / "ch") as relay:
        frame = jpeg_of_size(3000)
        (tmp_path / "f.jpg").write_bytes(frame)
        assert _run(relay, "frame", str(tmp_path / "f.jpg")).returncode == 0
        assert _run(relay, "text", "step", "one\nof two\t!").returncode == 0
        stream = [jpeg(bytes([i]) * 80) for i in range(1, 4)]
        assert _run(relay, "frames", stdin=b"".join(stream)).returncode == 0
        await relay.flush()
        assert [(r.kind, r.window) for r in relay.records[:2]] == [("F", 0), ("T", 0)]
        assert relay.records[0].data == frame
        assert relay.records[1].data == b"step one of two !"
        joined = b"".join(r.data for r in relay.records[2:])
        assert all(r.kind == "S" for r in relay.records[2:]) and joined == b"".join(stream)
        assert JpegSplitter(100_000).feed(joined) == stream
        assert not list((relay.directory / "spool").iterdir())  # every record file is consumed


@pytest.mark.asyncio
async def test_several_writers_with_frames_far_over_pipe_buf_never_interleave(tmp_path):
    async with LocalRelay(tmp_path / "ch") as relay:
        files = []
        for i in range(6):
            path = tmp_path / f"f{i}.jpg"
            path.write_bytes(jpeg_of_size(150_000 + i))  # 150 KB: far over PIPE_BUF
            files.append(path)

        def writer(path):
            return subprocess.Popen(
                [f"{relay.directory}/bin/collhive-stream", "frame", str(path)], env=relay.env
            )

        # Two at a time (a writer adds nothing while the spool holds a few records already: see
        # the test of the bound), each pair drained before the next.
        jobs = [path for path in files for _ in range(3)]
        for start in range(0, len(jobs), 2):
            writers = [writer(path) for path in jobs[start : start + 2]]
            assert all(w.wait(timeout=60) == 0 for w in writers)
            await relay.flush()
        assert relay.error is None
        assert len(relay.records) == 18 and all(r.kind == "F" for r in relay.records)
        assert sorted(len(r.data) for r in relay.records) == sorted(
            150_000 + i for i in range(6) for _ in range(3)
        )
        assert all(
            r.data.startswith(b"\xff\xd8\xff") and r.data.endswith(b"\xff\xd9")
            for r in relay.records
        )


@pytest.mark.asyncio
async def test_the_client_applies_the_kinds_the_size_and_the_jpeg_magic(tmp_path):
    async with LocalRelay(tmp_path / "ch") as relay:
        small, big, nonjpeg = tmp_path / "s.jpg", tmp_path / "b.jpg", tmp_path / "n.jpg"
        small.write_bytes(jpeg())
        big.write_bytes(jpeg_of_size(5000))
        nonjpeg.write_bytes(b"GIF89a" + b"x" * 50)
        env = {"COLLHIVE_STREAM_MAX_FRAME_BYTES": "1000", "COLLHIVE_STREAM_KINDS": "frame"}
        for path in (small, big, nonjpeg):
            assert _run(relay, "frame", str(path), env=env).returncode == 0
        assert _run(relay, "text", "hidden", env=env).returncode == 0  # kind not allowed
        await relay.flush()
        assert [r.kind for r in relay.records] == ["F"] and relay.records[0].data == jpeg()
        texts_only = {"COLLHIVE_STREAM_KINDS": "text"}
        assert _run(relay, "frame", str(small), env=texts_only).returncode == 0
        assert _run(relay, "frames", stdin=jpeg(), env=texts_only).returncode == 0
        await relay.flush()
        assert [r.kind for r in relay.records] == ["F"]


def test_with_no_channel_the_client_does_nothing_and_succeeds(tmp_path):
    # Extract the command from the relay's own text: it is the same file the relay writes.
    from backend.sandbox_runner.stream_channel import CLIENT_SCRIPT

    command = tmp_path / "collhive-stream"
    command.write_text(CLIENT_SCRIPT)
    command.chmod(0o700)
    env = {k: v for k, v in os.environ.items() if k != "COLLHIVE_STREAM"}
    for args in (["frame", "/nonexistent.jpg"], ["text", "hello"]):
        done = subprocess.run([str(command), *args], capture_output=True, env=env, timeout=30)
        assert done.returncode == 0 and done.stderr == b""
    done = subprocess.run(
        [str(command), "frames"], input=b"\xff\xd8\xff", capture_output=True, env=env
    )
    assert done.returncode == 0
    # A typo is still told, whatever the channel.
    assert subprocess.run([str(command), "nope"], capture_output=True, env=env).returncode == 2


@pytest.mark.asyncio
async def test_a_writer_never_blocks_on_a_dead_relay(tmp_path):
    relay = LocalRelay(tmp_path / "ch")
    await relay.start()
    pid = int((relay.directory / "pid").read_text())
    os.kill(pid, signal.SIGKILL)
    await asyncio.sleep(0.2)
    (tmp_path / "f.jpg").write_bytes(jpeg())
    # Both the shell command (checks the pid) and a shim (non-blocking open) return at once.
    assert _run(relay, "frame", str(tmp_path / "f.jpg")).returncode == 0
    assert _run(relay, "text", "x").returncode == 0
    await relay.stop()


# --- a hostile stream costs work in proportion to its size ----------------------------

CHUNK = 64 * 1024
PLAIN = b"\xff\xd8\xff\xda\x00\x02" + b"\x11" * (CHUNK - 8) + b"\xff\xd9"  # one honest frame

HOSTILE = {
    "fill bytes": b"\xff\xd8\xff\xda\x00\x02" + b"\xff" * (CHUNK - 6),
    "stuffing": b"\xff\xd8\xff\xda\x00\x02" + b"\xff\x00" * ((CHUNK - 6) // 2),
    "bad starts": b"\xff\xd8\xff\x01" * (CHUNK // 4),
    "bare starts": b"\xff\xd8" * (CHUNK // 2),
    "empty segments": b"\xff\xd8\xff\xe0\x00\x02" * (CHUNK // 6),
    "restarts": b"\xff\xd8\xff\xda\x00\x02" + b"\xff\xd0" * ((CHUNK - 6) // 2),
    "fill and segments": b"\xff\xd8\xff\xe0\x00\x02\xff\xff\xff\xff" * (CHUNK // 10),
    "segments": b"\xff\xd8" + b"\xff\xe0\x00\x02" * ((CHUNK - 2) // 4),
    "short segments": b"\xff\xd8\xff\xe0\x00\x01" * (CHUNK // 6),
}


def _time(chunk: bytes, count: int = 20) -> float:
    import time

    splitter = JpegSplitter(2 * 1024 * 1024)
    started = time.perf_counter()
    for _ in range(count):
        splitter.feed(chunk)
    return time.perf_counter() - started


def test_no_stream_shape_makes_the_splitter_super_linear():
    # Relative, not absolute (a slow machine slows both): doubling the input at most about
    # doubles the time, whatever the shape. Measured before the regex scans: stuffing at
    # 5.2 MB took 13 s against 2.5 s at 2.6 MB (five times for twice the input).
    for name, chunk in HOSTILE.items():
        small, large = _time(chunk, 20), _time(chunk, 80)
        assert large < 4 * 3.5 * max(small, 0.002), (name, small, large)


def test_a_hostile_shape_costs_a_bounded_multiple_of_an_honest_frame():
    # The worst shapes measured about 600 times slower per byte than honest frames; the runner's
    # time budget (`ParseBudget`) is what bounds the total, this only keeps the cost per byte
    # in the range it was set for (a large K, so a slow machine does not fail it).
    baseline = max(_time(PLAIN, 80), 0.001)
    for name, chunk in HOSTILE.items():
        assert _time(chunk, 80) < 5000 * baseline, name


def test_what_a_bad_frame_leaves_is_still_found_and_standalone_markers_are_skipped():
    frame = b"\xff\xd8\xff\xda\x00\x02" + b"\xff\x00\xff\xd0\x12\xff\xff\xd9"
    splitter = JpegSplitter(100_000)
    garbage = b"\xff\xd8\xff\x00"  # a start, then a length-less impossible marker
    assert splitter.feed(garbage + b"junk" + frame) == [frame]
    assert splitter.dropped == 1


# --- the parser's read offset ------------------------------------------------------------


def test_the_parser_reads_a_flood_of_tiny_records_with_one_cut_per_piece():
    parser = RecordParser()
    record = _record("T", b"x")
    records = parser.feed(record * 40_000)
    assert len(records) == 40_000 and all(r.data == b"x" for r in records)
    assert not parser._buffer and parser._off == 0  # noqa: SLF001
    # A record split over the pieces, after many whole ones, still comes out right.
    pieces = record * 3 + _record("F", b"\xff\xd8\xff" + b"\x01" * 100)
    got = []
    for start in range(0, len(pieces), 7):
        got += parser.feed(pieces[start : start + 7])
    assert [r.kind for r in got] == ["T", "T", "T", "F"]


def _raw(kind: str, payload: bytes, window: int = 0) -> bytes:
    """The content of a spool file: one record, no envelope."""
    return f"{kind} {len(payload)} {window}\n".encode() + payload


def test_an_envelope_must_hold_exactly_one_record():
    one = _raw("T", b"x")
    for body in (one * 2, one + b"junk", one[:-1], b"", b"T 1 0", _raw("X", b"x"), _raw("R", b"")):
        wire = f"P {len(body)} 0\n".encode() + body
        with pytest.raises(StreamProtocolError):
            RecordParser().feed(wire)
    # A record the envelope under-states, or one that is nested in an envelope.
    with pytest.raises(StreamProtocolError):
        RecordParser().feed(b"P 5 0\n" + one)
    with pytest.raises(StreamProtocolError):
        RecordParser().feed(envelope("P", b"x"))
    assert [r.data for r in RecordParser().feed(envelope("T", b"x"))] == [b"x"]


@pytest.mark.asyncio
async def test_a_spool_file_with_several_records_closes_the_channel(tmp_path):
    async with LocalRelay(tmp_path / "ch") as relay:
        spool = relay.directory / "spool"
        (spool / "a1").write_bytes(_raw("T", b"x") * 5000)
        bell = os.open(relay.directory / "bell", os.O_WRONLY | os.O_NONBLOCK)
        os.write(bell, b"a1\n")
        os.close(bell)
        await asyncio.sleep(1.0)
        assert relay.error is not None and not relay.records


# --- the relay refuses what is more than one record ------------------------------------


@pytest.mark.asyncio
async def test_the_relay_refuses_a_spool_file_larger_than_one_maximum_record(tmp_path):
    from backend.constants import STREAM_RECORD_MAX_BYTES

    async with LocalRelay(tmp_path / "ch") as relay:
        spool = relay.directory / "spool"
        honest = _raw("T", b"honest")
        (spool / "a1").write_bytes(honest)
        (spool / "a2").write_bytes(_raw("T", b"x") * (STREAM_RECORD_MAX_BYTES // 7 + 10))
        (spool / "a3").write_bytes(honest)
        bell = os.open(relay.directory / "bell", os.O_WRONLY | os.O_NONBLOCK)
        os.write(bell, b"a1\na2\na3\n")
        os.close(bell)
        await relay.flush()
        data, left, error = [r.data for r in relay.records], list(spool.iterdir()), relay.error

    assert data == [b"honest", b"honest"] and not left and error is None


def numbered_frame(index: int, size: int) -> bytes:
    """A frame of exactly *size* bytes that says which it is (its entropy byte)."""
    return jpeg(bytes([index + 1]) * (size - len(jpeg(b""))))


def frame_number(frame: bytes) -> int:
    return frame[len(jpeg(b"")) - 2] - 1  # the first entropy byte, before the end marker


async def thirty_fps(tmp_path, size: int, *, starve: bool = False):
    """90 numbered frames at 30 fps through `collhive-stream frames` and the real relay (the
    relay stopped for 150 of every 200 ms when *starve*). Returns the frame numbers that arrived,
    the relay's error and how full the spool got."""
    sent_frames, fps = 90, 30
    async with LocalRelay(tmp_path / "ch") as relay:
        env = {**relay.env, "COLLHIVE_STREAM_MAX_FRAME_BYTES": str(2 * 1024 * 1024)}
        process = await asyncio.create_subprocess_exec(
            f"{relay.directory}/bin/collhive-stream",
            "frames",
            stdin=subprocess.PIPE,
            env=env,
        )

        async def starver():
            while True:
                os.kill(relay._process.pid, signal.SIGSTOP)
                await asyncio.sleep(0.15)
                os.kill(relay._process.pid, signal.SIGCONT)
                await asyncio.sleep(0.05)

        starving = asyncio.ensure_future(starver()) if starve else None
        loop = asyncio.get_running_loop()
        started = loop.time()
        for index in range(sent_frames):
            process.stdin.write(numbered_frame(index, size))
            await process.stdin.drain()
            wait = started + (index + 1) / fps - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), 60) == 0
        if starving is not None:
            starving.cancel()
            await asyncio.gather(starving, return_exceptions=True)
            with contextlib.suppress(ProcessLookupError):
                os.kill(relay._process.pid, signal.SIGCONT)
        await relay.flush()
        splitter = JpegSplitter(2 * 1024 * 1024)
        frames = [
            f for record in relay.records if record.kind == "S" for f in splitter.feed(record.data)
        ]
        peak = (relay.peak_files, relay.peak_bytes)
    assert all(f == numbered_frame(frame_number(f), size) for f in frames), "a frame is whole"
    return [frame_number(f) for f in frames], relay.error, peak


def spool_limit_may_have_been_reached(peak: tuple[int, int]) -> bool:
    """The writer adds nothing to the spool at 64 files or 4 maximum frames (8 MiB here); the
    peak is polled, so this takes a margin."""
    files, size = peak
    return files >= STREAM_SPOOL_BACKLOG_FILES - 8 or size >= 0.85 * STREAM_SPOOL_BACKLOG_FRAMES * (
        2 * 1024 * 1024
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [16 * 1024, 64 * 1024, 250 * 1024, 256 * 1024])
async def test_frames_piped_in_at_thirty_fps_arrive_whole_with_the_real_relay(tmp_path, size):
    """An honest 30 fps stream arrives whole and complete: every frame, whatever the size. The
    writer drops frames only by design, when the spool is at its limit (a relay that fell
    behind), so when the spool never got near it ALL arrive; when it did (a machine too slow
    to keep up), the frames that arrive are in order and the last one is among them."""
    numbers, error, peak = await thirty_fps(tmp_path, size)
    assert error is None
    if spool_limit_may_have_been_reached(peak):
        assert numbers == sorted(set(numbers)) and numbers[-1] == 89, (numbers, peak)
    else:
        assert numbers == list(range(90)), f"{len(numbers)} of 90 frames arrived (spool {peak})"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [64 * 1024, 256 * 1024])
async def test_a_starved_relay_loses_only_frames_in_between_and_keeps_the_last(tmp_path, size):
    """The relay stopped for 150 of every 200 ms: the spool fills and frames between are dropped
    by design, but what arrives is in order and the last frame written is always kept."""
    numbers, error, peak = await thirty_fps(tmp_path, size, starve=True)
    assert error is None
    assert numbers == sorted(set(numbers)) and numbers[-1] == 89, (numbers, peak)


@pytest.mark.asyncio
async def test_the_relay_takes_a_slot_frame_whole_skips_a_stale_ring_and_refuses_an_oversize_one(
    tmp_path,
):
    async with LocalRelay(tmp_path / "ch") as relay:
        slot = relay.directory / "slot"
        bell = os.open(relay.directory / "bell", os.O_WRONLY | os.O_NONBLOCK)
        os.write(bell, b"slot-gone\nslot-\nslot-a/b\n")  # no file, no id, a bad id: ignored
        (slot / "1000000000001abcdefgh").write_bytes(_raw("F", jpeg()))
        os.write(bell, b"slot-1000000000001abcdefgh\nslot-1000000000001abcdefgh\n")  # 2nd: stale
        await relay.flush()
        (slot / "1000000000002bigbigbi").write_bytes(
            _raw("F", b"x") * (STREAM_RECORD_MAX_BYTES // 5 + 10)
        )
        os.write(bell, b"slot-1000000000002bigbigbi\n")
        await relay.flush()
        # No ring at all: the call's end takes the newest by its sequence number (not by the
        # file's time: the newest is made first here) and drops the others.
        (slot / "1000000000005bbbbbbbb").write_bytes(_raw("F", jpeg(b"\x01")))
        (slot / "1000000000004aaaaaaaa").write_bytes(_raw("F", jpeg(b"\x02")))
        (slot / "1000000000003cccccccc").write_bytes(_raw("F", jpeg(b"\x03")))
        os.close(bell)
        await relay.flush()
        data, left, error = [r.data for r in relay.records], list(slot.iterdir()), relay.error
        leftover = [p.name for p in relay.directory.iterdir() if p.name == "taken"]
    assert data == [jpeg(), jpeg(b"\x01")] and error is None
    assert not left and not leftover


def relay_with_own_stdout(tmp_path, *, nonblocking: bool):
    """The real relay script with a pipe made here as its stdout (a 4 KiB one, optionally not
    blocking), after it has said READY. Returns the process, our end of the pipe and the channel
    directory."""
    import fcntl
    import select

    reader, writer = os.pipe()
    fcntl.fcntl(reader, 1031, 4096)  # F_SETPIPE_SZ
    if nonblocking:
        os.set_blocking(writer, False)
    directory = tmp_path / "ch"
    process = subprocess.Popen(
        ["/bin/sh", "-c", RELAY_SCRIPT, "sh", str(directory)],
        stdin=subprocess.DEVNULL,
        stdout=writer,
        stderr=subprocess.PIPE,
        env={**os.environ, "STREAM_RELAY_TRACE": "1"},
        start_new_session=True,
    )
    os.close(writer)
    ready = b""
    while not ready.endswith(b"R 0 0\n"):
        assert select.select([reader], [], [], 10)[0], "the relay did not say READY"
        ready += os.read(reader, 6 - len(ready))
    return process, reader, directory


def ring_a_record(directory, size: int) -> None:
    (directory / "spool" / "aaaa").write_bytes(b"F %d 0\n" % size + b"x" * size)
    fd = os.open(directory / "bell", os.O_WRONLY)
    try:
        os.write(fd, b"aaaa\n")
    finally:
        os.close(fd)


def test_a_relay_whose_channel_cannot_be_written_stops_and_never_claims_the_frame(tmp_path):
    """The pipe is not blocking and full: the write fails part-way. The relay says so, ends, and
    never reports the record as delivered (the runner sees the channel end)."""
    process, reader, directory = relay_with_own_stdout(tmp_path, nonblocking=True)
    try:
        ring_a_record(directory, 200 * 1024)
        _, stderr = process.communicate(timeout=20)
        text = stderr.decode()
        assert process.returncode == 1, text
        assert "writing the channel failed" in text, text
        assert "delivered" not in text, text
        assert not (directory / "spool" / "aaaa").exists()
    finally:
        os.close(reader)
        if process.poll() is None:
            os.killpg(process.pid, 9)


def test_a_relay_whose_reader_is_gone_ends_and_never_claims_the_frame(tmp_path):
    process, reader, directory = relay_with_own_stdout(tmp_path, nonblocking=False)
    os.close(reader)
    ring_a_record(directory, 200 * 1024)
    try:
        _, stderr = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, 9)
    assert process.returncode != 0
    assert "delivered" not in stderr.decode()
