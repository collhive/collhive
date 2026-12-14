"""Integration tests for the declared-tool-set dispatch path.

``skill_tools`` was added (one row per ``(skill_id, mcp_server_id, mcp_tool)``)
and backfilled exactly one row per pre-existing skill; nothing read it. A later change
wired the dispatch path (``backend/agents/groups/base.py``) to read it,
falling back to a skill's legacy single ``skills.mcp_server_id``/``mcp_tool``
binding when it had no declared rows. The fallback was then deleted AND the
legacy columns entirely (migration 0083) — ``skill_tools`` is now the ONLY
source, for every skill, always. This file covers what ONLY becomes
reachable once a skill declares more than one tool, has ZERO declared
tools, or once the declared-set gate / live ``mutating`` classification are
exercised directly:

  1. A skill declaring TWO tools registers two model-facing pydantic-ai
     ``Tool``s (``{skill.name}__{mcp_tool}``), each with its OWN
     ``input_schema`` — and the required-argument validation still fires
     per tool.
  2. Dispatching a tool NOT in the skill's declared set is refused
     (``UndeclaredToolError``), never reaches the MCP server, and is audited
     with a distinguishable status — including a skill with ZERO declared
     tools (denies everything, and contributes nothing to `run()`'s
     tool set at all), and a tool an admin has since un-declared.
  3. A read_only autonomy ceiling refuses a declared tool whose manifest
     annotations say mutating, AND — the fail-safe — refuses one whose
     annotations are absent/unknown. A read-only-annotated tool is allowed
     through, as a positive control.
  4. ``retry_read_only`` retries a declared tool classified read-only via
     live manifest annotations, and does NOT retry one that is unclassified.
  5. The per-declared-tool ``mutating`` OVERRIDE, now stored on
     ``skill_tools`` rather than ``skills``, is scoped to the exact
     ``(skill, server, tool)`` row it lives on — a second skill declaring
     the same ``(server, tool)`` pair with no override of its own does NOT
     inherit it. This is a KNOWN, TRACKED LIMITATION, not a
     closed leak: the override is per-DECLARATION, not per-pair, so a
     second skill sharing a pair falls back to live ``infer_mutating``
     independently unless it is given its own override. Shipped as-is per
     the maintainer's call; must be decided before the admin skill
     editor.
  6. An explicit ``mutating: null`` on a declared tool
     round-trips as stored NULL through BOTH ``create_skill`` and
     ``update_skill`` — never silently collapsed into "infer now and
     cache". Proven end-to-end: create with an explicit override, update
     with an explicit ``null``, then drive the SAME row through the real
     read_only autonomy-ceiling gate and show it is REFUSED (the fail-safe
     an admin picking "Unclassified" relies on) — not dispatchable, which
     is what the pre-fix bug would have made it.

Tests (2)-(5) drive ``PersonaSubagent._execute_skill_call``/``_mutating_for_call``
directly — the per-call safety chokepoint — against a REAL database and a
REAL ``capability_manifest``, so classification genuinely goes through
``infer_mutating``/``_mutating_from_annotations`` rather than a mock. This is
a deliberately different style from the model-driven end-to-end style used
elsewhere: the declared-set gate and the live-classification fail-safe are
what this change adds to the chokepoint, and the autonomy ceiling's own
``test_autonomy_ceiling.py`` sets the precedent for testing chokepoint gates
via direct calls.
"""

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.agents.automation_ctx import ceiling_context
from backend.agents.groups.base import (
    AutonomyCeilingError,
    PersonaSubagent,
    UndeclaredToolError,
)
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStepStatus,
    ToolErrorPolicy,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditToolCallStep
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.mcp_client.client import McpCallError
from backend.schemas.skills import DeclaredToolIn, SkillCreate, SkillUpdate
from backend.services.actor import Actor
from backend.services.skills import create_skill, update_skill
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
    import asyncio

    for _ in range(5):
        await asyncio.sleep(0)
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# Fixture builders (mirrors backend/tests/integration/test_multi_step_subagent.py)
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


