"""Unit tests for the automation runner dispatcher + scheduler
(rewritten for the engine swap).

All tests are hermetic — no live LLM, no database.

Scope after the engine swap
----------------------------
``run_automation`` (``backend/automations/runner.py``) no longer executes
steps itself — it resolves the run's root trigger step,
performs the structural check, and delegates to
``backend.automations.graph_runner.run_graph``. The full error matrix
(OAuthConsentRequired / AutonomyCeilingError / clarification / policy-block /
generic exception → status + delivered message), the monitoring/delivery
conversation split, and the read-only ceiling are now ``run_graph``'s job —
see ``backend/tests/unit/test_graph_runner.py`` for that coverage (it was
NOT duplicated here; duplicating it would mean asserting the same behaviour
twice through two different mocking strategies for zero net new coverage).

Test matrix in this file
-------------------------
1.  ``_resolve_trigger_root`` — the pure root-resolution function: explicit
    id happy path / wrong role / not found; implicit single-trigger; zero
    triggers; ambiguous (>1) triggers with no explicit id.
2.  ``run_automation`` as a thin dispatcher — root resolution + the
    structural check + delegation to (a patched) ``run_graph``, using a
    precise sequential ``db.execute`` mock (mirrors the established pattern
    in ``test_graph_runner.py``'s own ``_make_db``). Covers: happy delegate
    (explicit + implicit root, trigger/extra_context passthrough), structural-check
    zero-edges failure, "only a trigger step" failure, ambiguous multi-trigger
    failure, an out-of-automation ``trigger_step_id`` failure, and the
    pre-existing owner-not-found short-circuit.
3.  ``_deliver_webhook`` — outbound delivery mechanics (signed POST, secret
    decryption, failure-never-crashes, missing-row skip). This code is
    UNCHANGED by the engine swap; it is exercised directly now (it used to be
    reached only through the deleted linear loop) — see
    ``backend/automations/graph_runner.py::_default_step_executor`` for its
    one live caller today.
4.  ``_resolve_delivery_conversation`` — conversation_mode resolution
    (per_run/single/missing). Unchanged by the engine swap.
5.  ``_render_prompt`` — template substitution. Unchanged by the engine swap.
6.  Scheduler (``backend/automations/scheduler.py``) — claim grain (TRIGGER
    STEPS), lock contention push, the multi-due-trigger WARN, and
    ``_compute_next_run_at``. The scheduler passes
    ``trigger_step_id=<claimed step's id>`` to ``run_automation`` — the fake
    ``run_automation`` stand-ins here accept and (where relevant) assert on
    it.

Full end-to-end equivalence tests (real Postgres, real scheduler/webhook/
manual-run entry points, real DAG execution) live in
``backend/tests/integration/test_automation_engine_swap.py`` (new-behaviour
shapes: the structural check, the manual multi-trigger 400) plus the pre-existing
``test_automation_manual_run.py`` (manual "Run now") and
``test_automation_webhooks.py`` (webhook-triggered) — both updated to write
a real edge chain so they exercise the NEW engine, not a since-deleted one.

NOTE: pytest was NOT run in the sandbox by the author of the ORIGINAL
version of this file. The current author DID run it.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from backend.automations.delivery_webhook import DeliveryWebhookError
from backend.automations.runner import (
    AmbiguousTriggerRootError,
    _render_prompt,
    _resolve_trigger_root,
    run_automation,
)
from backend.automations.scheduler import _compute_next_run_at
from backend.constants import AUTOMATION_GENERIC_ERROR_MESSAGE
from backend.db.constants import (
    AutomationBlockKind,
    AutomationStatus,
    AutomationTrigger,
    MaxAutonomy,
    StepRole,
)

# ---------------------------------------------------------------------------
# Fake ORM objects (no DB needed)
# ---------------------------------------------------------------------------

_RUNNER = "backend.automations.runner"
_GRAPH_RUNNER = "backend.automations.graph_runner"


@asynccontextmanager
async def _nested_txn():
    """Trivial async-context-manager stand-in for ``db.begin_nested()``
    (``_deliver_webhook``/
    ``_deliver_message`` now wrap their bodies in a real SAVEPOINT). A bare
    ``AsyncMock()``'s call result is a coroutine, not something ``async
    with`` can enter — mirrors ``test_graph_runner.py``'s own
    ``_FakeNestedTxn``, as a reusable function here instead of a class
    (every call site wires it via ``db.begin_nested = MagicMock(side_effect=
    _nested_txn)`` so each invocation gets its own fresh context manager)."""
    yield


@dataclass
class _FakeBlock:
    id: UUID = field(default_factory=uuid4)
    kind: str = "action"
    subtype: str = "ai_step"
    max_autonomy: str | None = MaxAutonomy.READ_ONLY
    config: dict = field(default_factory=lambda: {"prompt_template": "Summarise today's emails."})
    parameter_schema: dict = field(default_factory=dict)
    caps: dict = field(default_factory=dict)


@dataclass
class _FakeTriggerBlock:
    id: UUID = field(default_factory=uuid4)
    kind: str = "trigger"
    subtype: str = "scheduled"
    max_autonomy: str | None = None
    config: dict = field(default_factory=dict)
    parameter_schema: dict = field(default_factory=dict)
    caps: dict = field(default_factory=lambda: {"poll_interval_seconds": 60})


@dataclass
class _FakeStep:
    id: UUID = field(default_factory=uuid4)
    automation_id: UUID = field(default_factory=uuid4)
    block_id: UUID = field(default_factory=uuid4)
    role: str = StepRole.ACTION
    position: int = 0
    params: dict = field(default_factory=dict)
    block: _FakeBlock | _FakeTriggerBlock | None = None
    # Scheduler cursor — populated only on TRIGGER-role
    # steps in the real ORM.
    next_run_at: datetime | None = None
    # "single"-mode delivery conversation (re-keyed onto the
    # step). Populated only on DELIVERY-role steps.
    delivery_conversation_id: UUID | None = None


@dataclass
class _FakeAutomation:
    id: UUID = field(default_factory=uuid4)
    user_id: UUID = field(default_factory=uuid4)
    display_name: str = "Test automation"
    enabled: bool = True
    status: str = AutomationStatus.ACTIVE
    last_run_at: datetime | None = None
    last_error: str | None = None
    conversation_id: UUID | None = None


@dataclass
class _FakeInstance:
    """The caller's own instance of a
    ``_FakeAutomation`` blueprint. ``run_automation``/``_deliver_webhook``/
    ``_resolve_delivery_conversation`` all take this now — see each
    function's own docstring."""

    id: UUID = field(default_factory=uuid4)
    blueprint_id: UUID = field(default_factory=uuid4)
    user_id: UUID = field(default_factory=uuid4)
    display_name: str | None = None  # the employee's own name (NULL = the blueprint's)
    enabled: bool = True
    status: str = AutomationStatus.ACTIVE
    last_run_at: datetime | None = None
    last_error: str | None = None
    conversation_id: UUID | None = None


