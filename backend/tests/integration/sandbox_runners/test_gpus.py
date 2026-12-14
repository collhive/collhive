"""GPU sandboxes on the CollHive side: the dedicated flag and the GPU report of a
runner, an environment's ``gpu``, and every path that could put an environment asking for a GPU on
a runner that cannot give one - refused with the reason, whether it is saved, moved, made the
default's follower, imported, updated, started, or its runner loses the flag. The database, the
services, dispatch and the orchestrator are real; the runner is a fake."""

from __future__ import annotations

import pytest
from backend import orchestrator
from backend.db.constants import AdminActionType
from backend.db.models.environments import SandboxRunner
from backend.sandbox_runner.client import SandboxGpuBusyClientError
from backend.sandbox_runner.schemas import HealthResponse
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.schemas.sandbox_runners import SandboxRunnerCreate, SandboxRunnerPatch
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_gpus, sandbox_runners
from backend.services.errors import ConflictError, ValidationError
from backend.tests.fixtures.definition_source_app import client_for, make_app
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.fixtures.service_calls import ServiceRunner
from backend.tests.integration.sandbox_runners.test_health import HealthFake
from backend.tests.integration.sandbox_runners.test_routing import (
    _admin,
    _build_all,
    _caller,
    _sessions,
)
from pydantic_ai import ModelRetry
from sqlalchemy import select, text

pytestmark = pytest.mark.asyncio

RUNNERS = "/api/admin/system/sandbox-runners"
URL = "http://localhost:8100"
L4 = {"id": "nvidia:0", "vendor": "nvidia", "model": "NVIDIA L4", "memory_mib": 24576}
L4_TWO = {"id": "nvidia:1", "vendor": "nvidia", "model": "NVIDIA L4", "memory_mib": 24576}
MI210 = {
    "id": "amd:renderD129",
    "vendor": "amd",
    "model": "AMD Instinct MI210",
    "memory_mib": 65536,
}


def _gpu(entry, held_by=None):
    return {**entry, "held_by": held_by}


class GpuFake(ServiceRunner):
    """A runner that reports GPUs (its health route) and runs sandboxes."""

    def __init__(self, gpus=None):
        super().__init__()
        self.status = "ok"
        self.gpus = list(gpus or [])

    async def health(self):
        return HealthResponse(
            status=self.status,
            docker="reachable" if self.status == "ok" else "unreachable",
            runner_id="render-box",
            gpus=self.gpus,
        )


async def _gpu_runner(db, world, name="Render box", gpus=(L4,), dedicated=True, **kwargs):
    fake = GpuFake([_gpu(g) for g in gpus])
    row = await world.add(name, fake, dedicated=dedicated, **kwargs)
    await sandbox_runners.check_runner(row.id)
    return fake, row


async def _env(db, name, runner_id=None, **extra):
    return await environments_svc.create_execution_environment(
        await _admin(db),
        ExecutionEnvironmentCreate(
            display_name=name,
            packages=["python3"],
            exec_tool_enabled=True,
            runner_id=runner_id,
            **extra,
        ),
    )


async def _refusal(coro):
    with pytest.raises(ValidationError) as raised:
        await coro
    return raised.value.detail


async def _conflict(coro):
    with pytest.raises(ConflictError) as raised:
        await coro
    return raised.value.detail


# --- the runner: the flag and the report ---------------------------------------------------------


