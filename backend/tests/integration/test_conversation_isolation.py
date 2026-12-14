"""Integration tests for the cross-user isolation
contract (the stated ARCHITECTURE security invariant: "No API path returns
another user's plaintext messages").

Covers:
  1. GET /api/conversations/{A's id} as user B -> 404
     (``load_conversation_owned_by`` / the inline ownership check in
     ``get_conversation``).
  2. DELETE /api/conversations/{A's id} as B -> 404, A's conversation survives.
  3. PATCH /api/conversations/{A's id} as B -> 404, A's conversation unchanged.
  4. GET /api/conversations as B returns only B's own conversations, never A's.
  5. The admin summary endpoint — ``GET /api/admin/conversations/users/{user_id}/summary``
     (``backend/api/admin/conversations.py``) — returns metadata only (counts +
     timestamps); no decrypted title/content ever appears in the response.
     NOTE: there is no unscoped admin conversations-listing endpoint
     ("GET /api/admin/conversations") in the codebase;
     ``backend/api/admin/conversations.py`` has exactly one route, the
     per-user summary above.
  6. (nice-to-have, crypto-helper layer) user A's derived per-user DEK cannot
     decrypt user B's ciphertext — mirrors the existing
     ``test_attachment_different_user_dek_cannot_decrypt`` pattern in
     ``test_image_support.py``, applied to message content instead of
     attachment bytes.

The harness mirrors ``test_branch_from_run.py`` / ``test_automation_conversations.py``
(session-scoped migrated schema + per-test rolled-back transactional session).
``get_db`` resolves to the test DB globally via the session
published by the ``db`` fixture (``_current_test_session``) — no per-test
``get_db`` override is needed; only auth (``get_current_user`` /
``get_admin_user``) is overridden, as in other other test files.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.main import create_app
from backend.services._conversations_crypto import decrypt_message_content, encrypt_message_content
from backend.services._conversations_persistence import create_conversation, persist_user_message
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional session — rolled back after each test.
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_role_user(db: AsyncSession, *, is_admin: bool = False) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="admin" if is_admin else "user",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User, *, admin: User | None = None):
    """Build a test app with overridden auth. No get_db override needed
    (the global conftest override joins the `db` fixture's
    session via `_current_test_session`)."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    if admin is not None:

        async def override_admin():
            return make_actor(admin)

        app.dependency_overrides[get_admin_user] = override_admin
    return app


# ===========================================================================
# 1. GET another user's conversation -> 404
# ===========================================================================


@pytest.mark.asyncio
async def test_get_other_users_conversation_404s(db):
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    conv = await create_conversation(db, user_a.id, title="A's private conversation")
    await persist_user_message(db, conv, "Secret content only A should ever see")

    app = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/conversations/{conv.id}")

    assert resp.status_code == 404
    assert "Secret content" not in resp.text


# ===========================================================================
# 2. DELETE another user's conversation -> 404, survives
# ===========================================================================


@pytest.mark.asyncio
async def test_delete_other_users_conversation_404s_and_survives(db):
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    conv = await create_conversation(db, user_a.id, title="A's conversation")

    app = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/conversations/{conv.id}")

    assert resp.status_code == 404

    survivor = (
        await db.execute(select(Conversation).where(Conversation.id == conv.id))
    ).scalar_one_or_none()
    assert survivor is not None, "user B's DELETE must not remove user A's conversation"


# ===========================================================================
# 3. PATCH another user's conversation -> 404, unchanged
# ===========================================================================


@pytest.mark.asyncio
async def test_patch_other_users_conversation_404s_and_unchanged(db):
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    conv = await create_conversation(db, user_a.id, title="A's conversation")
    assert conv.pinned is False

    app = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(f"/api/conversations/{conv.id}", json={"pinned": True})

    assert resp.status_code == 404

    survivor = (
        await db.execute(select(Conversation).where(Conversation.id == conv.id))
    ).scalar_one()
    assert survivor.pinned is False, "user B's PATCH must not mutate user A's conversation"


