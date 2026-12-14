"""Per-persona tool-call limits: the soft-limit pause and the
effective hard limit, end to end through the real tool loop.

Drives a real ``PersonaSubagent`` / ``Supervisor`` over pydantic-ai
``FunctionModel``s, with only the MCP dispatch and the model resolution
patched (the consult world of ``test_persona_consult``: persona A "Sales
Ops" offers ``sales-skill``; persona B "Finance" attaches ``finance_tool``).

- the soft pause: Continue runs on to the hard limit, Stop and no answer end
  the loop with what was gathered (``stopped_early``, ``stopped_by``), each
  recorded as a ``tool_limit_paused`` row; the question is asked once per
  answer;
- a consult shares the answer's budget (one question, one hard limit, and a
  Stop in the nested run ends the outer loop too);
- an automation step (no ``ask``) ignores the soft limit — only its run
  persona's hard limit applies;
- the Supervisor takes the LOWEST limits across the selection, and the
  ``step_limit_reached`` row names the effective N; a Stop has no such row
  and the summary says the user stopped;
- the chat endpoint's ask (``backend.api.chat._ask_to_continue``) PAUSES the
  turn - it never waits, so there is no reply or timeout.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.agents.exceptions import TurnPausedError
from backend.agents.groups.base import PersonaSubagent
from backend.agents.supervisor import Supervisor, SupervisorResult
from backend.agents.tool_limits import ToolCallBudget, ToolCallLimits
from backend.api import chat as chat_module
from backend.api.ws_router import PendingReplyRegistry
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.conversations import Conversation
from backend.db.models.identity import User
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.integration.conftest import _current_test_session
from backend.tests.integration.test_persona_consult import (
    _b,
    _build_world,
    _consult,
    _consultable_for,
    _drain_background_tasks,
    _steps_for,
    _trace_events,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
PAUSED = TraceEventType.TOOL_LIMIT_PAUSED.value
STEP_LIMIT = TraceEventType.STEP_LIMIT_REACHED.value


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


def _asker(answer: bool | None, calls: list[tuple[int, int, int | None]]):
    async def ask(calls_made: int, soft: int, hard: int | None) -> bool | None:
        calls.append((calls_made, soft, hard))
        return answer

    return ask


def _runaway(tool_name: str = "sales-skill"):
    """A model that never stops calling *tool_name* — new arguments each
    time, so the repeat-call guard never ends the loop."""
    n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        n[0] += 1
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={"n": n[0]})])

    return model_fn


async def _summary_stream(messages: list[ModelMessage], info: AgentInfo):
    yield "summary of what was gathered"


class _Dispatched:
    """Records each MCP dispatch. ``call_tool`` is patched with ``.fn`` — a
    plain coroutine function, so ``patch(side_effect=...)`` awaits it."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

        async def fn(*args, **kwargs) -> str:
            self.calls.append(kwargs)
            return "tool result"

        self.fn = fn


async def _run_outer(db, w, *, budget: ToolCallBudget | None, consultable=()):
    dispatched = _Dispatched()
    audit_event_id = uuid.uuid4()

    async def _resolve(model_id, _db):
        return FunctionModel(_runaway(), stream_function=_summary_stream)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatched.fn),
    ):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="keep going",
            db=db,
            consultable=consultable,
            budget=budget,
        )
    await _drain_background_tasks()
    return result, dispatched, audit_event_id


def _paused(events) -> list[dict]:
    return [e.payload for e in events if e.event_type == PAUSED]


