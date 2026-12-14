"""Genuine multi-connection concurrency tests for the automations ENGINE.

Every OTHER integration test exercises the engine through a
single session (real Postgres, but one connection at a time). The two
guarantees below can only be demonstrated with GENUINELY concurrent,
independent connections — a sequential "call A, then call B" test proves
nothing about either property, since nothing physically overlaps:

  1. **Double-run prevention** — the session-level PG advisory lock
     (``backend/services/_automations_lock.py``) must survive a run's OWN
     multiple internal commits, not just the FIRST one. A manual "Run now"
     that has already acquired the lock and is genuinely mid-run (paused
     AFTER at least one of its own commits — conversation creation) must
     block a concurrently-polling scheduler tick, on a SEPARATE connection,
     from running the SAME automation a second time; the scheduler must
     instead skip it and push its trigger step's ``next_run_at`` forward by
     one poll interval. A THIRD, independent probe connection directly
     confirms ``pg_try_advisory_lock`` returns False while the run is paused
     — proof the lock is genuinely held, not inferred from a side effect.

  2. **Claim exclusivity** — two schedulers polling at the same moment must
     claim DISJOINT sets of due trigger steps (``FOR UPDATE SKIP LOCKED``),
     never double-claiming the same step.

Both tests use their own freshly-created engines/connection pools per
"worker" (never sharing one with another worker in the same test) and are
guarded end-to-end by ``asyncio.wait_for`` — this repo has no pytest timeout
configured, so an unbounded wait here would hang the pre-commit hook forever
instead of failing cleanly.

⚠️ These tests use REAL, COMMITTED sessions on purpose (genuine
cross-connection concurrency needs genuinely committed state — the
transactional-rollback fixture every other integration test in this suite
relies on would defeat the whole point). Nothing here is rolled back
automatically, so every test cleans up what it commits in its own
``finally`` via ``_cleanup_committed_rows`` — see that helper's docstring
for the FK-safe deletion order. Skipping this is not merely untidy: a
leftover due trigger step from one test can make a LATER test's claim-query
assertions pass or fail based on stale, coincidental state (e.g. whether a
leftover row happens to still be "due" by wall-clock time) rather than on
the property actually under test — this is why
``test_claim_exclusivity_across_two_concurrent_connections`` also scopes its
coverage assertion to the step ids it created, not to whatever the claim
query happens to return globally.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from backend.automations import manual_run as manual_run_module
from backend.automations.scheduler import _claim_and_run_batch
from backend.constants import DEFAULT_AUTOMATION_SCHEDULER_INTERVAL_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AutomationBlockKind,
    AutomationStatus,
    StepRole,
)
from backend.db.models.automations import (
    Automation,
    AutomationInstance,
    AutomationInstanceStep,
    AutomationStep,
)
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.services._automations_engine import (
    claim_due_instance_trigger_steps,
    load_instance_for_blueprint,
)
from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
from backend.tests.integration.test_automation_engine_swap import (
    _fetch_trigger_step,
    _get_seeded_block,
    _make_graph_automation,
    _make_user_committed,
    _refresh_automation,
)

pytestmark = pytest.mark.default_own_automation_persona

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_RUNNER = "backend.automations.runner"

# Every concurrency wait in this file is bounded by this — see the module
# docstring's note. Generous (these are real DB round trips, not
# mocked), but any hang past this is itself the test failing loudly rather
# than wedging the suite.
CONCURRENCY_TIMEOUT = 30


@pytest.fixture(scope="module", autouse=True)
def seeded_blocks(_clean_slate):
    from backend.db.seed import seed_automation_blocks

    test_factory = async_sessionmaker(create_async_engine(ASYNC_URL), expire_on_commit=False)
    with patch("backend.db.seed.AsyncSessionLocal", test_factory):
        asyncio.run(seed_automation_blocks())


def _new_worker() -> tuple[AsyncEngine, async_sessionmaker]:
    """A brand-new engine + sessionmaker — a genuinely separate connection
    pool, standing in for a separate worker PROCESS (never shares a
    connection with any other worker created this way in the same test)."""
    engine = create_async_engine(ASYNC_URL)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _cleanup_committed_rows(maker: async_sessionmaker, *, user_ids: set[uuid.UUID]) -> None:
    """Delete every row a test in this file committed, in FK-safe order.

    These tests deliberately use REAL, COMMITTED sessions (not the
    transactional-rollback fixture every other integration test in this
    suite relies on) — that is the whole point, genuine cross-connection
    concurrency needs genuinely committed state. Nothing rolls this back
    automatically, so every test MUST call this from its own ``finally``, or
    rows accumulate across runs (measured before this fix: 9 automations, 11
    steps, 9 users, 2 conversations, 3 messages, 1 audit row left
    behind by a single test session).

    Order matters: ``AuditEvent.user_id`` (table ``audit_tool_calls``)
    carries no ``ON DELETE`` action — an append-only audit table is
    deliberately never auto-cascaded away — so those rows must be deleted
    before the ``User`` row they reference. ``Automation``/``Conversation``
    (and, transitively, ``AutomationStep``/``AutomationEdge``/
    ``AutomationPath``/``Message``) all cascade automatically from the
    ``User`` delete (``users.id ON DELETE CASCADE`` on both
    ``automations.user_id`` and ``conversations.user_id``), so nothing else
    needs an explicit delete here. Both deletes run as Core ``delete()``
    statements in ONE transaction, never ORM ``session.delete()``/cascade
    collection (which the unit-of-work could reorder) — so the dependency
    order above is exactly the order Postgres sees.
    """
    if not user_ids:
        return
    async with maker() as session:
        if user_ids:
            await session.execute(delete(AuditEvent).where(AuditEvent.user_id.in_(user_ids)))
            await session.execute(delete(User).where(User.id.in_(user_ids)))
        await session.commit()


def _patched_slow_supervisor(pause_event: asyncio.Event, reached_event: asyncio.Event, calls: list):
    """Like ``test_automation_engine_swap.py``'s ``_patched_supervisor``, but
    sets *reached_event* the instant the ai_step dispatch call is reached
    (proof the run reached the LLM-call step — i.e. it is genuinely mid-run,
    past its own conversation-creation commit) and then blocks on
    *pause_event* until the test releases it. *calls* records one entry per
    invocation, so the test can assert exactly how many runs actually
    reached dispatch. Patches ``run_free_prompt_step`` (was ``Supervisor`` before ai_step stopped
    calling ``Supervisor.run`` directly); the seeded "Daily Digest" ai_step block is
    ``source=free_prompt``."""
    from backend.agents.supervisor import SupervisorResult

    async def _run(*args, **kwargs):
        calls.append(1)
        reached_event.set()
        await asyncio.wait_for(pause_event.wait(), timeout=CONCURRENCY_TIMEOUT)
        return SupervisorResult(response="paused-then-done", persona_name="email")

    return patch(f"{_RUNNER}.run_free_prompt_step", AsyncMock(side_effect=_run))


async def _drain_pending_tasks() -> None:
    """Let any fire-and-forget task still in flight (e.g.
    ``write_audit_event``'s own ``asyncio.create_task`` — see
    ``backend/telemetry/writer.py``) finish before this test cleans up its
    committed rows. Without this, a background audit-row insert can race the
    test's own DELETE: either it loses the race and leaves an orphaned row
    the next test run has to contend with, or it runs AFTER the user row is
    already gone and logs a harmless-but-noisy FK-violation exception."""
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_double_run_prevented_across_manual_and_scheduled_workers():
    """A manual run already holding the advisory lock, genuinely
    mid-run on its OWN connection, must block a concurrently-polling
    scheduler tick (a SEPARATE connection) from running the same automation
    — the scheduler must skip it and push its trigger step's next_run_at
    forward. A third, independent connection directly proves the lock is
    held throughout — including across the run's own internal commits, not
    just its first one."""
    engine_a, maker_a = _new_worker()  # worker A: the manual run
    engine_b, maker_b = _new_worker()  # worker B: the scheduler tick
    engine_probe, maker_probe = _new_worker()  # independent probe connection
    user_ids: set[uuid.UUID] = set()
    try:
        chat_block = await _get_seeded_block(maker_a, AutomationBlockKind.DELIVERY, "chat")
        user = await _make_user_committed(maker_a)
        user_ids = {user.id}
        automation = await _make_graph_automation(maker_a, user.id, delivery_block=chat_block)

        pause_event = asyncio.Event()
        reached_event = asyncio.Event()
        supervisor_calls: list = []

        with _patched_slow_supervisor(pause_event, reached_event, supervisor_calls):
            # --- Worker A: acquire the lock synchronously on its OWN
            # connection, exactly like start_manual_run does (the lock is now keyed on the
            # INSTANCE's id, not the blueprint's), then run in the background so the test can
            # observe it mid-flight.
            #
            # `instance` is loaded via `db_a` ITSELF — not a separate,
            # already-closed session — mirroring exactly what
            # `start_manual_run` does for real (`db = session_factory();
            # instance = await load_instance_for_blueprint(db, automation_id)`
            # on the SAME session). An earlier version
            # of this test loaded `instance` on its own short-lived session
            # and handed the resulting DETACHED object to
            # `_execute_manual_run(db_a, ...)` — `run_graph`'s mutations
            # (`instance.status`/`.last_run_at`/...) landed on an object
            # `db_a`'s unit of work never knew about, so `db_a.commit()`
            # silently dropped them. earlier assertions never caught this —
            # they read `automation.last_run_at`, which (fetched fresh via
            # `db_a` inside `_execute_manual_run`) genuinely was tracked and
            # committed correctly, via the (now-dropped) write-through
            # column — masking the very bug this fix closes.
            db_a = maker_a()
            instance = await load_instance_for_blueprint(db_a, automation.id)
            acquired = await try_acquire_run_lock(db_a, instance.id)
            assert acquired is True, "worker A must win the lock — nothing else is running yet"

            manual_task = asyncio.create_task(
                manual_run_module._execute_manual_run(db_a, automation.id, instance, instance.id)
            )
            try:
                # Wait until worker A's run has genuinely reached the
                # Supervisor call. By this point run_graph has ALREADY
                # committed at least once (conversation creation) and
                # _execute_ai_step has committed again (the persisted user
                # message) — so the probe below proves the lock spans
                # MULTIPLE commits, not merely the claim transaction.
                await asyncio.wait_for(reached_event.wait(), timeout=CONCURRENCY_TIMEOUT)

                # --- Probe: a THIRD, independent connection cannot take the
                # lock while worker A holds it. There is no row-level lock
                # in play at all here (a manual run never claims a row) —
                # this is a direct proof of the SESSION-LEVEL advisory lock.
                async with maker_probe() as probe_db:
                    probe_acquired = await try_acquire_run_lock(probe_db, instance.id)
                    if probe_acquired:
                        # Only reached if the lock is broken — release
                        # what we took so the test doesn't leak it.
                        await release_run_lock(probe_db, instance.id)
                    assert probe_acquired is False, (
                        "a second connection acquired the advisory lock while "
                        "worker A's run was still in flight (past its own "
                        "internal commits) — the lock did not survive them"
                    )

                # --- Worker B: an independently-polling scheduler tick, on
                # its own connection, claims the SAME due trigger step (no
                # row-lock contention here — a manual run never takes
                # AutomationStep's row lock) but must fail to acquire the
                # advisory lock and push next_run_at forward instead of
                # running the automation a second time.
                before = datetime.now(UTC)
                await asyncio.wait_for(
                    _claim_and_run_batch(db_factory=maker_b), timeout=CONCURRENCY_TIMEOUT
                )

                trigger_step = await _fetch_trigger_step(maker_b, automation.id)

                assert trigger_step.next_run_at is not None, (
                    "the scheduler must have pushed next_run_at forward, not left it cleared/unset"
                )
                assert trigger_step.next_run_at > before + timedelta(
                    seconds=DEFAULT_AUTOMATION_SCHEDULER_INTERVAL_SECONDS - 5
                ), "next_run_at was not pushed forward by roughly one poll interval"

                # Exactly one run reached the Supervisor — worker B was
                # refused the lock BEFORE ever calling run_automation, so it
                # never got there a second time.
                assert supervisor_calls == [1], (
                    f"expected exactly one Supervisor call (worker A's), got "
                    f"{len(supervisor_calls)} — the automation ran twice"
                )
            finally:
                pause_event.set()
                await asyncio.wait_for(manual_task, timeout=CONCURRENCY_TIMEOUT)

        # --- After worker A's run completes (and its finally releases the
        # lock), the lock must be free again.
        async with maker_probe() as probe_db2:
            reacquired = await try_acquire_run_lock(probe_db2, instance.id)
            assert reacquired is True, "the lock was not released after the run completed"
            await release_run_lock(probe_db2, instance.id)

        refreshed = await _refresh_automation(maker_a, automation.id)
        assert refreshed.status == AutomationStatus.ACTIVE
        assert refreshed.last_run_at is not None
    finally:
        # Cleanup runs regardless of pass/fail so nothing this test commits
        # (automation, steps, edges, monitoring + delivery conversations,
        # messages, the audit row) lingers for the next test/run. See
        # _cleanup_committed_rows's docstring for the measured leftovers
        # before this fix and why order matters.
        await _drain_pending_tasks()
        await _cleanup_committed_rows(maker_a, user_ids=user_ids)
        await engine_a.dispose()
        await engine_b.dispose()
        await engine_probe.dispose()


@pytest.mark.asyncio
async def test_claim_exclusivity_across_two_concurrent_connections():
    """Two independent connections issue ``claim_due_instance_trigger_steps``
    (the claim grain moved from ``automation_steps`` to
    ``automation_instance_steps``, one level below) at the same moment
    against the SAME batch of due INSTANCE trigger steps. PostgreSQL's
    ``FOR UPDATE SKIP LOCKED`` must partition them: every instance-step goes
    to AT MOST one connection's result, and — since SKIP LOCKED means "give
    this one to whoever else has it", never "drop it" — the union of both
    results must cover every instance-step THIS TEST created exactly once.

    The claim query is deliberately global (not scoped to this test's own
    automations — that mirrors production, where the scheduler claims
    whatever is due across every automation), so the coverage assertion
    below intersects each claimed set with this test's OWN 8 instance-step
    ids rather than asserting equality against the raw claimed sets: any
    other due step in the same database at claim time (a neighbour test
    that has not yet cleaned up, e.g.) must not make this test flaky. The
    disjointness assertion, by contrast, is intentionally left UNSCOPED —
    "no instance-step is claimed by both connections" is a real invariant
    for every row, not just this test's own, and scoping it would hide a
    genuine double-claim on someone else's row just as easily as on ours.
    """
    engine_a, maker_a = _new_worker()
    engine_b, maker_b = _new_worker()
    user_ids: set[uuid.UUID] = set()
    try:
        trigger_block = await _get_seeded_block(maker_a, AutomationBlockKind.TRIGGER, "scheduled")

        instance_step_ids: set[uuid.UUID] = set()
        for _ in range(8):
            user = await _make_user_committed(maker_a)
            user_ids.add(user.id)
            due_at = datetime.now(UTC) - timedelta(minutes=1)
            async with maker_a() as session:
                automation = Automation(
                    user_id=user.id,
                    display_name="Claim exclusivity test",
                )
                session.add(automation)
                await session.flush()
                step = AutomationStep(
                    automation_id=automation.id,
                    block_id=trigger_block.id,
                    role=StepRole.TRIGGER,
                    position=0,
                    params={"interval_seconds": 3600},
                )
                session.add(step)
                await session.flush()
                # The claim query reads
                # automation_instance_steps, not automation_steps directly —
                # a step with no instance/instance-step row is never due, and
                # next_run_at only ever lives on the instance-step now.
                instance = AutomationInstance(
                    blueprint_id=automation.id,
                    user_id=user.id,
                    status=AutomationStatus.ACTIVE,
                    enabled=True,
                )
                session.add(instance)
                await session.flush()
                instance_step = AutomationInstanceStep(
                    instance_id=instance.id,
                    step_id=step.id,
                    params=step.params,
                    next_run_at=due_at,
                )
                session.add(instance_step)
                await session.commit()
                await session.refresh(instance_step)
                instance_step_ids.add(instance_step.id)

        # Pre-open (and pre-warm, via a trivial round trip) both connections
        # BEFORE racing the claim itself, so the two SELECT ... FOR UPDATE
        # SKIP LOCKED statements are issued back-to-back with no
        # connection-setup skew between them — maximising the chance they
        # genuinely overlap inside Postgres, which is exactly the condition
        # SKIP LOCKED has to handle correctly.
        db_a = maker_a()
        db_b = maker_b()
        try:
            await db_a.execute(text("SELECT 1"))
            await db_b.execute(text("SELECT 1"))

            now = datetime.now(UTC)
            claimed_a, claimed_b = await asyncio.wait_for(
                asyncio.gather(
                    claim_due_instance_trigger_steps(db_a, now, limit=8),
                    claim_due_instance_trigger_steps(db_b, now, limit=8),
                ),
                timeout=CONCURRENCY_TIMEOUT,
            )
            ids_a = {s.id for s in claimed_a}
            ids_b = {s.id for s in claimed_b}

            assert ids_a.isdisjoint(ids_b), (
                f"the same instance-step(s) were claimed by BOTH concurrent "
                f"connections — SKIP LOCKED did not prevent a double claim: "
                f"overlap={ids_a & ids_b}"
            )
            own_a = ids_a & instance_step_ids
            own_b = ids_b & instance_step_ids
            assert own_a | own_b == instance_step_ids, (
                "the two claims together did not cover every instance-step "
                f"THIS TEST created exactly once — claimed={own_a | own_b}, "
                f"expected={instance_step_ids} (raw claims: a={ids_a}, b={ids_b})"
            )
        finally:
            # Never committed — release the row locks cleanly.
            await db_a.rollback()
            await db_b.rollback()
            await db_a.close()
            await db_b.close()
    finally:
        await _cleanup_committed_rows(maker_a, user_ids=user_ids)
        await engine_a.dispose()
        await engine_b.dispose()
