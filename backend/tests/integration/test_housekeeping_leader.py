"""Housekeeping leader election.

`backend.services.housekeeping_leader` — a session-level PG advisory lock
(`HOUSEKEEPING_LEADER_LOCK_KEY`) elects exactly one leader across any number
of instances. Every test here uses TWO DEDICATED engines pointed at the
SAME test database — simulating two separate processes/instances without
needing two real OS processes — since `pg_try_advisory_lock`/
`pg_advisory_unlock` are scoped to the physical connection, not the Python
object holding it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

import backend.services.housekeeping_leader as housekeeping_leader
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.services.housekeeping_leader import (
    acquire_leader_lock,
    hold_housekeeping_leader_lock,
    is_still_leader,
    probe_leader_present,
    release_leader_lock,
    watch_leader_lock,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# ---------------------------------------------------------------------------
# Two tests below used to identify "the leader's session" by
# `pg_locks WHERE locktype = 'advisory'` ALONE — matching ANY session
# holding ANY advisory lock in the whole database (the automation run lock
# from `try_acquire_run_lock`, another test file in the same process, the
# scheduler), not specifically the housekeeping leader lock. Under a
# full-suite run that can, and twice did, pick up a different, unrelated
# `idle in transaction` session and fail for a reason that has nothing to
# do with this module. Both queries below instead filter on the
# housekeeping leader lock's own classid/objid pair (the same key
# `housekeeping_leader.is_still_leader` itself checks against) AND
# `granted` — which is sufficient on its own to be unique, since
# `pg_try_advisory_lock` only ever grants one session that exact key at a
# time — and, where the test already knows it, the connection's own
# `pg_backend_pid()` as an extra, redundant identity check. Both also now
# assert there is EXACTLY one matching row rather than taking the first of
# however many `fetchone()`/`.scalar()` happened to find.
#
# `_LEADER_LOCK_HOLDER_PID_SQL` (which doesn't know the pid in advance — it
# exists to DISCOVER it) additionally filters on `pg_locks.database` —
# `pg_locks` is a CLUSTER-WIDE view, not scoped to the connected database
# (confirmed empirically: a lock held in one database is visible, `pid`
# and all, from a session connected to a completely different one on the
# same server). `HOUSEKEEPING_LEADER_LOCK_KEY` is a fixed, global Python
# constant — identical in every checkout — so on a host running this same
# suite against several test databases at once (several agents' worktrees
# is the routine case here), another database's own housekeeping-leader
# session matches classid/objid/granted just as well as this database's
# and, without this filter, shows up as a spurious second holder.
# ---------------------------------------------------------------------------

_LEADER_LOCK_HOLDER_PID_SQL = sa.text(
    """
    SELECT pid FROM pg_locks
    WHERE locktype = 'advisory'
      AND granted
      AND classid = :classid
      AND objid::bigint = :objid
      AND objsubid = 1
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
    """
).bindparams(
    sa.bindparam("classid", type_=sa.BigInteger),
    sa.bindparam("objid", type_=sa.BigInteger),
)

_LEADER_SESSION_STATE_SQL = sa.text(
    """
    SELECT state, backend_xmin FROM pg_stat_activity
    WHERE pid = :pid
      AND pid IN (
          SELECT pid FROM pg_locks
          WHERE locktype = 'advisory'
            AND granted
            AND classid = :classid
            AND objid::bigint = :objid
            AND objsubid = 1
      )
    """
).bindparams(
    sa.bindparam("classid", type_=sa.BigInteger),
    sa.bindparam("objid", type_=sa.BigInteger),
)


async def _poll_until_true(
    check,
    *,
    deadline_seconds: float,
    interval_seconds: float,
    description: str,
    observe=None,
):
    """Poll the zero-arg callable `check()` every `interval_seconds` until
    it returns a truthy value or `deadline_seconds` has elapsed since this
    call began — replaces a fixed `sleep()` + single-shot assert with a
    bounded wait for the condition to actually become true, and reports
    the last observed state (rather than a bare timeout) on failure.

    `check()` is typically a boolean predicate (e.g. `lambda: counters["A"]
    >= 3`), so its own return value is almost always just `True`/`False`
    on timeout — not useful in a failure message. Pass `observe` (a
    zero-arg callable returning whatever state is actually worth seeing,
    e.g. `lambda: dict(counters)`) when `check()` itself wouldn't say
    anything diagnostic; the timeout message reports `observe()` instead
    of `check()`'s own last return value when given.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + deadline_seconds
    last = check()
    while not last:
        if loop.time() >= deadline:
            observed = observe() if observe is not None else last
            raise AssertionError(
                f"timed out after {deadline_seconds}s waiting for {description}; "
                f"last observed state: {observed!r}"
            )
        await asyncio.sleep(interval_seconds)
        last = check()
    return last


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    """Poll every 50ms instead of the real 5s — keeps this file's
    two-instance tests fast without changing production behaviour
    (`HOUSEKEEPING_LEADER_POLL_SECONDS` is patched where it's IMPORTED,
    i.e. on the `housekeeping_leader` module itself — docs/claude-roles/CLAUDE-CODER.md's
    "patch where the symbol is imported" rule).
    """
    monkeypatch.setattr(housekeeping_leader, "HOUSEKEEPING_LEADER_POLL_SECONDS", 0.05)