# ---------------------------------------------------------------------------
# The soft-limit pause in the tool loop
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_continue_runs_on_to_the_hard_limit_and_asks_once(db):
    """soft 2 / hard 4: the loop pauses before the 3rd call, the employee
    chooses Continue, and the loop runs on to the hard limit — asked ONCE
    per answer, though two more calls go past the soft limit."""
    w = await _build_world(db)
    asked: list[tuple[int, int, int]] = []
    budget = ToolCallBudget(ToolCallLimits(hard=4, soft=2), ask=_asker(True, asked))

    result, dispatched, audit_event_id = await _run_outer(db, w, budget=budget)

    assert asked == [(2, 2, 4)]
    assert len(dispatched.calls) == 4
    assert result.stopped_early is True
    assert (result.stopped_by, result.tool_call_limit) == ("limit", 4)
    events = await _trace_events(db, audit_event_id)
    assert _paused(events) == [
        {"calls_made": 2, "soft_limit": 2, "hard_limit": 4, "outcome": "continue"}
    ]
    steps = await _steps_for(db, audit_event_id)
    # pydantic-ai's own tool_calls_limit (the same effective hard limit)
    # stops the loop before a 5th call is attempted.
    assert [s.status for s in steps] == [AuditStepStatus.SUCCESS.value] * 4


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "outcome"), [(False, "stop"), (None, "timeout")])
async def test_stop_or_no_answer_ends_the_loop_with_what_was_gathered(db, answer, outcome):
    """Stop here (or no answer, which counts as Stop): the call beyond the
    soft limit is never dispatched; the run ends ``stopped_early`` with the
    two calls it gathered, and records why."""
    w = await _build_world(db)
    budget = ToolCallBudget(ToolCallLimits(hard=4, soft=2), ask=_asker(answer, []))

    result, dispatched, audit_event_id = await _run_outer(db, w, budget=budget)

    assert len(dispatched.calls) == 2
    assert result.stopped_early is True
    assert result.stopped_by == outcome
    assert len(result.calls) == 2
    events = await _trace_events(db, audit_event_id)
    assert [p["outcome"] for p in _paused(events)] == [outcome]
    steps = await _steps_for(db, audit_event_id)
    assert [(s.position, s.status) for s in steps] == [
        (0, AuditStepStatus.SUCCESS.value),
        (1, AuditStepStatus.SUCCESS.value),
        (2, AuditStepStatus.ERROR.value),
    ]
    assert "soft tool-call limit" in steps[2].response_summary


@pytest.mark.asyncio
async def test_without_an_ask_the_soft_limit_never_pauses(db):
    """No one to ask (an automation step's budget): the soft limit is
    ignored and the loop runs to the hard limit with no pause row."""
    w = await _build_world(db)
    budget = ToolCallBudget(ToolCallLimits(hard=3, soft=1))

    result, dispatched, audit_event_id = await _run_outer(db, w, budget=budget)

    assert len(dispatched.calls) == 3
    assert result.stopped_by == "limit"
    assert _paused(await _trace_events(db, audit_event_id)) == []


@pytest.mark.asyncio
async def test_a_run_without_a_budget_is_held_to_its_personas_hard_limit_only(db):
    """The automation path (``ai_step_dispatch`` calls ``run()`` with no
    budget): the run persona's own HARD limit applies and its soft limit is
    ignored — an automation never prompts (nobody to ask)."""
    w = await _build_world(db)
    w.persona_a.automation_tool_call_hard_limit = 3
    w.persona_a.tool_call_soft_limit = 1
    await db.flush()

    result, dispatched, audit_event_id = await _run_outer(db, w, budget=None)

    assert len(dispatched.calls) == 3
    assert (result.stopped_by, result.tool_call_limit) == ("limit", 3)
    assert _paused(await _trace_events(db, audit_event_id)) == []


# ---------------------------------------------------------------------------
# A consult shares the answer's budget
# ---------------------------------------------------------------------------


async def _run_with_consult(db, w, budget: ToolCallBudget):
    """Outer: 3 sales-skill calls, then a consult (position 3), then more
    sales-skill calls; the consulted Finance run calls finance_tool forever."""
    outer_n = [0]

    def outer_fn(messages, info):
        outer_n[0] += 1
        if outer_n[0] <= 3:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="sales-skill", args={"n": outer_n[0]})]
            )
        if outer_n[0] == 4:
            return _consult(_b(w), "check")
        return ModelResponse(parts=[ToolCallPart(tool_name="sales-skill", args={"n": outer_n[0]})])

    async def _resolve(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn, stream_function=_summary_stream)
        return FunctionModel(_runaway("finance_tool"), stream_function=_summary_stream)

    dispatched = _Dispatched()
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatched.fn),
    ):
        result = await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="three things, then ask Finance",
            db=db,
            consultable=_consultable_for(w),
            budget=budget,
        )
    await _drain_background_tasks()
    return result, dispatched, audit_event_id


