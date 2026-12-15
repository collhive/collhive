"""The ``forget_user`` hook, the backend half: a deleted employee enqueues one durable job per
storage-enabled service whose published version declares the hook (in the deletion's own
transaction), a worker calls the hook with retries and backoff, an audit row records the erasure,
and the admin sees what is pending.

The database, the services and the routing are real; only the runner at the end of each client is
a fake (``ServiceRunner``). The shims' own behaviour is ``test_service_forget_hook_shim.py``; a
real container is ``test_service_forget_user_docker.py``.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import (
    SERVICE_FORGET_BACKOFF_CAP_SECONDS,
    SERVICE_FORGET_HOOK_TIMEOUT_SECONDS,
    SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
)
from backend.db.models.identity import User
from backend.db.models.services import Service, ServiceForgetJob
from backend.services import admin_users, service_forget, service_secrets
from backend.services import tool_services as services_svc
from backend.services.errors import ConflictError
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    failure_response,
    finish_revision,
    make_service_world,
    ok_response,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
HOOK = ["forget_user"]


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
    monkeypatch.setattr(service_forget, "write_admin_action", recorder)
    monkeypatch.setattr(admin_users, "write_admin_action", recorder)
    return recorder


async def _jobs(db, service_id=None) -> list[ServiceForgetJob]:
    stmt = select(ServiceForgetJob).order_by(ServiceForgetJob.created_at)
    if service_id is not None:
        stmt = stmt.where(ServiceForgetJob.service_id == service_id)
    db.expire_all()
    return list((await db.execute(stmt)).scalars().all())


async def _admin(db):
    return make_actor(await make_user(db, is_admin=True), is_admin=True)


async def _world(db, runner, *, hooks=HOOK, **overrides):
    overrides.setdefault("storage_enabled", True)
    return await make_service_world(db, runner, hooks=hooks, **overrides)


class Recorder:
    """A stand-in for the hook call: records, and fails what it is told to."""

    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, uuid.UUID]] = []
        self.fail: Exception | None = None

    async def __call__(self, service_id: uuid.UUID, user_id: uuid.UUID) -> None:
        self.calls.append((service_id, user_id))
        if self.fail is not None:
            raise self.fail


# --- deleting an employee enqueues the jobs -----------------------------------------------------


@pytest.mark.asyncio
async def test_deleting_a_user_enqueues_a_job_only_for_services_with_the_hook(db, runner, audit):
    hooked = await _world(db, runner)
    no_hook = await _world(db, runner, hooks=[])
    storage_off = await _world(db, runner, storage_enabled=False)
    gone = await make_user(db)

    await admin_users.delete_user(await _admin(db), gone.id)

    assert await db.get(User, gone.id) is None
    jobs = await _jobs(db)
    assert sorted((j.service_id, j.user_id, j.attempts) for j in jobs) == sorted(
        [(hooked.service.id, gone.id, 0), (storage_off.service.id, gone.id, 0)]
    )  # storage off: the job waits, parked
    assert not await _jobs(db, no_hook.service.id)


@pytest.mark.asyncio
async def test_only_the_published_version_decides_whether_a_hook_exists(db, runner, audit):
    world = await _world(db, runner, hooks=[])
    source, image_hash, tools = (
        world.revision.source,
        world.revision.image_hash,
        world.revision.tools,
    )
    # A newer, unpublished version declares the hook: it does not count.
    draft = await finish_revision(
        db,
        world.service.id,
        source=source + "\n# changed",
        image_hash=image_hash,
        tools=tools,
        minutes=5,
        hooks=HOOK,
    )
    draft_id = draft.id
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    assert not await _jobs(db)
    service_id = world.service.id

    service = await db.get(Service, service_id)
    service.published_revision_id = draft_id
    await db.flush()
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    assert len(await _jobs(db, service_id)) == 1


@pytest.mark.asyncio
async def test_a_stdio_mcp_service_never_gets_a_job(db, runner, audit):
    world = await _world(db, runner)
    # The runtime is immutable through the API; the guard is in the query itself.
    await db.execute(
        Service.__table__.update()
        .where(Service.id == world.service.id)
        .values(runtime="stdio_mcp", source='{"command": "x"}')
    )
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    assert not await _jobs(db)


@pytest.mark.asyncio
async def test_the_jobs_are_written_before_the_deletion_commits(db, runner, audit, monkeypatch):
    world = await _world(db, runner)
    gone = await make_user(db)
    seen: list[tuple[bool, int]] = []
    real_commit = db.commit

    async def spy() -> None:
        seen.append((await db.get(User, gone.id) is None, len(await _jobs(db, world.service.id))))
        await real_commit()

    monkeypatch.setattr(db, "commit", spy)
    await admin_users.delete_user(await _admin(db), gone.id)
    # At the commit that removed the user, the job was already in the same transaction.
    assert (True, 1) in seen


@pytest.mark.asyncio
async def test_a_refused_deletion_enqueues_nothing(db, runner, audit):
    await _world(db, runner)
    admin = await _admin(db)
    with pytest.raises(ConflictError):
        await admin_users.delete_user(admin, admin.id)  # one's own account
    assert not await _jobs(db)


# --- the worker ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_successful_call_deletes_the_job_and_writes_one_audit_row(db, runner, audit):
    world = await _world(db, runner)
    gone = await make_user(db)
    await admin_users.delete_user(await _admin(db), gone.id)
    hook = Recorder()

    assert await service_forget.run_due(hook=hook) == 1

    assert hook.calls == [(world.service.id, gone.id)]
    assert not await _jobs(db)
    forgotten = audit.of(AdminActionType.SERVICE_USER_DATA_FORGOTTEN)
    assert [(r.service_id, r.user_id) for r in forgotten] == [(str(world.service.id), str(gone.id))]
    row = next(
        c for c in audit.calls if c["action_type"] == AdminActionType.SERVICE_USER_DATA_FORGOTTEN
    )
    assert row["admin_user_id"] is None  # the system's own act
    assert await service_forget.run_due(hook=hook) == 0  # nothing left


@pytest.mark.asyncio
async def test_a_failure_records_a_short_error_and_backs_off_exponentially(db, runner, audit):
    world = await _world(db, runner)
    gone = await make_user(db)
    await admin_users.delete_user(await _admin(db), gone.id)
    hook = Recorder()
    hook.fail = RuntimeError("disk\nnot ready " + "x" * 1000)
    clock = [datetime.now(UTC)]

    def now() -> datetime:
        return clock[0]

    waits = []
    for attempt in range(1, 9):
        assert await service_forget.run_due(hook=hook, now=now) == 1
        (job,) = await _jobs(db)
        assert job.attempts == attempt
        assert job.last_error.startswith("disk not ready") and len(job.last_error) <= 300
        waits.append(int((job.next_attempt_at - clock[0]).total_seconds()))
        # Not due again before its time ...
        assert await service_forget.run_due(hook=hook, now=now) == 0
        clock[0] = job.next_attempt_at
    assert waits == [60, 120, 240, 480, 960, 1920, SERVICE_FORGET_BACKOFF_CAP_SECONDS] + [
        SERVICE_FORGET_BACKOFF_CAP_SECONDS
    ]
    assert not audit.of(AdminActionType.SERVICE_USER_DATA_FORGOTTEN)

    # ... and it goes on for ever, until the hook works.
    hook.fail = None
    assert await service_forget.run_due(hook=hook, now=now) == 1
    assert not await _jobs(db)
    assert [r.service_id for r in audit.of(AdminActionType.SERVICE_USER_DATA_FORGOTTEN)] == [
        str(world.service.id)
    ]


def test_the_backoff_schedule():
    assert [service_forget.backoff_seconds(n) for n in (1, 2, 3, 4, 5, 6, 7, 8, 100)] == [
        60,
        120,
        240,
        480,
        960,
        1920,
        3600,
        3600,
        3600,
    ]


@pytest.mark.asyncio
async def test_a_job_being_run_is_not_taken_again_and_a_service_without_storage_waits(
    db, runner, audit
):
    world = await _world(db, runner)
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    now = datetime.now(UTC)
    assert len(await service_forget._claim_due(now, 10)) == 1
    assert await service_forget._claim_due(now, 10) == []  # leased

    (job,) = await _jobs(db)
    job.next_attempt_at = now - timedelta(seconds=1)
    service = await db.get(Service, world.service.id)
    service.storage_enabled = False  # turned off: its sandbox has no folder to forget in
    await db.flush()
    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 0 and not hook.calls
    assert len(await _jobs(db)) == 1  # kept

    service.storage_enabled = True
    await db.flush()
    assert await service_forget.run_due(hook=hook) == 1
    assert not await _jobs(db)


@pytest.mark.asyncio
async def test_deleting_the_service_drops_its_jobs(db, runner, audit):
    world = await _world(db, runner)
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    assert await _jobs(db, world.service.id)
    await services_svc.delete_service(await _admin(db), world.service.id)
    assert not await _jobs(db)


@pytest.mark.asyncio
async def test_deleting_the_stored_data_drops_the_jobs_and_turning_storage_off_keeps_them(
    db, runner, audit
):
    world = await _world(db, runner)
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    admin = await _admin(db)

    from backend.schemas.tool_services import ServicePatch

    await services_svc.update_service(admin, world.service.id, ServicePatch(storage_enabled=False))
    assert len(await _jobs(db, world.service.id)) == 1  # the volume is kept, so are the jobs

    runner.remove_service_data = _removed  # type: ignore[method-assign]
    await services_svc.delete_stored_data(admin, world.service.id)
    assert not await _jobs(db, world.service.id)


async def _removed(service_id, *, timeout=None):
    from backend.sandbox_runner.schemas import ServiceDataRemoved

    return ServiceDataRemoved(removed=True)


# --- the hook call itself (through the ordinary service call path) -------------------------------


@pytest.mark.asyncio
async def test_the_hook_call_payload_context_and_timeout(db, runner, audit):
    world = await _world(db, runner)
    await service_secrets.set_secret(world.admin, world.service.id, "API_KEY", "key-12345")
    gone = uuid.uuid4()
    runner.call_handler = lambda request: ok_response(None)

    await service_forget.call_hook(world.service.id, gone)

    (sandbox_id, request) = runner.requests[-1]
    payload = request.payload
    assert "tool" not in payload
    assert payload["hook"] == "forget_user" and payload["args"] == {"user_id": str(gone)}
    context = payload["context"]
    # Only the id of the user: no email, no name, no credential, no OAuth token.
    assert context["user"] == {"id": str(gone)}
    assert "credential" not in context and "oauth_token" not in context
    assert context["secrets"] == {"API_KEY": "key-12345"}
    assert request.timeout_seconds == SERVICE_FORGET_HOOK_TIMEOUT_SECONDS
    assert request.session is None
    # The service's own storage mount, writable whatever the lock says, in a sandbox that is
    # removed right after the call.
    assert runner.created[-1].service.storage is not None
    assert runner.created[-1].service.storage.unlock is True
    assert sandbox_id in runner.removed and sandbox_id not in runner.sandbox_ids


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        failure_response("tool_error", message="not now"),
        failure_response("crash", type="KeyError", message="x", traceback="t"),
    ],
)
async def test_a_hook_that_fails_makes_the_call_raise(db, runner, response):
    world = await _world(db, runner)
    runner.call_handler = lambda request: response
    with pytest.raises(Exception) as caught:  # noqa: PT011 - the exact class is the dispatch's own
        await service_forget.call_hook(world.service.id, uuid.uuid4())
    assert str(caught.value)


@pytest.mark.asyncio
async def test_a_service_whose_published_version_has_no_hook_is_refused(db, runner):
    from pydantic_ai import ModelRetry

    world = await _world(db, runner, hooks=[])
    with pytest.raises(ModelRetry):
        await service_forget.call_hook(world.service.id, uuid.uuid4())
    assert not runner.requests


@pytest.mark.asyncio
async def test_a_hook_is_never_a_tool_of_the_manifest_or_callable_by_a_persona(db, runner):
    """The hook is a version attribute, not a tool: nothing in the tool list names it, and a
    persona's call of a tool called ``forget_user`` is an unknown tool."""
    from backend.agents.exceptions import PersonaToolNotAttachedError
    from backend.tests.fixtures.service_calls import drive

    world = await _world(db, runner)
    got = await services_svc.get_service(world.service.id)
    assert [t.name for t in got.tools] == ["search"]
    assert got.forget_user_hook is True
    with pytest.raises(PersonaToolNotAttachedError):
        await drive(world, db, {"user_id": str(world.user.id)}, tool="forget_user")
    assert not runner.requests