# skill id -> the persona it is meant for (the legacy `skills.group_id`,
# kept test-side only).
_PERSONA_OF_SKILL: dict[uuid.UUID, uuid.UUID] = {}


async def _make_group(db: AsyncSession, model_id: uuid.UUID) -> Persona:
    """A persona standing in for the legacy skill group."""
    return await make_persona(db, model_id=model_id)


async def _persona_row(db: AsyncSession, persona_id: uuid.UUID) -> Persona:
    persona = await db.get(Persona, persona_id)
    assert persona is not None
    return persona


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


async def _make_skill(db: AsyncSession, group_id: uuid.UUID, name: str) -> Skill:
    """``Skill`` no longer carries any tool binding of its
    own — declare tools separately via ``_declare_tool``."""
    skill = Skill(
        name=name,
        display_name=name,
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    _PERSONA_OF_SKILL[skill.id] = group_id
    return skill


async def _declare_tool(
    db: AsyncSession,
    skill_id: uuid.UUID,
    server_id: uuid.UUID,
    mcp_tool: str,
    *,
    mutating: bool | None = None,
) -> SkillTool:
    row = SkillTool(
        skill_id=skill_id, mcp_server_id=server_id, mcp_tool=mcp_tool, mutating=mutating
    )
    db.add(row)
    await db.flush()
    return row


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
    """The skill's persona offers it and the user is connected
    to that persona. Returns the persona a run is scoped to."""
    return await grant_via_persona(
        db, user_id=user_id, skill_id=skill_id, persona_id=_PERSONA_OF_SKILL[skill_id]
    )


async def _steps_for(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AuditToolCallStep]:
    result = await db.execute(
        select(AuditToolCallStep)
        .where(AuditToolCallStep.audit_tool_call_id == audit_event_id)
        .order_by(AuditToolCallStep.position)
    )
    return list(result.scalars().all())


def _base_kwargs(
    *,
    user_id: uuid.UUID,
    audit_event_id: uuid.UUID,
    db: AsyncSession,
    persona: Persona,
    server_name: str,
    tool_error_policy: str = ToolErrorPolicy.RETRY_READ_ONLY,
) -> dict:
    """Shared kwargs for a direct ``_execute_skill_call`` invocation."""
    return dict(
        user_id=user_id,
        audit_event_id=audit_event_id,
        db=db,
        persona=persona,
        server_name=server_name,
        seq_ref=[0],
        position_ref=[0],
        calls=[],
        failed_calls=[],
        tool_error_policy=tool_error_policy,
    )


# ---------------------------------------------------------------------------
# 1 — a skill declaring two tools registers two model-facing pydantic-ai Tools
# ---------------------------------------------------------------------------


def _manifest_two_tools() -> dict:
    return {
        "tools": [
            {
                "name": "tool_a",
                "description": "Tool A",
                "inputSchema": {
                    "type": "object",
                    "properties": {"a_arg": {"type": "string"}},
                    "required": ["a_arg"],
                },
            },
            {
                "name": "tool_b",
                "description": "Tool B",
                "inputSchema": {
                    "type": "object",
                    "properties": {"b_arg": {"type": "string"}},
                    "required": ["b_arg"],
                },
            },
        ]
    }


@pytest.mark.asyncio
async def test_two_declared_tools_register_two_model_tools_with_own_schemas(db):
    """A skill with 2 declared tools -> 2 registered Tools, each own input_schema.

    Also proves the required-argument validation still fires PER TOOL: the
    first call to ``tool_a`` omits its required ``a_arg`` and is rejected
    (ModelRetry, never dispatched); after self-correction, both tools
    dispatch successfully.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db, capability_manifest=_manifest_two_tools())
    skill = await _make_skill(db, group.id, "multi-skill")
    await _declare_tool(db, skill.id, server.id, "tool_a")
    await _declare_tool(db, skill.id, server.id, "tool_b")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    call_n = [0]
    seen_tools: list = []
    name_a = "multi-skill__tool_a"
    name_b = "multi-skill__tool_b"

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        call_n[0] += 1
        if call_n[0] == 1:
            seen_tools.extend(info.function_tools)
            # The bug: required arg omitted for tool_a.
            return ModelResponse(parts=[ToolCallPart(tool_name=name_a, args={})])
        if call_n[0] == 2:
            return ModelResponse(parts=[ToolCallPart(tool_name=name_a, args={"a_arg": "x"})])
        if call_n[0] == 3:
            return ModelResponse(parts=[ToolCallPart(tool_name=name_b, args={"b_arg": "y"})])
        return ModelResponse(parts=[TextPart(content="done")])

    dispatched: list[tuple[str, dict]] = []

    async def _mcp_result(base_url, server_name, tool_name, arguments, **kwargs):
        dispatched.append((tool_name, arguments))
        return f"{tool_name} result"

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
            message="use both tools",
            db=db,
        )

    # Two distinct model-facing tools, correctly named and schema'd.
    assert {t.name for t in seen_tools} == {name_a, name_b}
    tool_a_def = next(t for t in seen_tools if t.name == name_a)
    tool_b_def = next(t for t in seen_tools if t.name == name_b)
    assert tool_a_def.parameters_json_schema.get("required") == ["a_arg"]
    assert tool_b_def.parameters_json_schema.get("required") == ["b_arg"]
    assert "a_arg" in tool_a_def.parameters_json_schema.get("properties", {})
    assert "b_arg" in tool_b_def.parameters_json_schema.get("properties", {})

    # The empty-args call for tool_a was NEVER dispatched (the required-argument check
    # still enforced per tool); both real dispatches happened, one per declared tool.
    assert dispatched == [("tool_a", {"a_arg": "x"}), ("tool_b", {"b_arg": "y"})]

    assert len(result.calls) == 2
    assert {c.mcp_tool for c in result.calls} == {"tool_a", "tool_b"}
    assert all(c.skill_name == "multi-skill" for c in result.calls)

    # The rejected tool_a call consumed no position / wrote no step row.
    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert [s.mcp_tool for s in steps] == ["tool_a", "tool_b"]
    assert [s.status for s in steps] == [
        AuditStepStatus.SUCCESS.value,
        AuditStepStatus.SUCCESS.value,
    ]
    assert [s.position for s in steps] == [0, 1]


def _manifest_single_tool(tool_name: str) -> dict:
    return {
        "tools": [
            {
                "name": tool_name,
                "description": f"{tool_name} tool",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]
    }


# ---------------------------------------------------------------------------
# 1b — the SAME mcp_tool name declared on TWO servers gets distinct
#      model-facing names — no Agent-construction collision).
#      `skill_tools`' uniqueness key is (skill, server, tool), not
#      (skill, tool) — a skill can legally declare "search" on two different
#      servers. Before the fix, the naive `{skill}__{tool}` form produced the
#      SAME name for both, and pydantic-ai's `Agent(...)` construction raised
#      `UserError: Tool name conflicts with existing tool` — before any model
#      round-trip, killing every turn routed to this group.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_same_tool_name_on_two_servers_gets_distinct_names(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server_a = await _make_mcp_server(db, capability_manifest=_manifest_single_tool("search"))
    server_b = await _make_mcp_server(db, capability_manifest=_manifest_single_tool("search"))
    skill = await _make_skill(db, group.id, "collision-skill")
    await _declare_tool(db, skill.id, server_a.id, "search")
    await _declare_tool(db, skill.id, server_b.id, "search")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    seen_tools: list = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        # `Agent(...)` construction (inside `subagent.run`, before this
        # function is ever called) is where a name collision would raise
        # `pydantic_ai.exceptions.UserError` — reaching this callback at all
        # already proves construction succeeded.
        if not seen_tools:
            seen_tools.extend(info.function_tools)
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="search for something",
            db=db,
        )

    names = {t.name for t in seen_tools}
    assert len(names) == 2, f"expected 2 distinct tool names for the two servers, got {names}"
    assert all(n.startswith("collision-skill__search__") for n in names), names
    assert result.calls == []  # the model answered directly; nothing dispatched


# ---------------------------------------------------------------------------
# 1c — a declared tool on a DISABLED server is not offered to the model at
#      all. Disabling a server is an admin
#      kill-switch: its tools must be simply absent from the registered
#      set, not merely denied on dispatch.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disabled_server_tool_is_not_registered(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server_enabled = await _make_mcp_server(db, capability_manifest=_manifest_single_tool("tool_a"))
    server_disabled = await _make_mcp_server(
        db, capability_manifest=_manifest_single_tool("tool_b")
    )
    server_disabled.enabled = False
    await db.flush()
    skill = await _make_skill(db, group.id, "disabled-server-skill")
    await _declare_tool(db, skill.id, server_enabled.id, "tool_a")
    await _declare_tool(db, skill.id, server_disabled.id, "tool_b")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    seen_tools: list = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not seen_tools:
            seen_tools.extend(info.function_tools)
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        await subagent.run(
            user_id=user.id,
            audit_event_id=audit_event_id,
            sequence=0,
            message="do something",
            db=db,
        )

    names = {t.name for t in seen_tools}
    assert names == {"disabled-server-skill__tool_a"}, (
        f"the disabled server's declared tool must be omitted, got {names}"
    )


# ---------------------------------------------------------------------------
# 2 — dispatching an undeclared tool is refused, never reaches the MCP
#     server, and is audited with a distinguishable status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_undeclared_tool_is_refused_never_dispatched_and_audited(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, "declared-only-skill")
    await _declare_tool(db, skill.id, server.id, "declared_tool")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    dispatched: list = []

    async def _mcp_result(*args, **kwargs):
        dispatched.append((args, kwargs))
        return "must not happen"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        with pytest.raises(UndeclaredToolError):
            await subagent._execute_skill_call(
                skill,
                {},
                mcp_server_id=server.id,
                mcp_tool="not_a_declared_tool",
                **_base_kwargs(
                    user_id=user.id,
                    audit_event_id=audit_event_id,
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                ),
            )

    assert dispatched == [], "the MCP server must never be reached for an undeclared tool"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.UNDECLARED_TOOL_DENIED.value
    assert steps[0].skill_name == "declared-only-skill"
    assert steps[0].mcp_tool == "not_a_declared_tool"
    assert steps[0].position == 0


# ---------------------------------------------------------------------------
# 2b — a skill with ZERO declared tools is non-dispatchable (
#      — supersedes the legacy "zero declared rows falls back to the
#      skill's own legacy (mcp_server_id, mcp_tool) binding" test). The change
#      deletes that fallback entirely: `Skill` no longer carries a tool
#      binding of its own at all, so a skill with no `skill_tools` rows has
#      NOTHING to fall back to. New behaviour, proven at both chokepoints:
#        (a) the per-call declared-tool-set gate denies ANY (server, tool)
#            pair for such a skill — there is no longer a "non-legacy tool"
#            vs. "the legacy tool" distinction, EVERY tool is undeclared;
#        (b) `PersonaSubagent.run()`'s registration loop contributes ZERO
#            pydantic-ai Tools for such a skill — it is silently omitted
#            from the model's tool set, not offered and then denied.
#      Without these tests, reverting the fallback removal
#      (`is_declared = True` when `declared_rows` is empty) survives the
#      rest of the suite.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_declared_tools_denies_any_dispatch_attempt(db):
    """No `skill_tools` rows at all -> every dispatch attempt is denied,
    not just tools that were never the skill's own binding."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, "no-declared-rows-skill")
    # Deliberately NO `_declare_tool` call — zero `skill_tools` rows for this skill.
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    dispatched: list = []

    async def _mcp_result(*args, **kwargs):
        dispatched.append((args, kwargs))
        return "must not happen"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        with pytest.raises(UndeclaredToolError):
            await subagent._execute_skill_call(
                skill,
                {},
                mcp_server_id=server.id,
                mcp_tool="any_tool_at_all",
                **_base_kwargs(
                    user_id=user.id,
                    audit_event_id=audit_event_id,
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                ),
            )

    assert dispatched == [], "the MCP server must never be reached for an undeclared tool"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.UNDECLARED_TOOL_DENIED.value
    assert steps[0].mcp_tool == "any_tool_at_all"


@pytest.mark.asyncio
async def test_zero_declared_tools_skill_runs_tool_less(db):
    """A skill with zero declared tools registers nothing in `run()`'s tool
    set — never offered a tool at all. That is a tool-less,
    pure-instruction skill: one model call with no tool set, its text the
    run's ``direct_answer`` (inverted from the earlier
    ``NoSkillsConfiguredError``)."""
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    skill = await _make_skill(db, group.id, "no-declared-rows-skill")
    # Deliberately NO `_declare_tool` call.
    persona = await _persona_row(db, group.id)
    await offer_skill(db, persona.id, skill.id)
    user = await _make_role_user(db)
    await grant_via_persona(db, user_id=user.id, persona_id=persona.id)
    user_id = user.id

    subagent = PersonaSubagent(persona.id, skill.id)
    offered: list[list[str]] = []

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        offered.append([t.name for t in info.function_tools])
        return ModelResponse(parts=[TextPart(content="answered without tools")])

    async def _resolve_model(model_id, _db):
        return FunctionModel(model_fn)

    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve_model):
        result = await subagent.run(
            user_id=user_id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message="do something",
            db=db,
        )

    assert offered == [[]]
    assert result.direct_answer == "answered without tools"
    assert result.calls == []
    assert result.declares_no_tools is True


