"""A database at a chosen migration revision, copied from a template.

A migration test used to ``DROP SCHEMA public CASCADE``, replay every migration up to the
one before its own, run its few steps, then replay everything again up to head so the next
test found a normal database: about 190 migrations twice, for a check of about a second.

Now the history is replayed once per run, and a test asks for a database at the revision it
starts from::

    def test_0182(migrated_db):
        db = migrated_db("0181")                      # a fresh copy, at 0181
        engine = sqlalchemy.create_engine(db.sync_url)
        command.upgrade(db.cfg, "0182")               # the test's own steps

* **A template** is ``<base>_at_<revision>_<hash8>``: the migrations applied up to that
  revision and nothing else, built the first time a test asks for it, from the nearest lower
  template that exists (so building 0182 after 0181 applies one migration), else from an empty
  database. The hash covers the script files on the path base -> revision plus ``env.py`` and
  ``alembic.ini``, so a run on edited migrations, or another worktree's different 0191, never
  gets a template built from other code, while editing a high migration leaves the lower
  templates valid. Only the revisions tests ask for are ever built. ``<base>`` is the
  configured test database (``collhive_test_e``), not a worker's ``_gwN`` copy, so the workers
  of a run, and concurrent runs on one base, share templates: the history is replayed about
  once, not once per worker.
* **A copy** is ``CREATE DATABASE ... TEMPLATE`` of one, dropped when the test ends. Nothing is
  caught up to head and no schema is dropped, so the next test cannot inherit anything.
* **Postgres refuses to copy a database that anything is connected to**, so a template is
  never connected to except by the build that makes it (the build runs on a working database
  that is renamed into place once its engine is gone), and a copy retries while another
  worker is copying the same template (``parallel_db.create_worker_database``).
* **Clean-up is by name and by who is live**: every template and copy starts with
  ``<base>_at_``. Runs on one base share templates; each process holds a shared flock for its
  life and drops them all only when it is the last one live, at its start (a killed run's
  leftovers, including templates of an old hash) and its end. See the ``RunHandle`` comment
  block.

The single full empty -> head -> base round trip stays in ``test_migrations_part1.py``: it is
the test of the real path a fresh install and a downgrade take.
"""

from __future__ import annotations

import fcntl
import glob
import hashlib
import itertools
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy.engine import make_url

from backend.tests.fixtures import parallel_db

ALEMBIC_INI = "alembic.ini"
_WORKER_SUFFIX = re.compile(r"_gw[0-9]+$")
_RENAME_ATTEMPTS = 20
_RENAME_RETRY_SECONDS = 0.25
_copy_counter = itertools.count()


@dataclass(frozen=True)
class MigratedDatabase:
    """One test's private database: its URLs, and an alembic config that points at it."""

    name: str
    sync_url: str
    async_url: str
    cfg: Config


def base_database(sync_url: str) -> str:
    """The configured test database's name, without an xdist worker's ``_gwN``."""
    name = make_url(sync_url).database
    if not name:
        raise RuntimeError(f"the test database URL names no database: {sync_url!r}")
    return _WORKER_SUFFIX.sub("", name)


def path_hashes(script: ScriptDirectory, revision: str) -> dict[str, str]:
    """revision id -> 8 hex digits over everything that shapes the schema at that revision:
    ``env.py``, ``alembic.ini`` and the script files base -> that revision (chained, so a
    revision's hash changes only when it or something below it does)."""
    root = Path(script.dir)
    digest = hashlib.sha256()
    for extra in (root / "env.py", Path(ALEMBIC_INI)):
        digest.update(extra.read_bytes())
    hashes: dict[str, str] = {}
    for rev in reversed(list(script.iterate_revisions(revision, "base"))):
        digest.update(rev.revision.encode())
        digest.update(Path(rev.path).read_bytes())
        hashes[rev.revision] = digest.copy().hexdigest()[:8]
    return hashes


def template_name(base: str, revision: str, digest: str) -> str:
    return parallel_db.worker_database_name(base, f"at_{revision}_{digest}")


def _copy_name(base: str, revision: str) -> str:
    return parallel_db.worker_database_name(
        base, f"at_{revision}_c{os.getpid()}_{next(_copy_counter)}"
    )


def alembic_config(async_url: str) -> Config:
    cfg = Config(ALEMBIC_INI)
    cfg.set_main_option("sqlalchemy.url", async_url)
    return cfg


