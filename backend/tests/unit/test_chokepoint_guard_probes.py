"""Mutation-proven guard tests for the chokepoint invariants.

``PersonaSubagent._execute_skill_call``/``_build_skill_tool`` in
``backend/agents/groups/base.py`` is the single most security-critical
function in the product — see the module's docstring This
file targets the invariants the module docstring lists that are NOT already fully
pinned by ``test_autonomy_ceiling.py`` (fail-safe direction),
``test_declared_tools.py`` (declared-set gate + per-declaration override
scoping), ``test_tool_error_policy.py`` (retry-policy fail-safe + sanitized
error), and ``test_multi_step_subagent.py`` (RBAC/ceiling fire on every
call, args_validator):

  - Invariant 2: the ordering RBAC -> autonomy ceiling -> declared-set ->
    dispatch is load-bearing, and attachment-token substitution happens
    strictly after the first two gates and immediately before dispatch.
  - Invariant 4: a denial (RBACDeniedError / AutonomyCeilingError /
    UndeclaredToolError) is never a ``ModelRetry`` — it always propagates as
    a raw exception, never text the model could read and route around.
  - Invariant 5: ``sequential=True`` is set on every registered ``Tool``.
  - Invariant 6: ``max_retries`` is bumped to the hard tool-call limit
    AFTER ``Tool.from_schema`` construction (not passed as a constructor
    kwarg, which ``Tool.from_schema`` doesn't accept).

Hermetic — no live LLM, no database. Same seam and mocking style as
``test_autonomy_ceiling.py``: drives ``PersonaSubagent._execute_skill_call``
directly with every collaborator except the function under test mocked, and
``PersonaSubagent._build_skill_tool`` directly for the Tool-construction
invariants.
"""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from pydantic_ai import ModelRetry, Tool

from backend.agents.automation_ctx import automation_ceiling_ctx
from backend.agents.groups.base import (
    AutonomyCeilingError,
    PersonaSubagent,
    RBACDeniedError,
    UndeclaredToolError,
)
from backend.constants import DEFAULT_TOOL_FAILURE_RETRY_LIMIT
from backend.db.constants import ToolErrorPolicy, TraceEventType
from backend.rbac.enforce import AccessDecision

_BASE = "backend.agents.groups.base"


@dataclass
class _FakeSkill:
    name: str
    id: UUID = field(default_factory=uuid4)
    display_name: str = ""
    description: str | None = None
    enabled: bool = True
    owner_user_id: UUID | None = None  # None = a shared skill


@dataclass
class _FakeSkillTool:
    mcp_server_id: UUID
    mcp_tool: str
    mutating: bool | None


@dataclass
class _FakePersona:
    """Minimal Persona stand-in (skill groups are gone).
    The personal-skill capability re-check keys on the SKILL's
    ``owner_user_id``, not the persona's."""

    name: str
    id: UUID = field(default_factory=uuid4)
    model_id: UUID = field(default_factory=uuid4)
    icon_url: Any = None
    description: Any = None
    prompt: str = ""
    enabled: bool = True
    owner_user_id: UUID | None = None


def _fake_server(kind: str = "native_mcp") -> MagicMock:
    srv = MagicMock()
    srv.id = uuid4()
    srv.display_name = "fake-server"
    srv.kind = kind
    srv.enabled = True
    srv.auth_type = None
    srv.base_url = "http://fake"
    srv.capability_manifest = None
    return srv


