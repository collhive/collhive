"""Unit tests for RelayRegistry (backend/api/relay_registry.py).

Covers:
  A) RelayRegistry unit behaviour — pure, no DB.
  B) FrameRouter relay_announce hook — announce frame routing.
  C) Cross-connection dispatch via _dispatch_local_tool_via_relay.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

from backend.api.relay_registry import RelayConnection, RelayRegistry, relay_registry
from backend.api.ws_router import FrameRouter, PendingReplyRegistry
from backend.mcp_client.client import McpCallError

# ---------------------------------------------------------------------------
# Helpers shared across sections
# ---------------------------------------------------------------------------


def _make_conn() -> RelayConnection:
    """Create a RelayConnection with a fresh mock WebSocket and empty registry."""
    ws = AsyncMock()
    ws.send_json = AsyncMock()
    pending = PendingReplyRegistry()
    return RelayConnection(websocket=ws, pending_replies=pending)


class FakeWebSocket:
    """Programmable fake that yields frames from a queue and records sent frames.

    Mirrors the helper used in test_frame_router.py so the two files stay
    consistent.
    """

    def __init__(self, frames: list[dict | Exception]) -> None:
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
# A) RelayRegistry unit behaviour
# ---------------------------------------------------------------------------


class TestRelayRegistry:
    """Suite for RelayRegistry (isolated instance per test — not the singleton)."""

    def setup_method(self) -> None:
        self.reg = RelayRegistry()

    # A1 — register then get_active returns it
    def test_register_then_get_active_returns_conn(self) -> None:
        conn = _make_conn()
        self.reg.register("user-a", conn)
        assert self.reg.get_active("user-a") is conn

    # A2 — unknown user returns None
    def test_get_active_unknown_user_returns_none(self) -> None:
        assert self.reg.get_active("user-who-never-registered") is None

    # A3 — most-recently-registered wins
    def test_most_recently_registered_wins(self) -> None:
        conn1 = _make_conn()
        conn2 = _make_conn()
        self.reg.register("user-b", conn1)
        self.reg.register("user-b", conn2)
        assert self.reg.get_active("user-b") is conn2

    # A4 — deregister active conn; previous becomes active
    def test_deregister_active_returns_previous(self) -> None:
        conn1 = _make_conn()
        conn2 = _make_conn()
        self.reg.register("user-c", conn1)
        self.reg.register("user-c", conn2)
        self.reg.deregister("user-c", conn2)
        assert self.reg.get_active("user-c") is conn1

    # A5 — deregistering last conn leaves get_active → None and cleans up key
    def test_deregister_last_conn_cleans_up(self) -> None:
        conn = _make_conn()
        self.reg.register("user-d", conn)
        self.reg.deregister("user-d", conn)
        assert self.reg.get_active("user-d") is None
        # The internal dict must not keep an empty list dangling.
        assert "user-d" not in self.reg._by_user

    # A6 — deregister is idempotent: calling twice does not raise
    def test_deregister_twice_is_idempotent(self) -> None:
        conn = _make_conn()
        self.reg.register("user-e", conn)
        self.reg.deregister("user-e", conn)
        # Second deregister — should not raise
        self.reg.deregister("user-e", conn)

    # A7 — deregistering a conn that was never registered does not raise
    def test_deregister_never_registered_is_idempotent(self) -> None:
        conn = _make_conn()
        # Never registered — should not raise
        self.reg.deregister("user-f", conn)

    # A8 — different users are isolated from each other
    def test_different_users_are_isolated(self) -> None:
        conn_x = _make_conn()
        conn_y = _make_conn()
        self.reg.register("user-x", conn_x)
        self.reg.register("user-y", conn_y)

        assert self.reg.get_active("user-x") is conn_x
        assert self.reg.get_active("user-y") is conn_y

        self.reg.deregister("user-x", conn_x)
        assert self.reg.get_active("user-x") is None
        # user-y is unaffected
        assert self.reg.get_active("user-y") is conn_y

    # A9 — duplicate register of the same conn object is ignored (list stays clean)
    def test_duplicate_register_same_conn_is_ignored(self) -> None:
        conn = _make_conn()
        self.reg.register("user-g", conn)
        self.reg.register("user-g", conn)  # same object — must not be appended again
        # Deregistering once should leave no active conn.
        self.reg.deregister("user-g", conn)
        assert self.reg.get_active("user-g") is None


# ---------------------------------------------------------------------------
# B) FrameRouter relay_announce hook
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_relay_announce_calls_on_relay_announce_hook():
    """A relay_announce frame invokes on_relay_announce exactly once."""
    called_count = [0]

    def _hook() -> None:
        called_count[0] += 1

    ws = FakeWebSocket(
        frames=[
            {"type": "relay_announce"},
            WebSocketDisconnect(code=1000),
        ]
    )
    router = FrameRouter(ws, AsyncMock())
    router.on_relay_announce = _hook

    with pytest.raises(WebSocketDisconnect):
        await router.run()

    assert called_count[0] == 1, "on_relay_announce must be called exactly once"


@pytest.mark.asyncio
async def test_relay_announce_does_not_trigger_turn_handler():
    """A relay_announce frame must NOT be dispatched to the turn handler."""
    turn_called = [False]

    async def _turn(_data: dict) -> None:
        turn_called[0] = True

    ws = FakeWebSocket(
        frames=[
            {"type": "relay_announce"},
            WebSocketDisconnect(code=1000),
        ]
    )
    router = FrameRouter(ws, _turn)
    router.on_relay_announce = lambda: None

    with pytest.raises(WebSocketDisconnect):
        await router.run()

    assert not turn_called[0], "turn handler must NOT be called for relay_announce frames"


@pytest.mark.asyncio
async def test_relay_announce_without_hook_is_harmless():
    """If on_relay_announce is None (hook not set), a relay_announce frame is a no-op."""
    turn_called = [False]

    async def _turn(_data: dict) -> None:
        turn_called[0] = True

    ws = FakeWebSocket(
        frames=[
            {"type": "relay_announce"},
            WebSocketDisconnect(code=1000),
        ]
    )
    router = FrameRouter(ws, _turn)
    # on_relay_announce is None by default — do NOT set it

    # Must not crash
    with pytest.raises(WebSocketDisconnect):
        await router.run()

    assert not turn_called[0]


# ---------------------------------------------------------------------------
# C) Cross-connection dispatch via _dispatch_local_tool_via_relay
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_relay_registry():
    """Ensure the module-level relay_registry singleton is clean before/after each test."""
    # Snapshot state before
    original = dict(relay_registry._by_user)
    yield
    # Restore — replace the internal dict content so the same object is used
    relay_registry._by_user.clear()
    relay_registry._by_user.update(original)


@pytest.mark.asyncio
async def test_dispatch_via_relay_happy_path():
    """_dispatch_local_tool_via_relay dispatches over the relay connection and returns result."""
    from backend.api.chat import _dispatch_local_tool_via_relay

    user_id = uuid.uuid4()
    server_id = uuid.uuid4()

    # Create a fake relay websocket that records sent frames
    relay_ws = FakeWebSocket(frames=[])
    relay_pending = PendingReplyRegistry()
    relay_conn = RelayConnection(websocket=relay_ws, pending_replies=relay_pending)
    relay_registry.register(str(user_id), relay_conn)

    expected_result = {"output": "hello from relay"}

    async def _resolve_reply() -> None:
        # Wait for the local_dispatch_request frame on the relay websocket
        for _ in range(100):
            await asyncio.sleep(0.01)
            req_frames = [f for f in relay_ws.sent if f.get("type") == "local_dispatch_request"]
            if req_frames:
                req_id = req_frames[0]["request_id"]
                relay_pending.resolve(
                    req_id,
                    {
                        "type": "local_dispatch_result",
                        "request_id": req_id,
                        "ok": True,
                        "result": expected_result,
                    },
                )
                return

    asyncio.create_task(_resolve_reply())

    result = await _dispatch_local_tool_via_relay(
        user_id,
        server_id,
        "My Server",
        "my_tool",
        {"arg": "val"},
    )

    assert result == expected_result

    # The request frame went to the RELAY connection, not some other socket
    req_frames = [f for f in relay_ws.sent if f.get("type") == "local_dispatch_request"]
    assert len(req_frames) == 1
    # The desktop keys by id; the display name is only a label.
    assert req_frames[0]["server_id"] == str(server_id)
    assert req_frames[0]["server_display_name"] == "My Server"
    assert "server_name" not in req_frames[0]
    assert req_frames[0]["tool"] == "my_tool"
    assert req_frames[0]["arguments"] == {"arg": "val"}


@pytest.mark.asyncio
async def test_dispatch_via_relay_no_relay_raises_mcp_call_error():
    """_dispatch_local_tool_via_relay raises McpCallError when no relay is registered."""
    from backend.api.chat import _dispatch_local_tool_via_relay

    user_id = uuid.uuid4()
    server_id = uuid.uuid4()
    # No relay registered for this user

    with pytest.raises(McpCallError, match="desktop"):
        await _dispatch_local_tool_via_relay(
            user_id,
            server_id,
            "My Server",
            "my_tool",
            {},
        )


@pytest.mark.asyncio
async def test_dispatch_via_relay_disconnect_mid_dispatch_returns_a_lost_result():
    """A desktop that drops while a call waits:
    the call is answered with an error-shaped "result was lost, not sent again"
    result instead of failing the turn."""
    from backend.api.chat import _dispatch_local_tool_via_relay

    user_id = uuid.uuid4()
    server_id = uuid.uuid4()

    relay_ws = FakeWebSocket(frames=[])
    relay_pending = PendingReplyRegistry()
    relay_conn = RelayConnection(websocket=relay_ws, pending_replies=relay_pending)
    relay_registry.register(str(user_id), relay_conn)

    async def _cancel_after_request() -> None:
        # Wait until the dispatch has registered its pending reply then cancel all
        for _ in range(100):
            await asyncio.sleep(0.01)
            if relay_pending.pending_count > 0:
                relay_pending.cancel_all()
                return

    asyncio.create_task(_cancel_after_request())

    result = await _dispatch_local_tool_via_relay(
        user_id,
        server_id,
        "My Server",
        "my_tool",
        {},
    )
    assert result["isError"] is True
    assert "result was lost" in result["content"][0]["text"]
    assert "not sent again" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_dispatch_via_relay_uses_relay_not_caller_ws():
    """The local_dispatch_request goes to the RELAY websocket, not some other socket."""
    from backend.api.chat import _dispatch_local_tool_via_relay

    user_id = uuid.uuid4()
    server_id = uuid.uuid4()

    # Relay connection
    relay_ws = FakeWebSocket(frames=[])
    relay_pending = PendingReplyRegistry()
    relay_conn = RelayConnection(websocket=relay_ws, pending_replies=relay_pending)
    relay_registry.register(str(user_id), relay_conn)

    # A "caller" websocket that is NOT registered in the relay registry
    caller_ws = FakeWebSocket(frames=[])

    async def _resolve_relay() -> None:
        for _ in range(100):
            await asyncio.sleep(0.01)
            req_frames = [f for f in relay_ws.sent if f.get("type") == "local_dispatch_request"]
            if req_frames:
                req_id = req_frames[0]["request_id"]
                relay_pending.resolve(
                    req_id,
                    {
                        "type": "local_dispatch_result",
                        "request_id": req_id,
                        "ok": True,
                        "result": {"done": True},
                    },
                )
                return

    asyncio.create_task(_resolve_relay())

    await _dispatch_local_tool_via_relay(
        user_id,
        server_id,
        "Srv",
        "tool",
        {},
    )

    # Frame went to relay_ws
    assert any(f.get("type") == "local_dispatch_request" for f in relay_ws.sent)
    # Caller ws received nothing
    assert not any(f.get("type") == "local_dispatch_request" for f in caller_ws.sent)
