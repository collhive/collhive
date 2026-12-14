"""The process lifespan drains pending audit/trace writes before shutdown.

``backend/main.py``'s ``lifespan`` shutdown path
cancels the background loops, AWAITS them, then calls
``backend.telemetry.writer.drain_pending_writes()``, then disposes the DB
engine. This proves the invariant end-to-end.

In the default ``all`` process role,
``lifespan`` now starts TWO top-level tasks — ``_run_housekeeping_group``
(leader-locked; internally starts the five loops below once it wins the
lock — see ``backend/housekeeping.py``) and ``run_scheduler_loop`` — rather
than six flat ``asyncio.create_task`` calls. The tests below were updated
in place for this shape (see each docstring for what changed and why); the
shutdown-ORDERING invariant they prove (cancel -> await -> cancel in-flight
runs -> drain -> dispose) is unchanged.

Every test below runs the REAL ``main.lifespan``,
whose first step is the startup DB probe against ``backend.db.session.engine``
(``DATABASE_URL``, defaulting to the DEV database ``collhive``) and which
``os._exit(1)``s the whole pytest process on failure. Every test here uses the
``default_engine`` fixture (same shape as ``test_startup_probe.py``'s own) to
point that resolution at THIS run's own migrated test database, and patches
``main.os._exit`` so a probe failure raises ``SystemExit`` inside pytest
instead of hard-killing it — exactly the precedent the four pre-existing
``main.lifespan`` tests in ``test_startup_probe.py`` already establish. Proof
this actually fixes the hazard: run this file alone with ``DATABASE_URL``
unset.

``default_engine`` ALSO patches ``backend.services.housekeeping_leader``'s
own module-level ``_default_engine`` — that module does
``from backend.db.session import engine as _default_engine`` at ITS OWN
import time, which is a NAME BINDING to whatever engine object existed at
that moment (this test file's own collection, i.e. the DEV engine), not a
live re-read of ``backend.db.session.engine`` on every call. Patching only
``db_session.engine`` (as) would leave the housekeeping leader
lock's real DB round trip pointed at the DEV database regardless — this
IS exactly the "patch where imported, not where defined" trap
docs/claude-roles/CLAUDE-CODER.md calls the highest-value rule in the file, caught here by
reasoning about the import shape directly rather than assuming the old
single-patch fixture still covered every module that touches the engine.

``.cancel()`` only *requests* cancellation; a
loop's own cancellation handler can schedule a NEW write on its way out
(the real call site: ``automations/runner.py``'s
``finally: write_audit_event(...)``). ``test_shutdown_drains_write_scheduled_by_a_cancelled_loop``
proves the fix (``await asyncio.gather(*loops, return_exceptions=True)``
between the cancellations and the drain) actually drains such a write.

The drain-before-dispose ORDER is not provable
via "does the row exist", because under test
``backend.services.audit.AsyncSessionLocal`` is the conftest's
``_PerCallSessionFactory``, which builds and disposes its OWN engine per
insert — the app engine ``dispose_engine()`` tears down is never the one an
audit write actually uses, so that kind of test is structurally insensitive
to the ordering half of the invariant.
``test_shutdown_awaits_cancelled_loops_then_drains_then_disposes`` instead
spies on ``main.dispose_engine``/``main.drain_pending_writes`` (and on every
task ``asyncio.create_task`` schedules) to record the actual call order and
prove every loop task is ``.done()`` by the time the drain runs — this one
DOES fail if the two lines are swapped (mutation-proofed).
"""

import asyncio
import contextvars
import logging
import os
import sys
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.db.session as db_session
import backend.housekeeping as housekeeping
import backend.main as main
import backend.services.housekeeping_leader as housekeeping_leader
import backend.telemetry.writer as writer
from backend.bus import bus_installed, get_bus
from backend.bus.postgres import PostgresBus
from backend.constants import ENV_BUS_DATABASE_URL
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    DEFAULT_TEST_DB_URL_SYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ENV_TEST_DATABASE_URL_SYNC,
    AdminActionStatus,
    AdminActionType,
    AuditStatus,
)
from backend.db.models.governance import AdminAction, AuditEvent
from backend.db.models.identity import User
from backend.tests.fixtures.reaped_engine import STRANDED
from backend.tests.integration.conftest import _EngineDisposingSession

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
SYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_SYNC, DEFAULT_TEST_DB_URL_SYNC)


