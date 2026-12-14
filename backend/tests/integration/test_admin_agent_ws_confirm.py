"""End-to-end integration tests for the Admin Control confirm mechanism over
the admin-agent WebSocket (SECURITY CULMINATION).

Unlike ``test_admin_agent_ws.py`` (which mocks ``AdminAgent`` entirely — a
transport-focused suite) and ``test_admin_control_tools.py`` (which calls
``run_admin_tool`` directly, no WS/agent loop involved), THIS file drives the
real stack end-to-end: a real ``AdminAgent`` tool loop, driven by a
deterministic ``FunctionModel``, calling the real ``create_automation_block``
mutating tool, through the real WS confirm round-trip
(``backend.api.admin.agent_ws._build_confirm_cb`` /
``backend.api.ws_router.PendingReplyRegistry``), landing in the real
service (``backend.services.automation_blocks``). The ONLY mocked seam is
``resolve_model`` (no live LLM) — mirrors ``test_admin_agent_tool_loop.py``'s
established pattern for exercising a real tool loop.

The security property under test, end to end: a mutating tool call sent by
the model is NEVER applied to the database until this exact WS round-trip
produces an explicit ``approved=True``. Three outcomes:

  1. **Approve** — a ``confirm_request`` frame is sent; replying
     ``{"approved": true}`` lets the call proceed: the block is actually
     created, BOTH audits land (the tool-trace ``admin_confirm``+
     ``tool_result`` rows AND the ``audit_admin_actions`` row), and the
     turn's response carries the ``on_success_ui`` ``NavigateTo`` action.
  2. **Decline** — replying ``{"approved": false}``: nothing is created, no
     ``audit_admin_actions`` row, the model still gets a clean result and
     the turn completes normally (no crash).
  3. **Timeout** — no reply at all within the (patched-down-for-speed)
     confirm window: identical outcome to an explicit decline.
"""

import asyncio
import contextlib
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.api.admin.agent_ws as agent_ws
from backend.admin_agent.actions import NavigateTo
from backend.auth.session import build_bearer_token
from backend.constants import BEARER_SESSION_ABSOLUTE_DAYS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    SessionTransport,
    TraceEventType,
)
from backend.db.models.automations import AutomationBlock
from backend.db.models.governance import AdminAction, AgentTraceEvent
from backend.db.models.identity import User, WebSession
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.fixtures.waits import wait_until
from backend.tests.integration.test_admin_agent_ws import _turn_settled

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def engine():
    eng = create_async_engine(ASYNC_URL)
    yield eng


@pytest.fixture
def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


# agent_ws holds no AsyncSessionLocal to patch — auth and the
# turn's persistence go through the service seam, which the directory-wide
# conftest's `patch_app_db_session` already points at the test database.


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_admin_user(sf: async_sessionmaker) -> User:
    async with sf() as s:
        await s.flush()
        user = User(
            email=f"admin-{uuid.uuid4()}@test.com",
            display_name="Test Admin",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="admin",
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


async def _enable_admin_agent_tools(sf: async_sessionmaker) -> None:
    """Seed a provider+model and wire it up as the admin-agent model, mirroring
    test_admin_agent_tool_loop.py's ``_make_provider_and_model``."""
    async with sf() as s:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"test-provider-{uuid.uuid4()}",
            base_url="https://example.com",
        )
        s.add(provider)
        await s.flush()
        model = LlmModel(
            provider_id=provider.id, model_identifier="test-model", display_name="Test Model"
        )
        s.add(model)
        await s.flush()

        await set_system_models(s, "admin_agent", model.id)
        await s.commit()


class ConfirmFakeWebSocket:
    """Like ``test_admin_agent_ws.py``'s ``FakeWebSocket``, but frames can be
    pushed WHILE the turn is in flight (``push_frame``) — needed here because
    the test must react to a ``confirm_request`` the turn sends mid-turn by
    injecting the ``confirm_reply`` frame, rather than pre-seeding the whole
    frame queue up front.
    """

    def __init__(self, frames: list[dict] | None = None) -> None:
        self._frames: list[dict] = list(frames or [])
        self._new_frame = asyncio.Event()
        self.sent: list[dict] = []
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None

    async def accept(self) -> None:
        pass

    async def receive_json(self) -> dict:
        while not self._frames:
            self._new_frame.clear()
            await self._new_frame.wait()
        return self._frames.pop(0)

    def push_frame(self, frame: dict) -> None:
        self._frames.append(frame)
        self._new_frame.set()

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


def _make_function_model(display_name: str, call_state: dict) -> FunctionModel:
    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_state["n"] += 1
        if call_state["n"] == 1:
            assert "create_automation_block" in [t.name for t in info.function_tools]
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="create_automation_block",
                        args={
                            "kind": "action",
                            "subtype": "ai_step",
                            "display_name": display_name,
                            # ai_step Source — required.
                            "source": "free_prompt",
                        },
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="Handled the block creation request.")])

    return FunctionModel(model_fn)


