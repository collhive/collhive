"""What CollHive does when a service's daemon runs out of restarts in the runner: the container
is replaced ONCE, and a daemon that runs out again in the fresh one is `failed` for the service
(calls run without it, no more containers are replaced for it); `failed` clears after the
cool-down, on a new revision or on `reset_daemon_failures`. The database, the services and the
dispatch are real; the runner is the in-memory `ServiceRunner`, scripted to say what the real one
says (`daemon_not_ready` with state `exhausted`, or a response listing the daemons' states)."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from pydantic_ai import ModelRetry
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    ServiceContainerEndReason,
)
from backend.db.models.services import Service, ServiceContainer
from backend.sandbox_runner.client import SandboxDaemonNotReadyClientError
from backend.sandbox_runner.schemas import CallRequest, CallResponse, DaemonBrief
from backend.services import service_daemon_state
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    make_service_world,
    ok_response,
    use_service_runner,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
DAEMONS = [
    {"name": "web", "command": ["run.sh"], "ready": {"port": 8888}},
    {"name": "idx", "command": ["idx.sh"]},
]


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
def _no_admin_audit_writes():
    with patch("backend.services.tool_services.write_admin_action"):
        yield


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def _not_ready(name: str = "web", state: str = "exhausted"):
    return SandboxDaemonNotReadyClientError(
        f"daemon {name} not ready: it keeps exiting",
        daemon=name,
        state=state,
        log_tail="boom: cannot bind\n",
        states={name: state},
    )


def _says(states: dict[str, str]) -> CallResponse:
    return ok_response({"done": True}).model_copy(
        update={"daemons": [DaemonBrief(name=n, state=s) for n, s in states.items()]}
    )


async def _containers(db: AsyncSession, service_id: uuid.UUID) -> list[ServiceContainer]:
    return list(
        (
            await db.execute(
                select(ServiceContainer)
                .where(ServiceContainer.service_id == service_id)
                .order_by(ServiceContainer.started_at, ServiceContainer.id)
            )
        )
        .scalars()
        .all()
    )


async def _state(db: AsyncSession, service_id: uuid.UUID):
    await db.commit()
    return (
        await db.execute(select(Service.daemon_state).where(Service.id == service_id))
    ).scalar_one()


# --- the rule itself -------------------------------------------------------------------------

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
REV = uuid.uuid4()


def test_the_first_exhaustion_replaces_the_container_and_remembers_it():
    action, entry = service_daemon_state.decide(
        None, container_started_at=NOW - timedelta(hours=3), now=NOW
    )
    assert action == "replace"
    assert entry == {
        "replaced_at": NOW.isoformat(),
        "failed_at": None,
    }


def test_exhausting_again_in_the_fresh_container_marks_it_failed_and_a_third_time_stays_failed():
    _action, entry = service_daemon_state.decide(
        None, container_started_at=NOW - timedelta(hours=3), now=NOW
    )
    later = NOW + timedelta(minutes=2)
    fresh_started = NOW + timedelta(seconds=5)  # the container the replacement made
    action, failed = service_daemon_state.decide(
        entry, container_started_at=fresh_started, now=later
    )
    assert action == "failed" and failed["failed_at"] == later.isoformat()
    again, kept = service_daemon_state.decide(failed, container_started_at=fresh_started, now=later)
    assert again == "already_failed" and kept == failed


def test_the_old_container_reporting_again_does_not_count_as_the_fresh_one():
    _action, entry = service_daemon_state.decide(
        None, container_started_at=NOW - timedelta(hours=3), now=NOW
    )
    action, _kept = service_daemon_state.decide(
        entry,
        container_started_at=NOW - timedelta(hours=3),  # the one already replaced
        now=NOW + timedelta(seconds=1),
    )
    assert action == "replace"


def test_failed_clears_after_the_cooldown_and_for_a_new_revision():
    failed = {
        "replaced_at": NOW.isoformat(),
        "failed_at": NOW.isoformat(),
    }
    state = {str(REV): {"web": failed}}
    inside = NOW + timedelta(seconds=SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS - 1)
    after = NOW + timedelta(seconds=SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS)
    assert service_daemon_state.failed_in(state, REV, inside) == {"web"}
    assert service_daemon_state.failed_in(state, REV, after) == frozenset()
    assert service_daemon_state.failed_in(state, uuid.uuid4(), inside) == frozenset()
    assert service_daemon_state.failed_in(None, REV, inside) == frozenset()
    # After the cool-down it starts over: a new exhaustion is a first one again.
    action, _ = service_daemon_state.decide(failed, container_started_at=after, now=after)
    assert action == "replace"


def test_a_replacement_long_ago_does_not_count():
    entry = {"replaced_at": NOW.isoformat(), "failed_at": None}
    old = NOW + timedelta(seconds=SERVICE_DAEMON_FAILED_COOLDOWN_SECONDS + 60)
    assert service_daemon_state.decide(entry, container_started_at=old, now=old)[0] == "replace"


def test_a_stale_report_from_the_replaced_container_does_not_move_the_replacement():
    """A at t+100 replaces; the fresh container starts at t+101; a call that still held the OLD
    container reports it exhausted at t+105 (it must not move `replaced_at`, or the fresh
    container would be replaced again instead of failed); the fresh one exhausts at t+200."""
    t = NOW
    old = t - timedelta(hours=3)
    action, entry = service_daemon_state.decide(
        None, container_started_at=old, now=t + timedelta(seconds=100)
    )
    assert action == "replace"
    fresh = t + timedelta(seconds=101)
    stale, kept = service_daemon_state.decide(
        entry, container_started_at=old, now=t + timedelta(seconds=105)
    )
    assert stale == "replace" and kept == entry, "the stored entry stays as it was"
    final, failed = service_daemon_state.decide(
        kept, container_started_at=fresh, now=t + timedelta(seconds=200)
    )
    assert final == "failed" and failed["failed_at"] == (t + timedelta(seconds=200)).isoformat()
    assert failed["replaced_at"] == entry["replaced_at"]


def test_a_container_started_exactly_at_the_replacement_is_the_fresh_one():
    entry = {"replaced_at": NOW.isoformat(), "failed_at": None}
    action, _ = service_daemon_state.decide(
        entry, container_started_at=NOW, now=NOW + timedelta(seconds=30)
    )
    assert action == "failed"


# --- through the dispatch --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_that_finds_a_daemon_exhausted_replaces_the_container_and_runs_in_a_fresh_one(
    db, runner
):
    world = await make_service_world(db, runner, daemons=DAEMONS)
    calls = {"n": 0}

    def handler(request: CallRequest) -> CallResponse:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _not_ready()
        return _says({"web": "ready", "idx": "ready"})

    runner.call_handler = handler
    result = await drive(world, db, {"q": "x"})
    assert result is not None
    rows = await _containers(db, world.service.id)
    assert [r.ended_reason for r in rows] == [ServiceContainerEndReason.REPLACED.value, None]
    assert len(runner.created) == 2 and len(runner.removed) == 1
    state = await _state(db, world.service.id)
    assert (
        state[str(world.revision.id)]["web"]["failed_at"] is None
        and state[str(world.revision.id)]["web"]["replaced_at"] is not None
    )


@pytest.mark.asyncio
async def test_a_second_exhaustion_in_the_fresh_container_gives_up_and_the_call_goes_on_without_it(
    db, runner
):
    world = await make_service_world(db, runner, daemons=DAEMONS)
    seen: list[list[str] | None] = []

    def handler(request: CallRequest) -> CallResponse:
        seen.append(request.skip_daemons)
        if not request.skip_daemons:
            raise _not_ready()
        return _says({"web": "exhausted", "idx": "ready"})

    runner.call_handler = handler
    await drive(world, db, {"q": "x"})
    # First container replaced; the fresh one exhausted again -> failed, and the SAME call is
    # retried there with the daemon skipped (no third container).
    assert seen == [None, None, ["web"]]
    assert len(runner.created) == 2
    rows = await _containers(db, world.service.id)
    assert [r.ended_reason for r in rows] == [ServiceContainerEndReason.REPLACED.value, None]
    state = await _state(db, world.service.id)
    assert state[str(world.revision.id)]["web"]["failed_at"] is not None

    # The next calls skip it from the start, in the same container, and it is never replaced again
    # even though the runner still reports it exhausted.
    seen.clear()
    await drive(world, db, {"q": "y"})
    await drive(world, db, {"q": "z"})
    assert seen == [["web"], ["web"]]
    assert len(runner.created) == 2 and len(await _containers(db, world.service.id)) == 2


@pytest.mark.asyncio
async def test_a_daemon_reported_exhausted_after_a_call_that_ran_replaces_the_container(db, runner):
    world = await make_service_world(db, runner, daemons=DAEMONS)
    runner.call_handler = lambda request: _says({"web": "exhausted", "idx": "ready"})
    await drive(world, db, {"q": "x"})  # the call itself succeeded
    rows = await _containers(db, world.service.id)
    assert rows[0].ended_reason == ServiceContainerEndReason.REPLACED.value
    assert len(runner.removed) == 1
    runner.call_handler = lambda request: _says({"web": "ready", "idx": "ready"})
    await drive(world, db, {"q": "y"})
    assert len(runner.created) == 2


@pytest.mark.asyncio
async def test_a_daemon_that_is_merely_slow_fails_the_call_and_replaces_nothing(db, runner):
    world = await make_service_world(db, runner, daemons=DAEMONS)

    def handler(request: CallRequest) -> CallResponse:
        raise _not_ready(state="starting")

    runner.call_handler = handler
    with pytest.raises(ModelRetry, match="daemon web not ready"):
        await drive(world, db, {"q": "x"})
    assert len(runner.created) == 1 and runner.removed == []
    assert await _state(db, world.service.id) is None


@pytest.mark.asyncio
async def test_a_service_without_daemons_reads_no_state_and_sends_no_skip_list(db, runner):
    world = await make_service_world(db, runner)
    await drive(world, db, {"q": "x"})
    assert [r.skip_daemons for _sandbox, r in runner.requests] == [None]
    assert await _state(db, world.service.id) is None


@pytest.mark.asyncio
async def test_an_admin_restart_forgets_what_was_given_up_on(db, runner):
    world = await make_service_world(db, runner, daemons=DAEMONS)
    runner.call_handler = lambda request: (_ for _ in ()).throw(_not_ready())
    runner.call_handler = None
    revision = world.revision.id
    await service_daemon_state.record_exhausted(
        world.service.id, revision, ["web"], container_started_at=NOW - timedelta(days=1), now=NOW
    )
    await service_daemon_state.record_exhausted(
        world.service.id,
        revision,
        ["web"],
        container_started_at=NOW + timedelta(seconds=1),
        now=NOW + timedelta(seconds=30),
    )
    assert await service_daemon_state.failed_daemons(
        world.service.id, revision, NOW + timedelta(minutes=1)
    ) == {"web"}
    await service_daemon_state.reset_daemon_failures(world.service.id)
    assert (
        await service_daemon_state.failed_daemons(
            world.service.id, revision, NOW + timedelta(minutes=1)
        )
        == frozenset()
    )
    assert await _state(db, world.service.id) is None


@pytest.mark.asyncio
async def test_exhaustion_is_decided_once_for_every_daemon_reported_together(db, runner):
    world = await make_service_world(db, runner, daemons=DAEMONS)
    revision = world.revision.id
    outcome = await service_daemon_state.record_exhausted(
        world.service.id, revision, ["web", "idx"], container_started_at=NOW, now=NOW
    )
    assert outcome.replace and outcome.failed == frozenset()
    outcome = await service_daemon_state.record_exhausted(
        world.service.id,
        revision,
        ["web", "idx"],
        container_started_at=NOW + timedelta(seconds=1),
        now=NOW + timedelta(seconds=5),
    )
    assert not outcome.replace and outcome.failed == {"web", "idx"}
    # The write is one row update: the state is the same JSON a restart of the process reads.
    row = (await db.execute(text("SELECT daemon_state FROM services"))).first()
    assert row is not None


@pytest.mark.asyncio
async def test_a_container_replaced_again_on_the_retry_ends_in_a_clear_error_not_a_loop(db, runner):
    """The first refusal replaces the container and the call runs again in the fresh one; if that
    one is replaced too, the call fails with the daemon's own message (never retried a third
    time, never an assertion)."""
    from backend.environments import service_dispatch

    world = await make_service_world(db, runner, daemons=DAEMONS)
    calls = {"n": 0}

    def handler(request: CallRequest) -> CallResponse:
        calls["n"] += 1
        raise _not_ready()

    runner.call_handler = handler

    async def always_replaced(info, row, names, skip):
        return True

    with patch.object(service_dispatch, "_daemons_ran_out", always_replaced):
        with pytest.raises(ModelRetry, match="daemon web not ready"):
            await drive(world, db, {"q": "x"})
    assert calls["n"] == 2


# --- the daemons ride with the revision --------------------------------------------------------


@pytest.mark.asyncio
async def test_given_up_daemons_are_per_revision_a_draft_edit_keeps_them_a_publish_clears_them(
    db, runner
):
    from backend.schemas.tool_services import ServicePatch
    from backend.services import tool_services as svc
    from backend.tests.fixtures.service_calls import SEARCH_TOOL, finish_revision

    world = await make_service_world(db, runner, daemons=DAEMONS)
    revision = world.revision.id
    for when in (NOW, NOW + timedelta(seconds=30)):
        await service_daemon_state.record_exhausted(
            world.service.id,
            revision,
            ["web"],
            container_started_at=when - timedelta(seconds=5) if when == NOW else when,
            now=when,
        )
    later = NOW + timedelta(minutes=1)
    assert await service_daemon_state.failed_daemons(world.service.id, revision, later) == {"web"}
    # A draft edit of the daemons changes nothing for the revision employees call.
    fixed = [{**DAEMONS[0], "env": {"FIXED": "1"}}, DAEMONS[1]]
    await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(daemons=fixed),  # type: ignore[arg-type]
    )
    assert (await _state(db, world.service.id))[str(revision)]["web"]["failed_at"] is not None
    assert await service_daemon_state.failed_daemons(world.service.id, revision, later) == {"web"}
    # The revision carrying the fix, once published, has no failed daemon (the state names the
    # revision it was recorded for).
    newer = await finish_revision(
        db,
        world.service.id,
        source=world.revision.source,
        image_hash=world.revision.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        daemons=fixed,
    )
    await svc.publish_revision(world.admin, world.service.id, newer.id)
    assert (
        await service_daemon_state.failed_daemons(world.service.id, newer.id, later) == frozenset()
    )


# --- the daemons' memory is part of the size a runner must give ---------------------------------


async def _runner_with_max_memory(db: AsyncSession, memory_mib: int):
    from backend.db.models.environments import SandboxRunner

    runner = SandboxRunner(
        display_name=f"R {uuid.uuid4().hex[:6]}",
        base_url="http://runner.invalid:8100",
        max_memory_mib=memory_mib,
        default_memory_mib=min(memory_mib, 2048),
    )
    db.add(runner)
    await db.flush()
    return runner


@pytest.mark.asyncio
async def test_a_runner_too_small_for_the_daemons_memory_is_refused_at_start(db, runner):
    """Service memory 1024 fits a 2048 MiB runner; with the PUBLISHED revision's 2 x 768 it does
    not, and a draft's daemons never count for the container that is started."""
    from backend.services import service_containers as containers_svc
    from backend.tests.fixtures.service_calls import SEARCH_TOOL, finish_revision

    big = await _runner_with_max_memory(db, 8192)
    heavy = [{**DAEMONS[0], "memory_mib": 768}, {**DAEMONS[1], "memory_mib": 768}]
    world = await make_service_world(
        db, runner, daemons=heavy, runner_id=big.id, memory_mib=1024, max_concurrent_calls=1
    )
    assert (await containers_svc.load_call_info(world.service.id)).size_refusal is None
    big.max_memory_mib = 2048  # lowered behind the service's back (the SQL, not the service)
    await db.flush()
    info = await containers_svc.load_call_info(world.service.id)
    assert info.size_refusal is not None and "asks for 2.5 GiB of memory" in info.size_refusal
    # A revision without daemons, published, fits the same runner.
    plain = await finish_revision(
        db,
        world.service.id,
        source=world.revision.source,
        image_hash=world.revision.image_hash,
        tools=[SEARCH_TOOL],
        minutes=5,
        publish=True,
    )
    info = await containers_svc.load_call_info(world.service.id)
    assert info.revision_id == plain.id and info.size_refusal is None and info.daemons == ()