async def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.02) -> None:
    """Poll *predicate* (a zero-arg callable) until it's true or *timeout*
    elapses — used below to wait for the housekeeping leader lock's own
    real DB round trip to actually complete, which a bare
    ``asyncio.sleep(0)`` (the earlier idiom in this file, sufficient back
    when loop creation was fully synchronous) cannot reliably wait out.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        await asyncio.sleep(interval)


@pytest_asyncio.fixture
async def default_engine(monkeypatch):
    """Point ``backend.db.session.engine`` (what the startup probe resolves)
    at THIS test's own migrated database, on THIS test's own event loop.

    mirrors ``test_startup_probe.py``'s own
    ``default_engine`` fixture exactly: without this, ``main.lifespan``'s
    real ``_check_database_ready()`` probes ``DATABASE_URL`` (default: the
    DEV database ``collhive``, not the test database) and calls
    ``os._exit(1)`` on any failure — which bypasses pytest ENTIRELY, killing
    the whole process with no test report (confirmed: this is exactly what
    happened before this fixture existed here, reproduced with
    ``DATABASE_URL`` unset).

    ALSO patches
    ``backend.services.housekeeping_leader._default_engine`` to the SAME
    engine — see the module docstring's paragraph on this for why that
    second patch target is not optional.
    """
    engine = create_async_engine(ASYNC_URL)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(housekeeping_leader, "_default_engine", engine)
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
def _skip_unrelated_startup_steps(monkeypatch):
    """Stub seeding and the public_url guard — this file isn't testing those.

    The live bus is NOT stubbed: ``BUS_DATABASE_URL``
    points its LISTEN connection at the test database, so LISTEN and the
    readiness probe's NOTIFY share one database (startup takes about 0.5 s,
    and the bus is started and stopped for real, so the shutdown order
    ``drain -> stop_bus -> dispose`` is exercised). Left at the default
    ``DATABASE_URL`` (the dev database) the connect wait would run its full
    5 s, inside ``test_shutdown_does_not_block_forever_...``'s timed block.

    Mirrors ``test_startup_probe.py``'s own ``fake_seed_all`` precedent:
    ``seed_all()`` is real production seeding (slow, and unnecessary here),
    and ``check_public_url_safety()`` would otherwise raise on a freshly
    ``_clean_slate``-truncated ``tenant_config`` table (no ``public_url``
    row) — neither is what this file is exercising.

    Also defensively patches ``main.os._exit`` so that
    IF the real startup probe ever failed here for some unanticipated
    reason, the failure would raise inside pytest as a catchable
    ``SystemExit`` rather than hard-killing the whole process — the same
    belt the four pre-existing ``main.lifespan`` tests in
    ``test_startup_probe.py`` already wear.
    """

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(main, "seed_all", _noop)
    monkeypatch.setattr(main, "check_public_url_safety", _noop)
    monkeypatch.setenv(ENV_BUS_DATABASE_URL, ASYNC_URL)

    def _fake_hard_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(main.os, "_exit", _fake_hard_exit)


async def _make_committed_user() -> uuid.UUID:
    """A real, committed User row — write_admin_action's/write_audit_event's FK target."""
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        await s.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.local",
            display_name="Shutdown Drain Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.commit()
        user_id = user.id
    await engine.dispose()
    return user_id


async def _get_admin_action(action_id: uuid.UUID) -> AdminAction | None:
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        row = await s.get(AdminAction, action_id)
    await engine.dispose()
    return row


async def _get_audit_event(event_id: uuid.UUID) -> AuditEvent | None:
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        row = await s.get(AuditEvent, event_id)
    await engine.dispose()
    return row


# The application_name of the connections the drain is responsible for: the ones the
# fire-and-forget audit/trace writes open. The test counts only these.
DRAIN_WRITES_APP = "collhive-test-drain-writes"


def _idle_in_transaction_count(application_name: str) -> int:
    """How many connections of *application_name* on this database are idle in transaction."""
    engine = sa.create_engine(SYNC_URL)
    with engine.connect() as conn:
        n = conn.execute(
            sa.text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid() "
                "AND state = 'idle in transaction' AND application_name = :app"
            ),
            {"app": application_name},
        ).scalar_one()
    engine.dispose()
    return n


@pytest.fixture
def drain_writes_on_named_connections(monkeypatch):
    """The audit/trace write path (``backend.services.audit.AsyncSessionLocal``) opens
    its per-call connections as ``DRAIN_WRITES_APP``, so the test can tell the
    connections the drain owns from any other the lifespan's background loops opened."""
    import backend.services.audit as audit_service

    def _named_session():
        engine = create_async_engine(
            ASYNC_URL, connect_args={"server_settings": {"application_name": DRAIN_WRITES_APP}}
        )
        return _EngineDisposingSession(engine)

    monkeypatch.setattr(audit_service, "AsyncSessionLocal", _named_session)


