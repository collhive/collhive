"""Re-picking a persona on a conversation that has none left.

``PUT /api/conversations/{id}/personas`` gives a conversation whose selection
never existed (an automation delivery thread no connected persona offers) or
has entirely dropped out (every persona disconnected or disabled) a new
selection, validated by the same rule as starting a conversation. It is
refused while any selected persona is still usable (409 ``selection_fixed``),
for someone else's conversation (404) and for a persona outside the caller's
connected, enabled set (422).

Committed-session harness (like ``test_conversation_persona_selection.py``):
the route's service opens its own session through the seam, which resolves to
a fresh connection on the real test database when no transactional ``db``
fixture is published, so every assertion reads what actually committed.
"""

import asyncio
import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from fastapi import WebSocketDisconnect
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.auth.jwt import get_current_user
from backend.constants import (
    MAX_CONVERSATION_PERSONAS,
    PERSONA_REPICK_MONITORING_DETAIL,
    PERSONA_REQUIRED_DROPPED_OUT_DETAIL,
    PERSONA_REQUIRED_MONITORING_DETAIL,
    PERSONA_SELECTION_FIXED_DETAIL,
    PERSONA_SELECTION_UNAVAILABLE_DETAIL,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.automations import Automation, AutomationInstance
from backend.db.models.conversations import Conversation, ConversationPersona, Message
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.persona_access import set_persona_models
from backend.tests.fixtures.waits import idle
from backend.tests.integration.conftest import make_actor

pytestmark = [pytest.mark.asyncio, pytest.mark.default_own_automation_persona]

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEV_TOKEN = "dev"


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Builders (committed)
# ---------------------------------------------------------------------------


async def _make_user(maker: async_sessionmaker) -> User:
    async with maker() as db:
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user


async def _make_persona(maker: async_sessionmaker, *, name: str = "Persona") -> Persona:
    # Uniquely suffixed: committed personas are never deleted and the name
    # index is case-insensitive unique (see test_conversation_persona_selection.py).
    name = f"{name}-{uuid.uuid4().hex[:8]}"
    async with maker() as db:
        provider = LlmProvider(
            kind="openai_compatible",
            name=f"provider-{uuid.uuid4()}",
            base_url="https://api.example.com",
        )
        db.add(provider)
        await db.flush()
        model = LlmModel(
            provider_id=provider.id, model_identifier=f"model-{uuid.uuid4()}", display_name="M"
        )
        db.add(model)
        await db.flush()
        persona = Persona(name=name)
        db.add(persona)
        await db.flush()
        await set_persona_models(db, persona.id, model.id)
        await db.commit()
        await db.refresh(persona)
        return persona


async def _connect(maker: async_sessionmaker, user_id: uuid.UUID, persona_id: uuid.UUID) -> None:
    async with maker() as db:
        db.add(UserPersona(user_id=user_id, persona_id=persona_id))
        await db.commit()


async def _disconnect_all(maker: async_sessionmaker, user_id: uuid.UUID) -> None:
    async with maker() as db:
        await db.execute(UserPersona.__table__.delete().where(UserPersona.user_id == user_id))
        await db.commit()


async def _set_enabled(maker: async_sessionmaker, persona_id: uuid.UUID, enabled: bool) -> None:
    async with maker() as db:
        persona = await db.get(Persona, persona_id)
        persona.enabled = enabled
        await db.commit()


async def _make_conversation(
    maker: async_sessionmaker, user_id: uuid.UUID, persona_ids: list[uuid.UUID]
) -> uuid.UUID:
    """A conversation with *persona_ids* as its selection (in order)."""
    async with maker() as db:
        conv = Conversation(user_id=user_id)
        db.add(conv)
        await db.flush()
        for position, pid in enumerate(persona_ids):
            db.add(ConversationPersona(conversation_id=conv.id, persona_id=pid, position=position))
        await db.commit()
        return conv.id


async def _make_monitoring_conversation(maker: async_sessionmaker, user_id: uuid.UUID) -> uuid.UUID:
    """An automation instance owned by *user_id* and its MONITORING
    conversation (``automation_instances.conversation_id``) — no selection."""
    conv_id = await _make_conversation(maker, user_id, [])
    async with maker() as db:
        blueprint = Automation(user_id=user_id, display_name=f"Monitor {uuid.uuid4().hex[:8]}")
        db.add(blueprint)
        await db.flush()
        db.add(
            AutomationInstance(blueprint_id=blueprint.id, user_id=user_id, conversation_id=conv_id)
        )
        await db.commit()
    return conv_id


async def _selection(maker: async_sessionmaker, conversation_id: uuid.UUID) -> list[uuid.UUID]:
    async with maker() as db:
        rows = await db.execute(
            select(ConversationPersona.persona_id)
            .where(ConversationPersona.conversation_id == conversation_id)
            .order_by(ConversationPersona.position)
        )
        return list(rows.scalars().all())


def _client_for(user: User) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _put(user: User, conversation_id: uuid.UUID, persona_ids: list):
    async with _client_for(user) as client:
        return await client.put(
            f"/api/conversations/{conversation_id}/personas",
            json={"persona_ids": [str(p) for p in persona_ids]},
        )


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


async def test_repick_on_a_conversation_that_never_had_a_selection(session_factory):
    """An unpinned delivery thread (no selection at all) takes a new
    selection; the response carries the chips and turn_allowed."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    conv_id = await _make_conversation(session_factory, user.id, [])

    resp = await _put(user, conv_id, [persona.id])

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["turn_allowed"] is True
    assert [c["id"] for c in body["personas"]] == [str(persona.id)]
    assert body["personas"][0]["name"] == persona.name
    assert body["personas"][0]["available"] is True
    assert await _selection(session_factory, conv_id) == [persona.id]


@pytest.mark.parametrize("how", ["disconnected", "disabled"])
async def test_repick_after_every_persona_dropped_out_replaces_the_selection(session_factory, how):
    """Every selected persona dropped out — the whole selection is replaced
    by the new one, in the order given; old messages stay put."""
    user = await _make_user(session_factory)
    old_a = await _make_persona(session_factory, name="Old A")
    old_b = await _make_persona(session_factory, name="Old B")
    new_1 = await _make_persona(session_factory, name="New 1")
    new_2 = await _make_persona(session_factory, name="New 2")
    for p in (old_a, old_b):
        await _connect(session_factory, user.id, p.id)
    conv_id = await _make_conversation(session_factory, user.id, [old_a.id, old_b.id])
    async with session_factory() as db:
        db.add(Message(conversation_id=conv_id, sequence=1, role="user", content=b"x"))
        await db.commit()

    if how == "disconnected":
        await _disconnect_all(session_factory, user.id)
    else:
        await _set_enabled(session_factory, old_a.id, False)
        await _set_enabled(session_factory, old_b.id, False)
    await _connect(session_factory, user.id, new_1.id)
    await _connect(session_factory, user.id, new_2.id)

    resp = await _put(user, conv_id, [new_2.id, new_1.id])

    assert resp.status_code == 200, resp.text
    assert [c["id"] for c in resp.json()["personas"]] == [str(new_2.id), str(new_1.id)]
    assert resp.json()["turn_allowed"] is True
    assert await _selection(session_factory, conv_id) == [new_2.id, new_1.id]
    async with session_factory() as db:
        count = (
            await db.execute(
                select(func.count()).select_from(Message).where(Message.conversation_id == conv_id)
            )
        ).scalar_one()
    assert count == 1


async def test_repick_detail_reflects_the_new_selection(session_factory):
    """``GET /api/conversations/{id}`` returns the same chips afterwards."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    conv_id = await _make_conversation(session_factory, user.id, [])

    put = await _put(user, conv_id, [persona.id])
    async with _client_for(user) as client:
        detail = await client.get(f"/api/conversations/{conv_id}")

    assert detail.status_code == 200
    assert detail.json()["personas"] == put.json()["personas"]


async def test_two_concurrent_repicks_serialise_on_the_row_lock(session_factory):
    """Two re-picks racing on a never-selected
    conversation — the ``FOR UPDATE`` lock on the conversation row makes the
    second wait, then see the first's selection as live and get 409
    ``selection_fixed``. Without the lock both pass the state check and both
    return 200 (last writer wins, and the loser is told its pick was saved).
    The replace step is slowed so the two requests genuinely overlap."""
    from backend.services import conversations as conversations_service

    user = await _make_user(session_factory)
    persona_a = await _make_persona(session_factory, name="Race A")
    persona_b = await _make_persona(session_factory, name="Race B")
    await _connect(session_factory, user.id, persona_a.id)
    await _connect(session_factory, user.id, persona_b.id)
    conv_id = await _make_conversation(session_factory, user.id, [])

    real_replace = conversations_service.replace_conversation_personas

    async def _slow_replace(*args, **kwargs):
        await asyncio.sleep(0.5)
        return await real_replace(*args, **kwargs)

    with patch.object(conversations_service, "replace_conversation_personas", _slow_replace):
        resp_a, resp_b = await asyncio.gather(
            _put(user, conv_id, [persona_a.id]), _put(user, conv_id, [persona_b.id])
        )

    statuses = sorted([resp_a.status_code, resp_b.status_code])
    assert statuses == [200, 409], (resp_a.text, resp_b.text)
    winner, loser = (resp_a, resp_b) if resp_a.status_code == 200 else (resp_b, resp_a)
    assert loser.json()["detail"] == PERSONA_SELECTION_FIXED_DETAIL
    selection = await _selection(session_factory, conv_id)
    assert len(selection) == 1
    assert [str(p) for p in selection] == [c["id"] for c in winner.json()["personas"]]


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


async def test_repick_refused_while_a_selected_persona_is_still_usable(session_factory):
    """One of two selected personas dropped out, the other is live — the
    selection stays fixed (409 selection_fixed) and nothing changes."""
    user = await _make_user(session_factory)
    live = await _make_persona(session_factory, name="Live")
    gone = await _make_persona(session_factory, name="Gone")
    other = await _make_persona(session_factory, name="Other")
    for p in (live, gone, other):
        await _connect(session_factory, user.id, p.id)
    conv_id = await _make_conversation(session_factory, user.id, [gone.id, live.id])
    await _set_enabled(session_factory, gone.id, False)

    resp = await _put(user, conv_id, [other.id])

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == PERSONA_SELECTION_FIXED_DETAIL
    assert resp.json()["detail"].startswith("selection_fixed")
    assert await _selection(session_factory, conv_id) == [gone.id, live.id]


async def test_repick_on_someone_elses_conversation_is_404(session_factory):
    owner = await _make_user(session_factory)
    intruder = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, intruder.id, persona.id)
    conv_id = await _make_conversation(session_factory, owner.id, [])

    resp = await _put(intruder, conv_id, [persona.id])

    assert resp.status_code == 404
    assert await _selection(session_factory, conv_id) == []


