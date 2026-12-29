"""The housekeeping loop GROUP — leader-locked.

Moved here verbatim from `backend/main.py` (which held these five loop
bodies — the manifest refresher + four reapers — inline
moved their actual database work into `backend/services/`) so that
`backend/worker.py` can start the SAME loop code the web tier does in
`all` mode, without importing `backend.main` itself — importing that module
would (a) build the whole FastAPI `app` object for a process that never
serves it, and (b) re-run `backend.main`'s own module-level logging setup a
second time in the SAME process, double-registering handlers on the root/
`"backend"` loggers and duplicating every subsequent log line. Both `main.py`
and `worker.py` import from here instead; neither defines its own copy.

`_run_housekeeping_group()` is the single entry point either caller starts
via `asyncio.create_task` — see its own docstring for the full mechanics
(leader election, the liveness watchdog, the retry-with-backoff).
"""

from __future__ import annotations

import asyncio
import logging

from backend.constants import (
    ENVIRONMENT_EGRESS_REFUSALS_POLL_SECONDS,
    LOOP_SHUTDOWN_TIMEOUT_SECONDS,
    SANDBOX_RUNNER_CHECK_SECONDS,
    SERVICE_DATA_RECONCILE_INTERVAL_SECONDS,
    SERVICE_DATA_RECONCILE_START_DELAY_SECONDS,
    SERVICE_FORGET_WORKER_INTERVAL_SECONDS,
)
from backend.conversations.reaper import run_conversation_reaper_loop
from backend.mcp_client.manifest import fetch_manifest
from backend.services import environment_egress_refusals, service_forget, service_storage
from backend.services.admin_chat_files import expire_files as expire_admin_chat_files
from backend.services.attachment_blob_sweep import sweep_orphan_attachment_blobs
from backend.services.auth_native import reap_expired_native_auth_codes
from backend.services.automation_runs_reaper import (
    purge_expired_automations_run_states,
    reap_stale_automation_runs,
)
from backend.services.bus_payloads import purge_expired_bus_payloads
from backend.services.chat_runners import reap_stale_runners
from backend.services.housekeeping_leader import (
    hold_housekeeping_leader_lock,
    release_leader_lock,
    watch_leader_lock,
)
from backend.services.mcp_servers import list_native_servers_for_refresh, write_refreshed_manifest
from backend.services.message_secrets import expire as expire_message_secrets
from backend.services.oauth_consent import reap_expired_oauth_consent
from backend.services.process_activity import reap_stale_process_activity
from backend.services.sandbox_runners import check_all as check_sandbox_runners
from backend.services.tool_source_names import tool_source_label
from backend.services.turn_secrets import expire as expire_turn_secrets

logger = logging.getLogger("backend.housekeeping")

_MANIFEST_REFRESH_INTERVAL_S = 86_400  # 24 hours
_OAUTH_CONSENT_REAPER_INTERVAL_S = 3600  # hourly
_NATIVE_CODES_REAPER_INTERVAL_S = 300  # every 5 min — codes expire in 60s
_AUTOMATION_RUN_REAPER_INTERVAL_S = 3600  # hourly — see AUTOMATION_RUN_STALE_AFTER_SECONDS
_ORPHAN_BLOB_SWEEP_INTERVAL_S = 86_400  # daily

# Retry-with-backoff for a failed leader-lock ACQUISITION attempt — mirrors
# `backend/db/startup_probe.py`'s own
# non-tunable backoff constants (an implementation detail of the retry
# loop, not an operator knob). Before this fix, ANY exception from
# `hold_housekeeping_leader_lock()` (e.g. the database being transiently
# unreachable) propagated straight out of `_run_housekeeping_group`,
# permanently killing that task with NOTHING logged — no WARNING, no
# ERROR, not even "Task exception was never retrieved" — while the
# worker/lifespan had already logged (or was about to log) readiness.
_ACQUIRE_RETRY_BACKOFF_BASE_SECONDS = 1.0
_ACQUIRE_RETRY_BACKOFF_CAP_SECONDS = 30.0


# ---------------------------------------------------------------------------
# Background manifest refresher — updates capability_manifest every 24 hours
# ---------------------------------------------------------------------------


async def _manifest_refresher() -> None:
    while True:
        await asyncio.sleep(_MANIFEST_REFRESH_INTERVAL_S)
        try:
            await _refresh_all_manifests()
        except Exception:
            logger.exception("Manifest refresher error")


