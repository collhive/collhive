"""pydantic-ai's workspace conformance kit against `DockerWorkspaceBackend`
over an emulated Docker that runs execs as real local subprocesses.

Runs everywhere (no daemon needed), so the exec machinery — argv wrapper,
streamed capped output, exit detection, timeout and cancellation kills by
marker, the shell-derived filesystem — passes every rule of the contract on
every test run. What only a real daemon can show (the hardening, tmpfs,
the runtime, `docker rm -f`) is the real-daemon kit run's job:
`backend/tests/integration/test_docker_workspace_conformance.py`.
"""

from __future__ import annotations

import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from pydantic_ai.workspaces import WorkspaceRef
from pydantic_ai.workspaces.conformance import WorkspaceBackendSuite

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES
from backend.sandbox_runner.docker_backend import ContainerSpec, DockerWorkspaceBackend
from backend.tests.fixtures.subprocess_docker import EmulatedDocker

if not sys.platform.startswith("linux"):
    pytest.skip("the kill-by-marker script reads /proc", allow_module_level=True)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _spec() -> ContainerSpec:
    return ContainerSpec(
        image="emulated",
        environment_id="conformance",
        session_id=uuid.uuid4().hex,
        definition_hash="conformance",
        runtime="runc",
        idle_ttl=900,
        max_lifetime=7200,
        created_at=int(time.time()),
    )


class TestEmulatedDockerWorkspaceConformance(WorkspaceBackendSuite):
    @pytest.fixture
    async def docker(self, tmp_path, monkeypatch) -> AsyncIterator[EmulatedDocker]:
        root = (tmp_path / "work").resolve()
        monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
        docker = EmulatedDocker(root)
        try:
            yield docker
        finally:
            await docker.close()

    @pytest.fixture
    def fresh_backend(self, docker) -> Callable[[], DockerWorkspaceBackend]:
        def make() -> DockerWorkspaceBackend:
            return DockerWorkspaceBackend(
                docker, max_output_bytes=DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES, spec=_spec()
            )

        return make

    @pytest.fixture
    def backend(self, fresh_backend) -> DockerWorkspaceBackend:
        return fresh_backend()

    @pytest.fixture
    def attach_backend(self, docker) -> Callable[[WorkspaceRef], DockerWorkspaceBackend]:
        def attach(ref: WorkspaceRef) -> DockerWorkspaceBackend:
            return DockerWorkspaceBackend(
                docker, max_output_bytes=DEFAULT_ENVIRONMENT_EXEC_MAX_OUTPUT_BYTES, ref=ref
            )

        return attach

    @pytest.fixture
    def destroy_environment(self):
        async def destroy(item: DockerWorkspaceBackend) -> None:
            await item.destroy()

        return destroy
