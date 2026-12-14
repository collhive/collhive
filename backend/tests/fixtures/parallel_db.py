"""One test database per pytest-xdist worker.

The suite takes about an hour serially, nearly all of it in Postgres-backed
tests. ``pytest -n auto --dist loadfile`` runs it on several processes; each
process needs a database of its own, because the integration suite truncates
every table at the start of each test file (the migration contracts no
longer touch it: each starts from a database of its own, copied from a template
at its revision, ``migration_templates.py``). This module owns the
three things that need plain Python, before any pytest or app machinery is up:

* **The count** (``resolve_worker_count``): ``PYTEST_WORKERS`` when set
  (``0`` = serial), else ``min(4, cores)``. ``backend/tests/conftest.py``
  returns it from xdist's ``pytest_xdist_auto_num_workers`` hook, so it is
  decided in one place.
* **The names and the copy**: worker ``gw0`` of the base database
  ``collhive_test_d`` gets ``collhive_test_d_gw0``, created with
  ``CREATE DATABASE ... TEMPLATE collhive_test_d`` under a file lock (Postgres
  refuses a template copy while anything else is connected to the template,
  and two copies at once would both want it). The name carries the base's
  name, so two agents on ``collhive_test_a`` and ``collhive_test_b`` never meet.
  ``prepare_worker_database`` points ``TEST_DATABASE_URL`` /
  ``TEST_DATABASE_URL_ASYNC`` / ``DATABASE_URL`` at the copy; it must run
  before any module reads them, which is why ``conftest.py`` calls it at
  import, before its own imports. The session fixture ``applied_migrations``
  then rebuilds the schema in the copy as it does in any process.
* **The fail-fast check** (``check_can_create_databases``): a role without
  ``CREATEDB`` stops the run with one message, not a traceback per worker.

The controller drops every copy of its base at the end
(``drop_worker_databases``), whether or not a worker crashed.
"""

from __future__ import annotations

import atexit
import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy.engine import make_url

from backend.constants import ENV_DB_MAX_OVERFLOW, ENV_DB_POOL_SIZE, env_int
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    DEFAULT_TEST_DB_URL_SYNC,
    ENV_DATABASE_URL,
    ENV_TEST_DATABASE_URL_ASYNC,
    ENV_TEST_DATABASE_URL_SYNC,
)

ENV_PYTEST_WORKERS = "PYTEST_WORKERS"
ENV_XDIST_WORKER = "PYTEST_XDIST_WORKER"
ENV_LOG_DIR = "LOG_DIR"
DEFAULT_MAX_WORKERS = 4
# A small fixed pool per worker: Postgres allows 100 connections, shared with
# other agents' runs, and the app's own default can reach 28 per process.
WORKER_DB_POOL_SIZE = "5"
WORKER_DB_MAX_OVERFLOW = "5"
# Where the admin connection goes to run CREATE/DROP DATABASE: never the base
# (a template cannot be copied while anything is connected to it).
MAINTENANCE_DATABASE = "postgres"
_COPY_ATTEMPTS = 20
_COPY_RETRY_SECONDS = 0.5
_NAME = re.compile(r"[A-Za-z0-9_]+")
_POSTGRES_NAME_MAX = 63


def resolve_worker_count(cores: int) -> int:
    """``PYTEST_WORKERS`` (``0`` = serial), else ``min(4, cores)``; junk raises ValueError."""
    try:
        count = env_int(ENV_PYTEST_WORKERS, -1)
    except ValueError as exc:
        raise ValueError(f"{exc} (0 = serial, 1 or more = that many workers)") from exc
    if count == -1 and os.environ.get(ENV_PYTEST_WORKERS, "").strip() == "":
        return max(1, min(DEFAULT_MAX_WORKERS, cores))
    if count < 0:
        raise ValueError(
            f"{ENV_PYTEST_WORKERS}={count} is negative (0 = serial, 1 or more = that many workers)"
        )
    return count


def available_cores() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # not Linux
        return os.cpu_count() or 1


def worker_database_name(base: str, worker_id: str) -> str:
    name = f"{base}_{worker_id}"
    if not _NAME.fullmatch(name) or len(name) > _POSTGRES_NAME_MAX:
        raise ValueError(
            f"cannot name a worker database {name!r}: letters, digits, _ and at most 63 characters"
        )
    return name


def database_url(url: str, database: str) -> str:
    # Replaces the path's database only; the rest stays byte for byte (rendering
    # through make_url would percent-encode `?host=/var/run/postgresql`, which
    # alembic's config then refuses).
    head, question, query = url.partition("?")
    prefix, _, _ = head.rpartition("/")
    return f"{prefix}/{database}{question}{query}"


def base_urls(environ: Mapping[str, str]) -> tuple[str, str]:
    """The (sync, async) URLs of the configured base database."""
    sync = environ.get(ENV_TEST_DATABASE_URL_SYNC) or DEFAULT_TEST_DB_URL_SYNC
    async_ = environ.get(ENV_TEST_DATABASE_URL_ASYNC) or DEFAULT_TEST_DB_URL_ASYNC
    return sync, async_


