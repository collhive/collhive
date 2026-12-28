"""The backend's half of the live view that needs no database: when a call streams, the access
handle, what a call leaves behind, the multipart relay (re-framing and latest-frame semantics),
the kept process key and the answer's allowance for kept frames."""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from unittest.mock import AsyncMock

import pytest

from backend import constants
from backend.environments import dispatch, live_view
from backend.environments.context import DeliveredFile, OutputCollector
from backend.environments.context import output_collector as output_collector_ctx
from backend.sandbox_runner.schemas import ExecResponse, StreamSummary
from backend.services import live_view as relay
from backend.services import service_sessions
from backend.services.environment_sessions import DeclaredToolSpec, EnvironmentRuntime
from backend.services.errors import NotFoundError
from backend.services.service_containers import ServiceCallInfo, ServiceToolSpec

JPEG = b"\xff\xd8\xff\xe0" + b"\x11" * 40 + b"\xff\xd9"


def _info(**over) -> ServiceCallInfo:
    base = dict(
        service_id=uuid.uuid4(),
        display_name="Browser",
        enabled=True,
        runtime="python",
        network_allowlist=(),
        call_timeout_seconds=60,
        max_concurrent_calls=2,
        idle_timeout_seconds=900,
        max_lifetime_seconds=7200,
        revision_id=uuid.uuid4(),
        source_hash="s",
        image_hash="i",
        tools={"browse": ServiceToolSpec("browse", {})},
        stream_tools=frozenset({"browse"}),
        stream_kinds=("video", "text"),
        stream_max_fps=12,
        stream_max_frame_bytes=65536,
        image_runtime_version=constants.SERVICE_RUNTIME_VERSION,
    )
    base.update(over)
    return ServiceCallInfo(**base)


# --- when a call streams ---------------------------------------------------------------------


def test_a_streaming_tool_of_a_current_image_gets_a_spec_with_the_services_limits():
    spec = live_view.service_stream_spec(_info(), "browse", "abc")
    assert spec is not None
    assert (spec.call_id, spec.max_fps, spec.max_frame_bytes) == ("abc", 12, 65536)
    assert spec.kinds == ["frame", "text"]
    text_only = live_view.service_stream_spec(_info(stream_kinds=("text",)), "browse", "abc")
    assert text_only is not None and text_only.kinds == ["text"]


@pytest.mark.parametrize(
    "over",
    [
        {"stream_tools": frozenset()},  # no tool streams
        {"stream_tools": frozenset({"other"})},  # not this tool
        {"runtime": "stdio_mcp"},  # a stdio MCP server never streams
        {"image_runtime_version": 2},  # an image built before the live view
        {"image_runtime_version": None},  # no build recorded: unknown, so never
        {"stream_kinds": ()},  # nothing it may send
    ],
)
def test_a_call_that_may_not_stream_gets_no_spec(over):
    assert live_view.service_stream_spec(_info(**over), "browse", "abc") is None


def test_a_service_with_daemons_streams_only_with_the_daemon_statement():
    from backend.schemas.service_daemons import ServiceDaemonDefinition

    daemon = ServiceDaemonDefinition(name="chrome", command=["chrome"])
    unsafe = _info(daemons=(daemon,), stream_daemon_safe=False)
    safe = _info(daemons=(daemon,), stream_daemon_safe=True)
    assert live_view.service_stream_spec(unsafe, "browse", "abc") is None
    assert live_view.service_stream_spec(safe, "browse", "abc") is not None


def _env(**tool_flags) -> EnvironmentRuntime:
    tools = {
        name: DeclaredToolSpec(name, {}, ["x"], 30, live_view=flag)
        for name, flag in (tool_flags or {"shot": True, "quiet": False}).items()
    }
    return EnvironmentRuntime(
        environment_id=uuid.uuid4(),
        display_name="Blender",
        enabled=True,
        image_hash="h",
        base_image="debian",
        packages=(),
        exec_tool_enabled=True,
        internet_access=False,
        idle_timeout_seconds=900,
        max_lifetime_seconds=7200,
        max_instances=2,
        tools=tools,
        stream_max_fps=7,
        stream_max_frame_bytes=32768,
    )


