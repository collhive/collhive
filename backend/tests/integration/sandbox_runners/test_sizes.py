"""The sandbox size per runner: a runner's defaults and maximums, the
effective size of a record, and every path that could put a record on a runner too small for it -
each refused with the numbers, never clamped. The database and the services are real; no runner is
called."""

from __future__ import annotations

import pytest
from backend.db.constants import AdminActionType
from backend.db.models.environments import SandboxRunner
from backend.sandbox_runner.schemas import HealthResponse
from backend.schemas.execution_environments import (
    ExecutionEnvironmentCreate,
    ExecutionEnvironmentPatch,
)
from backend.schemas.sandbox_runners import SandboxRunnerCreate, SandboxRunnerPatch
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_runners
from backend.services import tool_services as services_svc
from backend.services.errors import ConflictError, ValidationError
from backend.tests.fixtures.definition_source_app import client_for, make_app
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.sandbox_runners.test_health import HealthFake
from backend.tests.integration.test_user_personas_service import make_user
from sqlalchemy import select, text

ADVICE = "Raise the runner's maximum in System → Sandbox runners, or choose a larger runner."

pytestmark = pytest.mark.asyncio

RUNNERS = "/api/admin/system/sandbox-runners"
URL = "http://localhost:8100"
BIG = {"max_cpus": 4, "max_memory_mib": 8192, "max_work_mib": 2048}


async def _admin(db):
    return make_actor(await make_user(db, is_admin=True), is_admin=True)


async def _env(db, name, runner_id=None, **sizes):
    return await environments_svc.create_execution_environment(
        await _admin(db),
        ExecutionEnvironmentCreate(display_name=name, runner_id=runner_id, **sizes),
    )