@pytest_asyncio.fixture
async def engine_a():
    engine = create_async_engine(ASYNC_URL)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def engine_b():
    engine = create_async_engine(ASYNC_URL)
    yield engine
    await engine.dispose()


async def _release_and_close(conn) -> None:
    await release_leader_lock(conn)
    await conn.close()


# ---------------------------------------------------------------------------
# acquire_leader_lock / release_leader_lock — the primitives
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_and_release_roundtrip(engine_a):
    async with engine_a.connect() as conn:
        assert await acquire_leader_lock(conn) is True
        await release_leader_lock(conn)


@pytest.mark.asyncio
async def test_second_connection_cannot_acquire_while_first_holds(engine_a, engine_b):
    async with engine_a.connect() as conn_a:
        assert await acquire_leader_lock(conn_a) is True
        async with engine_b.connect() as conn_b:
            assert await acquire_leader_lock(conn_b) is False
        await release_leader_lock(conn_a)


@pytest.mark.asyncio
async def test_lock_releases_when_holding_connection_drops(engine_a, engine_b):
    """PostgreSQL ties a session-level advisory lock to the physical
    connection, not to an explicit unlock call — the connection dropping
    (a crashed instance; simulated here via `Connection.invalidate()`,
    which actually terminates the underlying DBAPI connection) releases it
    too, not just a graceful `release_leader_lock()` call.

    `conn.close()` alone would NOT prove this: on a pooled engine it just
    checks the connection back IN for reuse rather than terminating the
    physical socket, so the advisory lock — tied to that socket at the
    Postgres backend — stays held (confirmed empirically: `.close()` here hung on the
    assertion below).
    """
    conn_a = await engine_a.connect()
    assert await acquire_leader_lock(conn_a) is True
    await conn_a.invalidate()  # no explicit release_leader_lock() call

    async with engine_b.connect() as conn_b:
        assert await acquire_leader_lock(conn_b) is True
        await release_leader_lock(conn_b)


# ---------------------------------------------------------------------------
# probe_leader_present — the web-mode-warning's no-side-effect check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_leader_present_false_when_nobody_holds_it(engine_a):
    assert await probe_leader_present(engine=engine_a) is False


@pytest.mark.asyncio
async def test_probe_leader_present_true_when_held_elsewhere(engine_a, engine_b):
    async with engine_a.connect() as conn:
        assert await acquire_leader_lock(conn) is True
        assert await probe_leader_present(engine=engine_b) is True
        await release_leader_lock(conn)


@pytest.mark.asyncio
async def test_probe_leader_present_never_holds_the_lock_itself(engine_a, engine_b):
    """The probe must release immediately if IT is the one that acquires
    (i.e. nobody else held it) — otherwise a "check if a leader exists"
    call would itself become a leader by accident.
    """
    assert await probe_leader_present(engine=engine_a) is False
    # If the probe had leaked the lock, this second engine could not
    # acquire it now.
    async with engine_b.connect() as conn:
        assert await acquire_leader_lock(conn) is True
        await release_leader_lock(conn)


