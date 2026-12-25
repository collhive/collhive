"""A service call that may stream, through the runner's `POST /calls` with the call's uid and
Docker replaced by scripted ones (the real relay and channel are in the environment tests; the
real uid and daemon are in the real-daemon tests): what the call is given, what it reports, and
that nothing about a call that may not stream changes."""

from __future__ import annotations

import base64
import json
import re

import pytest
from pydantic_ai.workspaces import WorkspaceUnavailableError

from backend.constants import (
    STREAM_DIR_PREFIX,
    STREAM_ENV,
    STREAM_ENV_KINDS,
    STREAM_ENV_MAX_FPS,
    STREAM_ENV_MAX_FRAME_BYTES,
)
from backend.sandbox_runner.docker_backend import CallRun, DockerWorkspaceBackend
from backend.tests.fixtures.stream_channel import jpeg
from backend.tests.unit import test_sandbox_runner_service_calls as service_calls
from backend.tests.unit.test_stream_hub import FakeRelay

# The runner-with-scripted-uid fixture of the service-call tests, under the same name.
world = service_calls.world
CALL = service_calls.CALL

SPEC = {"call_id": "call-1", "max_fps": 12, "max_frame_bytes": 65536, "kinds": ["frame", "text"]}
OK = CallRun(outcome="completed", exit_code=0, stdout='{"ok":true}', stderr="")


class Seen:
    def __init__(self, monkeypatch, *, relay_ok=True, during=None, raises=None) -> None:
        self.calls: list[dict] = []
        self.relays: list[FakeRelay] = []
        self.users: list[tuple[str | None, str]] = []
        self.during = during
        self.raises = raises

        async def run_call(self_, argv, *, uid, payload, timeout, max_output, **kwargs):
            self.calls.append({"uid": uid, "payload": json.loads(payload), **kwargs})
            if self.during is not None:
                self.during(self)
            if self.raises is not None:
                raise self.raises
            return OK

        async def open_stream_relay(self_, *, user, directory, on_data, on_eof):
            if not relay_ok:
                raise OSError("no relay")
            relay = FakeRelay(on_data, on_eof)
            self.users.append((user, directory))
            self.relays.append(relay)
            return relay

        monkeypatch.setattr(DockerWorkspaceBackend, "run_call", run_call)
        monkeypatch.setattr(DockerWorkspaceBackend, "open_stream_relay", open_stream_relay)


@pytest.mark.asyncio
async def test_a_call_that_may_stream_gets_its_channel_its_limits_and_a_window(world, monkeypatch):
    def during(seen):
        seen.relays[0].emit("F", jpeg(b"\x05"), 1)
        seen.relays[0].emit("T", b"halfway", 1)
        seen.relays[0].emit("F", jpeg(b"\x06"), 0)

    seen = Seen(monkeypatch, during=during)
    sandbox_id = await world.create()
    response = await world.http.post(
        f"/sandboxes/{sandbox_id}/calls", json={**CALL, "stream": SPEC}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    (call,) = seen.calls
    uid = call["uid"]
    # The relay runs as the call's own uid, in a directory named by it.
    ((user, directory),) = seen.users
    assert user == f"{uid}:{uid}"
    assert re.fullmatch(rf"{STREAM_DIR_PREFIX}{uid}-[0-9a-f]{{16}}", directory)
    assert call["stream_env"] == {
        STREAM_ENV: directory,
        STREAM_ENV_MAX_FPS: "12",
        STREAM_ENV_MAX_FRAME_BYTES: "65536",
        STREAM_ENV_KINDS: "frame,text",
    }
    # The document the shim reads: the request's own document, plus the stream's limits/window.
    assert call["payload"] == {
        **CALL["payload"],
        "stream": {
            "max_fps": 12,
            "max_frame_bytes": 65536,
            "kinds": ["frame", "text"],
            "window": 1,
        },
    }
    # Its result is the shim's document, untouched; the stream says what it carried.
    assert (body["outcome"], body["stdout"]) == ("completed", '{"ok":true}')
    assert (body["stream"]["frames_sent"], body["stream"]["last_text"]) == (2, "halfway")
    assert base64.b64decode(body["stream"]["last_frame"]) == jpeg(b"\x06")
    # Gone with the call, and the uid is cleaned and handed back as for any call.
    assert world.service.streams.get(sandbox_id, "call-1") is None
    # Over, with no channel: a viewer that arrives late is told so (410), not "not started" (404).
    late = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-1/stream")
    assert late.status_code == 410 and late.json()["detail"]["code"] == "stream_ended"
    never = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-2/stream")
    assert never.status_code == 404
    assert world.service.call_uids.in_use == frozenset() and world.script.cleanups


@pytest.mark.asyncio
async def test_a_call_that_may_not_stream_is_exactly_what_it_was(world, monkeypatch):
    seen = Seen(monkeypatch)
    sandbox_id = await world.create()
    response = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json=CALL)
    body = response.json()
    (call,) = seen.calls
    assert "stream_env" not in call  # no COLLHIVE_STREAM in its environment, at all
    assert call["payload"] == CALL["payload"]  # no `stream` in the document
    assert seen.relays == [] and body["stream"] is None