async def _refresh_all_manifests() -> None:
    # Two-phase by design: list the servers in one (now-closed) session, then do
    # the slow network fetch_manifest() call per server OUTSIDE any session, so a
    # slow/hanging MCP server cannot pin a database connection for the whole
    # sweep. Only the final write re-opens a short session. See
    # backend/services/mcp_servers.py's matching section docstring.
    servers = await list_native_servers_for_refresh()

    ok = 0
    failed = 0
    skipped = 0
    for server in servers:
        if server.skip_reason is not None:
            logger.info(
                "Manifest refresh skipped for %s: %s",
                tool_source_label(server.id, server.display_name),
                server.skip_reason,
            )
            skipped += 1
            continue
        try:
            manifest = await fetch_manifest(server.base_url, auth_headers=server.auth_headers)
            await write_refreshed_manifest(server.id, manifest)
            ok += 1
        except Exception:
            logger.warning(
                "Manifest refresh failed for %s", tool_source_label(server.id, server.display_name)
            )
            failed += 1

    logger.info("Manifest refresh complete: %d ok, %d failed, %d skipped", ok, failed, skipped)


# ---------------------------------------------------------------------------
# Background reaper — removes expired oauth_consent_pending rows
# ---------------------------------------------------------------------------


async def _oauth_consent_reaper() -> None:
    while True:
        await asyncio.sleep(_OAUTH_CONSENT_REAPER_INTERVAL_S)
        try:
            removed = await reap_expired_oauth_consent()
            if removed:
                logger.info("OAuth consent reaper: removed %d expired row(s)", removed)
        except Exception:
            logger.exception("OAuth consent reaper error")


# ---------------------------------------------------------------------------
# Background reaper — removes expired native_auth_codes rows
# ---------------------------------------------------------------------------


async def _native_auth_codes_reaper() -> None:
    while True:
        await asyncio.sleep(_NATIVE_CODES_REAPER_INTERVAL_S)
        try:
            removed = await reap_expired_native_auth_codes()
            if removed:
                logger.info("Native auth codes reaper: removed %d expired code(s)", removed)
        except Exception:
            logger.exception("Native auth codes reaper error")
        # The same five-minute pass deletes the bus's
        # large-frame rows past their short TTL.
        try:
            purged = await purge_expired_bus_payloads()
            if purged:
                logger.info("Bus payload reaper: removed %d expired row(s)", purged)
        except Exception:
            logger.exception("Bus payload reaper error")
        # And drops the bytes of the Admin Assistant's files past their day.
        try:
            expired = await expire_admin_chat_files()
            if expired:
                logger.info("Admin chat file reaper: dropped the bytes of %d file(s)", expired)
        except Exception:
            logger.exception("Admin chat file reaper error")
        # And clears the reveal-box secrets of answers past their 24 hours.
        try:
            expired_secrets = await expire_message_secrets()
            if expired_secrets:
                logger.info("Message secret reaper: cleared %d expired secret(s)", expired_secrets)
        except Exception:
            logger.exception("Message secret reaper error")
        # And the secrets typed into a secret question whose turn is over or dead (the writer that
        # ends a turn clears them itself; this is the backstop).
        try:
            cleared_answers = await expire_turn_secrets()
            if cleared_answers:
                logger.info("Turn secret reaper: cleared %d prompt(s)", cleared_answers)
        except Exception:
            logger.exception("Turn secret reaper error")
        # And deletes the presence rows of chat runners that
        # stopped beating long ago (a crashed one never removes its own).
        try:
            reaped = await reap_stale_runners()
            if reaped:
                logger.info("Chat runner reaper: removed %d stale presence row(s)", reaped)
        except Exception:
            logger.exception("Chat runner reaper error")
        # And the activity rows of processes that stopped refreshing.
        try:
            reaped = await reap_stale_process_activity()
            if reaped:
                logger.info("Process activity reaper: removed %d stale row(s)", reaped)
        except Exception:
            logger.exception("Process activity reaper error")


# ---------------------------------------------------------------------------
# Background reaper — closes automation_runs rows abandoned by a worker that
# died mid-run
# ---------------------------------------------------------------------------


