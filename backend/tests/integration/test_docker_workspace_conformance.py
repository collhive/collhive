"""pydantic-ai's workspace conformance kit against a REAL Docker daemon.

Every rule of the `WorkspaceBackend` contract
(`pydantic_ai.workspaces.conformance.WorkspaceBackendSuite`) runs against
`DockerWorkspaceBackend`: hardened sandboxes on the base image,
under the runtime `ENVIRONMENT_RUNTIME` names (runc unless set, so a gVisor
host can run the kit under `runsc` too). Each test's containers are removed
afterwards.

Skips cleanly — the whole module, one reason — when no Docker daemon is
reachable (CI and most dev boxes), or when the base image is absent and
cannot be pulled.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable

import aiodocker
import pytest
from aiodocker.exceptions import DockerError
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceTimeoutError
from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_CONTAINER_SHM_BYTES,
    ENVIRONMENT_LABEL_SESSION_ID,
)
from backend.sandbox_runner.config import (
    resolve_docker_host,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
)
from backend.sandbox_runner.docker_backend import (
    ContainerSpec,
    DockerHandle,
    DockerWorkspaceBackend,
    build_container_create_body,
)


async def _prepare() -> str | None:
    """None when the kit can run, else the reason to skip."""
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the conformance kit)"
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


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _spec() -> ContainerSpec:
    return ContainerSpec(
        image=DEFAULT_ENVIRONMENT_BASE_IMAGE,
        environment_id="conformance",
        session_id=uuid.uuid4().hex,
        definition_hash="conformance",
        runtime=resolve_environment_runtime(),
        idle_ttl=900,
        max_lifetime=7200,
        created_at=int(time.time()),
    )


class TestDockerWorkspaceConformance(WorkspaceBackendSuite):
    @pytest.fixture
    async def docker(self) -> AsyncIterator[aiodocker.Docker]:
        docker = aiodocker.Docker(url=resolve_docker_host())
        try:
            yield docker
        finally:
            await docker.close()

    @pytest.fixture
    async def created(self, docker) -> AsyncIterator[list[DockerWorkspaceBackend]]:
        """Every backend a test creates, destroyed at teardown."""
        backends: list[DockerWorkspaceBackend] = []
        try:
            yield backends
        finally:
            for item in backends:
                await item.destroy()

    @pytest.fixture
    def fresh_backend(self, docker, created) -> Callable[[], DockerWorkspaceBackend]:
        def make() -> DockerWorkspaceBackend:
            item = DockerWorkspaceBackend(
                docker, max_output_bytes=resolve_exec_max_output_bytes(), spec=_spec()
            )
            created.append(item)
            return item

        return make

    @pytest.fixture
    def backend(self, fresh_backend) -> DockerWorkspaceBackend:
        return fresh_backend()

    @pytest.fixture
    def attach_backend(self, docker) -> Callable[[WorkspaceRef], DockerWorkspaceBackend]:
        def attach(ref: WorkspaceRef) -> DockerWorkspaceBackend:
            return DockerWorkspaceBackend(
                docker, max_output_bytes=resolve_exec_max_output_bytes(), ref=ref
            )

        return attach

    @pytest.fixture
    def destroy_environment(self):
        async def destroy(item: DockerWorkspaceBackend) -> None:
            await item.destroy()

        return destroy


# --- the hardening, seen from inside a real sandbox --------------------


@pytest.mark.asyncio
async def test_the_sandbox_is_hardened_from_the_inside():
    docker = aiodocker.Docker(url=resolve_docker_host())
    spec = _spec()
    backend = DockerWorkspaceBackend(
        docker, max_output_bytes=resolve_exec_max_output_bytes(), spec=spec
    )
    try:
        await backend.working_dir()

        async def sh(script: str) -> str:
            result = await backend.run(["sh", "-c", script], timeout=30)
            return result.stdout.strip()

        assert await sh("id -u") == "65534"
        # The slim base has no procps or awk: read /proc with sed.
        assert await sh("sed -n 's/^CapEff:[[:space:]]*//p' /proc/self/status") == (
            "0000000000000000"
        )
        assert await sh("sed -n 's/^NoNewPrivs:[[:space:]]*//p' /proc/self/status") == "1"
        assert (await backend.run(["sh", "-c", "touch /x"], timeout=30)).exit_code != 0
        assert await sh("ls /sys/class/net") == "lo"
        assert await sh("stat -c %u:%a /work") == "65534:700"
        assert await sh('printf %s "$TMPDIR"') == "/tmp"
        assert await sh("df -k /dev/shm | tail -1 | tr -s ' ' | cut -d' ' -f2") == str(
            ENVIRONMENT_CONTAINER_SHM_BYTES // 1024
        )
        # /tmp is exec-capable (pip/node builds), /work too; no log at all.
        assert await sh(
            "printf '#!/bin/sh\\necho ran' > /tmp/x.sh; chmod +x /tmp/x.sh; /tmp/x.sh"
        ) == ("ran")
        assert await sh("touch /tmp/x && echo ok") == "ok"

        assert backend.ref is not None
        inspect = await docker.containers.get(backend.ref.id)
        expected = build_container_create_body(_spec())["HostConfig"]
        host = inspect["HostConfig"]
        for key in (
            "NetworkMode",
            "CapDrop",
            "SecurityOpt",
            "ReadonlyRootfs",
            "Tmpfs",
            "ShmSize",
            "NanoCpus",
            "Memory",
            "MemorySwap",
            "PidsLimit",
            "Runtime",
            "Init",
            "CgroupnsMode",
        ):
            assert host[key] == expected[key], key
        assert host["LogConfig"]["Type"] == "none"
        assert inspect["LogPath"] == ""
        assert "TMPDIR=/tmp" in inspect["Config"]["Env"]
        assert not host.get("Privileged")
        assert not host.get("Binds") and not host.get("Devices")
    finally:
        # Whatever failed above (an assertion, or a create that died after the
        # container existed and so left the backend with no ref), the sandbox
        # goes: by the backend, then by this test's own session label.
        try:
            await backend.destroy()
        finally:
            for leftover in await docker.containers.list(
                all=True,
                filters=json.dumps(
                    {"label": [f"{ENVIRONMENT_LABEL_SESSION_ID}={spec.session_id}"]}
                ),
            ):
                await leftover.delete(force=True, v=True)
            await docker.close()


@pytest.mark.asyncio
async def test_a_cleared_env_child_does_not_survive_a_timeout():
    """On a real daemon: `env -i` drops the marker; the reaper still
    kills the child (or the sandbox is destroyed)."""
    docker = aiodocker.Docker(url=resolve_docker_host())
    backend = DockerWorkspaceBackend(
        docker, max_output_bytes=resolve_exec_max_output_bytes(), spec=_spec()
    )
    try:
        await backend.working_dir()
        with pytest.raises(WorkspaceTimeoutError):
            await backend.run(["sh", "-c", "env -i sh -c 'sleep 300' & sleep 60"], timeout=1)
        survivors = await backend.run(
            ["sh", "-c", "cat /proc/[0-9]*/comm 2>/dev/null | grep -c '^sleep$' || true"],
            timeout=30,
        )
        assert survivors.stdout.strip() in ("0", "1")  # at most the keepalive
    finally:
        await backend.destroy()
        await docker.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "target", "error"),
    [
        ("mkdir d", "d", IsADirectoryError),
        ("mkfifo f", "f", OSError),
        ("touch r && chmod 444 r", "r", PermissionError),
    ],
)
async def test_a_large_refused_write_fails_fast_without_a_reap(setup, target, error, caplog):
    """A > 2 MB write the script refuses used to block on
    a full stdin pipe for the whole 60 s timeout, then reap the sandbox."""
    docker = aiodocker.Docker(url=resolve_docker_host())
    backend = DockerWorkspaceBackend(
        docker, max_output_bytes=resolve_exec_max_output_bytes(), spec=_spec()
    )
    try:
        assert (await backend.run(["sh", "-c", setup], timeout=30)).exit_code == 0
        started = time.monotonic()
        with pytest.raises(error):
            await backend.write_bytes(f"/work/{target}", b"x" * (4 * 1024 * 1024))
        assert time.monotonic() - started < 5
        assert not any("reaper" in r.getMessage() for r in caplog.records)
        assert (await backend.run(["true"], timeout=30)).exit_code == 0
    finally:
        await backend.destroy()
        await docker.close()
