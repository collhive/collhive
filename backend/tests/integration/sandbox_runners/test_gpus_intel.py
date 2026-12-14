"""Intel GPUs on the CollHive side (migration 0190): an Intel GPU is one more vendor of
#the GPU sandboxes. The dedicated rule and the "reports no Intel GPU" refusal hold on every path,
`any` includes Intel, the busy line has its Intel form, and an integrated GPU's missing memory
survives the stored report. The runner is a fake, as in test_gpus.py."""

from __future__ import annotations

import pytest
from backend.schemas.execution_environments import ExecutionEnvironmentPatch
from backend.schemas.sandbox_runners import SandboxRunnerPatch
from backend.services import execution_environments as environments_svc
from backend.services import sandbox_gpus, sandbox_runners
from backend.tests.fixtures.runners import RunnerWorld
from backend.tests.integration.sandbox_runners.test_gpus import (
    L4,
    MI210,
    _admin,
    _build_all,
    _caller,
    _conflict,
    _env,
    _gpu,
    _gpu_runner,
    _refusal,
    _sessions,
)
from backend.tests.integration.sandbox_runners.test_health import HealthFake
from pydantic_ai import ModelRetry
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

# An integrated GPU reports no memory (it uses the host's).
IGPU = {
    "id": "intel:renderD128",
    "vendor": "intel",
    "model": "Intel GPU 0x46a6",
    "memory_mib": None,
}
ARC = {"id": "intel:renderD129", "vendor": "intel", "model": "Intel GPU 0x56a0", "memory_mib": None}


async def test_the_report_keeps_the_intel_vendor_and_a_null_memory(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Intel box", gpus=(IGPU,))
        checked = await sandbox_runners.check_runner(row.id)
    (gpu,) = checked.gpus
    assert (gpu.id, gpu.vendor, gpu.memory_mib) == ("intel:renderD128", "intel", None)
    assert gpu.model == "Intel GPU 0x46a6"


async def test_an_intel_gpu_is_matched_by_intel_and_by_any_and_by_nothing_else(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Intel box", gpus=(IGPU,))
        assert (await _env(db, "A", row.id, gpu="intel")).gpu == "intel"
        assert (await _env(db, "B", row.id, gpu="any")).gpu == "any"
        for kind, name in (("nvidia", "NVIDIA"), ("amd", "AMD")):
            refusal = await _refusal(_env(db, f"C-{kind}", row.id, gpu=kind))
            assert refusal["message"].startswith(f"«Intel box» reports no {name} GPU.")


async def test_intel_asked_of_a_runner_without_one_says_no_intel_gpu(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box", gpus=(L4, MI210))
        refusal = await _refusal(_env(db, "A", row.id, gpu="intel"))
        assert refusal["code"] == "runner_has_no_gpu" and refusal["field"] == "gpu"
        assert refusal["message"].startswith("«Render box» reports no Intel GPU.")


async def test_a_runner_with_no_flag_is_refused_for_intel_whatever_it_reports(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Shared", gpus=(IGPU,), dedicated=False)
        for kind in ("intel", "any"):
            refusal = await _refusal(_env(db, f"E-{kind}", row.id, gpu=kind))
            assert refusal["code"] == "runner_not_dedicated", kind


async def test_a_patch_and_a_move_are_judged_for_intel(db):
    with RunnerWorld(db) as world:
        _fake, gpu_row = await _gpu_runner(db, world, "Intel box", gpus=(IGPU,))
        await world.add("Other box", HealthFake())
        admin = await _admin(db)
        env = await _env(db, "Env", gpu_row.id, gpu="intel")
        moved = await _refusal(
            environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(runner_id=world.id_of("Other box"))
            )
        )
        assert moved["message"].startswith("«Other box» is not dedicated")
        nvidia = await _refusal(
            environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(gpu="nvidia")
            )
        )
        assert nvidia["message"].startswith("«Intel box» reports no NVIDIA GPU.")
        other = await _gpu_runner(db, world, "Nvidia box", gpus=(L4,))
        refused = await _refusal(
            environments_svc.update_execution_environment(
                admin, env.id, ExecutionEnvironmentPatch(runner_id=other[1].id)
            )
        )
        assert refused["message"].startswith("«Nvidia box» reports no Intel GPU.")


async def test_clearing_dedicated_is_refused_while_an_environment_asks_for_intel(db):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Intel box", gpus=(IGPU,))
        await _env(db, "Intel env", row.id, gpu="intel")
        detail = await _conflict(
            sandbox_runners.update_runner(
                await _admin(db), row.id, SandboxRunnerPatch(dedicated=False)
            )
        )
        assert detail["code"] == "runner_needed_for_gpu" and "«Intel env»" in detail["message"]


async def test_a_start_is_refused_when_the_runner_lost_its_flag_or_its_intel_gpu(db):
    with RunnerWorld(db) as world:
        fake, row = await _gpu_runner(db, world, "Intel box", gpus=(IGPU,))
        env = await _env(db, "Env", row.id, gpu="intel")
        await _build_all()
        fake.gpus = []
        await sandbox_runners.check_runner(row.id)
        with pytest.raises(ModelRetry) as refused:
            await (await _caller(db, env)).exec()
        assert "«Intel box» reports no Intel GPU." in str(refused.value)
        assert fake.created == [] and await _sessions(db, env.id) == []
        fake.gpus = [_gpu(IGPU)]
        await sandbox_runners.check_runner(row.id)
        await db.execute(
            text("UPDATE sandbox_runners SET dedicated = false WHERE id = :i"), {"i": row.id}
        )
        with pytest.raises(ModelRetry) as no_flag:
            await (await _caller(db, env)).exec()
        assert "«Intel box» is not dedicated to GPU sandboxes." in str(no_flag.value)
        assert fake.created == []


@pytest.mark.parametrize(
    ("gpus", "kind", "line"),
    [
        (
            (IGPU,),
            "intel",
            "The only Intel GPU on «Render box» is in use; try again when a session ends.",
        ),
        (
            (IGPU, ARC),
            "intel",
            "All 2 Intel GPUs on «Render box» are in use; try again when a session ends.",
        ),
        (
            (IGPU, ARC),
            "any",
            "All 2 GPUs on «Render box» are in use; try again when a session ends.",
        ),
        (
            (L4, IGPU),
            "any",
            "All 2 GPUs on «Render box» are in use; try again when a session ends.",
        ),
        (
            (L4, IGPU),
            "intel",
            "The only Intel GPU on «Render box» is in use; try again when a session ends.",
        ),
        (
            (L4, IGPU),
            "nvidia",
            "The only NVIDIA GPU on «Render box» is in use; try again when a session ends.",
        ),
        (
            (L4,),
            "intel",
            "Every Intel GPU on «Render box» is in use; try again when a session ends.",
        ),
    ],
)
async def test_the_busy_line_has_an_intel_form(db, gpus, kind, line):
    with RunnerWorld(db) as world:
        _fake, row = await _gpu_runner(db, world, "Render box", gpus=gpus)
        assert await sandbox_gpus.busy_message(row.id, kind) == line
