"""The runner's process sessions without a Docker daemon.

The framing of the channel (over a scripted stream), the session spec, the book's eviction
choice, and the manager's rules over the emulated daemon with `open_process` replaced by a
scripted channel: one process per key, one request at a time per key, a leased uid per
session, a call slot held for the session's life, eviction of the session idle longest and
never of a running one, every end handing the uid and the slot back. The real kernel
isolation and the real processes are `backend/tests/integration/test_service_sessions_docker.py`.
"""

from __future__ import annotations

import asyncio
import json
import sys

import httpx
import pytest
import pytest_asyncio
from pydantic import ValidationError

import backend.sandbox_runner.docker_backend as docker_backend
from backend.constants import SERVICE_CALL_UID_MAX, SERVICE_CALL_UID_MIN
from backend.sandbox_runner.app import create_runner_app
from backend.sandbox_runner.docker_backend import (
    ChannelOutputLimitError,
    DockerWorkspaceBackend,
    ProcessChannel,
)
from backend.sandbox_runner.process_sessions import ProcessSession, SessionBook
from backend.sandbox_runner.sandboxes import SandboxService, sandbox_image_tag
from backend.sandbox_runner.schemas import SessionSpec
from backend.tests.fixtures.subprocess_docker import EmulatedDocker, EmulatedHandle

if not sys.platform.startswith("linux"):
    pytest.skip("the emulated daemon's kill-by-marker reads /proc", allow_module_level=True)

TOKEN = "process-sessions-token"
ENV_ID = "3f0c6a7e-1b2c-4d5e-8f90-123456789abc"
HASH = "deadbeefcafe0123"
KEY_A = "a" * 64
KEY_B = "b" * 64
KEY_C = "c" * 64


# --- the channel's framing -------------------------------------------------------------------


class _Message:
    def __init__(self, stream: int, data: bytes) -> None:
        self.stream = stream
        self.data = data


class ScriptedStream:
    def __init__(self, messages: list[_Message | None]) -> None:
        self.queue: asyncio.Queue[_Message | None] = asyncio.Queue()
        for message in messages:
            self.queue.put_nowait(message)
        self.written: list[bytes] = []
        self.closed = False

    async def _init(self) -> None:
        return None

    async def read_out(self):
        return await self.queue.get()

    async def write_in(self, data: bytes) -> None:
        self.written.append(data)

    async def close(self) -> None:
        self.closed = True


class ScriptedExec:
    def __init__(self, stream: ScriptedStream) -> None:
        self._stream = stream

    def start(self, *, detach: bool = False) -> ScriptedStream:
        return self._stream


async def _channel(messages, max_line=1024) -> tuple[ProcessChannel, ScriptedStream]:
    stream = ScriptedStream(messages)
    channel = ProcessChannel(ScriptedExec(stream), max_line_bytes=max_line)
    await channel.open()
    return channel, stream


@pytest.mark.asyncio
async def test_a_frame_is_a_line_even_split_across_chunks_or_packed_into_one():
    channel, _ = await _channel(
        [_Message(1, b'{"a"'), _Message(1, b":1}\n{"), _Message(1, b'"b":2}\n'), None]
    )
    assert await channel.read_line() == b'{"a":1}'
    assert await channel.read_line() == b'{"b":2}'
    assert await channel.read_line() is None
    assert channel.closed
    await channel.close()


@pytest.mark.asyncio
async def test_stderr_never_enters_a_frame_and_is_kept_as_a_tail():
    channel, _ = await _channel([_Message(2, b"warning\n"), _Message(1, b'{"ok":1}\n'), None])
    assert await channel.read_line() == b'{"ok":1}'
    assert "warning" in channel.stderr_tail()
    await channel.close()


@pytest.mark.asyncio
async def test_a_line_over_the_bound_is_refused_not_buffered_forever():
    channel, _ = await _channel([_Message(1, b"x" * 600), _Message(1, b"y" * 600)], max_line=1000)
    with pytest.raises(ChannelOutputLimitError):
        await channel.read_line()
    await channel.close()


