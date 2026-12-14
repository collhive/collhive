"""``backend/worker.py`` — the dedicated worker entrypoint.

Drives ``backend.worker._run(roles)`` directly (a plain ``ProcessRoles``
parameter, not the module-level ``_ROLES`` singleton `main()` reads at
import time — exactly so tests can exercise any role combination without
re-importing the module) and its real SIGTERM signal handler. Does NOT
exercise ``backend.worker.main()``/``_wait_for_database_ready()`` — those
are the process-entry glue this file's own module-level import already
implicitly covers (importing the module runs `_check_process_role()` +
`_size_scheduler_pool()` against the ambient test environment without
raising, which is itself a smoke check).
"""

from __future__ import annotations

import asyncio
import os
import signal
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

import backend.automations.manual_run as manual_run
import backend.db.session as db_session
import backend.services.housekeeping_leader as housekeeping_leader
import backend.worker as worker
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.process_role import ProcessRoles

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def default_engine(monkeypatch):
    """Point every engine `_run`'s own loops might resolve (the housekeeping
    leader lock's default engine) at THIS test's migrated database — same
    "patch where imported" reasoning as
    ``test_lifespan_shutdown_drain.py``'s own fixture of this name.
    """
    engine = create_async_engine(ASYNC_URL)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(housekeeping_leader, "_default_engine", engine)
    yield engine
    await engine.dispose()


async def _send_sigterm_soon() -> None:
    await asyncio.sleep(0.05)
    os.kill(os.getpid(), signal.SIGTERM)


# ---------------------------------------------------------------------------
# `_run` starts exactly its configured roles' loops
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_starts_only_housekeeping_when_configured(monkeypatch, default_engine):
    started = {"housekeeping": False, "scheduler": False}

    async def fake_housekeeping(ready=None):
        started["housekeeping"] = True
        if ready is not None:
            ready.set()
        await asyncio.Event().wait()

    async def fake_scheduler():
        started["scheduler"] = True
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_run_housekeeping_group", fake_housekeeping)
    monkeypatch.setattr(worker, "run_scheduler_loop", fake_scheduler)

    roles = ProcessRoles(process_role="worker", worker_roles=frozenset({"housekeeping"}))
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)
    assert started == {"housekeeping": True, "scheduler": False}

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5.0)


@pytest.mark.asyncio
async def test_run_starts_only_scheduler_when_configured(monkeypatch, default_engine):
    started = {"housekeeping": False, "scheduler": False}

    async def fake_housekeeping(ready=None):
        started["housekeeping"] = True
        if ready is not None:
            ready.set()
        await asyncio.Event().wait()

    async def fake_scheduler():
        started["scheduler"] = True
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_run_housekeeping_group", fake_housekeeping)
    monkeypatch.setattr(worker, "run_scheduler_loop", fake_scheduler)

    roles = ProcessRoles(process_role="worker", worker_roles=frozenset({"scheduler"}))
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)
    assert started == {"housekeeping": False, "scheduler": True}

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5.0)


@pytest.mark.asyncio
async def test_run_starts_both_when_worker_roles_is_default(monkeypatch, default_engine):
    started = {"housekeeping": False, "scheduler": False}

    async def fake_housekeeping(ready=None):
        started["housekeeping"] = True
        if ready is not None:
            ready.set()
        await asyncio.Event().wait()

    async def fake_scheduler():
        started["scheduler"] = True
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_run_housekeeping_group", fake_housekeeping)
    monkeypatch.setattr(worker, "run_scheduler_loop", fake_scheduler)

    roles = ProcessRoles(
        process_role="worker", worker_roles=frozenset({"housekeeping", "scheduler"})
    )
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)
    assert started == {"housekeeping": True, "scheduler": True}

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("worker_roles", "expected"),
    [
        (frozenset({"orchestrator"}), {"orchestrator": True, "scheduler": False}),
        (frozenset({"scheduler"}), {"orchestrator": False, "scheduler": True}),
    ],
)
async def test_run_starts_the_orchestrator_only_when_configured(
    monkeypatch, default_engine, worker_roles, expected
):
    """`WORKER_ROLES=orchestrator` starts the
    orchestrator loop (environment builds and tests); a worker without it —
    the default included — does not."""
    started = {"orchestrator": False, "scheduler": False}

    async def fake_orchestrator():
        started["orchestrator"] = True
        await asyncio.Event().wait()

    async def fake_scheduler():
        started["scheduler"] = True
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "run_orchestrator_loop", fake_orchestrator)
    monkeypatch.setattr(worker, "run_scheduler_loop", fake_scheduler)

    roles = ProcessRoles(process_role="worker", worker_roles=worker_roles)
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)
    assert started == expected

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5.0)