def test_only_a_declared_tool_with_its_flag_on_streams_never_exec_or_a_builtin():
    env = _env()
    spec = live_view.environment_stream_spec(env, "shot", "id1")
    assert spec is not None and (spec.max_fps, spec.max_frame_bytes) == (7, 32768)
    assert spec.kinds == ["frame", "text"]
    for name in ("quiet", "exec", "read_file", "write_file", "import_attachment", "nope"):
        assert live_view.environment_stream_spec(env, name, "id1") is None


class _Client:
    def __init__(self):
        self.stream = "unset"

    async def exec(self, sandbox_id, argv, timeout, stream=None, declared=False):
        self.stream = stream
        return ExecResponse(
            outcome="completed",
            exit_code=0,
            stdout="ok",
            stderr="",
            duration_seconds=0.1,
            stream=StreamSummary(frames_sent=2, last_frame=base64.b64encode(JPEG).decode()),
        )


@pytest.mark.asyncio
async def test_the_exec_tool_and_a_helper_run_through_it_never_carry_a_spec():
    env = _env()
    client = _Client()
    live = live_view.LiveCall(live_view.environment_stream_spec(env, "exec", "x"), uuid.uuid4())
    assert live.spec is None
    await dispatch._run_call(client, env, "exec", {"command": "python helper.py"}, "sb", live)
    assert client.stream is None  # the plain call: no spec, so the runner gives no channel
    # Even a spec handed to the exec tool is not sent.
    forced = live_view.LiveCall(live_view.environment_stream_spec(env, "shot", "x"), uuid.uuid4())
    await dispatch._run_call(client, env, "exec", {"command": "ls"}, "sb", forced)
    assert client.stream is None


@pytest.mark.asyncio
async def test_a_declared_tool_with_its_flag_on_is_sent_the_spec_and_keeps_the_runners_summary():
    env = _env()
    client = _Client()
    live = live_view.LiveCall(live_view.environment_stream_spec(env, "shot", "id1"), uuid.uuid4())
    await dispatch._run_call(client, env, "shot", {}, "sb", live)
    assert client.stream is not None and client.stream.call_id == "id1"
    assert live.summary is not None and live.summary.frames_sent == 2


# --- the kept process's key ---------------------------------------------------------------------


def test_a_changed_stream_setting_is_another_process_and_a_call_without_one_keeps_its_key():
    from backend.sandbox_runner.schemas import StreamSpec
    from backend.services.mcp_credentials import ServiceIdentity

    identity = ServiceIdentity(user_id=uuid.uuid4(), email="a@b.c", display_name="A")
    common = dict(
        service_id=uuid.uuid4(),
        revision_id=uuid.uuid4(),
        network_allowlist=(),
        memory_mib=512,
        auth_fingerprint="x",
        identity=identity,
    )

    def spec(**over):
        base = dict(call_id="c", max_fps=10, max_frame_bytes=65536, kinds=["frame", "text"])
        return StreamSpec(**{**base, **over})

    plain = service_sessions.session_key(**common)
    keys = {
        plain,
        service_sessions.session_key(**common, stream=spec()),
        service_sessions.session_key(**common, stream=spec(max_fps=11)),
        service_sessions.session_key(**common, stream=spec(max_frame_bytes=32768)),
        service_sessions.session_key(**common, stream=spec(kinds=["text"])),
    }
    assert len(keys) == 5
    # The call id is per call: it never joins the key.
    assert service_sessions.session_key(**common, stream=spec()) == service_sessions.session_key(
        **common, stream=spec(call_id="another")
    )


# --- the access handle ---------------------------------------------------------------------------


def _handle(**over) -> live_view.Handle:
    base = dict(
        kind="call",
        user_id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        runner_id=uuid.uuid4(),
        sandbox_id="sb-1",
        call_id="call-1",
        expires_at=time.time() + 60,
    )
    return live_view.Handle(**{**base, **over})


def test_a_handle_round_trips_and_names_the_user_conversation_runner_sandbox_and_call():
    handle = _handle()
    assert live_view.read_handle(live_view.mint_handle(handle)) == live_view.Handle(
        **{**handle.__dict__, "expires_at": float(int(handle.expires_at))}
    )


