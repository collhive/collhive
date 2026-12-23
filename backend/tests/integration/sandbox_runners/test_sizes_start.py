"""A sandbox starts with the size of the runner it starts on: the request
carries the effective CPUs, memory and work space, the session records them, a live session keeps
its size when the runner's default changes, a service container follows the effective CPUs and is
replaced when they change, and a start the runner can no longer give is refused rather than
started smaller. The database, services, dispatch and orchestrator are real; the runner is a
fake."""

from __future__ import annotations

import pytest
import pytest_asyncio
from backend import orchestrator
from backend.db.models.services import ServiceContainer
from backend.environments.context import SessionOwner
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.schemas.sandbox_runners import SandboxRunnerPatch
from backend.schemas.tool_services import ServicePatch
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_runners
from backend.services import tool_services as services_svc
from backend.tests.fixtures.environment_sessions import make_conversation
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.fixtures.service_calls import ServiceRunner, drive, make_service_world
from backend.tests.integration.sandbox_runners.test_routing import (
    _admin,
    _build_all,
    _caller,
    _sessions,
)
from backend.tests.integration.test_user_personas_service import make_user
from pydantic_ai import ModelRetry
from sqlalchemy import select, text

pytestmark = pytest.mark.asyncio


async def _env(db, name, **sizes):
    return await environments_svc.create_execution_environment(
        await _admin(db),
        ExecutionEnvironmentCreate(
            display_name=name, packages=["python3"], exec_tool_enabled=True, **sizes
        ),
    )


BIG = {"max_cpus": 8, "max_memory_mib": 16384, "max_work_mib": 4096}


@pytest_asyncio.fixture
async def big(db):
    """One runner (the default), 2 CPUs / 4 GiB by default, up to 8 CPUs / 16 GiB."""
    fake = ServiceRunner()
    with RunnerWorld(db) as world:
        row = await world.add(
            "Big box", fake, default_cpus=2, default_memory_mib=4096, default_work_mib=1024, **BIG
        )
        yield world, fake, row


async def test_a_session_starts_with_the_size_the_environment_asks_for_and_records_it(db, big):
    world, runner, row = big
    env = await _env(db, "Render env")
    admin = await _admin(db)
    await environments_svc.update_execution_environment(
        admin, env.id, ExecutionEnvironmentPatch(cpus=4, memory_mib=8192, work_mib=2048)
    )
    await _build_all()
    await (await _caller(db, env)).exec()

    (request,) = runner.created
    assert (request.cpus, request.memory_mib, request.work_mib) == (4, 8192, 2048)
    (session,) = await _sessions(db, env.id)
    assert (session.cpus, session.memory_mib, session.work_mib) == (4, 8192, 2048)


async def test_an_environment_that_asks_for_nothing_gets_the_runners_default_field_by_field(
    db, big
):
    world, runner, row = big
    env = await _env(db, "Plain")
    other = await _env(db, "Memory only", memory_mib=6000)
    await _build_all()
    await (await _caller(db, env)).exec()
    await (await _caller(db, other)).exec()

    plain, memory_only = runner.created
    assert (plain.cpus, plain.memory_mib, plain.work_mib) == (2, 4096, 1024)
    assert (memory_only.cpus, memory_only.memory_mib, memory_only.work_mib) == (2, 6000, 1024)
    (session,) = await _sessions(db, env.id)
    assert (session.cpus, session.memory_mib, session.work_mib) == (2, 4096, 1024)


async def test_a_live_session_keeps_its_size_when_the_default_changes_and_a_new_one_gets_it(
    db, big
):
    world, runner, row = big
    env = await _env(db, "Follower")
    await _build_all()
    first = await _caller(db, env)
    await first.exec()
    (before,) = await _sessions(db, env.id)
    assert (before.cpus, before.memory_mib) == (2, 4096)

    await sandbox_runners.update_runner(
        await _admin(db), row.id, SandboxRunnerPatch(default_cpus=6, default_memory_mib=12288)
    )
    await first.exec("echo again")  # the same owner: the live session, at its size
    sessions = await _sessions(db, env.id)
    assert len(sessions) == 1 and len(runner.created) == 1
    await db.refresh(sessions[0])
    assert (sessions[0].cpus, sessions[0].memory_mib) == (2, 4096)

    await (await _caller(db, env)).exec()  # a new owner: a new session, at the new default
    newest = max(await _sessions(db, env.id), key=lambda s: s.started_at)
    assert (newest.cpus, newest.memory_mib) == (6, 12288)
    assert (runner.created[1].cpus, runner.created[1].memory_mib) == (6, 12288)


