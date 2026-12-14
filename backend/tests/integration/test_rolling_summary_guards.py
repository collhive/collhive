"""An earlier automation run's summary never reaches a
later run (and the later run can be summarised), the cursor's forward-only guard,
the reactive retry keeps the answer's streamer and only fires when the request
really shrank, one failing summariser call per turn, unreadable rows are skipped,
and ``update`` never raises."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelContextWindowExceededError
from pydantic_ai.models.function import FunctionModel
from sqlalchemy import text

from backend.agents._history import HistoryFit
from backend.agents.llm import run_agent_with_retry_fallback
from backend.auth.jwt import get_current_user
from backend.db.constants import TraceEventType
from backend.db.models.admin_chat import AdminChatMessage
from backend.db.models.conversations import Message
from backend.main import create_app
from backend.providers.labels import ModelLabel, tag_model
from backend.services._conversations_crypto import encrypt_message_content
from backend.services._conversations_persistence import (
    create_conversation,
    load_history_for_llm,
    persist_assistant_message,
    persist_user_message,
)
from backend.services.conversation_summary import RollingSummary
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_history_by_tokens import _mk_run
from backend.tests.integration.test_persona_model_resolution import _make_model, _make_provider
from backend.tests.integration.test_rolling_summary import (  # noqa: F401
    _Answerer,
    _handle,
    _of,
    _run,
    _seal,
    _Summariser,
    _tracer,
    _update,
    _user,
    _world,
    db,
)

pytestmark = [
    pytest.mark.usefixtures("one_retry_test_doubles"),
    pytest.mark.default_own_automation_persona,
]

RUN_ONE = "RUN-ONE-SUMMARY-TEXT"


async def _two_runs(db, summariser):  # noqa: F811
    """Run 1 (sequences 1-6) left a summary through 3; run 2 starts at 7."""
    user = await _user(db)
    conv = await create_conversation(db, user.id)
    run_one = await _mk_run(db, user)
    for i in range(3):
        await persist_user_message(db, conv, f"RUN1-Q{i}", automation_run_id=run_one)
        await persist_assistant_message(db, conv, f"RUN1-A{i}", automation_run_id=run_one)
    run_two = await _mk_run(db, user)
    for i in range(4):
        await persist_user_message(db, conv, f"RUN2-Q{i}", automation_run_id=run_two)
        await persist_assistant_message(db, conv, f"RUN2-A{i}", automation_run_id=run_two)
    conv.rolling_summary = await _seal(db, RUN_ONE, user)
    conv.summary_through_sequence = 3
    await db.flush()
    provider = await _make_provider(db)
    await set_system_models(db, "summary", (await _make_model(db, provider.id)).id)

    async def _resolve(model_id, _db):
        return summariser.model

    return user, conv, patch("backend.providers.registry.resolve_model", side_effect=_resolve)


# -- a later run is summarised afresh ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_later_run_is_summarised_afresh_and_never_sees_the_earlier_runs_summary(db):  # noqa: F811
    summariser = _Summariser(answer="RUN-TWO-SUMMARY")
    user, conv, resolve = await _two_runs(db, summariser)
    rows, trace = _tracer()
    history = await load_history_for_llm(db, conv.id, user.id)
    assert history.summary.text is None and history.summary.through is None
    with (
        resolve,
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        assert await _update(history.summary, 13) is True
    (prompt,) = summariser.prompts
    assert RUN_ONE not in prompt and "(none yet)" in prompt
    assert "RUN2-Q0" in prompt and "RUN1-" not in prompt
    assert [p["reason"] for p in _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)] == []
    await db.refresh(conv)
    assert conv.summary_through_sequence == 12
    assert history.summary.text == "RUN-TWO-SUMMARY"
    again = await load_history_for_llm(db, conv.id, user.id)
    assert again.summary.text == "RUN-TWO-SUMMARY"


@pytest.mark.asyncio
async def test_a_refresh_never_brings_an_earlier_runs_summary_back(db):  # noqa: F811
    user, conv, _ = await _two_runs(db, _Summariser())
    handle = _handle(user, conv, boundary_sequence=7)
    handle.text, handle.through = "stale", 99
    await handle.refresh()
    assert handle.text is None and handle.through is None


# -- the forward-only guard, on its own --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_cursor_only_moves_forward_whatever_the_handle_expected(db):  # noqa: F811
    summariser = _Summariser(answer="NEW")
    user, conv, patches = await _world(db, n=30, summariser=summariser)
    conv.rolling_summary = await _seal(db, "stored", user)
    conv.summary_through_sequence = 14
    await db.flush()
    with patches[0]:
        behind = _handle(user, conv)  # believes there is no summary
        assert await _update(behind, 10) is False  # would move the cursor back
        await db.refresh(conv)
        assert conv.summary_through_sequence == 14
        ahead = _handle(user, conv)
        assert await _update(ahead, 21) is True  # moves forward: not a race
    await db.refresh(conv)
    assert conv.summary_through_sequence == 20


# -- the reactive retry ----------------------------------------------------------------


class _Streamer:
    """Stands in for the answer's streamer: counts the runs that were handed it."""

    emitted = False

    def __init__(self):
        self.runs = 0

    async def __call__(self, ctx, events):
        self.runs += 1
        async for _ in events:
            pass


