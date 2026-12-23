"""Unit tests for the automation DAG executor (wired to
every live entry point — see ``test_automation_runner.py`` for
the root-resolution + equivalence coverage of that wiring).

All tests are hermetic — no live LLM, no database, no Postgres. Mirrors the
established hermetic-fake-ORM style of ``test_automation_runner.py``
(dataclass stand-ins for the ORM + an ``AsyncMock`` for the DB session).
These tests drive ``run_graph`` directly against constructed graphs with an
injected ``step_executor`` (per the module's Testability contract), bypassing
``run_automation``'s root resolution entirely — that layer is covered
separately.

Test matrix
-----------
1.  Linear chain — trigger -> ai_step -> delivery; execution order; delivery
    receives the single upstream's raw result (not wrapped in a dict).
2.  Diamond fan-out/fan-in — trigger -> {A, B} -> delivery; each of A/B runs
    exactly once; delivery receives ``{output_key: result}`` for both.
3.  Condition pruning — only the winning branch's steps run; the losing
    branch's steps never reach the executor.
4.  Multi-trigger graph — rooted at one trigger; the other trigger's
    disconnected subgraph never runs.
5.  N deliveries — a fan-out ai_step -> two deliveries; both fire.
6.  for_each — a for_each NOT reachable from the chosen root does not block
    the run (unchanged). Nested for_each (reachable inside another
    for_each's body) still fails the run cleanly (status='error', a clear
    message, no traceback leaked) — see 10 for real loop EXECUTION.
7.  Ceiling applied per ai_step — N ai_steps => N ceiling-gated calls;
    ceiling is inactive during delivery/condition steps (precise scoping).
8.  Error matrix — OAuthConsentRequired / AutonomyCeilingError /
    _UnattendedRunNeedsAttention (clarification, policy_blocked) / generic
    Exception each map to the right status + a sanitized message.
9.  Resolved params — ``{trigger.x}`` and ``{output_key.path}`` tokens reach
    the executor already substituted.
10. for_each EXECUTION — a 3-item loop runs the body 3x with
    {each.*} bound per iteration; output shape for single- and
    multi-sink bodies; one iteration failing continues the run (error entry
    + others succeed); ALL iterations failing fails the run; an empty list
    is zero iterations + [] + success; each non-list resolution (string,
    None, dict, scalar) fails the run naming the type; cap rules (default,
    user-honoured, over-ceiling clamped+WARN, over-cap truncated+WARN);
    nested loops rejected; the ceiling fires once per ai_step PER ITERATION
    (the zero-tolerance safety invariant).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from backend.agents.automation_ctx import automation_ceiling_ctx
from backend.agents.exceptions import RBACDeniedError, SkillUnavailableError
from backend.agents.groups.base import AutonomyCeilingError, UndeclaredToolError
from backend.agents.llm import LLMTransientError
from backend.automations.graph_runner import (
    AutomationGraphUnsupportedError,
    AutomationLoopAllIterationsFailedError,
    AutomationLoopListRefError,
    ConditionEvaluationError,
    GraphRunContext,
    _coerce_positive_int,
    _default_step_executor,
    _evaluate_predicate,
    _find_unsubstituted_placeholders,
    run_graph,
)
from backend.automations.runner import _UnattendedRunNeedsAttention
from backend.constants import (
    AUTOMATION_LOOP_ITEM_ERROR_MARKER,
    DEFAULT_AUTOMATION_LOOP_HARD_CEILING,
    DEFAULT_AUTOMATION_LOOP_ITEM_CAP,
)
from backend.db.constants import (
    AiStepSource,
    AutomationStatus,
    AutomationTrigger,
    MaxAutonomy,
    StepRole,
)
from backend.oauth.consent import OAuthConsentRequired
from backend.services.effective_access import EffectiveFlags
from backend.services.usage_boxes import NO_USAGE
from backend.tests.fixtures.caplog_records import own_records

_GRAPH = "backend.automations.graph_runner"
_RUNNER = "backend.automations.runner"


# ---------------------------------------------------------------------------
# Fake ORM objects (no DB needed)
# ---------------------------------------------------------------------------


@dataclass
class _FakeBlock:
    id: UUID = field(default_factory=uuid4)
    kind: str = "action"
    subtype: str = "ai_step"
    max_autonomy: str | None = MaxAutonomy.READ_ONLY
    config: dict = field(default_factory=dict)
    caps: dict = field(default_factory=dict)
    # ai_step Source. Defaults to a valid
    # free_prompt block so every pre-existing ai_step _FakeBlock() stays
    # dispatchable without every call site needing to know about Source.
    source: str | None = AiStepSource.FREE_PROMPT
    source_skill_id: UUID | None = None


@dataclass
class _FakeStep:
    id: UUID = field(default_factory=uuid4)
    automation_id: UUID = field(default_factory=uuid4)
    block_id: UUID = field(default_factory=uuid4)
    role: str = StepRole.ACTION
    position: int = 0
    params: dict = field(default_factory=dict)
    output_key: str | None = None
    container_step_id: UUID | None = None
    block: _FakeBlock | None = None
    # A personal-skill step names its skill on the step.
    personal_skill_id: UUID | None = None
    personal_skill_deleted: bool = False
    # "single"-mode delivery conversation (re-keyed onto
    # the delivery step; see backend/automations/runner.py::
    # _resolve_delivery_conversation, reused verbatim by the graph executor).
    delivery_conversation_id: UUID | None = None


@dataclass
class _FakeEdge:
    id: UUID = field(default_factory=uuid4)
    automation_id: UUID = field(default_factory=uuid4)
    from_step_id: UUID = field(default_factory=uuid4)
    to_step_id: UUID = field(default_factory=uuid4)
    outcome_key: str | None = None


@dataclass
class _FakePath:
    """An automation_paths row — the AUTHORITATIVE source of a condition's
    outcome keys. The engine reads these, NOT
    params["outcomes"] (which is composer-UI shape only). ``when`` pins the
    true/false branch mapping explicitly — the engine no
    longer infers it from authoring order."""

    id: UUID = field(default_factory=uuid4)
    automation_id: UUID = field(default_factory=uuid4)
    condition_step_id: UUID = field(default_factory=uuid4)
    outcome_key: str = "yes"
    name: str = "Yes"
    color: str = "#d9b878"
    when: str = "true"
    created_at: datetime | None = None


@dataclass
class _FakeAutomation:
    id: UUID = field(default_factory=uuid4)
    user_id: UUID = field(default_factory=uuid4)
    display_name: str = "Test automation"
    # None here = no own-automation persona check (these unit
    # tests drive the engine with fake executors, not the persona gate).
    persona_id: UUID | None = None
    enabled: bool = True
    status: str = AutomationStatus.ACTIVE
    last_run_at: datetime | None = None
    last_error: str | None = None
    conversation_id: UUID | None = None


@dataclass
class _FakeInstance:
    """The caller's own instance of the
    ``_FakeAutomation`` blueprint. ``run_graph`` now takes this as a
    required argument (see ``_make_db``, which builds one bound to the
    automation it's given, and every call site's ``run_graph(db, automation,
    instance, ...)``)."""

    id: UUID = field(default_factory=uuid4)
    blueprint_id: UUID = field(default_factory=uuid4)
    user_id: UUID = field(default_factory=uuid4)
    display_name: str | None = None  # the employee's own name (NULL = the blueprint's)
    enabled: bool = True
    status: str = AutomationStatus.ACTIVE
    last_run_at: datetime | None = None
    last_error: str | None = None
    conversation_id: UUID | None = None


@dataclass
class _FakeConversation:
    id: UUID = field(default_factory=uuid4)
    user_id: UUID = field(default_factory=uuid4)


@dataclass
class _FakeUser:
    id: UUID = field(default_factory=uuid4)
    email: str = "user@test.com"
    display_name: str = "Test User"
    active: bool = True
    role: str = "user"
    debug_enabled: bool = False
    usage_show_model: bool = False
    usage_show_tokens: bool = False
    usage_show_cost: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _action_step(
    *,
    output_key: str | None = None,
    params: dict | None = None,
    container_step_id: UUID | None = None,
) -> _FakeStep:
    return _FakeStep(
        role=StepRole.ACTION,
        params=params or {},
        output_key=output_key,
        container_step_id=container_step_id,
        block=_FakeBlock(kind="action", subtype="ai_step"),
    )


def _delivery_step(
    *,
    output_key: str | None = None,
    params: dict | None = None,
    container_step_id: UUID | None = None,
) -> _FakeStep:
    return _FakeStep(
        role=StepRole.DELIVERY,
        params=params or {},
        output_key=output_key,
        container_step_id=container_step_id,
        block=_FakeBlock(kind="delivery", subtype="chat"),
    )


def _condition_step(
    *,
    left_ref: str,
    operator: str,
    right: str,
    outcomes: list[dict] | None = None,
    container_step_id: UUID | None = None,
) -> _FakeStep:
    return _FakeStep(
        role=StepRole.CONDITION,
        params={
            "left_ref": left_ref,
            "operator": operator,
            "right": right,
            "outcomes": outcomes or [{"key": "yes", "name": "Yes"}, {"key": "no", "name": "No"}],
        },
        container_step_id=container_step_id,
        block=_FakeBlock(kind="condition", subtype="expression"),
    )


def _trigger_step(*, params: dict | None = None) -> _FakeStep:
    return _FakeStep(
        role=StepRole.TRIGGER,
        params=params or {},
        block=_FakeBlock(kind="trigger", subtype="scheduled", max_autonomy=None),
    )


def _for_each_step(
    *,
    output_key: str | None = None,
    params: dict | None = None,
    container_step_id: UUID | None = None,
    default_item_cap: int = DEFAULT_AUTOMATION_LOOP_ITEM_CAP,
    hard_ceiling: int = DEFAULT_AUTOMATION_LOOP_HARD_CEILING,
) -> _FakeStep:
    return _FakeStep(
        role=StepRole.FOR_EACH,
        params=params or {},
        output_key=output_key,
        container_step_id=container_step_id,
        block=_FakeBlock(
            kind="for_each",
            subtype="for_each",
            max_autonomy=None,
            config={"default_item_cap": default_item_cap},
            caps={"hard_ceiling": hard_ceiling},
        ),
    )


def _edge(src: _FakeStep, dst: _FakeStep, *, outcome_key: str | None = None) -> _FakeEdge:
    return _FakeEdge(from_step_id=src.id, to_step_id=dst.id, outcome_key=outcome_key)


def _paths_for(condition_step, true_key: str = "yes", false_key: str = "no") -> list[_FakePath]:
    """The condition's two outcome rows, explicitly pinned via `when`."""
    return [
        _FakePath(
            condition_step_id=condition_step.id, outcome_key=true_key, name=true_key, when="true"
        ),
        _FakePath(
            condition_step_id=condition_step.id,
            outcome_key=false_key,
            name=false_key,
            when="false",
        ),
    ]


