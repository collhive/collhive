"""A kept process (a session) and its live view: the channel belongs to the request in flight.

The process is started once, with its channel (one relay for its whole life); every request opens
its own window on it and closes it when the request ends, so what the process writes between
requests, or for an earlier request, is never shown as a later one's. The sessions run over the
emulated daemon with the process and the relay replaced by scripted ones."""

from __future__ import annotations

import json
import sys

import httpx
import pytest
import pytest_asyncio

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import STREAM_ENV
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.docker_backend import DockerWorkspaceBackend
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.tests.fixtures.stream_channel import jpeg
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle
from backend.tests.unit.test_process_sessions import Clock, FakeChannel
from backend.tests.unit.test_stream_hub import FakeRelay

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "stream-sessions-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
KEY = "a" * 64


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1_760_000_000.0)
    service = SandboxService(
        EmulatedHandle(docker),
        runtime="runc",
        max_output_bytes=64 * 1024,
        clock=Clock(),
        service_session_commands={"python": ("/bin/true",)},
    )
    channels: list[FakeChannel] = []
    relays: list[FakeRelay] = []
    opened: list[dict] = []
    state = {"relay_ok": True, "handler": None}

    async def open_process(
        self, argv, *, uid, max_line_bytes, data_dir=False, data_readonly=False, stream_env=None
    ):
        opened.append({"uid": uid, "stream_env": stream_env})
        channel = FakeChannel(uid, argv, len(channels))
        channel.handler = state["handler"]
        channels.append(channel)
        return channel

    async def open_stream_relay(self, *, user, directory, on_data, on_eof):
        if not state["relay_ok"]:
            raise OSError("no relay")
        relay = FakeRelay(on_data, on_eof)
        relay.user, relay.directory = user, directory
        relays.append(relay)
        return relay

    async def cleanup_uid(self, uid):
        return True

    monkeypatch.setattr(DockerWorkspaceBackend, "open_process", open_process)
    monkeypatch.setattr(DockerWorkspaceBackend, "open_stream_relay", open_stream_relay)
    monkeypatch.setattr(DockerWorkspaceBackend, "cleanup_uid", cleanup_uid)
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:
        created = await http.post(
            "/sandboxes",
            json={
                "environment_id": ENV_ID,
                "definition_hash": HASH,
                "session_id": "svc-1",
                "idle_ttl": 900,
                "max_lifetime": 7200,
                "service": {"max_concurrent_calls": 2},
            },
        )
        assert created.status_code == 201, created.text
        sandbox_id = created.json()["sandbox_id"]

        def call(stream_id: str | None, **spec):
            body = {
                "payload": {"tool": "t"},
                "timeout_seconds": 5,
                "runtime": "python",
                "session": {"key": KEY, "idle_seconds": 600, "max_lifetime_seconds": 3600},
            }
            if stream_id is not None:
                body["stream"] = {
                    "call_id": stream_id,
                    "max_fps": 30,
                    "max_frame_bytes": 65536,
                    "kinds": ["frame", "text"],
                    **spec,
                }
            return http.post(f"/sandboxes/{sandbox_id}/calls", json=body)

        yield type(
            "World",
            (),
            {
                "http": http,
                "service": service,
                "sandbox_id": sandbox_id,
                "channels": channels,
                "relays": relays,
                "opened": opened,
                "state": state,
                "call": staticmethod(call),
            },
        )
    await docker.close()


def sends(world, frames: list[tuple[bytes, int | None]], *, text: str | None = None):
    """A process handler: while a request is in flight it writes *frames* ((bytes, window) - the
    window None meaning the request's own) and a status line through the relay, if it has one."""

    async def handler(channel, request):
        if world.relays:
            relay = world.relays[-1]
            own = (request.get("stream") or {}).get("window", 0)
            for data, window in frames:
                relay.emit("F", data, own if window is None else window)
            if text is not None:
                relay.emit("T", text.encode(), own)
        return json.dumps({"ok": True, "result": "x"}).encode()

    return handler


