"""Rename a conversation: PATCH /api/conversations/{id} with a
``title``. A manual name always wins over auto-title, including a rename that
lands while the title generator's model call is still running."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import MAX_CONVERSATION_TITLE_LENGTH
from backend.db.models.automations import Automation, AutomationInstance
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_user_message,
)
from backend.services._conversations_title_generator import generate_title
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.integration.conftest import ASYNC_URL, _current_test_session, make_actor

pytestmark = pytest.mark.default_own_automation_persona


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
        display_name="Rename User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _stored_title(db: AsyncSession, conv_id: uuid.UUID, user_id: uuid.UUID) -> str | None:
    row = (
        await db.execute(
            select(Conversation.title)
            .where(Conversation.id == conv_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    return None if row is None else await decrypt_message_content(db, row, user_id)


@pytest.mark.asyncio
async def test_rename_trims_returns_summary_and_encrypts_at_rest(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        resp = await client.patch(f"/api/conversations/{conv.id}", json={"title": "  My plan  "})
    assert resp.status_code == 200
    assert resp.json()["title"] == "My plan"
    stored = (await db.execute(select(Conversation).where(Conversation.id == conv.id))).scalar_one()
    await db.refresh(stored)
    assert stored.title_user_set is True
    assert b"My plan" not in bytes(stored.title)
    assert await decrypt_message_content(db, stored.title, user.id) == "My plan"


@pytest.mark.asyncio
async def test_pin_alone_unchanged_and_title_alone_keeps_pin(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id, title="Seed")
    async with _client(user) as client:
        resp = await client.patch(f"/api/conversations/{conv.id}", json={"pinned": True})
        assert resp.status_code == 200
        assert resp.json()["pinned"] is True
        assert resp.json()["title"] == "Seed"
        resp = await client.patch(f"/api/conversations/{conv.id}", json={"title": "New"})
        assert resp.json()["pinned"] is True
        both = await client.patch(
            f"/api/conversations/{conv.id}", json={"title": "Both", "pinned": False}
        )
    assert both.json()["title"] == "Both"
    assert both.json()["pinned"] is False
    stored = (await db.execute(select(Conversation).where(Conversation.id == conv.id))).scalar_one()
    await db.refresh(stored)
    assert stored.title_user_set is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"title": ""},
        {"title": "   \n "},
        {"title": "x" * (MAX_CONVERSATION_TITLE_LENGTH + 1)},
        {"title": None},
    ],
)
async def test_invalid_bodies_are_422_and_change_nothing(db, body):
    user = await _user(db)
    conv = await create_conversation(db, user.id, title="Seed")
    async with _client(user) as client:
        resp = await client.patch(f"/api/conversations/{conv.id}", json=body)
    assert resp.status_code == 422
    stored = (await db.execute(select(Conversation).where(Conversation.id == conv.id))).scalar_one()
    await db.refresh(stored)
    assert stored.title_user_set is False
    assert await decrypt_message_content(db, stored.title, user.id) == "Seed"


@pytest.mark.asyncio
async def test_max_length_title_is_accepted(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        resp = await client.patch(
            f"/api/conversations/{conv.id}", json={"title": "y" * MAX_CONVERSATION_TITLE_LENGTH}
        )
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_cap_applies_to_the_trimmed_title(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    padded = "x" * (MAX_CONVERSATION_TITLE_LENGTH - 1) + "  "
    async with _client(user) as client:
        resp = await client.patch(f"/api/conversations/{conv.id}", json={"title": padded})
    assert resp.status_code == 200
    assert resp.json()["title"] == "x" * (MAX_CONVERSATION_TITLE_LENGTH - 1)


@pytest.mark.asyncio
async def test_other_users_conversation_is_404_and_unchanged(db):
    owner = await _user(db)
    other = await _user(db)
    conv = await create_conversation(db, owner.id, title="Mine")
    async with _client(other) as client:
        resp = await client.patch(f"/api/conversations/{conv.id}", json={"title": "Hijack"})
    assert resp.status_code == 404
    assert await _stored_title(db, conv.id, owner.id) == "Mine"


@pytest.mark.asyncio
async def test_run_record_and_branched_conversations_are_renamable(db):
    user = await _user(db)
    run_record = await create_conversation(db, user.id, title="Daily Digest")
    automation = Automation(user_id=user.id, display_name="Daily Digest")
    db.add(automation)
    await db.flush()
    db.add(
        AutomationInstance(
            blueprint_id=automation.id, user_id=user.id, conversation_id=run_record.id
        )
    )
    branched = await create_conversation(db, user.id, title="Branched: Daily Digest")
    branched.branched_from_automation_id = automation.id
    delivery = await create_conversation(db, user.id)  # a delivery thread: no title, no personas
    await db.flush()
    async with _client(user) as client:
        for conv, new in ((run_record, "Digest"), (branched, "Fork"), (delivery, "Thread")):
            resp = await client.patch(f"/api/conversations/{conv.id}", json={"title": new})
            assert resp.status_code == 200, resp.text
            assert resp.json()["title"] == new


async def _titled_setup(db: AsyncSession):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "What is the weather?")
    await persist_assistant_message(db, conv, "Sunny.")
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="M")
    db.add(model)
    await db.flush()
    cfg = (await db.execute(select(SystemConfig).limit(1))).scalar_one_or_none()
    if cfg is None:
        cfg = SystemConfig()
        db.add(cfg)
    await set_system_models(db, "title_generator", model.id)
    await db.flush()
    return user, conv


def _agent_patches(fake_run):
    return (
        patch(
            "backend.services._conversations_title_generator.resolve_model",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("backend.services._conversations_title_generator.Agent", return_value=MagicMock()),
        patch(
            "backend.services._conversations_title_generator.run_agent_with_retry_fallback",
            side_effect=fake_run,
        ),
    )


@pytest.mark.asyncio
async def test_rename_before_autotitle_wins(db):
    user, conv = await _titled_setup(db)
    async with _client(user) as client:
        await client.patch(f"/api/conversations/{conv.id}", json={"title": "Mine"})
    run = AsyncMock()
    p1, p2, p3 = _agent_patches(run)
    with p1, p2, p3:
        await generate_title(db, conv.id, user.id)
    run.assert_not_called()
    assert await _stored_title(db, conv.id, user.id) == "Mine"


@pytest.mark.asyncio
async def test_rename_during_title_generation_is_not_overwritten(db):
    """The race: the model call is in flight when the rename lands."""
    user, conv = await _titled_setup(db)
    frames: list[dict] = []

    async def frame_sender(frame: dict) -> None:
        frames.append(frame)

    async def fake_run(agent, prompt, **kwargs):
        async with _client(user) as client:
            resp = await client.patch(f"/api/conversations/{conv.id}", json={"title": "Mine"})
            assert resp.status_code == 200
        result = MagicMock()
        result.output = "Generated Title"
        return result

    p1, p2, p3 = _agent_patches(fake_run)
    with p1, p2, p3:
        await generate_title(db, conv.id, user.id, frame_sender)
    assert await _stored_title(db, conv.id, user.id) == "Mine"
    assert frames == []