@pytest.fixture(params=[False, True], ids=["plain", "loop_cancelled_mid_connect"])
def loop_cancelled_mid_connect(request, monkeypatch):
    """Force a specific timing on demand: a background loop of the lifespan is
    cancelled while its brand-new connection is being initialised.

    SQLAlchemy initialises a new engine's first connection inside a transaction and
    rolls it back in a ``finally``; a cancellation landing on that rollback leaves the
    connection open and IN a transaction (``select current_schema()`` /
    ``show standard_conforming_strings`` was its last query), and nothing, not the
    session's close nor the engine's ``dispose()``, ever reaches it. Which loop is
    cancelled there is a matter of timing (the orchestrator, the sandbox-runner
    health check, ...), so in a plain run this happened in about one run in ten; here
    a stand-in loop sleeps in that rollback so every run has it.

    Yields an object: ``await wait_until_reached()`` before leaving the lifespan, and
    calling it afterwards asserts the test engine's reaper saw the stray (when forced)."""
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
    from sqlalchemy.util import await_only

    from backend.services._session import session

    forced = request.param
    if not forced:

        class _NoStray:
            async def wait_until_reached(self):
                return None

            def __call__(self) -> bool:
                return False

        yield _NoStray()
        return

    armed: contextvars.ContextVar[asyncio.Event | None] = contextvars.ContextVar(
        "armed", default=None
    )
    real_do_rollback = PGDialect_asyncpg.do_rollback

    def _called_from_first_connect() -> bool:
        frame = sys._getframe(2)
        while frame is not None:
            if frame.f_code.co_name == "first_connect" and frame.f_code.co_filename.endswith(
                "engine/create.py"
            ):
                return True
            frame = frame.f_back
        return False

    def _slow_do_rollback(self, dbapi_connection):
        in_first_connect = armed.get()
        # Only the rollback SQLAlchemy runs in ``first_connect`` is the window being
        # forced; any other rollback of the stray task goes through untouched.
        if in_first_connect is not None and _called_from_first_connect():
            in_first_connect.set()
            await_only(asyncio.sleep(30))
        real_do_rollback(self, dbapi_connection)

    monkeypatch.setattr(PGDialect_asyncpg, "do_rollback", _slow_do_rollback)
    reached = asyncio.Event()

    async def _stray_loop():
        armed.set(reached)
        async with session() as db:
            await db.execute(sa.text("select 1"))

    monkeypatch.setattr(housekeeping, "_manifest_refresher", _stray_loop)
    STRANDED.clear()

    class _Forced:
        async def wait_until_reached(self):
            try:
                await asyncio.wait_for(reached.wait(), 10)
            except TimeoutError:
                raise AssertionError(
                    "the forced timing never happened: SQLAlchemy no longer rolls back "
                    "inside engine/create.py's first_connect, so this fixture forces "
                    "nothing - re-derive the window"
                ) from None

        def __call__(self) -> bool:
            # The reaper ends the connection as the cancelled session unwinds and
            # records it; the record is how this test knows the stray was real. Take
            # it so the suite-wide "no stranded session" check does not fail the test.
            stranded = [e for e in STRANDED if e.root.endswith("_stray_loop")]
            assert len(stranded) == 1, f"the forced stray did not happen: {STRANDED}"
            # Remove only that record: any other unexcused strand must still fail the test.
            STRANDED[:] = [e for e in STRANDED if not e.root.endswith("_stray_loop")]
            return True

    yield _Forced()


