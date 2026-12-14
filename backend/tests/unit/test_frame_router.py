"""Unit tests for FrameRouter (backend/api/ws_router.py).

Uses a FakeWebSocket to avoid needing a real network connection.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from backend.api.ws_router import FrameRouter

# ---------------------------------------------------------------------------
# Fake WebSocket
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """Programmable fake that yields frames from a queue and records sent frames."""

    def __init__(self, frames: list[dict | Exception]) -> None:
        # Each item is either a dict (frame) or an Exception to raise.
        self._frames = list(frames)
        self.sent: list[dict] = []
        self.closed: bool = False
        self.close_code: int | None = None

    async def receive_json(self) -> dict:
        if not self._frames:
            raise WebSocketDisconnect(code=1000)
        item = self._frames.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code


# ---------------------------------------------------------------------------
# Unknown frame type is ignored (no crash, connection stays alive)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unknown_frame_type_ignored():
    """An unknown frame type is logged and ignored; the router exits cleanly on disconnect."""
    turn_called = False

    async def _turn(_data: dict) -> None:
        nonlocal turn_called
        turn_called = True

    ws = FakeWebSocket(
        frames=[
            {"type": "totally_unknown_type", "payload": "whatever"},
            WebSocketDisconnect(code=1000),
        ]
    )
    router = FrameRouter(ws, _turn)
    with pytest.raises(WebSocketDisconnect):
        await router.run()

    assert not turn_called, "turn handler must NOT be called for unknown frame types"


# ---------------------------------------------------------------------------
# Typeless / type:message frame is routed to the turn handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_typeless_frame_routes_to_turn():
    """A frame with no 'type' key is treated as a chat turn (backwards compat)."""
    received: list[dict] = []
    done = asyncio.Event()

    async def _turn(data: dict) -> None:
        received.append(data)
        done.set()

    frame = {"message": "hello, world"}
    # The disconnect arrives AFTER we give the turn task a chance to run.
    # We make the WS yield the frame first, then stall until the turn finishes,
    # then raise WebSocketDisconnect.
    yield_count = [0]
    original_frames = [frame]

    async def _patched_receive_json():
        if yield_count[0] == 0:
            yield_count[0] += 1
            return original_frames[0]
        # Wait until the turn task has run, then disconnect.
        await done.wait()
        raise WebSocketDisconnect(code=1000)

    ws = FakeWebSocket(frames=[])
    ws.receive_json = _patched_receive_json
    router = FrameRouter(ws, _turn)
    with pytest.raises(WebSocketDisconnect):
        await router.run()

    assert len(received) == 1
    assert received[0] == frame


@pytest.mark.asyncio
async def test_message_type_frame_routes_to_turn():
    """A frame with type='message' is treated as a chat turn."""
    received: list[dict] = []
    done = asyncio.Event()

    async def _turn(data: dict) -> None:
        received.append(data)
        done.set()

    frame = {"type": "message", "message": "hi"}
    yield_count = [0]

    async def _patched_receive_json():
        if yield_count[0] == 0:
            yield_count[0] += 1
            return frame
        await done.wait()
        raise WebSocketDisconnect(code=1000)

    ws = FakeWebSocket(frames=[])
    ws.receive_json = _patched_receive_json
    router = FrameRouter(ws, _turn)
    with pytest.raises(WebSocketDisconnect):
        await router.run()

    assert len(received) == 1
    assert received[0] == frame


# ---------------------------------------------------------------------------
# local_dispatch_result reply frame resolves a registered future
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reply_frame_resolves_pending_future():
    """A local_dispatch_result frame resolves the matching PendingReplyRegistry future."""
    reply_frame = {
        "type": "local_dispatch_result",
        "request_id": "r-abc",
        "ok": True,
        "result": {"answer": 42},
    }

    # Register a pending reply BEFORE the router sees the frame.
    ws = FakeWebSocket(frames=[reply_frame, WebSocketDisconnect(code=1000)])
    router = FrameRouter(ws, AsyncMock())

    fut = router.pending_replies.register("r-abc")
    run_task = asyncio.create_task(router.run())

    # Wait for the future to be resolved.
    try:
        resolved = await asyncio.wait_for(asyncio.shield(fut), timeout=1.0)
    finally:
        run_task.cancel()
        await asyncio.gather(run_task, return_exceptions=True)

    assert resolved == reply_frame


# ---------------------------------------------------------------------------
# Turns are serialised — a second chat frame while one is in-flight is dropped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_turn_while_in_flight_is_dropped():
    """A second chat-turn frame arriving while a turn is active is dropped (not launched)."""
    first_started = asyncio.Event()
    first_unblock = asyncio.Event()
    call_count = 0

    async def _slow_turn(_data: dict) -> None:
        nonlocal call_count
        call_count += 1
        first_started.set()
        await first_unblock.wait()

    # Deliver frames one at a time using a controlled queue so we can interleave events.
    frame_queue: list[dict | Exception] = [
        {"type": "message", "message": "first"},
        {"type": "message", "message": "second"},  # should be dropped
        WebSocketDisconnect(code=1000),
    ]

    async def _patched_receive_json():
        if not frame_queue:
            raise WebSocketDisconnect(code=1000)
        item = frame_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        # After delivering the second frame, wait for the first turn to finish.
        if item.get("message") == "second":
            await first_started.wait()  # ensure first turn is running
        return item

    ws = FakeWebSocket(frames=[])
    ws.receive_json = _patched_receive_json
    router = FrameRouter(ws, _slow_turn)

    async def _run():
        with pytest.raises(WebSocketDisconnect):
            await router.run()

    run_task = asyncio.create_task(_run())

    # Wait until the first turn has started.
    await asyncio.wait_for(first_started.wait(), timeout=2.0)

    # Unblock the first turn.
    first_unblock.set()
    await run_task

    # Only the first turn handler was called.
    assert call_count == 1


# ---------------------------------------------------------------------------
# Disconnect / loop-exit cancels the active turn + pending replies
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnect_cancels_active_turn():
    """On WebSocketDisconnect, the active turn task is cancelled."""
    turn_started = asyncio.Event()
    turn_cancelled = asyncio.Event()

    async def _blocking_turn(_data: dict) -> None:
        try:
            turn_started.set()
            await asyncio.sleep(99)
        except asyncio.CancelledError:
            turn_cancelled.set()
            raise

    call_count = [0]

    async def _patched_receive():
        call_count[0] += 1
        if call_count[0] == 1:
            # Return the first frame that starts the turn.
            return {"type": "message", "message": "start"}
        # Wait until the turn has actually started, then disconnect.
        await turn_started.wait()
        raise WebSocketDisconnect(code=1000)

    ws = FakeWebSocket(frames=[])
    ws.receive_json = _patched_receive

    router = FrameRouter(ws, _blocking_turn)
    with pytest.raises(WebSocketDisconnect):
        await router.run()

    # Give the cancelled task time to handle CancelledError.
    await asyncio.sleep(0.05)
    assert turn_cancelled.is_set(), "Active turn must be cancelled on disconnect"


@pytest.mark.asyncio
async def test_disconnect_cancels_pending_replies():
    """On disconnect, pending replies are cancelled via close()."""
    ws = FakeWebSocket(frames=[WebSocketDisconnect(code=1000)])
    router = FrameRouter(ws, AsyncMock())

    fut = router.pending_replies.register("pending-req")

    with pytest.raises(WebSocketDisconnect):
        await router.run()

    router.close()

    # The future should be cancelled.
    assert fut.cancelled() or fut.done()


# ---------------------------------------------------------------------------
# Hardening: unexpected exception escaping the turn path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unexpected_exception_from_turn_handler():
    """
    An unhandled exception raised inside the turn coroutine must NOT be silently
    swallowed.

    FrameRouter attaches a done-callback to every turn task via
    ``task.add_done_callback(_on_turn_done)``.  When the task finishes with an
    exception the callback:
      1. Logs the exception at ERROR (so it is never lost).
      2. Schedules a best-effort ``send_json`` of a generic ``{"type": "error",
         "code": "internal_error", ...}`` frame so the client is notified.

    This test verifies that after a crashing turn handler exactly one error frame
    with ``type == "error"`` and ``code == "internal_error"`` is delivered to the
    client.
    """
    exception_raised = asyncio.Event()
    call_count = [0]

    async def _crashing_turn(_data: dict) -> None:
        exception_raised.set()
        raise RuntimeError("Simulated unexpected turn crash")

    # Deliver the crash frame, then wait until we know the task ran and the
    # done-callback has had time to schedule and execute the error send, then
    # disconnect.
    async def _patched_receive():
        call_count[0] += 1
        if call_count[0] == 1:
            return {"type": "message", "message": "crash me"}
        # Wait for the task to have been spawned and run.
        await exception_raised.wait()
        # Give the done-callback's scheduled _send_turn_error task time to run.
        await asyncio.sleep(0.05)
        raise WebSocketDisconnect(code=1000)

    ws = FakeWebSocket(frames=[])
    ws.receive_json = _patched_receive
    router = FrameRouter(ws, _crashing_turn)

    with pytest.raises(WebSocketDisconnect):
        await router.run()

    # Give any remaining scheduled tasks time to complete.
    await asyncio.sleep(0.05)

    # The exception was raised inside the task.
    assert exception_raised.is_set(), "Turn handler must have been called"

    # The done-callback must have sent exactly one error frame to the client.
    error_frames = [f for f in ws.sent if f.get("type") == "error"]
    assert len(error_frames) == 1, (
        f"Expected exactly 1 error frame after a crashing turn, got {len(error_frames)}: {ws.sent}"
    )
    assert error_frames[0].get("code") == "internal_error", (
        f"Error frame must have code='internal_error', got: {error_frames[0]}"
    )
