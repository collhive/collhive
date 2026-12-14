"""Races on the default runner: real committed transactions on
separate connections (no ``db`` fixture), like the session-ceiling races. Two changes of the
default, and two first-runner creates, used to meet at the partial unique index and surface as a
raw 500; they are serialised now, and what still collides is a 409 that says which rule."""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from backend.db.models.environments import SandboxRunner
from backend.schemas.sandbox_runners import SandboxRunnerCreate
from backend.services import sandbox_runners
from backend.services.errors import ConflictError
from backend.tests.integration.conftest import clean_committed_world, make_actor
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from backend.tests.integration.test_user_personas_service import make_user
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    yield
    await clean_committed_world()


async def _admin():
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    await engine.dispose()
    return make_actor(user, is_admin=True)


async def _runners() -> list[SandboxRunner]:
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        rows = list((await s.execute(select(SandboxRunner))).scalars().all())
    await engine.dispose()
    return rows


def _body(name: str, port: int) -> SandboxRunnerCreate:
    return SandboxRunnerCreate(display_name=name, base_url=f"http://localhost:{port}")


async def test_two_changes_of_the_default_at_once_both_succeed_and_one_default_remains():
    actor = await _admin()
    first = await sandbox_runners.create_runner(actor, _body("A", 1))
    b = await sandbox_runners.create_runner(actor, _body("B", 2))
    c = await sandbox_runners.create_runner(actor, _body("C", 3))
    assert first.is_default

    results = await asyncio.gather(
        sandbox_runners.set_default(actor, b.id),
        sandbox_runners.set_default(actor, c.id),
        return_exceptions=True,
    )

    assert not [r for r in results if isinstance(r, BaseException)], results
    defaults = [r for r in await _runners() if r.is_default]
    assert len(defaults) == 1 and defaults[0].id in (b.id, c.id)


async def test_two_first_runners_created_at_once_make_one_default_and_both_succeed():
    actor = await _admin()

    results = await asyncio.gather(
        sandbox_runners.create_runner(actor, _body("X", 1)),
        sandbox_runners.create_runner(actor, _body("Y", 2)),
        return_exceptions=True,
    )

    assert not [r for r in results if isinstance(r, BaseException)], results
    rows = await _runners()
    assert len(rows) == 2 and sum(r.is_default for r in rows) == 1


async def test_two_creates_of_one_name_are_one_409_not_a_500():
    actor = await _admin()
    await sandbox_runners.create_runner(actor, _body("First", 1))
    results = await asyncio.gather(
        sandbox_runners.create_runner(actor, _body("Same", 2)),
        sandbox_runners.create_runner(actor, _body("same", 3)),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, BaseException)]
    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(ok) == 1 and len(errors) == 1
    assert isinstance(errors[0], ConflictError)
    assert errors[0].detail["code"] == "display_name_taken"


def test_a_collision_on_the_default_index_is_a_409_that_says_so_not_a_taken_name():
    class _Orig(Exception):
        pass

    on_default = IntegrityError(
        "INSERT",
        {},
        _Orig('duplicate key value violates unique constraint "ux_sandbox_runners_default"'),
    )
    on_name = IntegrityError(
        "INSERT",
        {},
        _Orig(
            'duplicate key value violates unique constraint "ux_sandbox_runners_display_name_lower"'
        ),
    )
    default = sandbox_runners._integrity_conflict(on_default, "X")
    name = sandbox_runners._integrity_conflict(on_name, "X")
    assert default.detail["code"] == "default_changed" and "try again" in str(default).lower()
    assert name.detail["code"] == "display_name_taken"


async def test_deleting_the_last_runner_while_another_is_created_leaves_exactly_one_default(
    monkeypatch,
):
    """The probe: the delete counted no other runner (so it may take the last one), a create then
    saw one row and made a non-default, and both committed - runners, no default. Both now take the
    default lock, so one waits for the other (the window is widened after the delete's check)."""
    actor = await _admin()
    only = await sandbox_runners.create_runner(actor, _body("Only", 1))
    real_records = sandbox_runners._records

    async def slow_records(*args, **kwargs):
        await asyncio.sleep(0.6)  # the create arrives inside this window
        return await real_records(*args, **kwargs)

    monkeypatch.setattr(sandbox_runners, "_records", slow_records)

    delete = asyncio.create_task(sandbox_runners.delete_runner(actor, only.id))
    await asyncio.sleep(0.2)
    create = asyncio.create_task(sandbox_runners.create_runner(actor, _body("Second", 2)))
    results = await asyncio.gather(delete, create, return_exceptions=True)

    assert not [r for r in results if isinstance(r, BaseException)], results
    rows = await _runners()
    assert [r.display_name for r in rows] == ["Second"] and rows[0].is_default is True
