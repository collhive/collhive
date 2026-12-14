"""The next-prompt suggestion through the chat socket: the
closing ``response`` frame carries ``suggested_prompt``, the answer is stored
with it encrypted, a reload offers it only while that answer is the
conversation's latest message, and a failed turn carries and stores none.

Same harness as ``test_environment_files_chat.py``: the real chat handler
over a scripted socket and the real database, the Supervisor replaced by a
function that sets what ``suggest_next_prompt`` would have set.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.supervisor import SupervisorResult
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.conversations import Message
from backend.environments.context import turn_output_collector
from backend.services import conversations as conv_svc
from backend.services._conversations_crypto import decrypt_message_content
from backend.tests.integration.test_environment_files_chat import (
    _conversation_owner,
    _turn,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("one_retry_test_doubles", "persona_selection_held_live"),
]

_MARKER = "SECRET-NEXT-PROMPT-51ab"


def _suggesting(text_: str | None, *, answer: str = "Here you go."):
    async def run(**kwargs):
        collector = turn_output_collector.get()
        assert collector is not None
        collector.suggested_prompt = text_
        return SupervisorResult(response=answer)

    return run


async def _messages(session_factory, conv_id) -> list[Message]:
    async with session_factory() as db:
        return list(
            (
                await db.execute(
                    select(Message)
                    .where(Message.conversation_id == conv_id)
                    .order_by(Message.sequence)
                )
            )
            .scalars()
            .all()
        )


async def test_the_response_frame_carries_it_and_the_answer_stores_it_encrypted(
    session_factory,
    monkeypatch,
):
    ws, _, conv_id = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        supervisor=_suggesting(_MARKER),
    )
    [response] = ws.frames_of_type("response")
    assert response["suggested_prompt"] == _MARKER

    user_id = await _conversation_owner(session_factory, conv_id)
    user_msg, answer = await _messages(session_factory, conv_id)
    assert user_msg.suggested_prompt is None
    assert answer.suggested_prompt is not None
    assert _MARKER.encode() not in bytes(answer.suggested_prompt)
    async with session_factory() as db:
        assert await decrypt_message_content(db, answer.suggested_prompt, user_id) == _MARKER
        # Nothing in plaintext anywhere in the messages table.
        raw = (
            await db.execute(text("SELECT string_agg(content::text, '') FROM messages"))
        ).scalar()
        assert _MARKER not in (raw or "")

    detail = await conv_svc.get_conversation_detail(user_id, conv_id)
    assert [m.suggested_prompt for m in detail.messages] == [None, _MARKER]


async def test_a_turn_without_a_suggestion_sends_null_and_stores_none(
    session_factory,
    monkeypatch,
):
    ws, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=_suggesting(None)
    )
    [response] = ws.frames_of_type("response")
    assert response["suggested_prompt"] is None
    assert all(m.suggested_prompt is None for m in await _messages(session_factory, conv_id))


async def test_sending_anything_makes_it_stale(session_factory, monkeypatch):
    _, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=_suggesting("go on")
    )
    user_id = await _conversation_owner(session_factory, conv_id)
    # The employee sends the next message; the turn makes no suggestion.
    ws, _, _ = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=conv_id,
        supervisor=_suggesting(None, answer="Second."),
    )
    detail = await conv_svc.get_conversation_detail(user_id, conv_id)
    assert [m.suggested_prompt for m in detail.messages] == [None, None, None, None]
    assert ws.frames_of_type("response")[0]["suggested_prompt"] is None


async def test_a_failed_turn_carries_and_stores_no_suggestion(
    session_factory,
    monkeypatch,
):
    async def fails(**kwargs):
        turn_output_collector.get().suggested_prompt = _MARKER
        raise RuntimeError("the model broke after the tool ran")

    ws, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=fails
    )
    [error] = ws.frames_of_type("error")
    assert "suggested_prompt" not in error
    assert ws.frames_of_type("response") == []
    assert all(m.suggested_prompt is None for m in await _messages(session_factory, conv_id))
