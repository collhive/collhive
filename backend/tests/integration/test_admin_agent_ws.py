"""Integration tests for the admin-agent WebSocket endpoint (WS).

Covers the transport migration from SSE to WebSocket (`backend/api/admin/
agent_ws.py`, `/ws/admin/agent`) — behavior-preserving (same frame set the
old SSE endpoint produced), reusing `backend/api/ws_router.py`'s
`FrameRouter`/`PendingReplyRegistry`.

These tests drive `_handle_admin_agent` directly with a `FakeWebSocket`
(mirrors `test_frame_router.py` / `test_chat_streaming.py`'s established
pattern of not going through a real WS handshake), so the ACTUAL auth code
path (`backend.auth.jwt.authenticate_admin_ws` — a faithful duplication of
`chat.py::_auth`'s bearer branch + the admin-role gate) runs for real against
a real DB, using committed `WebSession` rows exactly like
`test_native_auth.py`.

`AdminAgent` itself is mocked (an external seam for this transport-focused
suite — its logic is exhaustively covered by `test_admin_agent_tool_loop.py`,
which this file does not modify and which stays green unchanged).

Cases:
  1. Valid admin bearer token -> turn runs -> text/action/done frames,
     no trace_event (detailed=False).
  2. Same, with detailed=True -> a trace_event frame is also emitted.
  3. Missing token -> socket closed 4001, AdminAgent never invoked.
  4. Invalid/garbage token -> socket closed 4001, AdminAgent never invoked.
  5. Valid token but non-admin role -> socket closed 4001, AdminAgent never invoked.
"""

import asyncio
import contextlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.api.admin.agent_ws as agent_ws
from backend.admin_agent.actions import NavigateTo
from backend.admin_agent.agent import AdminAgentResponse
from backend.auth.session import build_bearer_token
from backend.constants import BEARER_SESSION_ABSOLUTE_DAYS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    SessionTransport,
    TraceEventType,
)
from backend.db.models.identity import User, WebSession
from backend.telemetry.writer import _trace_stream_cb
from backend.tests.fixtures.caplog_records import own_records
from backend.tests.fixtures.waits import DEFAULT_WAIT_SECONDS, wait_until

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# autouse: strip dev env vars so dev-bypass never silently leaks
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Per-test engine for the tests' OWN fixture rows. Agent_ws
# holds no AsyncSessionLocal of its own — auth (`backend.auth.jwt.
# authenticate_admin_ws`) and the turn's persistence (`backend.services.
# admin_chat`) open sessions through the service seam, which the
# directory-wide conftest's `patch_app_db_session` already points at the test
# database. No per-module patch left to apply.
# ---------------------------------------------------------------------------


@pytest.fixture
def engine():
    eng = create_async_engine(ASYNC_URL)
    yield eng
    # Disposal is sync-context here (mirrors test_native_auth.py's engine
    # fixture) — the engine's connections are closed when the pool is GC'd.


@pytest.fixture
def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(sf: async_sessionmaker, *, is_admin: bool) -> User:
    async with sf() as s:
        await s.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="admin" if is_admin else "user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_bearer_token(sf: async_sessionmaker, user: User) -> str:
    now = datetime.now(UTC)
    async with sf() as s:
        session = WebSession(
            id=uuid.uuid4(),
            user_id=user.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.BEARER,
            platform="admin-web",
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + timedelta(days=BEARER_SESSION_ABSOLUTE_DAYS),
        )
        s.add(session)
        await s.commit()
        await s.refresh(session)
    return build_bearer_token(session.id)


class FakeWebSocket:
    """Records sent/close calls; `receive_json` yields queued frames then blocks.

    Blocking (rather than disconnecting) once the queue is drained mirrors a
    real idle client socket and avoids racing the concurrently-scheduled turn
    task — see this file's module docstring / the concurrency note in
    `ws_router.py`. Tests cancel the driving task once they've observed the
    frames they're asserting on.
    """

    def __init__(self, frames: list[dict] | None = None) -> None:
        self._frames = list(frames or [])
        self.sent: list[dict] = []
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def accept(self) -> None:
        pass

    async def receive(self) -> dict:
        """The raw ASGI message ``read_auth_frame`` reads (a text frame, here the queued JSON)."""
        return {"type": "websocket.receive", "text": json.dumps(await self.receive_json())}

    async def receive_json(self) -> dict:
        if self._frames:
            return self._frames.pop(0)
        await asyncio.Event().wait()  # block "forever" — cancelled by the test

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