@pytest.mark.asyncio
async def test_hook_calls_run_in_their_own_short_lived_sandboxes_and_never_replace_the_employees(
    db, runner, audit
):
    world = await _world(db, runner)
    service = await db.get(Service, world.service.id)
    service.storage_locked = True  # a full folder: read-only for tool calls
    await db.flush()
    runner.call_handler = lambda request: ok_response({"ok": True})
    from sqlalchemy import func

    from backend.db.models.services import ServiceContainer
    from backend.tests.fixtures.service_calls import drive

    await drive(world, db, {"q": "x"})
    (employee_sandbox,) = runner.sandbox_ids
    assert runner.created[0].service.storage.unlock is False  # the employees' mount: unchanged

    for _ in range(5):
        await service_forget.call_hook(world.service.id, uuid.uuid4())
        await drive(world, db, {"q": "x"})

    # The employees' container was created once and never replaced; every hook sandbox was
    # made writable (unlocked) and removed; only the employees' container is left.
    assert len(runner.created) == 6
    assert [r.service.storage.unlock for r in runner.created[1:]] == [True] * 5
    assert len(runner.removed) == 5 and employee_sandbox not in runner.removed
    assert runner.sandbox_ids == [employee_sandbox]
    db.expire_all()
    rows = (
        await db.execute(
            select(ServiceContainer.status, func.count())
            .where(ServiceContainer.service_id == world.service.id)
            .group_by(ServiceContainer.status)
        )
    ).all()
    assert rows == [("running", 1)]  # no 'replaced' row, no row for a hook sandbox