@pytest.mark.asyncio
async def test_a_draft_with_daemons_is_checked_against_the_runner_at_save_not_at_start(db, runner):
    from backend.schemas.tool_services import ServicePatch
    from backend.services import service_containers as containers_svc
    from backend.services import tool_services as svc
    from backend.services.errors import ValidationError

    small = await _runner_with_max_memory(db, 2048)
    world = await make_service_world(
        db, runner, runner_id=small.id, memory_mib=1024, max_concurrent_calls=1
    )
    heavy = [{**DAEMONS[0], "memory_mib": 768}, {**DAEMONS[1], "memory_mib": 768}]
    with pytest.raises(ValidationError):
        await svc.update_service(
            world.admin,
            world.service.id,
            ServicePatch(daemons=heavy),  # type: ignore[arg-type]
        )
    ok = [{**DAEMONS[0], "memory_mib": 256}]
    await svc.update_service(
        world.admin,
        world.service.id,
        ServicePatch(daemons=ok),  # type: ignore[arg-type]
    )
    # Nothing is published with them, so a container runs none of their memory.
    info = await containers_svc.load_call_info(world.service.id)
    assert info.daemons == () and info.size_refusal is None


@pytest.mark.asyncio
async def test_lowering_a_runner_below_what_a_service_and_its_daemons_need_is_refused(db, runner):
    from backend.environments.sandbox_size import RunnerSizes, SandboxSize
    from backend.services import sandbox_sizes

    big = await _runner_with_max_memory(db, 8192)
    heavy = [{**DAEMONS[0], "memory_mib": 768}, {**DAEMONS[1], "memory_mib": 768}]
    await make_service_world(
        db, runner, daemons=heavy, runner_id=big.id, memory_mib=1024, max_concurrent_calls=1
    )
    default = SandboxSize(1, 1024, 1024)
    # 2048 fits the service's own 1024 MiB, not the 2560 the container with its daemons needs.
    smaller = RunnerSizes("R", default, SandboxSize(4, 2048, 1024))
    found = await sandbox_sizes.runner_misfits(db, big, smaller, with_followers=False)
    assert [m.kind for m in found] == ["service"]
    roomy = RunnerSizes("R", default, SandboxSize(4, 2560, 1024))
    assert await sandbox_sizes.runner_misfits(db, big, roomy, with_followers=False) == []