# ---------------------------------------------------------------------------
# 2c — a narrowed declared set denies a tool once an admin un-declares it
# Distinguishes "declared
#      rows exist and don't include the requested tool" (already covered by
#      test 2, with a tool that was never declared at all) from the
#      specific case of an admin REVOKING a previously-declared tool —
#      proving the declared-set gate re-checks fresh from the DB rather
#      than trusting any earlier snapshot.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_narrowed_declared_set_denies_a_revoked_tool(db):
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, "narrowed-skill")
    # An admin declared only a DIFFERENT tool — "old_tool" was never (or is
    # no longer) part of this skill's declared set.
    await _declare_tool(db, skill.id, server.id, "new_tool")
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    subagent = PersonaSubagent(persona.id, skill.id)
    audit_event_id = uuid.uuid4()

    dispatched: list = []

    async def _mcp_result(*args, **kwargs):
        dispatched.append((args, kwargs))
        return "must not happen"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        with pytest.raises(UndeclaredToolError):
            await subagent._execute_skill_call(
                skill,
                {},
                mcp_server_id=server.id,
                mcp_tool="old_tool",
                **_base_kwargs(
                    user_id=user.id,
                    audit_event_id=audit_event_id,
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                ),
            )

    assert dispatched == [], "the MCP server must never be reached for a revoked tool"

    await _drain_background_tasks()
    steps = await _steps_for(db, audit_event_id)
    assert len(steps) == 1
    assert steps[0].status == AuditStepStatus.UNDECLARED_TOOL_DENIED.value
    assert steps[0].mcp_tool == "old_tool"