# ---------------------------------------------------------------------------
# hold_housekeeping_leader_lock — two instances, one leader, takeover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_instances_one_leader_second_waits_and_takes_over(engine_a, engine_b):
    """The core mutation-proof scenario: instance
    A wins the lock immediately; instance B's call stays pending as long as
    A holds it; closing A's held connection (simulating that instance
    dying, or a graceful release) lets B take over — proven by B's own
    call actually completing afterward, not merely by inspecting state.
    """
    task_a = asyncio.create_task(hold_housekeeping_leader_lock(engine=engine_a))
    conn_a = await asyncio.wait_for(task_a, timeout=2.0)
    assert conn_a is not None

    task_b = asyncio.create_task(hold_housekeeping_leader_lock(engine=engine_b))
    # B must NOT complete while A still holds the lock.
    _done, pending = await asyncio.wait({task_b}, timeout=0.5)
    assert task_b in pending, "instance B acquired the leader lock while A still held it"

    # A "releases" by DROPPING its held connection — `.invalidate()`, not
    # `.close()`, actually terminates the physical connection (see
    # test_lock_releases_when_holding_connection_drops's docstring for why
    # `.close()` alone would not release the lock on a pooled engine); this
    # simulates a crashed instance rather than
    # `backend.housekeeping._run_housekeeping_group`'s own graceful
    # shutdown path (`release_leader_lock` then `conn.close()`), which
    # `test_lock_releases_when_holding_connection_drops` does not cover —
    # both paths must free the lock for a live instance B to take over.
    await conn_a.invalidate()

    conn_b = await asyncio.wait_for(task_b, timeout=2.0)
    assert conn_b is not None
    await _release_and_close(conn_b)


@pytest.mark.asyncio
async def test_hold_housekeeping_leader_lock_logs_once_while_waiting(engine_a, engine_b, caplog):
    import logging

    def waiting_records():
        return [r for r in caplog.records if "waiting to take over" in r.getMessage()]

    async with engine_a.connect() as conn_a:
        assert await acquire_leader_lock(conn_a) is True

        with caplog.at_level(logging.INFO, logger="backend.services.housekeeping_leader"):
            loop = asyncio.get_running_loop()
            task_b_created_at = loop.time()
            task_b = asyncio.create_task(hold_housekeeping_leader_lock(engine=engine_b))
            # Bounded poll instead of a fixed sleep + single-shot assert
            # (same load sensitivity as a bare
            # `await asyncio.sleep(0.3)` races B's own first scheduling
            # under CPU starvation, since asyncio gives no ordering
            # guarantee between "our sleep's wakeup" and "B's very first
            # run" once both become ready around the same real instant.
            # Requires SEVERAL of B's own poll intervals to have actually
            # elapsed (not just the first "waiting" record to appear) so
            # this still proves the log doesn't repeat across several
            # polls, not merely across one.
            settle_seconds = 6 * housekeeping_leader.HOUSEKEEPING_LEADER_POLL_SECONDS
            await _poll_until_true(
                lambda: (
                    (loop.time() - task_b_created_at) >= settle_seconds
                    and len(waiting_records()) >= 1
                ),
                deadline_seconds=5.0,
                interval_seconds=0.1,
                description="several of B's own poll intervals to elapse with the "
                "'waiting to take over' line already logged",
                observe=lambda: [r.getMessage() for r in caplog.records],
            )
            task_b.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task_b

        assert len(waiting_records()) == 1, (
            f"expected exactly one 'waiting' INFO line even across several polls, "
            f"got {len(waiting_records())}"
        )
        await release_leader_lock(conn_a)


@pytest.mark.asyncio
async def test_cancelling_a_waiting_instance_leaks_no_connection(engine_a, engine_b):
    """A non-leader instance cancelled while polling must close the
    connection it opened — proven by a THIRD acquire succeeding right
    after, which would hang/fail if the cancelled instance's connection
    were still checked out and somehow still holding (or blocking) the lock.
    """
    async with engine_a.connect() as conn_a:
        assert await acquire_leader_lock(conn_a) is True

        task_b = asyncio.create_task(hold_housekeeping_leader_lock(engine=engine_b))
        await asyncio.sleep(0.15)
        task_b.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_b

        await release_leader_lock(conn_a)

    # Now that A released, a fresh acquire must succeed immediately — B's
    # cancelled attempt left nothing behind.
    async with engine_b.connect() as conn_c:
        assert await acquire_leader_lock(conn_c) is True
        await release_leader_lock(conn_c)


