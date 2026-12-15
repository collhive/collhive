"""A service's data folder, measured and locked, on a REAL Docker daemon.

The image is built through the real build path, the sandboxes are created by the real
`SandboxService` and every call goes through the real `call` route as its own pool uid:

- a service writes past its limit; the runner's sweep measures the volume (Docker's
  `system/df?type=volume`) and removes the sandbox that mounts it read-write; the NEXT call runs in
  a sandbox that mounts the folder read-only: it still reads its data, a write fails with EROFS,
  and `COLLHIVE_DATA_READONLY=1` is in its environment (and is not in a writable one);
- raising the size (the next create carries the new limit) mounts it read-write again;
- deleting the service's stored data (its sandboxes removed, then the volume) leaves an empty
  folder for the next call;
- the listing the backend pulls reports usage, limit and lock state.

NOT RUN on the host this was written on (no access to the Docker socket): it runs in CI. Skips
cleanly when no Docker daemon is reachable or the base image is absent and cannot be pulled.
Every container, volume and image it makes is removed at the end.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import uuid

import aiodocker
import pytest
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    SERVICE_DATA_LABEL_READONLY,
    SERVICE_RUNTIME_VERSION,
)
from backend.environments.image import image_hash
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CallRequest, CreateSandboxRequest
from backend.tests.integration.test_service_call_limits_docker import CONTEXT, LIMITS

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)

SOURCE = '''
import errno
import os
from collhive import tool

def _dir():
    return os.environ["COLLHIVE_DATA_DIR"]

@tool
def fill(context, name: str, megabytes: int):
    """Write a file of the given size (random bytes, so nothing compresses)."""
    with open(os.path.join(_dir(), name), "wb") as handle:
        for _ in range(megabytes):
            handle.write(os.urandom(1024 * 1024))
    return {"written": megabytes}

@tool
def try_write(context, name: str, text: str):
    """Try to write a small file; report the outcome instead of failing."""
    try:
        with open(os.path.join(_dir(), name), "w") as handle:
            handle.write(text)
    except OSError as exc:
        return {"ok": False, "errno": exc.errno, "erofs": exc.errno == errno.EROFS,
                "readonly_env": os.environ.get("COLLHIVE_DATA_READONLY")}
    return {"ok": True, "readonly_env": os.environ.get("COLLHIVE_DATA_READONLY")}

@tool
def list_files(context):
    """The files of the data folder and the read-only variable."""
    return {"files": sorted(os.listdir(_dir())),
            "readonly_env": os.environ.get("COLLHIVE_DATA_READONLY")}
'''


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


class _World:
    def __init__(self, service: SandboxService, environment_id: str, digest: str) -> None:
        self.service = service
        self.environment_id = environment_id
        self.digest = digest
        self.sandboxes: list[str] = []

    async def create(self, service_id: str, size_mb: int) -> str:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": self.environment_id,
                    "definition_hash": self.digest,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {
                        "max_concurrent_calls": 2,
                        "memory_mib": 2048,
                        "storage": {"service_id": service_id, "size_mb": size_mb},
                    },
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        await self.service.write_file(info.sandbox_id, "/work/service.py", SOURCE.encode())
        return info.sandbox_id

    async def call(self, sandbox_id: str, tool: str, **args) -> dict:
        response = await self.service.call(
            sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": {"tool": tool, "args": args, "context": CONTEXT, "limits": LIMITS},
                    "timeout_seconds": 120,
                    "runtime": "python",
                }
            ),
        )
        await self.service.settle()
        assert response.outcome == "completed", (response.stdout, response.stderr)
        document = json.loads(response.stdout.strip().splitlines()[-1])
        assert document["ok"] is True, document
        return document["result"]


async def _gone(docker: aiodocker.Docker, sandbox_id: str) -> bool:
    try:
        await docker.containers.get(sandbox_id)
    except DockerError as exc:
        if exc.status == 404:
            return True
        raise
    return False


async def _scenario() -> dict:
    docker = aiodocker.Docker(url=resolve_docker_host())
    environment_id = str(uuid.uuid4())
    kwargs = {
        "python_enabled": True,
        "node_enabled": False,
        "service_runtime_version": SERVICE_RUNTIME_VERSION,
    }
    digest = image_hash(DEFAULT_ENVIRONMENT_BASE_IMAGE, [], **kwargs)
    built = await build_image(
        docker,
        BuildImageRequest(
            environment_id=environment_id,
            image_hash=digest,
            base_image=DEFAULT_ENVIRONMENT_BASE_IMAGE,
            packages=[],
            **kwargs,
        ),
    )
    runner_id = f"test-{uuid.uuid4().hex[:8]}"
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=runner_id,
    )
    world = _World(service, environment_id, digest)
    service_id = str(uuid.uuid4())
    seen: dict = {}
    try:
        assert built.outcome == "succeeded", built.log_tail[-3000:]
        # --- a 16 MB folder, written to 20 MB ------------------------------------------
        first = await world.create(service_id, 16)
        seen["writable_first"] = await world.call(first, "try_write", name="a.txt", text="a")
        await world.call(first, "fill", name="big.bin", megabytes=20)
        # --- the sweep measures it and recycles the sandbox that mounts it read-write ---
        await service.sweep()
        seen["first_removed_by_sweep"] = await _gone(docker, first)
        seen["listing_locked"] = (await service.service_data()).model_dump()
        # --- the next call gets a read-only folder --------------------------------------
        second = await world.create(service_id, 16)
        shown = await (await docker.containers.get(second)).show()
        seen["second_mount_rw"] = shown["Mounts"][0]["RW"]
        seen["second_label"] = shown["Config"]["Labels"].get(SERVICE_DATA_LABEL_READONLY)
        seen["locked_write"] = await world.call(second, "try_write", name="b.txt", text="b")
        seen["locked_read"] = await world.call(second, "list_files")
        # --- raising the size: the next create carries it -------------------------------
        await service.remove(second)
        third = await world.create(service_id, 64)
        seen["third_mount_rw"] = (await (await docker.containers.get(third)).show())["Mounts"][0][
            "RW"
        ]
        seen["raised_write"] = await world.call(third, "try_write", name="c.txt", text="c")
        # --- deleting the stored data -----------------------------------------------------
        await service.remove(third)
        seen["removed"] = (await service.remove_service_data(service_id)).removed
        fourth = await world.create(service_id, 64)
        seen["after_delete"] = await world.call(fourth, "list_files")
        return seen
    finally:
        with contextlib.suppress(Exception):
            await service.settle()
        for sandbox_id in world.sandboxes:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.remove_service_data(service_id)
        with contextlib.suppress(Exception):
            await service.aclose()
        with contextlib.suppress(DockerError):
            await docker.images.delete(built.image, force=True)
        await docker.close()


@pytest.fixture(scope="module")
def seen() -> dict:
    return asyncio.run(_scenario())


def test_a_writable_folder_has_no_readonly_variable(seen):
    assert seen["writable_first"] == {"ok": True, "readonly_env": None}


def test_the_sweep_measured_the_volume_and_removed_the_sandbox_that_mounted_it_read_write(seen):
    assert seen["first_removed_by_sweep"] is True
    (volume,) = seen["listing_locked"]["volumes"]
    assert volume["used_bytes"] >= 20 * 1024 * 1024
    # No sandbox mounts it now: the lock is computed from the measurement and the remembered limit.
    assert volume["limit_mb"] == 16 and volume["locked"] is True


def test_the_next_call_gets_the_folder_read_only_and_can_read_but_not_write(seen):
    assert seen["second_mount_rw"] is False
    assert seen["second_label"] == "1"
    assert seen["locked_write"]["ok"] is False
    assert seen["locked_write"]["erofs"] is True
    assert seen["locked_write"]["readonly_env"] == "1"
    assert seen["locked_read"]["files"] == ["a.txt", "big.bin"]
    assert seen["locked_read"]["readonly_env"] == "1"


def test_raising_the_size_makes_the_folder_writable_again(seen):
    assert seen["third_mount_rw"] is True
    assert seen["raised_write"] == {"ok": True, "readonly_env": None}


def test_deleting_the_stored_data_leaves_an_empty_writable_folder(seen):
    assert seen["removed"] is True
    assert seen["after_delete"] == {"files": [], "readonly_env": None}