@pytest.mark.asyncio
async def test_shutdown_drains_pending_write_before_engine_dispose(
    monkeypatch, default_engine, drain_writes_on_named_connections, loop_cancelled_mid_connect
):
    user_id = await _make_committed_user()

    # Slow the real insert down so a missing drain would deterministically
    # fail the assertions below instead of racing to a flaky pass.
    real_insert = writer._insert_admin_action

    async def _slow_insert_admin_action(**kwargs):
        await asyncio.sleep(0.2)
        await real_insert(**kwargs)

    monkeypatch.setattr(writer, "_insert_admin_action", _slow_insert_admin_action)

    assert _idle_in_transaction_count(DRAIN_WRITES_APP) == 0  # clean baseline

    app = FastAPI()
    async with main.lifespan(app):
        await loop_cancelled_mid_connect.wait_until_reached()
        action_id = writer.write_admin_action(
            admin_user_id=user_id,
            action_type=AdminActionType.SKILL_DRAFTED,
            status=AdminActionStatus.DRAFTED,
            prompt="shutdown-drain test",
        )
    # main.lifespan's `finally` has now run in full: the background loops were
    # cancelled and awaited, drain_pending_writes() was awaited, and the engine was
    # disposed — in that order.

    row = await _get_admin_action(action_id)
    assert row is not None, (
        "the fire-and-forget write_admin_action task was not awaited before "
        "lifespan shutdown returned — the row never landed"
    )
    assert row.prompt == "shutdown-drain test"

    # Only the connections the drain is responsible for. A background loop's own
    # session cancelled mid-connect (forced in the second parametrization) can leave
    # its connection idle in a transaction; no drain could have waited for that, and in
    # a real process it ends with the process, so it is not what this test is about.
    assert _idle_in_transaction_count(DRAIN_WRITES_APP) == 0, (
        "a connection is idle in transaction after shutdown — the drain did "
        "not actually wait for every pending write before the engine was "
        "disposed"
    )
    loop_cancelled_mid_connect()


@pytest.mark.asyncio
async def test_shutdown_drains_write_scheduled_by_a_cancelled_loop(monkeypatch, default_engine):
    """A write scheduled INSIDE a loop's own cancellation
    handler (the real shape: ``automations/runner.py``'s
    ``finally: write_audit_event(...)``) must still be drained.

    Stubs ``_manifest_refresher`` with a loop that schedules a
    ``write_audit_event`` from its own ``except CancelledError:`` — mirroring
    the production call site — and asserts BOTH that the row lands and that
    ``writer._pending_writes`` is empty by the time ``lifespan`` returns.

    ``_manifest_refresher`` now lives in
    ``backend.housekeeping``, started as one of five inner tasks
    ``_run_housekeeping_group`` creates only AFTER it wins the housekeeping
    leader lock — a REAL DB round trip (patch-where-imported: see the
    module docstring on why ``default_engine`` also patches
    ``housekeeping_leader._default_engine``). So this test both patches
    ``backend.housekeeping._manifest_refresher`` (not ``main``'s, which no
    longer has one) AND waits for that lock acquisition to actually
    complete — via ``_wait_until``, not a bare ``asyncio.sleep(0)`` — before
    triggering shutdown, or the stub coroutine may never have been created
    as a task at all (the exact false-negative the original comment this
    replaces was written to avoid, now against a genuinely async
    precondition instead of a purely synchronous one).
    """
    user_id = await _make_committed_user()
    scheduled: dict[str, uuid.UUID] = {}
    stub_started = asyncio.Event()

    async def _loop_that_writes_on_cancel():
        stub_started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            scheduled["event_id"] = writer.write_audit_event(
                user_id=user_id,
                user_role="engineer",
                status=AuditStatus.SUCCESS,
                skill_name="cancel-handler-write",
            )
            raise

    monkeypatch.setattr(housekeeping, "_manifest_refresher", _loop_that_writes_on_cancel)

    app = FastAPI()
    async with main.lifespan(app):
        # Wait for _run_housekeeping_group to actually win the leader lock
        # (a real DB round trip) and create its five inner tasks, INCLUDING
        # the stubbed one above, which THEN runs far enough to hit its own
        # first `await` (inside the `try`) — only past that point is
        # cancelling it guaranteed to reach the `except CancelledError:`
        # handler, rather than cancelling a task that was never created (or
        # never reached its first `await`) in the first place.
        await asyncio.wait_for(stub_started.wait(), timeout=3.0)

    assert "event_id" in scheduled, "the cancellation handler never ran"
    assert writer._pending_writes == set(), (
        "a task scheduled by a loop's own cancellation handler was still "
        "pending after lifespan shutdown returned — .cancel() was never "
        "awaited before the drain took its snapshot"
    )

    row = await _get_audit_event(scheduled["event_id"])
    assert row is not None, (
        "the audit_event scheduled from _manifest_refresher's cancellation "
        "handler never landed — the drain ran before the cancelled loop "
        "finished unwinding"
    )
    assert row.skill_name == "cancel-handler-write"


