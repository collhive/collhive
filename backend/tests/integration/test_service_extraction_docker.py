"""Service tool extraction against a REAL Docker daemon.

End to end, nothing faked: a service row in Postgres, the real orchestrator
(`backend.orchestrator.run_once`), the real runner client over an ASGI
transport into the REAL runner app on a real daemon. A Python service and a
Node service each build their image (the base, the runtime and CollHive's shim;
apt needs network - the base image's pull is skipped when it is already on the
host), start a no-network sandbox, get their source written in, run list mode
as the sandbox user and store the tools they declare; `resolve_server_manifest`
then shows them. A save of broken source fails its revision with an error
naming the problem while the previous revision keeps serving
(`using_previous_revision`).

Every image this module creates is removed at the end (only `collhive-env/<test
service>` tags), and the tests assert no sandbox container of the service is
left behind.

Skips cleanly - the whole module, one reason - when no Docker daemon is
reachable or the base image is absent and cannot be pulled.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import aiodocker
import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import orchestrator
from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_IMAGE_REPOSITORY,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer
from backend.db.models.services import ServiceRevision
from backend.mcp_client.tool_resolver import resolve_server_manifest
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import SandboxRunnerClient
from backend.sandbox_runner.config import (
    resolve_docker_host,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
)
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService
from backend.schemas.tool_services import ServiceCreate, ServicePatch
from backend.services import tool_services as svc
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "service-extraction-docker-test-token"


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


PYTHON_SOURCE = '''
from typing import Literal
from collhive import tool, ToolError

print("author output at import")

@tool(read_only=True)
def read_note(context, note_id: str, format: Literal["text", "html"] = "text"):
    """Read a note.

    Args:
        note_id: The note's id.
    """
    raise ToolError("none")

@tool(destructive=True)
def delete_note(context, note_id: str):
    """Delete a note."""
'''

NODE_SOURCE = """
import { tool, ToolError } from "collhive";
console.log("author output at import");
export const readNote = tool(
  { description: "Read a note.", readOnly: true,
    parameters: { noteId: { type: "string", description: "The note's id." },
                  format: { type: "string", enum: ["text", "html"], default: "text" } } },
  async (context, args) => { throw new ToolError("none"); },
);
export const deleteNote = tool({ description: "Delete a note.", destructive: true,
  parameters: { noteId: { type: "string" } } }, async () => 1);
"""

BROKEN = {
    "python": ("def broken(:\n", "SyntaxError"),
    "node": ("export const = ;\n", "SyntaxError"),
}


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


@pytest_asyncio.fixture
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def runner() -> AsyncIterator[SandboxRunnerClient]:
    """The real runner app on a real daemon, reached by the real client."""
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime=resolve_environment_runtime(),
        max_output_bytes=resolve_exec_max_output_bytes(),
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    app = create_runner_app(token=TOKEN, service=service)
    try:
        yield SandboxRunnerClient(
            "http://sandbox-runner:8100", TOKEN, transport=httpx2.ASGITransport(app=app)
        )
    finally:
        await service.aclose()


@pytest_asyncio.fixture
async def cleanup(docker) -> AsyncIterator[list[str]]:
    """Service ids whose containers and images are removed at the end - only
    `collhive-env/<id>:*` tags and containers labelled with those ids."""
    owned: list[str] = []
    try:
        yield owned
    finally:
        for service_id in owned:
            containers = await docker.containers.list(
                all=True,
                filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]},
            )
            for container in containers:
                try:
                    await container.delete(force=True)
                except DockerError:
                    pass
            images = await docker.images.list(
                filters={"reference": [f"{ENVIRONMENT_IMAGE_REPOSITORY}/{service_id}"]}
            )
            for image in images:
                for tag in image.get("RepoTags") or []:
                    try:
                        await docker.images.delete(tag, force=True)
                    except DockerError:
                        pass


async def _run_jobs(client: SandboxRunnerClient) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: client):
        ran += 1
    return ran


async def _containers_of(docker, service_id) -> list:
    return await docker.containers.list(
        all=True, filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["python", "node"])
async def test_a_service_builds_lists_its_tools_and_keeps_the_last_good_revision(
    db, runner, docker, cleanup, runtime
):
    admin = make_actor(await make_user(db, is_admin=True))
    source = PYTHON_SOURCE if runtime == "python" else NODE_SOURCE
    created = await svc.create_service(
        admin,
        ServiceCreate(
            display_name=f"Real {runtime} {uuid.uuid4().hex[:6]}", runtime=runtime, source=source
        ),
    )
    cleanup.append(str(created.id))

    assert await _run_jobs(runner) == 2  # the image build, then the extraction

    got = await svc.get_service(created.id)
    assert got.image_status == "ready"
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    assert got.using_previous_revision is False
    assert [t.name for t in got.tools] == ["read_note", "delete_note"]
    read, delete = got.tools
    assert (read.read_only, read.destructive) == (True, False)
    assert (delete.read_only, delete.destructive) == (False, True)
    id_property = "note_id" if runtime == "python" else "noteId"
    assert read.description == "Read a note."
    assert read.input_schema["properties"][id_property] == {
        "type": "string",
        "description": "The note's id.",
    }
    assert read.input_schema["properties"]["format"] == {
        "type": "string",
        "enum": ["text", "html"],
        "default": "text",
    }
    assert read.input_schema["required"] == [id_property]
    assert read.input_schema["additionalProperties"] is False

    # Nothing is served until an admin publishes the version.
    server = await db.get(McpServer, created.id)
    assert (await resolve_server_manifest(db, server))["tools"] == []
    await svc.publish_revision(admin, created.id, got.draft_revision.id)
    manifest = await resolve_server_manifest(db, server)
    assert [t["name"] for t in manifest["tools"]] == ["read_note", "delete_note"]
    assert manifest["tools"][0]["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert manifest["tools"][1]["annotations"] == {"readOnlyHint": False, "destructiveHint": True}
    assert await _containers_of(docker, created.id) == [], "the sandbox is deleted"

    # Broken source: no rebuild, a failed revision naming the problem, and the
    # previous revision still serves the tools.
    good_revision = got.draft_revision.id
    broken_source, fragment = BROKEN[runtime]
    await svc.update_service(admin, created.id, ServicePatch(source=broken_source))
    assert await _run_jobs(runner) == 1  # the extraction only: a code edit needs no build

    after = await svc.get_service(created.id)
    assert after.latest_revision.status == "failed"
    assert fragment in after.latest_revision.error and "\n" not in after.latest_revision.error
    assert after.using_previous_revision is True
    assert after.draft_revision.id == good_revision
    assert after.published_revision.id == good_revision
    assert [t.name for t in after.tools] == ["read_note", "delete_note"]
    manifest = await resolve_server_manifest(db, server)
    assert [t["name"] for t in manifest["tools"]] == ["read_note", "delete_note"]
    assert await _containers_of(docker, created.id) == []
    rows = (
        (
            await db.execute(
                select(ServiceRevision)
                .where(ServiceRevision.service_id == created.id)
                .order_by(ServiceRevision.created_at)
            )
        )
        .scalars()
        .all()
    )
    assert [r.status for r in rows] == ["succeeded", "failed"]