@pytest.mark.asyncio
async def test_a_complete_line_over_the_bound_is_refused_too():
    channel, _ = await _channel([_Message(1, b"z" * 2000 + b"\n")], max_line=1000)
    with pytest.raises(ChannelOutputLimitError):
        await channel.read_line()
    await channel.close()


@pytest.mark.asyncio
async def test_a_partial_line_at_eof_is_no_frame():
    channel, _ = await _channel([_Message(1, b'{"cut'), None])
    assert await channel.read_line() is None
    await channel.close()


@pytest.mark.asyncio
async def test_send_line_writes_the_document_and_a_newline_and_a_dead_process_refuses_it():
    channel, stream = await _channel([None])
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert channel.closed
    with pytest.raises(ConnectionError):
        await channel.send_line(b"{}")
    live, stream = await _channel([])
    await live.send_line(b'{"x":1}')
    assert b"".join(stream.written) == b'{"x":1}\n'
    await live.close()
    assert stream.closed


@pytest.mark.asyncio
async def test_a_process_flooding_short_lines_while_idle_is_cut_off_at_the_bound():
    """Complete lines under the line bound used to pile up without limit."""
    line = b"x" * 100 + b"\n"
    channel, _ = await _channel([_Message(1, line) for _ in range(500)], max_line=1000)
    for _ in range(20):
        await asyncio.sleep(0)
    assert channel.closed  # it stopped reading: the session is to be ended
    assert channel.unread_bytes <= 1000 + 1 + len(
        line
    )  # bounded by the line bound, not by the flood
    await channel.close()


@pytest.mark.asyncio
async def test_bytes_waiting_before_a_request_are_visible_as_unread():
    channel, _ = await _channel([_Message(1, b'{"a":1}\n{"INJECTED":1}\n')])
    for _ in range(5):
        await asyncio.sleep(0)
    assert await channel.read_line() == b'{"a":1}'
    assert channel.unread_bytes == len(b'{"INJECTED":1}\n')  # a line nobody asked for
    await channel.close()


# --- the spec and the book -------------------------------------------------------------------


def test_a_session_spec_takes_a_hex_key_and_idle_within_lifetime():
    SessionSpec(key=KEY_A, idle_seconds=600, max_lifetime_seconds=3600)
    for bad in (
        {"key": "short"},
        {"key": KEY_A.upper()},
        {"key": KEY_A, "idle_seconds": 10},
        {"key": KEY_A, "max_lifetime_seconds": 10},
        {"key": KEY_A, "idle_seconds": 4000, "max_lifetime_seconds": 3600},
        {"key": KEY_A, "meta": {f"k{i}": "v" for i in range(9)}},
        {"key": KEY_A, "meta": {"k": "v" * 300}},
    ):
        body = {"idle_seconds": 600, "max_lifetime_seconds": 3600, **bad}
        with pytest.raises(ValidationError):
            SessionSpec(**body)


def _session(key: str, sandbox: str = "sb", last_used: float = 0.0, users: int = 0):
    return ProcessSession(
        key=key,
        sandbox_id=sandbox,
        runtime="stdio_mcp",
        meta={},
        idle_seconds=600,
        max_lifetime_seconds=3600,
        summary={},
        created_at=0.0,
        last_used_at=last_used,
        users=users,
    )


def test_the_eviction_victim_is_the_idle_session_used_longest_ago_never_a_busy_one():
    book = SessionBook()
    old, newer, busy = _session("a", last_used=1), _session("b", last_used=5), _session("c", 0, 0)
    busy.users = 1
    for session in (old, newer, busy):
        book.add(session)
    assert book.eviction_victim("sb") is old
    book.remove(old)
    assert book.eviction_victim("sb") is newer
    newer.users = 1
    assert book.eviction_victim("sb") is None
    assert book.eviction_victim("other") is None


def test_sessions_of_two_sandboxes_with_one_key_are_two_sessions():
    book = SessionBook()
    one, two = _session("k", "sb1"), _session("k", "sb2")
    book.add(one)
    book.add(two)
    assert book.get("sb1", "k") is one and book.get("sb2", "k") is two


