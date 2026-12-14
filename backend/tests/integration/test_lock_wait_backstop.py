"""A test's lock wait is bounded and names its holder.

A pre-push hook sat 78 minutes on ``pg_advisory_xact_lock``: a test's own session (the
savepoint-wrapped ``db``, never committed) held the runner-seed lock while code under test took
the same lock on another connection, on the loop that had to finish the test."""

from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from backend.services.sandbox_runners import SANDBOX_RUNNERS_SEED_LOCK_KEY
from backend.tests.integration.conftest import (
    ASYNC_URL,
    SYNC_URL,
    TEST_LOCK_TIMEOUT_SECONDS,
    lock_holders_report,
)

pytestmark = pytest.mark.asyncio


async def test_every_connection_to_the_test_database_gives_up_a_lock_wait():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        shown = (await conn.execute(sa.text("SHOW lock_timeout"))).scalar_one()
    await engine.dispose()
    assert shown == f"{TEST_LOCK_TIMEOUT_SECONDS}s"


async def test_the_forced_hang_fails_fast_and_the_report_names_the_holder():
    """Own session takes the lock (never commits); another connection asks for it. Before the
    backstop this waited forever; now it fails, and the report shows who holds it."""
    holder_engine = create_async_engine(ASYNC_URL)
    other_engine = create_async_engine(ASYNC_URL)
    async with holder_engine.connect() as holder, other_engine.connect() as other:
        await holder.begin()
        await holder.execute(
            sa.text("SELECT pg_advisory_xact_lock(:k)"), {"k": SANDBOX_RUNNERS_SEED_LOCK_KEY}
        )
        await other.execute(sa.text("SET lock_timeout = '500ms'"))
        with pytest.raises(sa.exc.DBAPIError, match="lock timeout"):
            await asyncio.wait_for(
                other.execute(
                    sa.text("SELECT pg_advisory_xact_lock(:k)"),
                    {"k": SANDBOX_RUNNERS_SEED_LOCK_KEY},
                ),
                20,
            )
        report = await asyncio.to_thread(lock_holders_report)
        await holder.rollback()
    await holder_engine.dispose()
    await other_engine.dispose()
    assert "idle in transaction" in report
    assert f"advisory:{SANDBOX_RUNNERS_SEED_LOCK_KEY >> 32}/" in report
    assert "ExclusiveLock" in report


async def test_the_timeout_reaches_the_app_engine_and_a_sync_engine_and_an_own_set_wins():
    from backend.db.session import engine as app_engine

    async with app_engine.connect() as conn:
        assert (await conn.execute(sa.text("SHOW lock_timeout"))).scalar_one() == "30s"
    sync = sa.create_engine(SYNC_URL)
    with sync.connect() as conn:
        assert conn.execute(sa.text("SHOW lock_timeout")).scalar_one() == "30s"
        conn.execute(sa.text("SET lock_timeout = '5s'"))
        assert conn.execute(sa.text("SHOW lock_timeout")).scalar_one() == "5s"
    sync.dispose()
    await app_engine.dispose()


async def test_nothing_is_written_to_the_database():
    engine = sa.create_engine(SYNC_URL)
    with engine.connect() as conn:
        rows = conn.execute(
            sa.text(
                "SELECT count(*) FROM pg_db_role_setting WHERE setdatabase = "
                "(SELECT oid FROM pg_database WHERE datname = current_database())"
            )
        ).scalar_one()
    engine.dispose()
    assert rows == 0
