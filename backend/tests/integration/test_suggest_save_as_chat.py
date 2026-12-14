"""The save-as chip through the chat socket: the closing ``response`` frame
carries ``save_as_suggestion``, the answer is stored with it encrypted, a reload offers it
only on the conversation's latest message, and a failed turn carries and stores none.

Same harness as ``test_suggested_prompt_chat.py``.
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

_MARKER = "SECRET-SAVE-AS-CHAT-3be9"
_CHIP = {"kind": "skill", "request": f"Save this as a skill {_MARKER}"}


def _suggesting(chip: dict | None, *, answer: str = "Here you go."):
    async def run(**kwargs):
        collector = turn_output_collector.get()
        assert collector is not None
        collector.save_as_suggestion = chip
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
    session_factory, monkeypatch
):
    ws, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=_suggesting(_CHIP)
    )
    [response] = ws.frames_of_type("response")
    assert response["save_as_suggestion"] == _CHIP

    user_id = await _conversation_owner(session_factory, conv_id)
    user_msg, answer = await _messages(session_factory, conv_id)
    assert user_msg.save_as_suggestion is None
    assert answer.save_as_suggestion is not None
    assert _MARKER.encode() not in bytes(answer.save_as_suggestion)
    async with session_factory() as db:
        assert _MARKER in await decrypt_message_content(db, answer.save_as_suggestion, user_id)
        raw = (
            await db.execute(text("SELECT string_agg(content::text, '') FROM messages"))
        ).scalar()
        assert _MARKER not in (raw or "")

    detail = await conv_svc.get_conversation_detail(user_id, conv_id)
    assert [m.save_as_suggestion for m in detail.messages][0] is None
    assert detail.messages[-1].save_as_suggestion.request == _CHIP["request"]


async def test_sending_anything_makes_it_stale(session_factory, monkeypatch):
    _, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=_suggesting(_CHIP)
    )
    user_id = await _conversation_owner(session_factory, conv_id)
    ws, _, _ = await _turn(
        session_factory,
        monkeypatch,
        [],
        sandbox_allowed=False,
        conv_id=conv_id,
        supervisor=_suggesting(None, answer="Second."),
    )
    detail = await conv_svc.get_conversation_detail(user_id, conv_id)
    assert all(m.save_as_suggestion is None for m in detail.messages)
    assert ws.frames_of_type("response")[0]["save_as_suggestion"] is None


async def test_a_failed_turn_carries_and_stores_no_suggestion(session_factory, monkeypatch):
    async def fails(**kwargs):
        turn_output_collector.get().save_as_suggestion = _CHIP
        raise RuntimeError("the model broke after the tool ran")

    ws, _, conv_id = await _turn(
        session_factory, monkeypatch, [], sandbox_allowed=False, supervisor=fails
    )
    [error] = ws.frames_of_type("error")
    assert "save_as_suggestion" not in error
    assert ws.frames_of_type("response") == []
    assert all(m.save_as_suggestion is None for m in await _messages(session_factory, conv_id))
