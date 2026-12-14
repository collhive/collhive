"""Role-driven loop startup in ``backend/main.py``'s lifespan.

Complements ``test_lifespan_shutdown_drain.py`` (which covers the default
`all` role's shutdown-ordering invariant in depth) with the OTHER roles and
the two remaining scope-9 requirements this file owns:

- `web` starts zero housekeeping/scheduler loops.
- an invalid `PROCESS_ROLE` refuses to start (one CRITICAL line, hard exit).
- the `web`-mode housekeeping warning fires when no leader is visible, and
  does NOT fire when one is.

Same fixture shape as ``test_lifespan_shutdown_drain.py`` — see that file's
module docstring for why ``default_engine`` patches BOTH
``backend.db.session.engine`` and
``backend.services.housekeeping_leader._default_engine``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.db.session as db_session
import backend.main as main
import backend.sandbox_runner.embedded as embedded
import backend.services.housekeeping_leader as housekeeping_leader
import backend.services.process_activity as process_activity
from backend.constants import ENV_PROCESS_ROLE
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.sandbox_runner.client import SandboxRunnerUnavailableError, get_runner_client
from backend.services import sandbox_runners
from backend.services.housekeeping_leader import acquire_leader_lock, release_leader_lock
from backend.tests.fixtures.reaped_engine import EXPECTED_STRANDED, take_stranded
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_HOUSEKEEPING_SCHEDULER_NAMES = frozenset({"_run_housekeeping_group", "run_scheduler_loop"})
# `all` also runs the orchestrator loop in-process.
_ORCHESTRATOR_NAME = "run_orchestrator_loop"
PUBLISHER_TASK = "process-activity-publisher"  # the name ActivityPublisher.start gives its task


@pytest_asyncio.fixture
async def default_engine(monkeypatch):
    engine = create_async_engine(ASYNC_URL)
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(housekeeping_leader, "_default_engine", engine)
    yield engine
    await engine.dispose()


@pytest.fixture(autouse=True)
def _skip_unrelated_startup_steps(monkeypatch):
    """Mirrors test_lifespan_shutdown_drain.py's own fixture of this name."""

    async def _noop():
        return None

    monkeypatch.setattr(main, "seed_all", _noop)
    monkeypatch.setattr(main, "check_public_url_safety", _noop)

    def _fake_hard_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(main.os, "_exit", _fake_hard_exit)


def _spy_loop_task_names(monkeypatch) -> list[str]:
    """Records the __name__ of every coroutine asyncio.create_task schedules
    that matches a housekeeping/scheduler/web-mode-warning loop name."""
    names: list[str] = []
    real_create_task = asyncio.create_task
    watched = _HOUSEKEEPING_SCHEDULER_NAMES | {"_web_mode_housekeeping_warning", _ORCHESTRATOR_NAME}

    def _spy(coro, *args, **kwargs):
        task = real_create_task(coro, *args, **kwargs)
        name = getattr(coro, "__name__", None)
        if name in watched:
            names.append(name)
        return task

    monkeypatch.setattr(main.asyncio, "create_task", _spy)
    return names


# ---------------------------------------------------------------------------
# `web` mode starts zero housekeeping/scheduler loops
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_mode_starts_zero_housekeeping_or_scheduler_loops(monkeypatch, default_engine):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    created = _spy_loop_task_names(monkeypatch)

    app = FastAPI()
    async with main.lifespan(app):
        await asyncio.sleep(0.05)

    assert created == ["_web_mode_housekeeping_warning"], (
        f"web mode must start no housekeeping/scheduler loop, got {created}"
    )


@pytest.mark.asyncio
async def test_all_mode_starts_both_housekeeping_and_scheduler(monkeypatch, default_engine):
    """Default (unset) PROCESS_ROLE — mirrors the earlier behaviour exactly:
    both loop groups start, no web-mode-warning task."""
    monkeypatch.delenv(ENV_PROCESS_ROLE, raising=False)
    created = _spy_loop_task_names(monkeypatch)

    app = FastAPI()
    async with main.lifespan(app):
        await asyncio.sleep(0.05)

    assert set(created) == _HOUSEKEEPING_SCHEDULER_NAMES | {_ORCHESTRATOR_NAME}, (
        f"all mode must start every loop group and no web-mode warning, got {created}"
    )