@pytest.mark.asyncio
async def test_a_failing_hook_still_removes_its_sandbox(db, runner, audit):
    world = await _world(db, runner)
    runner.call_handler = lambda request: failure_response("boom")
    with pytest.raises(Exception):  # noqa: B017, PT011 - any failure is a retry
        await service_forget.call_hook(world.service.id, uuid.uuid4())
    assert runner.sandbox_ids == [] and len(runner.removed) == 1


# --- what the admin sees ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_service_response_reports_the_hook_and_the_failing_jobs(db, runner, audit):
    world = await _world(db, runner)
    plain = await _world(db, runner, hooks=[])
    assert (await services_svc.get_service(world.service.id)).forget_user_hook is True
    assert (await services_svc.get_service(plain.service.id)).forget_user_hook is False

    for _ in range(3):
        await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    got = await services_svc.get_service(world.service.id)
    assert (got.pending_forget_jobs, got.forget_user_last_error) == (0, None)  # none has failed yet

    hook = Recorder()
    hook.fail = RuntimeError("boom")
    clock = [datetime.now(UTC)]
    for _ in range(SERVICE_FORGET_SURFACE_AFTER_ATTEMPTS):
        # One job per service per pass: three passes take the three jobs of one service.
        taken = [await service_forget.run_due(hook=hook, now=lambda: clock[0]) for _ in range(4)]
        assert taken == [1, 1, 1, 0]
        clock[0] += timedelta(hours=2)
    got = await services_svc.get_service(world.service.id)
    assert (got.pending_forget_jobs, got.forget_user_last_error) == (3, "boom")
    listed = {s.id: s for s in await services_svc.list_services()}
    assert listed[world.service.id].pending_forget_jobs == 3
    assert listed[plain.service.id].pending_forget_jobs == 0


