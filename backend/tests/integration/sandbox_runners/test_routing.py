"""Routing through several sandbox runners: two runners in the fake runner
harness (``backend/tests/fixtures/runners.py::RunnerWorld``), each behind a real ``sandbox_runners``
row. The database, the services, the dispatch, the orchestrator and the resolution are real; only
the client at the end of each runner is a fake.

A session or call goes to the record's runner; later calls and every clean-up go to the runner
RECORDED on the live thing even after the record moved; the sweeps visit every runner (a disabled
one too); nothing ever falls back to another runner."""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from backend import orchestrator
from backend.db.constants import AdminActionType
from backend.db.models.environments import EnvironmentBuild, EnvironmentSession
from backend.db.models.services import ServiceContainer
from backend.environments import dispatch
from backend.environments.context import SessionOwner, session_owner
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.schemas.tool_services import ServicePatch
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_runners
from backend.services import tool_services as services_svc
from backend.tests.fixtures.environment_sessions import SessionRunner, make_conversation
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.fixtures.service_calls import ServiceRunner, drive, make_service_world
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_user_personas_service import make_user
from pydantic_ai import ModelRetry
from sqlalchemy import select, text

pytestmark = pytest.mark.asyncio


class Two:
    """Alpha (the default) and Beta, each with its own fake."""

    def __init__(self, world: RunnerWorld, a: SessionRunner, b: SessionRunner) -> None:
        self.world, self.a, self.b = world, a, b

    @property
    def alpha(self) -> uuid.UUID:
        return self.world.id_of("Alpha")

    @property
    def beta(self) -> uuid.UUID:
        return self.world.id_of("Beta")


@pytest_asyncio.fixture
async def two(db):
    a, b = ServiceRunner(), ServiceRunner()
    with RunnerWorld(db) as world:
        await world.add("Alpha", a)
        await world.add("Beta", b)
        yield Two(world, a, b)


async def _admin(db):
    return make_actor(await make_user(db, is_admin=True), is_admin=True)


async def _env(db, name, runner_id=None):
    created = await environments_svc.create_execution_environment(
        await _admin(db),
        ExecutionEnvironmentCreate(
            display_name=name, packages=["python3"], exec_tool_enabled=True, runner_id=runner_id
        ),
    )
    return created


async def _build_all():
    while await orchestrator.run_once():
        pass


class Caller:
    def __init__(self, db, env, user, conversation) -> None:
        self.db, self.env, self.user, self.conversation = db, env, user, conversation

    async def exec(self, command="true"):
        with session_owner(SessionOwner(conversation_id=self.conversation.id)):
            return await dispatch.dispatch_environment_tool(
                self.env.id,
                "exec",
                {"command": command},
                user_id=self.user.id,
                audit_event_id=uuid.uuid4(),
                seq_ref=[0],
            )


async def _caller(db, env):
    user = await make_user(db)
    return Caller(db, env, user, await make_conversation(db, user.id))


async def _sessions(db, env_id):
    return list(
        (
            await db.execute(
                select(EnvironmentSession).where(EnvironmentSession.environment_id == env_id)
            )
        )
        .scalars()
        .all()
    )


# --- environments ----------------------------------------------------------------------------


async def test_a_session_and_its_image_go_to_the_environments_runner(db, two):
    env = await _env(db, "On beta", two.beta)
    await _build_all()
    assert len(two.b.builds) == 1 and two.a.builds == []  # the image is built on Beta
    caller = await _caller(db, env)

    await caller.exec()

    assert len(two.b.created) == 1 and two.a.created == []
    (session,) = await _sessions(db, env.id)
    assert session.runner_id == two.beta and session.status == "running"
    assert two.b.execs and not two.a.execs


async def test_an_environment_with_no_runner_of_its_own_follows_the_default(db, two):
    env = await _env(db, "Follower")
    await _build_all()
    caller = await _caller(db, env)
    await caller.exec()
    assert len(two.a.created) == 1 and two.b.created == []
    (session,) = await _sessions(db, env.id)
    assert session.runner_id == two.alpha


async def test_changing_the_default_moves_the_followers_new_work_not_their_live_sessions(db, two):
    env = await _env(db, "Follower")
    await _build_all()
    caller = await _caller(db, env)
    await caller.exec()  # live on Alpha

    await sandbox_runners.set_default(await _admin(db), two.beta)
    await _build_all()  # the follower's image is built on the new default at once
    assert len(two.b.builds) == 1

    await caller.exec()  # the live session finishes where it started
    assert len(two.a.execs) == 2 and two.b.execs == []
    # A NEW owner's session starts on the new default.
    other = await _caller(db, env)
    await other.exec()
    assert len(two.b.created) == 1