# ---------------------------------------------------------------------------
# Invalid PROCESS_ROLE refuses to start
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalid_process_role_refuses_to_start(monkeypatch, caplog):
    """One CRITICAL line, then a hard exit — runs BEFORE the DB probe, so
    no `default_engine` fixture is needed (and using it would hide a
    regression that made this check run too late)."""
    monkeypatch.setenv(ENV_PROCESS_ROLE, "not-a-real-role")

    def _fake_hard_exit(code):
        raise SystemExit(code)

    monkeypatch.setattr(main.os, "_exit", _fake_hard_exit)

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass  # pragma: no cover - must never be reached

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert "PROCESS_ROLE" in critical_records[0].getMessage()
    assert "not-a-real-role" in critical_records[0].getMessage()


# ---------------------------------------------------------------------------
# The web-mode housekeeping warning
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_web_mode_warning_fires_when_no_leader_present(monkeypatch, default_engine, caplog):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    monkeypatch.setattr(main, "WEB_MODE_HOUSEKEEPING_WARN_SECONDS", 0.05)

    app = FastAPI()
    with caplog.at_level(logging.WARNING):
        async with main.lifespan(app):
            await asyncio.sleep(0.3)  # several multiples of the 0.05s wait

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("No housekeeping leader detected" in r.getMessage() for r in warnings), (
        f"expected the web-mode housekeeping warning, got {[r.getMessage() for r in warnings]}"
    )


@pytest.mark.asyncio
async def test_web_mode_warning_does_not_fire_when_a_leader_is_present(
    monkeypatch, default_engine, caplog
):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    monkeypatch.setattr(main, "WEB_MODE_HOUSEKEEPING_WARN_SECONDS", 0.05)

    leader_engine = create_async_engine(ASYNC_URL)
    try:
        async with leader_engine.connect() as leader_conn:
            assert await acquire_leader_lock(leader_conn) is True

            app = FastAPI()
            with caplog.at_level(logging.WARNING):
                async with main.lifespan(app):
                    await asyncio.sleep(0.3)

            await release_leader_lock(leader_conn)
    finally:
        await leader_engine.dispose()

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert not any("No housekeeping leader detected" in r.getMessage() for r in warnings), (
        f"the web-mode warning must not fire while a leader holds the lock, "
        f"got {[r.getMessage() for r in warnings]}"
    )


# ---------------------------------------------------------------------------
# The sandbox-runner role and `all` mode's in-process dev runner
# ---------------------------------------------------------------------------

_SANDBOX_RUNNER_VARS = (
    "ENVIRONMENT",
    "SANDBOX_RUNNER_TOKEN",
    "SANDBOX_RUNNER_BIND",
    "SANDBOX_RUNNER_URL",
    "SANDBOX_RUNNER_TLS_CA",
    "SANDBOX_RUNNER_TLS_CERT",
    "SANDBOX_RUNNER_TLS_KEY",
    "ENVIRONMENTS_ENABLED",
    "ENVIRONMENT_RUNTIME",
    "ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES",
    "DOCKER_HOST",
)


@pytest.fixture
def _clean_runner_env(monkeypatch):
    for var in _SANDBOX_RUNNER_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "entrypoint"),
    [
        ("sandbox-runner", "python -m backend.sandbox_runner"),
        # The egress proxy role.
        ("egress-proxy", "python -m backend.egress_proxy"),
    ],
)
async def test_service_roles_refuse_the_asgi_app(monkeypatch, caplog, role, entrypoint):
    monkeypatch.setenv(ENV_PROCESS_ROLE, role)

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass  # pragma: no cover - must never be reached

    critical = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical) == 1
    assert entrypoint in critical[0].getMessage()


@pytest.mark.asyncio
async def test_backend_with_a_runner_url_refuses_production_without_a_token(
    monkeypatch, default_engine, _clean_runner_env
):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-runner:8100")
    # The other production key guards run first; satisfy them.
    for var in ("WEB_SESSION_SIGNING_KEY", "MESSAGE_ENCRYPTION_KEY", "PGCRYPTO_KEY"):
        monkeypatch.setenv(var, f"real-{var.lower()}")

    with pytest.raises(RuntimeError, match="SANDBOX_RUNNER_TOKEN is not set"):
        async with main.lifespan(FastAPI()):
            pass  # pragma: no cover - must never be reached


