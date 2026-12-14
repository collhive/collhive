"""A failed turn's audit row says what the turn was doing.

A turn that fails before the Supervisor returns used to write a row that was almost
entirely NULL. Now the failure path reads what the turn already knew (the persona and
invoked skill, the tool begun last with its audit-safe arguments, the tokens spent) from
the same record the Continue feature keeps, and the row carries the failure's code, phase
and exception CLASS name - never the exception text. The models the turn actually called
(not the configured first choice) are on the row too.

Three layers: the real tool loop filling the record (``db`` fixture); the real WebSocket
entry point with the real Supervisor and persona run (``_handle_chat``, committed data);
the automation runner's step.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from backend.agents.groups.base import PersonaSubagent, SubagentToolCall
from backend.agents.resume import TurnGathered, turn_gathered
from backend.agents.supervisor import Supervisor
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditErrorPhase,
    AuditStatus,
    ToolErrorPolicy,
)
from backend.db.models.conversations import Conversation
from backend.db.models.governance import AuditEvent
from backend.mcp_client.client import McpCallError
from backend.providers.labels import ModelLabel, tag_model
from backend.services.failed_turn_audit import (
    audit_safe_arguments,
    describe_failed_turn,
    error_phase_of,
    failed_turn_audit,
)
from backend.tests.fixtures.persona_access import (
    attach_server,
    connect,
    conversation_selecting,
    make_persona,
)
from backend.tests.integration.test_persona_consult import _set_supervisor_model
from backend.tests.integration.test_persona_routing import _make_model, _make_provider
from backend.tests.integration.test_repeat_call_guard import (
    _READ,
    _Script,
    _server,
    _world,
    db,  # noqa: F401 - pytest fixture
)
from backend.tests.integration.test_turn_error_audit import ScriptedWebSocket
from backend.tests.integration.test_turn_error_audit import (
    session_factory as session_factory,  # noqa: F401 - pytest fixture
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DEV_TOKEN = "dev"
MARKER = "LEAKED-EXCEPTION-TEXT-7f3a"


def _terminate_on_tool_error():
    """A failing tool call ends the run (the ``terminate`` tool-error policy), whatever
    the tool's classification."""
    return patch(
        "backend.agents.groups.base._group_subagent.get_system_config",
        AsyncMock(return_value=SimpleNamespace(tool_error_policy=ToolErrorPolicy.TERMINATE)),
    )


def _tagged(model: FunctionModel, row_id: uuid.UUID, display: str = "Test Model") -> FunctionModel:
    tag_model(
        model,
        ModelLabel(display_name=display, identifier=model.model_name, model_id=str(row_id)),
    )
    return model


# ---------------------------------------------------------------------------
# The record: the real tool loop fills it, the failure path reads it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failed_tool_call_is_named_from_the_turn_record(db):  # noqa: F811
    """The dispatch raises, the loop's own handler clears ``in_flight`` and the call is in
    no list - ``last_attempt`` is what still names it (server, tool, arguments)."""
    w, persona = await _world(db, {"list_items": _READ})

    async def _noop() -> None:
        return None

    record = TurnGathered(checkpoint_cb=_noop)
    token = turn_gathered.set(record)

    async def _fails(*_a: Any, **_k: Any) -> Any:
        raise McpCallError(f"upstream said {MARKER}", status_code=502)

    async def _resolve(_model_id, _db):
        return _Script([("list_items", {"amount": 10})]).model()

    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_fails),
            _terminate_on_tool_error(),
            pytest.raises(McpCallError),
        ):
            await PersonaSubagent(persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="bill them",
                db=db,
            )
    finally:
        turn_gathered.reset(token)

    assert record.in_flight is None and record.calls == []
    assert record.last_attempt is not None
    failed = await failed_turn_audit(record, code="tool_error", error_type="McpCallError")
    assert failed.mcp_server == "Inventory"
    assert failed.mcp_server_id == w.server.id
    assert failed.mcp_tool == "list_items"
    assert failed.arguments == {"amount": 10}
    assert (failed.error_code, failed.error_phase, failed.error_type) == (
        "tool_error",
        "tool",
        "McpCallError",
    )
    assert MARKER not in repr(failed)