def test_a_forged_tampered_malformed_or_expired_handle_is_refused():
    token = live_view.mint_handle(_handle())
    payload, signature = token.split(".")
    other = live_view.mint_handle(_handle()).split(".")[0]
    for bad in (
        "",
        "x",
        payload,
        f"{payload}.{signature[:-2]}AA",
        f"{other}.{signature}",  # another handle's payload under this signature
        f"{payload}x.{signature}",
        "..",
    ):
        with pytest.raises(live_view.HandleError):
            live_view.read_handle(bad)
    expired = live_view.mint_handle(_handle(expires_at=time.time() - 1))
    with pytest.raises(live_view.HandleError):
        live_view.read_handle(expired)
    # Honoured until the instant it expires.
    soon = _handle(expires_at=time.time() + 5)
    assert live_view.read_handle(live_view.mint_handle(soon), now=time.time()).call_id == "call-1"
    assert live_view.handle_expiry(60, now=1000.0) == 1000.0 + 60 + (
        constants.LIVE_VIEW_HANDLE_MARGIN_SECONDS
    )
    # A command that may first wait for daemons: that time is added.
    assert live_view.handle_expiry(60, now=1000.0, daemon_wait_seconds=600) == 1000.0 + 660 + (
        constants.LIVE_VIEW_HANDLE_MARGIN_SECONDS
    )


def test_a_handle_signed_with_another_secret_is_refused(monkeypatch):
    token = live_view.mint_handle(_handle())
    monkeypatch.setenv(constants.ENV_WEB_SESSION_SIGNING_KEY, "another-secret-entirely")
    with pytest.raises(live_view.HandleError):
        live_view.read_handle(token)


# --- what a call leaves behind -----------------------------------------------------------------


def _summary(**over) -> StreamSummary:
    base = dict(
        frames_sent=3,
        frames_dropped=1,
        texts_sent=2,
        bytes=1234,
        duration_seconds=1.23456,
        last_frame=base64.b64encode(JPEG).decode(),
        last_text="Opening the page",
    )
    return StreamSummary(**{**base, **over})


def test_the_kept_frame_is_a_named_file_and_the_trace_counts_hold_no_frame_or_caption():
    kept = live_view.kept_frame("web/browse!", _summary())
    assert kept is not None
    assert (kept.name, kept.media_type, kept.data) == (
        "live-view-web-browse.jpg",
        "image/jpeg",
        JPEG,
    )
    counts = live_view.trace_counts(_summary(), kept)
    assert counts["frames_sent"] == 3 and counts["frames_dropped"] == 1
    assert counts["kept_frame"] == {"name": kept.name, "size": kept.size}
    rendered = repr(counts)
    assert "Opening the page" not in rendered and base64.b64encode(JPEG).decode() not in rendered
    assert live_view.kept_frame("t", _summary(last_frame=None)) is None
    assert live_view.kept_frame("t", None) is None
    assert live_view.trace_counts(None, None) == {}


def test_kept_frames_have_an_allowance_of_their_own():
    collector = OutputCollector()
    frame = DeliveredFile("live-view-t.jpg", "image/jpeg", JPEG)
    before = (collector.files_left(), collector.bytes_left())
    for _ in range(constants.LIVE_VIEW_FRAME_FILES_MAX):
        assert collector.keep_live_frame(frame)
    assert not collector.keep_live_frame(frame)  # past the cap: not kept, nothing raised
    assert (collector.files_left(), collector.bytes_left()) == before
    assert len(collector.files) == constants.LIVE_VIEW_FRAME_FILES_MAX


# --- the relay: re-framing ------------------------------------------------------------------------


def _part(content_type: str, data: bytes) -> bytes:
    return relay.multipart_part(content_type, data)


END = f"--{constants.STREAM_MULTIPART_BOUNDARY}--\r\n".encode()


def test_the_reader_yields_whole_parts_from_any_split_and_the_end():
    wire = _part("image/jpeg", JPEG) + _part("text/plain; charset=utf-8", b"hello") + END
    for step in (1, 5, len(wire)):
        reader = relay.PartReader()
        got = []
        for start in range(0, len(wire), step):
            got += reader.feed(wire[start : start + step])
        assert got == [("frame", JPEG), ("text", b"hello"), None]


