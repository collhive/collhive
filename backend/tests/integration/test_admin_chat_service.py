"""Integration tests for the admin-chat SERVICE layer.

Proves the extraction in ``backend/services/admin_chat.py`` is directly
callable and HTTP-agnostic: each function opens its own session (the seam)
and callers pass domain values only. Mirrors ``test_audit_service.py``'s
fixture pattern.

  1. Round-trip: persist_user_message + persist_assistant_message →
     get_conversation_with_messages returns both, decrypted, in sequence
     order, with the assistant metadata (agent_actions / trace_events)
     intact — and the stored ``content`` column is genuinely ciphertext
     (asserted directly on the row; exactly the check the service interface
     must not expose).
  2. load_history_for_llm returns the prior turns as {role, content} dicts
     (and creates the conversation on first call — returning []).
  3. reset_conversation replaces the conversation: new id, no messages —
     and get_conversation_with_messages agrees.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.admin_chat import AdminChatMessage
from backend.db.models.identity import User
from backend.services.admin_chat import (
    get_conversation_with_messages,
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
    reset_conversation,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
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


async def _make_admin(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Chat Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


# ---------------------------------------------------------------------------
# 1. Round-trip with encryption-at-rest assertion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_persist_and_read_round_trip_content_encrypted_at_rest(db):
    admin = await _make_admin(db)

    await persist_user_message(admin.id, "how many skills exist?")
    await persist_assistant_message(
        admin.id,
        "There are 4 skills.",
        agent_actions=[{"action_type": "navigate_to", "route": "/admin/skills"}],
        trace_events=[{"event_type": "tool_result", "sequence": 0}],
    )

    conv = await get_conversation_with_messages(admin.id)
    assert len(conv.messages) == 2
    first, second = conv.messages
    assert (first.sequence, first.role, first.content) == (0, "user", "how many skills exist?")
    assert (second.sequence, second.role, second.content) == (
        1,
        "assistant",
        "There are 4 skills.",
    )
    assert second.agent_actions == [{"action_type": "navigate_to", "route": "/admin/skills"}]
    assert second.trace_events == [{"event_type": "tool_result", "sequence": 0}]

    # Encryption-at-rest: the stored column must NOT contain the plaintext.
    rows = (
        (
            await db.execute(
                select(AdminChatMessage).where(AdminChatMessage.conversation_id == conv.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 2
    for row in rows:
        assert b"skills" not in row.content, "admin chat content stored as plaintext"


# ---------------------------------------------------------------------------
# 2. load_history_for_llm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_history_for_llm_returns_prior_turns_and_creates_conversation(db):
    admin = await _make_admin(db)

    # First call: no conversation yet — created, empty history.
    assert await load_history_for_llm(admin.id) == []
    conv = await get_conversation_with_messages(admin.id)
    assert conv.messages == []

    await persist_user_message(admin.id, "first question")
    await persist_assistant_message(admin.id, "first answer")

    history = await load_history_for_llm(admin.id)
    assert history == [
        {"role": "user", "content": "first question"},
        {"role": "assistant", "content": "first answer"},
    ]


# ---------------------------------------------------------------------------
# 3. reset_conversation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reset_conversation_starts_fresh(db):
    admin = await _make_admin(db)
    await persist_user_message(admin.id, "wipe me")
    old = await get_conversation_with_messages(admin.id)
    assert len(old.messages) == 1

    fresh = await reset_conversation(admin.id)
    assert fresh.id != old.id
    assert fresh.messages == []
    assert fresh.created_at is not None
    assert isinstance(fresh.created_at, datetime)
    assert fresh.created_at >= datetime.now(UTC) - timedelta(minutes=5)

    after = await get_conversation_with_messages(admin.id)
    assert after.id == fresh.id
    assert after.messages == []
