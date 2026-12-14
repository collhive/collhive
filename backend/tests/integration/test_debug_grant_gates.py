"""The debug-payload gate is the per-user grant ``users.debug_enabled`` alone.

Before the per-user grant both WebSockets streamed the debug payloads iff ``DEV_AUTH_BYPASS``
was on AND the caller was the dev-bypass seed user. Decided 2026-10-06: the per-user grant is the
ONLY gate, read
through ``backend.services.debug_gate.debug_payloads_allowed`` by both:

- ``backend/api/chat.py::_process_turn``;
- ``backend/api/admin/agent_ws.py::_process_admin_turn``.

Each is driven through its real entry point with the LLM side mocked, and
the test reads ``debug_mode_ctx`` from inside the mocked turn — the value
every downstream debug emitter reads. Pinned here:

- a user holding the grant gets debug when they ask for it, and not when
  they don't;
- a user without it never gets it, admin or not;
- the bypass alone (the dev seed WITHOUT the flag, bypass on) no longer
  enables it — the old branch turns that case red;
- the flag is read per turn: revoked between two turns of ONE connection,
  the second turn gets no debug.

Also pins that the payload events themselves stay stream-only: they reach
the stream callback and are never written to ``audit_trace_events``.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import WebSocketDisconnect
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.admin_agent.agent import AdminAgentResponse
from backend.agents.llm import debug_mode_ctx
from backend.agents.supervisor import SupervisorResult
from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import TraceEventType
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.db.models.identity import User, WebSession
from backend.services._dev_seed import DEV_SSO_SUBJECT
from backend.telemetry import writer
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_admin_agent_ws import (
    ASYNC_URL,
    _make_bearer_token,
    _mock_admin_agent,
    _run_and_capture,
)
from backend.tests.integration.test_admin_agent_ws import (
    FakeWebSocket as AdminFakeWebSocket,
)
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket as ChatFakeWebSocket,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _drain_background_tasks,
    _patched_supervisor,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _make_user(sf: async_sessionmaker, *, role: str, debug_enabled: bool) -> User:
    async with sf() as s:
        user = User(
            email=f"{role}-{uuid.uuid4()}@test.com",
            display_name="A Real User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role=role,
            debug_enabled=debug_enabled,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _set_debug(sf: async_sessionmaker, user_id: uuid.UUID, value: bool) -> None:
    async with sf() as s:
        await s.execute(update(User).where(User.id == user_id).values(debug_enabled=value))
        await s.commit()


@asynccontextmanager
async def _seed_user_without_the_flag(sf: async_sessionmaker):
    """The dev-bypass seed user (committed) with ``debug_enabled = false`` —
    the state the old bypass branch still granted debug to. Reuses one
    another test left behind (``sso_subject`` is unique) and restores its
    ``active``/``debug_enabled`` afterwards; otherwise creates it and
    removes it, with the audit rows this test's turns wrote, afterwards."""
    async with sf() as s:
        existing = (
            await s.execute(select(User).where(User.sso_subject == DEV_SSO_SUBJECT))
        ).scalar_one_or_none()
        if existing is not None:
            saved = (existing.active, existing.debug_enabled)
            existing.active = True
            existing.debug_enabled = False
            await s.commit()
    if existing is not None:
        try:
            yield existing
        finally:
            async with sf() as s:
                await s.execute(
                    update(User)
                    .where(User.id == existing.id)
                    .values(active=saved[0], debug_enabled=saved[1])
                )
                await s.commit()
        return
    async with sf() as s:
        user = User(
            email=f"dev-{uuid.uuid4()}@collhive.local",
            display_name="Dev Admin",
            sso_subject=DEV_SSO_SUBJECT,
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
    try:
        yield user
    finally:
        async with sf() as s:
            await s.execute(delete(AuditEvent).where(AuditEvent.user_id == user.id))
            await s.execute(delete(WebSession).where(WebSession.user_id == user.id))
            await s.execute(delete(User).where(User.id == user.id))
            await s.commit()


class _SequentialWebSocket:
    """Delivers each frame only once the previous turn has finished, runs
    ``between`` (if given) before every frame after the first, then
    disconnects once the last turn is done. Serves both WebSocket handlers
    (each launches a turn as an ``asyncio`` task over its ``_turn_handler``
    closure)."""

    def __init__(self, frames: list[dict], between=None) -> None:
        self._frames = list(frames)
        self._delivered = 0
        self._between = between
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}
        self.closed = False

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def _wait_for_turns(self) -> None:
        me = asyncio.current_task()
        turns = [
            t
            for t in asyncio.all_tasks()
            if t is not me and "_turn_handler" in t.get_coro().__qualname__
        ]
        if turns:
            await asyncio.wait(turns)
        # An employee chat turn is a task of the turn runner.
        from backend.turns import get_turn_runner

        await idle(get_turn_runner())
        from backend.tests.fixtures.chat_queue import drain_chat

        await drain_chat(me)
        for _ in range(3):
            await asyncio.sleep(0)

    async def receive_json(self) -> dict:
        if self._delivered:
            await self._wait_for_turns()
        if self._frames:
            if self._delivered and self._between is not None:
                await self._between()
            self._delivered += 1
            return self._frames.pop(0)
        raise WebSocketDisconnect(code=1000)