def _streaming_answerer(window=500_000, fail_first=1):
    answerer = _Answerer(window=window, fail_first=fail_first)
    fn = answerer.model.function

    async def sfn(messages, info):
        response = fn(messages, info)
        yield response.parts[0].content

    answerer.model = FunctionModel(fn, stream_function=sfn, model_name="answerer")
    tag_model(answerer.model, ModelLabel("Answerer", "answerer", context_window=window))
    return answerer


@pytest.mark.asyncio
async def test_the_reactive_retry_keeps_the_answers_streamer(db):  # noqa: F811
    summariser = _Summariser(answer="S")
    user, conv, patches = await _world(db, n=20, size=400, summariser=summariser)
    answerer = _streaming_answerer()
    history = await load_history_for_llm(db, conv.id, user.id)
    streamer = _Streamer()
    agent: Agent[None, str] = Agent(answerer.model, output_type=str, instructions="be helpful")
    with (
        patches[0],
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.services.conversation_summary.write_trace_event"),
    ):
        await run_agent_with_retry_fallback(
            agent,
            "the new question",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="tool_loop",
            history_fit=HistoryFit(history, kind="persona_run"),
            text_streamer=streamer,
        )
    assert len(answerer.requests) == 2
    assert streamer.runs >= 2, "the streamer must be handed to the retried run too"


@pytest.mark.asyncio
async def test_no_retry_when_the_summary_makes_the_request_bigger(db):  # noqa: F811
    summariser = _Summariser(answer="S" * 600)  # longer than the one message it replaces
    user, conv, patches = await _world(db, n=2, size=40, summariser=summariser)
    answerer = _Answerer(window=500_000, fail_first=1)
    history = await load_history_for_llm(db, conv.id, user.id)
    with patches[0], pytest.raises(ModelContextWindowExceededError):
        await _run(history, answerer)
    assert len(answerer.requests) == 1


# -- one failing summariser call per turn --------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_summary_is_not_tried_again_by_the_turns_later_calls(db):  # noqa: F811
    summariser = _Summariser(fail=True)
    user, conv, patches = await _world(db, n=40, summariser=summariser)
    history = await load_history_for_llm(db, conv.id, user.id)
    first_rows: list = []
    with patches[0]:
        for _ in range(3):  # backup hop, regeneration, synthesis...
            answerer = _Answerer(window=2_000)
            _, rows = await _run(history, answerer)
            first_rows += _of(rows, TraceEventType.CONVERSATION_SUMMARY_FAILED)
    assert len(summariser.prompts) == 1
    assert len(first_rows) == 1


# -- the endpoint checks ownership before it reads -----------------------------------------


@pytest.mark.asyncio
async def test_the_summary_endpoint_refuses_before_it_reads_anything(db):  # noqa: F811
    owner = await _user(db)
    other = await _user(db)
    conv = await create_conversation(db, owner.id)
    await persist_user_message(db, conv, "hello")
    conv.rolling_summary = await _seal(db, "private", owner)
    conv.summary_through_sequence = 1
    await db.flush()
    app = create_app()

    async def _as_other():
        return make_actor(other)

    app.dependency_overrides[get_current_user] = _as_other
    reader = AsyncMock(side_effect=AssertionError("read before the ownership check"))
    with patch("backend.services.conversations.read_summary_text", reader):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            response = await c.get(f"/api/conversations/{conv.id}/summary")
    assert response.status_code == 404
    reader.assert_not_called()


# -- an unreadable row is skipped ----------------------------------------------------------


@pytest.mark.asyncio
async def test_an_undecryptable_conversation_row_does_not_fail_the_update(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=6, size=40, summariser=summariser)
    stranger_key = await encrypt_message_content(db, "BAD-ROW", uuid.uuid4())
    await db.execute(
        text("UPDATE messages SET content = :c WHERE conversation_id = :i AND sequence = 3"),
        {"c": stranger_key, "i": conv.id},
    )
    await db.flush()
    with patches[0]:
        assert await _update(_handle(user, conv), 6) is True
    (prompt,) = summariser.prompts
    assert "BAD-ROW" not in prompt and "000" in prompt and "004" in prompt