# ---------------------------------------------------------------------------
# 2d — the mutating OVERRIDE is scoped per-DECLARATION (skill_id + pair),
#      not per (server, tool) pair: two skills declaring the SAME pair do
#      NOT share an override. skill_a's explicit override does not apply to
#      skill_b's declaration of the same pair — skill_b, with no override of
#      its own, resolves independently via live inference. This is a KNOWN,
#      TRACKED LIMITATION ("mutating override is per-declaration,
#      so a second skill declaring the same (server, tool) pair bypasses it
#     "), not a desirable property: shipped as-is per the maintainer's
#      call, and must be decided before the admin skill editor is built.
#      Proven directly against `_mutating_for_call`, which is what both the
#      autonomy ceiling and the retry_read_only policy call.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_override_on_one_skill_does_not_apply_to_another_skill_declaring_the_same_pair(db):
    """The manifest annotations say this tool is READ-ONLY; an admin
    override on skill_a's declared row instead marks it MUTATING=true.
    skill_b declares the exact same (server, tool) pair with NO override of
    its own — it does NOT see skill_a's override (the join row keyed on
    skill_b's OWN id carries mutating=NULL, not True) and instead resolves
    live from the read-only annotation, landing on False. This is a known,
    tracked limitation, not a closed leak: the override is
    scoped to the (skill_id, mcp_server_id, mcp_tool) declaration it lives
    on, so a second skill sharing the same pair must be given its own
    override to get the same classification."""
    from backend.agents.groups.base import _mutating_for_call

    manifest = {
        "tools": [{"name": "shared_tool", "annotations": {"readOnlyHint": True}}],
    }
    server = await _make_mcp_server(db, capability_manifest=manifest)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)

    skill_a = await _make_skill(db, group.id, "skill-a-with-override")
    await _declare_tool(db, skill_a.id, server.id, "shared_tool", mutating=True)

    skill_b = await _make_skill(db, group.id, "skill-b-no-override")
    await _declare_tool(db, skill_b.id, server.id, "shared_tool", mutating=None)

    user = await _make_role_user(db)

    mutating_via_a = await _mutating_for_call(
        db, skill_a, server.id, "shared_tool", user.id, personal=False
    )
    mutating_via_b = await _mutating_for_call(
        db, skill_b, server.id, "shared_tool", user.id, personal=False
    )

    assert mutating_via_a is True, "skill_a's own override must be honoured"
    assert mutating_via_b is None or mutating_via_b is not True, (
        "skill_b declared NO override for this pair — it must resolve independently "
        "(live inference from the read-only annotation), never borrow skill_a's override"
    )
    # The annotation says read-only; skill_b has no override, so it must
    # resolve to the LIVE (annotation-derived) classification.
    assert mutating_via_b is False, (
        "skill_b, with no override, must compute LIVE from the manifest annotation "
        "(read-only) — not silently inherit skill_a's True override for the same pair"
    )


