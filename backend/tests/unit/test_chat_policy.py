"""Unit tests for the chat-policy guard (enforcement).

All tests are hermetic: FunctionModel/AsyncMock, no live LLM, no database.
Mirrors the patterns in test_strict_routing_and_selection.py.
"""

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from backend.agents.chat_policy import (
    EffectivePolicy,
    _build_guard_system_prompt,
    _has_lists,
    _PolicyVerdict,
    resolve_effective_policy,
    run_policy_guard,
)
from backend.constants import CHAT_POLICY_DEFAULT_REFUSAL
from backend.db.constants import TraceEventType
from backend.tests.fixtures.caplog_records import own_records


@pytest.fixture(autouse=True)
def _no_security_profile():
    """These tests mock the DB for the global layer; the
    user has no security profile (its precedence is covered against a real
    database in test_chat_policy_profile.py)."""
    with patch(
        "backend.agents.chat_policy._chat_policy.get_user_security_profile",
        new=AsyncMock(return_value=None),
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_policy(
    *,
    whitelist: str | None = None,
    blacklist: str | None = None,
    refusal_message: str = "Blocked.",
) -> EffectivePolicy:
    return EffectivePolicy(
        enabled=True,
        whitelist=whitelist,
        blacklist=blacklist,
        refusal_message=refusal_message,
    )


def _blocked_model_fn(messages: list, info: AgentInfo) -> ModelResponse:
    """Always returns allowed=false."""
    return ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="policy_verdict",
                args={"allowed": False, "reason": "Topic is on the blacklist."},
            )
        ]
    )


def _allowed_model_fn(messages: list, info: AgentInfo) -> ModelResponse:
    """Always returns allowed=true."""
    return ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="policy_verdict",
                args={"allowed": True, "reason": "Message is on-topic."},
            )
        ]
    )


async def _run_guard(
    message: str,
    policy: EffectivePolicy,
    model_fn: Any,
    *,
    actor: str | None = None,
) -> tuple[_PolicyVerdict, list[dict]]:
    """Run run_policy_guard with a FunctionModel, capture trace events.

    ``actor`` is forwarded to ``run_policy_guard`` only when given, so
    existing callers exercise the default (``"supervisor"``) unchanged.
    """
    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "actor": actor, "payload": payload})

    guard_model = FunctionModel(model_fn)
    seq = [0]
    kwargs: dict[str, Any] = {} if actor is None else {"actor": actor}

    with patch("backend.agents.llm.write_trace_event", side_effect=capture_write):
        verdict = await run_policy_guard(
            message,
            policy,
            guard_model,
            audit_event_id=uuid4(),
            seq=seq,
            **kwargs,
        )

    return verdict, emitted


# ---------------------------------------------------------------------------
# Test 1 — _has_lists helper
# ---------------------------------------------------------------------------


def test_has_lists_both_none():
    policy = _make_policy(whitelist=None, blacklist=None)
    assert not _has_lists(policy)


def test_has_lists_whitelist_only():
    policy = _make_policy(whitelist="HR topics", blacklist=None)
    assert _has_lists(policy)


def test_has_lists_blacklist_only():
    policy = _make_policy(whitelist=None, blacklist="Competitor products")
    assert _has_lists(policy)


def test_has_lists_both_blank_strings():
    policy = _make_policy(whitelist="   ", blacklist="")
    assert not _has_lists(policy)


# ---------------------------------------------------------------------------
# Test 2 — _build_guard_system_prompt includes correct policy sections
# ---------------------------------------------------------------------------


def test_system_prompt_whitelist_only():
    policy = _make_policy(whitelist="HR and benefits topics", blacklist=None)
    prompt = _build_guard_system_prompt(policy)
    assert "WHITELIST ONLY" in prompt
    assert "HR and benefits topics" in prompt
    assert "BLACKLIST" not in prompt.upper() or "WHITELIST + BLACKLIST" not in prompt


def test_system_prompt_blacklist_only():
    policy = _make_policy(whitelist=None, blacklist="Competitor products")
    prompt = _build_guard_system_prompt(policy)
    assert "BLACKLIST ONLY" in prompt
    assert "Competitor products" in prompt
    assert "WHITELIST ONLY" not in prompt


def test_system_prompt_both_lists():
    policy = _make_policy(whitelist="HR topics", blacklist="Legal discussions")
    prompt = _build_guard_system_prompt(policy)
    assert "WHITELIST + BLACKLIST" in prompt
    assert "HR topics" in prompt
    assert "Legal discussions" in prompt
    assert "blacklist wins" in prompt.lower()