def _live_turn_tasks() -> list[asyncio.Task]:
    """The turn tasks ``FrameRouter`` launched for ``_handle_admin_agent`` and that still run."""
    return [
        t
        for t in asyncio.all_tasks()
        if not t.done() and "_turn_handler" in getattr(t.get_coro(), "__qualname__", "")
    ]


async def _turn_settled() -> None:
    """Wait until the turn's own task has returned: its trailing writes are done."""
    await wait_until(
        lambda: not _live_turn_tasks(),
        describe="the admin turn's task to return (its trailing persist)",
    )


async def _run_and_capture(
    fake_ws: FakeWebSocket, token: str | None, *, timeout: float = DEFAULT_WAIT_SECONDS
) -> FakeWebSocket:
    """Drive `_handle_admin_agent` until the socket closes or a terminal frame
    (done/error) arrives, then cancel the driving task and return the socket.

    IMPORTANT: the "done" frame is sent BEFORE `_process_admin_turn`'s trailing
    `persist_admin_assistant_message` call (mirrors the old SSE generator's
    order exactly). Cancelling the driving task the instant "done" appears
    would cancel `FrameRouter`'s still-in-flight `_active_turn` task — via
    `frame_router.close()`'s `_cancel_active_turn()` in the `finally` — mid
    -INSERT, which asyncpg does not always unwind cleanly on cancellation and
    can leak an "idle in transaction" connection that then blocks OTHER
    tests' `DROP SCHEMA public CASCADE` fixtures for the rest of the suite
    (a real incident this comment documents). So: after the terminal frame, wait for
    the turn's own task to RETURN (`_turn_settled`) - not a fixed grace period, which a
    loaded host overruns - before cancelling anything.
    """
    task = asyncio.create_task(agent_ws._handle_admin_agent(fake_ws, token))
    try:
        await wait_until(
            lambda: fake_ws.closed or any(f.get("type") in ("done", "error") for f in fake_ws.sent),
            timeout=timeout,
            describe="the admin agent WS turn to finish (a done/error frame or a close)",
        )
        await _turn_settled()
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    return fake_ws


def _mock_admin_agent(run_side_effect=None):
    """Patch `backend.api.admin.agent_ws.AdminAgent` (patch-where-imported).

    `AdminAgent()` is a plain (synchronous) constructor call in the code under
    test, so the class itself is patched with a regular `Mock` whose
    `return_value` is the instance; only `.run` needs to be awaitable.
    """
    mock_instance = AsyncMock()
    mock_instance.run = AsyncMock(side_effect=run_side_effect)
    return patch("backend.api.admin.agent_ws.AdminAgent", return_value=mock_instance), mock_instance


# ---------------------------------------------------------------------------
# 1. Valid admin token -> turn runs -> same frame set the SSE path produced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_valid_admin_token_turn_produces_sse_equivalent_frames(session_factory):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        assert kwargs["prompt"] == "hello assistant"
        assert kwargs["actor"].id == admin.id
        return AdminAgentResponse(
            text="Hi there.", actions=[NavigateTo(route="/admin/automations")]
        )

    patcher, mock_instance = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "hello assistant", "detailed": False}])

    with patcher:
        await _run_and_capture(ws, token)

    assert not ws.closed, "a valid admin token must not be rejected"
    types = [f["type"] for f in ws.sent]
    assert types == ["text", "action", "done"], (
        "must match the endpoint's exact frame ORDER (no trace_event when "
        f"detailed=False, no draft_id retired the draft-and-Save "
        f"path): got {types}"
    )
    assert ws.sent[0] == {"type": "text", "content": "Hi there."}
    assert ws.sent[1]["type"] == "action"
    assert ws.sent[1]["route"] == "/admin/automations"
    mock_instance.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_cut_off_answer_marks_its_text_frame(session_factory):
    """The answer ended on the model's output limit — its `text`
    frame carries `cut_off: true` (absent otherwise, as in the test above)."""
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        return AdminAgentResponse(
            text="Half an answer and", cut_off=True, cut_off_reason="context_window"
        )

    patcher, _ = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "hi", "detailed": False}])
    with patcher:
        await _run_and_capture(ws, token)
    assert ws.sent[0] == {
        "type": "text",
        "content": "Half an answer and",
        "cut_off": True,
        "cut_off_reason": "context_window",
    }