@pytest.mark.asyncio
async def test_the_memory_a_new_runner_must_hold_counts_the_largest_services_daemons(db, runner):
    from backend.services import sandbox_runners

    plain = await sandbox_runners.largest_service_memory(db)
    heavy = [{**DAEMONS[0], "memory_mib": 4000}, {**DAEMONS[1], "memory_mib": 4000}]
    await make_service_world(db, runner, daemons=heavy, memory_mib=2048, max_concurrent_calls=1)
    assert await sandbox_runners.largest_service_memory(db) == max(plain, 2048 + 8000)


# --- the state is per revision ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_try_it_revision_running_out_does_not_move_the_published_revisions_entry(
    db, runner
):
    """P (published) replaces; D (a draft being tried) exhausts the same daemon name; P's fresh
    container exhausts again: P is `failed`, not replaced a second time."""
    world = await make_service_world(db, runner, daemons=DAEMONS)
    sid, p, d = world.service.id, world.revision.id, uuid.uuid4()
    record = service_daemon_state.record_exhausted
    first = await record(sid, p, ["web"], container_started_at=NOW - timedelta(hours=1), now=NOW)
    assert first.replace
    other = await record(
        sid,
        d,
        ["web"],
        # D's container started after P's replacement: were P's entry D's, this would be `failed`.
        container_started_at=NOW + timedelta(seconds=5),
        now=NOW + timedelta(seconds=10),
    )
    assert other.replace and other.failed == frozenset()
    again = await record(
        sid,
        p,
        ["web"],
        container_started_at=NOW + timedelta(seconds=1),  # P's fresh container
        now=NOW + timedelta(seconds=30),
    )
    assert not again.replace and again.failed == {"web"}
    later = NOW + timedelta(minutes=1)
    assert await service_daemon_state.failed_daemons(sid, p, later) == {"web"}
    assert await service_daemon_state.failed_daemons(sid, d, later) == frozenset()
    # And D going on to failed leaves P's entry as it was.
    await record(
        sid,
        d,
        ["web"],
        container_started_at=NOW + timedelta(seconds=20),
        now=NOW + timedelta(seconds=40),
    )
    assert await service_daemon_state.failed_daemons(sid, d, later) == {"web"}
    state = await _state(db, sid)
    assert set(state) == {str(p), str(d)}
    assert state[str(p)]["web"]["failed_at"] == (NOW + timedelta(seconds=30)).isoformat()


