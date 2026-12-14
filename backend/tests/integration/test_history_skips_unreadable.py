"""One undecryptable message must not stop a conversation: the
history load skips it, keeps the cap, the run boundary and the newest-first
walk, names it (ids and sequences, never content) in a WARNING and in the
``history_fit`` payload."""

from __future__ import annotations

import logging
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents._history import HistoryFit
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.services._conversations_crypto import encrypt_message_content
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
LOGGER = "backend.services._conversations_persistence"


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


async def _seed(db, conv, n: int, size: int = 400, **kw) -> list[Message]:
    msgs = []
    for i in range(n):
        text = f"{i:03d}".ljust(size, "x")
        persist = persist_user_message if i % 2 == 0 else persist_assistant_message
        msgs.append(await persist(db, conv, text, **kw))
    return msgs


async def _damage(db, msg: Message) -> None:
    """Re-encrypt *msg* under a stranger's key: pgcrypto cannot open it as its owner."""
    stranger = await _user(db)
    msg.content = await encrypt_message_content(db, "SECRET-PLAINTEXT", stranger.id)
    await db.flush()


def _firsts(history) -> list[str]:
    return [h["content"][:3] for h in history]


@pytest.mark.asyncio
async def test_one_unreadable_row_in_the_middle_is_skipped(db, caplog):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 10, size=40)
    await _damage(db, msgs[4])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        history = await load_history_for_llm(db, conv.id, user.id)
    assert _firsts(history) == [f"{i:03d}" for i in range(10) if i != 4]
    assert history.sequences == [m.sequence for i, m in enumerate(msgs) if i != 4]
    assert history.skipped_unreadable == [msgs[4].sequence]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and r.name == LOGGER]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert str(conv.id) in text and str(msgs[4].id) in text and str(msgs[4].sequence) in text
    assert "SECRET-PLAINTEXT" not in text


@pytest.mark.asyncio
async def test_the_session_stays_usable_after_a_skip(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 4, size=40)
    await _damage(db, msgs[1])
    await load_history_for_llm(db, conv.id, user.id)
    await persist_user_message(db, conv, "next turn")  # no aborted transaction
    assert len(await load_history_for_llm(db, conv.id, user.id)) == 4


@pytest.mark.asyncio
async def test_an_unreadable_newest_message_is_skipped(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 5, size=40)
    await _damage(db, msgs[4])
    history = await load_history_for_llm(db, conv.id, user.id)
    assert _firsts(history) == ["000", "001", "002", "003"]
    assert history.skipped_unreadable == [msgs[4].sequence]


@pytest.mark.asyncio
async def test_every_row_unreadable_gives_an_empty_history(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 6, size=40)
    for m in msgs:
        await _damage(db, m)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert list(history) == [] and history.sequences == []
    assert history.skipped_unreadable == sorted(m.sequence for m in msgs)