# ---------------------------------------------------------------------------
# The leader's connection must not pin the VACUUM
# horizon: no open transaction after a successful acquire.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_acquire_commits_clearing_the_vacuum_horizon(engine_a):
    """`acquire_leader_lock` must COMMIT immediately on success — a
    session-level advisory lock survives the commit, but an UNcommitted
    connection sits `idle in transaction`, pinning its own `backend_xmin`
    (and therefore the cluster-wide VACUUM horizon) for as long as it
    holds the lock. Verified directly against `pg_stat_activity` on the
    SAME connection, sampled twice with a real pause in between (not just
    once, so a `backend_xmin` that happened to be NULL by coincidence at
    T0 can't hide a regression) — must read `state='idle'` (never `'idle
    in transaction'`) and `backend_xmin IS NULL` both times.

    the lookup identifies the row by the housekeeping leader
    lock's own classid/objid key (`_LEADER_SESSION_STATE_SQL`, granted
    only) AND this connection's own `pg_backend_pid()` — not `locktype =
    'advisory'` alone, which matches ANY session holding ANY advisory
    lock and, under a full-suite run, could read a different, unrelated
    `idle in transaction` session's row instead of the leader's own.
    """
    conn = await engine_a.connect()
    # Captured BEFORE acquiring, on the SAME (still implicit-transaction)
    # connection — acquire_leader_lock's own commit below closes this
    # statement's transaction too, so capturing the pid does not itself
    # leave anything open past that commit.
    leader_pid = (await conn.execute(sa.text("SELECT pg_backend_pid()"))).scalar()
    assert await acquire_leader_lock(conn) is True
    try:
        probe_engine = create_async_engine(ASYNC_URL)
        try:
            async with probe_engine.connect() as probe:
                for _ in range(2):
                    result = await probe.execute(
                        _LEADER_SESSION_STATE_SQL,
                        {
                            "pid": leader_pid,
                            "classid": housekeeping_leader._LOCK_CLASSID,
                            "objid": housekeeping_leader._LOCK_OBJID,
                        },
                    )
                    rows = result.all()
                    assert len(rows) == 1, (
                        f"expected exactly one pg_stat_activity row for the housekeeping "
                        f"leader lock's own backend (pid={leader_pid}), got {len(rows)}: "
                        f"{rows!r}"
                    )
                    state, backend_xmin = rows[0]
                    assert state == "idle", (
                        f"leader connection state={state!r} — must be 'idle', never 'idle in "
                        f"transaction', or the VACUUM horizon is pinned"
                    )
                    assert backend_xmin is None, (
                        f"leader connection backend_xmin={backend_xmin!r} — must be NULL "
                        f"(no open transaction), or the cluster-wide VACUUM horizon is frozen"
                    )
                    await asyncio.sleep(0.3)
        finally:
            await probe_engine.dispose()
    finally:
        await release_leader_lock(conn)
        await conn.close()


@pytest.mark.asyncio
async def test_is_still_leader_true_while_held(engine_a):
    conn = await engine_a.connect()
    assert await acquire_leader_lock(conn) is True
    try:
        assert await is_still_leader(conn) is True
    finally:
        await release_leader_lock(conn)
        await conn.close()


@pytest.mark.asyncio
async def test_is_still_leader_false_after_a_different_connection_would_be_needed(
    engine_a, engine_b
):
    """A connection that never acquired the lock must never report itself
    as the leader."""
    async with engine_a.connect() as conn_a:
        assert await acquire_leader_lock(conn_a) is True
        async with engine_b.connect() as conn_b:
            assert await is_still_leader(conn_b) is False
        await release_leader_lock(conn_a)


# ---------------------------------------------------------------------------
# The liveness watchdog closes the split-brain
# window: a dropped connection (simulated via a real `pg_terminate_backend`,
# not merely `.invalidate()`, to match a real-world
# Postgres restart or failover) must make the watchdog return, and a waiting instance must
# then take over with NO window where both instances' loops are live.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watch_leader_lock_returns_when_lock_is_lost(engine_a, engine_b):
    """Isolated watchdog behaviour: once A's lock is released (a normal,
    graceful release — the simplest possible "lock is gone" case), A's
    OWN watchdog (still running on A's now-unlocked connection) must
    detect it and return within about one poll interval."""
    conn_a = await engine_a.connect()
    assert await acquire_leader_lock(conn_a) is True

    watchdog_task = asyncio.create_task(watch_leader_lock(conn_a))
    await asyncio.sleep(0.1)
    assert not watchdog_task.done(), "watchdog must not return while still holding the lock"

    await release_leader_lock(conn_a)

    await asyncio.wait_for(watchdog_task, timeout=2.0)  # must return, not hang or raise
    await conn_a.close()


