# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""The bus across processes.

Two independent "web processes" in one test process: each has its OWN
``PostgresBus`` (its own dedicated LISTEN connection) and its OWN
``InProcessTurnRunner`` built on it, exactly as two copies of the backend would
be. A turn runs on A; a socket, a Stop, a pause answer, a second prompt or a
desktop on B must reach it - only through the bus. The real ``_process_turn``
runs where a test needs a real turn (Stop, pauses, the relay, a second prompt);
scripted bodies where only frames matter.

Covered: watching from B a turn on A, live and in order; Stop from B; a pause
answered on B; the second prompt refused (database-based); the sidebar dots on
B; the local relay with the desktop on B and the turn on A (and no desktop
anywhere -> pause -> announce on B -> resume); a large frame through
``bus_payloads`` (and its reaper); chunk coalescing and order; a duplicate
dropped and a sequence gap resynced; a killed LISTEN connection -> reconnect
and resync; encryption on the wire; no pooled connection held after publishing;
the real chat endpoint on B (watch, Stop) and the read API's ``active_turn``.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from backend.agents.llm import _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.api import chat as chat_module
from backend.api import relay_bus
from backend.api.chat_pauses import resume_desktop_paused_turns
from backend.api.relay_registry import RelayRegistry
from backend.bus import conv_channel, user_channel
from backend.bus.postgres import PostgresBus
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.platform import BusPayload
from backend.services.active_turns import read_live_turn
from backend.services.bus_payloads import purge_expired_bus_payloads
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.chat_queue import run_queued
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_conversation_activity import (
    QueueSocket,
    dev_auth,  # noqa: F401 - fixture
    dev_user_conversation,
)
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _patched_supervisor,
    _truncate_after,
    prompt_row,
    session_factory,
    start,
    turn_body,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.tests.integration.test_paused_turns import (
    DONE,
    DesktopSocket,
    Dispatches,
    LocalLoop,
    Loop,
    answer,
    desktop_world,
    patched,
    soft_world,
)
from backend.turns import (
    InProcessTurnRunner,
    TurnAddress,
    TurnContext,
    TurnRequest,
    set_turn_runner,
)
from backend.turns.frames import activity_frame

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


class Node:
    """One web process: its bus (its own LISTEN connection) and its runner."""

    def __init__(self, bus: PostgresBus, runner: InProcessTurnRunner) -> None:
        self.bus = bus
        self.runner = runner


@pytest_asyncio.fixture
async def nodes(session_factory):
    made: list[Node] = []
    for _ in range(2):
        bus = PostgresBus(ASYNC_URL, session_factory=session_factory)
        await bus.start()
        await bus.wait_connected()
        made.append(Node(bus, InProcessTurnRunner(8, bus=bus)))
    # The module-level helpers (`get_turn_runner()` in the engine) are process A's.
    set_turn_runner(made[0].runner)
    yield made
    for node in made:
        await node.runner.shutdown(0.2)
        await node.bus.stop()
    set_turn_runner(None)


@pytest_asyncio.fixture
async def wire(session_factory):
    """A third listener on the raw bus: what actually travels."""
    bus = PostgresBus(ASYNC_URL, session_factory=session_factory)
    await bus.start()
    await bus.wait_connected()
    captured: dict[str, list[bytes]] = {}

    async def watch(channel: str) -> list[bytes]:
        got: list[bytes] = captured.setdefault(channel, [])

        async def _record(payload: bytes) -> None:
            got.append(payload)

        await bus.subscribe(channel, _record)
        return got

    watch.bus = bus  # type: ignore[attr-defined]
    yield watch
    await bus.stop()


def scripted(frames: list[dict], gate: asyncio.Event | None = None, *, send_after=None):
    """A turn body with no engine: it sends *frames* (the first one after the
    slot), then waits for *gate*."""

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "turn-x")
        await ctx.acquire_slot(5)
        for frame in frames:
            await ctx.send(frame)
        if send_after is not None:
            await send_after(ctx)
        if gate is not None:
            await gate.wait()

    return body