# ---------------------------------------------------------------------------
# 1. Approve — the tool executes, block created, BOTH audits, UI action
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirm_approve_creates_block_dual_audits_and_ui_action(session_factory):
    admin = await _make_admin_user(session_factory)
    token = await _make_bearer_token(session_factory, admin)
    await _enable_admin_agent_tools(session_factory)

    display_name = f"Approved Block {uuid.uuid4()}"
    call_state = {"n": 0}
    model = _make_function_model(display_name, call_state)

    fixed_audit_event_id = uuid.uuid4()
    ws = ConfirmFakeWebSocket(
        frames=[{"type": "prompt", "prompt": "create a new action block", "detailed": False}]
    )

    async def _resolve_model(model_id, _db):
        return model

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model),
        patch("backend.api.admin.agent_ws.uuid4", return_value=fixed_audit_event_id),
    ):
        task = asyncio.create_task(agent_ws._handle_admin_agent(ws, token))
        try:
            # Wait for the confirm_request frame the mutating tool call triggers.
            await wait_until(
                lambda: ws.frames_of_type("confirm_request"), describe="the confirm_request frame"
            )
            confirm_frames = ws.frames_of_type("confirm_request")
            assert len(confirm_frames) == 1
            confirm_frame = confirm_frames[0]
            assert confirm_frame["tool"] == "create_automation_block"
            # Human-readable args: scalar fields present, no raw blob keys.
            assert confirm_frame["arguments"]["display_name"] == display_name
            assert confirm_frame["arguments"]["kind"] == "action"
            request_id = confirm_frame["request_id"]

            ws.push_frame({"type": "confirm_reply", "request_id": request_id, "approved": True})

            await wait_until(
                lambda: ws.frames_of_type("done") or ws.frames_of_type("error"),
                describe="the done or error frame",
            )
            await _turn_settled()  # the trailing persist_admin_assistant_message has finished
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert not ws.frames_of_type("error"), ws.sent
    assert ws.frames_of_type("done")
    assert call_state["n"] == 2  # tool-call round-trip + final answer

    # The block was actually created.
    async with session_factory() as s:
        result = await s.execute(
            select(AutomationBlock).where(AutomationBlock.display_name == display_name)
        )
        block = result.scalar_one()

        # Dual audit: tool-trace (admin_confirm approved + tool_result success)…
        trace_result = await s.execute(
            select(AgentTraceEvent)
            .where(AgentTraceEvent.audit_event_id == fixed_audit_event_id)
            .order_by(AgentTraceEvent.sequence)
        )
        trace_rows = trace_result.scalars().all()
        confirm_rows = [r for r in trace_rows if r.event_type == TraceEventType.ADMIN_CONFIRM]
        result_rows = [
            r
            for r in trace_rows
            if r.event_type == TraceEventType.TOOL_RESULT
            and r.payload.get("tool") == "create_automation_block"
        ]
        assert len(confirm_rows) == 1
        assert confirm_rows[0].payload["status"] == "approved"
        assert confirm_rows[0].payload["approved"] is True
        assert len(result_rows) == 1
        assert result_rows[0].payload["status"] == "success"

        # …AND audit_admin_actions (the service's own write, "what changed").
        action_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_CREATED.value,
            )
        )
        action_rows = action_result.scalars().all()
        matching_actions = [
            a for a in action_rows if a.confirmed_payload.get("block_id") == str(block.id)
        ]
        assert len(matching_actions) == 1
        assert matching_actions[0].status == "confirmed"

    # The turn's response carries the on_success_ui NavigateTo action.
    action_frames = ws.frames_of_type("action")
    assert len(action_frames) >= 1
    navigate_frames = [f for f in action_frames if f.get("action_type") == "navigate_to"]
    assert len(navigate_frames) == 1
    assert navigate_frames[0]["route"] == "/admin/automations/blocks"
    # Sanity: the SupervisorResult/AdminAgentResponse round-trips through the
    # NavigateTo model cleanly.
    assert NavigateTo(route=navigate_frames[0]["route"]).route == "/admin/automations/blocks"