# ---------------------------------------------------------------------------
# The SIGTERM shutdown sequence — bounded, and closes in-flight runs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sigterm_shutdown_completes_within_budget(monkeypatch, default_engine):
    """A real SIGTERM, delivered to THIS process, drives `_run`'s own
    signal handler through the full shutdown sequence (cancel loops ->
    bounded wait -> cancel in-flight runs -> drain -> dispose) within the
    documented budget."""

    async def fake_loop(ready=None):
        if ready is not None:
            ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_run_housekeeping_group", fake_loop)
    monkeypatch.setattr(worker, "run_scheduler_loop", fake_loop)

    roles = ProcessRoles(
        process_role="worker", worker_roles=frozenset({"housekeeping", "scheduler"})
    )
    loop = asyncio.get_running_loop()
    start = loop.time()
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)  # let signal handlers register and loops start

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5.0)
    elapsed = loop.time() - start

    # LOOP_SHUTDOWN_TIMEOUT_SECONDS (3s) + AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS
    # (5s) is the documented worst case (see backend/constants.py); nothing
    # here is actually slow, so this should complete in a small fraction of
    # that — generous bound, not a tight timing assertion.
    assert elapsed < 5.0, f"SIGTERM shutdown took {elapsed:.2f}s — outside the documented budget"


@pytest.mark.asyncio
async def test_sigterm_shutdown_closes_in_flight_run(monkeypatch, default_engine):
    """An in-flight manual/webhook run (`manual_run._in_flight`) is
    cancelled as part of the SIGTERM shutdown sequence, and its own
    unwind (release the run lock, close its session) completes BEFORE
    `_run` returns — proving `cancel_in_flight_runs()` is actually wired
    into the worker's signal-driven shutdown, not just unit-tested in
    isolation (see test_automation_manual_run.py for that).
    """

    async def fake_loop(ready=None):
        if ready is not None:
            ready.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "_run_housekeeping_group", fake_loop)
    monkeypatch.setattr(worker, "run_scheduler_loop", fake_loop)

    automation_id = uuid.uuid4()
    instance_id = uuid.uuid4()
    fake_instance = type("_Instance", (), {"id": instance_id})()
    fake_automation = type("_Automation", (), {})()

    from unittest.mock import AsyncMock

    db = AsyncMock()
    db.get = AsyncMock(return_value=fake_automation)
    db.close = AsyncMock()
    run_started = asyncio.Event()

    async def _blocking_run_automation(*_args, **_kwargs):
        run_started.set()
        await asyncio.sleep(3600)

    release_calls: list = []

    async def _fake_release(db_arg, inst_id):
        release_calls.append((db_arg, inst_id))

    monkeypatch.setattr(manual_run, "release_run_lock", _fake_release)
    monkeypatch.setattr(manual_run, "run_automation", _blocking_run_automation)

    in_flight_task = asyncio.create_task(
        manual_run._execute_manual_run(db, automation_id, fake_instance, instance_id)
    )
    manual_run._in_flight.add(in_flight_task)
    in_flight_task.add_done_callback(manual_run._in_flight.discard)
    await run_started.wait()

    roles = ProcessRoles(process_role="worker", worker_roles=frozenset({"housekeeping"}))
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)

    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=5.0)

    assert in_flight_task.done(), "the in-flight run must be finished by the time _run returns"
    assert release_calls == [(db, instance_id)], "the run lock must be released on cancellation"
    db.close.assert_awaited_once()
    assert manual_run._in_flight == set()


@pytest.mark.asyncio
async def test_shutdown_stops_the_activity_publisher_before_the_engine_goes(
    monkeypatch, default_engine
):
    """``ActivityPublisher._loop`` is an excused stranded-session root in the test harness
    the one thing that keeps that honest is that every process
     cancels and awaits the publisher (``stop()``) before it disposes its engine. The
     lifespan's order is pinned in ``test_process_roles_lifespan.py``; this is the worker's."""
    order: list[str] = []

    async def fake_scheduler():
        await asyncio.Event().wait()

    real_stop = worker.ActivityPublisher.stop
    real_dispose = worker.dispose_engine

    async def stop(self):
        order.append("publisher.stop")
        await real_stop(self)
        order.append("publisher.stopped")

    async def dispose():
        order.append("dispose_engine")
        await real_dispose()

    monkeypatch.setattr(worker, "run_scheduler_loop", fake_scheduler)
    monkeypatch.setattr(worker.ActivityPublisher, "stop", stop)
    monkeypatch.setattr(worker, "dispose_engine", dispose)

    roles = ProcessRoles(process_role="worker", worker_roles=frozenset({"scheduler"}))
    task = asyncio.create_task(worker._run(roles))
    await asyncio.sleep(0.1)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, timeout=30.0)

    assert order == ["publisher.stop", "publisher.stopped", "dispose_engine"]