@pytest.mark.asyncio
async def test_a_consult_shares_the_budget_and_a_stop_in_it_ends_the_answer(db):
    """soft 5 / hard 10: the outer run's 3 calls and the consult (4) are
    under the soft limit; the nested Finance run's first call (position 4)
    fits, its second (position 5) meets the pause — ONE question for the
    whole answer. Stop there ends the nested run AND the outer loop: the
    outer's next call is refused at once, never asking again."""
    w = await _build_world(db)
    asked: list[tuple[int, int, int]] = []
    budget = ToolCallBudget(ToolCallLimits(hard=10, soft=5), ask=_asker(False, asked))

    result, dispatched, audit_event_id = await _run_with_consult(db, w, budget)

    assert asked == [(5, 5, 10)]
    assert len(dispatched.calls) == 4  # 3 outer + 1 nested
    assert result.stopped_early is True
    assert result.stopped_by == "stop"
    events = await _trace_events(db, audit_event_id)
    assert [p["outcome"] for p in _paused(events)] == ["stop"]
    steps = await _steps_for(db, audit_event_id)
    assert [s.position for s in steps] == list(range(len(steps)))
    assert steps[-1].status == AuditStepStatus.ERROR.value


@pytest.mark.asyncio
async def test_a_consult_shares_the_hard_limit(db):
    """hard 6, no soft: 3 outer calls + the consult + 2 nested calls fill
    the ONE pool; the nested run's 3rd call is refused, and the outer run's
    next call too — the consulted persona's own default (10) never widens
    the answer's budget."""
    w = await _build_world(db)
    budget = ToolCallBudget(ToolCallLimits(hard=6))

    result, dispatched, audit_event_id = await _run_with_consult(db, w, budget)

    assert len(dispatched.calls) == 5
    assert result.stopped_early is True
    assert result.stopped_by == "limit"


# ---------------------------------------------------------------------------
# The Supervisor: lowest limits across the selection, the effective N
# ---------------------------------------------------------------------------


async def _supervised_turn(db, w, *, ask):
    """A conversation selecting BOTH personas; the employee invokes
    sales-skill (persona A — its run, no routing call). Persona B's limits
    are lower, so they are the turn's."""
    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id, w.persona_b.id)
    summary_prompts: list[str] = []

    async def summary_stream(messages: list[ModelMessage], info: AgentInfo):
        summary_prompts.append(str(messages[-1]))
        yield "summary of what was gathered"

    async def _resolve(model_id, _db):
        return FunctionModel(_runaway(), stream_function=summary_stream)

    dispatched = _Dispatched()
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatched.fn),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="keep going",
            db=db,
            conversation_id=conversation.id,
            skill_id=w.skill_a.id,
            ask_to_continue=ask,
        )
    await _drain_background_tasks()
    return result, dispatched, audit_event_id, summary_prompts


@pytest.mark.asyncio
async def test_the_supervisor_runs_under_the_lowest_limits_and_names_the_effective_n(db):
    """Persona A (answering) keeps hard 10 / no soft; persona B, only
    selected, sets hard 3 / soft 2 — the turn runs under B's (the lowest):
    the pause after 2 calls, Continue, stopped at 3, and the
    ``step_limit_reached`` row says 3 (Detailed view: "Stopped after the
    3-step limit")."""
    w = await _build_world(db)
    w.persona_b.tool_call_hard_limit = 3
    w.persona_b.tool_call_soft_limit = 2
    await db.flush()
    asked: list[tuple[int, int, int]] = []

    result, dispatched, audit_event_id, prompts = await _supervised_turn(
        db, w, ask=_asker(True, asked)
    )

    assert asked == [(2, 2, 3)]
    assert len(dispatched.calls) == 3
    assert result.response == "summary of what was gathered"
    events = await _trace_events(db, audit_event_id)
    [step_limit] = [e.payload for e in events if e.event_type == STEP_LIMIT]
    assert step_limit == {"completed_calls": 3, "cap": 3}
    assert "maximum number of steps" in prompts[0]


@pytest.mark.asyncio
async def test_a_stop_at_the_pause_is_summarised_as_the_users_choice(db):
    """Stop here: no ``step_limit_reached`` row (the pause's own row says
    what happened), and the summary is told the user chose to stop."""
    w = await _build_world(db)
    w.persona_b.tool_call_hard_limit = 3
    w.persona_b.tool_call_soft_limit = 2
    await db.flush()

    result, dispatched, audit_event_id, prompts = await _supervised_turn(
        db, w, ask=_asker(False, [])
    )

    assert len(dispatched.calls) == 2
    assert result.response == "summary of what was gathered"
    events = await _trace_events(db, audit_event_id)
    assert [e for e in events if e.event_type == STEP_LIMIT] == []
    assert [p["outcome"] for p in _paused(events)] == ["stop"]
    assert "the user chose to stop" in prompts[0]