# --- the manager over the emulated daemon with a scripted channel ----------------------------


class FakeChannel:
    """A process that answers each request line with a document naming itself, the request
    count and what it was sent. `handler` may sleep or fail a request."""

    def __init__(self, uid: int, argv: list[str], index: int) -> None:
        self.uid = uid
        self.argv = argv
        self.index = index
        self.requests: list[dict] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.closed = False
        self.close_called = False
        self.exit = 0
        self.unread_bytes = 0
        self.handler = None
        self._line: bytes | None = None

    def stderr_tail(self) -> str:
        return ""

    async def send_line(self, data: bytes) -> None:
        if self.closed:
            raise ConnectionError("closed")
        self.requests.append(json.loads(data))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)

    async def read_line(self) -> bytes | None:
        try:
            request = self.requests[-1]
            if self.handler is not None:
                outcome = await self.handler(self, request)
                if outcome is None:
                    self.closed = True
                    return None
                if isinstance(outcome, bytes):
                    return outcome
            document = {
                "ok": True,
                "result": {"process": self.index, "uid": self.uid, "n": len(self.requests)},
            }
            return json.dumps(document).encode()
        finally:
            self.in_flight -= 1

    async def exit_code(self) -> int | None:
        return self.exit

    async def close(self) -> None:
        self.close_called = True
        self.closed = True

    def abandon(self) -> None:
        self.closed = True


class Clock:
    def __init__(self) -> None:
        self.now = 1.76e9

    def __call__(self) -> float:
        return self.now