@pytest.mark.asyncio
async def test_pg_terminate_backend_forces_a_clean_takeover_with_no_double_run_window(
    engine_a, engine_b
):
    """The core liveness-watchdog scenario: instance A leads (its watchdog
    running), its Postgres backend is forcibly terminated (not a graceful
    release — `pg_terminate_backend`, mirroring a Postgres restart/failover/`idle_in_transaction_
    session_timeout` kill), and instance B is concurrently polling to
    take over.

    Asserts, via a SHARED counter each "instance" increments on its own
    fast-ticking fake inner loop while it holds the lock: A's counter
    stops advancing once its watchdog detects the drop, and — checked
    directly against the counters' own timestamps, not just "both
    eventually happened" — there is no tick of B's loop recorded before
    A's OWN watchdog had already returned (i.e. before A's group had
    already begun cancelling).

    This proves NO DOUBLE SWEEP — B's first recorded tick never precedes
    A's watchdog detecting the loss and starting to step down. It is
    deliberately NOT a claim that there is zero window during which both
    instances' loops are simultaneously "live" in a stricter sense: the
    design's actual guarantee (correction) is bounded
    by roughly one `HOUSEKEEPING_LEADER_POLL_SECONDS` poll interval — the
    time A's watchdog can take to notice — not a hard zero, and the tiny
    mechanical gap between the watchdog returning and its own
    `loop_task.cancel()` actually completing is real too. What this test
    rules out is the two instances' actual housekeeping work (represented
    here by each tick) ever overlapping, not an instant-for-instant
    absence of both loops existing.

    the leader session to terminate is identified by the
    housekeeping leader lock's own classid/objid key (granted only), not
    `locktype = 'advisory'` alone — which, under a full-suite run, can
    match a different session (the automation run lock, another test,
    the scheduler) and terminate the wrong backend. The two fixed
    `sleep()`-then-assert waits (for A to have ticked, and later for B to
    have taken over) are bounded polls instead, so this isn't flaky under
    CPU load either.

    The fake inner loop's tick period used to
    be a fixed 0.02s — SHORTER than `HOUSEKEEPING_LEADER_POLL_SECONDS`
    itself (0.05s under `fast_poll`). That makes B's best-case latency
    (acquire the instant the lock frees, then one tick) potentially
    *faster* than A's worst-case detection latency (up to one full poll
    interval, since the watchdog sleeps before it re-checks) — a genuine
    sub-poll-interval race, decided by real scheduling jitter, that
    reproduced under CPU load (confirmed empirically: ~13-25% failure
    rate over repeated runs while a concurrent unit-test suite loaded the
    box, even with a settled A). The fix ties the tick period to a
    multiple of the (possibly monkeypatched) poll interval instead of a
    hardcoded constant, so B's best case is always safely larger than A's
    worst case regardless of how `fast_poll` is tuned — this removes the
    race rather than just narrowing its window.
    """
    counters: dict[str, int] = {"A": 0, "B": 0}
    a_watchdog_returned_at: dict[str, float] = {}
    b_first_tick_at: dict[str, float] = {}
    # Deliberately several multiples of the poll interval — see the
    # docstring's second finding: this must safely exceed A's
    # worst-case watchdog detection latency (one poll interval), not just
    # usually exceed it.
    tick_interval = 3 * housekeeping_leader.HOUSEKEEPING_LEADER_POLL_SECONDS

    async def fake_inner_loop(tag: str) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                await asyncio.sleep(tick_interval)
                counters[tag] += 1
                if tag == "B" and "t" not in b_first_tick_at:
                    b_first_tick_at["t"] = loop.time()
        except asyncio.CancelledError:
            pass

    async def run_as_leader(engine, tag: str, conn_holder: dict) -> None:
        conn = await hold_housekeeping_leader_lock(engine=engine)
        conn_holder["conn"] = conn
        loop_task = asyncio.create_task(fake_inner_loop(tag))
        watchdog_task = asyncio.create_task(watch_leader_lock(conn))
        try:
            await watchdog_task
            a_watchdog_returned_at["t"] = asyncio.get_running_loop().time()
        finally:
            loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await loop_task
            await release_leader_lock(conn)
            with contextlib.suppress(Exception):
                await conn.close()

    a_holder: dict = {}
    task_a = asyncio.create_task(run_as_leader(engine_a, "A", a_holder))
    # Bounded poll instead of a fixed sleep + single-shot assert:
    # wait for A to have settled into a stable ticking rhythm (a few
    # ticks, not just the first) before terminating it.
    await _poll_until_true(
        lambda: counters["A"] >= 3,
        deadline_seconds=5.0,
        interval_seconds=0.1,
        description="A to tick at least 3 times as leader before being terminated",
        observe=lambda: dict(counters),
    )

    probe_engine = create_async_engine(ASYNC_URL)
    try:
        async with probe_engine.connect() as probe:
            # Identify the session to terminate by the housekeeping leader
            # lock's own key (granted only) — NOT `locktype = 'advisory'`
            # alone, which matches any advisory-lock holder in the whole
            # database. `granted` on this exact key is unique
            # by construction (pg_try_advisory_lock only ever grants one
            # session a given key at a time); assert that explicitly rather
            # than trusting it silently.
            pid_rows = (
                await probe.execute(
                    _LEADER_LOCK_HOLDER_PID_SQL,
                    {
                        "classid": housekeeping_leader._LOCK_CLASSID,
                        "objid": housekeeping_leader._LOCK_OBJID,
                    },
                )
            ).all()
            assert len(pid_rows) == 1, (
                f"expected exactly one holder of the housekeeping leader lock, got "
                f"{len(pid_rows)}: {pid_rows!r}"
            )
            leader_pid = pid_rows[0][0]
            await probe.execute(sa.text("SELECT pg_terminate_backend(:pid)"), {"pid": leader_pid})
            await probe.commit()
    finally:
        await probe_engine.dispose()

    task_b = asyncio.create_task(run_as_leader(engine_b, "B", {}))

    await asyncio.wait_for(task_a, timeout=5.0)
    a_count_at_return = counters["A"]

    # Let B lead for a bit, then tear down — bounded poll, not a fixed
    # sleep + single-shot assert.
    await _poll_until_true(
        lambda: counters["B"] > 0,
        deadline_seconds=5.0,
        interval_seconds=0.1,
        description="B to take over and start ticking",
        observe=lambda: dict(counters),
    )
    task_b.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task_b

    # The core assertion: A's counter must not have advanced AFTER its own
    # watchdog returned (task_a's own `finally` cancels A's loop before
    # task_a itself completes, so by the time task_a is done, A's counter
    # is final).
    assert counters["A"] == a_count_at_return, (
        "A's loop kept ticking after task_a (and therefore its own cancellation) completed"
    )
    # And the no-overlap property: if B's first tick has a timestamp,
    # it must not precede A's watchdog detecting the loss (both timestamps
    # taken on the SAME event loop / clock).
    if "t" in b_first_tick_at:
        assert b_first_tick_at["t"] >= a_watchdog_returned_at["t"], (
            "B ticked before A's watchdog had detected the lock loss -- a real double-run window"
        )