def _make_db(
    automation: _FakeAutomation,
    steps: list[_FakeStep],
    edges: list[_FakeEdge],
    paths: list[_FakePath] | None = None,
    *,
    instance: _FakeInstance | None = None,
    instance_step_params: dict[UUID, dict] | None = None,
    instance_step_next_run_at: dict[UUID, datetime | None] | None = None,
    instance_steps_out: list | None = None,
):
    """Build a minimal AsyncSession mock: db.get resolves User/
    AutomationRun (the last for ``close_automation_run``'s defensive
    ``db.get`` — see below), and the FOUR sequential db.execute() calls
    (steps, then edges, then automation_paths, then
    ``automation_instance_steps``) return the constructed
    graph.

    Returns ``(db, instance)`` — *instance* is either the caller-supplied
    one or a fresh ``_FakeInstance`` bound to *automation* (``blueprint_id``/
    ``user_id`` matching, mirroring what a real ``AutomationInstance`` row
    for this blueprint would look like). ``instance_step_params``, when
    given, seeds the ``automation_instance_steps`` query's result — a
    ``{step_id: params}`` map, one ``AutomationInstanceStep``-shaped stand-in
    per entry (only ``step_id``/``params`` matter for the overlay tests that
    use this; every other field defaults). Every OTHER test (the vast
    majority) gets an EMPTY instance-steps result — ``effective_step_params``
    then falls back to the blueprint step's own params unchanged, which is
    exactly the legacy behaviour these tests were written to assert.

    ``close_automation_run`` (upserted
    — see that function's own docstring) and
    ``insert_automation_run_delivery`` (idempotent) both
    issue their own ``db.execute()`` Core INSERT statements now, ON TOP OF
    the four scripted SELECT-shaped calls below (steps/edges/instance_steps/
    paths) — ``db.execute``'s side effect is therefore a small callable, not
    a bare list: the first four calls return the scripted results in order
    (unchanged), and any call beyond that (one per delivery recorded, one
    for the run's own close) returns a generic ``MagicMock()`` — nothing in
    ``run_graph`` reads either function's `execute()` return value, so nothing
    needs a scripted result there. ``open_automation_run``/
    ``insert_automation_run_delivery`` otherwise only ``db.add``/``db.flush``
    (``insert_automation_run_delivery`` no longer calls either),
    auto-mocked no-ops on a bare ``AsyncMock()``; ``db.begin_nested()``
    (the delivery-insert savepoint) is wired to a trivial async-context-manager
    stand-in below, since a bare ``AsyncMock()``'s call result is a
    coroutine, not something ``async with`` can enter. ``db.rollback()``/
    ``db.refresh()`` are left as plain auto-mocked async
    no-ops — nothing in this hermetic suite needs their real semantics.
    """
    db = AsyncMock()

    class _FakeNestedTxn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

    db.begin_nested = MagicMock(return_value=_FakeNestedTxn())
    # Session.add is SYNCHRONOUS in real SQLAlchemy; open_automation_run/
    # insert_automation_run_delivery call it that way
    # (never awaited) — a bare AsyncMock() would make db.add(...) itself
    # return an unawaited coroutine (a real, if harmless, pytest warning).
    db.add = MagicMock()
    inst = instance or _FakeInstance(
        blueprint_id=automation.id,
        user_id=automation.user_id,
        enabled=automation.enabled,
        status=automation.status,
        last_run_at=automation.last_run_at,
        last_error=automation.last_error,
        conversation_id=automation.conversation_id,
    )

    async def _get(model_cls, pk, **_kwargs):
        name = model_cls.__name__
        if name == "User":
            return _FakeUser(id=automation.user_id)
        return None

    db.get.side_effect = _get

    steps_scalars = MagicMock()
    steps_scalars.all.return_value = steps
    steps_result = MagicMock()
    steps_result.scalars.return_value = steps_scalars

    edges_scalars = MagicMock()
    edges_scalars.all.return_value = edges
    edges_result = MagicMock()
    edges_result.scalars.return_value = edges_scalars

    paths_scalars = MagicMock()
    paths_scalars.all.return_value = paths or []
    paths_result = MagicMock()
    paths_result.scalars.return_value = paths_scalars

    _next_run_at_by_step = instance_step_next_run_at or {}
    inst_steps = [
        SimpleNamespace(
            id=uuid4(),
            step_id=step_id,
            params=params,
            next_run_at=_next_run_at_by_step.get(step_id),
        )
        for step_id, params in (instance_step_params or {}).items()
    ]
    if instance_steps_out is not None:
        # Lets a caller keep a reference to the EXACT SimpleNamespace
        # objects run_graph will mutate (ctx.instance_steps is built from
        # these same objects), so a test can assert on their post-run state
        # — e.g. next_run_at cleared by the OAuth-pause branch (that state lives ONLY on the
        # instance-step now).
        instance_steps_out.extend(inst_steps)
    inst_steps_scalars = MagicMock()
    inst_steps_scalars.all.return_value = inst_steps
    inst_steps_result = MagicMock()
    inst_steps_result.scalars.return_value = inst_steps_scalars

    # Order MUST match run_graph's own call order: steps, edges,
    # instance_steps, THEN paths — see that function's body.
    # Any call BEYOND these four (insert_automation_run_delivery's own
    # INSERT, close_automation_run's upsert — see the docstring above)
    # returns a plain MagicMock(); nothing reads it.
    scripted_execute_results = [steps_result, edges_result, inst_steps_result, paths_result]

    async def _execute(*_args, **_kwargs):
        if scripted_execute_results:
            return scripted_execute_results.pop(0)
        # The success path's stored-instance re-read is the one
        # later call whose result IS read: model a row nobody else touched,
        # i.e. the stored status/last_error equal the instance's live ones.
        generic = MagicMock()
        generic.one_or_none.return_value = SimpleNamespace(
            status=inst.status, last_error=inst.last_error
        )
        return generic

    db.execute = AsyncMock(side_effect=_execute)
    db.commit = AsyncMock()
    return db, inst


@pytest.fixture(autouse=True)
def _no_database_for_the_run_sessions():
    """Hermetic file: ``run_graph`` ends the run's environment
    sessions in its ``finally`` through a session on the app's real engine. Its
    pooled connection belongs to the first test's event loop, so a later test's
    loop strands it idle in a transaction (the error is swallowed by design).
    Nothing here has environment sessions."""
    with (
        patch(
            "backend.services.environment_sessions.end_run_sessions",
            AsyncMock(return_value=[]),
        ),
        patch("backend.services.environment_sessions.remove_sandboxes", AsyncMock()),
        # The owner's effective role is a database read; the fake `db` here is a mock.
        patch(
            f"{_GRAPH}.effective_flags",
            AsyncMock(return_value=EffectiveFlags(debug=False, usage=NO_USAGE)),
        ),
    ):
        yield


def _patched(fake_conv: _FakeConversation | None = None):
    """Common patch set: conversation creation (via runner.create_conversation,
    reused by _get_or_create_conversation) + the engine's own delivery calls
    for error-path notifications."""
    conv = fake_conv or _FakeConversation()
    return (
        patch(f"{_RUNNER}.create_conversation", AsyncMock(return_value=conv)),
        conv,
    )


class _Recorder:
    """A fake step_executor that records (step, resolved_params, upstream)
    for every call, returns canned results by step id, and can capture the
    ceiling contextvar's value at call time."""

    def __init__(self, results: dict[UUID, Any] | None = None) -> None:
        self.results = results or {}
        self.calls: list[tuple[_FakeStep, dict, Any]] = []
        self.ceiling_at_call: list[str | None] = []

    async def __call__(self, ctx, step: _FakeStep, resolved_params: dict, upstream: Any) -> Any:
        self.calls.append((step, resolved_params, upstream))
        self.ceiling_at_call.append(automation_ceiling_ctx.get())
        if step.id in self.results:
            return self.results[step.id]
        return f"result-of-{step.id}"

    @property
    def order(self) -> list[UUID]:
        return [step.id for step, _, _ in self.calls]


class _EchoingRecorder(_Recorder):
    """Like ``_Recorder``, but the returned result ECHOES a field of
    ``resolved_params`` instead of a canned-per-step-id value.

    ``_Recorder``'s canned result is keyed by ``step.id`` — fine for a
    step that runs once, but a ``for_each`` body step is the SAME step
    object dispatched once per iteration, so a per-id canned value can't
    distinguish iterations. Echoing back a resolved param (which DOES vary
    per iteration, since it was rendered against a namespace with a
    different ``{each}`` each time) is what lets a test observe that a
    loop's per-iteration RESULT — not just the params fed to the executor —
    tracks the bound item."""

    def __init__(self, *, field: str) -> None:
        super().__init__()
        self.field = field

    async def __call__(self, ctx, step: _FakeStep, resolved_params: dict, upstream: Any) -> Any:
        await super().__call__(ctx, step, resolved_params, upstream)
        return resolved_params.get(self.field)


# ---------------------------------------------------------------------------
# 1. Linear chain
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_linear_chain_runs_in_order_and_delivery_gets_raw_result():
    trigger = _trigger_step(params={"note": "hi"})
    action = _action_step()
    delivery = _delivery_step()
    edges = [_edge(trigger, action), _edge(action, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action, delivery], edges)

    executor = _Recorder(results={action.id: "the ai answer"})
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.order == [action.id, delivery.id], "must run in topological order"
    # Delivery has exactly one active incoming edge -> raw value, not a dict.
    delivery_upstream = executor.calls[1][2]
    assert delivery_upstream == "the ai answer"
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_run_at is not None
    assert instance.last_error is None


# ---------------------------------------------------------------------------
# 2. Diamond fan-out / fan-in
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diamond_fan_in_receives_dict_keyed_by_output_key():
    trigger = _trigger_step()
    summary_step = _action_step(output_key="summary")
    payment_step = _action_step(output_key="payment")
    delivery = _delivery_step()
    edges = [
        _edge(trigger, summary_step),
        _edge(trigger, payment_step),
        _edge(summary_step, delivery),
        _edge(payment_step, delivery),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, summary_step, payment_step, delivery], edges)

    executor = _Recorder(results={summary_step.id: "the summary", payment_step.id: "the payment"})
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    # Each upstream ran exactly once.
    assert executor.order.count(summary_step.id) == 1
    assert executor.order.count(payment_step.id) == 1
    assert executor.order[-1] == delivery.id, "delivery must run only after BOTH upstreams"

    delivery_upstream = executor.calls[-1][2]
    assert delivery_upstream == {"summary": "the summary", "payment": "the payment"}
    assert instance.status == AutomationStatus.ACTIVE


# ---------------------------------------------------------------------------
# 3. Condition pruning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_condition_prunes_losing_branch():
    trigger = _trigger_step(params={"count": "10"})
    condition = _condition_step(left_ref="{trigger.count}", operator="gt", right="5")
    action_yes = _action_step()
    action_no = _action_step()
    edges = [
        _edge(trigger, condition),
        _edge(condition, action_yes, outcome_key="yes"),
        _edge(condition, action_no, outcome_key="no"),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, condition, action_yes, action_no],
        edges,
        paths=_paths_for(condition),
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert action_yes.id in executor.order, "the winning (10 > 5 -> yes) branch must run"
    assert action_no.id not in executor.order, "the losing branch must NEVER run"


@pytest.mark.asyncio
async def test_condition_false_branch_taken_and_downstream_pruned():
    """The false branch's downstream (a step chained after the losing
    action) must also be pruned transitively, not just the direct child."""
    trigger = _trigger_step(params={"count": "1"})
    condition = _condition_step(left_ref="{trigger.count}", operator="gt", right="5")
    action_yes = _action_step()
    yes_followup = _action_step()
    action_no = _action_step()
    edges = [
        _edge(trigger, condition),
        _edge(condition, action_yes, outcome_key="yes"),
        _edge(action_yes, yes_followup),
        _edge(condition, action_no, outcome_key="no"),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, condition, action_yes, yes_followup, action_no],
        edges,
        paths=_paths_for(condition),
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert action_no.id in executor.order, "1 > 5 is false -> the 'no' branch runs"
    assert action_yes.id not in executor.order
    assert yes_followup.id not in executor.order, (
        "a step downstream of a pruned step must be pruned too (transitive)"
    )


# ---------------------------------------------------------------------------
# 4. Multi-trigger graph — rooted at one trigger only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_multi_trigger_graph_runs_only_the_rooted_subgraph():
    trigger1 = _trigger_step(params={"source": "one"})
    action1 = _action_step()
    trigger2 = _trigger_step(params={"source": "two"})
    action2 = _action_step()
    edges = [_edge(trigger1, action1), _edge(trigger2, action2)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger1, action1, trigger2, action2], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger1, step_executor=executor)

    assert executor.order == [action1.id], "only trigger1's subgraph may run"
    assert action2.id not in executor.order


# ---------------------------------------------------------------------------
# 5. N deliveries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_n_deliveries_all_fire():
    trigger = _trigger_step()
    action = _action_step()
    delivery_a = _delivery_step()
    delivery_b = _delivery_step()
    delivery_c = _delivery_step()
    edges = [
        _edge(trigger, action),
        _edge(action, delivery_a),
        _edge(action, delivery_b),
        _edge(action, delivery_c),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery_a, delivery_b, delivery_c], edges
    )

    executor = _Recorder(results={action.id: "the result"})
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    delivered_ids = {s.id for s, _, _ in executor.calls if s.role == StepRole.DELIVERY}
    assert delivered_ids == {delivery_a.id, delivery_b.id, delivery_c.id}
    # Each delivery has exactly one incoming edge -> raw value, not a dict.
    for step, _params, upstream in executor.calls:
        if step.role == StepRole.DELIVERY:
            assert upstream == "the result"


# ---------------------------------------------------------------------------
# 6. for_each — nested rejection (top-level for_each EXECUTION is section 10)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nested_for_each_rejects_cleanly():
    """A for_each reachable INSIDE another for_each's body is
    rejected cleanly — {each.*} can't disambiguate inner from outer under
    nesting. A TOP-LEVEL for_each is no longer rejected — see section
    10 for real loop execution coverage."""
    trigger = _trigger_step()
    outer_loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    inner_loop = _for_each_step(container_step_id=outer_loop.id)
    edges = [_edge(trigger, outer_loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, outer_loop, inner_loop], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == [], "no dispatch may happen once a nested loop is detected"
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "loop" in instance.last_error.lower()
    mock_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_for_each_not_reachable_from_root_does_not_block_run():
    """A for_each that exists in the automation but isn't a descendant of
    the fired trigger must not block THIS run (a run only
    executes its own rooted subgraph)."""
    trigger1 = _trigger_step()
    action1 = _action_step()
    trigger2 = _trigger_step()
    loop = _for_each_step()
    edges = [_edge(trigger1, action1), _edge(trigger2, loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger1, action1, trigger2, loop], edges)

    executor = _Recorder(results={action1.id: "ok"})
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger1, step_executor=executor)

    assert executor.order == [action1.id]
    assert instance.status == AutomationStatus.ACTIVE


