"""Automation scheduler — periodic loop that claims and runs due trigger steps.

Registered in ``backend/main.py``'s lifespan as an ``asyncio.create_task``
alongside the other reaper tasks (draft_reaper, manifest_refresher, etc.).

Claim grain: INSTANCE TRIGGER STEPS, not automations
----------------------------------------------------------------
The graph model allows an automation to have N trigger steps,
so the scheduler cursor is scoped per TRIGGER step rather than a single
automation-wide value. It lived on ``automation_steps.next_run_at`` from
migration 0078; the claim was re-pointed onto
``automation_instance_steps.next_run_at`` (one level below — per (instance,
step), since N users can now enable one shared blueprint) and kept the
blueprint step's own column write-through for a while; migration
0094 dropped it — ``automation_instance_steps.next_run_at`` is now the ONLY
copy of this cursor. The claim query below selects due instance trigger
steps directly. Each
claimed trigger step is passed to ``run_automation`` as ``trigger_step_id``,
which roots that run on exactly that step's subgraph (via the DAG executor,
``backend/automations/graph_runner.py``) — so two due trigger steps on the
SAME automation in one batch now correctly produce two independent, properly
rooted runs, not a double-run of the whole body as before.

Multi-worker safety
-------------------
The claim query uses ``FOR UPDATE SKIP LOCKED``, which is the standard
PostgreSQL pattern for queue-style consumers.  Multiple uvicorn workers can run
simultaneously; each worker grabs a disjoint batch of due trigger steps.  No
Redis or external coordinator is required for v1.

Each claimed trigger step's OWNING AUTOMATION is additionally guarded by a
session-level PG advisory lock (``backend.services._automations_lock``, keyed
on the automation id — UNCHANGED by this migration, see that module's
docstring for why it is per-automation, not per-step) around the
``run_automation`` call. The row lock alone only prevents two schedulers from
claiming the same due step; it does NOT prevent a manual "Run now" click
(``POST /api/automations/{id}/run``) — which never goes through
this claim query at all — from racing a scheduled tick. The advisory lock IS
the mechanism shared between both entry points, and is now a reliable guarantee:
``_claim_and_run_batch``'s ``db_factory``
default is ``backend.services._session.held_connection_session``, which
binds the WHOLE batch's session to one held ``AsyncConnection`` for its
entire lifetime rather than the plain engine-bound ``AsyncSessionLocal``
that used to let the session silently migrate connections across the run's
several ``commit()`` calls (see that function's own docstring for the full
mechanism and why every existing ``commit()`` stays a real commit). A test
override of ``db_factory`` (every test in this repo) bypasses this default
entirely and does not get the held-connection guarantee — see
``backend/services/_automations_lock.py``'s docstring for the historical
"KNOWN GAP" section this paragraph supersedes.

Lock contention: at automation grain, a
lock-contention skip was harmless — the automation just stayed due and was
retried next tick. At STEP grain that would spin: the SAME trigger step gets
re-claimed every tick until the lock frees. So when the per-automation lock
is already held, the skipped trigger step's ``next_run_at`` is pushed forward
by one scheduler poll interval (never left due, never spun on).

``next_run_at`` computation
--------------------------
The trigger step's ``params`` dict may contain:

  ``interval_seconds`` (int)   — run every N seconds.
  ``cron``             (str)   — a 5-field cron expression (minute hour
                                 day-of-month month day-of-week), read in
                                 ``timezone`` (decision
                                 2026-11-17; ``daily_at`` was retired into it).
  ``timezone``         (str)   — IANA zone name for ``cron``; default UTC.

When both ``interval_seconds`` and ``cron`` are present, ``interval_seconds``
takes precedence. The cron occurrence is worked out in the zone and stored as
UTC; daylight-saving gaps and overlaps follow ``cronsim`` (see
``backend.schemas.cron_schedule``, the one module validation, this function and
the preview endpoint share). A ``cron``/``timezone`` that cannot be run (a
DB-written value past validation) logs a WARNING and degrades to event-driven.
When neither is present the automation is treated as event-driven (no
``next_run_at`` is set) and the scheduler leaves it alone after the run.

The block's ``caps.poll_interval_seconds`` provides a lower-bound floor on the
inter-run interval.  The computed ``next_run_at`` is always at least
``AUTOMATION_MIN_POLL_INTERVAL_SECONDS`` seconds in the future (enforced by
``_compute_next_run_at``; a cron occurrence closer than that is skipped, not
delayed), which prevents "every second" misconfigurations.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from backend.automations.graph_runner import effective_trigger_params
from backend.automations.runner import run_automation
from backend.constants import (
    AUTOMATION_MIN_POLL_INTERVAL_SECONDS,
    AUTOMATION_SCHEDULER_BATCH,
    DEFAULT_AUTOMATION_SCHEDULER_INTERVAL_SECONDS,
    ENV_AUTOMATION_SCHEDULER_INTERVAL,
    env_str,
)
from backend.db.constants import AutomationStatus, AutomationTrigger
from backend.schemas.cron_schedule import (
    MAX_JITTER_SECONDS,
    MIN_JITTER_SECONDS,
    CronScheduleError,
    coerce_jitter_seconds,
    jittered_run_at,
    max_jitter_seconds,
    next_cron_occurrences,
)
from backend.services._automations_engine import (
    claim_due_instance_trigger_steps,
    get_automation_by_id,
)
from backend.services._automations_lock import release_run_lock, try_acquire_run_lock
from backend.services._session import held_connection_session

if TYPE_CHECKING:
    import random
    from uuid import UUID

    from backend.db.models.automations import AutomationInstanceStep

logger = logging.getLogger(__name__)


def _scheduler_interval() -> int:
    """Return the scheduler polling interval in seconds (env-configurable)."""
    raw = env_str(ENV_AUTOMATION_SCHEDULER_INTERVAL, "")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning(
                "Invalid %s=%r — using default %d s",
                ENV_AUTOMATION_SCHEDULER_INTERVAL,
                raw,
                DEFAULT_AUTOMATION_SCHEDULER_INTERVAL_SECONDS,
            )
    return DEFAULT_AUTOMATION_SCHEDULER_INTERVAL_SECONDS


def _usable_jitter(params: dict) -> int:
    """The spread of a cron schedule in *params*, 0 when it has none (or an
    interval, which wins and refuses a spread)."""
    if params.get("cron") is None or params.get("interval_seconds") is not None:
        return 0
    jitter = coerce_jitter_seconds(params.get("jitter_seconds"))
    if jitter is None or not (MIN_JITTER_SECONDS <= jitter <= MAX_JITTER_SECONDS):
        return 0
    return jitter


def _compute_next_run_at(
    trigger_params: dict,
    caps: dict,
    from_time: datetime | None = None,
    rng: random.Random | None = None,
    log_context: str = "",
) -> datetime | None:
    """Compute the next ``next_run_at`` from trigger params and block caps.

    Args:
        trigger_params: The trigger step's ``params`` dict.
        caps: The trigger block's ``caps`` dict (may contain
              ``poll_interval_seconds`` as a floor).
        from_time: Base time for the calculation (defaults to ``now()`` in UTC).
                   Normally the post-run time; callers may pass ``last_run_at``.
        log_context: Ids for the WARNING when a stored spread is clamped (never content).
        rng: The random generator for a ``jitter_seconds`` spread;
             defaults to a module ``SystemRandom``. Tests pass a seeded one.

    Returns:
        A timezone-aware ``datetime`` in UTC, or ``None`` for event-driven
        automations (no schedule key found in *trigger_params*).
    """
    now = from_time or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    # --- poll-interval floor from block caps -------------------------------------
    floor_seconds: int = max(
        AUTOMATION_MIN_POLL_INTERVAL_SECONDS,
        int(caps.get("poll_interval_seconds") or 0),
    )

    # --- interval-based schedule -------------------------------------------------
    raw_interval = trigger_params.get("interval_seconds")
    if raw_interval is not None:
        try:
            interval_seconds = max(floor_seconds, int(raw_interval))
        except (TypeError, ValueError):
            interval_seconds = floor_seconds
        return now + timedelta(seconds=interval_seconds)

    # --- cron schedule ---------------------------------------------
    cron = trigger_params.get("cron")
    if cron is not None:
        try:
            # The next occurrence in params.timezone (UTC when absent), as UTC,
            # skipping any closer than the floor. The same function the editor's
            # preview endpoint calls, so the two cannot disagree.
            occurrence = next_cron_occurrences(
                cron,
                trigger_params.get("timezone"),
                now,
                min_gap_seconds=floor_seconds,
            )[0]
            # Spread: the concrete instant is rolled ONCE, here, at
            # recompute time, and stored in next_run_at; the claim query is
            # unchanged. The window is anchored to the OCCURRENCE: `now` is the
            # last run's fire time, which lies inside the previous window, and
            # the spread is below the shortest gap, so the next occurrence after
            # it is always the next window's (never today's again, never a
            # skipped day). The offset only moves later, so the floor holds.
            jitter = coerce_jitter_seconds(trigger_params.get("jitter_seconds"))
            if jitter is None and trigger_params.get("jitter_seconds") is not None:
                logger.warning(
                    "Ignoring unusable jitter_seconds %r on a cron schedule",
                    trigger_params.get("jitter_seconds"),
                )
            if jitter is not None and MIN_JITTER_SECONDS <= jitter <= MAX_JITTER_SECONDS:
                # Re-checked at every recompute: a stored spread can stop fitting
                # (a blueprint's cron saved as hourly under an instance's own
                # spread, or a DST gap beyond the save-time look-ahead).
                fits = max_jitter_seconds(cron, trigger_params.get("timezone"), occurrence)
                if jitter > fits:
                    logger.warning(
                        "Stored jitter_seconds %d no longer fits its cron (largest %d) for %s — "
                        "clamping",
                        jitter,
                        fits,
                        log_context or "an automation",
                    )
                    jitter = fits
                if jitter >= MIN_JITTER_SECONDS:
                    return jittered_run_at(occurrence, jitter, rng)
            return occurrence
        except CronScheduleError as exc:
            # Save-time validation (validate_cron_schedule) stops a new value
            # from ever reaching here, but this function must not be crashable
            # by one written straight to the DB — degrade to event-driven
            # rather than a 500 in whichever caller recomputes the cursor.
            logger.warning("Invalid cron schedule — treating automation as event-driven: %s", exc)
            return None

    # No schedule key found → event-driven; caller should leave next_run_at as-is.
    return None


async def _claim_and_run_batch(db_factory=held_connection_session) -> None:
    """Claim up to AUTOMATION_SCHEDULER_BATCH due TRIGGER STEPS and run their
    owning automations (claim grain moved from
    automations to trigger steps; see the module docstring).

    Each claimed step is processed in its own try/except to prevent one
    failure from aborting the rest of the batch.

    A separate session is used for the claim query and per-step commits so
    that SKIP LOCKED works correctly across workers sharing the same DB.

    ``db_factory`` defaults to ``backend.services._session
    .held_connection_session`` — one ``AsyncSession``
    bound to one held ``AsyncConnection`` for the WHOLE batch, so every
    claimed trigger step's advisory-lock acquire → ``run_automation`` →
    release below happens on the SAME physical connection throughout, even
    though the run commits several times. See that function's docstring for
    why binding to a held connection is the whole fix and every existing
    ``commit()`` here and in the runner stays a real commit. Every test in
    this repo passes its own ``db_factory`` override instead (a fully-mocked
    fake, or a dedicated per-test engine) and does not exercise this
    default — see the module docstring's note on the historical gap.
    """
    interval = _scheduler_interval()

    async with db_factory() as db:
        # --- claim due INSTANCE trigger steps ---------------------------------
        # the claim grain is now
        # automation_instance_steps, one level below automation_steps (which
        # 0078 already pushed the cursor onto below the blueprint
        # itself — see the module + claim_due_instance_trigger_steps
        # docstrings). FOR UPDATE SKIP LOCKED: PostgreSQL skips rows locked
        # by another worker, so each worker gets a disjoint batch.
        now = datetime.now(UTC)
        due_instance_steps: list[AutomationInstanceStep] = await claim_due_instance_trigger_steps(
            db, now, AUTOMATION_SCHEDULER_BATCH
        )

        if not due_instance_steps:
            return

        logger.info("Scheduler: claiming %d due trigger step(s)", len(due_instance_steps))

        # Defensive observability:
        # "two due triggers = two runs, each rooted at its own trigger,
        # serialized by the advisory lock — NOT collapsed into one". This is
        # correctly handled — each due trigger step below is
        # passed to run_automation as trigger_step_id, so it roots its own
        # subgraph run via the DAG executor rather than re-running the whole
        # automation body. Unreachable today regardless (the API only ever
        # creates one trigger step per automation, until the composer allows
        # more) — this WARN is just surfaced in case it ever occurs, so a
        # future multi-trigger automation ticking twice in one batch is
        # visible, not silent. Grouped by INSTANCE — two due
        # triggers on the SAME instance is what this warning is about; two
        # different owners each due on their own instance of a shared
        # blueprint is not.
        due_trigger_counts: dict = {}
        for inst_step in due_instance_steps:
            due_trigger_counts[inst_step.instance_id] = (
                due_trigger_counts.get(inst_step.instance_id, 0) + 1
            )
        for instance_id, count in due_trigger_counts.items():
            if count > 1:
                logger.warning(
                    "Scheduler: instance %s has %d due trigger steps in this batch — "
                    "each will run as its own independently-rooted subgraph run",
                    instance_id,
                    count,
                )

        for inst_step in due_instance_steps:
            instance = inst_step.instance
            step = inst_step.step
            if instance is None or step is None:
                logger.error(
                    "Scheduler: instance step %s missing its .instance/.step eager load — skipping",
                    inst_step.id,
                )
                continue

            automation = await get_automation_by_id(db, instance.blueprint_id)
            if automation is None:
                logger.error(
                    "Scheduler: instance %s references missing blueprint %s — skipping",
                    instance.id,
                    instance.blueprint_id,
                )
                continue

            # Guard against racing a manual "Run now" click on this
            # same INSTANCE (the lock key moves from the
            # blueprint's own id to the instance's, so it stays the SAME
            # resource a manual/webhook run's own lock acquisition contends
            # for — see manual_run.py) — see the module docstring +
            # backend/services/_automations_lock.py (`db` here is
            # bound to one held connection for the whole batch, so this
            # acquire and the `finally`'s release below land on the SAME
            # Postgres backend regardless of how many times the run in
            # between commits). At step grain, a plain "skip and leave due"
            # would spin on the same step every tick, so
            # a contended step's next_run_at is instead pushed forward by
            # one poll interval.
            locked = await try_acquire_run_lock(db, instance.id)
            if not locked:
                logger.info(
                    "Automation instance %s is already running elsewhere (lock held) — "
                    "pushing trigger step %s's next_run_at forward one poll interval",
                    instance.id,
                    step.id,
                )
                # Push from the CURRENT wall-clock time, not the claim-time
                # `now` snapshot taken before the batch loop started — with a
                # batch of LLM-driven runs, elapsed time routinely exceeds one
                # poll interval before the tail of the batch is reached, so a
                # push computed from the stale snapshot could already be in
                # the past (leaving the step due and re-claimed next tick —
                # exactly the spin this mechanism exists to prevent). The
                # instance-step cursor is the only one left to push — the
                # blueprint step's own cursor no longer exists (migration
                # 0094).
                pushed = datetime.now(UTC) + timedelta(seconds=interval)
                inst_step.next_run_at = pushed
                await db.commit()
                continue

            # Plain locals, captured
            # BEFORE the run, while `instance`/`step` are still guaranteed
            # fresh. If `run_automation` propagates an exception whose
            # transaction left `instance`/`step` expired (e.g. a poisoned
            # close escaping graph_runner's own guards despite its
            # exception handling), the `except`/`finally` below must not touch
            # `instance.id`/`step.id` at all — an attribute read on an
            # expired ORM object over a still-broken session transaction can
            # itself raise (`MissingGreenlet`/`PendingRollbackError`),
            # which — for the `finally` clause specifically — would stop
            # `release_run_lock` from ever running, stranding the advisory
            # lock on this pooled connection until it recycles (every
            # subsequent "Run now" 409s until then). Using these
            # pre-captured, plain UUIDs needs no ORM access at all, so
            # neither the log line nor the lock release can be blocked by
            # whatever state the session is in afterward.
            instance_id: UUID = instance.id
            step_id: UUID = step.id
            # When this run was due (its occurrence plus its rolled offset), read
            # before the cursor is cleared below: the next window is anchored to it
            # not to when the run happened to end.
            due_at = inst_step.next_run_at

            try:
                try:
                    # Optimistically clear next_run_at before running to prevent
                    # double-runs if the worker crashes mid-run (it will be
                    # recomputed on success).
                    inst_step.next_run_at = None
                    await db.flush()

                    await run_automation(
                        db,
                        automation,
                        instance,
                        trigger=AutomationTrigger.SCHEDULED,
                        trigger_step_id=step.id,
                    )

                    # --- recompute next_run_at on success ----------------------------
                    # On error / paused_reconsent, run_automation (delegating to
                    # graph_runner.run_graph) already mutated status (and, for
                    # OAuth, cleared every trigger step's next_run_at — belt-and-
                    # braces alongside this claim query's own status == ACTIVE
                    # filter, which independently excludes a non-ACTIVE instance
                    # regardless of any step's next_run_at); skip the recompute in
                    # that case. Checked on the INSTANCE — the only place this
                    # state lives since migration 0094 dropped the blueprint's
                    # own now-superseded columns.
                    if instance.status == AutomationStatus.ACTIVE:
                        await db.refresh(step, attribute_names=["block"])
                        caps = step.block.caps if step.block else {}
                        from_time = instance.last_run_at or datetime.now(UTC)
                        # Effective params (the overlay rule): the
                        # blueprint step's own schedule params overlaid by
                        # this instance-step's own — a no-op for every
                        # private blueprint today (both are always identical),
                        # real once a shared blueprint lets each owner set
                        # their own schedule. `effective_trigger_params`
                        # (not the generic `effective_step_params`) — this was the one
                        # trigger-cursor recompute site the heal of a
                        # pre-existing single-key instance overlay row
                        # had not yet reached; healing it here too
                        # means a legacy row can't silently let the
                        # blueprint's competing schedule key win on this,
                        # the recompute that actually advances a live
                        # automation between runs.
                        trigger_params = effective_trigger_params(step.params, inst_step.params)
                        # A spread: last_run_at is the END of the run,
                        # after the fire, the tick lag and the run itself, so it can
                        # already be past the next occurrence. Start from the fire
                        # time's earliest possible point instead, and never before
                        # the time this run was due (which stops an early fire from
                        # re-picking its own occurrence). No spread: exactly as before.
                        jitter = _usable_jitter(trigger_params)
                        if jitter and instance.last_run_at is not None:
                            from_time = instance.last_run_at - timedelta(seconds=jitter)
                            if due_at is not None:
                                from_time = max(from_time, due_at)
                        next_run = _compute_next_run_at(
                            trigger_params,
                            caps or {},
                            from_time=from_time,
                            log_context=f"instance {instance_id} trigger step {step_id}",
                        )
                        if next_run is not None:
                            inst_step.next_run_at = next_run
                            await db.commit()
                            logger.debug(
                                "Automation instance %s trigger step %s next_run_at → %s",
                                instance.id,
                                step.id,
                                next_run.isoformat(),
                            )

                except Exception:
                    logger.exception(
                        "Scheduler: unhandled exception processing automation instance %s "
                        "(trigger step %s) — skipping",
                        instance_id,
                        step_id,
                    )
                    # Do not let one automation's failure crash the loop.
                    try:
                        await db.rollback()
                    except Exception:
                        pass
            finally:
                await release_run_lock(db, instance_id)


async def run_scheduler_loop() -> None:
    """Main scheduler loop — runs until cancelled.

    Registered in ``backend/main.py``'s lifespan via::

        asyncio.create_task(run_scheduler_loop())

    The loop sleeps for ``AUTOMATION_SCHEDULER_INTERVAL_SECONDS`` between each
    tick.  It never raises — exceptions from ``_claim_and_run_batch`` are
    caught and logged so the loop stays alive.
    """
    interval = _scheduler_interval()
    logger.info("Automation scheduler started (interval=%d s)", interval)
    while True:
        await asyncio.sleep(interval)
        try:
            await _claim_and_run_batch()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Automation scheduler tick error — will retry next interval")