async def _automation_run_reaper() -> None:
    while True:
        await asyncio.sleep(_AUTOMATION_RUN_REAPER_INTERVAL_S)
        try:
            closed = await reap_stale_automation_runs()
            if closed:
                logger.info("Automation run reaper: closed %d abandoned run(s)", closed)
        except Exception:
            logger.exception("Automation run reaper error")
        # The same hourly pass purges the stored state Retry and
        # Continue of a failed run need, after seven days.
        try:
            purged = await purge_expired_automations_run_states()
            if purged:
                logger.info("Automation run reaper: purged %d expired retry state(s)", purged)
        except Exception:
            logger.exception("Automation run state purge error")


# ---------------------------------------------------------------------------
# Background reaper — removes filesystem-backed attachment files with no
# owning message_attachments row
# ---------------------------------------------------------------------------


async def _orphan_blob_sweep() -> None:
    while True:
        await asyncio.sleep(_ORPHAN_BLOB_SWEEP_INTERVAL_S)
        try:
            # sweep_orphan_attachment_blobs() now
            # does its own logging (WARNING when it actually deletes
            # anything, INFO for reclaimed .tmp files) — no duplicate line
            # needed here.
            await sweep_orphan_attachment_blobs()
        except Exception:
            logger.exception("Orphan blob sweep error")


# ---------------------------------------------------------------------------
# Sandbox runner health - checks each runner's health route
# ---------------------------------------------------------------------------


async def _sandbox_runner_health_loop() -> None:
    """Check every sandbox runner on its health route now, then every
    ``SANDBOX_RUNNER_CHECK_SECONDS``, and store each result on the runner's row (the admin's list,
    ``GET /api/health`` and the fail-closed messages read it). One runner failing never stops
    the others, and the loop never dies of a failed pass."""
    while True:
        try:
            checked = await check_sandbox_runners()
            if checked:
                logger.debug("Sandbox runner health: checked %d runner(s)", checked)
        except Exception:
            logger.exception("Sandbox runner health check error")
        await asyncio.sleep(SANDBOX_RUNNER_CHECK_SECONDS)


# ---------------------------------------------------------------------------
# Blocked sites - the hosts a workspace's site list refused, read from each runner's proxy
# ---------------------------------------------------------------------------


async def _egress_refusals_loop() -> None:
    """Every ``ENVIRONMENT_EGRESS_REFUSALS_POLL_SECONDS``: read every runner's report of the hosts
    a workspace's site list refused and add the increases to ``environment_egress_refusals``
    (``services.environment_egress_refusals``), then delete what has not been seen for 30 days.
    Nothing is read while no workspace has a list. The loop never dies of a failed pass."""
    while True:
        await asyncio.sleep(ENVIRONMENT_EGRESS_REFUSALS_POLL_SECONDS)
        try:
            await environment_egress_refusals.poll_all()
        except Exception:
            logger.exception("Egress refusals poll error")


# ---------------------------------------------------------------------------
# Service data volumes - what each runner measured, limits, orphaned volumes
# ---------------------------------------------------------------------------


async def _service_data_reconcile_loop() -> None:
    """Every ``SERVICE_DATA_RECONCILE_INTERVAL_SECONDS``: ask each runner for its service-data
    volumes and store the usage and lock state on the services, recycle a sandbox that runs under
    an old size limit, and remove volumes of services that no longer exist
    (``services.service_storage``). The loop never dies of a failed pass. The first pass waits
    ``SERVICE_DATA_RECONCILE_START_DELAY_SECONDS``: a process that starts and stops at once (the
    lifespan tests cancel it while it connects) must not die in the middle of its transaction."""
    await asyncio.sleep(SERVICE_DATA_RECONCILE_START_DELAY_SECONDS)
    while True:
        try:
            await service_storage.reconcile_all()
        except Exception:
            logger.exception("Service data reconcile error")
        await asyncio.sleep(SERVICE_DATA_RECONCILE_INTERVAL_SECONDS)


async def _service_forget_loop() -> None:
    """Every ``SERVICE_FORGET_WORKER_INTERVAL_SECONDS``: call the ``forget_user`` hook of the
    services that were told an employee is deleted (``services.service_forget``), retrying a
    failed one with backoff for ever. A pass that took any job is followed at once by the
    next (a pass takes one job per service). The loop
    never dies of a failed pass. The first pass waits one interval, so a process that starts
    (and stops) does not open a transaction in its first moments."""
    await asyncio.sleep(SERVICE_FORGET_WORKER_INTERVAL_SECONDS)
    while True:
        taken = 0
        try:
            taken = await service_forget.run_due()
        except Exception:
            logger.exception("Service forget_user worker error")
        if taken == 0:
            await asyncio.sleep(SERVICE_FORGET_WORKER_INTERVAL_SECONDS)