@pytest.mark.parametrize(
    "wire",
    [
        _part("image/jpeg", b"GIF89a-not-a-jpeg"),
        _part("application/octet-stream", b"abc"),
        b"--other\r\nContent-Type: image/jpeg\r\nContent-Length: 1\r\n\r\nx\r\n",
        b"--collhive-stream\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG + b"\r\n",
        _part("text/plain", b"x" * (constants.STREAM_TEXT_MAX_CHARS * 4 + 1)),
    ],
)
def test_a_part_that_is_not_a_jpeg_or_a_line_or_is_over_its_size_ends_the_view(wire):
    with pytest.raises(relay._PartError):  # noqa: SLF001
        relay.PartReader().feed(wire)


def test_a_status_line_is_cut_to_its_length():
    long = ("x" * (constants.STREAM_TEXT_MAX_CHARS + 50)).encode()
    (got,) = relay.PartReader().feed(_part("text/plain; charset=utf-8", long))
    assert got == ("text", long[: constants.STREAM_TEXT_MAX_CHARS])


class _FakeOpened:
    def __init__(self, chunks, content_type="multipart/x-mixed-replace"):
        self._chunks = chunks
        self.content_type = content_type
        self.closed = False

    async def chunks(self):
        for chunk in self._chunks:
            yield chunk
            await asyncio.sleep(0)

    async def aclose(self):
        self.closed = True


@pytest.mark.asyncio
async def test_a_slow_client_gets_the_latest_frame_not_a_queue():
    frames = [JPEG + bytes([i]) for i in range(40)]
    wire = [_part("image/jpeg", f) for f in frames] + [END]
    opened = _FakeOpened(wire)
    handle = _handle(expires_at=time.time() + 30)
    relay._reserve(handle.user_id)  # noqa: SLF001
    got: list[bytes] = []
    gen = relay.view_parts(opened, handle)
    await asyncio.sleep(0.2)  # the client is not reading while the call writes everything
    async for chunk in gen:
        got.append(chunk)
        await asyncio.sleep(0.01)
    body = b"".join(got)
    assert body.endswith(END)
    sent = [f for f in frames if _part("image/jpeg", f) in body]
    assert sent and sent[-1] == frames[-1]  # the latest is there ...
    assert len(sent) < len(frames)  # ... and the older ones were dropped, never queued
    assert opened.closed and relay._open_relays == 0  # noqa: SLF001


@pytest.mark.asyncio
async def test_closing_the_client_early_releases_the_runner_stream():
    async def forever():
        while True:
            yield _part("image/jpeg", JPEG)
            await asyncio.sleep(0.01)

    class Endless(_FakeOpened):
        def chunks(self):
            return forever()

    opened = Endless([])
    handle = _handle(expires_at=time.time() + 30)
    relay._reserve(handle.user_id)  # noqa: SLF001
    gen = relay.view_parts(opened, handle)
    first = await gen.__anext__()
    assert first.startswith(b"--collhive-stream")
    await gen.aclose()
    assert opened.closed and relay._open_relays == 0  # noqa: SLF001


def test_an_environment_calls_counts_get_a_trace_row_of_their_own_and_the_frame_is_kept():
    env = _env()
    spec = live_view.environment_stream_spec(env, "shot", "id1")
    live = live_view.LiveCall(spec, uuid.uuid4(), _summary())
    rows: list[tuple] = []

    class Trace:
        def write(self, event_type, payload):
            rows.append((event_type, payload))

    collector = OutputCollector()
    with output_collector_ctx(collector):
        dispatch._settle_live(env, "shot", live, Trace())
    ((event_type, payload),) = rows
    assert event_type == "environment_live_view"
    assert (payload["call_id"], payload["tool"], payload["frames_sent"]) == ("id1", "shot", 3)
    assert "Opening the page" not in repr(payload)
    assert [f.name for f in collector.files] == ["live-view-shot.jpg"]
    # Nothing counted (no summary): no row.
    rows.clear()
    dispatch._settle_live(env, "shot", live_view.LiveCall(spec, uuid.uuid4(), None), Trace())
    assert rows == []