@pytest.mark.asyncio
async def test_a_skipped_row_does_not_count_toward_the_cap(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _cap(db, 1000)  # 100 tokens each: ten messages
    msgs = await _seed(db, conv, 40)
    await _damage(db, msgs[35])
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 10
    assert _firsts(history) == [f"{i:03d}" for i in range(29, 40) if i != 35]
    assert history.skipped_unreadable == [msgs[35].sequence]


@pytest.mark.asyncio
async def test_the_run_boundary_still_holds_with_a_skipped_row(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id, title="Digest")
    before = await _seed(db, conv, 6, size=40)
    await _damage(db, before[2])  # before the boundary: never even read
    run = await _mk_run(db, user)
    p = await persist_user_message(db, conv, "run prompt", automation_run_id=run)
    await persist_assistant_message(db, conv, "run result", automation_run_id=run)
    await persist_user_message(db, conv, "follow-up", automation_run_id=run)
    await _damage(db, await _by_seq(db, conv, p.sequence + 2))
    history = await load_history_for_llm(db, conv.id, user.id)
    assert [h["content"] for h in history] == ["run prompt", "run result"]
    assert history.skipped_unreadable == [p.sequence + 2]


async def _by_seq(db, conv, seq: int) -> Message:
    return (
        await db.execute(
            select(Message).where(Message.conversation_id == conv.id, Message.sequence == seq)
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_the_row_past_a_chunk_boundary_is_skipped(db, caplog):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 60, size=40)  # chunk is 50; the 51st newest is msgs[9]
    await _damage(db, msgs[9])
    history = await load_history_for_llm(db, conv.id, user.id)
    assert _firsts(history) == [f"{i:03d}" for i in range(60) if i != 9]
    assert history.skipped_unreadable == [msgs[9].sequence]


@pytest.mark.asyncio
async def test_a_small_chunk_walk_skips_without_looping_or_stopping_early(db, monkeypatch):
    monkeypatch.setattr("backend.services._conversations_persistence.HISTORY_LOAD_CHUNK", 3)
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 13, size=40)
    for i in (12, 11, 10, 6, 0):  # a whole chunk unreadable, one mid-chunk, the oldest
        await _damage(db, msgs[i])
    # A walk that stops advancing would read the same chunk forever (and hang the
    # suite): count the chunk reads and fail fast beyond what 13 rows can need
    # (13 rows / chunks of 3 = 5, plus the empty-page stop).
    from backend.services import _conversations_persistence as persistence

    reads = 0
    real = persistence._read_history_chunk

    async def counting(*args, **kwargs):
        nonlocal reads
        reads += 1
        assert reads <= 8, "the history walk is not advancing: the same chunk is read again"
        return await real(*args, **kwargs)

    monkeypatch.setattr(persistence, "_read_history_chunk", counting)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert reads <= 6
    assert _firsts(history) == [f"{i:03d}" for i in range(13) if i not in (12, 11, 10, 6, 0)]


@pytest.mark.asyncio
async def test_a_clean_load_decrypts_in_sql_and_reports_nothing(db, monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("the per-row path must not run when the chunk is readable")

    monkeypatch.setattr("backend.services._conversations_persistence.decrypt_message_content", boom)
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await _seed(db, conv, 6, size=40)
    history = await load_history_for_llm(db, conv.id, user.id)
    assert len(history) == 6 and history.skipped_unreadable == []
    _, info = HistoryFit(history, kind="persona_run").apply(_model(), agent_chars=0, input="hi")
    assert "skipped_unreadable" not in info


def _model():
    class _M:
        pass

    return _M()


@pytest.mark.asyncio
async def test_history_fit_carries_the_skipped_count_and_sequences(db, monkeypatch):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 8, size=40)
    await _damage(db, msgs[2])
    await _damage(db, msgs[5])
    history = await load_history_for_llm(db, conv.id, user.id)
    _, info = HistoryFit(history, kind="persona_run").apply(_model(), agent_chars=0, input="hi")
    assert info["skipped_unreadable"] == {
        "count": 2,
        "sequences": [msgs[2].sequence, msgs[5].sequence],
    }
    assert info["messages_available"] == 6
    assert "SECRET" not in repr(info)


@pytest.mark.asyncio
async def test_the_named_sequences_are_capped_but_the_count_is_whole(db, monkeypatch):
    monkeypatch.setattr("backend.agents._history.HISTORY_SKIPPED_REPORT_MAX", 2)
    monkeypatch.setattr("backend.services._conversations_persistence.HISTORY_SKIPPED_REPORT_MAX", 2)
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    msgs = await _seed(db, conv, 6, size=40)
    for m in msgs[:4]:
        await _damage(db, m)
    history = await load_history_for_llm(db, conv.id, user.id)
    _, info = HistoryFit(history, kind="persona_run").apply(_model(), agent_chars=0, input="hi")
    assert info["skipped_unreadable"]["count"] == 4
    assert len(info["skipped_unreadable"]["sequences"]) == 2
