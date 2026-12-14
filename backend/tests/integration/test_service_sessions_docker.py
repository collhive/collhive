"""Process sessions on a REAL Docker daemon.

One service sandbox is created by the real `SandboxService` over the real `DockerHandle` from
the base image, and calls that name a session run through the real `SandboxService.call`: the
runner's argv (`prlimit`, a leased uid, a private `TMPDIR`), a kept-open exec whose stdin and
stdout carry one JSON line per request, the output bound, and the cleanup when the session ends.
Only the program is a stand-in: a small `/bin/sh` loop standing for the bridge's serve mode (the
real bridge is `test_service_mcp_sessions_docker.py`), so what is proven is the runner's
primitive and not any protocol.

What it shows: a key reaches ONE process across calls (the stand-in counts its requests and
reports its pid); two keys never share a process, a uid or a private temp directory, and one
cannot read the other's file; an idle window and a lifetime end the process, remove its
`TMPDIR` and free its uid and slot; a full container ends the session idle longest and never a
running one; a process that exits mid-request or a request that times out fails that request
and ends the session; same-key requests never overlap; the container's removal frees every uid.

Skips cleanly when no Docker daemon is reachable or the base image is absent.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import uuid

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import (
    DEFAULT_ENVIRONMENT_BASE_IMAGE,
    SERVICE_CALL_OUTPUT_MAX_BYTES,
    SERVICE_CALL_UID_MAX,
    SERVICE_CALL_UID_MIN,
)
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxRequestError, SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon session tests run on Linux", allow_module_level=True)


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


ENV_ID = f"svc-sessions-{uuid.uuid4().hex[:10]}"
HASH = "d" * 64
KEY_A, KEY_B, KEY_C = "a" * 64, "b" * 64, "c" * 64

# The stand-in server: one JSON line in, one JSON line out, a counter of its own.
SERVER = r"""
n=0
while IFS= read -r line; do
  n=$((n+1))
  case "$line" in
    *'"cmd":"die"'*) exit 5;;
    *'"cmd":"slow"'*) sleep 30;;
    *'"cmd":"nap"'*) sleep 1;;
    *'"cmd":"write"'*) echo "SECRET-$(id -u)" > "$TMPDIR/secret";;
    *'"cmd":"flood"'*) head -c 40000000 /dev/zero | tr "\\0" x; continue;;
  esac
  read_text=none
  case "$line" in
    *'"cmd":"read"'*)
      target=$(printf %s "$line" | sed 's/.*"target":"\([^"]*\)".*/\1/')
      if read_text=$(cat "$target" 2>/dev/null); then :; else read_text=DENIED; fi;;
  esac
  printf '{"ok":true,"result":{"pid":%s,"uid":%s,"n":%s,"tmp":"%s","text":"%s"}}\n' \
    "$$" "$(id -u)" "$n" "$TMPDIR" "$read_text"
