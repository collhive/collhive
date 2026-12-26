"""The service runtime shims in REAL service images.

Builds one small Python service image and one small Node service image
through the real build path (`backend.sandbox_runner.images.build_image`, the
Dockerfile and the in-memory tar context the runner sends), then runs list
mode in each as the sandbox user (uid 65534, read-only root) with `docker run`
and checks the JSON. Builds need network for apt (the base image's pull is
skipped when it is already on the host).

Every image built here, and every container, is removed at the end.

Skips cleanly - the whole module, one reason - when no Docker daemon is
reachable or the base image is absent and cannot be pulled.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import textwrap
import uuid
from pathlib import Path

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    SERVICE_CONTEXT_API_VERSION,
    SERVICE_RUNTIME_VERSION,
)
from backend.environments.image import image_hash, image_tag
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.schemas import BuildImageRequest

LABEL = "collhive.test.service-runtime"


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

PYTHON_SERVICE = '''
from typing import Literal
from collhive import tool, ToolError

print("author output at import")

@tool(read_only=True)
def find_note(context, topic: str, limit: int = 5, kind: Literal["a", "b"] = "a"):
    """Find a note.

    Args:
        topic: What it is about.
    """
    raise ToolError("none")

@tool(destructive=True)
def drop_note(context, note_id: str):
    """Delete a note."""
'''

NODE_SERVICE = """
import { tool, ToolError } from "collhive";
console.log("author output at import");
export const findNote = tool(
  { description: "Find a note.", readOnly: true,
    parameters: { topic: { type: "string", description: "What it is about." },
                  limit: { type: "integer", default: 5 } } },
  async (context, args) => { throw new ToolError("none"); },
);
export const dropNote = tool({ description: "Delete a note.", destructive: true,
  parameters: { noteId: { type: "string" } } }, async () => 1);
"""


@pytest_asyncio.fixture
async def docker():
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


async def _build(docker, *, python: bool) -> str:
    environment_id = str(uuid.uuid4())
    digest = image_hash(
        DEFAULT_ENVIRONMENT_BASE_IMAGE,
        [],
        python_enabled=python,
        node_enabled=not python,
        service_runtime_version=SERVICE_RUNTIME_VERSION,
    )
    request = BuildImageRequest(
        environment_id=environment_id,
        image_hash=digest,
        base_image=DEFAULT_ENVIRONMENT_BASE_IMAGE,
        packages=[],
        python_enabled=python,
        node_enabled=not python,
        service_runtime_version=SERVICE_RUNTIME_VERSION,
    )
    response = await build_image(docker, request)
    assert response.outcome == "succeeded", response.log_tail[-2000:]
    assert response.image == image_tag(environment_id, digest)
    return response.image


def _run(image: str, workdir: Path, *command: str) -> subprocess.CompletedProcess:
    # The sandbox's shape: uid 65534, read-only root, the service under /work.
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
            "-v",
            f"{workdir}:/work:ro",
            "-w",
            "/work",
            image,
            *command,
        ],  # fmt: skip
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def work(tmp_path):
    tmp_path.chmod(0o755)
    return tmp_path


@pytest.mark.asyncio
async def test_a_python_service_image_lists_its_tools(docker, work):
    image = await _build(docker, python=True)
    try:
        (work / "service.py").write_text(textwrap.dedent(PYTHON_SERVICE))
        (work / "service.py").chmod(0o644)
        for command in (
            ["python3", "-m", "collhive._list", "/work/service.py"],
            # -I ignores PYTHON* variables and the cwd: the .pth still finds collhive.
            ["python3", "-I", "-m", "collhive._list", "/work/service.py"],
        ):
            done = _run(image, work, *command)
            assert done.returncode == 0, done.stderr
            assert "author output at import" in done.stderr
            assert json.loads(done.stdout) == {
                "runtime": "python",
                "context_api": SERVICE_CONTEXT_API_VERSION,
                "hooks": [],
                "tools": [
                    {
                        "name": "find_note",
                        "description": "Find a note.",
                        "input_schema": {
                            "type": "object",
                            "properties": {
                                "topic": {"type": "string", "description": "What it is about."},
                                "limit": {"type": "integer", "default": 5},
                                "kind": {"type": "string", "enum": ["a", "b"], "default": "a"},
                            },
                            "required": ["topic"],
                            "additionalProperties": False,
                        },
                        "read_only": True,
                        "destructive": False,
                        "line": 7,
                    },
                    {
                        "name": "drop_note",
                        "description": "Delete a note.",
                        "input_schema": {
                            "type": "object",
                            "properties": {"note_id": {"type": "string"}},
                            "required": ["note_id"],
                            "additionalProperties": False,
                        },
                        "read_only": False,
                        "destructive": True,
                        "line": 16,
                    },
                ],
            }
        # The Node shim is not in a Python service's image.
        absent = _run(image, work, "ls", "/opt/collhive/runtime")
        assert absent.stdout.split() == ["python"]
    finally:
        await _remove(docker, image)


@pytest.mark.asyncio
async def test_a_node_service_image_lists_its_tools(docker, work):
    image = await _build(docker, python=False)
    try:
        (work / "service.mjs").write_text(textwrap.dedent(NODE_SERVICE))
        (work / "service.mjs").chmod(0o644)
        done = _run(image, work, "node", "/opt/collhive/runtime/node/list.mjs", "/work/service.mjs")
        assert done.returncode == 0, done.stderr
        assert "author output at import" in done.stderr
        assert json.loads(done.stdout) == {
            "runtime": "node",
            "context_api": SERVICE_CONTEXT_API_VERSION,
            "hooks": [],
            "tools": [
                {
                    "name": "find_note",
                    "description": "Find a note.",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "topic": {"type": "string", "description": "What it is about."},
                            "limit": {"type": "integer", "default": 5},
                        },
                        "required": ["topic"],
                        "additionalProperties": False,
                    },
                    "read_only": True,
                    "destructive": False,
                    "line": 4,
                },
                {
                    "name": "drop_note",
                    "description": "Delete a note.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"noteId": {"type": "string"}},
                        "required": ["noteId"],
                        "additionalProperties": False,
                    },
                    "read_only": False,
                    "destructive": True,
                    "line": 10,
                },
            ],
        }
        absent = _run(image, work, "ls", "/opt/collhive/runtime")
        assert absent.stdout.split() == ["node"]
        # CommonJS require resolves through NODE_PATH, too.
        cjs = _run(image, work, "node", "-e", 'console.log(typeof require("collhive").tool)')
        assert cjs.stdout.strip() == "function"
    finally:
        await _remove(docker, image)


async def _remove(docker, image: str) -> None:
    try:
        await docker.images.delete(image, force=True)
    except DockerError:
        pass
    # `docker run --rm` leaves nothing; sweep a container a timeout left.
    leftover = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label={LABEL}"], capture_output=True, text=True
    ).stdout.split()
    if leftover:
        subprocess.run(["docker", "rm", "-f", *leftover], capture_output=True)
