"""GPU sandboxes on a REAL Docker daemon that has no GPU.

The test machine has no GPU, so nothing here hands a sandbox one. What a real daemon can show:

* a sandbox with no GPU request reaches Docker exactly as before: ``docker inspect`` has no
  ``DeviceRequests``, no ``Devices``, no ``GroupAdd`` and no ``collhive.gpu`` label, and the
  hardening is intact;
* the boot check really runs probe containers and refuses on this GPU-less host, naming Docker's
  own reason (an NVIDIA probe: Docker has no ``nvidia`` device driver, which also shows Docker
  parsed the ``DeviceRequests`` body; an AMD or Intel probe: the device nodes do not
  exist; ``all`` finds none), and every probe container is removed afterwards.

Skips cleanly when no Docker daemon is reachable or the base image is absent and cannot be
pulled. Everything it makes is removed at the end. What a GPU does inside a sandbox is not here
(see ARCHITECTURE.md, GPU sandboxes).
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import uuid

import aiodocker
import pytest
from aiodocker.exceptions import DockerError

from backend.constants import DEFAULT_ENVIRONMENT_BASE_IMAGE, ENVIRONMENT_LABEL_RUNNER_ID
from backend.environments.image import image_hash
from backend.sandbox_runner.config import parse_gpu_setting, resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.gpus import GpuCheckError
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CreateSandboxRequest

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon tests run on Linux", allow_module_level=True)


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


async def _container_ids(runner_id: str) -> set[str]:
    """The containers of THIS test's runner only: on a shared daemon other tests' sandboxes come
    and go meanwhile, so a daemon-wide listing is never a fair "what did we leave" (the same
    family of problem)."""
    docker = aiodocker.Docker(url=resolve_docker_host())
    try:
        found = await docker.containers.list(
            all=True, filters={"label": [f"{ENVIRONMENT_LABEL_RUNNER_ID}={runner_id}"]}
        )
        return {c.id for c in found}
    finally:
        await docker.close()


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
    runner_id = f"test-{uuid.uuid4().hex[:8]}"

    def service(gpus: str) -> SandboxService:
        return SandboxService(
            DockerHandle(resolve_docker_host()),
            runtime="runc",
            max_output_bytes=256 * 1024,
            runner_id=runner_id,
            gpu_setting=parse_gpu_setting(gpus),
        )

    out: dict = {}
    made: list[str] = []
    plain_service = service("none")
    try:
        assert built.outcome == "succeeded", built.log_tail[-3000:]
        before = await _container_ids(runner_id)
        info = await plain_service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": environment_id,
                    "definition_hash": digest,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 300,
                    "max_lifetime": 600,
                }
            )
        )
        made.append(info.sandbox_id)
        inspect = await (await docker.containers.get(info.sandbox_id)).show()
        out["host"] = inspect["HostConfig"]
        out["labels"] = inspect["Config"]["Labels"]
        out["gpu_id"] = info.gpu_id
        out["user"] = inspect["Config"]["User"]

        for key, setting in (
            ("nvidia", "nvidia:0"),
            ("amd", "amd:renderD129"),
            ("intel", "intel:renderD128"),
            ("all", "all"),
        ):
            checked = service(setting)
            try:
                with pytest.raises(GpuCheckError) as raised:
                    await checked.verify_gpus()
                out[key] = str(raised.value)
            finally:
                await checked.aclose()
        out["leftover"] = (await _container_ids(runner_id)) - before - set(made)
        return out
    finally:
        for sandbox_id in made:
            with contextlib.suppress(Exception):
                await plain_service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await plain_service.aclose()
        with contextlib.suppress(DockerError):
            await docker.images.delete(built.image, force=True)
        await docker.close()


def test_no_gpu_request_reaches_docker_unchanged_and_the_boot_check_refuses_without_a_gpu():
    results = asyncio.run(_scenario())

    host = results["host"]
    assert not host.get("DeviceRequests") and not host.get("Devices") and not host.get("GroupAdd")
    assert "collhive.gpu" not in results["labels"] and results["gpu_id"] is None
    assert host["CapDrop"] == ["ALL"] and host["SecurityOpt"] == ["no-new-privileges"]
    assert host["ReadonlyRootfs"] is True and results["user"] == "65534:65534"

    # The real boot check: each setting refuses here, with the reason Docker gave.
    assert "nvidia:0 failed its check" in results["nvidia"]
    assert "could not select device driver" in results["nvidia"]
    assert "Container Toolkit" in results["nvidia"]
    assert "amd:renderD129 failed its check" in results["amd"]
    assert "intel:renderD128 failed its check" in results["intel"]
    assert "no such file or directory" in results["intel"]
    assert "i915 or xe" in results["intel"] and "WSL2" in results["intel"]
    assert "=all found no GPU" in results["all"]
    assert results["leftover"] == set(), "a probe container was left behind"