# ---------------------------------------------------------------------------
# 7. Ceiling applied per ai_step — the zero-tolerance safety invariant
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ceiling_active_for_every_ai_step_and_only_ai_steps():
    """Three chained ai_steps => three ceiling-gated calls; the ceiling is
    NOT active during the delivery step's dispatch (precise scoping, not
    'on for the whole run')."""
    trigger = _trigger_step()
    a = _action_step()
    b = _action_step()
    c = _action_step()
    delivery = _delivery_step()
    edges = [_edge(trigger, a), _edge(a, b), _edge(b, c), _edge(c, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, a, b, c, delivery], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    assert automation_ceiling_ctx.get() is None, "sanity: no ceiling active before the run"

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.order == [a.id, b.id, c.id, delivery.id]
    # First 3 calls are ai_steps -> ceiling active; the 4th (delivery) is not.
    # An enabler's AI step of a blueprint runs behind the per-call write gate ("unrestricted"
    # plus the step's approvals) while the workspace allows writes.
    assert executor.ceiling_at_call == [
        MaxAutonomy.UNRESTRICTED,
        MaxAutonomy.UNRESTRICTED,
        MaxAutonomy.UNRESTRICTED,
        None,
    ]
    assert automation_ceiling_ctx.get() is None, "ceiling must not leak past the run"


# ---------------------------------------------------------------------------
# 8. Error matrix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_matrix_oauth_consent_required():
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    server_name = "google-workspace"

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise OAuthConsentRequired(
                mcp_server_id=uuid4(), mcp_server_name=server_name, reason="renewal"
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.PAUSED_RECONSENT
    assert len(delivered) == 1
    assert server_name in delivered[0]
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_oauth_consent_required_clears_every_trigger_next_run_at():
    """The paused_reconsent invariant ("this
    automation is not re-claimed until re-consent") must not rest solely on
    the scheduler's claim-query status filter — every TRIGGER instance-
    step's next_run_at cursor (the ONLY copy of this state since migration
    0094) is explicitly cleared here too (belt-and-braces),
    so a future status flip back to ACTIVE can't immediately re-fire a
    stale-but-past cursor on some OTHER trigger step."""
    trigger1 = _trigger_step()
    action = _action_step()
    # A second, currently-unreachable-via-UI trigger step on the SAME
    # automation (multi-trigger authoring doesn't exist yet, but the fix
    # must not assume "there is only ever one").
    trigger2 = _trigger_step()
    automation = _FakeAutomation()
    due_at = datetime(2026, 1, 1)
    instance_steps: list = []
    db, instance = _make_db(
        automation,
        [trigger1, action, trigger2],
        [_edge(trigger1, action)],
        instance_step_params={trigger1.id: {}, trigger2.id: {}},
        instance_step_next_run_at={trigger1.id: due_at, trigger2.id: due_at},
        instance_steps_out=instance_steps,
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise OAuthConsentRequired(
                mcp_server_id=uuid4(), mcp_server_name="google-workspace", reason="renewal"
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger1, step_executor=executor)

    assert instance.status == AutomationStatus.PAUSED_RECONSENT
    inst_steps_by_id = {s.step_id: s for s in instance_steps}
    assert inst_steps_by_id[trigger1.id].next_run_at is None, (
        "the run's own root trigger instance-step must be cleared"
    )
    assert inst_steps_by_id[trigger2.id].next_run_at is None, (
        "every OTHER trigger instance-step on this automation must be cleared too — "
        "not just the one that rooted this run"
    )


@pytest.mark.asyncio
async def test_error_matrix_autonomy_ceiling_error_is_graceful():
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise AutonomyCeilingError("Skill 'send-email' blocked by read_only ceiling")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ACTIVE, "non-fatal: stays active"
    assert len(delivered) == 1
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_rbac_denied_marks_error_and_names_the_skill():
    """The new RBACDeniedError branch. Deliberately
    NOT modeled 1:1 on the AutonomyCeilingError test above: a missing grant on
    a pinned library_skill will not self-heal on the next tick the way a
    ceiling denial might across a branching graph, so — unlike the ceiling
    branch's "stays active" — this must mark status='error' (the same
    needs-a-human-to-fix-the-config precedent as the clarification branch
    below), and the owner-facing message must name the denied skill via
    RBACDeniedError.skill_display_name, not a generic "unexpected error".

    Asserts the ACTUAL rendered wording (a real name
    is quoted, e.g. `'send-email'`) rather than just "the name appears
    somewhere" — the sibling test below asserts the unnamed case reads
    naturally instead of quoting a placeholder phrase as though it were a
    real name."""
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise RBACDeniedError(
                "Role does not grant access to skill group ... (pinned skill 'send-email')",
                skill_display_name="send-email",
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR, (
        "a missing grant on a pinned skill will not self-heal — must not stay active"
    )
    assert len(delivered) == 1
    assert "send-email" in delivered[0], "the owner-facing message must name the denied skill"
    assert "'send-email'" in delivered[0], (
        "a REAL skill name is quoted — the fallback-phrasing fix must not have "
        "changed the named case's rendering"
    )
    assert (
        "none of your personas offers 'send-email' — ask your administrator to connect "
        "you to a persona that offers it, then resume this automation." in delivered[0]
    ), "exact rendered wording for the named case, incl. the resume remedy"
    assert instance.last_error == delivered[0], (
        "the two-tier discipline: last_error must be the EXACT string delivered, not re-composed"
    )


@pytest.mark.asyncio
async def test_error_matrix_rbac_denied_falls_back_to_generic_skill_label_when_unset():
    """A RBACDeniedError with no skill_display_name still produces a
    coherent message rather than rendering `None` or crashing the
    error-matrix branch itself. This case is LIVE, not theoretical: the
    per-call skill-level denial inside the tool loop
    (``groups/base.py:1217``) raises this same exception class without
    ``skill_display_name``, and now reaches this branch (previously it
    fell to ``AUTOMATION_GENERIC_ERROR_MESSAGE``).

    Strengthened from merely "'None' not in
    delivered[0]" (which the old `skill_label = ... or "a skill"` fallback
    already satisfied while still being wrong) to the ACTUAL wording — the
    unnamed case must read as a natural phrase with NO quotes, not as
    though `'a skill'` were the skill's real name."""
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise RBACDeniedError("Role does not grant access to skill group ...")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert "None" not in delivered[0]
    assert "'a skill'" not in delivered[0], (
        "must not quote the placeholder phrase as though it were a real skill name"
    )
    assert (
        "none of your personas offers a skill this automation uses — ask your "
        "administrator to connect you to a persona that offers it, then resume this "
        "automation." in delivered[0]
    ), "exact rendered wording for the unnamed case — reads naturally, no quotes"
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_profile_denied_names_the_profile_not_a_tool():
    """A ``ProfileDeniedError`` (an
    ``RBACDeniedError``) takes the same branch — status 'error' — but the
    owner-facing message names the owner's SECURITY PROFILE as the reason
    and the profile as the remedy, and never names a tool."""
    from backend.agents.exceptions import ProfileDeniedError

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise ProfileDeniedError(
                "Security profile 'Contractors' denies tool 'delete_all' of skill 'send-email'",
                profile_name="Contractors",
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert (
        "your security profile ('Contractors') does not allow a skill this automation "
        "uses — ask your administrator to review your security profile, then resume this "
        "automation." in delivered[0]
    )
    assert "delete_all" not in delivered[0]
    assert "persona" not in delivered[0]
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_skill_unavailable_skill_disabled_names_the_skill():
    """The new SkillUnavailableError branch, the `enabled`-axis
    twin of the RBACDeniedError branch tested above. Modeled directly on
    ``test_error_matrix_rbac_denied_marks_error_and_names_the_skill``: same
    status='error' reasoning (a disabled skill/group will not self-heal on
    the next tick), but distinct wording naming the DIFFERENT remedy
    (re-enabling the skill/group, not granting role access).

    renamed from `..._marks_error_and_names_the_skill`
    — this now covers ONLY the `reason="skill_disabled"` rendering; the
    sibling test directly below covers `reason="persona_disabled"`, which
    renders a DIFFERENT sentence naming the GROUP (the admin opening the
    perfectly-enabled skill's settings, when it was the group that needed
    re-enabling, was the actual defect)."""
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise SkillUnavailableError(
                "Skill send-email is disabled",
                reason="skill_disabled",
                skill_display_name="send-email",
                group_name="Ops",
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR, (
        "a disabled skill/group will not self-heal on the next tick — must not stay active"
    )
    assert len(delivered) == 1
    assert "'send-email'" in delivered[0], "a REAL skill name is quoted"
    assert (
        "this automation uses a skill that has been disabled by an administrator "
        "('send-email') — contact your administrator to re-enable it, then "
        "resume this automation." in delivered[0]
    ), "exact rendered wording for the skill_disabled case, incl. the resume remedy"
    assert "none of your personas" not in delivered[0], (
        "must read as an availability problem, not an access-control one — the RBAC "
        "branch's wording must not leak into this branch"
    )
    assert "the persona" not in delivered[0], (
        "the persona_disabled wording must not leak into the skill_disabled rendering"
    )
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_skill_unavailable_persona_disabled_names_the_persona():
    """When it's the GROUP that's disabled (not the
    skill itself), the owner-facing message must name the GROUP as what
    needs re-enabling — an admin who opens the (perfectly enabled) skill's
    own settings on the skill_disabled wording has nothing to act on. This
    is the actual A1-violation shape the enabled check exists to close: a
    library_skill ai_step pinning an enabled skill that happens to sit in a
    DISABLED group.

    The GROUP identity carries two DELIBERATELY
    DIFFERENT strings — ``group_name`` (``skill_groups.name``, the internal
    routing slug, admin-audit-only) and ``group_display_name`` (the
    owner-facing label). This test uses a slug and a label that share no
    substring, so a rendering that regressed to quoting the slug instead of
    the label would fail this test's own assertions, not just look
    slightly wrong."""
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise SkillUnavailableError(
                "Skill group ... is disabled (pinned skill 'send-email')",
                reason="persona_disabled",
                skill_display_name="send-email",
                group_name="grp-internal-slug-9f2",
                group_display_name="Operations Team",
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 1
    assert (
        "because the persona 'Operations Team' that offers 'send-email' has been "
        "disabled by an administrator — ask them to re-enable the persona, then resume "
        "this automation." in delivered[0]
    ), "exact rendered wording for the persona_disabled case — names the PERSONA"
    assert "grp-internal-slug-9f2" not in delivered[0], (
        "the internal routing slug (group_name) must never reach the owner-facing "
        "message — only the label (group_display_name) may"
    )
    assert "has been disabled by an administrator (" not in delivered[0], (
        "the skill_disabled wording (which parenthesizes the skill name right after "
        "'administrator') must not leak into this branch"
    )
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_skill_unavailable_falls_back_to_generic_labels_when_unset():
    """The unnamed-skill fallback for SkillUnavailableError — untested
    before, unlike its RBACDeniedError twin
    (``test_error_matrix_rbac_denied_falls_back_to_generic_skill_label_when_unset``
    directly above). Live, not theoretical, for the same structural reason
    as the RBAC fallback: nothing in the exception's own contract
    guarantees ``skill_display_name``/``group_name`` are always set (both
    default to ``None``), so the render branch must degrade gracefully
    rather than crash or print ``None`` literally, for BOTH reasons."""
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise SkillUnavailableError("Skill group ... is disabled", reason="persona_disabled")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert "None" not in delivered[0]
    assert "'a persona it uses'" not in delivered[0], (
        "must not quote the placeholder phrase as though it were a real persona name"
    )
    assert "'a skill this automation uses'" not in delivered[0], (
        "must not quote the placeholder phrase as though it were a real skill name"
    )
    assert (
        "because the persona a persona it uses that offers a skill this "
        "automation uses has been disabled by an administrator — ask them to "
        "re-enable the persona, then resume this automation." in delivered[0]
    ), "exact rendered wording for the doubly-unnamed persona_disabled case — reads naturally"
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_clarification_marks_error_and_notifies():
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise _UnattendedRunNeedsAttention(
                reason="clarification", clarification_request="Which calendar?"
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 1
    assert "Which calendar?" in delivered[0]
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_error_matrix_policy_blocked_marks_error_and_notifies():
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise _UnattendedRunNeedsAttention(reason="policy_blocked")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 1
    assert "policy" in delivered[0].lower()


@pytest.mark.asyncio
async def test_error_matrix_generic_exception_is_sanitized():
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    secret_bearing = "Connection to postgres://user:s3cr3t@10.0.0.5/prod failed"

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise RuntimeError(secret_bearing)

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE
    assert "s3cr3t" not in (instance.last_error or "")


@pytest.mark.asyncio
async def test_error_matrix_cancelled_error_closes_run_as_error_and_reraises():
    """A worker (or the
    `all`-mode lifespan) shutting down cancels an in-flight run rather than
    abandoning it — the run row must close as `error` with the FIXED
    cancellation message (never `AUTOMATION_GENERIC_ERROR_MESSAGE`, which is
    reserved for an actual run failure) AND the `CancelledError` must
    propagate back out (never swallowed — a swallowed cancellation would
    leave the awaiting task appearing to finish normally, and the process's
    shutdown sequence has no other signal that this task ever stopped).
    """
    from backend.constants import (
        AUTOMATION_CANCELLED_ERROR_MESSAGE,
        AUTOMATION_GENERIC_ERROR_MESSAGE,
    )

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _CancellingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise asyncio.CancelledError()

    executor = _CancellingExecutor()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        with pytest.raises(asyncio.CancelledError):
            await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_CANCELLED_ERROR_MESSAGE
    assert instance.last_error != AUTOMATION_GENERIC_ERROR_MESSAGE
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_error_matrix_llm_transient_error_sets_sanitized_last_error():
    """LLMTransientError lost ALL coverage in the
    test rewrite. Mirrors test_error_matrix_generic_exception_is_sanitized —
    the SAME two-tier discipline applies: never str(exc), always the fixed
    sanitized generic string, even though this is its own dedicated except
    clause (not the catch-all Exception branch)."""
    from backend.agents.llm import LLMTransientError
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise LLMTransientError(
                model_name="provider-xyz-retry-token-abc123", status_code=503, attempts=3
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE
    assert "abc123" not in (instance.last_error or ""), (
        "the raw exception text must NEVER be persisted to last_error"
    )


@pytest.mark.asyncio
async def test_error_matrix_model_refusal_is_reported_as_such_without_a_traceback(caplog):
    """A permanent provider refusal (credits, card, key) that
    survived the backup walk is reported as the model's provider refusing —
    one WARNING, no traceback, and the provider's own text (it can hold
    account links) never persisted or delivered."""
    from pydantic_ai.exceptions import ModelHTTPError

    from backend.constants import AUTOMATION_MODEL_REFUSED_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RefusedExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise ModelHTTPError(
                status_code=402,
                model_name="gemini-3.8-flash",
                body={
                    "error": {
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Your prepayment credits are depleted. https://ai.studio/x",
                    }
                },
            )

    (patch_create, conv) = _patched()
    with caplog.at_level(logging.INFO):
        with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
            await run_graph(db, automation, instance, trigger, step_executor=_RefusedExecutor())

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_MODEL_REFUSED_MESSAGE
    assert "ai.studio" not in (instance.last_error or "")
    refused = [r for r in caplog.records if "model refused the request" in r.getMessage()]
    assert len(refused) == 1 and refused[0].levelno == logging.WARNING
    assert not refused[0].exc_info
    assert "RESOURCE_EXHAUSTED" in refused[0].getMessage()
    assert [r for r in own_records(caplog, "backend") if r.levelno >= logging.ERROR] == []


@pytest.mark.asyncio
async def test_error_matrix_other_provider_error_keeps_the_generic_message_and_traceback(caplog):
    from pydantic_ai.exceptions import ModelHTTPError

    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _ServerErrorExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise ModelHTTPError(status_code=500, model_name="m", body="boom")

    (patch_create, conv) = _patched()
    with caplog.at_level(logging.INFO):
        with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
            await run_graph(db, automation, instance, trigger, step_executor=_ServerErrorExecutor())

    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE
    assert any(r.levelno == logging.ERROR and r.exc_info for r in own_records(caplog, "backend"))


# ---------------------------------------------------------------------------
# 8b. Unimplemented block kind/subtype must fail LOUDLY, never silently skip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_executor_unimplemented_block_kind_subtype_fails_loudly():
    """This coverage was lost in the test rewrite
    (the deleted linear-runner test existed precisely because an earlier
    version silently skipped an unknown subtype and just logged a warning).
    ``automation_blocks.subtype`` is a validated closed set at the API layer,
    so reaching this branch means a RUNNER bug, not user input — the DEFAULT
    step_executor must still refuse to silently no-op, exactly like the
    deleted test proved for the old linear loop."""
    bogus_block = _FakeBlock(kind="action", subtype="not_a_real_subtype")
    bogus_step = _action_step()
    bogus_step.block = bogus_block

    ctx = GraphRunContext(
        db=AsyncMock(),
        automation=_FakeAutomation(),
        owner_id=uuid4(),
        user_role_name="employee",
        conversation=_FakeConversation(),
        ceiling=MaxAutonomy.READ_ONLY,
        automation_run_id=uuid4(),
        instance=_FakeInstance(),
        instance_steps={},
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        trigger=AutomationTrigger.SCHEDULED,
    )

    with pytest.raises(RuntimeError, match="no dispatch"):
        await _default_step_executor(ctx, bogus_step, {}, None)


@pytest.mark.asyncio
async def test_unimplemented_block_kind_subtype_propagates_as_sanitized_run_error():
    """The same defect surfacing all the way through run_graph's generic
    error handling: a RuntimeError from the default executor (an unknown
    block kind/subtype) must mark the run status='error' with the SANITIZED
    generic message, not a raw traceback string, and never a silent skip."""
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    action.block = _FakeBlock(kind="action", subtype="not_a_real_subtype")
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        # No step_executor override -> exercises the REAL _default_step_executor.
        await run_graph(db, automation, instance, trigger)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE


@pytest.mark.asyncio
async def test_post_0084_stale_ai_step_block_fails_loudly_through_real_pipeline(caplog):
    """A pre-0084 ai_step block SURVIVES migration
    0084's wipe with config={} and source=NULL (the seed's idempotent-by-
    existence guard means a reseed does not repair it — see migration
    0084's docstring). Before this fix, THAT exact state hit
    _default_step_executor's empty-template guard, which warned and
    returned None — no dispatch, no audit row, no exception — and the run
    completed successfully, forever. This test drives the REAL pipeline
    (run_graph -> _execute_step_set -> the REAL _default_step_executor,
    no step_executor override, exactly like the sibling
    test_unimplemented_block_kind_subtype_propagates_as_sanitized_run_error
    above) over a block in exactly that post-migration state and asserts
    it now fails the run loudly instead of silently succeeding."""
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    # Exactly migration 0084's post-wipe shape: config={} (the _FakeBlock
    # default), source=None. NOT source=AiStepSource.FREE_PROMPT (the
    # _FakeBlock default that keeps every OTHER ai_step test dispatchable).
    action.block = _FakeBlock(kind="action", subtype="ai_step", source=None)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])
    (patch_create, conv) = _patched()

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", AsyncMock()),
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        # No step_executor override -> exercises the REAL _default_step_executor
        # (the exact guard the old bug lived in), not a mocked _execute_ai_step.
        await run_graph(db, automation, instance, trigger)

    assert instance.status == AutomationStatus.ERROR, (
        "a stale post-0084 ai_step block (config={}, source=NULL) must fail the "
        "run, not silently complete it as a success"
    )
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE
    # The old bug's signature was a WARNING and nothing else — the run must
    # now surface an ERROR-level failure, not merely log and move on.
    error_logs = [r for r in own_records(caplog, "backend") if r.levelno >= logging.ERROR]
    assert error_logs, "expected the run failure to be logged at ERROR, not silently swallowed"


# ---------------------------------------------------------------------------
# 9. Resolved params reach the executor with {tokens} substituted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolved_params_substitute_trigger_and_ancestor_tokens():
    trigger = _trigger_step(params={"count": "5"})
    first = _action_step(output_key="prev", params={"instruction": "count is {trigger.count}"})
    second = _action_step(params={"note": "prev said {prev.text}"})
    edges = [_edge(trigger, first), _edge(first, second)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, first, second], edges)

    executor = _Recorder(results={first.id: {"text": "hello"}})
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    first_params = executor.calls[0][1]
    assert first_params["instruction"] == "count is 5"

    second_params = executor.calls[1][1]
    assert second_params["note"] == "prev said hello"


@pytest.mark.asyncio
async def test_effective_params_overlay_instance_wins_over_blueprint_default():
    """The effective params an
    ai_step's executor actually sees are the blueprint step's own params
    (the default) OVERLAID by the matching instance-step's own params — the
    instance's value wins key-by-key. Proven end-to-end through run_graph
    (not just the pure effective_step_params helper): the blueprint step's
    params and the instance-step's params for the SAME step deliberately
    diverge, and only the instance's value must reach the executor."""
    trigger = _trigger_step(params={"note": "hi"})
    action = _action_step(params={"focus": "blueprint default", "untouched": "kept"})
    edges = [_edge(trigger, action)]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, action],
        edges,
        instance_step_params={action.id: {"focus": "instance override"}},
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    resolved_params = executor.calls[0][1]
    assert resolved_params["focus"] == "instance override", (
        "the instance-step's own value must win over the blueprint step's default"
    )
    assert resolved_params["untouched"] == "kept", (
        "a key the instance never set must still fall back to the blueprint's default "
        "(a shallow overlay, not a wholesale replacement)"
    )


@pytest.mark.asyncio
async def test_trigger_context_overlay_instance_wins_over_blueprint_default():
    """The ROOT TRIGGER's own effective params
    (``namespace["trigger"]``, ``run_graph``'s ``trigger_context``) are ALSO overlaid instance-over-
    blueprint, same as an ai_step's — but nothing pinned it before this.
    The trigger step itself is never dispatched via ``step_executor`` (only
    ACTION/DELIVERY roles are), so this is observed through a DOWNSTREAM
    action's own resolved params referencing ``{trigger.note}``."""
    trigger = _trigger_step(params={"note": "blueprint value"})
    action = _action_step(params={"echo": "{trigger.note}"})
    edges = [_edge(trigger, action)]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, action],
        edges,
        instance_step_params={trigger.id: {"note": "instance value"}},
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    resolved_params = executor.calls[0][1]
    assert resolved_params["echo"] == "instance value", (
        "the instance-step's own trigger params must win over the blueprint "
        "trigger step's default when building namespace['trigger']"
    )


@pytest.mark.asyncio
async def test_trigger_context_heals_legacy_single_key_schedule_overlay():
    """The fired root trigger's own
    ``namespace["trigger"]`` (``run_graph``'s ``trigger_context``) must heal
    a legacy single-key instance overlay row the SAME way ``automation_out``'s
    render already does — not leak the blueprint's competing
    schedule key through the bare merge. Before this fix, a legacy row
    rendered correctly via ``GET``/``automation_out`` (the daily cursor, the
    healed params) while the SAME row's ``namespace["trigger"]`` still
    carried the blueprint's stale ``interval_seconds`` — a downstream step
    templating ``{trigger.interval_seconds}`` would resolve to the
    blueprint's value instead of ``None`` (``variables.resolve``'s own
    documented rule: a ``None`` leaf resolves to ``""``, same as absent).

    Mutation-proven: reverting ``run_graph``'s ``trigger_context`` build to
    the bare ``effective_step_params`` turns this red (resolves to the
    leaked ``"3600"`` instead of the healed empty string)."""
    trigger = _trigger_step(params={"interval_seconds": 3600})
    action = _action_step(params={"echo": "{trigger.interval_seconds}"})
    edges = [_edge(trigger, action)]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, action],
        edges,
        instance_step_params={trigger.id: {"cron": "0 8 * * *"}},
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    resolved_params = executor.calls[0][1]
    assert resolved_params["echo"] == "", (
        "a legacy single-key instance overlay row ({'daily_at': ...}) must heal "
        "namespace['trigger'] the same way automation_out's render does — the "
        "blueprint's competing interval_seconds must not leak through"
    )


@pytest.mark.asyncio
async def test_second_trigger_in_subgraph_heals_legacy_single_key_schedule_overlay():
    """The SECOND site — the defensive "a second trigger
    reachable from the root's subgraph" branch (this
    shouldn't occur in a well-formed graph, handled defensively rather
    than crashing — see ``test_bypass_shape_5c_second_trigger_step_params_
    are_screened`` in ``test_ai_step_dispatch.py`` for the same shape used
    to prove that branch screens hostile content) must ALSO heal a legacy
    single-key instance overlay row, via the same
    ``_step_effective_trigger_params`` sibling the root trigger's own
    ``namespace["trigger"]`` uses.

    Mutation-proven: reverting this branch to the bare
    ``_step_effective_params`` turns this red."""
    trigger = _trigger_step(params={"interval_seconds": 1800})
    second_trigger = _trigger_step(params={"interval_seconds": 3600})
    second_trigger.output_key = "second_trigger_out"
    action = _action_step(params={"echo": "{second_trigger_out.interval_seconds}"})
    edges = [_edge(trigger, second_trigger), _edge(second_trigger, action)]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, second_trigger, action],
        edges,
        instance_step_params={second_trigger.id: {"cron": "0 8 * * *"}},
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    resolved_params = executor.calls[0][1]
    assert resolved_params["echo"] == "", (
        "a legacy single-key instance overlay row on a second, non-root trigger "
        "step must ALSO heal, not leak the blueprint's competing interval_seconds "
        "through its own namespace[output_key] result"
    )


@pytest.mark.asyncio
async def test_condition_params_overlay_instance_wins_over_blueprint_default():
    """A condition step's own effective params
    (read in ``_evaluate_condition``'s
    ``_step_effective_params`` call) are ALSO overlaid instance-over-
    blueprint. The blueprint's own ``right`` deliberately does NOT match
    ``{trigger.x}`` (so the condition evaluates FALSE on the un-overlaid
    default) while the instance's override DOES match (TRUE) — which
    branch actually runs is the observable proof of which value was used."""
    trigger = _trigger_step(params={"x": "instance-value"})
    condition = _condition_step(left_ref="{trigger.x}", operator="eq", right="blueprint-value")
    action_yes = _action_step()
    action_no = _action_step()
    edges = [
        _edge(trigger, condition),
        _edge(condition, action_yes, outcome_key="yes"),
        _edge(condition, action_no, outcome_key="no"),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, condition, action_yes, action_no],
        edges,
        paths=_paths_for(condition),
        instance_step_params={condition.id: {"right": "instance-value"}},
    )

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert action_yes.id in executor.order, (
        "the instance-step's own 'right' override must be what the condition "
        "actually evaluates against — blueprint-value != instance-value would "
        "take the losing (no) branch instead"
    )
    assert action_no.id not in executor.order


@pytest.mark.asyncio
async def test_for_each_list_ref_and_item_cap_overlay_instance_wins_over_blueprint_default():
    """A for_each step's own ``list_ref``/
    ``item_cap`` params (both
    read via ``_step_effective_params`` inside ``_run_for_each_loop``)
    are ALSO overlaid instance-over-blueprint.

    The blueprint's own ``list_ref`` points at a 1-item list and its
    ``item_cap`` is a generous 10; the instance's override points ``list_ref``
    at a DIFFERENT, 5-item list and caps it down to 2. The body must run
    EXACTLY twice: if ``list_ref`` fell back to the blueprint's 1-item list,
    it would run once; if ``item_cap`` fell back to the blueprint's 10, a
    correctly-overlaid 5-item list would run five times (well under the
    hard ceiling) — either regression is independently caught by the same
    single "ran exactly twice" assertion.
    """
    trigger = _trigger_step(
        params={
            "blueprint_items": ["only-one"],
            "instance_items": ["a", "b", "c", "d", "e"],
        }
    )
    loop = _for_each_step(params={"list_ref": "{trigger.blueprint_items}", "item_cap": 10})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, loop, body_step, delivery],
        edges,
        instance_step_params={loop.id: {"list_ref": "{trigger.instance_items}", "item_cap": 2}},
    )

    executor = _EchoingRecorder(field="note")
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == 2, (
        "the instance-step's own list_ref/item_cap overlay must be what the "
        f"loop actually iterates over, got {len(body_calls)} iteration(s)"
    )


