"""A live-view channel on the host: the REAL relay script (`stream_channel.RELAY_SCRIPT`) run
with the host's `/bin/sh` and coreutils, its records parsed as the runner parses them. What it
does not cover is Docker itself (the exec stream, the call's uid): those have their own tests."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import subprocess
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


# How long a test waits for the relay before it fails, in seconds.
FLUSH_WAIT_SECONDS = 15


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
        self._reader: asyncio.Task | None = None
        self._changed = asyncio.Event()
        self.reading = asyncio.Event()
        self.reading.set()
        # The most the spool held at once, watched while the relay runs (polled every few
        # milliseconds: a peak between two looks is missed, so compare it with a margin).
        self.peak_files = 0
        self.peak_bytes = 0
        self._watcher: asyncio.Task | None = None

    async def start(self) -> None:
        self._process = await asyncio.create_subprocess_exec(
            "/bin/sh",
            "-c",
            RELAY_SCRIPT,
            "sh",
            str(self.directory),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._reader = asyncio.ensure_future(self._read())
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

    async def _read(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        while True:
            await self.reading.wait()
            data = await self._process.stdout.read(65536)
            if not data:
                break
            try:
                found = self._parser.feed(data)
            except StreamProtocolError as exc:
                self.error = exc
                break
            for record in found:
                if record.kind == "R":
                    self.ready.set()
                elif record.kind == "E":
                    self.ended.set()
                else:
                    self.records.append(record)
            self._changed.set()
        self.eof = True
        self.ready.set()
        self.ended.set()

    def pause_reading(self) -> None:
        """Stop reading the relay's stdout, at the transport (so nothing more is taken into the
        stream's buffer either): the relay then blocks writing it as soon as the pipe is full, in
        the middle of a delivery, as when the runner pauses it. The pipe holds 64 KiB, so any
        record over that blocks it, whatever the machine."""
        self.reading.clear()
        assert self._process is not None
        pipe = self._process._transport.get_pipe_transport(1)  # type: ignore[attr-defined]
        pipe.pause_reading()
        # A pipe can hold up to a megabyte on some kernels: make it the smallest, so a record of
        # a few hundred KiB blocks the relay whatever the machine.
        with contextlib.suppress(OSError, ValueError):
            fcntl.fcntl(pipe.get_extra_info("pipe").fileno(), 1031, 4096)  # F_SETPIPE_SZ

    def resume_reading(self) -> None:
        assert self._process is not None
        self._process._transport.get_pipe_transport(1).resume_reading()  # type: ignore[attr-defined]
        self.reading.set()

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
                "(blocked writing its output?)"
            ) from None
        try:
            await asyncio.wait_for(self.ended.wait(), FLUSH_WAIT_SECONDS)
        except TimeoutError:
            raise AssertionError("the relay took the end marker but never delivered it") from None

    async def stop(self) -> None:
        # A paused output pipe never reports its end, so a killed relay would never be reaped:
        # read again first, and bound the wait whatever happens.
        if self._process is not None:
            with contextlib.suppress(Exception):
                self._process._transport.get_pipe_transport(1).resume_reading()  # type: ignore[attr-defined]
            self.reading.set()
            if self._process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(self._process.pid, 9)
            try:
                await asyncio.wait_for(self._process.wait(), FLUSH_WAIT_SECONDS)
            except TimeoutError:
                with contextlib.suppress(Exception):
                    self._process._transport.close()  # type: ignore[attr-defined]
        if self._watcher is not None:
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)

    async def __aenter__(self) -> LocalRelay:
        await self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()
