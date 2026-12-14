"""A sandbox's size on a REAL Docker daemon.

A sandbox created with 2 CPUs, 3 GiB of memory and a 1.5 GiB ``/work`` through the real
``SandboxService`` and the real container body shows, in ``docker inspect``, ``NanoCpus`` =
2e9, ``Memory`` = ``MemorySwap`` = 3 GiB and the ``/work`` tmpfs at 1.5 GiB, and inside the
container its cgroup's CPU quota (``cpu.max``) and memory limit and ``df /work``. A service
container with 2 CPUs gets the same ``NanoCpus``. One created with no size has today's 1 CPU,
2 GiB and 1 GiB. All of it fits a 4-core, ~8 GB machine: nothing is run in the boxes.

Skips cleanly when no Docker daemon is reachable or the base image is absent and cannot be
pulled. Every container and image it makes is removed at the end.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import uuid

import aiodocker
import pytest
from aiodocker.exceptions import DockerError

from backend.constants import DEFAULT_ENVIRONMENT_BASE_IMAGE
from backend.environments.image import image_hash
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CreateSandboxRequest

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon tests run on Linux", allow_module_level=True)

MIB = 1024 * 1024


async def _prepare() -> str | None:
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        docker = handle.client()
        try:
            await docker.images.inspect(DEFAULT_ENVIRONMENT_BASE_IMAGE)
        except DockerError:
            try:
                await docker.images.pull(DEFAULT_ENVIRONMENT_BASE_IMAGE)
            except DockerError as exc:
                return f"base image {DEFAULT_ENVIRONMENT_BASE_IMAGE} unavailable: {exc}"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


def _request(environment_id: str, digest: str, **extra) -> CreateSandboxRequest:
    return CreateSandboxRequest.model_validate(
        {
            "environment_id": environment_id,
            "definition_hash": digest,
            "session_id": f"s-{uuid.uuid4().hex[:12]}",
            "idle_ttl": 300,
            "max_lifetime": 600,
            **extra,
        }
    )


async def _inspect(sandbox_id: str) -> dict:
    docker = aiodocker.Docker(url=resolve_docker_host())
    try:
        return await (await docker.containers.get(sandbox_id)).show()
    finally:
        await docker.close()


async def _sh(service: SandboxService, sandbox_id: str, script: str) -> str:
    result = await service.exec(sandbox_id, ["/bin/sh", "-c", script], 20)
    assert result.outcome == "completed" and result.exit_code == 0, (result.stdout, result.stderr)
    return result.stdout.strip()


async def _scenario() -> dict:
    docker = aiodocker.Docker(url=resolve_docker_host())
    environment_id = str(uuid.uuid4())
    digest = image_hash(DEFAULT_ENVIRONMENT_BASE_IMAGE, [])
    built = await build_image(
        docker,
        BuildImageRequest(
            environment_id=environment_id,
            image_hash=digest,
            base_image=DEFAULT_ENVIRONMENT_BASE_IMAGE,
            packages=[],
        ),
    )
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    made: list[str] = []
    out: dict = {}
    try:
        assert built.outcome == "succeeded", built.log_tail[-3000:]

        sized = await service.create(
            _request(environment_id, digest, cpus=2, memory_mib=3072, work_mib=1536)
        )
        made.append(sized.sandbox_id)
        host = (await _inspect(sized.sandbox_id))["HostConfig"]
        out["sized"] = {
            "NanoCpus": host["NanoCpus"],
            "Memory": host["Memory"],
            "MemorySwap": host["MemorySwap"],
            "work": host["Tmpfs"]["/work"],
            "tmp": host["Tmpfs"]["/tmp"],
            "nproc": await _sh(service, sized.sandbox_id, "nproc"),
            "df_work_mib": await _sh(
                service, sized.sandbox_id, "df -Pm /work | awk 'NR==2 {print $2}'"
            ),
            "cpu_max": await _sh(service, sized.sandbox_id, "cat /sys/fs/cgroup/cpu.max"),
            "memory_max": await _sh(service, sized.sandbox_id, "cat /sys/fs/cgroup/memory.max"),
            "stats": await service.stats(sized.sandbox_id),
        }

        plain = await service.create(_request(environment_id, digest))
        made.append(plain.sandbox_id)
        host = (await _inspect(plain.sandbox_id))["HostConfig"]
        out["plain"] = {
            "NanoCpus": host["NanoCpus"],
            "Memory": host["Memory"],
            "work": host["Tmpfs"]["/work"],
            "df_work_mib": await _sh(
                service, plain.sandbox_id, "df -Pm /work | awk 'NR==2 {print $2}'"
            ),
        }

        box = await service.create(
            _request(environment_id, digest, service={"max_concurrent_calls": 1, "cpus": 2})
        )
        made.append(box.sandbox_id)
        host = (await _inspect(box.sandbox_id))["HostConfig"]
        out["service"] = {"NanoCpus": host["NanoCpus"], "Memory": host["Memory"]}
        return out
    finally:
        for sandbox_id in made:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.aclose()
        with contextlib.suppress(DockerError):
            await docker.images.delete(built.image, force=True)
        await docker.close()


def test_a_sandbox_gets_the_cpus_memory_and_work_space_it_is_created_with():
    results = asyncio.run(_scenario())

    sized = results["sized"]
    assert sized["NanoCpus"] == 2_000_000_000
    assert sized["Memory"] == sized["MemorySwap"] == 3072 * MIB  # no swap
    assert f"size={1536 * MIB}," in sized["work"] and sized["work"].startswith("rw,")
    assert f"size={256 * MIB}," in sized["tmp"]  # /tmp is not a setting
    # Inside the container: the cgroup holds the quota and the limit, and /work is 1.5 GiB.
    assert sized["cpu_max"].split()[0] == "200000" and sized["cpu_max"].split()[1] == "100000"
    assert sized["memory_max"] == str(3072 * MIB)
    # `nproc` counts the CPUs the process may be scheduled on, not the CFS quota NanoCpus sets, so
    # it still shows this host's cores: the limit is the quota above (200000 per 100000 = 2 CPUs).
    assert int(sized["nproc"]) >= 2
    assert sized["df_work_mib"] == "1536"
    # The View page's limits are read back from the container, not a constant.
    assert sized["stats"].cpu_limit_cores == 2.0
    assert sized["stats"].memory_limit_bytes == 3072 * MIB

    plain = results["plain"]
    assert plain["NanoCpus"] == 1_000_000_000 and plain["Memory"] == 2048 * MIB
    assert f"size={1024 * MIB}," in plain["work"] and plain["df_work_mib"] == "1024"

    assert results["service"]["NanoCpus"] == 2_000_000_000
    assert results["service"]["Memory"] == 2048 * MIB  # a service's own memory is kept