# ---------------------------------------------------------------------------
# 10. for_each EXECUTION
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_for_each_runs_body_three_times_with_each_bound_per_iteration():
    """A 3-item loop runs its (single-sink) body 3x,
    {each} bound to a DIFFERENT item each time, and the downstream delivery
    receives the loop's result — an ordered list, one entry per
    iteration (the single sink's raw result, unwrapped)."""
    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "item is {each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step, delivery], edges)

    executor = _EchoingRecorder(field="note")
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == 3, "the body must run once per item"
    assert [c[1]["note"] for c in body_calls] == ["item is a", "item is b", "item is c"]

    delivery_call = next(c for c in executor.calls if c[0].id == delivery.id)
    assert delivery_call[2] == ["item is a", "item is b", "item is c"]
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None


@pytest.mark.asyncio
async def test_for_each_multi_sink_body_produces_dict_keyed_by_output_key():
    """When the body has multiple sinks (no edge between them),
    each iteration's entry is a dict keyed by output_key — the
    fan-in shape, reused verbatim."""
    trigger = _trigger_step(params={"items": ["x", "y"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    sink_a = _action_step(
        output_key="a_out", params={"note": "a-{each}"}, container_step_id=loop.id
    )
    sink_b = _action_step(
        output_key="b_out", params={"note": "b-{each}"}, container_step_id=loop.id
    )
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, sink_a, sink_b, delivery], edges)

    executor = _EchoingRecorder(field="note")
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    delivery_call = next(c for c in executor.calls if c[0].id == delivery.id)
    assert delivery_call[2] == [
        {"a_out": "a-x", "b_out": "b-x"},
        {"a_out": "a-y", "b_out": "b-y"},
    ]
    assert instance.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_one_iteration_failing_continues_and_records_error_entry(caplog):
    """A single iteration's failure does NOT fail the run — it
    contributes a sanitized error entry to the result list, logs a WARNING
    (never the raw exception), and the OTHER iterations still succeed."""

    trigger = _trigger_step(params={"items": ["ok1", "bad", "ok2"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step, delivery], edges)

    delivered_upstream = None

    async def flaky_executor(ctx, step, resolved_params, upstream):
        nonlocal delivered_upstream
        if step.id == body_step.id:
            note = resolved_params["note"]
            if note == "bad":
                raise RuntimeError("a secret-bearing failure detail: s3cr3t")
            return note
        delivered_upstream = upstream
        return None

    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=flaky_executor)

    assert delivered_upstream == ["ok1", {"error": AUTOMATION_LOOP_ITEM_ERROR_MARKER}, "ok2"], (
        "a failed iteration contributes a GENERIC, user-safe error entry (fix 4) -- "
        "never the internal exception class name -- the others succeed"
    )
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None
    assert "RuntimeError" not in str(delivered_upstream), (
        "the internal exception CLASS NAME must never reach DELIVERED content (fix 4)"
    )

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        str(automation.id) in w and str(loop.id) in w and "RuntimeError" in w for w in warnings
    ), f"expected a WARNING naming the automation, loop step, and reason; got {warnings}"
    assert not any("s3cr3t" in w for w in warnings), "the raw exception must NEVER be logged"