# ---------------------------------------------------------------------------
# Test 3 — run_policy_guard: blocked verdict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guard_returns_blocked_verdict():
    """FunctionModel returns allowed=false → verdict.allowed is False."""
    policy = _make_policy(blacklist="Competitor products")
    verdict, _ = await _run_guard("Tell me about CompetitorX features.", policy, _blocked_model_fn)
    assert verdict.allowed is False
    assert verdict.reason


# ---------------------------------------------------------------------------
# Test 4 — run_policy_guard: allowed verdict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guard_returns_allowed_verdict():
    """FunctionModel returns allowed=true → verdict.allowed is True."""
    policy = _make_policy(whitelist="HR and benefits topics")
    verdict, _ = await _run_guard("What are my vacation days?", policy, _allowed_model_fn)
    assert verdict.allowed is True


# ---------------------------------------------------------------------------
# Test 4b — run_policy_guard: actor threading
#
# ``run_policy_guard`` writes trace rows via ``run_agent_with_retry``'s
# ``actor`` kwarg. To get a REAL persisted trace row (not just the
# stream-only LLM_REQUEST/RESPONSE_PAYLOAD pair) the FunctionModel below
# fails strict schema validation once and succeeds on retry — mirrors
# ``test_strict_routing_and_selection.py::test_routing_invalid_then_valid_emits_retry_event``.
# That produces one genuine ``output_validation_retry`` row whose ``actor``
# column is asserted directly, proving the parameter actually reaches the
# trace writer rather than merely being accepted and dropped.
# ---------------------------------------------------------------------------


def _make_invalid_then_valid_model_fn() -> Any:
    call_count = [0]

    def model_fn(messages: list, info: AgentInfo) -> ModelResponse:
        call_count[0] += 1
        if call_count[0] == 1:
            # First call — "allowed" is not a valid bool, fails schema
            # validation and forces a RetryPromptPart.
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="policy_verdict",
                        args={"allowed": "not-a-bool", "reason": "malformed"},
                    )
                ]
            )
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="policy_verdict",
                    args={"allowed": True, "reason": "Message is on-topic."},
                )
            ]
        )

    return model_fn


@pytest.mark.asyncio
async def test_guard_default_actor_is_supervisor():
    """Chat's call site never passes ``actor`` — the default must stay 'supervisor'.

    Guards against a signature change breaking the chat hot path (a
    defaulted kwarg only).
    """
    policy = _make_policy(whitelist="HR and benefits topics")
    verdict, emitted = await _run_guard(
        "What are my vacation days?", policy, _make_invalid_then_valid_model_fn()
    )
    assert verdict.allowed is True

    retry_events = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(retry_events) == 1, f"Expected 1 retry event, got {len(retry_events)}: {emitted}"
    assert retry_events[0]["actor"] == "supervisor"


@pytest.mark.asyncio
async def test_guard_automation_actor_is_recorded():
    """An automation ai_step dispatch passes actor='automation' explicitly —
    its guard trace rows must be labelled 'automation', not 'supervisor'."""
    policy = _make_policy(blacklist="Competitor products")
    verdict, emitted = await _run_guard(
        "Tell me about CompetitorX.",
        policy,
        _make_invalid_then_valid_model_fn(),
        actor="automation",
    )
    assert verdict.allowed is True

    retry_events = [e for e in emitted if e["event_type"] == TraceEventType.OUTPUT_VALIDATION_RETRY]
    assert len(retry_events) == 1, f"Expected 1 retry event, got {len(retry_events)}: {emitted}"
    assert retry_events[0]["actor"] == "automation"


# ---------------------------------------------------------------------------
# Test 5 — resolve_effective_policy: global disabled → None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_policy_global_disabled_returns_none():
    """When system_config.chat_policy_enabled=False, resolve returns None (skip guard)."""
    fake_config = MagicMock()
    fake_config.chat_policy_enabled = False

    fake_user = MagicMock()

    async def fake_get(model_cls, pk):
        if "SystemConfig" in str(model_cls) or model_cls.__name__ == "SystemConfig":
            return fake_config
        if "User" in str(model_cls) or model_cls.__name__ == "User":
            return fake_user
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)

    result = await resolve_effective_policy(uuid4(), db)
    assert result is None