# ---------------------------------------------------------------------------
# The housekeeping group must retry a failed
# acquisition with backoff, log at ERROR, and never die silently.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_retries_a_failing_acquire_then_succeeds(monkeypatch, engine_a, caplog):
    """Injects ONE failing `hold_housekeeping_leader_lock` call, then lets
    the real one succeed — `_run_housekeeping_group` must log an ERROR for
    the failure and STILL go on to acquire successfully afterward,
    proving the task does not die on a transient error (the exact
    regression: without the retry, this single injected failure would
    end the whole task with NOTHING logged at all).
    """
    import backend.housekeeping as hk

    monkeypatch.setattr(hk, "_ACQUIRE_RETRY_BACKOFF_BASE_SECONDS", 0.01)
    monkeypatch.setattr(hk, "_ACQUIRE_RETRY_BACKOFF_CAP_SECONDS", 0.05)

    real_hold = hk.hold_housekeeping_leader_lock
    call_count = {"n": 0}

    async def flaky_hold(engine=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("simulated transient DB failure")
        return await real_hold(engine=engine_a)

    monkeypatch.setattr(hk, "hold_housekeeping_leader_lock", flaky_hold)

    ready = asyncio.Event()
    task = asyncio.create_task(hk._run_housekeeping_group(ready))
    try:
        with caplog.at_level(logging.ERROR, logger="backend.housekeeping"):
            await asyncio.wait_for(ready.wait(), timeout=2.0)
            # Bounded poll instead of a fixed sleep + single-shot assert
            # (same load sensitivity as) — wait
            # for the retry to have actually happened rather than
            # assuming 0.2s (with a 0.01s/0.05s monkeypatched backoff) is
            # always enough real wall time under CPU contention.
            await _poll_until_true(
                lambda: call_count["n"] >= 2,
                deadline_seconds=5.0,
                interval_seconds=0.1,
                description="the flaky hold to be retried after its injected failure",
                observe=lambda: dict(call_count),
            )

        error_records = [r for r in caplog.records if "acquisition failed" in r.getMessage()]
        assert error_records, "expected an ERROR line for the injected failure"
        assert call_count["n"] >= 2, "must have retried after the injected failure"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
