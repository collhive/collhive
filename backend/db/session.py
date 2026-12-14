from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from backend.activity.process import IDENTITY
from backend.constants import (
    CHAT_RUNNER_CONCURRENCY,
    CHAT_RUNNER_SLOTS_PER_CONNECTION,
    DEFAULT_DB_MAX_OVERFLOW,
    DEFAULT_DB_POOL_SIZE,
    ENV_DB_MAX_OVERFLOW,
    ENV_DB_POOL_SIZE,
    POOL_HEADROOM,
    RUN_CONCURRENCY_LIMIT,
    WORKER_HOUSEKEEPING_HELD_CONNECTIONS,
    WORKER_ORCHESTRATOR_HELD_CONNECTIONS,
    WORKER_SCHEDULER_HELD_CONNECTIONS,
    env_str,
)
from backend.db import activity_pool
from backend.db.constants import DEFAULT_DB_URL_ASYNC, ENV_DATABASE_URL
from backend.process_role import ProcessRoleConfigError, resolve_process_roles

DATABASE_URL = env_str(ENV_DATABASE_URL, DEFAULT_DB_URL_ASYNC)


def _parse_pool_int(env_var: str, raw: str) -> int:
    """`int(raw)` with a "one clear line" error naming the offending
    variable instead of a bare traceback
    at import — this module is imported very early by almost everything,
    so a typo here used to surface as a `ValueError` deep inside
    `create_async_engine`'s own call stack with no indication which env
    var was the culprit.
    """
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{env_var}={raw!r} is not a valid integer — set it to a whole number, "
            "or unset it to use the computed default."
        ) from exc


def _resolve_pool_size() -> int:
    """The engine's `pool_size` (see `backend/constants.py`'s own pool-sizing comment for
    the full rule and why it changed from the first cut).

    An explicit `DB_POOL_SIZE` always wins, computed HERE at engine
    creation — never by another module mutating `os.environ` ahead of
    this import (the fragile side-channel the first cut used via
    `backend/worker.py::_size_scheduler_pool`, since removed):
    this function calls `resolve_process_roles()` directly, so the
    decision is made in exactly one place, with no import-order
    dependency on which module happens to run first.
    """
    raw = env_str(ENV_DB_POOL_SIZE, None)
    if raw is not None:
        return _parse_pool_int(ENV_DB_POOL_SIZE, raw)
    try:
        roles = resolve_process_roles()
    except ProcessRoleConfigError:
        # An invalid PROCESS_ROLE/WORKER_ROLES is reported properly (one
        # CRITICAL line, hard exit) by main.py's/worker.py's own
        # `_check_process_role()` — this module must not be the FIRST
        # place that error surfaces just because it happens to import
        # earlier in some call chain (e.g. `backend/export_openapi.py`,
        # a bare `alembic` invocation, or a test importing this module in
        # isolation). Fall back to the plain default here; the real check
        # runs soon after in every real entrypoint.
        return DEFAULT_DB_POOL_SIZE
    if roles.process_role == "worker":
        # Each loop group needs at most ONE concurrently-held connection —
        # see the two constants' own docstrings in backend/constants.py.
        needed = POOL_HEADROOM
        if roles.runs_housekeeping:
            needed += WORKER_HOUSEKEEPING_HELD_CONNECTIONS
        if roles.runs_scheduler:
            needed += WORKER_SCHEDULER_HELD_CONNECTIONS
        if roles.runs_orchestrator:
            needed += WORKER_ORCHESTRATOR_HELD_CONNECTIONS
        if roles.runs_chat_runner:
            # A chat turn holds a pooled
            # connection only for its short database work, never across a model,
            # tool or sandbox wait - so the pool follows the slot cap at one
            # connection per CHAT_RUNNER_SLOTS_PER_CONNECTION slots (measured in
            # test_chat_runner_pool.py), not one per slot. The runner's LISTEN
            # connection is the bus's own, outside this pool.
            needed += -(-CHAT_RUNNER_CONCURRENCY // CHAT_RUNNER_SLOTS_PER_CONNECTION)
        return needed
    if roles.process_role in ("sandbox-runner", "egress-proxy"):
        # The sandbox runner and the egress
        # proxy have no database access at all (they never import the service
        # layer) — headroom only, should a stray import ever build the engine.
        return POOL_HEADROOM
    # `all` / `web`: both serve HTTP and therefore run manual/webhook
    # automation triggers (backend/automations/manual_run.py) — sized for
    # RUN_CONCURRENCY_LIMIT concurrent held-connection runs (one run
    # holds one connection for its whole duration) plus HTTP headroom.
    # Deliberately the SAME default for `all` as for `web`, even though
    # `all` also runs its own in-process loops: those need only the tiny
    # `worker`-shaped amount above (at most
    # WORKER_HOUSEKEEPING_HELD_CONNECTIONS + WORKER_SCHEDULER_HELD_CONNECTIONS
    # = 2), comfortably inside this headroom without double-counting it.
    return RUN_CONCURRENCY_LIMIT + POOL_HEADROOM


def _resolve_max_overflow() -> int:
    raw = env_str(ENV_DB_MAX_OVERFLOW, None)
    if raw is not None:
        return _parse_pool_int(ENV_DB_MAX_OVERFLOW, raw)
    return DEFAULT_DB_MAX_OVERFLOW


_POOL_SIZE = _resolve_pool_size()
_MAX_OVERFLOW = _resolve_max_overflow()


def create_app_engine(url: str, *, pool_size: int, max_overflow: int) -> AsyncEngine:
    """The process's engine, as configured for the app (a function so a test can
    build one identical to it against its own database)."""
    return create_async_engine(
        url,
        echo=False,
        hide_parameters=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        # Every connection of this process names it in pg_stat_activity.
        connect_args={"server_settings": {"application_name": IDENTITY.application_name}},
    )


engine = create_app_engine(DATABASE_URL, pool_size=_POOL_SIZE, max_overflow=_MAX_OVERFLOW)
activity_pool.install(engine, max_overflow=_MAX_OVERFLOW)
AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session


async def dispose_engine() -> None:
    """Dispose the process-wide engine's connection pool.

    Exposed here — rather than the module-level ``engine`` object itself —
    so a caller outside ``backend/db/`` (the app lifespan's shutdown path in
    ``backend/main.py``) can close the pool at process exit
    without importing ``backend.db.session.engine`` directly, which
    ``scripts/check-db-access.py`` bans outside ``backend/db/``,
    ``backend/services/``, and ``backend/tests/``. Engine lifecycle
    (creation, disposal) is connection-pool management, not domain data
    access, so it belongs next to where ``engine`` is defined rather than in
    a ``backend/services/`` module that would otherwise have no reason to
    import it.
    """
    await engine.dispose()