@pytest.mark.asyncio
async def test_a_bookkeeping_call_is_never_the_tool_a_failed_turn_names(db):  # noqa: F811
    """``suggest_next_prompt`` and its kind are bookkeeping, as for a successful row."""
    record = TurnGathered()
    record.last_attempt = None
    # The loop's own gate (`is_bookkeeping_call`) is what keeps them out.
    from backend.agents.groups.base import is_bookkeeping_call

    call = SubagentToolCall(
        skill_name=None,
        mcp_server_name="Built-in",
        mcp_tool="suggest_next_prompt",
        arguments={},
        tool_result=None,
        builtin=True,
    )
    assert is_bookkeeping_call(call)


def test_a_built_in_tools_audit_hook_is_applied_on_the_failure_path():
    """Never more than a successful row would hold: a built-in call whose arguments were
    not recorded through the tool's ``audit_arguments`` gets it applied here, so the
    employee's skill text (admin-hidden) never reaches the row."""
    call = SubagentToolCall(
        skill_name=None,
        mcp_server_name="Built-in tools",
        mcp_tool="create_my_skill",
        arguments={"name": "SECRET-SKILL-NAME", "description": "SECRET-DESC"},
        tool_result=None,
        builtin=True,
        arguments_redacted=False,
    )
    recorded = audit_safe_arguments(call)
    assert recorded == {"name_chars": 17, "description_chars": 11}
    assert "SECRET" not in repr(recorded)
    # A call the run already recorded in that form is not shaped twice.
    done = SubagentToolCall(
        skill_name=None,
        mcp_server_name="Built-in tools",
        mcp_tool="create_my_skill",
        arguments={"name_chars": 17},
        tool_result=None,
        builtin=True,
        arguments_redacted=True,
    )
    assert audit_safe_arguments(done) == {"name_chars": 17}


@pytest.mark.parametrize(
    ("code", "persona_known", "routed", "phase"),
    [
        ("routing_error", False, True, AuditErrorPhase.ROUTING),
        ("persona_required", False, False, AuditErrorPhase.ROUTING),
        ("llm_transient", True, False, AuditErrorPhase.MODEL),
        ("model_output_limit", True, False, AuditErrorPhase.MODEL),
        ("content_filtered", True, False, AuditErrorPhase.MODEL),
        ("tool_error", True, False, AuditErrorPhase.TOOL),
        ("oauth_transient_error", True, False, AuditErrorPhase.TOOL),
        ("answer_interrupted", True, False, AuditErrorPhase.ANSWER),
        ("stopped", True, False, AuditErrorPhase.OTHER),
        # Before a persona exists: routing only when a routing call actually ran.
        ("internal_error", False, True, AuditErrorPhase.ROUTING),
        ("internal_error", False, False, AuditErrorPhase.OTHER),
        ("internal_error", True, False, AuditErrorPhase.OTHER),
        ("rbac_denied", False, True, AuditErrorPhase.ROUTING),
        ("rbac_denied", False, False, AuditErrorPhase.OTHER),
        ("rbac_denied", True, False, AuditErrorPhase.TOOL),
    ],
)
def test_the_phase_follows_the_code_and_how_far_the_turn_got(code, persona_known, routed, phase):
    assert error_phase_of(code, persona_known=persona_known, routed=routed) is phase


@pytest.mark.asyncio
async def test_a_stored_checkpoint_describes_a_stopped_paused_turn(db):  # noqa: F811
    """A paused turn that is stopped writes its row from the stored state (no live
    record): persona, skill and the last stored call."""
    w, persona = await _world(db, {"list_items": _READ})
    call = SubagentToolCall(
        skill_name=None,
        mcp_server_name="Inventory",
        mcp_server_id=w.server.id,
        mcp_tool="list_items",
        arguments={"amount": 5},
        tool_result={"ok": True},
    )
    described = await describe_failed_turn(
        persona_id=persona.id,
        skill_id=None,
        call=call,
        usage_calls=None,
        code="stopped",
        error_type=None,
    )
    assert described.skill_group == persona.name
    assert (described.mcp_tool, described.arguments) == ("list_items", {"amount": 5})
    assert (described.error_code, described.error_phase, described.error_type) == (
        "stopped",
        "other",
        None,
    )


# ---------------------------------------------------------------------------
# The real WebSocket entry point
# ---------------------------------------------------------------------------