@pytest.mark.asyncio
async def test_without_a_socket_the_supervisor_ignores_the_soft_limit(db):
    """``ask_to_continue=None`` (no chat socket): only the hard limit."""
    w = await _build_world(db)
    w.persona_b.tool_call_hard_limit = 3
    w.persona_b.tool_call_soft_limit = 2
    await db.flush()

    _result, dispatched, audit_event_id, _prompts = await _supervised_turn(db, w, ask=None)

    assert len(dispatched.calls) == 3
    assert _paused(await _trace_events(db, audit_event_id)) == []


# ---------------------------------------------------------------------------
# The chat socket's prompt: tool_limit_prompt -> tool_limit_reply
# ---------------------------------------------------------------------------


class _Socket:
    """Records the frames a turn sends."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, frame: dict) -> None:
        self.sent.append(frame)


@pytest.mark.asyncio
async def test_the_chat_ask_pauses_the_turn_instead_of_waiting():
    """The chat endpoint's ask never waits for an answer
    (the question has no time limit and the turn holds no task): it raises
    ``TurnPausedError`` carrying the question's numbers."""
    with pytest.raises(TurnPausedError) as raised:
        await chat_module._ask_to_continue("turn-1", 4, 4, 10)
    assert raised.value.kind == "tool_limit"
    assert (raised.value.calls_made, raised.value.soft_limit, raised.value.hard_limit) == (4, 4, 10)


@pytest.mark.asyncio
async def test_a_pause_raised_by_the_ask_propagates_out_of_the_tool_loop(db):
    """The pause is not a failed prompt: ``ask_employee`` lets it through, and
    the run ends with the calls made so far still in the turn's record - never
    swallowed into a Stop."""
    from backend.agents.resume import TurnGathered, turn_gathered

    w = await _build_world(db)

    async def ask(calls_made, soft, hard):
        raise TurnPausedError("tool_limit", calls_made=calls_made, soft_limit=soft, hard_limit=hard)

    budget = ToolCallBudget(ToolCallLimits(hard=6, soft=2), ask=ask)
    record = TurnGathered()
    token = turn_gathered.set(record)
    try:
        with pytest.raises(TurnPausedError) as raised:
            await _run_outer(db, w, budget=budget)
    finally:
        turn_gathered.reset(token)
    assert raised.value.calls_made == 2
    assert len(record.calls) == 2
    assert budget.asked is True and budget.stopped is None