@pytest.mark.asyncio
async def test_shutdown_awaits_cancelled_loops_then_drains_then_disposes(
    monkeypatch, default_engine
):
    """Prove the SHUTDOWN ORDER itself, independent of
    whether any particular write lands (which the per-test session factory
    makes insensitive to engine-disposal timing — see the module docstring).

    Spies on every task ``asyncio.create_task`` schedules and on
    ``main.drain_pending_writes``/``main.dispose_engine``, and asserts: (1)
    every loop task is already ``.done()`` by the time the drain is called
    (the loops were awaited, not just cancelled), and (2) the drain is
    called strictly before the real bus is stopped, and that stop strictly
    before the engine is disposed.

    `all` mode now starts SEVEN named tasks, not six —
    the two top-level ones ``lifespan`` itself creates
    (``_run_housekeeping_group``, ``run_scheduler_loop``) PLUS the five
    inner loops ``_run_housekeeping_group`` creates itself once it wins the
    leader lock (``_manifest_refresher``, ``_oauth_consent_reaper``,
    ``run_conversation_reaper_loop``, ``_native_auth_codes_reaper``,
    ``_automation_run_reaper`` — see ``backend/housekeeping.py``). The spy
    below still catches all seven: it patches the real, global
    ``asyncio.create_task`` (``main.asyncio`` IS the ``asyncio`` module
    object, so this affects every module that does ``import asyncio;
    asyncio.create_task(...)``, `backend.housekeeping` included), so the
    inner five are captured exactly like the two outer ones. Waits for all
    seven to exist (a REAL DB round trip — the leader lock acquire — now
    sits between ``lifespan`` starting and the five inner tasks existing,
    unlike the earlier fully-synchronous six) before triggering shutdown.

    Eight — ``run_orchestrator_loop`` too, which
    ``all`` runs in-process.
    """
    _LOOP_COROUTINE_NAMES = frozenset(
        {
            "_run_housekeeping_group",
            "_manifest_refresher",
            "_oauth_consent_reaper",
            "run_conversation_reaper_loop",
            "_native_auth_codes_reaper",
            "_automation_run_reaper",
            "run_scheduler_loop",
            # `all` runs the orchestrator in-process.
            "run_orchestrator_loop",
        }
    )

    created_tasks: list[asyncio.Task] = []
    real_create_task = asyncio.create_task

    def _spy_create_task(coro, *args, **kwargs):
        task = real_create_task(coro, *args, **kwargs)
        if getattr(coro, "__name__", None) in _LOOP_COROUTINE_NAMES:
            created_tasks.append(task)
        return task

    monkeypatch.setattr(main.asyncio, "create_task", _spy_create_task)

    order: list[str] = []
    all_loops_done_at_drain_time = {"value": None}

    real_drain = main.drain_pending_writes

    async def _spy_drain(*args, **kwargs):
        order.append("drain")
        all_loops_done_at_drain_time["value"] = all(t.done() for t in created_tasks)
        return await real_drain(*args, **kwargs)

    monkeypatch.setattr(main, "drain_pending_writes", _spy_drain)

    real_stop_bus = main.stop_bus

    async def _spy_stop_bus(*args, **kwargs):
        # The real bus must be running: a re-stubbed start_bus/stop_bus fails here.
        assert bus_installed(), "no bus installed - start_bus was stubbed"
        assert isinstance(get_bus(), PostgresBus) and get_bus().connected, (
            "the installed bus is not a connected PostgresBus"
        )
        order.append("stop_bus")
        return await real_stop_bus(*args, **kwargs)

    monkeypatch.setattr(main, "stop_bus", _spy_stop_bus)

    real_dispose = main.dispose_engine

    async def _spy_dispose(*args, **kwargs):
        order.append("dispose")
        return await real_dispose(*args, **kwargs)

    monkeypatch.setattr(main, "dispose_engine", _spy_dispose)

    app = FastAPI()
    async with main.lifespan(app):
        # Wait for the housekeeping group to win the leader lock (a real DB
        # round trip) and create its five inner tasks — see the docstring.
        await _wait_until(lambda: len(created_tasks) == 8)

    assert len(created_tasks) == 8, (
        f"expected exactly the eight background loop tasks, got {len(created_tasks)}"
    )
    assert all_loops_done_at_drain_time["value"] is True, (
        "not every background loop task was finished (cancelled AND awaited) "
        "by the time drain_pending_writes() was called"
    )
    assert order == ["drain", "stop_bus", "dispose"], (
        f"expected drain_pending_writes(), then stop_bus(), then dispose_engine(), got {order}"
    )


