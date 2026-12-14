"""Detailed view names the model behind every step.

Each agent step and purpose writes ONE ``llm_step_models`` trace row when it
ends, naming every model it called — in order, with its role (primary /
backup N / via chain) — written by ``backend.agents.llm``'s ``ModelStep``.
The retry / switch / skip / regeneration rows name models by display name.
The row's token ``usage`` is persisted always (admin audit data) but streamed
only to a DEBUG turn, and never returned on reload; nothing streams without
Detailed view or DEBUG.

Driven through the engine (``run_agent_with_retry_fallback`` /
``synthesise_tool_calls``) and through every purpose's real entry point:
routing + a persona's run + a consult (one ``Supervisor.run``), the guard,
the title generator, the Admin Assistant (and its WebSocket), a skill
description, wrapper discovery and an operation autofill, and an automation
AI step — mocking only ``resolve_model`` and the MCP call.
"""

from __future__ import annotations

import os
import uuid
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.agents.llm import Backup, debug_mode_ctx, model_step, run_agent_with_retry_fallback
from backend.agents.supervisor import Supervisor, synthesise_tool_calls
from backend.constants import TITLE_TRACE_SEQUENCE
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    TraceEventType,
)
from backend.db.models.governance import AgentTraceEvent
from backend.providers.labels import ModelLabel, model_label, tag_model
from backend.tests.fixtures.model_lists import set_system_models
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_fallback_walk import _Script
from backend.tests.integration.test_persona_consult import (
    _b,
    _build_world,
    _consult,
    _make_mcp_server,
    _manifest,
    _mcp_ok,
    _set_supervisor_model,
)
from backend.tests.integration.test_stream_reset import (
    _CALLS,
    BACKUP_ANSWER,
    _Client,
    _loop_world,
    _LoopModel,
    _run_loop,
    _StreamScript,
)

# These tests script "an attempt, its one retry, then the
# backup" — test doubles run with one retry (`one_retry_test_doubles`).
pytestmark = pytest.mark.usefixtures("one_retry_test_doubles")


ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
STEP = TraceEventType.LLM_STEP_MODELS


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


