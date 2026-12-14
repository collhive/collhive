"""The candidate history: bounded by ``system_config.history_max_tokens``
instead of a message count, the automation run boundary still the hard edge,
the chars-per-token ratio calibrated from the conversation's previous prompt."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import CHARS_PER_TOKEN, DEFAULT_HISTORY_MAX_TOKENS
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC, AuditStatus
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.services._conversations_persistence import (
    create_conversation,
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
)
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_automation_conversations import _mk_run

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
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="T",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _cap(db: AsyncSession, tokens: int) -> None:
    config = await db.get(SystemConfig, 1)
    config.history_max_tokens = tokens
    await db.flush()


async def _seed(db, conv, n: int, size: int = 400, **kw) -> None:
    """*n* messages of *size* characters, oldest first, content starting with the index."""
    for i in range(n):
        text = f"{i:03d}".ljust(size, "x")
        if i % 2 == 0:
            await persist_user_message(db, conv, text, **kw)
        else:
            await persist_assistant_message(db, conv, text, **kw)


async def _event(db, user, conv, token_usage, **extra) -> AuditEvent:
    event = AuditEvent(
        **extra,
        user_id=user.id,
        user_role="user",
        status=AuditStatus.SUCCESS,
        conversation_id=conv.id,
        token_usage=token_usage,
    )
    db.add(event)
    await db.flush()
    return event


async def _answered(db, user, conv, token_usage, size: int = 400) -> None:
    """The conversation's last answer, linked to its own audit row."""
    event = await _event(db, user, conv, token_usage)
    await persist_assistant_message(db, conv, "A".ljust(size, "x"), audit_event_id=event.id)


@pytest.mark.asyncio
async def test_the_default_cap_is_sixteen_thousand_tokens(db):
    config = await db.get(SystemConfig, 1)
    assert config.history_max_tokens == DEFAULT_HISTORY_MAX_TOKENS == 16000


@pytest.mark.asyncio
async def test_a_long_conversation_is_no_longer_cut_at_twenty_messages(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 60, size=40)  # 10 tokens each: 600 tokens, far under the cap
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 60
    assert history[0]["content"].startswith("000") and history[-1]["content"].startswith("059")


@pytest.mark.asyncio
async def test_the_candidate_is_bounded_by_the_cap_oldest_dropped(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 1000)
    await _seed(db, conv, 40)  # 100 tokens each
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 10
    assert history[-1]["content"].startswith("039") and history[0]["content"].startswith("030")


@pytest.mark.asyncio
async def test_a_raised_cap_keeps_more(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 2500)
    await _seed(db, conv, 40)
    assert len(await load_history_for_llm(db, conv.id, user.id)) == 25


@pytest.mark.asyncio
async def test_the_newest_message_is_kept_even_when_alone_it_exceeds_the_cap(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 50)
    await _seed(db, conv, 4, size=4000)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 1 and history[0]["content"].startswith("003")


@pytest.mark.asyncio
async def test_more_than_one_chunk_of_messages_is_walked(db, monkeypatch):
    monkeypatch.setattr("backend.services._conversations_persistence.HISTORY_LOAD_CHUNK", 7)
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 2000)
    await _seed(db, conv, 60)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 20
    assert [h["content"][:3] for h in history] == [f"{i:03d}" for i in range(40, 60)]


@pytest.mark.asyncio
async def test_before_sequence_still_stops_before_the_retried_message(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 6, size=40)
    from sqlalchemy import select

    from backend.db.models.conversations import Message

    seqs = (
        (
            await db.execute(
                select(Message.sequence)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.sequence)
            )
        )
        .scalars()
        .all()
    )
    history = await load_history_for_llm(db, conv.id, user.id, before_sequence=seqs[4])
    assert len(history) == 4


@pytest.mark.asyncio
async def test_the_automation_run_boundary_is_the_hard_edge_inside_the_candidate(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id, title="Digest")
    await _seed(db, conv, 30, size=40)  # plenty before the run
    run = await _mk_run(db, user)
    await persist_user_message(db, conv, "run prompt", automation_run_id=run)
    await persist_assistant_message(db, conv, "run result", automation_run_id=run)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert [h["content"] for h in history] == ["run prompt", "run result"]


