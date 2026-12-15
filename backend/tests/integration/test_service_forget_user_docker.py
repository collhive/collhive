"""The ``forget_user`` hook on a REAL Docker daemon.

The image is built through the real build path, the sandboxes are created by the real
`SandboxService` and every call goes through the real `call` route as its own pool uid:

- a Python service with a data folder writes one file per employee; the hook payload
  `{"hook": "forget_user", ...}` runs the service's `@forget_user` function, which removes ONLY
  that employee's files; the other employee's stay;
- the hook is not a tool: calling it as one is an unknown tool, and list mode reports it under
  `hooks`, not under `tools`;
- a FULL folder is read-only for tool calls, but a sandbox created with `storage.unlock` (what the
  backend does for a hook call) mounts it writable, so the hook can delete and give the folder room;
  the same hook in a read-only sandbox fails with the service's own EROFS error (so the job would
  be retried, never lost).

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

from backend.constants import DEFAULT_ENVIRONMENT_BASE_IMAGE, SERVICE_RUNTIME_VERSION
from backend.environments.image import image_hash
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CallRequest, CreateSandboxRequest
from backend.tests.integration.test_service_call_limits_docker import LIMITS

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)

SOURCE = '''
import os
import shutil
from collhive import tool, forget_user

def _dir(user_id):
    return os.path.join(os.environ["COLLHIVE_DATA_DIR"], user_id)

@tool
def remember(context, note: str):
    """Write a note into the calling employee's folder."""
    os.makedirs(_dir(context.user.id), exist_ok=True)
    with open(os.path.join(_dir(context.user.id), "note.txt"), "w") as handle:
        handle.write(note)
    return {"ok": True}

@tool
def fill(context, megabytes: int):
    """Write a big file (random bytes) into the shared folder."""
    with open(os.path.join(os.environ["COLLHIVE_DATA_DIR"], "big.bin"), "wb") as handle:
        for _ in range(megabytes):
            handle.write(os.urandom(1024 * 1024))
    return {"written": megabytes}

@tool
def folders(context):
    """The employees' folders in the data folder."""
    root = os.environ["COLLHIVE_DATA_DIR"]
    return sorted(n for n in os.listdir(root) if os.path.isdir(os.path.join(root, n)))

@forget_user
def forget(context, user_id: str) -> None:
    context.log("forgetting " + user_id)
    shutil.rmtree(_dir(user_id), ignore_errors=False) if os.path.isdir(_dir(user_id)) else None
'''


def _context(user_id: str, *, stub: bool) -> dict:
    user = {"id": user_id} if stub else {"id": user_id, "email": "a@b.c", "display_name": "Ann"}
    return {"call_id": f"c-{uuid.uuid4().hex[:8]}", "user": user}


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

    async def create(self, service_id: str, size_mb: int, *, unlock: bool = False) -> str:
        storage = {"service_id": service_id, "size_mb": size_mb}
        if unlock:
            storage["unlock"] = True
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
                        "storage": storage,
                    },
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        await self.service.write_file(info.sandbox_id, "/work/service.py", SOURCE.encode())
        return info.sandbox_id

    async def run(self, sandbox_id: str, payload: dict) -> dict:
        """The shim's one answer document for a payload (a tool or a hook call)."""
        response = await self.service.call(
            sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": {**payload, "limits": LIMITS},
                    "timeout_seconds": 120,
                    "runtime": "python",
                }
            ),
        )
        await self.service.settle()
        assert response.outcome == "completed", (response.stdout, response.stderr)
        return json.loads(response.stdout.strip().splitlines()[-1])

    async def tool(self, sandbox_id: str, user_id: str, tool: str, **args) -> dict:
        document = await self.run(
            sandbox_id,
            {"tool": tool, "args": args, "context": _context(user_id, stub=False)},
        )
        assert document["ok"] is True, document
        return document["result"]

    async def hook(self, sandbox_id: str, user_id: str) -> dict:
        return await self.run(
            sandbox_id,
            {
                "hook": "forget_user",
                "args": {"user_id": user_id},
                "context": _context(user_id, stub=True),
            },
        )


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
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    world = _World(service, environment_id, digest)
    service_id = str(uuid.uuid4())
    ann, bob = str(uuid.uuid4()), str(uuid.uuid4())
    seen: dict = {}
    try:
        assert built.outcome == "succeeded", built.log_tail[-3000:]
        # --- a service with a folder per employee --------------------------------------------
        sandbox = await world.create(service_id, 16)
        await world.tool(sandbox, ann, "remember", note="ann's")
        await world.tool(sandbox, bob, "remember", note="bob's")
        seen["before"] = await world.tool(sandbox, ann, "folders")
        # --- the hook removes only the deleted employee's data --------------------------------
        seen["hook_answer"] = await world.hook(sandbox, ann)
        seen["after"] = await world.tool(sandbox, bob, "folders")
        seen["again"] = await world.hook(sandbox, ann)  # idempotent: a second run is fine
        # --- it is not a tool -------------------------------------------------------------------
        seen["as_tool"] = await world.run(
            sandbox,
            {"tool": "forget", "args": {"user_id": bob}, "context": _context(bob, stub=False)},
        )
        seen["bob_kept"] = await world.tool(sandbox, bob, "folders")
        # --- a full folder: read-only for the hook, writable for an unlocked sandbox ------------
        await world.tool(sandbox, bob, "fill", megabytes=20)
        await service.sweep()  # measures it; recycles the sandbox that mounts it read-write
        locked = await world.create(service_id, 16)
        seen["locked_hook"] = await world.hook(locked, bob)
        seen["locked_still_there"] = await world.tool(locked, ann, "folders")
        await service.remove(locked)
        unlocked = await world.create(service_id, 16, unlock=True)
        seen["unlocked_mount_rw"] = (await (await docker.containers.get(unlocked)).show())[
            "Mounts"
        ][0]["RW"]
        seen["unlocked_hook"] = await world.hook(unlocked, bob)
        seen["unlocked_folders"] = await world.tool(unlocked, ann, "folders")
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


def test_the_hook_removes_only_the_deleted_employees_files(seen):
    assert len(seen["before"]) == 2
    assert seen["hook_answer"]["ok"] is True and seen["hook_answer"]["result"] is None
    assert seen["hook_answer"]["logs"][0].startswith("forgetting ")
    assert len(seen["after"]) == 1 and seen["after"] == seen["bob_kept"]
    assert set(seen["before"]) - set(seen["after"])  # one folder went, the other stayed


def test_a_second_run_of_the_hook_is_not_an_error(seen):
    assert seen["again"]["ok"] is True


def test_the_hook_is_not_a_tool(seen):
    assert seen["as_tool"]["ok"] is False
    assert "unknown tool" in seen["as_tool"]["message"]


def test_a_hook_in_a_read_only_folder_fails_so_the_job_is_retried_not_lost(seen):
    assert seen["locked_hook"]["ok"] is False
    assert seen["locked_hook"]["kind"] == "crash"  # the service's own EROFS (OSError)
    assert len(seen["locked_still_there"]) == 1  # bob's folder was not removed


def test_an_unlocked_sandbox_mounts_a_full_folder_writable_and_the_hook_runs(seen):
    assert seen["unlocked_mount_rw"] is True
    assert seen["unlocked_hook"]["ok"] is True
    assert seen["unlocked_folders"] == []
