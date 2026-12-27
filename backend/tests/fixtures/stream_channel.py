"""A live-view channel on the host: the REAL relay script (`stream_channel.RELAY_SCRIPT`) run
with the host's `/bin/sh` and coreutils, its records parsed as the runner parses them. What it
does not cover is Docker itself (the exec stream, the call's uid): those have their own tests."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import shutil
import struct
import subprocess
import termios
from pathlib import Path

from backend.sandbox_runner.stream_channel import (
    FLUSH_SCRIPT,
    RELAY_SCRIPT,
    Record,
    RecordParser,
    StreamProtocolError,
)

# A tiny but well-formed JPEG: SOI, a DQT-free APP0, a start of scan with entropy data, EOI.
APP0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
SOS = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"


def jpeg(entropy: bytes = b"\x12\x34\xff\x00\x56", *, app1: bytes = b"") -> bytes:
    """A JPEG as far as framing goes: markers and lengths are real, the image is not."""
    return b"\xff\xd8" + APP0 + app1 + SOS + entropy + b"\xff\xd9"


def jpeg_of_size(size: int) -> bytes:
    """A frame of exactly *size* bytes (entropy data of 0x11 bytes, no marker in it)."""
    base = len(jpeg(b""))
    assert size >= base
    return jpeg(b"\x11" * (size - base))


# `head` is what the relay copies a record to its stdout with. A test that must hold the relay in
# the middle of a delivery puts this wrapper first on the relay's PATH: while the file `hold` exists
# in the control directory it touches `in-delivery` and waits for `hold` to go, then runs the real
# `head`. It does not depend on how much a pipe holds or on what a kernel does with a full one.
HEAD_WRAPPER = """#!/bin/sh
for _last; do :; done
case $_last in
  */taken)
    if [ -e "$HEAD_CONTROL/hold" ]; then
      : > "$HEAD_CONTROL/in-delivery"
      while [ -e "$HEAD_CONTROL/hold" ]; do sleep 0.05; done
    fi;;