# ---------------------------------------------------------------------------
# 2. detailed=True -> a trace_event frame is also produced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detailed_view_emits_trace_event_frame(session_factory):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        cb = _trace_stream_cb.get(None)
        if cb is not None:
            await cb(TraceEventType.TOOL_RESULT, 0, "admin_agent", {"tool": "list_x"})
        return AdminAgentResponse(text="Done.", actions=[])

    patcher, mock_instance = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "what tools exist?", "detailed": True}])

    with patcher:
        await _run_and_capture(ws, token)

    assert not ws.closed
    trace_frames = ws.frames_of_type("trace_event")
    assert len(trace_frames) == 1
    assert trace_frames[0]["actor"] == "admin_agent"
    assert trace_frames[0]["payload"] == {"tool": "list_x"}
    assert ws.frames_of_type("done"), "turn must still complete normally"


# ---------------------------------------------------------------------------
# 3. Missing token -> rejected, no turn runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_token_rejected():
    patcher, mock_instance = _mock_admin_agent()
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "should never run"}])

    with patcher:
        await _run_and_capture(ws, None)

    assert ws.closed
    assert ws.close_code == 4001
    mock_instance.run.assert_not_awaited()
    assert ws.sent == [], "no frames must be sent to an unauthenticated socket"


# ---------------------------------------------------------------------------
# 4. Invalid/garbage token -> rejected, no turn runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_token_rejected():
    patcher, mock_instance = _mock_admin_agent()
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "should never run"}])

    with patcher:
        await _run_and_capture(ws, "totally-not-a-real-token")

    assert ws.closed
    assert ws.close_code == 4001
    mock_instance.run.assert_not_awaited()
    assert ws.sent == []


# ---------------------------------------------------------------------------
# The token in the FIRST FRAME (the URL carries none, so no log does)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_valid_token_in_the_first_frame_runs_the_turn(session_factory):
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    async def _fake_run(**kwargs):
        assert kwargs["actor"].id == admin.id
        return AdminAgentResponse(text="Hi there.", actions=[])

    patcher, mock_instance = _mock_admin_agent(_fake_run)
    ws = FakeWebSocket(
        frames=[
            {"type": "auth", "token": token},
            {"type": "prompt", "prompt": "hello", "detailed": False},
        ]
    )
    with patcher:
        await _run_and_capture(ws, None)  # no `?token=`

    assert not ws.closed
    assert [f["type"] for f in ws.sent] == ["text", "done"]
    mock_instance.run.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_non_admin_token_in_the_first_frame_is_refused(session_factory):
    user = await _make_user(session_factory, is_admin=False)
    token = await _make_bearer_token(session_factory, user)
    patcher, mock_instance = _mock_admin_agent()
    ws = FakeWebSocket(frames=[{"type": "auth", "token": token}, {"type": "prompt", "prompt": "x"}])
    with patcher:
        await _run_and_capture(ws, None)
    assert (ws.close_code, ws.close_reason) == (4001, "Unauthorized")
    mock_instance.run.assert_not_awaited()
    assert ws.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frames",
    [
        [{"type": "auth", "token": "totally-not-a-real-token"}],
        [{"type": "auth"}],
        [{"type": "auth", "token": ""}],
        [{"type": "auth", "token": 7}],
        [{"type": "prompt", "prompt": "no auth first"}],
    ],
)
async def test_a_wrong_or_malformed_first_frame_closes_unauthorized(frames):
    patcher, mock_instance = _mock_admin_agent()
    ws = FakeWebSocket(frames=list(frames))
    with patcher:
        await _run_and_capture(ws, None)
    assert (ws.close_code, ws.close_reason) == (4001, "Unauthorized")
    mock_instance.run.assert_not_awaited()
    assert ws.sent == []


