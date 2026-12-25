"""Dedicated worker process entrypoint.

Run as::

    python -m backend.worker

Starts the background loop group(s) selected by `PROCESS_ROLE`/
`WORKER_ROLES` (see `backend/process_role.py`) with **no HTTP server** —
this module never builds a FastAPI app and never imports `backend.main`
(importing it would build the whole app, all routers, CORS, etc. — pure
overhead for a process that serves no HTTP, and exactly the kind of
web-tier coupling this split exists to remove; see `.importlinter`'s
contracts, which this file's own import shape must never violate).

Mirrors `backend/main.py`'s startup sequence where it matters for a worker
(env loading, JSON file logging, the startup DB probe, the process-role
check) and DELIBERATELY DIVERGES where it doesn't:

- No FastAPI app, no routers, no CORS/middleware, no `uvicorn`.
- The startup DB probe here WAITS/POLLS on "not yet migrated" rather than
  hard-exiting on the first check (see `_wait_for_database_ready` below) —
  the backend entrypoint (`backend/docker-entrypoint.sh`) may still be
  running `alembic upgrade head` when this worker's container starts (they
  start concurrently in a real deployment), and a worker that gives up
  after one check would flap on every rollout. Bounded by the SAME
  `DB_STARTUP_RETRIES`/`DB_STARTUP_TIMEOUT_SECONDS` env vars the probe
  itself already reads — no new knobs.
- Shutdown is signal-driven (SIGTERM/SIGINT), not an ASGI lifespan — see
  `_run()` below for the sequence, which otherwise matches
  `backend/main.py`'s lifespan shutdown exactly: cancel the loop task(s)
  AND every in-flight manual/webhook run together, in ONE bounded phase
  (see
  `backend.constants.LOOP_SHUTDOWN_TIMEOUT_SECONDS`'s own docstring for
  why this is one shared phase, not two sequential ones) → drain pending
  audit/trace writes → dispose the engine.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

# MUST run before any other backend.* import — mirrors backend/main.py's
# own ordering comment: module-level env reads elsewhere (e.g.
# backend/db/session.py's pool-size env vars, set below) must see whatever
# backend/.env.dev provides.
from backend.env import load_backend_env

load_backend_env()


def _setup_worker_logging() -> None:
    """JSON file + console logging for this process — mirrors
    `backend/main.py`'s `_setup_file_logging`, through the shared
    `backend.telemetry.logging.configure_process_logging` (the body moved there so the sandbox
    runner entrypoint reuses it).
    """
    from backend.telemetry.logging import configure_process_logging

    configure_process_logging(Path(__file__).parent / "logs")


_setup_worker_logging()

from backend.process_role import (  # noqa: E402
    ProcessRoleConfigError,
    ProcessRoles,
    resolve_process_roles,
)
from backend.services.automation_approval_backfill import run_backfill_at_boot  # noqa: E402
from backend.storage import BlobStoreConfigError, get_blob_store  # noqa: E402

logger = logging.getLogger("backend.worker")


def _check_process_role() -> ProcessRoles:
    """Parse+validate `PROCESS_ROLE`/`WORKER_ROLES` before anything else —
    mirrors `backend/main.py::_check_process_role` (duplicated rather than
    imported, since importing `backend.main` at all is exactly what this
    module exists to avoid — see the module docstring).
    """
    try:
        roles = resolve_process_roles()
    except ProcessRoleConfigError as exc:
        logger.critical(str(exc))
        logging.shutdown()
        os._exit(1)
    if roles.dedicated_entrypoint is not None:
        # The sandbox runner and the egress proxy
        # run none of the worker's loops, so this process would sit idle —
        # refuse, naming the right entrypoint, like backend/main.py does for a
        # worker under uvicorn.
        logger.critical(
            "PROCESS_ROLE=%s runs no worker loops. Use `%s` for a %s process instead.",
            roles.process_role,
            roles.dedicated_entrypoint,
            roles.process_role,
        )
        logging.shutdown()
        os._exit(1)
    return roles


def _check_blob_store() -> None:
    """Resolve+validate `BLOB_STORE` before anything else — mirrors
    `backend/main.py::_check_blob_store`. The
    housekeeping loop group this process can run includes the conversation
    retention reaper, which calls `BlobStore.delete` for every attachment
    it sweeps — the same "refuse to boot on a bad value" posture matters
    here just as much as on the HTTP entrypoint. `backend.storage` is a
    leaf package (see its own module docstring) — importing it carries none
    of the `backend.main` weight this module otherwise avoids.
    """
    try:
        get_blob_store()
    except BlobStoreConfigError as exc:
        logger.critical(str(exc))
        logging.shutdown()
        os._exit(1)


# Resolved early so an invalid PROCESS_ROLE/WORKER_ROLES/BLOB_STORE fails
# fast, one clear line, before any heavier import below runs. Pool sizing no
# longer depends on the process-role check happening before
# `backend.db.session` is imported — that
# module now computes its own pool size directly, by calling
# `resolve_process_roles()` itself at engine-creation time, rather than
# reading back a value THIS module would otherwise have to pre-compute and
# stash into `os.environ` ahead of time (the fragile side-channel the first
# cut used via a since-removed `_size_scheduler_pool` function — see
# `backend/db/session.py::_resolve_pool_size` and its own docstring).
_ROLES = _check_process_role()
_check_blob_store()


# A worker reads no runner setting. `SANDBOX_RUNNER_URL`, `SANDBOX_RUNNER_TOKEN` and
# `SANDBOX_RUNNER_TLS_CA` only SEED the Default runner (the backend does it, at its boot); the
# orchestrator loop and the sweeps ask the `sandbox_runners` table, where each runner's address,
# token and CA live.


def _check_bus_backend() -> None:
    """Validate `BUS_BACKEND` like the web tier does: one CRITICAL line and exit on
    an unrecognised value. Every worker that installs a bus - a chat runner's, or the
    send-only one a scheduler / housekeeping worker announces automation runs on."""
    from backend.bus import BusConfigError, resolve_bus_backend

    try:
        resolve_bus_backend()
    except BusConfigError as exc:
        logger.critical(str(exc))
        logging.shutdown()
        os._exit(1)


def _check_chat_runner_config() -> None:
    """Refuse to start a worker that seals or opens users' data (a chat runner, or
    a scheduler / housekeeping worker announcing runs on the send-only bus) with the dev default of
    a key that must match the web tier's, in production - a runner decrypts the
    users' messages and credentials, and a runner on a different key reads
    garbage. Mirrors `backend/main.py`'s `_check_message_encryption_key` /
    `_check_pgcrypto_key` (duplicated, not imported: see the module docstring),
    and validates `BUS_BACKEND` like the web tier does."""
    from backend.constants import (
        DEFAULT_MESSAGE_ENCRYPTION_KEY,
        DEFAULT_PGCRYPTO_KEY,
        ENV_ENVIRONMENT,
        ENV_MESSAGE_ENCRYPTION_KEY,
        ENV_PGCRYPTO_KEY,
        env_str,
    )

    _check_bus_backend()
    if env_str(ENV_ENVIRONMENT, "").lower() not in ("production", "prod"):
        return
    for name, default in (
        (ENV_MESSAGE_ENCRYPTION_KEY, DEFAULT_MESSAGE_ENCRYPTION_KEY),
        (ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY),
    ):
        if env_str(name, default) == default:
            logger.critical(
                "%s is using the insecure dev default in production - this worker must "
                "run with the same value as the web tier.",
                name,
            )
            logging.shutdown()
            os._exit(1)


if _ROLES.runs_chat_runner or _ROLES.runs_scheduler or _ROLES.runs_housekeeping:
    # A chat runner, and the scheduler / housekeeping worker that announces runs on a
    # send-only bus: frames are sealed with the users' keys, so the web tier's keys.
    _check_chat_runner_config()

from backend.activity.process import IDENTITY  # noqa: E402
from backend.activity.publisher import ActivityPublisher  # noqa: E402
from backend.automations.manual_run import (  # noqa: E402
    request_cancel_in_flight_runs,
)
from backend.automations.scheduler import run_scheduler_loop  # noqa: E402
from backend.constants import (  # noqa: E402
    AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS,
    DEFAULT_WORKER_SCHEMA_WAIT_POLL_SECONDS,
    DEFAULT_WORKER_SCHEMA_WAIT_RETRIES,
    ENV_WORKER_SCHEMA_WAIT_POLL_SECONDS,
    ENV_WORKER_SCHEMA_WAIT_RETRIES,
    LOOP_SHUTDOWN_TIMEOUT_SECONDS,
    PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS,
    WORKER_READY_WAIT_SECONDS,
    env_float,
    env_int,
    env_str,
)
from backend.db.constants import DEFAULT_DB_URL_ASYNC, ENV_DATABASE_URL  # noqa: E402
from backend.db.startup_probe import (  # noqa: E402
    DatabaseNotMigratedError,
    DatabaseSchemaAheadError,
    DatabaseUnreachableError,
    check_database_ready,
    format_not_migrated_message,
    format_schema_ahead_message,
    format_unexpected_probe_error_message,
    format_unreachable_message,
)
from backend.housekeeping import _run_housekeeping_group  # noqa: E402
from backend.orchestrator import run_orchestrator_loop  # noqa: E402
from backend.services._session import dispose_engine  # noqa: E402
from backend.telemetry.writer import drain_pending_writes  # noqa: E402
from backend.turns import get_turn_runner, set_turn_runner  # noqa: E402
from backend.turns.chat_runner import ChatRunner  # noqa: E402

# `_run_housekeeping_group` (the leader-locked wrapper around the manifest
# refresher + the five reapers, incl. the orphan blob sweep) is
# imported from `backend.housekeeping`, NOT
# `backend.main` — see that module's own docstring for why: importing
# `backend.main` would build the whole FastAPI `app` object for a process
# that never serves it, AND re-run `backend.main`'s own module-level logging
# setup a second time in this SAME process, double-registering handlers and
# duplicating every subsequent log line. `backend.housekeeping` has neither
# problem — it is a plain module of loop bodies with no side effects at
# import time.
logger = logging.getLogger("backend.worker")


def _fail_startup(dsn: str, exc: BaseException, formatter) -> None:
    """One CRITICAL line, then a hard exit — mirrors
    `backend/main.py::_fail_startup` (duplicated rather than imported,
    for the same reason as `_check_process_role` above: this module must
    not import `backend.main` at all — see the module docstring — so
    re-using ITS private `_fail_startup` would tie this module's error
    path to an import that, for clarity, this function keeps independent
    of).
    """
    try:
        message = formatter(dsn, exc)
    except Exception:  # noqa: BLE001 - formatting itself must never win over logging
        message = (
            f"Database startup probe failed ({type(exc).__name__}) and its own "
            f"CRITICAL message could not be formatted. Check {ENV_DATABASE_URL}."
        )
    logger.critical(message)
    logging.shutdown()
    os._exit(1)


async def _wait_for_database_ready() -> None:
    """Probe DB reachability + migration head, WAITING/POLLING on "not yet
    migrated" rather than hard-exiting on the first check.

    `check_database_ready()` already retries the reachability check
    internally (`DB_STARTUP_RETRIES` attempts, capped exponential backoff —
    see `backend/db/startup_probe.py`); what it does NOT retry is the
    schema-version check, which raises `DatabaseNotMigratedError`
    immediately once the database answers. That's exactly right for
    `backend/main.py` (a bare web process has no reason to expect the
    schema to still be moving), but wrong for a worker started ALONGSIDE
    the backend entrypoint that runs `alembic upgrade head`
    (`backend/docker-entrypoint.sh`) — the two can start in either order,
    and this container must not flap on losing that race.

    Bounded by DEDICATED `WORKER_SCHEMA_WAIT_RETRIES`/`WORKER_SCHEMA_WAIT_
    POLL_SECONDS` env vars — NOT the
    reachability probe's own `DB_STARTUP_RETRIES`/`DB_STARTUP_TIMEOUT_
    SECONDS` (the first cut reused those here, which capped this
    wait at 5 x 5s = 20s — routinely too short for a fresh install
    applying ~100 migrations, after which the worker CRITICALs and exits,
    "converging" only by crash-looping under `restart: unless-stopped`
    rather than by actually waiting; see `backend/constants.py`'s own
    comment on the dedicated constants for the full history). Retries the
    whole `check_database_ready()` call up to `WORKER_SCHEMA_WAIT_RETRIES`
    times, sleeping `WORKER_SCHEMA_WAIT_POLL_SECONDS` between attempts,
    but ONLY when the failure is specifically `DatabaseNotMigratedError` —
    an unreachable database or a schema-ahead-of-build mismatch still
    fails fast (both are already-bounded/unrecoverable-by-waiting
    conditions, see each `except` below) — that part is unaffected by
    this constant swap: `check_database_ready()` itself still uses
    `DB_STARTUP_RETRIES`/`DB_STARTUP_TIMEOUT_SECONDS` for ITS OWN internal
    reachability retry, on every attempt of THIS outer loop.
    """
    dsn = env_str(ENV_DATABASE_URL, DEFAULT_DB_URL_ASYNC)
    retries = max(1, env_int(ENV_WORKER_SCHEMA_WAIT_RETRIES, DEFAULT_WORKER_SCHEMA_WAIT_RETRIES))
    poll_seconds = env_float(
        ENV_WORKER_SCHEMA_WAIT_POLL_SECONDS, DEFAULT_WORKER_SCHEMA_WAIT_POLL_SECONDS
    )
    for attempt in range(retries):
        try:
            await check_database_ready()
            return
        except DatabaseNotMigratedError as exc:
            if attempt < retries - 1:
                logger.info(
                    "Database not yet at migration head (attempt %d/%d) — the backend "
                    "entrypoint may still be migrating; retrying in %.1fs.",
                    attempt + 1,
                    retries,
                    poll_seconds,
                )
                await asyncio.sleep(poll_seconds)
                continue
            _fail_startup(dsn, exc, format_not_migrated_message)
        except DatabaseUnreachableError as exc:
            _fail_startup(dsn, exc, format_unreachable_message)
        except DatabaseSchemaAheadError as exc:
            _fail_startup(dsn, exc, format_schema_ahead_message)
        except Exception as exc:  # noqa: BLE001 - last-resort backstop, mirrors backend/main.py
            _fail_startup(dsn, exc, format_unexpected_probe_error_message)


async def _run(roles: ProcessRoles) -> None:
    """Start this worker's loop group(s), then run until signalled to stop.

    Signal handling: SIGTERM/SIGINT (both — a bare `docker stop`/`Ctrl-C`
    send SIGTERM; an interactive `Ctrl-C` in a foreground terminal sends
    SIGINT) each trigger the SAME shutdown sequence as
    `backend/main.py`'s ASGI lifespan: cancel the loop task(s) AND every
    in-flight manual/webhook run TOGETHER, in ONE bounded phase (see
    `backend.constants.LOOP_SHUTDOWN_TIMEOUT_SECONDS`'s own docstring for
    why this is one shared phase rather than two sequential ones: two
    `LOOP_SHUTDOWN_TIMEOUT_SECONDS`-bounded phases plus the 1s activity-row
    removal and the drain would total 3s + 3s + 1s + 5s = 12s, two seconds
    OVER Docker's 10s default `stop_grace_period`) → drain pending audit/trace writes → dispose the
    engine. Installed via `loop.add_signal_handler` (POSIX-only, matching
    this deployment's Docker/systemd target — see
    `backend/docker-entrypoint.sh`, which is equally POSIX-only) rather
    than `signal.signal`, so the handler runs on the event loop rather
    than being deferred to the next bytecode boundary.

    **"Worker ready." must not be logged before the housekeeping
    group has had a chance to report something.** This log line used to be unconditional,
    immediately after creating the loop tasks — so a housekeeping group that died on its very first
    line (a real DB round trip, `hold_housekeeping_leader_lock()`) could
    do so with NOTHING ever logged, while this line had already told the
    operator (and any health check reading the logs) everything was fine.
    When `roles.runs_housekeeping`, this now waits — BOUNDED by
    `WORKER_READY_WAIT_SECONDS` — for confirmation that the group task has
    actually been scheduled onto the event loop (its `ready` signal fires
    as the group's own literal first statement — see
    `_run_housekeeping_group`'s docstring for why NOT waiting for its
    first acquisition attempt to resolve is deliberate: that attempt can
    legitimately block for a long time behind a healthy other leader,
    which must never delay this log). The actual "never die silently"
    guarantee is the group's own retry-with-backoff loop, which logs an
    ERROR unconditionally on every real failure — this wait only guards
    against the narrower "the task never even started" case.
    """
    logger.info(
        "Worker starting: process_role=%s worker_roles=%s — housekeeping=%s scheduler=%s "
        "orchestrator=%s chat=%s",
        roles.process_role,
        sorted(roles.worker_roles),
        roles.runs_housekeeping,
        roles.runs_scheduler,
        roles.runs_orchestrator,
        roles.runs_chat_runner,
    )

    loops: dict[str, asyncio.Task] = {}
    housekeeping_ready: asyncio.Event | None = None
    if roles.runs_housekeeping:
        housekeeping_ready = asyncio.Event()
        loops["housekeeping_group"] = asyncio.create_task(
            _run_housekeeping_group(housekeeping_ready)
        )
    if roles.runs_scheduler:
        loops["automation_scheduler"] = asyncio.create_task(run_scheduler_loop())
    if roles.runs_orchestrator:
        # Environment image builds (and tests).
        loops["orchestrator"] = asyncio.create_task(run_orchestrator_loop())

    # A `chat` worker runs a chat runner - the bus (ONE
    # LISTEN connection, for the queue's wake-up and the turns' frames) and the
    # loop that claims queued turns. Imported lazily: the chat engine is heavy and
    # an install with no chat worker never loads it.
    chat_runner: ChatRunner | None = None
    if roles.runs_chat_runner:
        from backend.api.chat import run_claimed_turn
        from backend.bus import start_bus

        await start_bus(application_name=IDENTITY.listen_application_name)
        chat_runner = ChatRunner(get_turn_runner(), run_claimed_turn)  # type: ignore[arg-type]
        await chat_runner.start()

    # A worker that runs no chat but announces automation runs (the scheduler, the
    # housekeeping reaper) installs a SEND-ONLY bus: no LISTEN connection, only
    # `pg_notify` on a pooled connection, so the owners' open chats hear the run
    # without anything being received here.
    send_only_bus = False
    if chat_runner is None and (roles.runs_scheduler or roles.runs_housekeeping):
        from backend.bus import start_send_only_bus

        start_send_only_bus()
        send_only_bus = True

    # This process's pool, connection holders and calls in
    # flight, written to its `process_activity` row every few seconds.
    activity_publisher = ActivityPublisher(
        chat_slots=(lambda: (chat_runner.turns.running_count, chat_runner.cap))
        if chat_runner is not None
        else (lambda: None),
    )
    activity_publisher.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_event.set)

    if housekeeping_ready is not None:
        try:
            await asyncio.wait_for(housekeeping_ready.wait(), timeout=WORKER_READY_WAIT_SECONDS)
        except TimeoutError:
            logger.warning(
                "Housekeeping group did not confirm it started running within %.1fs — "
                "logging readiness anyway (this should basically never happen — the "
                "group's own first statement sets this signal, with no I/O before it).",
                WORKER_READY_WAIT_SECONDS,
            )
    logger.info("Worker ready.")
    await stop_event.wait()
    logger.info("Worker received a stop signal — shutting down.")

    for task in loops.values():
        task.cancel()
    in_flight_tasks = request_cancel_in_flight_runs()
    # The chat runner stops claiming, drains briefly and hands unfinished turns
    # back to the queue, inside the same shared budget (its drain is shorter).
    chat_stop = [asyncio.create_task(chat_runner.stop())] if chat_runner is not None else []
    all_tasks = [
        *loops.values(),
        *in_flight_tasks,
        *chat_stop,
    ]
    if all_tasks:
        _done, pending = await asyncio.wait(all_tasks, timeout=LOOP_SHUTDOWN_TIMEOUT_SECONDS)
        if pending:
            stuck_loops = [name for name, task in loops.items() if task in pending]
            stuck_runs = sum(1 for task in in_flight_tasks if task in pending)
            logger.warning(
                "worker shutdown: %d task(s) did not finish cancelling within %.1fs, "
                "proceeding to drain anyway: %d loop(s)=%s, %d in-flight run(s) still "
                "pending (will close as error via the abandoned-run reaper if they "
                "never finish)",
                len(pending),
                LOOP_SHUTDOWN_TIMEOUT_SECONDS,
                len(stuck_loops),
                stuck_loops,
                stuck_runs,
            )
    # Remove the activity row after the drain, bounded, before the engine goes.
    try:
        await asyncio.wait_for(
            activity_publisher.stop(), timeout=PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS
        )
    except Exception:  # noqa: BLE001 - shutdown must carry on (TimeoutError included)
        logger.warning("activity publisher did not stop cleanly", exc_info=True)
    if chat_runner is not None or send_only_bus:
        from backend.bus import stop_bus

        set_turn_runner(None)
        await stop_bus()
    drained = await drain_pending_writes()
    logger.info(
        "Worker drained %d pending audit/trace write task(s) (cap %.1fs); disposing engine.",
        drained,
        AUDIT_WRITE_DRAIN_TIMEOUT_SECONDS,
    )
    await dispose_engine()
    logger.info("Worker shutdown complete.")


async def _main() -> None:
    await _wait_for_database_ready()
    await run_backfill_at_boot()  # once, whoever boots first
    await _run(_ROLES)


def main() -> None:
    asyncio.run(_main())


if __name__ == "__main__":
    main()
