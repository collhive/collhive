"""The quiet note under an answer whose run compacted old tool results (decision 2026-10-30): a
column on the assistant message, set when the turn ends, carried on the live ``response`` frame and
on ``MessageOut`` for a reload - never derived from trace rows.

Drives the real ``_process_turn`` on committed sessions (the harness of
``test_cut_off_answer_chat.py``): ``Supervisor`` is replaced by a recorder that,
for the compacting turn, does what the engine does when it stubs a result - marks
the turn's ``TurnGathered``.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.agents.resume import turn_gathered
from backend.agents.supervisor import SupervisorResult
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_retry_of import _frame, _Recorder, _turn

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def _compacting(**_kwargs) -> SupervisorResult:
    record = turn_gathered.get()
    assert record is not None
    record.tool_results_compacted = True
    return SupervisorResult(response="Here is the summary.")


@pytest.mark.asyncio
async def test_an_answer_whose_run_compacted_is_marked_on_the_frame_the_row_and_a_reload(
    session_factory,
):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws = await _turn(session_factory, user, _frame(conv.id), _Recorder(_compacting))

    [response] = ws.frames_of_type("response")
    assert response["tool_results_compacted"] is True
    prompt, answer = await _fetch_messages(session_factory, conv.id)
    assert (prompt.tool_results_compacted, answer.tool_results_compacted) == (False, True)
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.tool_results_compacted for m in detail.messages] == [False, True]


@pytest.mark.asyncio
async def test_a_normal_answer_carries_no_note(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    ws = await _turn(
        session_factory, user, _frame(conv.id), _Recorder(SupervisorResult(response="Whole."))
    )
    [response] = ws.frames_of_type("response")
    assert response["tool_results_compacted"] is False
    assert [m.tool_results_compacted for m in await _fetch_messages(session_factory, conv.id)] == [
        False,
        False,
    ]
    detail = await _get_conversation_detail(user, conv.id)
    assert [m.tool_results_compacted for m in detail.messages] == [False, False]
