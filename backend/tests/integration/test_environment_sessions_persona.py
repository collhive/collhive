"""Execution-environment tools in a persona's run:
registration (the exclusion lifted), the system prompt's environment
block, a whole tool round trip through the chokepoint, the repeat-call
guard's CURRENT behaviour on environment tools (pinned: a later change may change it,
and the diff should show), and no database transaction open while the
runner works.

Committed worlds on real connections (no ``db`` fixture): the run's own
connection is observed from another one during every runner call.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend import orchestrator
from backend.agents.groups.base import PersonaSubagent
from backend.db.constants import AuditStepStatus, TraceEventType
from backend.db.models.environments import EnvironmentSession
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.environments.context import SessionOwner, session_owner
from backend.environments.dispatch import ENVIRONMENT_RULES
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import execution_environments as environments_svc
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import SessionRunner, render_tool, use_runner
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    ensure_model_id,
    make_persona,
)
from backend.tests.fixtures.prompt_capture import prompt_of
from backend.tests.integration.conftest import clean_committed_world, make_actor
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from backend.tests.integration.test_user_personas_service import make_user


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    yield
    await clean_committed_world()


class World:
    engine: Any
    maker: Any
    env: Any
    user: Any
    persona: Any
    conversation_id: uuid.UUID
    runner: SessionRunner


async def _world(**env_values: Any) -> World:
    w = World()
    w.runner = SessionRunner()
    w.engine = create_async_engine(ASYNC_URL)
    w.maker = async_sessionmaker(w.engine, expire_on_commit=False)
    async with w.maker() as s:
        admin = await make_user(s, is_admin=True)
        w.user = await make_user(s)
        w.persona = await make_persona(s, model_id=await ensure_model_id(s))
        await connect(s, w.user.id, w.persona.id)
        await s.commit()
    values = {
        "display_name": "Python sandbox",
        "exec_tool_enabled": True,
        "idle_timeout_seconds": 600,
        "tools": [render_tool()],
        **env_values,
    }
    w.env = await environments_svc.create_execution_environment(
        make_actor(admin), ExecutionEnvironmentCreate(**values)
    )
    while await orchestrator.run_once(lambda *_: w.runner):
        pass
    async with w.maker() as s:
        await attach_server(s, w.persona.id, w.env.id, None)
        w.conversation_id = uuid.uuid4()
        await s.execute(
            sql_text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
            {"id": w.conversation_id, "u": w.user.id},
        )
        await s.commit()
    return w


def _script(*responses: ModelResponse):
    """A FunctionModel answering *responses* in order, recording what it saw."""
    seen: list[tuple[list[ModelMessage], AgentInfo]] = []

    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append((list(messages), info))
        return responses[len(seen) - 1]

    return FunctionModel(fn), seen


def _call(tool: str, **args: Any) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool_name=tool, args=args)])


async def _run(w: World, model: FunctionModel, *, turn_db=None) -> tuple[Any, uuid.UUID]:
    audit_event_id = uuid.uuid4()

    async def _resolve(model_id, _db):
        return model

    async def go(db):
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            use_runner(w.runner),
            session_owner(SessionOwner(conversation_id=w.conversation_id)),
        ):
            return await PersonaSubagent(w.persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="work in the sandbox",
                db=db,
            )

    if turn_db is not None:
        result = await go(turn_db)
    else:
        async with w.maker() as db:
            result = await go(db)
    await drain_pending_writes()
    return result, audit_event_id


def _tool_returns(messages: list[ModelMessage]) -> list[Any]:
    return [
        part.content
        for m in messages
        if isinstance(m, ModelRequest)
        for part in m.parts
        if isinstance(part, ToolReturnPart)
    ]


@pytest.mark.asyncio
async def test_environment_tools_are_offered_and_the_prompt_describes_the_environment():
    w = await _world()
    try:
        model, seen = _script(ModelResponse(parts=[TextPart("ok")]))
        await _run(w, model)
        messages, info = seen[0]
        assert {t.name for t in info.function_tools} == {
            "session_start",
            "session_end",
            "convert",
            "exec",
            "read_file",
            "write_file",
            "import_attachment",
        }
        start = next(t for t in info.function_tools if t.name == "session_start")
        assert "before any other tool" not in start.description
        assert "first call to any tool" in start.description
        system = prompt_of(messages)
        assert "Execution environments you can use (sandboxes):" in system
        assert (
            "- «Python sandbox»: its session starts on the first call to any of its tools "
            "(or session_start) and keeps its files in /work across turns until session_end, "
            "or until it has been idle for 10 minutes; then it ends and its files are gone."
        ) in system
        assert ENVIRONMENT_RULES in system
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_persona_runs_a_declared_tool_and_exec_through_the_chokepoint():
    w = await _world()
    try:
        model, seen = _script(
            _call("convert", input="a.png", width=640),
            _call("exec", command="ls -la"),
            ModelResponse(parts=[TextPart("done")]),
        )
        result, audit_event_id = await _run(w, model)
        assert result.final_text == "done" or result.direct_answer == "done"
        assert [argv for _, argv, _ in w.runner.execs] == [
            ["convert", "a.png", "-resize", "640x"],
            ["/bin/sh", "-c", "ls -la"],
        ]
        assert len(w.runner.created) == 1
        returns = _tool_returns(seen[-1][0])
        assert returns[0]["exit_code"] == 0 and returns[1]["stdout"] == "/bin/sh -c ls -la"
        async with w.maker() as s:
            steps = (
                await s.execute(
                    select(AuditToolCallStep.mcp_tool, AuditToolCallStep.status)
                    .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
                    .order_by(AuditToolCallStep.position)
                )
            ).all()
            # Every step row names the session it ran in.
            stamped = (
                (
                    await s.execute(
                        select(AuditToolCallStep.environment_session_id).where(
                            AuditToolCallStep.audit_tool_call_id == audit_event_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            sessions_ = (await s.execute(select(EnvironmentSession.id))).scalars().all()
            events = (
                (
                    await s.execute(
                        select(AgentTraceEvent.event_type)
                        .where(AgentTraceEvent.audit_event_id == audit_event_id)
                        .order_by(AgentTraceEvent.sequence)
                    )
                )
                .scalars()
                .all()
            )
        assert steps == [
            ("convert", AuditStepStatus.SUCCESS.value),
            ("exec", AuditStepStatus.SUCCESS.value),
        ]
        assert len(sessions_) == 1 and stamped == [sessions_[0], sessions_[0]]
        # The session started inside the first call: between its
        # tool_called and tool_result.
        # No identity is proxied into a sandbox.
        assert TraceEventType.IDENTITY_PROXIED.value not in events
        first = events.index(TraceEventType.TOOL_CALLED.value)
        assert events[first + 1] == TraceEventType.ENVIRONMENT_SESSION_STARTED.value
        assert events[first + 2] == TraceEventType.TOOL_RESULT.value
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_a_render_refusal_goes_back_to_the_model_and_the_turn_goes_on():
    w = await _world()
    try:
        model, seen = _script(
            _call("convert", input="-rf", width=1),
            _call("convert", input="a.png", width=1),
            ModelResponse(parts=[TextPart("done")]),
        )
        await _run(w, model)
        retry = [
            part
            for m in seen[1][0]
            if isinstance(m, ModelRequest)
            for part in m.parts
            if getattr(part, "outcome", None) == "retried" or part.part_kind == "retry-prompt"
        ]
        assert retry and "-" in str(retry[0].content)
        assert [argv for _, argv, _ in w.runner.execs] == [["convert", "a.png", "-resize", "1x"]]
    finally:
        await w.engine.dispose()


# --- the repeat-call guard on environment tools: pinned as it is --------------------------


@pytest.mark.asyncio
async def test_repeat_guard_replays_an_identical_read_file_without_reading_again():
    """CURRENT behaviour (may change it): a second identical read_file
    in one answer is not dispatched — the earlier content is replayed, even
    though a write in between changed the file."""
    w = await _world()
    try:
        model, seen = _script(
            _call("write_file", path="a.txt", content="one"),
            _call("read_file", path="a.txt"),
            _call("write_file", path="a.txt", content="two"),
            _call("read_file", path="a.txt"),
            ModelResponse(parts=[TextPart("done")]),
        )
        _result, audit_event_id = await _run(w, model)
        assert len(w.runner.reads) == 1
        assert len(w.runner.writes) == 2
        last = _tool_returns(seen[-1][0])[-1]
        assert "You already called `read_file` with these arguments" in last
        assert "'content': 'one'" in last or '"content": "one"' in last
        async with w.maker() as s:
            dedup = (
                (
                    await s.execute(
                        select(AgentTraceEvent.payload).where(
                            AgentTraceEvent.audit_event_id == audit_event_id,
                            AgentTraceEvent.event_type
                            == TraceEventType.TOOL_CALL_DEDUPLICATED.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert [(d["mcp_tool"], d["action"]) for d in dedup] == [("read_file", "replayed")]
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_repeat_guard_refuses_an_identical_exec_and_a_varied_one_runs():
    """CURRENT behaviour: ``exec`` is a write — an identical repeat is
    refused, never run; varying the command runs it."""
    w = await _world()
    try:
        model, seen = _script(
            _call("exec", command="pytest"),
            _call("exec", command="pytest"),
            _call("exec", command="pytest -q"),
            ModelResponse(parts=[TextPart("done")]),
        )
        await _run(w, model)
        assert [argv[2] for _, argv, _ in w.runner.execs] == ["pytest", "pytest -q"]
        refused = _tool_returns(seen[-1][0])[1]
        assert "It is a write: it already ran once, and it was NOT repeated" in refused
    finally:
        await w.engine.dispose()


@pytest.mark.asyncio
async def test_repeat_guard_replays_session_start():
    w = await _world()
    try:
        model, seen = _script(
            _call("session_start"),
            _call("session_start"),
            ModelResponse(parts=[TextPart("done")]),
        )
        await _run(w, model)
        assert len(w.runner.created) == 1
        assert w.runner.heartbeats == []  # the repeat never reached the dispatch
        assert "You already called `session_start`" in _tool_returns(seen[-1][0])[1]
    finally:
        await w.engine.dispose()


# --- no transaction open while the runner works -------------------------------------------


@pytest.mark.asyncio
async def test_no_database_transaction_is_open_during_any_runner_call():
    w = await _world()
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    seen: list[tuple[str, str | None, int]] = []
    try:
        async with w.maker() as turn_db:
            pid = (await turn_db.execute(sql_text("SELECT pg_backend_pid()"))).scalar_one()

            async def observe(call: str) -> None:
                await drain_pending_writes()
                async with observer.connect() as conn:
                    state = (
                        await conn.execute(
                            sql_text("SELECT state FROM pg_stat_activity WHERE pid = :pid"),
                            {"pid": pid},
                        )
                    ).scalar_one_or_none()
                    idle_tx = (
                        await conn.execute(
                            sql_text(
                                "SELECT count(*) FROM pg_stat_activity"
                                " WHERE datname = current_database()"
                                " AND state LIKE 'idle in transaction%'"
                                " AND pid <> pg_backend_pid()"
                            )
                        )
                    ).scalar_one()
                seen.append((call, state, idle_tx))

            w.runner.observe = observe
            model, _ = _script(
                _call("write_file", path="a.txt", content="x"),
                _call("convert", input="a.png", width=2),
                _call("read_file", path="a.txt"),
                _call("session_end"),
                ModelResponse(parts=[TextPart("done")]),
            )
            await _run(w, model, turn_db=turn_db)
        calls = [c for c, _, _ in seen]
        assert calls == [
            "create_sandbox",
            "heartbeat",
            "write_file",
            "heartbeat",
            "exec",
            "read_file",
            "remove_sandbox",
        ]
        for call, state, idle_tx in seen:
            assert state == "idle", f"the turn's connection was {state!r} during {call}"
            assert idle_tx == 0, f"{idle_tx} connection(s) idle in a transaction during {call}"
    finally:
        await observer.dispose()
        await w.engine.dispose()