async def test_a_session_is_not_started_smaller_when_the_runner_was_lowered_after_the_save(db, big):
    world, runner, row = big
    env = await _env(db, "Render env", cpus=8)
    await _build_all()
    # The maximum is lowered behind the service layer's back (the API refuses it).
    await db.execute(
        text("UPDATE sandbox_runners SET max_cpus = 4, default_cpus = 2 WHERE id = :i"),
        {"i": row.id},
    )
    caller = await _caller(db, env)
    with pytest.raises(ModelRetry) as refused:
        await caller.exec()
    message = str(refused.value)
    assert (
        "«Render env» asks for 8 CPUs; "
        "the «Big box» sandbox runner allows at most 4 CPUs per sandbox." in message
    )
    assert "Render env" in message and "cannot start" in message
    # The employee is told to ask an administrator, once: no admin advice in their chat.
    assert "Raise the runner's maximum" not in message
    assert "choose a larger runner" not in message
    assert runner.created == [] and await _sessions(db, env.id) == []


async def test_the_environment_test_run_starts_with_the_size_a_session_would(db, big):
    from backend.services import environment_tests

    world, runner, row = big
    env = await _env(db, "Tested", cpus=3, memory_mib=5000)
    await _build_all()
    await environment_tests.request_test(await _admin(db), env.id)
    while await orchestrator.run_once():
        pass
    assert any((r.cpus, r.memory_mib) == (3, 5000) for r in runner.created), runner.created


async def test_the_environment_test_run_is_refused_not_started_smaller_when_the_runner_shrank(
    db, big
):
    from backend.services import environment_tests

    world, runner, row = big
    env = await _env(db, "Render env", cpus=8)
    await _build_all()
    await db.execute(
        text("UPDATE sandbox_runners SET max_cpus = 4, default_cpus = 2 WHERE id = :i"),
        {"i": row.id},
    )
    requested = await environment_tests.request_test(await _admin(db), env.id)
    while await orchestrator.run_once():
        pass
    result = await environment_tests.get_test(env.id, requested.id)
    assert result.status == "failed"
    assert (
        "«Render env» asks for 8 CPUs; "
        "the «Big box» sandbox runner allows at most 4 CPUs per sandbox." in (result.error or "")
    )
    # The admin's test run says where to raise the maximum.
    assert "Raise the runner's maximum in System → Sandbox runners" in (result.error or "")
    assert runner.created == []


async def test_the_test_run_sizes_and_starts_on_the_one_runner_it_was_claimed_for(db):
    # The default moves between the claim and the start: the size is the claimed runner's, the
    # sandbox starts there, never the size of one runner on another.
    from backend.services import environment_tests

    alpha_fake, beta_fake = ServiceRunner(), ServiceRunner()
    with RunnerWorld(db) as world:
        alpha = await world.add("Alpha", alpha_fake, default_cpus=2, max_cpus=4)
        await world.add("Beta", beta_fake, default_cpus=4, max_cpus=4)
        env = await _env(db, "Follower")
        await _build_all()
        await environment_tests.request_test(await _admin(db), env.id)
        claimed = await environment_tests.claim_next_test()
        assert claimed is not None and claimed.runner_id == alpha.id
        await sandbox_runners.set_default(await _admin(db), world.id_of("Beta"))
        await orchestrator.run_test(claimed)
    assert beta_fake.created == []
    assert [r.cpus for r in alpha_fake.created] == [2]


async def test_a_reservation_records_the_runner_its_size_was_resolved_on(db, big, monkeypatch):
    # The runner is resolved once: were it resolved twice and the default moved in between, the
    # row would carry one runner's size and another runner's id.
    from backend.services import environment_sessions

    world, runner, row = big
    other = await world.add("Other", ServiceRunner(), default_cpus=5, max_cpus=8)
    env = await _env(db, "Follower")
    real = sandbox_runners.effective_runner_id
    answers = [row.id, other.id, other.id, other.id]

    async def moving(db_, record_runner_id):
        await real(db_, record_runner_id)
        return answers.pop(0)

    monkeypatch.setattr(sandbox_runners, "effective_runner_id", moving)
    user = await make_user(db)
    reserved = await environment_sessions.reserve(
        env.id,
        SessionOwner(conversation_id=(await make_conversation(db, user.id)).id),
        user_id=user.id,
        definition_hash="h",
    )
    assert reserved.kind == "created", reserved
    assert (reserved.row.runner_id, reserved.row.cpus) == (row.id, 2)


