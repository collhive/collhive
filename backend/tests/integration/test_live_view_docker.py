"""The live-view channel on a REAL Docker daemon.

The real `SandboxService` over the real `DockerHandle`, from the base image: the relay is started
as a second exec under the call's own uid (a service call) or the sandbox user (an environment
command), the channel's files live in the sandbox's `/tmp` under the call's identity, the
command finds `collhive-stream`, and the call's result is untouched. Only the service's program
is a stand-in (a `/bin/sh` script that reads the payload and prints a result document), so what is
proven is the runner's channel and not any shim (those run in `test_service_stream_shims.py`,
against the same relay).

What it shows:
- a streaming service call: frames and lines before its result, the result document intact, the
  last frame and line in the response, the relay and its directory gone after the call;
- an environment command streaming through `collhive-stream`, with the sandbox's own image;
- a kept process: one relay for its life, a window per request, a line written between requests
  never shown;
- a call not allowed to stream has no `COLLHIVE_STREAM` at all, and no relay is started.

Skips cleanly when no Docker daemon is reachable or the base image is absent.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
import uuid

import aiodocker
import pytest
import pytest_asyncio
from aiodocker.exceptions import DockerError

from backend.constants import DEFAULT_ENVIRONMENT_BASE_IMAGE, STREAM_DIR_PREFIX
from backend.sandbox_runner.config import resolve_docker_host
from backend.sandbox_runner.docker_backend import DockerHandle
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import CallRequest, CreateSandboxRequest, StreamSpec

if not sys.platform.startswith("linux"):
    pytest.skip("real-daemon live view tests run on Linux", allow_module_level=True)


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


ENV_ID = f"live-view-{uuid.uuid4().hex[:10]}"
HASH = "e" * 64
KEY = "a" * 64

# A JPEG as far as framing goes (SOI, a segment, a scan, EOI), written by the stand-ins below.
JPEG_OCTAL = (
    "\\377\\330\\377\\340\\000\\020JFIF\\000\\001\\001\\000\\000\\001\\000\\001\\000\\000"
    "\\377\\332\\000\\010\\001\\001\\000\\000\\077\\000\\022\\064\\377\\000\\126\\377\\331"
)
JPEG_SH = f"printf '{JPEG_OCTAL}' > \"$TMPDIR/f.jpg\""
# The stand-in service: reads its payload, streams, prints the result document the shim would.
SERVICE = (
    "cat > /dev/null; " + JPEG_SH + "; "
    'cs="$COLLHIVE_STREAM/bin/collhive-stream"; '
    '"$cs" text "searching"; "$cs" frame "$TMPDIR/f.jpg"; sleep 0.2; '
    '"$cs" text "found it"; printf \'{"ok":true,"result":"result-%s"}\\n\' "$$"'
)
# The kept stand-in: one line in, one out; each request writes a frame, and answers at once with
# a background writer that fires AFTER the answer (between requests).
SERVER = (
    "n=0; " + JPEG_SH + "; "
    'while IFS= read -r line; do n=$((n+1)); cs="$COLLHIVE_STREAM/bin/collhive-stream"; '
    '[ -z "$COLLHIVE_STREAM" ] || { "$cs" frame "$TMPDIR/f.jpg"; "$cs" text "request $n"; '
    '( sleep 0.6; "$cs" text "written between requests" ) & }; '
    'printf \'{"ok":true,"result":{"n":%s,"channel":"%s"}}\\n\' "$n" "$COLLHIVE_STREAM"; done'
)


def spec(call_id: str, **over) -> StreamSpec:
    return StreamSpec.model_validate(
        {
            "call_id": call_id,
            "max_fps": 30,
            "max_frame_bytes": 65536,
            "kinds": ["frame", "text"],
            **over,
        }
    )


class World:
    def __init__(self, service: SandboxService) -> None:
        self.service = service
        self.sandboxes: list[str] = []
        service._run_commands["python"] = ("/bin/sh", "-c", SERVICE, "sh")  # noqa: SLF001
        service.sessions._commands["python"] = ("/bin/sh", "-c", SERVER, "sh")  # noqa: SLF001

    async def create(self, **extra) -> str:
        info = await self.service.create(
            CreateSandboxRequest.model_validate(
                {
                    "environment_id": ENV_ID,
                    "definition_hash": HASH,
                    "session_id": f"s-{uuid.uuid4().hex[:12]}",
                    "idle_ttl": 600,
                    "max_lifetime": 1200,
                    **extra,
                }
            )
        )
        self.sandboxes.append(info.sandbox_id)
        return info.sandbox_id

    async def call(self, sandbox_id: str, stream: StreamSpec | None, **extra):
        body: dict = {"payload": {"tool": "t"}, "timeout_seconds": 30, "runtime": "python"}
        if stream is not None:
            body["stream"] = stream.model_dump()
        response = await self.service.call(
            sandbox_id, CallRequest.model_validate({**body, **extra})
        )
        await self.service.settle()
        return response

    async def sh(self, sandbox_id: str, source: str, stream: StreamSpec | None = None):
        return await self.service.exec(
            sandbox_id, ["/bin/sh", "-c", source, "sh"], 30, stream=stream
        )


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
    )
    w = World(service)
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
async def test_a_streaming_service_call_sends_frames_before_its_intact_result(world):
    sandbox = await world.create(service={"max_concurrent_calls": 2})
    response = await world.call(sandbox, spec("call-1"))
    assert response.outcome == "completed", response
    # The result document is the program's own last line, untouched by the channel.
    assert json.loads(response.stdout)["ok"] is True
    stream = response.stream
    assert stream is not None and stream.channel == "ok"
    assert (stream.frames_sent, stream.texts_sent) == (1, 2)
    assert stream.last_text == "found it"
    assert base64.b64decode(stream.last_frame).startswith(b"\xff\xd8\xff")
    # The channel is gone with the call: no relay, no directory left in the sandbox's /tmp.
    left = await world.sh(sandbox, f"ls -d {STREAM_DIR_PREFIX}* 2>/dev/null | wc -l")
    assert left.stdout.strip() == "0"
    assert world.service.streams.get(sandbox, "call-1") is None


@pytest.mark.asyncio
async def test_a_service_call_that_may_not_stream_has_no_channel(world):
    sandbox = await world.create(service={"max_concurrent_calls": 2})
    world.service._run_commands["python"] = (  # noqa: SLF001
        "/bin/sh",
        "-c",
        'cat > /dev/null; printf \'{"ok":true,"result":"[%s]"}\\n\' "$COLLHIVE_STREAM"',
        "sh",
    )
    response = await world.call(sandbox, None)
    assert json.loads(response.stdout)["result"] == "[]"
    assert response.stream is None


@pytest.mark.asyncio
async def test_an_environment_command_streams_through_collhive_stream(world):
    sandbox = await world.create()
    script = (
        JPEG_SH.replace('"$TMPDIR/f.jpg"', "/tmp/f.jpg")
        + "; collhive-stream text one; collhive-stream frame /tmp/f.jpg; "
        "printf '%s\\n' \"$COLLHIVE_STREAM_MAX_FPS\"; exit 3"
    )
    response = await world.sh(sandbox, script, spec("env-1", max_fps=9))
    assert (response.outcome, response.exit_code) == ("completed", 3)
    assert response.stdout.strip() == "9"
    assert response.stream.frames_sent == 1 and response.stream.last_text == "one"
    left = await world.sh(sandbox, f"ls -d {STREAM_DIR_PREFIX}* 2>/dev/null | wc -l")
    assert left.stdout.strip() == "0" and left.stream is None


@pytest.mark.asyncio
async def test_a_kept_process_has_one_channel_and_a_window_per_request(world):
    sandbox = await world.create(service={"max_concurrent_calls": 2})
    session = {"key": KEY, "idle_seconds": 600, "max_lifetime_seconds": 3600}
    first = await world.call(sandbox, spec("req-1"), session=session)
    await asyncio.sleep(1.2)  # the stand-in's late line lands here, between the requests
    second = await world.call(sandbox, spec("req-2"), session=session)
    assert (first.session_reused, second.session_reused) == (False, True)
    one, two = json.loads(first.stdout)["result"], json.loads(second.stdout)["result"]
    assert (one["n"], two["n"]) == (1, 2) and one["channel"] == two["channel"] != ""
    # Each request's window holds that request's own frame and line; the line the process wrote
    # 0.6 s after the first answer (between requests) shows in neither.
    assert (first.stream.frames_sent, first.stream.last_text) == (1, "request 1")
    assert (second.stream.frames_sent, second.stream.last_text) == (1, "request 2")
    ended = await world.service.end_session(sandbox, KEY)
    assert ended is True