class _Rows:
    """Captures every trace row the engine writes — ``write_trace_event``
    and the step row's own ``write_trace_event_streamed_as`` — in order."""

    def __init__(self) -> None:
        self.all: list[tuple[TraceEventType, dict | None]] = []
        self.steps: list[dict] = []
        self.streamed: list[dict] = []
        self.sequences: list[int] = []

    def write(self, audit_event_id, sequence, event_type, actor, payload=None):
        self.all.append((event_type, payload))
        self.sequences.append(sequence)

    def write_step(self, audit_event_id, sequence, event_type, actor, payload, stream_payload):
        self.all.append((event_type, payload))
        self.sequences.append(sequence)
        self.steps.append(payload)
        self.streamed.append(stream_payload)

    def of(self, event_type: TraceEventType) -> list[dict]:
        return [p for t, p in self.all if t == event_type]

    def __enter__(self) -> _Rows:
        self._patches = [
            patch("backend.agents.llm.write_trace_event", side_effect=self.write),
            patch("backend.agents.llm.write_trace_event_streamed_as", side_effect=self.write_step),
            patch("backend.agents.llm.random.uniform", return_value=0.001),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in reversed(self._patches):
            p.stop()


def _labelled(model: Any, display: str, provider: str = "Acme AI") -> Any:
    tag_model(
        model, ModelLabel(display_name=display, identifier=model.model_name, provider=provider)
    )
    return model


def _names(step: dict) -> list[tuple]:
    return [
        (m["display_name"], m["role"], m.get("backup_position"), m.get("via_chain"))
        for m in step["models"]
    ]


async def _engine(primary: Any, backups: list[Backup], *, purpose: str = "route") -> _Rows:
    with _Rows() as rows:
        try:
            await run_agent_with_retry_fallback(
                Agent(primary, output_type=str),
                "hello",
                backups=backups,
                audit_event_id=uuid.uuid4(),
                seq=[0],
                actor="supervisor",
                agent_purpose=purpose,
            )
        except Exception:  # noqa: BLE001 — some tests assert the rows of a failed step
            pass
    return rows


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_call_writes_exactly_one_row_naming_its_model():
    primary = _labelled(_Script("claude-opus-4-7", ["routed"]).model(), "Claude Opus 4.7")
    rows = await _engine(primary, [])
    assert len(rows.steps) == 1
    step = rows.steps[0]
    assert step["purpose"] == "route"
    assert step["models"] == [
        {
            "display_name": "Claude Opus 4.7",
            "identifier": "claude-opus-4-7",
            "provider": "Acme AI",
            "role": "primary",
            "calls": 1,
            "retries": 0,
            "failed": False,
        }
    ]
    # The persisted row always carries the usage, one entry per model.
    assert len(step["usage"]) == 1 and step["usage"][0]["requests"] == 1
    # The step row is the step's last row and takes the next sequence.
    assert rows.all[-1][0] == STEP and rows.sequences == sorted(set(rows.sequences))


@pytest.mark.asyncio
async def test_a_mid_loop_fallback_names_both_models_in_order_with_their_roles():
    """The primary calls a tool, then fails hard mid-loop; backup 2 (after a
    skipped backup 1) takes the step over. The row names both, in order —
    the primary marked failed — and the switch / skip rows name them by
    display name."""
    calls = {"primary": 0}

    def primary_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        from pydantic_ai.exceptions import ModelHTTPError

        calls["primary"] += 1
        if calls["primary"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="lookup", args={})])
        raise ModelHTTPError(status_code=400, model_name="claude-opus-4-7", body="bad")

    def backup_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="lookup", args={})])
        return ModelResponse(parts=[TextPart("answer from the backup")])

    primary = _labelled(FunctionModel(primary_fn, model_name="claude-opus-4-7"), "Claude Opus 4.7")
    backup_model = FunctionModel(backup_fn, model_name="mistral-large-2411")
    agent = Agent(primary, output_type=str)

    @agent.tool_plain
    def lookup() -> str:
        return "found"

    backups = [
        Backup(name="GPT-5", skip_reason="model_disabled", display_name="GPT-5"),
        Backup(name="mistral-large-2411", model=backup_model, display_name="Mistral Large"),
    ]
    with _Rows() as rows:
        result = await run_agent_with_retry_fallback(
            agent,
            "hello",
            backups=backups,
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="subagent",
            agent_purpose="tool_loop",
        )
    assert result.output == "answer from the backup"
    assert len(rows.steps) == 1
    assert _names(rows.steps[0]) == [
        ("Claude Opus 4.7", "primary", None, None),
        ("Mistral Large", "backup", 2, None),
    ]
    assert [m["failed"] for m in rows.steps[0]["models"]] == [True, False]
    (skip,) = rows.of(TraceEventType.LLM_FALLBACK_SKIPPED)
    assert (skip["model_display_name"], skip["backup_position"]) == ("GPT-5", 1)
    (switch,) = rows.of(TraceEventType.LLM_FALLBACK)
    assert (
        switch["from_model_display_name"],
        switch["to_model_display_name"],
        switch["to_backup_position"],
    ) == ("Claude Opus 4.7", "Mistral Large", 2)


@pytest.mark.asyncio
async def test_a_retry_is_counted_and_its_row_names_the_model_by_display_name():
    primary = _labelled(_Script("claude-opus-4-7", ["busy", "ok"]).model(), "Claude Opus 4.7")
    rows = await _engine(primary, [])
    (retry,) = rows.of(TraceEventType.LLM_RETRYING)
    assert retry["model_display_name"] == "Claude Opus 4.7"
    (model,) = rows.steps[0]["models"]
    assert (model["calls"], model["retries"], model["failed"]) == (2, 1, False)


@pytest.mark.asyncio
async def test_a_backup_from_a_chain_is_named_with_the_chain():
    primary = _labelled(_Script("p", ["bad"]).model(), "Primary")
    backup = Backup(
        name="b", model=_Script("b", ["ok"]).model(), via_chain="EU only", display_name="Llama EU"
    )
    rows = await _engine(primary, [backup])
    assert _names(rows.steps[0]) == [
        ("Primary", "primary", None, None),
        ("Llama EU", "backup", 1, "EU only"),
    ]