async def _drive(
    *,
    rbac_granted: bool,
    ceiling: str | None,
    declared_rows: list[_FakeSkillTool],
    mcp_server_id: UUID,
    mcp_tool: str = "some_tool",
    arguments: dict[str, Any] | None = None,
    attachment_refs: list | None = None,
) -> tuple[list[dict], Any]:
    """Drive ``_execute_skill_call`` with every collaborator but the function
    under test mocked. Returns (emitted_trace_events, result_or_exception).
    """
    skill = _FakeSkill(name="test-skill")
    persona = _FakePersona(name="test-persona")
    server = _fake_server()

    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    subagent = PersonaSubagent(persona_id=persona.id, skill_id=uuid4())

    with (
        patch(
            f"{_BASE}.check_access",
            new=AsyncMock(
                return_value=AccessDecision(rbac_granted, None if rbac_granted else "persona")
            ),
        ),
        patch(f"{_BASE}.write_trace_event", side_effect=capture_write),
        patch(f"{_BASE}.write_audit_tool_call_step"),
        patch(
            f"{_BASE}._group_subagent.declared_tools_for_skill",
            new=AsyncMock(return_value=declared_rows),
        ),
        patch.object(subagent, "_get_server", new=AsyncMock(return_value=server)),
        patch.object(subagent, "_resolve_auth", new=AsyncMock(return_value=None)),
        patch.object(subagent, "_ensure_tool_in_manifest", new=AsyncMock(return_value=None)),
        patch(f"{_BASE}.mcp_client.call_tool", new=AsyncMock(return_value={"ok": True})),
    ):
        token = automation_ceiling_ctx.set(ceiling)
        try:
            try:
                result = await subagent._execute_skill_call(
                    skill,
                    arguments if arguments is not None else {},
                    mcp_server_id=mcp_server_id,
                    mcp_tool=mcp_tool,
                    user_id=uuid4(),
                    audit_event_id=uuid4(),
                    db=AsyncMock(),
                    persona=persona,
                    server_name=server.display_name,
                    seq_ref=[0],
                    position_ref=[0],
                    calls=[],
                    failed_calls=[],
                    tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
                    attachment_refs=attachment_refs,
                )
                return emitted, result
            except Exception as exc:
                return emitted, exc
        finally:
            automation_ceiling_ctx.reset(token)


def _event_types(emitted: list[dict]) -> list[str]:
    return [e["event_type"] for e in emitted]


# ---------------------------------------------------------------------------
# Invariant 2 — ordering: RBAC -> ceiling -> declared-set -> dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rbac_denial_short_circuits_before_ceiling_or_declared_set_are_checked():
    """RBAC denies; a read_only ceiling AND the declared-set gate would ALSO
    deny this exact call (mutating=True, and the row is simply absent from
    the declared set) — but the function must stop at RBAC and never reach
    either later gate.
    """
    server_id = uuid4()
    emitted, outcome = await _drive(
        rbac_granted=False,
        ceiling="read_only",
        declared_rows=[],  # would ALSO deny via the declared-set gate
        mcp_server_id=server_id,
        mcp_tool="mutating-tool",
    )

    assert isinstance(outcome, RBACDeniedError), f"expected RBACDeniedError, got {outcome!r}"
    types = _event_types(emitted)
    assert TraceEventType.RBAC_DENIED in types
    assert TraceEventType.AUTONOMY_DENIED not in types, (
        "ceiling gate must not have been reached when RBAC already denied"
    )
    assert TraceEventType.UNDECLARED_TOOL_DENIED not in types, (
        "declared-set gate must not have been reached when RBAC already denied"
    )


@pytest.mark.asyncio
async def test_ceiling_denial_short_circuits_before_declared_set_is_checked():
    """RBAC passes; the ceiling denies (mutating=True, unclassified via the
    live path since no override row matches); the declared-set gate would
    ALSO deny this call (row absent) — but the function must stop at the
    ceiling and never reach the declared-set gate.
    """
    server_id = uuid4()
    with patch(
        "backend.services.tool_classification.infer_mutating", new=AsyncMock(return_value=True)
    ):
        emitted, outcome = await _drive(
            rbac_granted=True,
            ceiling="read_only",
            declared_rows=[],  # no matching row -> infer_mutating path; would ALSO be undeclared
            mcp_server_id=server_id,
            mcp_tool="mutating-tool",
        )

    assert isinstance(outcome, AutonomyCeilingError), (
        f"expected AutonomyCeilingError, got {outcome!r}"
    )
    types = _event_types(emitted)
    assert TraceEventType.AUTONOMY_DENIED in types
    assert TraceEventType.UNDECLARED_TOOL_DENIED not in types, (
        "declared-set gate must not have been reached when the ceiling already denied"
    )


@pytest.mark.asyncio
async def test_declared_set_gate_runs_last_and_blocks_dispatch():
    """RBAC passes, no ceiling is active (normal interactive turn) — the
    declared-set gate is the only thing standing between the model and
    dispatch, and it must actually block: the MCP call and the TOOL_CALLED
    trace must never fire.
    """
    server_id = uuid4()
    emitted, outcome = await _drive(
        rbac_granted=True,
        ceiling=None,
        declared_rows=[],  # not declared
        mcp_server_id=server_id,
        mcp_tool="undeclared-tool",
    )

    assert isinstance(outcome, UndeclaredToolError), (
        f"expected UndeclaredToolError, got {outcome!r}"
    )
    types = _event_types(emitted)
    assert TraceEventType.UNDECLARED_TOOL_DENIED in types
    assert TraceEventType.TOOL_CALLED not in types, "dispatch must not have been reached"


