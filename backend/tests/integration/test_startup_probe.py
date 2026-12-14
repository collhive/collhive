"""Integration tests for the startup DB probe.

`backend.main.lifespan` used to run `seed_all()` first, so an unreachable
(or unmigrated) database produced a traceback storm: one from the seed, then
more from every background loop (manifest refresher, reapers, scheduler),
all of which start regardless. These tests prove the probe now runs first
and stops the process before any of that happens.

Message-shape/DSN-redaction unit tests live in
`backend/tests/unit/test_startup_probe_messages.py` (no database).
"""

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

import backend.db.session as db_session
import backend.main as main
from backend.db import startup_probe
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

# A closed TCP port: nothing listens on 127.0.0.1:1 (privileged, never bound
# in this environment), so a connection attempt fails immediately with
# ConnectionRefusedError rather than hanging until a timeout.
_CLOSED_PORT_URL = "postgresql+asyncpg://nouser@127.0.0.1:1/nodb"


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    # Keep every test in this file fast regardless of the production defaults.
    monkeypatch.setenv("DB_STARTUP_RETRIES", "1")
    monkeypatch.setenv("DB_STARTUP_TIMEOUT_SECONDS", "1")


@pytest_asyncio.fixture
async def default_engine(monkeypatch):
    """A fresh engine bound to THIS test's own event loop, wired in as
    `backend.db.session.engine`.

    Reusing the real process-wide module-level engine across tests breaks
    under pytest-asyncio's per-test event loop: asyncpg's connection pool
    binds to whichever loop was running the first time it connects, so a
    second test with a fresh loop hits
    ``RuntimeError: ... got Future ... attached to a different loop``
    (found running this exact file — the first test using the shared engine
    passed, the second failed). A private engine per test, still resolved
    through `backend.db.session.engine` (not passed explicitly), is what
    actually exercises `check_database_ready()`'s "no engine override" path
    without that cross-test leakage.
    """
    engine = create_async_engine(ASYNC_URL)
    monkeypatch.setattr(db_session, "engine", engine)
    yield engine
    await engine.dispose()


# ---------------------------------------------------------------------------
# check_database_ready — the probe layer directly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_database_ready_passes_for_migrated_database(default_engine):
    # No `engine=` override passed to check_database_ready(): it resolves
    # `backend.db.session.engine` itself, which the `default_engine` fixture
    # points at this run's own migrated database (DATABASE_URL, per the
    # dispatch's env-var convention) — `applied_migrations` has already run
    # `alembic upgrade head` against it by the time any test executes.
    await startup_probe.check_database_ready()  # must not raise


@pytest.mark.asyncio
async def test_check_database_ready_raises_unreachable_for_closed_port():
    engine = create_async_engine(_CLOSED_PORT_URL)
    try:
        with pytest.raises(startup_probe.DatabaseUnreachableError):
            await startup_probe.check_database_ready(engine=engine)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_check_database_ready_raises_not_migrated_on_head_mismatch(
    default_engine, monkeypatch
):
    # Reachable, real, migrated database — but pretend the migration head is
    # something else, exactly the "schema behind head" shape. `get_revision`
    # stays real (delegated) so the DB's actual (real, known) version still
    # resolves as "known to this build" and falls into the not-migrated
    # branch, not the schema-ahead one.
    real_script = startup_probe._script_directory()

    class _FakeHeadScript:
        def get_current_head(self):
            return "not-a-real-revision"

        def get_revision(self, id_):
            return real_script.get_revision(id_)

    monkeypatch.setattr(startup_probe, "_script_directory", lambda: _FakeHeadScript())
    with pytest.raises(startup_probe.DatabaseNotMigratedError, match="not-a-real-revision"):
        await startup_probe.check_database_ready()