def _instance_for(automation: _FakeAutomation) -> _FakeInstance:
    return _FakeInstance(
        blueprint_id=automation.id,
        user_id=automation.user_id,
        enabled=automation.enabled,
        status=automation.status,
        last_run_at=automation.last_run_at,
        last_error=automation.last_error,
        conversation_id=automation.conversation_id,
    )


@dataclass
class _FakeInstanceStep:
    """The scheduler's new claim grain
    (``automation_instance_steps``, not ``automation_steps`` directly).
    ``.instance``/``.step`` mirror the real ORM's eager-loaded relationships
    (``claim_due_instance_trigger_steps``'s ``selectinload``s)."""

    id: UUID = field(default_factory=uuid4)
    instance_id: UUID = field(default_factory=uuid4)
    step_id: UUID = field(default_factory=uuid4)
    params: dict = field(default_factory=dict)
    next_run_at: datetime | None = None
    instance: _FakeInstance | None = None
    step: _FakeStep | None = None


def _due_instance_step_for(automation: _FakeAutomation, step: _FakeStep) -> _FakeInstanceStep:
    instance = _instance_for(automation)
    return _FakeInstanceStep(
        instance_id=instance.id,
        step_id=step.id,
        params=step.params,
        next_run_at=step.next_run_at,
        instance=instance,
        step=step,
    )


@dataclass
class _FakeConversation:
    id: UUID = field(default_factory=uuid4)
    user_id: UUID = field(default_factory=uuid4)


@dataclass
class _FakeDeliveryWebhookRow:
    """Stand-in for an AutomationDeliveryWebhook row.

    ``step_id`` (migration 0076) — NULL models a
    legacy row that predates the step re-key (see the fallback
    tests below)."""

    id: UUID = field(default_factory=uuid4)
    automation_id: UUID = field(default_factory=uuid4)
    step_id: UUID | None = field(default_factory=uuid4)
    target_url: str = "https://example.com/hook"
    auth_type: str = "token"
    encrypted_secret: bytes = b"ciphertext"
    signature_header: str | None = None


@dataclass
class _FakeUser:
    id: UUID = field(default_factory=uuid4)
    email: str = "user@test.com"
    display_name: str = "Test User"
    active: bool = True
    role: str = "user"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_action_step(block: _FakeBlock | None = None) -> _FakeStep:
    b = block or _FakeBlock()
    return _FakeStep(role=StepRole.ACTION, position=0, params={}, block=b, block_id=b.id)


def _make_trigger_step(
    block: _FakeTriggerBlock | None = None, *, next_run_at: datetime | None = None
) -> _FakeStep:
    """A role=trigger step carrying the scheduler cursor (next_run_at lives on the trigger step, not
    the automation)."""
    b = block or _FakeTriggerBlock()
    return _FakeStep(
        role=StepRole.TRIGGER,
        position=0,
        params={},
        block=b,
        block_id=b.id,
        next_run_at=next_run_at,
    )


def _make_chat_delivery_step(config: dict) -> _FakeStep:
    block = _FakeBlock(kind=AutomationBlockKind.DELIVERY, subtype="chat", config=config)
    return _FakeStep(role=StepRole.DELIVERY, position=1, params={}, block=block, block_id=block.id)


# ===========================================================================
# 1. _resolve_trigger_root — pure function, no DB
# ===========================================================================


def test_resolve_trigger_root_explicit_id_happy_path():
    trigger = _make_trigger_step()
    other = _make_action_step()
    root = _resolve_trigger_root([trigger, other], trigger.id)
    assert root is trigger


def test_resolve_trigger_root_explicit_id_wrong_role_rejected():
    """An id that resolves to a real step but NOT a trigger-role one must
    not be accepted as a root — a delivery/action step can't fire a run."""
    action = _make_action_step()
    with pytest.raises(AmbiguousTriggerRootError):
        _resolve_trigger_root([action], action.id)


def test_resolve_trigger_root_explicit_id_not_found_rejected():
    trigger = _make_trigger_step()
    with pytest.raises(AmbiguousTriggerRootError):
        _resolve_trigger_root([trigger], uuid4())


def test_resolve_trigger_root_implicit_single_trigger():
    """No trigger_step_id (the manual 'Run now' shape) + exactly one trigger
    step on the automation ⇒ used implicitly (the hybrid rule)."""
    trigger = _make_trigger_step()
    action = _make_action_step()
    root = _resolve_trigger_root([trigger, action], None)
    assert root is trigger


def test_resolve_trigger_root_no_trigger_steps_rejected():
    action = _make_action_step()
    with pytest.raises(AmbiguousTriggerRootError):
        _resolve_trigger_root([action], None)


def test_resolve_trigger_root_multiple_triggers_no_explicit_id_rejected():
    """>1 trigger step with no explicit id to disambiguate is an
    error (unreachable via today's UI — create_automation only ever builds
    one trigger — but must hold defensively for when the composer allows more)."""
    t1 = _make_trigger_step()
    t2 = _make_trigger_step()
    with pytest.raises(AmbiguousTriggerRootError):
        _resolve_trigger_root([t1, t2], None)


# ===========================================================================
# 2. run_automation — root resolution + structural check + delegation to run_graph
# ===========================================================================


