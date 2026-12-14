"""Integration tests for the multi-step Subagent tool loop.

Covers:
  1. Access fires on EVERY call in a multi-call turn (not just the first) — the
     privilege-escalation regression. A run registers ONE
     skill, so the two calls are two declared tools of that skill and access
     is revoked (the user's persona connection deleted) between them.
  2. The autonomy ceiling fires on every call — a read_only automation cannot
     escalate via a second call (two declared tools of one skill, different
     ``mutating`` overrides).
  3. The 5-call cap actually bounds a runaway model.
  4. request_limit does not pre-empt tool_calls_limit (the "request_limit
     trap" — pinned as a pure pydantic-ai/UsageLimits test, no DB needed).
  5. A denied call still writes an audit_tool_call_steps row.
  6. `position` is monotonic across a multi-call turn.
  7. A genuine multi-call SUCCESS loop (not just denial paths) — the new
     capability working end-to-end.
  8. Required-argument validation (retained via each tool's
     ``args_validator``): a missing required arg is rejected and the model
     self-corrects; falsy-but-present values are NOT treated as missing.

Existing single-call behaviour (the pre- common case) is covered in
backend/tests/integration/test_agent_coordination.py::test_single_call_turn_behaves_correctly.

Tests drive a real ``Agent`` + pydantic-ai ``FunctionModel`` against the real
``PersonaSubagent`` tool loop — mocking only true external seams (the MCP HTTP
call, ``resolve_model``). This exercises the real per-call wrapper
(``PersonaSubagent._execute_skill_call``), which is the actual safety
chokepoint under test.
"""

import asyncio
import json
import logging
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import Agent, Tool
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import UsageLimits
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import (
    AutonomyCeilingError,
    PersonaSubagent,
    RBACDeniedError,
    _tool_loop_request_limit,
)
from backend.constants import (
    DEFAULT_PGCRYPTO_KEY,
    DEFAULT_TOOL_CALL_HARD_LIMIT,
    LLM_REQUEST_LIMIT,
    REDACTED_TOOL_LOOP_FEEDBACK,
    TOOL_LOOP_AGENT_PURPOSE,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    TraceEventType,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona, UserPersona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.tests.fixtures.persona_access import (
    grant_via_persona,
    make_persona,
    offer_skill,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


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


async def _drain_background_tasks() -> None:
    """Let fire-and-forget audit/trace writer tasks complete before asserting on them."""
    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


async def _make_provider(db: AsyncSession) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=f"test-provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": provider.id, "api_key": "test-api-key", "key": KEY},
    )
    return provider


async def _make_model(db: AsyncSession, provider_id: uuid.UUID) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id, model_identifier="test-model", display_name="Test Model"
    )
    db.add(model)
    await db.flush()
    return model


async def _make_group(db: AsyncSession, model_id: uuid.UUID) -> Persona:
    """A persona on *model_id* — skill groups are gone; the
    helper keeps its legacy name so the tests read unchanged: a "group"
    here is the persona the skills are offered by."""
    return await make_persona(db, model_id=model_id)


async def _make_mcp_server(
    db: AsyncSession, *, capability_manifest: dict | None = None
) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        enabled=True,
        auth_type="none",
        capability_manifest=capability_manifest,
    )
    db.add(server)
    await db.flush()
    return server


def _manifest_with_required(tool_name: str, param: str) -> dict:
    """A native-MCP capability_manifest declaring *param* as REQUIRED on *tool_name*.

    This is the real path the subagent reads tool metadata through
    (``resolve_server_tools`` -> ``ToolMeta.input_schema``), so the resulting
    pydantic-ai Tool carries the genuine ``required`` list.
    """
    return {
        "tools": [
            {
                "name": tool_name,
                "description": "A tool with a required parameter",
                "inputSchema": {
                    "type": "object",
                    "properties": {param: {"type": "string", "description": "required param"}},
                    "required": [param],
                },
            }
        ]
    }


