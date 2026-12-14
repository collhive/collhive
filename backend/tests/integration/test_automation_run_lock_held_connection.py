"""The run lock survives the whole run.

Every OTHER integration test that exercises the scheduler
(``_claim_and_run_batch``) or the manual-run trigger (``start_manual_run``)
passes its own ``db_factory``/``session_factory`` override — a fully-mocked
fake, or a dedicated per-test engine (its own docstring on why: "no test in
this repo can currently observe pool connection migration", per the
"Why no test catches it" section there). This file is the ONE place that
deliberately does NOT override either — it exercises the PRODUCTION default
path (``backend.services._session.held_connection_session`` /
``open_held_connection_session``), against ``backend.db.session``'s own
module-level engine, under simulated "the pool has served other requests"
load (the original bug report) — the one condition the bug actually
depended on, and the one condition no other test in this repo creates.

**How the load is simulated, deterministically:** ``_prewarm_pool`` opens
``PREWARM_CONNECTIONS`` genuinely distinct physical connections
CONCURRENTLY (``asyncio.gather`` — sequential open/close would just reuse
the one idle connection each time and prove nothing) and returns them all
to the pool before the run starts. SQLAlchemy's pool checkout/checkin
discipline is FIFO (confirmed empirically against this repo's pinned
version), so a session that (bug) checks its own
connection back into the pool on every ``commit()`` then cycles
round-robin through these pre-warmed, ALIVE, idle connections on each
subsequent statement, rather than trivially reusing itself the way a
single-consumer pool with nothing else in it always does. This is
DELIBERATELY not "invalidate the connection on checkin" (an earlier version
of this file tried that): invalidating closes the physical connection, and
Postgres releases a session-level advisory lock the moment its connection
closes (see ``backend/services/_automations_lock.py``'s own docstring: "...
released only by an explicit pg_advisory_unlock call, OR IF THE CONNECTION
ITSELF IS DROPPED") — so an invalidate-based churner accidentally
self-heals the very bug it exists to reproduce, by releasing the stranded
lock as a side effect of tearing down the connection that stranded it. A
background-task churner (raced concurrently instead of pre-warmed) was
tried too and reproduces the bug the way it happens in production, but only
probabilistically — whether the run's next checkout actually receives a
different physical connection than the one it just released depends on
exact ``asyncio`` scheduling order, which (recorded during this fix's own
mutation-proof) caught the scheduler path's mutation only some of the time.
Pre-warming avoids both problems: the extra connections are never closed
(they stay genuinely alive in the pool, exactly like real concurrent
traffic that finished its own request and went idle) and the round-robin
they force is deterministic, not raced. Harmless to the FIX: held-connection
code (``held_connection_session`` / ``open_held_connection_session``) opens
and holds its OWN connection for the run's whole duration and never touches
the pool again until the very end, so how many other idle connections sit
in the pool makes no difference to it.

⚠️ SAFETY: these tests exercise the code paths that use
``backend.db.session.engine`` (the production module-level singleton,
built once at import time from the ``DATABASE_URL`` env var — see that
module) and ``backend.services._session``'s own ``_engine`` reference (a
SEPARATE name, bound at ITS import time — patching one does not patch the
other). Rather than requiring ``DATABASE_URL`` to already be exported to
the same database as ``TEST_DATABASE_URL_ASYNC`` (an earlier version of
this file asserted exactly that and errored out on CI, which deliberately
does not set ``DATABASE_URL`` at all — see the comment in
``ci.yml``), ``_rebind_engine_to_test_db`` below REBINDS both module
attributes to a fresh engine on ``TEST_DATABASE_URL_ASYNC`` for the
duration of each test, the same ``monkeypatch.setattr(db_session, "engine",
...)`` pattern ``test_startup_probe.py``'s ``default_engine`` fixture uses.
This removes the environment coupling entirely — these tests exercise the
SAME held-connection code paths (``held_connection_session`` /
``open_held_connection_session``) whether or not ``DATABASE_URL`` happens
to be set, and never touch the default ``collhive`` database (see
``backend/db/constants.py``'s ``DEFAULT_DB_URL_ASYNC``, and docs/claude-roles/CLAUDE-CODER.md's
standing "never touch the dev DB" rule) regardless.

Reuses ``test_automation_manual_run.py``'s committed-automation helpers
(``_make_committed_automation``, ``_fetch_instance``, ``_fetch_instance_step``,
``_patched_supervisor``, ``_drain_background_tasks``) rather than
duplicating them — same pattern ``test_automation_engine_concurrency.py``
already uses for its own imports from ``test_automation_engine_swap.py``.
Like both of those files' own Group-B/concurrency tests, this file commits
real rows on purpose and does not roll them back — ``_clean_slate`` (module-
scoped, autouse, in conftest) truncates before this file's tests run, and
nothing here needs isolation FROM its own earlier tests (each assertion is
scoped to the specific automation instance it created, never to "what the
scheduler claimed globally" — see test_automation_engine_concurrency.py's
own docstring for why that matters here too).

Mutation proof (recorded here per docs/claude-roles/CLAUDE-CODER.md, not automated): reverting
``backend.services._session.held_connection_session``/
``open_held_connection_session`` to build a plain, engine-bound session
(``AsyncSessionLocal()``, no ``bind=conn``) makes every test below go red.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from backend.automations import manual_run as manual_run_module
from backend.automations.scheduler import _claim_and_run_batch
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC, StepRole
from backend.db.models.automations import AutomationInstanceStep
from backend.tests.fixtures.caplog_records import own_records
from backend.tests.integration.test_automation_manual_run import (
    _RUNNER,
    _drain_background_tasks,
    _fetch_instance,
    _fetch_instance_step,
    _make_committed_automation,
    _patched_supervisor,
)

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# Deliberately a PRIME, not a round number. The round-robin this forces
# (see _prewarm_pool below) means a session that checks its connection back
# into the pool on every commit() cycles through PREWARM_CONNECTIONS
# distinct physical connections — so if the number of checkout/checkin
# cycles between an acquire and its release happens to be an exact
# multiple of PREWARM_CONNECTIONS, the release lands back on the SAME
# connection the acquire used PURELY BY MODULAR COINCIDENCE, masking the
# bug this file exists to catch. Confirmed empirically while writing this
# fix's own mutation-proof: 4 (dividing the scheduler path's own 12
# checkouts-per-tick exactly 3 times) let the mutated code pass every test
# in this file; 5 or 7 (neither a divisor of 12) reliably caught it. A
# prime larger than any plausible per-run checkout count is the cheapest
# guard against this coincidence recurring if the runner's own commit
# count ever changes.
PREWARM_CONNECTIONS = 7


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


@pytest_asyncio.fixture(autouse=True)
async def _rebind_engine_to_test_db(monkeypatch):
    """Rebind BOTH ``backend.db.session.engine`` and
    ``backend.services._session``'s own ``_engine`` reference (a SEPARATE
    name, bound at THAT module's import time via
    ``from backend.db.session import engine as _engine`` — patching
    ``db_session.engine`` alone does not reach it) to a fresh engine on
    ``TEST_DATABASE_URL_ASYNC``, for exactly this test's duration. See the
    module docstring's SAFETY note for why:
    the tests must not assert that ``DATABASE_URL`` is already exported to
    match, since CI (``ci.yml``) deliberately does not set it. Rebinding
    removes that environment coupling — ``held_connection_session`` and
    ``open_held_connection_session`` read ``_engine`` at CALL time (a plain
    module-level name lookup, not a value captured at import time), so
    they transparently pick up whichever engine is currently bound.

    A fresh engine per test also replaces the earlier separate
    ``_dispose_production_engine_pool`` fixture's job: that fixture existed
    because pytest-asyncio hands each test function its OWN event loop, and
    asyncpg connections are bound to the loop that created them, so reusing
    ONE process-wide engine across tests broke on the second test ("got
    Future attached to a different loop"). A brand-new engine constructed
    HERE, inside this test's own loop, and disposed at teardown, never
    faces that problem in the first place — mirrors
    ``test_startup_probe.py``'s ``default_engine`` fixture pattern exactly
    (see that file's own docstring for the identical reasoning).
    """
    import backend.db.session as db_session
    import backend.services._session as session_module

    engine = create_async_engine(ASYNC_URL)
    test_session_local = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(session_module, "_engine", engine)
    # Also rebind the NAME `AsyncSessionLocal` as `_session.py` itself
    # imported it (`from backend.db.session import AsyncSessionLocal`,
    # captured once at THAT module's own import time — patching
    # `db_session.AsyncSessionLocal` does not reach it, the identical
    # "patch-where-imported" hazard as `_engine` above, see conftest's own
    # `patch_app_db_session` docstring for the general version of this
    # rule). Nothing in the PRODUCTION fix (`held_connection_session` /
    # `open_held_connection_session`) reads this name — both use `_engine`
    # directly — but a MUTATION-PROOF run that temporarily reverts either
    # function back to calling `AsyncSessionLocal()` directly (the
    # earlier shape) needs it bound to the TEST database too, or the
    # reverted code silently queries the default `collhive` database instead
    # (without this line, a reverted `held_connection_session` produces an
    # unrelated `InternalStateError` — object not found in the wrong database — not
    # the intended stranded-lock failure, and a reverted
    # `open_held_connection_session` could even pass by accident, since
    # its session then churns an ENTIRELY DIFFERENT, unwarmed pool where
    # nothing contends for the connection). `db_session.AsyncSessionLocal`
    # itself is deliberately left untouched — conftest's own session-scoped
    # `patch_app_db_session` already owns that name for the whole suite.
    monkeypatch.setattr(session_module, "AsyncSessionLocal", test_session_local)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def maker():
    """A dedicated engine for SEEDING/ASSERTING only — never for the run
    itself. The run always goes through the PRODUCTION default (this file's
    whole point); this fixture is only used to set up and read back
    committed rows, the same role ``session_factory`` plays in
    ``test_automation_manual_run.py``'s Group B."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _prewarm_pool(engine: AsyncEngine, count: int = PREWARM_CONNECTIONS) -> None:
    """See the module docstring's "How the load is simulated" section.

    Opens *count* genuinely distinct physical connections CONCURRENTLY and
    returns every one of them to *engine*'s pool, alive and idle, before
    the caller does anything else. Must be awaited fresh in EVERY test (the
    per-test ``_rebind_engine_to_test_db`` fixture hands each test a BRAND
    NEW engine and disposes it at teardown, so nothing pre-warmed here
    survives into the next test — by design, since a leftover connection
    from a DIFFERENT event loop cannot be reused either).
    """

    async def _open() -> object:
        return await engine.connect()

    conns = await asyncio.gather(*[_open() for _ in range(count)])
    for conn in conns:
        await conn.close()


async def _force_trigger_due(maker: async_sessionmaker, automation_id: uuid.UUID, when) -> None:
    """Directly push the trigger INSTANCE step's cursor back into the past
    on a SEPARATE, freshly-opened session — simulating a real interval
    having elapsed, so a second scheduler tick sees it as due again."""
    step = await _fetch_instance_step(maker, automation_id, StepRole.TRIGGER)
    async with maker() as s:
        db_step = await s.get(AutomationInstanceStep, step.id)
        db_step.next_run_at = when
        await s.commit()


@pytest.mark.asyncio
async def test_held_connection_pid_stable_and_release_succeeds_under_pool_churn(caplog):
    """(a) The production session factory + pool, pre-warmed to simulate
    "the pool has served other requests" between the run's own commits: the
    backend pid observed after each commit is stable across the whole run,
    and ``release_run_lock`` succeeds (no stranded-lock ERROR log) — the
    exact reproduction from the original bug report, now against the FIXED
    code."""
    from backend.db.session import engine as production_engine
    from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
    from backend.services._session import (
        close_held_connection_session,
        open_held_connection_session,
    )

    await _prewarm_pool(production_engine)

    instance_id = uuid.uuid4()
    db, conn = await open_held_connection_session()
    try:
        acquired = await try_acquire_run_lock(db, instance_id)
        assert acquired is True

        pids: list[int] = []
        for _ in range(6):
            result = await db.execute(text("SELECT pg_backend_pid()"))
            pids.append(result.scalar())
            await db.commit()

        assert len(set(pids)) == 1, f"backend pid migrated across the run's own commits: {pids}"

        with caplog.at_level(logging.ERROR, logger="backend.services._automations_lock"):
            await release_run_lock(db, instance_id)
        error_records = [
            r
            for r in own_records(caplog, "backend.services._automations_lock")
            if r.levelno >= logging.ERROR
        ]
        messages = [r.getMessage() for r in error_records]
        assert not error_records, f"release_run_lock logged a stranded-lock error: {messages}"
    finally:
        await close_held_connection_session(db, conn)


@pytest.mark.asyncio
async def test_scheduled_tick_after_completed_run_is_not_refused(maker):
    """(b) The user-visible bug, scheduler side: a full scheduled run
    followed by a second tick for the SAME automation must NOT be refused
    (a stranded lock from tick 1 would make ``try_acquire_run_lock`` in
    tick 2 return False, logging "already running elsewhere" and pushing
    ``next_run_at`` forward WITHOUT ever running again)."""
    past = datetime.now(UTC) - timedelta(minutes=1)
    user, automation = await _make_committed_automation(maker, next_run_at=past)

    from backend.db.session import engine as production_engine

    await _prewarm_pool(production_engine)
    with _patched_supervisor():
        await _claim_and_run_batch()  # tick 1 — NO db_factory override: production default
    await _drain_background_tasks()

    instance_1 = await _fetch_instance(maker, automation.id)
    assert instance_1.last_run_at is not None, "tick 1 must have actually run the automation"

    # A real interval elapsing, simulated: push the cursor back into the past.
    await _force_trigger_due(maker, automation.id, datetime.now(UTC) - timedelta(minutes=1))

    await _prewarm_pool(production_engine)
    with _patched_supervisor():
        await _claim_and_run_batch()  # tick 2 — same automation, same instance/lock key
    await _drain_background_tasks()

    instance_2 = await _fetch_instance(maker, automation.id)
    assert instance_2.last_run_at is not None
    assert instance_2.last_run_at > instance_1.last_run_at, (
        "tick 2 must have run again — a stranded lock from tick 1 would have refused it "
        "silently (logged as 'already running elsewhere') and left last_run_at unchanged"
    )


@pytest.mark.asyncio
async def test_manual_run_after_completed_run_is_not_refused(maker):
    """(c) The user-visible bug, manual-run side: a second "Run now" click
    right after the first run completed must NOT be refused."""
    user, automation = await _make_committed_automation(maker)

    from backend.db.session import engine as production_engine

    # No session_factory override anywhere below: exercises
    # start_manual_run's real production default
    # (backend.services._session.open_held_connection_session, gated on the
    # `session_factory is _DEFAULT_SESSION_FACTORY` sentinel).
    await _prewarm_pool(production_engine)
    with _patched_supervisor():
        started_1 = await manual_run_module.start_manual_run(automation.id)
        assert started_1 is True
        await _drain_background_tasks()

    instance_1 = await _fetch_instance(maker, automation.id)
    assert instance_1.last_run_at is not None, "run 1 must have actually run"

    await _prewarm_pool(production_engine)
    with _patched_supervisor():
        started_2 = await manual_run_module.start_manual_run(automation.id)
        assert started_2 is True, (
            "a stranded lock from run 1 would refuse run 2 with started=False — "
            "this is the exact user-visible bug on the manual-run path"
        )
        await _drain_background_tasks()

    instance_2 = await _fetch_instance(maker, automation.id)
    assert instance_2.last_run_at is not None
    assert instance_2.last_run_at > instance_1.last_run_at


@pytest.mark.asyncio
async def test_manual_run_that_raises_mid_run_still_releases_lock(maker):
    """(d) Failure path: a run that raises mid-way must still release its
    lock (and close its own held connection) — not just the happy path.
    ``_execute_manual_run``'s ``finally`` runs the release/close
    unconditionally, so this proves it actually does under a real failure,
    not only in the mocked unit tests that assert the code path exists."""
    user, automation = await _make_committed_automation(maker)

    from backend.db.session import engine as production_engine

    await _prewarm_pool(production_engine)
    with patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=RuntimeError("boom"))):
        started_1 = await manual_run_module.start_manual_run(automation.id)
        assert started_1 is True
        await _drain_background_tasks()

    # Whether run_graph's own internal error handling swallowed the
    # RuntimeError (marking the run/instance 'error') or let it escape to
    # _execute_manual_run's own except block, its `finally` must have run
    # either way — the real proof is that the SAME lock key is free again.
    await _prewarm_pool(production_engine)
    with _patched_supervisor():
        started_2 = await manual_run_module.start_manual_run(automation.id)
        assert started_2 is True, (
            "run 1's lock must have been released on its OWN held connection despite "
            "the mid-run failure — a stranded lock here would refuse run 2 forever"
        )
        await _drain_background_tasks()

    instance_2 = await _fetch_instance(maker, automation.id)
    assert instance_2.last_run_at is not None, "run 2 must have actually completed"
