import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware


def _setup_file_logging() -> None:
    from backend.constants import DEFAULT_LOG_LEVEL, ENV_LOG_DIR, ENV_LOG_LEVEL, env_str
    from backend.telemetry.logging import JsonFormatter, install_token_redaction

    log_dir_raw = env_str(ENV_LOG_DIR, "")
    if log_dir_raw:
        log_dir = Path(log_dir_raw)
    else:
        # Default: <repo_root>/backend/logs, resolved from this file's location.
        log_dir = Path(__file__).parent / "logs"

    log_dir.mkdir(parents=True, exist_ok=True)

    level_name = env_str(ENV_LOG_LEVEL, DEFAULT_LOG_LEVEL).upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        raise ValueError(
            f"{ENV_LOG_LEVEL}={level_name!r} is not a valid logging level. "
            "Use DEBUG, INFO, WARNING, ERROR, or CRITICAL."
        )

    formatter = JsonFormatter()

    # JSON file — every log record from the whole process.
    file_handler = logging.FileHandler(log_dir / "app.log")
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)

    # JSON console — only backend.* so we don't double-print uvicorn's own lines.
    console_handler = logging.StreamHandler()
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.addHandler(file_handler)

    logging.getLogger("backend").addHandler(console_handler)
    install_token_redaction(file_handler, console_handler)


# MUST run before any backend.* import so module-level env reads (e.g. db/session.py)
# pick up values from backend/.env.dev.
from backend.env import load_backend_env  # noqa: E402

load_backend_env()
_setup_file_logging()


from starlette.exceptions import HTTPException  # noqa: E402

