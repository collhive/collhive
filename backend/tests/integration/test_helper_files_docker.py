"""Helper files against a REAL Docker daemon.

Not run on machines without Docker; skips cleanly (the whole module, one reason) when no daemon
is reachable or the base image is absent and cannot be pulled.

- A workspace image built with helper files (the real runner build) holds each at
  ``/opt/collhive/definition/<path>``, root-owned, 0444 (0555 when executable), and a program the
  declared tool names runs the shipped script as the sandbox's own user.
- A Python service image runs a tool whose code imports a helper module placed beside it under
  ``/work`` read-only, through the real run shim in the sandbox's shape (uid 65534, read-only
  root, ``python3 -I``).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import textwrap
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
    ENVIRONMENT_TMP_TMPFS_BYTES,
    SERVICE_RUNTIME_VERSION,
    WORKSPACE_HELPERS_DIR,
)
from backend.environments.image import image_hash, image_tag
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.schemas import BuildImageRequest

BASE = DEFAULT_ENVIRONMENT_BASE_IMAGE
LABEL = "collhive.test.helper-files"


async def _prepare() -> str | None:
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


@pytest_asyncio.fixture
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def environment(docker) -> AsyncIterator[str]:
    env_id = str(uuid.uuid4())
    try:
        yield env_id
    finally:
        listed = await docker.images.list(
            filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={env_id}"]}
        )
        for image in listed:
            try:
                await docker.images.delete(image["Id"], force=True)
            except DockerError:
                pass


# The runner gives every sandbox a /tmp tmpfs (docker_backend.py, "Tmpfs"); the run shim makes its
# private working folder there, so a call without one crashes before the tool runs.
SANDBOX_TMPFS = (
    "--tmpfs",
    f"/tmp:rw,exec,nosuid,nodev,size={ENVIRONMENT_TMP_TMPFS_BYTES},mode=1777",
)


def _docker_run(
    image: str, *command: str, mounts: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    # The sandbox's shape: uid 65534, read-only root, no network.
    return subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--label",
            LABEL,
            "--user",
            "65534:65534",
            "--read-only",
            "--network",
            "none",
            *SANDBOX_TMPFS,
            *mounts,
            image,
            *command,
        ],  # fmt: skip
        capture_output=True,
        text=True,
        timeout=120,
    )


HELPERS = [
    {
        "path": "bin/hello.sh",
        "content": "#!/bin/sh\necho hello from a helper\n",
        "executable": True,
    },
    {"path": "conf/settings.json", "content": '{"a": 1}\n', "executable": False},
]


@pytest.mark.asyncio
async def test_a_workspace_tool_runs_a_shipped_helper_and_the_modes_are_right(docker, environment):
    digest = image_hash(BASE, [], helpers=HELPERS)
    response = await build_image(
        docker,
        BuildImageRequest(
            environment_id=environment,
            image_hash=digest,
            base_image=BASE,
            packages=[],
            helpers=HELPERS,
        ),
    )
    assert response.outcome == "succeeded", response.log_tail[-2000:]
    image = image_tag(environment, digest)
    root = WORKSPACE_HELPERS_DIR

    ran = _docker_run(image, f"{root}/bin/hello.sh")
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == "hello from a helper"

    listing = _docker_run(
        image, "stat", "-c", "%n %a %u:%g", f"{root}/bin/hello.sh", f"{root}/conf/settings.json",
        root, f"{root}/bin",
    )  # fmt: skip
    assert listing.returncode == 0, listing.stderr
    modes = {line.split()[0]: line.split()[1:] for line in listing.stdout.strip().splitlines()}
    assert modes[f"{root}/bin/hello.sh"] == ["555", "0:0"]
    assert modes[f"{root}/conf/settings.json"] == ["444", "0:0"]
    assert modes[f"{root}/bin"][1] == "0:0" and modes[root][1] == "0:0"
    # Read-only for the sandbox's user: it cannot change a helper.
    write = _docker_run(image, "sh", "-c", f"echo x >> {root}/conf/settings.json")
    assert write.returncode != 0


PY_SERVICE = '''
from collhive import tool
import helper_module
from pkg import util

@tool(read_only=True)
def shout(context, text: str):
    """Shout."""
    return {"out": helper_module.shout(text), "util": util.VALUE}
'''


@pytest.mark.asyncio
async def test_a_python_service_imports_a_shipped_helper_module(docker, environment, tmp_path):
    digest = image_hash(
        BASE, [], python_enabled=True, service_runtime_version=SERVICE_RUNTIME_VERSION
    )
    response = await build_image(
        docker,
        BuildImageRequest(
            environment_id=environment,
            image_hash=digest,
            base_image=BASE,
            packages=[],
            python_enabled=True,
            service_runtime_version=SERVICE_RUNTIME_VERSION,
        ),
    )
    assert response.outcome == "succeeded", response.log_tail[-2000:]
    image = image_tag(environment, digest)

    # Laid out as the runtime writes them: beside the entry file, read-only.
    tmp_path.chmod(0o755)
    (tmp_path / "pkg").mkdir()
    for name, text in {
        "service.py": textwrap.dedent(PY_SERVICE),
        "helper_module.py": "def shout(t):\n    return t.upper() + '!'\n",
        "pkg/util.py": "VALUE = 7\n",
    }.items():
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o444)
    (tmp_path / "pkg").chmod(0o755)

    mount = ("-v", f"{tmp_path}:/work:ro", "-w", "/work")
    listed = _docker_run(
        image, "python3", "-I", "-m", "collhive._list", "/work/service.py", mounts=mount
    )
    assert listed.returncode == 0, listed.stderr
    assert [t["name"] for t in json.loads(listed.stdout)["tools"]] == ["shout"]

    payload = json.dumps(
        {
            "tool": "shout",
            "args": {"text": "hi"},
            "context": {"call_id": "c", "user": {"id": "u", "email": "a@b.c", "display_name": "A"}},
        }
    )
    call = subprocess.run(
        ["docker", "run", "--rm", "-i", "--label", LABEL, "--user", "65534:65534", "--read-only",
         "--network", "none", *SANDBOX_TMPFS, *mount, image, "python3", "-I", "-m", "collhive._run",
         "/work/service.py"],
        input=payload, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    document = json.loads(call.stdout.strip().splitlines()[-1])
    assert document["ok"] is True, document
    assert document["result"] == {"out": "HI!", "util": 7}
    assert Path(tmp_path / "helper_module.py").exists()
