"""A service's daemons on a REAL Docker daemon (CI only: it needs one and the base image).

The real `SandboxService` over the real `DockerHandle`, a sandbox made from the base image, and a
tiny HTTP daemon written in perl (the base image has it; the shim's own commands are stand-in
`/bin/sh` scripts, as in `test_service_calls_docker.py`). The daemon listens on 127.0.0.1 and
answers every request with a line naming the uid it runs as.

What it shows: calls of two employees (two pool uids) reach the daemon on localhost; a call can
neither read the daemon's `/proc/<pid>/environ` and memory nor kill it, and the cleanup after a
call (`kill -9 -1` as the call's uid) leaves it running; killing the daemon makes the runner
restart it (and the runner's log of it shows the restart); a daemon that never gets ready fails
the call with "daemon <name> not ready" and its log tail; a graceful stop sends SIGTERM first;
removing the sandbox stops the daemon and the next call starts a fresh one; a timeout in the
sandbox, with its reaper, does not destroy the sandbox because of the daemon.

The loopback exemption of the proxychains config is `test_service_daemons_egress_docker.py`.
Every container and image tag created is removed at teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import uuid

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
    SERVICE_DAEMON_UID_MIN,
)
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import (
    SandboxGoneError,
    SandboxRequestError,
    SandboxService,
    sandbox_image_tag,
)
from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest
from backend.sandbox_runner.service_daemons import DaemonTiming

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service tests run on Linux", allow_module_level=True)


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


ENV_ID = f"svc-daemons-{uuid.uuid4().hex[:10]}"
HASH = "e" * 64
PORT = 8765
DAEMON_SECRET = "daemon-env-secret-5c1d"

# A tiny HTTP server on 127.0.0.1:$PORT: one line per request naming its own uid. SIGTERM prints a
# line and exits 0 (the graceful stop is visible in the runner's log of it).
DAEMON_PERL = r"""
use Socket;
$| = 1;
my $port = $ENV{DAEMON_PORT};
socket(my $s, PF_INET, SOCK_STREAM, 6) or die "socket: $!";
setsockopt($s, SOL_SOCKET, SO_REUSEADDR, pack("l", 1));
bind($s, sockaddr_in($port, inet_aton("127.0.0.1"))) or die "bind: $!";
listen($s, 8);
$SIG{TERM} = sub { print "got TERM\n"; exit 0 };
print "listening on $port\n";
while (accept(my $c, $s)) {
  my $req = <$c>;
  print $c "HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\nhello from the daemon uid=$>\n";
  close $c;
}
"""

# What a call runs to reach it (perl again: the base image has no curl).
CALL_FETCH = (
    "cat > /dev/null; perl -e '"
    "use Socket; socket(my $s, PF_INET, SOCK_STREAM, 6) or die;"
    f'connect($s, sockaddr_in({PORT}, inet_aton("127.0.0.1"))) or die "connect: $!";'
    # syswrite, not print: a buffered request is never sent before the read waits for the reply.
    'syswrite $s, "GET / HTTP/1.0\\r\\n\\r\\n"; print while <$s>;\''
)

FAST = DaemonTiming(ready_poll=0.1, backoff_base=0.5)


def daemon(name: str = "web", **fields) -> dict:
    return {
        "name": name,
        "command": ["/usr/bin/perl", "-e", DAEMON_PERL],
        "ready": {"port": PORT, "timeout_seconds": 20},
        "env": {"DAEMON_PORT": str(PORT), "DAEMON_SECRET": DAEMON_SECRET},
        **fields,
    }


class World:
    def __init__(self, service: SandboxService) -> None:
        self.service = service
        self.sandboxes: list[str] = []

    async def create(self, daemons: list[dict] | None = None, *, calls: int = 3) -> str:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": ENV_ID,
                    "definition_hash": HASH,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {
                        "max_concurrent_calls": calls,
                        **({"daemons": daemons} if daemons is not None else {}),
                    },
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        return info.sandbox_id

    def script(self, source: str, runtime: str = "python") -> None:
        self.service._run_commands[runtime] = ("/bin/sh", "-c", source, "sh")  # noqa: SLF001

    async def call(self, sandbox_id: str, runtime: str = "python", timeout: float = 30, **extra):
        response = await self.service.call(
            sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": {"credential": "employee-credential"},
                    "timeout_seconds": timeout,
                    "runtime": runtime,
                    **extra,
                }
            ),
        )
        await self.service.settle()
        return response

    async def sh(self, sandbox_id: str, source: str, timeout: float = 20):
        return await self.service.exec(sandbox_id, ["/bin/sh", "-c", source, "sh"], timeout)

    async def daemon_status(self, sandbox_id: str):
        return (await self.service.list_daemons(sandbox_id)).daemons

    async def reaches(self, sandbox_id: str) -> str:
        self.script(CALL_FETCH)
        return (await self.call(sandbox_id)).stdout

    async def kill_daemon_uid(self, sandbox_id: str, uid: int = SERVICE_DAEMON_UID_MIN) -> None:
        """What a crash looks like from outside: everything of the daemon's uid killed."""
        backend = self.service._backend(sandbox_id)  # noqa: SLF001
        await backend._exec_quiet(["/bin/sh", "-c", "kill -9 -1"], user=f"{uid}:{uid}")  # noqa: SLF001