async def test_a_runner_is_not_dedicated_unless_it_is_made_so_and_the_flag_is_audited(
    db, admin, audit
):
    async with client_for(make_app(admin)) as client:
        plain = (await client.post(RUNNERS, json={"display_name": "Plain", "base_url": URL})).json()
        assert plain["dedicated"] is False and plain["gpus"] == []
        made = await client.post(
            RUNNERS, json={"display_name": "Render", "base_url": URL, "dedicated": True}
        )
        assert made.status_code == 201, made.text
        assert made.json()["dedicated"] is True
        patched = await client.patch(f"{RUNNERS}/{plain['id']}", json={"dedicated": True})
        assert patched.json()["dedicated"] is True
        # A null is "unchanged"; so is leaving it out.
        assert (await client.patch(f"{RUNNERS}/{plain['id']}", json={"dedicated": None})).json()[
            "dedicated"
        ] is True
        assert (
            await client.patch(f"{RUNNERS}/{plain['id']}", json={"display_name": "Plain 2"})
        ).json()["dedicated"] is True
        cleared = await client.patch(f"{RUNNERS}/{plain['id']}", json={"dedicated": False})
        assert cleared.json()["dedicated"] is False
    created = audit.of(AdminActionType.SANDBOX_RUNNER_CREATED)
    assert [c.dedicated for c in created] == [False, True]
    updated = audit.of(AdminActionType.SANDBOX_RUNNER_UPDATED)
    # Setting and clearing are audited; a rename or a null change records no flag.
    assert [getattr(u, "dedicated", "absent") for u in updated] == [True, "absent", False]


async def test_a_check_stores_the_reported_gpus_and_the_page_names_who_holds_each(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, gpus=(L4, MI210))
        env = await _env(db, "Render env", row.id, gpu="nvidia")
        fake.gpus = [
            _gpu(L4, {"sandbox_id": "a" * 64, "environment_id": str(env.id), "session_id": "s"}),
            _gpu(MI210),
        ]
        checked = await sandbox_runners.check_runner(row.id)
    assert checked.dedicated is True
    by_id = {g.id: g for g in checked.gpus}
    assert by_id["nvidia:0"].model == "NVIDIA L4" and by_id["nvidia:0"].memory_mib == 24576
    assert by_id["nvidia:0"].in_use_by.environment_name == "Render env"
    assert by_id["nvidia:0"].in_use_by.environment_id == env.id
    assert by_id["amd:renderD129"].in_use_by is None
    # A record's response carries the runner's flag and GPUs (without who holds them).
    got = await environments_svc.get_execution_environment(env.id)
    assert got.runner.dedicated is True
    assert [g.id for g in got.runner.gpus] == ["nvidia:0", "amd:renderD129"]
    assert all(g.in_use_by is None for g in got.runner.gpus)


async def test_a_failed_check_keeps_the_last_report_and_a_new_address_forgets_it(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world)
        fake.status = "degraded"
        down = await sandbox_runners.check_runner(row.id)
        assert down.check_ok is False and [g.id for g in down.gpus] == ["nvidia:0"]
        fake.status = "ok"
        fake.gpus = []
        # An ok check that reports none replaces the report (the GPU is gone).
        assert (await sandbox_runners.check_runner(row.id)).gpus == []
        fake.gpus = [_gpu(L4)]
        await sandbox_runners.check_runner(row.id)
        moved = await sandbox_runners.update_runner(
            await _admin(db), row.id, SandboxRunnerPatch(base_url="http://localhost:8200")
        )
    assert moved.gpus == [] and moved.dedicated is True  # the flag is the admin's, not the check's


# --- an environment asks for a GPU: save, move -------------------------------------------------


async def test_a_gpu_needs_a_dedicated_runner_that_reports_a_matching_gpu(db):
    with RunnerWorld(db) as world:
        _fake, dedicated = await _gpu_runner(db, world, "Render box", gpus=(L4,))
        _fake, shared = await _gpu_runner(db, world, "Shared box", gpus=(L4,), dedicated=False)
        _fake, bare = await _gpu_runner(db, world, "Bare box", gpus=())

        # The runner reports a GPU but is not dedicated: never.
        refusal = await _refusal(_env(db, "A", shared.id, gpu="any"))
        assert refusal["code"] == "runner_not_dedicated" and refusal["field"] == "gpu"
        assert refusal["message"].startswith("«Shared box» is not dedicated to GPU sandboxes.")
        # Dedicated but reporting none, or none of that vendor.
        none = await _refusal(_env(db, "B", bare.id, gpu="any"))
        assert none["code"] == "runner_has_no_gpu"
        assert none["message"].startswith("«Bare box» reports no GPU.")
        amd = await _refusal(_env(db, "C", dedicated.id, gpu="amd"))
        assert amd["message"].startswith("«Render box» reports no AMD GPU.")
        # The same GPU is fine for a vendor it matches, and for any.
        for name, kind in (("D", "nvidia"), ("E", "any")):
            made = await _env(db, name, dedicated.id, gpu=kind)
            assert made.gpu == kind
        # No GPU is allowed anywhere; the refusals wrote nothing.
        assert (await _env(db, "F", shared.id)).gpu == "none"
        names = [e.display_name for e in (await environments_svc.list_execution_environments())]
        assert sorted(names) == ["D", "E", "F"]