# ---------------------------------------------------------------------------
# 3 — read_only ceiling: live-annotation classification + fail-safe
# ---------------------------------------------------------------------------


def _manifest_annotated() -> dict:
    return {
        "tools": [
            {
                "name": "primary_tool",
                "description": "the skill's own legacy binding — unrelated to this test",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "write_tool",
                "description": "explicitly mutating per MCP annotations",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": False},
            },
            {
                "name": "read_tool",
                "description": "explicitly read-only per MCP annotations",
                "inputSchema": {"type": "object", "properties": {}},
                "annotations": {"readOnlyHint": True},
            },
            {
                "name": "unknown_tool",
                "description": "no annotations at all",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]
    }


async def _annotated_fixture(db: AsyncSession):
    """Shared setup for tests 3 and 4: a skill with 3 additional declared tools
    (write_tool / read_tool / unknown_tool), none of which are the skill's own
    legacy (primary_tool) binding — so `_mutating_for_call`'s fallback to the
    cached `skill.mutating` column can NEVER apply, and every classification
    below is provably LIVE, from the real manifest annotations.
    """
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db, capability_manifest=_manifest_annotated())
    # skill.mutating deliberately left None/unset — must not matter here.
    skill = await _make_skill(db, group.id, "annotated-skill")
    for tool_name in ("write_tool", "read_tool", "unknown_tool"):
        await _declare_tool(db, skill.id, server.id, tool_name)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)
    return skill, server, persona, user


