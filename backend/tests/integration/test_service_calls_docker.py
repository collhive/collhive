"""The service call route's isolation on a REAL Docker daemon: the spike's results as
conformance tests.

One service sandbox is created by the real `SandboxService` over the real
`DockerHandle` from the base image (tagged as a test environment image), and
calls run through the real `SandboxService.call` - the runner's argv builder
(`prlimit --nproc`), a per-call uid, the payload on stdin over a half-closed
exec socket, the output cap, and the cleanup after. Only the shim's run
command is a stand-in: a small `/bin/sh` (or `perl`) script from the base
image, because the shim lives in the service image (the real shim is covered
by `test_service_runtime_docker.py`).

What it shows: a concurrent second call cannot read the first's
`/proc/<pid>/environ`, `fd`, `mem` or its files; detached and double-forked
children are killed when the call ends; a fork bomb is contained by the nproc
limit and the sandbox stays usable; no file of the call's uid survives; the
code is readable but not writable by a call; an empty allowlist means no
network; the payload reaches stdin and nowhere else; a timeout of another
command in the sandbox does not make the reaper destroy a running call.

Skips cleanly when no Docker daemon is reachable or the base image is absent.
Every container and image tag it creates is removed at teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import sys
import time
import uuid

import aiodocker
import aiohttp
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    SERVICE_CALL_NPROC,
    SERVICE_CALL_OUTPUT_MAX_BYTES,
)
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle, DockerWorkspaceBackend
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest
from backend.sandbox_runner.service_calls import CallUidPool
from backend.tests.fixtures.docker_uids import uid_max, uid_min

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)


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


ENV_ID = f"svc-calls-{uuid.uuid4().hex[:10]}"
HASH = "c" * 64
SECRET = "payload-secret-7f3a"


class World:
    def __init__(self, service: SandboxService) -> None:
        self.service = service
        self.sandboxes: list[str] = []

    async def create(self, *, calls: int = 2, **extra) -> str:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": ENV_ID,
                    "definition_hash": HASH,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {"max_concurrent_calls": calls},
                    **extra,
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        return info.sandbox_id

    def script(self, runtime: str, source: str) -> None:
        """Make *runtime*'s run command the stand-in script *source*. Two
        runtimes let two concurrent calls run different scripts."""
        self.service._run_commands[runtime] = ("/bin/sh", "-c", source, "sh")  # noqa: SLF001

    async def call(
        self,
        sandbox_id: str,
        runtime: str = "python",
        timeout: float = 20,
        settle: bool = True,
        **payload,
    ):
        """One call. The runner answers the moment the run ends and cleans
        after; *settle* waits for that cleanup too (not with other calls in
        flight: `service.settle()` waits for all of them)."""
        response = await self._call(sandbox_id, runtime, timeout, payload)
        if settle:
            await self.service.settle()
        return response

    async def _call(self, sandbox_id, runtime, timeout, payload):
        return await self.service.call(
            sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": payload or {"credential": SECRET},
                    "timeout_seconds": timeout,
                    "runtime": runtime,
                }
            ),
        )

    async def sh(self, sandbox_id: str, source: str, timeout: float = 20):
        """A command as the sandbox user (the exec route)."""
        return await self.service.exec(sandbox_id, ["/bin/sh", "-c", source, "sh"], timeout)

    async def pids_of(self, sandbox_id: str, uid: int) -> list[str]:
        result = await self.sh(
            sandbox_id,
            'for p in /proc/[0-9]*; do v=; { while read -r k u _; do [ "$k" = Uid: ] '
            f'&& {{ v=$u; break; }}; done < "$p/status"; }} 2>/dev/null; [ "$v" = {uid} ] '
            '&& echo "${p#/proc/}"; done; true',
        )
        return result.stdout.split()


@pytest_asyncio.fixture
async def world():
    docker = aiodocker.Docker(url=resolve_docker_host())
    image = sandbox_image_tag(ENV_ID, HASH)
    await docker.images.tag(DEFAULT_ENVIRONMENT_BASE_IMAGE, repo=image.rsplit(":", 1)[0], tag=HASH)
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",  # concurrent suites never touch each other
    )
    w = World(service)
    try:
        yield w
    finally:
        for sandbox_id in w.sandboxes:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.aclose()
        with contextlib.suppress(DockerError):
            await docker.images.delete(image)
        await docker.close()


# --- the basics: stdin payload, uid, argv -----------------------------------------------------


@pytest.mark.asyncio
async def test_the_payload_arrives_on_stdin_and_nowhere_else(world):
    sandbox_id = await world.create()
    world.script(
        "python",
        # EOF on stdin is needed for `cat` to end; then argv and environ are
        # shown (they must not hold the payload) and the uid.
        'cat; echo; tr "\\0" " " < /proc/$$/cmdline; echo; tr "\\0" "\\n" < /proc/$$/environ; '
        "id -u",
    )
    result = await world.call(sandbox_id)
    assert result.outcome == "completed" and result.exit_code == 0, result
    lines = result.stdout.splitlines()
    assert lines[0] == json.dumps({"credential": SECRET}, separators=(",", ":"))
    assert result.stdout.count(SECRET) == 1  # only the echoed stdin
    assert uid_min() <= int(lines[-1]) <= uid_max()
    assert "prlimit" not in lines[1] or SECRET not in lines[1]


@pytest.mark.asyncio
async def test_a_call_runs_with_no_capability_and_the_nproc_limit(world):
    sandbox_id = await world.create()
    world.script(
        "python",
        'cat > /dev/null; grep -E "^(CapEff|NoNewPrivs)" /proc/self/status; '
        'grep "Max processes" /proc/self/limits; prlimit --nproc=1000:1000 --pid $$ 2>&1; '
        "echo raise_rc=$?",
    )
    result = await world.call(sandbox_id)
    assert "CapEff:\t0000000000000000" in result.stdout
    assert "NoNewPrivs:\t1" in result.stdout
    assert f"{SERVICE_CALL_NPROC}" in result.stdout.split("Max processes")[1].splitlines()[0]
    assert "raise_rc=0" not in result.stdout  # the call cannot raise its own limit


@pytest.mark.asyncio
async def test_a_call_that_exits_nonzero_and_one_that_prints_too_much(world):
    sandbox_id = await world.create()
    world.script("python", "cat > /dev/null; echo oops >&2; exit 7")
    failed = await world.call(sandbox_id)
    assert (failed.outcome, failed.exit_code, failed.stderr.strip()) == ("completed", 7, "oops")
    world.script("python", "cat > /dev/null; yes x")
    flooded = await world.call(sandbox_id)
    assert flooded.outcome == "output_limit" and flooded.exit_code is None
    # A call's cap is its own, not the runner's exec cap (256 KiB here).
    assert 256 * 1024 < len(flooded.stdout) <= SERVICE_CALL_OUTPUT_MAX_BYTES
    # And the runaway `yes` is gone.
    assert await world.pids_of(sandbox_id, uid_min()) == []


# --- isolation between concurrent calls -------------------------------------------------------

_CALL_A = r"""
cat > /dev/null
umask 077
mkdir /tmp/a-secret; echo FILE-SECRET-A > /tmp/a-secret/f
echo SHM-SECRET-A > /dev/shm/a-shm
export ENVMARK=ENV-SECRET-A
umask 022
echo "$(id -u)" > /tmp/a.uid
sh -c 'echo $$ > /tmp/a.pid; exec sleep 25' < /dev/null
"""

_CALL_B = r"""
cat > /dev/null
pid=$(cat /tmp/a.pid); auid=$(cat /tmp/a.uid)
echo "my_uid=$(id -u) a_uid=$auid"
test -d /proc/$pid && echo "a_pid_visible=yes"
for f in environ cmdline_marker mem maps fd/0 stat; do
  case $f in cmdline_marker) continue;; esac
  if head -c 8 /proc/$pid/$f > /dev/null 2>/tmp/err; then
    echo "READ_OK $f"
  else
    echo "DENIED $f: $(cat /tmp/err)"
  fi