@pytest.mark.asyncio
async def test_a_write_drops_the_state_of_revisions_that_are_not_published_and_went_quiet(
    db, runner
):
    from backend.constants import SERVICE_DAEMON_STATE_KEEP_SECONDS

    world = await make_service_world(db, runner, daemons=DAEMONS)
    sid, p = world.service.id, world.revision.id
    old_draft, recent_draft = uuid.uuid4(), uuid.uuid4()
    record = service_daemon_state.record_exhausted
    long_ago = NOW - timedelta(seconds=SERVICE_DAEMON_STATE_KEEP_SECONDS + 60)
    await record(sid, old_draft, ["web"], container_started_at=long_ago, now=long_ago)
    await record(
        sid, p, ["web"], container_started_at=long_ago, now=long_ago + timedelta(seconds=1)
    )
    await record(
        sid,
        recent_draft,
        ["web"],
        container_started_at=NOW - timedelta(hours=1),
        now=NOW - timedelta(hours=1),
    )
    # The write at NOW: the old draft goes (its last event is older than the keep window), the
    # published one stays however old, the recent draft stays.
    await record(sid, uuid.uuid4(), ["idx"], container_started_at=NOW, now=NOW)
    state = await _state(db, sid)
    assert str(old_draft) not in state
    assert str(p) in state and str(recent_draft) in state