async def _service(db, name, runner_id=None, **extra):
    return await services_svc.create_service(
        await _admin(db),
        ServiceCreate(
            display_name=name, runtime="python", source="x = 1\n", runner_id=runner_id, **extra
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


# --- the runner's own sizes ----------------------------------------------------------------------


async def test_a_new_runner_has_todays_size_and_says_so(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        body = (await client.post(RUNNERS, json={"display_name": "Alpha", "base_url": URL})).json()
    assert (body["default_cpus"], body["default_memory_mib"], body["default_work_mib"]) == (
        1,
        2048,
        1024,
    )
    assert (body["max_cpus"], body["max_memory_mib"], body["max_work_mib"]) == (1, 2048, 1024)
    assert body["host_cpus"] is None and body["host_memory_mib"] is None
    (created,) = audit.of(AdminActionType.SANDBOX_RUNNER_CREATED)
    assert (created.default_cpus, created.max_memory_mib, created.max_work_mib) == (1, 2048, 1024)


async def test_a_runner_is_created_and_changed_with_sizes(db, admin, audit):
    async with client_for(make_app(admin)) as client:
        made = await client.post(
            RUNNERS,
            json={
                "display_name": "Alpha",
                "base_url": URL,
                "default_cpus": 2,
                "default_memory_mib": 4096,
                **BIG,
            },
        )
        assert made.status_code == 201, made.text
        body = made.json()
        assert (body["default_cpus"], body["default_memory_mib"], body["max_cpus"]) == (2, 4096, 4)
        patched = await client.patch(
            f"{RUNNERS}/{body['id']}", json={"max_cpus": 8, "default_work_mib": 2048}
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["max_cpus"] == 8 and patched.json()["default_work_mib"] == 2048
        # What was not sent is kept; a null is "unchanged".
        again = await client.patch(f"{RUNNERS}/{body['id']}", json={"max_cpus": None})
        assert again.json()["max_cpus"] == 8 and again.json()["default_memory_mib"] == 4096
    (changed,) = audit.of(AdminActionType.SANDBOX_RUNNER_UPDATED)
    assert changed.max_cpus == 8 and changed.default_work_mib == 2048


@pytest.mark.parametrize(
    ("sizes", "code", "field", "needle"),
    [
        (
            {"max_cpus": 65},
            "size_out_of_range",
            "max_cpus",
            "between 1 and 64, got 65",
        ),
        ({"default_cpus": 0}, "size_out_of_range", "default_cpus", "got 0."),
        (
            {"max_memory_mib": 512, "default_memory_mib": 512},
            "size_out_of_range",
            "default_memory_mib",
            "between 1 GiB and 256 GiB, got 512 MiB",
        ),
        ({"max_work_mib": 100}, "size_out_of_range", "max_work_mib", "got 100 MiB"),
        (
            {"default_cpus": 4, "max_cpus": 2},
            "default_above_maximum",
            "default_cpus",
            "default CPUs (4 CPUs) cannot be above the maximum (2 CPUs)",
        ),
        (
            {"default_memory_mib": 8192, "max_memory_mib": 4096},
            "default_above_maximum",
            "default_memory_mib",
            "default memory (8 GiB) cannot be above the maximum (4 GiB)",
        ),
        (
            {
                "default_memory_mib": 4096,
                "max_memory_mib": 8192,
                "default_work_mib": 3200,
                "max_work_mib": 4096,
            },
            "work_space_too_large",
            "default_work_mib",
            "640 MiB of 4 GiB",
        ),
    ],
)
async def test_a_runners_sizes_are_validated_with_the_numbers(
    db, admin, sizes, code, field, needle
):
    async with client_for(make_app(admin)) as client:
        refused = await client.post(
            RUNNERS, json={"display_name": "Alpha", "base_url": URL, **sizes}
        )
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["field"]) == (code, field)
    assert needle in detail["message"], detail["message"]


async def test_a_default_may_equal_its_maximum_and_todays_pair_is_allowed(db, admin):
    async with client_for(make_app(admin)) as client:
        ok = await client.post(
            RUNNERS,
            json={
                "display_name": "Alpha",
                "base_url": URL,
                "default_cpus": 64,
                "max_cpus": 64,
                "max_memory_mib": 262144,
                "default_memory_mib": 2048,  # with the 1 GiB work space of today
                "max_work_mib": 65536,
            },
        )
    assert ok.status_code == 201, ok.text


async def test_the_memory_maximum_of_a_new_runner_never_sits_below_a_service_already_set(db):
    # A service may ask for up to 16 GiB; the runner made after it keeps it within reach.
    big = await _service(db, "Big", memory_mib=16384)
    first = await sandbox_runners.create_runner(
        await _admin(db), SandboxRunnerCreate(display_name="Alpha", base_url=URL)
    )
    assert first.max_memory_mib == 16384 and first.default_memory_mib == 2048
    assert big.runner_id is None


async def test_the_first_runner_cannot_be_too_small_for_the_records_that_follow_it(db):
    # No runner exists, so nothing judged these sizes: they follow the default once there is one.
    await _env(db, "Render env", cpus=8)
    detail = await _conflict(
        sandbox_runners.create_runner(
            await _admin(db), SandboxRunnerCreate(display_name="Alpha", base_url=URL)
        )
    )
    assert detail["code"] == "runner_too_small_for_records"
    assert (
        "«Render env» asks for 8 CPUs; the «Alpha» sandbox runner allows at most 1 CPU per sandbox."
        in detail["message"]
    )
    assert [r["display_name"] for r in detail["records"]] == ["Render env"]


# --- lowering a runner ---------------------------------------------------------------------------


async def test_lowering_a_maximum_below_what_a_record_asks_is_refused_listing_it(db, audit):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        beta = await world.add("Beta", HealthFake(), default_cpus=2, default_memory_mib=4096, **BIG)
        await _env(db, "Render env", beta.id, cpus=4, memory_mib=8192, work_mib=2048)
        await _service(db, "Search", beta.id, cpus=3)
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), beta.id, SandboxRunnerPatch(max_cpus=2, max_memory_mib=4096)
            )
        )
        assert detail["code"] == "runner_too_small_for_records"
        assert {(r["kind"], r["display_name"]) for r in detail["records"]} == {
            ("environment", "Render env"),
            ("service", "Search"),
        }
        assert (
            "«Render env» asks for 4 CPUs and 8 GiB of memory; the «Beta» sandbox runner allows "
            "at most 2 CPUs and 4 GiB of memory per sandbox." in detail["message"]
        )
        # Its own page: the advice to raise the maximum is not repeated for every record.
        assert "Raise the runner's maximum" not in detail["message"]
        assert "«Search» asks for 3 CPUs" in detail["message"]
        # Nothing changed.
        assert (await sandbox_runners.get_runner(beta.id)).max_cpus == 4
        # Lowering to exactly what is needed is fine.
        ok = await sandbox_runners.update_runner(
            await _admin(db), beta.id, SandboxRunnerPatch(max_cpus=4, max_work_mib=2048)
        )
        assert ok.max_cpus == 4