def _admin_engine(url: str) -> sa.Engine:
    return sa.create_engine(
        make_url(url).set(database=MAINTENANCE_DATABASE), isolation_level="AUTOCOMMIT"
    )


def check_can_create_databases(sync_url: str) -> str | None:
    """The fail-fast message when the test role cannot create databases, else None."""
    engine = _admin_engine(sync_url)
    try:
        with engine.connect() as conn:
            role, can_create, is_super = conn.execute(
                sa.text(
                    "SELECT current_user, rolcreatedb, rolsuper FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            ).one()
    finally:
        engine.dispose()
    if can_create or is_super:
        return None
    return (
        "Parallel tests need to create a database per worker, and the Postgres role "
        f"'{role}' cannot create databases. Run `ALTER ROLE {role} CREATEDB;` once as a "
        f"superuser, or run serially with {ENV_PYTEST_WORKERS}=0."
    )


@contextmanager
def _template_lock(base: str):
    with open(lock_path(base), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _drop(conn: sa.Connection, name: str) -> None:
    conn.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def create_worker_database(sync_url: str, base: str, name: str) -> None:
    """Drop a leftover ``name``, then copy ``base`` into it, one copy at a time."""
    engine = _admin_engine(sync_url)
    try:
        with _template_lock(base), engine.connect() as conn:
            _drop(conn, name)
            for attempt in range(_COPY_ATTEMPTS):
                try:
                    conn.execute(sa.text(f'CREATE DATABASE "{name}" TEMPLATE "{base}"'))
                    return
                except sa.exc.OperationalError as exc:
                    # "source database is being accessed by other users": a run
                    # on the same base is still connected; give it a moment.
                    if (
                        "being accessed by other users" not in str(exc)
                        or attempt == _COPY_ATTEMPTS - 1
                    ):
                        raise
                    time.sleep(_COPY_RETRY_SECONDS)
    finally:
        engine.dispose()


def drop_worker_databases(sync_url: str) -> list[str]:
    """Drop every ``<base>_gw<N>`` copy of the configured base; return their names."""
    base = make_url(sync_url).database
    engine = _admin_engine(sync_url)
    try:
        with engine.connect() as conn:
            names = [
                row[0]
                for row in conn.execute(
                    sa.text("SELECT datname FROM pg_database WHERE datname ~ :pattern"),
                    {"pattern": f"^{re.escape(base)}_gw[0-9]+$"},
                )
            ]
            for name in names:
                _drop(conn, name)
    finally:
        engine.dispose()
    return names


def prepare_worker_database(environ: dict[str, str], worker_id: str) -> str:
    """In an xdist worker: create this worker's copy and point the environment at it."""
    sync_url, async_url = base_urls(environ)
    base = make_url(sync_url).database
    if not base:
        raise RuntimeError(f"{ENV_TEST_DATABASE_URL_SYNC} names no database: {sync_url!r}")
    name = worker_database_name(base, worker_id)
    create_worker_database(sync_url, base, name)
    environ[ENV_TEST_DATABASE_URL_SYNC] = database_url(sync_url, name)
    environ[ENV_TEST_DATABASE_URL_ASYNC] = database_url(async_url, name)
    environ[ENV_DATABASE_URL] = database_url(async_url, name)
    environ.setdefault(ENV_DB_POOL_SIZE, WORKER_DB_POOL_SIZE)
    environ.setdefault(ENV_DB_MAX_OVERFLOW, WORKER_DB_MAX_OVERFLOW)
    if not environ.get(ENV_LOG_DIR):
        log_dir = tempfile.mkdtemp(prefix=f"collhive-test-logs-{worker_id}-")
        environ[ENV_LOG_DIR] = log_dir
        atexit.register(shutil.rmtree, log_dir, ignore_errors=True)
    return name


def lock_path(base: str) -> str:
    return os.path.join(tempfile.gettempdir(), f"collhive-test-db-{base}.lock")


def remove_lock_file(sync_url: str) -> None:
    """Remove the template-copy lock file; called by the controller once no worker is left."""
    base = make_url(sync_url).database
    if base:
        try:
            os.unlink(lock_path(base))
        except OSError:
            pass


def check_base_is_unused(sync_url: str) -> str | None:
    """The fail-fast message when something is connected to the base database.

    Postgres refuses to copy a template that has any other connection, so every
    worker would retry for up to about two minutes and then fail. Name who is connected instead.
    """
    base = make_url(sync_url).database
    engine = _admin_engine(sync_url)
    try:
        with engine.connect() as conn:
            rows = conn.execute(
                sa.text(
                    "SELECT pid, application_name, state FROM pg_stat_activity "
                    "WHERE datname = :base AND pid <> pg_backend_pid() ORDER BY pid"
                ),
                {"base": base},
            ).fetchall()
    finally:
        engine.dispose()
    if not rows:
        return None
    who = "; ".join(f"pid {r[0]} application_name={r[1]!r} state={r[2]}" for r in rows)
    return (
        f"Parallel tests copy the database {base!r} for each worker, and Postgres refuses to "
        f"copy a database that anything else is connected to. Connected now: {who}. Stop "
        "whatever is using it (most often another pytest run on this database: each agent "
        "has its own collhive_test_a..g), or end those sessions with "
        "`SELECT pg_terminate_backend(<pid>);`, or run serially with "
        f"{ENV_PYTEST_WORKERS}=0."
    )


# --- the serial pass --------------------------------------------------------------

_DROPPED = ("-n", "--numprocesses", "--dist", "--maxprocesses", "--tx")
_MARK = ("-m", "--markexpr")


def serial_pass_args(invocation_args: Sequence[str]) -> list[str]:
    """The arguments of the final serial pytest: the user's own, minus the
    distribution options, with ``-m`` combined as ``serial and (<theirs>)``."""
    kept: list[str] = []
    mark: str | None = None
    args = list(invocation_args)
    i = 0
    while i < len(args):
        arg = args[i]
        name, eq, value = arg.partition("=")
        if name in _DROPPED or name in _MARK:
            if eq:  # --opt=value
                step = 1
                taken = value
            else:  # --opt value
                step = 2
                taken = args[i + 1] if i + 1 < len(args) else ""
            if name in _MARK:
                mark = taken
            i += step
        elif arg.startswith("-n") and not arg.startswith("--") and len(arg) > 2:  # -nauto, -n4
            i += 1
        elif arg.startswith("-m") and not arg.startswith("--") and len(arg) > 2:  # -mexpr
            mark = arg[2:]
            i += 1
        else:
            kept.append(arg)
            i += 1
    return [*kept, "-m", f"serial and ({mark})" if mark else "serial"]


def _summary(output: str) -> str:
    lines = [ln.strip("= ").strip() for ln in output.splitlines() if ln.strip()]
    for line in reversed(lines):
        if " passed" in line or " failed" in line or "no tests ran" in line or " error" in line:
            return line
    return lines[-1] if lines else "no output"


def _failed_lines(output: str) -> list[str]:
    return [ln for ln in output.splitlines() if ln.startswith(("FAILED ", "ERROR "))]


SERIAL_PASS_CHILD_ENV = "COLLHIVE_SERIAL_PASS_CHILD"


def _without_distribution(addopts: str) -> str:
    """PYTEST_ADDOPTS minus -n/--dist (and their values): the child must not distribute."""
    kept, tokens, i = [], addopts.split(), 0
    while i < len(tokens):
        name = tokens[i].partition("=")[0]
        if name in ("-n", "--numprocesses", "--dist", "--maxprocesses", "--tx"):
            i += 1 if "=" in tokens[i] else 2
        elif tokens[i].startswith("-n") and not tokens[i].startswith("--") and len(tokens[i]) > 2:
            i += 1
        else:
            kept.append(tokens[i])
            i += 1
    return " ".join(kept)


def _stream(command: Sequence[str], env: Mapping[str, str], write: Callable[[str], None]):
    """Run *command*, echoing each output line as it comes; returns (code, output)."""
    lines: list[str] = []
    with subprocess.Popen(
        list(command),
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            write(line)
        code = process.wait()
    return code, "\n".join(lines)


def run_serial_pass(
    invocation_args: Sequence[str],
    *,
    stream: Callable[..., tuple[int, str]] = _stream,
    write: Callable[[str], None] = print,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Run the ``serial`` tests alone, in one fresh process; returns (exit code,
    closing line). The child's output streams as it is written.

    The child can never start a serial pass of its own: ``-n 0`` comes last (it
    beats ``PYTEST_ADDOPTS``), ``-n``/``--dist`` are removed from the inherited
    ``PYTEST_ADDOPTS``, and ``COLLHIVE_SERIAL_PASS_CHILD`` tells it so.

    A failure is a failure: nothing is run a second time.
    """
    command = [
        sys.executable, "-m", "pytest", *serial_pass_args(invocation_args), "-rf", "-n", "0",
    ]  # fmt: skip
    environment = {**(env if env is not None else os.environ), ENV_PYTEST_WORKERS: "0"}
    environment[SERIAL_PASS_CHILD_ENV] = "1"
    if environment.get("PYTEST_ADDOPTS"):
        environment["PYTEST_ADDOPTS"] = _without_distribution(environment["PYTEST_ADDOPTS"])
    write("\n== the tests marked serial, alone in one process ==")

    code, output = stream(command, environment, write)
    if code == 1:
        failed = _failed_lines(output)
        return code, "== serial pass FAILED: " + "; ".join(failed or [_summary(output)]) + " =="
    if code in (0, 5):
        return code, f"== serial pass: {_summary(output)} =="
    return code, f"== serial pass FAILED (exit {code}): {_summary(output)} =="