def resolve_revision(revision: str) -> str:
    """``"head"`` or a revision id as the script directory knows it."""
    script = ScriptDirectory.from_config(Config(ALEMBIC_INI))
    resolved = script.get_revision(revision)
    if resolved is None:
        raise ValueError(f"no migration revision {revision!r}")
    return resolved.revision


def _existing_templates(conn: sa.Connection, base: str) -> set[str]:
    rows = conn.execute(
        sa.text("SELECT datname FROM pg_database WHERE datname ~ :pattern"),
        {"pattern": f"^{re.escape(base)}_at_[A-Za-z0-9]+_[0-9a-f]{{8}}$"},
    )
    return {row[0] for row in rows}


def _build_lock_name(base: str) -> str:
    return f"{base}_templates"


def _renamed(conn: sa.Connection, old: str, new: str) -> None:
    for attempt in range(_RENAME_ATTEMPTS):
        try:
            conn.execute(sa.text(f'ALTER DATABASE "{old}" RENAME TO "{new}"'))
            return
        except sa.exc.OperationalError:
            # The engine that migrated it is closed, but the server may still be tearing the
            # session down for a moment.
            if attempt == _RENAME_ATTEMPTS - 1:
                raise
            time.sleep(_RENAME_RETRY_SECONDS)


def ensure_template(sync_url: str, async_url: str, revision: str) -> str:
    """The name of the template at ``revision``, building it first if it does not exist."""
    base = base_database(sync_url)
    resolved = resolve_revision(revision)
    script = ScriptDirectory.from_config(Config(ALEMBIC_INI))
    hashes = path_hashes(script, resolved)
    name = template_name(base, resolved, hashes[resolved])
    engine = parallel_db._admin_engine(sync_url)
    try:
        with parallel_db._template_lock(_build_lock_name(base)), engine.connect() as conn:
            existing = _existing_templates(conn, base)
            if name in existing:
                return name
            # Newest revision at or below this one whose template matches its own path's hash.
            source = next(
                (
                    template_name(base, rev.revision, hashes[rev.revision])
                    for rev in script.iterate_revisions(resolved, "base")
                    if template_name(base, rev.revision, hashes[rev.revision]) in existing
                ),
                None,
            )
            working = parallel_db.worker_database_name(
                base, f"at_{resolved}_{hashes[resolved]}_building"
            )
            if source is None:
                parallel_db._drop(conn, working)
                conn.execute(sa.text(f'CREATE DATABASE "{working}" TEMPLATE template0'))
            else:
                parallel_db.create_worker_database(sync_url, source, working)
            working_async = parallel_db.database_url(async_url, working)
            command.upgrade(alembic_config(working_async), resolved)
            _renamed(conn, working, name)
            return name
    finally:
        engine.dispose()


@contextmanager
def migrated_database(sync_url: str, async_url: str, revision: str) -> Iterator[MigratedDatabase]:
    """A private copy of the database at ``revision``, dropped on exit."""
    base = base_database(sync_url)
    join_run(sync_url)
    resolved = resolve_revision(revision)
    template = ensure_template(sync_url, async_url, resolved)
    copy = _copy_name(base, resolved)
    parallel_db.create_worker_database(sync_url, template, copy)
    try:
        copy_async = parallel_db.database_url(async_url, copy)
        yield MigratedDatabase(
            name=copy,
            sync_url=parallel_db.database_url(sync_url, copy),
            async_url=copy_async,
            cfg=alembic_config(copy_async),
        )
    finally:
        _drop_database(sync_url, copy)


