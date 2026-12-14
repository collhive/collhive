"""The places a damaged stored value
failed a whole read - Continue of an unreadable cut-off answer, the Admin
Assistant view, the rolling summary and paused checkpoint reads (each must leave
the caller's transaction usable), and ↻ Retry not offered on an unreadable prompt."""

from __future__ import annotations

import logging
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.constants import CONTINUE_NOT_ALLOWED_DETAIL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.services import paused_turns
from backend.services._admin_chat_persistence import (
    get_or_create_admin_conversation,
    persist_admin_assistant_message,
    persist_admin_user_message,
)
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import (
    ContinueNotAllowed,
    create_conversation,
    load_continue_target,
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
)
from backend.services.admin_chat import get_conversation_with_messages
from backend.services.conversations import get_conversation_detail
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_cut_off_answer_chat import (
    REST,
    _Continue,
    _continue,
    _cut_off_conversation,
)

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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="T",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _foreign(db, text: str = "SECRET-PLAINTEXT") -> bytes:
    return await encrypt_message_content(db, text, (await _user(db)).id)


# --- Continue of a cut-off answer that cannot be read -------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")
async def test_continue_of_an_unreadable_cut_off_answer_is_a_clean_refusal(session_factory, caplog):
    user, conv, _ws, msgs = await _cut_off_conversation(session_factory)
    answer = msgs[1]
    async with session_factory() as s:
        stranger = User(
            email=f"s-{uuid.uuid4()}@test.com",
            display_name="S",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(stranger)
        await s.flush()
        blob = await encrypt_message_content(s, "SECRET-PLAINTEXT", stranger.id)
        await s.execute(update(Message).where(Message.id == answer.id).values(content=blob))
        await s.commit()
    script = _Continue((REST, None))
    with caplog.at_level(logging.WARNING):
        ws = await _continue(session_factory, user, conv.id, answer.id, script)
    [error] = ws.frames_of_type("error")
    assert (error["code"], error["detail"]) == ("continue_not_allowed", CONTINUE_NOT_ALLOWED_DETAIL)
    assert script.calls == [] and ws.frames_of_type("response") == []
    assert any(str(answer.id) in r.getMessage() for r in caplog.records)
    assert not any("SECRET-PLAINTEXT" in r.getMessage() for r in caplog.records)
    async with session_factory() as s:
        with pytest.raises(ContinueNotAllowed, match="can't be read"):
            await load_continue_target(s, conv.id, user.id, answer.id)


# --- The Admin Assistant view ------------------------------------------


@pytest.mark.asyncio
async def test_one_bad_admin_chat_row_marks_only_itself(db):
    user = await _user(db)
    conv = await get_or_create_admin_conversation(db, user.id)
    await persist_admin_user_message(db, conv, "first")
    bad = await persist_admin_assistant_message(db, conv, "will be damaged")
    await persist_admin_user_message(db, conv, "third")
    await persist_admin_assistant_message(db, conv, "fourth")
    bad.content = await _foreign(db)
    await db.flush()
    out = await get_conversation_with_messages(user.id)
    assert [m.content for m in out.messages] == [
        "first",
        "[decryption error]",
        "third",
        "fourth",
    ]


# --- Reads that must leave the transaction usable ----------------------


@pytest.mark.asyncio
async def test_an_unreadable_summary_does_not_abort_the_history_load(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    config = await db.get(SystemConfig, 1)
    config.history_max_tokens = 1000  # ~100 tokens a message: older ones are left out
    for i in range(40):
        text = f"{i:03d}".ljust(400, "x")
        await (persist_user_message if i % 2 == 0 else persist_assistant_message)(db, conv, text)
    conv.rolling_summary = await _foreign(db)
    conv.summary_through_sequence = 3
    await db.flush()
    history = await load_history_for_llm(db, conv.id, user.id)
    # The summary read as none, and the query after it (the newest older message)
    # still ran on the same session.
    assert history.summary is not None and history.summary.text is None
    assert history.older_max_sequence == history.sequences[0] - 1


@pytest.mark.asyncio
async def test_an_unreadable_paused_checkpoint_does_not_abort_the_transaction(db):
    user = await _user(db)
    state = await paused_turns._read_state(db, user.id, await _foreign(db))
    assert state is None
    assert (await db.execute(select(1))).scalar_one() == 1


# --- No ↻ Retry on a prompt that cannot be read ----------------------------


@pytest.mark.asyncio
async def test_retry_is_not_offered_on_an_unreadable_prompt(db):
    user = await _user(db)
    readable = await create_conversation(db, user.id)
    await persist_user_message(db, readable, "hello")
    control = await get_conversation_detail(user.id, readable.id)
    assert control.messages[-1].retry is not None

    damaged = await create_conversation(db, user.id)
    prompt = await persist_user_message(db, damaged, "will be damaged")
    prompt.content = await _foreign(db)
    await db.flush()
    detail = await get_conversation_detail(user.id, damaged.id)
    assert detail.messages[-1].unreadable is True
    assert detail.messages[-1].retry is None