@pytest.mark.asyncio
async def test_all_mode_without_environments_enabled_serves_no_sandbox_runner(
    monkeypatch, default_engine, _clean_runner_env
):
    monkeypatch.delenv(ENV_PROCESS_ROLE, raising=False)
    port = _free_port()
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", f"127.0.0.1:{port}")

    async with main.lifespan(FastAPI()):
        await asyncio.sleep(0.2)
        with pytest.raises(httpx.ConnectError):
            async with httpx.AsyncClient() as client:
                await client.get(f"http://127.0.0.1:{port}/healthz")


@pytest.mark.asyncio
async def test_all_mode_with_environments_enabled_serves_the_runner_in_process(
    monkeypatch, default_engine, _clean_runner_env, tmp_path
):
    monkeypatch.delenv(ENV_PROCESS_ROLE, raising=False)
    port = _free_port()
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", f"127.0.0.1:{port}")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "embedded-test-token")
    handle = EmulatedHandle(EmulatedDocker(tmp_path))
    monkeypatch.setattr(embedded, "DockerHandle", lambda _url: handle)

    async with main.lifespan(FastAPI()):
        # The backend's own client reaches it on loopback with no URL set.
        client = get_runner_client(sandbox_runners.implicit_endpoint())
        health = None
        for _ in range(100):
            try:
                health = await client.health()
                break
            except SandboxRunnerUnavailableError:
                await asyncio.sleep(0.05)
        assert health is not None and health.status == "ok"

    # Stopped with the lifespan, closing its Docker connection.
    assert handle.closed
    with pytest.raises(httpx.ConnectError):
        async with httpx.AsyncClient() as http:
            await http.get(f"http://127.0.0.1:{port}/healthz")


def _satisfy_other_production_guards(monkeypatch):
    for var in ("WEB_SESSION_SIGNING_KEY", "MESSAGE_ENCRYPTION_KEY", "PGCRYPTO_KEY"):
        monkeypatch.setenv(var, f"real-{var.lower()}")


@pytest.mark.asyncio
async def test_backend_refuses_plain_http_to_a_remote_runner(
    monkeypatch, default_engine, _clean_runner_env
):
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://runner.example.com:8100")

    with pytest.raises(RuntimeError, match="https://"):
        async with main.lifespan(FastAPI()):
            pass  # pragma: no cover - must never be reached


@pytest.mark.asyncio
async def test_all_mode_refuses_the_in_process_runner_in_production(
    monkeypatch, default_engine, _clean_runner_env
):
    """In production the runner is its own service, the only Docker holder."""
    monkeypatch.delenv(ENV_PROCESS_ROLE, raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "a-real-secret")
    _satisfy_other_production_guards(monkeypatch)

    with pytest.raises(RuntimeError, match="development only"):
        async with main.lifespan(FastAPI()):
            pass  # pragma: no cover - must never be reached


