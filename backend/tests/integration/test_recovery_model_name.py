"""The recovery line names the backup model under Detailed view.

The always-sent `recovery` frame gains `model_name` — the backup's
display name — on `llm_fallback`, and ONLY when this turn's trace streams to
the client (`should_stream_trace` in `backend/api/chat.py`: Detailed view on
and allowed by `tenant_config.detailed_view_mode`, or the debug grant).
Never otherwise, so `locked_off` never leaks a model name.

Also: the `llm_fallback` row carries the display name
(`to_model_display_name`) — what the frame sends and what a reloaded client
rebuilds the line from — while `to_model` stays the provider's identifier.
"""

from __future__ import annotations

import json
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.backups import resolve_model_list
from backend.agents.supervisor import SupervisorResult
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.identity import User
from backend.services import model_settings
from backend.tests.fixtures.persona_access import make_persona, set_persona_backups
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_failed_turn_persistence import (
    FakeWebSocket,
    _drain_background_tasks,
    _get_conversation_detail,
    _make_conversation,
    _patched_supervisor,
    _set_detailed_view_mode,
)
from backend.tests.integration.test_persona_routing import _make_model, _make_provider

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

FALLBACK_PAYLOAD = {
    "from_model": "mistral-large-2411",
    "to_model": "llama-3.3-70b-eu",
    "to_model_display_name": "Llama 3.3 (EU host)",
    "status_code": 503,
    "reason": "retry_exhausted",
    "via_chain": "EU only",
}


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


async def _make_user(maker: async_sessionmaker, *, debug_enabled: bool = False) -> User:
    async with maker() as s:
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
            debug_enabled=debug_enabled,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _fallback_turn(
    maker: async_sessionmaker,
    *,
    mode: str,
    detailed_view: bool,
    debug: bool = False,
    debug_enabled: bool = False,
) -> tuple[FakeWebSocket, User, uuid.UUID]:
    """One chat turn whose run retries, then moves to a backup."""
    from backend.api import chat as chat_module
    from backend.telemetry.writer import write_trace_event

    await _set_detailed_view_mode(maker, mode)
    user = await _make_user(maker, debug_enabled=debug_enabled)
    conv = await _make_conversation(maker, user.id)

    async def _impl(**kwargs):
        aid = kwargs["audit_event_id"]
        write_trace_event(
            aid,
            0,
            TraceEventType.LLM_RETRYING,
            "subagent",
            # The `llm_retrying` payload.
            {
                "model_name": "mistral-large-2411",
                "model_display_name": "Mistral Large",
                "status_code": 503,
                "attempt": 1,
                "max_attempts": 3,
                "wait_ms": 1800,
                "retry_after_ms": 1800,
                "wait_source": "exponential_jitter",
            },
        )
        write_trace_event(aid, 1, TraceEventType.LLM_FALLBACK, "subagent", FALLBACK_PAYLOAD)
        return SupervisorResult(response="Answered by the backup.")

    ws = FakeWebSocket()
    frame: dict = {"message": "hello", "conversation_id": str(conv.id)}
    frame["detailed_view"] = detailed_view
    if debug:
        frame["debug"] = True
    async with maker() as s:
        db_user = await s.get(User, user.id)
        with _patched_supervisor(_impl):
            await chat_module._process_turn(ws, db_user, s, frame)
    await _drain_background_tasks()
    return ws, user, conv.id


# A retry's numbers are always sent (no model name in them);
# its model's display name only under the same gate as the backup's.
_RETRY_NUMBERS = {"wait_ms": 1800, "attempt": 1, "max_attempts": 3}
NAMED = [
    {
        "type": "recovery",
        "event_type": "llm_retrying",
        **_RETRY_NUMBERS,
        "model_name": "Mistral Large",
    },
    {"type": "recovery", "event_type": "llm_fallback", "model_name": "Llama 3.3 (EU host)"},
]
UNNAMED = [
    {"type": "recovery", "event_type": "llm_retrying", **_RETRY_NUMBERS},
    {"type": "recovery", "event_type": "llm_fallback"},
]


def _recovery(ws: FakeWebSocket) -> list[dict]:
    """The `recovery` frames, each checked to name the turn's own id — the `response` frame's — and
    returned without it."""
    turn_ids = {f["turn_id"] for f in ws.frames_of_type("response")}
    assert len(turn_ids) == 1
    frames = ws.frames_of_type("recovery")
    assert all(f.get("turn_id") in turn_ids for f in frames)
    return [{k: v for k, v in f.items() if k != "turn_id"} for f in frames]


@pytest.mark.asyncio
async def test_detailed_view_on_names_the_backup(session_factory):
    ws, _user, _cid = await _fallback_turn(session_factory, mode="default_off", detailed_view=True)
    assert _recovery(ws) == NAMED


@pytest.mark.asyncio
async def test_locked_on_names_the_backup_whatever_the_client_asks(session_factory):
    ws, _user, _cid = await _fallback_turn(session_factory, mode="locked_on", detailed_view=False)
    assert _recovery(ws) == NAMED


@pytest.mark.asyncio
async def test_detailed_view_off_never_names_it(session_factory):
    ws, _user, _cid = await _fallback_turn(session_factory, mode="default_on", detailed_view=False)
    assert _recovery(ws) == UNNAMED
    assert "Llama" not in json.dumps(ws.sent)