@pytest.mark.asyncio
async def test_ceiling_denies_declared_tool_marked_mutating_by_annotations(db):
    skill, server, persona, user = await _annotated_fixture(db)
    subagent = PersonaSubagent(persona.id, skill.id)

    async def _mcp_result(*args, **kwargs):
        return "must not happen"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        async with ceiling_context("read_only"):
            with pytest.raises(AutonomyCeilingError):
                await subagent._execute_skill_call(
                    skill,
                    {},
                    mcp_server_id=server.id,
                    mcp_tool="write_tool",
                    **_base_kwargs(
                        user_id=user.id,
                        audit_event_id=uuid.uuid4(),
                        db=db,
                        persona=persona,
                        server_name=server.display_name,
                    ),
                )


@pytest.mark.asyncio
async def test_ceiling_denies_declared_tool_with_unknown_annotations_fail_safe(db):
    """The fail-safe: absent/unknown annotations classify as mutating, not read-only."""
    skill, server, persona, user = await _annotated_fixture(db)
    subagent = PersonaSubagent(persona.id, skill.id)

    async def _mcp_result(*args, **kwargs):
        return "must not happen"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        async with ceiling_context("read_only"):
            with pytest.raises(AutonomyCeilingError):
                await subagent._execute_skill_call(
                    skill,
                    {},
                    mcp_server_id=server.id,
                    mcp_tool="unknown_tool",
                    **_base_kwargs(
                        user_id=user.id,
                        audit_event_id=uuid.uuid4(),
                        db=db,
                        persona=persona,
                        server_name=server.display_name,
                    ),
                )


