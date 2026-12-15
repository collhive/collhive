"""The store service (`fixtures/services/store_py`) end to end on a REAL Docker daemon.

`store_py` is a verbatim copy of the definitions repo's `services/store/1.0.0`: a Python service
with a persistent data folder (`storage: {enabled: true, size_mb: 512}`), eight tools and a
`@forget_user` hook; one SQLite file per employee at `$COLLHIVE_DATA_DIR/users/<user id>/store.db`.
Nothing is stood in below the tool call (the same stack as `test_service_dispatch_docker`):

- the definition is parsed like an import, created through the real service layer, built by the real
  orchestrator and its tools and hook extracted by the real shim;
- every call goes through `PersonaSubagent._execute_skill_call`, the chat chokepoint, as one of two
  employees; each runs as a throwaway pool uid, so the second call of an employee reads and
  rewrites the database file the first one created (the folder is shared by its group);
- the data folder is a real named volume: it outlives the container, which the test removes;
- deleting an employee through `admin_users.delete_user` enqueues the `forget_user` job, and the
  real worker pass (`service_forget.run_due`) runs the hook in its own short-lived sandbox.

The scenario (steps in the test body) is one build and one test: the steps depend on each other.

NOT RUN on the host this was written on (no access to the Docker socket): it runs in CI. Skips
cleanly - the whole module, with the dispatch test's reason - when no Docker daemon is reachable or
the base image is absent and cannot be pulled. Every container, volume and image it makes is removed
at the end.
"""

from __future__ import annotations

import json
import uuid
import warnings
from collections.abc import AsyncIterator
from unittest.mock import MagicMock

import httpx2
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError
from pydantic_ai import ModelRetry
from sqlalchemy import select

from backend import orchestrator
from backend.constants import ENVIRONMENT_LABEL_ENVIRONMENT_ID
from backend.db.models.identity import User
from backend.db.models.services import ServiceForgetJob, ServiceRevision
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import SandboxRunnerClient
from backend.sandbox_runner.config import (
    resolve_docker_host,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
)
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService
from backend.services import admin_users, service_forget
from backend.services import tool_services as svc
from backend.tests.fixtures.persona_access import attach_server, connect, make_persona
from backend.tests.fixtures.service_calls import ServiceWorld, drive, use_service_runner
from backend.tests.fixtures.service_targets import load_definition
from backend.tests.integration import test_service_dispatch_docker as _dispatch
from backend.tests.integration.conftest import make_actor
from backend.tests.integration.test_execution_environments import _llm_model

# The Docker preconditions and the stack's fixtures are the dispatch test's: importing it skips
# this module with the same reasons (no daemon, no base image).
from backend.tests.integration.test_service_dispatch_docker import (
    TOKEN,
    _containers_of,
)
from backend.tests.integration.test_user_personas_service import make_user

db = _dispatch.db
docker = _dispatch.docker
cleanup = _dispatch.cleanup
_no_admin_audit_writes = _dispatch._no_admin_audit_writes

TOOLS = {
    # name: (read_only, destructive)
    "store_save": (False, False),
    "store_update": (False, False),
    "store_get": (True, False),
    "store_list": (True, False),
    "store_collections": (True, False),
    "store_search": (True, False),
    "store_delete": (False, True),
    "store_delete_collection": (False, True),
}


@pytest_asyncio.fixture
async def stack(docker, cleanup) -> AsyncIterator[tuple[SandboxRunnerClient, SandboxService]]:
    """The real runner app on a real daemon, reached by the real client (its own runner id, so it
    acts only on the sandboxes it made). The service is returned too: the test removes the
    container and looks into the volume through it."""
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime=resolve_environment_runtime(),
        max_output_bytes=resolve_exec_max_output_bytes(),
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    app = create_runner_app(token=TOKEN, service=service)
    client = SandboxRunnerClient(
        "http://sandbox-runner:8100", TOKEN, transport=httpx2.ASGITransport(app=app)
    )
    try:
        with use_service_runner(client):
            yield client, service
    finally:
        # The named data volume of every service this test made (`cleanup` holds their ids): its
        # sandboxes first (a volume that is mounted is not removed), then the volume, even when an
        # assertion failed mid-test. Runs before `cleanup` removes the images. Every step is
        # attempted and each failure is reported as a warning (never raised: it must not mask the
        # test's own failure), so a volume that could not be removed is not leaked silently.
        failures: list[str] = []
        try:
            for service_id in cleanup:
                try:
                    containers = await docker.containers.list(
                        all=True,
                        filters={"label": [f"{ENVIRONMENT_LABEL_ENVIRONMENT_ID}={service_id}"]},
                    )
                except Exception as exc:
                    failures.append(f"listing the containers of {service_id}: {exc!r}")
                    containers = []
                for container in containers:
                    try:
                        await service.remove(container.id)
                    except Exception as exc:
                        failures.append(f"removing sandbox {container.id}: {exc!r}")
                    try:
                        await container.delete(force=True)
                    except DockerError as exc:
                        if exc.status != 404:
                            failures.append(f"deleting container {container.id}: {exc!r}")
                try:
                    await service.remove_service_data(service_id)
                except Exception as exc:
                    failures.append(f"removing the data volume of {service_id}: {exc!r}")
        finally:
            await service.aclose()
        for failure in failures:
            warnings.warn(f"store e2e teardown leaked a resource: {failure}", stacklevel=1)