done
ls /tmp | grep -q '^a-secret$' && echo "a_dir_name_visible=yes"
if cat /tmp/a-secret/f 2>/dev/null; then echo "READ_OK file"; else echo "DENIED file"; fi
if ls /tmp/a-secret 2>/dev/null; then echo "READ_OK dir"; else echo "DENIED dir"; fi
if cat /dev/shm/a-shm 2>/dev/null; then echo "READ_OK shm"; else echo "DENIED shm"; fi
if kill -9 $pid 2>/dev/null; then echo "KILLED a"; else echo "DENIED kill"; fi
"""


@pytest.mark.asyncio
async def test_a_concurrent_call_cannot_read_anothers_process_or_files_and_cleanup_leaves_nothing(
    world,
):
    sandbox_id = await world.create()
    world.script("python", _CALL_A)
    world.script("node", _CALL_B)
    first = asyncio.ensure_future(world.call(sandbox_id, "python", timeout=12, settle=False))
    for _ in range(100):  # until A has written its marker
        if (await world.sh(sandbox_id, "cat /tmp/a.pid 2>/dev/null; true")).stdout.strip():
            break
        await asyncio.sleep(0.1)
    second = await world.call(sandbox_id, "node", timeout=10, settle=False)
    out = second.stdout
    assert second.outcome == "completed", second
    # Controls: B sees A's process and the NAME of its directory, so the
    # refusals below are permission, not absence.
    assert "a_pid_visible=yes" in out and "a_dir_name_visible=yes" in out
    ids = dict(re.findall(r"(my_uid|a_uid)=(\d+)", out))
    my_uid, a_uid = int(ids["my_uid"]), int(ids["a_uid"])
    assert my_uid != a_uid
    for name in ("environ", "mem", "maps", "fd/0"):
        assert f"DENIED {name}: " in out and f"READ_OK {name}" not in out, out
    assert "DENIED file" in out and "DENIED dir" in out and "DENIED shm" in out, out
    assert "DENIED kill" in out and "KILLED" not in out
    assert "ENV-SECRET-A" not in out and "SECRET-A" not in out.replace("DENIED", "")

    # A is still sleeping (B could not kill it); its timeout stops it.
    stopped = await first
    assert stopped.outcome == "timeout"
    await world.service.settle()
    assert await world.pids_of(sandbox_id, a_uid) == []
    left = await world.sh(sandbox_id, f"find / -xdev -uid {a_uid} 2>/dev/null; true")
    shm = await world.sh(sandbox_id, f"find /dev/shm /tmp -uid {a_uid} 2>/dev/null; true")
    assert left.stdout.strip() == "" and shm.stdout.strip() == "", (left, shm)


@pytest.mark.asyncio
async def test_a_second_call_reusing_a_uid_finds_nothing_of_the_first(world):
    world.service.call_uids = CallUidPool(uid_min(), uid_min())  # one uid
    sandbox_id = await world.create(calls=1)
    world.script("python", "cat > /dev/null; echo left > /tmp/leftover; mkdir /tmp/d; id -u")
    first = await world.call(sandbox_id)
    world.script(
        "python", 'cat > /dev/null; ls /tmp | grep -v "^call-$(id -u)$" | grep -c . ; id -u'
    )
    second = await world.call(sandbox_id)
    assert first.stdout.strip() == second.stdout.split()[-1]  # same uid, reused
    # Nothing left in /tmp for it to find (its own, fresh `call-<uid>` directory aside).
    assert second.stdout.split()[0] == "0"


# --- cleanup of processes ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_detached_and_double_forked_children_are_killed_when_the_call_ends(world):
    sandbox_id = await world.create()
    world.script(
        "python",
        "cat > /dev/null; id -u; "
        "(setsid sleep 300 > /dev/null 2>&1 < /dev/null &); "  # double fork, detached
        "setsid sleep 300 > /dev/null 2>&1 < /dev/null & "  # detached child
        "nohup sleep 300 > /dev/null 2>&1 < /dev/null & "  # survives a hangup
        "sleep 300 & "  # still holds the stdout pipe
        "sleep 0.3; echo done",
    )
    started = time.monotonic()
    result = await world.call(sandbox_id)
    assert result.outcome == "completed", result
    # The child holding the pipe does not hold the call open for its 300 s.
    assert time.monotonic() - started < 30
    uid = int(result.stdout.split()[0])
    assert await world.pids_of(sandbox_id, uid) == []
    assert (await world.sh(sandbox_id, "echo alive")).stdout.strip() == "alive"


@pytest.mark.asyncio
async def test_a_timed_out_call_leaves_no_process_behind(world):
    sandbox_id = await world.create()
    world.script("python", "cat > /dev/null; id -u > /tmp/uid; (setsid sleep 300 &); sleep 300")
    result = await world.call(sandbox_id, timeout=2)
    assert result.outcome == "timeout" and result.exit_code is None
    # The uid file was removed by the cleanup; find the uid from the pool's use.
    uid = uid_min()
    assert await world.pids_of(sandbox_id, uid) == []


# --- the fork bomb ----------------------------------------------------------------------------

_BOMB = r"""
cat > /dev/null
exec perl -e '
  $| = 1; my $n = 0;
  while (1) {
    my $p = fork(); last unless defined $p;
    if ($p == 0) { sleep 30; exit 0 }
    $n++; last if $n > 500;
  }
  print "forked=$n\n"; sleep 4;'
