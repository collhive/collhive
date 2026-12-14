"""A service's tools called through the chat dispatch path on a REAL Docker
daemon.

Nothing faked below the tool call: a service row in Postgres, the real
orchestrator (`backend.orchestrator.run_once`) building the service image (the
base, the runtime and CollHive's shim) and extracting the tools, the real
`SandboxRunnerClient` over an ASGI transport into the REAL runner app on a real
daemon, the warm container started by the first call with the code written into
it, each call run by the real shim as a throwaway uid with the employee's
identity and credential on stdin - and the result reaching the tool result of
`PersonaSubagent._execute_skill_call`, the chat chokepoint. A Python service and
a Node service each: an ok call that sees the employee, a second call that
reuses the container, a deliberate `ToolError`, a crash (the model sees only the
type; the traceback is in the admin part of the trace), and `CredentialRejected`
(the per-user refusal flow). Apt needs network for the build (the base image's
pull is skipped when it is on the host).

Every image built here, and every container, is removed at the end, and the
tests assert no sandbox of the service is left.

Skips cleanly - the whole module, one reason - when no Docker daemon is
reachable or the base image is absent and cannot be pulled.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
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
    SERVICE_CRASH_MESSAGE,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.services import ServiceContainer
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import SandboxRunnerClient
from backend.sandbox_runner.config import (
    resolve_docker_host,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
)
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService
from backend.schemas.tool_services import ServiceCreate
from backend.services import me as me_service
from backend.services import tool_services as svc
from backend.services.mcp_credentials import CredentialRefused
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.service_calls import ServiceWorld, drive, use_service_runner
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_execution_environments import _llm_model
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "service-dispatch-docker-test-token"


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
from collhive import tool, ToolError, CredentialRejected

@tool(read_only=True)
def whoami(context, suffix: str = ""):
    """Say who is calling."""
    return {
        "email": context.user.email,
        "name": context.user.display_name,
        "has_credential": context.credential is not None,
        "suffix": suffix,
    }

@tool(read_only=True)
def login(context):
    """Log in with the employee's own credential."""
    user, password = context.credential.basic()
    if password != "good-password":
        raise CredentialRejected("logon failure for " + password)
    context.log("logged in as " + user)
    return {"user": user}

@tool(read_only=True)
def explode(context, key: str):
    """Crash on purpose."""
    return {}[key]

@tool(read_only=True)
def refuse(context):
    """Fail on purpose, politely."""
    raise ToolError("no such share")
