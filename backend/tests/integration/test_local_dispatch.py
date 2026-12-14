"""Integration tests for the local MCP relay dispatch round-trip.

Tests:
  1. Happy path: _dispatch_local_tool sends a local_dispatch_request frame and,
     when the client replies with {ok:true, result:{...}}, returns the result dict.
  2. Timeout: no reply within LOCAL_DISPATCH_TIMEOUT_SECONDS raises McpCallError.
  3. Disconnect mid-dispatch (future cancelled): raises McpCallError.
  4. ok:false with error code/message raises McpCallError with the error detail.
  5. No relay active (_local_dispatch_cb is None): _dispatch_local raises McpCallError
     with the "requires your desktop app" message.
  6. Full turn with local kind skill: audit_tool_calls row has dispatch_via='local_relay'.

These tests are unit/integration level — they do NOT require a real Electron client.
_dispatch_local_tool is called directly or via a _process_turn that uses a fake WebSocket
whose replies are scripted by the test.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.api.chat import _dispatch_local_tool
from backend.api.ws_router import PendingReplyRegistry
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
)
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.mcp_client.client import McpCallError

SERVER_ID = uuid.UUID("00000000-0000-4000-8000-000000000829")

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Fake WebSocket (mirrors the one in test_failed_turn_persistence.py)
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """Records every frame sent; supports scripted reply_json for two-way exchange."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.dead = False

    async def send_json(self, data: dict) -> None:
        if self.dead:
            raise RuntimeError("Cannot call 'send' once a close message has been sent")
        self.sent.append(data)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _drain() -> None:
    for _ in range(10):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _make_user(maker: async_sessionmaker) -> User:
    async with maker() as session:
        await session.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user


async def _make_conversation(maker: async_sessionmaker, user_id: uuid.UUID) -> Conversation:
    async with maker() as session:
        conv = Conversation(user_id=user_id)
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        return conv


async def _fetch_audit(maker: async_sessionmaker, audit_id: uuid.UUID) -> AuditEvent | None:
    async with maker() as session:
        return (
            await session.execute(select(AuditEvent).where(AuditEvent.id == audit_id))
        ).scalar_one_or_none()


def _patched_supervisor(run_impl):
    """Patch backend.api.chat.Supervisor so .run() delegates to run_impl."""
    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    mock_cls = MagicMock(return_value=mock_sup)
    return patch("backend.api.chat.Supervisor", mock_cls)


async def _run_turn(maker, user, conv, run_impl, *, message="hello"):
    """Drive _process_turn for one turn; return (ws, audit_id)."""
    from backend.api import chat as chat_module

    ws = FakeWebSocket()
    captured: dict = {}

    async def _wrapped(**kwargs):
        captured["audit_event_id"] = kwargs.get("audit_event_id")
        return await run_impl(**kwargs)

    async with maker() as db:
        conversation = await db.get(Conversation, conv.id)
        with _patched_supervisor(_wrapped):
            await chat_module._process_turn(
                ws,
                user,
                db,
                {"message": message, "conversation_id": str(conversation.id)},
            )
    await _drain()
    return ws, captured.get("audit_event_id")


# ===========================================================================
# 1. Happy path — _dispatch_local_tool sends request, receives reply
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_tool_happy_path():
    """_dispatch_local_tool sends local_dispatch_request and returns result on ok:true."""
    ws = FakeWebSocket()
    registry = PendingReplyRegistry()

    result_frame = {
        "type": "local_dispatch_result",
        "request_id": None,  # filled after we capture it
        "ok": True,
        "result": {"output": "hello from local"},
    }

    async def _reply_task():
        # Wait for the request frame to be sent.
        for _ in range(50):
            await asyncio.sleep(0.01)
            dispatch_frames = [f for f in ws.sent if f.get("type") == "local_dispatch_request"]
            if dispatch_frames:
                req_id = dispatch_frames[0]["request_id"]
                result_frame["request_id"] = req_id
                registry.resolve(req_id, result_frame)
                return

    asyncio.create_task(_reply_task())
    result = await _dispatch_local_tool(
        ws, registry, SERVER_ID, "My Server", "my_tool", {"arg": "val"}
    )

    assert result == {"output": "hello from local"}

    # The request frame should have been sent.
    req_frames = [f for f in ws.sent if f.get("type") == "local_dispatch_request"]
    assert len(req_frames) == 1
    # The desktop keys by id; the display name is only a label.
    assert req_frames[0]["server_id"] == str(SERVER_ID)
    assert req_frames[0]["server_display_name"] == "My Server"
    assert "server_name" not in req_frames[0]
    assert req_frames[0]["tool"] == "my_tool"
    assert req_frames[0]["arguments"] == {"arg": "val"}


# ===========================================================================
# 2. Timeout — no reply within timeout → McpCallError
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_tool_timeout(monkeypatch):
    """_dispatch_local_tool raises McpCallError after timeout with no reply."""
    import backend.api.chat as chat_module

    monkeypatch.setattr(chat_module, "LOCAL_DISPATCH_TIMEOUT_SECONDS", 0.05)
    # Re-import to pick up the monkeypatched value in the function scope.
    # The function reads LOCAL_DISPATCH_TIMEOUT_SECONDS from its module namespace at call time.

    ws = FakeWebSocket()
    registry = PendingReplyRegistry()

    with pytest.raises(McpCallError, match="timed out"):
        await chat_module._dispatch_local_tool(ws, registry, SERVER_ID, "Srv", "tool", {})


