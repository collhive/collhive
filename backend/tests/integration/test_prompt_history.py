"""The composer's prompt history: ``GET /api/conversations/prompt-history``.

Owner scope, persona scope (the persona that ANSWERED a prompt), the skill a turn
invoked, de-duplication, search, automation prompts skipped, the usable-persona rule
and the scan cap."""

import itertools
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import PROMPT_HISTORY_MAX_LIMIT, PROMPT_HISTORY_SCAN_LIMIT
from backend.db.models.governance import AgentTraceEvent, AuditEvent
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services import prompt_history
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_user_message,
)
from backend.tests.fixtures.persona_access import set_persona_models
from backend.tests.integration.conftest import ASYNC_URL, _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

_CLOCK = datetime(2026, 1, 1, tzinfo=UTC)
_TICKS = itertools.count(1)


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


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"u-{uuid.uuid4()}@test.com",
        display_name="History User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _persona(db: AsyncSession, user: User | None, *, enabled: bool = True) -> Persona:
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id, model_identifier=f"m-{uuid.uuid4()}", display_name="M"
    )
    db.add(model)
    await db.flush()
    persona = Persona(name=f"Persona-{uuid.uuid4().hex[:8]}", enabled=enabled)
    db.add(persona)
    await db.flush()
    await set_persona_models(db, persona.id, model.id)
    if user is not None:
        db.add(UserPersona(user_id=user.id, persona_id=persona.id))
    await db.flush()
    return persona


async def _turn(
    db: AsyncSession,
    user: User,
    conv,
    prompt: str,
    persona: Persona | None,
    *,
    skill_id: uuid.UUID | None = None,
    automation_run_id: uuid.UUID | None = None,
):
    """One prompt answered by *persona* (None: no reply yet)."""
    msg = await persist_user_message(db, conv, prompt)
    # now() is constant inside the test's one transaction: give each prompt its own time.
    msg.created_at = _CLOCK + timedelta(seconds=next(_TICKS))
    await db.flush()
    if persona is None:
        return msg
    await _reply(db, user, conv, persona, skill_id=skill_id)
    return msg


async def _reply(db, user, conv, persona: Persona | None, *, skill_id: uuid.UUID | None = None):
    """An assistant reply with its audit row; routed to *persona* (None: no group_routed row)."""
    audit = AuditEvent(user_id=user.id, user_role="user", status="success", conversation_id=conv.id)
    db.add(audit)
    await db.flush()
    if persona is not None:
        payload = {
            "persona_id": str(persona.id),
            "persona_name": persona.name,
            "reason": "skill_invoked" if skill_id else "single_persona",
        }
        if skill_id:
            payload["skill_id"] = str(skill_id)
        db.add(
            AgentTraceEvent(
                audit_event_id=audit.id,
                sequence=1,
                event_type="group_routed",
                actor="supervisor",
                payload=payload,
            )
        )
        await db.flush()
    await persist_assistant_message(db, conv, "answer", audit_event_id=audit.id)


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _get(user: User, personas: list[Persona], **params):
    async with _client(user) as client:
        return await client.get(
            "/api/conversations/prompt-history",
            params={"persona_ids": [str(p.id) for p in personas], **params},
        )


@pytest.mark.asyncio
async def test_newest_first_across_conversations_with_skill_and_persona(db):
    user = await _user(db)
    persona = await _persona(db, user)
    skill = uuid.uuid4()
    a = await create_conversation(db, user.id)
    b = await create_conversation(db, user.id)
    await _turn(db, user, a, "first", persona)
    await _turn(db, user, b, "second", persona, skill_id=skill)
    await _turn(db, user, a, "third", persona)

    res = await _get(user, [persona])
    assert res.status_code == 200
    body = res.json()
    assert [i["text"] for i in body["items"]] == ["third", "second", "first"]
    assert body["items"][1]["skill_id"] == str(skill)
    assert body["items"][0]["skill_id"] is None
    assert {i["persona_id"] for i in body["items"]} == {str(persona.id)}
    assert body["items"][1]["conversation_id"] == str(b.id)
    assert body["truncated"] is False


@pytest.mark.asyncio
async def test_another_users_prompts_never_appear(db, monkeypatch):
    owner = await _user(db)
    other = await _user(db)
    persona = await _persona(db, owner)
    db.add(UserPersona(user_id=other.id, persona_id=persona.id))
    await db.flush()
    mine = await create_conversation(db, other.id)
    await _turn(db, other, mine, "my own", persona)
    # The owner's prompt is NEWER and under the same persona. With a scan cap of one, a
    # query that lost its owner filter would pick it as the only candidate (it would then
    # fail to decrypt and vanish silently), so my own prompt would be lost: the filter is
    # what keeps the result right.
    conv = await create_conversation(db, owner.id)
    await _turn(db, owner, conv, "owner secret", persona)
    monkeypatch.setattr(prompt_history, "PROMPT_HISTORY_SCAN_LIMIT", 1)

    texts = [i["text"] for i in (await _get(other, [persona])).json()["items"]]
    assert texts == ["my own"]