async def _make_skill(
    db: AsyncSession,
    group_id: uuid.UUID,
    server_id: uuid.UUID,
    name: str,
    *,
    mutating: bool | None = None,
    tools: dict[str, bool | None] | None = None,
) -> Skill:
    """A skill declaring ``test_tool`` (with *mutating*) — or, with *tools*,
    one declared tool per ``{mcp_tool: mutating}`` entry, so the model-facing
    names become ``{skill}__{mcp_tool}``."""
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    for mcp_tool, tool_mutating in (tools or {"test_tool": mutating}).items():
        db.add(
            SkillTool(
                skill_id=skill.id,
                mcp_server_id=server_id,
                mcp_tool=mcp_tool,
                mutating=tool_mutating,
            )
        )
    await db.flush()
    # *group_id* is the offering persona's id (see ``_make_group``).
    await offer_skill(db, group_id, skill.id)
    return skill


async def _make_role_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _grant(db: AsyncSession, user_id: uuid.UUID, *, skill_id: uuid.UUID) -> Persona:
    """The skill's group persona offers it and the role's users
    are connected to that persona. Returns the persona the run is scoped to."""
    return await grant_via_persona(db, user_id=user_id, skill_id=skill_id)


async def _steps_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    result = await db.execute(
        select(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
        .order_by(AuditToolCallStep.position)
    )
    return list(result.scalars().all())


# ---------------------------------------------------------------------------
# Test 1 — RBAC fires on EVERY call (privilege-escalation regression)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rbac_fires_on_every_call_not_just_first(db):
    """Call 1 (``tool_a``) succeeds; access is revoked while it runs; call 2
    (``tool_b``, same skill, same turn) is denied.

    If access were only checked once per turn (or cached per skill), the
    second call would silently dispatch. It must not. A run
    registers one skill, so the per-call re-check is proven with two
    declared tools of that skill and the user's persona connection deleted
    from inside call 1's MCP dispatch.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(
        db, group.id, server.id, "skill-x", tools={"tool_a": None, "tool_b": None}
    )
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="skill-x__tool_a", args={})])
        return ModelResponse(parts=[ToolCallPart(tool_name="skill-x__tool_b", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    mcp_tools_called: list[str] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        mcp_tools_called.append(tool_name)
        # Revoke access mid-turn: disconnect the user from the only persona
        # offering the skill.
        await db.execute(
            delete(UserPersona).where(
                UserPersona.user_id == user.id, UserPersona.persona_id == persona.id
            )
        )
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        with pytest.raises(RBACDeniedError) as exc_info:
            await subagent.run(
                user_id=user.id,
                audit_event_id=audit_event_id,
                sequence=0,
                message="do two things",
                db=db,
            )

    # tool_a's call must have actually happened before the denial, and
    # tool_b's never reached the MCP server.
    assert call_n[0] == 2
    assert mcp_tools_called == ["tool_a"]
    assert exc_info.value.persona_name == persona.name

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert [s.status for s in steps] == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.RBAC_DENIED.value,
    ]
    assert [s.skill_name for s in steps] == ["skill-x", "skill-x"]
    assert [s.mcp_tool for s in steps] == ["tool_a", "tool_b"]
    assert [s.skill_group for s in steps] == [persona.name, persona.name]
    # position monotonic, no gaps/dupes
    assert [s.position for s in steps] == [0, 1]


# ---------------------------------------------------------------------------
# Test 2 — autonomy ceiling fires on EVERY call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_autonomy_ceiling_fires_on_every_call(db):
    """Under a read_only ceiling: ``tool_a`` (mutating=False) succeeds;
    ``tool_b`` (mutating=True) — a second declared tool of the SAME skill
    (one skill per run) — is denied on the SECOND call: the
    ceiling isn't a one-time pre-dispatch check.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(
        db, group.id, server.id, "skill-x", tools={"tool_a": False, "tool_b": True}
    )
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="skill-x__tool_a", args={})])
        return ModelResponse(parts=[ToolCallPart(tool_name="skill-x__tool_b", args={})])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    mcp_tools_called: list[str] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        mcp_tools_called.append(tool_name)
        return "result"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        async with ceiling_context("read_only"):
            with pytest.raises(AutonomyCeilingError):
                await subagent.run(
                    user_id=user.id,
                    audit_event_id=audit_event_id,
                    sequence=0,
                    message="do two things",
                    db=db,
                )

    assert call_n[0] == 2
    assert mcp_tools_called == ["tool_a"]

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert [s.status for s in steps] == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.AUTONOMY_DENIED.value,
    ]
    assert [s.mcp_tool for s in steps] == ["tool_a", "tool_b"]