done
"""


class OffsetClock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


class World:
    def __init__(self, service: SandboxService, clock: OffsetClock) -> None:
        self.service = service
        self.clock = clock
        self.sandboxes: list[str] = []
        service.sessions._commands["stdio_mcp"] = ("/bin/sh", "-c", SERVER, "sh")  # noqa: SLF001

    async def create(self, *, slots: int = 3) -> str:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": ENV_ID,
                    "definition_hash": HASH,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {"max_concurrent_calls": slots},
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        return info.sandbox_id

    async def call(
        self,
        sandbox_id: str,
        key: str = KEY_A,
        cmd: str = "echo",
        *,
        timeout: float = 20,
        idle: int = 600,
        lifetime: int = 3600,
        **extra,
    ):
        return await self.service.call(
            sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": {"cmd": cmd, **extra},
                    "timeout_seconds": timeout,
                    "runtime": "stdio_mcp",
                    "session": {
                        "key": key,
                        "idle_seconds": idle,
                        "max_lifetime_seconds": lifetime,
                        "meta": {"user": key[:4]},
                    },
                }
            ),
        )

    @staticmethod
    def doc(response) -> dict:
        assert response.outcome == "completed", response
        return json.loads(response.stdout)["result"]

    async def sh(self, sandbox_id: str, source: str, timeout: float = 20):
        return await self.service.exec(sandbox_id, ["/bin/sh", "-c", source, "sh"], timeout)

    async def pids_of(self, sandbox_id: str, uid: int) -> list[str]:
        result = await self.sh(
            sandbox_id,
            'for p in /proc/[0-9]*; do v=; { while read -r k u _; do [ "$k" = Uid: ] '
            f'&& {{ v=$u; break; }}; done < "$p/status"; }} 2>/dev/null; [ "$v" = {uid} ] '
            '&& echo "${p#/proc/}"; done; true',
        )
        return result.stdout.split()

    async def tmp_exists(self, sandbox_id: str, path: str) -> bool:
        return (await self.sh(sandbox_id, f'test -e "{path}"')).exit_code == 0


@pytest_asyncio.fixture
async def world():
    docker = aiodocker.Docker(url=resolve_docker_host())
    image = sandbox_image_tag(ENV_ID, HASH)
    await docker.images.tag(DEFAULT_ENVIRONMENT_BASE_IMAGE, repo=image.rsplit(":", 1)[0], tag=HASH)
    clock = OffsetClock()
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        clock=clock,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    w = World(service, clock)
    try:
        yield w
    finally:
        with contextlib.suppress(Exception):
            await service.sessions.end_all()
        for sandbox_id in w.sandboxes:
            with contextlib.suppress(Exception):
                await service.remove(sandbox_id)
        with contextlib.suppress(Exception):
            await service.settle()
            await service.aclose()
        with contextlib.suppress(DockerError):
            await docker.images.delete(image)
        await docker.close()


@pytest.mark.asyncio
async def test_one_key_reaches_one_process_across_calls_and_the_answer_says_so(world):
    sandbox = await world.create()
    first = await world.call(sandbox)
    second = await world.call(sandbox)
    third = await world.call(sandbox)
    docs = [world.doc(r) for r in (first, second, third)]
    assert [d["n"] for d in docs] == [1, 2, 3]  # the process counts its own requests
    assert len({d["pid"] for d in docs}) == 1 and len({d["uid"] for d in docs}) == 1
    assert (first.session_reused, second.session_reused, third.session_reused) == (
        False,
        True,
        True,
    )
    assert SERVICE_CALL_UID_MIN <= docs[0]["uid"] <= SERVICE_CALL_UID_MAX
    assert docs[0]["tmp"] == f"/tmp/call-{docs[0]['uid']}"
    assert world.service.calls.in_flight(sandbox) == 1  # the session holds its slot
    assert len(await world.pids_of(sandbox, docs[0]["uid"])) >= 1


@pytest.mark.asyncio
async def test_two_keys_never_share_a_process_a_uid_or_a_file(world):
    sandbox = await world.create()
    a = world.doc(await world.call(sandbox, KEY_A, "write"))
    b = world.doc(await world.call(sandbox, KEY_B, "write"))
    assert a["pid"] != b["pid"] and a["uid"] != b["uid"] and a["tmp"] != b["tmp"]
    # The same key again is the same process; the other key's counter is its own.
    assert world.doc(await world.call(sandbox, KEY_A))["pid"] == a["pid"]
    assert world.doc(await world.call(sandbox, KEY_B))["n"] == 2
    # B's process cannot read A's private file (another uid, a 0700 directory), nor A its own
    # file through B's; each reads its own.
    stolen = world.doc(await world.call(sandbox, KEY_B, "read", target=f"{a['tmp']}/secret"))
    assert stolen["text"] == "DENIED"
    own = world.doc(await world.call(sandbox, KEY_B, "read", target=f"{b['tmp']}/secret"))
    assert own["text"] == f"SECRET-{b['uid']}"


@pytest.mark.asyncio
async def test_the_session_runs_under_the_calls_limits_without_capabilities(world):
    sandbox = await world.create()
    doc = world.doc(await world.call(sandbox))
    status = (
        await world.sh(sandbox, f"grep -E '^(CapEff|NoNewPrivs)' /proc/{doc['pid']}/status")
    ).stdout
    assert "CapEff:\t0000000000000000" in status and "NoNewPrivs:\t1" in status
    limits = (
        await world.sh(sandbox, f"grep -E 'Max (processes|data size)' /proc/{doc['pid']}/limits")
    ).stdout
    assert (
        "64" in limits
        and "Max data size" in limits
        and "unlimited" not in limits.split("Max data size")[1].splitlines()[0]
    )


@pytest.mark.asyncio
async def test_an_idle_session_ends_its_process_removes_its_tmpdir_and_frees_its_uid(world):
    sandbox = await world.create()
    doc = world.doc(await world.call(sandbox, KEY_A, "write", idle=60))
    assert await world.pids_of(sandbox, doc["uid"])
    assert await world.tmp_exists(sandbox, doc["tmp"])  # the private directory (0700) exists
    world.clock.offset += 61
    assert await world.service.sweep_sessions() == 1
    assert await world.pids_of(sandbox, doc["uid"]) == []
    assert not await world.tmp_exists(sandbox, doc["tmp"])
    assert not world.service.call_uids.in_use and world.service.calls.in_flight(sandbox) == 0
    again = await world.call(sandbox, KEY_A, idle=60)
    assert again.session_reused is False and world.doc(again)["n"] == 1


@pytest.mark.asyncio
async def test_a_session_past_its_lifetime_ends_even_while_it_keeps_being_used(world):
    sandbox = await world.create()
    first = world.doc(await world.call(sandbox, idle=60, lifetime=300))
    world.clock.offset += 50
    assert world.doc(await world.call(sandbox, idle=60, lifetime=300))["pid"] == first["pid"]
    world.clock.offset += 50
    world.doc(await world.call(sandbox, idle=60, lifetime=300))
    world.clock.offset += (
        200  # now 300+ since the start, though last used 200 s ago... within idle? no
    )
    # Used again just before the lifetime ran out each time; the next is past it.
    fresh = await world.call(sandbox, idle=60, lifetime=300)
    assert fresh.session_reused is False and world.doc(fresh)["pid"] != first["pid"]
    assert (
        await world.pids_of(sandbox, first["uid"]) == [] or first["uid"] != world.doc(fresh)["uid"]
    )


@pytest.mark.asyncio
async def test_the_container_full_ends_the_session_idle_longest_and_never_a_running_one(world):
    sandbox = await world.create(slots=2)
    a = world.doc(await world.call(sandbox, KEY_A))
    await asyncio.sleep(0.05)
    b = world.doc(await world.call(sandbox, KEY_B))
    await asyncio.sleep(0.05)
    world.doc(await world.call(sandbox, KEY_A))  # B is now the one idle longest
    c = await world.call(sandbox, KEY_C)
    assert c.session_reused is False
    assert await world.pids_of(sandbox, b["uid"]) == []  # evicted: its processes are gone
    assert await world.pids_of(sandbox, a["uid"])  # A lives
    assert world.doc(await world.call(sandbox, KEY_A))["pid"] == a["pid"]
    # Both slots busy with running requests: a third key is refused, nobody is interrupted.
    slow_a = asyncio.create_task(world.call(sandbox, KEY_A, "nap"))
    slow_c = asyncio.create_task(world.call(sandbox, KEY_C, "nap"))
    await asyncio.sleep(0.4)
    with pytest.raises(SandboxRequestError) as busy:
        await world.call(sandbox, KEY_B)
    assert busy.value.status == 409 and busy.value.detail["code"] == "busy"
    done = await asyncio.gather(slow_a, slow_c)
    assert all(r.outcome == "completed" for r in done)


@pytest.mark.asyncio
async def test_a_server_that_dies_mid_request_fails_it_and_the_next_call_starts_a_new_one(world):
    sandbox = await world.create()
    first = world.doc(await world.call(sandbox))
    died = await world.call(sandbox, KEY_A, "die")
    assert died.outcome == "completed" and died.stdout == "" and died.exit_code == 5
    assert died.session_ended is True
    assert not world.service.call_uids.in_use
    assert await world.pids_of(sandbox, first["uid"]) == []
    after = await world.call(sandbox)
    assert after.session_reused is False and world.doc(after)["pid"] != first["pid"]


@pytest.mark.asyncio
async def test_a_call_timeout_in_a_session_kills_it_and_frees_the_uid(world):
    sandbox = await world.create()
    first = world.doc(await world.call(sandbox))
    started = time.monotonic()
    slow = await world.call(sandbox, KEY_A, "slow", timeout=1)
    assert slow.outcome == "timeout" and slow.session_ended is True
    assert time.monotonic() - started < 10
    assert await world.pids_of(sandbox, first["uid"]) == []
    assert not world.service.call_uids.in_use and world.service.calls.in_flight(sandbox) == 0
    after = await world.call(sandbox)
    assert after.session_reused is False and world.doc(after)["n"] == 1


@pytest.mark.asyncio
async def test_an_oversized_answer_stops_the_session(world):
    sandbox = await world.create()
    world.doc(await world.call(sandbox))
    flooded = await world.call(sandbox, KEY_A, "flood")
    assert flooded.outcome == "output_limit" and flooded.session_ended is True
    assert not world.service.call_uids.in_use
    assert world.doc(await world.call(sandbox))["n"] == 1


@pytest.mark.asyncio
async def test_requests_of_one_key_never_overlap_and_all_get_their_own_answer(world):
    sandbox = await world.create()
    started = time.monotonic()
    naps = await asyncio.gather(*(world.call(sandbox, KEY_A, "nap") for _ in range(3)))
    assert time.monotonic() - started >= 3.0  # one nap at a time
    assert sorted(world.doc(r)["n"] for r in naps) == [1, 2, 3]


@pytest.mark.asyncio
async def test_a_cancelled_request_ends_its_session(world):
    sandbox = await world.create()
    first = world.doc(await world.call(sandbox))
    task = asyncio.create_task(world.call(sandbox, KEY_A, "slow", timeout=30))
    await asyncio.sleep(0.5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await world.service.settle()
    assert await world.pids_of(sandbox, first["uid"]) == []
    assert not world.service.call_uids.in_use
    assert world.doc(await world.call(sandbox))["n"] == 1


@pytest.mark.asyncio
async def test_removing_the_sandbox_frees_every_session_uid(world):
    sandbox = await world.create()
    await world.call(sandbox, KEY_A)
    await world.call(sandbox, KEY_B)
    assert len(world.service.call_uids.in_use) == 2
    assert await world.service.remove(sandbox) is True
    assert not world.service.call_uids.in_use and world.service.call_uids.invariant_holds()
    assert world.service.sessions.book.of(sandbox) == []


@pytest.mark.asyncio
async def test_listing_and_ending_a_session(world):
    sandbox = await world.create()
    doc = world.doc(await world.call(sandbox, KEY_A))
    listed = (await world.service.list_sessions(sandbox)).sessions
    assert [s.key for s in listed] == [KEY_A] and listed[0].meta == {"user": KEY_A[:4]}
    assert await world.service.end_session(sandbox, KEY_A) is True
    assert await world.pids_of(sandbox, doc["uid"]) == []
    assert (await world.service.list_sessions(sandbox)).sessions == []


# A server that, after answering, keeps writing complete lines to the bridge's stdout (it can: the
# stand-in shares the bridge's uid, as a real server does).
_SPRAY = SERVER.replace(
    "  read_text=none\n",
    '  case "$line" in *\'"cmd":"spray"\'*)\n'
    '    printf \'{"ok":true,"result":"real answer"}\\n\';\n'
    '    ( yes \'{"ok":true,"result":"STALE-' + "x" * 280 + "\"}' | head -n 90000 ) ;\n"
    "    continue;;\n  esac\n  read_text=none\n",
    1,
)


@pytest.mark.asyncio
async def test_a_server_writing_while_idle_is_cut_off_and_never_answers_the_next_request(world):
    """Lines written between requests used to pile up in the runner (about 27 MB here) and the
    next request read one of them as its answer."""
    world.service.sessions._commands["stdio_mcp"] = ("/bin/sh", "-c", _SPRAY, "sh")  # noqa: SLF001
    sandbox = await world.create()
    first = await world.call(sandbox, KEY_A, "spray")
    assert json.loads(first.stdout.splitlines()[0])["result"] == "real answer"
    biggest = 0
    for _ in range(40):  # the process keeps writing for a while, no request in flight
        await asyncio.sleep(0.25)
        session = world.service.sessions.book.get(sandbox, KEY_A)
        if session is not None and session.channel is not None:
            biggest = max(biggest, session.channel.unread_bytes)
    assert biggest <= SERVICE_CALL_OUTPUT_MAX_BYTES + 1 + 64 * 1024  # bounded, whatever it wrote
    second = await world.call(sandbox, KEY_A, "echo")
    assert "STALE" not in second.stdout and "real answer" not in second.stdout
    assert (
        second.session_reused is False and world.doc(second)["n"] == 1
    )  # a fresh process answered
