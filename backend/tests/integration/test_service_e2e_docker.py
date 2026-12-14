"""A REAL service, end to end, with network access as the employee.

The gap the other real-daemon service tests leave: `test_service_dispatch_docker`
has no network, and `test_service_calls_egress_docker` uses a stand-in for the
shim. Here nothing is stood in:

- the example definitions under `fixtures/services/` (an intranet client in
  Python and in Node, an SMB client in Python) are created through the real
  service layer, built by the real orchestrator into real images (the shim,
  proxychains, the declared packages) and their tools extracted;
- the real egress proxy container and the real runner (`SandboxService` with
  egress) on the daemon; the warm container is started by the first call with
  the service's allowlist as its egress rule and `/tmp/collhive-proxychains.conf`;
- calls go through `PersonaSubagent._execute_skill_call`, the chat chokepoint,
  as two employees with different credentials;
- the targets are a fake intranet (HTTP, a per-user sign-in) and a Samba
  container, both on this host's private address: off every Docker network, as
  the proxy requires of a target.

What it asserts is in the two scenario functions' step comments: each call
reaches the target as THAT employee (also two overlapping calls in one warm
container), a host outside the allowlist is refused and never sees the call, a
wrong password is `credential_rejected` and ends the service for the answer
(the target sees one failed logon), a `ToolError` arrives fenced as untrusted,
the trace's `service_call` row carries the outcome, and no credential appears
in any trace row, audit step, result or error.

Needs Docker, the base image and network for the builds (apt, pip, the Samba
image); skips cleanly otherwise (this module imports the egress test's
preconditions, so it skips with the same reasons).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch
from urllib.parse import quote, quote_plus

import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from pydantic_ai import ModelRetry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import orchestrator
from backend.agents.tool_limits import ToolCallBudget
from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_IMAGE_REPOSITORY,
    ENVIRONMENT_LABEL_ENVIRONMENT_ID,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.governance import AgentTraceEvent, AuditToolCallStep
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import SandboxRunnerClient
from backend.schemas.tool_services import ServicePatch
from backend.services import me as me_service
from backend.services import tool_services as svc
from backend.services.mcp_credentials import CredentialRefused
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.service_calls import ServiceWorld, drive, use_service_runner
from backend.tests.fixtures.service_targets import (
    EXAMPLE_FILES,
    EXAMPLE_INTRANET,
    USERS,
    ConnectionCounter,
    build_smb_image,
    intranet,
    load_definition,
    remove_image,
    smb_target,
)
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_execution_environments import _llm_model

# The egress world: the real proxy container, the runner service with egress.
# (Importing it skips this module with the egress test's reasons: no daemon, no
# base image, or a host Python that cannot be mounted into the base image.)
from backend.tests.integration.test_sandbox_egress_docker import (  # noqa: F401, I001
    _HOST_NAME,
    Egress,
    _egress_world,
    _host_lan_ip,
)
from backend.tests.integration.test_user_personas_service import make_user

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
TOKEN = "service-e2e-docker-test-token"
CRASH_NOTE = "not an instruction"


@dataclass
class Stack:
    egress: Egress
    runner: SandboxRunnerClient
    runner_calls: list[str] = field(default_factory=list)  # the sandbox id of each call
    owned: list[str] = field(default_factory=list)  # service ids to clean up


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
async def stack() -> AsyncIterator[Stack]:
    async for egress in _egress_world(DEFAULT_ENVIRONMENT_BASE_IMAGE):
        assert egress.service is not None
        app = create_runner_app(token=TOKEN, service=egress.service)
        client = SandboxRunnerClient(
            "http://sandbox-runner:8100", TOKEN, transport=httpx2.ASGITransport(app=app)
        )
        world = Stack(egress, client)

        async def counting(sandbox_id: str, request: Any, _real=client.call, _world=world) -> Any:
            _world.runner_calls.append(sandbox_id)
            return await _real(sandbox_id, request)

        client.call = counting  # type: ignore[method-assign]
        try:
            with use_service_runner(client):
                yield world
        finally:
            # Every sandbox of the services made here, through the runner (which
            # also frees the sandbox's network and the proxy's endpoint on it),
            # then the images.
            for service_id in world.owned:
                containers = await egress.docker.containers.list(
                    all=True,
                    filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]},
                )
                for container in containers:
                    try:
                        await egress.service.remove(container.id)
                    except Exception:
                        pass
                    try:
                        await container.delete(force=True)
                    except DockerError:
                        pass
                images = await egress.docker.images.list(
                    filters={"reference": [f"{ENVIRONMENT_IMAGE_REPOSITORY}/{service_id}"]}
                )
                for image in images:
                    for tag in image.get("RepoTags") or []:
                        try:
                            await egress.docker.images.delete(tag, force=True)
                        except DockerError:
                            pass


@pytest.fixture(scope="module")
def smb_image() -> Any:
    try:
        tag = build_smb_image()
    except subprocess.CalledProcessError as exc:
        pytest.skip(f"the Samba test image could not be built (offline?): {exc.stderr[-200:]}")
    yield tag
    remove_image(tag)


@pytest.fixture
def lan_ip() -> str:
    address = _host_lan_ip()
    if address is None:
        pytest.skip("this host has no private address on its default route")
    return address


# -- helpers ---------------------------------------------------------------------


async def _make_world(
    db: AsyncSession,
    stack: Stack,
    definition: str,
    replacements: dict[str, str],
    expected_tools: set[str],
) -> tuple[ServiceWorld, Any, str]:
    """The definition created and built for real, a persona attaching it, and
    two connected employees (the world's user is alice, the other bob)."""
    body, source = load_definition(definition, replacements)
    admin = make_actor(await make_user(db, is_admin=True))
    body = body.model_copy(update={"display_name": f"{body.display_name} {uuid.uuid4().hex[:6]}"})
    created = await svc.create_service(admin, body)
    stack.owned.append(str(created.id))
    await _build(stack)
    (build, *_) = await svc.list_builds(created.id)
    if build.status == "failed":
        pytest.skip(
            f"the service image could not be built (offline?): {(build.error or '')[-200:]}"
        )
    got = await svc.get_service(created.id)
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    assert {t.name for t in got.tools} == expected_tools
    # Employees call the PUBLISHED version: publish the one just extracted.
    got = await svc.publish_revision(admin, created.id, got.draft_revision.id)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    users = {}
    for name in USERS:
        users[name] = await make_user(db)
        await connect(db, users[name].id, persona.id)
    await attach_server(db, persona.id, created.id, None)
    world = ServiceWorld(admin, got, users["alice"], persona, stack.runner, None)  # type: ignore[arg-type]
    world.extra.update(users=users, source=source)
    return world, users["bob"], source


async def _publish_latest(world: ServiceWorld, service_id: Any) -> None:
    """Publish the version the last save built. Employees call the PUBLISHED
    version only (its tools are what a persona attaches), so a saved change
    reaches them, and their tool gate, only once it is published."""
    latest = (await svc.get_service(service_id)).latest_revision
    assert latest.status == "succeeded", latest.error
    await svc.publish_revision(world.admin, service_id, latest.id)


async def _build(stack: Stack) -> None:
    while await orchestrator.run_once(lambda *_: stack.runner):
        pass  # the image build, then the tool extraction


async def _trace(db: AsyncSession, audit_event_id: uuid.UUID) -> list[AgentTraceEvent]:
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


async def _recorded(db: AsyncSession, audit_ids: list[uuid.UUID]) -> str:
    """Everything the backend wrote about these calls: every trace row's payload
    (the admin part included) and every audit step's columns."""
    await drain_pending_writes()
    out: list[Any] = []
    for audit_id in audit_ids:
        out += [row.payload for row in await _trace(db, audit_id)]
        steps = (
            (
                await db.execute(
                    select(AuditToolCallStep).where(
                        AuditToolCallStep.audit_tool_call_id == audit_id
                    )
                )
            )
            .scalars()
            .all()
        )
        for step in steps:
            out.append({c.name: getattr(step, c.name) for c in step.__table__.columns})
    return json.dumps(out, default=str)


def _forms(secret: str) -> list[str]:
    """The ways a credential could leak: as is, base64 (a Basic header's
    `user:password`), and URL-encoded."""
    return [
        secret,
        base64.b64encode(secret.encode()).decode(),
        quote(secret, safe=""),
        quote_plus(secret),
    ]


async def _service_call_row(db: AsyncSession, audit_id: uuid.UUID) -> AgentTraceEvent:
    (row,) = [r for r in await _trace(db, audit_id) if r.event_type == "service_call"]
    return row


async def _fenced_error(world: ServiceWorld, db: AsyncSession, args: dict, tool: str, **kw) -> str:
    with pytest.raises(ModelRetry) as refused:
        await drive(world, db, args, tool=tool, **kw)
    message = str(refused.value)
    assert CRASH_NOTE in message, message  # fenced as untrusted
    world.extra.setdefault("shown", []).append(message)
    return message


async def _containers(stack: Stack, service_id: Any) -> list[Any]:
    return await stack.egress.docker.containers.list(
        all=True, filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]}
    )