from backend.activity.process import IDENTITY  # noqa: E402
from backend.activity.publisher import ActivityPublisher  # noqa: E402
from backend.api.admin.agent import router as admin_agent_router  # noqa: E402
from backend.api.admin.agent_ws import router as admin_agent_ws_router  # noqa: E402
from backend.api.admin.api_wrappers import router as admin_api_wrappers_router  # noqa: E402
from backend.api.admin.audit import router as admin_audit_router  # noqa: E402
from backend.api.admin.audit_stats import router as admin_audit_stats_router  # noqa: E402
from backend.api.admin.automation_blocks import (  # noqa: E402
    router as admin_automation_blocks_router,
)
from backend.api.admin.automation_runs import router as admin_automation_runs_router  # noqa: E402
from backend.api.admin.automations import router as admin_automation_blueprints_router  # noqa: E402
from backend.api.admin.builtin_tools import router as admin_builtin_tools_router  # noqa: E402
from backend.api.admin.chat_runners import router as admin_chat_runners_router  # noqa: E402
from backend.api.admin.conversations import router as admin_conversations_router  # noqa: E402
from backend.api.admin.credentials import router as admin_credentials_router  # noqa: E402
from backend.api.admin.definition_settings import (  # noqa: E402
    router as admin_definition_settings_router,
)
from backend.api.admin.definition_sources import (  # noqa: E402
    router as admin_definition_sources_router,
)
from backend.api.admin.definitions import router as admin_definitions_router  # noqa: E402
from backend.api.admin.execution_environments import (  # noqa: E402
    router as admin_execution_environments_router,
)
from backend.api.admin.groups import router as admin_groups_router  # noqa: E402
from backend.api.admin.llm_models import router as admin_models_router  # noqa: E402
from backend.api.admin.local_mcp_servers import router as admin_local_mcp_router  # noqa: E402
from backend.api.admin.mcp_servers import router as admin_mcp_router  # noqa: E402
from backend.api.admin.model_chains import router as admin_model_chains_router  # noqa: E402
from backend.api.admin.personas import router as admin_personas_router  # noqa: E402
from backend.api.admin.platform_activity import (  # noqa: E402
    router as admin_platform_activity_router,
)
from backend.api.admin.providers import router as admin_providers_router  # noqa: E402
from backend.api.admin.sandbox_runners import (  # noqa: E402
    router as admin_sandbox_runners_router,
)
from backend.api.admin.security_profiles import (  # noqa: E402
    router as admin_security_profiles_router,
)
from backend.api.admin.skills import router as admin_skills_router  # noqa: E402
from backend.api.admin.system import router as admin_system_router  # noqa: E402
from backend.api.admin.tenant import router as admin_tenant_router  # noqa: E402
from backend.api.admin.tool_services import router as admin_services_router  # noqa: E402
from backend.api.admin.users import router as admin_users_router  # noqa: E402
from backend.api.auth_local import router as auth_local_router  # noqa: E402
from backend.api.auth_native import router as auth_native_router  # noqa: E402
from backend.api.auth_web import router as auth_web_router  # noqa: E402
from backend.api.automation_webhooks import router as automation_webhooks_router  # noqa: E402
from backend.api.automations import router as automations_router  # noqa: E402
from backend.api.chat import router as chat_router  # noqa: E402
from backend.api.chat import run_claimed_turn  # noqa: E402
from backend.api.conversations import router as conversations_router  # noqa: E402
from backend.api.dashboard import router as dashboard_router  # noqa: E402
from backend.api.employee import router as employee_router  # noqa: E402
from backend.api.health import router as health_router  # noqa: E402
from backend.api.live_view import router as live_view_router  # noqa: E402
from backend.api.local_mcp_servers import router as local_mcp_servers_router  # noqa: E402
from backend.api.me import router as me_router  # noqa: E402
from backend.api.oauth_mcp import pending_router as oauth_pending_router  # noqa: E402
from backend.api.oauth_mcp import router as oauth_mcp_router  # noqa: E402
from backend.api.prompt_improvement import router as prompt_improvement_router  # noqa: E402
from backend.api.push import router as push_router  # noqa: E402
from backend.api.tenant import router as tenant_router  # noqa: E402
from backend.automations.manual_run import request_cancel_in_flight_runs  # noqa: E402
from backend.automations.scheduler import run_scheduler_loop  # noqa: E402
from backend.bus import BusConfigError, resolve_bus_backend, start_bus, stop_bus  # noqa: E402
from backend.constants import (  # noqa: E402
    CHAT_TURN_SHUTDOWN_DRAIN_SECONDS,
    DEFAULT_CORS_ALLOW_ORIGINS,
    DEFAULT_DEV_AUTH_BYPASS,
    DEFAULT_MESSAGE_ENCRYPTION_KEY,
    DEFAULT_PGCRYPTO_KEY,
    DEFAULT_WEB_SESSION_SIGNING_KEY,
    ENV_ADMIN_PORTAL_ORIGIN,
    ENV_CORS_ALLOW_ORIGINS,
    ENV_DEV_AUTH_BYPASS,
    ENV_ENVIRONMENT,
    ENV_MESSAGE_ENCRYPTION_KEY,
    ENV_PGCRYPTO_KEY,
    ENV_WEB_SESSION_SIGNING_KEY,
    LOOP_SHUTDOWN_TIMEOUT_SECONDS,
    PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS,
    WEB_MODE_HOUSEKEEPING_WARN_SECONDS,
    env_bool,
    env_str,
    resolve_web_allowed_origin,
)
from backend.db.constants import DEFAULT_DB_URL_ASYNC, ENV_DATABASE_URL  # noqa: E402
from backend.db.seed import seed_all  # noqa: E402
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
from backend.middleware.activity import ActivityHolderMiddleware  # noqa: E402
from backend.middleware.logging import (  # noqa: E402
    AccessLogMiddleware,
    log_http_exception,
    log_unhandled_exception,
)
from backend.middleware.version import VersionEnforcementMiddleware  # noqa: E402
from backend.orchestrator import run_orchestrator_loop  # noqa: E402
from backend.process_role import (  # noqa: E402
    ProcessRoleConfigError,
    ProcessRoles,
    resolve_process_roles,
)
from backend.sandbox_runner.config import (  # noqa: E402
    SandboxRunnerConfigError,
    check_backend_runner_config,
    check_embedded_runner_config,
    ignored_seed_variables,
)
from backend.services._session import dispose_engine  # noqa: E402
from backend.services.auth_local import check_local_admin_boot_safety  # noqa: E402
from backend.services.automation_approval_backfill import run_backfill_at_boot  # noqa: E402
from backend.services.housekeeping_leader import probe_leader_present  # noqa: E402
from backend.services.release_info import get_version_info  # noqa: E402
from backend.services.tenant_config import check_public_url_safety  # noqa: E402
from backend.storage import BlobStore, BlobStoreConfigError, get_blob_store  # noqa: E402
from backend.telemetry.writer import drain_pending_writes  # noqa: E402
from backend.turns import get_turn_runner, set_turn_runner  # noqa: E402
from backend.turns.chat_runner import ChatRunner  # noqa: E402

logger = logging.getLogger(__name__)