# --- the review's fixes: storage off, parked jobs, one job per service, the volume's runner -----


@pytest.mark.asyncio
async def test_a_job_is_written_while_storage_is_off_if_the_volume_exists_and_runs_once_it_is_on(
    db, runner, audit
):
    world = await _world(db, runner, storage_enabled=False)
    service = await db.get(Service, world.service.id)
    service.storage_volume_exists = True  # kept when storage was turned off
    await db.flush()
    gone = await make_user(db)
    await admin_users.delete_user(await _admin(db), gone.id)
    assert len(await _jobs(db, world.service.id)) == 1

    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 0  # parked while off

    service.storage_enabled = True
    await db.flush()
    assert await service_forget.run_due(hook=hook) == 1
    assert hook.calls == [(world.service.id, gone.id)]
    assert not await _jobs(db, world.service.id)


@pytest.mark.asyncio
async def test_a_service_with_no_volume_and_storage_off_still_gets_a_parked_job(db, runner, audit):
    world = await _world(db, runner, storage_enabled=False)
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    assert len(await _jobs(db, world.service.id)) == 1
    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 0 and not hook.calls


@pytest.mark.asyncio
async def test_jobs_of_a_version_without_the_hook_are_parked_shown_and_run_after_a_new_one(
    db, runner, audit
):
    world = await _world(db, runner)
    for _ in range(2):
        await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    service = await db.get(Service, world.service.id)
    saved = service.published_revision_id
    service.published_revision_id = None  # unpublished / a version without the hook
    await db.flush()

    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 0 and not hook.calls
    jobs = await _jobs(db, world.service.id)
    assert len(jobs) == 2 and all(j.attempts == 0 for j in jobs)  # parked, not retried or dropped
    got = await services_svc.get_service(world.service.id)
    assert got.forget_jobs_without_hook == 2 and got.pending_forget_jobs == 0

    service.published_revision_id = saved  # a version with the hook is published again
    await db.flush()
    assert await service_forget.run_due(hook=hook) == 1
    assert await service_forget.run_due(hook=hook) == 1
    assert (await services_svc.get_service(world.service.id)).forget_jobs_without_hook == 0
    assert not await _jobs(db, world.service.id)