@contextmanager
def empty_database(sync_url: str, async_url: str) -> Iterator[MigratedDatabase]:
    """A private EMPTY database, dropped on exit: for the one test that takes the real path a
    fresh install takes, empty -> head -> base (``test_migrations_part1.py``)."""
    base = base_database(sync_url)
    join_run(sync_url)
    name = _copy_name(base, "empty")
    engine = parallel_db._admin_engine(sync_url)
    try:
        with engine.connect() as conn:
            parallel_db._drop(conn, name)
            conn.execute(sa.text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    finally:
        engine.dispose()
    try:
        name_async = parallel_db.database_url(async_url, name)
        yield MigratedDatabase(
            name=name,
            sync_url=parallel_db.database_url(sync_url, name),
            async_url=name_async,
            cfg=alembic_config(name_async),
        )
    finally:
        _drop_database(sync_url, name)


def _drop_database(sync_url: str, name: str) -> None:
    engine = parallel_db._admin_engine(sync_url)
    try:
        with engine.connect() as conn:
            parallel_db._drop(conn, name)
    finally:
        engine.dispose()


def _like_prefix(base: str) -> str:
    """``<base>_at_%`` as a LIKE pattern: the underscores are escaped, they are not wildcards."""
    return base.replace("_", "\\_") + "\\_at\\_%"


def drop_template_databases(sync_url: str) -> list[str]:
    """Drop every ``<base>_at_*`` template and copy of the configured base, and the
    per-template lock files; return the database names. Only ``RunHandle`` calls this, and
    only when no other run is live (it FORCE-kills whatever is connected)."""
    base = base_database(sync_url)
    engine = parallel_db._admin_engine(sync_url)
    try:
        with engine.connect() as conn:
            names = [
                row[0]
                for row in conn.execute(
                    sa.text("SELECT datname FROM pg_database WHERE datname LIKE :prefix"),
                    {"prefix": _like_prefix(base)},
                )
            ]
            for name in names:
                parallel_db._drop(conn, name)
    finally:
        engine.dispose()
    pattern = os.path.join(tempfile.gettempdir(), f"collhive-test-db-{base}_at_*.lock")
    for path in glob.glob(pattern):  # the per-template copy locks; the build lock file stays
        try:
            os.unlink(path)
        except OSError:
            pass
    return names


# --- who is live --------------------------------------------------
#
# Dropping ``<base>_at_*`` FORCE-kills connections, so it must never run under another live
# run on the same base. Every process that uses templates holds a SHARED flock on
# ``<base>_templates_run.lock`` for its whole life, and drops only after winning a
# non-blocking EXCLUSIVE one, i.e. when nobody else is live. The kernel releases a killed
# process's lock, so a crashed run's leftovers are still found and dropped by the next run.
# The join and the leave both run under the build lock, so a process never builds a template
# while another process is cleaning. A process that never asks for a database never joins:
# a unit-only run does not touch Postgres at all.


def _run_lock_path(base: str) -> str:
    return os.path.join(tempfile.gettempdir(), f"collhive-test-db-{base}_templates_run.lock")


class RunHandle:
    """This process's live-run lock on one base database."""

    def __init__(self, sync_url: str):
        self.sync_url = sync_url
        self.base = base_database(sync_url)
        self._file = None

    def join(self) -> RunHandle:
        with parallel_db._template_lock(_build_lock_name(self.base)):
            handle = open(_run_lock_path(self.base), "a")  # noqa: SIM115 - held for the run
            try:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass  # another run is live: leave its databases alone
                else:
                    drop_template_databases(self.sync_url)  # nobody else: a crash's leftovers
                fcntl.flock(handle, fcntl.LOCK_SH)
            except BaseException:
                handle.close()
                raise
            self._file = handle
        return self

    def leave(self) -> list[str]:
        """Release the lock; if nobody else is live, drop what this run left. Returns the
        dropped names."""
        handle, self._file = self._file, None
        if handle is None:
            return []
        dropped: list[str] = []
        try:
            with parallel_db._template_lock(_build_lock_name(self.base)):
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return dropped  # others are still live; the last one out cleans
                dropped = drop_template_databases(self.sync_url)
        finally:
            handle.close()
        return dropped


_run: RunHandle | None = None


def join_run(sync_url: str) -> None:
    """Join the run on first use in this process (idempotent)."""
    global _run
    if _run is None:
        _run = RunHandle(sync_url).join()


def leave_run() -> list[str]:
    """Called once at the end of the process; a no-op if it never joined."""
    global _run
    handle, _run = _run, None
    return handle.leave() if handle is not None else []


def migrated_db_factory(
    sync_url: str, async_url: str
) -> Iterator[Callable[[str], MigratedDatabase]]:
    """The body of the ``migrated_db`` fixture: ``db = migrated_db("0181")`` any number of
    times in a test; every copy is dropped when the test ends."""
    from contextlib import ExitStack

    with ExitStack() as stack:
        yield lambda revision: stack.enter_context(migrated_database(sync_url, async_url, revision))
