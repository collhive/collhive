"""A clean reload and a clean sidebar page decrypt in one batch: the
number of statements must not grow with the number of messages, titles or
attachments - the N+1 the per-row savepoints introduced."""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import ConversationDraft
from backend.db.models.identity import User
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.services.conversations import get_conversation_detail, list_conversations
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
PNG = b"\x89PNG\r\n\x1a\n"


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


async def _user(db):
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="T",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _count(db, call) -> tuple[int, int]:
    """(statements other than pgcrypto reads, pgcrypto reads) one *call* runs."""
    statements: list[str] = []
    sync_engine = (
        db.get_bind().sync_engine if hasattr(db.get_bind(), "sync_engine") else db.get_bind()
    )

    def on_execute(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", on_execute)
    try:
        await call()
    finally:
        event.remove(sync_engine, "before_cursor_execute", on_execute)
    decrypts = sum(1 for s in statements if "pgp_sym_decrypt" in s)
    return len(statements) - decrypts, decrypts


async def _world(db, user, messages: int, attachments: int):
    conv = await create_conversation(db, user.id, title="A title")
    last = None
    for i in range(messages):
        persist = persist_user_message if i % 2 == 0 else persist_assistant_message
        last = await persist(db, conv, f"message {i}")
    for _ in range(attachments):
        await persist_message_attachments(db, last, [(PNG, "image/png")], user.id)
    last.suggested_prompt = await encrypt_message_content(db, "next?", user.id)
    db.add(
        ConversationDraft(
            conversation_id=conv.id,
            user_id=user.id,
            content=await encrypt_message_content(db, "draft", user.id),
        )
    )
    await db.flush()
    return conv


@pytest.mark.asyncio
async def test_a_clean_reload_costs_the_same_however_long_the_conversation(db):
    user = await _user(db)
    small = await _world(db, user, 4, 1)
    big = await _world(db, user, 40, 6)
    few = await _count(db, lambda: get_conversation_detail(user.id, small.id))
    many = await _count(db, lambda: get_conversation_detail(user.id, big.id))
    print("RELOAD statements (non-decrypt, decrypt):", few, many)
    # The savepoint pair of each batch is the only addition to what master ran.
    assert many[0] == few[0], (few, many)
    assert many[1] <= few[1] + 2, (few, many)
    # master ran 9 statements besides the decrypts; each batch adds its savepoint pair
    # (the messages/title/draft batch and the attachment batch), and the Answer check adds two
    # reads (which personas have a check list, the stored checks); the rest of its work runs
    # only when a persona has a list.
    assert many[0] <= 9 + 4 + 2, many


@pytest.mark.asyncio
async def test_a_clean_sidebar_page_costs_the_same_however_many_titles(db):
    user = await _user(db)
    for _ in range(3):
        await _world(db, user, 2, 0)
    few = await _count(db, lambda: list_conversations(user.id, limit=50))
    for _ in range(12):
        await _world(db, user, 2, 0)
    many = await _count(db, lambda: list_conversations(user.id, limit=50))
    print("LIST statements (non-decrypt, decrypt):", few, many)
    assert many[0] == few[0], (few, many)
    assert many[1] <= few[1] + 2, (few, many)
    assert many[0] <= 4 + 2, many  # master 4, plus the batch's savepoint pair