@pytest.mark.asyncio
async def test_all_mode_with_environments_enabled_but_no_docker_starts_without_it(
    monkeypatch, default_engine, _clean_runner_env, caplog, tmp_path
):
    """A laptop without Docker still starts: one WARNING, no runner."""
    monkeypatch.delenv(ENV_PROCESS_ROLE, raising=False)
    port = _free_port()
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    monkeypatch.setenv("SANDBOX_RUNNER_BIND", f"127.0.0.1:{port}")
    handle = EmulatedHandle(EmulatedDocker(tmp_path), reachable=False)
    monkeypatch.setattr(embedded, "DockerHandle", lambda _url: handle)

    with caplog.at_level(logging.WARNING):
        async with main.lifespan(FastAPI()):
            await asyncio.sleep(0.2)
            with pytest.raises(httpx.ConnectError):
                async with httpx.AsyncClient() as client:
                    await client.get(f"http://127.0.0.1:{port}/healthz")

    assert handle.closed
    assert any("Docker is not reachable" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_all_mode_with_environments_enabled_refuses_an_unknown_runtime(
    monkeypatch, default_engine, _clean_runner_env
):
    monkeypatch.delenv(ENV_PROCESS_ROLE, raising=False)
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    monkeypatch.setenv("ENVIRONMENT_RUNTIME", "kata")

    with pytest.raises(RuntimeError, match="ENVIRONMENT_RUNTIME"):
        async with main.lifespan(FastAPI()):
            pass  # pragma: no cover - must never be reached


# ---------------------------------------------------------------------------
# The activity publisher cancelled mid-write at shutdown
# ---------------------------------------------------------------------------


def _hold_publisher_after_begin(monkeypatch) -> list[bool]:
    """Make the lifespan's cancel land inside the publisher's BEGIN: the server has run
    it, the adapter has not yet marked the transaction started. Only the publisher's task is
    held."""
    from sqlalchemy.dialects.postgresql.asyncpg import AsyncAdapt_asyncpg_connection

    real_start = AsyncAdapt_asyncpg_connection._start_transaction
    held: list[bool] = []

    async def start_transaction(self):
        task = asyncio.current_task()
        if (
            self.isolation_level == "autocommit"
            or task is None
            or task.get_name() != PUBLISHER_TASK
        ):
            return await real_start(self)
        # The adapter's own steps, with the hold between the server running BEGIN and the
        # adapter marking the transaction started (``_started``), where the cancel landed.
        self._transaction = self._connection.transaction(
            isolation=self.isolation_level, readonly=self.readonly, deferrable=self.deferrable
        )
        await self._transaction.start()
        held.append(True)
        await asyncio.sleep(30)
        self._started = True

    monkeypatch.setattr(AsyncAdapt_asyncpg_connection, "_start_transaction", start_transaction)
    return held


async def _idle_in_transaction_backends(engine) -> int:
    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "select count(*) from pg_stat_activity "
                "where datname = current_database() and state = 'idle in transaction'"
            )
        )
        return result.scalar_one()


@pytest.mark.asyncio
async def test_a_publisher_cancelled_inside_its_begin_strands_nothing_on_a_warm_engine(
    monkeypatch, default_engine
):
    """The production shape: the app's engine is warm (the startup probe connects first), so
    a cancel during the publisher's BEGIN invalidates the connection (``CancelledError`` is an
    exit exception to SQLAlchemy) and no backend is left idle in a transaction. This is why
    the shutdown order needs no change: ``ActivityPublisher.stop`` already cancels and awaits
    the task before the engine goes."""
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    monkeypatch.setattr(main, "PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS", 1)
    async with default_engine.connect():  # warm it
        pass
    warm_sessions = async_sessionmaker(default_engine, expire_on_commit=False)

    @asynccontextmanager
    async def warm_session():
        async with warm_sessions() as db:
            yield db

    monkeypatch.setattr(process_activity, "session", warm_session)
    held = _hold_publisher_after_begin(monkeypatch)

    async with main.lifespan(FastAPI()):
        await asyncio.sleep(0.3)

    assert held, "the publisher's BEGIN was never held, so the cancel did not land in it"
    assert await _idle_in_transaction_backends(default_engine) == 0


@pytest.mark.asyncio
async def test_a_publisher_cancelled_inside_its_begin_is_the_cold_engine_effect_only(
    monkeypatch, default_engine
):
    """The harness shape: ``_PerCallSessionFactory`` builds a COLD engine per
    session, and a cancel during BEGIN on a cold engine's first connection leaves it in a
    transaction. The reaper records it as expected (``ActivityPublisher._loop`` is a
    shutdown-cancelled root), not as a stranded session that fails the test."""
    monkeypatch.setenv(ENV_PROCESS_ROLE, "web")
    monkeypatch.setattr(main, "PROCESS_ACTIVITY_STOP_TIMEOUT_SECONDS", 1)
    held = _hold_publisher_after_begin(monkeypatch)
    before = len(EXPECTED_STRANDED)

    async with main.lifespan(FastAPI()):
        await asyncio.sleep(0.3)

    assert held
    mine = [e for e in EXPECTED_STRANDED[before:] if e.root == "ActivityPublisher._loop"]
    assert len(mine) == 1
    assert "process_activity.py" in mine[0].opened_at
    assert not take_stranded()