async def test_an_amd_gpu_is_matched_by_amd_and_by_any_not_by_nvidia(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "AMD box", gpus=(MI210,))
        assert (await _env(db, "A", row.id, gpu="amd")).gpu == "amd"
        assert (await _env(db, "B", row.id, gpu="any")).gpu == "any"
        refusal = await _refusal(_env(db, "C", row.id, gpu="nvidia"))
        assert refusal["message"].startswith("«AMD box» reports no NVIDIA GPU.")


async def test_a_runner_with_no_flag_is_refused_whatever_it_reports(db):
    """Dedicated is checked before the report: a shared host never gets a GPU sandbox."""
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Shared", gpus=(L4, MI210), dedicated=False)
        for kind in ("any", "nvidia", "amd"):
            refusal = await _refusal(_env(db, f"E-{kind}", row.id, gpu=kind))
            assert refusal["code"] == "runner_not_dedicated", kind


async def test_a_gpu_on_the_default_runner_is_judged_by_the_default(db):
    with RunnerWorld(db) as world:
        _fake, default = await _gpu_runner(db, world, "Default box", dedicated=False)
        refusal = await _refusal(_env(db, "Follower", None, gpu="any"))
        assert refusal["message"].startswith("«Default box» is not dedicated")
        await sandbox_runners.update_runner(
            await _admin(db), default.id, SandboxRunnerPatch(dedicated=True)
        )
        assert (await _env(db, "Follower", None, gpu="any")).gpu == "any"


async def test_a_gpu_with_no_runner_at_all_is_refused(db):
    refusal = await _refusal(_env(db, "Lonely", None, gpu="any"))
    assert refusal["code"] == "runner_not_dedicated"
    assert "there is none" in refusal["message"]


async def test_the_in_process_dev_runner_is_never_dedicated(db, monkeypatch):
    from backend.sandbox_runner.client import RunnerEndpoint

    endpoint = RunnerEndpoint(
        base_url=URL, token="t", name="Development (in-process)", runner_id=None
    )
    monkeypatch.setattr(sandbox_runners, "implicit_endpoint", lambda: endpoint)
    refusal = await _refusal(_env(db, "Dev", None, gpu="any"))
    assert refusal["message"].startswith("«Development (in-process)» is not dedicated")
    assert (await _env(db, "Dev plain", None)).gpu == "none"


async def test_a_patch_checks_a_new_gpu_and_a_move_but_not_an_unrelated_save(db):
    with RunnerWorld(db) as world:
        _fake, gpu_row = await _gpu_runner(db, world, "Render box")
        await world.add("Other box", HealthFake())
        admin = await _admin(db)
        env = await _env(db, "Render env", gpu_row.id, gpu="nvidia")

        # A move to a runner that cannot give the GPU is refused, and nothing changes.
        moved = await _refusal(
            environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(runner_id=world.id_of("Other box"))
            )
        )
        assert moved["message"].startswith("«Other box» is not dedicated")
        assert (await environments_svc.get_execution_environment(env.id)).runner_id == gpu_row.id
        # Asking for a GPU the runner lacks is refused...
        amd = await _refusal(
            environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(gpu="amd")
            )
        )
        assert amd["message"].startswith("«Render box» reports no AMD GPU.")
        # ...and none is always allowed, anywhere, including the move that follows it.
        cleared = await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(gpu="none")
        )
        assert cleared.gpu == "none"
        moved_ok = await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(runner_id=world.id_of("Other box"))
        )
        assert moved_ok.runner_id == world.id_of("Other box")
        # null is "unchanged" for the GPU, like every other field.
        assert (
            await environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(gpu=None, max_instances=3)
            )
        ).gpu == "none"


