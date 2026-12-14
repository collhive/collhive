"""Environment image builds: the build queue
(``backend.services.environment_builds``), the auto-build on save, the
orchestrator loop (``backend.orchestrator``) over a fake runner client, the
stale-job rule, removing earlier images, ``image_status``, the REST routes
and the Admin Assistant's ``build_environment``.

The runner client is the only fake (``FakeRunner``: the same methods and
typed errors as ``SandboxRunnerClient``); the database, the services and the
loop are real. A real Docker daemon is covered by
``test_environment_jobs_docker.py``.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import backend.services.execution_environments as svc
from backend import orchestrator
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import (
    ENVIRONMENT_BUILDS_KEPT,
    ORCHESTRATOR_JOB_STALE_SECONDS,
    SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    EnvironmentBuildStatus,
)
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.governance import AdminAction
from backend.environments.image import image_hash, image_tag
from backend.main import create_app
from backend.sandbox_runner.client import (
    SandboxRunnerNotConfiguredError,
    SandboxRunnerRequestError,
    SandboxRunnerUnavailableError,
)
from backend.sandbox_runner.schemas import BuildImageRequest, BuildImageResponse
from backend.schemas.execution_environments import (
    EnvironmentToolSpec,
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.services import environment_builds as builds
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
_BASE = "/api/admin/tools/environments"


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
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class FakeRunner:
    """The runner client's job methods, recording calls."""

    def __init__(self) -> None:
        self.builds: list[BuildImageRequest] = []
        self.removed: list[str] = []
        self.outcome = "succeeded"
        self.build_error: Exception | None = None
        self.remove_status: dict[str, int] = {}
        self.present: set[str] | None = None  # list_images; None = every built tag
        self.build_gate: asyncio.Event | None = None

    async def build_image(self, request: BuildImageRequest) -> BuildImageResponse:
        self.builds.append(request)
        if self.build_gate is not None:
            await self.build_gate.wait()
        if self.build_error is not None:
            raise self.build_error
        tag = image_tag(request.environment_id, request.image_hash)
        if self.outcome == "succeeded":
            return BuildImageResponse(
                outcome="succeeded",
                image=tag,
                image_id=f"sha256:{len(self.builds):064x}",
                log_tail="Step 1/2\x00 ok\n",
            )
        return BuildImageResponse(
            outcome="failed", image=tag, log_tail="E: no such package\n", error="Docker: x"
        )

    async def protect_images(self, tags: list[str]) -> None:
        self.protected = list(tags)

    async def list_images(self) -> set[str]:
        if self.present is not None:
            return set(self.present)
        return {image_tag(r.environment_id, r.image_hash) for r in self.builds}

    async def remove_image(self, tag: str) -> None:
        self.removed.append(tag)
        status = self.remove_status.get(tag)
        if status is not None:
            raise SandboxRunnerRequestError(status, "refused")


def _create(**overrides: Any) -> ExecutionEnvironmentCreate:
    values: dict[str, Any] = {
        "display_name": f"Env {uuid.uuid4().hex[:6]}",
        "packages": ["jq"],
        "tools": [EnvironmentToolSpec(name="jq_version", argv_template=["jq", "--version"])],
    }
    values.update(overrides)
    return ExecutionEnvironmentCreate(**values)


async def _admin(db: AsyncSession):
    return make_actor(await make_user(db, is_admin=True))


async def _builds(db: AsyncSession, environment_id) -> list[EnvironmentBuild]:
    result = await db.execute(
        select(EnvironmentBuild)
        .where(EnvironmentBuild.environment_id == environment_id)
        .order_by(EnvironmentBuild.created_at, EnvironmentBuild.id)
    )
    rows = list(result.scalars().all())
    for row in rows:
        await db.refresh(row)
    return rows


async def _drain(runner: FakeRunner) -> int:
    """Run the orchestrator until nothing is queued; returns jobs run."""
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