# ---------------------------------------------------------------------------
# The chat turn hands the Supervisor the socket's prompt
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("persona_selection_held_live")
async def test_a_chat_turn_pauses_with_its_turn_id_and_the_question(session_factory):
    """``_process_turn`` passes ``ask_to_continue``: the
    ask pauses the turn, the prompt is stored ``paused``, and the question goes
    out as a ``tool_limit_prompt`` frame carrying the client's ``turn_id`` and
    the paused attempt's claim token as ``request_id``."""
    from sqlalchemy import select

    from backend.agents.resume import turn_gathered
    from backend.db.models.conversations import Message

    async with session_factory() as s:
        user = User(
            email=f"u-{uuid.uuid4()}@test.com",
            display_name="U",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        conv = Conversation(user_id=user.id)
        s.add(conv)
        await s.commit()
        await s.refresh(conv)

    socket = _Socket()

    async def run_impl(**kwargs):
        turn_gathered.get().persona_id = uuid.uuid4()
        await kwargs["ask_to_continue"](3, 3, 8)
        raise AssertionError("the ask must pause the turn")

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    async with session_factory() as db_session:
        user_row = await db_session.get(User, user.id)
        with patch("backend.api.chat.Supervisor", MagicMock(return_value=mock_sup)):
            await chat_module._process_turn(
                socket,
                user_row,
                db_session,
                {"message": "hi", "conversation_id": str(conv.id), "client_turn_id": "t-3"},
                PendingReplyRegistry(),
            )
    await _drain_background_tasks()

    [prompt] = [f for f in socket.sent if f.get("type") == "tool_limit_prompt"]
    assert (prompt["turn_id"], prompt["calls_made"], prompt["soft_limit"]) == ("t-3", 3, 3)
    assert prompt["hard_limit"] == 8
    assert [f for f in socket.sent if f.get("type") == "error"] == []
    async with session_factory() as s:
        row = (
            await s.execute(select(Message).where(Message.conversation_id == conv.id))
        ).scalar_one()
    assert row.turn_status == "paused" and row.turn_wait_reason == "tool_limit"
    assert prompt["request_id"] == row.heartbeat_claim.hex


@pytest.mark.asyncio
@pytest.mark.usefixtures("persona_selection_held_live")
async def test_a_turn_without_a_reply_registry_has_nobody_to_ask(session_factory):
    async with session_factory() as s:
        user = User(
            email=f"u-{uuid.uuid4()}@test.com",
            display_name="U",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        conv = Conversation(user_id=user.id)
        s.add(conv)
        await s.commit()
        await s.refresh(conv)

    seen: list = []

    async def run_impl(**kwargs):
        seen.append(kwargs["ask_to_continue"])
        return SupervisorResult(response="ok", next_sequence=1)

    mock_sup = MagicMock()
    mock_sup.run = AsyncMock(side_effect=run_impl)
    async with session_factory() as db_session:
        user_row = await db_session.get(User, user.id)
        with patch("backend.api.chat.Supervisor", MagicMock(return_value=mock_sup)):
            await chat_module._process_turn(
                _Socket(), user_row, db_session, {"message": "hi", "conversation_id": str(conv.id)}
            )
    await _drain_background_tasks()
    assert seen == [None]


# ---------------------------------------------------------------------------
# No transaction is held open while the employee decides
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_pause_holds_no_connection_idle_in_a_transaction():
    """The run's session has read (access, the tool view, the dispatch
    checks) by the time the loop pauses; waiting up to two minutes for the
    employee must not pin its connection 'idle in transaction'. Committed
    sessions, no db fixture — the turn's own connection is observed in
    pg_stat_activity from another one, while the prompt waits."""
    # A unique application_name scopes the idle-in-transaction count to this
    # turn's own engine, so an unrelated session on the shared test database
    # cannot fail it while a second connection of its own would.
    app_name = f"pause-{uuid.uuid4().hex}"
    engine = create_async_engine(
        ASYNC_URL, connect_args={"server_settings": {"application_name": app_name}}
    )
    # The observer's own connection is never the pooled one the turn may
    # have handed back (so it never reports itself as "active").
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    observed: list[tuple[str | None, int]] = []

    async def _states(pid: int) -> tuple[str | None, int]:
        async with observer.connect() as conn:
            state = (
                await conn.execute(
                    sql_text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
                )
            ).scalar_one_or_none()
            idle_tx = (
                await conn.execute(
                    sql_text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND application_name = :app AND state = 'idle in transaction'"
                        " AND pid <> pg_backend_pid()"
                    ),
                    {"app": app_name},
                )
            ).scalar_one()
            return state, idle_tx

    try:
        async with maker() as s:
            w = await _build_world(s)
            await s.commit()

        async with maker() as turn_db:
            # The turn's session, as chat's: it has already read.
            pid = (await turn_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()

            async def ask(calls_made, soft, hard):
                # The run's fire-and-forget audit
                # writes land first — one caught between its INSERT and its
                # COMMIT read as "idle in transaction" under load (seen once
                # in a pre-push run) and made the global count below flaky.
                await drain_pending_writes()
                observed.append(await _states(pid))
                return False

            budget = ToolCallBudget(ToolCallLimits(hard=4, soft=1), ask=ask)
            dispatched = _Dispatched()

            async def _resolve(model_id, _db):
                return FunctionModel(_runaway(), stream_function=_summary_stream)

            real_enforce = PersonaSubagent._enforce_tool_budget

            async def _enforce_after_a_read(self, *args, **kwargs):
                # In production the session is inside a transaction when the
                # pause's check runs (_recorded_arguments' db.get, just before
                # it). Here that get hits the identity map and runs no SQL, so
                # read explicitly, right before the real check.
                await turn_db.execute(sql_text("SELECT 1"))
                return await real_enforce(self, *args, **kwargs)

            with (
                patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
                patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=dispatched.fn),
                patch.object(PersonaSubagent, "_enforce_tool_budget", _enforce_after_a_read),
            ):
                result = await w.outer().run(
                    user_id=w.user.id,
                    audit_event_id=uuid.uuid4(),
                    sequence=0,
                    message="keep going",
                    db=turn_db,
                    budget=budget,
                )
        await _drain_background_tasks()
    finally:
        await engine.dispose()
        await observer.dispose()

    assert result.stopped_by == "stop"
    assert len(dispatched.calls) == 1
    [(state, idle_in_transaction)] = observed
    assert state == "idle", f"the turn's connection was {state!r} during the pause"
    assert idle_in_transaction == 0