def run_scripted(node: Node, user, conv, origin, body) -> None:
    node.runner.start(TurnRequest(user_id=user, conversation_id=conv, origin=origin, body=body))


async def settled(runner: InProcessTurnRunner) -> None:
    """Let the turns end and the fire-and-forget writes land. (Not ``finish``:
    its drain gathers every task of the loop, and a bus's connection task never
    ends.)"""
    await idle(runner)
    await drain_pending_writes()
    for _ in range(10):
        await asyncio.sleep(0.01)
    await drain_pending_writes()


def types(viewer: Viewer) -> list[str]:
    return [f["type"] for f in viewer.frames]


# --- watching from another process --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_socket_on_b_follows_a_turn_that_runs_on_a_live_and_in_order(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    first_sent, attached = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        chunk = _text_chunk_cb.get()
        await chunk("alpha ")
        first_sent.set()
        await attached.wait()
        await chunk("beta ")
        await asyncio.sleep(0.12)  # past the coalescing window: a separate notification
        await chunk("gamma")
        return SupervisorResult(response="alpha beta gamma", persona_name="p")

    origin, remote = Viewer(), Viewer()
    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, origin)
        await first_sent.wait()
        # (Chunks are coalesced for up to 50 ms: let the first one out before B
        # attaches, so it belongs to what B missed, not to what it follows.)
        await until(lambda: [f["content"] for f in origin.of_type("text_chunk")] == ["alpha "])
        # The socket on B attaches: B follows the conversation's channel, and the
        # database (not B's memory) says a turn runs.
        snapshot = await b.runner.watch(user.id, conv.id, remote)
        assert snapshot.status == "idle"  # B runs nothing
        live = await read_live_turn(user.id, conv.id)
        assert live is not None and live.status == "running" and live.turn_id
        attached.set()
        await settled(a.runner)
        await until(
            lambda: (
                remote.of_type("turn_state")
                and remote.of_type("turn_state")[-1]["status"] == "idle"
            )
        )

    # B saw the rest of the turn, in the order A's own socket saw it ...
    # (B attached after "alpha " had been sent. A notification that is still on its way
    # through the database when B attaches is delivered to B too, so on a loaded machine
    # B may also show "alpha ": what it must never do is miss or reorder what follows.)
    assert "".join(f["content"] for f in remote.of_type("text_chunk")) in (
        "beta gamma",
        "alpha beta gamma",
    )
    [response] = remote.of_type("response")
    assert response["content"] == "alpha beta gamma"
    live_types = [t for t in types(origin) if t in ("text_chunk", "response", "turn_state")]
    remote_types = [t for t in types(remote) if t in ("text_chunk", "response", "turn_state")]
    assert remote_types == live_types[len(live_types) - len(remote_types) :]
    # ... and the frames carried the turn id the database stored.
    assert {f["turn_id"] for f in remote.of_type("text_chunk")} == {live.turn_id}


@pytest.mark.asyncio
async def test_the_engines_chunk_frames_carry_their_offsets_in_code_points(nodes, session_factory):
    a, _b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def supervisor(**kwargs):
        chunk = _text_chunk_cb.get()
        await chunk("Hello ")
        await asyncio.sleep(0.12)  # past the coalescing window: separate frames
        await chunk("w\u00f6rld \U0001f600")
        await asyncio.sleep(0.12)
        await chunk("!")
        return SupervisorResult(response="Hello w\u00f6rld \U0001f600!", persona_name="p")

    origin = Viewer()
    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, origin)
        await settled(a.runner)
    chunks = origin.of_type("text_chunk")
    # "Hello " is 6 code points; "wörld 😀" is 7 (the emoji is ONE, not two UTF-16 units).
    assert [(c["offset"], c["content"]) for c in chunks] == [
        (0, "Hello "),
        (6, "w\u00f6rld \U0001f600"),
        (13, "!"),
    ]