@pytest.mark.asyncio
async def test_all_iterations_failing_fails_the_run():
    """The guard: a WHOLLY broken loop must not deliver an empty
    result and report success."""
    trigger = _trigger_step(params={"items": ["a", "b"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    edges = [_edge(trigger, loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], edges)

    async def always_fails(ctx, step, resolved_params, upstream):
        raise RuntimeError("always boom")

    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=always_fails)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "always boom" not in instance.last_error
    mock_deliver.assert_called_once()


def _refusal_http_error(body: dict, status: int = 402):
    from pydantic_ai.exceptions import ModelHTTPError

    return ModelHTTPError(status_code=status, model_name="gemini-3.8-flash", body=body)


@pytest.mark.asyncio
async def test_a_loop_whose_iterations_all_hit_a_model_refusal_reports_the_refusal(caplog):
    """Every iteration failed on the provider refusing for good —
    the owner reads the refusal's message (never the provider's text) and the
    log carries ONE refusal WARNING with the cause."""
    from backend.constants import AUTOMATION_MODEL_REFUSED_MESSAGE

    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    async def refused(ctx, step, resolved_params, upstream):
        raise _refusal_http_error(
            {
                "error": {
                    "status": "RESOURCE_EXHAUSTED",
                    "message": "Credits depleted. https://x.test",
                }
            }
        )

    (patch_create, conv) = _patched()
    with caplog.at_level(logging.INFO):
        with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
            await run_graph(db, automation, instance, trigger, step_executor=refused)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_MODEL_REFUSED_MESSAGE
    assert "x.test" not in mock_deliver.call_args.args[2]
    assert mock_deliver.call_args.args[2] == AUTOMATION_MODEL_REFUSED_MESSAGE
    refused_logs = [r for r in caplog.records if "model refused the request" in r.getMessage()]
    assert len(refused_logs) == 1 and not refused_logs[0].exc_info
    assert "RESOURCE_EXHAUSTED" in refused_logs[0].getMessage()


@pytest.mark.asyncio
async def test_a_loop_failing_for_mixed_reasons_keeps_the_generic_loop_message():
    from backend.constants import AUTOMATION_MODEL_REFUSED_MESSAGE

    trigger = _trigger_step(params={"items": ["a", "b"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])
    calls = []

    async def mixed(ctx, step, resolved_params, upstream):
        calls.append(1)
        if len(calls) == 1:
            raise _refusal_http_error({"error": {"status": "RESOURCE_EXHAUSTED"}})
        raise RuntimeError("other")

    (patch_create, conv) = _patched()
    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=mixed)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error != AUTOMATION_MODEL_REFUSED_MESSAGE
    assert "every item in one of its loop steps failed" in instance.last_error


@pytest.mark.asyncio
async def test_error_matrix_context_too_long_gets_its_own_automation_message():
    from backend.constants import AUTOMATION_CONTEXT_TOO_LONG_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _TooLongExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise _refusal_http_error(
                {
                    "error": {
                        "type": "invalid_request_error",
                        "message": "prompt is too long: 9 > 5",
                    }
                },
                status=400,
            )

    (patch_create, conv) = _patched()
    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=_TooLongExecutor())

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_CONTEXT_TOO_LONG_MESSAGE


@pytest.mark.asyncio
async def test_empty_list_ref_runs_zero_iterations_and_succeeds():
    """An empty list is LEGITIMATE -- zero iterations, [], and
    the run completes successfully (not treated as a failure)."""
    trigger = _trigger_step(params={"items": []})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, delivery], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    delivery_call = next(c for c in executor.calls if c[0].id == delivery.id)
    assert delivery_call[2] == [], "an empty list_ref must produce [] (legitimate, not a failure)"
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None