async def test_a_later_call_goes_to_the_recorded_runner_even_after_the_record_moved(db, two):
    env = await _env(db, "Drifting", two.alpha)
    await _build_all()
    caller = await _caller(db, env)
    await caller.exec()
    sandbox = two.a.created and next(iter(two.a.sandboxes))
    # The record's choice changes behind the live session's back (no end, no clean-up).
    await db.execute(
        text("UPDATE execution_environments SET runner_id = :r WHERE id = :i"),
        {"r": two.beta, "i": env.id},
    )

    await caller.exec("echo hi")

    assert len(two.a.execs) == 2 and two.b.execs == [] and two.b.created == []
    assert sandbox in two.a.sandboxes


async def test_session_end_deletes_the_sandbox_on_the_recorded_runner(db, two):
    env = await _env(db, "Ending", two.alpha)
    await _build_all()
    caller = await _caller(db, env)
    await caller.exec()
    sandbox = next(iter(two.a.sandboxes))
    await db.execute(
        text("UPDATE execution_environments SET runner_id = :r WHERE id = :i"),
        {"r": two.beta, "i": env.id},
    )
    with session_owner(SessionOwner(conversation_id=caller.conversation.id)):
        await dispatch.dispatch_environment_tool(
            env.id,
            "session_end",
            {},
            user_id=caller.user.id,
            audit_event_id=uuid.uuid4(),
            seq_ref=[0],
        )
    assert two.a.removed == [sandbox] and two.b.removed == []


async def test_moving_an_environment_ends_its_sessions_on_the_old_runner_and_builds_on_the_new(
    db, two, audit
):
    env = await _env(db, "Mover", two.alpha)
    await _build_all()
    caller = await _caller(db, env)
    await caller.exec()
    sandbox = next(iter(two.a.sandboxes))
    admin = await _admin(db)

    moved = await environments_svc.update_execution_environment(
        admin, env.id, ExecutionEnvironmentPatch(runner_id=two.beta)
    )

    assert moved.runner_id == two.beta and moved.runner.display_name == "Beta"
    # Its live session on the old runner ended, and the old runner was asked to delete it.
    (session,) = await _sessions(db, env.id)
    assert session.status == "ended" and session.ended_reason == "admin_stopped"
    assert two.a.removed == [sandbox]
    # The build is queued on the new runner (not before: nothing built there yet).
    assert moved.image_status == "building"
    await _build_all()
    assert len(two.b.builds) == 1 and len(two.a.builds) == 1  # Alpha's was the first build
    assert (await environments_svc.get_execution_environment(env.id)).image_status == "ready"
    # The next call starts a fresh session on the new runner.
    await caller.exec()
    assert len(two.b.created) == 1
    changed = audit.of(AdminActionType.ENVIRONMENT_RUNNER_CHANGED)
    assert len(changed) == 1
    assert changed[0].environment_id == str(env.id)
    assert changed[0].__dict__["from"] == {"id": str(two.alpha), "name": "Alpha"}
    assert changed[0].to == {"id": str(two.beta), "name": "Beta"}
    assert changed[0].follows_default is False


async def test_the_runner_patch_rules(db, two, audit):
    env = await _env(db, "Rules", two.beta)
    admin = await _admin(db)
    # null = follow the default (an explicit value, not "unchanged"); Beta -> default Alpha moves it
    back = await environments_svc.update_execution_environment(
        admin, env.id, ExecutionEnvironmentPatch(runner_id=None)
    )
    assert back.runner_id is None and back.runner.display_name == "Alpha"
    assert len(audit.of(AdminActionType.ENVIRONMENT_RUNNER_CHANGED)) == 1
    # Sending the same choice again changes nothing and audits nothing.
    await environments_svc.update_execution_environment(
        admin, env.id, ExecutionEnvironmentPatch(runner_id=None)
    )
    assert len(audit.of(AdminActionType.ENVIRONMENT_RUNNER_CHANGED)) == 1
    # A patch without the field leaves the runner alone.
    await environments_svc.update_execution_environment(
        admin, env.id, ExecutionEnvironmentPatch(enabled=True)
    )
    assert len(audit.of(AdminActionType.ENVIRONMENT_RUNNER_CHANGED)) == 1
    # An unknown or a disabled runner is a 422.
    from backend.services.errors import ValidationError

    with pytest.raises(ValidationError) as unknown:
        await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(runner_id=uuid.uuid4())
        )
    assert unknown.value.detail["code"] == "runner_not_found"
    await db.execute(
        text("UPDATE sandbox_runners SET enabled = false WHERE id = :i"), {"i": two.beta}
    )
    with pytest.raises(ValidationError) as disabled:
        await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(runner_id=two.beta)
        )
    assert disabled.value.detail["code"] == "runner_disabled"


