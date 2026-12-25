"""The backend's live view over the real database and services, the runner faked: when a call
carries the spec (and when it never does), what the call leaves behind (the kept frame, the trace
counts), that the model's tool result is the same with and without a stream, Try it's handle flow
and the relay endpoint's access rules."""

from __future__ import annotations

import base64
import os
import time
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend import constants
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.environments import EnvironmentBuild
from backend.db.models.governance import AgentTraceEvent
from backend.db.models.services import ServiceToolSetting
from backend.environments import live_view
from backend.environments.context import (
    OutputCollector,
    SessionOwner,
    environment_status_cb,
    output_collector,
    turn_session_owner,
)
from backend.main import create_app
from backend.sandbox_runner.schemas import StreamSummary
from backend.schemas.service_stream import ServiceStreamDefinition
from backend.schemas.tool_services import ServiceTryRequest
from backend.services import live_view as relay
from backend.services import service_try
from backend.services._conversations_persistence import create_conversation
from backend.services.errors import NotFoundError
from backend.telemetry.writer import _trace_stream_cb, drain_pending_writes
from backend.tests.fixtures.service_calls import (
    ServiceRunner,
    drive,
    make_service_world,
    ok_response,
    use_service_runner,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
JPEG = b"\xff\xd8\xff\xe0" + b"\x22" * 40 + b"\xff\xd9"
STREAM = ServiceStreamDefinition(tools=["search"], kinds=["video", "text"])


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(ASYNC_URL)
    async with engine.connect() as conn:
        await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        token = _current_test_session.set(session)
        try:
            yield session
        finally:
            _current_test_session.reset(token)
        await session.close()
        await conn.rollback()
    await engine.dispose()


@pytest.fixture(autouse=True)
def _no_admin_audit_writes():
    with (
        patch("backend.services.tool_services.write_admin_action"),
        patch("backend.services.service_try.write_admin_action"),
    ):
        yield


@pytest.fixture
def runner():
    fake = ServiceRunner()
    with use_service_runner(fake):
        yield fake


def _answer(runner: ServiceRunner, summary: StreamSummary | None):
    def handler(request):
        return ok_response(
            {"tool": request.payload["tool"], "args": request.payload["args"]}
        ).model_copy(update={"stream": summary if request.stream is not None else None})

    runner.call_handler = handler


def _summary(**over) -> StreamSummary:
    base = dict(
        frames_sent=4,
        frames_dropped=1,
        texts_sent=2,
        bytes=999,
        duration_seconds=1.5,
        last_frame=base64.b64encode(JPEG).decode(),
        last_text="Reading the page",
    )
    return StreamSummary(**{**base, **over})


async def _record_build(db, world, version: int | None) -> None:
    """The shim version the image was built with (the world's fake build records none)."""
    await db.execute(
        update(EnvironmentBuild)
        .where(EnvironmentBuild.environment_id == world.service.id)
        .values(service_runtime_version=version)
    )


async def _streaming_world(db, runner, **over):
    world = await make_service_world(db, runner, stream=STREAM, **over)
    await _record_build(db, world, constants.SERVICE_RUNTIME_VERSION)
    return world


async def _spec_of_next_call(world, db, runner) -> object:
    _answer(runner, None)
    await drive(world, db, {"q": "x"})
    return runner.requests[-1][1].stream


# --- the spec ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_streaming_tool_is_sent_the_spec_with_the_services_limits(db, runner):
    world = await _streaming_world(db, runner)
    spec = await _spec_of_next_call(world, db, runner)
    assert spec is not None
    assert uuid.UUID(spec.call_id)
    assert (spec.max_fps, spec.max_frame_bytes) == (
        constants.DEFAULT_STREAM_MAX_FPS,
        constants.DEFAULT_STREAM_MAX_FRAME_BYTES,
    )
    assert spec.kinds == ["frame", "text"]


@pytest.mark.asyncio
async def test_each_call_gets_its_own_call_id(db, runner):
    world = await _streaming_world(db, runner)
    first = await _spec_of_next_call(world, db, runner)
    second = await _spec_of_next_call(world, db, runner)
    assert first.call_id != second.call_id


@pytest.mark.asyncio
async def test_no_spec_for_a_tool_that_is_off_a_service_without_a_stream_or_an_old_image(
    db, runner
):
    plain = await make_service_world(db, runner)
    await _record_build(db, plain, constants.SERVICE_RUNTIME_VERSION)
    assert await _spec_of_next_call(plain, db, runner) is None

    old = await _streaming_world(db, runner)
    await _record_build(db, old, constants.SERVICE_STREAM_MIN_RUNTIME_VERSION - 1)
    assert await _spec_of_next_call(old, db, runner) is None

    unknown = await _streaming_world(db, runner)
    await _record_build(db, unknown, None)
    assert await _spec_of_next_call(unknown, db, runner) is None

    # The admin's switch off overrides the definition.
    off = await _streaming_world(db, runner)
    db.add(
        ServiceToolSetting(
            service_id=off.service.id, tool_name="search", enabled=True, live_view=False
        )
    )
    await db.flush()
    assert await _spec_of_next_call(off, db, runner) is None


@pytest.mark.asyncio
async def test_the_admins_switch_on_streams_a_tool_the_definition_does_not_name(db, runner):
    world = await make_service_world(db, runner)
    await _record_build(db, world, constants.SERVICE_RUNTIME_VERSION)
    db.add(
        ServiceToolSetting(
            service_id=world.service.id, tool_name="search", enabled=True, live_view=True
        )
    )
    await db.flush()
    assert await _spec_of_next_call(world, db, runner) is not None


# --- the model's result ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_model_reads_the_same_result_with_and_without_a_stream(db, runner):
    plain = await make_service_world(db, runner)
    await _record_build(db, plain, constants.SERVICE_RUNTIME_VERSION)
    _answer(runner, None)
    without = await drive(plain, db, {"q": "alpha"})

    streaming = await _streaming_world(db, runner)
    _answer(runner, _summary())
    collector = OutputCollector()
    with output_collector(collector):
        with_stream = await drive(streaming, db, {"q": "alpha"})
    assert with_stream == without
    # The frame is kept for the answer without a word of it in what the model reads.
    assert [f.name for f in collector.files] == ["live-view-search.jpg"]
    assert "live-view" not in repr(with_stream)


# --- what a call leaves behind -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_last_frame_is_kept_outside_the_files_allowance_and_counts_are_traced(db, runner):
    world = await _streaming_world(db, runner)
    _answer(runner, _summary())
    collector = OutputCollector()
    before = (collector.files_left(), collector.bytes_left())
    sent: list = []

    async def cb(event_type, sequence, actor, payload, ts=None):
        sent.append((event_type, payload))

    audit_event_id = uuid.uuid4()
    token = _trace_stream_cb.set(cb)
    try:
        with output_collector(collector):
            await drive(world, db, {"q": "x"}, audit_event_id=audit_event_id)
        await drain_pending_writes()
    finally:
        _trace_stream_cb.reset(token)
    stored = (
        await db.execute(
            select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
        )
    ).scalars()
    (row,) = [r.payload for r in stored if r.event_type == "service_call"]
    (frame,) = collector.files
    assert (frame.name, frame.media_type, frame.data) == (
        "live-view-search.jpg",
        "image/jpeg",
        JPEG,
    )
    assert (collector.files_left(), collector.bytes_left()) == before
    counts = row["live_view"]
    assert (counts["frames_sent"], counts["frames_dropped"], counts["texts_sent"]) == (4, 1, 2)
    assert counts["kept_frame"]["name"] == "live-view-search.jpg"
    dumped = repr(row)
    assert "Reading the page" not in dumped and base64.b64encode(JPEG).decode() not in dumped


@pytest.mark.asyncio
async def test_a_call_that_does_not_stream_has_no_live_counts(db, runner):
    world = await make_service_world(db, runner)
    audit_event_id = uuid.uuid4()
    await drive(world, db, {"q": "x"}, audit_event_id=audit_event_id)
    await drain_pending_writes()
    stored = (
        await db.execute(
            select(AgentTraceEvent).where(AgentTraceEvent.audit_event_id == audit_event_id)
        )
    ).scalars()
    (row,) = [r.payload for r in stored if r.event_type == "service_call"]
    assert "live_view" not in row


# --- tool_live ---


async def _with_turn(db, user_id, send):
    conversation = await create_conversation(db, user_id)
    return conversation, send


@pytest.mark.asyncio
async def test_tool_live_goes_to_the_turns_channel_with_a_handle_and_no_frame_data(db, runner):
    world = await _streaming_world(db, runner)
    conversation = await create_conversation(db, world.user.id)
    _answer(runner, _summary())
    frames: list[dict] = []

    async def send(frame):
        frames.append(frame)

    cb_token = environment_status_cb.set(send)
    owner_token = turn_session_owner.set(SessionOwner(conversation_id=conversation.id))
    try:
        await drive(world, db, {"q": "x"})
    finally:
        environment_status_cb.reset(cb_token)
        turn_session_owner.reset(owner_token)
    (frame,) = [f for f in frames if f.get("type") == "tool_live"]
    call_id = runner.requests[-1][1].stream.call_id
    assert (frame["call_id"], frame["tool"], frame["server_kind"]) == (call_id, "search", "service")
    assert frame["server_id"] == str(world.service.id)
    assert "frame" not in frame and JPEG not in repr(frame).encode()
    handle = live_view.read_handle(frame["handle"])
    assert (handle.user_id, handle.conversation_id, handle.call_id) == (
        world.user.id,
        conversation.id,
        call_id,
    )
    assert handle.runner_id is not None or handle.sandbox_id
    assert handle.expires_at > time.time()


@pytest.mark.asyncio
async def test_no_tool_live_without_a_turn_channel_but_the_spec_is_still_sent(db, runner):
    """An automation run has no frame sender: the call streams (its last frame is kept) and
    nobody is told - the runner drops frames for want of a viewer."""
    world = await _streaming_world(db, runner)
    _answer(runner, _summary())
    collector = OutputCollector()
    with output_collector(collector):
        await drive(world, db, {"q": "x"})
    assert runner.requests[-1][1].stream is not None
    assert [f.name for f in collector.files] == ["live-view-search.jpg"]


# --- Try it ---------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_try_it_mints_a_handle_before_the_run_and_the_run_uses_its_call_id(db, runner):
    world = await _streaming_world(db, runner)
    minted = await service_try.mint_live(world.admin, world.service.id)
    handle = live_view.read_handle(minted.handle)
    assert (handle.kind, handle.user_id, handle.call_id) == (
        "service",
        world.admin.id,
        minted.call_id,
    )
    assert handle.sandbox_id == str(world.service.id)
    assert minted.expires_in_seconds > world.service.call_timeout_seconds

    _answer(runner, _summary())
    answer = await service_try.try_service(
        world.admin,
        world.service.id,
        ServiceTryRequest(tool="search", arguments={"q": "x"}, live_call_id=minted.call_id),
    )
    assert runner.requests[-1][1].stream.call_id == minted.call_id
    # The last frame comes back with Try it's other files.
    (kept,) = answer.files
    assert kept.name == "live-view-search.jpg" and base64.b64decode(kept.data_base64) == JPEG


@pytest.mark.asyncio
async def test_try_it_cannot_mint_for_another_kind_of_record(db, runner):
    world = await _streaming_world(db, runner)
    with pytest.raises(NotFoundError):
        await service_try.mint_live(world.admin, uuid.uuid4())


@pytest.mark.asyncio
async def test_a_call_id_that_is_not_one_is_refused_by_the_request_schema():
    with pytest.raises(ValueError):
        ServiceTryRequest(tool="t", live_call_id="../../x")


# --- the relay ------------------------------------------------------------------------------------


class _Opened:
    content_type = "multipart/x-mixed-replace"

    def __init__(self, parts):
        self.parts = parts
        self.closed = False

    async def chunks(self):
        for part in self.parts:
            yield part

    async def aclose(self):
        self.closed = True


def _client(user, app=None):
    app = app or create_app()

    async def override():
        return make_actor(user, is_admin=None)

    app.dependency_overrides[get_current_user] = override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _token(user_id, conversation_id, **over):
    base = dict(
        kind="call",
        user_id=user_id,
        conversation_id=conversation_id,
        runner_id=None,
        sandbox_id="sb-1",
        call_id="call-1",
        expires_at=time.time() + 60,
    )
    return live_view.mint_handle(live_view.Handle(**{**base, **over}))


async def _post(user, token):
    async with _client(user) as client:
        return await client.post("/api/live-view/stream", json={"handle": token})


@pytest.mark.asyncio
async def test_the_owner_gets_the_runners_stream_as_multipart(db, runner):
    world = await _streaming_world(db, runner)
    user = await db.get(type(world.user), world.user.id)
    conversation = await create_conversation(db, user.id)
    token = _token(user.id, conversation.id)
    parts = [
        relay.multipart_part("image/jpeg", JPEG),
        f"--{constants.STREAM_MULTIPART_BOUNDARY}--\r\n".encode(),
    ]
    opened = _Opened(parts)
    with patch.object(relay, "_open_on", AsyncMock(return_value=opened)) as open_on:
        response = await _post(user, token)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("multipart/x-mixed-replace")
    assert response.headers["cache-control"] == "no-store"
    assert relay.multipart_part("image/jpeg", JPEG) in response.content
    open_on.assert_awaited_once_with(None, "sb-1", "call-1")
    assert opened.closed


@pytest.mark.asyncio
async def test_another_user_a_forged_or_expired_handle_and_a_finished_call_are_all_404(db, runner):
    world = await _streaming_world(db, runner)
    owner = world.user
    other = world.admin and await db.get(type(owner), world.admin.id)
    conversation = await create_conversation(db, owner.id)
    good = _token(owner.id, conversation.id)
    with patch.object(relay, "_open_on", AsyncMock(return_value=_Opened([]))):
        assert (await _post(other, good)).status_code == 404  # another user
        assert (await _post(owner, good[:-3] + "AAA")).status_code == 404  # forged
        assert (await _post(owner, "garbage")).status_code == 404
        expired = _token(owner.id, conversation.id, expires_at=time.time() - 5)
        assert (await _post(owner, expired)).status_code == 404
        # A conversation that is not the caller's.
        theirs = await create_conversation(db, other.id)
        assert (await _post(owner, _token(owner.id, theirs.id))).status_code == 404
    with (
        patch.object(relay, "LIVE_VIEW_OPEN_WAIT_SECONDS", 0.2),
        patch.object(relay, "_open_on", AsyncMock(return_value=None)),
    ):  # not in flight
        assert (await _post(owner, good)).status_code == 404


@pytest.mark.asyncio
async def test_a_call_that_is_over_answers_410_at_once(db, runner):
    world = await _streaming_world(db, runner)
    owner = world.user
    conversation = await create_conversation(db, owner.id)
    token = _token(owner.id, conversation.id)
    with patch.object(relay, "_open_on", AsyncMock(side_effect=relay.StreamEndedError)):
        started = time.monotonic()
        response = await _post(owner, token)
    assert response.status_code == 410
    assert response.json()["detail"]["code"] == relay.STREAM_ENDED_CODE
    assert time.monotonic() - started < 2


@pytest.mark.asyncio
async def test_the_viewer_caps_answer_429(db, runner):
    world = await _streaming_world(db, runner)
    owner = world.user
    conversation = await create_conversation(db, owner.id)
    token = _token(owner.id, conversation.id)
    # The runner's own per-call cap (its 409).
    with patch.object(relay, "_open_on", AsyncMock(side_effect=relay.ViewersFullError)):
        response = await _post(owner, token)
    assert response.status_code == 429
    assert response.json()["detail"]["code"] == relay.STREAM_FULL_CODE
    # This process's cap.
    with patch.object(relay, "_open_relays", constants.LIVE_VIEW_RELAYS_MAX):
        response = await _post(owner, token)
    assert response.status_code == 429


@pytest.mark.asyncio
async def test_try_its_handle_finds_the_call_in_the_services_live_container(db, runner):
    world = await _streaming_world(db, runner)
    admin_user = await db.get(type(world.user), world.admin.id)
    await drive(world, db, {"q": "x"})  # starts the service's container
    minted = await service_try.mint_live(world.admin, world.service.id)
    opened = _Opened([f"--{constants.STREAM_MULTIPART_BOUNDARY}--\r\n".encode()])
    seen: list[tuple] = []

    async def fake_open(runner_id, sandbox_id, call_id):
        seen.append((sandbox_id, call_id))
        return opened

    with patch.object(relay, "_open_on", fake_open):
        response = await _post(admin_user, minted.handle)
    assert response.status_code == 200
    assert seen == [(runner.sandbox_ids[0], minted.call_id)]
    # Another admin cannot use it.
    with patch.object(relay, "_open_on", fake_open):
        stranger = world.user
        assert (await _post(stranger, minted.handle)).status_code == 404