@pytest.mark.asyncio
async def test_a_step_whose_every_model_failed_still_names_them():
    """Never skip a model that was called — even when the step failed."""
    primary = _labelled(_Script("p", ["busy", "busy"]).model(), "Primary")
    backup = Backup(name="b", model=_Script("b", ["bad"]).model(), display_name="Backup")
    rows = await _engine(primary, [backup])
    assert _names(rows.steps[0]) == [
        ("Primary", "primary", None, None),
        ("Backup", "backup", 1, None),
    ]
    assert [m["failed"] for m in rows.steps[0]["models"]] == [True, True]


@pytest.mark.asyncio
async def test_a_regeneration_on_a_backup_is_named():
    """The answer drops mid-stream and is regenerated once on backup 1.
    The step's row names the primary then the backup; the regeneration row
    names both by display name."""
    primary = _labelled(_StreamScript("primary", ["drop"]).model(), "Claude Opus 4.7")
    backup = Backup(
        name="b1", model=_StreamScript("b1", [BACKUP_ANSWER]).model(), display_name="Mistral Large"
    )
    with _Client(), _Rows() as rows:
        text = await synthesise_tool_calls(
            primary,
            "q",
            _CALLS,
            message_history=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            backups=[backup],
            actor="subagent",
        )
    assert text == BACKUP_ANSWER
    assert len(rows.steps) == 1
    assert rows.steps[0]["purpose"] == "synthesise"
    assert _names(rows.steps[0]) == [
        ("Claude Opus 4.7", "primary", None, None),
        ("Mistral Large", "backup", 1, None),
    ]
    (regen,) = rows.of(TraceEventType.LLM_STREAM_REGENERATED)
    assert (regen["from_model_display_name"], regen["to_model_display_name"]) == (
        "Claude Opus 4.7",
        "Mistral Large",
    )


@pytest.mark.asyncio
async def test_an_explicit_step_gathers_its_calls_and_another_purpose_gets_its_own_row():
    """``model_step`` (a persona's run): two wrapper calls of the step's
    purpose share ONE row; a call of another purpose inside it (the guard)
    writes its own."""
    seq = [0]
    audit_event_id = uuid.uuid4()
    a = _labelled(_Script("a", ["one", "two"]).model(), "Model A")
    guard = _labelled(_Script("g", ["ok"]).model(), "Guard Model")
    with (
        _Rows() as rows,
        model_step(
            "tool_loop",
            agent_purpose="tool_loop",
            audit_event_id=audit_event_id,
            seq=seq,
            actor="subagent",
        ),
    ):
        for purpose, model in (("tool_loop", a), ("policy_guard", guard), ("tool_loop", a)):
            await run_agent_with_retry_fallback(
                Agent(model, output_type=str),
                "x",
                audit_event_id=audit_event_id,
                seq=seq,
                actor="subagent",
                agent_purpose=purpose,
            )
    assert [(s["purpose"], _names(s)) for s in rows.steps] == [
        ("policy_guard", [("Guard Model", "primary", None, None)]),
        ("tool_loop", [("Model A", "primary", None, None)]),
    ]
    assert rows.steps[1]["models"][0]["calls"] == 2
    assert seq[0] == 2


@pytest.mark.asyncio
async def test_usage_streams_only_with_debug_but_is_always_persisted():
    model = _labelled(_Script("m", ["ok"]).model(), "Model")
    for debug in (False, True):
        token = debug_mode_ctx.set(debug)
        try:
            rows = await _engine(model, [])
        finally:
            debug_mode_ctx.reset(token)
        (stored,) = rows.steps
        (streamed,) = rows.streamed
        assert "usage" in stored
        assert ("usage" in streamed) is debug
        assert streamed["models"] == stored["models"]


