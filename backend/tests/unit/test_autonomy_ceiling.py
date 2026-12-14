"""Unit tests for the autonomy-ceiling gate.

Tests are hermetic — no live LLM, no database.  They drive the gate logic
directly via ``PersonaSubagent._execute_skill_call`` — the per-call safety
chokepoint introduced by the multi-step tool loop — with mocked
collaborators. This is a better seam than driving a full ``Agent.run()`` tool
loop for these tests: the gate logic under test has nothing to do with model
behavior, and ``_execute_skill_call`` is exactly the unit that must be
re-checked on *every* call.

Test matrix:
  1. read_only ceiling + mutating=True  → AutonomyCeilingError, tool NOT called,
     autonomy_denied trace emitted.
  2. read_only ceiling + mutating=None  → denied (fail-safe: unclassified blocks).
  3. read_only ceiling + mutating=False → allowed (dispatch proceeds normally).
  4. ceiling=None (not an automation)   → no gate, normal behavior regardless
     of mutating value.
  5. write_audit_event(automation_id=...) passes the value through to the
     ``_insert_audit_event`` coroutine (column-persistence contract).
  6. ceiling_context() async context manager resets the contextvar on exit.
  7. ceiling_context() resets on exception too (safety).
"""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from backend.agents.automation_ctx import automation_ceiling_ctx, ceiling_context
from backend.agents.groups.base import AutonomyCeilingError, PersonaSubagent
from backend.db.constants import ToolErrorPolicy, TraceEventType
from backend.rbac.enforce import AccessDecision

# ---------------------------------------------------------------------------
# Fake skill / server helpers (no DB)
# ---------------------------------------------------------------------------


@dataclass
class _FakeSkill:
    """Minimal Skill stand-in sufficient for the ceiling gate tests.

    ``mcp_server_id``/``mcp_tool``/``mutating`` no longer exist on the real
    ``Skill`` ORM class (moved to ``skill_tools``, see
    ``_FakeSkillTool`` below) — they're kept here purely as convenient test
    parameters describing the ONE declared tool ``_run_subagent_with_ceiling``
    synthesizes a fake ``skill_tools`` row from.
    """

    name: str
    id: UUID = field(default_factory=uuid4)
    display_name: str = ""
    description: str | None = None
    mcp_server_id: UUID = field(default_factory=uuid4)
    mcp_tool: str = "some_tool"
    subagent_model_id: Any = None
    subagent_model_updated_at: Any = None
    enabled: bool = True
    owner_user_id: UUID | None = None  # None = a shared skill
    mutating: bool | None = None  # The key attribute under test


@dataclass
class _FakeSkillTool:
    """Minimal ``skill_tools`` row stand-in — see ``_FakeSkill``'s docstring."""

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


# ---------------------------------------------------------------------------
# Helper: drive PersonaSubagent._execute_skill_call directly — the per-call
# safety chokepoint. This is a better seam than a full
# Agent.run() tool loop for gate tests: no LLM involved, and it's exactly the
# unit that must be re-checked on *every* call.
#
# Collaborators stubbed:
#   - check_skill_access() → True (RBAC passes — ceiling gate is AFTER this)
#   - write_trace_event    → captured so we can assert events
#   - write_audit_tool_call_step → captured (fire-and-forget; call recorded
#     synchronously here since it's patched, not scheduled as a real task)
#   - _get_server()    → returns fake server (only reached when ceiling passes)
#   - _resolve_auth()  → None
#   - mcp_client.call_tool → dummy result (only reached when ceiling passes)
# ---------------------------------------------------------------------------

_BASE = "backend.agents.groups.base"
_WRITER = "backend.telemetry.writer"


