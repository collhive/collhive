"""The per-call limits of a service's warm container on REAL Python and Node
service images and a REAL Docker daemon.

The image is built through the real build path (the shims and `prlimit` baked
in), the sandbox is created by the real `SandboxService` (the real container
body: memory, tmpfs sizes), and each call goes through the real `call` route:
the argv with `prlimit --data --fsize`, the private `TMPDIR`, the real shim
running the author's code as a throwaway uid, the cleanup after it.

What it shows, for Python and for Node:

- a memory hog gets a clean, model-readable out-of-memory error (the runner's
  answer run through the backend's own `interpret_response`), the container is
  not OOM-killed, and a neighbour call running at the same time completes;
- a file over the per-file cap fails cleanly while a neighbour completes, and
  a call that fills /tmp to ENOSPC fails cleanly, leaves a container whose
  next call can write again, and does not stop a neighbour that needs no /tmp;
- each call's `TMPDIR` is its own 0700 directory that no other call can enter,
  made before the call and gone after it - success, failure and timeout alike.

Skips cleanly when no Docker daemon is reachable or the base image is absent
and cannot be pulled. Every container and image it makes is removed at the end.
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
    SERVICE_CALL_FSIZE_BYTES,
    SERVICE_CALL_MAX_DOCUMENT_BYTES,
    SERVICE_CALL_MEMORY_FLOOR_BYTES,
    SERVICE_OUT_OF_MEMORY_MESSAGE,
    SERVICE_RUNTIME_VERSION,
    SERVICE_TMP_TMPFS_BYTES,
    service_call_memory_bytes,
    service_max_concurrent_calls_allowed,
)
from backend.environments import service_dispatch as sd
from backend.environments.image import image_hash
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.images import build_image
from backend.sandbox_runner.sandboxes import SandboxService
from backend.sandbox_runner.schemas import BuildImageRequest, CallRequest, CreateSandboxRequest
from backend.services.mcp_credentials import ServiceIdentity
from backend.services.service_containers import ServiceCallInfo, ServiceToolSpec

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon service call tests run on Linux", allow_module_level=True)

MIB = 1024 * 1024
CALLS = service_max_concurrent_calls_allowed()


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
import os, time
from collhive import tool

@tool
def hog(context, mb: int):
    """Hold memory, touching every page."""
    blocks = []
    for _ in range(mb):
        blocks.append(bytes([1]) * (1024 * 1024))
    return len(blocks)

@tool
def hold(context, mb: int, seconds: float):
    """Hold some memory and a file of its own, then give them up."""
    blocks = [bytes([2]) * (1024 * 1024) for _ in range(mb)]
    with open(os.path.join(os.environ["TMPDIR"], "mine.txt"), "w") as handle:
        handle.write("neighbour secret")
    time.sleep(seconds)
    return {"held": len(blocks)}

@tool
def write_one(context, mb: int):
    """Write ONE file of mb MiB to the temp directory."""
    with open(os.path.join(os.environ["TMPDIR"], "big.bin"), "wb") as handle:
        for _ in range(mb):
            handle.write(b"x" * (1024 * 1024))
    return mb

@tool
def fill_tmp(context, mb: int):
    """Write files of 16 MiB to the temp directory until mb MiB are there."""
    for i in range(mb // 16):
        with open(os.path.join(os.environ["TMPDIR"], f"f{i}"), "wb") as handle:
            handle.write(b"x" * (16 * 1024 * 1024))
    return mb

@tool
def tmp_info(context):
    """Where the temp directory is and whose it is."""
    tmpdir = os.environ["TMPDIR"]
    call_dir = "/tmp/call-%d" % os.getuid()
    info = os.stat(call_dir)
    return {
        "tmpdir": tmpdir,
        "home": os.environ["HOME"],
        "call_dir": call_dir,
        "mode": oct(info.st_mode & 0o7777),
        "mine": info.st_uid == os.getuid(),
        "uid": os.getuid(),
        "calls": sorted(n for n in os.listdir("/tmp") if n.startswith("call-")),
    }

@tool
def peek(context):
    """Try to read the other calls' temp directories."""
    out = {}
    for name in os.listdir("/tmp"):
        if name.startswith("call-") and name != "call-%d" % os.getuid():
            try:
                out[name] = os.listdir(os.path.join("/tmp", name))
            except PermissionError:
                out[name] = "denied"
    return out

@tool
def shm_hog(context, mb: int):
    """Hold shared anonymous memory (mmap), which RLIMIT_DATA does not count."""
    import mmap
    region = mmap.mmap(-1, mb * 1024 * 1024)
    for offset in range(0, mb * 1024 * 1024, 4096):
        region[offset] = 1
    return mb