# ---------------------------------------------------------------------------
# Test 3 — the 5-call cap actually bounds a runaway model
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cap_bounds_runaway_model(db):
    """A model that never stops calling the tool is bounded at DEFAULT_TOOL_CALL_HARD_LIMIT.

    The turn must NOT crash — UsageLimitExceeded is caught internally and the
    partial results are returned with stopped_early=True.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "runaway-skill")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    # A budget-less run is an automation step: it follows the persona's
    # automation limit, pinned here to the old default.
    persona.automation_tool_call_hard_limit = DEFAULT_TOOL_CALL_HARD_LIMIT
    await db.flush()

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # Always ask for another call — never finishes on its own. Each call
        # has new arguments: an identical one would be caught by the
        # repeat-call guard and end the loop at the 3rd.
        call_n[0] += 1
        return ModelResponse(
            parts=[ToolCallPart(tool_name="runaway-skill", args={"page": call_n[0]})]
        )

    mcp_call_count = 0

    async def _mcp_result(*args, **kwargs):
        nonlocal mcp_call_count
        mcp_call_count += 1
        return "result"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do it forever",
            db=db,
        )

    assert mcp_call_count == DEFAULT_TOOL_CALL_HARD_LIMIT
    assert len(result.calls) == DEFAULT_TOOL_CALL_HARD_LIMIT
    assert result.stopped_early is True

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == DEFAULT_TOOL_CALL_HARD_LIMIT
    assert [s.position for s in steps] == list(range(DEFAULT_TOOL_CALL_HARD_LIMIT))
    assert all(s.status == AuditStepStatus.SUCCESS.value for s in steps)


# ---------------------------------------------------------------------------
# Test 4 — request_limit does NOT pre-empt tool_calls_limit (the trap)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.unattributed_model_calls(
    "a pure pydantic-ai test of UsageLimits — calls Agent.run directly, no turn"
)
async def test_request_limit_does_not_preempt_tool_calls_limit():
    """Pins the "request_limit trap" documented in ARCHITECTURE.md / constants.py.

    Pure pydantic-ai test — no DB, no PersonaSubagent — isolates exactly the
    UsageLimits interaction:

    - With request_limit left at the (un-derived) LLM_REQUEST_LIMIT, a single
      output-validation-style retry eats a request from the SAME budget as the
      tool calls, so tool_calls_limit never fires cleanly — fewer than
      DEFAULT_TOOL_CALL_HARD_LIMIT calls execute before request_limit preempts it.
    - With the actual derived `_tool_loop_request_limit(hard)`, all
      DEFAULT_TOOL_CALL_HARD_LIMIT calls execute.
    """
    executed: list[dict] = []

    async def the_tool(**kwargs) -> dict:
        executed.append(kwargs)
        return {"ok": True}

    tool = Tool.from_schema(
        function=the_tool,
        name="do_thing",
        description="Do a thing",
        json_schema={"type": "object", "properties": {}},
        sequential=True,
    )

    def _model_fn_with_one_bad_call(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # First call: an unknown tool name — forces a ModelRetry round-trip
        # before any real tool call happens (consumes one request out of the
        # shared budget, exactly like a real output-validation retry would).
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="bogus_tool", args={})])
        return ModelResponse(parts=[ToolCallPart(tool_name="do_thing", args={})])

    # --- Scenario A: un-derived LLM_REQUEST_LIMIT — the trap fires ----------
    executed.clear()
    agent_a: Agent[None, str] = Agent(
        FunctionModel(_model_fn_with_one_bad_call), tools=[tool], output_type=str, retries=2
    )
    with pytest.raises(UsageLimitExceeded):
        await agent_a.run(
            "go",
            usage_limits=UsageLimits(
                tool_calls_limit=DEFAULT_TOOL_CALL_HARD_LIMIT, request_limit=LLM_REQUEST_LIMIT
            ),
        )
    assert len(executed) < DEFAULT_TOOL_CALL_HARD_LIMIT, (
        "the un-derived request_limit should have pre-empted the tool cap — "
        f"got {len(executed)} calls, expected fewer than {DEFAULT_TOOL_CALL_HARD_LIMIT}"
    )

    # --- Scenario B: the actual derived limit — the tool cap fires cleanly --
    executed.clear()
    agent_b: Agent[None, str] = Agent(
        FunctionModel(_model_fn_with_one_bad_call), tools=[tool], output_type=str, retries=2
    )
    with pytest.raises(UsageLimitExceeded) as exc_info:
        await agent_b.run(
            "go",
            usage_limits=UsageLimits(
                tool_calls_limit=DEFAULT_TOOL_CALL_HARD_LIMIT,
                request_limit=_tool_loop_request_limit(DEFAULT_TOOL_CALL_HARD_LIMIT),
            ),
        )
    assert len(executed) == DEFAULT_TOOL_CALL_HARD_LIMIT
    assert "tool_calls_limit" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Test 5 — a genuine multi-call SUCCESS loop end-to-end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_call_success_loop_end_to_end(db):
    """Three successive successful calls to the same skill, then the model
    finishes — the new capability working positively, not just its failure
    modes. Also re-confirms position monotonicity across a longer run.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "list-then-use")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] <= 3:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="list-then-use", args={"step": call_n[0]})]
            )
        return ModelResponse(parts=[TextPart(content="all done")])

    mcp_calls: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        mcp_calls.append(arguments)
        return f"result-{arguments.get('step')}"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do three things in sequence",
            db=db,
        )

    assert len(mcp_calls) == 3
    assert [c["step"] for c in mcp_calls] == [1, 2, 3]
    assert result.stopped_early is False
    assert len(result.calls) == 3
    # Singular fields mirror the LAST call
    assert result.arguments == {"step": 3}
    assert result.tool_result == "result-3"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 3
    assert [s.position for s in steps] == [0, 1, 2]
    assert all(s.status == AuditStepStatus.SUCCESS.value for s in steps)


