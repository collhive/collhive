"""Integration tests for the retention reaper.

Target: ``backend.services._conversations_persistence.reap_expired_conversations(db) -> int``
(moved from ``backend.conversations.reaper``; the loop that calls
it, ``backend.conversations.reaper.run_conversation_reaper_loop``, is
untested here — it is a thin ``while True: sleep; call`` wrapper with no
branching of its own, covered by the same characterization this file already
provides for the query it calls).

NOTE on the singleton table: the reaper reads ``conversation_retention_days``
from ``tenant_config`` (migration ``0025_tenant_conversation_retention``,
``backend/db/models/tenant.py``), **not** ``system_config`` —
``system_config`` is a different singleton table
(``CHECK (id = 1)``, platform/version state) that doesn't carry this column.
``tenant_config`` has no ``CHECK(id=1)`` — it's a UUID-keyed table that is a
singleton only by seeding convention (the app always queries
``select(TenantConfig).limit(1)``) — so tests upsert the one row the same way
``test_frontend_url.py`` does, never INSERT a second row.

Covers:
  1. NULL ``conversation_retention_days`` (existing row) -> no-op, returns 0,
     even a very old conversation survives.
  2. No ``tenant_config`` row at all -> no-op, returns 0 (the other half of
     the reaper's guard clause).
  3. An expired conversation is deleted AND its ``messages`` rows are gone
     (the FK ``ON DELETE CASCADE`` — asserted by querying messages directly,
     not by trusting the ORM cascade).
  4. A recent conversation (within the window) survives.
  5. Deterministic boundary: a mix of clearly-old and clearly-new
     conversations — only the old ones are removed, and the return value
     equals the exact number actually deleted.

The harness mirrors ``test_branch_from_run.py`` / ``test_automation_conversations.py``
(session-scoped migrated schema + per-test rolled-back transactional session).
Ages are simulated by setting ``Conversation.last_message_at`` directly —
no sleeping.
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
from backend.db.models.conversations import Conversation, Message
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_user_message,
    reap_expired_conversations,
)
from backend.tests.integration.conftest import _current_test_session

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


async def _make_role_user(db: AsyncSession) -> User:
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


async def _set_retention(db: AsyncSession, days: int | None) -> TenantConfig:
    """Upsert the singleton tenant_config row — never INSERT a second one."""
    result = await db.execute(select(TenantConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(
            tenant_name="Test",
            app_display_name="Test",
            conversation_retention_days=days,
        )
        db.add(cfg)
    else:
        cfg.conversation_retention_days = days
    await db.flush()
    return cfg


async def _make_conversation_with_age(
    db: AsyncSession, user: User, *, days_old: float, with_two_messages: bool = False
) -> Conversation:
    """A conversation whose last_message_at is set directly to simulate age."""
    conv = await create_conversation(db, user.id, title=f"Conversation {uuid.uuid4()}")
    await persist_user_message(db, conv, "hello")
    if with_two_messages:
        await persist_assistant_message(db, conv, "hi there")
    conv.last_message_at = datetime.now(UTC) - timedelta(days=days_old)
    await db.flush()
    return conv


async def _conversation_row_exists(db: AsyncSession, conversation_id) -> bool:
    rows = (
        (await db.execute(select(Conversation).where(Conversation.id == conversation_id)))
        .scalars()
        .all()
    )
    return len(rows) == 1


async def _message_rows(db: AsyncSession, conversation_id) -> list[Message]:
    return (
        (await db.execute(select(Message).where(Message.conversation_id == conversation_id)))
        .scalars()
        .all()
    )


# ===========================================================================
# 1. NULL retention -> no-op
# ===========================================================================


@pytest.mark.asyncio
async def test_null_retention_is_noop_returns_zero_and_deletes_nothing(db):
    user = await _make_role_user(db)
    await _set_retention(db, None)
    # Deliberately absurdly old — if the guard clause were broken this would
    # be the first thing deleted.
    conv = await _make_conversation_with_age(db, user, days_old=99999)

    deleted = await reap_expired_conversations(db)

    assert deleted == 0
    assert await _conversation_row_exists(db, conv.id)


# ===========================================================================
# 2. No tenant_config row at all -> no-op (the other half of the guard)
# ===========================================================================


@pytest.mark.asyncio
async def test_no_tenant_config_row_is_noop_returns_zero(db):
    # Do NOT create a tenant_config row.
    user = await _make_role_user(db)
    conv = await _make_conversation_with_age(db, user, days_old=99999)

    result = await db.execute(select(TenantConfig).limit(1))
    assert result.scalar_one_or_none() is None, "test setup assumption: no tenant_config row"

    deleted = await reap_expired_conversations(db)

    assert deleted == 0
    assert await _conversation_row_exists(db, conv.id)


# ===========================================================================
# 3. Expired conversation deleted AND messages cascade-delete
# ===========================================================================


@pytest.mark.asyncio
async def test_expired_conversation_deleted_and_messages_cascade(db):
    user = await _make_role_user(db)
    await _set_retention(db, 30)
    conv = await _make_conversation_with_age(db, user, days_old=40, with_two_messages=True)

    # Sanity: messages exist before the reaper runs.
    before = await _message_rows(db, conv.id)
    assert len(before) == 2

    deleted = await reap_expired_conversations(db)

    assert deleted == 1
    assert not await _conversation_row_exists(db, conv.id)

    after = await _message_rows(db, conv.id)
    assert after == [], (
        "messages must cascade-delete with their conversation (FK ON DELETE CASCADE)"
    )


# ===========================================================================
# 4. Recent conversation survives
# ===========================================================================


@pytest.mark.asyncio
async def test_recent_conversation_survives(db):
    user = await _make_role_user(db)
    await _set_retention(db, 30)
    conv = await _make_conversation_with_age(db, user, days_old=5)

    deleted = await reap_expired_conversations(db)

    assert deleted == 0
    assert await _conversation_row_exists(db, conv.id)
    assert await _message_rows(db, conv.id) != []


# ===========================================================================
# 5. Deterministic boundary + exact return-value count
# ===========================================================================


@pytest.mark.asyncio
async def test_reap_deletes_only_clearly_expired_and_returns_exact_count(db):
    user = await _make_role_user(db)
    await _set_retention(db, 14)

    # Clearly older than the 14-day window.
    old_1 = await _make_conversation_with_age(db, user, days_old=30)
    old_2 = await _make_conversation_with_age(db, user, days_old=100)
    # Clearly within the window.
    recent_1 = await _make_conversation_with_age(db, user, days_old=1)
    recent_2 = await _make_conversation_with_age(db, user, days_old=13)

    deleted = await reap_expired_conversations(db)

    assert deleted == 2

    remaining_ids = set(
        (await db.execute(select(Conversation.id).where(Conversation.user_id == user.id)))
        .scalars()
        .all()
    )
    assert remaining_ids == {recent_1.id, recent_2.id}
    assert old_1.id not in remaining_ids
    assert old_2.id not in remaining_ids