def _make_dispatch_db(automation: _FakeAutomation, all_steps: list[_FakeStep], edges_exist):
    """DB mock for run_automation's OWN queries (everything below is now
    owned by run_graph, which is patched away in these tests):

      (1) the all-steps query (feeds both root resolution and the structural check).
      (2) the edges-existence query — ONLY when the structural
          check actually reaches it (i.e. at least one non-trigger step
          exists AND root resolution succeeded) — see the source's early
          returns. Passing ``edges_exist=None`` queues only query (1), so a
          test asserting "the dispatcher never over-queries" gets that for
          free: a stray extra db.execute() call raises StopIteration.
    """
    db = AsyncMock()

    async def _get(model_cls, pk, **_kwargs):
        if model_cls.__name__ == "User":
            return _FakeUser(id=automation.user_id)
        return None

    db.get.side_effect = _get

    steps_scalars = MagicMock()
    steps_scalars.all.return_value = all_steps
    steps_result = MagicMock()
    steps_result.scalars.return_value = steps_scalars

    side_effects = [steps_result]
    if edges_exist is not None:
        edges_result = MagicMock()
        edges_result.first.return_value = object() if edges_exist else None
        side_effects.append(edges_result)

    db.execute = AsyncMock(side_effect=side_effects)
    db.commit = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_run_automation_delegates_to_run_graph_with_resolved_root():
    """Happy dispatch: an explicit trigger_step_id resolves the root,
    the structural check passes (edges exist), and run_automation delegates to
    run_graph passing the automation, the INSTANCE, and the
    resolved root plus trigger/extra_context unchanged. This is now the
    ENTIRE job of run_automation — the actual
    execution behaviour is covered by test_graph_runner.py."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    trigger_step = _make_trigger_step()
    action_step = _make_action_step()
    db = _make_dispatch_db(automation, [trigger_step, action_step], edges_exist=True)

    calls: list[tuple] = []

    async def fake_run_graph(
        db_arg, automation_arg, instance_arg, root_arg, *, trigger, extra_context
    ):
        calls.append((db_arg, automation_arg, instance_arg, root_arg, trigger, extra_context))

    with patch(f"{_GRAPH_RUNNER}.run_graph", side_effect=fake_run_graph):
        await run_automation(
            db,
            automation,
            instance,
            trigger=AutomationTrigger.SCHEDULED,
            extra_context={"webhook_payload": "{}"},
            trigger_step_id=trigger_step.id,
        )

    assert len(calls) == 1, "run_graph must be called exactly once"
    db_arg, automation_arg, instance_arg, root_arg, trigger, extra_context = calls[0]
    assert db_arg is db
    assert automation_arg is automation
    assert instance_arg is instance
    assert root_arg is trigger_step, "run_graph must receive the RESOLVED root, not any step"
    assert trigger == AutomationTrigger.SCHEDULED
    assert extra_context == {"webhook_payload": "{}"}


@pytest.mark.asyncio
async def test_run_automation_implicit_single_trigger_root():
    """No trigger_step_id (the manual 'Run now' shape) + exactly one trigger
    step ⇒ resolved implicitly and passed to run_graph."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    trigger_step = _make_trigger_step()
    action_step = _make_action_step()
    db = _make_dispatch_db(automation, [trigger_step, action_step], edges_exist=True)

    calls: list = []

    async def fake_run_graph(db_arg, automation_arg, instance_arg, root_arg, **kwargs):
        calls.append(root_arg)

    with patch(f"{_GRAPH_RUNNER}.run_graph", side_effect=fake_run_graph):
        await run_automation(db, automation, instance, trigger=AutomationTrigger.MANUAL)

    assert calls == [trigger_step]


@pytest.mark.asyncio
async def test_run_automation_ambiguous_multi_trigger_marks_error_without_running():
    """>1 trigger step + no explicit trigger_step_id: run_automation's own
    resolution raises (defensive backstop only — the manual 'Run now' HTTP
    endpoint pre-checks this SAME condition and replies 400 before ever
    calling start_manual_run, so this path is unreachable in production;
    see run_automation_now's docstring). Marks status='error' with the
    sanitized generic message (a resolution failure carries no
    pre-composed friendly string), and run_graph is never called."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    t1 = _make_trigger_step()
    t2 = _make_trigger_step()
    db = _make_dispatch_db(automation, [t1, t2], edges_exist=None)

    with patch(f"{_GRAPH_RUNNER}.run_graph", AsyncMock()) as mock_run_graph:
        await run_automation(db, automation, instance)

    mock_run_graph.assert_not_awaited()
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE


@pytest.mark.asyncio
async def test_run_automation_explicit_trigger_step_id_not_found_marks_error():
    """A trigger_step_id that doesn't resolve to a real trigger step of this
    automation (stale/foreign id) is also a resolution failure — defensive,
    should not be reachable via any real caller today."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    action_step = _make_action_step()
    db = _make_dispatch_db(automation, [action_step], edges_exist=None)

    with patch(f"{_GRAPH_RUNNER}.run_graph", AsyncMock()) as mock_run_graph:
        await run_automation(db, automation, instance, trigger_step_id=uuid4())

    mock_run_graph.assert_not_awaited()
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE


@pytest.mark.asyncio
async def test_run_automation_no_edges_marks_error_without_running():
    """Real non-trigger steps but ZERO edges → structurally unrunnable:
    status='error' with an EXPLANATORY message (a config
    problem the owner can see and act on — unlike the sanitized generic
    string used for resolution/unknown failures), and run_graph is never
    called."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    trigger_step = _make_trigger_step()
    action_step = _make_action_step()
    db = _make_dispatch_db(automation, [trigger_step, action_step], edges_exist=False)

    with patch(f"{_GRAPH_RUNNER}.run_graph", AsyncMock()) as mock_run_graph:
        await run_automation(db, automation, instance, trigger_step_id=trigger_step.id)

    mock_run_graph.assert_not_awaited()
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error is not None
    assert "no connected steps" in instance.last_error.lower()
    assert instance.last_error != AUTOMATION_GENERIC_ERROR_MESSAGE, (
        "the failure is a config problem, not a secret-bearing exception — "
        "it gets its own explanatory message, not the generic sanitized one"
    )


@pytest.mark.asyncio
async def test_run_automation_only_trigger_step_marks_error_without_running():
    """An automation consisting of ONLY a trigger step (no non-trigger steps
    at all) is treated the same as the zero-edges case. The edges query is never
    even reached — there is nothing for it to check."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    trigger_step = _make_trigger_step()
    db = _make_dispatch_db(automation, [trigger_step], edges_exist=None)

    with patch(f"{_GRAPH_RUNNER}.run_graph", AsyncMock()) as mock_run_graph:
        await run_automation(db, automation, instance, trigger_step_id=trigger_step.id)

    mock_run_graph.assert_not_awaited()
    assert instance.status == AutomationStatus.ERROR
    assert "no connected steps" in (instance.last_error or "").lower()