def _check_web_session_key() -> None:
    """Warn at startup if the web session signing key is the insecure dev default."""
    key = env_str(ENV_WEB_SESSION_SIGNING_KEY, DEFAULT_WEB_SESSION_SIGNING_KEY)
    env = env_str(ENV_ENVIRONMENT, "").lower()
    if env in ("production", "prod") and key == DEFAULT_WEB_SESSION_SIGNING_KEY:
        raise RuntimeError(
            f"{ENV_WEB_SESSION_SIGNING_KEY} is using the insecure dev default in production. "
            "Set 32+ random bytes and persist across restarts (rotating invalidates all sessions)."
        )


def _check_message_encryption_key() -> None:
    """Refuse startup if the message encryption key is the insecure dev default in production."""
    key = env_str(ENV_MESSAGE_ENCRYPTION_KEY, DEFAULT_MESSAGE_ENCRYPTION_KEY)
    env = env_str(ENV_ENVIRONMENT, "").lower()
    if env in ("production", "prod") and key == DEFAULT_MESSAGE_ENCRYPTION_KEY:
        raise RuntimeError(
            f"{ENV_MESSAGE_ENCRYPTION_KEY} is using the insecure dev default in production. "
            "Set 32+ random bytes and persist across restarts (rotating invalidates "
            "every conversation message)."
        )


def _check_pgcrypto_key() -> None:
    """Refuse startup if the credential encryption key is the dev default in production.

    `MESSAGE_ENCRYPTION_KEY` and `WEB_SESSION_SIGNING_KEY` both had this guard;
    `PGCRYPTO_KEY` -- which protects OAuth tokens, LLM provider API keys and
    MCP server secrets -- did not, and ARCHITECTURE.md incorrectly claimed it
    did.

    Without it, a production deployment that omits the variable boots happily and
    encrypts every credential under the public literal in this repository.
    `docker-compose.prod.yml` fails loudly via `${PGCRYPTO_KEY:?...}`, but a
    bare-metal, systemd or k8s deployment does not.
    """
    key = env_str(ENV_PGCRYPTO_KEY, DEFAULT_PGCRYPTO_KEY)
    env = env_str(ENV_ENVIRONMENT, "").lower()
    if env in ("production", "prod") and key == DEFAULT_PGCRYPTO_KEY:
        raise RuntimeError(
            f"{ENV_PGCRYPTO_KEY} is using the insecure dev default in production. "
            "Set 32+ random bytes and persist across restarts (rotating makes every "
            "stored OAuth token, provider API key and server secret unreadable)."
        )


def _check_dev_bypass_safety() -> None:
    """Refuse to start if dev auth bypass is enabled alongside a production env flag."""
    if not env_bool(ENV_DEV_AUTH_BYPASS, DEFAULT_DEV_AUTH_BYPASS):
        return
    env = env_str(ENV_ENVIRONMENT, "").lower()
    if env in ("production", "prod"):
        raise RuntimeError(
            f"DEV_AUTH_BYPASS=true is not allowed when {ENV_ENVIRONMENT}={env!r}. "
            "Unset DEV_AUTH_BYPASS before starting in production."
        )


async def _check_runner_config(roles: ProcessRoles) -> None:
    """Refuse startup when this backend may still SEED the Default runner (the seed
    has not run) from a `SANDBOX_RUNNER_URL` that is malformed or plain http to a remote host, an
    unsafe `SANDBOX_RUNNER_TOKEN`, an unreadable `SANDBOX_RUNNER_TLS_CA`, or with
    `ENVIRONMENTS_ENABLED=true` in production. Once the seed has run the runners live in the
    database: a leftover value is ignored, with a WARNING saying so (the in-process dev runner's
    own settings are still checked). A backend that calls no runner checks nothing.
    """
    from backend.services.sandbox_runners import seed_has_run

    try:
        if await seed_has_run():
            ignored = ignored_seed_variables()
            for name in ignored:
                logger.warning(
                    "%s is set but runners are managed under Admin → System → Sandbox runners; "
                    "it is ignored",
                    name,
                )
            check_embedded_runner_config(roles)
        else:
            check_backend_runner_config(roles)
    except SandboxRunnerConfigError as exc:
        raise RuntimeError(str(exc)) from exc


