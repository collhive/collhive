"""One undecryptable stored value must not stop a conversation.

Reload (``get_conversation_detail``): an unreadable message comes back flagged
``unreadable`` with empty content; an unreadable title, suggested prompt, draft,
attachment or ``user_choices`` falls back instead of failing the load. Retry,
Continue, a queued turn and a paused turn whose prompt cannot be read are
refused cleanly (``RetryNotAllowed`` / the clean error frame), never a raw
database error."""

from __future__ import annotations

import logging
import os
import uuid
from unittest.mock import MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.constants import RESUME_NOT_ALLOWED_DETAIL, RETRY_NOT_ALLOWED_DETAIL
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Conversation, ConversationDraft, Message
from backend.db.models.identity import User
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import (
    RetryNotAllowed,
    create_conversation,
    load_paused_resume_target,
    load_queued_target,
    load_resume_target,
    load_retry_target,
    persist_assistant_message,
    persist_message_attachments,
    persist_user_message,
)
from backend.services.conversations import get_conversation_detail
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_resume_failed_turn_chat import _failed_prompt, _resume_frame
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
LOGGER = "backend.services.conversations"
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
    """*text* encrypted under a stranger's key: not openable by the owner."""
    return await encrypt_message_content(db, text, (await _user(db)).id)


# ---------------------------------------------------------------- reload ----


@pytest.mark.asyncio
async def test_reload_flags_an_unreadable_message_and_returns_the_rest(db, caplog):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    first = await persist_user_message(db, conv, "hello")
    bad = await persist_assistant_message(db, conv, "will be damaged")
    await persist_user_message(db, conv, "still here")
    bad.content = await _foreign(db)
    await db.flush()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        detail = await get_conversation_detail(user.id, conv.id)
    assert [m.content for m in detail.messages] == ["hello", "", "still here"]
    assert [m.unreadable for m in detail.messages] == [False, True, False]
    assert detail.messages[0].id == first.id
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(bad.id) in warnings[0] and "SECRET-PLAINTEXT" not in warnings[0]