# --- the caps and the strict handle encoding ---


def test_one_user_cannot_fill_the_process_for_the_others():
    mine, theirs = uuid.uuid4(), uuid.uuid4()
    for _ in range(constants.LIVE_VIEW_RELAYS_PER_USER_MAX):
        relay._reserve(mine)  # noqa: SLF001
    try:
        with pytest.raises(relay.ViewersFullError):
            relay._reserve(mine)  # noqa: SLF001
        relay._reserve(theirs)  # noqa: SLF001  - another user still gets one
        relay._release(theirs)  # noqa: SLF001
    finally:
        for _ in range(constants.LIVE_VIEW_RELAYS_PER_USER_MAX):
            relay._release(mine)  # noqa: SLF001
    assert relay._open_relays == 0 and relay._user_relays == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_concurrent_opens_cannot_pass_the_caps_and_a_failed_open_gives_its_slot_back(
    monkeypatch,
):
    user = uuid.uuid4()
    handle = _handle(user_id=user)
    token = live_view.mint_handle(handle)
    gate = asyncio.Event()

    async def slow_open(runner_id, sandbox_id, call_id):
        await gate.wait()
        return None  # not in flight

    monkeypatch.setattr(relay, "_open_on", slow_open)
    monkeypatch.setattr(relay, "LIVE_VIEW_OPEN_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(relay, "_owns_conversation", AsyncMock(return_value=True))
    n = constants.LIVE_VIEW_RELAYS_PER_USER_MAX
    tasks = [asyncio.ensure_future(relay.open_view(token, user)) for _ in range(n + 4)]
    await asyncio.sleep(0.05)  # every one has passed the check; the extras were refused at once
    done = [t for t in tasks if t.done()]
    assert len(done) == 4 and all(isinstance(t.exception(), relay.ViewersFullError) for t in done)
    gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(isinstance(r, Exception) for r in results)
    assert relay._open_relays == 0 and relay._user_relays == {}  # noqa: SLF001


def test_a_handle_has_exactly_one_spelling():
    token = live_view.mint_handle(_handle())
    payload, signature = token.split(".")
    assert live_view.read_handle(token)
    # Padding, a wrong alphabet and non-canonical trailing bits are all refused.
    last = signature[-1]
    tail = "A" if last != "A" else "B"
    variants = [
        f"{payload}=.{signature}",
        f"{payload}.{signature}=",
        f"{payload}.{signature}==",
        f"{payload}+.{signature}",
        f"{payload}.{signature[:-1]}{tail}",  # same MAC bytes cannot also end differently
        f"{payload} .{signature}",
    ]
    for bad in variants:
        with pytest.raises(live_view.HandleError):
            live_view.read_handle(bad)
    # A 32-byte MAC encodes to 43 characters; its last character carries two unused bits.
    assert len(signature) == 43
    loose = (
        signature[:-1]
        + "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"[
            (("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_").index(last) ^ 1)
        ]
    )
    with pytest.raises(live_view.HandleError):
        live_view.read_handle(f"{payload}.{loose}")


# --- waiting for the runner to register the stream ---


def _wait_setup(monkeypatch, *, appears_after: float | None, expires_in: float = 60):
    """A runner whose stream for the call is registered `appears_after` seconds from now."""
    user = uuid.uuid4()
    handle = _handle(user_id=user, expires_at=time.time() + expires_in)
    token = live_view.mint_handle(handle)
    started = time.monotonic()
    asked = []
    opened = _FakeOpened([END])

    async def runner_open(runner_id, sandbox_id, call_id):
        asked.append(time.monotonic() - started)
        if appears_after is not None and time.monotonic() - started >= appears_after:
            return opened
        return None

    monkeypatch.setattr(relay, "_open_on", runner_open)
    monkeypatch.setattr(relay, "_owns_conversation", AsyncMock(return_value=True))
    return user, token, opened, asked


@pytest.mark.asyncio
async def test_an_open_waits_for_a_stream_the_runner_registers_a_moment_later(monkeypatch):
    user, token, opened, asked = _wait_setup(monkeypatch, appears_after=0.3)
    got, _handle_ = await relay.open_view(token, user, wait_seconds=5, poll_seconds=0.05)
    assert got is opened
    assert len(asked) > 2 and asked[-1] >= 0.3  # it asked again until the stream was there
    relay._release(user)  # noqa: SLF001


@pytest.mark.asyncio
async def test_an_open_gives_up_at_the_bound_and_gives_its_slot_back(monkeypatch):
    user, token, _opened, asked = _wait_setup(monkeypatch, appears_after=None)
    started = time.monotonic()
    with pytest.raises(NotFoundError):
        await relay.open_view(token, user, wait_seconds=0.3, poll_seconds=0.05)
    assert 0.2 <= time.monotonic() - started < 2
    assert relay._open_relays == 0 and relay._user_relays == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_an_open_stops_waiting_when_the_handle_expires(monkeypatch):
    user, token, _opened, _asked = _wait_setup(monkeypatch, appears_after=None, expires_in=0.3)
    started = time.monotonic()
    with pytest.raises(NotFoundError):
        await relay.open_view(token, user, wait_seconds=30, poll_seconds=0.05)
    assert time.monotonic() - started < 2


@pytest.mark.asyncio
async def test_an_open_stops_at_once_when_the_client_disconnects(monkeypatch):
    user, token, _opened, asked = _wait_setup(monkeypatch, appears_after=None)
    gone = False

    async def disconnected() -> bool:
        return gone

    task = asyncio.ensure_future(
        relay.open_view(
            token, user, wait_seconds=30, poll_seconds=0.05, is_disconnected=disconnected
        )
    )
    await asyncio.sleep(0.2)
    assert not task.done()
    gone = True
    with pytest.raises(NotFoundError):
        await asyncio.wait_for(task, timeout=2)
    assert relay._open_relays == 0 and relay._user_relays == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_call_the_runner_says_is_over_stops_the_wait_at_once(monkeypatch):
    user = uuid.uuid4()
    token = live_view.mint_handle(_handle(user_id=user))
    asked = []

    async def runner_open(runner_id, sandbox_id, call_id):
        asked.append(call_id)
        raise relay.StreamEndedError

    monkeypatch.setattr(relay, "_open_on", runner_open)
    monkeypatch.setattr(relay, "_owns_conversation", AsyncMock(return_value=True))
    started = time.monotonic()
    with pytest.raises(relay.StreamEndedError):
        await relay.open_view(token, user, wait_seconds=30, poll_seconds=0.5)
    assert time.monotonic() - started < 0.4 and len(asked) == 1  # no waiting, no second ask
    assert relay._open_relays == 0 and relay._user_relays == {}  # noqa: SLF001


@pytest.mark.asyncio
async def test_a_runners_410_is_the_end_of_the_call_not_a_missing_stream(monkeypatch):
    from backend.sandbox_runner.client import SandboxGoneClientError

    class Client:
        async def open_stream(self, sandbox_id, call_id):
            raise SandboxGoneClientError("the call has ended")

    async def client_for(*_a, **_k):
        return Client()

    monkeypatch.setattr(relay.runners, "client_for_recorded", client_for)
    with pytest.raises(relay.StreamEndedError):
        await relay._open_on(None, "sb", "c")  # noqa: SLF001


@pytest.mark.asyncio
async def test_dead_views_no_longer_starve_the_next_one(monkeypatch):
    """Eight views of calls that are over each hold no slot afterwards, so a ninth, live one
    gets its slot (the per-user cap is 8)."""
    user = uuid.uuid4()
    token = live_view.mint_handle(_handle(user_id=user))
    live = _FakeOpened([END])
    state = {"over": True}

    async def runner_open(runner_id, sandbox_id, call_id):
        if state["over"]:
            raise relay.StreamEndedError
        return live

    monkeypatch.setattr(relay, "_open_on", runner_open)
    monkeypatch.setattr(relay, "_owns_conversation", AsyncMock(return_value=True))
    for _ in range(constants.LIVE_VIEW_RELAYS_PER_USER_MAX + 3):
        with pytest.raises(relay.StreamEndedError):
            await relay.open_view(token, user, wait_seconds=30)
    state["over"] = False
    got, _h = await relay.open_view(token, user)
    assert got is live
    relay._release(user)  # noqa: SLF001