# ---------------------------------------------------------------------------
# Test 6 — resolve_effective_policy: global enabled, no profile, both lists blank → None
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_policy_no_lists_returns_none():
    """Policy enabled globally but both lists are None → None (no guard needed)."""
    fake_config = MagicMock()
    fake_config.chat_policy_enabled = True
    fake_config.chat_policy_whitelist = None
    fake_config.chat_policy_blacklist = None
    fake_config.chat_policy_refusal_message = None

    fake_user = MagicMock()

    async def fake_get(model_cls, pk):
        if "SystemConfig" in str(model_cls):
            return fake_config
        if "User" in str(model_cls):
            return fake_user
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)

    # No security profile (autouse fixture); the global config applies
    fake_result = MagicMock()
    fake_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=fake_result)

    result = await resolve_effective_policy(uuid4(), db)
    assert result is None


# ---------------------------------------------------------------------------
# Test 7 — resolve_effective_policy: global enabled with blacklist, no profile → returns policy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_policy_global_with_blacklist():
    """Global policy enabled + blacklist set + no profile → EffectivePolicy returned."""
    fake_config = MagicMock()
    fake_config.chat_policy_enabled = True
    fake_config.chat_policy_whitelist = None
    fake_config.chat_policy_blacklist = "Competitor products"
    fake_config.chat_policy_refusal_message = "Custom global refusal"

    fake_user = MagicMock()

    async def fake_get(model_cls, pk):
        if "SystemConfig" in str(model_cls):
            return fake_config
        if "User" in str(model_cls):
            return fake_user
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)

    fake_result = MagicMock()
    fake_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=fake_result)

    result = await resolve_effective_policy(uuid4(), db)

    assert result is not None
    assert result.enabled is True
    assert result.blacklist == "Competitor products"
    assert result.whitelist is None
    assert result.refusal_message == "Custom global refusal"


# ---------------------------------------------------------------------------
# Test 10 — resolve_effective_policy: refusal_message falls back to default
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_policy_refusal_message_default_fallback():
    """When the global config has no refusal_message, the default constant is used."""
    fake_config = MagicMock()
    fake_config.chat_policy_enabled = True
    fake_config.chat_policy_whitelist = None
    fake_config.chat_policy_blacklist = "Competitor products"
    fake_config.chat_policy_refusal_message = None  # no custom global message

    fake_user = MagicMock()

    async def fake_get(model_cls, pk):
        if "SystemConfig" in str(model_cls):
            return fake_config
        if "User" in str(model_cls):
            return fake_user
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)

    fake_result = MagicMock()
    fake_result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=fake_result)

    result = await resolve_effective_policy(uuid4(), db)

    assert result is not None
    assert result.refusal_message == CHAT_POLICY_DEFAULT_REFUSAL


# ---------------------------------------------------------------------------
# Tests 11–16 — Supervisor integration (end-to-end with FunctionModel)
# ---------------------------------------------------------------------------
#
# These tests drive Supervisor.run() with a FunctionModel, stubbing out:
#   - db (AsyncSession mock)
#   - resolve_effective_policy
#   - run_policy_guard  (for specific guard-response scenarios)
#   - resolve_model      (returns the FunctionModel directly)
#
# They verify the overall supervisor contract without a live DB or LLM.
# ---------------------------------------------------------------------------


# The model lists the tests below run against: ``(kind, key)`` ->
# ordered model ids. ``_make_db_mock`` resets it with the system settings it
# is given; ``_register`` adds a persona's / skill's list. The autouse fixture
# below patches the list readers to serve it.
_LISTS: dict[tuple[str, Any], list[Any]] = {}


def _register(persona: Any, skill: Any = None) -> None:
    """The persona's list is its ``model_id``; a skill's is its
    ``subagent_model_id`` override when set."""
    _LISTS[("persona", persona.id)] = [persona.model_id]
    if skill is not None and skill.subagent_model_id is not None:
        _LISTS[("skill", skill.id)] = [skill.subagent_model_id]


@pytest.fixture(autouse=True)
def _serve_the_model_lists():
    from backend.schemas.model_settings import ModelListModelEntry
    from backend.services import model_settings as ms

    _LISTS.clear()

    async def load_list(_db: Any, owner: Any) -> list[Any]:
        return [ModelListModelEntry(model_id=m) for m in _LISTS.get((owner.kind, owner.key), [])]

    async def expand(_db: Any, entries: Any) -> list[Any]:
        return [
            ms.ExpandedModel(
                model_id=e.model_id,
                via_chain=None,
                via_chain_name=None,
                entry_position=i,
                display_name=f"model-{i}",
            )
            for i, e in enumerate(entries)
        ]

    with (
        patch.object(ms, "load_list", new=load_list),
        patch.object(ms, "expand", new=expand),
    ):
        yield
    _LISTS.clear()


