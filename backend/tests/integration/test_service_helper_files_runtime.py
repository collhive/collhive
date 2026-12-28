"""A service container gets the helper files of the PUBLISHED version: at a container start (an
employee's call), at a hook sandbox's start and at extraction. The database, the services and the
routing are real; the runner is the in-memory fake, which records each write and its mode."""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.services import Service
from backend.services import service_forget
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    make_service_world,
    ok_response,
)
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

PUBLISHED = [
    {"path": "lib/util.py", "content": "PUBLISHED = 1\n", "executable": False},
    {"path": "bin/run.sh", "content": "echo published\n", "executable": True},
]
DRAFT = [{"path": "lib/draft_only.py", "content": "DRAFT = 1\n", "executable": False}]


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


@pytest_asyncio.fixture
async def runner(db):
    fake = ServiceRunner()
    with RunnerWorld(db) as world:
        await world.add("Alpha", fake)
        yield fake


async def _world(db, runner, **overrides):
    """A published version that froze PUBLISHED, and a newer draft with DRAFT on the service."""
    world = await make_service_world(db, runner, **overrides)
    world.revision.helper_files = PUBLISHED
    service = await db.get(Service, world.service.id)
    service.helper_files = DRAFT
    await db.flush()
    return world


def _written(runner: ServiceRunner) -> dict[str, tuple[bytes, int | None]]:
    return {
        path: (data, mode)
        for (_sandbox, path, data), mode in zip(runner.writes, runner.write_modes, strict=True)
    }


def _assert_published_helpers(written: dict[str, tuple[bytes, int | None]]) -> None:
    assert written["/work/lib/util.py"] == (b"PUBLISHED = 1\n", 0o444)
    assert written["/work/bin/run.sh"] == (b"echo published\n", 0o555)
    assert "/work/lib/draft_only.py" not in written, "the draft's helpers are never run"


@pytest.mark.asyncio
async def test_a_container_start_writes_the_published_versions_helpers_read_only(db, runner):
    world = await _world(db, runner)
    await drive(world, db, {"q": "x"})

    written = _written(runner)
    _assert_published_helpers(written)
    # The entry file first, and it is not made read-only by the helper write.
    assert runner.writes[0][1] == "/work/service.py"
    assert runner.calls.index("write_file") < runner.calls.index("call")


@pytest.mark.asyncio
async def test_a_hook_sandbox_writes_the_published_versions_helpers_too(db, runner):
    world = await _world(db, runner, hooks=["forget_user"], storage_enabled=True)
    runner.call_handler = lambda request: ok_response({"ok": True})

    await service_forget.call_hook(world.service.id, uuid.uuid4())

    _assert_published_helpers(_written(runner))
    assert len(runner.created) == 1 and len(runner.removed) == 1  # its own short-lived sandbox
