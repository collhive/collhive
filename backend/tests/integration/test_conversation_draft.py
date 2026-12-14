"""Server-saved composer drafts (part 2): PUT/DELETE
/api/conversations/{id}/draft, the draft on GET /api/conversations/{id}, the
send that deletes it, and the cascade."""

import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import MAX_CONVERSATION_DRAFT_LENGTH
from backend.db.models.conversations import Conversation, ConversationDraft
from backend.db.models.identity import User
from backend.main import create_app
from backend.services import conversations as svc
from backend.services._conversations_crypto import decrypt_message_content
from backend.services._conversations_persistence import create_conversation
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
        display_name="Draft User",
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


async def _rows(db: AsyncSession, conv_id: uuid.UUID) -> list[ConversationDraft]:
    return list(
        (
            await db.execute(
                select(ConversationDraft)
                .where(ConversationDraft.conversation_id == conv_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_put_get_round_trip_and_overwrite(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        first = await client.get(f"/api/conversations/{conv.id}")
        assert first.json()["draft"] is None

        put = await client.put(f"/api/conversations/{conv.id}/draft", json={"text": "  hello  "})
        assert put.status_code == 200
        assert put.json()["text"] == "  hello  "
        assert put.json()["updated_at"]

        again = await client.put(f"/api/conversations/{conv.id}/draft", json={"text": "second"})
        assert again.json()["text"] == "second"

        got = await client.get(f"/api/conversations/{conv.id}")
        assert got.json()["draft"]["text"] == "second"
    assert len(await _rows(db, conv.id)) == 1


@pytest.mark.asyncio
async def test_draft_is_encrypted_at_rest(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        await client.put(f"/api/conversations/{conv.id}/draft", json={"text": "secret plans"})
    (row,) = await _rows(db, conv.id)
    assert b"secret plans" not in bytes(row.content)
    assert await decrypt_message_content(db, row.content, user.id) == "secret plans"


@pytest.mark.asyncio
async def test_delete_is_idempotent(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        await client.put(f"/api/conversations/{conv.id}/draft", json={"text": "x"})
        assert (await client.delete(f"/api/conversations/{conv.id}/draft")).status_code == 204
        assert (await client.delete(f"/api/conversations/{conv.id}/draft")).status_code == 204
        assert (await client.get(f"/api/conversations/{conv.id}")).json()["draft"] is None
    assert await _rows(db, conv.id) == []


@pytest.mark.asyncio
async def test_other_users_and_missing_conversations_are_404(db):
    owner = await _user(db)
    other = await _user(db)
    conv = await create_conversation(db, owner.id)
    async with _client(other) as client:
        assert (
            await client.put(f"/api/conversations/{conv.id}/draft", json={"text": "x"})
        ).status_code == 404
        assert (await client.delete(f"/api/conversations/{conv.id}/draft")).status_code == 404
        missing = uuid.uuid4()
        assert (
            await client.put(f"/api/conversations/{missing}/draft", json={"text": "x"})
        ).status_code == 404
    assert await _rows(db, conv.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"text": ""}, {"text": "  \n\t "}, {}])
async def test_blank_draft_is_refused(db, body):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        resp = await client.put(f"/api/conversations/{conv.id}/draft", json=body)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_over_length_draft_is_refused_and_the_limit_is_accepted(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    async with _client(user) as client:
        too_long = "a" * (MAX_CONVERSATION_DRAFT_LENGTH + 1)
        assert (
            await client.put(f"/api/conversations/{conv.id}/draft", json={"text": too_long})
        ).status_code == 422
        ok = "a" * MAX_CONVERSATION_DRAFT_LENGTH
        assert (
            await client.put(f"/api/conversations/{conv.id}/draft", json={"text": ok})
        ).status_code == 200


@pytest.mark.asyncio
async def test_deleting_the_conversation_removes_the_draft(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await svc.save_draft(user.id, conv.id, "bye")
    conv_id = conv.id
    await db.execute(delete(Conversation).where(Conversation.id == conv_id))
    await db.flush()
    n = (
        await db.execute(
            text("SELECT count(*) FROM conversation_drafts WHERE conversation_id = :c"),
            {"c": conv_id},
        )
    ).scalar_one()
    assert n == 0


@pytest.mark.asyncio
async def test_service_delete_and_delete_all_cascade(db):
    user = await _user(db)
    a = await create_conversation(db, user.id)
    b = await create_conversation(db, user.id)
    await svc.save_draft(user.id, a.id, "a")
    await svc.save_draft(user.id, b.id, "b")
    await svc.delete_conversation(user.id, a.id)
    assert await _rows(db, a.id) == []
    await svc.delete_all_conversations(user.id)
    assert await _rows(db, b.id) == []


@pytest.mark.asyncio
async def test_a_draft_body_is_never_request_logged(db, caplog, monkeypatch):
    """LOG_REQUEST_BODIES=true must not write the unsent text of a rejected PUT."""
    import logging

    from backend.constants import MAX_CONVERSATION_DRAFT_LENGTH

    monkeypatch.setenv("LOG_REQUEST_BODIES", "true")
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    secret = "SECRET-DRAFT-" + "x" * MAX_CONVERSATION_DRAFT_LENGTH
    with caplog.at_level(logging.DEBUG):
        async with _client(user) as client:
            resp = await client.put(f"/api/conversations/{conv.id}/draft", json={"text": secret})
    assert resp.status_code == 422
    assert any("redacted — user-content route" in r.getMessage() for r in caplog.records)
    for record in caplog.records:
        assert "SECRET-DRAFT" not in record.getMessage()
        for value in vars(record).values():
            if isinstance(value, str):
                assert "SECRET-DRAFT" not in value