async def test_an_unrelated_save_is_not_refused_when_the_runner_lost_its_gpu_since(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world)
        admin = await _admin(db)
        env = await _env(db, "Render env", row.id, gpu="nvidia")
        fake.gpus = []
        await sandbox_runners.check_runner(row.id)  # the GPU is gone from the report
        renamed = await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(display_name="Renamed", gpu="nvidia")
        )
        assert renamed.display_name == "Renamed" and renamed.gpu == "nvidia"


async def test_the_gpu_is_audited_with_the_environment(db, audit):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world)
        env = await _env(db, "Render env", row.id, gpu="any")
        await environments_svc.update_execution_environment(
            await _admin(db), env.id, ExecutionEnvironmentPatch(gpu="nvidia")
        )
    (created,) = audit.of(AdminActionType.EXECUTION_ENVIRONMENT_CREATED)
    assert str(created.gpu) == "any"
    (updated,) = audit.of(AdminActionType.EXECUTION_ENVIRONMENT_UPDATED)
    assert str(updated.gpu) == "nvidia"


# --- a change of a runner that would leave an environment without its GPU ---------------------


async def test_clearing_dedicated_is_refused_listing_the_environments_that_ask_for_a_gpu(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box")
        await _env(db, "Plain env", row.id)  # asks for no GPU: not listed
        env_a = await _env(db, "Env A", row.id, gpu="nvidia")
        env_b = await _env(db, "Env B", row.id, gpu="any")
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), row.id, SandboxRunnerPatch(dedicated=False)
            )
        )
        assert detail["code"] == "runner_needed_for_gpu"
        assert detail["message"].startswith(
            "«Render box» cannot stop being dedicated to GPU sandboxes."
        )
        assert "«Env A», «Env B»" in detail["message"]
        assert [r["id"] for r in detail["records"]] == [str(env_a.id), str(env_b.id)]
        assert [r["kind"] for r in detail["records"]] == ["environment", "environment"]
        stored = (
            await db.execute(select(SandboxRunner).where(SandboxRunner.id == row.id))
        ).scalar_one()
        await db.refresh(stored)
        assert stored.dedicated is True  # nothing changed
        # Once they ask for none, it goes through.
        admin = await _admin(db)
        for env in (env_a, env_b):
            await environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(gpu="none")
            )
        cleared = await sandbox_runners.update_runner(
            admin, row.id, SandboxRunnerPatch(dedicated=False)
        )
    assert cleared.dedicated is False


async def test_the_default_runner_cannot_stop_being_dedicated_while_followers_need_it(db):
    with RunnerWorld(db) as world:
        _fake, default = await _gpu_runner(db, world, "Default box")
        follower = await _env(db, "Follower", None, gpu="any")
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), default.id, SandboxRunnerPatch(dedicated=False)
            )
        )
        assert [r["id"] for r in detail["records"]] == [str(follower.id)]


async def test_more_than_ten_environments_are_listed_with_how_many_more(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box")
        for n in range(12):
            await _env(db, f"Env {n:02d}", row.id, gpu="any")
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), row.id, SandboxRunnerPatch(dedicated=False)
            )
        )
    assert len(detail["records"]) == 10 and detail["more"] == 2
    assert detail["message"].endswith("and 2 more.")


async def test_a_runner_cannot_become_the_default_while_followers_need_a_gpu_it_lacks(db):
    with RunnerWorld(db) as world:
        _fake, gpu_row = await _gpu_runner(db, world, "Render box")  # the default
        _fake, plain = await _gpu_runner(db, world, "Plain box", gpus=(), dedicated=False)
        follower = await _env(db, "Follower", None, gpu="nvidia")
        detail = await _conflict(sandbox_runners.set_default(await _admin(db), plain.id))
        assert detail["code"] == "runner_needed_for_gpu"
        assert detail["message"].startswith("«Plain box» cannot be the default runner.")
        assert [r["id"] for r in detail["records"]] == [str(follower.id)]
        # An environment that chose its own runner is not a follower: unaffected.
        await _env(db, "Chose it", gpu_row.id, gpu="nvidia")
        # Another dedicated GPU runner may take over.
        _fake, second = await _gpu_runner(db, world, "Second box")
        made = await sandbox_runners.set_default(await _admin(db), second.id)
    assert made.is_default is True


