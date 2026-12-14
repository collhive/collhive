"""The per-worker database copies against a real Postgres.

Works on a throwaway base cloned from ``template1`` and named inside this
agent's own ``<TEST_DATABASE_URL database>_`` namespace, so it neither touches
the configured base (a serial run is connected to it, which would block a
template copy) nor another worker's ``_gw<N>`` copy.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from backend.tests.fixtures import parallel_db
from backend.tests.fixtures.waits import wait_until_sync
from backend.tests.integration.conftest import SYNC_URL


def _exists(name: str) -> bool:
    engine = parallel_db._admin_engine(SYNC_URL)
    try:
        with engine.connect() as conn:
            return (
                conn.execute(
                    sa.text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
                ).scalar()
                is not None
            )
    finally:
        engine.dispose()


def _force_drop(name: str) -> None:
    engine = parallel_db._admin_engine(SYNC_URL)
    try:
        with engine.connect() as conn:
            parallel_db._drop(conn, name)
    finally:
        engine.dispose()


@pytest.fixture
def throwaway_base():
    base_of_run = sa.engine.make_url(SYNC_URL).database
    name = f"{base_of_run}_pdb{uuid.uuid4().hex[:8]}"
    parallel_db.create_worker_database(SYNC_URL, "template1", name)
    try:
        yield name
    finally:
        _force_drop(name)
        parallel_db.remove_lock_file(parallel_db.database_url(SYNC_URL, name))


def test_the_role_running_the_suite_can_create_databases():
    assert parallel_db.check_can_create_databases(SYNC_URL) is None


def test_a_copy_is_made_and_a_leftover_of_the_same_name_is_replaced(throwaway_base):
    name = f"{throwaway_base}_gw0"
    try:
        # Mark the base, then copy it: the copy has the mark.
        base_url = parallel_db.database_url(SYNC_URL, throwaway_base)
        engine = sa.create_engine(base_url)
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE marker (id int)"))
        engine.dispose()
        parallel_db.create_worker_database(SYNC_URL, throwaway_base, name)
        assert _exists(name)

        copy = sa.create_engine(parallel_db.database_url(SYNC_URL, name))
        with copy.begin() as conn:
            assert conn.execute(sa.text("SELECT to_regclass('marker')")).scalar() == "marker"
            conn.execute(sa.text("CREATE TABLE leftover (id int)"))
        copy.dispose()

        # A second copy under the same name (a crashed run's leftover) starts clean.
        parallel_db.create_worker_database(SYNC_URL, throwaway_base, name)
        copy = sa.create_engine(parallel_db.database_url(SYNC_URL, name))
        with copy.connect() as conn:
            assert conn.execute(sa.text("SELECT to_regclass('leftover')")).scalar() is None
        copy.dispose()
    finally:
        _force_drop(name)


def test_only_the_gw_copies_of_the_given_base_are_dropped(throwaway_base):
    base_url = parallel_db.database_url(SYNC_URL, throwaway_base)
    mine = [f"{throwaway_base}_gw0", f"{throwaway_base}_gw1"]
    other = f"{throwaway_base}_notaworker"
    for name in (*mine, other):
        parallel_db.create_worker_database(SYNC_URL, throwaway_base, name)
    try:
        assert sorted(parallel_db.drop_worker_databases(base_url)) == mine
        assert not any(_exists(name) for name in mine)
        assert _exists(other)
        assert _exists(throwaway_base)
    finally:
        _force_drop(other)
        for name in mine:
            _force_drop(name)


def test_a_base_with_a_connection_on_it_is_named_and_a_free_one_passes(throwaway_base):
    url = parallel_db.database_url(SYNC_URL, throwaway_base)
    assert parallel_db.check_base_is_unused(url) is None
    engine = sa.create_engine(url)
    with engine.connect() as conn:
        pid = conn.execute(sa.text("SELECT pg_backend_pid()")).scalar_one()
        message = parallel_db.check_base_is_unused(url)
    engine.dispose()
    assert message is not None and f"pid {pid} " in message and throwaway_base in message
    # dispose() closes the socket; the backend's own exit is asynchronous, so it can still
    # show in pg_stat_activity for a moment on a loaded host.
    wait_until_sync(
        lambda: parallel_db.check_base_is_unused(url) is None,
        describe="the disposed connection's backend to leave pg_stat_activity",
    )
