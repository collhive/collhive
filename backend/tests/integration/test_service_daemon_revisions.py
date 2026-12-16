"""A service's daemons ride with its REVISION, like the code and packages: the draft's daemons are
the service's own (edited by the admin API, an import, the Assistant) and change nothing live; a
revision freezes them when it is queued; the published revision's are what a container keeps up
and what an export writes. The database and the services are real; the runner is the in-memory
``ServiceRunner``."""

from __future__ import annotations

import io
import os
import uuid
import zipfile
from unittest.mock import patch

import pytest
import pytest_asyncio
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.services import ServiceRevision
from backend.schemas.tool_services import ServicePatch
from backend.services import definitions, sandbox_runners, sandbox_sizes
from backend.services import service_containers as containers
from backend.services import service_revisions as revisions
from backend.services import tool_services as svc
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    ServiceRunner,
    finish_revision,
    make_service_world,
    use_service_runner,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
WEB = {"name": "web", "command": ["run.sh"], "ready": {"port": 8888}}
IDX = {"name": "idx", "command": ["idx.sh"]}


@pytest_asyncio.fixture
async def db():
    from backend.tests.integration.conftest import _current_test_session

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


@pytest.fixture(autouse=True)
def _no_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.definitions.write_admin_action"),
    ):
        yield


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def _exported(exported) -> dict:
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        return yaml.safe_load(archive.read("definition.yaml"))


async def _rows(db: AsyncSession, service_id: uuid.UUID) -> list[ServiceRevision]:
    return list(
        (
            await db.execute(
                select(ServiceRevision)
                .where(ServiceRevision.service_id == service_id)
                .order_by(ServiceRevision.number)
            )
        )
        .scalars()
        .all()
    )


# --- the revision freezes the draft's daemons --------------------------------------------------


@pytest.mark.asyncio
async def test_a_draft_that_differs_only_in_daemons_is_a_new_publishable_revision(db, runner):
    world = await make_service_world(db, runner)
    sid = world.service.id
    published = world.revision
    before = await svc.get_service(sid)
    assert before.has_unpublished_changes is False

    updated = await svc.update_service(world.admin, sid, ServicePatch(daemons=[WEB]))
    assert updated.has_unpublished_changes is True
    assert updated.source_hash != before.source_hash
    (new,) = [r for r in await _rows(db, sid) if r.daemons]
    # Same code, same image: only the daemons differ, and the revision froze them.
    assert (new.source, new.image_hash) == (published.source, published.image_hash)
    assert new.source_hash != published.source_hash
    assert [d["name"] for d in new.daemons] == ["web"]
    assert published.daemons is None

    # Extraction (here: claiming and finishing it) makes it publishable, as any revision.
    claimed = await revisions.claim_next_revision()
    while claimed is not None and claimed.id != new.id:
        await revisions.finish_revision(claimed.id, tools=None, error="superseded")
        claimed = await revisions.claim_next_revision()
    assert claimed is not None
    assert await revisions.finish_revision(claimed.id, tools=[SEARCH_TOOL], error=None)
    after = await svc.publish_revision(world.admin, sid, new.id)
    assert after.published_revision.id == new.id
    assert after.has_unpublished_changes is False
    info = await containers.load_call_info(sid)
    assert [d.name for d in info.daemons] == ["web"] and info.revision_id == new.id


@pytest.mark.asyncio
async def test_the_same_daemons_again_queue_no_new_revision(db, runner):
    world = await make_service_world(db, runner)
    await svc.update_service(world.admin, world.service.id, ServicePatch(daemons=[WEB]))
    await svc.update_service(world.admin, world.service.id, ServicePatch(daemons=[WEB]))
    assert len([r for r in await _rows(db, world.service.id) if r.daemons]) == 1


@pytest.mark.asyncio
async def test_a_container_keeps_up_the_published_revisions_daemons_not_the_drafts(db, runner):
    world = await make_service_world(db, runner, daemons=[WEB])
    sid = world.service.id
    await svc.update_service(world.admin, sid, ServicePatch(daemons=[WEB, IDX]))
    info = await containers.load_call_info(sid)
    assert [d.name for d in info.daemons] == ["web"]
    # And the container's hash is the revision's, so the draft edit left it alone.
    same = await containers.load_call_info(sid)
    assert same.config_hash == info.config_hash


@pytest.mark.asyncio
async def test_a_draft_calls_daemons_are_those_of_the_revision_it_runs(db, runner):
    world = await make_service_world(db, runner)
    sid = world.service.id
    other = await finish_revision(
        db,
        sid,
        source=world.revision.source,
        image_hash=world.revision.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        daemons=[IDX],
    )
    tried = await containers.load_call_info(sid, revision_id=other.id)
    assert [d.name for d in tried.daemons] == ["idx"]
    employees = await containers.load_call_info(sid)
    assert employees.daemons == ()


