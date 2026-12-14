"""Startup database reachability + migration-head probe.

Before this existed, `backend.main.lifespan` ran `seed_all()` first — so an
unreachable (or not-yet-migrated) database produced a traceback storm: one
from the seed, then more from every background loop (manifest refresher,
reapers, scheduler), all of which start regardless of DB health and keep
failing on every tick.

`check_database_ready()` is the pure, unit-testable core: it retries a
`SELECT 1` on the configured engine with a short per-attempt timeout and a
few attempts with capped exponential backoff (so a container that starts a
beat before its own Postgres still comes up cleanly), then — once reachable —
confirms `alembic_version` is present and at the migration head. It never
logs and never exits; it only raises one of the typed errors below. The
caller (`backend.main`'s lifespan) is responsible for turning that into
exactly one `logger.critical(...)` line and a hard process exit — seam kept
here only for the parts that need `sqlalchemy`/an engine, per the
DB-access rule (`sqlalchemy` and `backend.db.*` internals may only be
imported under `backend/services/`, `backend/db/`, and `backend/tests/`).

`format_unreachable_message()` / `format_not_migrated_message()` /
`format_schema_ahead_message()` build the exact single-line CRITICAL text
(redacted DSN, one-line error summary, which env var to check) — kept as
pure functions so the three message shapes and `redact_database_url()`'s
redaction are unit-testable with no database at all.

**Everything here is designed to never let an
unexpected exception escape as a raw traceback:**

- `redact_database_url()` NEVER raises — `urlsplit(...).port` raises
  `ValueError` on netloc shapes SQLAlchemy itself accepts happily (e.g. an
  un-percent-encoded `/` in the password, or an unexpanded `${PGPORT}`
  compose/systemd placeholder), and this function used to be called *from
  inside* the `except DatabaseUnreachableError` handler in `backend/main.py`
  — a `ValueError` there replaced the CRITICAL line with a raw traceback,
  for exactly this feature's headline scenario (DB down, oddly-shaped DSN).
  It now catches everything and falls back to a fixed, safe string that
  never echoes any fragment of the input URL.
- `_migration_head_revision()` resolves the migrations directory from this
  module's own file location (`Path(__file__)`), never the process CWD
  — the previous `Config("alembic.ini")` broke the moment the process's CWD
  wasn't the repo root (e.g. `cd backend && uvicorn ...`), turning a
  perfectly healthy database into the exact traceback storm the probe
  prevents. The head lookup (and the "is this revision known to this
  codebase" check used by the ahead-of-head case) now also runs *inside*
  `check_database_ready()`'s own try/except, so a `CommandError` (multiple
  heads, an unresolvable revision) becomes a typed `DatabaseStartupError`
  instead of escaping raw.
- `backend/main.py::_check_database_ready()` additionally wraps the whole
  format+log+exit sequence in a guard (`_fail_startup`, defined there) and
  adds a bare `except Exception` around the call to `check_database_ready()`
  itself — belt-and-braces so that even a bug in this module that neither of
  the above anticipated still produces exactly one CRITICAL line and a hard
  exit, never a traceback storm.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from backend.constants import (
    DEFAULT_DB_STARTUP_RETRIES,
    DEFAULT_DB_STARTUP_TIMEOUT_SECONDS,
    ENV_DB_STARTUP_RETRIES,
    ENV_DB_STARTUP_TIMEOUT_SECONDS,
    env_float,
    env_int,
)
from backend.db.constants import ENV_DATABASE_URL

# Backoff between failed connection attempts: 0.5s, 1s, 2s, 4s, ... capped at
# 5s. Not env-tunable — an implementation detail of the retry loop, unlike
# the timeout/attempt-count knobs above which operators genuinely need to
# tune for their environment.
_BACKOFF_BASE_SECONDS = 0.5
_BACKOFF_CAP_SECONDS = 5.0

# The migrations directory, resolved from THIS FILE's own location rather
# than the process CWD — `backend/db/startup_probe.py`'s parent is
# `backend/db/`, and the migrations directory is `backend/db/migrations`, so
# this is exactly right regardless of where the process was launched from.
_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

_UNPARSEABLE_DSN_FALLBACK = "(unparseable DSN — password withheld)"


class DatabaseStartupError(Exception):
    """Base class for the startup-probe failure modes."""


class DatabaseUnreachableError(DatabaseStartupError):
    """`SELECT 1` never succeeded within the configured attempts/timeout."""


class DatabaseNotMigratedError(DatabaseStartupError):
    """The database answered but its schema is behind the Alembic migration head."""


class DatabaseSchemaAheadError(DatabaseStartupError):
    """The database's schema revision is unknown to this build's migration history.

    Typically means the app image was rolled BACK after the schema was
    already migrated forward by a newer image — `alembic upgrade head` is
    the wrong remedy here (it cannot locate a revision it's never heard of);
    the fix is to deploy a newer image or downgrade the schema.
    """


def redact_database_url(url: str) -> str:
    """Return a display-safe summary of a DB URL: driver, host-or-socket, database, user.

    Never includes the password, and NEVER RAISES — falls back to
    a fixed, safe placeholder for any URL shape this function can't parse,
    rather than letting a parse error replace the CRITICAL line that calls
    this.

    Parses via `sqlalchemy.engine.make_url` — the SAME parser SQLAlchemy
    itself uses to connect — rather than `urllib.parse.urlsplit`: `urlsplit`
    splits the netloc on the FIRST unescaped `/`, so an un-percent-encoded
    `/` in the password (a shape SQLAlchemy itself parses correctly, e.g.
    `postgresql+asyncpg://u:pa/ss@host:5432/db`) makes `urlsplit` not just
    raise on the bogus "port" it invents, but — even once that raise is
    guarded — silently misparse the netloc/path split and LEAK a password
    fragment into the "database" field of the redacted output. `make_url`
    parses that exact shape correctly (username, host, port, database all
    resolve as SQLAlchemy would actually use them); it still raises on some
    inputs (a genuinely malformed URL, or a non-numeric port like an
    unexpanded `${PGPORT}` compose/systemd placeholder), which the `try`
    below catches the same as any other failure.

    `.password` and `.query` are NEVER read off the parsed result — the
    query string is always dropped entirely, never echoed.
    `sqlalchemy.engine.url.make_url(...).render_as_string(hide_password=True)`
    was considered and rejected: it echoes query parameters verbatim, i.e. a
    `?password=...` param leaks.

    A TCP URL like `postgresql+asyncpg://user:pass@host:5432/db` becomes
    `postgresql+asyncpg://user@host:5432/db`; a host-less (unix socket,
    peer-auth) URL like `postgresql+asyncpg:///collhive` becomes
    `postgresql+asyncpg://[socket]/collhive`.
    """
    try:
        parsed = make_url(url)
        database = parsed.database or "(unspecified)"
        userinfo = f"{parsed.username}@" if parsed.username else ""
        if parsed.host:
            host = parsed.host if not parsed.port else f"{parsed.host}:{parsed.port}"
        else:
            host = "[socket]"
        return f"{parsed.drivername}://{userinfo}{host}/{database}"
    except Exception:  # noqa: BLE001 - redaction must never be the reason logging fails
        return _UNPARSEABLE_DSN_FALLBACK


def _one_line(error: BaseException) -> str:
    """Collapse an exception's summary to one line (asyncpg/OSError messages nest)."""
    try:
        return f"{type(error).__name__}: {error}".replace("\n", " ").replace("\r", " ").strip()
    except Exception:  # noqa: BLE001 - str(error) is user/driver-controlled text
        return f"{type(error).__name__} (message could not be rendered)"


def format_unreachable_message(dsn: str, error: BaseException) -> str:
    """The single CRITICAL line for the 'database unreachable' failure mode."""
    return (
        f"Database unreachable at {redact_database_url(dsn)}: {_one_line(error)}. "
        f"Check {ENV_DATABASE_URL}."
    )


def format_not_migrated_message(dsn: str, error: BaseException) -> str:
    """The single CRITICAL line for the 'database behind migration head' failure mode."""
    return (
        f"Database at {redact_database_url(dsn)} is not migrated: {_one_line(error)}. "
        f"Run `alembic upgrade head`, or check {ENV_DATABASE_URL} if this is the wrong database."
    )


def format_schema_ahead_message(dsn: str, error: BaseException) -> str:
    """The single CRITICAL line for the 'database schema is AHEAD of this build' mode.

    Distinct remedy from `format_not_migrated_message` — `alembic
    upgrade head` cannot help when the database already carries a revision
    this build's migration history has never heard of (e.g. after rolling
    the app image back below the schema it already migrated forward).
    """
    return (
        f"Database at {redact_database_url(dsn)} schema is newer than this build: "
        f"{_one_line(error)}. Deploy a newer image, or downgrade the database schema "
        f"to match this build's migration head. Check {ENV_DATABASE_URL} if this is "
        "the wrong database."
    )


def format_unexpected_probe_error_message(dsn: str, error: BaseException) -> str:
    """The single CRITICAL line for a failure that isn't one of the typed modes above.

    Defense-in-depth: `backend.main._check_database_ready` catches
    a bare `Exception` around the call to `check_database_ready()` as a
    belt-and-braces backstop, so a bug in the probe that neither of the
    typed error paths anticipated still produces exactly one CRITICAL line
    and a hard exit instead of a raw traceback.
    """
    return (
        f"Database startup probe failed unexpectedly at {redact_database_url(dsn)}: "
        f"{_one_line(error)}. This is a bug in the probe itself, not a config problem — "
        f"please report it. Check {ENV_DATABASE_URL}."
    )


async def _select_1(engine: AsyncEngine, timeout_seconds: float) -> None:
    async def _run() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    await asyncio.wait_for(_run(), timeout=timeout_seconds)


async def _fetch_schema_version(engine: AsyncEngine, timeout_seconds: float) -> str | None:
    async def _run() -> str | None:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT version_num FROM alembic_version"))
            row = result.first()
            return row[0] if row is not None else None

    return await asyncio.wait_for(_run(), timeout=timeout_seconds)


def _script_directory():
    """The Alembic `ScriptDirectory` for this codebase's migrations.

    Built from `_MIGRATIONS_DIR` (resolved from `__file__`, never the
    process CWD) via a bare in-memory `Config()`, never
    `Config("alembic.ini")`: the CWD-relative path was the actual defect
    (`Config("alembic.ini")` looks for that file relative to the process's
    current directory, and `alembic.ini`'s own `script_location` setting is
    CWD-relative too), and no other `alembic.ini` setting (logging config,
    `sqlalchemy.url`) is needed just to read revision history.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option("script_location", str(_MIGRATIONS_DIR))
    return ScriptDirectory.from_config(cfg)


def _is_known_revision(script, version: str) -> bool:
    """True if `version` exists anywhere in this codebase's migration history.

    False means the database's `alembic_version` row names a revision this
    build has never heard of — the schema-ahead-of-build case,
    distinct from merely being behind the head.
    """
    from alembic.util.exc import CommandError

    try:
        return script.get_revision(version) is not None
    except CommandError:
        return False


async def check_database_ready(
    engine: AsyncEngine | None = None,
    *,
    timeout_seconds: float | None = None,
    retries: int | None = None,
) -> None:
    """Probe the configured engine before the app does anything else.

    Raises `DatabaseUnreachableError` if `SELECT 1` never succeeds within
    `retries` attempts (each capped at `timeout_seconds`, with capped
    exponential backoff between attempts), `DatabaseNotMigratedError` if the
    database answers but `alembic_version` is missing/empty or behind the
    migration head, or `DatabaseSchemaAheadError` if `alembic_version` names
    a revision this build's migration history has never heard of.
    Returns normally (no return value) when the database is reachable and
    migrated.

    This function never logs and never exits — see the module docstring for
    why that split exists. Every code path below either raises one of the
    three typed errors above or returns normally; nothing else should ever
    escape — `backend.main._check_database_ready` additionally
    wraps this call in a bare `except Exception` as a last-resort backstop,
    but that backstop existing is not a license to be sloppy here.
    """
    if engine is None:
        from backend.db.session import engine as default_engine

        engine = default_engine

    try:
        if timeout_seconds is None:
            timeout_seconds = env_float(
                ENV_DB_STARTUP_TIMEOUT_SECONDS, DEFAULT_DB_STARTUP_TIMEOUT_SECONDS
            )
        if retries is None:
            retries = env_int(ENV_DB_STARTUP_RETRIES, DEFAULT_DB_STARTUP_RETRIES)
    except (TypeError, ValueError) as exc:
        raise DatabaseUnreachableError(
            f"invalid {ENV_DB_STARTUP_TIMEOUT_SECONDS}/{ENV_DB_STARTUP_RETRIES}: {_one_line(exc)}"
        ) from exc
    retries = max(1, retries)

    last_error: BaseException | None = None
    for attempt in range(retries):
        try:
            await _select_1(engine, timeout_seconds)
            last_error = None
            break
        except Exception as exc:  # noqa: BLE001 - any connect failure is a retry candidate
            last_error = exc
            if attempt < retries - 1:
                delay = min(_BACKOFF_BASE_SECONDS * (2**attempt), _BACKOFF_CAP_SECONDS)
                await asyncio.sleep(delay)

    if last_error is not None:
        # Carries the attempt count + per-attempt timeout — without
        # it, the most common production shape (a firewalled/hung host, i.e.
        # a bare "TimeoutError:") is a content-free diagnosis; an operator
        # can't tell "refused instantly" from "hung until timeout" and so
        # can't tell which knob to raise.
        raise DatabaseUnreachableError(
            f"after {retries} attempt(s), {timeout_seconds}s timeout each: {_one_line(last_error)}"
        ) from last_error

    # Reachable — now confirm the schema is actually migrated. Every step
    # from here on is inside a try/except that converts anything unexpected
    # (a multi-head CommandError, an unresolvable-revision CommandError) into
    # a typed DatabaseStartupError rather than letting it escape raw (this call used to sit outside
    # every try).
    try:
        version = await _fetch_schema_version(engine, timeout_seconds)
        script = _script_directory()
        head = script.get_current_head()
    except Exception as exc:
        raise DatabaseNotMigratedError(_one_line(exc)) from exc

    if version == head:
        return
    if version is not None and not _is_known_revision(script, version):
        raise DatabaseSchemaAheadError(
            f"schema at {version!r} is unknown to this build; migration head is {head!r}"
        )
    raise DatabaseNotMigratedError(f"schema at {version!r}, migration head is {head!r}")