# --- services --------------------------------------------------------------------------------


async def test_a_service_container_is_created_with_its_cpus_or_the_runners_default(db, big):
    world, runner, row = big
    svc = await make_service_world(db, runner, cpus=4)
    plain = await make_service_world(db, runner)
    await drive(svc, db, {"q": "x"})
    await drive(plain, db, {"q": "x"})
    asked, followed = runner.created
    assert asked.service.cpus == 4 and followed.service.cpus == 2  # the runner's default
    # An environment-style size is never set on a service's request.
    assert asked.cpus == 1 and followed.cpus == 1


async def test_changing_the_effective_cpus_replaces_the_warm_container_on_the_next_call(db, big):
    world, runner, row = big
    svc = await make_service_world(db, runner)  # follows the default: 2 CPUs
    await drive(svc, db, {"q": "x"})
    await drive(svc, db, {"q": "y"})
    assert len(runner.created) == 1  # the warm container is reused

    await sandbox_runners.update_runner(
        await _admin(db), row.id, SandboxRunnerPatch(default_cpus=3)
    )
    await drive(svc, db, {"q": "z"})

    assert len(runner.created) == 2 and runner.created[1].service.cpus == 3
    containers = (await db.execute(select(ServiceContainer))).scalars().all()
    by_status = sorted(c.status for c in containers)
    assert by_status == ["ended", "running"]
    assert next(c for c in containers if c.status == "ended").ended_reason == "replaced"


async def test_saving_the_services_cpus_replaces_the_warm_container_too(db, big):
    world, runner, row = big
    svc = await make_service_world(db, runner, cpus=2)
    await drive(svc, db, {"q": "x"})
    await services_svc.update_service(await _admin(db), svc.service.id, ServicePatch(cpus=5))
    await drive(svc, db, {"q": "y"})
    assert [r.service.cpus for r in runner.created] == [2, 5]


async def test_a_service_call_is_refused_not_run_smaller_when_the_runner_was_lowered(db, big):
    world, runner, row = big
    svc = await make_service_world(db, runner, cpus=8)
    await db.execute(
        text("UPDATE sandbox_runners SET max_cpus = 4, default_cpus = 2 WHERE id = :i"),
        {"i": row.id},
    )
    with pytest.raises(ModelRetry) as refused:
        await drive(svc, db, {"q": "x"})
    assert "asks for 8 CPUs" in str(refused.value) and "«Big box»" in str(refused.value)
    assert "Raise the runner's maximum" not in str(refused.value)
    assert runner.created == []


async def test_a_service_whose_memory_the_runner_can_no_longer_give_is_refused(db, big):
    world, runner, row = big
    svc = await make_service_world(db, runner, memory_mib=8192)
    await db.execute(
        text(
            "UPDATE sandbox_runners SET max_memory_mib = 4096, default_memory_mib = 4096 "
            "WHERE id = :i"
        ),
        {"i": row.id},
    )
    with pytest.raises(ModelRetry, match="asks for 8 GiB of memory"):
        await drive(svc, db, {"q": "x"})
    assert runner.created == []


async def test_an_environment_and_a_service_at_todays_size_send_no_size_at_all(db, big):
    from backend.sandbox_runner.client import _create_body

    world, runner, row = big
    await sandbox_runners.update_runner(
        await _admin(db),
        row.id,
        SandboxRunnerPatch(default_cpus=1, default_memory_mib=2048, default_work_mib=1024),
    )
    env = await _env(db, "Plain")
    svc = await make_service_world(db, runner)
    await _build_all()
    await (await _caller(db, env)).exec()
    await drive(svc, db, {"q": "x"})
    for request in runner.created:
        body = _create_body(request)
        assert not {"cpus", "memory_mib", "work_mib"} & body.keys()
        assert "cpus" not in (body.get("service") or {})
