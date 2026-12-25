"""A closed channel is no longer read: the relay's exec stream is let go of at once."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from backend.sandbox_runner.docker_backend import DockerStreamRelay


class FakeStream:
    """An exec stream that never ends and counts what is read from it."""

    def __init__(self) -> None:
        self.reads = 0

    async def read_out(self):
        self.reads += 1
        await asyncio.sleep(0)
        return SimpleNamespace(stream=1, data=b"x" * 1024)


class FakeExecution:
    def __init__(self, stream: FakeStream) -> None:
        self._stream = stream

    def start(self, detach: bool = False):
        stream = self._stream

        class Context:
            async def __aenter__(self):
                return stream

            async def __aexit__(self, *exc):
                return False

        return Context()


@pytest.mark.asyncio
async def test_nothing_is_read_from_the_relay_after_the_channel_is_closed():
    stream = FakeStream()
    seen: list[bytes] = []
    holder: dict = {}

    def on_data(data: bytes) -> None:
        seen.append(data)
        if len(seen) == 3:  # the pump closes the channel here
            holder["relay"].abandon()

    ended = asyncio.Event()
    holder["relay"] = DockerStreamRelay(
        backend=None,  # type: ignore[arg-type]
        execution=FakeExecution(stream),
        user="1:1",
        directory="/tmp/collhive-stream-x",
        marker=None,
        container_id="c",
        on_data=on_data,
        on_eof=ended.set,
    )
    await asyncio.wait_for(ended.wait(), 5)
    reads_at_close = stream.reads
    await asyncio.sleep(0.05)
    assert len(seen) == 3 and stream.reads == reads_at_close <= 4