@pytest.mark.asyncio
async def test_a_run_longer_than_the_cap_is_bounded_too(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id, title="Digest")
    await _cap(db, 500)
    run = await _mk_run(db, user)
    await _seed(db, conv, 20, automation_run_id=run)  # 100 tokens each
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 5 and history[-1]["content"].startswith("019")


# -- calibration from the previous prompt -------------------------------------------


@pytest.mark.asyncio
async def test_a_first_prompt_uses_the_default_ratio(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 2, size=40)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.chars_per_token == CHARS_PER_TOKEN and history.ratio_measured is False


@pytest.mark.asyncio
async def test_a_measured_ratio_from_the_previous_prompt_is_used_and_changes_the_cap(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 1000)
    await _seed(db, conv, 39)  # 400 chars each
    await _answered(
        db,
        user,
        conv,
        {
            "input_tokens": 500,
            "calls": [{"input_tokens": 500, "requests": 1, "input_chars": 1000}],
        },
    )
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.chars_per_token == pytest.approx(2.0) and history.ratio_measured is True
    assert len(history) == 5  # 200 tokens each at 2 chars/token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "usage",
    [
        None,
        {"input_tokens": 500},
        {"input_tokens": 500, "calls": [{"input_tokens": 500, "requests": 1}]},
        {"calls": [{"input_tokens": 0, "requests": 1, "input_chars": 900}]},
        {
            "calls": [
                {
                    "input_tokens": 100,
                    "requests": 1,
                    "input_chars": 900,
                    "carried_attachments": True,
                }
            ]
        },
    ],
)
async def test_no_usable_measurement_falls_back_to_the_default(db, usage):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 1, size=40)
    await _answered(db, user, conv, usage, size=40)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.chars_per_token == CHARS_PER_TOKEN and history.ratio_measured is False


_MEASURED = {"calls": [{"input_tokens": 500, "requests": 1, "input_chars": 1000}]}


@pytest.mark.asyncio
async def test_the_ratio_comes_from_the_last_answers_own_audit_row_not_a_newer_one(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 3, size=40)
    await _answered(db, user, conv, _MEASURED, size=40)  # ratio 2.0
    # A newer row of the same conversation that no answer points to (an
    # automation's, a concurrent turn's): it must not be read.
    await _event(
        db,
        user,
        conv,
        {"calls": [{"input_tokens": 100, "requests": 1, "input_chars": 800}]},
        timestamp=datetime.now(UTC) + timedelta(hours=1),
    )
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.chars_per_token == pytest.approx(2.0) and history.ratio_measured is True


@pytest.mark.asyncio
async def test_an_answer_with_no_audit_row_falls_back_to_the_default(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 4, size=40)  # no answer carries an audit_event_id
    await _event(db, user, conv, _MEASURED)  # a conversation row nothing points to
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.chars_per_token == CHARS_PER_TOKEN and history.ratio_measured is False


# -- the load is bulk: one decrypting round trip per chunk, and it stops early ------


@pytest.mark.asyncio
async def test_the_load_decrypts_in_sql_one_round_trip_per_chunk_and_stops_at_the_cap(
    db, monkeypatch
):
    from sqlalchemy import event

    monkeypatch.setattr("backend.services._conversations_persistence.HISTORY_LOAD_CHUNK", 5)
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 1000)
    await _seed(db, conv, 60)  # 100 tokens each: the cap holds the newest 10

    per_message = []

    async def counting(*args, **kwargs):
        per_message.append(1)
        raise AssertionError("the loader must not decrypt message by message")

    monkeypatch.setattr(
        "backend.services._conversations_persistence.decrypt_message_content", counting
    )
    statements: list[str] = []

    def record(conn, cursor, statement, *rest):
        if "FROM messages" in statement and "pgp_sym_decrypt" in statement:
            statements.append(statement)

    connection = db.bind.sync_connection
    event.listen(connection, "before_cursor_execute", record)
    try:
        history = await load_history_for_llm(db, conv.id, user.id)
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert [h["content"][:3] for h in history] == [f"{i:03d}" for i in range(50, 60)]
    assert per_message == []
    # 10 messages fill the cap exactly, the walk stops after the chunk that
    # EXCEEDS it (3 chunks of 5). Without the early stop it would read all
    # 12 chunks of the 60 messages.
    assert len(statements) == 3