# --- export -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_export_writes_the_published_revisions_daemons_and_a_draft_only_when_unpublished(
    db, runner
):
    # Nothing published: the draft's, as its source is.
    admin_world = await make_service_world(db, runner, daemons=[WEB])
    sid = admin_world.service.id
    service = await svc.update_service(admin_world.admin, sid, ServicePatch(daemons=[WEB, IDX]))
    assert [d.name for d in service.daemons] == ["web", "idx"]
    published_doc = _exported(await definitions.export_service(sid))
    assert [d["name"] for d in published_doc["daemons"]] == ["web"]
    assert published_doc["requires"]["context_api"] == 3
    # A chosen older revision brings its own (here none) and the context API follows it.
    plain = await finish_revision(
        db,
        sid,
        source=admin_world.revision.source,
        image_hash=admin_world.revision.image_hash,
        tools=[SEARCH_TOOL],
        minutes=-5,
    )
    old_doc = _exported(await definitions.export_service(sid, revision_id=plain.id))
    assert "daemons" not in old_doc and old_doc["requires"]["context_api"] == 1


@pytest.mark.asyncio
async def test_export_of_a_service_with_nothing_published_writes_the_draft(db, runner):
    from backend.schemas.tool_services import ServiceCreate

    admin_world = await make_service_world(db, runner)
    created = await svc.create_service(
        admin_world.admin,
        ServiceCreate(
            display_name=f"Draft {uuid.uuid4().hex[:6]}",
            runtime="python",
            source="def tools(): return []\n",
            daemons=[WEB],  # type: ignore[arg-type]
        ),
    )
    doc = _exported(await definitions.export_service(created.id))
    assert [d["name"] for d in doc["daemons"]] == ["web"]
    assert doc["requires"]["context_api"] == 3


# --- sizes: the larger of the draft's daemons and the published revision's --------------------


async def _runner(db: AsyncSession, memory_mib: int):
    from backend.db.models.environments import SandboxRunner

    row = SandboxRunner(
        display_name=f"R {uuid.uuid4().hex[:6]}",
        base_url="http://runner.invalid:8100",
        max_memory_mib=memory_mib,
        default_memory_mib=min(memory_mib, 2048),
    )
    db.add(row)
    await db.flush()
    return row


@pytest.mark.asyncio
async def test_runner_checks_count_the_larger_of_the_drafts_and_the_published_daemons(db, runner):
    from backend.environments.sandbox_size import RunnerSizes, SandboxSize

    big = await _runner(db, 8192)
    heavy = [{**WEB, "memory_mib": 1024}]
    light = [{**WEB, "memory_mib": 64}]
    # Published: light. Draft: heavy.
    world = await make_service_world(
        db, runner, daemons=light, runner_id=big.id, memory_mib=1024, max_concurrent_calls=1
    )
    sid = world.service.id
    await svc.update_service(world.admin, sid, ServicePatch(daemons=heavy))  # type: ignore[arg-type]
    default = SandboxSize(1, 1024, 1024)
    tight = RunnerSizes("R", default, SandboxSize(4, 1024 + 64 + 100, 1024))
    roomy = RunnerSizes("R", default, SandboxSize(4, 1024 + 1024, 1024))
    # The draft's heavier daemons would not fit the tight runner (what a publish would run)...
    assert [
        m.kind for m in await sandbox_sizes.runner_misfits(db, big, tight, with_followers=False)
    ] == ["service"]
    assert await sandbox_sizes.runner_misfits(db, big, roomy, with_followers=False) == []
    assert await sandbox_runners.largest_service_memory(db) >= 1024 + 1024
    # ...and so do the published revision's when the draft's are lighter.
    await svc.update_service(world.admin, sid, ServicePatch(daemons=light))  # type: ignore[arg-type]
    published_heavy = await finish_revision(
        db,
        sid,
        source=world.revision.source,
        image_hash=world.revision.image_hash,
        tools=[SEARCH_TOOL],
        minutes=10,
        publish=True,
        daemons=heavy,
    )
    assert published_heavy.daemons
    assert [
        m.kind for m in await sandbox_sizes.runner_misfits(db, big, tight, with_followers=False)
    ] == ["service"]


@pytest.mark.asyncio
async def test_export_of_an_unpublished_service_with_a_built_revision_writes_the_draft(db, runner):
    from backend.schemas.tool_services import ServiceCreate

    admin_world = await make_service_world(db, runner)
    created = await svc.create_service(
        admin_world.admin,
        ServiceCreate(
            display_name=f"Built {uuid.uuid4().hex[:6]}",
            runtime="python",
            source="def tools(): return []\n",
            daemons=[WEB],  # type: ignore[arg-type]
        ),
    )
    await finish_revision(
        db,
        created.id,
        source="def tools(): return []\n",
        image_hash=created.image_hash,
        tools=[SEARCH_TOOL],
        daemons=created.daemons,
    )
    doc = _exported(await definitions.export_service(created.id))
    assert [d["name"] for d in doc["daemons"]] == ["web"]


@pytest.mark.asyncio
async def test_a_version_read_carries_the_daemons_it_froze(db, runner):
    world = await make_service_world(db, runner, daemons=[WEB])
    plain = await finish_revision(
        db,
        world.service.id,
        source=world.revision.source,
        image_hash=world.revision.image_hash,
        tools=[SEARCH_TOOL],
        minutes=-5,
    )
    with_daemons = await svc.get_revision(world.service.id, world.revision.id)
    assert [d.name for d in with_daemons.daemons] == ["web"]
    assert (await svc.get_revision(world.service.id, plain.id)).daemons is None
