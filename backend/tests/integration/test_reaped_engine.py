"""The reaper that ends leftover test connections tells stranded sessions from cleanup."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
import sqlalchemy as sa

from backend.tests.fixtures import reaped_engine
from backend.tests.fixtures.reaped_engine import EXPECTED_STRANDED, STRANDED, take_stranded
from backend.tests.integration.conftest import _AppSessionFactory


@pytest.mark.asyncio
async def test_a_session_ended_mid_transaction_is_terminated_and_recorded():
    take_stranded()
    session = _AppSessionFactory()()
    db = await session.__aenter__()
    pid = (await db.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one()
    # The session is mid-transaction; end it the way a doubly-cancelled task does,
    # without its close.
    session._reaper.terminate_open_connections()
    recorded = take_stranded()
    with contextlib.suppress(Exception):  # its connection is already gone
        await db.close()
    await session._engine.dispose()
    assert [e.pid for e in recorded] == [pid]
    assert "test_a_session_ended_mid_transaction" in recorded[0].opened_in_test


@pytest.mark.asyncio
async def test_an_undisposed_idle_connection_is_terminated_silently():
    take_stranded()
    session = _AppSessionFactory()()
    async with session as db:
        await db.execute(sa.text("SELECT 1"))
    # close() rolled back and returned the connection to the pool, no dispose yet.
    session._reaper.terminate_open_connections()
    assert STRANDED == []


async def _strand_from_a_task() -> str:
    """Open a session in a task of its own, leave it mid-transaction, end it the way a
    doubly-cancelled task does; returns that task's root coroutine's qualname."""

    async def holder():
        session = _AppSessionFactory()()
        db = await session.__aenter__()
        await db.execute(sa.text("SELECT 1"))
        session._reaper.terminate_open_connections()
        with contextlib.suppress(Exception):
            await db.close()
        await session._engine.dispose()

    await asyncio.create_task(holder())
    return holder.__qualname__


@pytest.mark.asyncio
async def test_a_session_stranded_outside_the_shutdown_loops_fails_whatever_code_opened_it():
    take_stranded()
    expected_before = len(EXPECTED_STRANDED)
    root = await _strand_from_a_task()
    recorded = take_stranded()
    assert [e.root for e in recorded] == [root]
    assert len(EXPECTED_STRANDED) == expected_before


@pytest.mark.asyncio
async def test_a_session_stranded_by_an_excused_loop_is_counted_not_failed(monkeypatch):
    take_stranded()
    before = len(EXPECTED_STRANDED)
    monkeypatch.setattr(
        reaped_engine,
        "_SHUTDOWN_CANCELLED_ROOTS",
        frozenset(
            {"test_a_session_stranded_by_an_excused_loop_is_counted_not_failed.<locals>.holder"}
        ),
    )

    async def holder():
        session = _AppSessionFactory()()
        db = await session.__aenter__()
        await db.execute(sa.text("SELECT 1"))
        session._reaper.terminate_open_connections()
        with contextlib.suppress(Exception):
            await db.close()
        await session._engine.dispose()

    await asyncio.create_task(holder())
    assert take_stranded() == []
    assert len(EXPECTED_STRANDED) == before + 1
    EXPECTED_STRANDED.pop()
