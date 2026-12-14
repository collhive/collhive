"""The migration contract tests' fixtures (moved from test_migrations.py;
a database copied from a template at the revision a test starts from)."""

import os

import pytest
import sqlalchemy

from backend.tests.fixtures import migration_templates, parallel_db


@pytest.fixture
def migrated_db():
    """``db = migrated_db("0181")``: a private database at that revision (``"head"`` for the
    newest), with ``db.sync_url``, ``db.async_url`` and ``db.cfg`` (an alembic config pointing
    at it). Dropped when the test ends; the worker's own database is never touched. See
    ``backend/tests/fixtures/migration_templates.py``."""
    sync_url, async_url = parallel_db.base_urls(os.environ)
    yield from migration_templates.migrated_db_factory(sync_url, async_url)


@pytest.fixture
def db_engine(migrated_db):
    """A sync engine on a fresh database at head."""
    engine = sqlalchemy.create_engine(migrated_db("head").sync_url)
    yield engine
    engine.dispose()


@pytest.fixture
def empty_db():
    """An empty database, for the ONE test that migrates empty -> head -> base. Every other
    migration test starts from ``migrated_db`` (a guard test fails on any other use)."""
    sync_url, async_url = parallel_db.base_urls(os.environ)
    with migration_templates.empty_database(sync_url, async_url) as db:
        yield db