@pytest.mark.asyncio
async def test_reload_survives_an_unreadable_title(db, caplog):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "hello")
    conv.title = await _foreign(db)
    await db.flush()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        detail = await get_conversation_detail(user.id, conv.id)
    assert detail.title is None and [m.content for m in detail.messages] == ["hello"]
    assert any(str(conv.id) in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_the_sidebar_lists_a_conversation_with_an_unreadable_title_as_untitled(db, caplog):
    from backend.services.conversations import list_conversations

    user = await _user(db)
    good_a = await create_conversation(db, user.id, title="Alpha")
    bad = await create_conversation(db, user.id, title="Bravo")
    good_b = await create_conversation(db, user.id, title="Charlie")
    untitled = await create_conversation(db, user.id)
    for conv in (good_a, bad, good_b, untitled):
        await persist_user_message(db, conv, "hello")
    bad.title = await _foreign(db)
    await db.flush()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        page = await list_conversations(user.id, limit=50)
    titles = {c.id: c.title for c in page}
    assert titles == {good_a.id: "Alpha", bad.id: None, good_b.id: "Charlie", untitled.id: None}
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and str(bad.id) in warnings[0]
    assert "SECRET-PLAINTEXT" not in warnings[0]
    # The session is still usable after the fallback.
    assert len(await list_conversations(user.id, limit=50)) == 4


@pytest.mark.asyncio
async def test_reload_survives_an_unreadable_suggested_prompt(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "hello")
    last = await persist_assistant_message(db, conv, "answer")
    last.suggested_prompt = await _foreign(db)
    await db.flush()
    detail = await get_conversation_detail(user.id, conv.id)
    assert detail.messages[-1].suggested_prompt is None
    assert detail.messages[-1].content == "answer" and not detail.messages[-1].unreadable


@pytest.mark.asyncio
async def test_reload_survives_an_unreadable_draft(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "hello")
    db.add(ConversationDraft(conversation_id=conv.id, user_id=user.id, content=await _foreign(db)))
    await db.flush()
    detail = await get_conversation_detail(user.id, conv.id)
    assert detail.draft is None and detail.messages[0].content == "hello"


@pytest.mark.asyncio
async def test_reload_skips_an_attachment_it_cannot_decrypt(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    m1 = await persist_user_message(db, conv, "with a good image")
    await persist_message_attachments(db, m1, [(PNG, "image/png")], user.id)
    m2 = await persist_user_message(db, conv, "with a damaged image")
    stranger = await _user(db)
    await persist_message_attachments(db, m2, [(PNG, "image/png")], stranger.id)
    detail = await get_conversation_detail(user.id, conv.id)
    assert len(detail.messages[0].images) == 1
    assert detail.messages[1].images == [] and detail.messages[1].content == "with a damaged image"


@pytest.mark.asyncio
async def test_reload_survives_unreadable_user_choices(db):
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    await persist_user_message(db, conv, "hello")
    reply = await persist_assistant_message(db, conv, "answer")
    reply.user_choices = await _foreign(db)
    await db.flush()
    detail = await get_conversation_detail(user.id, conv.id)
    assert detail.messages[-1].user_choices == [] and detail.messages[-1].content == "answer"


# ------------------------------------------------- Retry / Continue frames --


async def _damage_prompt(maker, message_id, owner_id) -> None:
    async with maker() as s:
        stranger = User(
            email=f"s-{uuid.uuid4()}@test.com",
            display_name="S",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(stranger)
        await s.flush()
        blob = await encrypt_message_content(s, "SECRET-PLAINTEXT", stranger.id)
        await s.execute(update(Message).where(Message.id == message_id).values(content=blob))
        await s.commit()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")
async def test_retry_of_an_unreadable_prompt_is_a_clean_refusal(session_factory):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=0)
    await _damage_prompt(session_factory, msgs[0].id, user.id)
    sup = _Recorder()
    ws = await _turn(session_factory, user, _frame(conv.id, retry_of=msgs[0].id), sup)
    [error] = ws.frames_of_type("error")
    assert error["code"] == "retry_not_allowed" and error["detail"] == RETRY_NOT_ALLOWED_DETAIL
    assert sup.calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")
async def test_continue_of_an_answer_with_an_unreadable_prompt_is_a_clean_refusal(
    session_factory,
):
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    await _damage_prompt(session_factory, msgs[0].id, user.id)
    sup = _Recorder()
    ws = await _turn(session_factory, user, _resume_frame(conv.id, msgs[0].id), sup)
    [error] = ws.frames_of_type("error")
    assert error["code"] == "resume_not_allowed" and error["detail"] == RESUME_NOT_ALLOWED_DETAIL
    assert sup.calls == []


# ------------------------------------------------- queued / paused targets --


async def _claimed_prompt(maker):
    """A committed prompt whose text is unreadable, held by a fresh claim."""
    async with maker() as s:
        user = User(
            email=f"u-{uuid.uuid4()}@test.com",
            display_name="U",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.flush()
        conv = Conversation(user_id=user.id)
        s.add(conv)
        await s.flush()
        prompt = await persist_user_message(s, conv, "will be damaged")
        claim = uuid.uuid4()
        await s.execute(
            update(Message)
            .where(Message.id == prompt.id)
            .values(heartbeat_claim=claim, heartbeat_ended=False)
        )
        await s.commit()
        ids = (user.id, conv.id, prompt.id)
    await _damage_prompt(maker, ids[2], ids[0])
    return (*ids, claim)


@pytest.mark.asyncio
async def test_a_queued_turn_with_an_unreadable_prompt_is_refused_cleanly(session_factory, caplog):
    user_id, conv_id, prompt_id, claim = await _claimed_prompt(session_factory)
    async with session_factory() as s:
        with caplog.at_level(logging.WARNING):
            with pytest.raises(RetryNotAllowed, match="can't be read"):
                await load_queued_target(
                    s, conv_id, user_id, prompt_id, claim, kind="prompt", continued=False
                )
    assert any(str(prompt_id) in r.getMessage() for r in caplog.records)
    assert not any("SECRET-PLAINTEXT" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_paused_turn_resumed_with_an_unreadable_prompt_is_refused_cleanly(
    session_factory,
):
    user_id, conv_id, prompt_id, claim = await _claimed_prompt(session_factory)
    state = MagicMock(pause=None)
    async with session_factory() as s:
        with patch(
            "backend.services._conversations_persistence._read_resume_state",
            return_value=state,
        ):
            with pytest.raises(RetryNotAllowed, match="can't be read"):
                await load_paused_resume_target(s, conv_id, user_id, prompt_id, claim)
            with pytest.raises(RetryNotAllowed, match="can't be read"):
                await load_queued_target(
                    s, conv_id, user_id, prompt_id, claim, kind="paused", continued=False
                )


@pytest.mark.asyncio
@pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")
async def test_retry_and_resume_targets_refuse_an_unreadable_prompt_cleanly(session_factory):
    """The two functions behind ``retry_of`` / ``resume_of`` directly: the raw
    database error never leaves them."""
    user, conv, _ws, msgs = await _failed_prompt(session_factory, n_calls=2)
    await _damage_prompt(session_factory, msgs[0].id, user.id)
    async with session_factory() as s:
        with pytest.raises(RetryNotAllowed):
            await load_retry_target(s, conv.id, user.id, msgs[0].id)
    async with session_factory() as s:
        with pytest.raises(RetryNotAllowed):
            await load_resume_target(s, conv.id, user.id, msgs[0].id)
    async with session_factory() as s:  # nothing was claimed by the refusal
        row = (await s.execute(select(Message).where(Message.id == msgs[0].id))).scalar_one()
        assert row.heartbeat_claim is None or row.heartbeat_ended is not False