# ===========================================================================
# 3. Disconnect mid-dispatch — a lost result, not a failed turn
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_tool_disconnect():
    """When the pending reply is cancelled (the desktop's socket closed) the call
    is answered with an error-shaped "result was lost, not sent again" result:
    the turn goes on."""
    ws = FakeWebSocket()
    registry = PendingReplyRegistry()

    async def _cancel_task():
        # Wait for the request to be registered then cancel all.
        for _ in range(50):
            await asyncio.sleep(0.01)
            if registry.pending_count > 0:
                registry.cancel_all()
                return

    asyncio.create_task(_cancel_task())
    result = await _dispatch_local_tool(ws, registry, SERVER_ID, "Srv", "tool", {})
    assert result["isError"] is True
    assert "result was lost" in result["content"][0]["text"]
    assert "not sent again" in result["content"][0]["text"]


# ===========================================================================
# 4a. ok:false with consent_denied → McpCallError
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_tool_consent_denied():
    """ok:false with error.code='consent_denied' raises McpCallError."""
    ws = FakeWebSocket()
    registry = PendingReplyRegistry()

    async def _reply():
        for _ in range(50):
            await asyncio.sleep(0.01)
            frames = [f for f in ws.sent if f.get("type") == "local_dispatch_request"]
            if frames:
                req_id = frames[0]["request_id"]
                registry.resolve(
                    req_id,
                    {
                        "type": "local_dispatch_result",
                        "request_id": req_id,
                        "ok": False,
                        "error": {"code": "consent_denied", "message": "User declined consent"},
                    },
                )
                return

    asyncio.create_task(_reply())
    with pytest.raises(McpCallError, match="consent_denied"):
        await _dispatch_local_tool(ws, registry, SERVER_ID, "Srv", "tool", {})


# ===========================================================================
# 4b. ok:false with exec_error → McpCallError
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_tool_exec_error():
    """ok:false with error.code='exec_error' raises McpCallError."""
    ws = FakeWebSocket()
    registry = PendingReplyRegistry()

    async def _reply():
        for _ in range(50):
            await asyncio.sleep(0.01)
            frames = [f for f in ws.sent if f.get("type") == "local_dispatch_request"]
            if frames:
                req_id = frames[0]["request_id"]
                registry.resolve(
                    req_id,
                    {
                        "type": "local_dispatch_result",
                        "request_id": req_id,
                        "ok": False,
                        "error": {"code": "exec_error", "message": "Process crashed"},
                    },
                )
                return

    asyncio.create_task(_reply())
    with pytest.raises(McpCallError, match="exec_error"):
        await _dispatch_local_tool(ws, registry, SERVER_ID, "Srv", "tool", {})


# ===========================================================================
# 4c. ok:false with unknown_tool → McpCallError
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_tool_unknown_tool():
    """ok:false with error.code='unknown_tool' raises McpCallError."""
    ws = FakeWebSocket()
    registry = PendingReplyRegistry()

    async def _reply():
        for _ in range(50):
            await asyncio.sleep(0.01)
            frames = [f for f in ws.sent if f.get("type") == "local_dispatch_request"]
            if frames:
                req_id = frames[0]["request_id"]
                registry.resolve(
                    req_id,
                    {
                        "type": "local_dispatch_result",
                        "request_id": req_id,
                        "ok": False,
                        "error": {"code": "unknown_tool", "message": "Tool not found"},
                    },
                )
                return

    asyncio.create_task(_reply())
    with pytest.raises(McpCallError, match="unknown_tool"):
        await _dispatch_local_tool(ws, registry, SERVER_ID, "Srv", "tool", {})


# ===========================================================================
# 5. No relay active → _dispatch_local raises McpCallError
# ===========================================================================


@pytest.mark.asyncio
async def test_dispatch_local_no_relay_active():
    """_dispatch_local raises McpCallError when _local_dispatch_cb is None (no relay)."""
    from backend.agents.groups.base import _dispatch_local
    from backend.telemetry.writer import _local_dispatch_cb

    # Ensure the ContextVar is None (default).
    token = _local_dispatch_cb.set(None)
    try:
        with pytest.raises(McpCallError, match="desktop app"):
            await _dispatch_local(SERVER_ID, "Srv", "tool", {})
    finally:
        _local_dispatch_cb.reset(token)


# ===========================================================================
# 6. Full turn with local kind skill: dispatch_via='local_relay' in audit row
# ===========================================================================


@pytest.mark.asyncio
async def test_local_skill_turn_writes_dispatch_via(session_factory):
    """A turn whose Supervisor result carries dispatch_via='local_relay' writes it to audit."""
    from backend.agents.supervisor import SupervisorResult

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _local_relay_run(**kwargs):
        return SupervisorResult(
            response="done",
            persona_name="local-group",
            skill_name="local-skill",
            mcp_server_name="local-server",
            mcp_tool="my_tool",
            arguments={},
            dispatch_via="local_relay",
        )

    _ws, audit_id = await _run_turn(session_factory, user, conv, _local_relay_run)
    assert audit_id is not None

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit is not None
    assert audit.status == AuditStatus.SUCCESS
    assert audit.dispatch_via == "local_relay"


# ===========================================================================
# 7. Normal (non-local) turn: dispatch_via is NULL in audit row
# ===========================================================================


@pytest.mark.asyncio
async def test_normal_turn_dispatch_via_is_null(session_factory):
    """A normal (non-local) turn writes dispatch_via=NULL to the audit row."""
    from backend.agents.supervisor import SupervisorResult

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _normal_run(**kwargs):
        return SupervisorResult(
            response="normal response",
            persona_name="grp",
            skill_name="sk",
            mcp_server_name="srv",
            mcp_tool="tool",
            arguments={},
            dispatch_via=None,
        )

    _ws, audit_id = await _run_turn(session_factory, user, conv, _normal_run)
    assert audit_id is not None

    audit = await _fetch_audit(session_factory, audit_id)
    assert audit is not None
    assert audit.dispatch_via is None