@pytest.mark.asyncio
async def test_locked_off_never_names_it_even_when_the_client_asks(session_factory):
    ws, _user, _cid = await _fallback_turn(session_factory, mode="locked_off", detailed_view=True)
    assert _recovery(ws) == UNNAMED
    assert ws.frames_of_type("trace_event") == []
    assert "Llama" not in json.dumps(ws.sent)


@pytest.mark.asyncio
async def test_the_debug_grant_names_it_even_under_locked_off(session_factory):
    ws, _user, _cid = await _fallback_turn(
        session_factory, mode="locked_off", detailed_view=False, debug=True, debug_enabled=True
    )
    assert _recovery(ws) == NAMED


@pytest.mark.asyncio
async def test_asking_for_debug_without_the_grant_does_not_name_it(session_factory):
    ws, _user, _cid = await _fallback_turn(
        session_factory, mode="locked_off", detailed_view=False, debug=True, debug_enabled=False
    )
    assert _recovery(ws) == UNNAMED


@pytest.mark.asyncio
async def test_the_stored_row_keeps_the_display_name_for_a_reload(session_factory):
    """What a reloaded client rebuilds the named line from (when it shows
    details): the stored `llm_fallback` row's `to_model_display_name`."""
    _ws, user, conversation_id = await _fallback_turn(
        session_factory, mode="default_off", detailed_view=False
    )
    detail = await _get_conversation_detail(user, conversation_id)
    rows = [
        e
        for m in detail.messages
        for e in m.trace_events
        if e.event_type == TraceEventType.LLM_FALLBACK.value
    ]
    assert [r.payload["to_model_display_name"] for r in rows] == ["Llama 3.3 (EU host)"]


@pytest.mark.asyncio
async def test_a_backup_carries_its_display_name_into_the_fallback_row(db):
    """The engine side: an expanded backup keeps the model's display name
    beside the provider identifier the built model reports, and the
    `llm_fallback` row it produces carries both."""
    from backend.agents.llm import Backup, _trace_fallback

    provider = await _make_provider(db)
    primary, backup = [await _make_model(db, provider.id) for _ in range(2)]
    backup.display_name = "Llama 3.3 (EU host)"
    persona = await make_persona(db, model_id=primary.id)
    await set_persona_backups(db, persona.id, [backup.id])
    await db.flush()

    class _Built:
        model_name = "llama-3.3-70b-eu"

    async def _resolve(_model_id, _db):
        return _Built()

    resolved = await resolve_model_list(
        db, model_settings.SettingOwner.persona(persona.id), resolve=_resolve
    )
    built = resolved.backups
    assert [(b.name, b.display_name) for b in built] == [
        ("llama-3.3-70b-eu", "Llama 3.3 (EU host)")
    ]

    writes: list[tuple] = []
    with patch("backend.agents.llm.write_trace_event", side_effect=lambda *a: writes.append(a)):
        _trace_fallback(
            "primary",
            built[0],
            RuntimeError("boom"),
            from_display_name="Primary",
            position=1,
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="t",
        )
        # A backup built outside a model setting has no display name: the
        # row falls back to its name.
        _trace_fallback(
            "primary",
            Backup(name="bare"),
            RuntimeError("boom"),
            from_display_name="Primary",
            position=1,
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="t",
        )
    payloads = [w[4] for w in writes]
    assert [(p["to_model"], p["to_model_display_name"]) for p in payloads] == [
        ("llama-3.3-70b-eu", "Llama 3.3 (EU host)"),
        ("bare", "bare"),
    ]


@pytest.mark.asyncio
async def test_a_title_retry_sends_no_recovery_frame(session_factory):
    """The background title's model is not the turn's
    — its retry stays in the gated trace and never reaches the employee's
    recovery line (or puts a countdown on a later turn)."""
    from backend.api import chat as chat_module
    from backend.db.constants import TraceActor
    from backend.telemetry.writer import write_trace_event

    await _set_detailed_view_mode(session_factory, "default_off")
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def _impl(**kwargs):
        aid = kwargs["audit_event_id"]
        payload = {
            "model_name": "title-model",
            "model_display_name": "Title Model",
            "status_code": 429,
            "attempt": 1,
            "max_attempts": 3,
            "wait_ms": 900,
            "retry_after_ms": 900,
            "wait_source": "exponential_jitter",
        }
        write_trace_event(aid, 0, TraceEventType.LLM_RETRYING, TraceActor.TITLE_GENERATOR, payload)
        write_trace_event(aid, 1, TraceEventType.LLM_RETRYING, "subagent", payload)
        return SupervisorResult(response="Answered.")

    ws = FakeWebSocket()
    frame = {"message": "hello", "conversation_id": str(conv.id), "detailed_view": True}
    async with session_factory() as s:
        db_user = await s.get(User, user.id)
        with _patched_supervisor(_impl):
            await chat_module._process_turn(ws, db_user, s, frame)
    await _drain_background_tasks()

    # The turn's own retry only; both rows still stream in the trace.
    assert _recovery(ws) == [
        {
            "type": "recovery",
            "event_type": "llm_retrying",
            "wait_ms": 900,
            "attempt": 1,
            "max_attempts": 3,
            "model_name": "Title Model",
        }
    ]
    actors = [
        f["actor"] for f in ws.frames_of_type("trace_event") if f["event_type"] == "llm_retrying"
    ]
    assert actors == ["title_generator", "subagent"]