def _check_process_role() -> ProcessRoles:
    """Parse+validate `PROCESS_ROLE`/`WORKER_ROLES` before anything else runs
    AND refuse to serve HTTP from this ASGI
     app if the resolved role says it shouldn't
     (`ProcessRoles.runs_http` was dead code before this: no
     caller ever read it, so `PROCESS_ROLE=worker` under `uvicorn
     backend.main:app` served HTTP AND started the loops, directly
     contradicting ARCHITECTURE.md's "loops only, no HTTP server" for that
     role. `python -m backend.worker` — never this module — is the correct
     entrypoint for `worker`).

     Pure config check, no DB dependency — runs before the startup DB probe,
     since there's no reason to wait on the database just to find out the
     process is misconfigured. Mirrors the DB probe's own posture: one clear
     CRITICAL line, then a hard `os._exit(1)` — never a raw traceback — on
     anything `resolve_process_roles()` rejects, OR on a resolved role that
     does not serve HTTP.
    """
    try:
        roles = resolve_process_roles()
    except ProcessRoleConfigError as exc:
        logger.critical(str(exc))
        logging.shutdown()
        os._exit(1)
    if not roles.runs_http:
        entrypoint = roles.dedicated_entrypoint or "python -m backend.worker"
        logger.critical(
            "PROCESS_ROLE=%r has no HTTP server (runs_http=False) but this process "
            "was started as an ASGI app (uvicorn backend.main:app). Use "
            "`%s` for a `%s`-role process instead.",
            roles.process_role,
            entrypoint,
            roles.process_role,
        )
        logging.shutdown()
        os._exit(1)
    return roles


def _check_blob_store() -> BlobStore:
    """Resolve+validate ``BLOB_STORE`` before anything else runs — mirrors ``_check_process_role``
    above exactly: pure config
    check, no DB dependency, runs before the startup DB probe, one clear
    CRITICAL line and a hard ``os._exit(1)`` on anything
    ``get_blob_store()`` rejects (an unrecognized value, or a recognized
    value — ``filesystem``/``s3`` — with no backend implementation yet),
    never a raw traceback.
    """
    try:
        return get_blob_store()
    except BlobStoreConfigError as exc:
        logger.critical(str(exc))
        logging.shutdown()
        os._exit(1)


def _check_bus_backend() -> None:
    """Resolve+validate ``BUS_BACKEND`` before anything else runs - mirrors ``_check_blob_store``:
    a pure config check, one CRITICAL
    line and a hard ``os._exit(1)`` on an unrecognised value, never a
    traceback."""
    try:
        resolve_bus_backend()
    except BusConfigError as exc:
        logger.critical(str(exc))
        logging.shutdown()
        os._exit(1)