# ---------------------------------------------------------------------------
# The writer: the persisted row keeps the usage, the stream callback gets
# the copy the turn may see
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_persisted_row_keeps_usage_while_the_stream_gets_the_stripped_copy(db):
    from backend.telemetry.writer import _trace_stream_cb, drain_pending_writes

    streamed: list[tuple] = []

    async def _cb(event_type, sequence, actor, payload, ts=None):
        streamed.append((event_type, payload))

    audit_event_id = uuid.uuid4()
    model = _labelled(_Script("m", ["ok"]).model(), "Model")
    token = _trace_stream_cb.set(_cb)
    try:
        await run_agent_with_retry_fallback(
            Agent(model, output_type=str),
            "x",
            audit_event_id=audit_event_id,
            seq=[0],
            agent_purpose="route",
        )
        await drain_pending_writes()
        import asyncio

        await asyncio.sleep(0)
    finally:
        _trace_stream_cb.reset(token)
    row = (
        await db.execute(
            select(AgentTraceEvent).where(
                AgentTraceEvent.audit_event_id == audit_event_id,
                AgentTraceEvent.event_type == STEP.value,
            )
        )
    ).scalar_one()
    assert row.payload["usage"][0]["requests"] == 1
    assert row.payload["models"][0]["display_name"] == "Model"
    (sent,) = [p for t, p in streamed if t == STEP]
    assert "usage" not in sent and sent["models"] == row.payload["models"]


# ---------------------------------------------------------------------------
# Every purpose, through its real entry point
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_writes_one_row_each_for_routing_the_persona_and_its_consult(db):
    """One ``Supervisor.run`` with two personas: the routing call, the
    answering persona's run and the persona it consults each write exactly
    one row naming its own model — the consult's first (it ends first), and
    every row of the turn on its own sequence."""
    w = await _build_world(db)
    supervisor_row = await _make_model_row(db, w)
    await _set_supervisor_model(db, supervisor_row.id)
    from backend.tests.fixtures.persona_access import attach_server, conversation_selecting

    conversation = await conversation_selecting(db, w.user.id, w.persona_a.id, w.persona_b.id)
    sales_server = await _make_mcp_server(db, capability_manifest=_manifest("sales_tool"))
    await attach_server(db, w.persona_a.id, sales_server.id, None)

    outer_n = [0]

    def outer_fn(messages, info):
        outer_n[0] += 1
        if outer_n[0] == 1:
            return _consult(_b(w), "what did we spend?")
        return ModelResponse(parts=[TextPart("Finance says $4,200.")])

    nested_n = [0]

    def nested_fn(messages, info):
        nested_n[0] += 1
        if nested_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])
        return ModelResponse(parts=[TextPart("$4,200.")])

    def supervisor_fn(messages, info):
        return ModelResponse(
            parts=[ToolCallPart(tool_name="route", args={"persona_id": str(w.persona_a.id)})]
        )

    models = {
        w.model_a.id: _labelled(FunctionModel(outer_fn, model_name="sales-m"), "Sales Model"),
        w.model_b.id: _labelled(FunctionModel(nested_fn, model_name="fin-m"), "Finance Model"),
        supervisor_row.id: _labelled(
            FunctionModel(supervisor_fn, model_name="sup-m"), "Supervisor Model"
        ),
    }

    async def _resolve(model_id, _db):
        return models[model_id]

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.supervisor.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        result = await Supervisor().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what did marketing spend?",
            db=db,
            conversation_id=conversation.id,
        )
    assert result.response == "Finance says $4,200."
    events = await _events(db, audit_event_id)
    steps = [e for e in events if e.event_type == STEP.value]
    assert [(e.payload["purpose"], _names(e.payload)) for e in steps] == [
        ("route", [("Supervisor Model", "primary", None, None)]),
        ("consult", [("Finance Model", "primary", None, None)]),
        ("tool_loop", [("Sales Model", "primary", None, None)]),
    ]
    sequences = [e.sequence for e in events]
    assert len(sequences) == len(set(sequences)), sequences
    assert result.next_sequence == max(sequences) + 1


async def _make_model_row(db: AsyncSession, w) -> Any:
    from backend.tests.integration.test_persona_consult import _make_model

    return await _make_model(db, w.provider.id)


