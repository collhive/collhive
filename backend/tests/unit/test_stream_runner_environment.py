"""An environment command that streams, end to end through the runner's API over the emulated
daemon (real subprocesses): the real relay, the real `collhive-stream` command, the real stream
route. The command runs as the host user here; what Docker adds (the exec stream, a service
call's uid) is covered by the real-daemon tests and the scripted service-call tests."""

from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import STREAM_DIR_PREFIX, STREAM_SUBSCRIBERS_MAX
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.tests.fixtures.stream_channel import jpeg, jpeg_of_size
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "stream-test-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
CREATE = {
    "environment_id": ENV_ID,
    "definition_hash": HASH,
    "session_id": "conv-1",
    "idle_ttl": 900,
    "max_lifetime": 3600,
}


def leftovers(call_id: str) -> list[Path]:
    return list(Path(STREAM_DIR_PREFIX).parent.glob(f"{Path(STREAM_DIR_PREFIX).name}{call_id}-*"))


class World:
    def __init__(self, docker, service, http, root: Path) -> None:
        self.docker, self.service, self.http, self.root = docker, service, http, root

    async def create(self) -> str:
        response = await self.http.post("/sandboxes", json=CREATE)
        assert response.status_code == 201, response.text
        return response.json()["sandbox_id"]

    def spec(self, call_id: str, **over) -> dict:
        return {
            "call_id": call_id,
            "max_fps": 30,
            "max_frame_bytes": 256 * 1024,
            "kinds": ["frame", "text"],
            **over,
        }

    def exec(self, sandbox_id: str, script: str, call_id: str | None = None, timeout=20, **spec):
        body: dict = {"argv": ["sh", "-c", script], "timeout": timeout}
        if call_id is not None:
            body["stream"] = self.spec(call_id, **spec)
        return asyncio.ensure_future(self.http.post(f"/sandboxes/{sandbox_id}/exec", json=body))

    async def until_streaming(self, sandbox_id: str, call_id: str):
        for _ in range(400):
            stream = self.service.streams.get(sandbox_id, call_id)
            if stream is not None:
                return stream
            await asyncio.sleep(0.01)
        raise AssertionError("the call never started streaming")

    async def watch(self, sandbox_id: str, call_id: str, viewers: int = 1):
        """A viewer on the route; returns the task and releases the command (`go`) once every
        viewer has joined."""
        stream = await self.until_streaming(sandbox_id, call_id)
        tasks = [
            asyncio.ensure_future(self.http.get(f"/sandboxes/{sandbox_id}/calls/{call_id}/stream"))
            for _ in range(viewers)
        ]
        for _ in range(400):
            if stream.viewers >= min(viewers, STREAM_SUBSCRIBERS_MAX):
                break
            await asyncio.sleep(0.01)
        return tasks

    def go(self) -> None:
        (self.root / "go").write_text("go")


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1_760_000_000.0)
    service = SandboxService(
        EmulatedHandle(docker), runtime="runc", max_output_bytes=128 * 1024, clock=lambda: 1.76e9
    )
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        yield World(docker, service, http, root)
    await docker.close()


def parts_of(body: bytes) -> list[tuple[str, bytes]]:
    """The (content type, bytes) of each part of a multipart/x-mixed-replace body."""
    out = []
    for match in re.finditer(
        rb"--collhive-stream\r\nContent-Type: ([^\r]+)\r\nContent-Length: (\d+)\r\n\r\n", body
    ):
        start = match.end()
        out.append((match.group(1).decode(), body[start : start + int(match.group(2))]))
    return out


WAIT = "while [ ! -e go ]; do sleep 0.02; done; "


