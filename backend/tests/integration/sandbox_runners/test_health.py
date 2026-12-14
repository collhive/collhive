"""Sandbox runner health: the check, "check now", the stored state, the
housekeeping pass and what ``GET /api/health`` reports."""

from __future__ import annotations

import uuid

import pytest
from backend import housekeeping
from backend.db.models.environments import SandboxRunner
from backend.sandbox_runner.client import SandboxRunnerUnavailableError
from backend.sandbox_runner.schemas import HealthResponse
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import execution_environments as environments_svc
from backend.services import health as health_service
from backend.services import sandbox_runners
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user
from sqlalchemy import select, text

pytestmark = pytest.mark.asyncio


class HealthFake:
    def __init__(self, status="ok", runner_id="alpha-id", error=None, gpus=None):
        self.status, self.runner_id, self.error = status, runner_id, error
        # The GPUs the runner reports, as `GpuReport` dicts; settable between checks.
        self.gpus = list(gpus or [])
        self.calls = 0

    async def health(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return HealthResponse(
            status=self.status,
            docker="reachable" if self.status == "ok" else "unreachable",
            runner_id=self.runner_id,
            gpus=self.gpus,
        )


async def _row(db, runner_id) -> SandboxRunner:
    row = (
        await db.execute(select(SandboxRunner).where(SandboxRunner.id == runner_id))
    ).scalar_one()
    await db.refresh(row)
    return row


async def _use(db, runner_id):
    admin = make_actor(await make_user(db, is_admin=True), is_admin=True)
    await environments_svc.create_execution_environment(
        admin,
        ExecutionEnvironmentCreate(display_name=f"E{uuid.uuid4().hex[:5]}", runner_id=runner_id),
    )


async def test_check_now_stores_ok_with_the_id_the_runner_reported(db):
    fake = HealthFake(runner_id="render-box")
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", fake)
        checked = await sandbox_runners.check_runner(row.id)
    assert checked.check_ok is True and checked.check_error is None
    assert checked.reported_runner_id == "render-box" and checked.checked_at is not None
    assert fake.calls == 1


async def test_check_now_stores_the_error_and_a_degraded_runner_is_not_ok(db):
    down = HealthFake(
        error=SandboxRunnerUnavailableError("The Alpha runner is not reachable (ConnectError).")
    )
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", down)
        checked = await sandbox_runners.check_runner(row.id)
        assert checked.check_ok is False
        assert checked.check_error == "The Alpha runner is not reachable (ConnectError)."
        world.fakes[row.id] = HealthFake(status="degraded")
        degraded = await sandbox_runners.check_runner(row.id)
    assert degraded.check_ok is False and "cannot reach Docker" in degraded.check_error


async def test_the_stored_error_is_one_short_sentence(db):
    long = HealthFake(error=SandboxRunnerUnavailableError("x\n" * 600))
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", long)
        checked = await sandbox_runners.check_runner(row.id)
    assert len(checked.check_error) <= 500 and "\n" not in checked.check_error


async def test_a_check_does_not_bump_updated_at_so_the_client_cache_holds(db):
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", HealthFake())
        before = (await _row(db, row.id)).updated_at
        await sandbox_runners.check_runner(row.id)
    assert (await _row(db, row.id)).updated_at == before


async def test_an_unreadable_token_is_a_failed_check_not_a_crash(db):
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", HealthFake())
        await db.execute(
            text(
                "UPDATE sandbox_runners SET token = pgp_sym_encrypt('t', 'another-key') "
                "WHERE id = :i"
            ),
            {"i": row.id},
        )
        checked = await sandbox_runners.check_runner(row.id)
    assert checked.check_ok is False and "cannot be read" in checked.check_error


async def test_the_housekeeping_pass_checks_every_runner_one_failing_does_not_stop_the_rest(db):
    ok = HealthFake()
    bad = HealthFake(error=RuntimeError("boom"))
    with RunnerWorld(db) as world:
        a = await world.add("Alpha", ok)
        b = await world.add("Beta", bad)
        assert await sandbox_runners.check_all() == 2
    assert (await _row(db, a.id)).check_ok is True
    assert (await _row(db, b.id)).check_ok is False
    assert (await _row(db, b.id)).check_error == "The check failed unexpectedly."


async def test_the_health_loop_is_a_housekeeping_inner_loop():
    import inspect

    assert inspect.iscoroutinefunction(housekeeping._sandbox_runner_health_loop)
    source = inspect.getsource(housekeeping._lead_until_lock_lost)
    assert '"sandbox_runner_health": runner_health' in source
    assert housekeeping.SANDBOX_RUNNER_CHECK_SECONDS == 60


async def test_the_health_summary_is_down_only_for_an_enabled_runner_that_records_use(db):
    with RunnerWorld(db) as world:
        a = await world.add("Alpha", HealthFake())
        b = await world.add("Beta", HealthFake())
        assert await sandbox_runners.health_summary() == (True, None)
        await db.execute(
            text("UPDATE sandbox_runners SET check_ok = false, checked_at = now() WHERE id = :i"),
            {"i": b.id},
        )
        # Beta failed but nothing uses it: fine.
        assert await sandbox_runners.health_summary() == (True, None)
        await _use(db, b.id)
        assert await sandbox_runners.health_summary() == (False, "Beta")
        # Disabled: not judged.
        await db.execute(
            text("UPDATE sandbox_runners SET enabled = false WHERE id = :i"), {"i": b.id}
        )
        assert await sandbox_runners.health_summary() == (True, None)
        # The default's followers count: a failing default with an environment following it.
        await db.execute(
            text("UPDATE sandbox_runners SET check_ok = false, checked_at = now() WHERE id = :i"),
            {"i": a.id},
        )
        assert await sandbox_runners.health_summary() == (True, None)  # nothing follows yet
        await _use(db, None)
        assert await sandbox_runners.health_summary() == (False, "Alpha")
    assert await health_service.check_sandbox_runners() in (True, False)


async def test_health_endpoint_reports_the_sandbox_runners_check(monkeypatch):
    from backend.api import health
    from backend.main import create_app
    from fastapi.testclient import TestClient

    async def down():
        return False

    monkeypatch.setattr(health, "check_sandbox_runners", down)
    data = TestClient(create_app()).get("/api/health").json()
    assert data["checks"]["sandbox_runners"] == "down" and data["status"] == "degraded"
    # Liveness judges the process only: the check is not part of it.
    live = TestClient(create_app()).get("/api/health?probe=liveness").json()
    assert "sandbox_runners" not in live["checks"]