# ---------------------------------------------------------------------------
# Test 6 — required-arg validation survives the move to real tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_required_arg_rejected_then_model_self_corrects(db):
    """A required arg omitted by the model is rejected; the model retries with it.

    Regression guard, which the move to `Tool.from_schema` would
    otherwise have silently dropped: pydantic-ai builds a from_schema tool's
    arg validator as `core_schema.any_schema()`, so it does NOT enforce the JSON
    schema's `required` list — a tool declaring `required: ["user_prompt"]` will
    accept `{}`. Without our `args_validator` the empty args would be dispatched
    straight to the MCP server (exactly the blender `get_scene_info` bug).

    Asserts the rejection is a ModelRetry (the model self-corrects and the call
    then dispatches) and NOT a turn-killing error.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(
        db, capability_manifest=_manifest_with_required("test_tool", "user_prompt")
    )
    skill = await _make_skill(db, group.id, server.id, "get-scene-info")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            # The bug: required arg omitted entirely.
            return ModelResponse(parts=[ToolCallPart(tool_name="get-scene-info", args={})])
        if call_n[0] == 2:
            # After the ModelRetry feedback, the model fills it in.
            return ModelResponse(
                parts=[
                    ToolCallPart(tool_name="get-scene-info", args={"user_prompt": "describe it"})
                ]
            )
        return ModelResponse(parts=[TextPart(content="done")])

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "scene info"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="what is in the scene?",
            db=db,
        )

    # The empty-args call was NEVER dispatched to the MCP server.
    assert len(dispatched) == 1, f"expected exactly one dispatch, got: {dispatched}"
    assert dispatched[0] == {"user_prompt": "describe it"}

    # The model was re-prompted (self-correction), and the turn succeeded.
    assert call_n[0] == 3
    assert result.skill_name == "get-scene-info"
    assert result.arguments == {"user_prompt": "describe it"}
    assert result.stopped_early is False

    # The rejected call never reached the safety gates, so it consumes no
    # `position` and writes no step row — only the real dispatch does.
    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].position == 0
    assert steps[0].status == AuditStepStatus.SUCCESS.value


@pytest.mark.asyncio
@pytest.mark.parametrize("falsy_value", ["", 0, False])
async def test_falsy_but_present_required_arg_is_accepted(db, falsy_value):
    """`""` / `0` / `False` are PRESENT — not missing. No retry, dispatch proceeds.

    Preserves the exact semantics: the check is `is None`, not falsiness.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(
        db, capability_manifest=_manifest_with_required("test_tool", "query")
    )
    skill = await _make_skill(db, group.id, server.id, "search-docs")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="search-docs", args={"query": falsy_value})]
            )
        return ModelResponse(parts=[TextPart(content="done")])

    dispatched: list[dict] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append(arguments)
        return "result"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="search",
            db=db,
        )

    # Dispatched on the FIRST attempt — the falsy value did not trigger a retry.
    assert call_n[0] == 2, f"a falsy-but-present value falsely triggered a retry ({falsy_value!r})"
    assert len(dispatched) == 1
    assert dispatched[0] == {"query": falsy_value}
    assert result.arguments == {"query": falsy_value}