@pytest.mark.asyncio
async def test_list_ref_unsubstituted_literal_fails_run_naming_type():
    """A reference to a root that doesn't exist at all resolves
    to the literal token text (resolve_raw's unknown-root convention) — a
    string, not a list — and must fail the run."""
    trigger = _trigger_step()
    loop = _for_each_step(params={"list_ref": "{nonexistent_root}"})
    edges = [_edge(trigger, loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == [], "no dispatch may happen once list_ref fails to resolve"
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "str" in instance.last_error
    mock_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_list_ref_none_fails_run_naming_type():
    """A token whose root exists but whose path hits a missing
    key resolves to None (resolve_raw's missing-leaf convention) — must
    fail the run, naming the type, never the (absent) value."""
    trigger = _trigger_step(params={})
    loop = _for_each_step(params={"list_ref": "{trigger.missing_key}"})
    edges = [_edge(trigger, loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == []
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "NoneType" in instance.last_error
    mock_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_list_ref_dict_fails_run_naming_type_never_the_value():
    """A list_ref resolving to a dict must fail the run — and the
    dict's CONTENTS must never appear in the sanitized last_error."""
    trigger = _trigger_step(params={"payload": {"secret": "s3cr3t-value"}})
    loop = _for_each_step(params={"list_ref": "{trigger.payload}"})
    edges = [_edge(trigger, loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == []
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "dict" in instance.last_error
    assert "s3cr3t-value" not in instance.last_error
    mock_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_list_ref_scalar_string_fails_run_never_iterated_per_character():
    """The sharpest case: list_ref resolving to a real STRING value
    (not an unsubstituted token) must fail the run rather than being
    coerced into an iterable — Python would otherwise iterate it one
    character at a time, firing up to hard_ceiling nonsense LLM calls."""
    trigger = _trigger_step(params={"name": "hello-world"})
    loop = _for_each_step(params={"list_ref": "{trigger.name}"})
    edges = [_edge(trigger, loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == [], "a string must NEVER be iterated per character"
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "str" in instance.last_error
    assert "hello-world" not in instance.last_error
    mock_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_default_item_cap_applied_when_no_user_cap(caplog):
    """With no user item_cap, the block's default_item_cap
    (10, via _for_each_step's default) applies, truncating a longer list
    with a WARNING naming both counts."""

    items = list(range(12))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == DEFAULT_AUTOMATION_LOOP_ITEM_CAP
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("12" in w and str(DEFAULT_AUTOMATION_LOOP_ITEM_CAP) in w for w in warnings)


@pytest.mark.asyncio
async def test_user_item_cap_is_honoured():
    """A user item_cap below both the list length and the hard
    ceiling is honoured exactly."""
    items = list(range(10))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": 3})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == 3
    assert instance.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_user_item_cap_above_hard_ceiling_is_clamped_with_warning(caplog):
    """A user item_cap ABOVE the block's hard_ceiling is
    clamped down to the ceiling (never silently honoured beyond it), with a
    WARNING naming both numbers."""

    items = list(range(5))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": 500}, hard_ceiling=100)
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == 5, "only 5 items exist -- clamping the CAP doesn't invent items"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("500" in w and "100" in w for w in warnings)


@pytest.mark.asyncio
async def test_list_longer_than_effective_cap_is_truncated_with_warning(caplog):
    """A list longer than the effective cap is truncated, with a
    WARNING naming the automation, the loop step, and both counts."""

    items = list(range(250))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": 25}, hard_ceiling=100)
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == 25
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        str(automation.id) in w and str(loop.id) in w and "250" in w and "25" in w for w in warnings
    )


@pytest.mark.asyncio
async def test_ceiling_fires_once_per_ai_step_per_iteration_zero_tolerance():
    """THE load-bearing safety invariant protected here: the read-only
    autonomy ceiling fires on EVERY ai_step in EVERY iteration — 25 items x
    1 ai_step = 25 gated dispatches, never one check hoisted out of the
    loop. Zero-tolerance: any deviation from exactly N gated dispatches for
    N items is a fail."""
    n = 25
    items = list(range(n))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": n}, hard_ceiling=100)
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    assert automation_ceiling_ctx.get() is None, "sanity: no ceiling active before the run"

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_ceilings = [
        executor.ceiling_at_call[i]
        for i, (step, _params, _upstream) in enumerate(executor.calls)
        if step.id == body_step.id
    ]
    assert len(body_ceilings) == n, (
        f"expected exactly {n} ai_step dispatches, got {len(body_ceilings)}"
    )
    assert all(c == MaxAutonomy.UNRESTRICTED for c in body_ceilings), (
        "the write gate MUST be active for every ai_step in every iteration"
    )
    assert automation_ceiling_ctx.get() is None, "ceiling must not leak past the run"


# ---------------------------------------------------------------------------
# Operator allowlist — never eval/exec
# ---------------------------------------------------------------------------


def test_operator_allowlist_rejects_unknown_operator():
    with pytest.raises(ConditionEvaluationError):
        _evaluate_predicate("__import__", "1", "1")


@pytest.mark.parametrize(
    ("operator", "left", "right", "expected"),
    [
        ("gt", "10", "5", True),
        ("lt", "3", "5", True),
        ("gte", "5", "5", True),
        ("lte", "4", "5", True),
        ("eq", "5", "5", True),
        ("ne", "5", "6", True),
        ("contains", "hello world", "world", True),
        ("matches", "abc123", r"^\w+\d+$", True),
        ("is_empty", "", "", True),
        ("non_empty", "x", "", True),
    ],
)
def test_operator_allowlist_semantics(operator, left, right, expected):
    assert _evaluate_predicate(operator, left, right) is expected


def test_numeric_operator_on_non_numeric_operand_raises():
    with pytest.raises(ConditionEvaluationError):
        _evaluate_predicate("gt", "not-a-number", "5")


# ---------------------------------------------------------------------------
# Regression tests for the delivery and run-row error paths
# ---------------------------------------------------------------------------


def test_redos_pattern_is_linear_time_not_catastrophic():
    """`matches` must use RE2, not `re`. The pattern is user-supplied and runs
    unattended on the app's event loop, so a catastrophic-backtracking pattern
    would stall every HTTP request and chat WS in the process (measured with
    `re`: ~132s for this input, scaling ~x4 per added character). RE2 has no
    backtracking, so this returns effectively instantly."""
    start = time.monotonic()
    assert _evaluate_predicate("matches", "a" * 30 + "b", r"(a+)+$") is False
    assert time.monotonic() - start < 1.0, "matches() must not backtrack — is RE2 still wired?"


@pytest.mark.asyncio
async def test_outcome_keys_come_from_automation_paths_not_params():
    """Branch keys are sourced from automation_paths. Here the
    path rows use keys that are NOT the "yes"/"no" params convention, and the
    edges carry those same keys — the correct branch must still run. Before
    the fix the engine read params["outcomes"], matched nothing, pruned the
    WHOLE graph and reported success."""
    trigger = _trigger_step(params={"count": "10"})
    condition = _condition_step(left_ref="{trigger.count}", operator="gt", right="5")
    action_hit = _action_step()
    action_miss = _action_step()
    edges = [
        _edge(trigger, condition),
        _edge(condition, action_hit, outcome_key="overdue"),
        _edge(condition, action_miss, outcome_key="all_clear"),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, condition, action_hit, action_miss],
        edges,
        paths=_paths_for(condition, true_key="overdue", false_key="all_clear"),
    )
    executor = _Recorder()
    (patch_create, _conv) = _patched()
    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert action_hit.id in executor.order, "the winning branch (custom key) must run"
    assert action_miss.id not in executor.order
    assert instance.status == AutomationStatus.ACTIVE


@pytest.mark.asyncio
async def test_notify_only_when_true_condition_false_completes_without_error():
    """The legitimate "notify me only when X" shape: trigger -> condition ->
    (yes: delivery), with NO `no` branch at all. When the condition evaluates
    false, zero steps dispatch — that must complete the run normally (no
    exception), deliver nothing, and must NOT reset a pre-existing
    status=error/last_error back to a clean success (a zero-dispatch tick says
    nothing about whether an earlier, unrelated failure is now fixed)."""
    trigger = _trigger_step(params={"count": "1"})
    condition = _condition_step(left_ref="{trigger.count}", operator="gt", right="5")
    delivery = _delivery_step()
    # Only a TRUE path exists — no automation_paths row for false, and no
    # edge for a "no" branch either (nothing to author — there is none).
    only_true_path = [
        _FakePath(condition_step_id=condition.id, outcome_key="yes", name="Yes"),
    ]
    edges = [_edge(trigger, condition), _edge(condition, delivery, outcome_key="yes")]
    automation = _FakeAutomation(status=AutomationStatus.ERROR, last_error="previous failure")
    db, instance = _make_db(automation, [trigger, condition, delivery], edges, paths=only_true_path)
    executor = _Recorder()
    (patch_create, _conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.order == [], "no step should have run — the condition was false"
    assert instance.status == AutomationStatus.ERROR, (
        "a zero-dispatch run must leave a pre-existing error status untouched"
    )
    assert instance.last_error == "previous failure", (
        "a zero-dispatch run must not clear a pre-existing last_error"
    )


@pytest.mark.asyncio
async def test_one_path_condition_true_runs_downstream_step():
    """A condition with only ONE outcome path (no false branch authored)
    evaluating TRUE must still take that path — the old `len(paths) <
    2` guard raised before even consulting `is_true`, so this legitimate
    one-path-true case died."""
    trigger = _trigger_step(params={"count": "10"})
    condition = _condition_step(left_ref="{trigger.count}", operator="gt", right="5")
    delivery = _delivery_step()
    only_true_path = [
        _FakePath(condition_step_id=condition.id, outcome_key="yes", name="Yes"),
    ]
    edges = [_edge(trigger, condition), _edge(condition, delivery, outcome_key="yes")]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, condition, delivery], edges, paths=only_true_path)
    executor = _Recorder()
    (patch_create, _conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.order == [delivery.id], "the single true path must run"
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None


@pytest.mark.asyncio
async def test_dangling_edge_raises_malformed_error_not_keyerror():
    """An edge referencing a step id that isn't among the automation's own
    steps must raise AutomationGraphMalformedError, never a raw
    KeyError — the dead `missing` check from a prior fix never actually ran
    (the KeyError fired earlier, in `_topological_order`'s `_sort_key`)."""
    trigger = _trigger_step()
    action = _action_step()
    dangling = _FakeStep(role=StepRole.ACTION, block=_FakeBlock(kind="action", subtype="ai_step"))
    edges = [_edge(trigger, action), _FakeEdge(from_step_id=action.id, to_step_id=dangling.id)]
    automation = _FakeAutomation()
    # `dangling` is deliberately NOT included in the steps list passed to the
    # DB — it exists only as an edge target, simulating a stored edge that
    # references a step outside this automation.
    db, instance = _make_db(automation, [trigger, action], edges)
    executor = _Recorder()
    (patch_create, _conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None


@pytest.mark.asyncio
async def test_root_trigger_output_key_is_resolvable():
    """the available_roots reports the root trigger's output_key as
    referenceable, so a reference to it must RESOLVE — not leak the literal
    token into the LLM prompt."""
    trigger = _trigger_step(params={"note": "hello"})
    trigger.output_key = "daily"
    action = _action_step(params={"topic": "{daily.note} / {trigger.note}"})
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])
    executor = _Recorder()
    (patch_create, _conv) = _patched()
    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    resolved = executor.calls[-1][1]
    assert resolved["topic"] == "hello / hello", f"token left unresolved: {resolved['topic']!r}"


@pytest.mark.asyncio
async def test_delivery_with_no_upstream_result_is_skipped_not_sent_empty():
    """Parity with the linear runner's _NO_RESULT guard: the DEFAULT executor
    reached with nothing to deliver skips with a WARN rather than sending an
    empty message to the owner (_stringify(None) == "")."""
    ctx = GraphRunContext(
        db=AsyncMock(),
        automation=_FakeAutomation(),
        owner_id=uuid4(),
        user_role_name="employee",
        conversation=_FakeConversation(),
        ceiling=MaxAutonomy.READ_ONLY,
        automation_run_id=uuid4(),
        instance=_FakeInstance(),
        instance_steps={},
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        trigger=AutomationTrigger.SCHEDULED,
    )
    with patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        result = await _default_step_executor(ctx, _delivery_step(), {}, None)

    assert result is None
    assert mock_deliver.await_count == 0, "an empty delivery must never be sent"


# ---------------------------------------------------------------------------
# Unwired-placeholder WARN
#
# The old linear runner merged every trigger step's params + extra_context
# into the ai_step's substitution dict before rendering prompt_template. The
# DAG executor deliberately does NOT do that (reaching trigger data is now
# the explicit {trigger.*} reference path, resolved by _resolve_params
# BEFORE _render_prompt runs) -- that behaviour is correct and stays. The
# defect fixed here is SILENCE: an unwired {placeholder} used to render
# literally into the LLM prompt with the run reporting success and nothing
# logged. These tests cover the WARN, not a reversion of the
# redesign.
# ---------------------------------------------------------------------------


def test_find_unsubstituted_placeholders_flags_missing_key():
    assert _find_unsubstituted_placeholders("Summarise: {webhook_payload}", {}) == [
        "webhook_payload"
    ]


def test_find_unsubstituted_placeholders_empty_when_all_resolve():
    template = "Hello {name}, you have {count} items."
    assert _find_unsubstituted_placeholders(template, {"name": "x", "count": "1"}) == []


def test_find_unsubstituted_placeholders_ignores_escaped_literal_braces():
    """A template's intentionally doubled braces (`{{like this}}`) render as
    a literal single-brace `{like this}` via str.format_map itself — this
    must NEVER be flagged as an unwired placeholder. Parsing the TEMPLATE
    with string.Formatter (not regex-scanning the rendered output) is what
    makes this safe: Formatter.parse folds `{{`/`}}` into literal text at
    parse time and never emits a field for it, so an escaped literal can
    never be mistaken for a real substitution candidate."""
    template = "Use {{curly}} literally, but {real_key} must resolve."
    assert _find_unsubstituted_placeholders(template, {}) == ["real_key"]
    assert _find_unsubstituted_placeholders(template, {"real_key": "x"}) == []


@pytest.mark.asyncio
async def test_ai_step_unwired_placeholder_logs_warning_and_completes(caplog):
    """An ai_step whose prompt_template references a placeholder absent from
    its own (already-resolved) params must WARN -- naming the automation,
    the step, and the placeholder -- and the run must still COMPLETE (the
    dispatch to _execute_ai_step still happens; this is a config-quality
    signal, never a hard failure)."""

    automation = _FakeAutomation()
    step = _action_step()
    step.block.config = {"prompt_template": "Summarise this event: {webhook_payload}"}

    ctx = GraphRunContext(
        db=AsyncMock(),
        automation=automation,
        owner_id=uuid4(),
        user_role_name="employee",
        conversation=_FakeConversation(),
        ceiling=MaxAutonomy.READ_ONLY,
        automation_run_id=uuid4(),
        instance=_FakeInstance(),
        instance_steps={},
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        trigger=AutomationTrigger.SCHEDULED,
    )

    with (
        patch(f"{_GRAPH}._execute_ai_step", AsyncMock(return_value="ok")) as mock_exec,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        result = await _default_step_executor(ctx, step, {}, None)

    assert result == "ok"
    mock_exec.assert_awaited_once()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        str(automation.id) in msg and str(step.id) in msg and "webhook_payload" in msg
        for msg in warnings
    ), f"expected a WARNING naming the automation, step, and placeholder; got {warnings}"


@pytest.mark.asyncio
async def test_fully_wired_template_logs_nothing(caplog):

    automation = _FakeAutomation()
    step = _action_step(params={"webhook_payload": "{}"})
    step.block.config = {"prompt_template": "Summarise this event: {webhook_payload}"}

    ctx = GraphRunContext(
        db=AsyncMock(),
        automation=automation,
        owner_id=uuid4(),
        user_role_name="employee",
        conversation=_FakeConversation(),
        ceiling=MaxAutonomy.READ_ONLY,
        automation_run_id=uuid4(),
        instance=_FakeInstance(),
        instance_steps={},
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        trigger=AutomationTrigger.SCHEDULED,
    )

    with (
        patch(f"{_GRAPH}._execute_ai_step", AsyncMock(return_value="ok")),
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await _default_step_executor(ctx, step, {"webhook_payload": "{}"}, None)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [], f"a fully-wired template must not warn; got {warnings}"


# ---------------------------------------------------------------------------
# The error matrix escapes a for_each loop body
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_body_autonomy_ceiling_error_escapes_to_run_matrix():
    """A ceiling denial raised INSIDE a loop body is a SAFETY
    BOUNDARY, not an item-local failure -- it must ESCAPE the
    per-iteration absorb and produce the SAME run outcome as a non-loop
    step raising it (status stays ACTIVE, a friendly notice is delivered)
    -- never a silent "all iterations succeeded" with delivery still
    firing and the denial nowhere visible."""
    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step, delivery], edges)

    async def raising_executor(ctx, step, resolved_params, upstream):
        if step.id == body_step.id:
            raise AutonomyCeilingError("Skill 'send-email' blocked by read_only ceiling")
        return upstream

    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=raising_executor)

    assert instance.status == AutomationStatus.ACTIVE, "non-fatal, exactly like the outer matrix"
    # A failure now ALSO gets its own per-run
    # delivery thread (this automation has a delivery/chat step) alongside
    # the monitoring notice — both carry the identical text.
    assert len(delivered) == 2, (
        "the SAME friendly notice delivered twice -- once to monitoring, once to "
        "the new per-run failure delivery thread -- not a digest"
    )
    assert delivered[0] == delivered[1]
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_loop_body_oauth_consent_required_escapes_to_paused_reconsent():
    """An expired OAuth grant raised INSIDE a loop body must produce
    paused_reconsent -- not a per-item error entry that lets the automation
    keep ticking with broken auth."""
    trigger = _trigger_step(params={"items": ["a", "b"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    async def raising_executor(ctx, step, resolved_params, upstream):
        if step.id == body_step.id:
            raise OAuthConsentRequired(
                mcp_server_id=uuid4(), mcp_server_name="google-workspace", reason="renewal"
            )
        return upstream

    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=raising_executor)

    assert instance.status == AutomationStatus.PAUSED_RECONSENT
    assert len(delivered) == 1
    assert "google-workspace" in delivered[0]
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_loop_body_needs_attention_escapes_and_notifies_owner():
    """An unattended-run clarification need raised INSIDE a loop
    body must mark the automation error and notify the owner -- the SAME
    outcome as a non-loop step hitting it -- not a silent per-item
    absorption."""
    trigger = _trigger_step(params={"items": ["a"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    async def raising_executor(ctx, step, resolved_params, upstream):
        if step.id == body_step.id:
            raise _UnattendedRunNeedsAttention(
                reason="clarification", clarification_request="Which calendar?"
            )
        return upstream

    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=raising_executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 1
    assert "Which calendar?" in delivered[0]
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_loop_body_rbac_denied_escapes_instead_of_absorbed_as_one_failed_iteration():
    """``RBACDeniedError`` is deliberately included in
    the per-iteration escape tuple (``graph_runner.py:1244``) alongside
    ``AutonomyCeilingError``/``OAuthConsentRequired``/
    ``_UnattendedRunNeedsAttention`` — a group-RBAC denial from a
    ``library_skill`` ai_step inside a ``for_each`` body is a SAFETY
    BOUNDARY, exactly like a ceiling denial, not an item-local failure.
    Without that entry in the tuple, ``RBACDeniedError`` (a plain
    ``Exception`` subclass) would fall into the generic
    per-iteration absorb: the loop would keep going, the denial would be
    recorded as one failed item among others, and the run would complete
    as if nothing structurally wrong had happened — never reaching
    ``run_graph``'s own dedicated ``RBACDeniedError`` branch (asserted
    directly above, in the non-loop error-matrix tests) at all.

    Modeled on ``test_loop_body_autonomy_ceiling_error_escapes_to_run_matrix``
    (the same escape shape) crossed with
    ``test_error_matrix_rbac_denied_marks_error_and_names_the_skill`` (the
    RBAC-specific outcome: status='error', not 'active' — a missing grant
    will not self-heal on the next tick — and the message names the denied
    skill). The 3-item loop plus the call-count assertion is the part that
    actually distinguishes "escaped after item 1" from "absorbed all 3 and
    kept going": removing ``RBACDeniedError`` from the escape tuple leaves
    every existing test green (confirmed by mutation)
    but must fail THIS one."""
    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step, delivery], edges)

    call_count = [0]

    async def raising_executor(ctx, step, resolved_params, upstream):
        if step.id == body_step.id:
            call_count[0] += 1
            raise RBACDeniedError(
                "Role does not grant access to skill group ... (pinned skill 'send-email')",
                skill_display_name="send-email",
            )
        return upstream

    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=raising_executor)

    assert call_count[0] == 1, (
        "must escape on the FIRST denied iteration, not run all 3 and absorb each as a "
        "failed item — a loop that keeps going past an RBAC denial is the defect"
    )
    assert instance.status == AutomationStatus.ERROR, (
        "a missing grant on a pinned skill will not self-heal — must not stay active "
        "the way a per-item absorb (or the ceiling branch) would leave it"
    )
    # A failure now ALSO gets its own per-run
    # delivery thread (this automation has a delivery/chat step) alongside
    # the monitoring notice — both carry the identical text.
    assert len(delivered) == 2, (
        "the SAME owner-facing notice, delivered to monitoring AND a new failure thread"
    )
    assert delivered[0] == delivered[1]
    assert "send-email" in delivered[0], "the owner-facing message must name the denied skill"
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_loop_body_skill_unavailable_escapes_instead_of_absorbed_as_one_failed_iteration():
    """The `enabled`-axis twin of the RBAC escape test above:
    ``SkillUnavailableError`` is deliberately included in the per-iteration
    escape tuple (``graph_runner.py``'s ``_run_for_each_loop``) alongside
    ``AutonomyCeilingError``/``OAuthConsentRequired``/
    ``RBACDeniedError`` — a disabled-skill/group denial from a
    ``library_skill`` ai_step inside a ``for_each`` body is a SAFETY
    BOUNDARY, exactly like the others, not an item-local failure. Without
    that entry in the tuple, ``SkillUnavailableError`` (a plain
    ``Exception`` subclass) would fall into the generic
    per-iteration absorb: the loop would keep going, the denial would be
    recorded as one failed item among others, and the run would complete as
    if nothing structurally wrong had happened — never reaching
    ``run_graph``'s own dedicated ``SkillUnavailableError`` branch.

    Modeled 1:1 on
    ``test_loop_body_rbac_denied_escapes_instead_of_absorbed_as_one_failed_iteration``
    — same 3-item loop + call-count assertion to distinguish "escaped after
    item 1" from "absorbed all 3 and kept going"."""
    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step, delivery], edges)

    call_count = [0]

    async def raising_executor(ctx, step, resolved_params, upstream):
        if step.id == body_step.id:
            call_count[0] += 1
            raise SkillUnavailableError(
                "Skill group ... is disabled (pinned skill 'send-email')",
                reason="skill_disabled",
                skill_display_name="send-email",
            )
        return upstream

    (patch_create, conv) = _patched()
    delivered: list[str] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with patch_create, patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver):
        await run_graph(db, automation, instance, trigger, step_executor=raising_executor)

    assert call_count[0] == 1, (
        "must escape on the FIRST denied iteration, not run all 3 and absorb each as a "
        "failed item — a loop that keeps going past a disabled-skill denial is the defect"
    )
    assert instance.status == AutomationStatus.ERROR, (
        "a disabled skill/group will not self-heal — must not stay active the way a "
        "per-item absorb (or the ceiling branch) would leave it"
    )
    # A failure now ALSO gets its own per-run
    # delivery thread (this automation has a delivery/chat step) alongside
    # the monitoring notice — both carry the identical text.
    assert len(delivered) == 2, (
        "the SAME owner-facing notice, delivered to monitoring AND a new failure thread"
    )
    assert delivered[0] == delivered[1]
    assert "send-email" in delivered[0], "the owner-facing message must name the disabled skill"
    assert instance.last_error == delivered[0]


@pytest.mark.asyncio
async def test_llm_transient_error_in_one_iteration_is_absorbed_run_continues():
    """Converse: LLMTransientError stays ABSORBED --
    a provider blip on one item is exactly the item-local, independent
    failure the absorb exists for. 24 of 25 items still succeed and are delivered."""
    items = [f"item{i}" for i in range(25)]
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": 25}, hard_ceiling=100)
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [_edge(trigger, loop), _edge(loop, delivery)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step, delivery], edges)

    class _FlakyExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            if step.id == body_step.id:
                if resolved_params["note"] == "item0":
                    raise LLMTransientError(model_name="provider-x", status_code=503, attempts=3)
                return resolved_params["note"]
            return upstream

    executor = _FlakyExecutor()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    delivery_call = next(c for c in executor.calls if c[0].id == delivery.id)
    result_list = delivery_call[2]
    assert len(result_list) == 25
    good_entries = [v for v in result_list if v != {"error": AUTOMATION_LOOP_ITEM_ERROR_MARKER}]
    assert len(good_entries) == 24
    assert instance.status == AutomationStatus.ACTIVE
    assert instance.last_error is None


@pytest.mark.asyncio
async def test_llm_transient_error_in_every_iteration_fails_the_run():
    """Converse: if LLMTransientError hits EVERY iteration, the
    all-failed guard fires -- a systemic outage still fails the run,
    exactly as it does for a non-transient failure."""
    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    async def always_transient(ctx, step, resolved_params, upstream):
        raise LLMTransientError(model_name="provider-x", status_code=503, attempts=3)

    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=always_transient)

    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    mock_deliver.assert_called_once()


