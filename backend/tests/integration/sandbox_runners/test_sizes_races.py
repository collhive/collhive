"""A record's size is checked against its runner while that runner's sizes (or which runner is the
default) change at the same moment: real committed transactions on
separate connections. A save that read the maximum before a concurrent lowering committed, and a
lowering that scanned for records before a concurrent save committed, each left a record on a
runner too small for it. The record check holds the runner row (``FOR SHARE``, and the shared
default-change lock for a follower), so one waits for the other and sees what it left. The window
is widened inside the first transaction's checks, after the lock is taken."""

from __future__ import annotations

import asyncio

import pytest
from backend.db.models.environments import ExecutionEnvironment, SandboxRunner
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.schemas.sandbox_runners import SandboxRunnerCreate, SandboxRunnerPatch
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_runners, sandbox_sizes
from backend.services.errors import ConflictError, ValidationError
from backend.tests.integration.sandbox_runners.test_races import (  # noqa: F401
    _admin,
    _truncate_after,
)
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

pytestmark = pytest.mark.asyncio

WINDOW = 0.8  # how long the first transaction keeps its locks inside its check
ARRIVES = 0.25  # when the second one starts, inside that window


def _body(name: str, port: int, **sizes: int) -> SandboxRunnerCreate:
    return SandboxRunnerCreate(display_name=name, base_url=f"http://localhost:{port}", **sizes)


def _env_body(name: str, runner_id=None, **sizes: int) -> ExecutionEnvironmentCreate:
    return ExecutionEnvironmentCreate(display_name=name, runner_id=runner_id, **sizes)


def _slow(monkeypatch, owner, name: str) -> None:
    """Keep the transaction in *owner*.*name* open for WINDOW after the real call returned."""
    real = getattr(owner, name)

    async def slow(*args, **kwargs):
        result = await real(*args, **kwargs)
        await asyncio.sleep(WINDOW)
        return result

    monkeypatch.setattr(owner, name, slow)


async def _read(model, *where):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        rows = list((await s.execute(select(model).where(*where))).scalars().all())
    await engine.dispose()
    return rows


async def test_a_save_in_flight_holds_the_runner_so_a_lowering_cannot_leave_it_too_small(
    monkeypatch,
):
    actor = await _admin()
    await sandbox_runners.create_runner(actor, _body("Alpha", 1))
    big = await sandbox_runners.create_runner(actor, _body("Big", 2, max_cpus=4))
    _slow(monkeypatch, sandbox_sizes, "check_environment_size")

    save = asyncio.create_task(
        environments_svc.create_execution_environment(
            actor, _env_body("Render env", big.id, cpus=4)
        )
    )
    await asyncio.sleep(ARRIVES)
    lower = asyncio.create_task(
        sandbox_runners.update_runner(actor, big.id, SandboxRunnerPatch(max_cpus=2))
    )
    saved, lowered = await asyncio.gather(save, lower, return_exceptions=True)

    assert not isinstance(saved, BaseException), saved
    assert isinstance(lowered, ConflictError), lowered
    assert lowered.detail["code"] == "runner_too_small_for_records"
    (runner,) = await _read(SandboxRunner, SandboxRunner.id == big.id)
    assert runner.max_cpus == 4


async def test_a_lowering_in_flight_holds_the_runner_so_a_save_reads_the_new_maximum(monkeypatch):
    actor = await _admin()
    await sandbox_runners.create_runner(actor, _body("Alpha", 1))
    big = await sandbox_runners.create_runner(actor, _body("Big", 2, max_cpus=4))
    _slow(monkeypatch, sandbox_sizes, "runner_misfits")

    lower = asyncio.create_task(
        sandbox_runners.update_runner(actor, big.id, SandboxRunnerPatch(max_cpus=2))
    )
    await asyncio.sleep(ARRIVES)
    save = asyncio.create_task(
        environments_svc.create_execution_environment(
            actor, _env_body("Render env", big.id, cpus=4)
        )
    )
    lowered, saved = await asyncio.gather(lower, save, return_exceptions=True)

    assert not isinstance(lowered, BaseException), lowered
    assert isinstance(saved, ValidationError), saved
    assert saved.detail["code"] == "size_exceeds_runner"
    assert await _read(ExecutionEnvironment, ExecutionEnvironment.cpus.is_not(None)) == []


async def test_a_follower_save_in_flight_holds_the_default_so_it_cannot_change_under_it(
    monkeypatch,
):
    actor = await _admin()
    await sandbox_runners.create_runner(actor, _body("Alpha", 1, max_cpus=4))
    small = await sandbox_runners.create_runner(actor, _body("Small", 2))
    _slow(monkeypatch, sandbox_sizes, "check_environment_size")

    save = asyncio.create_task(
        environments_svc.create_execution_environment(actor, _env_body("Follower", cpus=4))
    )
    await asyncio.sleep(ARRIVES)
    change = asyncio.create_task(sandbox_runners.set_default(actor, small.id))
    saved, changed = await asyncio.gather(save, change, return_exceptions=True)

    assert not isinstance(saved, BaseException), saved
    assert isinstance(changed, ConflictError), changed
    assert changed.detail["code"] == "runner_too_small_for_records"
    (default,) = await _read(SandboxRunner, SandboxRunner.is_default.is_(True))
    assert default.display_name == "Alpha"


async def test_a_change_of_the_default_in_flight_holds_a_follower_save_until_it_is_done(
    monkeypatch,
):
    actor = await _admin()
    await sandbox_runners.create_runner(actor, _body("Alpha", 1, max_cpus=4))
    small = await sandbox_runners.create_runner(actor, _body("Small", 2))
    _slow(monkeypatch, sandbox_sizes, "refuse_if_misfits")

    change = asyncio.create_task(sandbox_runners.set_default(actor, small.id))
    await asyncio.sleep(ARRIVES)
    save = asyncio.create_task(
        environments_svc.create_execution_environment(actor, _env_body("Follower", cpus=4))
    )
    changed, saved = await asyncio.gather(change, save, return_exceptions=True)

    assert not isinstance(changed, BaseException), changed
    assert isinstance(saved, ValidationError), saved
    assert "«Small» sandbox runner allows at most 1 CPU" in saved.detail["message"]