@pytest.mark.asyncio
async def test_run_automation_owner_not_found_marks_error_without_querying_steps():
    """Pre-existing behaviour, unchanged by this change: a non-existent owner
    short-circuits before ever loading steps or calling run_graph."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)  # owner lookup fails
    db.commit = AsyncMock()

    with patch(f"{_GRAPH_RUNNER}.run_graph", AsyncMock()) as mock_run_graph:
        await run_automation(db, automation, instance)

    mock_run_graph.assert_not_awaited()
    db.execute.assert_not_called()
    assert instance.status == AutomationStatus.ERROR
    assert instance.last_error == AUTOMATION_GENERIC_ERROR_MESSAGE


@pytest.mark.asyncio
async def test_run_automation_inactive_owner_runs_nothing_and_leaves_instance_unchanged():
    """An automation runs only while its owner is active: the pre-flight returns before
    loading steps or calling run_graph, and writes nothing to the instance."""
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    status_before, error_before = instance.status, instance.last_error
    db = AsyncMock()
    db.get = AsyncMock(return_value=_FakeUser(id=automation.user_id, active=False))
    db.commit = AsyncMock()

    with patch(f"{_GRAPH_RUNNER}.run_graph", AsyncMock()) as mock_run_graph:
        await run_automation(db, automation, instance)

    mock_run_graph.assert_not_awaited()
    db.execute.assert_not_called()
    db.commit.assert_not_awaited()
    assert (instance.status, instance.last_error) == (status_before, error_before)


# ===========================================================================
# 3. _deliver_webhook — outbound delivery mechanics (unchanged by the engine
# swap; its one live caller today is graph_runner._default_step_executor).
# ===========================================================================


@pytest.mark.asyncio
async def test_deliver_webhook_sends_signed_post_with_result_payload():
    """Loads the automation_delivery_webhooks row (resolved by step_id), decrypts its
    secret,
    and calls send_delivery_webhook with the row's
    target_url/auth_type/signature_header + a payload carrying the result."""
    from backend.automations.runner import _deliver_webhook

    automation = _FakeAutomation()
    step_id = uuid4()
    fake_row = _FakeDeliveryWebhookRow(
        automation_id=automation.id,
        step_id=step_id,
        target_url="https://example.com/hook",
        auth_type="token",
        encrypted_secret=b"ciphertext",
        signature_header=None,
    )
    db = AsyncMock()
    db.begin_nested = MagicMock(side_effect=_nested_txn)
    result_mock = MagicMock()
    result_mock.scalar_one_or_none.return_value = fake_row
    db.execute = AsyncMock(return_value=result_mock)

    fake_conv = _FakeConversation(user_id=automation.user_id)
    send_calls: list[dict] = []

    async def fake_send(**kwargs):
        send_calls.append(kwargs)

    async def fake_decrypt(db, encrypted_secret):
        assert encrypted_secret == b"ciphertext"
        return "plaintext-secret"

    run_id = uuid4()
    with (
        patch(f"{_RUNNER}.send_delivery_webhook", side_effect=fake_send),
        patch(f"{_RUNNER}.decrypt_delivery_secret", side_effect=fake_decrypt),
    ):
        await _deliver_webhook(
            db,
            automation,
            fake_conv,
            "Today's digest.",
            instance_id=uuid4(),
            step_id=step_id,
            automation_run_id=run_id,
        )

    # Resolved on the FIRST (primary, (instance, step)-keyed)
    # query — neither older fallback must have been queried at all.
    assert db.execute.await_count == 1
    assert len(send_calls) == 1, "send_delivery_webhook must be called exactly once"
    call = send_calls[0]
    assert call["target_url"] == "https://example.com/hook"
    assert call["auth_type"] == "token"
    assert call["secret"] == "plaintext-secret"
    assert call["signature_header"] is None
    assert call["payload"]["result"] == "Today's digest."
    assert call["payload"]["automation_id"] == str(automation.id)
    assert call["payload"]["run_id"] == str(run_id)


@pytest.mark.asyncio
async def test_deliver_webhook_failure_appends_monitoring_note_never_raises():
    """send_delivery_webhook raising DeliveryWebhookError must NOT propagate
    — it's caught, logged, and a short failure note is appended to the
    passed-in (monitoring) conversation instead."""
    from backend.automations.runner import _deliver_webhook

    automation = _FakeAutomation()
    step_id = uuid4()
    fake_row = _FakeDeliveryWebhookRow(
        automation_id=automation.id,
        step_id=step_id,
        auth_type="hmac",
        signature_header="X-CollHive-Signature",
    )
    db = AsyncMock()
    db.begin_nested = MagicMock(side_effect=_nested_txn)
    result_mock = MagicMock()
    result_mock.scalar_one_or_none.return_value = fake_row
    db.execute = AsyncMock(return_value=result_mock)

    fake_conv = _FakeConversation(user_id=automation.user_id)

    async def fake_send(**kwargs):
        raise DeliveryWebhookError("POST to delivery target URL failed: connection refused")

    async def fake_decrypt(db, encrypted_secret):
        return "plaintext-secret"

    delivered: list[str] = []

    async def fake_deliver_message(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with (
        patch(f"{_RUNNER}.send_delivery_webhook", side_effect=fake_send),
        patch(f"{_RUNNER}.decrypt_delivery_secret", side_effect=fake_decrypt),
        patch(f"{_RUNNER}._deliver_message", side_effect=fake_deliver_message),
    ):
        # Must complete without raising — a delivery failure is swallowed.
        await _deliver_webhook(
            db,
            automation,
            fake_conv,
            "Today's digest.",
            instance_id=uuid4(),
            step_id=step_id,
            automation_run_id=uuid4(),
        )

    assert len(delivered) == 1
    assert "could not be sent" in delivered[0].lower()


@pytest.mark.asyncio
async def test_deliver_webhook_missing_row_skips_gracefully():
    """No automation_delivery_webhooks row for the step OR the automation (a
    data integrity edge case) → logged + skipped, never a crash. Both the
    primary (instance, step) and the legacy fallback (automation_id,
    step_id IS NULL) queries come back empty."""
    from backend.automations.runner import _deliver_webhook

    automation = _FakeAutomation()
    db = AsyncMock()
    db.begin_nested = MagicMock(side_effect=_nested_txn)
    result_mock = MagicMock()
    result_mock.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result_mock)
    fake_conv = _FakeConversation(user_id=automation.user_id)

    with patch(f"{_RUNNER}.send_delivery_webhook", AsyncMock()) as mock_send:
        await _deliver_webhook(
            db,
            automation,
            fake_conv,
            "Today's digest.",
            instance_id=uuid4(),
            step_id=uuid4(),
            automation_run_id=uuid4(),
        )

    # Both remaining tiers were attempted (the middle,
    # step_id-only tier was removed — see runner.py's own docstring — leaving
    # the (instance, step)-keyed primary and the legacy
    # automation_id fallback).
    assert db.execute.await_count == 2
    mock_send.assert_not_called()


@pytest.mark.asyncio
async def test_deliver_webhook_legacy_fallback_used_when_step_id_row_missing(caplog):
    """A row that predates the step re-key (step_id IS NULL)
    is still found via the automation_id fallback, and a WARN is logged
    (migration 0076 backfilled step_id for every pre-existing row, so this
    path firing against a migrated deployment is notable)."""
    from backend.automations.runner import _deliver_webhook

    automation = _FakeAutomation()
    legacy_row = _FakeDeliveryWebhookRow(
        automation_id=automation.id,
        step_id=None,
        target_url="https://example.com/legacy-hook",
        auth_type="token",
        encrypted_secret=b"ciphertext",
        signature_header=None,
    )

    # First db.execute ((instance, step)-keyed primary) ->
    # no match (this row predates the step re-key entirely, step_id is
    # NULL). Second (legacy fallback, automation_id + step_id IS NULL) ->
    # the legacy row. The middle, legacy step_id-only tier was removed in
    # (migration 0095 — see runner.py's own docstring), so there are
    # only two tiers to exercise now.
    instance_primary_result = MagicMock()
    instance_primary_result.scalar_one_or_none.return_value = None
    fallback_result = MagicMock()
    fallback_result.scalar_one_or_none.return_value = legacy_row
    db = AsyncMock()
    db.begin_nested = MagicMock(side_effect=_nested_txn)
    db.execute = AsyncMock(side_effect=[instance_primary_result, fallback_result])

    fake_conv = _FakeConversation(user_id=automation.user_id)
    send_calls: list[dict] = []

    async def fake_send(**kwargs):
        send_calls.append(kwargs)

    async def fake_decrypt(db, encrypted_secret):
        return "plaintext-secret"

    with (
        patch(f"{_RUNNER}.send_delivery_webhook", side_effect=fake_send),
        patch(f"{_RUNNER}.decrypt_delivery_secret", side_effect=fake_decrypt),
        caplog.at_level(logging.WARNING, logger="backend.automations.runner"),
    ):
        await _deliver_webhook(
            db,
            automation,
            fake_conv,
            "Today's digest.",
            instance_id=uuid4(),
            step_id=uuid4(),
            automation_run_id=uuid4(),
        )

    assert db.execute.await_count == 2
    assert len(send_calls) == 1
    assert send_calls[0]["target_url"] == "https://example.com/legacy-hook"
    assert any("legacy automation_id fallback" in record.message for record in caplog.records), (
        "the legacy-fallback path must log a WARN so a surviving pre-migration row is discoverable"
    )


@pytest.mark.asyncio
async def test_deliver_webhook_lookup_exception_skips_with_warn_never_raises():
    """The resolution query sits INSIDE the
    'never crash the run' boundary — a lookup surprise (e.g. a stray
    MultipleResultsFound) must degrade to the same WARN-and-notify behaviour
    as a network failure, never propagate out of _deliver_webhook."""
    from sqlalchemy.exc import MultipleResultsFound

    from backend.automations.runner import _deliver_webhook

    automation = _FakeAutomation()
    db = AsyncMock()
    db.begin_nested = MagicMock(side_effect=_nested_txn)
    db.execute = AsyncMock(side_effect=MultipleResultsFound("multiple rows matched"))

    fake_conv = _FakeConversation(user_id=automation.user_id)
    delivered: list[str] = []

    async def fake_deliver_message(db, conversation, content, *, automation_run_id):
        delivered.append(content)

    with (
        patch(f"{_RUNNER}.send_delivery_webhook", AsyncMock()) as mock_send,
        patch(f"{_RUNNER}._deliver_message", side_effect=fake_deliver_message),
    ):
        # Must complete without raising.
        await _deliver_webhook(
            db,
            automation,
            fake_conv,
            "Today's digest.",
            instance_id=uuid4(),
            step_id=uuid4(),
            automation_run_id=uuid4(),
        )

    mock_send.assert_not_called()
    assert len(delivered) == 1
    assert "could not be sent" in delivered[0].lower()


# ===========================================================================
# 4. Scheduler: only due+active+enabled rows are claimed
# ===========================================================================


@pytest.mark.asyncio
async def test_scheduler_skips_not_yet_due():
    """Automations with next_run_at in the future are not claimed."""
    from backend.automations.scheduler import _claim_and_run_batch

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = []  # No due automations
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock

    db = AsyncMock()
    db.execute.return_value = result_mock
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.rollback = AsyncMock()

    called_run = []

    async def fake_run(db, automation, **kwargs):
        called_run.append(automation)

    @asynccontextmanager
    async def fake_factory():
        yield db

    with patch(f"{_RUNNER.rsplit('.', 1)[0]}.scheduler.run_automation", side_effect=fake_run):
        await _claim_and_run_batch(db_factory=fake_factory)

    assert len(called_run) == 0, "No automations should be run when none are due"


# ---------------------------------------------------------------------------
# Scheduler claim grain: TRIGGER STEPS, each rooted on
# itself via trigger_step_id.
# ---------------------------------------------------------------------------

_SCHEDULER = f"{_RUNNER.rsplit('.', 1)[0]}.scheduler"


@pytest.mark.asyncio
async def test_scheduler_claims_due_trigger_step_and_runs_owning_automation():
    """The scheduler claims a due TRIGGER STEP, resolves its owning
    automation, and calls run_automation with trigger_step_id=<that step's
    id> (2 — the DAG executor roots the run there). On
    success it recomputes the STEP's next_run_at, not
    automation.next_run_at (which no longer exists on the ORM)."""
    from backend.automations.scheduler import _claim_and_run_batch

    automation = _FakeAutomation(status=AutomationStatus.ACTIVE, enabled=True)
    trigger_block = _FakeTriggerBlock(caps={"poll_interval_seconds": 60})
    due_step = _FakeStep(
        automation_id=automation.id,
        role=StepRole.TRIGGER,
        params={"interval_seconds": 3600},
        block=trigger_block,
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    due_instance_step = _due_instance_step_for(automation, due_step)

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [due_instance_step]
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock

    db = AsyncMock()
    db.execute.return_value = result_mock
    db.get = AsyncMock(return_value=automation)
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()

    called_run: list[tuple] = []

    async def fake_run(db, auto, inst, *, trigger, trigger_step_id=None):
        called_run.append((auto, inst, trigger, trigger_step_id))
        auto.last_run_at = datetime.now(UTC)
        inst.last_run_at = datetime.now(UTC)
        # status stays AutomationStatus.ACTIVE (the default) — a normal
        # successful run, so the scheduler recomputes the step's next_run_at.

    @asynccontextmanager
    async def fake_factory():
        yield db

    with (
        patch(f"{_SCHEDULER}.run_automation", side_effect=fake_run),
        patch(f"{_SCHEDULER}.try_acquire_run_lock", AsyncMock(return_value=True)),
        patch(f"{_SCHEDULER}.release_run_lock", AsyncMock()) as mock_release,
    ):
        await _claim_and_run_batch(db_factory=fake_factory)

    assert len(called_run) == 1, "the owning automation must be run exactly once"
    ran_automation, ran_instance, ran_trigger, ran_trigger_step_id = called_run[0]
    assert ran_automation is automation
    assert ran_instance is due_instance_step.instance
    assert ran_trigger == AutomationTrigger.SCHEDULED
    assert ran_trigger_step_id == due_step.id, (
        "the scheduler must root the run on the SPECIFIC trigger step it claimed "
        "— not leave the DAG executor to guess"
    )
    assert due_instance_step.next_run_at is not None, (
        "the trigger INSTANCE step's next_run_at (the only copy of this "
        "cursor since migration 0094) must be recomputed on "
        "a successful run"
    )
    mock_release.assert_awaited_once()


@pytest.mark.asyncio
async def test_scheduler_contention_pushes_trigger_step_next_run_at_forward():
    """At STEP grain, a plain 'lock held, skip' would spin
    on the SAME due trigger step every tick. Instead, when the per-automation
    advisory lock is already held (e.g. a manual 'Run now' in flight), the
    scheduler pushes the skipped step's next_run_at forward by one poll
    interval — never left due, never run twice, never spun on."""
    from backend.automations.scheduler import _claim_and_run_batch

    automation = _FakeAutomation(status=AutomationStatus.ACTIVE, enabled=True)
    due_step = _FakeStep(
        automation_id=automation.id,
        role=StepRole.TRIGGER,
        params={"interval_seconds": 3600},
        block=_FakeTriggerBlock(),
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    due_instance_step = _due_instance_step_for(automation, due_step)

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [due_instance_step]
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock

    db = AsyncMock()
    db.execute.return_value = result_mock
    db.get = AsyncMock(return_value=automation)
    db.commit = AsyncMock()

    called_run: list = []

    async def fake_run(db, auto, inst, *, trigger, trigger_step_id=None):
        called_run.append(auto)

    @asynccontextmanager
    async def fake_factory():
        yield db

    before = datetime.now(UTC)
    with (
        patch(f"{_SCHEDULER}.run_automation", side_effect=fake_run),
        patch(f"{_SCHEDULER}.try_acquire_run_lock", AsyncMock(return_value=False)),
        patch(f"{_SCHEDULER}.release_run_lock", AsyncMock()) as mock_release,
    ):
        await _claim_and_run_batch(db_factory=fake_factory)

    assert len(called_run) == 0, (
        "a contended automation must not run — two runs racing is exactly what "
        "the advisory lock exists to prevent"
    )
    assert due_instance_step.next_run_at is not None and due_instance_step.next_run_at > before, (
        "the skipped trigger INSTANCE step's next_run_at must be pushed "
        "forward into the future, not left due (which would spin every "
        "tick) and not cleared — the ONLY copy of this cursor since "
        "migration 0094"
    )
    mock_release.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduler_contention_push_uses_live_clock_not_stale_batch_start_time():
    """Regression: the lock-contention push must be computed from the CURRENT
    wall-clock time at the push site, not the `now` snapshot captured once
    before the claim loop started.

    With a batch of LLM-driven runs, elapsed processing time routinely
    exceeds one poll interval before the tail of the batch is reached. If the
    push were still computed from the stale pre-loop snapshot, a contended
    step near the end of the batch would be pushed to an already-elapsed
    timestamp — staying due and getting re-claimed next tick, which is
    precisely the spin the module promises never happens.

    This test claims two due trigger steps in one batch: the first runs
    successfully but slowly (simulating an LLM-driven run that outlasts the
    poll interval); the second is lock-contended. After the batch completes,
    the contended step's next_run_at must be strictly in the future relative
    to real wall-clock — which only holds if the push used a fresh
    ``datetime.now(UTC)`` call taken after the slow run finished.
    """
    from backend.automations.scheduler import _claim_and_run_batch

    automation1 = _FakeAutomation(status=AutomationStatus.ACTIVE, enabled=True)
    automation2 = _FakeAutomation(status=AutomationStatus.ACTIVE, enabled=True)

    slow_step = _FakeStep(
        automation_id=automation1.id,
        role=StepRole.TRIGGER,
        params={"interval_seconds": 3600},
        block=_FakeTriggerBlock(),
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    contended_step = _FakeStep(
        automation_id=automation2.id,
        role=StepRole.TRIGGER,
        params={"interval_seconds": 3600},
        block=_FakeTriggerBlock(),
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    slow_instance_step = _due_instance_step_for(automation1, slow_step)
    contended_instance_step = _due_instance_step_for(automation2, contended_step)

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [slow_instance_step, contended_instance_step]
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock

    automations_by_id = {automation1.id: automation1, automation2.id: automation2}

    async def fake_get(model_cls, pk, **_kwargs):
        return automations_by_id.get(pk)

    db = AsyncMock()
    db.execute.return_value = result_mock
    db.get = AsyncMock(side_effect=fake_get)
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()

    poll_interval_seconds = 1
    slow_run_seconds = 1.3  # outlasts the poll interval, ahead of the contended step

    async def fake_run(db, auto, inst, *, trigger, trigger_step_id=None):
        import asyncio

        await asyncio.sleep(slow_run_seconds)
        auto.last_run_at = datetime.now(UTC)
        inst.last_run_at = datetime.now(UTC)

    @asynccontextmanager
    async def fake_factory():
        yield db

    with (
        patch(f"{_SCHEDULER}.run_automation", side_effect=fake_run),
        patch(f"{_SCHEDULER}._scheduler_interval", return_value=poll_interval_seconds),
        patch(f"{_SCHEDULER}.try_acquire_run_lock", AsyncMock(side_effect=[True, False])),
        patch(f"{_SCHEDULER}.release_run_lock", AsyncMock()),
    ):
        await _claim_and_run_batch(db_factory=fake_factory)

    after_batch = datetime.now(UTC)
    assert contended_instance_step.next_run_at is not None
    assert contended_instance_step.next_run_at > after_batch, (
        "the contended INSTANCE step's next_run_at must be pushed from the "
        "CURRENT wall-clock time at the push site, not a stale pre-batch "
        "snapshot — "
        f"got {contended_instance_step.next_run_at.isoformat()} vs wall-clock "
        f"{after_batch.isoformat()} after a {slow_run_seconds}s run outlasted "
        f"the {poll_interval_seconds}s poll interval"
    )


@pytest.mark.asyncio
async def test_scheduler_warns_on_multiple_due_triggers_same_automation(caplog):
    """Defensive observability: if a claimed batch ever
    contains more than one due TRIGGER step for the SAME automation, the
    scheduler must WARN naming the automation and the step count. Each due step correctly roots its
    own independent subgraph
    run — this WARN is no longer flagging a limitation, just
    surfacing an unusual (and, until the composer allows multi-trigger authoring,
    unreachable) shape."""
    from backend.automations.scheduler import _claim_and_run_batch

    automation = _FakeAutomation(status=AutomationStatus.ACTIVE, enabled=True)
    trigger_block = _FakeTriggerBlock()
    step_a = _FakeStep(
        automation_id=automation.id,
        role=StepRole.TRIGGER,
        params={"interval_seconds": 3600},
        block=trigger_block,
        next_run_at=datetime.now(UTC) - timedelta(minutes=2),
    )
    step_b = _FakeStep(
        automation_id=automation.id,
        role=StepRole.TRIGGER,
        params={"interval_seconds": 3600},
        block=trigger_block,
        next_run_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    instance = _instance_for(automation)
    instance_step_a = _FakeInstanceStep(
        instance_id=instance.id, step_id=step_a.id, instance=instance, step=step_a
    )
    instance_step_b = _FakeInstanceStep(
        instance_id=instance.id, step_id=step_b.id, instance=instance, step=step_b
    )

    scalars_mock = MagicMock()
    scalars_mock.all.return_value = [instance_step_a, instance_step_b]
    result_mock = MagicMock()
    result_mock.scalars.return_value = scalars_mock

    db = AsyncMock()
    db.execute.return_value = result_mock
    db.get = AsyncMock(return_value=automation)
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()

    async def fake_run(db, auto, inst, *, trigger, trigger_step_id=None):
        auto.last_run_at = datetime.now(UTC)
        inst.last_run_at = datetime.now(UTC)

    @asynccontextmanager
    async def fake_factory():
        yield db

    with (
        patch(f"{_SCHEDULER}.run_automation", side_effect=fake_run),
        patch(f"{_SCHEDULER}.try_acquire_run_lock", AsyncMock(return_value=True)),
        patch(f"{_SCHEDULER}.release_run_lock", AsyncMock()),
        caplog.at_level(logging.WARNING, logger="backend.automations.scheduler"),
    ):
        await _claim_and_run_batch(db_factory=fake_factory)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(str(instance.id) in msg and "2" in msg for msg in warnings), (
        "expected a WARNING naming the INSTANCE (the "
        "scheduler now groups by instance, not the blueprint automation) "
        f"and the due-trigger-step count when a batch has >1 due trigger "
        f"for one instance; got: {warnings}"
    )


# ---------------------------------------------------------------------------
# next_run_at recompute: interval_seconds with floor enforcement (cron: test_cron_schedule.py)
# ---------------------------------------------------------------------------


def test_compute_next_run_at_interval():
    """interval_seconds param is respected, floor is enforced."""
    from backend.constants import AUTOMATION_MIN_POLL_INTERVAL_SECONDS

    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    # Normal interval above floor.
    result = _compute_next_run_at(
        trigger_params={"interval_seconds": 3600},
        caps={},
        from_time=now,
    )
    assert result == now + timedelta(seconds=3600)

    # Interval below the global floor → floor is applied.
    result = _compute_next_run_at(
        trigger_params={"interval_seconds": 1},  # 1s is below the 60s floor
        caps={},
        from_time=now,
    )
    assert result == now + timedelta(seconds=AUTOMATION_MIN_POLL_INTERVAL_SECONDS)

    # Block-level cap raises the floor further.
    result = _compute_next_run_at(
        trigger_params={"interval_seconds": 100},
        caps={"poll_interval_seconds": 300},
        from_time=now,
    )
    assert result == now + timedelta(seconds=300)


def test_compute_next_run_at_event_driven_without_schedule_key():
    now = datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
    assert _compute_next_run_at(trigger_params={}, caps={}, from_time=now) is None


# ---------------------------------------------------------------------------
# _resolve_delivery_conversation — conversation_mode logic
# (re-keyed onto the delivery STEP), hermetic (no DB).
# Unchanged by the engine swap. The real end-to-end wiring (distinct
# conversations actually persisted, a delivery step's delivery_conversation_id
# actually reused across runs) is covered by
# backend/tests/integration/test_automation_manual_run.py.
# ---------------------------------------------------------------------------


async def _fake_create_conversation_factory():
    """Returns (fake_create_conversation, created) — a create_conversation
    stand-in that mints a fresh _FakeConversation per call and records them."""
    created: list[_FakeConversation] = []

    async def fake_create_conversation(db, user_id, *, title=None):
        conv = _FakeConversation(user_id=user_id)
        created.append(conv)
        return conv

    return fake_create_conversation, created


@pytest.mark.asyncio
async def test_resolve_delivery_conversation_missing_mode_defaults_to_per_run():
    """No conversation_mode in config (e.g. the pre-existing seeded 'Chat
    Delivery' block, config={}) → per_run: a NEW conversation every call, and
    no instance-step delivery_conversation_id is ever touched (there is
    none to pass — per_run mode needs no stored thread at all)."""
    from backend.automations.runner import _resolve_delivery_conversation

    automation = _FakeAutomation()
    instance = _instance_for(automation)
    step = _make_chat_delivery_step({})
    fake_create_conversation, created = await _fake_create_conversation_factory()

    db = AsyncMock()
    db.commit = AsyncMock()

    with (
        patch(f"{_RUNNER}.create_conversation", side_effect=fake_create_conversation),
        patch(f"{_RUNNER}._pin_delivery_persona", AsyncMock()),
    ):
        conv1 = await _resolve_delivery_conversation(db, instance, automation, step, None)
        conv2 = await _resolve_delivery_conversation(db, instance, automation, step, None)

    assert conv1 is not conv2, (
        "a missing conversation_mode must default to per_run — a NEW conversation each call"
    )
    assert len(created) == 2


@pytest.mark.asyncio
async def test_resolve_delivery_conversation_explicit_per_run_creates_new_each_call():
    """config.conversation_mode == 'per_run' explicitly: same as the default."""
    from backend.automations.runner import _resolve_delivery_conversation

    automation = _FakeAutomation()
    instance = _instance_for(automation)
    step = _make_chat_delivery_step({"conversation_mode": "per_run"})
    fake_create_conversation, created = await _fake_create_conversation_factory()

    db = AsyncMock()
    db.commit = AsyncMock()

    with (
        patch(f"{_RUNNER}.create_conversation", side_effect=fake_create_conversation),
        patch(f"{_RUNNER}._pin_delivery_persona", AsyncMock()),
    ):
        conv1 = await _resolve_delivery_conversation(db, instance, automation, step, None)
        conv2 = await _resolve_delivery_conversation(db, instance, automation, step, None)

    assert conv1 is not conv2
    assert len(created) == 2


@pytest.mark.asyncio
async def test_resolve_delivery_conversation_single_mode_reuses_across_calls():
    """config.conversation_mode == 'single': get-or-create the delivery
    step's delivery_conversation_id, then reuse it on every subsequent call —
    create_conversation is invoked exactly ONCE."""
    from backend.automations.runner import _resolve_delivery_conversation

    automation = _FakeAutomation()
    instance = _instance_for(automation)
    step = _make_chat_delivery_step({"conversation_mode": "single"})
    instance_step = SimpleNamespace(delivery_conversation_id=None)
    fake_create_conversation, created = await _fake_create_conversation_factory()

    db = AsyncMock()
    db.commit = AsyncMock()
    db.get = AsyncMock(return_value=None)  # delivery_conversation_id starts unset

    with (
        patch(f"{_RUNNER}.create_conversation", side_effect=fake_create_conversation),
        patch(f"{_RUNNER}._pin_delivery_persona", AsyncMock()),
    ):
        conv1 = await _resolve_delivery_conversation(db, instance, automation, step, instance_step)
        assert instance_step.delivery_conversation_id == conv1.id, (
            "single mode must set the INSTANCE step's delivery_conversation_id "
            "(the ONLY copy of this state since migration 0094) "
            "on first use"
        )

        # Second call: the conversation now "exists" — db.get resolves it,
        # so create_conversation must NOT be invoked again.
        db.get = AsyncMock(return_value=conv1)
        conv2 = await _resolve_delivery_conversation(db, instance, automation, step, instance_step)

    assert conv1 is conv2, "single mode must reuse the SAME delivery conversation"
    assert len(created) == 1, "create_conversation must be called exactly once for single mode"


@pytest.mark.asyncio
async def test_resolve_delivery_conversation_single_mode_recreates_if_deleted():
    """single mode: if the stored delivery_conversation_id no longer resolves
    (owner deleted it / reaped — ON DELETE SET NULL leaves the id stale until
    the next read in this in-memory fake), a fresh conversation is created
    and re-pointed, mirroring _get_or_create_conversation's own recreate
    behavior."""
    from backend.automations.runner import _resolve_delivery_conversation

    stale_id = uuid4()
    automation = _FakeAutomation()
    instance = _instance_for(automation)
    step = _make_chat_delivery_step({"conversation_mode": "single"})
    instance_step = SimpleNamespace(delivery_conversation_id=stale_id)
    fake_create_conversation, created = await _fake_create_conversation_factory()

    db = AsyncMock()
    db.commit = AsyncMock()
    db.get = AsyncMock(return_value=None)  # the stale id no longer resolves

    with (
        patch(f"{_RUNNER}.create_conversation", side_effect=fake_create_conversation),
        patch(f"{_RUNNER}._pin_delivery_persona", AsyncMock()),
    ):
        conv = await _resolve_delivery_conversation(db, instance, automation, step, instance_step)

    assert len(created) == 1
    assert instance_step.delivery_conversation_id == conv.id
    assert instance_step.delivery_conversation_id != stale_id


# ---------------------------------------------------------------------------
# _render_prompt substitutes params safely (unchanged by the engine swap)
# ---------------------------------------------------------------------------


def test_render_prompt_safe_substitution():
    """_render_prompt substitutes known params and leaves unknown ones verbatim."""
    result = _render_prompt("Hello {name}, today is {date}.", {"name": "Alice"})
    assert "Alice" in result
    assert "{date}" in result, "Unknown placeholder must be left verbatim, not error"

    # No params → template returned as-is.
    template = "Summarise my emails from {sender}."
    result = _render_prompt(template, {})
    assert result == template
