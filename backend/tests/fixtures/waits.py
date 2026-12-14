"""One wait helper for tests that wait for something to HAPPEN (lane E).

A test that waits for an event with a short fixed deadline passes on an idle host and fails
when the host is loaded: a starved event loop or a slow database delays the step but never
prevents it. The cure is a long deadline - it costs nothing when the step is on time, and
``pytest-timeout`` (600 s) still backstops a real hang - and a failure that names what was
awaited and the last value seen, not a bare "condition not reached".

This is for waits in the direction "X will happen". A test that relies on something NOT
happening, or on a product timeout firing first, must not use a short test deadline for it:
patch the product timeout tiny and wait here on the outcome.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import Any

DEFAULT_WAIT_SECONDS = 120.0


def _name(predicate: Callable[..., Any], describe: str | None) -> str:
    return describe or getattr(predicate, "__qualname__", repr(predicate))


async def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = DEFAULT_WAIT_SECONDS,
    describe: str | None = None,
    interval: float = 0.01,
) -> Any:
    """Poll ``predicate`` (sync or async) until it is truthy; return that value.

    On timeout fail with ``AssertionError`` naming ``describe`` (default: the predicate) and the
    last value it returned.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: Any = None
    while True:
        value = predicate()
        if inspect.isawaitable(value):
            value = await value
        if value:
            return value
        last = value
        if loop.time() > deadline:
            raise AssertionError(
                f"condition not reached within {timeout:g}s: {_name(predicate, describe)}"
                f" (last value: {last!r})"
            )
        await asyncio.sleep(interval)


async def until(predicate: Callable[[], Any], timeout: float = DEFAULT_WAIT_SECONDS) -> None:
    """``wait_until`` under the name and shape the suite's tests already use."""
    await wait_until(predicate, timeout=timeout)


async def until_async(
    predicate: Callable[[], Awaitable[Any]], timeout: float = DEFAULT_WAIT_SECONDS
) -> None:
    await wait_until(predicate, timeout=timeout, interval=0.02)


def wait_until_sync(
    predicate: Callable[[], Any],
    *,
    timeout: float = DEFAULT_WAIT_SECONDS,
    describe: str | None = None,
    interval: float = 0.02,
) -> Any:
    """``wait_until`` for a synchronous test (no event loop): same failure message."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(
                f"condition not reached within {timeout:g}s: {_name(predicate, describe)}"
                f" (last value: {value!r})"
            )
        time.sleep(interval)


async def idle(runner: Any) -> None:
    """Wait for every turn of ``runner`` to end; fail, naming what still runs, if one does not.

    ``InProcessTurnRunner.wait_idle`` returns silently when its timeout elapses, so a test that
    used it carried on with a turn still running and failed later, somewhere else. This one
    cannot pass over an unfinished turn.
    """
    await runner.wait_idle(DEFAULT_WAIT_SECONDS)
    running = [
        f"{turn.user_id}/{turn.conversation_id} ({turn.status})"
        for turn in runner._turns
        if turn.task is not None and not turn.task.done()
    ]
    assert not running, f"turns still running after {DEFAULT_WAIT_SECONDS:g}s: {running}"