@pytest.mark.asyncio
async def test_a_kept_process_has_one_channel_and_each_request_streams_in_its_own_window(
    world,
):
    world.state["handler"] = sends(world, [(jpeg(b"\x01"), None)], text="working")
    first = (await world.call("req-1")).json()
    # One relay for the process's life, its channel in the process's environment (as its uid).
    assert (
        len(world.relays) == 1
        and world.relays[0].user == f"{world.channels[0].uid}:{world.channels[0].uid}"
    )
    env = world.opened[0]["stream_env"]
    assert env[STREAM_ENV] == world.relays[0].directory
    assert f"-{world.channels[0].uid}-" in world.relays[0].directory
    # The document the process reads carries THIS request's limits and window (its environment
    # was fixed at its start).
    sent = world.channels[0].requests[0]["stream"]
    assert sent == {
        "max_fps": 30,
        "max_frame_bytes": 65536,
        "kinds": ["frame", "text"],
        "window": 1,
    }
    assert (first["stream"]["frames_sent"], first["stream"]["last_text"]) == (1, "working")
    assert first["session_reused"] is False

    second = (await world.call("req-2", max_fps=5)).json()
    assert second["session_reused"] is True and len(world.relays) == 1  # the same process and relay
    assert world.channels[0].requests[1]["stream"]["window"] == 2
    assert world.channels[0].requests[1]["stream"]["max_fps"] == 5
    assert second["stream"]["frames_sent"] == 1  # its own, not the first's


@pytest.mark.asyncio
async def test_what_the_process_writes_between_requests_or_for_an_old_request_is_dropped(world):
    world.state["handler"] = sends(world, [(jpeg(b"\x01"), None), (jpeg(b"\x02"), 1)])  # one stale
    await world.call("req-1")
    relay = world.relays[0]
    relay.emit("F", jpeg(b"\x09"), 1)  # between requests: no window is open
    relay.emit("T", b"idle chatter", 0)
    second = (await world.call("req-2")).json()
    # Request 2 saw its own frame only: the stale window-1 frame and the idle ones never count.
    assert second["stream"]["frames_sent"] == 1 and second["stream"]["frames_dropped"] == 0
    assert second["stream"]["last_text"] is None
    assert world.service.streams.get(world.sandbox_id, "req-2") is None  # the window closed


@pytest.mark.asyncio
async def test_a_request_without_a_spec_on_a_streaming_process_streams_nothing(world):
    world.state["handler"] = sends(world, [(jpeg(b"\x01"), None)])
    await world.call("req-1")
    plain = (await world.call(None)).json()
    assert plain["stream"] is None
    assert (
        "stream" not in world.channels[0].requests[1]
    )  # the shim is told nothing: it stays silent


@pytest.mark.asyncio
async def test_a_process_started_without_a_channel_cannot_be_given_one_later(world):
    world.state["handler"] = sends(world, [])
    await world.call(None)
    later = (await world.call("req-2")).json()
    assert world.relays == [] and world.opened[0]["stream_env"] is None
    assert later["stream"]["channel"] == "unavailable"
    assert "stream" not in world.channels[0].requests[1]


@pytest.mark.asyncio
async def test_a_relay_that_cannot_start_leaves_the_process_running_without_a_channel(world):
    world.state["handler"] = sends(world, [])
    world.state["relay_ok"] = False
    body = (await world.call("req-1")).json()
    assert body["stream"]["channel"] == "unavailable" and body["outcome"] == "completed"
    assert world.opened[0]["stream_env"] is None


@pytest.mark.asyncio
async def test_ending_the_session_lets_go_of_its_relay_and_window(world):
    world.state["handler"] = sends(world, [(jpeg(b"\x01"), None)])
    await world.call("req-1")
    ended = await world.http.delete(f"/sandboxes/{world.sandbox_id}/sessions/{KEY}")
    assert ended.status_code == 200
    assert world.relays[0].stopped
    assert world.service.streams.get(world.sandbox_id, "req-1") is None


@pytest.mark.asyncio
async def test_a_closed_channel_comes_back_for_a_later_request_at_the_same_directory(
    world, monkeypatch
):
    import backend.sandbox_runner.process_sessions as sessions

    world.state["handler"] = sends(world, [(jpeg(b"\x01"), None)])
    first = (await world.call("req-1")).json()
    assert first["stream"]["frames_sent"] == 1
    directory = world.relays[0].directory
    world.relays[0].on_data(b"not a record at all\n")  # the process floods or breaks the format
    assert world.relays[0].abandoned
    # Too soon after the channel started: this request runs without it.
    too_soon = (await world.call("req-2")).json()
    assert too_soon["stream"]["channel"] == "unavailable" and len(world.relays) == 1
    # Later (the limit is an amount of time), the next request gets a new relay at the same path.
    monkeypatch.setattr(sessions, "STREAM_RESTART_SECONDS", 0.0)
    third = (await world.call("req-3")).json()
    assert len(world.relays) == 2 and world.relays[1].directory == directory
    assert third["stream"]["channel"] == "ok" and third["stream"]["frames_sent"] == 1
    assert len(world.channels) == 1  # the same process throughout