def _fail_startup(dsn: str, exc: BaseException, formatter) -> None:
    """Log exactly one CRITICAL line and hard-exit — the probe's only exit door.

    Two belts against a formatting bug itself replacing the CRITICAL line
    with a traceback: `formatter` is called inside its
    own `try`, and if IT raises for any reason, a minimal, hardcoded-safe
    message is logged instead — never the formatter's traceback. `dsn` and
    `exc` are never interpolated directly here (only `formatter(dsn, exc)`
    is, and its own redaction is what makes that safe); the fallback message
    below names only `type(exc).__name__`, never `str(exc)` or `dsn`, so it
    cannot leak a credential even if the *formatter itself* is what's broken.

    `logging.shutdown()` runs before `os._exit()` — cheap
    insurance for the day `_setup_file_logging()` grows a buffered/queued
    handler; today's `FileHandler`/`StreamHandler` both flush per `emit()`,
    but `os._exit()` runs no `atexit`/`finally`/handler `close()`, so nothing
    else would flush a future buffered handler before the process dies.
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


async def _check_database_ready() -> None:
    """Probe DB reachability + migration head before anything else runs.

     Must run before `seed_all()` and before any background task is created —
     an unreachable/unmigrated database otherwise produces a traceback storm:
     one from `seed_all()`, then one per tick from every background loop
     (manifest refresher, reapers, scheduler), all of which start regardless.

     On failure this logs exactly ONE CRITICAL line (redacted DSN, the
     underlying error's one-line summary, which env var to check) and hard-
     exits the process with `os._exit(1)` — deliberately not a plain `raise`.
     Any exception raised from inside this lifespan (including
     `SystemExit`) is caught by Starlette's own lifespan protocol wrapper
     (`starlette.routing.Router.lifespan`), which formats a full traceback and
     logs it a second time via uvicorn's `uvicorn.error` logger before
     re-raising, and uvicorn's own top-level `run()` then calls `sys.exit(3)`
     regardless of the exception's original exit code — producing a traceback
     plus the wrong exit code instead of a single clean line. `os._exit()` terminates immediately
     and bypasses all of that.

     The bare `except Exception` at the end is deliberate defense-in-depth
    `check_database_ready()` is designed so every path
     through it raises one of the three typed errors above or returns
     normally, but a bug in that module which neither its own guards nor this
     one anticipated must still produce exactly one CRITICAL line and a hard
     exit here, never a raw traceback escaping the lifespan.
    """
    dsn = env_str(ENV_DATABASE_URL, DEFAULT_DB_URL_ASYNC)
    try:
        await check_database_ready()
    except DatabaseUnreachableError as exc:
        _fail_startup(dsn, exc, format_unreachable_message)
    except DatabaseNotMigratedError as exc:
        _fail_startup(dsn, exc, format_not_migrated_message)
    except DatabaseSchemaAheadError as exc:
        _fail_startup(dsn, exc, format_schema_ahead_message)
    except Exception as exc:  # noqa: BLE001 - last-resort backstop, see docstring
        _fail_startup(dsn, exc, format_unexpected_probe_error_message)


@asynccontextmanager
async def lifespan(app: FastAPI):
    roles = _check_process_role()
    _check_blob_store()
    _check_bus_backend()
    get_version_info()  # parse the build's release info once; a bad value only warns
    await _check_database_ready()
    _check_web_session_key()
    _check_message_encryption_key()
    _check_pgcrypto_key()
    _check_dev_bypass_safety()
    await _check_runner_config(roles)
    # Suppress uvicorn's plain-text access log — AccessLogMiddleware handles it
    # in structured JSON. Must run here (after uvicorn has configured its loggers).
    uva = logging.getLogger("uvicorn.access")
    uva.handlers.clear()
    uva.propagate = False
    await seed_all()
    # Personal-skill steps keep the write tools they ran before approvals (once).
    await run_backfill_at_boot()
    # The live bus - ONE dedicated LISTEN connection - for
    # every process that serves chat (`all`, `web`; a chat worker has its
    # own, in backend/worker.py).
    if roles.process_role in ("all", "web"):
        await start_bus(application_name=IDENTITY.listen_application_name)
    await check_public_url_safety()
    await check_local_admin_boot_safety()

    # Which loop groups this process starts is
    # now role-driven rather than unconditional. `all` (the default, unset
    # `PROCESS_ROLE`) starts both groups, matching every earlier single-process behaviour
    # exactly; `web` starts neither (see `_web_mode_housekeeping_warning`
    # below for what it starts INSTEAD); `worker` starts whichever of
    # `WORKER_ROLES` it was configured with. See `backend/process_role.py`.
    logger.info(
        "Process role: %s (worker_roles=%s) — housekeeping=%s scheduler=%s orchestrator=%s",
        roles.process_role,
        sorted(roles.worker_roles) if roles.process_role == "worker" else "n/a",
        roles.runs_housekeeping,
        roles.runs_scheduler,
        roles.runs_orchestrator,
    )
    loops: dict[str, asyncio.Task] = {}
    if roles.runs_housekeeping:
        loops["housekeeping_group"] = asyncio.create_task(_run_housekeeping_group())
    if roles.runs_scheduler:
        loops["automation_scheduler"] = asyncio.create_task(run_scheduler_loop())
    if roles.runs_orchestrator:
        # Environment image builds (and tests).
        loops["orchestrator"] = asyncio.create_task(run_orchestrator_loop())
    if roles.process_role == "web":
        # No loop runs in `web` mode — this task only WATCHES for one and
        # warns once if it never sees a leader.
        loops["web_mode_housekeeping_warning"] = asyncio.create_task(
            _web_mode_housekeeping_warning()
        )

    # `all` runs a chat runner in-process, through the same
    # code path as a dedicated `chat` worker; `web` runs none (it only enqueues
    # prompts and relays frames).
    chat_runner: ChatRunner | None = None
    if roles.runs_chat_runner:
        chat_runner = ChatRunner(get_turn_runner(), run_claimed_turn)  # type: ignore[arg-type]
        await chat_runner.start()

    # Every process publishes what it is doing (its pool,
    # who holds each connection, the calls in flight) to its `process_activity`
    # row, overwritten in place.
    activity_publisher = ActivityPublisher(
        chat_slots=(lambda: (chat_runner.turns.running_count, chat_runner.cap))
        if chat_runner is not None
        else (lambda: None),
    )
    activity_publisher.start()

    # `all` mode with ENVIRONMENTS_ENABLED=true also
    # serves the sandbox runner's API in-process (dev only). Imported lazily
    # so a backend that never enables it never loads the runner.
    embedded_runner = None
    if roles.process_role == "all":
        from backend.sandbox_runner.embedded import start_embedded_runner

        embedded_runner = await start_embedded_runner(roles)

    try:
        yield
    finally:
        for loop in loops.values():
            loop.cancel()
        # The in-process runner stops inside the SAME bounded wait as
        # the loops below (one shared shutdown budget, see
        # LOOP_SHUTDOWN_TIMEOUT_SECONDS), not as a phase of its own.
        runner_tasks = [embedded_runner.request_stop()] if embedded_runner is not None else []
        # Shutdown budget:
        # in-flight manual/webhook runs are cancelled TOGETHER with the
        # loops above, in the SAME bounded wait below — not as a separate
        # sequential phase (two `LOOP_SHUTDOWN_TIMEOUT_SECONDS`-bounded
        # phases plus the 1s activity-row removal and the drain would total
        # 3s + 3s + 1s + 5s = 12s, two seconds OVER Docker's 10s default
        # `stop_grace_period`; see
        # `backend.constants.LOOP_SHUTDOWN_TIMEOUT_SECONDS`'s own
        # docstring for the full arithmetic and the test that pins it).
        in_flight_tasks = request_cancel_in_flight_runs()
        # `.cancel()` only REQUESTS cancellation — it
        # schedules a `CancelledError` at the loop's next await point but
        # does not wait for it to actually be handled. A loop's own
        # `except CancelledError` / `finally` block can itself schedule a
        # NEW fire-and-forget audit/trace write on the way out (the real,
        # production-reachable case: `automations/runner.py`'s
        # `finally: write_audit_event(...)`, hit when the scheduler loop is
        # cancelled mid-run — or `graph_runner.run_graph`'s
        # own `except asyncio.CancelledError:` branch closing an in-flight
        # run's row). `drain_pending_writes()` below only awaits whatever
        # is ALREADY in the registry at the moment it's called — in the
        # common case (registry empty) it returns before its first
        # `await`, i.e. before any of these tasks have even started
        # unwinding. Awaiting them here, between the cancellations and the
        # drain, guarantees every write a cancellation handler schedules is
        # already registered by the time the drain takes its snapshot.
        #
        # `asyncio.gather(..., return_exceptions=True)`
        # had no ceiling — a loop's own cancellation handler can itself hang
        # (the real shape: `automations/scheduler.py`'s
        # `finally: await release_run_lock(...)` on a stuck DB call;
        # measured 8.1s with no timeout). `asyncio.wait(...,
        # timeout=LOOP_SHUTDOWN_TIMEOUT_SECONDS)` caps that wait instead: a
        # task still pending when it fires is logged and left to finish (or
        # not) on its own, but shutdown proceeds regardless — one hung
        # cancellation handler must not block anything else's writes from
        # ever reaching the drain below. The combined set can be empty (no
        # loops for an unreachable role combination — every valid role
        # starts at least one, per `resolve_process_roles` — AND nothing
        # in flight), but `asyncio.wait` raises on an empty iterable, so
        # this is guarded anyway.
        # Running chat turns get a short drain to save their
        # answer, in the SAME shared budget (CHAT_TURN_SHUTDOWN_DRAIN_SECONDS is
        # kept well under LOOP_SHUTDOWN_TIMEOUT_SECONDS); one still running
        # after it is cancelled and keeps its checkpoint, so Continue is offered.
        # with a runner, it stops claiming, drains, hands the rest back
        # to the queue (checkpoints kept, not counted) and removes its presence
        # row; without one (`web`) the turn runner just closes its bus layer.
        chat_turn_drain = asyncio.create_task(
            chat_runner.stop()
            if chat_runner is not None
            else get_turn_runner().shutdown(CHAT_TURN_SHUTDOWN_DRAIN_SECONDS)
        )
        all_tasks = [
            *loops.values(),
            *in_flight_tasks,
            *runner_tasks,
            chat_turn_drain,
        ]
        if all_tasks:
            _done, pending = await asyncio.wait(all_tasks, timeout=LOOP_SHUTDOWN_TIMEOUT_SECONDS)
            if pending:
                stuck_loops = [name for name, task in loops.items() if task in pending]
                stuck_runs = sum(1 for task in in_flight_tasks if task in pending)
                logger.warning(
                    "lifespan shutdown: %d task(s) did not finish cancelling within "
                    "%.1fs, proceeding to drain anyway: %d loop(s)=%s, %d in-flight "
                    "run(s) still pending (will close as error via the abandoned-run "
                    "reaper if they never finish)",
                    len(pending),
                    LOOP_SHUTDOWN_TIMEOUT_SECONDS,
                    len(stuck_loops),
                    stuck_loops,
                    stuck_runs,
                )
        # The activity row is removed only now, after the drain, so
        # it stays visible while turns finish; bounded, before the engine goes.
        try:
            await asyncio.wait_for(
                activity_publisher.stop(), timeout=PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS
            )
        except Exception:  # noqa: BLE001 - shutdown must carry on (TimeoutError included)
            logger.warning("activity publisher did not stop cleanly", exc_info=True)
        # Drain outstanding fire-and-forget
        # audit/trace write tasks before the engine is disposed — a request
        # handled just before shutdown (or one of the loops/runs just
        # awaited above) may still have a pending `write_audit_event`/
        # `write_trace_event`/etc. task in flight, and disposing the engine
        # out from under it would drop the write and can leave the
        # connection idle-in-transaction. Must run AFTER the loops/runs
        # above are cancelled and (at least given a chance to be) awaited,
        # and BEFORE `dispose_engine()` below.
        # The drained runner refuses new turns for good: a fresh one serves any
        # later start of the app in this process (tests, a reload).
        set_turn_runner(None)
        await drain_pending_writes()
        await stop_bus()
        await dispose_engine()


def _resolve_cors_origins() -> list[str]:
    """Parse the CORS allowlist; compat shims prepend/append extra origins if set.

    Deliberately NOT routed through env_str — CORS_ALLOW_ORIGINS is the one env var in this
    codebase where
    an explicit empty string is a MEANINGFUL, documented value ("allow
    nothing"), not an "unset, use the dev default" signal. Every Docker
    deployment's `docker-compose.prod.yml` passes
    `CORS_ALLOW_ORIGINS: ${CORS_ALLOW_ORIGINS:-}`, so `''` is what EVERY
    production install that hasn't overridden it actually sends — treating
    that as unset would silently widen the CORS allowlist to
    DEFAULT_CORS_ALLOW_ORIGINS's three localhost origins (+ `file://`) on
    every existing deployment on upgrade, with no changelog entry. See
    `.env.example`'s own CORS_ALLOW_ORIGINS paragraph ("this is an active
    choice, not a dormant default ... fully replaces, not merges with,
    DEFAULT_CORS_ALLOW_ORIGINS") — that statement is only true if `''`
    really does mean "no origins", which requires the raw,
    absent-only-fallback `os.environ.get(...)` read below, same as the
    PROCESS_ROLE/WORKER_ROLES/BLOB_STORE closed-set-enum exceptions
    (CLAUDE.md's Constants Convention) for the opposite reason: those
    reject an explicit '' outright, this one accepts it as real input.

    Extracted to its own function (rather than inlined in create_app())
    so `backend/tests/unit/test_compose_env_passthrough.py` can assert on
    the REAL resolved list, not a re-implementation of this parsing.
    """
    raw = os.environ.get(ENV_CORS_ALLOW_ORIGINS, DEFAULT_CORS_ALLOW_ORIGINS)
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    compat = env_str(ENV_ADMIN_PORTAL_ORIGIN, None)
    if compat and compat not in origins:
        origins.insert(0, compat)
    web_allowed_origin = resolve_web_allowed_origin()
    if web_allowed_origin and web_allowed_origin not in origins:
        origins.append(web_allowed_origin)
    return origins


def create_app() -> FastAPI:
    app = FastAPI(title="CollHive", lifespan=lifespan)

    origins = _resolve_cors_origins()
    logger.info("CORS origins: %s", origins)
    # The MCP OAuth consent pages post a claim handle only to
    # CollHive's own origins — this allowlist among them (backend/api/oauth_mcp.py).
    app.state.cors_origins = origins

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Version enforcement — must wrap CORS so 426 responses include CORS headers.
    app.add_middleware(VersionEnforcementMiddleware)

    # Access log + request-ID correlation — outermost, wraps everything.
    app.add_middleware(AccessLogMiddleware)

    # Each request is the holder of the connections it checks out
    # (outermost, so even the other middleware's own queries count as the
    # request's; the route is read from the scope once the router matched it).
    app.add_middleware(ActivityHolderMiddleware)

    # Exception handlers fire inside FastAPI's ExceptionMiddleware, which is
    # inside AccessLogMiddleware — so request_id_ctx is set when they log.
    app.add_exception_handler(HTTPException, log_http_exception)
    app.add_exception_handler(Exception, log_unhandled_exception)

    app.include_router(health_router)
    app.include_router(auth_local_router)
    app.include_router(auth_native_router)
    app.include_router(auth_web_router)
    app.include_router(automations_router)
    app.include_router(automation_webhooks_router)
    app.include_router(conversations_router)
    app.include_router(prompt_improvement_router)
    app.include_router(push_router)
    app.include_router(dashboard_router)
    app.include_router(live_view_router)
    app.include_router(local_mcp_servers_router)
    app.include_router(tenant_router)
    app.include_router(me_router)
    app.include_router(employee_router)
    app.include_router(chat_router)
    app.include_router(oauth_mcp_router)
    app.include_router(oauth_pending_router)

    app.include_router(admin_automation_blocks_router)
    app.include_router(admin_automation_blueprints_router)
    app.include_router(admin_automation_runs_router)
    app.include_router(admin_chat_runners_router)
    app.include_router(admin_platform_activity_router)
    app.include_router(admin_skills_router)
    app.include_router(admin_personas_router)
    app.include_router(admin_mcp_router)
    app.include_router(admin_local_mcp_router)
    app.include_router(admin_execution_environments_router)
    app.include_router(admin_services_router)
    app.include_router(admin_definition_settings_router)
    app.include_router(admin_definitions_router)
    app.include_router(admin_definition_sources_router)
    app.include_router(admin_sandbox_runners_router)
    app.include_router(admin_builtin_tools_router)
    app.include_router(admin_providers_router)
    app.include_router(admin_models_router)
    app.include_router(admin_model_chains_router)
    app.include_router(admin_tenant_router)
    app.include_router(admin_system_router)
    app.include_router(admin_agent_router)
    app.include_router(admin_agent_ws_router)
    app.include_router(admin_audit_router)
    app.include_router(admin_audit_stats_router)
    app.include_router(admin_api_wrappers_router)
    app.include_router(admin_conversations_router)
    app.include_router(admin_credentials_router)
    app.include_router(admin_users_router)
    app.include_router(admin_security_profiles_router)
    app.include_router(admin_groups_router)

    return app


app = create_app()


# ---------------------------------------------------------------------------
# `web`-mode housekeeping warning
#
# The five housekeeping loop bodies + the leader-locked `_run_housekeeping_group`
# wrapper live in `backend/housekeeping.py`, not here — see that module's
# docstring for why (`backend/worker.py` needs to start the exact same loop
# code with no HTTP server and no second run of this module's own logging
# setup, which importing `backend.main` itself would trigger).
# ---------------------------------------------------------------------------


async def _web_mode_housekeeping_warning() -> None:
    """Started only in `web` mode (zero loops run here) — waits
    `WEB_MODE_HOUSEKEEPING_WARN_SECONDS`, then logs ONE WARNING if no
    instance appears to be running housekeeping: a deployment that forgot
    to run a `worker` (or an `all`-mode instance) otherwise fails
    completely silently — no manifest refresh, no reaping, no conversation
    retention, forever, with nothing in the logs to say why.

    Checks exactly once, not periodically — a fresh `web`-mode process
    restart re-checks from zero, which is exactly the right behaviour (a
    worker that shows up 90s after a fresh web-tier restart should not
    still be warned about 30s later). Never raises — a failed check (e.g. a
    transient DB blip) logs and the task simply ends; it is not itself a
    load-bearing loop and never needs retrying by design.
    """
    await asyncio.sleep(WEB_MODE_HOUSEKEEPING_WARN_SECONDS)
    try:
        leader_present = await probe_leader_present()
    except Exception:
        logger.exception("Web-mode housekeeping-leader check failed")
        return
    if not leader_present:
        logger.warning(
            "No housekeeping leader detected after %.0fs in `web` mode — no "
            "instance appears to be running the manifest refresher or the "
            "reapers (OAuth-consent, native-auth-codes, conversation-retention, "
            "automation-run). Start a `worker` process (PROCESS_ROLE=worker, "
            "WORKER_ROLES including housekeeping) or an `all`-mode instance. "
            "See DEPLOYMENT.md.",
            WEB_MODE_HOUSEKEEPING_WARN_SECONDS,
        )