@pytest.mark.asyncio
async def test_a_command_streams_frames_and_lines_to_a_viewer_and_the_result_is_intact(
    world, tmp_path
):
    sandbox_id = await world.create()
    (world.root / "f.jpg").write_bytes(jpeg_of_size(5000))
    (world.root / "m.jpg").write_bytes(b"".join(jpeg(bytes([i]) * 40) for i in (1, 2, 3)))
    script = (
        WAIT + 'collhive-stream text "opening"; collhive-stream frame f.jpg; '
        "collhive-stream frames < m.jpg; collhive-stream text done; "
        "echo RESULT; echo err >&2; exit 4"
    )
    call = world.exec(sandbox_id, script, "call-1")
    (viewer,) = await world.watch(sandbox_id, "call-1")
    world.go()
    response = await call
    body = response.json()
    # The command's own output and exit code are untouched by the channel.
    assert (body["outcome"], body["exit_code"], body["stdout"], body["stderr"]) == (
        "completed",
        4,
        "RESULT\n",
        "err\n",
    )
    stream = body["stream"]
    assert stream["channel"] == "ok"
    assert (stream["frames_sent"], stream["texts_sent"], stream["frames_dropped"]) == (4, 2, 0)
    assert stream["last_text"] == "done"
    assert stream["last_frame"] is not None and stream["bytes"] > 5000
    # The viewer saw them in order, then the end of the call.
    seen = await viewer
    assert seen.headers["content-type"].startswith("multipart/x-mixed-replace; boundary=")
    kinds = [kind for kind, _ in parts_of(seen.content)]
    assert kinds.count("image/jpeg") == 4 and kinds.count("text/plain; charset=utf-8") == 2
    assert seen.content.rstrip().endswith(b"--collhive-stream--")
    # Gone with the call: the relay's directory, and the route.
    assert not leftovers("call-1")
    gone = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-1/stream")
    assert gone.status_code == 410 and gone.json()["detail"]["code"] == "stream_ended"


@pytest.mark.asyncio
async def test_a_command_not_allowed_to_stream_has_no_channel_at_all(world):
    sandbox_id = await world.create()
    response = await world.exec(
        sandbox_id, 'echo "[$COLLHIVE_STREAM]"; command -v collhive-stream || echo none'
    )
    body = response.json() if hasattr(response, "json") else (await response).json()
    assert body["stdout"].splitlines()[0] == "[]"
    assert body["stdout"].splitlines()[-1] == "none"
    assert body["stream"] is None


@pytest.mark.asyncio
async def test_a_streaming_command_sees_its_limits_in_its_environment(world):
    sandbox_id = await world.create()
    call = world.exec(
        sandbox_id,
        'echo "$COLLHIVE_STREAM_MAX_FPS $COLLHIVE_STREAM_MAX_FRAME_BYTES $COLLHIVE_STREAM_KINDS"',
        "call-2",
        max_fps=7,
        max_frame_bytes=65536,
        kinds=["text"],
    )
    body = (await call).json()
    assert body["stdout"].strip() == "7 65536 text"
    assert body["stream"]["channel"] == "ok"


@pytest.mark.asyncio
async def test_frames_over_the_rate_the_size_or_the_kinds_are_dropped_by_the_runner(world):
    sandbox_id = await world.create()
    (world.root / "f.jpg").write_bytes(jpeg_of_size(20_000))
    # Ten frames in a burst at 2 a second: the second's burst passes, the rest is dropped.
    script = "for i in 1 2 3 4 5 6 7 8 9 10; do collhive-stream frame f.jpg; done"
    body = (await world.exec(sandbox_id, script, "call-3", max_fps=2)).json()
    assert body["stream"]["frames_sent"] + body["stream"]["frames_dropped"] == 10
    assert body["stream"]["frames_sent"] <= 3
    # A channel that ignores the client's checks (a tool writing records itself) is held to the
    # same limits: the runner re-checks what it reads.
    forged = (
        "d=$COLLHIVE_STREAM; n=$(wc -c < f.jpg); "
        '{ printf "F %s 0\\n" "$n"; cat f.jpg; } > "$d/spool/forged"; echo forged > "$d/bell"'
    )
    body = (await world.exec(sandbox_id, forged, "call-4", max_frame_bytes=16384)).json()
    assert (body["stream"]["frames_sent"], body["stream"]["frames_dropped"]) == (0, 1)


@pytest.mark.asyncio
async def test_a_channel_that_breaks_the_format_ends_the_stream_and_not_the_command(world):
    sandbox_id = await world.create()
    script = (
        'd=$COLLHIVE_STREAM; echo "not a record" > "$d/spool/bad"; '
        'echo bad > "$d/bell"; sleep 0.3; echo ok'
    )
    body = (await world.exec(sandbox_id, script, "call-5")).json()
    assert (body["outcome"], body["stdout"]) == ("completed", "ok\n")
    assert body["stream"]["channel"] == "broken"


@pytest.mark.asyncio
async def test_a_command_stopped_by_its_timeout_still_reports_what_it_streamed_and_leaves_nothing(
    world,
):
    sandbox_id = await world.create()
    call = world.exec(sandbox_id, "collhive-stream text begun; sleep 30", "call-6", timeout=1)
    body = (await call).json()
    assert body["outcome"] == "timeout"
    assert body["stream"]["last_text"] == "begun"
    assert not leftovers("call-6")
    assert world.service.streams.get(sandbox_id, "call-6") is None


