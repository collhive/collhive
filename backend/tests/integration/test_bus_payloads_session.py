"""bus_payloads never gets the test's shared transactional session.

The bus's sender and receiver tasks call ``store_bus_payload`` /
``load_bus_payload`` concurrently with the turn, so in production each call
commits on a session of its own. The integration conftest must keep that true
under the transactional ``db`` fixture: a store that landed on the shared
session would be invisible to every other connection and rolled back with the
test. Proved by reading the row from an independent connection.

The test calls the service functions directly rather than sending a frame
through ``PostgresBus``: the bus imports these functions, and they look up the
module's ``session`` name when called, so the direct call takes the same route.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.platform import BusPayload
from backend.services.bus_payloads import load_bus_payload, store_bus_payload
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_stored_bus_payload_is_committed_on_its_own_connection(db):
    payload_id = await store_bus_payload(b"sealed-frame")
    other = create_async_engine(ASYNC_URL)
    try:
        async with other.connect() as conn:
            seen = (
                await conn.execute(sa.select(BusPayload.payload).where(BusPayload.id == payload_id))
            ).scalar_one_or_none()
        assert seen is not None and bytes(seen) == b"sealed-frame", (
            "the payload is not visible to an independent connection - "
            "store_bus_payload ran on the test's shared session"
        )
        assert await load_bus_payload(payload_id) == b"sealed-frame"
    finally:
        async with other.begin() as conn:
            await conn.execute(sa.delete(BusPayload).where(BusPayload.id == payload_id))
        await other.dispose()
