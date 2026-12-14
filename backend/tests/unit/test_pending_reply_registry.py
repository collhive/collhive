"""Unit tests for PendingReplyRegistry (backend/api/ws_router.py).

All tests are sync-style except those that await registry operations.
asyncio.get_event_loop() is available inside pytest-asyncio function-scoped
coroutines, so no extra setup is needed.
"""

import asyncio

import pytest

from backend.api.ws_router import PendingReplyRegistry

# ---------------------------------------------------------------------------
# Register + resolve + await_reply — happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_resolve_await_happy_path():
    """register → resolve → await_reply returns the resolved frame."""
    reg = PendingReplyRegistry()
    reg.register("req-1")
    frame = {"type": "local_dispatch_result", "request_id": "req-1", "ok": True, "result": {"x": 1}}

    # Resolve must happen before (or concurrently with) await_reply.
    # Schedule the resolve as a task so await_reply can start first.
    async def _resolve_later():
        await asyncio.sleep(0)
        reg.resolve("req-1", frame)

    asyncio.create_task(_resolve_later())
    result = await reg.await_reply("req-1", timeout=2.0)
    assert result == frame
    # Registration cleaned up after await_reply returns.
    assert reg.pending_count == 0


# ---------------------------------------------------------------------------
# Duplicate register raises
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_register_raises():
    """Registering the same request_id twice raises RuntimeError."""
    reg = PendingReplyRegistry()
    reg.register("dup-id")
    with pytest.raises(RuntimeError, match="already registered"):
        reg.register("dup-id")


# ---------------------------------------------------------------------------
# await_reply timeout raises TimeoutError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_await_reply_timeout():
    """await_reply raises asyncio.TimeoutError when no reply arrives within timeout."""
    reg = PendingReplyRegistry()
    reg.register("timeout-id")
    with pytest.raises(TimeoutError):
        await reg.await_reply("timeout-id", timeout=0.01)
    # Registration is cleaned up even on timeout.
    assert reg.pending_count == 0


# ---------------------------------------------------------------------------
# cancel_all cancels outstanding futures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_all_cancels_outstanding_futures():
    """cancel_all() cancels every pending future and clears the registry."""
    reg = PendingReplyRegistry()
    reg.register("a")
    reg.register("b")
    assert reg.pending_count == 2

    reg.cancel_all()
    assert reg.pending_count == 0


@pytest.mark.asyncio
async def test_cancel_all_causes_awaiter_to_raise():
    """A coroutine already awaiting a future receives CancelledError after cancel_all()."""
    reg = PendingReplyRegistry()
    reg.register("cancel-me")

    cancelled = asyncio.Event()

    async def _awaiter():
        try:
            await reg.await_reply("cancel-me", timeout=10.0)
        except (asyncio.CancelledError, BaseException):
            cancelled.set()

    task = asyncio.create_task(_awaiter())
    await asyncio.sleep(0)  # let the task start and block on await_reply
    reg.cancel_all()
    await asyncio.gather(task, return_exceptions=True)
    assert cancelled.is_set()


# ---------------------------------------------------------------------------
# resolve for unknown id returns False
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_unknown_id_returns_false():
    """resolve() for an unregistered request_id returns False without raising."""
    reg = PendingReplyRegistry()
    result = reg.resolve("unknown-id", {"type": "local_dispatch_result"})
    assert result is False


# ---------------------------------------------------------------------------
# await_reply for unregistered id raises KeyError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_await_reply_unregistered_raises_key_error():
    """await_reply() for a request_id that was never registered raises KeyError."""
    reg = PendingReplyRegistry()
    with pytest.raises(KeyError, match="No pending reply"):
        await reg.await_reply("never-registered", timeout=1.0)


# ---------------------------------------------------------------------------
# pending_count property tracks registrations
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_count_tracks_state():
    """pending_count reflects the number of active registrations."""
    reg = PendingReplyRegistry()
    assert reg.pending_count == 0

    reg.register("one")
    assert reg.pending_count == 1

    reg.register("two")
    assert reg.pending_count == 2

    # Resolve one via await_reply — count drops after await completes.
    async def _resolve_one():
        await asyncio.sleep(0)
        reg.resolve("one", {"ok": True})

    asyncio.create_task(_resolve_one())
    await reg.await_reply("one", timeout=1.0)
    assert reg.pending_count == 1

    reg.cancel_all()
    assert reg.pending_count == 0