@pytest.mark.asyncio
async def test_a_relay_that_cannot_start_runs_the_call_without_a_channel(world, monkeypatch):
    seen = Seen(monkeypatch, relay_ok=False)
    sandbox_id = await world.create()
    body = (
        await world.http.post(f"/sandboxes/{sandbox_id}/calls", json={**CALL, "stream": SPEC})
    ).json()
    (call,) = seen.calls
    assert "stream_env" not in call and "stream" not in call["payload"]
    assert body["outcome"] == "completed" and body["stream"]["channel"] == "unavailable"
    assert world.service.streams.get(sandbox_id, "call-1") is None


@pytest.mark.asyncio
async def test_a_stdio_mcp_server_never_streams(world, monkeypatch):
    seen = Seen(monkeypatch)
    sandbox_id = await world.create()
    response = await world.http.post(
        f"/sandboxes/{sandbox_id}/calls", json={**CALL, "runtime": "stdio_mcp", "stream": SPEC}
    )
    assert response.status_code == 422 and seen.calls == []


@pytest.mark.asyncio
async def test_a_sandbox_lost_during_a_streaming_call_leaves_no_stream_behind(world, monkeypatch):
    seen = Seen(monkeypatch, raises=WorkspaceUnavailableError("the sandbox is gone"))
    sandbox_id = await world.create()
    body = (
        await world.http.post(f"/sandboxes/{sandbox_id}/calls", json={**CALL, "stream": SPEC})
    ).json()
    assert body["outcome"] == "sandbox_destroyed"
    assert world.service.streams.get(sandbox_id, "call-1") is None
    assert world.service.call_uids.in_use == frozenset()
    assert seen.relays and seen.relays[0].stopped


@pytest.mark.asyncio
async def test_a_stopped_call_still_reports_what_it_streamed(world, monkeypatch):
    def during(seen):
        seen.relays[0].emit("T", b"before the stop", 1)

    seen = Seen(monkeypatch, during=during)

    async def timed_out(self_, argv, *, uid, payload, timeout, max_output, **kwargs):
        during(seen)
        assert world.service.streams.get(sandbox_id, "call-1") is not None  # in flight
        return CallRun(outcome="timeout", exit_code=None, stdout="", stderr="")

    monkeypatch.setattr(DockerWorkspaceBackend, "run_call", timed_out)
    sandbox_id = await world.create()
    body = (
        await world.http.post(f"/sandboxes/{sandbox_id}/calls", json={**CALL, "stream": SPEC})
    ).json()
    assert body["outcome"] == "timeout"
    assert body["stream"]["last_text"] == "before the stop"


def test_a_request_with_no_stream_spec_is_sent_exactly_as_it_always_was():
    from backend.sandbox_runner.client import _call_exclusions
    from backend.sandbox_runner.schemas import CallRequest

    plain = CallRequest.model_validate(CALL)
    assert "stream" in (_call_exclusions(plain) or set())
    sent = plain.model_dump(exclude=_call_exclusions(plain))
    assert (
        "stream" not in sent
    )  # a runner that predates the channel refuses a field it does not know
    streaming = CallRequest.model_validate({**CALL, "stream": SPEC})
    assert "stream" not in (_call_exclusions(streaming) or set())
    assert (
        streaming.model_dump(exclude=_call_exclusions(streaming))["stream"]["call_id"] == "call-1"
    )


@pytest.mark.asyncio
async def test_a_busy_refusal_is_not_the_calls_end_so_the_retry_with_its_id_can_be_viewed(
    world, monkeypatch
):
    """The backend resends a call the runner refused as busy with the SAME call id: until it has
    actually run, a viewer must be told "not yet" (404), never "over" (410)."""

    def during(seen):
        seen.relays[0].emit("F", jpeg(b"\x05"), 1)

    Seen(monkeypatch, during=during)
    sandbox_id = await world.create()
    service = world.service
    real = type(service)._clean_uid  # noqa: SLF001
    state = {"busy": 1}

    async def clean_uid(self_, backend, sid, summary):
        if state["busy"]:
            state["busy"] -= 1
            return None, None
        return await real(self_, backend, sid, summary)

    monkeypatch.setattr(type(service), "_clean_uid", clean_uid)
    refused = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json={**CALL, "stream": SPEC})
    assert refused.status_code == 409
    # Refused, not run: the call is not over, so a viewer waits instead of being told to stop.
    waiting = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-1/stream")
    assert waiting.status_code == 404
    # The retry with the same id runs with its channel and a frame.
    ok = await world.http.post(f"/sandboxes/{sandbox_id}/calls", json={**CALL, "stream": SPEC})
    assert ok.status_code == 200
    assert ok.json()["stream"]["channel"] == "ok" and ok.json()["stream"]["frames_sent"] == 1
    over = await world.http.get(f"/sandboxes/{sandbox_id}/calls/call-1/stream")
    assert over.status_code == 410


def test_opening_a_window_for_an_id_clears_its_ended_mark():
    from backend.sandbox_runner.stream_hub import StreamHub
    from backend.tests.unit.test_stream_hub import stream as make_call

    hub = StreamHub()
    hub.note_ended("sb", "c1")
    assert hub.was_ended("sb", "c1")
    assert hub.open("sb", make_call(call_id="c1"))
    assert "c1" not in {k[1] for k in hub._ended}  # noqa: SLF001
