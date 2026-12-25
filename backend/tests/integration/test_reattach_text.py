# ruff: noqa: F811 - the shared fixtures are imported from the bus tests by name
"""A page reloaded mid-answer is told the text so far.

The process that RUNS a turn keeps the text it has published (``_Turn.text_so_far``
- exactly what a client on screen has). A late joiner on the same process reads it
from the runner's snapshot; one on ANOTHER process asks the owner over the bus
(a ``snapshot`` control request on the conversation's channel, answered by the
owner only) and gets the text in the ``turn_state`` frame's ``text``. The text
travels sealed with the owner's key like every other frame, and a reply over one
notification goes through ``bus_payloads`` whole.

Two processes in one test process, as in ``test_bus_two_processes``.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from backend.agents.llm import _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.api import chat as chat_module
from backend.bus import conv_channel
from backend.db.models.identity import User
from backend.db.models.platform import BusPayload
from backend.services.active_turns import LiveTurn, read_live_turn
from backend.services.turn_heartbeat import mark_chain_step
from backend.telemetry.progress import ProgressKind, emit_progress
from backend.tests.fixtures.waits import DEFAULT_WAIT_SECONDS
from backend.tests.integration.test_bus_two_processes import (  # noqa: F401 - fixtures
    nodes,
    settled,
    wire,
)
from backend.tests.integration.test_conversation_activity import (
    QueueSocket,
    dev_auth,  # noqa: F401 - fixture
    dev_user_conversation,
)
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _patched_supervisor,
    prompt_row,
    session_factory,
    start,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _make_conversation,
    _make_user,
)
from backend.turns import set_turn_runner
from backend.turns.frame_bus import KIND_CONTROL

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def _text(state):
    """The text of an ``ask_state`` answer (None: nobody answered)."""
    return state[0] if state is not None else None


async def _watch_from_b(socket_b: QueueSocket, conv_id) -> dict:
    """A tab on process B opens the conversation: its `turn_state` answer."""
    before = len(socket_b.of_type("turn_state"))
    socket_b.inbox.put_nowait({"type": "watch", "conversation_id": str(conv_id)})
    await until(lambda: len(socket_b.of_type("turn_state")) > before)
    return socket_b.of_type("turn_state")[before]


class EndpointOnB:
    """The real chat endpoint on process B, with one socket."""

    def __init__(self, nodes, user_id) -> None:
        self.nodes = nodes
        self.user_id = user_id
        self.socket = QueueSocket()
        self.task: asyncio.Task | None = None

    async def __aenter__(self) -> QueueSocket:
        a, b = self.nodes
        set_turn_runner(b.runner)
        self.task = asyncio.create_task(chat_module._handle_chat(self.socket, "dev", None))
        await until(lambda: len(b.runner._user_subs.get(self.user_id, [])) == 1)
        set_turn_runner(a.runner)
        return self.socket

    async def __aexit__(self, *exc) -> None:
        self.socket.inbox.put_nowait(None)
        assert self.task is not None
        await asyncio.wait_for(self.task, DEFAULT_WAIT_SECONDS)


async def _dev_user(session_factory):
    user_id, conv_id = await dev_user_conversation(session_factory)
    async with session_factory() as db:
        user = await db.get(User, user_id)
    return user, conv_id


@pytest.mark.asyncio
async def test_a_watch_on_b_is_told_the_text_a_has_written_so_far_and_the_rest_follows(
    nodes, session_factory, dev_auth
):
    a, _b = nodes
    user, conv_id = await _dev_user(session_factory)
    first_out, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        chunk = _text_chunk_cb.get()
        await chunk("Hello wörld \U0001f600")
        first_out.set()
        await release.wait()
        await chunk(" and on")
        return SupervisorResult(response="Hello wörld \U0001f600 and on", persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv_id, Viewer())
        await first_out.wait()
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
            assert state["status"] == "running" and state["turn_id"]
            assert state["text"] == "Hello wörld \U0001f600"
            release.set()
            await until(lambda: socket_b.of_type("response") != [])
            # The chunk that follows continues the snapshot: its offset is the
            # snapshot's length in code points, so a client appends it whole.
            [chunk] = [c for c in socket_b.of_type("text_chunk") if c["content"] == " and on"]
            assert chunk["offset"] == len(state["text"])
        await settled(a.runner)


@pytest.mark.asyncio
async def test_a_reply_over_one_notification_arrives_whole_through_bus_payloads(
    nodes, wire, session_factory, dev_auth
):
    a, _b = nodes
    user, conv_id = await _dev_user(session_factory)
    big = "0123456789" * 1500  # 15 000 bytes: over one notification (8 000)
    on_wire = await wire(conv_channel(conv_id))
    written, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()(big)
        written.set()
        await release.wait()
        return SupervisorResult(response=big, persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv_id, Viewer())
        await written.wait()
        await until(lambda: on_wire != [])
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
            assert state["text"] == big
        release.set()
        await settled(a.runner)
    # The chunk itself and the owner's reply both went through stored rows.
    pointers = [e for e in (json.loads(p) for p in on_wire) if "p" in e]
    controls = [e for e in pointers if e["k"] == KIND_CONTROL]
    assert controls, "the reply was too large for one notification and did not spill"
    assert all(len(p) < 2000 for p in on_wire)
    async with session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(BusPayload))).scalar_one() >= 2


@pytest.mark.asyncio
async def test_the_text_of_the_reply_is_never_plaintext_on_the_wire(
    nodes, wire, session_factory, dev_auth
):
    a, _b = nodes
    user, conv_id = await _dev_user(session_factory)
    secret = "TOP-SECRET-PARTIAL-ANSWER-7"
    on_wire = await wire(conv_channel(conv_id))
    written, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()(secret)
        written.set()
        await release.wait()
        return SupervisorResult(response=secret, persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv_id, Viewer())
        await written.wait()
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
            assert state["text"] == secret  # B did get it ...
        release.set()
        await settled(a.runner)
    envelopes = [json.loads(p) for p in on_wire]
    # ... the owner's reply travelled as a control message on the channel ...
    assert any(e["k"] == KIND_CONTROL and "d" in e for e in envelopes)
    # ... and nothing that was published or stored shows the text.
    for raw in on_wire:
        assert secret.encode() not in raw
        assert b"snapshot" not in raw and b"text_so_far" not in raw
    async with session_factory() as db:
        for row in (await db.execute(select(BusPayload))).scalars():
            assert secret.encode() not in bytes(row.payload)


@pytest.mark.asyncio
async def test_an_owner_that_does_not_answer_gives_the_empty_text_within_the_timeout(
    nodes, session_factory, dev_auth
):
    a, b = nodes
    user, conv_id = await _dev_user(session_factory)
    written, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("some text")
        written.set()
        await release.wait()
        return SupervisorResult(response="some text", persona_name="p")

    async def silent(*_args, **_kwargs) -> None:
        return None

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv_id, Viewer())
        await written.wait()
        a.runner.frame_bus._on_conv_control = silent  # the owner is gone quiet
        real_request = b.runner.frame_bus.request_conv
        requests: list[tuple[dict, float, object]] = []

        async def spy(user_id, conversation_id, body, timeout):
            reply = await real_request(user_id, conversation_id, body, timeout)
            requests.append((body, timeout, reply))
            return reply

        b.runner.frame_bus.request_conv = spy  # type: ignore[method-assign]
        with patch("backend.turns.in_process.BUS_CONTROL_ACK_TIMEOUT_SECONDS", 0.4):
            async with EndpointOnB(nodes, user.id) as socket_b:
                state = await _watch_from_b(socket_b, conv_id)
        # Bounded by the ack timeout, not by the clock: the snapshot request carried the
        # (patched) timeout and came back with no answer.
        snapshots = [r for r in requests if r[0].get("op") == "snapshot"]
        assert [(timeout, reply) for _body, timeout, reply in snapshots] == [(0.4, None)]
        # Today's "writing...": running, no text.
        assert state["status"] == "running" and state["text"] == ""
        release.set()
        await settled(a.runner)


@pytest.mark.asyncio
async def test_a_reply_for_another_turn_is_ignored_and_so_is_a_request_for_one(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    written, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("mine")
        written.set()
        await release.wait()
        return SupervisorResult(response="mine", persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await written.wait()
        live = await read_live_turn(user.id, conv.id)
        assert live is not None and live.turn_id
        # The control op: the owner answers its own turn, with the text. These waits are for
        # an answer that will come, so they get the ordinary long timeout ...
        with patch(
            "backend.turns.in_process.BUS_CONTROL_ACK_TIMEOUT_SECONDS", DEFAULT_WAIT_SECONDS
        ):
            reply = await b.runner.frame_bus.request_conv(
                user.id,
                conv.id,
                {"op": "snapshot", "turn_id": live.turn_id},
                DEFAULT_WAIT_SECONDS,
            )
            assert reply is not None
            assert reply["op"] == "reply" and reply["turn_id"] == live.turn_id
            assert reply["text"] == "mine"
            assert _text(await b.runner.ask_state(user.id, conv.id, live.turn_id)) == "mine"
        # ... and the checks that rely on the timeout firing keep the tiny one.
        with patch("backend.turns.in_process.BUS_CONTROL_ACK_TIMEOUT_SECONDS", 0.4):
            # (it stays silent for any other turn id)
            assert await b.runner.ask_state(user.id, conv.id, "some-other-turn") is None
            assert await b.runner.ask_state(user.id, conv.id, None) is None

            # A (wrong) reply naming another turn is not taken for ours.
            async def lying(user_id, conversation_id, msg) -> None:
                a.runner.frame_bus.reply_conv(
                    user_id, conversation_id, msg["rid"], {"turn_id": "other", "text": "FORGED"}
                )

            a.runner.frame_bus._on_conv_control = lying
            assert await b.runner.ask_state(user.id, conv.id, live.turn_id) is None
        release.set()
        await settled(a.runner)


@pytest.mark.asyncio
async def test_a_queued_turn_sends_no_request(nodes, session_factory, dev_auth):
    a, b = nodes
    user, conv_id = await _dev_user(session_factory)
    queued = LiveTurn(
        message_id=uuid.uuid4(), conversation_id=conv_id, status="queued", turn_id="turn-q"
    )
    asked: list[dict] = []

    async def spy(*args, **kwargs):
        asked.append(args[2])
        return None

    async def fake_live(user_id, conversation_id):
        return queued

    b.runner.frame_bus.request_conv = spy  # type: ignore[method-assign]
    with patch("backend.api.chat.read_live_turn", fake_live):
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
    assert state["status"] == "queued" and state["text"] == ""
    assert asked == []


@pytest.mark.asyncio
async def test_a_slow_owner_does_not_stall_the_sockets_frame_loop(nodes, session_factory, dev_auth):
    """The state a watch sends may wait for another process's answer: the socket
    keeps reading frames meanwhile (a Stop, a `local_dispatch_result`)."""
    a, _b = nodes
    user, conv_id = await _dev_user(session_factory)
    other = await _make_conversation(session_factory, user.id)
    written, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("text")
        written.set()
        await release.wait()
        return SupervisorResult(response="text", persona_name="p")

    owner_may_answer = asyncio.Event()
    original = a.runner.frame_bus._on_conv_control

    async def held(*args, **kwargs) -> None:
        # The owner answers a snapshot request only once the test lets it.
        await owner_may_answer.wait()
        await original(*args, **kwargs)

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv_id, Viewer())
        await written.wait()
        a.runner.frame_bus._on_conv_control = held
        # The ack timeout is far past anything the test waits for, so the watch's state
        # cannot arrive by a timeout, only through the owner's answer the test holds back
        # (no wall-clock race with a loaded host).
        with patch("backend.turns.in_process.BUS_CONTROL_ACK_TIMEOUT_SECONDS", 600.0):
            async with EndpointOnB(nodes, user.id) as socket_b:
                socket_b.inbox.put_nowait({"type": "watch", "conversation_id": str(conv_id)})
                # While that watch waits for its answer, a Stop for another
                # conversation is read and answered at once.
                socket_b.inbox.put_nowait({"type": "stop", "conversation_id": str(other.id)})
                await until(lambda: len(socket_b.of_type("turn_state")) >= 1)
                first = socket_b.of_type("turn_state")[0]
                assert first["conversation_id"] == str(other.id) and first["status"] == "idle"
                # The Stop's answer came while the watch's was still outstanding.
                assert len(socket_b.of_type("turn_state")) == 1
                owner_may_answer.set()
                await until(lambda: len(socket_b.of_type("turn_state")) >= 2)
                assert socket_b.of_type("turn_state")[1]["status"] == "running"
        release.set()
        await settled(a.runner)


@pytest.mark.asyncio
async def test_a_watch_that_waits_for_the_owner_ends_with_the_socket(
    nodes, session_factory, dev_auth
):
    a, b = nodes
    user, conv_id = await _dev_user(session_factory)
    live = LiveTurn(
        message_id=uuid.uuid4(),
        conversation_id=conv_id,
        status="running",
        turn_id="turn-r",
        runner_id=uuid.uuid4(),
    )
    waiting, cancelled = asyncio.Event(), asyncio.Event()

    async def stuck(*_args, **_kwargs):
        waiting.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def fake_live(user_id, conversation_id):
        return live

    b.runner.ask_state = stuck  # type: ignore[method-assign]
    with patch("backend.api.chat.read_live_turn", fake_live):
        async with EndpointOnB(nodes, user.id) as socket_b:
            socket_b.inbox.put_nowait({"type": "watch", "conversation_id": str(conv_id)})
            await asyncio.wait_for(waiting.wait(), 5)
        # The socket closed: the task waiting for the owner is cancelled with it.
        await asyncio.wait_for(cancelled.wait(), 5)


@pytest.mark.asyncio
async def test_a_turn_this_process_runs_is_not_asked_about_over_the_bus(
    nodes, session_factory, dev_auth
):
    _a, b = nodes
    user, conv_id = await _dev_user(session_factory)
    mine = uuid.uuid4()
    b.runner.local_runner_ids.add(mine)
    asked: list[dict] = []

    async def spy(*args, **kwargs):
        asked.append(args[2])
        return None

    async def fake_live(user_id, conversation_id):
        return LiveTurn(
            message_id=uuid.uuid4(),
            conversation_id=conv_id,
            status="running",
            turn_id="turn-m",
            runner_id=mine,
        )

    b.runner.frame_bus.request_conv = spy  # type: ignore[method-assign]
    with patch("backend.api.chat.read_live_turn", fake_live):
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
    assert state["status"] == "running" and state["text"] == ""
    assert asked == []
    # A turn of another runner is asked (the counterpart).
    assert await b.runner.ask_state(user.id, conv_id, "turn-m", uuid.uuid4()) is None
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_stop_that_finds_nothing_does_not_stall_the_frame_loop_on_a_silent_owner(
    nodes, session_factory, dev_auth
):
    """After a Stop with nothing to stop, the state it tells may wait for another
    process: it goes out from a task, and the socket keeps reading frames."""
    _a, b = nodes
    user, conv_id = await _dev_user(session_factory)
    other = await _make_conversation(session_factory, user.id)
    live = LiveTurn(
        message_id=uuid.uuid4(),
        conversation_id=conv_id,
        status="running",
        turn_id="turn-s",
        runner_id=uuid.uuid4(),
    )
    release = asyncio.Event()

    async def stuck(*_args, **_kwargs):
        await release.wait()
        return None

    async def nothing(*_args, **_kwargs):
        return None

    async def not_stopped(*_args, **_kwargs):
        return False

    async def fake_live(user_id, conversation_id):
        return live if conversation_id == conv_id else None

    b.runner.ask_state = stuck  # type: ignore[method-assign]
    b.runner.stop = not_stopped  # type: ignore[method-assign]
    with (
        patch("backend.api.chat.read_live_turn", fake_live),
        patch("backend.api.chat.stop_queued_turn", nothing),
        patch("backend.api.chat.stop_paused_turn", nothing),
        patch("backend.api.chat.stop_dead_turn", nothing),
    ):
        async with EndpointOnB(nodes, user.id) as socket_b:
            socket_b.inbox.put_nowait({"type": "stop", "conversation_id": str(conv_id)})
            socket_b.inbox.put_nowait({"type": "stop", "conversation_id": str(other.id)})
            await until(lambda: len(socket_b.of_type("turn_state")) >= 1)
            first = socket_b.of_type("turn_state")[0]
            assert first["conversation_id"] == str(other.id) and first["status"] == "idle"
            release.set()
            await until(lambda: len(socket_b.of_type("turn_state")) >= 2)


@pytest.mark.asyncio
async def test_a_watch_is_told_what_the_turn_is_doing_and_text_clears_it(
    nodes, session_factory, dev_auth
):
    """The latest progress is part of the turn's live state - the
    owner's own snapshot, and the `turn_state` a watch on ANOTHER process gets
    - so a reload or a second tab shows "Using Gmail...", not the generic line.
    Once answer text is published the progress is gone from the state."""
    a, _b = nodes
    user, conv_id = await _dev_user(session_factory)
    using, wrote = asyncio.Event(), asyncio.Event()
    release, release_end = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await emit_progress(ProgressKind.THINKING)
        await emit_progress(ProgressKind.USING_TOOL, server_name="Gmail")
        using.set()
        await release.wait()
        await _text_chunk_cb.get()("The answer")
        wrote.set()
        await release_end.wait()
        return SupervisorResult(response="The answer", persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv_id, Viewer())
        await using.wait()
        expected = {"kind": "using_tool", "server_name": "Gmail"}
        assert a.runner.snapshot(user.id, conv_id).frame()["progress"] == expected
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
            assert state["status"] == "running" and state["text"] == ""
            assert state["progress"] == expected
        release.set()
        await wrote.wait()
        snap = a.runner.snapshot(user.id, conv_id).frame()
        assert snap["text"] == "The answer" and snap["progress"] is None
        async with EndpointOnB(nodes, user.id) as socket_b:
            state = await _watch_from_b(socket_b, conv_id)
            assert state["text"] == "The answer" and state["progress"] is None
        release_end.set()
        await settled(a.runner)


@pytest.mark.asyncio
async def test_the_live_turn_read_names_the_chain_step_and_only_to_the_owner(
    nodes, session_factory
):
    """The read another process answers a reload with carries the prompt's chain step,
    taken in the same query as the live row, and is scoped to the conversation's owner."""
    a, _b = nodes
    user = await _make_user(session_factory)
    stranger = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    written, release = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("mine")
        written.set()
        await release.wait()
        return SupervisorResult(response="mine", persona_name="p")

    with _patched_supervisor(supervisor):
        start(a.runner, session_factory, user, conv.id, Viewer())
        await written.wait()
        live = await read_live_turn(user.id, conv.id)
        assert live is not None and live.chain_step == 0
        prompt = await prompt_row(session_factory, conv.id)
        await mark_chain_step(prompt.id, prompt.heartbeat_claim, 2)
        live = await read_live_turn(user.id, conv.id)
        assert live is not None and live.chain_step == 2
        # Another user's read of the same conversation finds nothing, so no step.
        assert await read_live_turn(stranger.id, conv.id) is None
        release.set()
        await settled(a.runner)