async def test_repick_on_an_unknown_conversation_is_404(session_factory):
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)

    resp = await _put(user, uuid.uuid4(), [persona.id])

    assert resp.status_code == 404


@pytest.mark.parametrize("case", ["unconnected", "disabled"])
async def test_repick_with_an_unreachable_persona_is_422(session_factory, case):
    """Same rule as starting a conversation: only the caller's connected,
    enabled personas. One bad id
    rejects the whole selection — nothing is written."""
    user = await _make_user(session_factory)
    good = await _make_persona(session_factory, name="Good")
    await _connect(session_factory, user.id, good.id)
    if case == "unconnected":
        bad = await _make_persona(session_factory, name="Stranger")
    elif case == "disabled":
        bad = await _make_persona(session_factory, name="Off")
        await _connect(session_factory, user.id, bad.id)
        await _set_enabled(session_factory, bad.id, False)
    conv_id = await _make_conversation(session_factory, user.id, [])

    resp = await _put(user, conv_id, [good.id, bad.id])

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == PERSONA_SELECTION_UNAVAILABLE_DETAIL
    assert await _selection(session_factory, conv_id) == []


@pytest.mark.parametrize("size", [0, MAX_CONVERSATION_PERSONAS + 1], ids=["empty", "over_cap"])
async def test_repick_body_outside_the_cap_is_422(session_factory, size):
    user = await _make_user(session_factory)
    conv_id = await _make_conversation(session_factory, user.id, [])

    resp = await _put(user, conv_id, [uuid.uuid4() for _ in range(size)])

    assert resp.status_code == 422
    assert await _selection(session_factory, conv_id) == []