@dataclass
class _FakeGroup:
    name: str
    display_name: str = ""
    enabled: bool = True
    id: Any = field(default_factory=uuid4)
    icon_url: str | None = None
    owner_user_id: Any = None
    # Registered as the persona's / skill's model list (`_register`): the guard's model order reads
    # the persona's model and (as the stand-in skill of `offers_for_personas`) a skill override.
    model_id: Any = field(default_factory=uuid4)
    subagent_model_id: Any = None
    # Read by the Supervisor's effective tool-call limits.
    tool_call_hard_limit: int = 10
    tool_call_soft_limit: int | None = None
    tool_failure_retry_limit: int = 10


@pytest.fixture(autouse=True)
def _one_selected_persona_offering_one_skill():
    """These tests exercise the chat-policy guard, not dispatch — give every
    one of them one selected persona (its own run answers, no
    routing call), without a real database. The guard's own model
    resolution (``backend.agents.chat_policy.resolve_model``) returns a fake
    model; the tests below that pin the ORDER patch it themselves."""
    fake = _FakeGroup(name="calendar-api")
    fake.description = None
    _register(fake)
    with (
        patch(
            "backend.agents.supervisor._supervisor.live_selection",
            new=AsyncMock(return_value=[fake]),
        ),
        patch(
            "backend.agents.supervisor._supervisor.offers_for_personas",
            new=AsyncMock(return_value=[(fake, fake)]),
        ),
        patch(
            "backend.agents.chat_policy.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
    ):
        yield


@dataclass
class _FakeModel:
    """Minimal model stand-in that quacks like a pydantic-ai model."""

    model_name: str = "fake-model"


def _fake_subagent_cls(called: list[bool]):
    """Stand-in for ``PersonaSubagent`` (one selected persona
    -> its own run, no routing): records that the turn reached it and
    answers directly."""
    from backend.agents.groups.base import SubagentRunResult

    class _FakeSubagent:
        def __init__(self, persona_id: Any, skill_id: Any, detail_level: Any = None) -> None:
            pass

        async def run(self, **kwargs: Any) -> SubagentRunResult:
            called[0] = True
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=kwargs["sequence"],
                direct_answer="Here is the answer.",
            )

    return _FakeSubagent


def _make_db_mock(
    *,
    supervisor_model_id: Any = None,
    guard_model_id: Any = None,
    chat_policy_enabled: bool = False,
    groups: list | None = None,
) -> AsyncMock:
    """Build a minimal AsyncSession mock wired to return fake config + groups."""
    cfg = MagicMock()
    _LISTS[("system", "supervisor")] = [supervisor_model_id or uuid4()]
    if guard_model_id is not None:
        _LISTS[("system", "guard")] = [guard_model_id]
    cfg.chat_policy_enabled = chat_policy_enabled
    cfg.chat_policy_whitelist = None
    cfg.chat_policy_blacklist = None
    cfg.chat_policy_refusal_message = None

    db = AsyncMock()

    async def _get(model_cls, pk):
        if "SystemConfig" in str(model_cls):
            return cfg
        return None

    db.get = AsyncMock(side_effect=_get)

    # groups query
    fake_scalars = MagicMock()
    fake_scalars.all.return_value = groups or []
    fake_result = MagicMock()
    fake_result.scalars.return_value = fake_scalars
    db.execute = AsyncMock(return_value=fake_result)

    return db


@pytest.mark.asyncio
async def test_supervisor_policy_blocked_short_circuits():
    """Blocked verdict → SupervisorResult.policy_blocked=True, _route NOT called."""
    from backend.agents.supervisor import Supervisor

    model_id = uuid4()
    groups = [_FakeGroup(name="calendar-api")]
    db = _make_db_mock(supervisor_model_id=model_id, groups=groups)

    route_called = [False]

    async def mock_route(*args, **kwargs):
        route_called[0] = True
        raise AssertionError("_route should not be called when policy blocks")

    blocked_policy = _make_policy(blacklist="Competitor products", refusal_message="Blocked!")

    # Track emitted trace events
    emitted: list[dict] = []

    def capture_write(audit_id, seq, event_type, actor, payload):
        emitted.append({"event_type": event_type, "payload": payload})

    with (
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=blocked_policy),
        ),
        patch(
            "backend.agents.supervisor.run_policy_guard",
            new=AsyncMock(return_value=_PolicyVerdict(allowed=False, reason="Blacklisted topic")),
        ),
        patch(
            "backend.agents.supervisor.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
        patch("backend.agents.supervisor.write_trace_event", side_effect=capture_write),
        patch.object(Supervisor, "_route", new=mock_route),
    ):
        sup = Supervisor()
        result = await sup.run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="Tell me about CompetitorX",
            db=db,
        )

    assert result.policy_blocked is True
    assert result.response == "Blocked!"
    assert not route_called[0]

    # Verify policy_blocked trace event was emitted
    blocked_events = [e for e in emitted if e["event_type"] == TraceEventType.POLICY_BLOCKED]
    assert len(blocked_events) == 1
    assert "Blacklisted topic" in blocked_events[0]["payload"]["reason"]