async def test_the_list_of_records_is_cut_at_ten(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        beta = await world.add("Beta", HealthFake(), max_cpus=4)
        for i in range(12):
            await _env(db, f"E{i:02d}", beta.id, cpus=4)
        detail = await _conflict(
            sandbox_runners.update_runner(await _admin(db), beta.id, SandboxRunnerPatch(max_cpus=2))
        )
    assert len(detail["records"]) == 10 and detail["more"] == 2
    assert "And 2 more." in detail["message"]


async def test_raising_a_default_that_a_follower_cannot_use_is_refused(db):
    # A follower asks for 3 GiB of memory only; its work space follows the default. Raising the
    # default work space to 4 GiB is fine for the runner's own default (8 GiB of memory) but
    # leaves the follower, at 3 GiB, nothing for programs.
    with RunnerWorld(db) as world:
        alpha = await world.add(
            "Alpha",
            HealthFake(),
            default_memory_mib=8192,
            max_memory_mib=8192,
            max_work_mib=4096,
        )
        await _env(db, "Follower", memory_mib=3072)  # default work space: 1 GiB, fits
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), alpha.id, SandboxRunnerPatch(default_work_mib=4096)
            )
        )
        assert detail["code"] == "runner_too_small_for_records"
        assert "«Follower»: A work space of 4 GiB" in detail["message"]
        assert "256 MiB of /tmp" in detail["message"]
        assert "0 MiB of 3 GiB" in detail["message"]


async def test_a_record_that_asks_for_nothing_always_fits_a_new_default(db):
    with RunnerWorld(db) as world:
        alpha = await world.add("Alpha", HealthFake(), max_cpus=8, max_memory_mib=8192)
        await _env(db, "Plain")
        ok = await sandbox_runners.update_runner(
            await _admin(db), alpha.id, SandboxRunnerPatch(default_cpus=8, default_memory_mib=8192)
        )
        assert ok.default_cpus == 8


# --- changing the default runner -----------------------------------------------------------------


async def test_the_default_cannot_change_to_a_runner_too_small_for_the_followers(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake(), **BIG)
        small = await world.add("Small", HealthFake())
        await _env(db, "Hungry", cpus=4)  # follows the default (Alpha, max 4)
        detail = await _conflict(sandbox_runners.set_default(await _admin(db), small.id))
        assert detail["code"] == "runner_too_small_for_records"
        assert (
            "«Hungry» asks for 4 CPUs; the «Small» sandbox runner allows at most 1 CPU per sandbox."
            in detail["message"]
        )
        assert [r["display_name"] for r in detail["records"]] == ["Hungry"]
        # The default is unchanged.
        listed = (await sandbox_runners.list_runners()).runners
        assert next(r for r in listed if r.is_default).display_name == "Alpha"


async def test_a_record_that_chose_its_own_runner_does_not_hold_the_default_back(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake(), **BIG)
        small = await world.add("Small", HealthFake())
        await _env(db, "Pinned", world.id_of("Alpha"), cpus=4)
        ok = await sandbox_runners.set_default(await _admin(db), small.id)
        assert ok.is_default


# --- saving, moving, importing: a record's size --------------------------------------------------


async def test_an_environment_above_its_runners_maximum_is_refused_on_create_and_save(db):
    with RunnerWorld(db) as world:
        await world.add("Fake box", HealthFake(), **BIG)
        detail = await _refusal(_env(db, "Render env", cpus=8))
        assert detail["code"] == "size_exceeds_runner" and detail["field"] == "cpus"
        assert detail["runner_id"] == str(world.id_of("Fake box"))
        assert (
            detail["message"] == "«Render env» asks for 8 CPUs; "
            "the «Fake box» sandbox runner allows at most 4 CPUs per sandbox. " + ADVICE
        )
        ok = await _env(db, "Render env", cpus=4, memory_mib=8192, work_mib=2048)
        assert (ok.cpus, ok.memory_mib, ok.work_mib) == (4, 8192, 2048)

        admin = await _admin(db)
        memory = await _refusal(
            environments_svc.update_execution_environment(
                admin, ok.id, ExecutionEnvironmentPatch(memory_mib=16384)
            )
        )
        assert memory["field"] == "memory_mib" and "asks for 16 GiB of memory;" in memory["message"]
        work = await _refusal(
            environments_svc.update_execution_environment(
                admin, ok.id, ExecutionEnvironmentPatch(work_mib=4096)
            )
        )
        assert work["field"] == "work_mib"
        assert "2 GiB of work space" in work["message"] and "4 GiB of work space" in work["message"]
        # Nothing was changed by the refusals.
        after = await environments_svc.get_execution_environment(ok.id)
        assert (after.cpus, after.memory_mib, after.work_mib) == (4, 8192, 2048)