esac
exec "$REAL_HEAD" "$@"
"""

# How long a test waits for the relay before it fails, in seconds.
FLUSH_WAIT_SECONDS = 15
F_SETPIPE_SZ, F_GETPIPE_SZ = 1031, 1032  # Linux; the fcntl module has no names for them
SMALL_PIPE_BYTES = 4096


class LocalRelay:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.records: list[Record] = []
        self.error: StreamProtocolError | None = None
        self.eof = False
        self.ready = asyncio.Event()
        self.ended = asyncio.Event()
        self._parser = RecordParser()
        self._process: asyncio.subprocess.Process | None = None
        self._read_fd = -1
        self.control = directory.parent / f"{directory.name}.control"
        self.pipe_bytes = 0
        self._stderr_path = directory.parent / f"{directory.name}.stderr"
        # The most the spool held at once, watched while the relay runs (polled every few
        # milliseconds: a peak between two looks is missed, so compare it with a margin).
        self.peak_files = 0
        self.peak_bytes = 0
        self._watcher: asyncio.Task | None = None

    async def start(self) -> None:
        # The relay's stdout is a pipe this fixture owns, read by this fixture alone (no asyncio
        # stream, no transport between): pausing is not reading the fd, so a relay writing a
        # record bigger than the pipe holds stays blocked in the write, on any machine. The
        # pipe is made the smallest the kernel gives, and the test refuses to run on one that
        # will not (a bigger pipe would let a few hundred KiB through).
        read_fd, write_fd = os.pipe()
        try:
            fcntl.fcntl(read_fd, F_SETPIPE_SZ, SMALL_PIPE_BYTES)
            self.pipe_bytes = fcntl.fcntl(read_fd, F_GETPIPE_SZ)
            assert self.pipe_bytes <= 65536, f"the relay's pipe holds {self.pipe_bytes} bytes"
            self._stderr_path = self.directory.parent / f"{self.directory.name}.stderr"
            self._stderr_path.parent.mkdir(parents=True, exist_ok=True)
            self.control = self.directory.parent / f"{self.directory.name}.control"
            (self.control / "bin").mkdir(parents=True, exist_ok=True)
            wrapper = self.control / "bin" / "head"
            wrapper.write_text(HEAD_WRAPPER)
            wrapper.chmod(0o755)
            real_head = shutil.which("head")
            assert real_head, "no head on PATH"
            with open(self._stderr_path, "wb") as stderr:
                self._process = await asyncio.create_subprocess_exec(
                    "/bin/sh",
                    "-c",
                    RELAY_SCRIPT,
                    "sh",
                    str(self.directory),
                    stdout=write_fd,
                    stderr=stderr,
                    stdin=subprocess.DEVNULL,
                    env={
                        **os.environ,
                        "STREAM_RELAY_TRACE": "1",
                        "PATH": f"{self.control / 'bin'}:{os.environ['PATH']}",
                        "HEAD_CONTROL": str(self.control),
                        "REAL_HEAD": real_head,
                    },
                    start_new_session=True,
                )
        except BaseException:
            os.close(read_fd)
            raise
        finally:
            os.close(write_fd)  # the relay holds the only writer: its end is our EOF
        self._read_fd = read_fd
        # A relay writing a non-blocking pipe loses what does not fit instead of waiting: refuse
        # to run on one (the two ends of a pipe are separate descriptions: only the child's own
        # end matters, and /proc says how it is open).
        flags = self.relay_stdout_flags()
        assert flags is None or not flags & os.O_NONBLOCK, (
            f"the relay's stdout is not blocking (flags {flags:o})"
        )
        os.set_blocking(read_fd, False)
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(read_fd, self._on_readable)
        await asyncio.wait_for(self.ready.wait(), 10)
        self._watcher = asyncio.ensure_future(self._watch())

    async def _watch(self) -> None:
        spool = self.directory / "spool"
        while True:
            files = size = 0
            try:
                with os.scandir(spool) as entries:
                    for entry in entries:
                        files += 1
                        with contextlib.suppress(OSError):
                            size += entry.stat().st_size
            except OSError:
                pass
            self.peak_files = max(self.peak_files, files)
            self.peak_bytes = max(self.peak_bytes, size)
            await asyncio.sleep(0.002)

    def _on_readable(self) -> None:
        try:
            data = os.read(self._read_fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._loop.remove_reader(self._read_fd)
            self.eof = True
            self.ready.set()
            self.ended.set()
            return
        try:
            found = self._parser.feed(data)
        except StreamProtocolError as exc:
            self.error = exc
            self._loop.remove_reader(self._read_fd)
            return
        for record in found:
            if record.kind == "R":
                self.ready.set()
            elif record.kind == "E":
                self.ended.set()
            else:
                self.records.append(record)

    def hold_deliveries(self) -> None:
        """From now on a delivery stops, with its file in `taken` and its header written, until
        `release_deliveries()`."""
        (self.control / "hold").touch()

    def release_deliveries(self) -> None:
        (self.control / "hold").unlink(missing_ok=True)

    async def wait_in_delivery(self) -> None:
        """Wait until the relay is held in a delivery (bounded)."""
        for _ in range(int(FLUSH_WAIT_SECONDS / 0.02)):
            if (self.control / "in-delivery").exists():
                return
            await asyncio.sleep(0.02)
        raise AssertionError(f"the relay never reached a delivery\n{self.describe()}")

    def pause_reading(self) -> None:
        """Stop reading the relay's stdout. It then blocks writing it as soon as the pipe (a few
        KiB) is full, in the middle of a delivery, as when the runner pauses it."""
        self._loop.remove_reader(self._read_fd)

    def resume_reading(self) -> None:
        self._loop.add_reader(self._read_fd, self._on_readable)

    def relay_stdout_flags(self) -> int | None:
        """The open flags of the relay's stdout (None where /proc does not say)."""
        assert self._process is not None
        try:
            for line in Path(f"/proc/{self._process.pid}/fdinfo/1").read_text().splitlines():
                if line.startswith("flags:"):
                    return int(line.split()[1], 8)
        except (OSError, ValueError):
            pass
        return None

    def bell_pending(self) -> int:
        """How many bytes of rings the bell holds, unread (looked at, not taken: the relay is the
        bell's only reader)."""
        fd = os.open(self.directory / "bell", os.O_RDWR | os.O_NONBLOCK)
        try:
            return struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0\0\0\0"))[0]
        finally:
            os.close(fd)

    def describe(self) -> str:
        """Everything that explains a relay that is not where a test expects it."""
        try:
            os.fstat(self._read_fd)
            reader = "open"
        except OSError:
            reader = "CLOSED"
        flags = self.relay_stdout_flags() if self._process is not None else None
        lines = [
            f"relay pipe: {self.pipe_bytes} bytes; eof={self.eof}; error={self.error!r}; "
            f"our end {reader}; relay stdout flags "
            f"{'unknown' if flags is None else format(flags, 'o')}"
        ]
        process = self._process
        if process is not None:
            try:
                stat = Path(f"/proc/{process.pid}/stat").read_text()
                state = stat[stat.rindex(")") + 2 :].split()[0]
            except (OSError, ValueError):
                state = "gone"
            lines.append(f"relay pid {process.pid}: returncode={process.returncode}, state {state}")
        for name in ("spool", "slot", "taken", "pid"):
            path = self.directory / name
            try:
                if path.is_dir():
                    items = sorted(f"{e.name}:{e.stat().st_size}" for e in os.scandir(path))
                    lines.append(f"{name}/ ({len(items)}): {' '.join(items[:80])}")
                else:
                    lines.append(f"{name}: {path.stat().st_size} bytes")
            except OSError:
                lines.append(f"{name}: absent")
        with contextlib.suppress(OSError):
            lines.append(f"bell: {self.bell_pending()} bytes of rings unread")
        lines.append(f"held in a delivery: {(self.control / 'in-delivery').exists()}")
        lines.append(f"records: {[(r.kind, len(r.data)) for r in self.records]}")
        with contextlib.suppress(OSError):
            lines.append(f"relay stderr: {self._stderr_path.read_text(errors='replace')[-2000:]!r}")
        return "\n".join(lines)

    @property
    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "COLLHIVE_STREAM": str(self.directory),
            "PATH": f"{self.directory}/bin:{os.environ['PATH']}",
        }

    async def flush(self, window: int = 0) -> None:
        """Wait until the relay has handed over everything rung so far. Every wait is bounded: a
        relay that cannot finish fails the test in seconds, naming what it was waiting for."""
        self.ended.clear()
        done = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", FLUSH_SCRIPT, "sh", str(self.directory), str(window)
        )
        try:
            await asyncio.wait_for(done.wait(), FLUSH_WAIT_SECONDS)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                done.kill()
            raise AssertionError(
                "the relay did not take the end marker: it is not reading its bell "
                f"(blocked writing its output?)\n{self.describe()}"
            ) from None
        try:
            await asyncio.wait_for(self.ended.wait(), FLUSH_WAIT_SECONDS)
        except TimeoutError:
            raise AssertionError(
                f"the relay took the end marker but never delivered it\n{self.describe()}"
            ) from None

    async def stop(self) -> None:
        if self._process is not None:
            if self._process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self._process.pid, 9)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._process.wait(), FLUSH_WAIT_SECONDS)
        if self._watcher is not None:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        if self._read_fd >= 0:
            self._loop.remove_reader(self._read_fd)
            os.close(self._read_fd)
            self._read_fd = -1

    async def __aenter__(self) -> LocalRelay:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()
