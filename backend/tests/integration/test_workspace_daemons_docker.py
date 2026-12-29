"""A workspace's daemons on a REAL Docker daemon (CI only: it needs one and the base image).

The real `SandboxService` over the real `DockerHandle`, a workspace sandbox made from the base
image (the same as a service's tests: `/bin/sh` and `perl` are in it). The daemon is a shell
script that writes its pid to `/work/daemon.pid` (a file only the shared `/work` can carry from the
daemon's uid to a tool's) and waits; the commands are `/bin/sh -c` scripts run through
`SandboxService.exec`, as the dispatch does.

What it shows: the daemon is up before the first command and survives between commands; a
daemon's file in `/work` is readable by a command; a crashed daemon is restarted and the next
command sees the new generation (`COLLHIVE_DAEMONS`) and is told; a timeout and an output overrun
leave the daemon running with the same pid and generation; the explicit stop of a command (the
employee's Stop) restarts it, with a new pid and generation, and the next result is told, while a
caller that merely went away only has its command reaped; the reaper cannot kill it and a
command cannot signal it; an administrator's restart keeps `/work`; a restarted
runner adopts the sandbox, restarts the daemons and keeps `/work`; the daemons end with the
sandbox; a streaming command reads a frame a daemon wrote.

Every container and image tag created is removed at teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import uuid

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    ENVIRONMENT_DAEMONS_ENV,
    SERVICE_DAEMON_UID_MIN,
    WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE,
)
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import (
    SandboxGoneError,
    SandboxRequestError,
    SandboxService,
    sandbox_image_tag,
)
from backend.sandbox_runner.schemas import CreateSandboxRequest, StreamSpec
from backend.sandbox_runner.service_daemons import DaemonTiming

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon workspace tests run on Linux", allow_module_level=True)


async def _prepare() -> str | None:
    handle = DockerHandle(resolve_docker_host())
    try:
        if not await handle.reachable():
            return "no Docker daemon reachable (set DOCKER_HOST to run the real-daemon tests)"
        try:
            await handle.client().images.inspect(DEFAULT_ENVIRONMENT_BASE_IMAGE)
        except DockerError:
            return f"base image {DEFAULT_ENVIRONMENT_BASE_IMAGE} is not on this host"
        return None
    finally:
        await handle.aclose()


_SKIP_REASON = asyncio.run(_prepare())
if _SKIP_REASON is not None:
    pytest.skip(_SKIP_REASON, allow_module_level=True)


ENV_ID = f"ws-daemons-{uuid.uuid4().hex[:10]}"
HASH = "d" * 64
MAX_OUTPUT_BYTES = 256 * 1024
FAST = DaemonTiming(ready_poll=0.1, backoff_base=0.5)

# The daemon: its pid in the shared /work (group-readable: the daemon's umask is 002 and /work is
# setgid), then it waits. `exec` keeps the pid.
DAEMON_SH = 'rm -f /work/daemon.pid; echo "$$" > /work/daemon.pid; echo "daemon up"; exec sleep 600'
# A JPEG as far as framing goes (SOI, a segment, a scan, EOI), as in the live view tests.
JPEG_OCTAL = (
    "\\377\\330\\377\\340\\000\\020JFIF\\000\\001\\001\\000\\000\\001\\000\\001\\000\\000"
    "\\377\\332\\000\\010\\001\\001\\000\\000\\077\\000\\022\\064\\377\\000\\126\\377\\331"
)
FRAME_DAEMON_SH = f"printf '{JPEG_OCTAL}' > /work/frame.jpg; exec sleep 600"


def daemon(name: str = "web", script: str = DAEMON_SH, **fields) -> dict:
    return {
        "name": name,
        "command": ["/bin/sh", "-c", script],
        # The file of an earlier run is still there when a restart's check first runs: ready is
        # the pid in it being alive (a dead process's file never passes).
        "ready": {
            "command": [
                "/bin/sh",
                "-c",
                'test -s /work/daemon.pid && kill -0 "$(cat /work/daemon.pid)"',
            ],
            "timeout_seconds": 20,
        },
        **fields,
    }


def make_service() -> SandboxService:
    return SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=MAX_OUTPUT_BYTES,
        runner_id=RUNNER_ID,
        daemon_timing=FAST,
    )


RUNNER_ID = f"test-{uuid.uuid4().hex[:8]}"


class World:
    def __init__(self, service: SandboxService, docker: aiodocker.Docker) -> None:
        self.service = service
        self.docker = docker
        self.sandboxes: list[str] = []

    async def create(self, daemons: list[dict] | None) -> str:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": ENV_ID,
                    "definition_hash": HASH,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    **({"daemons": daemons} if daemons is not None else {}),
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        return info.sandbox_id

    async def sh(
        self,
        sandbox_id: str,
        source: str,
        timeout: float = 30,
        *,
        declared: bool = False,
        service: SandboxService | None = None,
        stream: StreamSpec | None = None,
        call_id: str | None = None,
    ):
        return await (service or self.service).exec(
            sandbox_id,
            ["/bin/sh", "-c", source, "sh"],
            timeout,
            stream,
            declared=declared,
            call_id=call_id,
        )

    async def pid(self, sandbox_id: str, service: SandboxService | None = None) -> int:
        out = await self.sh(sandbox_id, "cat /work/daemon.pid", service=service)
        return int(out.stdout.strip())

    async def generations(self, sandbox_id: str, service: SandboxService | None = None) -> dict:
        out = await self.sh(sandbox_id, f'printf %s "${ENVIRONMENT_DAEMONS_ENV}"', service=service)
        return json.loads(out.stdout)

    async def status(self, sandbox_id: str, service: SandboxService | None = None):
        return (await (service or self.service).list_daemons(sandbox_id)).daemons

    async def until(self, sandbox_id: str, predicate, *, service=None, seconds: float = 40):
        async with asyncio.timeout(seconds):
            while True:
                found = await self.status(sandbox_id, service)
                if predicate(found):
                    return found
                await asyncio.sleep(0.2)

    def daemon_uid(self, sandbox_id: str) -> int:
        return self.service.daemons._by_sandbox[sandbox_id][0].uid  # noqa: SLF001


@pytest_asyncio.fixture
async def world():
    docker = aiodocker.Docker(url=resolve_docker_host())
    image = sandbox_image_tag(ENV_ID, HASH)
    await docker.images.tag(DEFAULT_ENVIRONMENT_BASE_IMAGE, repo=image.rsplit(":", 1)[0], tag=HASH)
    service = make_service()
    w = World(service, docker)
    try:
        yield w
    finally:
        for sandbox_id in w.sandboxes:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.daemons.stop_all()
        with contextlib.suppress(Exception):
            await service.aclose()
        with contextlib.suppress(DockerError):
            await docker.images.delete(image)
        await docker.close()


def daemon_is_ready(found) -> bool:
    return all(d.state == "ready" for d in found)


# --- up before the first call, shared /work -----------------------------------------------------


@pytest.mark.asyncio
async def test_the_daemon_is_up_before_the_first_command_and_stays_between_commands(world):
    sandbox_id = await world.create([daemon()])
    first = await world.pid(sandbox_id)
    # The daemon's own file is readable by a command (the shared, setgid /work), and its process
    # is the one the command named.
    alive = await world.sh(sandbox_id, f"[ -d /proc/{first} ] && echo alive")
    assert alive.stdout.strip() == "alive"
    await asyncio.sleep(1.5)
    assert await world.pid(sandbox_id) == first
    (status,) = await world.status(sandbox_id)
    assert (status.name, status.state, status.restart_count, status.generation) == (
        "web",
        "ready",
        0,
        1,
    )
    assert "daemon up" in status.log_tail
    assert await world.generations(sandbox_id) == {"web": {"generation": 1, "state": "ready"}}


@pytest.mark.asyncio
async def test_a_sandbox_without_daemons_is_unchanged(world):
    sandbox_id = await world.create(None)
    out = await world.sh(sandbox_id, f'printf %s "${{{ENVIRONMENT_DAEMONS_ENV}-unset}}"')
    assert out.stdout == "unset" and out.daemons_restarted is None
    with pytest.raises(SandboxRequestError) as refused:
        await world.service.restart_daemons(sandbox_id)
    assert refused.value.status == 409


@pytest.mark.asyncio
async def test_a_command_cannot_signal_the_daemon_but_the_daemon_runs_as_its_own_uid(world):
    sandbox_id = await world.create([daemon()])
    pid = await world.pid(sandbox_id)
    probe = await world.sh(
        sandbox_id,
        f"kill -9 {pid} 2>/dev/null && echo KILLED || echo DENIED; "
        f"head -c 8 /proc/{pid}/environ >/dev/null 2>&1 && echo READ_OK || echo DENIED_ENV",
    )
    assert "DENIED" in probe.stdout and "KILLED" not in probe.stdout, probe
    assert "READ_OK" not in probe.stdout
    owner = await world.sh(sandbox_id, f"awk '/^Uid:/{{print $2}}' /proc/{pid}/status")
    assert int(owner.stdout.split()[0]) >= SERVICE_DAEMON_UID_MIN
    assert await world.pid(sandbox_id) == pid
    (status,) = await world.status(sandbox_id)
    assert (status.generation, status.restart_count) == (1, 0)


# --- a crashed daemon -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_crashed_daemon_is_restarted_and_the_next_command_sees_the_new_generation(world):
    sandbox_id = await world.create([daemon()])
    first = await world.pid(sandbox_id)
    uid = world.daemon_uid(sandbox_id)
    backend = world.service._backend(sandbox_id)  # noqa: SLF001
    await backend._exec_quiet(["/bin/sh", "-c", "kill -9 -1"], user=f"{uid}:{uid}")  # noqa: SLF001
    found = await world.until(
        sandbox_id, lambda d: d[0].restart_count >= 1 and d[0].state == "ready"
    )
    assert found[0].generation == 2
    after = await world.sh(sandbox_id, f'printf %s "${ENVIRONMENT_DAEMONS_ENV}"', declared=True)
    assert json.loads(after.stdout) == {"web": {"generation": 2, "state": "ready"}}
    # A crash is news for the next command, once.
    assert after.daemons_restarted == ["web"]
    assert (await world.sh(sandbox_id, "true")).daemons_restarted is None
    assert await world.pid(sandbox_id) != first


@pytest.mark.asyncio
async def test_a_declared_tool_of_a_daemon_that_gave_up_fails_naming_it_but_exec_still_runs(world):
    crash = daemon("bad", "echo crashing >&2; exit 3", restart="never")
    crash["ready"] = None
    sandbox_id = await world.create([crash])
    await world.until(sandbox_id, lambda d: d[0].state == "stopped")
    with pytest.raises(SandboxRequestError) as refused:
        await world.sh(sandbox_id, "true", declared=True)
    assert refused.value.status == 409
    assert refused.value.detail["daemon"] == "bad"
    assert "crashing" in refused.value.detail["log_tail"]
    ran = await world.sh(sandbox_id, "echo still-runs")
    assert ran.stdout.strip() == "still-runs"


# --- timeout, output overrun: the daemon is untouched --------------------------------------------


@pytest.mark.asyncio
async def test_a_timeout_and_an_output_overrun_leave_the_daemon_running_untouched(world):
    sandbox_id = await world.create([daemon()])
    pid = await world.pid(sandbox_id)
    timed_out = await world.sh(sandbox_id, "sleep 30", timeout=2)
    assert timed_out.outcome == "timeout"
    flooded = await world.sh(sandbox_id, "head -c 400000 /dev/zero | tr '\\0' x", timeout=30)
    assert flooded.outcome == "output_limit"
    (status,) = await world.status(sandbox_id)
    assert (status.state, status.generation, status.restart_count) == ("ready", 1, 0)
    assert await world.pid(sandbox_id) == pid
    # Nothing about the daemons to tell.
    assert (await world.sh(sandbox_id, "true")).daemons_restarted is None


# --- a force-stop restarts the daemons ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_explicit_stop_restarts_the_daemons_and_the_next_result_is_told(world):
    sandbox_id = await world.create([daemon()])
    first = await world.pid(sandbox_id)
    call_id = uuid.uuid4().hex
    running = asyncio.ensure_future(
        world.sh(sandbox_id, "sleep 120", timeout=300, declared=True, call_id=call_id)
    )
    await asyncio.sleep(2)
    answer = await world.service.cancel_exec(sandbox_id, call_id)
    assert (answer.stopped, answer.daemons_restarted) == (True, True)
    with pytest.raises(asyncio.CancelledError):
        await running
    found = await world.until(
        sandbox_id, lambda d: d[0].generation == 2 and d[0].state == "ready", seconds=60
    )
    assert found[0].restart_count == 1
    told = await world.sh(sandbox_id, f'printf %s "${ENVIRONMENT_DAEMONS_ENV}"', declared=True)
    assert told.daemons_restarted == ["web"]
    assert json.loads(told.stdout)["web"]["generation"] == 2
    assert await world.pid(sandbox_id) != first
    # The stopped command is gone with it.
    left = await world.sh(
        sandbox_id,
        "for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null; echo; done "
        "| grep -c '[s]leep 120' || true",
    )
    assert left.stdout.strip() == "0"


@pytest.mark.asyncio
async def test_a_command_whose_caller_merely_went_away_is_reaped_and_the_daemons_stay(world):
    sandbox_id = await world.create([daemon()])
    first = await world.pid(sandbox_id)
    running = asyncio.ensure_future(
        world.sh(sandbox_id, "sleep 121", timeout=300, call_id=uuid.uuid4().hex)
    )
    await asyncio.sleep(2)
    running.cancel()  # a crash, a drain, a proxy: no explicit stop
    with pytest.raises(asyncio.CancelledError):
        await running
    await world.service.settle()
    left = await world.sh(
        sandbox_id,
        "for p in /proc/[0-9]*; do tr '\\0' ' ' < $p/cmdline 2>/dev/null; echo; done "
        "| grep -c '[s]leep 121' || true",
    )
    assert left.stdout.strip() == "0"
    assert await world.pid(sandbox_id) == first
    found = await world.status(sandbox_id)
    assert (found[0].generation, found[0].restart_count) == (1, 0)


# --- an administrator's restart keeps /work ------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_restart_keeps_work_and_restarts_only_the_daemons(world):
    sandbox_id = await world.create([daemon()])
    first = await world.pid(sandbox_id)
    await world.sh(sandbox_id, "echo keep-me > /work/keep.txt")
    listed = await world.service.restart_daemons(sandbox_id)
    assert [d.name for d in listed.daemons] == ["web"]
    await world.until(sandbox_id, lambda d: d[0].generation == 2 and d[0].state == "ready")
    after = await world.sh(sandbox_id, "cat /work/keep.txt", declared=True)
    assert after.stdout.strip() == "keep-me"
    assert after.daemons_restarted == ["web"]
    assert await world.pid(sandbox_id) != first


# --- a restarted runner adopts the sandbox ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_restarted_runner_restarts_the_daemons_and_keeps_work(world):
    sandbox_id = await world.create([daemon()])
    old_pid = await world.pid(sandbox_id)
    await world.sh(sandbox_id, "echo survives > /work/keep.txt")
    # The runner is gone: nothing supervises the daemon, but its process still runs.
    for runner in world.service.daemons._by_sandbox.pop(sandbox_id):  # noqa: SLF001
        runner.cancel()
    # A new runner (a fresh service over the same Docker and the same runner id) adopts it.
    fresh = make_service()
    try:
        await fresh.adopt_service_sandboxes()
        assert fresh.daemons.has(sandbox_id)
        found = await world.until(
            sandbox_id, lambda d: d[0].state == "ready" and d[0].generation > 1, service=fresh
        )
        assert found[0].generation > WORKSPACE_DAEMON_ADOPTED_GENERATION_BASE
        told = await world.sh(sandbox_id, "cat /work/keep.txt", service=fresh)
        assert told.stdout.strip() == "survives"
        assert told.daemons_restarted == ["web"]
        # The old process is gone and a new one wrote its pid.
        assert await world.pid(sandbox_id, service=fresh) != old_pid
        gone = await world.sh(
            sandbox_id, f"[ -d /proc/{old_pid} ] && echo alive || echo gone", service=fresh
        )
        assert gone.stdout.strip() == "gone"
    finally:
        with contextlib.suppress(Exception):
            await fresh.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await fresh.daemons.stop_all()
        with contextlib.suppress(Exception):
            await fresh.aclose()


# --- the end of the session ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_everything_is_gone_when_the_sandbox_is_removed(world):
    sandbox_id = await world.create([daemon()])
    await world.pid(sandbox_id)
    assert world.service.daemons.has(sandbox_id)
    assert await world.service.remove(sandbox_id) is True
    assert not world.service.daemons.has(sandbox_id)
    with pytest.raises(SandboxGoneError):
        await world.sh(sandbox_id, "true")
    with pytest.raises(DockerError) as missing:
        await world.docker.containers.get(sandbox_id)
    assert missing.value.status == 404


# --- the live view -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_live_view_tool_reads_a_frame_a_daemon_wrote(world):
    ready = ["/bin/sh", "-c", "test -s /work/frame.jpg"]
    sandbox_id = await world.create(
        [daemon("camera", FRAME_DAEMON_SH, ready={"command": ready, "timeout_seconds": 20})]
    )
    spec = StreamSpec.model_validate(
        {
            "call_id": "daemon-frame",
            "max_fps": 30,
            "max_frame_bytes": 65536,
            "kinds": ["frame", "text"],
        }
    )
    response = await world.sh(
        sandbox_id,
        "collhive-stream text from-the-daemon; collhive-stream frame /work/frame.jpg",
        stream=spec,
        declared=True,
    )
    assert response.outcome == "completed", response
    assert response.stream.frames_sent == 1
    assert response.stream.last_text == "from-the-daemon"