@pytest_asyncio.fixture
async def world():
    docker = aiodocker.Docker(url=resolve_docker_host())
    image = sandbox_image_tag(ENV_ID, HASH)
    await docker.images.tag(DEFAULT_ENVIRONMENT_BASE_IMAGE, repo=image.rsplit(":", 1)[0], tag=HASH)
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
        daemon_timing=FAST,
    )
    w = World(service)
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


# --- reach ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_calls_of_two_employees_reach_the_daemon_on_localhost(world):
    sandbox_id = await world.create([daemon()])
    world.script(CALL_FETCH)
    first, second = await asyncio.gather(world.call(sandbox_id), world.call(sandbox_id))
    for result in (first, second):
        assert result.outcome == "completed", result
        assert f"hello from the daemon uid={SERVICE_DAEMON_UID_MIN}" in result.stdout
    # The daemon is listed ready, with its output kept.
    (status,) = await world.daemon_status(sandbox_id)
    assert (status.name, status.state, status.restart_count) == ("web", "ready", 0)
    assert f"listening on {PORT}" in status.log_tail


@pytest.mark.asyncio
async def test_the_daemon_runs_as_its_own_uid_with_only_its_own_environment(world):
    sandbox_id = await world.create([daemon()])
    await world.reaches(sandbox_id)
    found = await world.sh(
        sandbox_id,
        "for p in /proc/[0-9]*; do u=$(awk '/^Uid:/{print $2}' $p/status 2>/dev/null); "
        f'[ "$u" = {SERVICE_DAEMON_UID_MIN} ] '
        '&& echo "$p $(tr "\\0" " " < $p/cmdline)"; done; true',
    )
    assert "perl" in found.stdout
    # The calls' pool is another range: a call never runs as the daemon.
    world.script("cat > /dev/null; id -u")
    uid = int((await world.call(sandbox_id)).stdout.strip())
    assert SERVICE_CALL_UID_MIN <= uid <= SERVICE_CALL_UID_MAX


# --- isolation -------------------------------------------------------------------------------

PROBE = rf"""
cat > /dev/null
pid=
for p in /proc/[0-9]*; do
  u=$(awk '/^Uid:/{{print $2}}' $p/status 2>/dev/null)
  [ "$u" = {SERVICE_DAEMON_UID_MIN} ] && pid=${{p#/proc/}} && break
done
echo "found=${{pid:+yes}}"
for f in environ mem maps fd/0; do
  if head -c 8 /proc/$pid/$f > /dev/null 2>&1; then echo "READ_OK $f"; else echo "DENIED $f"; fi
done
if kill -9 "$pid" 2>/dev/null; then echo "KILLED"; else echo "DENIED kill"; fi
if kill -9 -1 2>/dev/null; then echo "SWEPT"; fi
true
"""


@pytest.mark.asyncio
async def test_a_call_cannot_read_the_daemons_memory_or_environment_nor_kill_it(world):
    sandbox_id = await world.create([daemon()])
    await world.reaches(sandbox_id)
    world.script(PROBE)
    result = await world.call(sandbox_id)
    out = result.stdout
    assert "found=yes" in out, result
    for name in ("environ", "mem", "maps", "fd/0"):
        assert f"DENIED {name}" in out, out
    assert "READ_OK" not in out and "KILLED" not in out, out
    assert DAEMON_SECRET not in out
    # Neither the probe's own `kill -9 -1` nor the cleanup after the call touched the daemon.
    assert f"hello from the daemon uid={SERVICE_DAEMON_UID_MIN}" in await world.reaches(sandbox_id)
    (status,) = await world.daemon_status(sandbox_id)
    assert (status.state, status.restart_count) == ("ready", 0)


# --- restart ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_killed_daemon_is_restarted_by_the_runner_and_calls_reach_it_again(world):
    sandbox_id = await world.create([daemon()])
    assert "hello" in await world.reaches(sandbox_id)
    await world.kill_daemon_uid(sandbox_id)
    async with asyncio.timeout(30):
        while True:
            (status,) = await world.daemon_status(sandbox_id)
            if status.restart_count >= 1 and status.state == "ready":
                break
            await asyncio.sleep(0.2)
    assert status.last_exit_code is not None and status.last_exit_code != 0
    assert "restarting in" in status.log_tail
    assert "hello from the daemon" in await world.reaches(sandbox_id)