# ---------------------------------------------------------------------------
# Invariant 2 (continued) — attachment substitution runs strictly after both
# gates and immediately before dispatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attachment_substitution_not_reached_when_rbac_denies():
    """An out-of-range ``<attachment:N>`` token would normally raise
    ``ModelRetry`` from substitution — but RBAC denies first, so the
    function must raise ``RBACDeniedError``, never reach substitution, and
    never raise ``ModelRetry``.
    """
    server_id = uuid4()
    emitted, outcome = await _drive(
        rbac_granted=False,
        ceiling=None,
        declared_rows=[_FakeSkillTool(mcp_server_id=server_id, mcp_tool="t", mutating=False)],
        mcp_server_id=server_id,
        mcp_tool="t",
        arguments={"file": "<attachment:99>"},
        attachment_refs=[],
    )
    assert isinstance(outcome, RBACDeniedError)
    assert not isinstance(outcome, ModelRetry)


@pytest.mark.asyncio
async def test_attachment_substitution_reached_only_once_guards_pass():
    """Same malformed token, but RBAC/ceiling/declared-set all pass this
    time — substitution IS reached and raises ``ModelRetry`` for the
    out-of-range token, proving where the substitution point actually sits
    relative to the guards (immediately before dispatch, inside the
    dispatch try-block).
    """
    server_id = uuid4()
    emitted, outcome = await _drive(
        rbac_granted=True,
        ceiling=None,
        declared_rows=[_FakeSkillTool(mcp_server_id=server_id, mcp_tool="t", mutating=False)],
        mcp_server_id=server_id,
        mcp_tool="t",
        arguments={"file": "<attachment:99>"},
        attachment_refs=[],
    )
    assert isinstance(outcome, ModelRetry), (
        f"expected ModelRetry from substitution, got {outcome!r}"
    )
    types = _event_types(emitted)
    assert TraceEventType.TOOL_CALLED in types, (
        "TOOL_CALLED is emitted before the dispatch try-block, so it must "
        "still fire even though the dispatch itself failed inside substitution"
    )


# ---------------------------------------------------------------------------
# Invariant 4 — denials are never ModelRetry, and terminate the turn
# ---------------------------------------------------------------------------


def test_denial_exception_classes_are_not_modelretry():
    """Structural check: a denial must be a RAW exception pydantic-ai cannot
    convert into a model-visible retry. If any of these were ever changed to
    subclass ``ModelRetry`` (or a denial path started raising ``ModelRetry``
    directly), a denial could be fed back to the model as text it could read
    and route around (skill-name / tool-name probing) instead of terminating
    the turn.
    """
    for exc_cls in (RBACDeniedError, AutonomyCeilingError, UndeclaredToolError):
        assert not issubclass(exc_cls, ModelRetry), (
            f"{exc_cls.__name__} must never be (or become) a ModelRetry subclass"
        )


@pytest.mark.asyncio
async def test_rbac_denial_propagates_as_raw_exception_not_swallowed():
    """The RBAC-denied outcome returned by the harness (which captures
    whatever ``_execute_skill_call`` raised) must be the raw
    ``RBACDeniedError`` itself — not a string, not None, not a result dict.
    A denial that got caught and converted to a return value anywhere in the
    chokepoint would silently defeat this invariant.
    """
    server_id = uuid4()
    _, outcome = await _drive(
        rbac_granted=False,
        ceiling=None,
        declared_rows=[_FakeSkillTool(mcp_server_id=server_id, mcp_tool="t", mutating=False)],
        mcp_server_id=server_id,
        mcp_tool="t",
    )
    assert isinstance(outcome, RBACDeniedError)


# ---------------------------------------------------------------------------
# Invariant 5 / 6 — Tool construction: sequential=True, max_retries bump
# ---------------------------------------------------------------------------