# ===========================================================================
# 4. LIST returns only the caller's own conversations
# ===========================================================================


@pytest.mark.asyncio
async def test_list_conversations_returns_only_callers_own(db):
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    conv_a = await create_conversation(db, user_a.id, title="A's conversation")
    conv_b1 = await create_conversation(db, user_b.id, title="B's conversation 1")
    conv_b2 = await create_conversation(db, user_b.id, title="B's conversation 2")

    app = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/conversations")

    assert resp.status_code == 200
    ids = {c["id"] for c in resp.json()}
    assert ids == {str(conv_b1.id), str(conv_b2.id)}
    assert str(conv_a.id) not in ids


# ===========================================================================
# 4b. Delete-all is scoped to the caller
# ===========================================================================


@pytest.mark.asyncio
async def test_delete_all_deletes_only_the_callers_conversations(db):
    """DELETE /api/conversations must not touch anyone else's rows.

    This endpoint previously had ZERO coverage.
    It is the one conversations operation whose entire safety is a single
    ``WHERE user_id = :id`` predicate on a Core bulk DELETE — and the failure
    mode of dropping that predicate is deleting every user's conversations in
    the deployment. Nothing in CI would have caught it.
    """
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    conv_a = await create_conversation(db, user_a.id, title="A's conversation")
    await create_conversation(db, user_b.id, title="B's conversation 1")
    await create_conversation(db, user_b.id, title="B's conversation 2")

    app = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete("/api/conversations")

    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted_count"] == 2, "must report only the caller's own"

    surviving = (
        (await db.execute(select(Conversation).where(Conversation.user_id == user_a.id)))
        .scalars()
        .all()
    )
    assert [c.id for c in surviving] == [conv_a.id], "another user's conversation was deleted"

    gone = (
        (await db.execute(select(Conversation).where(Conversation.user_id == user_b.id)))
        .scalars()
        .all()
    )
    assert gone == [], "the caller's own conversations should be gone"


# ===========================================================================
# 5. Admin summary endpoint: metadata only, no plaintext leakage
# ===========================================================================


@pytest.mark.asyncio
async def test_admin_summary_is_metadata_only_no_plaintext_leak(db):
    user = await _make_role_user(db)
    admin_user = await _make_role_user(db, is_admin=True)

    secret_title = "TOP-SECRET-TITLE-q3-layoffs-plan"
    secret_content = "TOP-SECRET-BODY-merger-with-acme-corp"
    conv = await create_conversation(db, user.id, title=secret_title)
    await persist_user_message(db, conv, secret_content)

    app = _make_app(admin_user, admin=admin_user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/conversations/users/{user.id}/summary")

    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Contract: exactly the metadata fields, nothing content-shaped.
    assert set(body.keys()) == {
        "total_conversations",
        "total_messages",
        "oldest_at",
        "newest_at",
    }
    assert body["total_conversations"] == 1
    assert body["total_messages"] == 1
    assert body["oldest_at"] is not None
    assert body["newest_at"] is not None

    # No plaintext anywhere in the raw response body.
    assert secret_title not in resp.text
    assert secret_content not in resp.text


# ===========================================================================
# 6. (nice-to-have) crypto-helper layer: cross-user DEK cannot decrypt
# ===========================================================================


@pytest.mark.asyncio
async def test_user_a_dek_cannot_decrypt_user_bs_message_content(db):
    """Ciphertext encrypted under user B's DEK cannot be decrypted with user
    A's DEK — mirrors test_image_support.py's attachment-layer equivalent.
    Not awkward at the API layer either way, but asserting directly at the
    crypto helper is the most precise place to pin this invariant."""
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)

    ciphertext = await encrypt_message_content(db, "B's private message content", user_b.id)

    # pgp_sym_decrypt raises on a wrong passphrase — SQLAlchemy wraps it as DBAPIError.
    with pytest.raises(DBAPIError):
        await decrypt_message_content(db, ciphertext, user_a.id)