@pytest_asyncio.fixture
async def world(tmp_path, monkeypatch):
    root = (tmp_path / "work").resolve()
    monkeypatch.setattr(docker_backend, "ENVIRONMENT_WORK_DIR", str(root))
    docker = EmulatedDocker(root, require_images=True)
    docker.images.add(sandbox_image_tag(ENV_ID, HASH), created=1_760_000_000.0)
    clock = Clock()
    service = SandboxService(
        EmulatedHandle(docker),
        runtime="runc",
        max_output_bytes=64 * 1024,
        clock=clock,
        service_session_commands={"stdio_mcp": ("/bin/true",)},
    )
    channels: list[FakeChannel] = []
    cleanups: list[int] = []
    state = {"handler": None, "open_error": None}

    async def open_process(self, argv, *, uid, max_line_bytes, data_dir=False, data_readonly=False):
        if state["open_error"] is not None:
            raise state["open_error"]
        channel = FakeChannel(uid, argv, len(channels))
        channel.handler = state["handler"]
        channels.append(channel)
        return channel

    async def cleanup_uid(self, uid):
        cleanups.append(uid)
        return True

    monkeypatch.setattr(DockerWorkspaceBackend, "open_process", open_process)
    monkeypatch.setattr(DockerWorkspaceBackend, "cleanup_uid", cleanup_uid)
    app = create_runner_app(token=TOKEN, service=service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://sandbox-runner",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as http:

        async def create(slots: int = 2, call_nproc: int | None = None) -> str:
            response = await http.post(
                "/sandboxes",
                json={
                    "environment_id": ENV_ID,
                    "definition_hash": HASH,
                    "session_id": "svc-1",
                    "idle_ttl": 900,
                    "max_lifetime": 7200,
                    "service": {
                        "max_concurrent_calls": slots,
                        **({"call_nproc": call_nproc} if call_nproc else {}),
                    },
                },
            )
            assert response.status_code == 201, response.text
            return response.json()["sandbox_id"]

        async def call(sandbox_id, key=KEY_A, *, timeout=5, idle=600, lifetime=3600, **payload):
            return await http.post(
                f"/sandboxes/{sandbox_id}/calls",
                json={
                    "payload": payload or {"tool": "t"},
                    "timeout_seconds": timeout,
                    "runtime": "stdio_mcp",
                    "session": {
                        "key": key,
                        "idle_seconds": idle,
                        "max_lifetime_seconds": lifetime,
                        "meta": {"user": "u1"},
                    },
                },
            )

        yield type(
            "World",
            (),
            {
                "http": http,
                "service": service,
                "clock": clock,
                "docker": docker,
                "channels": channels,
                "cleanups": cleanups,
                "state": state,
                "create": create,
                "call": call,
            },
        )
    await docker.close()


def _doc(response) -> dict:
    body = response.json()
    return json.loads(body["stdout"])["result"]


@pytest.mark.asyncio
async def test_one_key_one_process_reused_and_the_answer_says_whether_it_was(world):
    sandbox = await world.create()
    first = await world.call(sandbox)
    second = await world.call(sandbox)
    assert first.status_code == second.status_code == 200
    assert first.json()["session_reused"] is False and second.json()["session_reused"] is True
    assert len(world.channels) == 1
    assert _doc(first)["n"] == 1 and _doc(second)["n"] == 2
    assert world.cleanups == [world.channels[0].uid]  # the first-use cleanup only: none ended


@pytest.mark.asyncio
async def test_two_keys_two_processes_under_two_leased_uids(world):
    sandbox = await world.create()
    a = await world.call(sandbox, KEY_A)
    b = await world.call(sandbox, KEY_B)
    assert len(world.channels) == 2
    assert _doc(a)["uid"] != _doc(b)["uid"]
    assert SERVICE_CALL_UID_MIN <= _doc(a)["uid"] <= SERVICE_CALL_UID_MAX
    assert world.service.call_uids.invariant_holds()
    assert len(world.service.call_uids.in_use) == 2
    again = await world.call(sandbox, KEY_A)
    assert _doc(again)["process"] == _doc(a)["process"]


@pytest.mark.asyncio
async def test_the_same_key_on_another_sandbox_is_another_process(world):
    one, two = await world.create(), await world.create()
    await world.call(one)
    await world.call(two)
    assert len(world.channels) == 2


@pytest.mark.asyncio
async def test_the_process_is_started_as_a_call_would_be_with_the_session_command(world):
    sandbox = await world.create()
    await world.call(sandbox)
    argv = world.channels[0].argv
    assert argv[0] == "/usr/bin/prlimit" and "--nproc=64:64" in argv
    assert argv[-1] == "/bin/true"
    assert any(a.startswith("--data=") for a in argv)


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy_env", [True, False])
async def test_a_kept_process_runs_with_the_proxy_wrapper_only_when_the_sandbox_is_labelled(
    world, proxy_env
):
    from backend.constants import (
        ENVIRONMENT_LABEL_SANDBOX_NETWORK,
        ENVIRONMENT_LABEL_SERVICE_PROXY_ENV,
    )
    from backend.sandbox_runner.service_calls import _PROXY_ENV

    sandbox = await world.create()
    labels = world.docker.by_id[sandbox].config["Labels"]
    labels[ENVIRONMENT_LABEL_SANDBOX_NETWORK] = "k1"
    if proxy_env:
        labels[ENVIRONMENT_LABEL_SERVICE_PROXY_ENV] = "1"
    await world.call(sandbox)
    argv = world.channels[0].argv
    assert "/usr/bin/proxychains4" in argv
    assert (_PROXY_ENV in argv[argv.index("-c") + 1]) is proxy_env


@pytest.mark.asyncio
async def test_a_kept_process_gets_the_threads_of_its_sandbox(world):
    """A kept process runs under the same limit a per-call process would."""
    sandbox = await world.create(call_nproc=256)
    await world.call(sandbox)
    argv = world.channels[0].argv
    assert "--nproc=256:256" in argv and "--nproc=64:64" not in argv


@pytest.mark.asyncio
async def test_a_session_holds_one_call_slot_for_its_whole_life(world):
    sandbox = await world.create(slots=2)
    await world.call(sandbox, KEY_A)
    await world.call(sandbox, KEY_B)
    assert world.service.calls.in_flight(sandbox) == 2


@pytest.mark.asyncio
async def test_a_full_container_ends_the_session_idle_longest_and_starts_the_new_one(world):
    sandbox = await world.create(slots=2)
    await world.call(sandbox, KEY_A)
    world.clock.now += 10
    await world.call(sandbox, KEY_B)
    world.clock.now += 10
    await world.call(sandbox, KEY_A)  # A is now the one used last: B is idle longest
    world.clock.now += 10
    third = await world.call(sandbox, KEY_C)
    assert third.status_code == 200 and third.json()["session_reused"] is False
    assert len(world.channels) == 3
    assert world.channels[1].close_called and not world.channels[0].close_called
    # The victim's uid was cleaned a second time, on its end (the first was its first use).
    assert world.cleanups.count(world.channels[1].uid) == 2
    assert world.service.calls.in_flight(sandbox) == 2
    # B was ended: its key starts a fresh process (A, the older, is now the victim).
    again = await world.call(sandbox, KEY_B)
    assert again.json()["session_reused"] is False


@pytest.mark.asyncio
async def test_a_running_request_is_never_evicted_and_a_full_busy_container_is_busy(world):
    sandbox = await world.create(slots=2)
    gate = asyncio.Event()

    async def hold(channel, request):
        await gate.wait()

    world.state["handler"] = hold
    first = asyncio.create_task(world.call(sandbox, KEY_A))
    second = asyncio.create_task(world.call(sandbox, KEY_B))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if len(world.channels) == 2 and all(c.requests for c in world.channels):
            break
    third = await world.call(sandbox, KEY_C)
    assert third.status_code == 409 and third.json()["detail"]["code"] == "busy"
    assert not any(c.close_called for c in world.channels)
    gate.set()
    # hold returns None -> the fake reports the process closed; the requests still end.
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_requests_of_one_key_run_one_at_a_time(world):
    sandbox = await world.create()

    async def slow(channel, request):
        await asyncio.sleep(0.05)
        return b'{"ok":true,"result":1}'

    world.state["handler"] = slow
    responses = await asyncio.gather(*(world.call(sandbox) for _ in range(4)))
    assert all(r.status_code == 200 for r in responses)
    assert len(world.channels) == 1
    assert world.channels[0].max_in_flight == 1
    assert len(world.channels[0].requests) == 4


@pytest.mark.asyncio
async def test_a_request_waits_its_own_timeout_for_the_turn_then_is_busy(world):
    sandbox = await world.create()
    gate = asyncio.Event()

    async def hold(channel, request):
        await gate.wait()
        return b'{"ok":true,"result":1}'

    world.state["handler"] = hold
    first = asyncio.create_task(world.call(sandbox, timeout=5))
    await asyncio.sleep(0.05)
    waited = await world.call(sandbox, timeout=0.1)
    # Its own code: this employee's previous request is still running (not a full container).
    assert waited.status_code == 409 and waited.json()["detail"]["code"] == "session_busy"
    gate.set()
    assert (await first).status_code == 200


@pytest.mark.asyncio
async def test_a_call_timeout_kills_the_session_and_frees_its_uid_and_slot(world):
    sandbox = await world.create()

    async def never(channel, request):
        await asyncio.sleep(60)

    world.state["handler"] = never
    response = await world.call(sandbox, timeout=0.1)
    body = response.json()
    assert body["outcome"] == "timeout" and body["session_ended"] is True
    assert world.channels[0].close_called and world.cleanups[-1] == world.channels[0].uid
    assert world.service.calls.in_flight(sandbox) == 0
    assert not world.service.call_uids.in_use
    world.state["handler"] = None
    after = await world.call(sandbox)
    assert after.json()["session_reused"] is False and len(world.channels) == 2


@pytest.mark.asyncio
async def test_a_process_that_exits_mid_request_fails_that_request_and_the_next_starts_anew(world):
    sandbox = await world.create()

    async def die(channel, request):
        channel.exit = 3
        return None

    world.state["handler"] = die
    failed = (await world.call(sandbox)).json()
    assert failed["outcome"] == "completed" and failed["stdout"] == ""
    assert failed["exit_code"] == 3 and failed["session_ended"] is True
    assert not world.service.call_uids.in_use
    world.state["handler"] = None
    again = (await world.call(sandbox)).json()
    assert again["session_reused"] is False and json.loads(again["stdout"])["ok"] is True


@pytest.mark.asyncio
async def test_a_process_found_dead_between_requests_is_replaced_before_the_next_is_sent(world):
    sandbox = await world.create()
    await world.call(sandbox)
    world.channels[0].closed = True  # it died while idle
    again = await world.call(sandbox)
    assert again.json()["session_reused"] is False and len(world.channels) == 2
    assert world.channels[0].requests and len(world.channels[0].requests) == 1  # nothing sent
    assert len(world.service.call_uids.in_use) == 1


@pytest.mark.asyncio
async def test_an_idle_session_ends_after_its_window_and_is_never_reused_past_it(world):
    sandbox = await world.create()
    await world.call(sandbox, idle=60)
    world.clock.now += 61
    again = await world.call(sandbox, idle=60)
    assert again.json()["session_reused"] is False
    assert world.channels[0].close_called


@pytest.mark.asyncio
async def test_the_sweep_ends_idle_and_old_sessions_and_hands_their_uids_back(world):
    sandbox = await world.create(slots=3)
    await world.call(sandbox, KEY_A, idle=60, lifetime=3600)
    await world.call(sandbox, KEY_B, idle=300, lifetime=300)
    await world.call(sandbox, KEY_C, idle=600, lifetime=3600)
    world.clock.now += 61
    assert await world.service.sweep_sessions() == 1  # A idle
    world.clock.now += 300
    assert await world.service.sweep_sessions() == 1  # B past its lifetime (C idle 361 < 600)
    assert [c.close_called for c in world.channels] == [True, True, False]
    assert len(world.service.call_uids.in_use) == 1
    assert world.service.calls.in_flight(sandbox) == 1


@pytest.mark.asyncio
async def test_a_session_past_its_lifetime_ends_with_the_request_that_crosses_it(world):
    sandbox = await world.create()
    await world.call(sandbox, idle=60, lifetime=300)

    async def cross(channel, request):
        world.clock.now += 301
        return b'{"ok":true,"result":1}'

    world.channels[0].handler = cross
    last = (await world.call(sandbox, idle=60, lifetime=300)).json()
    assert last["session_ended"] is True and json.loads(last["stdout"])["ok"] is True
    assert not world.service.call_uids.in_use


@pytest.mark.asyncio
async def test_a_cancelled_request_ends_the_session_so_its_answer_cannot_reach_the_next(world):
    sandbox = await world.create()

    async def never(channel, request):
        await asyncio.sleep(60)

    world.state["handler"] = never
    task = asyncio.create_task(world.call(sandbox, timeout=30))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if world.channels and world.channels[0].requests:
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await world.service.settle()
    assert world.channels[0].close_called and not world.service.call_uids.in_use
    assert world.service.calls.in_flight(sandbox) == 0


@pytest.mark.asyncio
async def test_the_session_list_shows_labels_and_times_and_an_end_removes_one(world):
    sandbox = await world.create()
    await world.call(sandbox, KEY_A)
    await world.call(sandbox, KEY_B)
    listed = (await world.http.get(f"/sandboxes/{sandbox}/sessions")).json()["sessions"]
    assert sorted(s["key"] for s in listed) == [KEY_A, KEY_B]
    assert all(s["meta"] == {"user": "u1"} and s["busy"] is False for s in listed)
    assert all(
        set(s) == {"key", "meta", "started_at", "last_used_at", "busy", "requests"} for s in listed
    )
    ended = await world.http.delete(f"/sandboxes/{sandbox}/sessions/{KEY_A}")
    assert ended.json() == {"ended": 1}
    assert (await world.http.delete(f"/sandboxes/{sandbox}/sessions/{KEY_A}")).json() == {
        "ended": 0
    }
    assert [
        s["key"]
        for s in (await world.http.get(f"/sandboxes/{sandbox}/sessions")).json()["sessions"]
    ] == [KEY_B]
    assert world.channels[0].close_called and not world.channels[1].close_called


@pytest.mark.asyncio
async def test_ending_a_busy_session_waits_for_its_request(world):
    sandbox = await world.create()
    gate = asyncio.Event()

    async def hold(channel, request):
        await gate.wait()
        return b'{"ok":true,"result":1}'

    world.state["handler"] = hold
    running = asyncio.create_task(world.call(sandbox))
    await asyncio.sleep(0.05)
    assert (await world.http.delete(f"/sandboxes/{sandbox}/sessions/{KEY_A}")).json() == {
        "ended": 1
    }
    assert not world.channels[0].close_called  # never interrupted
    gate.set()
    done = (await running).json()
    assert json.loads(done["stdout"])["ok"] is True and done["session_ended"] is True
    assert world.channels[0].close_called and not world.service.call_uids.in_use


@pytest.mark.asyncio
async def test_removing_the_sandbox_hands_every_session_uid_back(world):
    sandbox = await world.create()
    await world.call(sandbox, KEY_A)
    await world.call(sandbox, KEY_B)
    assert len(world.service.call_uids.in_use) == 2
    removed = await world.http.delete(f"/sandboxes/{sandbox}")
    assert removed.json() == {"removed": True}
    assert not world.service.call_uids.in_use and world.service.call_uids.invariant_holds()
    assert world.service.sessions.book.of(sandbox) == []
    assert all(c.closed for c in world.channels)


@pytest.mark.asyncio
async def test_a_runtime_without_a_session_command_is_refused(world):
    sandbox = await world.create()
    response = await world.http.post(
        f"/sandboxes/{sandbox}/calls",
        json={
            "payload": {},
            "timeout_seconds": 5,
            "runtime": "python",
            "session": {"key": KEY_A, "idle_seconds": 600, "max_lifetime_seconds": 3600},
        },
    )
    assert (
        response.status_code == 422 and response.json()["detail"]["code"] == "session_unsupported"
    )
    assert not world.service.call_uids.in_use and world.service.calls.in_flight(sandbox) == 0


@pytest.mark.asyncio
async def test_a_failed_start_gives_the_slot_and_the_uid_back(world):
    sandbox = await world.create()
    world.state["open_error"] = RuntimeError("no process")
    with pytest.raises(RuntimeError):
        await world.call(sandbox)
    assert world.service.calls.in_flight(sandbox) == 0 and not world.service.call_uids.in_use
    world.state["open_error"] = None
    assert (await world.call(sandbox)).status_code == 200


@pytest.mark.asyncio
async def test_a_session_keeps_its_sandbox_from_idling_out_and_a_call_without_one_is_unchanged(
    world, monkeypatch
):
    sandbox = await world.create()
    await world.call(sandbox)
    assert world.service.calls.in_flight(sandbox) == 1  # busy: only max lifetime ends it
    asked = []

    async def run_call(
        self, argv, *, uid, payload, timeout, max_output, data_dir=False, data_readonly=False
    ):
        asked.append(uid)
        return docker_backend.CallRun(
            outcome="completed", exit_code=0, stdout='{"ok":true}', stderr=""
        )

    monkeypatch.setattr(DockerWorkspaceBackend, "run_call", run_call)
    plain = await world.http.post(
        f"/sandboxes/{sandbox}/calls",
        json={"payload": {}, "timeout_seconds": 5, "runtime": "stdio_mcp"},
    )
    assert plain.status_code == 200 and plain.json()["session_reused"] is None
    assert len(asked) == 1 and len(world.channels) == 1


@pytest.mark.asyncio
async def test_bytes_written_before_a_request_end_the_session_and_are_never_its_answer(world):
    sandbox = await world.create()
    await world.call(sandbox)
    world.channels[0].unread_bytes = 12  # the process wrote a line nobody asked for
    again = await world.call(sandbox)
    assert again.json()["session_reused"] is False and len(world.channels) == 2
    assert world.channels[0].close_called and len(world.channels[0].requests) == 1  # nothing sent
    assert not world.service.call_uids.in_use or len(world.service.call_uids.in_use) == 1


@pytest.mark.asyncio
async def test_bytes_after_the_answer_return_it_and_end_the_session(world):
    sandbox = await world.create()

    async def trailing(channel, request):
        channel.unread_bytes = 5  # more than the one answer line
        return b'{"ok":true,"result":"answered"}'

    world.state["handler"] = trailing
    done = (await world.call(sandbox)).json()
    assert json.loads(done["stdout"])["result"] == "answered"
    assert done["session_ended"] is True and world.channels[0].close_called
    assert not world.service.call_uids.in_use


@pytest.mark.asyncio
async def test_a_sandbox_lost_under_a_request_gives_the_sessions_uid_back(world):
    from pydantic_ai.workspaces import WorkspaceUnavailableError

    sandbox = await world.create()
    await world.call(sandbox)
    uid = world.channels[0].uid

    async def lost(channel, request):
        raise WorkspaceUnavailableError("gone")

    world.channels[0].handler = lost
    done = (await world.call(sandbox)).json()
    assert done["outcome"] == "sandbox_destroyed" and done["session_ended"] is True
    pool = world.service.call_uids
    assert uid not in pool.in_use and pool.invariant_holds() and not pool.in_use


@pytest.mark.asyncio
async def test_a_sandbox_gone_while_the_process_starts_gives_the_uid_back(world):
    from pydantic_ai.workspaces import WorkspaceUnavailableError

    sandbox = await world.create()
    world.state["open_error"] = WorkspaceUnavailableError("gone at open")
    done = (await world.call(sandbox)).json()
    assert done["outcome"] == "sandbox_destroyed"
    assert not world.service.call_uids.in_use and world.service.call_uids.invariant_holds()


@pytest.mark.asyncio
async def test_a_reused_session_follows_the_current_idle_window(world):
    sandbox = await world.create()
    await world.call(sandbox, KEY_A, idle=3600, lifetime=7200)
    world.clock.now += 120  # past a 60 s window, inside the 3600 s one it was made with
    again = await world.call(sandbox, KEY_A, idle=60, lifetime=7200)
    assert again.json()["session_reused"] is False  # the service now says 60 s
    assert world.channels[0].close_called
    session = world.service.sessions.book.get(sandbox, KEY_A)
    assert session.idle_seconds == 60


@pytest.mark.asyncio
async def test_a_reused_session_follows_the_current_lifetime_and_labels(world):
    sandbox = await world.create()
    await world.call(sandbox, KEY_A, idle=60, lifetime=3600)
    world.clock.now += 250
    kept = await world.call(sandbox, KEY_A, idle=300, lifetime=3600)
    assert kept.json()["session_reused"] is True  # idle 300 s, lifetime still 3600 s: kept
    world.clock.now += 100
    short = await world.call(sandbox, KEY_A, idle=300, lifetime=300)  # now only 300 s in all
    assert short.json()["session_reused"] is False


@pytest.mark.asyncio
async def test_the_sweep_ends_an_idle_session_with_unread_output_but_not_a_busy_one(world):
    sandbox = await world.create(slots=3)
    await world.call(sandbox, KEY_A)
    await world.call(sandbox, KEY_B)
    world.channels[0].unread_bytes = 5_000_000  # wrote while idle
    world.channels[1].unread_bytes = 7  # B too, but it will be running a request
    gate = asyncio.Event()

    async def hold(channel, request):
        await gate.wait()
        return b'{"ok":true,"result":1}'

    world.channels[1].handler = hold
    world.channels[1].unread_bytes = 0
    running = asyncio.create_task(world.call(sandbox, KEY_B))
    await asyncio.sleep(0.05)
    world.channels[1].unread_bytes = 7  # a busy session is left to its request
    assert await world.service.sweep_sessions() == 1
    assert world.channels[0].close_called and not world.channels[1].close_called
    gate.set()
    await running