# ---------------------------------------------------------------------------
# chat.py — /ws/chat
# ---------------------------------------------------------------------------


async def _make_conversation(sf: async_sessionmaker, user: User) -> uuid.UUID:
    async with sf() as s:
        conversation = Conversation(user_id=user.id)
        s.add(conversation)
        await s.commit()
        return conversation.id


_ABSENT = object()


async def _chat_turn_debug_flag(sf: async_sessionmaker, user: User, *, requested) -> bool:
    """One chat turn whose frame carries ``debug=requested`` (the
    request is per turn, in the frame; ``_ABSENT`` omits the field)."""
    from backend.api import chat as chat_module

    seen: dict[str, bool] = {}

    async def _run(**kwargs):
        seen["debug"] = debug_mode_ctx.get()
        return SupervisorResult(response="ok", persona_name="p")

    conversation_id = await _make_conversation(sf, user)
    frame: dict = {"message": "hello", "conversation_id": str(conversation_id)}
    if requested is not _ABSENT:
        frame["debug"] = requested
    async with sf() as db:
        db_user = await db.get(User, user.id)
        with _patched_supervisor(_run):
            await chat_module._process_turn(
                ChatFakeWebSocket(),
                db_user,
                db,
                frame,
            )
    await _drain_background_tasks()
    assert "debug" in seen, "the mocked Supervisor must have run"
    return seen["debug"]


@pytest.mark.asyncio
async def test_chat_debug_given_to_a_user_with_the_grant(session_factory, monkeypatch):
    """An ordinary employee (role ``user``) with the grant gets debug —
    with the bypass off, so nothing but the flag can be what opened it."""
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    user = await _make_user(session_factory, role="user", debug_enabled=True)
    assert await _chat_turn_debug_flag(session_factory, user, requested=True) is True


@pytest.mark.asyncio
async def test_chat_debug_withheld_when_the_client_does_not_ask(session_factory):
    user = await _make_user(session_factory, role="user", debug_enabled=True)
    assert await _chat_turn_debug_flag(session_factory, user, requested=False) is False


@pytest.mark.asyncio
async def test_chat_debug_withheld_when_the_frame_has_no_debug_field(session_factory):
    """The frame is the only source (the ``?debug=`` connect parameter is
    retired): no ``debug`` field, no debug — grant or not."""
    user = await _make_user(session_factory, role="user", debug_enabled=True)
    assert await _chat_turn_debug_flag(session_factory, user, requested=_ABSENT) is False


@pytest.mark.asyncio
async def test_chat_debug_requested_per_turn_on_one_connection(session_factory):
    """Debug is asked for per frame: turn 1 without it, turn 2 with it, on
    the SAME connection — no reconnect needed to switch it on."""
    from backend.api import chat as chat_module

    user = await _make_user(session_factory, role="user", debug_enabled=True)
    token = await _make_bearer_token(session_factory, user)
    conversation_id = await _make_conversation(session_factory, user)
    seen: list[bool] = []

    async def _run(**kwargs):
        seen.append(debug_mode_ctx.get())
        return SupervisorResult(response="ok", persona_name="p")

    base = {"message": "hello", "conversation_id": str(conversation_id)}
    ws = _SequentialWebSocket([{**base, "debug": False}, {**base, "debug": True}])
    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, token, None)
    await _drain_background_tasks()

    assert seen == [False, True], ws.sent


@pytest.mark.asyncio
async def test_chat_debug_withheld_from_an_admin_without_the_grant(session_factory, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_user(session_factory, role="admin", debug_enabled=False)
    assert await _chat_turn_debug_flag(session_factory, admin, requested=True) is False


@pytest.mark.asyncio
async def test_chat_bypass_alone_no_longer_enables_debug(session_factory, monkeypatch):
    """The dev seed WITHOUT the flag, bypass on — exactly what the earlier
    branch (``bypass_enabled and actor.is_dev_seed``) granted debug to."""
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    async with _seed_user_without_the_flag(session_factory) as seed:
        assert await _chat_turn_debug_flag(session_factory, seed, requested=True) is False


@pytest.mark.asyncio
async def test_chat_revoked_grant_stops_debug_on_the_next_turn(session_factory):
    """Two turns on ONE connection; the grant is revoked between them. The
    handler re-reads the user every turn, so turn 2 gets no debug."""
    from backend.api import chat as chat_module

    user = await _make_user(session_factory, role="user", debug_enabled=True)
    token = await _make_bearer_token(session_factory, user)
    conversation_id = await _make_conversation(session_factory, user)
    seen: list[bool] = []

    async def _run(**kwargs):
        seen.append(debug_mode_ctx.get())
        return SupervisorResult(response="ok", persona_name="p")

    frame = {"message": "hello", "conversation_id": str(conversation_id), "debug": True}
    ws = _SequentialWebSocket(
        [dict(frame), dict(frame)],
        between=lambda: _set_debug(session_factory, user.id, False),
    )
    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, token, None)
    await _drain_background_tasks()

    assert seen == [True, False], ws.sent