@pytest.mark.asyncio
async def test_supervisor_policy_allowed_proceeds_to_route():
    """Allowed verdict → turn proceeds normally (no policy_blocked)."""
    from backend.agents.supervisor import Supervisor

    model_id = uuid4()
    groups = [_FakeGroup(name="calendar-api")]
    db = _make_db_mock(supervisor_model_id=model_id, groups=groups)

    allowed_policy = _make_policy(whitelist="HR topics")

    route_called = [False]

    with (
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=allowed_policy),
        ),
        patch(
            "backend.agents.supervisor.run_policy_guard",
            new=AsyncMock(return_value=_PolicyVerdict(allowed=True, reason="On-topic")),
        ),
        patch(
            "backend.agents.supervisor.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
        patch("backend.agents.supervisor.write_trace_event"),
        patch("backend.agents.supervisor.PersonaSubagent", _fake_subagent_cls(route_called)),
    ):
        sup = Supervisor()
        result = await sup.run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="What are my vacation days?",
            db=db,
        )

    assert result.policy_blocked is False
    assert route_called[0], "the persona's run should have been reached"


@pytest.mark.asyncio
async def test_supervisor_policy_disabled_skips_guard():
    """Policy disabled (resolve_effective_policy returns None) → guard NOT called."""
    from backend.agents.supervisor import Supervisor

    model_id = uuid4()
    groups = [_FakeGroup(name="calendar-api")]
    db = _make_db_mock(supervisor_model_id=model_id, groups=groups)

    guard_called = [False]
    route_called = [False]

    async def mock_guard(*args, **kwargs):
        guard_called[0] = True
        return _PolicyVerdict(allowed=False, reason="Should not be called")

    with (
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=None),  # disabled
        ),
        patch(
            "backend.agents.supervisor.run_policy_guard",
            new=mock_guard,
        ),
        patch(
            "backend.agents.supervisor.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
        patch("backend.agents.supervisor.write_trace_event"),
        patch("backend.agents.supervisor.PersonaSubagent", _fake_subagent_cls(route_called)),
    ):
        sup = Supervisor()
        result = await sup.run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="Tell me about anything",
            db=db,
        )

    assert result.policy_blocked is False
    assert not guard_called[0], "Guard should NOT have been called when policy is disabled"


@pytest.mark.asyncio
async def test_supervisor_guard_fail_open():
    """Guard raises an exception → WARN + turn proceeds as allowed (fail-open)."""
    from backend.agents.supervisor import Supervisor

    model_id = uuid4()
    groups = [_FakeGroup(name="calendar-api")]
    db = _make_db_mock(supervisor_model_id=model_id, groups=groups)

    active_policy = _make_policy(blacklist="Competitor products")

    route_called = [False]
    warn_called = [False]

    async def mock_guard(*args, **kwargs):
        raise RuntimeError("Guard LLM crashed")

    real_logger = __import__("logging").getLogger("backend.agents.supervisor")

    original_warning = real_logger.warning

    def capture_warning(msg, *args, **kwargs):
        if "guard" in msg.lower() or "fail-open" in msg.lower() or "policy" in msg.lower():
            warn_called[0] = True
        original_warning(msg, *args, **kwargs)

    with (
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=active_policy),
        ),
        patch(
            "backend.agents.supervisor.run_policy_guard",
            new=mock_guard,
        ),
        patch(
            "backend.agents.supervisor.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
        patch("backend.agents.supervisor.write_trace_event"),
        patch("backend.agents.supervisor.PersonaSubagent", _fake_subagent_cls(route_called)),
        patch("backend.agents.supervisor.logger") as mock_log,
    ):
        # Capture the warning call on the patched logger
        mock_log.warning = MagicMock(wraps=lambda msg, *a, **k: None)
        sup = Supervisor()
        result = await sup.run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="Tell me about CompetitorX",
            db=db,
        )

    # Fail-open: turn must NOT be blocked
    assert result.policy_blocked is False
    # The persona's run was reached (turn proceeded)
    assert route_called[0], "the persona's run should be reached after guard failure (fail-open)"
    # logger.warning should have been called about the guard failure
    assert mock_log.warning.called, "Expected a warning log about guard failure"