async def test_a_null_clears_the_size_and_an_unrelated_save_does_not_touch_it(db):
    with RunnerWorld(db) as world:
        await world.add("Fake box", HealthFake(), **BIG)
        env = await _env(db, "Render env", cpus=3, memory_mib=4096)
        admin = await _admin(db)
        renamed = await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(display_name="Render env 2")
        )
        assert (renamed.cpus, renamed.memory_mib) == (3, 4096)
        cleared = await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(cpus=None, memory_mib=None)
        )
        assert cleared.cpus is None and cleared.memory_mib is None and cleared.work_mib is None


async def test_the_work_space_must_leave_a_gib_of_the_memory_for_programs(db):
    with RunnerWorld(db) as world:
        await world.add("Fake box", HealthFake(), **{**BIG, "max_work_mib": 4096})
        detail = await _refusal(_env(db, "Render env", memory_mib=4096, work_mib=3200))
        assert detail["code"] == "work_space_too_large" and detail["field"] == "work_mib"
        assert "640 MiB of 4 GiB" in detail["message"] and "«Render env»" in detail["message"]
        assert "at least 768 MiB must be left" in detail["message"]
        # The edge: 4096 - 768 = 3328 = work + 256 -> work 3072 is allowed, 3073 is not.
        assert (await _env(db, "Edge", memory_mib=4096, work_mib=3072)).work_mib == 3072
        assert (await _refusal(_env(db, "Over", memory_mib=4096, work_mib=3073)))["field"] == (
            "work_mib"
        )
        # Today's pair is just inside the rule: 2048 / 1024 allowed, 2048 / 1025 refused.
        assert (await _env(db, "Today edge", memory_mib=2048, work_mib=1024)).work_mib == 1024
        refused_edge = await _refusal(_env(db, "Today over", memory_mib=2048, work_mib=1025))
        assert refused_edge["code"] == "work_space_too_large"
        # Work space alone, against the runner's default memory (2 GiB): refused.
        alone = await _refusal(_env(db, "Alone", work_mib=1536))
        assert alone["code"] == "work_space_too_large"
        # Today's own pair is allowed, stated explicitly.
        assert (await _env(db, "Today", memory_mib=2048, work_mib=1024)).memory_mib == 2048


async def test_the_absolute_bounds_are_refused_with_the_numbers(db):
    with RunnerWorld(db) as world:
        await world.add("Fake box", HealthFake(), **BIG)
        detail = await _refusal(_env(db, "Render env", cpus=65))
        assert detail["code"] == "size_out_of_range" and detail["field"] == "cpus"
        assert "between 1 and 64, got 65" in detail["message"]
        assert (await _refusal(_env(db, "Tiny", memory_mib=512)))["field"] == "memory_mib"


async def test_moving_a_record_to_a_runner_that_cannot_give_its_size_is_refused(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake(), **BIG)
        small = await world.add("Small", HealthFake())
        admin = await _admin(db)
        env = await _env(db, "Render env", cpus=4)
        svc = await _service(db, "Search", cpus=3)
        moved = await _refusal(
            environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(runner_id=small.id)
            )
        )
        assert moved["code"] == "size_exceeds_runner"
        assert (
            moved["message"] == "«Render env» asks for 4 CPUs; "
            "the «Small» sandbox runner allows at most 1 CPU per sandbox. " + ADVICE
        )
        service_moved = await _refusal(
            services_svc.update_service(admin, svc.id, ServicePatch(runner_id=small.id))
        )
        assert "«Search» asks for 3 CPUs" in service_moved["message"]
        # The record stayed where it was.
        assert (await environments_svc.get_execution_environment(env.id)).runner_id is None
        # A record that asks for nothing can always move.
        plain = await _env(db, "Plain")
        done = await environments_svc.update_execution_environment(
            admin, plain.id, ExecutionEnvironmentPatch(runner_id=small.id)
        )
        assert done.runner_id == small.id
        # And moving to a bigger runner works.
        again = await environments_svc.update_execution_environment(
            admin, env.id, ExecutionEnvironmentPatch(runner_id=world.id_of("Alpha"))
        )
        assert again.runner_id == world.id_of("Alpha")