# --- queueing --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_queues_a_build_and_reports_building(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create(packages=["jq", "curl"]))

    assert created.image_hash == image_hash("debian:trixie-slim", ["curl", "jq"])
    assert created.image_status == "building"
    assert created.latest_build is not None
    assert created.latest_build.status == "queued"
    assert created.latest_build.requested_by == admin.id
    [row] = await _builds(db, created.id)
    assert (row.base_image, row.packages, row.image_hash) == (
        "debian:trixie-slim",
        ["jq", "curl"],
        created.image_hash,
    )


@pytest.mark.asyncio
async def test_a_tools_only_save_queues_no_build(db):
    """The image hash excludes tools: editing a tool never rebuilds."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    await _drain(FakeRunner())  # built: nothing active any more
    updated = await svc.update_execution_environment(
        admin,
        created.id,
        ExecutionEnvironmentPatch(
            tools=[EnvironmentToolSpec(name="other", argv_template=["jqq", "-n"])],
            exec_tool_enabled=True,
            max_instances=5,
            display_name="Renamed",
        ),
    )
    assert updated.image_hash == created.image_hash
    assert updated.image_status == "ready"
    assert len(await _builds(db, created.id)) == 1


@pytest.mark.asyncio
async def test_a_package_change_queues_a_build_and_supersedes_the_old_one(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    updated = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(packages=["jq", "curl"])
    )
    assert updated.image_hash != created.image_hash
    first, second = await _builds(db, created.id)
    assert (first.image_hash, second.image_hash) == (created.image_hash, updated.image_hash)

    runner = FakeRunner()
    assert await _drain(runner) == 1  # the superseded one is failed, not built
    first, second = await _builds(db, created.id)
    assert first.status == EnvironmentBuildStatus.FAILED
    assert first.error == builds.SUPERSEDED_ERROR
    assert second.status == EnvironmentBuildStatus.SUCCEEDED
    assert [r.image_hash for r in runner.builds] == [updated.image_hash]
    assert runner.builds[0].packages == ["jq", "curl"]

    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "ready"
    assert got.latest_build.id == second.id


@pytest.mark.asyncio
async def test_an_explicit_build_returns_the_active_one_then_queues_a_rebuild(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    again = await builds.request_build(admin, created.id)
    assert again.id == created.latest_build.id  # one active build per hash

    await _drain(FakeRunner())
    rebuild = await builds.request_build(admin, created.id)
    assert rebuild.id != again.id and rebuild.status == "queued"
    assert rebuild.image_hash == created.image_hash
    # A rebuild of the ready hash: the image stays usable meanwhile.
    assert (await svc.get_execution_environment(created.id)).image_status == "building"


@pytest.mark.asyncio
async def test_request_build_of_an_unknown_environment_is_not_found(db):
    from backend.services.errors import NotFoundError

    admin = await _admin(db)
    with pytest.raises(NotFoundError):
        await builds.request_build(admin, uuid.uuid4())


# --- running builds ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_successful_build_records_the_outcome_and_removes_earlier_images(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = FakeRunner()
    await _drain(runner)
    [first] = await _builds(db, created.id)
    assert first.status == EnvironmentBuildStatus.SUCCEEDED
    assert first.log_tail == "Step 1/2 ok\n"  # NUL stripped
    assert first.image_id is not None and first.finished_at is not None
    assert runner.removed == []  # nothing earlier to remove

    await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(packages=["curl"])
    )
    await _drain(runner)
    first, second = await _builds(db, created.id)
    assert second.status == EnvironmentBuildStatus.SUCCEEDED
    assert runner.removed == [image_tag(str(created.id), first.image_hash)]
    assert first.image_removed_at is not None and second.image_removed_at is None

    # Back to the first definition: its image was removed, so it is not ready.
    back = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(packages=["jq"])
    )
    assert back.image_status == "building"


@pytest.mark.asyncio
async def test_an_image_still_in_use_is_left_for_later(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = FakeRunner()
    await _drain(runner)
    old_tag = image_tag(str(created.id), created.image_hash)
    runner.remove_status[old_tag] = 409
    await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(packages=["curl"])
    )
    await _drain(runner)
    first, _second = await _builds(db, created.id)
    assert runner.removed == [old_tag]
    assert first.image_removed_at is None  # retried after the next success

    runner.remove_status[old_tag] = 404  # gone meanwhile (the runner pruned it)
    await builds.request_build(admin, created.id)
    await _drain(runner)
    first = (await _builds(db, created.id))[0]
    assert first.image_removed_at is not None


@pytest.mark.asyncio
async def test_a_failed_build_reports_failed_and_keeps_its_log(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = FakeRunner()
    runner.outcome = "failed"
    await _drain(runner)
    got = await svc.get_execution_environment(created.id)
    assert got.image_status == "failed"
    detail = await builds.get_build(created.id, got.latest_build.id)
    assert detail.status == "failed" and detail.error == "Docker: x"
    assert detail.log_tail == "E: no such package\n"
    assert detail.image == image_tag(str(created.id), created.image_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "message"),
    [
        (SandboxRunnerNotConfiguredError(), SANDBOX_RUNNER_NOT_CONFIGURED_MESSAGE),
        (SandboxRunnerUnavailableError("runner down"), "runner down"),
    ],
)
async def test_a_runner_failure_fails_the_build_with_its_message(db, error, message):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())

    def factory(*_):
        if isinstance(error, SandboxRunnerNotConfiguredError):
            raise error
        runner = FakeRunner()
        runner.build_error = error
        return runner

    assert await orchestrator.run_once(factory) is True
    [row] = await _builds(db, created.id)
    assert row.status == EnvironmentBuildStatus.FAILED
    assert row.error == message


@pytest.mark.asyncio
async def test_an_unexpected_error_fails_the_build_instead_of_leaving_it_running(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = FakeRunner()
    runner.build_error = RuntimeError("bug")
    await orchestrator.run_once(lambda *_: runner)
    [row] = await _builds(db, created.id)
    assert row.status == EnvironmentBuildStatus.FAILED
    assert row.error == orchestrator.UNEXPECTED_ERROR


# --- the stale rule ------------------------------------------------------------------


async def _running_build(db: AsyncSession, environment_id, *, heartbeat_age: float):
    now = datetime.now(UTC)
    row = EnvironmentBuild(
        environment_id=environment_id,
        image_hash=uuid.uuid4().hex * 2,
        base_image="debian:trixie-slim",
        packages=[],
        status=EnvironmentBuildStatus.RUNNING,
        started_at=now - timedelta(seconds=heartbeat_age),
        heartbeat_at=now - timedelta(seconds=heartbeat_age),
    )
    db.add(row)
    await db.flush()
    return row


@pytest.mark.asyncio
async def test_a_running_build_whose_heartbeat_stopped_is_failed_by_the_loop(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    await _drain(FakeRunner())
    stale = await _running_build(db, created.id, heartbeat_age=ORCHESTRATOR_JOB_STALE_SECONDS + 5)
    live = await _running_build(db, created.id, heartbeat_age=ORCHESTRATOR_JOB_STALE_SECONDS - 30)

    assert await orchestrator.run_once(lambda *_: FakeRunner()) is False  # nothing queued
    await db.refresh(stale)
    await db.refresh(live)
    assert stale.status == EnvironmentBuildStatus.FAILED
    assert stale.error == builds.STALE_ERROR and stale.finished_at is not None
    assert live.status == EnvironmentBuildStatus.RUNNING

    # The abandoned worker's late answer changes nothing.
    assert await builds.finish_build(stale.id, succeeded=True, log_tail="late", error=None) is False
    await db.refresh(stale)
    assert stale.status == EnvironmentBuildStatus.FAILED and stale.log_tail is None


@pytest.mark.asyncio
async def test_the_heartbeat_keeps_a_long_build_alive(db, monkeypatch):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    stamps: list[uuid.UUID] = []
    timed_out: list[bool] = []

    async def stamp(build_id):
        stamps.append(build_id)

    monkeypatch.setattr(builds, "heartbeat_build", stamp)

    class SlowRunner(FakeRunner):
        async def build_image(self, request):
            # Stay alive until the heartbeat has stamped three times, however
            # slowly the loop is scheduled; a deadline fails the test rather
            # than hanging it (a fixed 0.2 s window gave 2 stamps
            # under load).
            try:
                async with asyncio.timeout(5):
                    while len(stamps) < 3:
                        await asyncio.sleep(0.01)
            except TimeoutError:
                timed_out.append(True)  # run_build swallows it; the test asserts on this
            return await super().build_image(request)

    monkeypatch.setattr(
        orchestrator, "heartbeat", _fast_heartbeat(orchestrator.heartbeat, interval=0.03)
    )
    await orchestrator.run_once(lambda *_: SlowRunner())
    assert not timed_out, "the heartbeat did not stamp 3 times within 5 s"
    assert len(stamps) >= 3 and set(stamps) == {created.latest_build.id}


def _fast_heartbeat(real, *, interval):
    def fast(stamp, job_id, _interval=None):
        return real(stamp, job_id, interval)

    return fast


# --- pruning -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_finished_builds_are_pruned_but_a_present_image_is_kept(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = FakeRunner()
    await _drain(runner)  # succeeded, image present: never pruned
    runner.outcome = "failed"
    for _ in range(ENVIRONMENT_BUILDS_KEPT + 3):
        await builds.request_build(admin, created.id)
        await _drain(runner)
    rows = await _builds(db, created.id)
    assert len(rows) == ENVIRONMENT_BUILDS_KEPT + 1
    assert rows[0].status == EnvironmentBuildStatus.SUCCEEDED
    assert all(r.status == EnvironmentBuildStatus.FAILED for r in rows[1:])
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"


# --- REST routes ---------------------------------------------------------------------------


def _app(user, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_build_routes(db):
    admin = await make_user(db, is_admin=True)
    async with _client(_app(admin)) as client:
        resp = await client.post(_BASE, json={"display_name": "Build me", "packages": ["jq"]})
        assert resp.status_code == 201, resp.text
        env = resp.json()
        assert env["image_status"] == "building"
        assert env["latest_build"]["status"] == "queued"
        eid = env["id"]

        built = await client.post(f"{_BASE}/{eid}/build")
        assert built.status_code == 202, built.text
        assert built.json()["id"] == env["latest_build"]["id"]
        assert built.json()["image"] == image_tag(eid, env["image_hash"])

        listed = await client.get(f"{_BASE}/{eid}/builds")
        assert listed.status_code == 200
        assert [b["id"] for b in listed.json()] == [env["latest_build"]["id"]]
        assert "log_tail" not in listed.json()[0]

        one = await client.get(f"{_BASE}/{eid}/builds/{env['latest_build']['id']}")
        assert one.status_code == 200 and one.json()["packages"] == ["jq"]

        other = await client.post(_BASE, json={"display_name": "Other"})
        other_id = other.json()["id"]
        cross = await client.get(f"{_BASE}/{other_id}/builds/{env['latest_build']['id']}")
        assert cross.status_code == 404
        missing = uuid.uuid4()
        assert (await client.post(f"{_BASE}/{missing}/build")).status_code == 404
        assert (await client.get(f"{_BASE}/{missing}/builds")).status_code == 404


@pytest.mark.asyncio
async def test_build_routes_are_admin_only(db):
    user = await make_user(db)
    eid, bid = uuid.uuid4(), uuid.uuid4()
    async with _client(_app(user, admin=False)) as client:
        for call in (
            client.post(f"{_BASE}/{eid}/build"),
            client.get(f"{_BASE}/{eid}/builds"),
            client.get(f"{_BASE}/{eid}/builds/{bid}"),
        ):
            assert (await call).status_code == 403


# --- the Admin Assistant and audit ----------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_tool_build_is_confirm_gated_and_audited(session_factory):
    tool = get_admin_tool("build_environment")
    assert tool is not None and tool.mutating is True

    async with session_factory() as s:
        user = await make_user(s, is_admin=True)
        await s.commit()
    actor = make_actor(user)
    before = asyncio.all_tasks()
    created = await svc.create_execution_environment(actor, _create())
    try:
        ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())

        async def _decline(_tool, _args):
            return False

        declined = await run_admin_tool(
            tool,
            {"environment_id": str(created.id)},
            actor=actor,
            audit_ctx=ctx,
            confirm_cb=_decline,
        )
        assert declined.status == "declined"

        async with session_factory() as s:
            await s.execute(
                EnvironmentBuild.__table__.update()
                .where(EnvironmentBuild.environment_id == created.id)
                .values(status="failed", finished_at=datetime.now(UTC), error="x")
            )
            await s.commit()
        result = await run_admin_tool(
            tool, {"environment_id": str(created.id)}, actor=actor, audit_ctx=ctx, confirmed=True
        )
        assert result.status == "success", result.error
        assert result.payload.status == "queued"
        await asyncio.gather(*(asyncio.all_tasks() - before))

        async with session_factory() as s:
            rows = (
                (
                    await s.execute(
                        select(AdminAction).where(
                            AdminAction.admin_user_id == user.id,
                            AdminAction.action_type
                            == AdminActionType.EXECUTION_ENVIRONMENT_BUILD_REQUESTED.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
            created_row = (
                await s.execute(
                    select(AdminAction).where(
                        AdminAction.admin_user_id == user.id,
                        AdminAction.action_type
                        == AdminActionType.EXECUTION_ENVIRONMENT_CREATED.value,
                    )
                )
            ).scalar_one()
        [row] = rows  # the declined call wrote none
        assert row.confirmed_payload == {
            "environment_id": str(created.id),
            "build_id": str(result.payload.id),
            "image_hash": created.image_hash,
            "runner_id": None,
        }
        assert created_row.confirmed_payload["build_id"] == str(created.latest_build.id)
    finally:
        await svc.delete_execution_environment(actor, created.id)
        await asyncio.gather(*(asyncio.all_tasks() - before))


# --- builds that finish late, cancelled builds, reconcile -----------------------------------


@pytest.mark.asyncio
async def test_a_build_finishing_after_the_definition_changed_removes_nothing(db):
    """The environment's CURRENT image is never removed by a build
    of an older hash that finished late."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    old = await builds.claim_next_build()  # H1 is building...
    assert old is not None
    updated = await svc.update_execution_environment(
        admin, created.id, ExecutionEnvironmentPatch(packages=["curl"])
    )
    runner = FakeRunner()
    await _drain(runner)  # ...meanwhile H2 is built and becomes current
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"

    assert await orchestrator.run_build(old, lambda *_: runner) is True  # H1 finishes late
    assert runner.removed == []  # H2's image is left alone
    rows = {b.image_hash: b for b in await _builds(db, created.id)}
    assert rows[updated.image_hash].image_removed_at is None
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"