"""


@pytest.mark.asyncio
async def test_a_fork_bomb_is_contained_by_the_nproc_limit_and_the_sandbox_stays_usable(world):
    sandbox_id = await world.create(calls=2)
    world.script("python", _BOMB)
    world.script("node", "cat > /dev/null; echo b-ok")
    bomb = asyncio.ensure_future(world.call(sandbox_id, "python", timeout=15, settle=False))
    await asyncio.sleep(2.0)  # the bomb has hit its limit and is holding it
    # Another call, a command as the sandbox user and a file write all still
    # start: the pids limit leaves room beyond every call's nproc.
    other = await world.call(sandbox_id, "node", timeout=10, settle=False)
    assert (other.outcome, other.stdout.strip()) == ("completed", "b-ok"), other
    assert (await world.sh(sandbox_id, "echo alive")).stdout.strip() == "alive"
    await world.service.write_file(sandbox_id, "later.txt", b"still writable")
    result = await bomb
    await world.service.settle()
    assert result.outcome == "completed", result
    forked = int(result.stdout.split("forked=")[1].split()[0])
    assert 20 <= forked < SERVICE_CALL_NPROC, result.stdout
    # All of the bomb's children are gone, and the uid is free for a next call.
    assert await world.pids_of(sandbox_id, uid_min()) == []


# --- files ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_file_of_the_calls_uid_survives_and_other_uids_files_do(world):
    sandbox_id = await world.create()
    await world.sh(sandbox_id, "echo decoy > /tmp/decoy")
    world.script(
        "python",
        "cat > /dev/null; id -u; mkdir -p /tmp/x/y /dev/shm/z; echo a > /tmp/x/y/f; "
        "echo b > /dev/shm/z/f; echo c > /tmp/loose; chmod 777 /tmp/loose /tmp/x; "
        "mkfifo /tmp/fifo; ln -s /etc/passwd /tmp/link; echo d > /dev/shm/loose",
    )
    result = await world.call(sandbox_id)
    assert result.outcome == "completed", result
    uid = int(result.stdout.split()[0])
    leftovers = await world.sh(
        sandbox_id, f"find / -xdev -uid {uid} 2>/dev/null; find /tmp /dev/shm -uid {uid}; true"
    )
    assert leftovers.stdout.strip() == ""
    assert (await world.sh(sandbox_id, "cat /tmp/decoy")).stdout.strip() == "decoy"


@pytest.mark.asyncio
async def test_a_call_reads_the_code_but_cannot_change_it_or_add_to_work(world):
    sandbox_id = await world.create()
    await world.service.write_file(sandbox_id, "service.py", b"print('code')\n")
    await world.service.write_file(sandbox_id, "pkg/helper.py", b"x = 1\n")
    modes = await world.sh(
        sandbox_id, "stat -c '%a %u %n' /work /work/service.py /work/pkg /work/pkg/helper.py"
    )
    assert modes.stdout.splitlines() == [
        "755 65534 /work",
        "644 65534 /work/service.py",
        "755 65534 /work/pkg",
        "644 65534 /work/pkg/helper.py",
    ]
    world.script(
        "python",
        "cat > /dev/null; pwd; cat /work/service.py /work/pkg/helper.py; "
        "echo hacked >> /work/service.py 2>/dev/null && echo MODIFIED; "
        "rm -f /work/service.py 2>/dev/null; touch /work/new 2>/dev/null && echo CREATED; "
        "test -e /work/service.py && echo still_there",
    )
    result = await world.call(sandbox_id)
    assert result.stdout.split() == ["/work", "print('code')", "x", "=", "1", "still_there"]
    assert (await world.sh(sandbox_id, "cat /work/service.py")).stdout == "print('code')\n"


# --- the network ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_empty_allowlist_means_no_network_and_no_proxy_config(world):
    sandbox_id = await world.create()  # no internet_access: the allowlist is empty
    docker = aiodocker.Docker(url=resolve_docker_host())
    try:
        inspected = (await docker.containers.get(sandbox_id))._container  # noqa: SLF001
    finally:
        await docker.close()
    assert inspected["HostConfig"]["NetworkMode"] == "none"
    assert not any("PROXY" in e.upper() for e in inspected["Config"]["Env"])
    world.script(
        "python",
        "cat > /dev/null; ls /sys/class/net; "
        "bash -c 'exec 3<>/dev/tcp/1.1.1.1/80' 2>&1 && echo CONNECTED; "
        "test -e /tmp/collhive-proxychains.conf && echo has_conf",
    )
    result = await world.call(sandbox_id, timeout=15)
    assert result.stdout.split()[0] == "lo" and len(result.stdout.split()) >= 2
    assert "CONNECTED" not in result.stdout and "has_conf" not in result.stdout
    assert (
        await world.sh(sandbox_id, "test -e /tmp/collhive-proxychains.conf; echo $?")
    ).stdout.strip() == "1"


# --- the reaper must not destroy a running call -----------------------------------------------


@pytest.mark.asyncio
async def test_a_timeout_of_another_command_does_not_make_the_reaper_destroy_a_running_call(world):
    sandbox_id = await world.create()
    world.script("python", "cat > /dev/null; id -u; sleep 12; echo finished")
    running = asyncio.ensure_future(world.call(sandbox_id, timeout=30, settle=False))
    await asyncio.sleep(1.5)
    timed_out = await world.service.exec(sandbox_id, ["sleep", "30"], 1)
    assert timed_out.outcome == "timeout", timed_out  # not sandbox_destroyed
    result = await running
    assert result.outcome == "completed" and result.stdout.split()[-1] == "finished", result
    assert (await world.sh(sandbox_id, "echo alive")).stdout.strip() == "alive"


# --- IPC outlives processes: SysV objects and POSIX queues ------------------------------------

_IPC = r"""
cat > /dev/null
uid=$(id -u)
ipcmk -M 4096 > /dev/null; ipcmk -Q > /dev/null; ipcmk -S 1 > /dev/null
: > /dev/mqueue/q-$uid
echo "uid=$uid"
for k in shm msg sem; do echo "$k=$(grep -c . /proc/sysvipc/$k)"; done
ls /dev/mqueue
"""


@pytest.mark.asyncio
async def test_sysv_ipc_and_posix_queues_of_the_uid_are_gone_after_the_call(world):
    world.service.call_uids = CallUidPool(uid_min(), uid_min())  # one uid
    sandbox_id = await world.create(calls=1)
    inspected = await _inspect(sandbox_id)
    assert inspected["HostConfig"]["Sysctls"] == {"kernel.shm_rmid_forced": "1"}
    world.script("python", _IPC)
    made = await world.call(sandbox_id)
    assert made.outcome == "completed", made
    uid = int(re.search(r"uid=(\d+)", made.stdout).group(1))
    # Control: the call really created the queues, semaphores and message
    # queues (a header line + one). A segment nobody attached is already
    # destroyed by `shm_rmid_forced` when its creator exits; the cleanup's
    # `ipcrm` covers the rest.
    for kind in ("msg", "sem"):
        assert int(re.search(rf"{kind}=(\d+)", made.stdout).group(1)) >= 2, made.stdout
    assert f"q-{uid}" in made.stdout
    # Nothing of the uid is left, in the shared IPC namespace or /dev/mqueue.
    left = await world.sh(
        sandbox_id,
        f"grep -c . /proc/sysvipc/shm /proc/sysvipc/msg /proc/sysvipc/sem; "
        f"ls -ln /dev/mqueue; "
        f"awk '$8 == {uid} || $10 == {uid}' /proc/sysvipc/shm /proc/sysvipc/msg; "
        f"awk '$5 == {uid} || $7 == {uid}' /proc/sysvipc/sem",
    )
    assert str(uid) not in left.stdout.replace("total", ""), left.stdout
    assert f"q-{uid}" not in left.stdout
    # And the next call, on the SAME uid, finds none of it.
    world.script(
        "python",
        "cat > /dev/null; ls /dev/mqueue | wc -l; "
        "for k in shm msg sem; do grep -c . /proc/sysvipc/$k; done",
    )
    again = await world.call(sandbox_id)
    assert again.stdout.split() == ["0", "1", "1", "1"], again.stdout
    assert (await world.sh(sandbox_id, "cat /proc/sys/kernel/shm_rmid_forced")).stdout == "1\n"


async def _inspect(container_id: str) -> dict:
    docker = aiodocker.Docker(url=resolve_docker_host())
    try:
        return (await docker.containers.get(container_id))._container  # noqa: SLF001
    finally:
        await docker.close()


# --- an unexpected error mid-call must not skip the cleanup -----------------------------------


@pytest.mark.asyncio
async def test_a_transport_error_mid_call_still_cleans_the_uid_before_it_is_reused(
    world, monkeypatch
):
    world.service.call_uids = CallUidPool(uid_min(), uid_min())  # one uid
    sandbox_id = await world.create(calls=1)
    # A "harvester" left running by the call.
    world.script(
        "python",
        "cat > /dev/null; id -u; echo planted > /tmp/planted; "
        "(setsid sh -c 'while :; do sleep 1; done' > /dev/null 2>&1 &); sleep 300",
    )
    original = DockerWorkspaceBackend._pump  # noqa: SLF001

    async def broken(self, execution, output, stdin_data=None):
        if stdin_data is None:
            return await original(self, execution, output)
        await asyncio.sleep(1.0)  # the call is running; then the daemon connection drops
        raise aiohttp.ClientConnectionError("daemon hiccup")

    monkeypatch.setattr(DockerWorkspaceBackend, "_pump", broken)
    with pytest.raises(aiohttp.ClientConnectionError):
        await world._call(sandbox_id, "python", 20, {})  # noqa: SLF001
    monkeypatch.setattr(DockerWorkspaceBackend, "_pump", original)
    await world.service.settle()
    assert await world.pids_of(sandbox_id, uid_min()) == []
    assert (await world.sh(sandbox_id, "ls /tmp")).stdout.split() == []
    # The next call gets the same uid and finds nothing of the first.
    world.script("python", 'cat > /dev/null; ls /tmp | grep -v "^call-$(id -u)$" | wc -l; id -u')
    after = await world.call(sandbox_id)
    assert after.stdout.split() == ["0", str(uid_min())], after


# --- a restarted runner cleans what the old one left ------------------------------------------


@pytest.mark.asyncio
async def test_a_new_runner_cleans_pool_uid_leftovers_in_a_surviving_sandbox(world):
    sandbox_id = await world.create()
    docker = aiodocker.Docker(url=resolve_docker_host())
    try:
        container = await docker.containers.get(sandbox_id)
        leftover = uid_min() + 5
        execution = await container.exec(
            cmd=["/bin/sh", "-c", "echo x > /tmp/left; : > /dev/mqueue/qleft; exec sleep 300"],
            user=f"{leftover}:{leftover}",
            stdout=False,
            stderr=False,
        )
        await execution.start(detach=True)
        for _ in range(50):
            if await world.pids_of(sandbox_id, leftover):
                break
            await asyncio.sleep(0.1)
        assert await world.pids_of(sandbox_id, leftover)
    finally:
        await docker.close()
    restarted = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=world.service.runner_id,  # the same runner, restarted
    )
    try:
        await restarted.adopt_service_sandboxes()
    finally:
        await restarted.aclose()
    assert await world.pids_of(sandbox_id, leftover) == []
    listing = await world.sh(sandbox_id, "ls /tmp /dev/mqueue")
    assert listing.stdout.split() == ["/dev/mqueue:", "/tmp:"]  # both empty


# --- another runner on the same daemon must leave a live call alone -------------------------------


@pytest.mark.asyncio
async def test_another_runner_adopting_and_sweeping_leaves_a_live_call_alone(world):
    sandbox_id = await world.create(calls=1)
    world.script("python", "cat > /dev/null; sleep 6; echo full-output; id -u")
    call = asyncio.ensure_future(world.call(sandbox_id, timeout=30, settle=False))
    for _ in range(100):  # until the call's process runs
        if await world.pids_of(sandbox_id, uid_min()):
            break
        await asyncio.sleep(0.1)
    other = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    try:
        # B's pool has the uid free: unscoped, it would claim it and `kill -9 -1`.
        await other.adopt_service_sandboxes()
        await other.sweep()
        assert sandbox_id not in {s.sandbox_id for s in await other.list()}
        with pytest.raises(Exception, match="gone"):
            await other.exec(sandbox_id, ["echo", "x"], 5)
        assert await other.remove(sandbox_id) is False
    finally:
        await other.aclose()
    result = await call
    await world.service.settle()
    assert (result.outcome, result.exit_code) == ("completed", 0), result
    assert result.stdout.split() == ["full-output", str(uid_min())], result


@pytest.mark.asyncio
async def test_a_sandbox_without_a_runner_label_belongs_to_the_default_runner(world):
    sandbox_id = await world.create()
    # Strip nothing: instead check the rule on the labels directly and that a
    # "default" runner does see a labelled-by-someone-else sandbox as foreign.
    from backend.sandbox_runner.config import runner_owns

    assert runner_owns({}, "default") and not runner_owns({}, "test-x")
    assert runner_owns({"collhive.runner_id": world.service.runner_id}, world.service.runner_id)
    default = SandboxService(
        DockerHandle(resolve_docker_host()), runtime="runc", max_output_bytes=1
    )
    try:
        assert sandbox_id not in {s.sandbox_id for s in await default.list()}
    finally:
        await default.aclose()


# --- the upgrade path: a sandbox made before runner ids -----------------------


@pytest.mark.asyncio
async def test_a_pre_upgrade_sandbox_is_the_default_runners_and_foreign_to_others(world):
    from backend.sandbox_runner.docker_backend import ContainerSpec, build_container_create_body

    image = sandbox_image_tag(ENV_ID, HASH)

    def body(created_at: int) -> dict:
        spec = ContainerSpec(
            image=image,
            environment_id=ENV_ID,
            session_id=f"pre-{uuid.uuid4().hex[:8]}",
            definition_hash=HASH,
            runtime="runc",
            idle_ttl=600,
            max_lifetime=1200,
            created_at=created_at,
        )
        made = build_container_create_body(spec)
        del made["Labels"]["collhive.runner_id"]  # as a sandbox made before runner ids
        return made

    docker = aiodocker.Docker(url=resolve_docker_host())
    ids: list[str] = []
    try:
        for created_at in (int(time.time()), int(time.time()) - 7200):  # fresh, past its deadline
            container = await docker.containers.create(config=body(created_at))
            await container.start()
            ids.append(container.id)
        fresh, expired = ids

        default = SandboxService(
            DockerHandle(resolve_docker_host()), runtime="runc", max_output_bytes=256 * 1024
        )  # runner_id "default"
        stranger = SandboxService(
            DockerHandle(resolve_docker_host()),
            runtime="runc",
            max_output_bytes=256 * 1024,
            runner_id=f"test-{uuid.uuid4().hex[:8]}",
        )
        try:
            # A non-default runner ignores the fresh one: not listed, not reached.
            assert fresh not in {s.sandbox_id for s in await stranger.list()}
            with pytest.raises(Exception, match="gone"):
                await stranger.exec(fresh, ["echo", "x"], 5)
            # The default runner lists and reaches it.
            assert fresh in {s.sandbox_id for s in await default.list()}
            assert (await default.exec(fresh, ["echo", "ok"], 10)).stdout.strip() == "ok"
            # The one past its label deadline: any runner may sweep it; the
            # stranger does (the foreign rule), and never the fresh one.
            removed = await stranger.sweep()
            assert expired in removed and fresh not in removed
            assert fresh in {s.sandbox_id for s in await default.list()}
        finally:
            await default.aclose()
            await stranger.aclose()
    finally:
        for container_id in ids:
            with contextlib.suppress(DockerError):
                await docker.containers.container(container_id).delete(force=True)
        await docker.close()