# --- fail closed -----------------------------------------------------------------------------


async def test_a_runner_that_is_down_fails_the_call_naming_it_and_never_falls_back(db, two):
    env = await _env(db, "Down", two.beta)
    await _build_all()
    caller = await _caller(db, env)
    two.world.down("Beta")
    two.a.calls.clear()

    with pytest.raises(ModelRetry) as exc:
        await caller.exec()

    assert "The Beta runner" in str(exc.value) and "not reachable" in str(exc.value)
    assert two.a.calls == [] and two.a.created == []  # Alpha was never asked
    two.world.up("Beta")
    await caller.exec()  # and it works again once Beta is back
    assert len(two.b.created) == 1


async def test_the_failure_says_when_the_last_check_failed(db, two):
    env = await _env(db, "Noted", two.beta)
    await _build_all()
    await db.execute(
        text(
            "UPDATE sandbox_runners SET check_ok = false, check_error = 'connection refused', "
            "checked_at = now() - interval '2 minutes' WHERE id = :i"
        ),
        {"i": two.beta},
    )
    two.world.down("Beta")
    caller = await _caller(db, env)
    with pytest.raises(ModelRetry) as exc:
        await caller.exec()
    assert "(last checked 2 minutes ago: connection refused)" in str(exc.value)


async def test_a_disabled_runner_fails_the_call_naming_it_and_never_falls_back(db, two):
    env = await _env(db, "Off", two.beta)
    await _build_all()
    caller = await _caller(db, env)
    await db.execute(
        text("UPDATE sandbox_runners SET enabled = false WHERE id = :i"), {"i": two.beta}
    )
    with pytest.raises(ModelRetry) as exc:
        await caller.exec()
    assert "The Beta runner is disabled" in str(exc.value)
    assert two.a.calls == [] and two.b.calls == []


async def test_nothing_configured_still_says_not_available(db):
    env = await _env(db, "Nowhere")
    caller = await _caller(db, env)
    from backend.constants import ENVIRONMENTS_UNAVAILABLE_MESSAGE

    with pytest.raises(ModelRetry) as exc:
        await caller.exec()
    assert str(exc.value) == ENVIRONMENTS_UNAVAILABLE_MESSAGE


# --- the sweeps ------------------------------------------------------------------------------


async def test_the_session_reconcile_judges_each_session_by_its_own_runner(db, two):
    env_a = await _env(db, "On alpha", two.alpha)
    env_b = await _env(db, "On beta", two.beta)
    await _build_all()
    ca, cb = await _caller(db, env_a), await _caller(db, env_b)
    await ca.exec()
    await cb.exec()
    two.a.kill(next(iter(two.a.sandboxes)))  # Alpha lost its sandbox; Beta's is fine

    report = await orchestrator.reconcile_sessions()

    assert len(report.missing) == 1
    (a_session,) = await _sessions(db, env_a.id)
    (b_session,) = await _sessions(db, env_b.id)
    assert a_session.status == "ended" and a_session.ended_reason in ("gone", "idle", "lifetime")
    assert b_session.status == "running"


async def test_an_orphan_is_deleted_on_the_runner_that_holds_it(db, two):
    from backend.services import environment_sessions as sessions

    install = await sessions.install_id()
    orphan = two.b.add_orphan(sessions.sandbox_label(install, str(uuid.uuid4())))
    report = await orchestrator.reconcile_sessions()
    assert report.orphans_deleted == [orphan]
    assert two.b.removed == [orphan] and two.a.removed == []