@pytest.mark.asyncio
async def test_a_planted_directory_cannot_deny_a_command_its_channel(world):
    sandbox_id = await world.create()
    # The path has a random suffix the runner chooses and the command learns from its
    # environment, so the obvious name can be squatted without effect.
    planted = Path(f"{STREAM_DIR_PREFIX}call-7")
    planted.mkdir()
    try:
        body = (await world.exec(sandbox_id, 'echo "[$COLLHIVE_STREAM]"', "call-7")).json()
    finally:
        planted.rmdir()
    assert body["stream"]["channel"] == "ok"
    match = re.fullmatch(rf"\[{STREAM_DIR_PREFIX}call-7-[0-9a-f]{{16}}\]\n", body["stdout"])
    assert match, body["stdout"]


@pytest.mark.asyncio
async def test_two_commands_with_the_same_call_id_do_not_share_a_channel(world):
    sandbox_id = await world.create()
    first = world.exec(sandbox_id, WAIT + "echo first", "call-8")
    await world.until_streaming(sandbox_id, "call-8")
    second = (await world.exec(sandbox_id, 'echo "[$COLLHIVE_STREAM]"', "call-8")).json()
    assert second["stdout"] == "[]\n" and second["stream"]["channel"] == "unavailable"
    # While the first is in flight the id is live, not ended (a viewer would see the first).
    world.go()
    assert (await first).json()["stream"]["channel"] == "ok"
    # Over: a viewer arriving late is told 410 `stream_ended`, not 404.
    late = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-8/stream")
    assert late.status_code == 410 and late.json()["detail"]["code"] == "stream_ended"


@pytest.mark.asyncio
async def test_the_route_refuses_the_unknown_the_unauthenticated_and_too_many_viewers(world):
    sandbox_id = await world.create()
    unknown = await world.http.get(f"/sandboxes/{sandbox_id}/calls/nothing/stream")
    assert unknown.status_code == 404
    anonymous = httpx.AsyncClient(
        transport=world.http._transport,
        base_url="http://sandbox-runner",  # noqa: SLF001
    )
    async with anonymous:
        refused = await anonymous.get(f"/sandboxes/{sandbox_id}/calls/call-9/stream")
    assert refused.status_code in (401, 403)
    call = world.exec(sandbox_id, WAIT + "echo done", "call-9")
    viewers = await world.watch(sandbox_id, "call-9", viewers=STREAM_SUBSCRIBERS_MAX)
    extra = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-9/stream")
    assert extra.status_code == 409 and extra.json()["detail"]["code"] == "stream_viewers_full"
    world.go()
    await call
    for response in await asyncio.gather(*viewers):
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_the_stream_spec_is_refused_when_it_is_not_valid(world):
    sandbox_id = await world.create()
    for bad in (
        world.spec("call-1", max_fps=31),
        world.spec("call-1", max_fps=0),
        world.spec("call-1", max_frame_bytes=4_000_000),
        world.spec("call-1", kinds=[]),
        world.spec("call-1", kinds=["frame", "frame"]),
        world.spec("../x"),
        {**world.spec("call-1"), "extra": 1},
    ):
        response = await world.http.post(
            f"/sandboxes/{sandbox_id}/exec", json={"argv": ["true"], "timeout": 5, "stream": bad}
        )
        assert response.status_code == 422, bad


@pytest.mark.asyncio
async def test_a_command_that_fails_unexpectedly_leaves_no_relay_or_directory(world, monkeypatch):
    sandbox_id = await world.create()
    real = world.service._exec_command  # noqa: SLF001

    async def broken(*args, **kwargs):
        # The channel is up (the relay is running, its directory made) when the command dies.
        assert kwargs["stream_env"] is not None and leftovers("call-9")
        raise RuntimeError("the runner broke")

    monkeypatch.setattr(world.service, "_exec_command", broken)
    from backend.sandbox_runner.schemas import StreamSpec

    spec = StreamSpec.model_validate(world.spec("call-9"))
    with pytest.raises(RuntimeError, match="the runner broke"):
        await world.service.exec(sandbox_id, ["sh", "-c", "true"], 10, stream=spec)
    assert not leftovers("call-9")
    assert world.service.streams.get(sandbox_id, "call-9") is None
    monkeypatch.setattr(world.service, "_exec_command", real)