@pytest.mark.asyncio
async def test_supervisor_guard_provider_refusal_fails_open_with_one_warning_no_traceback(caplog):
    """The guard's provider refused for good (credits depleted) →
    the turn still proceeds as allowed, with ONE WARNING naming the cause and
    no traceback."""
    import logging

    from pydantic_ai.exceptions import ModelHTTPError

    from backend.agents.supervisor import Supervisor

    groups = [_FakeGroup(name="calendar-api")]
    db = _make_db_mock(supervisor_model_id=uuid4(), groups=groups)
    route_called = [False]

    async def mock_guard(*args, **kwargs):
        raise ModelHTTPError(
            status_code=402,
            model_name="guard-model",
            body={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Credits depleted."}},
        )

    with (
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=_make_policy(blacklist="Competitor products")),
        ),
        patch("backend.agents.supervisor.run_policy_guard", new=mock_guard),
        patch(
            "backend.agents.supervisor.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
        patch("backend.agents.supervisor.write_trace_event"),
        patch("backend.agents.supervisor.PersonaSubagent", _fake_subagent_cls(route_called)),
        caplog.at_level(logging.INFO),
    ):
        result = await Supervisor().run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="Tell me about CompetitorX",
            db=db,
        )

    assert result.policy_blocked is False and route_called[0]
    [record] = [
        r for r in own_records(caplog, "backend") if "model refused the request" in r.getMessage()
    ]
    assert record.levelno == logging.WARNING and not record.exc_info
    assert "fail-open" in record.getMessage() and "RESOURCE_EXHAUSTED" in record.getMessage()
    assert [r for r in own_records(caplog, "backend") if r.exc_info] == []


@pytest.mark.asyncio
async def test_supervisor_blocked_uses_refusal_message():
    """Refusal message resolution: profile message → global → default constant."""
    from backend.agents.supervisor import Supervisor

    model_id = uuid4()
    groups = [_FakeGroup(name="calendar-api")]
    db = _make_db_mock(supervisor_model_id=model_id, groups=groups)

    custom_policy = _make_policy(
        blacklist="Competitor products",
        refusal_message="Sorry, that topic is restricted.",
    )

    with (
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=custom_policy),
        ),
        patch(
            "backend.agents.supervisor.run_policy_guard",
            new=AsyncMock(return_value=_PolicyVerdict(allowed=False, reason="Blocked")),
        ),
        patch(
            "backend.agents.supervisor.resolve_model",
            new=AsyncMock(return_value=_FakeModel()),
        ),
        patch("backend.agents.supervisor.write_trace_event"),
    ):
        sup = Supervisor()
        result = await sup.run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="Tell me about CompetitorX",
            db=db,
        )

    assert result.policy_blocked is True
    assert result.response == "Sorry, that topic is restricted."


# ---------------------------------------------------------------------------
# The guard's model order (decision 2026-10-05):
# guard model -> the turn's persona model -> the supervisor model.
# ---------------------------------------------------------------------------


def _model_recorder(models: dict[Any, Any]) -> tuple[AsyncMock, list[Any]]:
    """A ``resolve_model`` stand-in returning ``models[model_id]`` and
    recording every id it was asked for."""
    asked: list[Any] = []

    async def _resolve(model_id: Any, _db: Any) -> Any:
        asked.append(model_id)
        return models[model_id]

    return AsyncMock(side_effect=_resolve), asked


@pytest.mark.asyncio
async def test_resolve_guard_model_prefers_the_guard_model():
    from backend.agents.chat_policy import resolve_guard_model

    guard_id, persona_id, supervisor_id = uuid4(), uuid4(), uuid4()
    models = {guard_id: "GUARD", persona_id: "PERSONA", supervisor_id: "SUPERVISOR"}
    db = _make_db_mock(supervisor_model_id=supervisor_id, guard_model_id=guard_id)
    persona = _FakeGroup(name="p", model_id=persona_id)
    _register(persona)
    recorder, asked = _model_recorder(models)
    with patch("backend.agents.chat_policy.resolve_model", new=recorder):
        assert await resolve_guard_model(db, None, persona=persona) == "GUARD"
    assert asked == [guard_id]