@pytest.mark.asyncio
async def test_a_daemon_that_always_crashes_is_exhausted_and_refuses_the_call(world):
    crash = {
        "name": "bad",
        "command": ["/bin/sh", "-c", "echo crashing >&2; exit 3"],
        "ready": {"port": PORT, "timeout_seconds": 60},
    }
    sandbox_id = await world.create([crash])
    async with asyncio.timeout(60):
        while (await world.daemon_status(sandbox_id))[0].state != "exhausted":
            await asyncio.sleep(0.2)
    (status,) = await world.daemon_status(sandbox_id)
    assert status.last_exit_code == 3 and "crashing" in status.log_tail
    world.script(CALL_FETCH)
    with pytest.raises(SandboxRequestError) as refused:
        await world.call(sandbox_id)
    assert refused.value.status == 409
    assert refused.value.detail["state"] == "exhausted"
    assert "daemon bad not ready" in refused.value.detail["message"]
    # Skipped (CollHive gave up on it), the call runs.
    ok = await world.call(sandbox_id, skip_daemons=["bad"])
    assert ok.outcome == "completed"


# --- ready -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_daemon_that_never_gets_ready_fails_the_call_naming_it_with_its_log(world):
    never = {
        "name": "slowpoke",
        "command": ["/bin/sh", "-c", "echo warming up; exec sleep 600"],
        "ready": {"port": PORT, "timeout_seconds": 2},
    }
    sandbox_id = await world.create([never])
    world.script(CALL_FETCH)
    with pytest.raises(SandboxRequestError) as refused:
        await world.call(sandbox_id)
    detail = refused.value.detail
    assert refused.value.status == 409 and detail["code"] == "daemon_not_ready"
    assert detail["message"].startswith("daemon slowpoke not ready")
    assert "warming up" in detail["log_tail"]


@pytest.mark.asyncio
async def test_a_ready_command_run_as_the_daemon_decides_readiness(world):
    flag = "/tmp/ready-flag"
    cmd = {
        "name": "cmd",
        "command": [
            "/bin/sh",
            "-c",
            f"sleep 1; touch {flag}; exec sleep 600",
        ],
        "ready": {"command": ["/usr/bin/test", "-e", flag], "timeout_seconds": 30},
    }
    sandbox_id = await world.create([cmd])
    world.script("cat > /dev/null; echo served")
    result = await world.call(sandbox_id)
    assert result.stdout.strip() == "served"
    assert (await world.daemon_status(sandbox_id))[0].state == "ready"


# --- stop --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_graceful_stop_sends_sigterm_before_anything_else(world):
    sandbox_id = await world.create([daemon(restart="never")])
    await world.reaches(sandbox_id)
    backend = world.service._backend(sandbox_id)  # noqa: SLF001
    await backend.stop_daemon_uid(SERVICE_DAEMON_UID_MIN, 5.0)
    async with asyncio.timeout(15):
        while (await world.daemon_status(sandbox_id))[0].state != "stopped":
            await asyncio.sleep(0.1)
    (status,) = await world.daemon_status(sandbox_id)
    assert "got TERM" in status.log_tail and status.last_exit_code == 0


@pytest.mark.asyncio
async def test_removing_the_sandbox_stops_the_daemon_and_the_next_call_starts_it_again(world):
    first = await world.create([daemon()])
    assert "hello" in await world.reaches(first)
    assert await world.service.remove(first)
    assert not world.service.daemons.has(first)
    with pytest.raises(SandboxGoneError):
        await world.call(first)
    second = await world.create([daemon()])
    assert second != first
    assert "hello from the daemon" in await world.reaches(second)


# --- the reaper ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_reaper_after_a_forced_stop_does_not_destroy_the_sandbox_because_of_the_daemon(
    world,
):
    sandbox_id = await world.create([daemon()])
    assert "hello" in await world.reaches(sandbox_id)
    # A command that overruns its timeout is force-stopped, then the reaper sweeps the sandbox
    # and fails it (destroying the sandbox) if ANY process is left that it does not know.
    stopped = await world.service.exec(sandbox_id, ["/bin/sleep", "30"], 1)
    assert stopped.outcome == "timeout", stopped
    # A call that is stopped by its own timeout, then cleaned up, is the same path.
    world.script("cat > /dev/null; exec sleep 60")
    timed_out = await world.call(sandbox_id, timeout=1)
    assert timed_out.outcome == "timeout", timed_out
    # The sandbox lives, and so does the daemon.
    assert "hello from the daemon" in await world.reaches(sandbox_id)
    (status,) = await world.daemon_status(sandbox_id)
    assert (status.state, status.restart_count) == ("ready", 0)


@pytest.mark.asyncio
async def test_a_sandbox_without_daemons_behaves_as_before(world):
    sandbox_id = await world.create(None)
    world.script("cat > /dev/null; echo plain")
    result = await world.call(sandbox_id)
    assert result.stdout.strip() == "plain" and result.outcome == "completed"
    assert await world.daemon_status(sandbox_id) == []
    inspected = await world.service._docker().containers.get(sandbox_id)  # noqa: SLF001
    info = await inspected.show()
    assert "collhive.service_daemons" not in info["Config"]["Labels"]