def _build_tool_for_test() -> Tool:
    skill = _FakeSkill(name="test-skill")
    persona = _FakePersona(name="test-persona")
    subagent = PersonaSubagent(persona_id=persona.id, skill_id=uuid4())
    return subagent._build_skill_tool(
        skill,
        mcp_server_id=uuid4(),
        mcp_tool="some_tool",
        tool_name="test-skill",
        input_schema={"type": "object", "properties": {}},
        description="a tool",
        user_id=uuid4(),
        audit_event_id=uuid4(),
        db=AsyncMock(),
        persona=persona,
        server_name="fake-server",
        seq_ref=[0],
        position_ref=[0],
        calls=[],
        failed_calls=[],
        tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
        attachment_refs=None,
    )


def test_every_registered_tool_is_sequential():
    """``sequential=True`` is load-bearing: it serialises tool execution
    within one model response so the shared ``seq_ref``/``position_ref``
    counters are never mutated concurrently. See the module docstring.
    """
    tool = _build_tool_for_test()
    assert tool.sequential is True


def test_max_retries_is_bumped_past_the_agent_default():
    """``max_retries`` must be bumped to the budget's failure limit + 1 (the
    default ``DEFAULT_TOOL_FAILURE_RETRY_LIMIT``, 10, + 1 when the builder gets
    no budget) — strictly greater than the agent's own
    ``retries=2`` default — so pydantic-ai's per-tool retry ceiling can never
    fire before OUR failures-in-a-row check in ``_dispatch_tool_call`` gets a
    chance to cleanly terminate the turn. ``Tool.from_schema`` has no
    ``retries``/``max_retries`` constructor parameter, so this can only be
    satisfied by an assignment AFTER construction.
    """
    tool = _build_tool_for_test()
    assert tool.max_retries == DEFAULT_TOOL_FAILURE_RETRY_LIMIT + 1
    assert tool.max_retries != 2, "must not be left at the Agent's own retries=2 default"


# ---------------------------------------------------------------------------
# No auth resolution or outbound manifest fetch for a
# call RBAC is about to deny
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_auth_resolution_or_manifest_fetch_when_rbac_denies():
    """Pins the ORDERING between ``_check_dispatch_guards`` and
    ``_resolve_server_for_dispatch`` by asserting on an OBSERVABLE EFFECT,
    not on which helper ran first: when RBAC denies, ``_resolve_auth``
    (decrypts the user's OAuth token / static API key) and
    ``_ensure_tool_in_manifest`` (live outbound HTTP to the third-party
    server, carrying credentials) must NEVER run. The split makes
    swapping the two calls in ``_execute_skill_call`` a two-line edit; this
    is the regression test for that specific swap.
    """
    skill = _FakeSkill(name="test-skill")
    persona = _FakePersona(name="test-persona")
    server = _fake_server()
    server_id = uuid4()

    subagent = PersonaSubagent(persona_id=persona.id, skill_id=uuid4())
    resolve_auth_mock = AsyncMock(return_value=None)
    ensure_manifest_mock = AsyncMock(return_value=None)

    with (
        patch(
            f"{_BASE}.check_access", new=AsyncMock(return_value=AccessDecision(False, "persona"))
        ),
        patch(f"{_BASE}.write_trace_event"),
        patch(f"{_BASE}.write_audit_tool_call_step"),
        patch(
            f"{_BASE}._group_subagent.declared_tools_for_skill",
            new=AsyncMock(return_value=[]),
        ),
        patch.object(subagent, "_get_server", new=AsyncMock(return_value=server)),
        patch.object(subagent, "_resolve_auth", new=resolve_auth_mock),
        patch.object(subagent, "_ensure_tool_in_manifest", new=ensure_manifest_mock),
        patch(f"{_BASE}.mcp_client.call_tool", new=AsyncMock(return_value={"ok": True})),
    ):
        token = automation_ceiling_ctx.set(None)
        try:
            with pytest.raises(RBACDeniedError):
                await subagent._execute_skill_call(
                    skill,
                    {},
                    mcp_server_id=server_id,
                    mcp_tool="some_tool",
                    user_id=uuid4(),
                    audit_event_id=uuid4(),
                    db=AsyncMock(),
                    persona=persona,
                    server_name=server.display_name,
                    seq_ref=[0],
                    position_ref=[0],
                    calls=[],
                    failed_calls=[],
                    tool_error_policy=ToolErrorPolicy.RETRY_READ_ONLY,
                )
        finally:
            automation_ceiling_ctx.reset(token)

    resolve_auth_mock.assert_not_called()
    ensure_manifest_mock.assert_not_called()