async def test_a_runner_with_a_gpu_report_can_become_the_default_when_followers_ask_for_none(db):
    with RunnerWorld(db) as world:
        await _gpu_runner(db, world, "Render box")
        _fake, plain = await _gpu_runner(db, world, "Plain box", gpus=(), dedicated=False)
        await _env(db, "Follower", None)
        assert (await sandbox_runners.set_default(await _admin(db), plain.id)).is_default is True


# --- a session starts ------------------------------------------------------------------------


async def test_a_session_asks_for_the_gpu_and_records_the_one_it_got(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world)
        env = await _env(db, "Render env", row.id, gpu="nvidia")
        plain = await _env(db, "Plain env", row.id)
        await _build_all()
        await (await _caller(db, env)).exec()
        await (await _caller(db, plain)).exec()
        asked, none = fake.created
        assert asked.gpu == "nvidia" and none.gpu == "none"
        (session,) = await _sessions(db, env.id)
        assert session.gpu_id == "nvidia:0"
        (plain_session,) = await _sessions(db, plain.id)
        assert plain_session.gpu_id is None


async def test_a_busy_gpu_refuses_the_start_with_collhives_own_line_and_leaves_no_session(db):
    from backend.environments.context import environment_status_cb

    frames: list[dict] = []

    async def send(frame):
        frames.append(frame)

    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, "Render box", gpus=(L4, L4_TWO))
        env = await _env(db, "Render env", row.id, gpu="any")
        await _build_all()
        fake.create_error = SandboxGpuBusyClientError("RUNNER TEXT must never be forwarded")
        token = environment_status_cb.set(send)
        try:
            with pytest.raises(ModelRetry) as refused:
                await (await _caller(db, env)).exec()
        finally:
            environment_status_cb.reset(token)
        line = "All 2 GPUs on «Render box» are in use; try again when a session ends."
        assert line in str(refused.value) and "RUNNER TEXT" not in str(refused.value)
        failed = frames[-1]
        assert failed["state"] == "failed" and failed["message"] == line
        assert not any("RUNNER TEXT" in str(f) for f in frames)
        # Never queued, never held: the session ended failed to start, no sandbox is left.
        assert fake.sandboxes == {}
        (session,) = await _sessions(db, env.id)
        assert session.status == "ended" and session.ended_reason == "start_failed"
        # Once a GPU is free the next start works.
        fake.create_error = None
        await (await _caller(db, env)).exec()
        assert len(fake.sandboxes) == 1


@pytest.mark.parametrize(
    ("gpus", "kind", "line"),
    [
        ((L4,), "any", "The only GPU on «Render box» is in use; try again when a session ends."),
        (
            (L4,),
            "nvidia",
            "The only NVIDIA GPU on «Render box» is in use; try again when a session ends.",
        ),
        (
            (L4, L4_TWO),
            "nvidia",
            "All 2 NVIDIA GPUs on «Render box» are in use; try again when a session ends.",
        ),
        (
            (L4, MI210),
            "any",
            "All 2 GPUs on «Render box» are in use; try again when a session ends.",
        ),
        (
            (L4, MI210),
            "amd",
            "The only AMD GPU on «Render box» is in use; try again when a session ends.",
        ),
    ],
)
async def test_the_busy_line_counts_the_gpus_the_environment_could_take(db, gpus, kind, line):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box", gpus=gpus)
        assert await sandbox_gpus.busy_message(row.id, kind) == line


async def test_a_start_is_refused_when_the_runner_lost_its_flag_after_the_save(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, "Render box")
        env = await _env(db, "Render env", row.id, gpu="nvidia")
        await _build_all()
        # The flag is cleared behind the service layer's back (the API refuses it).
        await db.execute(
            text("UPDATE sandbox_runners SET dedicated = false WHERE id = :i"), {"i": row.id}
        )
        with pytest.raises(ModelRetry) as refused:
            await (await _caller(db, env)).exec()
        message = str(refused.value)
        assert "«Render box» is not dedicated to GPU sandboxes." in message
        assert "cannot start" in message
        assert fake.created == [] and await _sessions(db, env.id) == []