@pytest.fixture
def audit(monkeypatch) -> MagicMock:
    """The two audit writers of an employee's deletion and of its erasure (not under test here)."""
    recorder = MagicMock()
    monkeypatch.setattr(service_forget, "write_admin_action", recorder)
    monkeypatch.setattr(admin_users, "write_admin_action", recorder)
    return recorder


async def _jobs(db, service_id) -> list[ServiceForgetJob]:
    # populate_existing re-reads the rows without ``db.expire_all()``, which would expire the
    # test's ``persona`` and ``bob`` and make the next ``drive()`` lazy-load them (MissingGreenlet).
    return list(
        (
            await db.execute(
                select(ServiceForgetJob)
                .where(ServiceForgetJob.service_id == service_id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


async def _ls(service: SandboxService, sandbox_id: str, path: str) -> list[str]:
    """The entries of a folder of the service's data volume, as the sandbox user sees them."""
    done = await service.exec(sandbox_id, ["/bin/sh", "-c", 'ls -1 "$1"', "sh", path], 30)
    assert done.outcome == "completed" and done.exit_code == 0, (done.stdout, done.stderr)
    return sorted(done.stdout.split())


@pytest.mark.asyncio
async def test_the_store_keeps_employees_apart_survives_its_container_and_forgets_a_deleted_one(
    db, stack, docker, cleanup, audit
):
    runner, sandboxes = stack

    # --- the definition: created, built and published for real ---------------------------------
    body, _source = load_definition("store_py", {})
    body = body.model_copy(update={"display_name": f"{body.display_name} {uuid.uuid4().hex[:6]}"})
    admin = make_actor(await make_user(db, is_admin=True), is_admin=True)
    created = await svc.create_service(admin, body)
    service_id = created.id
    cleanup.append(str(service_id))
    while await orchestrator.run_once(lambda *_: runner):
        pass  # the image build, then the tool and hook extraction
    got = await svc.get_service(service_id)
    assert got.latest_revision.status == "succeeded", got.latest_revision.error

    # 1. CollHive read the labels and the hook from the real definition and code.
    assert got.storage_enabled is True and got.storage_size_mb == 512
    assert {t.name: (t.read_only, t.destructive) for t in got.tools} == TOOLS
    draft = await db.get(ServiceRevision, got.draft_revision.id)
    assert draft is not None and draft.hooks == ["forget_user"]
    got = await svc.publish_revision(admin, service_id, got.draft_revision.id)
    assert got.forget_user_hook is True

    # Two employees on one persona that attaches the service. (The chokepoint's confirm gate
    # asks nothing of these calls, as for every service test that drives a write tool.)
    ann, bob = await make_user(db), await make_user(db)
    persona = await make_persona(db, model_id=(await _llm_model(db)).id)
    for user in (ann, bob):
        await connect(db, user.id, persona.id)
    await attach_server(db, persona.id, service_id, None)
    world = ServiceWorld(admin, got, ann, persona, runner, None)  # type: ignore[arg-type]

    async def call(user, tool: str, **arguments):
        return await drive(world, db, arguments, tool=tool, user=user)

    # 2. Ann: several calls, each as another pool uid. The first creates the database file; the
    # others open, read and rewrite it (the file must be group-writable).
    customers = "customers"
    saved = await call(
        ann,
        "store_save",
        collection=customers,
        key="acme",
        value=json.dumps({"customer": "Acme Corp", "status": "open", "amount": 150}),
        tags="VIP, renewal",
    )
    assert saved == {"collection": customers, "key": "acme", "status": "created"}
    for key, value, tags in (
        ("globex", {"customer": "Globex", "status": "closed", "amount": 50}, "renewal"),
        ("initech", "Initech wants a quote by Friday", None),
    ):
        arguments = {"collection": customers, "key": key, "value": json.dumps(value)}
        if tags:
            arguments["tags"] = tags
        assert (await call(ann, "store_save", **arguments))["status"] == "created"
    assert (await call(ann, "store_save", collection="notes", key="n1", value='"hello"'))[
        "status"
    ] == "created"
    replaced = await call(
        ann, "store_save", collection=customers, key="initech", value='"Initech: quote sent"'
    )
    assert replaced["status"] == "replaced"

    updated = await call(
        ann,
        "store_update",
        collection=customers,
        key="acme",
        fields=json.dumps({"status": "won", "phone": "555-0100"}),
    )
    assert updated["status"] == "updated"
    assert updated["value"] == {
        "customer": "Acme Corp",
        "status": "won",
        "amount": 150,
        "phone": "555-0100",
    }
    record = await call(ann, "store_get", collection=customers, key="acme")
    assert record["value"] == updated["value"]
    assert record["tags"] == ["renewal", "vip"]  # lower-cased, sorted
    assert record["updated_at"] >= record["created_at"]

    listed = await call(ann, "store_list", collection=customers)
    assert listed["count"] == 3
    won = await call(ann, "store_list", collection=customers, where='{"status": "won"}')
    assert [r["key"] for r in won["records"]] == ["acme"]
    big = await call(ann, "store_list", collection=customers, where='{"amount": {">": 100}}')
    assert [r["key"] for r in big["records"]] == ["acme"]
    tagged = await call(ann, "store_list", collection=customers, tags="renewal")
    assert sorted(r["key"] for r in tagged["records"]) == ["acme", "globex"]
    found = await call(ann, "store_search", text="Globex")
    assert [(h["collection"], h["key"]) for h in found["hits"]] == [(customers, "globex")]
    assert (await call(ann, "store_collections"))["collections"] == [
        {"collection": customers, "records": 3},
        {"collection": "notes", "records": 1},
    ]

    # 3. Bob: his own records, under a key Ann also uses. Neither sees the other's.
    assert (
        await call(
            bob,
            "store_save",
            collection=customers,
            key="acme",
            value=json.dumps({"customer": "Bravo Ltd", "status": "open"}),
        )
    )["status"] == "created"
    assert (await call(bob, "store_get", collection=customers, key="acme"))["value"] == {
        "customer": "Bravo Ltd",
        "status": "open",
    }
    assert (await call(ann, "store_get", collection=customers, key="acme"))["value"][
        "customer"
    ] == "Acme Corp"
    bobs = await call(bob, "store_list", collection=customers)
    assert [r["key"] for r in bobs["records"]] == ["acme"]
    assert (await call(bob, "store_search", text="Globex"))["hits"] == []
    assert (await call(bob, "store_search", text="Acme"))["hits"][0]["key"] == "acme"  # his key
    assert (await call(bob, "store_collections"))["collections"] == [
        {"collection": customers, "records": 1}
    ]
    with pytest.raises(ModelRetry):  # Ann's "globex" does not exist for Bob
        await call(bob, "store_get", collection=customers, key="globex")
    assert (await call(ann, "store_list", collection=customers))["count"] == 3

    # 4. The container goes away; the volume does not. The next call replaces the container and
    # Ann's record is still there.
    (before,) = await _containers_of(docker, service_id)
    await sandboxes.remove(before.id)
    await sandboxes.settle()
    assert await _containers_of(docker, service_id) == []
    again = await call(ann, "store_get", collection=customers, key="acme")
    assert again["value"] == updated["value"]
    (after,) = await _containers_of(docker, service_id)
    assert after.id != before.id, "a new container read the data"
    assert (await call(bob, "store_get", collection=customers, key="acme"))["value"][
        "customer"
    ] == "Bravo Ltd"
    assert await _ls(sandboxes, after.id, "/data/users") == sorted([str(ann.id), str(bob.id)])
    assert await _ls(sandboxes, after.id, f"/data/users/{ann.id}") != []

    # 5. Ann is deleted through the real path: the deletion enqueues one forget_user job, the
    # worker pass runs the hook in its own sandbox and the job is gone.
    deleter = make_actor(await make_user(db, is_admin=True), is_admin=True)
    await admin_users.delete_user(deleter, ann.id)
    assert await db.get(User, ann.id) is None
    assert [(j.user_id, j.attempts) for j in await _jobs(db, service_id)] == [(ann.id, 0)]
    assert await service_forget.run_due() == 1
    await sandboxes.settle()
    assert await _jobs(db, service_id) == [], "the hook ran and its job was deleted"

    # 6. Bob's records are intact; Ann's folder is gone from the volume.
    assert (await call(bob, "store_get", collection=customers, key="acme"))["value"] == {
        "customer": "Bravo Ltd",
        "status": "open",
    }
    assert (await call(bob, "store_list", collection=customers))["count"] == 1
    (live,) = await _containers_of(docker, service_id)
    assert await _ls(sandboxes, live.id, "/data/users") == [str(bob.id)]