async def _events(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
    from backend.telemetry.writer import drain_pending_writes

    await drain_pending_writes()
    return list(
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(AgentTraceEvent.audit_event_id == audit_event_id)
                .order_by(AgentTraceEvent.sequence)
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_a_persona_runs_regeneration_on_its_backup_is_one_row_naming_both(db):
    """A persona's tool loop drops its final answer mid-stream; the backup
    regenerates it from the gathered call. ONE row for the run, naming the
    primary then backup 1 by the display names the expansion read."""
    user, persona, primary_id, backup_id = await _loop_world(db, with_backup=True)
    primary = _LoopModel("primary", answer="unused")
    backup = _LoopModel("backup", answer=BACKUP_ANSWER)
    result, _mcp, audit_event_id = await _run_loop(
        db, user, persona, {primary_id: primary, backup_id: backup}, _Client()
    )
    assert result.final_text == BACKUP_ANSWER
    events = await _events(db, audit_event_id)
    (step,) = [e for e in events if e.event_type == STEP.value]
    assert step.payload["purpose"] == "tool_loop"
    # The primary was built by a patched resolve (no tag: its identifier);
    # the backup's display name comes from the expansion ("Test Model").
    assert _names(step.payload) == [
        ("primary", "primary", None, None),
        ("Test Model", "backup", 1, None),
    ]
    assert step.sequence == max(e.sequence for e in events)
    assert result.next_sequence == step.sequence + 1


@pytest.mark.asyncio
async def test_the_guard_writes_its_own_row(db):
    from pydantic_ai.messages import ToolCallPart as _TCP

    from backend.agents.chat_policy import EffectivePolicy, run_policy_guard

    def fn(messages, info):
        return ModelResponse(
            parts=[_TCP(tool_name="policy_verdict", args={"allowed": True, "reason": "ok"})]
        )

    model = _labelled(FunctionModel(fn, model_name="guard-m"), "Guard Model")
    policy = EffectivePolicy(enabled=True, whitelist=None, blacklist="weather", refusal_message="")
    with _Rows() as rows:
        verdict = await run_policy_guard(
            "hello", policy, model, audit_event_id=uuid.uuid4(), seq=[0]
        )
    assert verdict.allowed is True
    assert [(s["purpose"], _names(s)) for s in rows.steps] == [
        ("policy_guard", [("Guard Model", "primary", None, None)])
    ]


@pytest.mark.asyncio
async def test_the_title_joins_the_first_turns_trace(session_factory):
    from backend.db.models.conversations import Conversation, Message
    from backend.services._conversations_crypto import encrypt_message_content
    from backend.services._conversations_title_generator import generate_title
    from backend.tests.integration.test_persona_routing import (
        _make_model,
        _make_provider,
        _make_user,
    )

    async with session_factory() as s:
        user = await _make_user(s)
        provider = await _make_provider(s)
        row = await _make_model(s, provider.id)
        await set_system_models(s, "title_generator", row.id)
        conv = Conversation(user_id=user.id)
        s.add(conv)
        await s.flush()
        for n, (role, text) in enumerate([("user", "hi"), ("assistant", "hello")]):
            s.add(
                Message(
                    conversation_id=conv.id,
                    sequence=n,
                    role=role,
                    content=await encrypt_message_content(s, text, user.id),
                )
            )
        await s.commit()
    model = _labelled(_Script("title-m", ["Greeting"]).model(), "Title Model")
    audit_event_id = uuid.uuid4()
    try:
        with (
            _Rows() as rows,
            patch(
                "backend.services._conversations_title_generator.resolve_model",
                AsyncMock(return_value=model),
            ),
        ):
            async with session_factory() as s:
                await generate_title(s, conv.id, user.id, audit_event_id=audit_event_id)
    finally:
        async with session_factory() as s:
            await set_system_models(s, "title_generator")
            await s.commit()
    assert [(s["purpose"], _names(s)) for s in rows.steps] == [
        ("title_generation", [("Title Model", "primary", None, None)])
    ]
    assert rows.sequences == [TITLE_TRACE_SEQUENCE]


@pytest.mark.asyncio
async def test_the_admin_assistant_writes_its_row(db):
    from backend.admin_agent.agent import AdminAgent
    from backend.tests.integration.test_persona_routing import (
        _make_model,
        _make_provider,
        _make_user,
    )

    admin = await _make_user(db)
    provider = await _make_provider(db)
    row = await _make_model(db, provider.id)
    await set_system_models(db, "admin_agent", row.id)
    await db.flush()
    model = _labelled(_Script("admin-m", ["Hello admin"]).model(), "Admin Model")
    with (
        _Rows() as rows,
        patch("backend.admin_agent.agent.resolve_model", AsyncMock(return_value=model)),
    ):
        response = await AdminAgent().run(
            prompt="hi", actor=make_actor(admin), audit_event_id=uuid.uuid4(), seq=[0]
        )
    assert response.text == "Hello admin"
    assert [(s["purpose"], _names(s)) for s in rows.steps] == [
        ("admin_assistant", [("Admin Model", "primary", None, None)])
    ]


@pytest.mark.asyncio
async def test_the_admin_side_drafting_calls_write_their_rows(db):
    """Skill description, wrapper discovery and operation autofill — each a
    one-call step on the Admin Assistant's model."""
    from backend.admin_agent.skill_description import SkillDescriptionDraft, draft_skill_description
    from backend.admin_agent.wrapper_discovery import (
        DiscoveredOperation,
        DiscoveryResult,
        discover_from_cli_help,
        discover_single_operation,
    )
    from backend.tests.integration.test_persona_routing import _make_model, _make_provider

    provider = await _make_provider(db)
    row = await _make_model(db, provider.id)
    await set_system_models(db, "admin_agent", row.id)
    await db.flush()

    def _structured(output: Any):
        def fn(messages, info):
            tool = info.output_tools[0]
            return ModelResponse(
                parts=[ToolCallPart(tool_name=tool.name, args=output.model_dump(mode="json"))]
            )

        return fn

    op = DiscoveredOperation(name="get_thing", method="GET", path="/thing", parameters=[])
    outputs = {
        "skill": SkillDescriptionDraft(description="Does a thing."),
        "discover": DiscoveryResult(operations=[op], notes=[]),
        "single": op,
    }
    audit_event_id = uuid.uuid4()
    seq = [0]
    for key, call in (
        (
            "skill",
            lambda: draft_skill_description(
                tool_name="t",
                tool_description=None,
                tool_input_schema=None,
                db=db,
                audit_event_id=audit_event_id,
                seq=seq,
            ),
        ),
        (
            "discover",
            lambda: discover_from_cli_help(
                "usage: thing get",
                db,
                audit_event_id=audit_event_id,
                seq=seq,
            ),
        ),
        (
            "single",
            lambda: discover_single_operation(
                operation_name="get_thing",
                base_url="https://api.example.com",
                transport="http",
                api_name=None,
                hint=None,
                db=db,
                audit_event_id=audit_event_id,
                seq=seq,
            ),
        ),
    ):
        model = _labelled(FunctionModel(_structured(outputs[key]), model_name="adm"), "Admin Model")
        with (
            _Rows() as rows,
            patch(
                "backend.admin_agent.skill_description.resolve_model", AsyncMock(return_value=model)
            ),
            patch(
                "backend.admin_agent.wrapper_discovery.resolve_model", AsyncMock(return_value=model)
            ),
        ):
            await call()
        assert [(s["purpose"], _names(s)) for s in rows.steps] == [
            (
                {
                    "skill": "skill_description_draft",
                    "discover": "wrapper_discovery",
                    "single": "operation_autofill",
                }[key],
                [("Admin Model", "primary", None, None)],
            )
        ]


@pytest.mark.asyncio
async def test_an_automation_step_writes_its_row_into_the_run_trace(db):
    """An automation AI step (a ``free_prompt`` step, the persona's run)
    writes the run's row into its own audit trace."""
    from backend.automations.ai_step_dispatch import run_free_prompt_step

    w = await _build_world(db)
    await _set_supervisor_model(db, w.model_a.id)

    def fn(messages, info):
        return ModelResponse(parts=[TextPart("step output")])

    model = _labelled(FunctionModel(fn, model_name="sales-m"), "Sales Model")
    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", AsyncMock(return_value=model)),
        patch("backend.automations.ai_step_dispatch.resolve_model", AsyncMock(return_value=model)),
    ):
        result = await run_free_prompt_step(
            db,
            owner_id=w.user.id,
            audit_event_id=audit_event_id,
            persona_id=w.persona_a.id,
            prompt="summarise",
        )
    assert result.response == "step output"
    steps = [e for e in await _events(db, audit_event_id) if e.event_type == STEP.value]
    assert [(e.payload["purpose"], _names(e.payload)) for e in steps] == [
        ("tool_loop", [("Sales Model", "primary", None, None)])
    ]


# ---------------------------------------------------------------------------
# resolve_model tags what it builds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_model_tags_the_model_with_its_display_name_and_provider(db):
    from backend.providers.registry import clear_model_cache, resolve_model
    from backend.tests.integration.test_persona_routing import _make_model, _make_provider

    provider = await _make_provider(db)
    row = await _make_model(db, provider.id)
    row.display_name = "Claude Opus 4.7"
    await db.flush()
    clear_model_cache()
    try:
        built = await resolve_model(row.id, db)
    finally:
        clear_model_cache()
    # The tag also carries the model's tool result limit (here the
    # no-context-window default).
    assert model_label(built) == ModelLabel(
        display_name="Claude Opus 4.7",
        identifier=row.model_identifier,
        provider=provider.name,
        tool_result_chars=16 * 1024,
        # And the window / answer reserve / id the history is fitted to.
        context_window=row.context_window,
        max_output_tokens=row.max_output_tokens,
        model_id=str(row.id),
    )


@pytest.mark.asyncio
async def test_a_failed_consult_summary_leaves_every_sequence_unique(db):
    """A consulted persona stops at the shared step limit
    and its summary FAILS (a hard provider error on every model). The
    summary's own rows (its `llm_step_models`) were written; the graceful
    error rows that follow must not reuse their sequences."""
    from pydantic_ai.exceptions import ModelHTTPError

    from backend.constants import CONSULT_PERSONA_GENERIC_ERROR
    from backend.tests.integration.test_persona_consult import _consultable_for

    w = await _build_world(db)
    # Calibrated to a hard limit of 5 (the outer persona's own).
    w.persona_a.automation_tool_call_hard_limit = 5
    await db.flush()
    outer_n = [0]

    def outer_fn(messages, info):
        outer_n[0] += 1
        if outer_n[0] <= 3:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="sales-skill", args={"n": outer_n[0]})]
            )
        if outer_n[0] == 4:
            return _consult(_b(w), "check two things")
        return ModelResponse(parts=[TextPart("outer done")])

    def nested_fn(messages, info):
        return ModelResponse(parts=[ToolCallPart(tool_name="finance_tool", args={})])

    async def nested_stream_fn(messages, info):
        raise ModelHTTPError(status_code=400, model_name="fin-m", body="bad")
        yield ""  # pragma: no cover — makes this an async generator

    async def _resolve(model_id, _db):
        if model_id == w.model_a.id:
            return FunctionModel(outer_fn)
        return FunctionModel(nested_fn, stream_function=nested_stream_fn, model_name="fin-m")

    audit_event_id = uuid.uuid4()
    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_ok),
    ):
        await w.outer().run(
            user_id=w.user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do three things then consult",
            db=db,
            consultable=_consultable_for(w),
        )
    events = await _events(db, audit_event_id)
    summary = [
        e for e in events if e.event_type == STEP.value and e.payload["purpose"] == "synthesise"
    ]
    assert len(summary) == 1 and summary[0].payload["models"][0]["failed"] is True
    errors = [e for e in events if e.event_type == TraceEventType.ERROR.value]
    assert [e.payload["error"] for e in errors] == [CONSULT_PERSONA_GENERIC_ERROR]
    sequences = [e.sequence for e in events]
    assert len(sequences) == len(set(sequences)), sequences


def test_a_step_with_an_audit_id_but_no_seq_says_why_it_wrote_no_row(caplog):
    """An audit id without a sequence counter is a miswired
    caller — the row is not written, and a WARNING says so."""
    from backend.agents.llm import ModelStep

    step = ModelStep(
        purpose="route",
        agent_purpose="route",
        audit_event_id=uuid.uuid4(),
        seq=None,
        actor="supervisor",
    )
    step.begin(_labelled(_Script("m", ["ok"]).model(), "Model"))
    caplog.set_level("WARNING", logger="backend.agents.llm")
    with patch("backend.agents.llm.write_trace_event_streamed_as") as written:
        step.write()
    written.assert_not_called()
    assert any("without a seq counter" in r.getMessage() for r in caplog.records)