# ---------------------------------------------------------------------------
# 2. Decline — NOT executed, no admin_action row, turn completes cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirm_decline_does_not_create_and_audits_decline(session_factory):
    admin = await _make_admin_user(session_factory)
    token = await _make_bearer_token(session_factory, admin)
    await _enable_admin_agent_tools(session_factory)

    display_name = f"Declined Block {uuid.uuid4()}"
    call_state = {"n": 0}
    model = _make_function_model(display_name, call_state)

    fixed_audit_event_id = uuid.uuid4()
    ws = ConfirmFakeWebSocket(
        frames=[{"type": "prompt", "prompt": "create a new action block", "detailed": False}]
    )

    async def _resolve_model(model_id, _db):
        return model

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model),
        patch("backend.api.admin.agent_ws.uuid4", return_value=fixed_audit_event_id),
    ):
        task = asyncio.create_task(agent_ws._handle_admin_agent(ws, token))
        try:
            await wait_until(
                lambda: ws.frames_of_type("confirm_request"), describe="the confirm_request frame"
            )
            request_id = ws.frames_of_type("confirm_request")[0]["request_id"]

            ws.push_frame({"type": "confirm_reply", "request_id": request_id, "approved": False})

            await wait_until(
                lambda: ws.frames_of_type("done") or ws.frames_of_type("error"),
                describe="the done or error frame",
            )
            await _turn_settled()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert not ws.frames_of_type("error"), ws.sent
    assert ws.frames_of_type("done"), "the turn must complete normally, not crash"
    assert call_state["n"] == 2, "the model still gets a result and answers"

    async with session_factory() as s:
        result = await s.execute(
            select(AutomationBlock).where(AutomationBlock.display_name == display_name)
        )
        assert result.scalar_one_or_none() is None, "the block must NOT have been created"

        trace_result = await s.execute(
            select(AgentTraceEvent)
            .where(AgentTraceEvent.audit_event_id == fixed_audit_event_id)
            .order_by(AgentTraceEvent.sequence)
        )
        trace_rows = trace_result.scalars().all()
        confirm_rows = [r for r in trace_rows if r.event_type == TraceEventType.ADMIN_CONFIRM]
        assert len(confirm_rows) == 1
        assert confirm_rows[0].payload["status"] == "declined"
        assert confirm_rows[0].payload["approved"] is False
        # No tool_result row for create_automation_block — it never ran.
        assert not [
            r
            for r in trace_rows
            if r.event_type == TraceEventType.TOOL_RESULT
            and r.payload.get("tool") == "create_automation_block"
        ]

        # No AUTOMATION_BLOCK_CREATED AdminAction row exists — that's the
        # ledger row only a REAL (confirmed) write produces, via
        # write_admin_action; a decline means the tool handler never ran.
        action_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_CREATED.value,
            )
        )
        assert action_result.scalars().all() == []


# ---------------------------------------------------------------------------
# 3. Timeout — treated identically to a decline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirm_timeout_treated_as_decline(session_factory):
    admin = await _make_admin_user(session_factory)
    token = await _make_bearer_token(session_factory, admin)
    await _enable_admin_agent_tools(session_factory)

    display_name = f"Timed Out Block {uuid.uuid4()}"
    call_state = {"n": 0}
    model = _make_function_model(display_name, call_state)

    fixed_audit_event_id = uuid.uuid4()
    # No confirm_reply frame is ever pushed — let the (patched-tiny) confirm
    # window expire on its own.
    ws = ConfirmFakeWebSocket(
        frames=[{"type": "prompt", "prompt": "create a new action block", "detailed": False}]
    )

    async def _resolve_model(model_id, _db):
        return model

    with (
        patch("backend.admin_agent.agent.resolve_model", side_effect=_resolve_model),
        patch("backend.api.admin.agent_ws.uuid4", return_value=fixed_audit_event_id),
        patch("backend.api.admin.agent_ws.ADMIN_CONFIRM_TIMEOUT_SECONDS", 0.2),
    ):
        task = asyncio.create_task(agent_ws._handle_admin_agent(ws, token))
        try:
            await wait_until(
                lambda: ws.frames_of_type("confirm_request"), describe="the confirm_request frame"
            )
            await wait_until(
                lambda: ws.frames_of_type("done") or ws.frames_of_type("error"),
                describe="the done or error frame after the confirm window expired",
            )
            await _turn_settled()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    assert not ws.frames_of_type("error"), ws.sent
    assert ws.frames_of_type("done")
    assert call_state["n"] == 2

    async with session_factory() as s:
        result = await s.execute(
            select(AutomationBlock).where(AutomationBlock.display_name == display_name)
        )
        assert result.scalar_one_or_none() is None

        trace_result = await s.execute(
            select(AgentTraceEvent)
            .where(AgentTraceEvent.audit_event_id == fixed_audit_event_id)
            .order_by(AgentTraceEvent.sequence)
        )
        trace_rows = trace_result.scalars().all()
        confirm_rows = [r for r in trace_rows if r.event_type == TraceEventType.ADMIN_CONFIRM]
        assert len(confirm_rows) == 1
        assert confirm_rows[0].payload["status"] == "declined"
        assert confirm_rows[0].payload["approved"] is False

        action_result = await s.execute(
            select(AdminAction).where(
                AdminAction.admin_user_id == admin.id,
                AdminAction.action_type == AdminActionType.AUTOMATION_BLOCK_CREATED.value,
            )
        )
        assert action_result.scalars().all() == []