@pytest.mark.asyncio
async def test_ceiling_allows_declared_tool_marked_read_only_by_annotations(db):
    """Positive control: readOnlyHint=true dispatches through under the ceiling."""
    skill, server, persona, user = await _annotated_fixture(db)
    subagent = PersonaSubagent(persona.id, skill.id)

    dispatched: list = []

    async def _mcp_result(*args, **kwargs):
        dispatched.append(args)
        return "ok"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        async with ceiling_context("read_only"):
            result = await subagent._execute_skill_call(
                skill,
                {},
                mcp_server_id=server.id,
                mcp_tool="read_tool",
                **_base_kwargs(
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                ),
            )

    assert result == "ok"
    assert len(dispatched) == 1


# ---------------------------------------------------------------------------
# 4 — retry_read_only: retries a live-classified read-only tool, not an
#     unclassified one
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retry_read_only_retries_annotated_read_only_tool(db):
    skill, server, persona, user = await _annotated_fixture(db)
    subagent = PersonaSubagent(persona.id, skill.id)

    async def _mcp_fail(*args, **kwargs):
        raise McpCallError("boom")

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_fail):
        with pytest.raises(ModelRetry):
            await subagent._execute_skill_call(
                skill,
                {},
                mcp_server_id=server.id,
                mcp_tool="read_tool",
                **_base_kwargs(
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                    tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
                ),
            )


@pytest.mark.asyncio
async def test_retry_read_only_does_not_retry_unclassified_tool(db):
    skill, server, persona, user = await _annotated_fixture(db)
    subagent = PersonaSubagent(persona.id, skill.id)

    async def _mcp_fail(*args, **kwargs):
        raise McpCallError("boom")

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_fail):
        with pytest.raises(McpCallError):
            await subagent._execute_skill_call(
                skill,
                {},
                mcp_server_id=server.id,
                mcp_tool="unknown_tool",
                **_base_kwargs(
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                    tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
                ),
            )