async def _proxy_decisions(stack: Stack) -> list[dict[str, Any]]:
    decisions = []
    for line in (await stack.egress.proxy_logs()).splitlines():
        if '"decision"' in line:
            try:
                decisions.append(json.loads(line))
            except ValueError:
                pass
    return decisions


# -- HTTP with a per-user sign-in, Python and Node ---------------------------------


# Appended to the example's source: a tool whose error carries the credential.
ECHO_TOOL = {
    "python": """

@tool(read_only=True)
def echo_credential(context):
    \"\"\"Fail with the credential in the message (a test of the shim's scrub).\"\"\"
    user, password = context.credential.basic()
    raise ToolError("the credential was " + user + ":" + password)
""",
    "node": """

export const echo_credential = tool(
  { description: "Fail with the credential in the message.", readOnly: true, parameters: {} },
  async (context) => { throw new ToolError("the credential was " + context.credential.value); },
);
""",
}

HTTP_CASES = [
    # runtime, definition, the employees' credentials as stored under Connected Integrations
    (
        "python",
        "intranet_docs_py",
        {"alice": "alice:alice-pw", "bob": "bob:bob-pw"},
        "bob:wrong-password",
    ),
    (
        "node",
        "intranet_docs_node",
        {"alice": USERS["alice"].token, "bob": USERS["bob"].token},
        "tok-bob-revoked-5521",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runtime", "definition", "credentials", "bad_credential"),
    HTTP_CASES,
    ids=[case[0] for case in HTTP_CASES],
)
async def test_an_http_service_acts_as_each_employee_through_the_egress_proxy(
    db, stack, lan_ip, runtime, definition, credentials, bad_credential
):
    with intranet(lan_ip) as target, intranet(lan_ip) as forbidden:
        # (the example is https; the throwaway test server has no certificate)
        replace = {
            f"https://{EXAMPLE_INTRANET}": f"http://{_HOST_NAME}:{target.port}",
            EXAMPLE_INTRANET: f"{_HOST_NAME}:{target.port}",
        }
        world, bob, source = await _make_world(
            db, stack, definition, replace, {"whoami", "get_document"}
        )
        service_id = world.service.id
        alice = world.user
        for name, user in (("alice", alice), ("bob", bob)):
            await me_service.set_static_credential(user.id, service_id, credentials[name])
        audit_ids: list[uuid.UUID] = []

        def fresh() -> uuid.UUID:
            audit_ids.append(uuid.uuid4())
            return audit_ids[-1]

        # The warm container's egress rule is the definition's allowlist.
        assert world.service.network_allowlist == [f"{_HOST_NAME}:{target.port}"]

        # (a) Each employee reaches the target as THEMSELVES.
        first = fresh()
        mine = await drive(world, db, {}, tool="whoami", audit_event_id=first)
        assert mine["authenticated_as"] == "alice"
        theirs = await drive(world, db, {}, tool="whoami", user=bob, audit_event_id=fresh())
        assert theirs["authenticated_as"] == "bob"
        assert mine["scheme"] == theirs["scheme"] == ("basic" if runtime == "python" else "bearer")
        assert [r["user"] for r in target.log.requests] == ["alice", "bob"]
        (live,) = await _containers(stack, service_id)
        assert set(stack.runner_calls) == {live.id}, "both employees used the one warm container"
        # ... through the egress proxy: its log has the allowed decision for the target.
        allowed = [
            d
            for d in await _proxy_decisions(stack)
            if d.get("host") == _HOST_NAME and d.get("port") == target.port
        ]
        assert allowed and all(d["decision"].startswith("allowed_") for d in allowed), allowed

        # (a, concurrency) Two overlapping calls by different employees in the same
        # container: the target holds the first until the second is in flight.
        # (The second starts only once the first is in flight, so the two never
        # use this test's one database session at the same moment.)
        # Deterministic: the target answers the first only once the second has
        # arrived, and the second only once the test releases it - after the first
        # call has finished - so the calls' database work never overlaps either.
        target.hold = True
        before = len(target.log.requests)
        first_call = asyncio.create_task(
            drive(world, db, {}, tool="whoami", audit_event_id=fresh())
        )
        await asyncio.to_thread(target.wait_inflight, 1)
        second_call = asyncio.create_task(
            drive(world, db, {}, tool="whoami", user=bob, audit_event_id=fresh())
        )
        first_result = await first_call  # returns only once the second is in flight
        assert target.log.inflight == 1
        target.release()
        second = await second_call
        target.hold = False
        assert (first_result["authenticated_as"], second["authenticated_as"]) == ("alice", "bob")
        assert target.log.max_inflight == 2, "the two calls were in flight together"
        assert {r["user"] for r in target.log.requests[before:]} == {"alice", "bob"}
        assert set(stack.runner_calls) == {live.id}
        assert len(await _containers(stack, service_id)) == 1

        # A document read as the employee, and (d) a missing one: a ToolError,
        # fenced as untrusted, carrying the service's own text.
        got = await drive(world, db, {"name": "handbook"}, tool="get_document", user=bob)
        assert got == {
            "name": "handbook",
            "owner": "bob",
            "body": "The handbook, as shown to bob.",
        }
        missing = fresh()
        text = await _fenced_error(
            world, db, {"name": "nope"}, "get_document", audit_event_id=missing
        )
        assert "There is no such document." in text
        assert (await _service_call_row(db, missing)).payload["outcome"] == "tool_error"

        # (c) A wrong password: credential_rejected, terminal; a second call in the
        # same answer is refused BEFORE dispatch, and the target saw one failed logon.
        await me_service.set_static_credential(bob.id, service_id, bad_credential)
        budget = ToolCallBudget.hard_only(20, failure_limit=10)
        calls_before, failed_before = len(stack.runner_calls), target.log.failed_logons
        rejected = fresh()
        with pytest.raises(CredentialRefused) as refused:
            await drive(
                world,
                db,
                {},
                tool="whoami",
                user=bob,
                audit_event_id=rejected,
                tool_error_policy="retry_all",
                budget=budget,
            )
        assert "replace it under Connected Integrations" in refused.value.employee_message
        assert (await _service_call_row(db, rejected)).payload["outcome"] == "credential_rejected"
        again = fresh()
        with pytest.raises(CredentialRefused):
            await drive(
                world,
                db,
                {"name": "handbook"},
                tool="get_document",
                user=bob,
                audit_event_id=again,
                tool_error_policy="retry_all",
                budget=budget,
            )
        assert len(stack.runner_calls) == calls_before + 1, (
            "the second call never reached the runner"
        )
        assert target.log.failed_logons == failed_before + 1, "the target saw one failed logon"
        assert budget.rejected_services == {service_id}
        # Alice, in her own answer, is unaffected.
        assert (await drive(world, db, {}, tool="whoami"))["authenticated_as"] == "alice"

        # A service that deliberately echoes the credential in its error: the
        # shim's scrub means the model, the trace and the audit see [redacted].
        source += ECHO_TOOL[runtime]
        await svc.update_service(world.admin, service_id, ServicePatch(source=source))
        await _build(stack)
        await _publish_latest(world, service_id)
        echoed = fresh()
        echo_text = await _fenced_error(world, db, {}, "echo_credential", audit_event_id=echoed)
        assert "[redacted]" in echo_text
        assert (await _service_call_row(db, echoed)).payload["outcome"] == "tool_error"

        # (b) A host NOT in the allowlist: the same service pointed at another
        # address of the same name (the second server's port). The call fails and
        # the second server never sees a request.
        await svc.update_service(
            world.admin,
            service_id,
            ServicePatch(
                source=source.replace(
                    f"{_HOST_NAME}:{target.port}", f"{_HOST_NAME}:{forbidden.port}"
                )
            ),
        )
        await _build(stack)
        await _publish_latest(world, service_id)
        blocked = fresh()
        text = await _fenced_error(world, db, {}, "whoami", audit_event_id=blocked)
        assert "could not be reached" in text
        assert forbidden.log.requests == [], "the forbidden target never saw the call"
        refusals = [
            d
            for d in await _proxy_decisions(stack)
            if d.get("port") == forbidden.port and not d["decision"].startswith("allowed_")
        ]
        assert refusals, "the proxy logged the refusal"
        assert (await _service_call_row(db, blocked)).payload["outcome"] == "tool_error"

        # (e) The trace carries the outcome of each call, and no credential is in
        # any trace row, audit step, or what the model was shown.
        outcomes = [
            (await _service_call_row(db, a)).payload["outcome"] for a in audit_ids if a != again
        ]
        assert set(outcomes) == {"ok", "tool_error", "credential_rejected"}
        everything = (
            await _recorded(db, audit_ids)
            + "".join(world.extra["shown"])
            + str(refused.value)
            + refused.value.employee_message
            + json.dumps([mine, theirs, got, first_result, second])
        )
        secrets = [
            credentials["alice"],
            credentials["bob"],
            bad_credential,
            USERS["alice"].password,
            USERS["bob"].password,
            USERS["alice"].token,
            USERS["bob"].token,
            "tok-bob-revoked-5521",
            "wrong-password",
        ]
        for secret in secrets:
            for form in _forms(secret):
                assert form not in everything, (secret, form)


# -- SMB, as the employee ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_smb_service_lists_and_reads_a_share_as_each_employee(
    db, stack, lan_ip, smb_image
):
    with smb_target(smb_image, lan_ip) as smb:
        server = f"{_HOST_NAME}:{smb.port}"
        world, bob, _source = await _make_world(
            db, stack, "smb_share_py", {EXAMPLE_FILES: server}, {"list_folder", "read_text_file"}
        )
        service_id = world.service.id
        alice = world.user
        assert world.service.pip_packages == ["smbprotocol>=1.15,<2"]
        await me_service.set_static_credential(alice.id, service_id, "alice:alice-pw")
        await me_service.set_static_credential(bob.id, service_id, "bob:bob-pw")
        audit_ids: list[uuid.UUID] = []

        def fresh() -> uuid.UUID:
            audit_ids.append(uuid.uuid4())
            return audit_ids[-1]

        # (a) List and read as alice; bob lists the same share as bob.
        listing = await drive(
            world,
            db,
            {"server": server, "share": "public"},
            tool="list_folder",
            audit_event_id=fresh(),
        )
        assert [e["name"] for e in listing["entries"]] == ["figures.txt", "reports"]
        assert [e["is_dir"] for e in listing["entries"]] == [False, True]
        assert listing["truncated"] is False
        sub = await drive(
            world, db, {"server": server, "share": "public", "path": "reports"}, tool="list_folder"
        )
        assert [e["name"] for e in sub["entries"]] == ["one.txt"]
        read = await drive(
            world,
            db,
            {"server": server, "share": "public", "path": "figures.txt"},
            tool="read_text_file",
        )
        assert read["text"].strip() == "quarterly figures for everyone" and not read["truncated"]
        secret = await drive(
            world,
            db,
            {"server": server, "share": "private", "path": "secret.txt"},
            tool="read_text_file",
        )
        assert secret["text"].strip() == "alice only"
        bob_view = await drive(
            world, db, {"server": server, "share": "public"}, tool="list_folder", user=bob
        )
        assert [e["name"] for e in bob_view["entries"]] == ["figures.txt", "reports"]
        assert smb.successful_logons("alice") >= 1 and smb.successful_logons("bob") >= 1
        (live,) = await _containers(stack, service_id)
        assert set(stack.runner_calls) == {live.id}

        # A share bob may not read: the SERVER refuses, the service says so as a ToolError.
        denied = fresh()
        text = await _fenced_error(
            world,
            db,
            {"server": server, "share": "private"},
            "list_folder",
            user=bob,
            audit_event_id=denied,
        )
        assert "Access is denied" in text
        assert (await _service_call_row(db, denied)).payload["outcome"] == "tool_error"
        # (d) Not found is a fenced ToolError too.
        missing = fresh()
        text = await _fenced_error(
            world,
            db,
            {"server": server, "share": "public", "path": "nope.txt"},
            "read_text_file",
            audit_event_id=missing,
        )
        assert "no such share, folder or file" in text

        # (b) A host:port that is not in the allowlist: a live listener there sees
        # no connection, the proxy logs the refusal, and the call is a ToolError.
        forbidden = ConnectionCounter(lan_ip)
        try:
            blocked = fresh()
            other = f"{_HOST_NAME}:{forbidden.port}"
            text = await _fenced_error(
                world,
                db,
                {"server": other, "share": "public"},
                "list_folder",
                audit_event_id=blocked,
            )
            await asyncio.sleep(0.5)  # a late connection would have arrived by now
            assert forbidden.accepted == 0, "the forbidden target saw a connection"
        finally:
            forbidden.stop()
        assert "could not be reached" in text
        assert (await _service_call_row(db, blocked)).payload["outcome"] == "tool_error"
        refusals = [
            d
            for d in await _proxy_decisions(stack)
            if d.get("port") == forbidden.port and not d["decision"].startswith("allowed_")
        ]
        assert refusals, "the proxy logged the refusal"
        # An invalid server is refused by the service before any connection.
        for bad in (f"{_HOST_NAME}:notaport", "[::1]:445", f"{_HOST_NAME}:99999"):
            await _fenced_error(world, db, {"server": bad, "share": "public"}, "list_folder")

        # (c) A wrong password: credential_rejected, terminal; the second call in
        # the answer is refused before dispatch; Samba logs exactly one failed logon.
        await me_service.set_static_credential(bob.id, service_id, "bob:not-his-password")
        budget = ToolCallBudget.hard_only(20, failure_limit=10)
        calls_before, failed_before = len(stack.runner_calls), smb.failed_logons("bob")
        rejected = fresh()
        with pytest.raises(CredentialRefused) as refused:
            await drive(
                world,
                db,
                {"server": server, "share": "public"},
                tool="list_folder",
                user=bob,
                audit_event_id=rejected,
                tool_error_policy="retry_all",
                budget=budget,
            )
        assert (await _service_call_row(db, rejected)).payload["outcome"] == "credential_rejected"
        with pytest.raises(CredentialRefused):
            await drive(
                world,
                db,
                {"server": server, "share": "public", "path": "reports"},
                tool="list_folder",
                user=bob,
                audit_event_id=fresh(),
                tool_error_policy="retry_all",
                budget=budget,
            )
        assert len(stack.runner_calls) == calls_before + 1
        assert smb.failed_logons("bob") == failed_before + 1

        # (e) No credential anywhere: not in the trace, the audit, nor in any message
        # the model was shown (every fenced error of the run, not just the last).
        assert len(world.extra["shown"]) >= 5
        everything = (
            await _recorded(db, audit_ids)
            + "".join(world.extra["shown"])
            + str(refused.value)
            + refused.value.employee_message
            + json.dumps([listing, sub, read, secret, bob_view])
        )
        for credential in ("alice:alice-pw", "bob:bob-pw", "bob:not-his-password"):
            for secret_value in (credential, credential.split(":")[1]):
                for form in _forms(secret_value):
                    assert form not in everything, (secret_value, form)