@pytest.mark.asyncio
async def test_a_pass_takes_one_job_per_service_and_services_run_in_parallel(db, runner, audit):
    first = await _world(db, runner)
    second = await _world(db, runner)
    for _ in range(3):
        await admin_users.delete_user(await _admin(db), (await make_user(db)).id)

    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 2  # one per service
    assert sorted(s for s, _ in hook.calls) == sorted([first.service.id, second.service.id])
    assert len(await _jobs(db, first.service.id)) == 2
    assert await service_forget.run_due(hook=hook) == 2
    assert await service_forget.run_due(hook=hook) == 2
    assert await service_forget.run_due(hook=hook) == 0


@pytest.mark.asyncio
async def test_a_job_fails_instead_of_succeeding_when_the_volume_is_on_another_runner(
    db, runner, audit
):
    world = await _world(db, runner)
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    service = await db.get(Service, world.service.id)
    # The data was last seen on a runner that is not the service's effective one.
    from backend.schemas.sandbox_runners import SandboxRunnerCreate
    from backend.services import sandbox_runners

    elsewhere = await sandbox_runners.create_runner(
        await _admin(db),
        SandboxRunnerCreate(display_name="Elsewhere", base_url="http://localhost:8101"),
    )
    other_runner = elsewhere.id
    service.storage_volume_runner_id = other_runner
    await db.flush()

    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 1
    assert not hook.calls  # never run on the wrong runner
    (job,) = await _jobs(db, world.service.id)
    assert job.attempts == 1 and "another runner" in (job.last_error or "")


@pytest.mark.asyncio
async def test_one_jobs_bookkeeping_failure_does_not_abort_the_pass(db, runner, audit, monkeypatch):
    first = await _world(db, runner)
    second = await _world(db, runner)
    await admin_users.delete_user(await _admin(db), (await make_user(db)).id)
    real = service_forget._succeeded

    async def flaky(job_id, service_id, user_id, attempts):
        if service_id == first.service.id:
            raise RuntimeError("database went away")
        await real(job_id, service_id, user_id, attempts)

    monkeypatch.setattr(service_forget, "_succeeded", flaky)
    hook = Recorder()
    assert await service_forget.run_due(hook=hook) == 2  # no exception out of the pass
    assert not await _jobs(db, second.service.id)  # the other service's job was settled
    assert len(await _jobs(db, first.service.id)) == 1  # kept, retried after its lease
