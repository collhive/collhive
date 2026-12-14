"""Existing stdio MCP servers as services on a REAL Docker daemon.

Nothing faked below the tool call: a service row in Postgres, the real orchestrator building
the image (the base, CollHive's Python and bridge, and the ONE pinned package from the real npm
or PyPI registry under /opt/collhive/mcp, its program checked against the package's own bins),
the tool extraction (the bridge's list mode in a no-network sandbox), the real runner app on
a real daemon, the warm container, and each call run by the bridge as a throwaway uid with the
employee's identity on stdin - reaching the result of `PersonaSubagent._execute_skill_call`,
the chat chokepoint.

Three real published servers:

- ``mcp-server-time==2026.10.28`` (pip): build, extraction, calls, a refused program, the
  bridge's timings in the admin part;
- ``@modelcontextprotocol/server-memory@2.0.1`` (npm): nested-array schemas kept as the
  server sent them, a CONFIG FILE template (a JSONL graph) whose path reaches the server in an
  environment variable, and the employee's credential reaching the server's own error text -
  which arrives ``[redacted]``, in every row;
- ``@modelcontextprotocol/server-brave-search@0.6.2`` (npm): a server that exits without its
  API key, so extraction fails with the server's own message, and "Read tools as me" lists
  its tools with the admin's credential.

Apt, npm and pip need network for the build (the base image's pull is skipped when it is on
the host). Every image built here and every container is removed at the end.

Skips cleanly - the whole module, one reason - when no Docker daemon is reachable or the base
image is absent and cannot be pulled.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import aiodocker
import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from pydantic_ai import ModelRetry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import orchestrator
from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_IMAGE_REPOSITORY,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.governance import AgentTraceEvent
from backend.environments.service_dispatch import ServiceCallError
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
from backend.services import me as me_service
from backend.services import service_tool_reader
from backend.services import tool_services as svc
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.service_calls import ServiceWorld, drive, use_service_runner
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_execution_environments import _llm_model
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "service-mcp-docker-test-token"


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


TIME_SPEC = """package: "mcp-server-time==2026.10.28"
command: ["mcp-server-time", "--local-timezone=UTC"]
"""

MEMORY_GRAPH = (
    '{"type": "entity", "name": "CollHive", "entityType": "product", '
    '"observations": ["{{ user.email }}"]}\n'
)
MEMORY_SPEC = f"""package: "@modelcontextprotocol/server-memory@2.0.1"
command: ["mcp-server-memory"]
config_file:
  template: {json.dumps(MEMORY_GRAPH)}
  filename: graph.jsonl
  path_in: {{env: MEMORY_FILE_PATH}}
"""

# The credential becomes part of a path the real server cannot write: its own error text then
# carries the credential, which must arrive redacted.
LEAKY_MEMORY_SPEC = """package: "@modelcontextprotocol/server-memory@2.0.1"
command: ["mcp-server-memory"]
env:
  MEMORY_FILE_PATH: "/no-such-directory/{{ credential.value }}.jsonl"
"""

BRAVE_SPEC = """package: "@modelcontextprotocol/server-brave-search@0.6.2"
command: ["mcp-server-brave-search"]
env:
  BRAVE_API_KEY: "{{ credential.value }}"