async def test_a_service_asks_for_cpus_and_its_memory_is_bounded_by_the_maximum_too(db):
    with RunnerWorld(db) as world:
        await world.add("Fake box", HealthFake(), **BIG)
        refused = await _refusal(_service(db, "Search", cpus=8))
        assert refused["code"] == "size_exceeds_runner" and refused["field"] == "cpus"
        assert (
            refused["message"] == "«Search» asks for 8 CPUs; "
            "the «Fake box» sandbox runner allows at most 4 CPUs per sandbox. " + ADVICE
        )
        memory = await _refusal(_service(db, "Heavy", memory_mib=16384))
        assert memory["field"] == "memory_mib" and "asks for 16 GiB of memory;" in memory["message"]
        ok = await _service(db, "Search", cpus=4, memory_mib=8192)
        assert ok.cpus == 4
        admin = await _admin(db)
        cleared = await services_svc.update_service(admin, ok.id, ServicePatch(cpus=None))
        assert cleared.cpus is None
        # Not sent: unchanged.
        kept = await services_svc.update_service(
            admin, (await _service(db, "Other", cpus=2)).id, ServicePatch(call_timeout_seconds=30)
        )
        assert kept.cpus == 2


async def test_a_size_is_judged_by_the_runner_it_will_run_on_not_the_default(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())  # the default: today's size
        await world.add("Big", HealthFake(), **BIG)
        env = await _env(db, "Render env", world.id_of("Big"), cpus=4)
        assert env.cpus == 4 and env.runner.display_name == "Big"
        refused = await _refusal(_env(db, "Follower", cpus=4))  # follows Alpha
        assert "«Alpha» sandbox runner allows at most 1 CPU" in refused["message"]


async def test_a_runner_response_ref_carries_the_sizes_for_the_placeholders(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake(), default_cpus=2, default_memory_mib=4096, **BIG)
        env = await _env(db, "Plain")
    ref = env.runner
    assert (ref.default_cpus, ref.default_memory_mib, ref.default_work_mib) == (2, 4096, 1024)
    assert (ref.max_cpus, ref.max_memory_mib, ref.max_work_mib) == (4, 8192, 2048)


# --- host capacity -------------------------------------------------------------------------------


class _HostFake(HealthFake):
    def __init__(self, cpus, memory_mib):
        super().__init__()
        self._host = (cpus, memory_mib)

    async def health(self):
        return HealthResponse(
            status="ok",
            docker="reachable",
            runner_id="alpha-id",
            host_cpus=self._host[0],
            host_memory_mib=self._host[1],
        )


async def test_the_hosts_capacity_is_stored_with_the_check_shown_and_not_enforced(db):
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", _HostFake(16, 65536), max_cpus=64)  # above the host: allowed
        assert row.host_cpus is None
        checked = await sandbox_runners.check_runner(row.id)
        assert (checked.host_cpus, checked.host_memory_mib) == (16, 65536)
        assert checked.max_cpus == 64  # nothing clamped it
        stored = (
            await db.execute(select(SandboxRunner).where(SandboxRunner.id == row.id))
        ).scalar_one()
        await db.refresh(stored)
        assert (stored.host_cpus, stored.host_memory_mib) == (16, 65536)
        # A runner that predates it reports none: the stored value goes with the next check.
        world.fakes[row.id] = HealthFake()
        assert (await sandbox_runners.check_runner(row.id)).host_cpus is None


async def test_a_new_address_forgets_the_hosts_capacity_with_the_rest_of_the_check(db):
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", _HostFake(8, 16384))
        await sandbox_runners.check_runner(row.id)
        changed = await sandbox_runners.update_runner(
            await _admin(db), row.id, SandboxRunnerPatch(base_url="http://localhost:8200")
        )
    assert changed.checked_at is None and changed.host_cpus is None


async def test_the_sizes_do_not_change_a_runner_that_is_only_renamed(db, audit):
    with RunnerWorld(db) as world:
        row = await world.add("Alpha", HealthFake(), **BIG)
        await sandbox_runners.update_runner(
            await _admin(db), row.id, SandboxRunnerPatch(display_name="Alpha 2")
        )
    (changed,) = audit.of(AdminActionType.SANDBOX_RUNNER_UPDATED)
    assert not hasattr(changed, "max_cpus")  # only the name changed
    assert (
        await db.scalar(text("SELECT max_cpus FROM sandbox_runners WHERE id = :i"), {"i": row.id})
        == 4
    )


# --- the in-process dev runner (no row) ----------------------------------------------------------


