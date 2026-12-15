"""A service's persistent data folder on a REAL Docker daemon.

The image is built through the real build path, the sandbox is created by the real
`SandboxService` (the real container body, the real volume and its init container) and every call
goes through the real `call` route, as its own pool uid:

- data one call writes in ``COLLHIVE_DATA_DIR`` is read AND rewritten by the next call, which runs
  under a DIFFERENT uid (the folder is shared through its group: setgid, mode 2770);
- the data survives the container's removal and a new container (a new version, a restart) reads
  it; the uid cleanup after every call never touches it; the idle sweep never removes the volume;
- two services never see each other's data (one volume each);
- a service without a folder has no mount and no ``COLLHIVE_DATA_DIR``;
- removing the service's data removes the volume - and is refused while a sandbox still has it.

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
    SERVICE_DATA_GID,
    SERVICE_RUNTIME_VERSION,
)
from backend.environments.image import image_hash
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxRequestError, SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CallRequest, CreateSandboxRequest
from backend.sandbox_runner.service_data import service_data_volume_name
from backend.tests.integration.test_service_call_limits_docker import CONTEXT, LIMITS

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)

SOURCE = '''
import os
from collhive import tool

def _dir():
    return os.environ.get("COLLHIVE_DATA_DIR")

@tool
def write(context, name: str, text: str):
    """Write a file in the data folder (replacing it)."""
    with open(os.path.join(_dir(), name), "w") as handle:
        handle.write(text)
    return {"uid": os.getuid(), "umask_mode": oct(os.stat(os.path.join(_dir(), name)).st_mode)}

@tool
def append(context, name: str, text: str):
    """Add to a file written by another call: read AND write across uids."""
    path = os.path.join(_dir(), name)
    with open(path) as handle:
        before = handle.read()
    with open(path, "a") as handle:
        handle.write(text)
    return {"uid": os.getuid(), "before": before}

@tool
def read(context, name: str):
    """Read a file of the data folder."""
    with open(os.path.join(_dir(), name)) as handle:
        return {"uid": os.getuid(), "text": handle.read()}

@tool
def inspect(context):
    """What the call sees of its data folder."""
    path = _dir()
    info = {"env": path, "groups": os.getgroups(), "uid": os.getuid()}
    if path and os.path.isdir(path):
        stat = os.stat(path)
        info.update(mode=oct(stat.st_mode & 0o7777), gid=stat.st_gid)
        info["files"] = sorted(os.listdir(path))
    else:
        info["files"] = None
    return info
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

    async def create(self, service_id: str | None) -> str:
        storage = {"service_id": service_id, "size_mb": 64} if service_id else None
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
                        **({"storage": storage} if storage else {}),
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
                    "timeout_seconds": 60,
                    "runtime": "python",
                }
            ),
        )
        # The uid cleanup runs after the answer: wait for it, so the next call is the one after
        # a cleanup (which must have left the folder alone).
        await self.service.settle()
        assert response.outcome == "completed", (response.stdout, response.stderr)
        document = json.loads(response.stdout.strip().splitlines()[-1])
        assert document["ok"] is True, document
        return document["result"]


async def _volume_exists(docker: aiodocker.Docker, name: str) -> bool:
    try:
        await docker.volumes.get(name)
    except DockerError as exc:
        if exc.status == 404:
            return False
        raise
    return True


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
    service_a, service_b = str(uuid.uuid4()), str(uuid.uuid4())
    seen: dict = {}
    try:
        assert built.outcome == "succeeded", built.log_tail[-3000:]
        # --- service A, first container -------------------------------------------------
        first = await world.create(service_a)
        seen["inspect"] = await world.call(first, "inspect")
        seen["write"] = await world.call(first, "write", name="notes.txt", text="one\n")
        # The next call runs as ANOTHER uid and reads AND rewrites what the first wrote.
        seen["append"] = await world.call(first, "append", name="notes.txt", text="two\n")
        seen["read_after_append"] = await world.call(first, "read", name="notes.txt")
        shown = await (await docker.containers.get(first)).show()
        seen["mounts"] = shown["Mounts"]
        seen["group_add"] = shown["HostConfig"].get("GroupAdd")
        # --- the container goes away: the data stays ------------------------------------
        await service.remove(first)
        seen["volume_after_remove"] = await _volume_exists(
            docker, service_data_volume_name(service_a)
        )
        # The idle sweep (nothing here is expired, and it never names a volume anyway).
        await service.sweep()
        seen["volume_after_sweep"] = await _volume_exists(
            docker, service_data_volume_name(service_a)
        )
        # A new container (a new version, a restart) reads it.
        second = await world.create(service_a)
        seen["read_in_new_container"] = await world.call(second, "read", name="notes.txt")
        # --- service B: its own volume, its own data ------------------------------------
        other = await world.create(service_b)
        seen["b_inspect"] = await world.call(other, "inspect")
        # --- a service without a folder --------------------------------------------------
        plain = await world.create(None)
        seen["plain_inspect"] = await world.call(plain, "inspect")
        shown_plain = await (await docker.containers.get(plain)).show()
        seen["plain_mounts"] = shown_plain["Mounts"]
        seen["plain_group_add"] = shown_plain["HostConfig"].get("GroupAdd")
        # --- removing the data -----------------------------------------------------------
        with pytest.raises(SandboxRequestError) as in_use:
            await service.remove_service_data(service_a)
        seen["in_use_status"] = in_use.value.status
        await service.remove(second)
        seen["removed_a"] = (await service.remove_service_data(service_a)).removed
        seen["volume_a_after_delete"] = await _volume_exists(
            docker, service_data_volume_name(service_a)
        )
        seen["volume_b_after_delete_of_a"] = await _volume_exists(
            docker, service_data_volume_name(service_b)
        )
        seen["removed_a_again"] = (await service.remove_service_data(service_a)).removed
        return seen
    finally:
        with contextlib.suppress(Exception):
            await service.settle()
        for sandbox_id in world.sandboxes:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        for service_id in (service_a, service_b):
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


def test_the_folder_is_shared_by_group_with_setgid_and_no_access_for_others(seen):
    info = seen["inspect"]
    assert info["env"] == "/data"
    assert info["mode"] == "0o2770"
    assert info["gid"] == SERVICE_DATA_GID
    assert SERVICE_DATA_GID in info["groups"]
    assert seen["group_add"] == [str(SERVICE_DATA_GID)]


def test_a_file_one_call_writes_is_read_and_rewritten_by_the_next_call_under_another_uid(seen):
    assert seen["write"]["uid"] != seen["append"]["uid"], "the pool gave the same uid twice"
    assert seen["append"]["before"] == "one\n"
    assert seen["read_after_append"]["text"] == "one\ntwo\n"
    # umask 007: group-writable, nothing for others.
    assert seen["write"]["umask_mode"].endswith("660")


def test_the_data_survives_the_removal_of_the_container_the_sweep_and_a_new_container(seen):
    assert seen["volume_after_remove"] is True
    assert seen["volume_after_sweep"] is True
    assert seen["read_in_new_container"]["text"] == "one\ntwo\n"


def test_the_uid_cleanup_left_the_files_of_the_uids_that_wrote_them(seen):
    # `append` ran after the cleanup of the uid that wrote the file (owned by that uid).
    assert seen["append"]["before"] == "one\n"


def test_two_services_never_see_each_others_data(seen):
    assert seen["b_inspect"]["files"] == []
    assert seen["read_in_new_container"]["text"] == "one\ntwo\n"


def test_a_service_without_a_folder_has_no_mount_and_no_variable(seen):
    assert seen["plain_mounts"] == []
    assert seen["plain_group_add"] is None
    assert seen["plain_inspect"]["env"] is None and seen["plain_inspect"]["files"] is None


def test_the_one_mount_of_a_service_with_a_folder_is_its_own_named_volume(seen):
    assert len(seen["mounts"]) == 1
    (mount,) = seen["mounts"]
    assert mount["Type"] == "volume" and mount["Destination"] == "/data" and mount["RW"] is True
    assert mount["Name"].startswith("collhive-svc-data-")


def test_deleting_the_services_data_removes_its_volume_and_only_when_nothing_mounts_it(seen):
    assert seen["in_use_status"] == 409
    assert seen["removed_a"] is True
    assert seen["volume_a_after_delete"] is False
    assert seen["volume_b_after_delete_of_a"] is True, "another service's volume is untouched"
    assert seen["removed_a_again"] is False