# ---------------------------------------------------------------------------
# Loop-body dispatches count toward `executed`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_only_automation_dispatch_count_clears_prior_error(caplog):
    """An automation whose only dispatchable work lives INSIDE a
    for_each must count those dispatches toward the outer `executed` tally
    -- otherwise a healthy loop-only run reports executed=0, which (a)
    fires the zero-dispatch WARN on every tick and (b) never clears a
    pre-existing status=error/last_error even after a clean success."""

    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation(status=AutomationStatus.ERROR, last_error="previous failure")
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ACTIVE, "the healthy run must clear a prior error"
    assert instance.last_error is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert not any("dispatched zero steps" in w for w in warnings), (
        f"a loop-only automation with real dispatches must not WARN zero-dispatch; got {warnings}"
    )


@pytest.mark.asyncio
async def test_empty_loop_body_still_warns_zero_dispatch(caplog):
    """Converse: a genuinely empty for_each (zero items)
    dispatches nothing -- the zero-dispatch WARN must still fire for THAT
    case; the fix must not paper over a real zero-dispatch run."""

    trigger = _trigger_step(params={"items": []})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("dispatched zero steps" in w for w in warnings)


# ---------------------------------------------------------------------------
# The delivery NO_RESULT guard handles empty/all-None lists
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delivery_with_empty_list_upstream_is_skipped_not_sent_as_brackets():
    """A legitimately empty for_each's `[]` must not be delivered as
    the literal string "[]" -- the delivery guard treats an empty list as
    no-result too, same WARN-and-skip as None. Exercises the REAL default
    executor."""
    ctx = GraphRunContext(
        db=AsyncMock(),
        automation=_FakeAutomation(),
        owner_id=uuid4(),
        user_role_name="employee",
        conversation=_FakeConversation(),
        ceiling=MaxAutonomy.READ_ONLY,
        automation_run_id=uuid4(),
        instance=_FakeInstance(),
        instance_steps={},
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        trigger=AutomationTrigger.SCHEDULED,
    )
    with patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        result = await _default_step_executor(ctx, _delivery_step(), {}, [])

    assert result is None
    assert mock_deliver.await_count == 0, "an empty list must never be delivered as '[]'"


@pytest.mark.asyncio
async def test_delivery_with_all_none_list_upstream_is_skipped_not_sent_as_none_list():
    """A loop whose body prunes on every iteration produces
    `[None, None, ...]` -- must not be delivered as the literal string
    "[None, None, None]". Exercises the REAL default executor."""
    ctx = GraphRunContext(
        db=AsyncMock(),
        automation=_FakeAutomation(),
        owner_id=uuid4(),
        user_role_name="employee",
        conversation=_FakeConversation(),
        ceiling=MaxAutonomy.READ_ONLY,
        automation_run_id=uuid4(),
        instance=_FakeInstance(),
        instance_steps={},
        token_usage={"input_tokens": 0, "output_tokens": 0, "requests": 0},
        trigger=AutomationTrigger.SCHEDULED,
    )
    with patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        result = await _default_step_executor(ctx, _delivery_step(), {}, [None, None, None])

    assert result is None
    assert mock_deliver.await_count == 0, (
        "an all-pruned loop must never be delivered as a None list"
    )


@pytest.mark.asyncio
async def test_loop_with_every_iteration_pruned_completes_and_skips_delivery():
    """End-to-end through run_graph with the REAL default executor:
    a loop body whose downstream sink is pruned on every iteration (the
    condition never takes its "yes" edge) is exactly the all-pruned case --
    each iteration legitimately produces "no result" (pairs=[] ->
    _shape_fan_in([]) -> None per iteration; the "one entry per
    iteration" contract still holds), the run must NOT fail (this is NOT
    the all-failed guard -- nothing threw), and the downstream
    delivery must be SKIPPED rather than sent the literal junk
    "[None, None, None]"."""
    trigger = _trigger_step(params={"items": ["a", "b", "c"]})
    loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_condition = _condition_step(
        left_ref="{each}", operator="eq", right="never-matches", container_step_id=loop.id
    )
    body_action = _action_step(container_step_id=loop.id)
    delivery = _delivery_step()
    edges = [
        _edge(trigger, loop),
        _edge(body_condition, body_action, outcome_key="yes"),
        _edge(loop, delivery),
    ]
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation,
        [trigger, loop, body_condition, body_action, delivery],
        edges,
        paths=_paths_for(body_condition),
    )

    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger)

    assert mock_deliver.await_count == 0, (
        "an all-pruned loop must never be delivered as a None-filled list"
    )
    assert instance.status == AutomationStatus.ACTIVE, (
        "an all-pruned loop is NOT the all-failed guard -- nothing threw"
    )
    assert instance.last_error is None


# ---------------------------------------------------------------------------
# The nested-loop check covers edge-reached loops + cycles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_for_each_reached_from_body_via_edge_rejected():
    """A for_each that isn't CONTAINED in the outer loop's body
    (container_step_id doesn't mark it) but IS reachable via an edge from a
    body member must be rejected loudly, exactly like true containment
    nesting -- not silently orphaned / executed disconnected from `each`."""
    trigger = _trigger_step(params={"items": ["a", "b"]})
    outer_loop = _for_each_step(params={"list_ref": "{trigger.items}"})
    body_step = _action_step(container_step_id=outer_loop.id)
    # NOT contained (container_step_id=None) -- reached only via an edge
    # from the outer loop's own body member.
    sibling_loop = _for_each_step()
    edges = [_edge(trigger, outer_loop), _edge(body_step, sibling_loop)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, outer_loop, body_step, sibling_loop], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()) as mock_deliver:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == [], "no dispatch may happen once the edge-nested loop is detected"
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "loop" in instance.last_error.lower()
    mock_deliver.assert_called_once()


@pytest.mark.asyncio
async def test_self_contained_step_is_a_containment_cycle_rejected():
    """A step whose container_step_id is its OWN id must fail
    loudly -- under the container-driven dispatch model it would otherwise
    be silently orphaned (excluded from top_level AND never claimed as any
    for_each's body member), never running, never erroring."""
    trigger = _trigger_step()
    action = _action_step()
    action.container_step_id = action.id
    edges = [_edge(trigger, action)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == [], "a self-contained step must never silently dispatch"
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None


@pytest.mark.asyncio
async def test_mutual_containment_cycle_rejected():
    """TWO steps whose container_step_id chains point at each
    other (A contains B, B contains A) is the same silent-orphan class as
    self-containment, one hop longer -- must fail loudly, and must
    TERMINATE (the cycle-detection walk is bounded by a `visited` set) --
    a bug here would hang the whole test suite, not just this test."""
    trigger = _trigger_step()
    step_a = _action_step()
    step_b = _action_step()
    step_a.container_step_id = step_b.id
    step_b.container_step_id = step_a.id
    edges = [_edge(trigger, step_a)]
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, step_a, step_b], edges)

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create, patch(f"{_GRAPH}._deliver_message", AsyncMock()):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert executor.calls == []
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None