# ---------------------------------------------------------------------------
# admin/agent_ws.py — /ws/admin/agent
# ---------------------------------------------------------------------------


async def _admin_turn_debug_flag(sf: async_sessionmaker, user: User, *, requested=True) -> bool:
    token = await _make_bearer_token(sf, user)
    seen: dict[str, bool] = {}

    async def _run(**kwargs):
        seen["debug"] = debug_mode_ctx.get()
        return AdminAgentResponse(text="ok", actions=[])

    patcher, _instance = _mock_admin_agent(_run)
    frame: dict = {"type": "prompt", "prompt": "hi"}
    if requested:
        frame["debug"] = True
    ws = AdminFakeWebSocket(frames=[frame])
    with patcher:
        await _run_and_capture(ws, token)
    assert not ws.closed, "an admin token must be accepted"
    assert "debug" in seen, "the mocked AdminAgent must have run"
    return seen["debug"]


@pytest.mark.asyncio
async def test_admin_agent_debug_withheld_when_the_client_does_not_ask(session_factory):
    """A granted admin whose frame carries no ``debug`` gets none."""
    admin = await _make_user(session_factory, role="admin", debug_enabled=True)
    assert await _admin_turn_debug_flag(session_factory, admin, requested=False) is False


@pytest.mark.asyncio
async def test_admin_agent_debug_given_to_an_admin_with_the_grant(session_factory, monkeypatch):
    monkeypatch.delenv(ENV_DEV_AUTH_BYPASS, raising=False)
    admin = await _make_user(session_factory, role="admin", debug_enabled=True)
    assert await _admin_turn_debug_flag(session_factory, admin) is True


@pytest.mark.asyncio
async def test_admin_agent_debug_withheld_from_an_admin_without_the_grant(
    session_factory, monkeypatch
):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    admin = await _make_user(session_factory, role="admin", debug_enabled=False)
    assert await _admin_turn_debug_flag(session_factory, admin) is False


@pytest.mark.asyncio
async def test_admin_agent_bypass_alone_no_longer_enables_debug(session_factory, monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")
    async with _seed_user_without_the_flag(session_factory) as seed:
        assert await _admin_turn_debug_flag(session_factory, seed) is False


@pytest.mark.asyncio
async def test_admin_agent_revoked_grant_stops_debug_on_the_next_turn(session_factory):
    from backend.api.admin import agent_ws

    admin = await _make_user(session_factory, role="admin", debug_enabled=True)
    token = await _make_bearer_token(session_factory, admin)
    seen: list[bool] = []

    async def _run(**kwargs):
        seen.append(debug_mode_ctx.get())
        return AdminAgentResponse(text="ok", actions=[])

    frame = {"type": "prompt", "prompt": "hi", "debug": True}
    ws = _SequentialWebSocket(
        [dict(frame), dict(frame)],
        between=lambda: _set_debug(session_factory, admin.id, False),
    )
    patcher, _instance = _mock_admin_agent(_run)
    with patcher:
        await agent_ws._handle_admin_agent(ws, token)
    await _drain_background_tasks()

    assert not ws.closed, "an admin token must be accepted"
    assert seen == [True, False], ws.sent


# ---------------------------------------------------------------------------
# The payloads stay stream-only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_debug_payload_events_are_streamed_but_never_persisted(session_factory):
    """``llm_request_payload``/``llm_response_payload`` reach the stream
    callback and are never written to ``audit_trace_events``; an ordinary
    event in the same turn is both streamed and written (proving the write
    path ran)."""
    audit_event_id = uuid.uuid4()
    streamed: list[str] = []

    async def _cb(event_type, sequence, actor, payload, ts=None):
        streamed.append(str(event_type))

    token = writer._trace_stream_cb.set(_cb)
    try:
        writer.write_trace_event(
            audit_event_id, 0, TraceEventType.LLM_REQUEST_PAYLOAD, "subagent", {"p": 1}
        )
        writer.write_trace_event(
            audit_event_id, 1, TraceEventType.LLM_RESPONSE_PAYLOAD, "subagent", {"p": 2}
        )
        writer.write_trace_event(audit_event_id, 2, TraceEventType.TOOL_CALLED, "subagent", {})
    finally:
        writer._trace_stream_cb.reset(token)
    await writer.drain_pending_writes()
    await _drain_background_tasks()

    assert streamed == [
        TraceEventType.LLM_REQUEST_PAYLOAD.value,
        TraceEventType.LLM_RESPONSE_PAYLOAD.value,
        TraceEventType.TOOL_CALLED.value,
    ]
    async with session_factory() as s:
        persisted = (
            (
                await s.execute(
                    select(AgentTraceEvent.event_type).where(
                        AgentTraceEvent.audit_event_id == audit_event_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert persisted == [TraceEventType.TOOL_CALLED.value]