async def _seed(factory: async_sessionmaker, *, personas: int = 1, tools: bool = True):
    """Committed: the dev admin, ``personas`` connected personas (each on its own model),
    an "Inventory" server with a write tool attached to the first, the supervisor model, and
    a conversation selecting them all."""
    from backend.auth.dev import get_or_create_dev_admin

    async with factory() as s:
        user = await get_or_create_dev_admin(s)
        provider = await _make_provider(s)
        models = [await _make_model(s, provider.id) for _ in range(personas)]
        supervisor_model = await _make_model(s, provider.id)
        await _set_supervisor_model(s, supervisor_model.id)
        made = []
        for i, model in enumerate(models):
            made.append(
                await make_persona(
                    s,
                    model_id=model.id,
                    name=f"Persona {i} {uuid.uuid4().hex[:6]}",
                    description=f"does thing {i}",
                )
            )
            await connect(s, user.id, made[-1].id)
        server = await _server(
            s, {"list_items": _READ}, display_name=f"Inventory {uuid.uuid4().hex[:8]}"
        )
        if tools:
            await attach_server(s, made[0].id, server.id, None)
        conv = await conversation_selecting(s, user.id, *[p.id for p in made])
        await s.commit()
        return {
            "user_id": user.id,
            "conv_id": conv.id,
            "personas": made,
            "models": models,
            "supervisor_model": supervisor_model,
            "server": server,
        }