# ---------------------------------------------------------------------------
# A turn succeeds after the re-pick — through the real WebSocket entry point
# ---------------------------------------------------------------------------


class _ScriptedWebSocket:
    """Delivers one turn frame, then disconnects once the turn has finished
    (same shape as test_turn_error_audit.py's ScriptedWebSocket)."""

    def __init__(self, frame: dict) -> None:
        self._frames = [frame]
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict:
        if self._frames:
            return self._frames.pop(0)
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
        raise WebSocketDisconnect(code=1000)

    def frames_of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


async def _drain_background_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def _turn(conv_id: uuid.UUID, supervisor_calls: list[dict]) -> _ScriptedWebSocket:
    from backend.api import chat as chat_module

    async def _run(**kwargs):
        supervisor_calls.append(kwargs)
        return SupervisorResult(response="back in business")

    sup = MagicMock()
    sup.run = AsyncMock(side_effect=_run)
    ws = _ScriptedWebSocket({"message": "hello again", "conversation_id": str(conv_id)})
    with patch("backend.api.chat.Supervisor", MagicMock(return_value=sup)):
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
    await _drain_background_tasks()
    return ws


async def test_turn_is_refused_before_and_succeeds_after_the_repick(session_factory, monkeypatch):
    """The dropped-out conversation refuses a turn with the re-pick copy;
    after ``PUT .../personas`` the same conversation takes a turn — the
    real pre-persist ``selection_state`` check (not held open here) passes
    and the Supervisor runs."""
    from backend.auth.dev import get_or_create_dev_admin

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)

    async with session_factory() as db:
        dev_admin = await get_or_create_dev_admin(db)
    gone = await _make_persona(session_factory, name="Gone")
    fresh = await _make_persona(session_factory, name="Fresh")
    await _connect(session_factory, dev_admin.id, gone.id)
    await _connect(session_factory, dev_admin.id, fresh.id)
    conv_id = await _make_conversation(session_factory, dev_admin.id, [gone.id])
    await _set_enabled(session_factory, gone.id, False)

    calls: list[dict] = []
    refused = await _turn(conv_id, calls)
    errors = refused.frames_of_type("error")
    assert [e["code"] for e in errors] == ["persona_required"], refused.sent
    assert errors[0]["detail"] == PERSONA_REQUIRED_DROPPED_OUT_DETAIL
    assert calls == []

    resp = await _put(dev_admin, conv_id, [fresh.id])
    assert resp.status_code == 200, resp.text

    ok = await _turn(conv_id, calls)
    assert ok.frames_of_type("error") == [], ok.sent
    assert [f["content"] for f in ok.frames_of_type("response")] == ["back in business"]
    assert len(calls) == 1
    assert calls[0]["conversation_id"] == conv_id
    async with session_factory() as db:
        roles = (
            (
                await db.execute(
                    select(Message.role)
                    .where(Message.conversation_id == conv_id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )
    assert roles == ["user", "assistant"]


# ---------------------------------------------------------------------------
# An automation's monitoring conversation stays read only (decision
# 2026-09-29): no re-pick, its own refusal copy, flagged is_monitoring.
# ---------------------------------------------------------------------------


async def test_repick_on_a_monitoring_conversation_is_409(session_factory):
    """The run record the engine appends to is never re-pickable — refused
    before the selection-state check, even though it has no selection (the
    state a delivery thread would be re-pickable in)."""
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    conv_id = await _make_monitoring_conversation(session_factory, user.id)

    resp = await _put(user, conv_id, [persona.id])

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == PERSONA_REPICK_MONITORING_DETAIL
    assert resp.json()["detail"].startswith("monitoring_conversation")
    assert await _selection(session_factory, conv_id) == []


async def test_monitoring_flag_on_detail_and_list(session_factory):
    """``is_monitoring`` is set on the monitoring conversation only — the
    clients hide the re-pick on it."""
    user = await _make_user(session_factory)
    monitoring_id = await _make_monitoring_conversation(session_factory, user.id)
    plain_id = await _make_conversation(session_factory, user.id, [])

    async with _client_for(user) as client:
        mon = await client.get(f"/api/conversations/{monitoring_id}")
        plain = await client.get(f"/api/conversations/{plain_id}")
        listed = await client.get("/api/conversations")

    assert mon.json()["is_monitoring"] is True
    assert plain.json()["is_monitoring"] is False
    flags = {c["id"]: c["is_monitoring"] for c in listed.json()}
    assert flags == {str(monitoring_id): True, str(plain_id): False}


async def test_turn_in_a_monitoring_conversation_gets_the_read_only_copy(
    session_factory, monkeypatch
):
    """A turn that reaches the server anyway is refused with the monitoring
    copy — never the "pick a persona" one."""
    from backend.auth.dev import get_or_create_dev_admin

    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)
    async with session_factory() as db:
        dev_admin = await get_or_create_dev_admin(db)
    conv_id = await _make_monitoring_conversation(session_factory, dev_admin.id)

    calls: list[dict] = []
    ws = await _turn(conv_id, calls)

    errors = ws.frames_of_type("error")
    assert [e["code"] for e in errors] == ["persona_required"], ws.sent
    assert errors[0]["detail"] == PERSONA_REQUIRED_MONITORING_DETAIL
    assert "Pick a persona" not in errors[0]["detail"]
    assert calls == []