async def _run_subagent_with_ceiling(
    skill: _FakeSkill,
    ceiling: str | None,
) -> tuple[list[dict], Any]:
    """Drive PersonaSubagent._execute_skill_call with a set ceiling.

    Returns (emitted_trace_events, result_or_exc) — ``result_or_exc`` is
    either the tool's return value or the raised exception.
    """
    persona = _FakePersona(name="test-persona")
    server = _fake_server()

    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "seq": seq, "payload": payload})

    subagent = PersonaSubagent(persona_id=persona.id, skill_id=uuid4())

    # `_mutating_for_call` and the declared-tool-set gate
    # both resolve ONLY via `skill_tools` rows now — there is no more
    # fallback to a skill-scoped `mutating` column. Synthesize the ONE
    # declared row this skill "has" (mirroring `skill.mcp_server_id`/
    # `mcp_tool`/`mutating`, which every call below dispatches), so:
    #   - the declared-tool-set gate finds a match (not a no-op UndeclaredToolError)
    #   - `_mutating_for_call` reads this row's `.mutating` override directly
    #     (never falls through to LIVE `infer_mutating` — that path is
    #     covered by `test_declared_tools.py`'s annotated-fixture tests,
    #     which deliberately dispatch OTHER declared tools with no override).
    declared_row = _FakeSkillTool(
        mcp_server_id=skill.mcp_server_id, mcp_tool=skill.mcp_tool, mutating=skill.mutating
    )

    with (
        patch(f"{_BASE}.check_access", new=AsyncMock(return_value=AccessDecision(True))),
        patch(f"{_BASE}.write_trace_event", side_effect=capture_write),
        patch(f"{_BASE}.write_audit_tool_call_step"),
        patch(
            f"{_BASE}._group_subagent.declared_tools_for_skill",
            new=AsyncMock(return_value=[declared_row]),
        ),
        patch.object(subagent, "_get_server", new=AsyncMock(return_value=server)),
        patch.object(subagent, "_resolve_auth", new=AsyncMock(return_value=None)),
        patch.object(subagent, "_ensure_tool_in_manifest", new=AsyncMock(return_value=None)),
        patch(f"{_BASE}.mcp_client.call_tool", new=AsyncMock(return_value={"ok": True})),
    ):
        # Set (or clear) the ceiling contextvar
        if ceiling is not None:
            token = automation_ceiling_ctx.set(ceiling)
        else:
            # Explicitly clear — tests may be run after a previous test that set it
            token = automation_ceiling_ctx.set(None)

        try:
            try:
                result = await subagent._execute_skill_call(
                    skill,
                    {},
                    mcp_server_id=skill.mcp_server_id,
                    mcp_tool=skill.mcp_tool,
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
                return emitted, result
            except Exception as exc:
                return emitted, exc
        finally:
            automation_ceiling_ctx.reset(token)


# ---------------------------------------------------------------------------
# Test 1 — read_only ceiling + mutating=True → AutonomyCeilingError + trace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_read_only_blocks_mutating_true():
    """A mutating (True) skill is denied under a read_only ceiling."""
    skill = _FakeSkill(name="create-event", mutating=True)
    emitted, outcome = await _run_subagent_with_ceiling(skill, "read_only")

    assert isinstance(outcome, AutonomyCeilingError), (
        f"Expected AutonomyCeilingError, got {type(outcome).__name__}: {outcome}"
    )

    denied_events = [e for e in emitted if e["event_type"] == TraceEventType.AUTONOMY_DENIED]
    assert len(denied_events) == 1, f"Expected 1 autonomy_denied trace event, got: {emitted}"

    payload = denied_events[0]["payload"]
    assert payload["skill_name"] == "create-event"
    assert payload["ceiling"] == "read_only"
    assert payload["mutating"] is True


# ---------------------------------------------------------------------------
# Test 2 — read_only ceiling + mutating=None → denied (fail-safe)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_read_only_blocks_unclassified():
    """Unclassified (None) is treated as mutating — fail-safe blocks it."""
    skill = _FakeSkill(name="unknown-tool", mutating=None)
    emitted, outcome = await _run_subagent_with_ceiling(skill, "read_only")

    assert isinstance(outcome, AutonomyCeilingError), (
        f"Expected AutonomyCeilingError, got {type(outcome).__name__}: {outcome}"
    )

    denied_events = [e for e in emitted if e["event_type"] == TraceEventType.AUTONOMY_DENIED]
    assert len(denied_events) == 1, "Expected 1 autonomy_denied trace event"

    payload = denied_events[0]["payload"]
    assert payload["skill_name"] == "unknown-tool"
    assert payload["mutating"] is None


# ---------------------------------------------------------------------------
# Test 3 — read_only ceiling + mutating=False → allowed, dispatch proceeds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_read_only_allows_read_only_skill():
    """A read-only (False) skill is allowed through a read_only ceiling."""
    skill = _FakeSkill(name="list-events", mutating=False)
    emitted, outcome = await _run_subagent_with_ceiling(skill, "read_only")

    # Must NOT raise AutonomyCeilingError
    assert not isinstance(outcome, AutonomyCeilingError), (
        f"Read-only skill should be allowed but got: {outcome}"
    )

    # No autonomy_denied trace event
    denied_events = [e for e in emitted if e["event_type"] == TraceEventType.AUTONOMY_DENIED]
    assert len(denied_events) == 0, f"No denial expected, but got: {denied_events}"

    # Tool dispatch trace must be present (ceiling did not block it)
    tool_called_events = [e for e in emitted if e["event_type"] == TraceEventType.TOOL_CALLED]
    assert len(tool_called_events) == 1, (
        f"Expected tool_called trace after ceiling pass-through, got: {emitted}"
    )


# ---------------------------------------------------------------------------
# Test 4 — ceiling=None → no gate, normal dispatch regardless of mutating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_ceiling_allows_any_skill():
    """With no ceiling (normal interactive turn), any skill dispatches normally."""
    for mutating_val in (True, False, None):
        skill = _FakeSkill(name=f"some-skill-{mutating_val}", mutating=mutating_val)
        emitted, outcome = await _run_subagent_with_ceiling(skill, None)

        assert not isinstance(outcome, AutonomyCeilingError), (
            f"No ceiling set — should not gate (mutating={mutating_val}), got: {outcome}"
        )
        assert not isinstance(outcome, Exception), (
            f"Unexpected exception (mutating={mutating_val}): {outcome}"
        )

        denied_events = [e for e in emitted if e["event_type"] == TraceEventType.AUTONOMY_DENIED]
        assert len(denied_events) == 0, (
            f"No denial expected with no ceiling (mutating={mutating_val}): {denied_events}"
        )


# ---------------------------------------------------------------------------
# Test 5 — write_audit_event passes automation_id to _insert_audit_event
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_audit_event_passes_automation_id():
    """write_audit_event(automation_id=...) threads it into the _insert_audit_event task."""
    import asyncio

    from backend.db.constants import AuditStatus
    from backend.telemetry.writer import write_audit_event

    automation_id = uuid4()
    captured: list[dict] = []

    async def fake_insert(**kwargs):
        captured.append(kwargs)

    # write_audit_event fires _insert_audit_event via asyncio.create_task; patch the
    # insert with an async capturer and yield a tick so the fire-and-forget task runs.
    with patch("backend.telemetry.writer._insert_audit_event", side_effect=fake_insert):
        write_audit_event(
            user_id=uuid4(),
            user_role="employee",
            status=AuditStatus.SUCCESS,
            automation_id=automation_id,
        )
        await asyncio.sleep(0)

    assert len(captured) == 1, "the insert task should have run exactly once"
    assert captured[0].get("automation_id") == automation_id


# ---------------------------------------------------------------------------
# Test 6 — ceiling_context() resets on normal exit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_context_resets_on_exit():
    """ceiling_context() leaves the contextvar at its original value after the block."""
    assert automation_ceiling_ctx.get() is None, "Pre-condition: contextvar starts as None"

    async with ceiling_context("read_only"):
        assert automation_ceiling_ctx.get() == "read_only"

    assert automation_ceiling_ctx.get() is None, "Should be reset to None after context exits"


# ---------------------------------------------------------------------------
# Test 7 — ceiling_context() resets even when an exception is raised inside
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_context_resets_on_exception():
    """ceiling_context() resets the contextvar even when the body raises."""
    assert automation_ceiling_ctx.get() is None

    with pytest.raises(ValueError, match="boom"):
        async with ceiling_context("read_only"):
            assert automation_ceiling_ctx.get() == "read_only"
            raise ValueError("boom")

    assert automation_ceiling_ctx.get() is None, (
        "Contextvar must be reset even when the context body raises"
    )
