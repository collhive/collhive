"""Unit tests for the manual "Run now" trigger.

Hermetic — no live database, no live LLM. Covers:

1. backend.services._automations_lock — the advisory-lock SQL helpers, mocked at the
   AsyncSession level (the real Postgres round trip is covered by the
   integration tests in backend/tests/integration/test_automation_manual_run.py).
2. backend.automations.manual_run — the orchestration: acquire → schedule a
   background task → run_automation(trigger=MANUAL) → release → close, and
   the 409-equivalent (lock already held) short-circuit.

run_automation's own behaviour under trigger=MANUAL (ceiling, audit tagging,
error-status clearing) is covered in test_automation_runner.py, not here —
this file only tests manual_run.py's own orchestration logic.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from backend.automations import manual_run
from backend.db.constants import AutomationTrigger
from backend.services._automations_lock import (
    _advisory_lock_key,
    release_run_lock,
    try_acquire_run_lock,
)
from backend.tests.fixtures.caplog_records import own_records

_LOCKING = "backend.services._automations_lock"
_MANUAL = "backend.automations.manual_run"


# ---------------------------------------------------------------------------
# backend.services._automations_lock (moved from backend.automations.locking)
# ---------------------------------------------------------------------------


def test_advisory_lock_key_is_deterministic_and_in_bigint_range():
    automation_id = uuid4()
    key_a = _advisory_lock_key(automation_id)
    key_b = _advisory_lock_key(automation_id)

    assert key_a == key_b, "the same automation id must always map to the same key"
    assert 0 <= key_a <= 0x7FFFFFFFFFFFFFFF, "key must fit a signed bigint"


def test_advisory_lock_key_differs_across_automations():
    keys = {_advisory_lock_key(uuid4()) for _ in range(50)}
    assert len(keys) == 50, "50 random UUIDs should not collide in practice"


@pytest.mark.asyncio
async def test_try_acquire_run_lock_true():
    automation_id = uuid4()
    db = AsyncMock()
    result_mock = MagicMock()
    result_mock.scalar.return_value = True
    db.execute = AsyncMock(return_value=result_mock)

    acquired = await try_acquire_run_lock(db, automation_id)

    assert acquired is True
    db.execute.assert_awaited_once()
    stmt, params = db.execute.call_args.args
    assert "pg_try_advisory_lock" in str(stmt)
    assert params == {"key": _advisory_lock_key(automation_id)}


@pytest.mark.asyncio
async def test_try_acquire_run_lock_false():
    db = AsyncMock()
    result_mock = MagicMock()
    result_mock.scalar.return_value = False
    db.execute = AsyncMock(return_value=result_mock)

    acquired = await try_acquire_run_lock(db, uuid4())

    assert acquired is False


@pytest.mark.asyncio
async def test_release_run_lock_issues_unlock():
    automation_id = uuid4()
    db = AsyncMock()
    result_mock = MagicMock()
    result_mock.scalar.return_value = True
    db.execute = AsyncMock(return_value=result_mock)

    await release_run_lock(db, automation_id)

    db.execute.assert_awaited_once()
    stmt, params = db.execute.call_args.args
    assert "pg_advisory_unlock" in str(stmt)
    assert params == {"key": _advisory_lock_key(automation_id)}


@pytest.mark.asyncio
async def test_release_run_lock_swallows_errors():
    """A failed unlock must never raise — callers rely on this from a finally block."""
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError("connection gone"))

    await release_run_lock(db, uuid4())  # must not raise


@pytest.mark.asyncio
async def test_release_run_lock_logs_error_when_unlock_returns_false(caplog):
    """pg_advisory_unlock returning False (this connection never
    held the lock — e.g. it stranded on an earlier connection mid-run) must
    be LOGGED AT ERROR, not silently ignored. This is the loud-failure fix:
    a stranded lock permanently blocks every future run of the automation,
    so this is the one place that failure can be made visible instead of
    only discovered as "this automation silently stopped running"."""
    automation_id = uuid4()
    db = AsyncMock()
    result_mock = MagicMock()
    result_mock.scalar.return_value = False
    db.execute = AsyncMock(return_value=result_mock)

    with caplog.at_level(logging.ERROR, logger="backend.services._automations_lock"):
        await release_run_lock(db, automation_id)  # must not raise

    error_records = [
        r
        for r in own_records(caplog, "backend.services._automations_lock")
        if r.levelno >= logging.ERROR
    ]
    assert len(error_records) == 1, f"expected exactly one ERROR log, got {caplog.records}"
    record = error_records[0]
    assert str(automation_id) in record.getMessage()
    assert str(_advisory_lock_key(automation_id)) in record.getMessage()


@pytest.mark.asyncio
async def test_release_run_lock_does_not_log_when_unlock_succeeds(caplog):
    """The normal case (this connection DID hold the lock) must stay quiet —
    no ERROR log when pg_advisory_unlock genuinely releases it."""
    db = AsyncMock()
    result_mock = MagicMock()
    result_mock.scalar.return_value = True
    db.execute = AsyncMock(return_value=result_mock)

    with caplog.at_level(logging.ERROR, logger="backend.services._automations_lock"):
        await release_run_lock(db, uuid4())

    assert not [
        r
        for r in own_records(caplog, "backend.services._automations_lock")
        if r.levelno >= logging.ERROR
    ]


# ---------------------------------------------------------------------------
# backend.automations.manual_run — orchestration
# ---------------------------------------------------------------------------


async def _drain(tasks: set[asyncio.Task]) -> None:
    pending = list(tasks)
    if pending:
        await asyncio.gather(*pending)


def _fake_instance():
    """``start_manual_run`` now resolves the
    automation's own instance BEFORE acquiring the lock (the lock is keyed
    on ``instance.id``, not the blueprint's — see that function's own
    docstring) — a bare object with an ``.id`` is all these orchestration
    tests need."""
    inst = MagicMock()
    inst.id = uuid4()
    return inst


@pytest.mark.asyncio
async def test_start_manual_run_returns_false_and_closes_when_lock_held():
    """Lock already held (a scheduled tick or another manual click) → False, no task."""
    db = AsyncMock()
    db.close = AsyncMock()
    factory = MagicMock(return_value=db)
    instance = _fake_instance()

    with (
        patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=instance)),
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=False)) as mock_try,
        patch(f"{_MANUAL}.run_automation", AsyncMock()) as mock_run,
    ):
        started = await manual_run.start_manual_run(uuid4(), session_factory=factory)

    assert started is False
    mock_try.assert_awaited_once_with(db, instance.id)
    db.close.assert_awaited_once()
    mock_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_manual_run_no_instance_raises_internal_state_error_and_closes():
    """No automation_instances row at all
    (should not happen once create_automation always creates one —
    data-integrity defensive) now raises InternalStateError — NOT the same
    False/409 signal "already running elsewhere" uses. A missing instance
    is permanent (retrying changes nothing); conflating it with a
    transient lock conflict misreported it forever as "try again shortly"
    (the "Run now" endpoint) or silently dropped it with no signal at all
    (the webhook receiver) — see backend/api/automations.py and
    backend/api/automation_webhooks.py for how each caller now handles the
    raise. `db` must still be closed even though the return path is now an
    exception, not a value."""
    from backend.services.errors import InternalStateError

    db = AsyncMock()
    db.close = AsyncMock()
    factory = MagicMock(return_value=db)

    with (
        patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=None)),
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock()) as mock_try,
        patch(f"{_MANUAL}.run_automation", AsyncMock()) as mock_run,
    ):
        with pytest.raises(InternalStateError):
            await manual_run.start_manual_run(uuid4(), session_factory=factory)

    mock_try.assert_not_awaited()
    mock_run.assert_not_awaited()
    db.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_manual_run_true_schedules_background_run_with_manual_trigger():
    """Lock acquired → True immediately; the background task runs with trigger=MANUAL."""
    automation_id = uuid4()
    fake_automation = MagicMock()
    db = AsyncMock()
    db.get = AsyncMock(return_value=fake_automation)
    db.close = AsyncMock()
    factory = MagicMock(return_value=db)
    instance = _fake_instance()

    run_calls: list[tuple] = []

    async def fake_run_automation(
        db_arg, automation_arg, instance_arg, *, trigger, extra_context=None, trigger_step_id=None
    ):
        run_calls.append((db_arg, automation_arg, instance_arg, trigger, trigger_step_id))

    with (
        patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=instance)),
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=True)) as mock_try,
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()) as mock_release,
        patch(f"{_MANUAL}.run_automation", side_effect=fake_run_automation),
    ):
        started = await manual_run.start_manual_run(automation_id, session_factory=factory)
        assert started is True, "must return True as soon as the lock is acquired"

        await _drain(manual_run._in_flight)

    mock_try.assert_awaited_once_with(db, instance.id)
    assert len(run_calls) == 1
    db_arg, automation_arg, instance_arg, trigger, trigger_step_id = run_calls[0]
    assert db_arg is db
    assert automation_arg is fake_automation
    assert instance_arg is instance
    assert trigger == AutomationTrigger.MANUAL
    assert trigger_step_id is None, (
        "a plain manual 'Run now' (no explicit trigger_step_id) must pass None through — "
        "run_automation resolves the root implicitly"
    )
    mock_release.assert_awaited_once_with(db, instance.id)
    db.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_manual_run_passes_through_webhook_trigger_and_extra_context():
    """start_manual_run's trigger/extra_context kwargs (used by the
    webhook endpoint) reach run_automation unchanged — the default stays
    MANUAL/None (asserted by the test above); a caller overriding both must
    see them threaded through. Also: the
    webhook endpoint's ``trigger_step_id`` (the trigger step its sidecar is
    keyed to) is threaded through the SAME way."""
    from backend.db.constants import AutomationTrigger as _AutomationTrigger

    automation_id = uuid4()
    fake_automation = MagicMock()
    db = AsyncMock()
    db.get = AsyncMock(return_value=fake_automation)
    db.close = AsyncMock()
    factory = MagicMock(return_value=db)
    instance = _fake_instance()

    run_calls: list[tuple] = []

    async def fake_run_automation(
        db_arg, automation_arg, instance_arg, *, trigger, extra_context=None, trigger_step_id=None
    ):
        run_calls.append(
            (db_arg, automation_arg, instance_arg, trigger, extra_context, trigger_step_id)
        )

    webhook_trigger_step_id = uuid4()

    with (
        patch(f"{_MANUAL}.load_instance_for_blueprint", AsyncMock(return_value=instance)),
        patch(f"{_MANUAL}.try_acquire_run_lock", AsyncMock(return_value=True)),
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()),
        patch(f"{_MANUAL}.run_automation", side_effect=fake_run_automation),
    ):
        started = await manual_run.start_manual_run(
            automation_id,
            session_factory=factory,
            trigger=_AutomationTrigger.WEBHOOK,
            extra_context={"webhook_payload": '{"a": 1}'},
            trigger_step_id=webhook_trigger_step_id,
        )
        assert started is True
        await _drain(manual_run._in_flight)

    assert len(run_calls) == 1
    _db_arg, _automation_arg, _instance_arg, trigger, extra_context, trigger_step_id = run_calls[0]
    assert trigger == _AutomationTrigger.WEBHOOK
    assert extra_context == {"webhook_payload": '{"a": 1}'}
    assert trigger_step_id == webhook_trigger_step_id


@pytest.mark.asyncio
async def test_execute_manual_run_missing_automation_still_releases_and_closes():
    """The automation vanished (deleted) between the check and the background task running."""
    automation_id = uuid4()
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    db.close = AsyncMock()
    instance = _fake_instance()

    with (
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()) as mock_release,
        patch(f"{_MANUAL}.run_automation", AsyncMock()) as mock_run,
    ):
        await manual_run._execute_manual_run(db, automation_id, instance, instance.id)

    mock_run.assert_not_awaited()
    mock_release.assert_awaited_once_with(db, instance.id)
    db.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_manual_run_never_raises_on_run_automation_failure():
    """A failure inside run_automation must not propagate — this runs detached, off any request."""
    automation_id = uuid4()
    fake_automation = MagicMock()
    db = AsyncMock()
    db.get = AsyncMock(return_value=fake_automation)
    db.close = AsyncMock()
    instance = _fake_instance()

    with (
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()) as mock_release,
        patch(f"{_MANUAL}.run_automation", AsyncMock(side_effect=RuntimeError("boom"))),
    ):
        await manual_run._execute_manual_run(
            db, automation_id, instance, instance.id
        )  # must not raise

    mock_release.assert_awaited_once_with(db, instance.id)
    db.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_execute_manual_run_still_closes_when_release_lock_raises():
    """Even if releasing the lock itself blows up, the session must still be closed."""
    automation_id = uuid4()
    fake_automation = MagicMock()
    db = AsyncMock()
    db.get = AsyncMock(return_value=fake_automation)
    db.close = AsyncMock()
    instance = _fake_instance()

    with (
        patch(f"{_MANUAL}.release_run_lock", AsyncMock(side_effect=RuntimeError("boom"))),
        patch(f"{_MANUAL}.run_automation", AsyncMock()),
    ):
        await manual_run._execute_manual_run(
            db, automation_id, instance, instance.id
        )  # must not raise

    db.close.assert_awaited_once()


# ---------------------------------------------------------------------------
# cancel_in_flight_runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_in_flight_runs_noop_when_nothing_in_flight():
    """Must not call asyncio.wait on an empty set (which raises) — a no-op,
    the overwhelmingly common shutdown case."""
    assert manual_run._in_flight == set()
    await manual_run.cancel_in_flight_runs()  # must not raise


@pytest.mark.asyncio
async def test_cancel_in_flight_runs_cancels_and_awaits_every_task():
    """A run blocked inside run_automation is cancelled, its own
    finally (release_run_lock + db.close) still runs, and
    cancel_in_flight_runs itself returns once every task has unwound —
    not merely requested cancellation of it."""
    automation_id = uuid4()
    fake_automation = MagicMock()
    db = AsyncMock()
    db.get = AsyncMock(return_value=fake_automation)
    db.close = AsyncMock()
    instance = _fake_instance()

    started = asyncio.Event()

    async def _blocking_run_automation(*_args, **_kwargs):
        started.set()
        await asyncio.sleep(3600)

    with (
        patch(f"{_MANUAL}.release_run_lock", AsyncMock()) as mock_release,
        patch(f"{_MANUAL}.run_automation", side_effect=_blocking_run_automation),
    ):
        task = asyncio.create_task(
            manual_run._execute_manual_run(db, automation_id, instance, instance.id)
        )
        manual_run._in_flight.add(task)
        task.add_done_callback(manual_run._in_flight.discard)

        await started.wait()
        assert manual_run._in_flight == {task}

        await manual_run.cancel_in_flight_runs()

        assert task.done()
        assert manual_run._in_flight == set(), (
            "cancel_in_flight_runs must not return until the task's own "
            "done-callback has removed it from _in_flight"
        )

    mock_release.assert_awaited_once_with(db, instance.id)
    db.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_in_flight_runs_logs_and_proceeds_on_timeout(caplog):
    """A run whose OWN cancellation handler hangs must not block shutdown
    forever — bounded by `timeout`, logged, left to finish (or not) on its
    own, mirroring backend/main.py lifespan's own bounded wait for its loop
    tasks."""
    never_finishes = asyncio.Event()

    async def _hangs_forever():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await never_finishes.wait()

    task = asyncio.create_task(_hangs_forever())
    manual_run._in_flight.add(task)
    task.add_done_callback(manual_run._in_flight.discard)
    await asyncio.sleep(0)  # let it actually start

    try:
        with caplog.at_level(logging.WARNING):
            await manual_run.cancel_in_flight_runs(timeout=0.2)
        assert any("did not finish cancelling" in r.getMessage() for r in caplog.records)
    finally:
        never_finishes.set()
        await task