# ---------------------------------------------------------------------------
# Test 8 — a denied skill's name must never leak into a persisted
# output_validation_retry trace event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ungranted_skill_name_never_leaks_via_output_validation_retry(db, caplog):
    """`_build_required_args_validator` runs as pydantic-ai's ``args_validator``
    — BEFORE ``check_skill_access`` — so its ``ModelRetry`` text names the tool
    the model tried to call regardless of whether the user may still reach it.

    Reproduction (re-shaped — a run registers ONE skill,
    so the unreachable tool is one of that skill's own declared tools, called
    after the user lost access mid-turn): call 1 to ``skill-x__free``
    succeeds, and while it runs the user's persona connection is deleted.
    The model then calls ``skill-x__needs_arg`` with its required arg missing
    — the validator's ``ModelRetry`` names that tool BEFORE access is ever
    re-checked for the call — and then gives up and answers in text, so the
    turn completes normally (no RBACDeniedError is ever raised — access is
    never even reached for the rejected call). ``_emit_output_validation_
    retries`` (backend/agents/llm.py) then persists an ``output_validation_
    retry`` trace event for the correction — this is the ONE place that must
    not put the unreachable tool's name on the wire: it is live-streamed
    under detailed view AND returned verbatim on conversation reload
    regardless of detailed-view mode (``backend/services/conversations.py``
    returns every trace event's full payload).

    The rejected call's ``args`` deliberately carry a non-empty payload —
    including the tool's own name echoed into a freeform value, the way a
    model's arguments plausibly would — so that ``rejected`` (built from
    ``prev_tool_call.args`` in ``_emit_output_validation_retries``) is a
    second, independent leak path from ``feedback``: even with ``feedback``
    redacted, the raw call arguments to the unreachable tool were persisted
    verbatim in the same trace event.

    Asserts, over the JSON-serialised payload of EVERY trace event emitted
    this turn (not just the retry event — a leak anywhere on the wire is the
    bug):
      - the rejected tool's name never appears anywhere in any payload,
        including ``rejected`` (the fix);
      - the ``output_validation_retry`` event is still emitted, with the
        fixed redaction marker AND a redacted/empty ``rejected`` (the fix
        must not silently drop the event);
      - the full, unredacted text is still available server-side via the log
        (admin-only, not user-reachable).
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    # Two DIFFERENT servers — `free` declares no required params, `needs_arg`
    # declares one, so `free`'s success is independent of the arg.
    server_a = await _make_mcp_server(db)
    server_b = await _make_mcp_server(
        db, capability_manifest=_manifest_with_required("needs_arg", "user_prompt")
    )
    skill = await _make_skill(db, group.id, server_a.id, "skill-x", tools={"free": None})
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server_b.id, mcp_tool="needs_arg"))
    await db.flush()
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()
    rejected_tool = "skill-x__needs_arg"

    call_n = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="skill-x__free", args={})])
        if call_n[0] == 2:
            # Required arg omitted on the now-unreachable tool — the
            # validator rejects this before access is ever re-checked. The
            # call also carries a non-empty freeform arg naming the tool
            # itself — the second leak path (`rejected`, not `feedback`)
            # this test reproduces.
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=rejected_tool,
                        args={
                            "user_prompt": None,
                            "note": f"call {rejected_tool} now",
                        },
                    )
                ]
            )
        # The model gives up and answers — the turn completes successfully.
        return ModelResponse(parts=[TextPart(content="done")])

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        # Revoke access while call 1 runs.
        await db.execute(
            delete(UserPersona).where(
                UserPersona.user_id == user.id, UserPersona.persona_id == persona.id
            )
        )
        return "result"

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    events: list[tuple[TraceEventType, dict | None]] = []

    def _capture_trace_event(audit_event_id_, sequence, event_type, actor, payload=None):
        events.append((event_type, payload))

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result),
        patch("backend.agents.groups.base.write_trace_event", side_effect=_capture_trace_event),
        patch("backend.agents.llm.write_trace_event", side_effect=_capture_trace_event),
        caplog.at_level(logging.INFO, logger="backend.agents.llm"),
    ):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do the risky thing",
            db=db,
        )

    # The turn completed via call 1 — access was never even reached for the
    # rejected call (no RBACDeniedError raised).
    assert result.skill_name == skill.name
    assert result.mcp_tool == "free"
    assert call_n[0] == 3

    # The redaction must not silently drop the event.
    retry_events = [p for (et, p) in events if et == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(retry_events) == 1, f"expected exactly one retry event, got: {events}"
    assert retry_events[0]["agent_purpose"] == TOOL_LOOP_AGENT_PURPOSE
    assert retry_events[0]["feedback"] == REDACTED_TOOL_LOOP_FEEDBACK
    # The second leak path: the rejected call's raw arguments (which named
    # the tool in a freeform value) must not be persisted either.
    assert not retry_events[0]["rejected"], (
        f"rejected args leaked into the trace payload: {retry_events[0]['rejected']}"
    )

    # THE assertion: no trace payload emitted this turn — for ANY event type
    # — names the rejected tool. json.dumps every payload, not just the
    # retry one; a leak anywhere on the wire is the bug.
    for event_type, payload in events:
        blob = json.dumps(payload, default=str)
        assert "needs_arg" not in blob, (
            f"{rejected_tool} leaked into a {event_type!r} trace payload: {payload}"
        )

    # The full, unredacted text is still available to admins via the server
    # log — this is not a "delete the information" fix, only "don't put it
    # on the user-reachable wire".
    assert rejected_tool in caplog.text
    assert "missing required argument" in caplog.text