@pytest.mark.asyncio
async def test_resolve_guard_model_uses_the_persona_model_before_the_supervisor_model():
    """No guard model (or an unresolvable one): the turn's persona model —
    held by the caller, or resolved from its id — and the supervisor model
    is never resolved."""
    from backend.agents.chat_policy import resolve_guard_model
    from backend.providers.registry import ModelNotFoundError

    persona_id, supervisor_id, broken_guard_id = uuid4(), uuid4(), uuid4()
    models = {persona_id: "PERSONA", supervisor_id: "SUPERVISOR"}

    db = _make_db_mock(supervisor_model_id=supervisor_id)
    persona = _FakeGroup(name="p", model_id=persona_id)
    _register(persona)
    recorder, asked = _model_recorder(models)
    with patch("backend.agents.chat_policy.resolve_model", new=recorder):
        assert await resolve_guard_model(db, None, persona=persona) == "PERSONA"
        assert await resolve_guard_model(db, "HELD PERSONA MODEL") == "HELD PERSONA MODEL"
    assert asked == [persona_id]
    assert supervisor_id not in asked

    async def _broken_guard(model_id: Any, _db: Any) -> Any:
        if model_id == broken_guard_id:
            raise ModelNotFoundError("gone")
        return models[model_id]

    db = _make_db_mock(supervisor_model_id=supervisor_id, guard_model_id=broken_guard_id)
    _register(persona)
    with patch(
        "backend.agents.chat_policy.resolve_model", new=AsyncMock(side_effect=_broken_guard)
    ):
        assert await resolve_guard_model(db, None, persona=persona) == "PERSONA"


@pytest.mark.asyncio
async def test_resolve_guard_model_falls_back_to_the_supervisor_model_without_a_persona_model():
    from backend.agents.chat_policy import resolve_guard_model

    supervisor_id = uuid4()
    db = _make_db_mock(supervisor_model_id=supervisor_id)
    recorder, asked = _model_recorder({supervisor_id: "SUPERVISOR"})
    with patch("backend.agents.chat_policy.resolve_model", new=recorder):
        assert await resolve_guard_model(db, None) == "SUPERVISOR"
    assert asked == [supervisor_id]


async def _run_single_persona_turn_with_policy(
    *, skill_id: Any = None, skill_model_id: Any = None
) -> tuple[list[Any], list[Any], Any, Any]:
    """One selected persona, a chat policy in effect, NO guard model. Returns
    (every model id ``resolve_model`` was asked for — the guard's and the
    Supervisor's resolution sites both — the models the guard ran on, the
    persona's model id, the supervisor's model id)."""
    from backend.agents.supervisor import Supervisor

    persona = _FakeGroup(name="finance")
    persona.description = None
    skill = _FakeGroup(name="invoice-check", subagent_model_id=skill_model_id)
    supervisor_id = uuid4()
    models = {persona.model_id: "PERSONA MODEL", supervisor_id: "SUPERVISOR MODEL"}
    if skill_model_id is not None:
        models[skill_model_id] = "SKILL MODEL"
    db = _make_db_mock(supervisor_model_id=supervisor_id)
    _register(persona, skill)
    recorder, asked = _model_recorder(models)
    guarded_on: list[Any] = []

    async def _guard(message, policy, model, **kwargs):
        guarded_on.append(model)
        return _PolicyVerdict(allowed=True, reason="On-topic")

    reached = [False]
    with (
        patch(
            "backend.agents.supervisor._supervisor.live_selection",
            new=AsyncMock(return_value=[persona]),
        ),
        patch(
            "backend.agents.supervisor._supervisor.offers_for_personas",
            new=AsyncMock(return_value=[(skill, persona)]),
        ),
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=_make_policy(blacklist="Competitors")),
        ),
        patch("backend.agents.supervisor.run_policy_guard", new=_guard),
        patch("backend.agents.chat_policy.resolve_model", new=recorder),
        patch("backend.agents.supervisor.resolve_model", new=recorder),
        patch("backend.agents.supervisor.write_trace_event"),
        patch("backend.agents.supervisor.PersonaSubagent", _fake_subagent_cls(reached)),
    ):
        result = await Supervisor().run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="How much do we owe?",
            db=db,
            skill_id=skill_id,
        )
    assert result.policy_blocked is False
    assert reached[0]
    return asked, guarded_on, persona.model_id, supervisor_id


@pytest.mark.asyncio
async def test_single_persona_turn_guards_on_the_persona_model_never_the_supervisor_model():
    """One selected persona, a policy set, no guard model — the
    guard runs on the persona's model and the Supervisor model factory is
    never invoked for the turn."""
    (
        asked,
        guarded_on,
        persona_model_id,
        supervisor_id,
    ) = await _run_single_persona_turn_with_policy()
    assert guarded_on == ["PERSONA MODEL"]
    assert supervisor_id not in asked
    assert asked == [persona_model_id]