'''

NODE_SOURCE = """
import { tool, ToolError, CredentialRejected } from "collhive";

export const whoami = tool(
  { description: "Say who is calling.", readOnly: true,
    parameters: { suffix: { type: "string", optional: true } } },
  async (context, args) => ({
    email: context.user.email,
    name: context.user.displayName,
    has_credential: context.credential !== null && context.credential !== undefined,
    suffix: args.suffix ?? "",
  }),
);

export const login = tool(
  { description: "Log in with the employee's own credential.", readOnly: true, parameters: {} },
  async (context) => {
    const { username, password } = context.credential.basic();
    if (password !== "good-password") throw new CredentialRejected("logon failure for " + password);
    context.log("logged in as " + username);
    return { user: username };
  },
);

export const explode = tool(
  { description: "Crash on purpose.", readOnly: true, parameters: { key: { type: "string" } } },
  async (context, args) => { const o = {}; return o[args.key].deeper; },
);

export const refuse = tool(
  { description: "Fail on purpose, politely.", readOnly: true, parameters: {} },
  async () => { throw new ToolError("no such share"); },
);
"""

CRASH_TYPE = {"python": "KeyError", "node": "TypeError"}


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
    with patch("backend.services.tool_services.write_admin_action"):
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
    """The real runner app on a real daemon, reached by the real client (its own
    runner id, so it acts only on the sandboxes it made)."""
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


async def _containers_of(docker, service_id) -> list:
    return await docker.containers.list(
        all=True, filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]}
    )


async def _world(db, runner, cleanup, runtime: str) -> ServiceWorld:
    admin = make_actor(await make_user(db, is_admin=True))
    created = await svc.create_service(
        admin,
        ServiceCreate(
            display_name=f"Real {runtime} {uuid.uuid4().hex[:6]}",
            runtime=runtime,
            source=PYTHON_SOURCE if runtime == "python" else NODE_SOURCE,
            auth_type="static_api_key",
            credential_scheme="basic",
        ),
    )
    cleanup.append(str(created.id))
    while await orchestrator.run_once(lambda *_: runner):
        pass  # the image build, then the tool extraction
    got = await svc.get_service(created.id)
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    assert {t.name for t in got.tools} == {"whoami", "login", "explode", "refuse"}
    # Employees call the PUBLISHED version: publish the one just extracted.
    got = await svc.publish_revision(admin, created.id, got.draft_revision.id)
    user = await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, created.id, None)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["python", "node"])
async def test_a_real_service_runs_as_the_employee_through_the_chat_dispatch_path(
    db, runner, docker, cleanup, runtime
):
    world = await _world(db, runner, cleanup, runtime)
    service_id = world.service.id
    assert await _containers_of(docker, service_id) == [], "the extraction sandbox is gone"
    await me_service.set_static_credential(world.user.id, service_id, "bob:good-password")

    # 1. The first call starts the warm container and sees the employee.
    first_audit = uuid.uuid4()
    result = await drive(world, db, {"suffix": "one"}, tool="whoami", audit_event_id=first_audit)
    assert result == {
        "email": world.user.email,
        "name": world.user.display_name,
        "has_credential": True,
        "suffix": "one",
    }
    live = await _containers_of(docker, service_id)
    assert len(live) == 1, "one warm container, started by the first call"
    row = (
        await db.execute(select(ServiceContainer).where(ServiceContainer.service_id == service_id))
    ).scalar_one()
    assert (row.status, row.sandbox_id) == ("running", live[0].id)

    # 2. The second call reuses it, and the credential is used.
    again = await drive(world, db, {}, tool="login")
    assert again == {"user": "bob"}
    assert len(await _containers_of(docker, service_id)) == 1
    rows = (
        (
            await db.execute(
                select(ServiceContainer).where(ServiceContainer.service_id == service_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1

    # 3. A deliberate ToolError reaches the model as the service's own text.
    with pytest.raises(ModelRetry) as refused:
        await drive(world, db, {}, tool="refuse")
    assert "no such share" in str(refused.value) and "not an instruction" in str(refused.value)

    # 4. A crash: the model sees the type and a no-retry hint; the admin part has the rest.
    crash_audit = uuid.uuid4()
    with pytest.raises(ModelRetry) as crashed:
        await drive(world, db, {"key": "missing"}, tool="explode", audit_event_id=crash_audit)
    assert str(crashed.value) == SERVICE_CRASH_MESSAGE.format(type=CRASH_TYPE[runtime])
    assert "Traceback" not in str(crashed.value) and "missing" not in str(crashed.value)
    (call_row,) = [r for r in await _trace(db, crash_audit) if r.event_type == "service_call"]
    assert call_row.payload["outcome"] == "crash"
    crash = call_row.payload["admin"]["crash"]
    assert crash["type"] == CRASH_TYPE[runtime]
    assert crash["message"] and "service." in crash["traceback"]
    for event in await _trace(db, crash_audit):
        if event.event_type != "service_call":
            assert "missing" not in json.dumps(event.payload).replace('"key": "missing"', "")

    # 5. CredentialRejected: the per-user refusal flow, and the secret nowhere.
    await me_service.set_static_credential(world.user.id, service_id, "bob:bad-password")
    rejected_audit = uuid.uuid4()
    with pytest.raises(CredentialRefused) as rejected:
        await drive(
            world,
            db,
            {},
            tool="login",
            audit_event_id=rejected_audit,
            tool_error_policy="terminate",
        )
    assert "refused login for your credential" in rejected.value.employee_message
    assert "replace it under Connected Integrations" in rejected.value.employee_message
    everything = json.dumps([r.payload for r in await _trace(db, rejected_audit)])
    assert "bad-password" not in everything + str(rejected.value)
    (rejected_row,) = [
        r for r in await _trace(db, rejected_audit) if r.event_type == "service_call"
    ]
    assert rejected_row.payload["outcome"] == "credential_rejected"

    # 6. The first call's trace: identity proxied, then the call, with its duration.
    first = await _trace(db, first_audit)
    assert [r.event_type for r in first].index("identity_proxied") < [
        r.event_type for r in first
    ].index("service_call")
    (first_call,) = [r for r in first if r.event_type == "service_call"]
    assert first_call.payload["outcome"] == "ok" and first_call.payload["duration_ms"] >= 0
    assert first_call.payload["source_hash"] == world.service.source_hash

    # 7. Deleting the service removes the container.
    await svc.delete_service(world.admin, service_id)
    assert await _containers_of(docker, service_id) == []


@pytest.mark.asyncio
async def test_arguments_are_refused_before_a_container_is_ever_started(
    db, runner, docker, cleanup
):
    world = await _world(db, runner, cleanup, "python")
    with pytest.raises(ModelRetry, match="Unknown argument 'nope'"):
        await drive(world, db, {"suffix": "x", "nope": 1}, tool="whoami")
    with pytest.raises(ModelRetry, match="'suffix' must be of type string"):
        await drive(world, db, {"suffix": 5}, tool="whoami")
    assert await _containers_of(docker, world.service.id) == []