@pytest.mark.asyncio
async def test_check_database_ready_raises_not_migrated_when_alembic_version_table_missing():
    # A reachable database with no alembic_version table at all — the
    # "never migrated" shape, distinct from "migrated but behind head"
    # above. Simulated with a scratch schema (same physical database, no
    # tables in it) via search_path, rather than standing up a second
    # database.
    schema = f"empty_schema_{uuid.uuid4().hex[:8]}"
    admin_engine = create_async_engine(ASYNC_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    await admin_engine.dispose()

    scratch_engine = create_async_engine(
        ASYNC_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        with pytest.raises(startup_probe.DatabaseNotMigratedError, match="alembic_version"):
            await startup_probe.check_database_ready(engine=scratch_engine)
    finally:
        await scratch_engine.dispose()
        cleanup_engine = create_async_engine(ASYNC_URL)
        async with cleanup_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await cleanup_engine.dispose()


# ---------------------------------------------------------------------------
# backend.main.lifespan — the full wiring: probe first, hard-exit before
# seed_all()/any background task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifespan_exits_before_seed_and_tasks_when_db_unreachable(monkeypatch):
    broken_engine = create_async_engine(_CLOSED_PORT_URL)
    monkeypatch.setattr(db_session, "engine", broken_engine)

    seed_calls = []

    async def fake_seed_all():
        seed_calls.append(1)

    monkeypatch.setattr(main, "seed_all", fake_seed_all)

    created_tasks = []
    real_create_task = asyncio.create_task

    def spy_create_task(coro, *args, **kwargs):
        created_tasks.append(coro)
        return real_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(main.asyncio, "create_task", spy_create_task)

    exit_calls = []

    def fake_hard_exit(code):
        exit_calls.append(code)
        raise SystemExit(code)

    monkeypatch.setattr(main.os, "_exit", fake_hard_exit)

    app = FastAPI()
    with pytest.raises(SystemExit) as exc_info:
        async with main.lifespan(app):
            pytest.fail("lifespan must not yield when the database is unreachable")

    assert exc_info.value.code == 1
    assert exit_calls == [1]
    assert seed_calls == []  # seed_all() must never run
    assert created_tasks == []  # no background loop must ever be scheduled

    await broken_engine.dispose()


@pytest.mark.asyncio
async def test_lifespan_logs_exactly_one_critical_line_when_db_unreachable(monkeypatch, caplog):
    broken_engine = create_async_engine(_CLOSED_PORT_URL)
    monkeypatch.setattr(db_session, "engine", broken_engine)
    monkeypatch.setattr(
        main, "seed_all", lambda: (_ for _ in ()).throw(AssertionError("unreachable"))
    )
    monkeypatch.setattr(
        main.asyncio,
        "create_task",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unreachable")),
    )
    monkeypatch.setattr(main.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    app = FastAPI()
    import logging

    with caplog.at_level(logging.CRITICAL, logger="backend.main"):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert "unreachable" in critical_records[0].message.lower()
    assert "DATABASE_URL" in critical_records[0].message

    await broken_engine.dispose()


# ---------------------------------------------------------------------------
# Migration head resolution must be CWD-independent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_database_ready_passes_regardless_of_process_cwd(
    default_engine, monkeypatch, tmp_path
):
    # The old `Config("alembic.ini")` resolved both the ini file AND its
    # CWD-relative `script_location` against the process's current
    # directory — booting from anywhere but the repo root (e.g. `cd backend
    # && uvicorn backend.main:app`) turned a perfectly healthy database into
    # a traceback storm. `_script_directory()` now resolves from
    # `Path(__file__)`, so this must pass from an arbitrary CWD.
    monkeypatch.chdir(tmp_path)
    await startup_probe.check_database_ready()  # must not raise


@pytest.mark.asyncio
async def test_migration_head_revision_resolves_regardless_of_cwd(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    script = startup_probe._script_directory()
    head = script.get_current_head()
    assert head  # a real revision id, not None/empty


# ---------------------------------------------------------------------------
# A CommandError from the script-directory lookup
# (multiple heads, an unresolvable revision) must become a typed
# DatabaseStartupError, never escape raw — the old code called this OUTSIDE
# every try/except.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_database_ready_converts_script_directory_command_error(
    default_engine, monkeypatch
):
    from alembic.util.exc import CommandError

    def _raise(*args, **kwargs):
        raise CommandError("The script directory has multiple heads (due to branching).")

    monkeypatch.setattr(startup_probe, "_script_directory", _raise)
    with pytest.raises(startup_probe.DatabaseNotMigratedError, match="multiple heads"):
        await startup_probe.check_database_ready()


# ---------------------------------------------------------------------------
# A database schema AHEAD of this build's migration
# history gets a distinct exception/message, not "run alembic upgrade head"
# (which cannot help — it has never heard of that revision).
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def ahead_schema_engine():
    """A scratch schema (same physical database) whose own `alembic_version`
    names a revision that does not exist anywhere in this codebase's real
    migration history — the "rolled back app image, schema already migrated
    forward" shape — without touching the shared database's real
    `alembic_version` row.
    """
    schema = f"ahead_schema_{uuid.uuid4().hex[:8]}"
    fake_revision = f"9999_future_{uuid.uuid4().hex[:8]}"

    admin_engine = create_async_engine(ASYNC_URL)
    async with admin_engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(
            text(f'CREATE TABLE "{schema}".alembic_version (version_num VARCHAR(32) NOT NULL)')
        )
        await conn.execute(
            text(f'INSERT INTO "{schema}".alembic_version (version_num) VALUES (:v)'),
            {"v": fake_revision},
        )
    await admin_engine.dispose()

    scratch_engine = create_async_engine(
        ASYNC_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        yield scratch_engine, fake_revision
    finally:
        await scratch_engine.dispose()
        cleanup_engine = create_async_engine(ASYNC_URL)
        async with cleanup_engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await cleanup_engine.dispose()


@pytest.mark.asyncio
async def test_check_database_ready_raises_schema_ahead_for_unknown_future_revision(
    ahead_schema_engine,
):
    engine, fake_revision = ahead_schema_engine
    with pytest.raises(startup_probe.DatabaseSchemaAheadError, match=fake_revision):
        await startup_probe.check_database_ready(engine=engine)


@pytest.mark.asyncio
async def test_lifespan_reports_schema_ahead_distinctly_when_db_unreachable_is_actually_ahead(
    monkeypatch, ahead_schema_engine, caplog
):
    import logging

    engine, fake_revision = ahead_schema_engine
    monkeypatch.setattr(db_session, "engine", engine)
    monkeypatch.setattr(
        main, "seed_all", lambda: (_ for _ in ()).throw(AssertionError("unreachable"))
    )
    monkeypatch.setattr(main.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL, logger="backend.main"):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    message = critical_records[0].message
    assert fake_revision in message
    assert "alembic upgrade head" not in message  # distinct, non-misleading remedy
    assert "newer" in message.lower() or "ahead" in message.lower()


# ---------------------------------------------------------------------------
# Second safety net — even if a message formatter itself raises,
# `backend.main._fail_startup` must still emit exactly one CRITICAL line and
# hard-exit, never let the formatter's own traceback escape.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fail_startup_falls_back_when_formatter_itself_raises(monkeypatch, caplog):
    import logging

    def _broken_formatter(dsn, exc):
        raise RuntimeError("formatter bug, unrelated to the DB error itself")

    exit_calls = []
    monkeypatch.setattr(main.os, "_exit", lambda code: exit_calls.append(code))

    with caplog.at_level(logging.CRITICAL, logger="backend.main"):
        main._fail_startup(
            "postgresql+asyncpg://u:pw@h/db", RuntimeError("db down"), _broken_formatter
        )

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert "pw" not in critical_records[0].message  # never leak via the fallback path either
    assert exit_calls == [1]  # still exits, even though the formatter blew up


@pytest.mark.asyncio
async def test_fail_startup_calls_logging_shutdown_before_exit(monkeypatch):
    import logging

    calls = []
    monkeypatch.setattr(main.os, "_exit", lambda code: calls.append(("exit", code)))
    monkeypatch.setattr(logging, "shutdown", lambda: calls.append(("shutdown",)))

    main._fail_startup(
        "postgresql+asyncpg:///db",
        startup_probe.DatabaseUnreachableError("x"),
        startup_probe.format_unreachable_message,
    )

    # logging.shutdown() must run BEFORE the hard exit.
    assert calls == [("shutdown",), ("exit", 1)]


# ---------------------------------------------------------------------------
# Second safety net — a bug in the probe that neither of its own
# typed-error paths anticipated must still produce exactly one CRITICAL line
# and a hard exit via `_check_database_ready`'s bare `except Exception`
# backstop, never a raw traceback escaping the lifespan.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifespan_backstop_catches_unexpected_probe_exception(monkeypatch, caplog):
    import logging

    async def _boom():
        raise ValueError("some bug check_database_ready's own guards never anticipated")

    monkeypatch.setattr(main, "check_database_ready", _boom)
    monkeypatch.setattr(
        main, "seed_all", lambda: (_ for _ in ()).throw(AssertionError("unreachable"))
    )
    monkeypatch.setattr(
        main.asyncio,
        "create_task",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("unreachable")),
    )
    monkeypatch.setattr(main.os, "_exit", lambda code: (_ for _ in ()).throw(SystemExit(code)))

    app = FastAPI()
    with caplog.at_level(logging.CRITICAL, logger="backend.main"):
        with pytest.raises(SystemExit):
            async with main.lifespan(app):
                pass

    critical_records = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical_records) == 1
    assert "bug" in critical_records[0].message.lower()