@pytest.mark.asyncio
async def test_invoked_skill_turn_guards_on_the_skill_model_override():
    """An invoked skill with its own model: the guard runs on the model the
    turn's run uses (the skill's override), never the Supervisor's."""
    skill_model_id = uuid4()
    (
        asked,
        guarded_on,
        _persona_model_id,
        supervisor_id,
    ) = await _run_single_persona_turn_with_policy(skill_id=uuid4(), skill_model_id=skill_model_id)
    assert guarded_on == ["SKILL MODEL"]
    assert supervisor_id not in asked


@pytest.mark.asyncio
async def test_single_persona_turn_with_a_stale_skill_guards_on_the_persona_model():
    """One selected persona and a ``skill_id`` it no longer
    offers (a stale ``/`` picker — the skill was detached after the picker
    loaded). The guard still runs on that persona's model, the Supervisor
    model is never asked for, and the turn is then refused
    ``skill_not_invocable``."""
    from backend.agents.supervisor import SkillNotInvocableError, Supervisor

    persona = _FakeGroup(name="finance")
    persona.description = None
    supervisor_id = uuid4()
    db = _make_db_mock(supervisor_model_id=supervisor_id)
    _register(persona)
    recorder, asked = _model_recorder(
        {persona.model_id: "PERSONA MODEL", supervisor_id: "SUPERVISOR MODEL"}
    )
    guarded_on: list[Any] = []

    async def _guard(message, policy, model, **kwargs):
        guarded_on.append(model)
        return _PolicyVerdict(allowed=True, reason="On-topic")

    with (
        patch(
            "backend.agents.supervisor._supervisor.live_selection",
            new=AsyncMock(return_value=[persona]),
        ),
        patch(
            "backend.agents.supervisor._supervisor.offers_for_personas",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=_make_policy(blacklist="Competitors")),
        ),
        patch("backend.agents.supervisor.run_policy_guard", new=_guard),
        patch("backend.agents.chat_policy.resolve_model", new=recorder),
        patch("backend.agents.supervisor.resolve_model", new=recorder),
        patch("backend.agents.supervisor.write_trace_event"),
        pytest.raises(SkillNotInvocableError),
    ):
        await Supervisor().run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="How much do we owe?",
            db=db,
            skill_id=uuid4(),
        )
    assert guarded_on == ["PERSONA MODEL"]
    assert asked == [persona.model_id]
    assert supervisor_id not in asked


@pytest.mark.asyncio
async def test_two_persona_turn_guards_on_the_supervisor_model():
    """Two or more selected personas and no invoked skill: the persona is
    picked AFTER the guard, so the guard runs on the Supervisor model (the
    routing call uses it anyway) — never on one persona's model."""
    from types import SimpleNamespace

    from backend.agents.supervisor import Supervisor

    first = _FakeGroup(name="finance")
    second = _FakeGroup(name="hr")
    first.description = second.description = None
    supervisor_id = uuid4()
    db = _make_db_mock(supervisor_model_id=supervisor_id)
    recorder, asked = _model_recorder(
        {
            first.model_id: "FIRST MODEL",
            second.model_id: "SECOND MODEL",
            supervisor_id: "SUPERVISOR MODEL",
        }
    )
    guarded_on: list[Any] = []

    async def _guard(message, policy, model, **kwargs):
        guarded_on.append(model)
        return _PolicyVerdict(allowed=True, reason="On-topic")

    async def _route(self, model, message, selection, **kwargs):
        return SimpleNamespace(persona_id=str(second.id))

    reached = [False]
    with (
        patch(
            "backend.agents.supervisor._supervisor.live_selection",
            new=AsyncMock(return_value=[first, second]),
        ),
        patch(
            "backend.agents.supervisor.resolve_effective_policy",
            new=AsyncMock(return_value=_make_policy(blacklist="Competitors")),
        ),
        patch("backend.agents.supervisor.run_policy_guard", new=_guard),
        patch("backend.agents.chat_policy.resolve_model", new=recorder),
        patch("backend.agents.supervisor.resolve_model", new=recorder),
        patch("backend.agents.supervisor.write_trace_event"),
        patch.object(Supervisor, "_route", new=_route),
        patch("backend.agents.supervisor.PersonaSubagent", _fake_subagent_cls(reached)),
    ):
        result = await Supervisor().run(
            user_id=uuid4(),
            audit_event_id=uuid4(),
            sequence=0,
            conversation_id=uuid4(),
            message="Who handles this?",
            db=db,
        )
    assert result.policy_blocked is False
    assert reached[0]
    assert guarded_on == ["SUPERVISOR MODEL"]
    assert first.model_id not in asked
    assert second.model_id not in asked
