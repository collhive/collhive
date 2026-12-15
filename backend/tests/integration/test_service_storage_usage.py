"""A service's data folder, the backend half: the runners' usage stored on the service, the
read-only lock it reports, orphaned volumes removed after a grace period, a new size limit reaching
the runner, the move guard, the admin's "delete stored data", and the audit rows.

The database, the services and the routing are real (``RunnerWorld``: a real ``sandbox_runners``
row per fake runner); only the runner at the end of each client is a fake. The runner's own
measuring and locking is ``backend/tests/unit/test_service_storage_limit.py``; the real Docker
behaviour is ``test_service_storage_limit_docker.py``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import SERVICE_DATA_ORPHAN_GRACE_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.services import DeletedService, Service, ServiceContainer
from backend.main import create_app
from backend.sandbox_runner.client import SandboxRunnerRequestError
from backend.sandbox_runner.schemas import ServiceDataList, ServiceDataRemoved, ServiceDataVolume
from backend.schemas.tool_services import ServicePatch
from backend.services import service_storage
from backend.services import tool_services as services_svc
from backend.services.errors import ConflictError, ValidationError
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.fixtures.service_calls import ServiceRunner, drive, make_service_world
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
MB = 1024 * 1024
_BASE = "/api/admin/tools/services"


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


class StorageRunner(ServiceRunner):
    """A fake runner that lists data volumes and removes them."""

    def __init__(self) -> None:
        super().__init__()
        self.volumes: list[ServiceDataVolume] = []
        self.deleted: list[uuid.UUID] = []
        self.delete_error: Exception | None = None
        self.listing_error: Exception | None = None

    async def list_service_data(self, *, timeout: float | None = None) -> ServiceDataList:
        if self.listing_error is not None:
            raise self.listing_error
        return ServiceDataList(volumes=list(self.volumes))

    async def remove_service_data(self, service_id, *, timeout: float | None = None):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(service_id)
        had = any(v.service_id == str(service_id) for v in self.volumes)
        self.volumes = [v for v in self.volumes if v.service_id != str(service_id)]
        return ServiceDataRemoved(removed=had)


class Two:
    def __init__(self, world: RunnerWorld, a: StorageRunner, b: StorageRunner) -> None:
        self.world, self.a, self.b = world, a, b

    @property
    def alpha(self) -> uuid.UUID:
        return self.world.id_of("Alpha")

    @property
    def beta(self) -> uuid.UUID:
        return self.world.id_of("Beta")


@pytest_asyncio.fixture
async def two(db):
    a, b = StorageRunner(), StorageRunner()
    with RunnerWorld(db) as world:
        await world.add("Alpha", a)
        await world.add("Beta", b)
        yield Two(world, a, b)


class Audit:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> None:
        self.calls.append(kwargs)

    def of(self, action_type: AdminActionType) -> list[SimpleNamespace]:
        return [
            SimpleNamespace(**c["confirmed_payload"])
            for c in self.calls
            if c["action_type"] == action_type
        ]


@pytest.fixture
def audit(monkeypatch) -> Audit:
    recorder = Audit()
    monkeypatch.setattr(services_svc, "write_admin_action", recorder)
    return recorder


@pytest.fixture(autouse=True)
def _fresh_orphan_clock():
    service_storage._orphans_first_seen.clear()
    yield
    service_storage._orphans_first_seen.clear()


async def _admin(db):
    return make_actor(await make_user(db, is_admin=True), is_admin=True)


async def _world(db, two, runner_id=None, **overrides):
    overrides.setdefault("storage_enabled", True)
    return await make_service_world(
        db,
        two.b if runner_id == two.beta else two.a,
        runner_id=runner_id,
        storage_size_mb=100,
        **overrides,
    )


def _volume(service_id, **values) -> ServiceDataVolume:
    return ServiceDataVolume(
        service_id=str(service_id),
        **{"used_bytes": 10 * MB, "limit_mb": 100, "locked": False, "measured_at": 1.0, **values},
    )


async def _reload(db, service_id) -> Service:
    await db.commit()
    db.expire_all()
    return await db.get(Service, service_id)


# --- usage and the lock, stored from the runner's listing ---------------------------------------


@pytest.mark.asyncio
async def test_the_runners_usage_and_lock_are_stored_on_the_service_and_shown(db, two):
    world = await _world(db, two, two.beta)
    two.b.volumes = [_volume(world.service.id, used_bytes=120 * MB, locked=True)]
    before = await services_svc.get_service(world.service.id)
    assert (before.storage_used_bytes, before.storage_locked, before.storage_measured_at) == (
        None,
        False,
        None,
    )

    await service_storage.reconcile_runner(two.beta)

    got = await services_svc.get_service(world.service.id)
    assert got.storage_used_bytes == 120 * MB
    assert got.storage_locked is True
    assert got.storage_measured_at is not None
    row = await _reload(db, world.service.id)
    assert row.storage_volume_exists is True


@pytest.mark.asyncio
async def test_a_service_the_runner_has_no_volume_for_is_stored_as_heard_with_no_folder(db, two):
    world = await _world(db, two, two.beta)
    await service_storage.reconcile_runner(two.beta)
    row = await _reload(db, world.service.id)
    assert row.storage_volume_exists is False
    assert row.storage_used_bytes is None
    assert row.storage_measured_at is not None


@pytest.mark.asyncio
async def test_a_runner_that_does_not_state_its_limit_is_judged_against_the_services_size(db, two):
    world = await _world(db, two, two.beta)  # size 100 MB
    two.b.volumes = [_volume(world.service.id, used_bytes=101 * MB, limit_mb=None, locked=False)]
    await service_storage.reconcile_runner(two.beta)
    assert (await _reload(db, world.service.id)).storage_locked is True


@pytest.mark.asyncio
async def test_only_the_runner_a_service_is_on_writes_its_numbers(db, two):
    world = await _world(db, two, two.beta)
    two.a.volumes = [_volume(world.service.id, used_bytes=1 * MB)]
    await service_storage.reconcile_runner(two.alpha)
    assert (await _reload(db, world.service.id)).storage_measured_at is None


@pytest.mark.asyncio
async def test_a_runner_that_cannot_be_listed_leaves_the_stored_numbers_alone(db, two):
    world = await _world(db, two, two.beta)
    two.b.volumes = [_volume(world.service.id)]
    await service_storage.reconcile_runner(two.beta)
    stored = (await _reload(db, world.service.id)).storage_measured_at
    two.world.down("Beta")
    await service_storage.reconcile_runner(two.beta)
    two.world.up("Beta")
    two.b.listing_error = SandboxRunnerRequestError(404, "no such route")
    await service_storage.reconcile_runner(two.beta)
    row = await _reload(db, world.service.id)
    assert row.storage_measured_at == stored and row.storage_used_bytes == 10 * MB


@pytest.mark.asyncio
async def test_reconcile_all_visits_every_runner(db, two):
    one = await _world(db, two, two.alpha)
    other = await _world(db, two, two.beta)
    two.a.volumes = [_volume(one.service.id, used_bytes=3 * MB)]
    two.b.volumes = [_volume(other.service.id, used_bytes=4 * MB)]
    visited = await service_storage.reconcile_all()
    assert visited >= 2
    assert (await _reload(db, one.service.id)).storage_used_bytes == 3 * MB
    assert (await _reload(db, other.service.id)).storage_used_bytes == 4 * MB


# --- a new size limit reaches the runner -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_service_whose_sandbox_runs_under_an_old_limit_is_recycled(db, two):
    world = await _world(db, two, two.beta)
    await drive(world, db, {"q": "x"})
    (container,) = (await db.execute(select(ServiceContainer))).scalars().all()
    sandbox = container.sandbox_id
    await services_svc.update_service(
        await _admin(db), world.service.id, ServicePatch(storage_size_mb=300)
    )
    two.b.volumes = [_volume(world.service.id, limit_mb=100, locked=True, used_bytes=120 * MB)]

    await service_storage.reconcile_runner(two.beta)

    await db.refresh(container)
    assert container.status == "ended" and container.ended_reason == "replaced"
    assert sandbox in two.b.removed


@pytest.mark.asyncio
async def test_a_sandbox_under_the_current_limit_is_left_running(db, two):
    world = await _world(db, two, two.beta)
    await drive(world, db, {"q": "x"})
    two.b.volumes = [_volume(world.service.id, limit_mb=100)]
    await service_storage.reconcile_runner(two.beta)
    (container,) = (await db.execute(select(ServiceContainer))).scalars().all()
    assert container.status == "running" and two.b.removed == []


# --- orphans -----------------------------------------------------------------------------------


async def _tombstone(db, service_id) -> None:
    db.add(DeletedService(service_id=service_id))
    await db.flush()


@pytest.mark.asyncio
async def test_a_volume_of_an_id_this_database_never_knew_is_never_removed(db, two, caplog):
    stranger = uuid.uuid4()
    two.b.volumes = [_volume(stranger)]
    now = [0.0]
    with caplog.at_level("INFO", logger="backend.services.service_storage"):
        for _ in range(3):
            await service_storage.reconcile_runner(two.beta, clock=lambda: now[0])
            now[0] += SERVICE_DATA_ORPHAN_GRACE_SECONDS * 2
    assert two.b.deleted == []
    warned = [r for r in caplog.records if r.levelname == "WARNING" and str(stranger) in r.message]
    assert len(warned) == 3  # once per reconcile
    assert any("1 unknown" in r.message for r in caplog.records)
    assert service_storage._orphans_first_seen == {}


@pytest.mark.asyncio
async def test_a_real_delete_leaves_the_proof_that_lets_its_volume_go_after_the_grace(db, two):
    world = await _world(db, two, two.beta)
    await services_svc.delete_service(await _admin(db), world.service.id)
    assert await db.get(DeletedService, world.service.id) is not None
    two.b.volumes = [_volume(world.service.id)]
    two.b.deleted.clear()  # the delete itself asked once; the volume stayed (a refusal, say)
    now = [0.0]
    await service_storage.reconcile_runner(two.beta, clock=lambda: now[0])
    assert two.b.deleted == []
    now[0] += SERVICE_DATA_ORPHAN_GRACE_SECONDS + 1
    await service_storage.reconcile_runner(two.beta, clock=lambda: now[0])
    assert two.b.deleted == [world.service.id]


@pytest.mark.asyncio
async def test_a_volume_of_no_service_is_removed_only_after_the_grace_period(db, two):
    orphan = uuid.uuid4()
    await _tombstone(db, orphan)
    two.b.volumes = [_volume(orphan)]
    now = [1000.0]

    async def run():
        await service_storage.reconcile_runner(two.beta, clock=lambda: now[0])

    await run()  # first sight
    now[0] += SERVICE_DATA_ORPHAN_GRACE_SECONDS - 1
    await run()
    assert two.b.deleted == []
    now[0] += 2
    await run()
    assert two.b.deleted == [orphan]


@pytest.mark.asyncio
async def test_a_volume_whose_service_appears_before_the_grace_ends_is_never_removed(db, two):
    world = await _world(db, two, two.beta)
    other = await _world(db, two, two.beta)
    await _tombstone(db, other.service.id)  # even a tombstoned id whose service is back
    two.b.volumes = [_volume(other.service.id)]
    now = [0.0]
    # Pretend the first sight was long ago, for a service that has since appeared.
    service_storage._orphans_first_seen[(two.beta, str(other.service.id))] = -10_000.0
    await service_storage.reconcile_runner(two.beta, clock=lambda: now[0])
    assert two.b.deleted == []
    assert (two.beta, str(other.service.id)) not in service_storage._orphans_first_seen
    assert world.service.id != other.service.id


@pytest.mark.asyncio
async def test_a_volume_that_is_not_a_uuid_is_never_touched(db, two):
    two.b.volumes = [_volume("not-a-uuid")]
    service_storage._orphans_first_seen[(two.beta, "not-a-uuid")] = -10_000.0
    await service_storage.reconcile_runner(two.beta, clock=lambda: 0.0)
    assert two.b.deleted == []


@pytest.mark.asyncio
async def test_a_volume_the_runner_refuses_to_remove_is_tried_again_next_run(db, two):
    orphan = uuid.uuid4()
    await _tombstone(db, orphan)
    two.b.volumes = [_volume(orphan)]
    service_storage._orphans_first_seen[(two.beta, str(orphan))] = -10_000.0
    two.b.delete_error = SandboxRunnerRequestError(409, "still in use by a running sandbox")
    await service_storage.reconcile_runner(two.beta, clock=lambda: 0.0)
    assert two.b.deleted == []
    two.b.delete_error = None
    await service_storage.reconcile_runner(two.beta, clock=lambda: 1.0)
    assert two.b.deleted == [orphan]


@pytest.mark.asyncio
async def test_a_volume_that_went_away_forgets_its_first_sight(db, two):
    orphan = uuid.uuid4()
    await _tombstone(db, orphan)
    two.b.volumes = [_volume(orphan)]
    await service_storage.reconcile_runner(two.beta, clock=lambda: 0.0)
    assert (two.beta, str(orphan)) in service_storage._orphans_first_seen
    two.b.volumes = []
    await service_storage.reconcile_runner(two.beta, clock=lambda: 1.0)
    assert service_storage._orphans_first_seen == {}


# --- the move guard ----------------------------------------------------------------------------


async def _store(db, service_id, **columns):
    sets = ", ".join(f"{k} = :{k}" for k in columns)
    await db.execute(
        text(f"UPDATE services SET {sets} WHERE id = :i"), {"i": service_id, **columns}
    )


async def _refused(coro) -> dict:
    with pytest.raises(ValidationError) as exc_info:
        await coro
    return exc_info.value.detail


@pytest.mark.asyncio
async def test_a_service_holding_data_cannot_move_to_another_runner(db, two):
    world = await _world(db, two, two.beta)
    await _store(
        db,
        world.service.id,
        storage_volume_exists=True,
        storage_used_bytes=5 * MB,
        storage_measured_at=datetime.now(UTC),
    )
    detail = await _refused(
        services_svc.update_service(
            await _admin(db), world.service.id, ServicePatch(runner_id=two.alpha)
        )
    )
    assert detail["code"] == "service_storage_data_present" and detail["field"] == "runner_id"
    assert "delete its stored data first" in detail["message"]
    assert (await _reload(db, world.service.id)).runner_id == two.beta


@pytest.mark.asyncio
async def test_a_kept_volume_blocks_the_move_even_with_storage_switched_off(db, two):
    world = await _world(db, two, two.beta, storage_enabled=False)
    await _store(
        db,
        world.service.id,
        storage_enabled=False,
        storage_volume_exists=True,
        storage_used_bytes=5 * MB,
        storage_measured_at=datetime.now(UTC),
    )
    detail = await _refused(
        services_svc.update_service(
            await _admin(db), world.service.id, ServicePatch(runner_id=two.alpha)
        )
    )
    assert detail["code"] == "service_storage_data_present"


@pytest.mark.asyncio
async def test_unknown_usage_blocks_the_move_until_the_first_listing(db, two):
    world = await _world(db, two, two.beta)  # storage on, never measured
    detail = await _refused(
        services_svc.update_service(
            await _admin(db), world.service.id, ServicePatch(runner_id=two.alpha)
        )
    )
    assert "not been measured" in detail["message"]
    await _store(
        db,
        world.service.id,
        storage_volume_exists=True,
        storage_used_bytes=None,
        storage_measured_at=datetime.now(UTC),
    )
    detail = await _refused(
        services_svc.update_service(
            await _admin(db), world.service.id, ServicePatch(runner_id=two.alpha)
        )
    )
    assert detail["code"] == "service_storage_data_present"


@pytest.mark.asyncio
async def test_a_service_with_no_folder_moves_and_an_empty_one_is_removed_from_the_old_runner(
    db, two
):
    plain = await _world(db, two, two.beta, storage_enabled=False)
    moved = await services_svc.update_service(
        await _admin(db), plain.service.id, ServicePatch(runner_id=two.alpha)
    )
    assert moved.runner_id == two.alpha

    empty = await _world(db, two, two.beta)
    await _store(
        db,
        empty.service.id,
        storage_volume_exists=True,
        storage_used_bytes=0,
        storage_measured_at=datetime.now(UTC),
    )
    moved = await services_svc.update_service(
        await _admin(db), empty.service.id, ServicePatch(runner_id=two.alpha)
    )
    assert moved.runner_id == two.alpha
    assert two.b.deleted == [empty.service.id]
    row = await _reload(db, empty.service.id)
    assert (row.storage_volume_exists, row.storage_used_bytes, row.storage_measured_at) == (
        False,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_after_the_data_is_deleted_the_service_can_move(db, two, audit):
    world = await _world(db, two, two.beta)
    two.b.volumes = [_volume(world.service.id, used_bytes=5 * MB)]
    await service_storage.reconcile_runner(two.beta)
    admin = await _admin(db)
    await _refused(
        services_svc.update_service(admin, world.service.id, ServicePatch(runner_id=two.alpha))
    )
    await services_svc.delete_stored_data(admin, world.service.id)
    moved = await services_svc.update_service(
        admin, world.service.id, ServicePatch(runner_id=two.alpha)
    )
    assert moved.runner_id == two.alpha


# --- deleting the stored data --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_stored_data_stops_the_containers_removes_the_folder_and_is_audited(
    db, two, audit
):
    world = await _world(db, two, two.beta)
    await drive(world, db, {"q": "x"})
    (container,) = (await db.execute(select(ServiceContainer))).scalars().all()
    two.b.volumes = [_volume(world.service.id, used_bytes=7 * MB, locked=True)]
    await service_storage.reconcile_runner(two.beta)

    result = await services_svc.delete_stored_data(await _admin(db), world.service.id)

    assert result.deleted is True and result.deleted_bytes == 7 * MB
    await db.refresh(container)
    assert container.status == "ended" and container.ended_reason == "admin_stopped"
    assert container.sandbox_id in two.b.removed
    assert two.b.deleted == [world.service.id]
    got = await services_svc.get_service(world.service.id)
    assert got.storage_used_bytes is None and got.storage_locked is False
    (row,) = audit.of(AdminActionType.SERVICE_STORAGE_DELETED)
    assert row.service_id == str(world.service.id)
    assert row.used_bytes == 7 * MB and row.deleted is True


@pytest.mark.asyncio
async def test_delete_stored_data_reports_a_runner_that_cannot_do_it_and_audits_nothing(
    db, two, audit
):
    world = await _world(db, two, two.beta)
    admin = await _admin(db)
    two.b.delete_error = SandboxRunnerRequestError(409, "still in use by a running sandbox")
    with pytest.raises(ConflictError, match="still in use"):
        await services_svc.delete_stored_data(admin, world.service.id)
    two.b.delete_error = None
    two.world.down("Beta")
    with pytest.raises(ConflictError, match="could not be deleted"):
        await services_svc.delete_stored_data(admin, world.service.id)
    assert audit.of(AdminActionType.SERVICE_STORAGE_DELETED) == []


@pytest.mark.asyncio
async def test_delete_stored_data_of_a_service_with_no_folder_says_nothing_was_deleted(
    db, two, audit
):
    world = await _world(db, two, two.beta)
    result = await services_svc.delete_stored_data(await _admin(db), world.service.id)
    assert result.deleted is False
    (row,) = audit.of(AdminActionType.SERVICE_STORAGE_DELETED)
    assert row.deleted is False


# --- audit of the settings ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_turning_storage_on_off_and_changing_its_size_each_write_an_audit_row(db, two, audit):
    world = await _world(db, two, two.beta, storage_enabled=False)
    admin = await _admin(db)
    sid = world.service.id

    await services_svc.update_service(admin, sid, ServicePatch(storage_enabled=True))
    await services_svc.update_service(admin, sid, ServicePatch(storage_size_mb=200))
    await services_svc.update_service(admin, sid, ServicePatch(storage_enabled=False))
    await services_svc.update_service(
        admin, sid, ServicePatch(enabled=True)
    )  # not a storage change

    events = [r.event for r in audit.of(AdminActionType.SERVICE_STORAGE_CHANGED)]
    assert events == ["storage_enabled", "storage_size_changed", "storage_disabled"]
    size_row = audit.of(AdminActionType.SERVICE_STORAGE_CHANGED)[1]
    assert (size_row.from_mb, size_row.to_mb) == (100, 200)
    assert size_row.service_id == str(sid)


@pytest.mark.asyncio
async def test_a_save_that_changes_both_writes_both_rows(db, two, audit):
    world = await _world(db, two, two.beta, storage_enabled=False)
    await services_svc.update_service(
        await _admin(db),
        world.service.id,
        ServicePatch(storage_enabled=True, storage_size_mb=64),
    )
    events = [r.event for r in audit.of(AdminActionType.SERVICE_STORAGE_CHANGED)]
    assert events == ["storage_enabled", "storage_size_changed"]


# --- the admin REST route -----------------------------------------------------------------------


def _app(user):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


@pytest.mark.asyncio
async def test_the_delete_route_deletes_and_answers_404_and_409(db, two, audit):
    world = await _world(db, two, two.beta)
    two.b.volumes = [_volume(world.service.id, used_bytes=2 * MB)]
    admin_user = await make_user(db, is_admin=True)
    async with AsyncClient(
        transport=ASGITransport(app=_app(admin_user)), base_url="http://test"
    ) as client:
        gone = await client.post(f"{_BASE}/{uuid.uuid4()}/storage/delete")
        assert gone.status_code == 404

        two.b.delete_error = SandboxRunnerRequestError(409, "in use")
        refused = await client.post(f"{_BASE}/{world.service.id}/storage/delete")
        assert refused.status_code == 409
        two.b.delete_error = None

        done = await client.post(f"{_BASE}/{world.service.id}/storage/delete")
        assert done.status_code == 200, done.text
        assert done.json()["deleted"] is True
        got = (await client.get(f"{_BASE}/{world.service.id}")).json()
    assert got["storage_used_bytes"] is None and got["storage_locked"] is False


# --- the review's fixes: the size judged again, the volume's runner, the default runner ---------


@pytest.mark.asyncio
async def test_a_raised_size_unlocks_a_folder_no_sandbox_mounts_but_a_mounted_one_keeps_its_mode(
    db, two
):
    world = await _world(db, two, two.beta)  # size 100 MB
    # The runner remembers the old 50 MB limit and says "locked"; nothing mounts the folder now.
    two.b.volumes = [
        _volume(world.service.id, used_bytes=60 * MB, limit_mb=50, locked=True, mounted=False)
    ]
    await service_storage.reconcile_runner(two.beta)
    assert (await _reload(db, world.service.id)).storage_locked is False

    # A running sandbox's own mode is what calls get.
    two.b.volumes = [
        _volume(world.service.id, used_bytes=60 * MB, limit_mb=50, locked=True, mounted=True)
    ]
    await service_storage.reconcile_runner(two.beta)
    assert (await _reload(db, world.service.id)).storage_locked is True


@pytest.mark.asyncio
async def test_the_runner_a_volume_was_seen_on_is_remembered_and_forgotten_on_delete(db, two):
    world = await _world(db, two, two.beta)
    two.b.volumes = [_volume(world.service.id)]
    await service_storage.reconcile_runner(two.beta)
    assert (await _reload(db, world.service.id)).storage_volume_runner_id == two.beta

    await service_storage.store_deleted(world.service.id)
    assert (await _reload(db, world.service.id)).storage_volume_runner_id is None


@pytest.mark.asyncio
async def test_a_runner_cannot_become_the_default_while_a_follower_holds_data_on_the_old_one(
    db, two
):
    world = await _world(db, two, None)  # follows the default (Alpha)
    await _store(
        db,
        world.service.id,
        storage_volume_exists=True,
        storage_used_bytes=5 * MB,
        storage_measured_at=datetime.now(UTC),
    )
    from backend.services import sandbox_runners

    detail = await _refused(sandbox_runners.set_default(await _admin(db), two.beta))
    assert detail["code"] == "service_storage_data_present"
    assert "cannot be the default runner" in detail["message"]
    assert (await _reload(db, world.service.id)).runner_id is None

    # With the data deleted the default can move.
    await _store(db, world.service.id, storage_volume_exists=False, storage_used_bytes=0)
    result = await sandbox_runners.set_default(await _admin(db), two.beta)
    assert result.is_default is True
