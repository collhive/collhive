"""A runner is never deleted out from under an unreleased
sandbox (and a dead machine can be force-deleted), rows recorded on no runner are still swept and
adopted by the first runner, a CA with a private key never reaches the database, the protected
image tags go to every runner, the Assistant names a runner as an id or "default", and the
mutation gaps (a reconcile of one runner never touches another's rows, a stale image elsewhere is
not "ready", ``allow_disabled`` means something)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from backend import orchestrator
from backend.db.constants import AdminActionType
from backend.db.models.environments import EnvironmentBuild, EnvironmentSession
from backend.db.models.services import ServiceContainer
from backend.sandbox_runner.client import SandboxRunnerUnavailableError
from backend.sandbox_runner.config import SandboxRunnerConfigError, check_backend_runner_config
from backend.schemas.execution_environments import (
    ExecutionEnvironmentPatch,
)
from backend.schemas.sandbox_runners import SandboxRunnerCreate
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_runners
from backend.tests.fixtures.assistant_tools import Asked, run_tool
from backend.tests.fixtures.definition_source_app import client_for, make_app
from backend.tests.fixtures.environment_sessions import make_conversation
from backend.tests.fixtures.self_signed_tls import write_self_signed_pair
from backend.tests.fixtures.service_calls import drive, make_service_world
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.sandbox_runners.test_routing import (
    _admin,
    _build_all,
    _env,
    two,  # noqa: F401 - fixture
)
from sqlalchemy import func, select, text

pytestmark = pytest.mark.asyncio

RUNNERS = "/api/admin/system/sandbox-runners"


async def _replaced_unreleased(db, service_id, runner_id, sandbox="sb-gone") -> ServiceContainer:
    row = ServiceContainer(
        service_id=service_id,
        revision_id=None,
        image_hash="a" * 64,
        source_hash="b" * 64,
        config_hash="c" * 64,
        sandbox_id=sandbox,
        status="ended",
        ended_reason="replaced",
        ended_at=datetime.now(UTC),
        runner_id=runner_id,
    )
    db.add(row)
    await db.flush()
    return row


async def _ceiling(db) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(ServiceContainer)
            .where(ServiceContainer.counts_toward_ceiling())
        )
    ).scalar_one()


# --- an unreleased sandbox keeps its runner; a dead machine is force-deleted ---------------


async def test_a_replaced_container_not_yet_released_keeps_its_runner_from_being_deleted(
    db, admin, audit
):
    """The runner used to be deletable, its row's runner became NULL, no
    sweep ever visited it and it held a global sandbox slot for ever."""
    async with client_for(make_app(admin)) as client:
        await client.post(RUNNERS, json={"display_name": "Alpha", "base_url": "http://localhost:1"})
        beta = (
            await client.post(
                RUNNERS, json={"display_name": "Beta", "base_url": "http://localhost:2"}
            )
        ).json()
        service = await _svc(db, admin, "Pages", None)
        container = await _replaced_unreleased(db, service.id, uuid.UUID(beta["id"]))
        assert await _ceiling(db) == 1
        assert (await client.get(RUNNERS)).json()["runners"][1]["in_use"]["live_containers"] == 1

        refused = await client.delete(f"{RUNNERS}/{beta['id']}")
        assert refused.status_code == 409, refused.text
        detail = refused.json()["detail"]
        assert detail["code"] == "runner_in_use" and detail["unreleased"] == 1
        assert detail["can_force"] is True and detail["records"] == []
        assert "1 sandbox(es) not yet released" in detail["message"]
        # Disabling is refused too (and never forceable).
        off = await client.patch(f"{RUNNERS}/{beta['id']}", json={"enabled": False})
        assert off.status_code == 409 and off.json()["detail"]["can_force"] is False

        gone = await client.delete(f"{RUNNERS}/{beta['id']}", params={"force": "true"})
        assert gone.status_code == 204, gone.text
    await db.refresh(container)
    # Released as part of the delete: it no longer holds a slot, and the delete is audited.
    assert container.sandbox_released_at is not None and container.runner_id is None
    assert await _ceiling(db) == 0
    (deleted,) = audit.of(AdminActionType.SANDBOX_RUNNER_DELETED)
    assert deleted.forced is True and deleted.unreleased_ended == 1


async def _svc(db, admin, name, runner_id):
    from backend.schemas.tool_services import ServiceCreate
    from backend.services import tool_services as services_svc

    return await services_svc.create_service(
        make_actor(admin, is_admin=True),
        ServiceCreate(display_name=name, runtime="python", source="x = 1\n", runner_id=runner_id),
    )


async def test_force_ends_live_sessions_and_containers_but_never_a_record_that_chose_it(db, admin):
    async with client_for(make_app(admin)) as client:
        await client.post(RUNNERS, json={"display_name": "Alpha", "base_url": "http://localhost:1"})
        beta = (
            await client.post(
                RUNNERS, json={"display_name": "Beta", "base_url": "http://localhost:2"}
            )
        ).json()
        beta_id = uuid.UUID(beta["id"])
        env = await _env(db, "Idle", None)
        conversation = await make_conversation(db, admin.id)
        await db.execute(
            text(
                "INSERT INTO environment_sessions (id, environment_id, conversation_id, user_id, "
                "definition_hash, status, runner_id) "
                "VALUES (gen_random_uuid(), :e, :c, :u, :h, 'starting', :r)"
            ),
            {"e": env.id, "c": conversation.id, "u": admin.id, "h": "a" * 64, "r": beta_id},
        )
        record = await _env(db, "Chose beta", beta_id)

        # A record that chose it: force does not help, and says so.
        refused = await client.delete(f"{RUNNERS}/{beta['id']}", params={"force": "true"})
        assert refused.status_code == 409
        assert refused.json()["detail"]["can_force"] is False

        await environments_svc.update_execution_environment(
            make_actor(admin, is_admin=True), record.id, ExecutionEnvironmentPatch(runner_id=None)
        )
        # Its queued build on Beta was superseded by the move, so it holds nothing.
        build = (
            (
                await db.execute(
                    select(EnvironmentBuild).where(EnvironmentBuild.runner_id == beta_id)
                )
            )
            .scalars()
            .first()
        )
        assert build is not None and build.status == "failed"

        # The idle session still holds Beta: refused, then forced.
        assert (await client.delete(f"{RUNNERS}/{beta['id']}")).status_code == 409
        assert (
            await client.delete(f"{RUNNERS}/{beta['id']}", params={"force": "true"})
        ).status_code == 204
    (session_row,) = (await db.execute(select(EnvironmentSession))).scalars().all()
    await db.refresh(session_row)
    assert session_row.status == "ended" and session_row.ended_reason == "admin_stopped"


async def test_a_running_build_keeps_its_runner_until_forced(db, admin):
    async with client_for(make_app(admin)) as client:
        await client.post(RUNNERS, json={"display_name": "Alpha", "base_url": "http://localhost:1"})
        beta = (
            await client.post(
                RUNNERS, json={"display_name": "Beta", "base_url": "http://localhost:2"}
            )
        ).json()
        env = await _env(db, "Building", uuid.UUID(beta["id"]))
        await environments_svc.update_execution_environment(
            make_actor(admin, is_admin=True), env.id, ExecutionEnvironmentPatch(runner_id=None)
        )
        await db.execute(
            text(
                "INSERT INTO environment_builds (id, environment_id, image_hash, base_image, "
                "packages, status, runner_id, started_at, heartbeat_at) "
                "VALUES (gen_random_uuid(), :e, :h, 'debian', '{}', 'running', :r, now(), now())"
            ),
            {"e": env.id, "h": "d" * 64, "r": beta["id"]},
        )
        refused = await client.delete(f"{RUNNERS}/{beta['id']}")
        assert refused.status_code == 409
        assert "image build(s) in flight" in refused.json()["detail"]["message"]
        assert (
            await client.delete(f"{RUNNERS}/{beta['id']}", params={"force": "true"})
        ).status_code == 204


# --- rows recorded on no runner are still swept --------------------------------------------


async def _null_session(db, user_id):
    env = await _env(db, f"E{uuid.uuid4().hex[:5]}", None)
    conversation = await make_conversation(db, user_id)
    await db.execute(
        text(
            "INSERT INTO environment_sessions (id, environment_id, conversation_id, user_id, "
            "definition_hash, status, runner_id, sandbox_id) "
            "VALUES (gen_random_uuid(), :e, :c, :u, :h, 'running', NULL, 'sb1')"
        ),
        {"e": env.id, "c": conversation.id, "u": user_id, "h": "a" * 64},
    )


async def test_the_sweep_visits_the_implicit_runner_while_rows_are_recorded_on_it(
    db, admin, monkeypatch
):
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    await sandbox_runners.create_runner(
        make_actor(admin, is_admin=True),
        SandboxRunnerCreate(display_name="Alpha", base_url="http://localhost:1"),
    )
    (alpha,) = (await sandbox_runners.list_runners()).runners
    assert await sandbox_runners.sweep_runner_ids() == [alpha.id]  # nothing on the implicit one
    await _null_session(db, admin.id)
    assert await sandbox_runners.sweep_runner_ids() == [alpha.id, None]


async def test_without_the_implicit_runner_there_is_nothing_to_visit_for_null_rows(db, admin):
    await sandbox_runners.create_runner(
        make_actor(admin, is_admin=True),
        SandboxRunnerCreate(display_name="Alpha", base_url="http://localhost:1"),
    )
    await _null_session(db, admin.id)
    ids = await sandbox_runners.sweep_runner_ids()
    assert None not in ids


# --- the first runner created through the API adopts the NULL-recorded rows ----------------


async def test_the_first_runner_created_through_the_api_leaves_the_dev_rows_on_the_dev_runner(
    db, admin, monkeypatch
):
    """The recheck: a first API runner never had the in-process runner's sandboxes or images, so
    adopting them would misroute every later call. They stay NULL and are swept on the implicit
    runner (only the boot seed adopts: there NULL meant the env-configured runner)."""
    monkeypatch.setenv("ENVIRONMENTS_ENABLED", "true")
    await _null_session(db, admin.id)
    env = await _env(db, "Old", None)
    first = await sandbox_runners.create_runner(
        make_actor(admin, is_admin=True),
        SandboxRunnerCreate(display_name="First", base_url="http://localhost:1"),
    )
    assert (await db.execute(select(EnvironmentSession.runner_id))).scalar_one() is None
    assert (
        await db.execute(
            select(EnvironmentBuild.runner_id).where(EnvironmentBuild.environment_id == env.id)
        )
    ).scalar_one() is None
    assert await sandbox_runners.sweep_runner_ids() == [first.id, None]


# --- the seed never stores a private key ---------------------------------------------------


async def test_a_ca_file_that_holds_a_private_key_refuses_the_seed_and_the_boot(
    db, monkeypatch, tmp_path
):
    cert, key = write_self_signed_pair(tmp_path)
    bundle = tmp_path / "ca-and-key.pem"
    bundle.write_text(cert.read_text() + key.read_text())
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "https://runner.example.com")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "t")
    monkeypatch.setenv("SANDBOX_RUNNER_TLS_CA", str(bundle))
    monkeypatch.setenv("ENVIRONMENT", "development")

    from backend.process_role import resolve_process_roles

    # The boot check (backend.main._check_runner_config -> a RuntimeError at lifespan start,
    # the way every other bad runner setting refuses the boot) names the variable.
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_TLS_CA"):
        check_backend_runner_config(resolve_process_roles("all", None))
    # And the seed itself never stores it.
    with pytest.raises(SandboxRunnerConfigError, match="SANDBOX_RUNNER_TLS_CA"):
        await sandbox_runners.seed_default_runner()
    assert (await sandbox_runners.list_runners()).runners == []
    listed = repr(await sandbox_runners.list_runners())
    assert "PRIVATE KEY" not in listed


# --- every runner gets the union of the protected tags --------------------------------------


async def test_every_runner_is_sent_the_protected_tags_of_all_runners(db, two):  # noqa: F811
    from backend.environments.image import image_tag

    env = await _env(db, "On alpha", two.alpha)
    await _build_all()
    first_hash = (await environments_svc.get_execution_environment(env.id)).image_hash
    # A newer build is open on Alpha: the first image is the fallback new sessions rely on.
    await environments_svc.update_execution_environment(
        await _admin(db), env.id, ExecutionEnvironmentPatch(packages=["jq"])
    )
    tag = image_tag(str(env.id), first_hash)

    await orchestrator.reconcile_images()

    # Beta's prune may share Alpha's daemon: it is told Alpha's tag too.
    assert tag in two.a.protected and tag in two.b.protected


# --- the mutation gaps ----------------------------------------------------------------------


async def test_one_runners_container_reconcile_never_ends_another_runners_container(db, two):  # noqa: F811
    on_beta = await make_service_world(db, two.b, runner_id=two.beta)
    await drive(on_beta, db, {"q": "x"})
    # Alpha's listing has no sandbox of Beta's. Reconciling ONLY Alpha must leave Beta's alone.
    report = await orchestrator.reconcile_service_containers(runner_ids=[two.alpha])
    assert report.missing == []
    (container,) = (await db.execute(select(ServiceContainer))).scalars().all()
    assert container.status == "running"
    # Beta's own pass sees its sandbox: still running; once it is gone, it ends there.
    await orchestrator.reconcile_service_containers(runner_ids=[two.beta])
    await db.refresh(container)
    assert container.status == "running"
    two.b.kill(container.sandbox_id)
    await orchestrator.reconcile_service_containers(runner_ids=[two.beta])
    await db.refresh(container)
    assert container.status == "ended"


async def test_an_image_built_on_another_runner_is_not_ready_here(db, two):  # noqa: F811
    env = await _env(db, "Elsewhere", two.alpha)
    await _build_all()
    assert (await environments_svc.get_execution_environment(env.id)).image_status == "ready"
    # Beta is chosen WITHOUT a build being queued there (the record changed behind the service's
    # back): Alpha's succeeded build must not make it ready on Beta.
    await db.execute(
        text("UPDATE execution_environments SET runner_id = :r WHERE id = :i"),
        {"r": two.beta, "i": env.id},
    )
    got = await environments_svc.get_execution_environment(env.id)
    assert got.image_status != "ready" and got.latest_build is None


async def test_a_disabled_runner_serves_only_the_clean_up(db, two):  # noqa: F811
    await db.execute(
        text("UPDATE sandbox_runners SET enabled = false WHERE id = :i"), {"i": two.beta}
    )
    with pytest.raises(SandboxRunnerUnavailableError, match="Beta runner is disabled"):
        await sandbox_runners.endpoint_recorded(two.beta, allow_disabled=False)
    with pytest.raises(SandboxRunnerUnavailableError, match="Beta runner is disabled"):
        await sandbox_runners.endpoint_for_record(two.beta)
    endpoint = await sandbox_runners.endpoint_recorded(two.beta, allow_disabled=True)
    assert endpoint.runner_id == two.beta and endpoint.name == "Beta"
    assert two.beta in await sandbox_runners.sweep_runner_ids()


# --- the Assistant names a runner as an id or "default" -------------------------------------


async def test_the_assistant_reads_runner_id_as_an_id_or_default_and_null_as_unchanged(
    db,
    admin,
    two,  # noqa: F811
):
    actor = make_actor(admin, is_admin=True)
    ask = Asked()
    made = await run_tool(
        "create_environment",
        {"display_name": "Blender", "runner_id": str(two.beta)},
        actor,
        confirm_cb=ask,
    )
    assert made.status == "success", made.error
    assert made.data["runner_id"] == str(two.beta)
    assert ["Runs on", "Beta"] in ask.cards[0].rows
    env_id = made.data["id"]

    # null / absent = unchanged
    for args in ({}, {"runner_id": None}):
        kept = await run_tool(
            "update_environment",
            {"environment_id": env_id, "enabled": True, **args},
            actor,
            confirm_cb=Asked(),
        )
        assert kept.status == "success", kept.error
        assert kept.data["runner_id"] == str(two.beta)

    # "default" follows the default runner; the card says from where to where
    ask = Asked()
    followed = await run_tool(
        "update_environment",
        {"environment_id": env_id, "runner_id": "default"},
        actor,
        confirm_cb=ask,
    )
    assert followed.status == "success", followed.error
    assert followed.data["runner_id"] is None and followed.data["runner"]["display_name"] == "Alpha"
    assert ["Runs on", "Beta", "Default (Alpha)"] in ask.cards[0].rows

    # the same for a service
    svc = await run_tool(
        "create_service",
        {"display_name": "Pages", "runtime": "python", "source": "x = 1\n", "runner_id": "default"},
        actor,
        confirm_cb=Asked(),
    )
    assert svc.status == "success" and svc.data["runner_id"] is None
    ask = Asked()
    moved = await run_tool(
        "update_service",
        {"service_id": svc.data["id"], "runner_id": str(two.beta)},
        actor,
        confirm_cb=ask,
    )
    assert moved.data["runner_id"] == str(two.beta)
    assert ["Runs on", "Alpha", "Beta"] in ask.cards[0].rows
    unchanged = await run_tool(
        "update_service",
        {"service_id": svc.data["id"], "runner_id": None, "enabled": True},
        actor,
        confirm_cb=Asked(),
    )
    assert unchanged.data["runner_id"] == str(two.beta)
    assert "Alpha" not in repr(unchanged.data["runner"])


async def test_the_rest_patch_still_reads_an_explicit_null_as_the_default(db, admin, two):  # noqa: F811
    env = await _env(db, "Rest", two.beta)
    async with client_for(make_app(admin)) as client:
        done = await client.patch(
            f"/api/admin/tools/environments/{env.id}", json={"runner_id": None}
        )
    assert done.status_code == 200 and done.json()["runner_id"] is None
    assert done.json()["runner"]["display_name"] == "Alpha"