async def test_a_disabled_runner_still_gets_its_sweep(db, two):
    from backend.services import environment_sessions as sessions

    install = await sessions.install_id()
    orphan = two.b.add_orphan(sessions.sandbox_label(install, str(uuid.uuid4())))
    await db.execute(
        text("UPDATE sandbox_runners SET enabled = false WHERE id = :i"), {"i": two.beta}
    )

    await orchestrator.reconcile_sessions()

    assert two.b.removed == [orphan]


async def test_one_runner_down_does_not_stop_the_others_sweep(db, two):
    from backend.services import environment_sessions as sessions

    install = await sessions.install_id()
    orphan = two.a.add_orphan(sessions.sandbox_label(install, str(uuid.uuid4())))
    two.world.down("Beta")
    with pytest.raises(Exception, match="Beta runner"):
        await (
            orchestrator.reconcile_sessions()
        )  # the failure is raised AFTER every runner was visited
    assert two.a.removed == [orphan]


async def test_the_image_reconcile_marks_only_that_runners_builds(db, two):
    env_a = await _env(db, "Img alpha", two.alpha)
    env_b = await _env(db, "Img beta", two.beta)
    await _build_all()
    two.b.builds.clear()  # Beta's daemon no longer lists its image; Alpha's still does

    gone = await orchestrator.reconcile_images()

    assert len(gone) == 1
    assert (await environments_svc.get_execution_environment(env_a.id)).image_status == "ready"
    assert (await environments_svc.get_execution_environment(env_b.id)).image_status != "ready"


# --- services --------------------------------------------------------------------------------


async def test_a_service_call_goes_to_the_services_runner_and_moves_with_it(db, two, audit):
    world = await make_service_world(db, two.b, runner_id=two.beta)
    assert two.a.builds == []
    await drive(world, db, {"q": "x"})
    (container,) = (await db.execute(select(ServiceContainer))).scalars().all()
    assert container.runner_id == two.beta and container.status == "running"
    assert len(two.b.created) == 1 and two.a.created == []
    sandbox = container.sandbox_id
    admin = await _admin(db)

    moved = await services_svc.update_service(
        admin, world.service.id, ServicePatch(runner_id=two.alpha)
    )

    assert moved.runner_id == two.alpha and moved.runner.display_name == "Alpha"
    await db.refresh(container)
    assert container.status == "ended" and container.ended_reason == "admin_stopped"
    assert two.b.removed == [sandbox]  # the old runner was asked to delete it
    # Its image is built on the new runner (the published version's too: it is the same image here).
    assert moved.image_status == "building"
    await _build_all()
    assert len(two.a.builds) == 1
    await drive(world, db, {"q": "x"})
    rows = (
        (await db.execute(select(ServiceContainer).where(ServiceContainer.status == "running")))
        .scalars()
        .all()
    )
    assert [r.runner_id for r in rows] == [two.alpha] and len(two.b.created) == 1
    assert len(two.a.requests) == 1
    (changed,) = audit.of(AdminActionType.SERVICE_RUNNER_CHANGED)
    assert changed.to == {"id": str(two.alpha), "name": "Alpha"}


async def test_a_later_service_call_starts_a_container_on_the_services_new_runner(
    db, two, monkeypatch
):
    world = await make_service_world(db, two.b, runner_id=two.beta)
    await drive(world, db, {"q": "x"})
    await db.execute(
        text("UPDATE services SET runner_id = :r WHERE id = :i"),
        {"r": two.alpha, "i": world.service.id},
    )
    # The running container's runner is Beta; with the choice changed, a new call finds no
    # container on Alpha and starts one THERE (the old one is replaced, never reused on Beta).
    calls_before = len(two.b.requests)
    # The image is not on Alpha yet: the call queues the build itself and waits for it. The
    # build runs INSIDE the call's own task, from the wait loop's `fail_stale_jobs` after each
    # poll, never in a task beside it: every app session resolves to this test's one shared
    # session, and two tasks on one session collide under load.
    real_fail_stale_jobs = orchestrator.fail_stale_jobs
    building = False

    async def build_in_the_wait() -> None:
        nonlocal building
        if building:  # `run_once` calls it too
            return await real_fail_stale_jobs()
        building = True
        try:
            await _build_all()
        finally:
            building = False

    monkeypatch.setattr(orchestrator, "fail_stale_jobs", build_in_the_wait)
    await drive(world, db, {"q": "y"})
    assert len(two.b.requests) == calls_before and len(two.a.requests) == 1
    # The call queued the Alpha build itself (no admin did).
    (build,) = (
        (
            await db.execute(
                select(EnvironmentBuild).where(
                    EnvironmentBuild.environment_id == world.service.id,
                    EnvironmentBuild.runner_id == two.alpha,
                )
            )
        )
        .scalars()
        .all()
    )
    assert build.requested_by is None