@pytest.mark.asyncio
async def test_shutdown_does_not_block_forever_on_a_hung_cancellation_handler(
    monkeypatch, default_engine, caplog
):
    """Awaiting the cancelled loops with NO ceiling
    (``asyncio.gather(*loops, return_exceptions=True)``) means one loop's
    own cancellation handler hanging (the real shape:
    ``automations/scheduler.py``'s ``finally: await release_run_lock(...)``
    on a stuck DB call — 8.1s with no timeout) blocks shutdown past even
    the drain's own cap. ``await asyncio.wait(loops.values(),
    timeout=LOOP_SHUTDOWN_TIMEOUT_SECONDS)`` bounds that wait instead, logs
    one WARNING naming the loop still pending, and proceeds to the drain
    and engine disposal regardless.

    Without the fix (plain ``gather``, no timeout) this test would simply
    hang forever rather than fail cleanly (shown by a run bounded externally by
    ``timeout(1)``).

    ``_manifest_refresher`` is now an INNER task of
    ``_run_housekeeping_group`` (``backend.housekeeping``), not one of
    ``lifespan``'s own top-level ``loops`` entries. Cancelling the
    top-level ``housekeeping_group`` task propagates into its
    ``asyncio.gather(...)`` of the five inner loops, which in turn cancels
    all five — including the hung one — but ``gather()`` itself cannot
    return until every one of its children actually finishes, so as long
    as ONE inner loop hangs forever, the TOP-LEVEL ``housekeeping_group``
    task never finishes either. So the stuck name ``lifespan``'s own
    bounded wait logs is now ``housekeeping_group`` (what IT sees pending),
    not ``manifest_refresher`` (invisible one level down) — the assertion
    below was updated for this indirection, not merely to keep the test
    green.
    """
    never_finishes = asyncio.Event()
    hung_loop_started = asyncio.Event()
    # The property is "shutdown returns while the handler is still hung", so it is proved by
    # an observable, not by a stopwatch: a watchdog frees the handler only after
    # ``WATCHDOG_SECONDS``, and shutdown must have returned before that. The bound the code
    # enforces is ``LOOP_SHUTDOWN_TIMEOUT_SECONDS`` (3s) plus the activity stop and audit
    # drain (1s + 5s, ``constants.py``); the watchdog sits 5x past the sum of those 9s, so a
    # loaded box (a 3s bound measured 10.7s under load ~10) cannot trip it,
    # while a plain ``gather`` with no ceiling (which waits for the handler) still fails
    # cleanly instead of hanging the run.
    WATCHDOG_SECONDS = 45.0
    released_by_watchdog = False

    def _watchdog() -> None:
        nonlocal released_by_watchdog
        released_by_watchdog = True
        never_finishes.set()

    async def _loop_whose_cancellation_handler_hangs():
        hung_loop_started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await never_finishes.wait()  # simulates a stuck DB call — never returns

    monkeypatch.setattr(housekeeping, "_manifest_refresher", _loop_whose_cancellation_handler_hangs)

    app = FastAPI()
    loop = asyncio.get_running_loop()
    watchdog = loop.call_later(WATCHDOG_SECONDS, _watchdog)
    try:
        # `caplog.set_level` (not the `with caplog.at_level(...):` context
        # manager) — the inner
        # `backend.housekeeping` warning and the outer `backend.main` one
        # are each timed by their OWN independent
        # `LOOP_SHUTDOWN_TIMEOUT_SECONDS`-bounded wait, started at
        # slightly different instants (the inner one nested one coroutine
        # frame deeper), so which fires — and therefore logs — first is a
        # genuine race. `at_level`'s context-manager form reverts the
        # capture level the MOMENT the `async with main.lifespan(app):`
        # block exits, which is exactly the outer wait's own completion —
        # if the inner warning fires a hair later, it can be logged after
        # the level has already reverted and silently never reach
        # `caplog.records` at all (confirmed live: this raced and failed
        # intermittently with the context-manager form). `set_level`
        # instead holds WARNING capture for the REST of this test
        # function, so timing between the two no longer matters.
        caplog.set_level(logging.WARNING)
        async with main.lifespan(app):
            # Wait for the housekeeping group to win the leader lock (a
            # real DB round trip) and actually start the hung loop —
            # see the docstring on why a bare `asyncio.sleep(0)` no
            # longer suffices.
            # An event that normally fires within a DB round trip; the generous ceiling only
            # turns a never-started loop into a clean failure.
            await asyncio.wait_for(hung_loop_started.wait(), timeout=30.0)
            # Startup is over: the lifespan's exit begins the moment this block ends, so
            # the stopwatch times shutdown alone (it used to start before the lifespan, and
            # so timed the DB probe, the bus and the wait above too).
            shutdown_started = loop.time()
        shutdown_took = loop.time() - shutdown_started
        # The inner (`backend.housekeeping`) and outer (`backend.main`)
        # bounded waits are two INDEPENDENT `LOOP_SHUTDOWN_TIMEOUT_SECONDS`
        # timers armed within microseconds of each other (confirmed live
        # with monotonic-clock instrumentation while writing this test),
        # so which one's log line is actually flushed first is a genuine
        # asyncio-scheduling race, not a meaningful ordering guarantee —
        # a short real sleep here lets both settle before asserting on
        # caplog, rather than the test depending on an exact interleaving.
        await asyncio.sleep(0.1)

        # Shutdown's own time: LOOP_SHUTDOWN_TIMEOUT_SECONDS to give up on the hung loop,
        # plus headroom for the (here empty) drain; it stays ~3.1s under load because
        # startup is no longer inside the measurement.
        assert shutdown_took < main.LOOP_SHUTDOWN_TIMEOUT_SECONDS + 3, (
            f"shutdown took {shutdown_took:.1f}s - the hung cancellation handler "
            "blocked it past the bound"
        )
        assert not released_by_watchdog, (
            "shutdown only returned once the hung cancellation handler was released: it "
            "blocked on the handler instead of giving up after LOOP_SHUTDOWN_TIMEOUT_SECONDS"
        )
        assert not never_finishes.is_set()  # the handler was abandoned, still hung
        assert any("housekeeping_group" in r.getMessage() for r in caplog.records), (
            "expected one WARNING naming the top-level task that did not finish cancelling in time"
        )
        # The outer WARNING above only ever
        # says "housekeeping_group" was stuck, never WHICH of the five
        # inner loops — `_lead_until_lock_lost`'s OWN bounded wait (one
        # level down, backend/housekeeping.py) must additionally name the
        # specific stuck loop, so an operator reading the logs isn't left
        # guessing.
        assert any("manifest_refresher" in r.getMessage() for r in caplog.records), (
            "expected the housekeeping group's OWN warning to name the specific stuck "
            "inner loop (manifest_refresher), not just 'housekeeping_group'"
        )
    finally:
        watchdog.cancel()
        never_finishes.set()  # release the leaked task so it doesn't linger
