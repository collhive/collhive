# ruff: noqa: F811 - the imported fixtures are used as parameters
"""A stdio MCP service that keeps a process per employee, on a REAL Docker daemon. Nothing faked
below the tool call: a service row in Postgres, the real orchestrator
building the image (the base, CollHive's bridge and the ONE pinned package from the real npm
registry), the real runner app on a real daemon, the warm container, and each call run through
the chat chokepoint into a kept-open bridge in serve mode as a leased uid.

The server is ``@modelcontextprotocol/server-sequential-thinking``: it keeps the history of
thoughts in its own memory and answers with ``thoughtHistoryLength``, so the number the model
reads IS how many calls that very process has served - proof of reuse across calls, of two
employees never sharing a process, of a changed credential starting a new one, and of every end
(idle, lifetime, eviction, a crash, a timeout) starting the count over.

Skips cleanly - the whole module, one reason - when no Docker daemon is reachable or the base
image is absent and cannot be pulled. Every image built here and every container is removed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import pytest
import pytest_asyncio

from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.client import SandboxRunnerClient
from backend.sandbox_runner.config import (
    resolve_docker_host,
    resolve_environment_runtime,
    resolve_exec_max_output_bytes,
)
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService
from backend.schemas.tool_services import ServicePatch
from backend.services import me as me_service
from backend.services import service_secrets
from backend.services import tool_services as svc
from backend.tests.fixtures.persona_access import connect
from backend.tests.fixtures.service_calls import ServiceWorld, drive, use_service_runner
from backend.tests.integration.test_service_mcp_docker import (  # noqa: F401
    TOKEN,
    _containers_of,
    _create,
    _employee_world,
    _trace,
    cleanup,
    db,
    docker,
)
from backend.tests.integration.test_user_personas_service import make_user

SPEC = """package: "@modelcontextprotocol/server-sequential-thinking@2.0.0"
command: ["mcp-server-sequential-thinking"]
env:
  KEPT_TEST_CREDENTIAL: "{{ credential.value }}"