# ---------------------------------------------------------------------------
# The leader-locked group wrapper
# ---------------------------------------------------------------------------


async def _lead_until_lock_lost(conn) -> None:
    """Run the inner loops while *conn* is confirmed to hold the
    housekeeping leader lock; return once the liveness watchdog detects the lock
    (or the connection) is gone, or propagate `asyncio.CancelledError` on a
    real shutdown. Either way, by the time this returns/raises, every
    inner loop AND the watchdog are `.done()` and the lock/connection have
    been released/closed — the caller (`_run_housekeeping_group`) can
    safely loop back to `hold_housekeeping_leader_lock()` for a fresh
    connection, or let the exception propagate on shutdown.

    Deliberately no `asyncio.gather()` anywhere in here — see this
    module's own history (the comment this replaced) for why cancelling a
    task that awaits `gather()` does NOT wait for gather's children to
    finish, which silently defeated `lifespan`'s own hang-detection for
    the inner loops. `await watchdog` below is a PLAIN task (not a
    gather future) — cancelling the coroutine that awaits a plain task DOES
    correctly wait for that task to finish before propagating (verified
    empirically, mirroring the standard, documented Task-cancellation
    semantics gather()'s bespoke override deviates from) — and the inner
    loops are cancelled and awaited EXPLICITLY, one at a time, in
    `finally`, exactly like `lifespan`'s own top-level shutdown shape one
    level up.
    """
    refresher = asyncio.create_task(_manifest_refresher())
    consent_reaper = asyncio.create_task(_oauth_consent_reaper())
    conv_reaper = asyncio.create_task(run_conversation_reaper_loop())
    native_codes_reaper = asyncio.create_task(_native_auth_codes_reaper())
    automation_run_reaper = asyncio.create_task(_automation_run_reaper())
    orphan_blob_sweep = asyncio.create_task(_orphan_blob_sweep())
    runner_health = asyncio.create_task(_sandbox_runner_health_loop())
    service_data = asyncio.create_task(_service_data_reconcile_loop())
    service_forget_worker = asyncio.create_task(_service_forget_loop())
    egress_refusals = asyncio.create_task(_egress_refusals_loop())
    inner_loops = {
        "manifest_refresher": refresher,
        "oauth_consent_reaper": consent_reaper,
        "conversation_reaper": conv_reaper,
        "native_auth_codes_reaper": native_codes_reaper,
        "automation_run_reaper": automation_run_reaper,
        "orphan_blob_sweep": orphan_blob_sweep,
        "sandbox_runner_health": runner_health,
        "service_data_reconcile": service_data,
        "service_forget_worker": service_forget_worker,
        "egress_refusals": egress_refusals,
    }
    watchdog = asyncio.create_task(watch_leader_lock(conn))
    try:
        await watchdog
        # watch_leader_lock returned NORMALLY: the lock (or the connection) is gone. Not an
        # exception, since
        # this is an expected, handled event -- log it and fall through to
        # the SAME cleanup path a real cancellation would take.
        logger.error(
            "Housekeeping leader lock lost (connection dead, or the lock is no "
            "longer held by this backend) -- stopping housekeeping loops and "
            "re-entering the acquire/wait state."
        )
    finally:
        for task in (*inner_loops.values(), watchdog):
            task.cancel()
        # Same pattern, one level down: bound the wait
        # so ONE hung inner loop's own cancellation handler can't block
        # this task (and therefore the caller's re-election) forever, and
        # name it if it happens (the
        # shutdown WARNING one level up only ever said "housekeeping_group"
        # was stuck, never WHICH of the six loops).
        _done, pending = await asyncio.wait(
            [*inner_loops.values(), watchdog], timeout=LOOP_SHUTDOWN_TIMEOUT_SECONDS
        )
        if pending:
            stuck = [name for name, task in inner_loops.items() if task in pending]
            if watchdog in pending:
                stuck.append("watchdog")
            logger.warning(
                "housekeeping group shutdown: %d inner task(s) did not finish "
                "cancelling within %.1fs, proceeding anyway: %s",
                len(pending),
                LOOP_SHUTDOWN_TIMEOUT_SECONDS,
                stuck,
            )
        # Deliberately NOT a second, unbounded `await` on every task after
        # the bounded wait above -- that would make THIS coroutine (and
        # therefore the whole `housekeeping_group` task) hang forever
        # behind the SAME stuck task the bounded wait exists to route
        # around, defeating it one level up: a genuinely hung inner loop
        # would then orphan `_run_housekeeping_group` itself instead of
        # just the one inner loop, breaking the OUTER `lifespan`/`_run`
        # bounded wait's own assumption that "housekeeping_group" will
        # actually finish soon after being cancelled (an
        # earlier version of this function that DID await everything
        # unboundedly here made this exact function never return in the
        # hung-cancellation-handler test, which made its own WARNING land
        # after `caplog`'s capture window had already closed). A task
        # still pending here is left running, exactly like `lifespan`'s
        # own top-level bounded wait already accepts one level up ("a
        # loop still pending when it fires is logged and left to finish
        # (or not) on its own") -- release/close proceed regardless.
        await release_leader_lock(conn)
        try:
            await conn.close()
        except Exception:
            logger.exception("Failed to close the housekeeping leader connection")


