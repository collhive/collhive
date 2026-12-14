"""Who sees an ``llm_step_models`` row, and with what.

- It is an ordinary ``trace_event``: streamed only when the turn's trace
  streams (Detailed view on and allowed, or the debug grant) — chat
  (``_process_turn``) and the Admin Assistant (``_process_admin_turn``) alike;
  without either, no frame carries it (the default view is unchanged).
- Its token ``usage`` reaches a frame only on a DEBUG turn (the DEBUG grant
  AND the client's switch); Detailed view alone shows names only.
- The persisted row keeps ``usage`` (admin audit data), but a reloaded
  conversation never returns it, and the Admin Assistant's stored history
  never keeps it.

Each surface runs its real turn handler; the model call inside is the real
engine (``run_agent_with_retry_fallback`` on a labelled ``FunctionModel``),
so the row comes from production code, not a hand-written trace write.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import select

from backend.admin_agent.agent import AdminAgentResponse
from backend.agents.llm import run_agent_with_retry_fallback
from backend.agents.supervisor import SupervisorResult
from backend.db.constants import TraceEventType
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.identity import User
from backend.providers.labels import ModelLabel, tag_model
from backend.tests.integration.test_admin_agent_ws import FakeWebSocket as AdminFakeWebSocket
from backend.tests.integration.test_admin_agent_ws import (
    _make_bearer_token,
    _mock_admin_agent,
    _run_and_capture,
)
from backend.tests.integration.test_debug_grant_gates import (
    _make_conversation,
    _make_user,
    session_factory,  # noqa: F401 — the fixture, re-exported
)
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket as ChatFakeWebSocket,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _drain_background_tasks,
    _patched_supervisor,
)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live")

STEP = TraceEventType.LLM_STEP_MODELS.value


def _model() -> FunctionModel:
    model = FunctionModel(
        lambda messages, info: ModelResponse(parts=[TextPart("ok")]), model_name="claude-opus-4-7"
    )
    tag_model(model, ModelLabel("Claude Opus 4.7", "claude-opus-4-7", "Anthropic"))
    return model


async def _real_model_call(audit_event_id, *, agent_purpose: str, seq: list[int], actor: str):
    await run_agent_with_retry_fallback(
        Agent(_model(), output_type=str),
        "hello",
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
        agent_purpose=agent_purpose,
    )


def _step_frames(sent: list[dict]) -> list[dict]:
    return [f for f in sent if f.get("type") == "trace_event" and f.get("event_type") == STEP]


# ---------------------------------------------------------------------------
# chat — /ws/chat
# ---------------------------------------------------------------------------


async def _chat_turn(sf, user: User, *, detailed: bool, debug: bool):
    from backend.api import chat as chat_module

    seen: dict[str, uuid.UUID] = {}

    async def _run(**kwargs):
        seen["audit_event_id"] = kwargs["audit_event_id"]
        await _real_model_call(
            kwargs["audit_event_id"], agent_purpose="route", seq=[0], actor="supervisor"
        )
        return SupervisorResult(response="ok", persona_name="p", next_sequence=1)

    conversation_id = await _make_conversation(sf, user)
    ws = ChatFakeWebSocket()
    frame = {
        "message": "hello",
        "conversation_id": str(conversation_id),
        "detailed_view": detailed,
        "debug": debug,
    }
    async with sf() as db:
        db_user = await db.get(User, user.id)
        with _patched_supervisor(_run):
            await chat_module._process_turn(ws, db_user, db, frame)
    await _drain_background_tasks()
    return ws, seen["audit_event_id"], conversation_id


@pytest.mark.asyncio
async def test_chat_without_detailed_view_or_debug_streams_no_step_row(session_factory):  # noqa: F811
    user = await _make_user(session_factory, role="user", debug_enabled=False)
    ws, audit_event_id, _conv = await _chat_turn(session_factory, user, detailed=False, debug=False)
    assert _step_frames(ws.sent) == []
    assert not [f for f in ws.sent if f.get("type") == "trace_event"]
    # Still recorded — with its usage — for the admin audit trace.
    async with session_factory() as s:
        row = (
            await s.execute(
                select(AgentTraceEvent).where(
                    AgentTraceEvent.audit_event_id == audit_event_id,
                    AgentTraceEvent.event_type == STEP,
                )
            )
        ).scalar_one()
    assert row.payload["models"][0]["display_name"] == "Claude Opus 4.7"
    assert row.payload["usage"][0]["requests"] == 1


@pytest.mark.asyncio
async def test_chat_detailed_view_names_the_model_without_usage(session_factory):  # noqa: F811
    # The grant is held but the client did not ask for debug this turn.
    user = await _make_user(session_factory, role="user", debug_enabled=True)
    ws, audit_event_id, _conv = await _chat_turn(session_factory, user, detailed=True, debug=False)
    (frame,) = _step_frames(ws.sent)
    # The frame names its turn (the client's id, else the
    # audit id — this frame sent none), like every other per-turn frame.
    assert frame["turn_id"] == str(audit_event_id)
    assert frame["payload"]["purpose"] == "route"
    assert frame["payload"]["models"][0]["display_name"] == "Claude Opus 4.7"
    assert "usage" not in frame["payload"]


@pytest.mark.asyncio
async def test_chat_debug_turn_streams_the_usage(session_factory):  # noqa: F811
    user = await _make_user(session_factory, role="user", debug_enabled=True)
    ws, _audit, _conv = await _chat_turn(session_factory, user, detailed=False, debug=True)
    (frame,) = _step_frames(ws.sent)
    assert frame["payload"]["usage"][0]["requests"] == 1


@pytest.mark.asyncio
async def test_chat_debug_asked_without_the_grant_gets_names_only(session_factory):  # noqa: F811
    user = await _make_user(session_factory, role="user", debug_enabled=False)
    ws, _audit, _conv = await _chat_turn(session_factory, user, detailed=True, debug=True)
    (frame,) = _step_frames(ws.sent)
    assert "usage" not in frame["payload"]


@pytest.mark.asyncio
async def test_a_reloaded_conversation_never_returns_the_usage(session_factory):  # noqa: F811
    from backend.services.conversations import get_conversation_detail

    user = await _make_user(session_factory, role="user", debug_enabled=True)
    _ws, _audit, conversation_id = await _chat_turn(
        session_factory, user, detailed=True, debug=True
    )
    detail = await get_conversation_detail(user.id, conversation_id)
    rows = [t for m in detail.messages for t in m.trace_events if t.event_type == STEP]
    assert len(rows) == 1
    assert rows[0].payload["models"][0]["display_name"] == "Claude Opus 4.7"
    assert "usage" not in rows[0].payload


# ---------------------------------------------------------------------------
# Admin Assistant — /ws/admin/agent
# ---------------------------------------------------------------------------


async def _admin_turn(sf, *, detailed: bool, debug: bool, granted: bool = True):
    admin = await _make_user(sf, role="admin", debug_enabled=granted)
    token = await _make_bearer_token(sf, admin)

    async def _run(**kwargs):
        await _real_model_call(
            kwargs["audit_event_id"],
            agent_purpose="admin_assistant",
            seq=kwargs["seq"],
            actor="admin_agent",
        )
        return AdminAgentResponse(text="ok", actions=[])

    patcher, _instance = _mock_admin_agent(_run)
    stored = AsyncMock()
    ws = AdminFakeWebSocket(
        frames=[{"type": "prompt", "prompt": "hi", "detailed": detailed, "debug": debug}]
    )
    with patcher, patch("backend.api.admin.agent_ws.persist_assistant_message", stored):
        await _run_and_capture(ws, token)
    assert not ws.closed
    return ws, stored


@pytest.mark.asyncio
async def test_admin_assistant_without_detailed_or_debug_streams_no_step_row(session_factory):  # noqa: F811
    ws, _stored = await _admin_turn(session_factory, detailed=False, debug=False)
    assert _step_frames(ws.sent) == []


@pytest.mark.asyncio
async def test_admin_assistant_detailed_names_the_model_without_usage(session_factory):  # noqa: F811
    ws, stored = await _admin_turn(session_factory, detailed=True, debug=False)
    (frame,) = _step_frames(ws.sent)
    assert frame["payload"]["purpose"] == "admin_assistant"
    assert frame["payload"]["models"][0]["display_name"] == "Claude Opus 4.7"
    assert "usage" not in frame["payload"]


@pytest.mark.asyncio
async def test_admin_assistant_debug_streams_usage_but_never_stores_it(session_factory):  # noqa: F811
    ws, stored = await _admin_turn(session_factory, detailed=False, debug=True)
    (frame,) = _step_frames(ws.sent)
    assert frame["payload"]["usage"][0]["requests"] == 1
    stored_trace = stored.await_args.kwargs["trace_events"]
    (kept,) = [t for t in stored_trace if t["event_type"] == STEP]
    assert "usage" not in kept["payload"]
    assert kept["payload"]["models"][0]["display_name"] == "Claude Opus 4.7"