@pytest.mark.asyncio
async def test_an_undecryptable_admin_row_does_not_fail_the_update(db):  # noqa: F811
    from backend.services._admin_chat_persistence import (
        get_or_create_admin_conversation,
        persist_admin_assistant_message,
        persist_admin_user_message,
    )

    summariser = _Summariser()
    user = await _user(db)
    conv = await get_or_create_admin_conversation(db, user.id)
    for i in range(4):
        await (persist_admin_user_message if i % 2 == 0 else persist_admin_assistant_message)(
            db, conv, f"admin message {i}"
        )
    bad = await encrypt_message_content(db, "BAD-ADMIN-ROW", uuid.uuid4())
    await db.execute(
        text(
            "UPDATE admin_chat_messages SET content = :c "
            "WHERE conversation_id = :i AND sequence = 1"
        ),
        {"c": bad, "i": conv.id},
    )
    await db.flush()
    handle = RollingSummary(
        scope="admin",
        conversation_id=conv.id,
        user_id=user.id,
        text=None,
        through=None,
        marker=None,
        enabled=True,
        max_tokens=2000,
    )
    from backend.agents.backups import ResolvedModels

    handle.bind_answering(ResolvedModels(summariser.model, [], uuid.uuid4()))
    with (
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
    ):
        assert await _update(handle, 4) is True
    (prompt,) = summariser.prompts
    assert (
        "BAD-ADMIN-ROW" not in prompt
        and "admin message 0" in prompt
        and "admin message 2" in prompt
    )
    assert Message and AdminChatMessage


# -- update never raises -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_database_error_reading_the_marker_does_not_fail_the_update(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    rows, trace = _tracer()
    with (
        patches[0],
        patch.object(RollingSummary, "_read_marker", AsyncMock(side_effect=RuntimeError("db"))),
        patch("backend.services.conversation_summary.write_trace_event", side_effect=trace),
    ):
        assert await _update(_handle(user, conv), 10) is True
    assert len(_of(rows, TraceEventType.CONVERSATION_SUMMARISED)) == 1


@pytest.mark.asyncio
async def test_a_failing_trace_writer_does_not_fail_the_update(db):  # noqa: F811
    summariser = _Summariser()
    user, conv, patches = await _world(db, n=20, summariser=summariser)
    with (
        patches[0],
        patch(
            "backend.services.conversation_summary.write_trace_event",
            side_effect=RuntimeError("trace down"),
        ),
    ):
        assert await _update(_handle(user, conv), 10) is True
        failing = _handle(user, conv)
        failing.through = 99  # nothing to fold: exercises the early return as well
        assert await _update(failing, 5) is False


# -- the streaming reactive branch ----------------------------------------------------------


@pytest.mark.asyncio
async def test_no_streaming_retry_when_the_summary_makes_the_request_bigger(db):  # noqa: F811
    from backend.agents.llm import run_agent_streaming_fallback

    summariser = _Summariser(answer="S" * 600)
    user, conv, patches = await _world(db, n=2, size=40, summariser=summariser)
    answerer = _streaming_answerer(fail_first=1)
    history = await load_history_for_llm(db, conv.id, user.id)
    agent: Agent[None, str] = Agent(answerer.model, output_type=str, instructions="be helpful")
    with (
        patches[0],
        patch("backend.agents.llm.write_trace_event"),
        patch("backend.agents.llm.write_trace_event_streamed_as"),
        patch("backend.services.conversation_summary.write_trace_event"),
        pytest.raises(ModelContextWindowExceededError),
    ):
        await run_agent_streaming_fallback(
            agent,
            "the new question",
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="synthesise",
            history_fit=HistoryFit(history, kind="synthesis"),
        )
    assert len(answerer.requests) == 1


# -- "Show summary" honours the run boundary ----------------------------------------------


@pytest.mark.asyncio
async def test_show_summary_is_a_404_for_a_summary_from_before_the_latest_run(db):  # noqa: F811
    user, conv, _ = await _two_runs(db, _Summariser())  # stored cursor 3, boundary 7
    app = create_app()

    async def _as_owner():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _as_owner
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        before = await c.get(f"/api/conversations/{conv.id}/summary")
        conv.summary_through_sequence = 9  # a summary of the current run
        await db.flush()
        after = await c.get(f"/api/conversations/{conv.id}/summary")
    assert before.status_code == 404
    assert after.status_code == 200 and after.json()["text"] == RUN_ONE