def test_detect_containment_cycle_helper_is_none_for_well_formed_containment():
    """Sanity check: normal container nesting (a for_each's real body) is
    NOT flagged as a cycle."""
    from backend.automations.graph_runner import _detect_containment_cycle

    loop = _for_each_step()
    body = _action_step(container_step_id=loop.id)
    steps_by_id = {str(loop.id): loop, str(body.id): body}
    assert _detect_containment_cycle(steps_by_id) is None


def test_detect_containment_cycle_helper_flags_self_containment():
    from backend.automations.graph_runner import _detect_containment_cycle

    action = _action_step()
    action.container_step_id = action.id
    steps_by_id = {str(action.id): action}
    assert _detect_containment_cycle(steps_by_id) == str(action.id)


def test_dangling_edge_in_containment_check_does_not_raise():
    """A container_step_id pointing at a step id that doesn't exist at all
    is a DIFFERENT malformed shape (referential integrity), not a cycle --
    the walk must stop cleanly, not KeyError."""
    from backend.automations.graph_runner import _detect_containment_cycle

    orphan = _action_step()
    orphan.container_step_id = uuid4()
    steps_by_id = {str(orphan.id): orphan}
    assert _detect_containment_cycle(steps_by_id) is None


# ---------------------------------------------------------------------------
# _coerce_positive_int accepts clean floats, WARNs on a bad
# present value, never WARNs on an absent one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (7, 7),
        (7.0, 7),
        (1, 1),
        ("7", 7),
        (" 7 ", 7),
    ],
)
def test_coerce_positive_int_accepts_clean_values(value, expected):
    assert _coerce_positive_int(value, label="item_cap") == expected


def test_coerce_positive_int_returns_none_for_absent_value_without_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"):
        result = _coerce_positive_int(None, label="item_cap")
    assert result is None
    assert own_records(caplog, "backend") == [], (
        "an ABSENT value is the normal 'no opinion' case -- never warns"
    )


@pytest.mark.parametrize("value", [0, -5, "abc", 7.9, 7.5, True, {}])
def test_coerce_positive_int_falls_back_and_warns_for_bad_present_value(value, caplog):
    """0, negative, a non-numeric string, a non-integral float, and a bool
    (a CHECK-adjacent gotcha -- bool is an int subclass) must ALL fall back
    to None -- and, since a value WAS supplied, WARN naming the field."""
    with caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"):
        result = _coerce_positive_int(value, label="item_cap")
    assert result is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("item_cap" in w for w in warnings), (
        f"a present-but-bad value must WARN naming the field; got {warnings}"
    )


@pytest.mark.asyncio
async def test_user_item_cap_bad_value_falls_back_to_default_with_warning(caplog):
    """End-to-end: a present-but-uncoercible user item_cap (as
    plausibly arrives from a JSON body) must WARN before falling back to
    the block's default_item_cap -- the block default may be HIGHER than
    what the user asked for, so silence here is a silent override of the
    user's evident (if malformed) intent."""

    items = list(range(12))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": "not-a-number"})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with (
        patch_create,
        caplog.at_level(logging.WARNING, logger="backend.automations.graph_runner"),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == DEFAULT_AUTOMATION_LOOP_ITEM_CAP, (
        "falls back to the block's default_item_cap when item_cap can't be used"
    )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("item_cap" in w and "not-a-number" in w for w in warnings)


@pytest.mark.asyncio
async def test_user_item_cap_clean_float_is_honoured():
    """A clean integral float (7.0), plausible from a JSON body,
    must be HONOURED as item_cap=7, not treated as malformed."""
    items = list(range(10))
    trigger = _trigger_step(params={"items": items})
    loop = _for_each_step(params={"list_ref": "{trigger.items}", "item_cap": 7.0})
    body_step = _action_step(params={"note": "{each}"}, container_step_id=loop.id)
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, loop, body_step], [_edge(trigger, loop)])

    executor = _Recorder()
    (patch_create, conv) = _patched()

    with patch_create:
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    body_calls = [c for c in executor.calls if c[0].id == body_step.id]
    assert len(body_calls) == 7
    assert instance.status == AutomationStatus.ACTIVE


# ---------------------------------------------------------------------------
# A failed run gets its own per-run delivery
# thread, stating the refusal reason, whenever the automation has a
# delivery/chat step to attribute one to. All four tests below include a
# delivery step (unlike the pre-existing error-matrix tests above, which
# deliberately omit one and therefore see no change from this change) and
# assert on BOTH `_deliver_message` (text, and that it goes out TWICE —
# monitoring, then the new failure thread) and `insert_automation_run_delivery`
# (that a delivery row is actually recorded for the new thread, keyed to the
# automation's own delivery step).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failure_thread_rbac_denied_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise RBACDeniedError(
                "Role does not grant access to skill group ... (pinned skill 'send-email')",
                skill_display_name="send-email",
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append(
            {"run_id": run_id, "step_id": step_id, "conversation_id": conversation_id}
        )

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 2, "monitoring AND the new per-run failure thread"
    assert delivered[0] == delivered[1]
    assert "send-email" in delivered[0]
    assert len(deliveries_recorded) == 1, (
        "a delivery row must be recorded for the failure thread, exactly like a real "
        "delivery/chat dispatch would"
    )
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_policy_blocked_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise _UnattendedRunNeedsAttention(reason="policy_blocked")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 2
    assert delivered[0] == delivered[1]
    assert "policy" in delivered[0].lower()
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_clarification_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise _UnattendedRunNeedsAttention(
                reason="clarification", clarification_request="Which calendar?"
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 2
    assert delivered[0] == delivered[1]
    assert "Which calendar?" in delivered[0]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_generic_error_delivers_sanitized_and_records():
    """The generic-error case never leaks internals — the SAME sanitized
    ``AUTOMATION_GENERIC_ERROR_MESSAGE`` is delivered to the new failure
    thread, never the raw exception text."""
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    secret_bearing = "Connection to postgres://user:s3cr3t@10.0.0.5/prod failed"

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise RuntimeError(secret_bearing)

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    # No monitoring-thread delivery on this branch (unchanged) — but the new
    # failure thread still gets the sanitized message.
    assert len(delivered) == 1
    assert delivered[0] == AUTOMATION_GENERIC_ERROR_MESSAGE
    assert "s3cr3t" not in delivered[0]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


# ---------------------------------------------------------------------------
# The six branches whose
# `_deliver_run_failure_message` call had NO dedicated failure-thread test
# (deleting the call was invisible to the suite): OAuthConsentRequired,
# UndeclaredToolError, AutomationGraphUnsupportedError,
# AutomationLoopListRefError, AutomationLoopAllIterationsFailedError,
# LLMTransientError. Modeled 1:1 on the four tests above.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failure_thread_oauth_consent_required_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise OAuthConsentRequired(
                mcp_server_id=uuid4(), mcp_server_name="google-workspace", reason="renewal"
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.PAUSED_RECONSENT
    assert len(delivered) == 2, "monitoring AND the new per-run failure thread"
    assert delivered[0] == delivered[1]
    assert "google-workspace" in delivered[0]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_undeclared_tool_error_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise UndeclaredToolError("tool 'send-email' is not in the skill's declared set")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    # A per-call safety-chokepoint denial, not a run-level failure (mirrors
    # AutonomyCeilingError) — the automation stays ACTIVE.
    assert instance.status == AutomationStatus.ACTIVE
    assert len(delivered) == 2
    assert delivered[0] == delivered[1]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_automation_graph_unsupported_error_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise AutomationGraphUnsupportedError("nested for_each loops are not supported")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 2
    assert delivered[0] == delivered[1]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_automation_loop_list_ref_error_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise AutomationLoopListRefError(step_id=step.id, resolved_type="dict")

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 2
    assert delivered[0] == delivered[1]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_automation_loop_all_iterations_failed_error_delivers_and_records():
    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise AutomationLoopAllIterationsFailedError(step_id=step.id, attempted=3)

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    assert len(delivered) == 2
    assert delivered[0] == delivered[1]
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_llm_transient_error_delivers_sanitized_and_records():
    from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE

    trigger = _trigger_step()
    action = _action_step()
    delivery = _delivery_step()
    automation = _FakeAutomation()
    db, instance = _make_db(
        automation, [trigger, action, delivery], [_edge(trigger, action), _edge(action, delivery)]
    )

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise LLMTransientError(model_name="provider-x", status_code=503, attempts=3)

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert instance.status == AutomationStatus.ERROR
    # No monitoring-thread delivery on this branch (unchanged) — but the new
    # failure thread still gets the sanitized message.
    assert len(delivered) == 1
    assert delivered[0] == AUTOMATION_GENERIC_ERROR_MESSAGE
    assert len(deliveries_recorded) == 1
    assert deliveries_recorded[0]["step_id"] == delivery.id


@pytest.mark.asyncio
async def test_failure_thread_skipped_when_automation_has_no_delivery_step():
    """No delivery/chat step at all (e.g. delivery/webhook-only, or a
    monitoring-only automation) — `delivery_chat_step_id` resolves to
    ``None`` and the failure-thread helper is a no-op, exactly as every
    pre-existing error-matrix test above (none of which include a delivery
    step) already proves implicitly. Asserted explicitly here as the
    direct mutation target for this behaviour."""
    trigger = _trigger_step()
    action = _action_step()
    automation = _FakeAutomation()
    db, instance = _make_db(automation, [trigger, action], [_edge(trigger, action)])

    class _RaisingExecutor(_Recorder):
        async def __call__(self, ctx, step, resolved_params, upstream):
            await super().__call__(ctx, step, resolved_params, upstream)
            raise RBACDeniedError(
                "Role does not grant access to skill group ... (pinned skill 'send-email')",
                skill_display_name="send-email",
            )

    executor = _RaisingExecutor()
    (patch_create, conv) = _patched()
    delivered: list[str] = []
    deliveries_recorded: list[dict] = []

    async def fake_deliver(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    async def fake_insert_delivery(db, *, run_id, step_id, conversation_id):
        deliveries_recorded.append({"step_id": step_id})

    with (
        patch_create,
        patch(f"{_GRAPH}._deliver_message", side_effect=fake_deliver),
        patch(f"{_GRAPH}.insert_automation_run_delivery", side_effect=fake_insert_delivery),
    ):
        await run_graph(db, automation, instance, trigger, step_executor=executor)

    assert len(delivered) == 1, "monitoring only — no delivery step to attribute a thread to"
    assert len(deliveries_recorded) == 0


# ---------------------------------------------------------------------------
# The second except block in
# _deliver_run_failure_message (insert_automation_run_delivery + its own
# trailing commit) needs the same `await db.rollback()` as its sibling
# around create_conversation, or a failed commit leaves the session unable
# to recover: the caller's own next statement (manual_run.py/scheduler.py's
# release_run_lock) would then fail inside a poisoned transaction too.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failure_thread_commit_failure_rolls_back():
    """Calls `_deliver_run_failure_message`
    directly (every OTHER collaborator mocked out -- `create_conversation`,
    `_pin_delivery_persona`, `_deliver_message`, `insert_automation_run_
    delivery`) so the ONLY thing exercised for real is its own second
    except block's handling of a failed `db.commit()`. Asserts `db.
    rollback()` is called exactly once -- reverting that handling leaves it at zero,
    since nothing else in this isolated call would ever roll back.

    `create_conversation` is patched at `backend.automations.graph_runner
    .create_conversation` -- graph_runner.py imports it directly (`from
    backend.services._conversations_persistence import create_
    conversation`), a SEPARATE module-level name from `backend.automations
    .runner.create_conversation` (patch where a symbol is imported, not
    where it's defined -- docs/claude-roles/CLAUDE-CODER.md)."""
    from backend.automations.graph_runner import _deliver_run_failure_message

    db = AsyncMock()
    db.commit = AsyncMock(side_effect=RuntimeError("simulated commit failure"))
    conv = _FakeConversation()

    with (
        patch(f"{_GRAPH}.create_conversation", AsyncMock(return_value=conv)) as mock_create,
        patch(f"{_GRAPH}._pin_delivery_persona", AsyncMock()),
        patch(f"{_GRAPH}._deliver_message", AsyncMock()),
        patch(f"{_GRAPH}.insert_automation_run_delivery", AsyncMock()),
    ):
        await _deliver_run_failure_message(
            db,
            automation_id=uuid4(),
            owner_id=uuid4(),
            display_name="Test automation",
            delivery_chat_step_id=uuid4(),
            automation_run_id=uuid4(),
            message="some failure message",
        )

    assert mock_create.await_count == 1, "the create_conversation mock must have been used"
    assert db.commit.await_count == 1
    assert db.rollback.await_count == 1, (
        "a failed commit in the second try block must roll back -- got "
        f"{db.rollback.await_count} rollback call(s)"
    )