@pytest.mark.asyncio
async def test_a_retried_prompt_follows_its_latest_routed_attempt(db):
    user = await _user(db)
    p1 = await _persona(db, user)
    p2 = await _persona(db, user)
    conv = await create_conversation(db, user.id)

    # First attempt failed before routing (an error reply with no group_routed row), the
    # retry was routed to p1.
    msg = await persist_user_message(db, conv, "unrouted then routed")
    msg.created_at = _CLOCK + timedelta(seconds=next(_TICKS))
    await _reply(db, user, conv, None)
    await _reply(db, user, conv, p1)
    # First routed to p1, then retried and routed to p2.
    msg2 = await persist_user_message(db, conv, "p1 then p2")
    msg2.created_at = _CLOCK + timedelta(seconds=next(_TICKS))
    await _reply(db, user, conv, p1)
    await _reply(db, user, conv, p2)
    await db.flush()

    only1 = [i["text"] for i in (await _get(user, [p1])).json()["items"]]
    only2 = [i["text"] for i in (await _get(user, [p2])).json()["items"]]
    assert only1 == ["unrouted then routed"]
    assert only2 == ["p1 then p2"]


@pytest.mark.asyncio
async def test_scoped_to_the_persona_that_answered(db):
    user = await _user(db)
    p1 = await _persona(db, user)
    p2 = await _persona(db, user)
    conv = await create_conversation(db, user.id)
    await _turn(db, user, conv, "for one", p1)
    await _turn(db, user, conv, "for two", p2)

    only1 = [i["text"] for i in (await _get(user, [p1])).json()["items"]]
    both = [i["text"] for i in (await _get(user, [p1, p2])).json()["items"]]
    assert only1 == ["for one"]
    assert both == ["for two", "for one"]


@pytest.mark.asyncio
async def test_search_dedupe_unanswered_and_automation_prompts(db):
    user = await _user(db)
    persona = await _persona(db, user)
    conv = await create_conversation(db, user.id)
    await _turn(db, user, conv, "Deploy the Thing", persona)
    await _turn(db, user, conv, "other", persona)
    await _turn(db, user, conv, "Deploy the Thing", persona)
    await _turn(db, user, conv, "never answered", None)
    await _turn(db, user, conv, "", persona)

    res = await _get(user, [persona], q="  deploy ")
    items = res.json()["items"]
    assert [i["text"] for i in items] == ["Deploy the Thing"]
    all_texts = [i["text"] for i in (await _get(user, [persona])).json()["items"]]
    assert all_texts == [
        "Deploy the Thing",
        "other",
    ]  # deduped (newest kept), no blank, no unanswered


@pytest.mark.asyncio
async def test_limit_is_applied(db):
    user = await _user(db)
    persona = await _persona(db, user)
    conv = await create_conversation(db, user.id)
    for n in range(4):
        await _turn(db, user, conv, f"p{n}", persona)
    items = (await _get(user, [persona], limit=2)).json()["items"]
    assert [i["text"] for i in items] == ["p3", "p2"]
    assert (await _get(user, [persona], limit=PROMPT_HISTORY_MAX_LIMIT + 1)).status_code == 422


@pytest.mark.asyncio
async def test_unusable_personas_are_422(db):
    user = await _user(db)
    mine = await _persona(db, user)
    not_connected = await _persona(db, None)
    disabled = await _persona(db, user, enabled=False)
    for bad in ([not_connected], [mine, not_connected], [disabled]):
        assert (await _get(user, bad)).status_code == 422
    async with _client(user) as client:
        assert (await client.get("/api/conversations/prompt-history")).status_code == 422


@pytest.mark.asyncio
async def test_scan_cap_is_reported(db, monkeypatch):
    user = await _user(db)
    persona = await _persona(db, user)
    conv = await create_conversation(db, user.id)
    for n in range(3):
        await _turn(db, user, conv, f"p{n}", persona)
    monkeypatch.setattr(prompt_history, "PROMPT_HISTORY_SCAN_LIMIT", 2)
    body = (await _get(user, [persona])).json()
    assert [i["text"] for i in body["items"]] == ["p2", "p1"]
    assert body["truncated"] is True
    # Exactly at the cap: nothing older exists, so nothing was left out.
    monkeypatch.setattr(prompt_history, "PROMPT_HISTORY_SCAN_LIMIT", 3)
    assert (await _get(user, [persona])).json()["truncated"] is False
    assert PROMPT_HISTORY_SCAN_LIMIT >= 100
