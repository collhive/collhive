"""Service containers under concurrency.

Real committed transactions on separate connections (no ``db`` fixture), like
``test_environment_sessions_concurrency.py``: racing starts of one
(service, revision) meet at the partial unique index, and the one global
ceiling holds across services and environment sessions (the service row's
``FOR UPDATE`` plus the shared advisory lock). Whole calls race too: ten calls
at once start one container and write the code once.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend import orchestrator
from backend.db.models.environments import EnvironmentSession
from backend.db.models.services import ServiceContainer
from backend.environments import service_dispatch
from backend.environments.context import SessionOwner
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.schemas.tool_services import ServiceCreate
from backend.services import environment_sessions as sessions
from backend.services import execution_environments as environments_svc
from backend.services import service_containers as containers
from backend.services import tool_services as svc
from backend.tests.fixtures.environment_sessions import render_tool
from backend.tests.fixtures.service_calls import (
    SEARCH_TOOL,
    SOURCE,
    ServiceRunner,
    finish_revision,
    use_service_runner,
)
from backend.tests.integration.conftest import clean_committed_world, make_actor
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from backend.tests.integration.test_user_personas_service import make_user

_SET_CEILING = text(
    "INSERT INTO system_config (id, platform_version, environment_max_sandboxes_total) "
    "VALUES (1, '0.0.0', :limit) "
    "ON CONFLICT (id) DO UPDATE SET environment_max_sandboxes_total = :limit"
)


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    yield
    await clean_committed_world()


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with patch("backend.services.tool_services.write_admin_action"):
        yield


async def _committed_service(runner: ServiceRunner, admin, **values):
    created = await svc.create_service(
        make_actor(admin),
        ServiceCreate(
            display_name=f"Files {uuid.uuid4().hex[:6]}", runtime="python", source=SOURCE, **values
        ),
    )
    while await orchestrator.run_once(lambda *_: runner):
        pass  # the image build; the extraction against the fake finds no tools
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        await s.execute(
            text("DELETE FROM service_revisions WHERE service_id = :i"), {"i": created.id}
        )
        await finish_revision(
            s,
            created.id,
            source=SOURCE,
            image_hash=created.image_hash,
            tools=[SEARCH_TOOL],
            minutes=1,
            publish=True,
        )
        await s.commit()
    await engine.dispose()
    return created


async def _world(runner: ServiceRunner, *, services: int = 1, **values):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        admin = await make_user(s, is_admin=True)
        await s.commit()
    created = [await _committed_service(runner, admin, **values) for _ in range(services)]
    return engine, maker, admin, created


async def _live(maker) -> int:
    async with maker() as s:
        return (
            await s.execute(
                select(sa.func.count())
                .select_from(ServiceContainer)
                .where(ServiceContainer.status != "ended")
            )
        ).scalar_one()


@pytest.mark.asyncio
async def test_racing_reservations_of_one_revision_create_one_row_and_the_rest_wait_for_it():
    runner = ServiceRunner()
    engine, maker, _admin, [service] = await _world(runner)
    try:
        info = await containers.load_call_info(service.id)
        results = await asyncio.gather(*(containers.reserve(info) for _ in range(8)))
        assert sorted(r.kind for r in results) == ["created"] + ["existing"] * 7
        created = next(r for r in results if r.kind == "created")
        assert {r.row.id for r in results} == {created.row.id}
        assert await _live(maker) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_racing_calls_start_one_container_and_write_the_code_once():
    runner = ServiceRunner()
    engine, maker, _admin, [service] = await _world(runner)
    try:
        created_before, writes_before = len(runner.created), len(runner.writes)
        with use_service_runner(runner):
            info = await containers.load_call_info(service.id)
            rows = await asyncio.gather(
                *(service_dispatch.ensure_container(info) for _ in range(6))
            )
        assert len({r.id for r in rows}) == 1
        assert len(runner.created) - created_before == 1
        assert len(runner.writes) - writes_before == 1
        assert await _live(maker) == 1
        assert all(r.status == "running" and r.sandbox_id for r in rows)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_racing_starts_across_services_never_pass_the_global_ceiling():
    runner = ServiceRunner()
    engine, maker, _admin, services = await _world(runner, services=5)
    try:
        async with maker() as s:
            await s.execute(_SET_CEILING.bindparams(limit=2))
            await s.commit()
        infos = [await containers.load_call_info(service.id) for service in services]
        results = await asyncio.gather(*(containers.reserve(info) for info in infos))
        assert sorted(r.kind for r in results) == ["created"] * 2 + ["refused"] * 3
        assert {r.limit for r in results if r.kind == "refused"} == {2}
        assert await _live(maker) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_one_ceiling_counts_environment_sessions_and_service_containers_together():
    runner = ServiceRunner()
    engine, maker, admin, [service] = await _world(runner)
    try:
        async with maker() as s:
            await s.execute(_SET_CEILING.bindparams(limit=3))
            await s.commit()
        environment = await environments_svc.create_execution_environment(
            make_actor(admin),
            ExecutionEnvironmentCreate(
                display_name=f"Env {uuid.uuid4().hex[:6]}",
                packages=["python3"],
                exec_tool_enabled=True,
                tools=[render_tool()],
            ),
        )
        while await orchestrator.run_once(lambda *_: runner):
            pass
        async with maker() as s:
            user = await make_user(s)
            conversations = []
            for _ in range(4):
                conversation_id = uuid.uuid4()
                await s.execute(
                    text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
                    {"id": conversation_id, "u": user.id},
                )
                conversations.append(conversation_id)
            await s.commit()

        async def reserve_env(conversation_id):
            return await sessions.reserve(
                environment.id,
                SessionOwner(conversation_id=conversation_id),
                user_id=user.id,
                definition_hash=environment.image_hash,
            )

        info = await containers.load_call_info(service.id)
        results = await asyncio.gather(
            containers.reserve(info), *(reserve_env(c) for c in conversations)
        )
        kinds = [r.kind for r in results]
        assert kinds.count("refused") == 2 and kinds.count("created") == 3
        async with maker() as s:
            env_live = (
                await s.execute(
                    select(sa.func.count())
                    .select_from(EnvironmentSession)
                    .where(EnvironmentSession.status != "ended")
                )
            ).scalar_one()
        assert env_live + await _live(maker) == 3
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_dead_start_is_ended_by_the_next_reservation_and_stops_counting():
    runner = ServiceRunner()
    engine, maker, _admin, [service] = await _world(runner)
    try:
        info = await containers.load_call_info(service.id)
        first = await containers.reserve(info)
        assert first.kind == "created"
        async with maker() as s:
            await s.execute(
                update(ServiceContainer)
                .where(ServiceContainer.id == first.row.id)
                .values(started_at=first.row.started_at - timedelta(hours=1))
            )
            await s.commit()
        second = await containers.reserve(info)
        assert second.kind == "created" and second.row.id != first.row.id
        assert [d.container_id for d in second.stale_ended] == [first.row.id]
        old = await containers.get_container(first.row.id)
        assert (old.status, old.ended_reason) == ("ended", "start_failed")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_changed_config_replaces_the_live_container_in_the_same_reservation():
    runner = ServiceRunner()
    engine, maker, admin, [service] = await _world(runner)
    try:
        info = await containers.load_call_info(service.id)
        first = await containers.reserve(info)
        assert (await containers.mark_running(first.row.id, "a" * 64)) is True
        from backend.schemas.tool_services import ServicePatch

        await svc.update_service(
            make_actor(admin), service.id, ServicePatch(max_concurrent_calls=2)
        )
        changed = await containers.load_call_info(service.id)
        second = await containers.reserve(changed)
        assert second.kind == "created"
        assert [r.container_id for r in second.replaced] == [first.row.id]
        assert second.replaced[0].sandbox_id == "a" * 64
        assert await _live(maker) == 1
        again = await containers.reserve(changed)
        assert again.kind == "existing" and again.row.id == second.row.id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reusing_a_running_container_takes_no_lock():
    """Only a create or a replace takes the service row lock and the global
    advisory lock; a call that finds the running container reads it lock-free."""
    from backend.constants import ENVIRONMENT_SESSIONS_LOCK_KEY

    runner = ServiceRunner()
    engine, maker, admin, [service, other] = await _world(runner, services=2)
    try:
        info = await containers.load_call_info(service.id)
        first = await containers.reserve(info)
        assert (await containers.mark_running(first.row.id, "a" * 64)) is True

        # Another transaction holds the global advisory lock and the service's row.
        async with maker() as holder:
            await holder.execute(
                text("SELECT pg_advisory_xact_lock(:k)"), {"k": ENVIRONMENT_SESSIONS_LOCK_KEY}
            )
            await holder.execute(
                text("SELECT 1 FROM services WHERE id = :i FOR UPDATE"), {"i": service.id}
            )
            reused = await asyncio.wait_for(containers.reserve(info), timeout=5)
            assert reused.kind == "existing" and reused.row.id == first.row.id
            # A create (another service, no container yet) does wait for the lock...
            other_info = await containers.load_call_info(other.id)
            blocked = asyncio.ensure_future(containers.reserve(other_info))
            await asyncio.sleep(0.5)
            assert not blocked.done()
            await holder.rollback()  # ...and goes through once it is released.
        created = await asyncio.wait_for(blocked, timeout=5)
        assert created.kind == "created"

        # A changed config is not the fast path: it replaces under the locks.
        from backend.schemas.tool_services import ServicePatch

        await svc.update_service(
            make_actor(admin), service.id, ServicePatch(max_concurrent_calls=2)
        )
        changed = await containers.reserve(await containers.load_call_info(service.id))
        assert changed.kind == "created" and [r.container_id for r in changed.replaced] == [
            first.row.id
        ]
    finally:
        await engine.dispose()