@pytest.mark.asyncio
async def test_a_cancelled_build_records_itself_failed_at_once(db):
    """A worker stopping mid-build leaves no `running` row behind."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    claimed = await builds.claim_next_build()
    runner = FakeRunner()
    runner.build_gate = asyncio.Event()  # never set: the build hangs
    task = asyncio.create_task(orchestrator.run_build(claimed, lambda *_: runner))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [row] = await _builds(db, created.id)
    assert row.status == EnvironmentBuildStatus.FAILED
    assert row.error == orchestrator.STOPPED_ERROR


@pytest.mark.asyncio
async def test_reconcile_marks_a_ready_image_the_runner_no_longer_has(db):
    """Backstop: image_status stops saying ready once the image is gone."""
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    runner = FakeRunner()
    await _drain(runner)
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"

    assert (
        await orchestrator.reconcile_images(lambda *_: runner, runner_ids=[None]) == []
    )  # still there
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"

    runner.present = set()  # the runner's prune removed it
    [gone] = await orchestrator.reconcile_images(lambda *_: runner, runner_ids=[None])
    assert gone == created.latest_build.id
    assert (await svc.get_execution_environment(created.id)).image_status == "none"


@pytest.mark.asyncio
async def test_reconcile_never_judges_a_build_that_finished_during_the_listing(db):
    admin = await _admin(db)
    created = await svc.create_execution_environment(admin, _create())
    claimed = await builds.claim_next_build()
    listed_after = await builds.database_now()  # the listing starts...
    await orchestrator.run_build(claimed, lambda *_: FakeRunner())  # ...a build finishes
    assert await builds.reconcile_images(set(), listed_after, None) == []
    assert (await svc.get_execution_environment(created.id)).image_status == "ready"
