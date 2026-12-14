"""Manual "Run now" / webhook "off-scheduler" trigger for an automation.

Called from ``POST /api/automations/{id}/run`` (backend/api/automations.py,
``trigger=AutomationTrigger.MANUAL``, the default) and from
``POST /api/automations/webhooks/{webhook_id}``
(backend/api/automation_webhooks.py, ``trigger=AutomationTrigger.WEBHOOK`` +
``extra_context={"webhook_payload": ...}``). Both are "off-scheduler" starts
that reuse ``backend.automations.runner.run_automation`` — this module adds
only things run_automation itself doesn't do:

  1. The concurrency guard — the same PG advisory lock the scheduler takes
     (backend.services._automations_lock), so a manual click can never race a
     scheduled tick (or another manual click) on the same automation.
  2. Background execution — the run (LLM + tool calls, can take tens of
     seconds) happens off the HTTP request, which returns 202 immediately.

**This module's runs execute on the WEB tier, never on a `worker` process
.** Both call sites above
are HTTP routes (`backend/api/automations.py`, `backend/api/
automation_webhooks.py`); a `worker` process (`python -m backend.worker`)
serves no HTTP at all, so `_in_flight` below is always empty there. This
is the reconciled version of a contradiction the first cut of the
concurrency cap shipped:
`backend/constants.py`'s pool-sizing comment claimed manual/
webhook runs "can land on the same process" as the `worker`'s `scheduler`
role, while this module's own docstring said the opposite — the SIZING
was applied to the tier with concurrency 1 (the scheduler's own claim
batch, sequential) and withheld from the tier with genuinely unbounded
concurrency (this one). Fixed two ways, both in this module:
`RUN_CONCURRENCY_LIMIT` bounds how many runs this WEB-tier process may
have in flight at once (checked FIRST, before any DB work, in
`start_manual_run` below — a capacity limit, not the per-automation
conflict `try_acquire_run_lock` already guards), and
`backend/db/session.py::_resolve_pool_size` sizes the web/`all` tier's
pool from that same constant instead of the `worker`-shaped formula the
first cut used everywhere.

Session lifetime
-----------------
The lock, the run, and the unlock are all intended to happen on the SAME
AsyncSession/connection. That intention is
a reliable guarantee for the real, production call path: when *session_factory*
is left at its default (``_DEFAULT_SESSION_FACTORY``), ``start_manual_run``
does NOT call it at all — it instead calls
``backend.services._session.open_held_connection_session()``, which opens
and holds ONE ``AsyncConnection`` from the production engine and binds the
run's session to it for the run's entire lifetime, rather than the plain
engine-bound ``AsyncSessionLocal`` that used to let the session silently
migrate connections across the run's several ``commit()`` calls (see
``backend/services/_automations_lock.py``'s docstring for the failure mode
this caused, and ``open_held_connection_session``'s own docstring for why
``commit()`` staying a real commit is exactly what preserves the run's
crash-safety design). Either way, that session must survive past the HTTP
request that started it — unlike ``scheduler.py``'s sibling
``held_connection_session`` (an ``async with``-shaped context manager, fine
for the scheduler's own single-coroutine batch loop), this module cannot use
a plain context manager: its ``__aexit__`` would close the connection before
the background task this function spawns and returns from ever got to use
it. That is exactly why ``open_held_connection_session()`` returns the raw
``(session, connection)`` pair instead — the CALLER (``start_manual_run``,
then ``_execute_manual_run``) owns closing both explicitly. So this module
always ends up owning its OWN session, independent of
the request-scoped session FastAPI injects via ``Depends(get_db)`` — that one
is torn down when the request finishes, before a detached background task
would get a chance to use it.

``session_factory`` is a plain callable returning an ``AsyncSession`` (not a
context manager) because the background task, not the caller, must own its
close — see ``start_manual_run``. It's threaded through as a parameter
(rather than importing ``AsyncSessionLocal`` directly at every call site) so
tests can point it at the same session a test's fixtures use — the exact
pattern already used for ``backend.automations.scheduler._claim_and_run_batch``'s
``db_factory`` parameter. **Every test override bypasses the held-connection
default entirely** (``start_manual_run`` only takes the
``open_held_connection_session()`` path when ``session_factory is
_DEFAULT_SESSION_FACTORY`` — see that function's docstring) — a test's own
``session_factory`` is used exactly as before (a bare, engine-bound session,
no held-connection guarantee, which is fine: none of those tests exercise or
assert on connection identity).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import UUID

from backend.automations.rerun import RerunPlan
from backend.automations.runner import run_automation
from backend.constants import LOOP_SHUTDOWN_TIMEOUT_SECONDS, RUN_CONCURRENCY_LIMIT
from backend.db.constants import AutomationTrigger
from backend.services._automations_engine import (
    get_automation_by_id,
    get_instance_by_id,
    load_instance_for_blueprint,
)
from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
from backend.services._automations_run_state import get_run_state
from backend.services._session import (
    close_held_connection_session,
    get_default_session_factory,
    open_held_connection_session,
)
from backend.services.errors import ConflictError, InternalStateError, TooManyRunsInFlightError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

    from backend.db.models.automations import AutomationInstance

logger = logging.getLogger(__name__)

# Keep a strong reference to every in-flight manual-run task. asyncio only
# holds a WEAK reference to a task once created (see the asyncio.create_task
# docs) — without this, a task can be garbage-collected mid-run if nothing
# else references it, which a detached "fire and forget" background task
# otherwise never would.
_in_flight: set[asyncio.Task] = set()

# Slots reserved by a `start_manual_run` call that has passed the
# RUN_CONCURRENCY_LIMIT check but has not yet registered its real Task in
# `_in_flight`. `len(_in_flight)` alone is
# NOT enough to gate admission: between the check and `_in_flight.add(task)`
# sit four `await`s (pool checkout, instance lookup, lock acquire), and
# under CONCURRENT arrivals every one of N simultaneous callers reads the
# same stale `len(_in_flight)` in that window and none gets rejected — the
# check-then-act race (24 concurrent
# triggers against a limit of 8 admitted 20, exhausting the pool with zero
# 429s). Incrementing this counter is the LAST synchronous statement before
# the check — no `await` in between — so it closes the race: a second
# caller arriving before the first yields control sees the incremented
# count immediately, exactly like an `asyncio.Semaphore` acquired
# non-blockingly. Decremented in `start_manual_run`'s `finally`, which runs
# on every exit path (including the two failure-after-reservation paths:
# no instance row, lock already held) so a start that fails after
# reserving never leaks a slot. Deliberately a SEPARATE counter from
# `_in_flight` rather than a placeholder inserted into `_in_flight` itself:
# `_in_flight`'s contract (see `request_cancel_in_flight_runs`) is a set of
# real `asyncio.Task` objects that shutdown calls `.cancel()` on — a
# placeholder sentinel would need to fake that interface, and existing
# whitebox tests populate `_in_flight` directly with plain `MagicMock()`
# placeholders to simulate "already at capacity", which this counter (0 by
# default, so `len(_in_flight)` alone still governs those tests) leaves
# untouched.
_pending_reservations = 0


def request_cancel_in_flight_runs() -> list[asyncio.Task]:
    """Request cancellation of every manual/webhook run currently in
    flight, and return the tasks WITHOUT waiting for them (split out of
    `cancel_in_flight_runs` below for the shutdown budget).

    The caller (`backend/main.py`'s lifespan, `backend/worker.py`'s signal
    handler) folds the returned tasks into the SAME bounded
    `asyncio.wait(...)` it already uses for the loop tasks, rather than
    waiting for this separately — two SEQUENTIAL `LOOP_SHUTDOWN_TIMEOUT_
    SECONDS`-bounded phases (loops, then in-flight runs) would total 3s +
    3s + the 5s drain = 11s, one second OVER Docker's 10s default
    `stop_grace_period`; ONE shared phase (cancel everything, wait once)
    keeps the real total at 3s + 5s = 8s. See
    `backend.constants.LOOP_SHUTDOWN_TIMEOUT_SECONDS`'s own docstring for
    the full arithmetic and the test that pins it.

    Cancelling each task is enough to trigger the full unwind:
    `_execute_manual_run`'s own `finally` (release the run lock, close the
    held session/connection via `close_held_connection_session`) always
    runs regardless of how the task ends, and `run_graph`'s
    `except asyncio.CancelledError:` branch closes the `automation_runs`
    row before re-raising — this function does not need to duplicate
    either; it only requests cancellation and hands back what to wait for.
    """
    tasks = list(_in_flight)
    for task in tasks:
        task.cancel()
    return tasks


async def cancel_in_flight_runs(timeout: float = LOOP_SHUTDOWN_TIMEOUT_SECONDS) -> None:
    """Cancel every manual/webhook run currently in flight, and wait
    (bounded) for it to unwind, as its OWN standalone phase.

    NOT used by `backend/main.py`'s lifespan or `backend/worker.py`'s
    shutdown any more — see
    `request_cancel_in_flight_runs`'s own docstring for why those two fold
    this into the SAME bounded wait as the loop tasks instead of calling
    this function, which would reintroduce the two-sequential-phases
    shutdown-budget overrun. Kept as a standalone convenience for any
    OTHER caller that has no loop tasks to combine it with (tests, or a
    future caller) — a no-op (no `asyncio.wait` call, which raises on an
    empty iterable) when nothing is in flight, the overwhelmingly common
    case for most shutdowns and always the case in a dedicated `worker`
    process (manual/webhook runs are only ever started from the WEB tier's
    HTTP routes — `backend/api/automations.py`, `backend/api/
    automation_webhooks.py` — which a `worker` process never serves).
    """
    tasks = request_cancel_in_flight_runs()
    if not tasks:
        return
    _done, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        logger.warning(
            "cancel_in_flight_runs: %d manual/webhook run(s) did not finish "
            "cancelling within %.1fs, proceeding with shutdown anyway",
            len(pending),
            timeout,
        )


async def _execute_manual_run(
    db: AsyncSession,
    automation_id: UUID,
    instance: AutomationInstance,
    instance_id: UUID,
    conn: AsyncConnection | None = None,
    *,
    trigger: str = AutomationTrigger.MANUAL,
    extra_context: dict | None = None,
    trigger_step_id: UUID | None = None,
    rerun: RerunPlan | None = None,
) -> None:
    """Run *automation_id* (as *instance*) to completion on *db*, then
    release its lock and close it (and *conn*, if any — see below).

    *db* must already hold the advisory lock for *instance.id* (the lock key moved from the
    blueprint's own id to its instance's, see ``start_manual_run``), acquired by the caller
    (``start_manual_run``) on this exact session — see the module and
    ``backend/services/_automations_lock.py`` docstrings for why lock/run/
    unlock are guaranteed to share one connection whenever *conn* is not ``None`` (the production
    default path — see ``start_manual_run``'s docstring). This function owns *db* (and
    *conn*, if given) for the rest of its lifetime.

    *conn* is the ``AsyncConnection`` ``start_manual_run`` opened *db* on via
    ``backend.services._session.open_held_connection_session()`` — ``None``
    for every test override (a bare, engine-bound session has no
    separately-owned connection to close). Closing *db* alone does NOT close
    a connection it did not itself open (confirmed against this repo's
    pinned SQLAlchemy: ``AsyncSession.close()`` leaves an externally-bound
    ``AsyncConnection`` open) — see ``close_held_connection_session``.

    *instance* is the SAME object ``start_manual_run`` already resolved (and
    locked) on this session — reused, not re-queried, since the row is
    already loaded and this is the same transaction.

    ``trigger_step_id`` is threaded straight through to
    ``run_automation`` — see that function's docstring's "Root resolution"
    section. Webhook runs pass the step the inbound sidecar is keyed to; a
    manual "Run now" leaves it unset (implicit single-trigger resolution).

    Never raises — this runs detached from any HTTP request, so a failure
    here must not propagate anywhere that could crash the process; every
    exception is logged and swallowed after best-effort lock release.

    ``instance_id`` is the SAME
    plain UUID ``start_manual_run`` already resolved (``instance.id``,
    captured there BEFORE acquiring the lock — see that function) and
    threaded through as a parameter, rather than re-read off ``instance``
    here — this function performs NO attribute read of any kind, not even
    before the ``try``: capturing
    ``instance_id = instance.id`` as this function's own first line cannot
    raise today, but if it ever did it would skip the
    ``try``/``finally`` entirely and both strand the lock AND leak the
    session (``db.close()`` never runs either). Passing the caller's
    already-resolved value also guarantees acquire and release use the
    IDENTICAL key by construction, rather than by two separate reads that
    happen to agree.

    ``run_automation`` can, on a real failure mid-run, ``await
    db.rollback()`` on this exact session (to clear a transaction an error
    inside the run poisoned) before returning normally with the failure
    already absorbed — that rollback expires every object on the session,
    ``instance`` included, which is exactly why nothing below ever reads
    one of its attributes again.

    the ``except`` below now rolls back BEFORE
    ``finally`` releases the lock, mirroring ``scheduler.py``'s own
    ``except``/``finally`` (~lines 388-401) — the "locals only" fix above
    adopted only half of that pattern originally. Without the rollback, a
    run that escapes with the session's underlying Postgres transaction
    genuinely ABORTED (not merely some ORM objects expired — e.g. a SECOND,
    unrelated DB error raised while ``run_graph`` was already trying to
    recover from a first one) leaves ``release_run_lock``'s own
    ``db.execute(pg_advisory_unlock(...))`` raising
    ``InFailedSQLTransactionError``; ``release_run_lock`` swallows that by
    design (it is a best-effort helper meant to run unconditionally from a
    ``finally``), so the lock silently strands with no exception ever
    surfacing to notice. Rolling back first clears the poisoned transaction
    so the unlock statement can actually run. The inner ``try``/``except``
    around ``release_run_lock`` below is, per that function's own contract,
    effectively dead in practice — ``release_run_lock`` already swallows
    every exception itself, by design, since it always runs from a
    ``finally`` — but it stays as defence-in-depth against a hypothetical
    future change to that contract, now logging the plain ``instance_id``
    parameter rather than an attribute read ("make it real" rather than delete it outright — the
    unit test ``test_execute_manual_run_still_closes_when_release_lock_raises`` in
    ``backend/tests/unit/test_automation_manual_run.py`` exercises exactly
    this branch by mocking ``release_run_lock`` itself to raise).
    """
    try:
        automation = await get_automation_by_id(db, automation_id)
        if automation is None:
            logger.warning("Manual run: automation %s no longer exists", automation_id)
            return
        await run_automation(
            db,
            automation,
            instance,
            trigger=trigger,
            extra_context=extra_context,
            trigger_step_id=trigger_step_id,
            # Only when set: a call without the keyword is the shape every
            # caller (and double) of `run_automation` already has.
            **({"rerun": rerun} if rerun is not None else {}),
        )
    except Exception:
        logger.exception("Manual run of automation %s failed", automation_id)
        try:
            await db.rollback()
        except Exception:
            pass
    finally:
        try:
            await release_run_lock(db, instance_id)
        except Exception:
            logger.exception("Failed to release run lock for automation instance %s", instance_id)
        await close_held_connection_session(db, conn)


# A plain callable returning an AsyncSession (NOT a context manager) — see
# the module docstring's "Session lifetime" section. Aliased so transport
# code (backend/api/automations.py) can annotate its `Depends` parameter
# without importing sqlalchemy/backend.db.session itself. The
# forward-referenced "AsyncSession" (a string, never resolved at runtime —
# nothing here calls typing.get_type_hints()) is what lets this module-level
# alias exist without an unconditional sqlalchemy import: unlike
# a function parameter annotation, this assignment IS evaluated at import
# time even under `from __future__ import annotations`.
SessionFactory = Callable[[], "AsyncSession"]

# Bound once, at import time — same timing as the old `= AsyncSessionLocal`
# default it replaces. Not called inline in the two default-value spots
# below (ruff B008 forbids a function call as a default argument value).
_DEFAULT_SESSION_FACTORY: SessionFactory = get_default_session_factory()


def get_manual_run_session_factory() -> SessionFactory:
    """FastAPI dependency: the session factory for a manual run's background task.

    Defaults to ``_DEFAULT_SESSION_FACTORY`` (``AsyncSessionLocal``, from
    ``get_default_session_factory``) — the literal singleton
    ``start_manual_run`` compares its ``session_factory`` argument against
    with ``is`` to decide whether to use the real, held-connection path
    (see that function's docstring) rather than
    ever actually CALLING this factory in production. Overridden in tests
    (via ``app.dependency_overrides``) to reuse the test's own transactional
    session — a different object by construction, so it always takes
    ``start_manual_run``'s plain, un-held ``session_factory()`` branch — see
    this module's docstring for why the background task needs its own
    connection, independent of any request-scoped session.

    Lives HERE rather than in ``backend/api/automations.py`` (its earlier
    home, which still re-exports it for the routers and tests that depend on
    its identity) because the default factory is ``AsyncSessionLocal`` and
    the API layer may no longer import ``backend.db.session``.
    """
    return _DEFAULT_SESSION_FACTORY


async def start_manual_run(
    automation_id: UUID,
    *,
    session_factory: SessionFactory = _DEFAULT_SESSION_FACTORY,
    trigger: str = AutomationTrigger.MANUAL,
    extra_context: dict | None = None,
    trigger_step_id: UUID | None = None,
    instance_id: UUID | None = None,
    rerun: RerunPlan | None = None,
) -> bool:
    """Try to start an off-scheduler run of *automation_id* in the background.

    Returns True if a background task is now running it. Returns False if the
    automation is already running elsewhere (a scheduler tick or another
    manual/webhook trigger currently holds the lock) — the caller should
    respond 409 Conflict (the "Run now" endpoint) or treat it as a no-op
    (the webhook endpoint — see backend/api/automation_webhooks.py) in that
    case, and must not queue a retry. Raises ``InternalStateError`` — never returns False for this —
    when *automation_id* has no ``automation_instances`` row at all; see the
    "instance resolution" paragraph below for why this is deliberately NOT
    folded into the False/409 signal.

    Raises ``TooManyRunsInFlightError`` (made atomic under concurrent arrivals) — checked FIRST,
    before any DB work — when this process already has ``RUN_CONCURRENCY_LIMIT``
    runs in flight OR reserved (see module-level ``_pending_reservations``).
    A capacity limit, distinct from the per-automation "already running"
    False/409 above: every caller translates this to 429, a clear "too
    many runs in flight, retry" rather than a pool-exhaustion
    ``sqlalchemy.exc.TimeoutError`` surfacing from deep inside
    ``open_held_connection_session`` once every pool connection is held by
    a run already in progress. The reservation is taken SYNCHRONOUSLY,
    immediately after the check succeeds and before this function's first
    ``await`` — under N truly concurrent callers (e.g. a burst of webhook
    deliveries, all on one event loop), each sees every prior caller's
    reservation already reflected, so at most ``RUN_CONCURRENCY_LIMIT``
    total ever proceed past this point, not just at most that many under
    sequential arrivals.

    ``rerun`` is a Retry / Continue of a failed run
    (``backend.services.automation_run_actions.plan_rerun``): it carries the
    original trigger, trigger step and input, which take the place of
    *trigger* / *extra_context* / *trigger_step_id* / *instance_id*, and goes
    through the same ``RUN_CONCURRENCY_LIMIT`` check and per-instance lock as
    any off-scheduler run.

    ``trigger`` (``AutomationTrigger.MANUAL`` default | ``.WEBHOOK``) is
    tagged onto the audit row as ``automation_trigger`` — see
    ``run_automation``'s docstring. ``extra_context``, when given, is merged
    into the trigger-step params available to ``{key}`` prompt-template
    substitution (the webhook endpoint passes
    ``{"webhook_payload": ...}`` here so an ai_step's prompt can reference
    the inbound request body).

    ``trigger_step_id`` identifies the fired trigger
    step that roots this run — the webhook endpoint passes the
    step its sidecar is keyed to (``automation_trigger_webhooks.step_id``);
    a manual "Run now" leaves it unset, and ``run_automation`` resolves it
    implicitly (single-trigger automations only — the "Run now" HTTP
    endpoint pre-checks the ambiguous-multi-trigger case before ever calling
    this function, so that case never actually reaches here in practice).

    The lock is acquired synchronously — a single fast round trip — before
    this coroutine returns, so the caller gets an accurate answer immediately.
    Only the run itself (``run_automation``, which makes LLM + tool calls)
    happens in the background task.

    ``instance`` resolution happens HERE, before
    the lock — because the lock is now keyed on the INSTANCE's id, not the
    blueprint's (see ``backend/services/_automations_lock.py`` and
    ``scheduler.py``, which locks on the same key for the SAME resource: a
    scheduled tick and a manual/webhook run of the same automation must
    contend for one lock, not two different ones).

    ``instance_id`` — when given, resolves
    that EXACT instance (``get_instance_by_id``) rather than *automation_id*'s
    "sole" instance. Required: ``enable_blueprint`` lets N users
    each hold their own instance of the SAME shared blueprint, so
    *automation_id* alone no longer identifies which one to run — passed by
    every caller that already knows its own instance (the webhook receiver,
    via ``TriggerWebhookAuth.instance_id``; the instance-scoped
    ``POST .../instance/run`` route, via ``precheck_instance_run``'s
    resolved id). ``None`` (the default; every OTHER existing caller — a
    private automation's own "Run now", and every call site that pre-dates
    this parameter) falls back to ``load_instance_for_blueprint`` picking
    *automation_id*'s (today, for a private blueprint, always exactly one)
    instance — unchanged behaviour for every reachable case that isn't a
    shared, multi-instance blueprint.

    No instance found (should not happen once every reachable automation has
    one — see ``services/automations.py``'s ``create_automation`` docstring)
    raises ``InternalStateError`` — it is NOT the
    same situation as "already running elsewhere" and must not share that
    return-False/409 signal: a missing instance is a permanent, self-inflicted
    state (the automation can NEVER be run this way — retrying changes
    nothing), whereas a 409 promises the caller "try again shortly." Conflating
    the two meant the "Run now" endpoint reported a permanent condition as a
    transient 409 forever, and the webhook receiver silently dropped the
    delivery with no signal at all (its own "already running, no-op" branch,
    entered for the wrong reason). Mirrors every sibling automations service's
    own ``InternalStateError`` usage (``backend/services/automations.py`` —
    missing seed blocks, an automation with no trigger step), which the
    REST layer already translates to 500
    (``backend/api/automations.py::_translate_service_errors``); the
    webhook receiver (``backend/api/automation_webhooks.py``) catches it
    separately, since it has no such translator and an anonymous caller
    needs different handling than a logged-in user's request.

    Session/connection: when *session_factory* is
    left at its default, this function does NOT call it at all — calling it
    would only ever hand back a plain, engine-bound session (exactly the
    shape that let the run's connection silently migrate mid-run; see the
    module docstring). Instead it opens a held connection directly via
    ``backend.services._session.open_held_connection_session()``, which
    binds the run's session to ONE ``AsyncConnection`` for the whole
    acquire → run → release lifecycle. This is gated on
    ``session_factory is _DEFAULT_SESSION_FACTORY`` — an explicit identity
    check against the same module-level singleton every real caller
    receives via ``Depends(get_manual_run_session_factory)`` — rather than
    inspecting *session_factory*'s return value, precisely so that every
    existing test's own override (a fully-mocked fake session with no real
    engine behind it, or a dedicated per-test engine passed explicitly)
    keeps working completely unchanged: it is a DIFFERENT object from the
    singleton by construction, so it always takes the plain
    ``session_factory()`` branch below, exactly as before this fix.
    """
    global _pending_reservations
    if rerun is not None:
        trigger = rerun.trigger
        extra_context = rerun.extra_context
        trigger_step_id = rerun.trigger_step_id
        instance_id = rerun.instance_id
    if len(_in_flight) + _pending_reservations >= RUN_CONCURRENCY_LIMIT:
        raise TooManyRunsInFlightError(
            f"This process already has {len(_in_flight) + _pending_reservations} "
            f"manual/webhook run(s) in flight (RUN_CONCURRENCY_LIMIT="
            f"{RUN_CONCURRENCY_LIMIT}) — retry shortly."
        )
    # Reserve the slot NOW, synchronously — no `await` between the check
    # above and this increment — so a concurrent caller arriving before
    # this coroutine yields control still sees the reservation.
    # Released in the `finally` below on every exit path.
    _pending_reservations += 1
    try:
        if session_factory is _DEFAULT_SESSION_FACTORY:
            db, conn = await open_held_connection_session()
        else:
            db, conn = session_factory(), None
        if instance_id is not None:
            instance = await get_instance_by_id(db, instance_id)
        else:
            instance = await load_instance_for_blueprint(db, automation_id)
        if instance is None:
            await close_held_connection_session(db, conn)
            raise InternalStateError(
                f"Automation {automation_id} has no automation_instances row — cannot run"
            )

        # Resolved ONCE, here, as a plain UUID, and
        # threaded through to _execute_manual_run unchanged — acquire and
        # release must use the IDENTICAL key, and _execute_manual_run itself
        # must never need to read `instance.id` (see that function's docstring).
        # This reassigns the *instance_id* parameter above (the caller-supplied
        # disambiguator, if any, has already done its job by now) rather than
        # introducing a second name for the same concept.
        instance_id = instance.id

        acquired = await try_acquire_run_lock(db, instance_id)
        if not acquired:
            await close_held_connection_session(db, conn)
            return False

        if rerun is not None and await get_run_state(db, rerun.source_run_id) is None:
            # The failed run was already retried or
            # continued (its state is consumed when a redo starts).
            await release_run_lock(db, instance_id)
            await close_held_connection_session(db, conn)
            raise ConflictError(
                "This run was already retried or continued.",
                detail={
                    "code": "rerun_not_allowed",
                    "message": "This run was already retried or continued.",
                },
            )

        task = asyncio.create_task(
            _execute_manual_run(
                db,
                automation_id,
                instance,
                instance_id,
                conn,
                trigger=trigger,
                extra_context=extra_context,
                trigger_step_id=trigger_step_id,
                rerun=rerun,
            )
        )
        _in_flight.add(task)
        task.add_done_callback(_in_flight.discard)
        return True
    finally:
        _pending_reservations -= 1