@pytest.fixture
def dev_runner(monkeypatch):
    """Turns the implicit default on: the in-process dev runner serves every record, with no row.
    Called after the records that existed before it (a record saved with no runner at all is
    judged by none)."""
    from backend.sandbox_runner.client import RunnerEndpoint

    def enable() -> None:
        monkeypatch.setattr(
            sandbox_runners,
            "implicit_endpoint",
            lambda: RunnerEndpoint(None, "Development (in-process)", "http://127.0.0.1:1", "t"),
        )

    return enable


async def test_the_dev_runner_keeps_a_service_above_two_gib_working(db, dev_runner):
    # Services may already ask for up to 16 GiB; the dev runner's memory maximum follows
    # the largest one, as the seed does, so an upgrade does not refuse a saved service.
    big = await _service(db, "Big", memory_mib=4096)
    dev_runner()
    assert big.memory_mib == 4096
    admin = await _admin(db)
    saved = await services_svc.update_service(admin, big.id, ServicePatch(memory_mib=4096))
    assert saved.memory_mib == 4096
    # An environment may ask for memory up to that largest service; not beyond it, and CPUs and
    # the work space stay at today's maximum.
    ok = await _env(db, "Mid", memory_mib=4096, work_mib=1024)
    assert ok.memory_mib == 4096
    over = await _refusal(_env(db, "Over", memory_mib=8192))
    assert over["code"] == "size_exceeds_runner" and over["field"] == "memory_mib"
    assert (
        "«Development (in-process)» sandbox runner allows at most 4 GiB of memory"
        in over["message"]
    )
    assert "runner_id" in over and over["runner_id"] is None
    assert "Raise the runner's maximum" not in over["message"]
    cpus = await _refusal(_env(db, "Wide", cpus=2))
    assert cpus["field"] == "cpus"


async def test_the_dev_runners_memory_maximum_is_two_gib_with_no_larger_service(db, dev_runner):
    await _service(db, "Small", memory_mib=1024, max_concurrent_calls=2)
    dev_runner()
    over = await _refusal(_env(db, "Over", memory_mib=3072))
    assert "allows at most 2 GiB of memory per sandbox" in over["message"]
    assert (await _env(db, "Today", memory_mib=2048)).memory_mib == 2048


async def test_with_no_runner_at_all_the_memory_rule_still_applies(db):
    # No row, no dev runner: nothing judges the maximum, but a work space that leaves under
    # 768 MiB of the memory is refused all the same.
    refused = await _refusal(_env(db, "Tight", memory_mib=1024, work_mib=512))
    assert refused["code"] == "work_space_too_large" and refused["field"] == "work_mib"
    assert "«Tight»" in refused["message"] and "768 MiB" in refused["message"]
    # Today's own size passes, as does one that leaves room.
    assert (await _env(db, "Fine", memory_mib=2048, work_mib=1024)).work_mib == 1024
    assert (await _env(db, "Plain")).work_mib is None
    # A work space alone is judged against today's memory (the default it would get).
    too_big = await _refusal(_env(db, "Wide", work_mib=2048))
    assert too_big["code"] == "work_space_too_large"


# --- the lowering and the PATCH paths -----------------------------------


async def test_lowering_a_maximum_memory_below_a_services_memory_is_refused(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())
        beta = await world.add("Beta", HealthFake(), **BIG)
        await _service(db, "Search", beta.id, memory_mib=6144)
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), beta.id, SandboxRunnerPatch(max_memory_mib=4096)
            )
        )
        assert detail["code"] == "runner_too_small_for_records"
        assert [(r["kind"], r["display_name"]) for r in detail["records"]] == [
            ("service", "Search")
        ]
        assert "«Search» asks for 6 GiB" in detail["message"]
        assert (await sandbox_runners.get_runner(beta.id)).max_memory_mib == 8192


async def test_a_services_memory_patched_above_its_runners_maximum_is_refused(db):
    with RunnerWorld(db) as world:
        await world.add("Alpha", HealthFake())  # the default: 2 GiB at most
        service = await _service(db, "Search")
        refused = await _refusal(
            services_svc.update_service(await _admin(db), service.id, ServicePatch(memory_mib=4096))
        )
        assert refused["code"] == "size_exceeds_runner" and refused["field"] == "memory_mib"
        assert (
            refused["message"]
            == "«Search» asks for 4 GiB of memory; the «Alpha» sandbox runner allows at most "
            "2 GiB of memory per sandbox. " + ADVICE
        )
        assert (await services_svc.get_service(service.id)).memory_mib == service.memory_mib
