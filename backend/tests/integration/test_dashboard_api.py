"""Integration tests for GET /api/dashboard - the chat's cross-persona overview.

The load-bearing claim is ownership: another user's conversations, paused turns
and automation runs never appear, titles and names included. The harness mirrors
``test_automation_deliveries_api.py`` (rolled-back transactional session, only
auth overridden).
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationRunStatus,
    AutomationStatus,
    AutomationTrigger,
    TurnStatus,
    TurnWaitReason,
)
from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
from backend.db.models.conversations import Conversation, Message
from backend.db.models.identity import User
from backend.main import create_app
from backend.services._conversations_persistence import create_conversation, persist_user_message
from backend.tests.integration.conftest import _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


def _app(user: User):
    app = create_app()

    async def override():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = override
    return app


async def _get(user: User) -> dict:
    async with AsyncClient(transport=ASGITransport(app=_app(user)), base_url="http://test") as c:
        resp = await c.get("/api/dashboard")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _run(db: AsyncSession, user: User, name: str, status: AutomationRunStatus, age: int = 0):
    automation = Automation(user_id=user.id, display_name=name)
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=user.id, status=AutomationStatus.ACTIVE, enabled=True
    )
    db.add(instance)
    await db.flush()
    run = AutomationRun(
        instance_id=instance.id,
        trigger=AutomationTrigger.SCHEDULED,
        status=status,
        started_at=datetime.now(UTC) - timedelta(minutes=age),
        token_usage={"requests": 1, "input_tokens": 10, "output_tokens": 5},
    )
    db.add(run)
    await db.flush()
    return automation, run


@pytest.mark.asyncio
async def test_an_empty_dashboard_for_a_user_with_nothing(db):
    body = await _get(await _user(db))
    assert body == {
        "conversations": [],
        "truncated": False,
        "running_runs": [],
        "recent_runs": [],
    }


@pytest.mark.asyncio
async def test_another_users_items_never_appear(db):
    mine = await _user(db)
    theirs = await _user(db)
    conv = await create_conversation(db, theirs.id, title="Their secret plan")
    msg = await persist_user_message(db, conv, "hello")
    await db.execute(
        update(Message)
        .where(Message.id == msg.id)
        .values(
            turn_status=TurnStatus.PAUSED.value,
            heartbeat_claim=uuid.uuid4(),
            turn_wait_reason=TurnWaitReason.TOOL_CONFIRM.value,
        )
    )
    await _run(db, theirs, "Their private digest", AutomationRunStatus.RUNNING)
    await _run(db, theirs, "Their finished digest", AutomationRunStatus.SUCCESS)

    body = await _get(mine)
    assert body == {
        "conversations": [],
        "truncated": False,
        "running_runs": [],
        "recent_runs": [],
    }
    # And the owner does see them, so the empty answer above is not vacuous.
    own = await _get(theirs)
    assert [c["conversation"]["id"] for c in own["conversations"]] == [str(conv.id)]
    assert len(own["running_runs"]) == 1 and len(own["recent_runs"]) == 1


@pytest.mark.asyncio
async def test_a_paused_conversation_carries_its_pause_reason(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id, title="Needs a decision")
    msg = await persist_user_message(db, conv, "do it")
    await db.execute(
        update(Message)
        .where(Message.id == msg.id)
        .values(
            turn_status=TurnStatus.PAUSED.value,
            heartbeat_claim=uuid.uuid4(),
            turn_wait_reason=TurnWaitReason.USER_CHOICE.value,
        )
    )
    body = await _get(user)
    [row] = body["conversations"]
    assert row["conversation"]["activity"] == "needs_input"
    assert row["conversation"]["title"] == "Needs a decision"
    assert row["pause"]["reason"] == "user_choice"
    assert row["pause"]["confirm"] is None
    assert "turn_id" not in row["pause"]


@pytest.mark.asyncio
async def test_runs_split_into_running_and_recent_and_tokens_follow_the_usage_setting(db):
    user = await _user(db)
    await _run(db, user, "Live one", AutomationRunStatus.RUNNING)
    for i in range(7):
        await _run(db, user, f"Done {i}", AutomationRunStatus.SUCCESS, age=i + 1)
    body = await _get(user)
    assert [r["display_name"] for r in body["running_runs"]] == ["Live one"]
    assert [r["display_name"] for r in body["recent_runs"]] == [f"Done {i}" for i in range(5)]
    # The default user has no Show usage boxes: no token figures.
    assert all(r["token_usage"] is None for r in body["running_runs"] + body["recent_runs"])


@pytest.mark.asyncio
async def test_a_user_who_may_see_tokens_gets_them(db):
    user = await _user(db)
    user.usage_show_tokens = True
    await db.flush()
    await _run(db, user, "Counted", AutomationRunStatus.SUCCESS)
    body = await _get(user)
    assert body["recent_runs"][0]["token_usage"]["output_tokens"] == 5


@pytest.mark.asyncio
async def test_every_conversation_with_a_dot_is_listed_however_old(db):
    """The counts are totals: a failed conversation older than the newest few is
    still there, and so are the newest few for Recently."""
    user = await _user(db)
    old = await create_conversation(db, user.id, title="Old and unseen")
    msg = await persist_user_message(db, old, "hi")
    await db.execute(
        update(Message)
        .where(Message.id == msg.id)
        .values(
            turn_status=TurnStatus.PAUSED.value,
            heartbeat_claim=uuid.uuid4(),
            turn_wait_reason=TurnWaitReason.TOOL_LIMIT.value,
        )
    )
    await db.execute(
        update(Conversation)
        .where(Conversation.id == old.id)
        .values(last_message_at=datetime.now(UTC) - timedelta(days=90))
    )
    recent_ids = []
    for i in range(7):
        c = await create_conversation(db, user.id, title=f"Quiet {i}")
        recent_ids.append(str(c.id))
    body = await _get(user)
    ids = [r["conversation"]["id"] for r in body["conversations"]]
    assert str(old.id) in ids
    # Recently: only the newest five of the quiet ones, plus the old one for its dot.
    assert len([i for i in ids if i in recent_ids]) == 5


@pytest.mark.asyncio
async def test_an_admin_blueprint_runs_as_a_persona_the_caller_is_connected_to(db):
    from backend.db.models.personas import Persona, PersonaAutomation, UserPersona

    user = await _user(db)
    blueprint = Automation(user_id=None, published=True, display_name="Shared digest")
    db.add(blueprint)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=blueprint.id, user_id=user.id, status=AutomationStatus.ACTIVE, enabled=True
    )
    db.add(instance)
    await db.flush()
    db.add(
        AutomationRun(
            instance_id=instance.id,
            trigger=AutomationTrigger.SCHEDULED,
            status=AutomationRunStatus.SUCCESS,
            started_at=datetime.now(UTC),
        )
    )
    # Attached first to a persona the caller is NOT connected to, then to theirs.
    stranger = Persona(name="Stranger", description="x", enabled=True)
    mine = Persona(name="Mine", description="x", enabled=True)
    db.add_all([stranger, mine])
    await db.flush()
    db.add(PersonaAutomation(persona_id=stranger.id, automation_id=blueprint.id))
    await db.flush()
    db.add(PersonaAutomation(persona_id=mine.id, automation_id=blueprint.id))
    db.add(UserPersona(user_id=user.id, persona_id=mine.id))
    await db.flush()
    body = await _get(user)
    assert body["recent_runs"][0]["persona_id"] == str(mine.id)

    # No connected persona reaches it: none is named.
    await db.execute(delete(UserPersona).where(UserPersona.user_id == user.id))
    await db.flush()
    body = await _get(user)
    assert body["recent_runs"][0]["persona_id"] is None


class _SpyRunner:
    def __init__(self) -> None:
        self.published: list[tuple[uuid.UUID, dict]] = []

    def publish_user(self, user_id, frame, *, exclude=None) -> None:
        self.published.append((user_id, frame))


@pytest.mark.asyncio
async def test_a_run_start_and_finish_are_announced_to_its_owner_only_after_the_commit(db):
    from backend.services._automations_engine import close_automation_run, open_automation_run
    from backend.turns import get_turn_runner, set_turn_runner

    owner = await _user(db)
    other = await _user(db)
    automation = Automation(user_id=owner.id, display_name="Announced")
    db.add(automation)
    await db.flush()
    instance = AutomationInstance(
        blueprint_id=automation.id, user_id=owner.id, status=AutomationStatus.ACTIVE, enabled=True
    )
    db.add(instance)
    await db.flush()

    spy = _SpyRunner()
    previous = get_turn_runner()
    set_turn_runner(spy)
    try:
        run_id = uuid.uuid4()
        await open_automation_run(
            db, run_id=run_id, instance_id=instance.id, trigger=AutomationTrigger.SCHEDULED
        )
        assert spy.published == []  # not before the commit
        await db.commit()
        assert [(u, f["status"]) for u, f in spy.published] == [(owner.id, "running")]
        await close_automation_run(
            db,
            run_id,
            instance_id=instance.id,
            trigger=AutomationTrigger.SCHEDULED,
            status=AutomationRunStatus.ERROR,
            error="boom",
            token_usage=None,
        )
        await db.commit()
    finally:
        set_turn_runner(previous)
    assert [(u, f["status"]) for u, f in spy.published] == [
        (owner.id, "running"),
        (owner.id, "error"),
    ]
    frame = spy.published[-1][1]
    assert frame == {
        "type": "automation_run_state",
        "instance_id": str(instance.id),
        "run_id": str(run_id),
        "status": "error",
    }
    assert all(u != other.id for u, _ in spy.published)


async def _paused_conversation(db, user, title: str):
    conv = await create_conversation(db, user.id, title=title)
    msg = await persist_user_message(db, conv, "hi")
    await db.execute(
        update(Message)
        .where(Message.id == msg.id)
        .values(
            turn_status=TurnStatus.PAUSED.value,
            heartbeat_claim=uuid.uuid4(),
            turn_wait_reason=TurnWaitReason.TOOL_LIMIT.value,
        )
    )
    return conv


@pytest.mark.asyncio
async def test_the_list_says_when_it_was_cut(db, monkeypatch):
    from backend.services import dashboard as svc

    user = await _user(db)
    for i in range(3):
        await _paused_conversation(db, user, f"Waiting {i}")
    assert (await _get(user))["truncated"] is False

    monkeypatch.setattr(svc, "DASHBOARD_ACTIVE_CONVERSATIONS_LIMIT", 2)
    body = await _get(user)
    assert body["truncated"] is True

    monkeypatch.setattr(svc, "DASHBOARD_ACTIVE_CONVERSATIONS_LIMIT", 200)
    monkeypatch.setattr(svc, "DASHBOARD_CANDIDATES_LIMIT", 2)
    assert (await _get(user))["truncated"] is True


@pytest.mark.asyncio
async def test_a_stopped_conversation_is_not_a_dot_the_dashboard_lists(db):
    """Stopped shows in no section, so it is no candidate for the dot lists (it can
    still be one of the newest five for Recently)."""
    from backend.db.models.conversations import Conversation as C
    from backend.services._conversations_persistence import persist_assistant_message

    user = await _user(db)
    old = await create_conversation(db, user.id, title="Stopped long ago")
    msg = await persist_user_message(db, old, "go")
    await db.execute(
        update(Message).where(Message.id == msg.id).values(turn_status=TurnStatus.ENDED.value)
    )
    reply = await persist_assistant_message(db, old, "Stopped.")
    await db.execute(update(Message).where(Message.id == reply.id).values(cut_off_reason="stopped"))
    await db.execute(
        update(C)
        .where(C.id == old.id)
        .values(last_message_at=datetime.now(UTC) - timedelta(days=30))
    )
    for i in range(6):
        await create_conversation(db, user.id, title=f"Newer {i}")
    body = await _get(user)
    assert str(old.id) not in [r["conversation"]["id"] for r in body["conversations"]]
