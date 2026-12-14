# ruff: noqa: F811 - the shared fixtures are imported from the bus tests by name
"""A rerun of an attempt restarts its text under the same turn id.

An attempt that is handed back (its process stops) or put back (its runner dies)
keeps the turn's frame id, and streams from offset 0 again when another runner
takes it - with no checkpoint when it called no tool, and for a Continue of a cut
off answer too. Whoever follows the turn (or sent it) must be told to drop what
the earlier attempt streamed: a `stream_reset` (reason `resumed`) leads the
rerun's frames, before its first chunk."""

from __future__ import annotations

import asyncio

import pytest

from backend.agents.groups.base import ContinuedAnswer
from backend.agents.llm import _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.tests.fixtures.chat_queue import intake
from backend.tests.integration.test_bus_two_processes import nodes, settled  # noqa: F401
from backend.tests.integration.test_chat_runner_queue import chat_runner_of, world
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _patched_supervisor,
    _truncate_after,
    prompt_row,
    session_factory,
    start,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import _fetch_messages
from backend.turns import TurnAddress

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def _reset_before_first_chunk(viewer: Viewer, earlier: str) -> dict:
    """The follower saw the first attempt's chunk, then the reset, and only then
    the rerun's chunks."""
    frames = viewer.frames
    [reset] = viewer.of_type("stream_reset")
    assert reset["reason"] == "resumed"
    at = next(i for i, f in enumerate(frames) if f["type"] == "stream_reset")
    before = [f["content"] for f in frames[:at] if f["type"] == "text_chunk"]
    after = [f["content"] for f in frames[at:] if f["type"] == "text_chunk"]
    assert before == [earlier]
    assert after, "the rerun streamed nothing"
    return reset


@pytest.mark.asyncio
async def test_a_tool_less_answer_handed_back_mid_stream_resets_before_its_rerun(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await world(session_factory)
    first_out = asyncio.Event()

    async def first(**kwargs):
        await _text_chunk_cb.get()("The first attempt's partial answer")
        first_out.set()
        await asyncio.sleep(60)

    async def rerun(**kwargs):
        await _text_chunk_cb.get()("Second attempt")
        return SupervisorResult(response="Second attempt", persona_name="p")

    follower = Viewer()
    await b.runner.watch(user.id, conv.id, follower)
    await intake(
        a.runner,
        session_factory,
        user,
        Viewer(),
        {"message": PROMPT, "conversation_id": str(conv.id)},
    )
    with _patched_supervisor(first):
        assert await chat_runner_of(a).claim_available() == 1
        await asyncio.wait_for(first_out.wait(), 10)
        await a.runner.shutdown(0.05)  # the process stops: the turn is handed back
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "queued" and row.turn_frame_id
    # No tool was called, so there is no checkpoint (and no `continued` flag).
    assert row.turn_checkpoint is None
    with _patched_supervisor(rerun):
        assert await chat_runner_of(b).claim_available() == 1
        await until(lambda: follower.of_type("response") != [])
        await settled(b.runner)
    reset = _reset_before_first_chunk(follower, "The first attempt's partial answer")
    assert reset["turn_id"] == row.turn_frame_id
    # The follower saw the first attempt's chunk, then the reset, then the rerun's.
    texts = [f["content"] for f in follower.of_type("text_chunk")]
    assert texts[-1] == "Second attempt"


@pytest.mark.asyncio
async def test_a_requeued_continue_of_a_cut_off_answer_resets_before_its_rerun(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await world(session_factory)
    wrote = asyncio.Event()

    async def half(**kwargs):
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    with _patched_supervisor(half):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await wrote.wait()
        await a.runner.stop(TurnAddress(conv.id), requested_by=user.id)
        await settled(a.runner)
    stopped = (await _fetch_messages(session_factory, conv.id))[1]
    assert stopped.cut_off

    first_out = asyncio.Event()

    async def continue_first(self, **kwargs):
        await _text_chunk_cb.get()(" and the first try")
        first_out.set()
        await asyncio.sleep(60)

    async def continue_rerun(self, **kwargs):
        await _text_chunk_cb.get()(" and the rest.")
        return ContinuedAnswer(
            text=" and the rest.", cut_off=None, persona_name="p", next_sequence=1
        )

    follower = Viewer()
    await b.runner.watch(user.id, conv.id, follower)
    await intake(
        a.runner,
        session_factory,
        user,
        Viewer(),
        {"message": "", "conversation_id": str(conv.id), "continue_of": str(stopped.id)},
    )
    from unittest.mock import patch

    with patch("backend.api.chat.PersonaSubagent.continue_answer", continue_first):
        assert await chat_runner_of(a).claim_available() == 1
        await asyncio.wait_for(first_out.wait(), 10)
        await a.runner.shutdown(0.05)
    row = await prompt_row(session_factory, conv.id)
    assert row.turn_status == "queued" and row.turn_frame_id
    with patch("backend.api.chat.PersonaSubagent.continue_answer", continue_rerun):
        assert await chat_runner_of(b).claim_available() == 1
        await until(lambda: follower.of_type("response") != [])
        await settled(b.runner)
    reset = _reset_before_first_chunk(follower, " and the first try")
    assert reset["turn_id"] == row.turn_frame_id
    assert follower.of_type("response")[0]["content"] == "Half an answer and the rest."