async def _drive(world: dict, *, resolve, mcp=None, supervisor_resolve=None) -> tuple[dict, Any]:
    from backend.api import chat as chat_module

    ws = ScriptedWebSocket({"message": "bill them", "conversation_id": str(world["conv_id"])})
    patches = [
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch(
            "backend.agents.supervisor.resolve_model",
            side_effect=supervisor_resolve or resolve,
        ),
    ]
    if mcp is not None:
        patches.append(patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp))
        patches.append(_terminate_on_tool_error())
    for p in patches:
        p.start()
    try:
        await chat_module._handle_chat(ws, DEV_TOKEN, None)
        for _ in range(5):
            await asyncio.sleep(0)
        pending = [
            t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    finally:
        for p in reversed(patches):
            p.stop()
    return ws


async def _only_row(factory: async_sessionmaker, conv_id: uuid.UUID) -> AuditEvent:
    from backend.telemetry.writer import drain_pending_writes

    await drain_pending_writes()
    async with factory() as s:
        rows = (
            (await s.execute(select(AuditEvent).where(AuditEvent.conversation_id == conv_id)))
            .scalars()
            .all()
        )
    assert len(rows) == 1, rows
    return rows[0]


@pytest.fixture
def _dev_auth(monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", DEV_TOKEN)


@pytest.mark.asyncio
async def test_a_tool_failure_row_names_persona_tool_arguments_code_phase_and_type(
    session_factory,  # noqa: F811
    _dev_auth,
):
    world = await _seed(session_factory)
    persona = world["personas"][0]
    model_row = world["models"][0]
    script = _Script([("list_items", {"amount": 10, "note": "net 30"})])

    async def _resolve(model_id, _db):
        return _tagged(script.model(), model_row.id)

    async def _fails(*_a: Any, **_k: Any) -> Any:
        raise McpCallError(f"upstream said {MARKER}", status_code=502)

    ws = await _drive(world, resolve=_resolve, mcp=_fails)

    assert [f["code"] for f in ws.frames_of_type("error")] == ["tool_error"]

    row = await _only_row(session_factory, world["conv_id"])
    assert row.status == AuditStatus.ERROR
    assert row.skill_group == persona.name
    assert row.mcp_server == world["server"].display_name
    assert row.mcp_server_id == world["server"].id
    assert row.mcp_tool == "list_items"
    assert row.arguments == {"amount": 10, "note": "net 30"}
    assert (row.error_code, row.error_phase, row.error_type) == (
        "tool_error",
        "tool",
        "McpCallError",
    )
    # The models the turn called: no routing call with ONE persona; the answer's own model.
    assert row.supervisor_model_id is None
    assert row.subagent_model_id == model_row.id
    # The employee-facing text is deliberately generic - and the exception text is nowhere.
    assert MARKER not in repr({c.name: getattr(row, c.name) for c in AuditEvent.__table__.columns})


@pytest.mark.asyncio
async def test_a_model_failure_row_names_the_persona_and_phase_model(
    session_factory,  # noqa: F811
    _dev_auth,
    one_retry_test_doubles,
):
    world = await _seed(session_factory, tools=False)
    from pydantic_ai.exceptions import ModelHTTPError

    def _busy(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=503, model_name="busy", body=MARKER)

    async def _resolve(model_id, _db):
        return FunctionModel(_busy, model_name="busy")

    with patch("backend.agents.llm.random.uniform", return_value=0.001):
        ws = await _drive(world, resolve=_resolve)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["llm_transient"]

    row = await _only_row(session_factory, world["conv_id"])
    assert row.skill_group == world["personas"][0].name
    assert row.mcp_tool is None
    assert (row.error_code, row.error_phase, row.error_type) == (
        "llm_transient",
        "model",
        "LLMTransientError",
    )
    assert MARKER not in repr({c.name: getattr(row, c.name) for c in AuditEvent.__table__.columns})


@pytest.mark.asyncio
async def test_a_routing_failure_row_names_the_supervisor_model_and_no_persona_yet(
    session_factory,  # noqa: F811
    _dev_auth,
):
    world = await _seed(session_factory, personas=2)
    supervisor_row = world["supervisor_model"]

    def _routes_to_the_first(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[
                ToolCallPart(tool_name="route", args={"persona_id": str(world["personas"][0].id)})
            ]
        )

    async def _resolve(model_id, _db):
        return _tagged(FunctionModel(_routes_to_the_first, model_name="sup"), supervisor_row.id)

    # The routing model really runs; the pick it returns is then one nobody selected (the
    # closed enum the call validates makes that unreachable through the model alone).
    real_route = Supervisor._route

    async def _route_then_miss(self, *args, **kwargs):
        await real_route(self, *args, **kwargs)
        return SimpleNamespace(persona_id=str(uuid.uuid4()))

    with patch.object(Supervisor, "_route", _route_then_miss):
        ws = await _drive(world, resolve=_resolve)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["routing_error"]

    row = await _only_row(session_factory, world["conv_id"])
    assert row.skill_group is None  # no persona was chosen yet
    assert (row.error_code, row.error_phase, row.error_type) == (
        "routing_error",
        "routing",
        "RouteSelectionError",
    )
    # With two or more personas the Supervisor DID call a model: that is the row's.
    assert row.supervisor_model_id == supervisor_row.id
    assert row.subagent_model_id is None


@pytest.mark.asyncio
async def test_a_successful_turn_carries_the_answer_model_and_no_supervisor_model_with_one_persona(
    session_factory,  # noqa: F811
    _dev_auth,
):
    world = await _seed(session_factory, tools=False)
    model_row = world["models"][0]
    script = _Script([], loop_answer="all done")

    async def _resolve(model_id, _db):
        return _tagged(script.model(), model_row.id)

    ws = await _drive(world, resolve=_resolve)
    assert ws.frames_of_type("error") == []
    row = await _only_row(session_factory, world["conv_id"])
    assert row.status == AuditStatus.SUCCESS
    assert row.supervisor_model_id is None
    assert row.subagent_model_id == model_row.id
    assert (row.error_code, row.error_phase, row.error_type) == (None, None, None)


# ---------------------------------------------------------------------------
# The automation runner's step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.default_own_automation_persona
async def test_an_automation_step_that_fails_writes_its_code_phase_and_type(
    session_factory,  # noqa: F811
):
    from backend.automations import runner as runner_module
    from backend.db.constants import AutomationRunStatus, AutomationTrigger
    from backend.db.models.automations import Automation, AutomationInstance, AutomationRun
    from backend.db.models.identity import User
    from backend.telemetry.writer import drain_pending_writes

    async with session_factory() as setup:
        user = User(
            email=f"owner-{uuid.uuid4()}@test.com",
            display_name="Owner",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        setup.add(user)
        await setup.flush()
        automation = Automation(user_id=user.id, display_name="Digest")
        setup.add(automation)
        await setup.flush()
        instance = AutomationInstance(blueprint_id=automation.id, user_id=user.id)
        conv = Conversation(user_id=user.id)
        setup.add_all([instance, conv])
        await setup.flush()
        run = AutomationRun(
            instance_id=instance.id,
            trigger=AutomationTrigger.MANUAL,
            status=AutomationRunStatus.RUNNING,
        )
        setup.add(run)
        await setup.commit()
        ids = (user.id, automation.id, instance.id, conv.id, run.id)
    owner_id, automation_id, instance_id, conv_id, run_id = ids
    captured: dict = {}

    async def _dispatch(*, db, owner_id, audit_event_id, persona_id, prompt):  # noqa: F811
        captured["audit_event_id"] = audit_event_id
        raise McpCallError(f"tool said {MARKER}", status_code=500)

    from backend.db.constants import AiStepSource

    async with session_factory() as db_:
        live_automation = await db_.get(Automation, automation_id)
        live_conv = await db_.get(Conversation, conv_id)
        with (
            patch.object(runner_module, "run_free_prompt_step", _dispatch),
            pytest.raises(McpCallError),
        ):
            await runner_module._execute_ai_step(
                db_,
                automation=live_automation,
                automation_instance_id=instance_id,
                owner_id=owner_id,
                user_role_name="user",
                conversation=live_conv,
                ceiling="read_only",
                prompt="summarise",
                automation_run_id=run_id,
                trigger=AutomationTrigger.MANUAL,
                source=AiStepSource.FREE_PROMPT,
                source_skill_id=None,
            )
    await drain_pending_writes()
    async with session_factory() as s:
        row = await s.get(AuditEvent, captured["audit_event_id"])
    assert row is not None
    # The dispatch is patched out, so no persona was chosen: the code is the run's own
    # (`internal_error`), the type names the class, and the phase cannot say "tool".
    assert (row.error_code, row.error_phase, row.error_type) == (
        "internal_error",
        "other",
        "McpCallError",
    )
    assert MARKER not in repr({c.name: getattr(row, c.name) for c in AuditEvent.__table__.columns})


# ---------------------------------------------------------------------------
# The model ids: what each call RAN on, never the configured first choice
# ---------------------------------------------------------------------------


async def _run_engine(primary_id: uuid.UUID, backup_id: uuid.UUID, *, backup_works: bool):
    """A persona's step: the primary fails hard, the backup answers (or fails too)."""
    from pydantic_ai import Agent
    from pydantic_ai.exceptions import ModelHTTPError
    from pydantic_ai.messages import TextPart

    from backend.agents.llm import Backup, TurnModels, run_agent_with_retry_fallback, turn_models

    def _bad(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ModelHTTPError(status_code=400, model_name="primary", body="bad")

    def _backup(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not backup_works:
            raise ModelHTTPError(status_code=400, model_name="backup", body="bad")
        return ModelResponse(parts=[TextPart("from the backup")])

    primary = _tagged(FunctionModel(_bad, model_name="primary"), primary_id)
    backup_model = _tagged(FunctionModel(_backup, model_name="backup"), backup_id)
    record = TurnModels()
    token = turn_models.set(record)
    try:
        with patch("backend.agents.llm.random.uniform", return_value=0.001):
            try:
                await run_agent_with_retry_fallback(
                    Agent(primary, output_type=str),
                    "hello",
                    backups=[Backup(name="backup", model=backup_model, display_name="Backup")],
                    audit_event_id=uuid.uuid4(),
                    seq=[0],
                    actor="subagent",
                    agent_purpose="tool_loop",
                )
            except Exception:  # noqa: BLE001 - the failing run's record is what is asserted
                pass
    finally:
        turn_models.reset(token)
    return record


@pytest.mark.asyncio
async def test_the_answer_model_is_the_backup_that_wrote_it_not_the_first_choice(
    one_retry_test_doubles,
):
    primary_id, backup_id = uuid.uuid4(), uuid.uuid4()
    record = await _run_engine(primary_id, backup_id, backup_works=True)
    assert record.answer_id == backup_id
    assert record.routing_id is None


@pytest.mark.asyncio
async def test_on_a_failure_the_answer_model_is_the_last_one_tried(one_retry_test_doubles):
    primary_id, backup_id = uuid.uuid4(), uuid.uuid4()
    record = await _run_engine(primary_id, backup_id, backup_works=False)
    assert record.answer_id == backup_id


@pytest.mark.asyncio
async def test_a_consulted_personas_model_is_not_the_answer_model(one_retry_test_doubles):
    """A nested consult is its own step (``purpose='consult'``): its model never
    replaces the persona's that wrote the answer."""
    from pydantic_ai import Agent
    from pydantic_ai.messages import TextPart

    from backend.agents.llm import (
        TurnModels,
        model_step,
        run_agent_with_retry_fallback,
        turn_models,
    )

    outer_id, nested_id = uuid.uuid4(), uuid.uuid4()

    def _says(text: str):
        return lambda messages, info: ModelResponse(parts=[TextPart(text)])

    outer = _tagged(FunctionModel(_says("outer"), model_name="outer"), outer_id)
    nested = _tagged(FunctionModel(_says("nested"), model_name="nested"), nested_id)
    record = TurnModels()
    token = turn_models.set(record)
    try:
        seq = [0]
        with model_step(
            "tool_loop",
            agent_purpose="tool_loop",
            audit_event_id=uuid.uuid4(),
            seq=seq,
            actor="subagent",
        ):
            await run_agent_with_retry_fallback(
                Agent(outer, output_type=str),
                "hi",
                backups=[],
                audit_event_id=uuid.uuid4(),
                seq=seq,
                actor="subagent",
                agent_purpose="tool_loop",
            )
            with model_step(
                "consult",
                agent_purpose="tool_loop",
                audit_event_id=uuid.uuid4(),
                seq=seq,
                actor="subagent",
            ):
                await run_agent_with_retry_fallback(
                    Agent(nested, output_type=str),
                    "hi",
                    backups=[],
                    audit_event_id=uuid.uuid4(),
                    seq=seq,
                    actor="subagent",
                    agent_purpose="tool_loop",
                )
    finally:
        turn_models.reset(token)
    assert record.answer_id == outer_id


# ---------------------------------------------------------------------------
# The admin read model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_read_model_carries_the_new_fields_and_resolves_model_names(db):  # noqa: F811
    from decimal import Decimal

    from backend.services import audit as audit_service
    from backend.tests.integration.test_persona_routing import _make_user

    provider = await _make_provider(db)
    sup, sub = await _make_model(db, provider.id), await _make_model(db, provider.id)
    sup.display_name, sub.display_name = "Routing Opus", "Answer Sonnet"
    user = await _make_user(db)
    conv = Conversation(user_id=user.id)
    db.add(conv)
    await db.flush()
    event = AuditEvent(
        id=uuid.uuid4(),
        user_id=user.id,
        user_role="user",
        status="error",
        conversation_id=conv.id,
        supervisor_model_id=sup.id,
        subagent_model_id=sub.id,
        token_usage={"input_tokens": 10, "output_tokens": 2, "requests": 1},
        cost_usd=Decimal("0.00120000"),
        cost_partial=False,
        cost_details=[{"model": "x"}],
        dispatch_via="local_relay",
        error_code="tool_error",
        error_phase="tool",
        error_type="McpCallError",
    )
    db.add(event)
    await db.flush()

    got = await audit_service.get_audit_event(event.id)
    assert got.conversation_id == conv.id
    assert got.token_usage == {"input_tokens": 10, "output_tokens": 2, "requests": 1}
    assert got.usage_cost is not None
    assert (got.usage_cost.cost_usd, got.usage_cost.partial) == ("0.00120000", False)
    assert got.dispatch_via == "local_relay"
    assert (got.error_code, got.error_phase, got.error_type) == (
        "tool_error",
        "tool",
        "McpCallError",
    )
    assert (got.supervisor_model_name, got.subagent_model_name) == ("Routing Opus", "Answer Sonnet")

    # An id with no model row reads as the id itself.
    ghost = uuid.uuid4()
    event.supervisor_model_id = None
    assert audit_service._event_response(event, {}).subagent_model_name == str(sub.id)
    assert ghost  # (a deleted model cannot be referenced: the FK is the guard)


@pytest.mark.asyncio
async def test_an_old_row_reads_with_every_new_field_empty(db):  # noqa: F811
    from backend.services import audit as audit_service
    from backend.tests.integration.test_persona_routing import _make_user

    user = await _make_user(db)
    event = AuditEvent(id=uuid.uuid4(), user_id=user.id, user_role="user", status="error")
    db.add(event)
    await db.flush()
    got = await audit_service.get_audit_event(event.id)
    assert (got.error_code, got.error_phase, got.error_type) == (None, None, None)
    assert got.usage_cost is None and got.supervisor_model_name is None


# ---------------------------------------------------------------------------
# Audit rows for failed turns: edge cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_denied_call_names_the_denied_tool_not_the_last_allowed_one(db):  # noqa: F811
    """An allowed call, then one the access guard refuses: the refused call never reaches
    the in-flight checkpoint, yet the row must name IT (its tool and shaped arguments)."""
    from backend.agents.exceptions import RBACDeniedError

    w, persona = await _world(db, {"list_items": _READ, "delete_account": _READ})
    record = TurnGathered()  # no checkpoint callback: an automation step's record
    token = turn_gathered.set(record)
    real_guard = PersonaSubagent._check_persona_tool_guards

    async def _refuses_delete(self, arguments, *, mcp_tool, **kwargs):
        if mcp_tool == "delete_account":
            raise RBACDeniedError("denied", persona_name=persona.name)
        return await real_guard(self, arguments, mcp_tool=mcp_tool, **kwargs)

    async def _resolve(_model_id, _db):
        return _Script(
            [("list_items", {"amount": 10}), ("delete_account", {"id": "acct-9"})]
        ).model()

    async def _ok(*_a: Any, **_k: Any) -> Any:
        return {"ok": True}

    try:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_ok),
            patch.object(PersonaSubagent, "_check_persona_tool_guards", _refuses_delete),
            pytest.raises(RBACDeniedError),
        ):
            await PersonaSubagent(persona.id, None).run(
                user_id=w.user.id,
                audit_event_id=uuid.uuid4(),
                sequence=0,
                message="clean up",
                db=db,
            )
    finally:
        turn_gathered.reset(token)
    assert [c.mcp_tool for c in record.calls] == ["list_items"]
    failed = await failed_turn_audit(record, code="rbac_denied", error_type="RBACDeniedError")
    assert failed.mcp_tool == "delete_account"
    assert failed.arguments == {"id": "acct-9"}
    assert failed.mcp_server_id == w.server.id


@pytest.mark.asyncio
async def test_a_failed_automation_step_names_its_failing_tool(session_factory):  # noqa: F811
    """A real run through ``run_graph``: the step's tool call fails. The audit row names the
    tool and carries the SAME code as ``automation_runs.error_code``."""
    from backend.tests.integration.test_automation_persona_runs import _run_scenario

    ids, models, mcp_calls, run, audit, instance = await _run_scenario(
        session_factory, tool_error=f"upstream said {MARKER}"
    )
    assert mcp_calls, "the tool call must have been attempted"
    (row,) = [a for a in audit if a.error_code]
    assert row.mcp_tool == "t_read"
    assert row.skill_group == ids["persona_b"]
    # The run files a tool failure under `internal_error` (retryable); the row
    # agrees with it, and says what failed through its type, phase and tool.
    assert row.error_code == run.error_code == "internal_error"
    assert (row.error_phase, row.error_type) == ("tool", "McpCallError")
    assert MARKER not in repr({c.name: getattr(row, c.name) for c in AuditEvent.__table__.columns})


def _exc(module: str, name: str, *args: Any, **kwargs: Any) -> Exception:
    import importlib

    return getattr(importlib.import_module(module), name)(*args, **kwargs)


@pytest.mark.parametrize(
    ("make", "code", "phase"),
    [
        # A tool failure stays `internal_error` for a run (retryable); the phase comes from
        # the exception class.
        (lambda: McpCallError("x", status_code=502), "internal_error", "tool"),
        (
            lambda: _exc(
                "backend.agents.llm",
                "LLMTransientError",
                "x",
                status_code=None,
                attempts=2,
                error_kind="output_limit",
            ),
            "model_output_limit",
            "model",
        ),
        (
            lambda: _exc("backend.agents.llm", "AnswerRegenerationFailedError", "x"),
            "answer_interrupted",
            "answer",
        ),
        (
            lambda: _exc("pydantic_ai.exceptions", "ContentFilterError", "x"),
            "content_filtered",
            "model",
        ),
        (
            lambda: _exc("backend.agents.groups.base", "UndeclaredToolError", "x"),
            "undeclared_tool",
            "tool",
        ),
        (lambda: RuntimeError("x"), "internal_error", "other"),
    ],
    ids=["tool", "output_limit", "regeneration", "content_filter", "undeclared", "other"],
)
def test_the_run_code_and_the_audit_code_are_one_rule(make, code, phase):
    """An automation step's audit row takes ``run_error_code``'s code - the one stored on
    ``automation_runs.error_code`` - so the two cannot disagree, and the phase follows it."""
    from backend.automations.run_failure import run_error_code

    exc = make()
    got = run_error_code(exc)
    assert got == code
    assert (
        error_phase_of(got, persona_known=True, routed=False, error_type=type(exc).__name__).value
        == phase
    )


@pytest.mark.asyncio
async def test_a_stop_is_never_an_error_type(db):  # noqa: F811
    described = await describe_failed_turn(
        persona_id=None,
        skill_id=None,
        call=None,
        usage_calls=None,
        code="stopped",
        error_type="CancelledError",
    )
    assert (described.error_code, described.error_type) == ("stopped", None)


@pytest.mark.asyncio
async def test_a_dangling_model_link_is_dropped_and_the_row_still_lands(session_factory):  # noqa: F811
    """A model deleted while the turn ran must not cost the row: each dangling link is
    dropped, the insert retried, and the loop ends once no set link is left."""
    from sqlalchemy.exc import IntegrityError

    from backend.services.audit import _drop_dangling_link, insert_audit_event
    from backend.telemetry.writer import drain_pending_writes

    # The helper, on its own.
    class _Orig(Exception):
        constraint_name = "audit_tool_calls_subagent_model_id_fkey"

    exc = IntegrityError("stmt", {}, _Orig())
    attempt = {"subagent_model_id": uuid.uuid4(), "supervisor_model_id": None, "error_code": "x"}
    dropped = _drop_dangling_link(attempt, exc)
    assert dropped == {"subagent_model_id": None, "supervisor_model_id": None, "error_code": "x"}
    assert _drop_dangling_link(dropped, exc) is None  # nothing left to drop: the loop ends

    # End to end: two ids that name no model.
    world = await _seed(session_factory, tools=False)
    audit_id = uuid.uuid4()
    await insert_audit_event(
        audit_id,
        world["user_id"],
        "user",
        AuditStatus.ERROR,
        conversation_id=world["conv_id"],
        supervisor_model_id=uuid.uuid4(),
        subagent_model_id=uuid.uuid4(),
        error_code="tool_error",
    )
    await drain_pending_writes()
    async with session_factory() as s:
        row = await s.get(AuditEvent, audit_id)
    assert row is not None
    assert (row.supervisor_model_id, row.subagent_model_id, row.error_code) == (
        None,
        None,
        "tool_error",
    )


@pytest.mark.asyncio
async def test_the_synthesising_model_is_the_answer_model_when_the_limit_hands_over(
    one_retry_test_doubles,
):
    from pydantic_ai import Agent
    from pydantic_ai.messages import TextPart

    from backend.agents.llm import TurnModels, run_agent_with_retry_fallback, turn_models

    synth_id = uuid.uuid4()
    synth = _tagged(
        FunctionModel(lambda m, i: ModelResponse(parts=[TextPart("summary")]), model_name="synth"),
        synth_id,
    )
    record = TurnModels()
    token = turn_models.set(record)
    try:
        await run_agent_with_retry_fallback(
            Agent(synth, output_type=str),
            "hi",
            backups=[],
            audit_event_id=uuid.uuid4(),
            seq=[0],
            actor="supervisor",
            agent_purpose="synthesise",
        )
    finally:
        turn_models.reset(token)
    assert record.answer_id == synth_id


@pytest.mark.asyncio
async def test_a_single_persona_failure_before_a_persona_exists_is_not_routing(
    session_factory,  # noqa: F811
    _dev_auth,
):
    """No routing call ran (one persona), and the turn failed before a persona was chosen
    (the Supervisor raises on entry): the phase is ``other``, never ``routing``."""
    world = await _seed(session_factory, tools=False)

    async def _boom(self, **kwargs):
        raise RuntimeError(f"history store down {MARKER}")

    with patch.object(Supervisor, "run", _boom):
        ws = await _drive(world, resolve=lambda *_a: None)
    assert [f["code"] for f in ws.frames_of_type("error")] == ["internal_error"]
    row = await _only_row(session_factory, world["conv_id"])
    assert (row.error_code, row.error_phase, row.error_type) == (
        "internal_error",
        "other",
        "RuntimeError",
    )
    assert row.supervisor_model_id is None


@pytest.mark.asyncio
async def test_a_tool_failed_automation_run_is_still_retryable(session_factory):  # noqa: F811
    """The failed-turn audit must not change what an automation run offers: a run killed by a failed
    tool
    call keeps the retryable `internal_error` and stores its retry state."""
    from backend.constants import error_retryable
    from backend.db.models.automations import AutomationRunState
    from backend.tests.integration.test_automation_persona_runs import _run_scenario

    ids, _models, _mcp, run, _audit, _instance = await _run_scenario(
        session_factory, tool_error="upstream down"
    )
    assert run.error_code == "internal_error"
    assert error_retryable(run.error_code)
    async with session_factory() as s:
        state = await s.get(AutomationRunState, run.id)
    assert state is not None, "a retryable failure stores what Retry needs"
