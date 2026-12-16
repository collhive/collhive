"""A service image with a pinned build-time file against a REAL Docker daemon (CI only).

Nothing faked on the build side: the real runner build (`backend.sandbox_runner.images.build_image`)
builds a Python SERVICE image (the shim, proxychains, util-linux) whose one pinned file is a small
public release archive (ripgrep, unpacked into `/opt/ripgrep`, the file the environments' own
Docker test uses). The real `SandboxService` then starts a container from it and a call runs the
unpacked program as a call uid, as the shim would run a tool: the file is there, readable and
executable by the throwaway uid, the shim is intact, and nothing of the fetch stage is in the
image. A wrong SHA-256 fails the service build and tags nothing.

Skips cleanly - the whole module, one reason - when no Docker daemon is reachable, the base image
is absent and cannot be pulled, or github.com cannot be reached.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import uuid
from collections.abc import AsyncIterator

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    SERVICE_RUNTIME_VERSION,
)
from backend.environments.image import image_hash, image_tag
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CallRequest, CreateSandboxRequest

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service tests run on Linux", allow_module_level=True)

BASE = DEFAULT_ENVIRONMENT_BASE_IMAGE
RG_DIR = "ripgrep-14.1.1-x86_64-unknown-linux-musl"
RG_TAR = {
    "url": "https://github.com/BurntSushi/ripgrep/releases/download/14.1.1/" + RG_DIR + ".tar.gz",
    "sha256": "4cf9f2741e6c465ffdb7c26f38056a59e2a2544b51f7cc128ef28337eeae4d8e",
    "path": "/opt/ripgrep",
    "unpack": True,
}


async def _prepare() -> str | None:
    try:
        socket.create_connection(("github.com", 443), timeout=5).close()
    except OSError as exc:
        return f"github.com is unreachable ({exc})"
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        docker = handle.client()
        try:
            await docker.images.inspect(BASE)
        except DockerError:
            try:
                await docker.images.pull(BASE)
            except DockerError as exc:
                return f"base image {BASE} unavailable: {exc}"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


def _request(env_id: str, files: list[dict]) -> BuildImageRequest:
    return BuildImageRequest(
        environment_id=env_id,
        image_hash=image_hash(
            BASE,
            [],
            python_enabled=True,
            service_runtime_version=SERVICE_RUNTIME_VERSION,
            files=files,
        ),
        base_image=BASE,
        packages=[],
        python_enabled=True,
        service_runtime_version=SERVICE_RUNTIME_VERSION,
        files=files,
    )


@pytest_asyncio.fixture
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def service_id(docker) -> AsyncIterator[str]:
    """A service id whose images (`collhive-env/<id>:*`) are removed at the end."""
    sid = str(uuid.uuid4())
    try:
        yield sid
    finally:
        listed = await docker.images.list(
            filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={sid}"]}
        )
        for image in listed:
            with contextlib.suppress(DockerError):
                await docker.images.delete(image["Id"], force=True)


async def _run(docker: aiodocker.Docker, image: str, *cmd: str) -> str:
    container = await docker.containers.create(
        config={
            "Image": image,
            "Cmd": list(cmd),
            "HostConfig": {"NetworkMode": "none", "ReadonlyRootfs": True},
        }
    )
    try:
        await container.start()
        await container.wait(timeout=60)
        return "".join(await container.log(stdout=True, stderr=True))
    finally:
        await container.delete(force=True)


@pytest.mark.asyncio
async def test_a_service_image_with_a_pinned_file_runs_a_call_that_reads_it(docker, service_id):
    request = _request(service_id, [RG_TAR])
    result = await build_image(docker, request)
    assert result.outcome == "succeeded", (result.error, result.log_tail)
    assert f"files[0]: {RG_DIR}.tar.gz from github.com" in result.log_tail
    tag = image_tag(service_id, request.image_hash)

    # The shim is intact and the file landed after it: root-owned, the program 0755, the rest 0644.
    listing = await _run(
        docker,
        tag,
        "/bin/sh",
        "-c",
        "ls /opt/collhive/runtime/python/collhive/__init__.py && "
        "find /opt/ripgrep -maxdepth 2 -printf '%m %U:%G %y %p\\n'",
    )
    assert "/opt/collhive/runtime/python/collhive/__init__.py" in listing
    modes = {line.split(" ", 3)[3]: line.split(" ", 3)[0] for line in listing.splitlines()[1:]}
    assert modes[f"/opt/ripgrep/{RG_DIR}/rg"] == "755"
    assert modes[f"/opt/ripgrep/{RG_DIR}/README.md"] == "644"
    # Nothing of the fetch stage is in the image.
    # (the service image has Python for the shim, so only the fetch's own leftovers are checked)
    leftovers = await _run(
        docker,
        tag,
        "sh",
        "-c",
        "ls -d /out /collhive-files /tmp/collhive-* 2>&1; "
        "find / -xdev \\( -name fetch.py -o -name files.json \\) 2>/dev/null; "
        "for t in curl wget; do command -v $t; done; true",
    )
    assert "No such file" in leftovers
    assert "fetch.py" not in leftovers and "files.json" not in leftovers
    assert "curl" not in leftovers.replace("No such file", "") and "wget" not in leftovers

    # A real sandbox of that image, and a call (as a throwaway call uid) that reads the file.
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    sandbox_id = None
    try:
        info = await service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": service_id,
                    "definition_hash": request.image_hash,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {"max_concurrent_calls": 1},
                }
            )
        )
        sandbox_id = info.sandbox_id
        service._run_commands["python"] = (  # noqa: SLF001
            "/bin/sh",
            "-c",
            f"cat > /dev/null; /opt/ripgrep/{RG_DIR}/rg --version; id -u",
            "sh",
        )
        response = await service.call(
            sandbox_id,
            CallRequest.model_validate(
                {"payload": {"credential": "x"}, "timeout_seconds": 30, "runtime": "python"}
            ),
        )
        await service.settle()
        assert "ripgrep 14.1.1" in response.stdout, response
        assert response.stdout.strip().splitlines()[-1] != "0"  # not root
    finally:
        if sandbox_id is not None:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.aclose()


@pytest.mark.asyncio
async def test_a_wrong_sha256_fails_a_service_build_and_tags_nothing(docker, service_id):
    wrong = "0" * 64
    request = _request(service_id, [{**RG_TAR, "sha256": wrong}])
    result = await build_image(docker, request)
    assert result.outcome == "failed"
    assert result.error == (
        f"files[0]: the download's sha256 is {RG_TAR['sha256']}, expected {wrong}"
    )
    with pytest.raises(DockerError) as missing:
        await docker.images.inspect(image_tag(service_id, request.image_hash))
    assert missing.value.status == 404  # nothing was tagged