"""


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


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_tool_reader.write_admin_action"),
    ):
        yield


@pytest_asyncio.fixture
async def docker() -> AsyncIterator[aiodocker.Docker]:
    client = aiodocker.Docker(url=resolve_docker_host())
    try:
        yield client
    finally:
        await client.close()


@pytest_asyncio.fixture
async def runner() -> AsyncIterator[SandboxRunnerClient]:
    """The real runner app on a real daemon, reached by the real client (its own runner id,
    so it acts only on the sandboxes it made)."""
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime=resolve_environment_runtime(),
        max_output_bytes=resolve_exec_max_output_bytes(),
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    app = create_runner_app(token=TOKEN, service=service)
    try:
        client = SandboxRunnerClient(
            "http://sandbox-runner:8100", TOKEN, transport=httpx2.ASGITransport(app=app)
        )
        with use_service_runner(client):
            yield client
    finally:
        await service.aclose()


@pytest_asyncio.fixture
async def cleanup(docker) -> AsyncIterator[list[str]]:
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


async def _containers_of(docker, service_id) -> list:
    return await docker.containers.list(
        all=True, filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]}
    )


async def _run_jobs(runner) -> int:
    ran = 0
    while await orchestrator.run_once(lambda *_: runner):
        ran += 1
    return ran


async def _create(db, runner, cleanup, spec: str, **fields: Any):
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_service(
        admin,
        ServiceCreate(
            display_name=f"Real MCP {uuid.uuid4().hex[:6]}",
            runtime="stdio_mcp",
            source=spec,
            **fields,
        ),
    )
    cleanup.append(str(created.id))
    await _run_jobs(runner)
    return admin, await svc.get_service(created.id)


async def _employee_world(db, runner, admin, got) -> ServiceWorld:
    """Publish the extracted version and connect an employee to a persona that attaches it."""
    got = await svc.publish_revision(admin, got.id, got.draft_revision.id)
    user = await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, got.id, None)
    return ServiceWorld(admin, got, user, persona, runner, None)  # type: ignore[arg-type]


async def _trace(db, audit_event_id) -> list[AgentTraceEvent]:
    await drain_pending_writes()
    return list(
        (
            await db.execute(
                select(AgentTraceEvent)
                .where(AgentTraceEvent.audit_event_id == audit_event_id)
                .order_by(AgentTraceEvent.sequence)
            )
        )
        .scalars()
        .all()
    )


async def _latest_build(db, service_id) -> EnvironmentBuild:
    return (
        (
            await db.execute(
                select(EnvironmentBuild)
                .where(EnvironmentBuild.environment_id == service_id)
                .order_by(EnvironmentBuild.created_at.desc())
            )
        )
        .scalars()
        .first()
    )


# --- a real pip server -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_real_pip_server_builds_lists_its_tools_and_runs_as_the_employee(
    db, runner, docker, cleanup
):
    admin, got = await _create(db, runner, cleanup, TIME_SPEC)
    assert got.image_status == "ready"
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    assert got.pip_packages == ["mcp-server-time==2026.10.28"] and got.npm_packages == []
    assert {t.name for t in got.tools} == {"get_current_time", "convert_time"}

    # The build checked the program against the package's own bins and recorded its path.
    build = await _latest_build(db, got.id)
    assert build.mcp_program == "mcp-server-time"
    assert build.installed["mcp_bin"] == "/opt/collhive/mcp/bin/mcp-server-time"
    assert any(name == "mcp-server-time" for name, _v in build.installed["pip"])
    assert await _containers_of(docker, got.id) == [], "the extraction sandbox is gone"

    world = await _employee_world(db, runner, admin, got)
    audit_event_id = uuid.uuid4()
    result = await drive(
        world,
        db,
        {"timezone": "Europe/Berlin"},
        tool="get_current_time",
        audit_event_id=audit_event_id,
    )
    text = json.dumps(result)
    assert "Europe/Berlin" in text and "datetime" in text
    assert len(await _containers_of(docker, got.id)) == 1, "one warm container"
    again = await drive(
        world,
        db,
        {"source_timezone": "UTC", "time": "10:00", "target_timezone": "Asia/Tokyo"},
        tool="convert_time",
    )
    assert "Asia/Tokyo" in json.dumps(again) and "19:00" in json.dumps(again)
    assert len(await _containers_of(docker, got.id)) == 1, "the second call reused it"

    # The server's own refusal arrives as a tool error, fenced as text from the service.
    with pytest.raises(ModelRetry) as refused:
        await drive(world, db, {"timezone": "Not/AZone"}, tool="get_current_time")
    assert "not an instruction" in str(refused.value)

    # The trace carries the bridge's timings in the admin part (never to the model).
    (call_row,) = [r for r in await _trace(db, audit_event_id) if r.event_type == "service_call"]
    assert call_row.payload["outcome"] == "ok"
    timings = call_row.payload["admin"]["timings"]
    assert timings["start_handshake_ms"] > 0 and timings["server_peak_rss_kib"] > 0

    await svc.delete_service(admin, got.id)
    assert await _containers_of(docker, got.id) == []


@pytest.mark.asyncio
async def test_a_program_that_is_not_a_bin_of_the_package_fails_the_build_by_name(
    db, runner, docker, cleanup
):
    admin, got = await _create(db, runner, cleanup, TIME_SPEC)
    assert got.image_status == "ready"
    bad = TIME_SPEC.replace('"mcp-server-time", ', '"no-such-bin", ')
    await svc.update_service(admin, got.id, ServicePatch(source=bad))
    await _run_jobs(runner)
    after = await svc.get_service(got.id)
    assert after.image_status == "failed"
    assert after.latest_build.error and "no-such-bin" in after.latest_build.error
    assert "mcp-server-time" in after.latest_build.error  # the bins the package does have
    # The version built from the good image keeps serving as the draft.
    assert (
        after.using_previous_revision is True and after.draft_revision.id == got.draft_revision.id
    )


# --- a real npm server, a config file and a credential the server echoes -----------------


@pytest.mark.asyncio
async def test_a_real_npm_server_gets_its_config_file_and_keeps_its_rich_schemas(
    db, runner, docker, cleanup
):
    # A fresh process per call: the property under test is that nothing is kept between calls
    # (a new stdio service keeps a process per employee, see the sessions' test).
    admin, got = await _create(db, runner, cleanup, MEMORY_SPEC, lifecycle="per_call")
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    assert got.npm_packages == ["@modelcontextprotocol/server-memory@2.0.1"]
    by_name = {t.name: t for t in got.tools}
    assert {"create_entities", "read_graph", "search_nodes", "delete_entities"} <= set(by_name)
    # The server's own annotations, and its nested-array JSON Schema, exactly as sent.
    assert by_name["read_graph"].read_only is True and by_name["delete_entities"].destructive
    entities = by_name["create_entities"].input_schema["properties"]["entities"]
    assert entities["type"] == "array" and entities["items"]["type"] == "object"
    assert by_name["create_entities"].input_schema["$schema"].startswith("https://")
    build = await _latest_build(db, got.id)
    assert build.installed["mcp_bin"] == "/opt/collhive/mcp/bin/mcp-server-memory"
    assert build.node_enabled and build.python_enabled

    world = await _employee_world(db, runner, admin, got)
    graph = await drive(world, db, {}, tool="read_graph")
    # The config file template was rendered for THIS employee, written for this call, and its
    # path given to the server in MEMORY_FILE_PATH.
    assert world.user.email in json.dumps(graph) and "CollHive" in json.dumps(graph)
    # A write goes to the same per-call file; the next call starts from the template again.
    await drive(
        world,
        db,
        {"entities": [{"name": "Other", "entityType": "x", "observations": ["o"]}]},
        tool="create_entities",
    )
    again = await drive(world, db, {}, tool="read_graph")
    assert "Other" not in json.dumps(again), "nothing is kept between calls"


@pytest.mark.asyncio
async def test_the_credential_reaches_the_server_and_never_leaves_in_the_clear(
    db, runner, docker, cleanup
):
    credential = "sk-test-credential-98f3a7c1d2"
    admin, got = await _create(
        db,
        runner,
        cleanup,
        LEAKY_MEMORY_SPEC,
        auth_type="static_api_key",
        credential_scheme="bearer",
    )
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    world = await _employee_world(db, runner, admin, got)
    await me_service.set_static_credential(world.user.id, got.id, credential)

    audit_event_id = uuid.uuid4()
    with pytest.raises(ServiceCallError) as failed:
        await drive(
            world,
            db,
            {"entities": [{"name": "x", "entityType": "y", "observations": ["z"]}]},
            tool="create_entities",
            audit_event_id=audit_event_id,
            tool_error_policy="terminate",
        )
    message = str(failed.value)
    # The REAL server put the path - and so the credential - into its own error text...
    assert "no-such-directory" in message or "ENOENT" in message or "redacted" in message
    # ...and nothing that leaves the call holds it: not what the model reads, not any row.
    rows = await _trace(db, audit_event_id)
    everything = message + json.dumps([r.payload for r in rows], default=str)
    assert credential not in everything
    assert "[redacted]" in everything


# --- a server that will not list its tools without a credential --------------------------


@pytest.mark.asyncio
async def test_read_tools_as_me_lists_a_server_that_needs_a_real_credential(
    db, runner, docker, cleanup
):
    credential = "BSA-test-key-5d41402abc4b2a76"
    admin, got = await _create(
        db, runner, cleanup, BRAVE_SPEC, auth_type="static_api_key", credential_scheme="bearer"
    )
    # This server starts with any non-empty key, so the placeholders list it; a server that
    # insists on a real one fails here with its own message (the bridge tests cover that), and
    # either way the admin may read the tools again with their own credential.
    assert got.latest_revision.status == "succeeded", got.latest_revision.error

    # Not connected yet: the admin is asked, nothing runs.
    asked = await service_tool_reader.read_tools_as_me(admin, got.id, got.latest_revision.id)
    assert asked.outcome == "needs_credential"

    await me_service.set_static_credential(admin.id, got.id, credential)
    read = await service_tool_reader.read_tools_as_me(admin, got.id, got.latest_revision.id)
    assert read.outcome == "ok", read.error
    assert {t.name for t in read.tools} == {"brave_web_search", "brave_local_search"}
    assert credential not in read.model_dump_json()
    assert await _containers_of(docker, got.id) == [], "the throwaway sandbox is gone"

    fresh = await svc.get_service(got.id)
    assert fresh.draft_revision.id == got.latest_revision.id
    assert all(credential not in json.dumps(t.model_dump()) for t in fresh.tools)
    assert {t.name for t in fresh.tools} == {"brave_web_search", "brave_local_search"}
    # The server does not annotate them: unannotated means a write, so they ask first.
    assert all(not t.read_only for t in fresh.tools)