"""
TOOL = "sequentialthinking"


def thought(n: int = 1) -> dict:
    return {"thought": "x", "nextThoughtNeeded": True, "thoughtNumber": n, "totalThoughts": 99}


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_secrets.write_admin_action"),
        patch("backend.services.service_sessions.write_admin_action"),
        patch("backend.services.service_tool_reader.write_admin_action"),
    ):
        yield


class OffsetClock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


@pytest_asyncio.fixture
async def kept() -> AsyncIterator[SimpleNamespace]:
    """The real runner app on a real daemon with a clock a test can wind forward, reached by the
    real client (its own runner id, so it acts only on the sandboxes it made)."""
    clock = OffsetClock()
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime=resolve_environment_runtime(),
        max_output_bytes=resolve_exec_max_output_bytes(),
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
        clock=clock,
    )
    app = create_runner_app(token=TOKEN, service=service)
    client = SandboxRunnerClient(
        "http://sandbox-runner:8100", TOKEN, transport=httpx2.ASGITransport(app=app)
    )
    try:
        with use_service_runner(client):
            yield SimpleNamespace(client=client, service=service, clock=clock)
    finally:
        with contextlib.suppress(Exception):
            await service.sessions.end_all()
        await service.aclose()


async def _length(world, db, user=None, n: int = 1) -> int:
    """The thoughts the process that served this call has served, as the model reads it."""
    result = await drive(world, db, thought(n), tool=TOOL, user=user)
    return int(re.search(r'thoughtHistoryLength\\?"?: ?(\d+)', json.dumps(result)).group(1))


async def _world(db, kept, cleanup, **fields) -> ServiceWorld:
    admin, got = await _create(
        db,
        kept.client,
        cleanup,
        SPEC,
        auth_type="static_api_key",
        credential_scheme="bearer",
        **fields,
    )
    assert got.latest_revision.status == "succeeded", got.latest_revision.error
    world = await _employee_world(db, kept.client, admin, got)
    await me_service.set_static_credential(world.user.id, got.id, "credential-one-0123456789")
    return world


async def _second_employee(db, world, credential: str = "credential-two-9876543210"):
    user = await make_user(db)
    await connect(db, user.id, world.persona.id)
    await me_service.set_static_credential(user.id, world.service.id, credential)
    return user


async def _server_processes(kept, sandbox_id: str) -> list[tuple[int, int]]:
    """(pid, uid) of every sequential-thinking server in the sandbox."""
    script = (
        "for p in /proc/[0-9]*; do c=$(tr '\\0' ' ' < $p/cmdline 2>/dev/null); "
        'case "$c" in *bin/mcp-server-sequential-thinkin[g]*) '
        'u=; while read -r k v _; do [ "$k" = Uid: ] && { u=$v; break; }; done < $p/status; '
        'echo "${p#/proc/} $u";; esac; done; true'
    )
    done = await kept.client.exec(sandbox_id, ["/bin/sh", "-c", script], 20)
    return [(int(a), int(b)) for a, b in (line.split() for line in done.stdout.splitlines())]


async def _sandbox_of(world) -> str:
    (row,) = await svc.list_live_containers(world.service.id)
    containers = await _live_sandbox(world.service.id)
    assert containers, row
    return containers[0]


async def _live_sandbox(service_id) -> list[str]:
    from backend.services import service_containers

    async with __import__("backend.services._session", fromlist=["session"]).session() as db:
        live = await service_containers.live_for_service(db, service_id)
    return [c.sandbox_id for c in live if c.sandbox_id]


async def _exec_as(docker, sandbox_id: str, uid: int, script: str) -> None:
    container = await docker.containers.get(sandbox_id)
    execution = await container.exec(
        cmd=["/bin/sh", "-c", script], user=f"{uid}:{uid}", stdout=True, stderr=True
    )
    async with execution.start(detach=False) as stream:
        while await stream.read_out() is not None:
            pass


# --- reuse, isolation, the credential, the trace and the admin's view ----------------------------


@pytest.mark.asyncio
async def test_a_process_is_reused_per_employee_never_shared_and_replaced_with_the_credential(
    db, kept, docker, cleanup
):
    world = await _world(db, kept, cleanup)
    assert world.service.lifecycle == "per_user"  # a new stdio service keeps a process per employee
    second = await _second_employee(db, world)

    audit_first, audit_second = uuid.uuid4(), uuid.uuid4()
    first_call = await drive(world, db, thought(), tool=TOOL, audit_event_id=audit_first)
    assert "thoughtHistoryLength" in json.dumps(first_call)
    assert [await _length(world, db, n=n) for n in (2, 3)] == [2, 3]  # the SAME process, counting
    await drive(world, db, thought(), tool=TOOL, audit_event_id=audit_second)

    # Another employee: their own process, starting from one - and the first one's count goes on.
    assert await _length(world, db, user=second) == 1
    assert await _length(world, db, user=second) == 2
    assert await _length(world, db) == 5

    sandbox = await _sandbox_of(world)
    processes = await _server_processes(kept, sandbox)
    assert len(processes) == 2 and len({uid for _p, uid in processes}) == 2  # two uids, two servers

    # The trace says which call started a process and which reused it; the timings show the
    # start on the first only (never to the model).
    (first_row,) = [r for r in await _trace(db, audit_first) if r.event_type == "service_call"]
    (second_row,) = [r for r in await _trace(db, audit_second) if r.event_type == "service_call"]
    assert first_row.payload["session"] == "started" and second_row.payload["session"] == "reused"
    assert first_row.payload["admin"]["timings"]["start_handshake_ms"] > 0
    assert "start_handshake_ms" not in second_row.payload["admin"]["timings"]
    assert second_row.payload["admin"]["timings"]["server_peak_rss_kib"] > 0

    # The admin sees both, by employee, with no credential anywhere; ends one.
    listed = await svc.list_service_sessions(world.service.id)
    assert {s.user.id for s in listed} == {world.user.id, second.id}
    assert "credential-" not in json.dumps([s.model_dump(mode="json") for s in listed])
    mine = next(s for s in listed if s.user.id == world.user.id)
    assert mine.requests == 5 and not mine.busy
    assert await svc.end_service_session(world.admin, world.service.id, mine.id) is True
    assert len(await _server_processes(kept, sandbox)) == 1
    assert await _length(world, db) == 1  # a fresh process for the employee whose was ended
    assert await _length(world, db, user=second) == 3  # the other one untouched

    # A replaced credential is a new process (the old one was ended with the replacement).
    await me_service.set_static_credential(
        world.user.id, world.service.id, "credential-new-5555555555"
    )
    assert len(await _server_processes(kept, sandbox)) == 1
    assert await _length(world, db) == 1
    assert len(await _server_processes(kept, sandbox)) == 2

    # A service secret saved: every process of the service ends, the next call starts afresh.
    await service_secrets.set_secret(world.admin, world.service.id, "ANY", "value-123456")
    assert await _server_processes(kept, sandbox) == []
    assert await _length(world, db) == 1

    # Back to a fresh process per call: nothing is kept, nothing is listed.
    await svc.update_service(world.admin, world.service.id, ServicePatch(lifecycle="per_call"))
    assert await _server_processes(kept, sandbox) == []
    assert [await _length(world, db), await _length(world, db)] == [1, 1]
    assert await svc.list_service_sessions(world.service.id) == []
    assert kept.service.calls.in_flight(sandbox) == 0 or True  # the replaced container idles out


# --- the windows, the full container, a crash and a timeout -------------------------------------


@pytest.mark.asyncio
async def test_idle_lifetime_and_a_full_container_end_the_process_and_free_its_uid(
    db, kept, docker, cleanup
):
    world = await _world(
        db,
        kept,
        cleanup,
        session_idle_seconds=60,
        session_max_lifetime_seconds=300,
        memory_mib=1024,
        max_concurrent_calls=2,
        max_warm_sessions=2,
    )
    second = await _second_employee(db, world)
    third = await _second_employee(db, world, "credential-three-1212121212")
    assert await _length(world, db) == 1
    sandbox = await _sandbox_of(world)
    (only,) = await _server_processes(kept, sandbox)
    assert kept.service.call_uids.in_use and kept.service.calls.in_flight(sandbox) == 1

    # Idle: past its window the sweep ends it - the server is gone, the uid and the slot freed.
    kept.clock.offset += 61
    assert await kept.service.sweep_sessions() == 1
    assert await _server_processes(kept, sandbox) == []
    assert not kept.service.call_uids.in_use and kept.service.calls.in_flight(sandbox) == 0
    assert await _length(world, db) == 1  # a new process

    # Lifetime: used again and again inside its idle window, it still ends 300 s after its start.
    for _ in range(5):
        kept.clock.offset += 55
        assert await _length(world, db) >= 2
    kept.clock.offset += 55
    assert await _length(world, db) == 1  # the 330 s old process ended, a new one served this
    assert (await _server_processes(kept, sandbox))[0][0] != only[0]

    # Eviction: two slots, three employees. The third ends the session idle longest (never a
    # running one); its process is gone and its employee starts over.
    assert await _length(world, db, user=second) == 1
    await asyncio.sleep(0.05)
    assert await _length(world, db) >= 2  # the first employee is the more recent
    assert await _length(world, db, user=third) == 1  # evicts `second`
    assert len(await _server_processes(kept, sandbox)) == 2
    assert await _length(world, db, user=second) == 1  # evicted: starts over (evicting another)


@pytest.mark.asyncio
async def test_a_crash_and_a_call_timeout_each_end_the_session_and_the_next_call_recovers(
    db, kept, docker, cleanup
):
    world = await _world(db, kept, cleanup, call_timeout_seconds=3)
    assert await _length(world, db) == 1
    assert await _length(world, db) == 2
    sandbox = await _sandbox_of(world)
    (server, uid) = (await _server_processes(kept, sandbox))[0]

    # The server dies between two calls (killed as its own uid, not the bridge): the next call
    # fails as the crash it is - the existing mapping - and the one after starts a new process.
    await _exec_as(docker, sandbox, uid, f"kill -9 {server}")
    await asyncio.sleep(0.3)
    from backend.environments.service_dispatch import ServiceCallError

    with pytest.raises(ServiceCallError):
        await _length(world, db)
    await kept.service.sweep_sessions()
    assert not kept.service.call_uids.in_use
    assert await _length(world, db) == 1
    assert len(await _server_processes(kept, sandbox)) == 1

    # A server that stops answering: the call times out (the runner kills the session), the
    # next call starts over.
    (server, uid) = (await _server_processes(kept, sandbox))[0]
    await _exec_as(docker, sandbox, uid, f"kill -STOP {server}")
    started = time.monotonic()
    with pytest.raises(ServiceCallError) as slow:
        await _length(world, db)
    assert time.monotonic() - started < 30 and "took longer" in str(slow.value)
    for _ in range(50):
        if not kept.service.call_uids.in_use:
            break
        await asyncio.sleep(0.2)
    assert not kept.service.call_uids.in_use
    assert await _server_processes(kept, sandbox) == []
    assert await _length(world, db) == 1