async def _run_housekeeping_group(ready: asyncio.Event | None = None) -> None:
    """Acquire the housekeeping leader lock, then run the manifest
    refresher + the five reapers (the orphan blob sweep
    joined the original four) for as long as this instance holds it —
    RE-ELECTING (not exiting) whenever the lock is lost or a leader-
    lock acquisition attempt fails transiently, until cancelled.

    Started (via `backend/main.py`'s lifespan or `backend/worker.py`'s own
    loop, gated on `ProcessRoles.runs_housekeeping`) in every process that
    may run housekeeping — `all` mode unconditionally, `worker` mode when
    `WORKER_ROLES` includes `housekeeping`.

    **This task must never die silently.** If
    `hold_housekeeping_leader_lock()` raised for ANY reason
    (most realistically: the database is transiently unreachable) it would kill
    this whole task PERMANENTLY, with NOTHING logged anywhere (no WARNING,
    no ERROR, not even "Task exception was never retrieved" — nothing
    ever awaits or inspects this task's result) — while the worker/lifespan
    had already logged readiness, or was about to. Wrapped in an outer
    `while True:` that catches every acquisition failure, logs it at
    ERROR, and retries with capped exponential backoff
    (`_ACQUIRE_RETRY_BACKOFF_*_SECONDS`) instead of letting the task end.

    *ready* (an `asyncio.Event`, optional) is `.set()` UNCONDITIONALLY, as
    the literal first statement below — proving only "this task has
    actually started executing" (i.e. the event loop really did schedule
    it, not merely create it), never "the first acquisition attempt has
    resolved one way or the other". An earlier version of this function
    set it on the first acquisition's OUTCOME (success or a logged retry)
    instead, on the theory that "started running" was too weak a
    guarantee; that was wrong:
    `hold_housekeeping_leader_lock()` does not raise (and
    therefore never reaches a logged retry) while it is legitimately
    WAITING behind another, already-healthy leader — its own internal
    poll loop just keeps going, silently, for however long that takes —
    so a fresh instance started behind a long-lived leader never set
    *ready* at all until it eventually became leader itself, defeating
    the whole bounded wait in `backend/worker.py` (which then logged a
    spurious "this should not normally happen" WARNING on every such
    startup — the common case, not the rare one). The retry-with-backoff
    loop below is what actually satisfies the "never die silently"
    requirement (an ERROR is logged on every real failure, unconditionally,
    regardless of this event); *ready* only ever needed to prove
    scheduling happened, which the first line already does.
    """
    if ready is not None:
        ready.set()
    consecutive_failures = 0
    while True:
        try:
            conn = await hold_housekeeping_leader_lock()
        except asyncio.CancelledError:
            raise
        except Exception:
            consecutive_failures += 1
            delay = min(
                _ACQUIRE_RETRY_BACKOFF_BASE_SECONDS * (2 ** (consecutive_failures - 1)),
                _ACQUIRE_RETRY_BACKOFF_CAP_SECONDS,
            )
            logger.error(
                "Housekeeping leader-lock acquisition failed (consecutive failure "
                "%d) -- retrying in %.1fs; housekeeping is NOT running in the "
                "meantime.",
                consecutive_failures,
                delay,
                exc_info=True,
            )
            await asyncio.sleep(delay)
            continue

        consecutive_failures = 0

        # We are the leader (with no open transaction pinning the
        # VACUUM horizon). Run the inner loops, guarded by the liveness
        # watchdog, until the lock is lost or we're cancelled -- then loop
        # back around to try to reacquire.
        await _lead_until_lock_lost(conn)