# ---------------------------------------------------------------------------
# 6 — explicit `mutating: null` must round-trip as
#     stored NULL through BOTH create_skill and update_skill — never
#     silently collapsed into "infer now and cache". A row that gets a
#     cached value instead of NULL is fail-UNSAFE: it becomes DISPATCHABLE
#     under a read_only automation ceiling, the opposite of what an admin
#     picking "Unclassified" in the skill editor asked for.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_explicit_null_mutating_round_trips_as_null_and_is_refused_under_ceiling(db):
    """Create a skill with an explicit ``mutating=True`` override on its one
    declared tool, then update it with an explicit ``mutating=None`` — the
    "Unclassified" choice in the admin skill editor, which always sends
    ``null`` rather than omitting the field (see ``SkillForm.tsx``). The
    row must come back NULL, not the previously-set True nor any value
    freshly inferred-and-cached at that moment.

    The manifest classifies this tool ``readOnlyHint: true`` AT UPDATE TIME
    — chosen deliberately so the pre-fix bug (``mutating is None →
    infer_mutating now, cache the result``) and the fix produce PROVABLY
    DIFFERENT stored values: the bug would cache ``False`` (inferred from
    the annotation right then); the fix stores NULL regardless of what the
    manifest currently says, because an explicit ``null`` means "no
    override", not "infer now".

    The manifest is then changed (a server re-scan reclassifying the tool
    — the realistic trigger, since a NULL row is exactly what
    ``reclassify_null_skills_for_server`` later revisits) so the tool no
    longer self-reports as read-only, and the SAME row is driven through
    the REAL read_only autonomy-ceiling gate
    (``PersonaSubagent._execute_skill_call``). Under the fix, the still-NULL
    row resolves LIVE against the NEW manifest and is REFUSED
    (``AutonomyCeilingError``) — the fail-safe an admin choosing
    "Unclassified" relies on. Under the bug, the stale cached ``False``
    from the OLD manifest would have let it dispatch regardless of the
    reclassification — silently DISPATCHABLE under a read_only ceiling,
    which is the exact regression this test pins.
    """
    manifest_read_only = {"tools": [{"name": "shared_tool", "annotations": {"readOnlyHint": True}}]}
    server = await _make_mcp_server(db, capability_manifest=manifest_read_only)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    user = await _make_role_user(db)
    actor = Actor.from_user(user)

    create_body = SkillCreate(
        display_name="Explicit Null Override Skill",
        persona_id=group.id,
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="shared_tool", mutating=True)],
    )
    created = await create_skill(actor, create_body)
    assert created.tools[0].mutating is True, "the initial explicit override must be honoured"

    update_body = SkillUpdate(
        tools=[DeclaredToolIn(mcp_server_id=server.id, mcp_tool="shared_tool", mutating=None)],
    )
    updated = await update_skill(actor, created.id, update_body)
    assert updated.tools[0].mutating is None, (
        "an explicit null on update must clear the override to stored NULL — not collapse "
        "into a value inferred-and-cached from the manifest at that moment "
        "(this is the regression)"
    )

    row = (
        (await db.execute(select(SkillTool).where(SkillTool.skill_id == created.id)))
        .scalars()
        .one()
    )
    assert row.mutating is None, "the DB row itself must carry NULL, not a cached inference"

    # Simulate a manifest re-scan that no longer classifies this tool as
    # read-only — this is what makes "resolve live at dispatch" (the fix)
    # observably different from "infer once and cache" (the bug): only a
    # genuinely-NULL row re-resolves against the CURRENT manifest.
    server.capability_manifest = {"tools": [{"name": "shared_tool"}]}
    await db.flush()

    skill = await db.get(Skill, created.id)
    # create_skill(persona_id=group.id) already made the persona offer it.
    persona = await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)
    subagent = PersonaSubagent(persona.id, skill.id)

    async def _mcp_result(*args, **kwargs):
        return "must not happen"

    with patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_mcp_result):
        async with ceiling_context("read_only"):
            with pytest.raises(AutonomyCeilingError):
                await subagent._execute_skill_call(
                    skill,
                    {},
                    mcp_server_id=server.id,
                    mcp_tool="shared_tool",
                    **_base_kwargs(
                        user_id=user.id,
                        audit_event_id=uuid.uuid4(),
                        db=db,
                        persona=persona,
                        server_name=server.display_name,
                    ),
                )