@tool
def nap(context, seconds: float):
    """Sleep."""
    time.sleep(seconds)
    return "done"

@tool
def noop(context):
    """Do a little computation."""
    return sum(range(1000))

@tool
def fail(context):
    """Raise."""
    raise RuntimeError("boom")
'''

NODE_SOURCE = """
import fs from "node:fs";
import path from "node:path";
import { tool } from "collhive";

const T = (description, parameters, fn) => tool({ description, parameters }, fn);
const sleep = (seconds) => new Promise((r) => setTimeout(r, seconds * 1000));
const MB = { mb: { type: "integer" } };

export const hog = T("Hold memory, touching every page.", MB, async (c, { mb }) => {
  const blocks = [];
  for (let i = 0; i < mb; i++) blocks.push(Buffer.alloc(1024 * 1024, 1));
  return blocks.length;
});

export const hold = T(
  "Hold some memory and a file of its own, then give them up.",
  { mb: { type: "integer" }, seconds: { type: "number" } },
  async (c, { mb, seconds }) => {
    const blocks = [];
    for (let i = 0; i < mb; i++) blocks.push(Buffer.alloc(1024 * 1024, 2));
    fs.writeFileSync(path.join(process.env.TMPDIR, "mine.txt"), "neighbour secret");
    await sleep(seconds);
    return { held: blocks.length };
  },
);

export const writeOne = T("Write ONE file of mb MiB.", MB, async (c, { mb }) => {
  const fd = fs.openSync(path.join(process.env.TMPDIR, "big.bin"), "w");
  const block = Buffer.alloc(1024 * 1024, 120);
  for (let i = 0; i < mb; i++) fs.writeSync(fd, block);
  fs.closeSync(fd);
  return mb;
});

export const fillTmp = T("Write files of 16 MiB until mb MiB are there.", MB, async (c, { mb }) => {
  const block = Buffer.alloc(16 * 1024 * 1024, 120);
  for (let i = 0; i < Math.floor(mb / 16); i++) {
    fs.writeFileSync(path.join(process.env.TMPDIR, `f${i}`), block);
  }
  return mb;
});

export const tmpInfo = T("Where the temp directory is and whose it is.", {}, async () => {
  const tmpdir = process.env.TMPDIR;
  const callDir = `/tmp/call-${process.getuid()}`;
  const info = fs.statSync(callDir);
  return {
    tmpdir,
    home: process.env.HOME,
    call_dir: callDir,
    mode: "0o" + (info.mode & 0o7777).toString(8),
    mine: info.uid === process.getuid(),
    uid: process.getuid(),
    calls: fs.readdirSync("/tmp").filter((n) => n.startsWith("call-")).sort(),
  };
});

export const peek = T("Try to read the other calls' temp directories.", {}, async () => {
  const out = {};
  for (const name of fs.readdirSync("/tmp")) {
    if (name.startsWith("call-") && name !== `call-${process.getuid()}`) {
      try {
        out[name] = fs.readdirSync(path.join("/tmp", name));
      } catch (error) {
        out[name] = error.code === "EACCES" ? "denied" : String(error);
      }
    }
  }
  return out;
});

export const nap = T("Sleep.", { seconds: { type: "number" } }, async (c, { seconds }) => {
  await sleep(seconds);
  return "done";
});

export const noop = T("Do a little computation.", {}, async () => 499500);

export const fail = T("Throw.", {}, async () => {
  throw new Error("boom");
});
"""

CONTEXT = {"call_id": "c1", "user": {"id": "u1", "email": "a@example.com", "display_name": "A"}}
LIMITS = {
    "max_document_bytes": SERVICE_CALL_MAX_DOCUMENT_BYTES,
    "max_files": 10,
    "max_file_bytes": 16 * MIB,
    "max_files_bytes": 16 * MIB,
}


def _build_images() -> tuple[dict[str, tuple[str, str, str]], list[str]]:
    """One real service image per runtime: `{runtime: (environment_id, hash, tag)}`."""

    async def build():
        docker = aiodocker.Docker(url=resolve_docker_host())
        built: dict[str, tuple[str, str, str]] = {}
        try:
            for runtime in ("python", "node"):
                python = runtime == "python"
                environment_id = str(uuid.uuid4())
                digest = image_hash(
                    DEFAULT_ENVIRONMENT_BASE_IMAGE,
                    [],
                    python_enabled=python,
                    node_enabled=not python,
                    service_runtime_version=SERVICE_RUNTIME_VERSION,
                )
                response = await build_image(
                    docker,
                    BuildImageRequest(
                        environment_id=environment_id,
                        image_hash=digest,
                        base_image=DEFAULT_ENVIRONMENT_BASE_IMAGE,
                        packages=[],
                        python_enabled=python,
                        node_enabled=not python,
                        service_runtime_version=SERVICE_RUNTIME_VERSION,
                    ),
                )
                assert response.outcome == "succeeded", response.log_tail[-2000:]
                built[runtime] = (environment_id, digest, response.image)
        finally:
            await docker.close()
        return built

    built = asyncio.run(build())
    return built, [tag for _, _, tag in built.values()]


@pytest.fixture(scope="module")
def images():
    built, tags = _build_images()
    yield built

    async def remove():
        docker = aiodocker.Docker(url=resolve_docker_host())
        try:
            for tag in tags:
                with contextlib.suppress(DockerError):
                    await docker.images.delete(tag, force=True)
        finally:
            await docker.close()

    asyncio.run(remove())


class World:
    def __init__(self, service: SandboxService, runtime: str, image: tuple[str, str, str]):
        self.service = service
        self.runtime = runtime
        self.environment_id, self.definition_hash, _tag = image
        self.sandbox_id = ""

    async def start(self, calls: int = CALLS, memory_mib: int | None = None) -> None:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": self.environment_id,
                    "definition_hash": self.definition_hash,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    "service": {
                        "max_concurrent_calls": calls,
                        **({"memory_mib": memory_mib} if memory_mib is not None else {}),
                    },
                }
            )
        )
        self.sandbox_id = info.sandbox_id
        source = PYTHON_SOURCE if self.runtime == "python" else NODE_SOURCE
        name = "service.py" if self.runtime == "python" else "service.mjs"
        await self.service.write_file(self.sandbox_id, f"/work/{name}", source.encode())

    async def call(self, tool: str, timeout: float = 60, settle: bool = True, **args):
        """One real call; the runner's answer and its parsed document (or None)."""
        response = await self.service.call(
            self.sandbox_id,
            CallRequest.model_validate(
                {
                    "payload": {
                        "tool": tool,
                        "args": args,
                        "context": CONTEXT,
                        "limits": LIMITS,
                    },
                    "timeout_seconds": timeout,
                    "runtime": self.runtime,
                }
            ),
        )
        if settle:
            await self.service.settle()
        return response

    def interpret(self, response, *, calls: int = CALLS, memory_mib: int = 2048):
        """What the model would read, through the backend's own mapping."""
        info = ServiceCallInfo(
            service_id=uuid.uuid4(),
            display_name="Limits",
            enabled=True,
            runtime=self.runtime,
            network_allowlist=(),
            call_timeout_seconds=60,
            max_concurrent_calls=calls,
            memory_mib=memory_mib,
            idle_timeout_seconds=900,
            max_lifetime_seconds=7200,
            revision_id=uuid.uuid4(),
            source_hash="a" * 64,
            image_hash="b" * 64,
            tools={"hog": ServiceToolSpec("hog", {"type": "object"})},
        )
        identity = ServiceIdentity(user_id=uuid.uuid4(), email="a@example.com", display_name="A")
        record = sd._Record()  # noqa: SLF001
        try:
            return sd.interpret_response(response, info, identity, record), record
        except sd.ServiceCallError as exc:
            return exc, record

    async def tmp_entries(self) -> list[str]:
        listing = await self.service.exec(self.sandbox_id, ["/bin/ls", "-A", "/tmp"], 20)
        return listing.stdout.split()

    async def inspect(self) -> dict:
        docker = aiodocker.Docker(url=resolve_docker_host())
        try:
            return await (await docker.containers.get(self.sandbox_id)).show()
        finally:
            await docker.close()


@pytest_asyncio.fixture(params=["python", "node"])
async def world(request, images):
    service = SandboxService(
        DockerHandle(resolve_docker_host()),
        runtime="runc",
        max_output_bytes=256 * 1024,
        runner_id=f"test-{uuid.uuid4().hex[:8]}",
    )
    w = World(service, request.param, images[request.param])
    await w.start()
    try:
        yield w
    finally:
        with contextlib.suppress(Exception):
            await service.remove(w.sandbox_id)
        with contextlib.suppress(Exception):
            await service.aclose()


def _document(response) -> dict:
    assert response.outcome == "completed", response
    return json.loads(response.stdout.strip().splitlines()[-1])


# --- the container ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_container_has_the_memory_and_the_small_tmpfs_the_share_is_computed_from(world):
    state = await world.inspect()
    host = state["HostConfig"]
    assert host["Memory"] == host["MemorySwap"] == 2048 * MIB
    assert f"size={SERVICE_TMP_TMPFS_BYTES}" in host["Tmpfs"]["/tmp"]
    assert host["ShmSize"] == 32 * MIB
    assert service_call_memory_bytes(CALLS) >= SERVICE_CALL_MEMORY_FLOOR_BYTES


# --- memory -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_memory_hog_fails_cleanly_and_a_neighbour_in_the_same_container_completes(world):
    # The neighbour holds 60 MiB for a few seconds while the hog asks for 3 GiB (touching every
    # page: with no limit the 2 GiB container would be OOM-killed).
    neighbour = asyncio.ensure_future(
        world.call("hold", settle=False, mb=60, seconds=6, timeout=30)
    )
    await asyncio.sleep(1.5)
    hog = await world.call("hog", settle=False, mb=3000, timeout=60)
    answer = await neighbour
    await world.service.settle()

    # The hog: its own call failed, and the model reads an out-of-memory error with the limit.
    error, record = world.interpret(hog)
    share = service_call_memory_bytes(CALLS) // MIB
    assert isinstance(error, sd.ServiceCallError), (hog.stdout[-300:], hog.stderr[-500:])
    assert str(error) == SERVICE_OUT_OF_MEMORY_MESSAGE.format(limit=share)
    assert record.admin["crash"]["out_of_memory"] is True

    # The neighbour: untouched.
    assert _document(answer) == {"ok": True, "result": {"held": 60}, "logs": []}

    # The container itself was never OOM-killed, and still takes calls.
    state = await world.inspect()
    assert state["State"]["Running"] is True and state["State"]["OOMKilled"] is False
    assert _document(await world.call("noop"))["result"] == 499500


@pytest.mark.asyncio
async def test_a_call_inside_its_share_can_hold_most_of_it(world):
    """The limit is the share, not something much lower: a call may use well over half of it."""
    held = service_call_memory_bytes(CALLS) // MIB // 2
    assert _document(await world.call("hog", mb=held))["result"] == held


@pytest.mark.asyncio
async def test_a_call_killed_by_the_container_oom_killer_is_told_it_ran_out_of_memory(world):
    """Shared anonymous memory (mmap) bypasses RLIMIT_DATA: the cgroup OOM killer SIGKILLs the
    call. No document, exit 137; the model gets the same out-of-memory message, and a neighbour
    and the container survive."""
    if world.runtime != "python":
        pytest.skip("shared anonymous memory is provoked from Python")
    neighbour = asyncio.ensure_future(
        world.call("hold", settle=False, mb=30, seconds=8, timeout=30)
    )
    await asyncio.sleep(1.5)
    hog = await world.call("shm_hog", settle=False, mb=4000, timeout=60)
    answer = await neighbour
    await world.service.settle()
    assert hog.exit_code == 137, (hog.exit_code, hog.stdout[-200:], hog.stderr[-300:])
    error, record = world.interpret(hog)
    share = service_call_memory_bytes(CALLS) // MIB
    assert str(error) == SERVICE_OUT_OF_MEMORY_MESSAGE.format(limit=share)
    assert record.admin["crash"]["out_of_memory"] is True
    assert _document(answer)["result"] == {"held": 30}
    assert _document(await world.call("noop"))["result"] == 499500


# --- temporary files -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_has_a_private_0700_tmpdir_that_no_other_call_can_enter(world):
    holder = asyncio.ensure_future(world.call("hold", settle=False, mb=1, seconds=5, timeout=30))
    await asyncio.sleep(1.5)
    spy = _document(await world.call("peek", settle=False))
    mine = _document(await world.call("tmp_info", settle=False))["result"]
    await holder
    await world.service.settle()

    # The shim makes its own private directory inside the call's; both are the call's alone.
    assert mine["call_dir"] == f"/tmp/call-{mine['uid']}"
    assert mine["tmpdir"].startswith(mine["call_dir"] + "/") and mine["home"] == mine["tmpdir"]
    assert mine["mode"] in ("0o700", "0700")
    assert mine["mine"] is True
    # The holder's directory exists while it runs, is listed in /tmp, and is closed to the spy.
    others = spy["result"]
    assert len(others) == 1 and list(others.values()) == ["denied"]
    assert next(iter(others)) != f"call-{mine['uid']}"


@pytest.mark.asyncio
async def test_the_tmpdir_is_gone_after_a_success_a_failure_and_a_timeout(world):
    assert _document(await world.call("hold", mb=1, seconds=0.2))["result"] == {"held": 1}
    assert await world.tmp_entries() == [] or all(
        not n.startswith("call-") for n in await world.tmp_entries()
    )

    failed = await world.call("fail")
    assert failed.outcome == "completed" and _document(failed)["ok"] is False
    assert not [n for n in await world.tmp_entries() if n.startswith("call-")]

    timed_out = await world.call("hold", mb=1, seconds=30, timeout=3)
    assert timed_out.outcome == "timeout"
    assert not [n for n in await world.tmp_entries() if n.startswith("call-")]


@pytest.mark.asyncio
async def test_a_file_over_the_per_file_cap_fails_cleanly_and_a_neighbour_completes(world):
    neighbour = asyncio.ensure_future(world.call("nap", settle=False, seconds=4, timeout=30))
    await asyncio.sleep(1)
    over = await world.call("write_one", settle=False, mb=SERVICE_CALL_FSIZE_BYTES // MIB + 8)
    assert await neighbour is not None
    await world.service.settle()
    # The call ended (not the container) without a result: a crash the model reads as an error.
    document = None
    with contextlib.suppress(Exception):
        document = _document(over)
    assert document is None or document["ok"] is False
    error, record = world.interpret(over)
    assert isinstance(error, sd.ServiceCallError) and record.outcome == "crash"
    state = await world.inspect()
    assert state["State"]["Running"] is True
    # A file at the cap itself is fine.
    assert _document(await world.call("write_one", mb=SERVICE_CALL_FSIZE_BYTES // MIB))["ok"]


@pytest.mark.asyncio
async def test_a_call_that_fills_tmp_fails_cleanly_and_leaves_room_and_a_neighbour_unharmed(world):
    # The neighbour needs no /tmp; it runs through the whole fill.
    neighbour = asyncio.ensure_future(
        world.call("hold", settle=False, mb=40, seconds=6, timeout=30)
    )
    await asyncio.sleep(1.5)
    # Asks for twice the tmpfs: ENOSPC part-way.
    filler = await world.call("fill_tmp", settle=False, mb=2 * SERVICE_TMP_TMPFS_BYTES // MIB)
    answer = await neighbour
    await world.service.settle()

    error, record = world.interpret(filler)
    assert isinstance(error, sd.ServiceCallError) and record.outcome == "crash"
    assert _document(answer)["result"] == {"held": 40}
    state = await world.inspect()
    assert state["State"]["Running"] is True and state["State"]["OOMKilled"] is False
    # Its files went with the call: the next call has the whole of /tmp again.
    assert not [n for n in await world.tmp_entries() if n.startswith("call-")]
    assert _document(await world.call("fill_tmp", mb=SERVICE_TMP_TMPFS_BYTES // MIB - 16))["ok"]


@pytest.mark.asyncio
async def test_a_service_with_4096_mib_runs_eight_calls_at_once_each_with_its_share(world):
    """The admin raised the memory so 8 calls fit (2048 MiB carries 5): 8 calls hold 220 MiB each
    at once (1760 MiB, more than the default container could give), a 9th is told it is busy, a
    hog past a call's (4096 - 160) / 8 = 492 MiB fails cleanly, and the container is not killed."""
    await world.service.remove(world.sandbox_id)  # the default one this fixture made
    await world.start(calls=8, memory_mib=4096)
    state = await world.inspect()
    assert state["HostConfig"]["Memory"] == 4096 * MIB
    assert state["Config"]["Labels"]["collhive.service_memory_mib"] == "4096"
    share = service_call_memory_bytes(8, 4096)
    assert share == 492 * MIB

    holders = [
        asyncio.ensure_future(world.call("hold", settle=False, mb=220, seconds=8, timeout=60))
        for _ in range(8)
    ]
    await asyncio.sleep(4)
    with pytest.raises(Exception, match="busy|calls limit"):
        await world.call("noop", settle=False)
    answers = await asyncio.gather(*holders)
    await world.service.settle()
    assert [_document(a)["result"] for a in answers] == [{"held": 220}] * 8

    hog = await world.call("hog", mb=3000, timeout=90)
    error, _record = world.interpret(hog, calls=8, memory_mib=4096)
    assert str(error) == SERVICE_OUT_OF_MEMORY_MESSAGE.format(limit=492)
    state = await world.inspect()
    assert state["State"]["Running"] is True and state["State"]["OOMKilled"] is False


def test_the_floor_clears_what_the_real_images_needed():
    # Measured on these images: a 16 MiB file read and sent back needed 248 MiB (Node).
    assert SERVICE_CALL_MEMORY_FLOOR_BYTES >= 300 * MIB