@pytest.mark.asyncio
async def test_the_read_api_reports_a_turn_that_runs_on_another_process(nodes, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    gate = asyncio.Event()
    reached = asyncio.Event()

    async def supervisor(**kwargs):
        reached.set()
        await gate.wait()
        return SupervisorResult(response="ok", persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await reached.wait()
        set_turn_runner(b.runner)  # the request is served by process B
        detail = await _get_conversation_detail(user, conv.id)
        assert detail.active_turn is not None
        assert detail.active_turn.status == "running"
        assert detail.active_turn.turn_id
        live = await read_live_turn(user.id, conv.id)
        assert detail.active_turn.turn_id == live.turn_id
        assert detail.active_turn.user_message_id == live.message_id
        gate.set()
        await settled(a.runner)
        detail = await _get_conversation_detail(user, conv.id)
        assert detail.active_turn is None


# --- Stop from another process --------------------------------------------------------------


@pytest.mark.asyncio
async def test_stop_from_b_stops_the_turn_that_runs_on_a(nodes, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("The first half of ")
        await _text_chunk_cb.get()("the answer")
        wrote.set()
        await asyncio.sleep(60)

    origin, remote = Viewer(), Viewer()
    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, origin)
        await b.runner.watch(user.id, conv.id, remote)
        await wrote.wait()
        assert await b.runner.stop(TurnAddress(conv.id), requested_by=user.id) is True
        await settled(a.runner)
        await until(lambda: remote.of_type("response") != [])

    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]
    assert (msgs[1].cut_off, msgs[1].cut_off_reason) == (True, "stopped")
    # Both sockets were told: the partial text is kept as a stopped answer.
    for viewer in (origin, remote):
        [response] = viewer.of_type("response")
        assert response["content"] == "The first half of the answer"
        assert response["cut_off_reason"] == "stopped"


@pytest.mark.asyncio
async def test_stop_from_b_reaches_a_turn_queued_on_a_and_a_stop_with_nothing_running_is_false(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    other = await _make_conversation(session_factory, user.id)
    gate = asyncio.Event()

    async def supervisor(**kwargs):
        await gate.wait()
        return SupervisorResult(response="ok", persona_name="p")

    # A's process cap is 1: the second conversation's turn waits in A's queue.
    a_small = InProcessTurnRunner(1, bus=a.bus)
    set_turn_runner(a_small)
    try:
        with _patched_supervisor(supervisor):
            start(a_small, session_factory, user, conv.id, Viewer())
            await until(lambda: a_small.snapshot(user.id, conv.id).status == "running")
            start(a_small, session_factory, user, other.id, Viewer())
            await until(lambda: a_small.queued_count == 1)
            assert await b.runner.stop(TurnAddress(other.id), requested_by=user.id) is True
            await until(lambda: a_small.queued_count == 0)
            gate.set()
            await idle(a_small)
        # Nothing runs for it any more: the answer is immediate and false.
        started = asyncio.get_running_loop().time()
        assert await b.runner.stop(TurnAddress(conv.id), requested_by=user.id) is False
        assert asyncio.get_running_loop().time() - started < 1.0
    finally:
        await a_small.shutdown(0.2)


# --- pauses ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_pause_answered_on_b_resumes_and_both_sockets_get_the_answer(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await soft_world(session_factory)
    origin, remote, answering = Viewer(), Viewer(), Viewer()
    loop, dispatches = Loop(calls=3), Dispatches()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        await b.runner.watch(user.id, conv.id, remote)
        start(a.runner, session_factory, user, conv.id, origin)
        await until(lambda: origin.of_type("tool_limit_prompt") != [])
        # The question reaches B's socket over the bus as well.
        await until(lambda: remote.of_type("tool_limit_prompt") != [])
        question = origin.of_type("tool_limit_prompt")[0]
        await idle(a.runner)
        assert await answer(
            b.runner, session_factory, user, question["request_id"], True, answering
        )
        await until(lambda: remote.of_type("response") != [])
        await idle(b.runner)
    # The resumed attempt ran on B; A's socket (watching since the pause) saw it.
    assert remote.of_type("response")[0]["content"] == DONE
    await until(lambda: origin.of_type("response") != [])
    assert origin.of_type("response")[0]["content"] == DONE
    # The first answer won: a second one finds nothing to answer.
    assert not await answer(a.runner, session_factory, user, question["request_id"], True, Viewer())


# --- the second prompt ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_second_prompt_on_b_is_refused_while_a_runs_the_conversations_turn(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    gate, reached = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        reached.set()
        await gate.wait()
        return SupervisorResult(response="ok", persona_name="p")

    second = Viewer()
    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await reached.wait()
        # B's runner knows nothing of A's turn: the refusal is the database's.
        start(
            b.runner,
            session_factory,
            user,
            conv.id,
            second,
            {"message": "again", "conversation_id": str(conv.id)},
        )
        await until(lambda: second.of_type("error") != [])
        assert second.of_type("error")[0]["code"] == "turn_in_progress"
        gate.set()
        await settled(a.runner)
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]  # the refused prompt left nothing
    # Once A's turn is over, the conversation takes the next prompt on B.
    with _patched_supervisor(supervisor):
        start(
            b.runner,
            session_factory,
            user,
            conv.id,
            second,
            {"message": "again", "conversation_id": str(conv.id)},
        )
        await idle(b.runner)
    assert len(await _fetch_messages(session_factory, conv.id)) == 4


# --- the user channel -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sidebar_dots_of_a_turn_on_a_reach_the_users_socket_on_b_only(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    stranger = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    on_b, on_a, strangers = Viewer(), Viewer(), Viewer()
    await b.runner.subscribe_user(user.id, on_b)
    await a.runner.subscribe_user(user.id, on_a)
    await b.runner.subscribe_user(stranger.id, strangers)

    async def supervisor(**kwargs):
        return SupervisorResult(response="done", persona_name="p")

    def dots(viewer: Viewer) -> list:
        return [f["activity"] for f in viewer.of_type("conversation_activity")]

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await settled(a.runner)
    await until(lambda: dots(on_b) == ["busy", "ready"])
    assert dots(on_a) == ["busy", "ready"]
    await asyncio.sleep(0.1)
    assert strangers.frames == []
    # A user-channel frame from B reaches A's socket too, except for the excluded one.
    b.runner.publish_user(user.id, activity_frame(conv.id, "stopped"), exclude=on_b)
    await until(lambda: dots(on_a)[-1] == "stopped")
    assert dots(on_b) == ["busy", "ready"]


@pytest.mark.asyncio
async def test_a_send_only_bus_that_was_never_started_reaches_the_users_socket_on_another_process(
    nodes, session_factory
):
    """A worker process (scheduler, housekeeping) installs a bus that only sends: no
    LISTEN connection, never ``start()``ed. A frame published through its runner
    still reaches the user's socket on the web process."""
    (a, _b) = nodes
    user = await _make_user(session_factory)
    on_a = Viewer()
    await a.runner.subscribe_user(user.id, on_a)

    sender_bus = PostgresBus(ASYNC_URL, session_factory=session_factory)
    sender = InProcessTurnRunner(1, bus=sender_bus)
    try:
        sender.publish_user(
            user.id,
            {
                "type": "automation_run_state",
                "instance_id": "i",
                "run_id": "r",
                "status": "running",
            },
        )
        await until(lambda: len(on_a.of_type("automation_run_state")) == 1)
        assert sender_bus.connected is False
    finally:
        await sender.shutdown(0.2)


# --- the local relay ------------------------------------------------------------------


def _relay_world_patches(chat_registry: RelayRegistry, holder_registry: RelayRegistry):
    return (
        patch("backend.api.chat.relay_registry", chat_registry),
        patch("backend.api.relay_bus.relay_registry", holder_registry),
        patch("backend.api.relay_bus.BUS_RELAY_PRESENCE_TIMEOUT_SECONDS", 0.5),
    )


@pytest.mark.asyncio
async def test_a_local_tool_of_a_turn_on_a_runs_on_the_desktop_connected_to_b(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await desktop_world(session_factory)
    desktop = DesktopSocket()
    holder = RelayRegistry()
    holder.register(str(user.id), desktop.connection)
    relay_bus.install(b.runner, chat_module._forward_local_dispatch)
    # The desktop's own socket is on the user's channel of its process.
    await b.runner.subscribe_user(user.id, Viewer())
    loop = LocalLoop()

    async def _resolve(model_id, _db):
        return loop.model()

    origin = Viewer()
    p1, p2, p3 = _relay_world_patches(RelayRegistry(), holder)
    with p1, p2, p3, patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(a.runner, session_factory, user, conv.id, origin)
        await until(lambda: len(desktop.sent) == 1)
        assert desktop.sent[0]["type"] == "local_dispatch_request"
        assert desktop.sent[0]["tool"] == "read_file"
        desktop.answer_with({"content": [{"type": "text", "text": "file contents"}]})
        await until(lambda: origin.of_type("response") != [])
        await settled(a.runner)
    assert origin.of_type("error") == []
    assert len(desktop.sent) == 1


@pytest.mark.asyncio
async def test_no_desktop_on_any_process_pauses_and_an_announce_on_b_resumes_the_turn(
    nodes, session_factory
):
    a, b = nodes
    user, conv = await desktop_world(session_factory)
    relay_bus.install(b.runner, chat_module._forward_local_dispatch)
    await b.runner.subscribe_user(user.id, Viewer())
    loop = LocalLoop()

    async def _resolve(model_id, _db):
        return loop.model()

    origin = Viewer()
    p1, p2, p3 = _relay_world_patches(RelayRegistry(), RelayRegistry())
    with p1, p2, p3, patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(a.runner, session_factory, user, conv.id, origin)
        await until(lambda: any(f["status"] == "paused" for f in origin.of_type("turn_state")))
        await idle(a.runner)
        prompt = await prompt_row(session_factory, conv.id)
        assert prompt.turn_status == "paused" and prompt.turn_wait_reason == "desktop"

    # The desktop connects to B: B's announce resumes the turn, which runs on B,
    # where the desktop is.
    desktop = DesktopSocket()
    on_b = RelayRegistry()
    on_b.register(str(user.id), desktop.connection)
    with (
        patch("backend.api.chat.relay_registry", on_b),
        patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
    ):
        started = await resume_desktop_paused_turns(runner=b.runner, user_id=user.id)
        await run_queued(b.runner)
        assert started == 1
        await until(lambda: len(desktop.sent) == 1)
        desktop.answer_with({"content": [{"type": "text", "text": "file contents"}]})
        await until(lambda: origin.of_type("response") != [])
        await idle(b.runner)


@pytest.mark.asyncio
async def test_the_relay_probe_finds_a_desktop_on_another_process_and_only_then(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    relay_bus.install(b.runner, chat_module._forward_local_dispatch)
    await b.runner.subscribe_user(user.id, Viewer())
    holder = RelayRegistry()
    with (
        patch("backend.api.relay_bus.relay_registry", holder),
        patch("backend.api.relay_bus.BUS_RELAY_PRESENCE_TIMEOUT_SECONDS", 0.4),
    ):
        assert await relay_bus.probe(a.runner, user.id) is False
        holder.register(str(user.id), DesktopSocket().connection)
        assert await relay_bus.probe(a.runner, user.id) is True


# --- large frames, coalescing, order, encryption -----------------------------------------------


@pytest.mark.asyncio
async def test_a_large_frame_travels_through_bus_payloads_and_the_reaper_removes_it(
    nodes, wire, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    on_wire = await wire(conv_channel(conv.id))
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    big = {"type": "trace_event", "payload": "X" * 40_000, "n": 1}
    small = {"type": "trace_event", "payload": "small", "n": 2}
    gate = asyncio.Event()
    run_scripted(a, user.id, conv.id, Viewer(), scripted([big, small], gate))
    await until(lambda: [f.get("n") for f in remote.of_type("trace_event")] == [1, 2])
    gate.set()
    await idle(a.runner)
    assert remote.of_type("trace_event")[0]["payload"] == "X" * 40_000
    # The notification for the big frame is a pointer, not the frame.
    envelopes = [json.loads(p) for p in on_wire]
    pointers = [e for e in envelopes if "p" in e]
    assert len(pointers) == 1 and all(len(p) < 2000 for p in on_wire)
    async with session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(BusPayload))).scalar_one() == 1
    # Fresh rows stay; past the TTL the reaper removes them.
    assert await purge_expired_bus_payloads() == 0
    assert await purge_expired_bus_payloads(ttl=timedelta(seconds=-1)) == 1


@pytest.mark.asyncio
async def test_text_chunks_are_coalesced_without_changing_the_order(nodes, wire, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    on_wire = await wire(conv_channel(conv.id))
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    chunks = [{"type": "text_chunk", "turn_id": "t", "content": f"{i:03d} "} for i in range(300)]
    first, second = chunks[:150], chunks[150:]
    marker = {"type": "trace_event", "n": 7}

    async def send_after(ctx: TurnContext) -> None:
        return None

    async def body(ctx: TurnContext) -> None:
        ctx.bind_prompt(uuid.uuid4(), uuid.uuid4(), "t")
        await ctx.acquire_slot(5)
        for frame in first:
            await ctx.send(frame)
        await ctx.send(marker)  # flushes the chunks before it
        for frame in second:
            await ctx.send(frame)

    run_scripted(a, user.id, conv.id, Viewer(), body)
    await idle(a.runner)
    await until(
        lambda: (
            remote.of_type("turn_state") and remote.of_type("turn_state")[-1]["status"] == "idle"
        )
    )
    got = [f for f in remote.frames if f["type"] in ("text_chunk", "trace_event")]
    # Far fewer notifications than chunks, none out of order, and the marker sits
    # exactly between the two halves.
    assert len(on_wire) < 100
    marker_at = [i for i, f in enumerate(got) if f["type"] == "trace_event"]
    assert len(marker_at) == 1
    before = "".join(f["content"] for f in got[: marker_at[0]])
    after = "".join(f["content"] for f in got[marker_at[0] + 1 :])
    assert before == "".join(c["content"] for c in first)
    assert after == "".join(c["content"] for c in second)
    assert all(len(f["content"].encode()) <= 4096 + 4 for f in got if f["type"] == "text_chunk")


@pytest.mark.asyncio
async def test_chunks_with_offsets_merge_only_when_one_continues_the_other(nodes, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    frames = [
        {"type": "text_chunk", "turn_id": "t", "content": "aaa", "offset": 0},
        {"type": "text_chunk", "turn_id": "t", "content": "bbb", "offset": 3},
        # Something between (a tool round's text was not sent): not contiguous.
        {"type": "text_chunk", "turn_id": "t", "content": "ccc", "offset": 100},
        {"type": "text_chunk", "turn_id": "t", "content": "ddd", "offset": 103},
    ]
    run_scripted(a, user.id, conv.id, Viewer(), scripted(frames))
    await idle(a.runner)
    await until(lambda: len(remote.of_type("text_chunk")) == 2)
    assert [(f["offset"], f["content"]) for f in remote.of_type("text_chunk")] == [
        (0, "aaabbb"),
        (100, "cccddd"),
    ]


@pytest.mark.asyncio
async def test_a_duplicate_notification_is_dropped(nodes, wire, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    on_wire = await wire(conv_channel(conv.id))
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    frames = [{"type": "trace_event", "n": i} for i in range(3)]
    run_scripted(a, user.id, conv.id, Viewer(), scripted(frames))
    await idle(a.runner)
    await until(lambda: [f["n"] for f in remote.of_type("trace_event")] == [0, 1, 2])
    # ... and the turn's closing state, so nothing of the original is still on its way.
    await until(
        lambda: (
            bool(remote.of_type("turn_state"))
            and remote.of_type("turn_state")[-1]["status"] == "idle"
        )
    )
    count = len(remote.frames)
    # The same notifications again (a replay): nothing is shown twice.
    for payload in list(on_wire):
        await wire.bus.publish(conv_channel(conv.id), payload)  # type: ignore[attr-defined]
    await asyncio.sleep(0.4)
    assert len(remote.frames) == count
    assert remote.of_type("resync") == []


@pytest.mark.asyncio
async def test_a_gap_in_the_sequence_resyncs_the_clients(nodes, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    real_publish = a.bus.publish
    # Count only the conversation's channel. The turn's closing activity frame goes
    # out on the user's channel from a task of its own (it reads the activity from
    # the database first), so it can land third overall, ahead of the second
    # conversation publish. A count over every publish then landed its third on
    # that frame, dropped nothing, and left no gap to resync.
    conv_publishes = {"n": 0, "dropped": False}

    async def lossy(channel, payload, *, session=None):
        if channel == conv_channel(conv.id):
            conv_publishes["n"] += 1
            if conv_publishes["n"] == 3:
                conv_publishes["dropped"] = True
                return None  # a notification that never arrives
        return await real_publish(channel, payload, session=session)

    frames = [{"type": "trace_event", "n": i} for i in range(5)]
    with patch.object(a.bus, "publish", lossy):
        run_scripted(a, user.id, conv.id, Viewer(), scripted(frames))
        await idle(a.runner)
        assert conv_publishes["dropped"], (
            f"only {conv_publishes['n']} publishes on the conversation channel; "
            "the test dropped nothing"
        )
        await until(lambda: remote.of_type("resync") != [])
    resync = remote.of_type("resync")[0]
    assert resync["conversation_id"] == str(conv.id)
    # The frames that did arrive were shown, in order; the lost one was not invented.
    shown = [f["n"] for f in remote.of_type("trace_event")]
    assert shown == sorted(shown) and len(shown) < 5


@pytest.mark.asyncio
async def test_a_bus_that_cannot_publish_still_serves_this_processs_own_sockets(
    nodes, session_factory
):
    from backend.bus import BusError

    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    origin, remote = Viewer(), Viewer()
    await b.runner.watch(user.id, conv.id, remote)

    async def down(channel, payload, *, session=None):
        raise BusError("the bus is down")

    frames = [{"type": "trace_event", "n": i} for i in range(3)]
    with patch.object(a.bus, "publish", down):
        run_scripted(a, user.id, conv.id, origin, scripted(frames))
        await idle(a.runner)
        await until(lambda: [f["n"] for f in origin.of_type("trace_event")] == [0, 1, 2])
    # The other process saw none of it (nothing reached the bus).
    assert remote.of_type("trace_event") == []


@pytest.mark.asyncio
async def test_a_killed_listen_connection_reconnects_and_resyncs_every_follower(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    watching, on_user_channel = Viewer(), Viewer()
    await b.runner.watch(user.id, conv.id, watching)
    await b.runner.subscribe_user(user.id, on_user_channel)

    await b.bus.simulate_connection_loss()
    await until(
        lambda: watching.of_type("resync") != [] and on_user_channel.of_type("resync") != []
    )
    assert watching.of_type("resync")[0]["conversation_id"] == str(conv.id)
    assert on_user_channel.of_type("resync")[0]["conversation_id"] is None
    await b.bus.wait_connected()
    assert b.bus.connected
    # After the reconnect, frames from A flow again to the same subscriptions.
    run_scripted(a, user.id, conv.id, Viewer(), scripted([{"type": "trace_event", "n": 1}]))
    await until(lambda: [f["n"] for f in watching.of_type("trace_event")] == [1])
    a.runner.publish_user(user.id, activity_frame(conv.id, "ready"))
    await until(lambda: on_user_channel.of_type("conversation_activity") != [])


@pytest.mark.asyncio
async def test_nothing_on_the_wire_is_plaintext_and_only_the_owner_can_open_it(
    nodes, wire, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    on_conv = await wire(conv_channel(conv.id))
    on_user = await wire(user_channel(user.id))
    remote, dots = Viewer(), Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    await b.runner.subscribe_user(user.id, dots)
    secret = "TOP-SECRET-ANSWER-4711"

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()(secret)
        return SupervisorResult(response=secret, persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await settled(a.runner)
    await until(lambda: remote.of_type("response") != [])
    assert remote.of_type("response")[0]["content"] == secret
    await until(lambda: dots.of_type("conversation_activity") != [])
    assert on_conv and on_user
    for payload in [*on_conv, *on_user]:
        assert secret.encode() not in payload
        assert PROMPT.encode() not in payload
        assert b"text_chunk" not in payload and b"response" not in payload
        assert b"conversation_activity" not in payload
        envelope = json.loads(payload)
        assert envelope["u"] == str(user.id)  # the one clear field: whose key opens it
    # Another user's key does not open it.
    import base64

    from backend.services.bus_crypto import BusDecryptError, open_sealed

    envelope = json.loads(on_conv[0])
    sealed = base64.b64decode(envelope["d"])
    from backend.turns.frame_bus import _aad

    aad = _aad(
        envelope["v"],
        conv_channel(conv.id),
        envelope["u"],
        envelope["s"],
        envelope["n"],
        envelope["k"],
        envelope.get("x"),
    )
    assert open_sealed(user.id, sealed, aad)
    with pytest.raises(BusDecryptError):
        open_sealed(uuid.uuid4(), sealed, aad)
    with pytest.raises(BusDecryptError):
        open_sealed(user.id, sealed, aad + b"x")


@pytest.mark.asyncio
async def test_publishing_holds_no_pooled_connection_afterwards(nodes, session_factory):
    from backend.db.session import engine

    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    frames = [{"type": "trace_event", "n": i} for i in range(50)]
    gate = asyncio.Event()
    run_scripted(a, user.id, conv.id, Viewer(), scripted(frames, gate))
    await until(lambda: len(remote.of_type("trace_event")) == 50)
    # The turn is waiting (gate): the publishes left their connections behind.
    assert engine.pool.checkedout() == 0
    gate.set()
    await idle(a.runner)


# --- the real chat endpoint on B ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_chat_endpoint_on_b_watches_and_stops_a_turn_that_runs_on_a(
    nodes, session_factory, dev_auth
):
    a, b = nodes
    user_id, conv_id = await dev_user_conversation(session_factory)
    from backend.db.models.identity import User

    async with session_factory() as db:
        user = await db.get(User, user_id)
    gate, wrote = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("working on it")
        wrote.set()
        await asyncio.sleep(60)

    socket_b = QueueSocket()
    set_turn_runner(b.runner)
    task = asyncio.create_task(chat_module._handle_chat(socket_b, "dev", None))
    try:
        # (The endpoint takes its runner once it has authenticated the socket.)
        await until(lambda: len(b.runner._user_subs.get(user_id, [])) == 1)
        set_turn_runner(a.runner)
        with _patched_supervisor(supervisor):
            origin = Viewer()
            start(a.runner, session_factory, user, conv_id, origin)
            await wrote.wait()
            # A tab on B opens the conversation: its watch is answered from the
            # database (B runs nothing) and the live frames follow.
            socket_b.inbox.put_nowait({"type": "watch", "conversation_id": str(conv_id)})
            await until(lambda: socket_b.of_type("turn_state") != [])
            state = socket_b.of_type("turn_state")[0]
            assert state["status"] == "running" and state["turn_id"]
            # Stop from that tab.
            socket_b.inbox.put_nowait({"type": "stop", "conversation_id": str(conv_id)})
            await until(lambda: socket_b.of_type("response") != [])
            assert socket_b.of_type("response")[0]["cut_off_reason"] == "stopped"
            await settled(a.runner)
            await until(lambda: socket_b.of_type("turn_state")[-1]["status"] == "idle")
    finally:
        socket_b.inbox.put_nowait(None)
        await asyncio.wait_for(task, 5)
        gate.set()