@pytest.mark.asyncio
async def test_a_late_first_frame_closes_unauthorized(monkeypatch):
    from backend.api import ws_router

    monkeypatch.setattr(ws_router, "WS_AUTH_FRAME_TIMEOUT_SECONDS", 0.2)
    patcher, mock_instance = _mock_admin_agent()
    ws = FakeWebSocket()  # nothing ever arrives
    with patcher:
        await _run_and_capture(ws, None)
    assert (ws.close_code, ws.close_reason) == (4001, "Unauthorized")
    mock_instance.run.assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Valid token but NON-admin role -> rejected, no turn runs
#    (the security core of this change — a non-admin must never get a working
#    admin-agent socket even with an otherwise-valid session).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_admin_token_rejected(session_factory):
    non_admin = await _make_user(session_factory, is_admin=False)
    token = await _make_bearer_token(session_factory, non_admin)

    patcher, mock_instance = _mock_admin_agent()
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "should never run"}])

    with patcher:
        await _run_and_capture(ws, token)

    assert ws.closed
    assert ws.close_code == 4001
    mock_instance.run.assert_not_awaited()
    assert ws.sent == [], "a non-admin must never receive turn output over this socket"


@pytest.mark.asyncio
async def test_user_deactivated_after_connecting_is_refused_at_the_next_turn(session_factory):
    """The per-turn re-authentication refuses a user deactivated after connect."""
    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)

    class _DeactivatingWS(FakeWebSocket):
        async def receive_json(self) -> dict:
            async with session_factory() as s:  # deactivated between connect and the first turn
                row = await s.get(User, admin.id)
                row.active = False
                await s.commit()
            return await super().receive_json()

    patcher, mock_instance = _mock_admin_agent()
    ws = _DeactivatingWS(frames=[{"type": "prompt", "prompt": "should never run"}])

    with patcher:
        await _run_and_capture(ws, token)

    assert ws.closed
    assert ws.close_code == 4001
    mock_instance.run.assert_not_awaited()
    assert not ws.frames_of_type("done")


# ---------------------------------------------------------------------------
# A permanent provider refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_model_refusal_is_reported_without_a_traceback(session_factory, caplog):
    """Credits depleted / card required / bad key: one WARNING with no
    traceback, and an `error` frame that names the cause for the admin — not
    the exception's repr."""
    import logging

    from pydantic_ai.exceptions import ModelHTTPError

    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)
    exc = ModelHTTPError(
        status_code=402,
        model_name="gemini-3.8-flash",
        body={
            "error": {
                "status": "RESOURCE_EXHAUSTED",
                "message": "Your prepayment credits are depleted.",
            }
        },
    )
    patcher, _ = _mock_admin_agent(exc)
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "hi", "detailed": False}])
    with caplog.at_level(logging.INFO), patcher:
        await _run_and_capture(ws, token)

    [frame] = ws.frames_of_type("error")
    assert frame["detail"] == (
        "The AI model refused the request: billing or credits problem at the provider "
        "(402 RESOURCE_EXHAUSTED) — Your prepayment credits are depleted."
    )
    refused = [r for r in caplog.records if "model refused the request" in r.getMessage()]
    assert len(refused) == 1 and refused[0].levelno == logging.WARNING
    assert [
        r for r in own_records(caplog, "backend") if r.levelno >= logging.ERROR or r.exc_info
    ] == []


@pytest.mark.asyncio
async def test_another_agent_failure_keeps_its_traceback(session_factory, caplog):
    import logging

    admin = await _make_user(session_factory, is_admin=True)
    token = await _make_bearer_token(session_factory, admin)
    patcher, _ = _mock_admin_agent(RuntimeError("scripted failure"))
    ws = FakeWebSocket(frames=[{"type": "prompt", "prompt": "hi", "detailed": False}])
    with caplog.at_level(logging.INFO), patcher:
        await _run_and_capture(ws, token)

    [frame] = ws.frames_of_type("error")
    assert frame["detail"] == "scripted failure"
    assert any(r.levelno == logging.ERROR and r.exc_info for r in own_records(caplog, "backend"))