async def test_a_start_is_refused_when_the_runner_stopped_reporting_the_gpu(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, "Render box")
        env = await _env(db, "Render env", row.id, gpu="nvidia")
        await _build_all()
        fake.gpus = []
        await sandbox_runners.check_runner(row.id)
        with pytest.raises(ModelRetry) as refused:
            await (await _caller(db, env)).exec()
        assert "«Render box» reports no NVIDIA GPU." in str(refused.value)
        assert fake.created == []


async def test_the_test_run_asks_for_the_gpu_too_or_says_why_not(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, "Render box")
        env = await _env(db, "Render env", row.id, gpu="any")
        await _build_all()
        from backend.services import environment_tests

        await environment_tests.request_test(await _admin(db), env.id)
        while await orchestrator.run_once():
            pass
        assert fake.created and fake.created[0].gpu == "any"


# --- the older runner ------------------------------------------------------------------------


async def test_the_request_for_an_environment_without_a_gpu_is_what_it_always_was(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world)
        env = await _env(db, "Plain env", row.id)
        await _build_all()
        await (await _caller(db, env)).exec()
        from backend.sandbox_runner.client import _create_body

        assert "gpu" not in _create_body(fake.created[0])


async def test_a_create_body_with_no_other_runner_fields_still_validates(db):
    body = SandboxRunnerCreate(display_name="X", base_url=URL)
    assert body.dedicated is False


async def test_the_test_run_is_refused_with_the_reason_when_the_runner_lost_its_flag(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, "Render box")
        env = await _env(db, "Render env", row.id, gpu="nvidia")
        await _build_all()
        await db.execute(
            text("UPDATE sandbox_runners SET dedicated = false WHERE id = :i"), {"i": row.id}
        )
        from backend.services import environment_tests

        await environment_tests.request_test(await _admin(db), env.id)
        while await orchestrator.run_once():
            pass
        assert fake.created == []  # no sandbox was started without its GPU
        got = await environments_svc.get_execution_environment(env.id)
        assert got.latest_test.status == "failed"
        assert "«Render box» is not dedicated to GPU sandboxes." in got.latest_test.error


async def test_the_session_started_trace_names_the_gpu_it_holds(db, monkeypatch):
    from backend.environments import dispatch

    events: list[tuple] = []
    monkeypatch.setattr(dispatch, "write_trace_event", lambda *args, **kw: events.append(args))
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world)
        gpu_env = await _env(db, "Render env", row.id, gpu="nvidia")
        plain = await _env(db, "Plain env", row.id)
        await _build_all()
        await (await _caller(db, gpu_env)).exec()
        await (await _caller(db, plain)).exec()
    started = [e for e in events if e[2].value == "environment_session_started"]
    payloads = {p[4]["environment"]: p[4] for p in started}
    assert payloads["Render env"]["gpu_id"] == "nvidia:0"
    assert "gpu_id" not in payloads["Plain env"]


async def test_a_first_runner_that_is_not_dedicated_is_refused_while_followers_need_a_gpu(db):
    """The last runner is deleted with a follower still asking for a GPU; a non-dedicated runner
    must not become the default under it."""
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box")
        follower = await _env(db, "Follower", None, gpu="nvidia")
        admin = await _admin(db)
        await sandbox_runners.delete_runner(admin, row.id)
        refused = await _conflict(
            sandbox_runners.create_runner(
                admin, SandboxRunnerCreate(display_name="Plain box", base_url=URL)
            )
        )
        assert refused["code"] == "runner_needed_for_gpu"
        assert refused["message"].startswith(
            "«Plain box» would be the default runner, but it is not dedicated"
        )
        assert [r["id"] for r in refused["records"]] == [str(follower.id)]
        assert (await sandbox_runners.list_runners()).runners == []
        # A dedicated one is accepted (it has no report yet: only the flag is judged).
        made = await sandbox_runners.create_runner(
            admin, SandboxRunnerCreate(display_name="Render 2", base_url=URL, dedicated=True)
        )
        assert made.is_default and made.dedicated