async def test_a_disabled_runner_refuses_a_service_call_naming_it(db, two):
    world = await make_service_world(db, two.b, runner_id=two.beta)
    await db.execute(
        text("UPDATE sandbox_runners SET enabled = false WHERE id = :i"), {"i": two.beta}
    )
    with pytest.raises(ModelRetry, match="The Beta runner is disabled"):
        await drive(world, db, {"q": "x"})
    assert two.a.calls == [] and two.b.requests == []


async def test_a_service_on_a_down_runner_fails_naming_it(db, two):
    world = await make_service_world(db, two.b, runner_id=two.beta)
    two.world.down("Beta")
    with pytest.raises(ModelRetry, match="Beta runner is not reachable"):
        await drive(world, db, {"q": "x"})
    assert two.a.calls == []


async def test_the_container_reconcile_visits_every_runner(db, two):
    world = await make_service_world(db, two.b, runner_id=two.beta)
    await drive(world, db, {"q": "x"})
    two.b.kill(next(iter(two.b.sandboxes)))
    report = await orchestrator.reconcile_service_containers()
    assert len(report.missing) == 1


# --- images per runner -----------------------------------------------------------------------


async def test_an_image_is_ready_only_on_the_runner_that_built_it(db, two):
    env = await _env(db, "Per runner", two.alpha)
    await _build_all()
    assert (await environments_svc.get_execution_environment(env.id)).image_status == "ready"
    from backend.services import environment_builds as builds

    assert await builds.protected_image_tags() == []  # a ready current image needs no protection

    moved = await environments_svc.update_execution_environment(
        await _admin(db), env.id, ExecutionEnvironmentPatch(runner_id=two.beta)
    )
    assert moved.image_status == "building"  # Alpha's image does not count on Beta
    assert moved.latest_build is not None and moved.latest_build.runner_id == two.beta
    await _build_all()
    ready = await environments_svc.get_execution_environment(env.id)
    assert ready.image_status == "ready" and ready.latest_build.runner_id == two.beta
    # And back: Alpha's earlier image is still recorded as built there.
    back = await environments_svc.update_execution_environment(
        await _admin(db), env.id, ExecutionEnvironmentPatch(runner_id=two.alpha)
    )
    assert back.image_status in ("ready", "building")


async def test_deleting_an_environment_removes_its_images_on_every_runner_that_built_them(db, two):
    env = await _env(db, "Gone", two.alpha)
    await _build_all()
    await environments_svc.update_execution_environment(
        await _admin(db), env.id, ExecutionEnvironmentPatch(runner_id=two.beta)
    )
    await _build_all()
    await environments_svc.delete_execution_environment(await _admin(db), env.id)
    assert two.a.images_removed_for == [str(env.id)]
    assert two.b.images_removed_for == [str(env.id)]


# --- imports ---------------------------------------------------------------------------------


async def test_an_import_uses_the_default_runner_and_a_definition_never_names_one(db, two):
    from backend.services import definitions as definitions_service
    from backend.tests.fixtures.definitions import fixture_zip

    created = await definitions_service.import_definition(
        await _admin(db), fixture_zip("smb_share_py")
    )
    service = await services_svc.get_service(created.server_id)
    assert service.runner_id is None and service.runner.display_name == "Alpha"


async def test_an_export_never_names_a_runner_and_a_definition_that_does(db, two):
    import io
    import zipfile

    import yaml
    from backend.services import definitions as definitions_service
    from backend.services.errors import ValidationError
    from backend.tests.fixtures.definitions import fixture_files, zip_files

    env = await _env(db, "Exported", two.beta)
    exported = await definitions_service.export_environment(env.id)
    with zipfile.ZipFile(io.BytesIO(exported.content)) as archive:
        text_of_all = "\n".join(archive.read(n).decode() for n in archive.namelist())
    assert "runner" not in text_of_all.lower()

    files = fixture_files("smb_share_py")
    document = yaml.safe_load(files["definition.yaml"])
    document["runner_id"] = str(two.beta)
    files["definition.yaml"] = yaml.safe_dump(document).encode()
    with pytest.raises(ValidationError):
        await definitions_service.import_definition(await _admin(db), zip_files(files))
