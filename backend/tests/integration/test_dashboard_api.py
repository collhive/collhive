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
from sqlalchemy import update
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
from backend.db.models.conversations import Message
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
    assert body == {"conversations": [], "running_runs": [], "recent_runs": []}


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
    assert body == {"conversations": [], "running_runs": [], "recent_runs": []}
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
