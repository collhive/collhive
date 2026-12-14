# ruff: noqa: F811 - the shared fixtures are imported from the other test modules by name
"""What happens when the bus is NOT healthy, a relayed call
dispatched exactly once and never after the requester gave up, a turn whose
process died resolved on screen, and the second-prompt lock under a real race.
Real Postgres buses; the real ``_process_turn``
where a test needs a real turn."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from functools import partial
from unittest.mock import patch

import pytest

from backend.agents.supervisor import SupervisorResult
from backend.api import chat as chat_module
from backend.api import health as health_module
from backend.api import relay_bus
from backend.api.chat_pauses import stop_dead_turn
from backend.api.relay_registry import RelayRegistry
from backend.bus import conv_channel
from backend.bus.postgres import PostgresBus
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.services._conversations_persistence import (
    ConversationTurnInProgressError,
    persist_user_message,
)
from backend.services.active_turns import read_live_turn
from backend.services.actor import Actor
from backend.services.paused_turns import end_dead_turn
from backend.services.turn_heartbeat import start_turn_heartbeat
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_bus_two_processes import (
    Node,
    nodes,  # noqa: F401 - fixture
    run_scripted,
    scripted,
    settled,
)
from backend.tests.integration.test_conversation_activity import (  # noqa: F401 - fixture
    dev_auth,
)
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _patched_supervisor,
    _truncate_after,
    session_factory,
    start,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _get_conversation_detail,
    _make_conversation,
    _make_user,
)
from backend.turns import InProcessTurnRunner, set_turn_runner

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
NO_SUCH_DB = ASYNC_URL.rsplit("/", 1)[0] + "/collhive_no_such_database_for_the_bus"

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


def trace_ns(viewer: Viewer) -> list[int]:
    return [f["n"] for f in viewer.of_type("trace_event")]


async def make_node(session_factory, url: str = ASYNC_URL) -> Node:
    bus = PostgresBus(url, session_factory=session_factory)
    with patch("backend.bus.postgres.START_WAIT_SECONDS", 0.2):
        await bus.start()
    return Node(bus, InProcessTurnRunner(8, bus=bus))


async def drop_node(node: Node) -> None:
    await node.runner.shutdown(0.2)
    await node.bus.stop()


# --- the bus is down or deaf, and this process's own sockets still work -----------------


@pytest.mark.asyncio
async def test_with_listen_down_and_the_pool_up_the_origin_still_gets_every_frame_once_in_order(
    session_factory,
):
    node = await make_node(session_factory, NO_SUCH_DB)
    try:
        assert node.bus.connected is False
        user = await _make_user(session_factory)
        conv = await _make_conversation(session_factory, user.id)
        origin = Viewer()
        frames = [{"type": "trace_event", "n": i} for i in range(6)]
        run_scripted(node, user.id, conv.id, origin, scripted(frames))
        await idle(node.runner)
        await until(lambda: trace_ns(origin) == [0, 1, 2, 3, 4, 5])
        await asyncio.sleep(0.3)
        assert trace_ns(origin) == [0, 1, 2, 3, 4, 5]  # once each, none doubled later
        assert origin.of_type("turn_state")[-1]["status"] == "idle"
    finally:
        await drop_node(node)


@pytest.mark.asyncio
async def test_a_listen_that_never_delivers_is_down_in_health_and_local_delivery_still_works(
    session_factory,
):
    """A pooler in transaction mode accepts LISTEN and delivers nothing."""

    def deaf(self, _conn, _pid, _channel, _payload):
        return None

    with (
        patch.object(PostgresBus, "_on_notify", deaf),
        patch("backend.bus.postgres.BUS_PROBE_TIMEOUT_SECONDS", 0.3),
    ):
        node = await make_node(session_factory)
        try:
            await asyncio.sleep(1.0)
            assert node.bus.connected is False  # the loopback probe never came back
            with patch.object(health_module, "get_bus", lambda: node.bus):
                report = await health_module.health()
            assert report.status == "degraded" and report.checks["bus"] == "down"

            user = await _make_user(session_factory)
            conv = await _make_conversation(session_factory, user.id)
            origin = Viewer()
            frames = [{"type": "trace_event", "n": i} for i in range(4)]
            run_scripted(node, user.id, conv.id, origin, scripted(frames))
            await idle(node.runner)
            await until(lambda: trace_ns(origin) == [0, 1, 2, 3])
        finally:
            await drop_node(node)


@pytest.mark.asyncio
async def test_a_listen_that_recovers_delivers_each_frame_once(session_factory):
    node = await make_node(session_factory, NO_SUCH_DB)
    try:
        user = await _make_user(session_factory)
        conv = await _make_conversation(session_factory, user.id)
        origin = Viewer()
        gate = asyncio.Event()

        async def second_half(ctx):
            # The listen connection comes back between the two halves.
            node.bus._url = ASYNC_URL
            await node.bus.wait_connected(20.0)
            for i in range(3, 6):
                await ctx.send({"type": "trace_event", "n": i})

        first = [{"type": "trace_event", "n": i} for i in range(3)]
        run_scripted(node, user.id, conv.id, origin, scripted(first, gate, send_after=second_half))
        await until(lambda: trace_ns(origin) == [0, 1, 2, 3, 4, 5], timeout=30)
        gate.set()
        await idle(node.runner)
        await asyncio.sleep(0.4)
        assert trace_ns(origin) == [0, 1, 2, 3, 4, 5]  # no duplicates after the recovery
        assert node.bus.connected
    finally:
        await drop_node(node)


@pytest.mark.asyncio
async def test_a_frame_sent_while_listen_was_down_is_not_delivered_again_when_its_notify_lands_late(
    session_factory,
):
    """A frame served straight to this process's own sockets while the
    LISTEN connection was down is marked seen; the reconnect must keep that mark,
    because the frame's own NOTIFY can still land after the new LISTEN (a slow
    pooled connection) and would otherwise be delivered a second time."""
    node = await make_node(session_factory, NO_SUCH_DB)
    try:
        user = await _make_user(session_factory)
        conv = await _make_conversation(session_factory, user.id)
        origin = Viewer()
        gate = asyncio.Event()
        gapped = asyncio.Event()
        node.bus.add_gap_listener(gapped.set)
        held: list[asyncio.Task] = []
        real_publish, real_probe = node.bus.publish, node.bus._probe
        conv_ch = conv_channel(conv.id)

        async def held_publish(channel, payload, **kw):
            # What is published on the conversation while LISTEN is down has been served
            # straight to the origin; its NOTIFY is held until the new LISTEN is in effect.
            if channel == conv_ch and not node.bus.connected:

                async def later():
                    await asyncio.wait_for(gapped.wait(), 20.0)
                    await real_publish(channel, payload, **kw)

                held.append(asyncio.create_task(later()))
                return
            await real_publish(channel, payload, **kw)

        async def late_probe():
            await asyncio.sleep(0.5)  # the reconnect completes after frame 0 was sent
            return await real_probe()

        node.bus.publish = held_publish
        node.bus._probe = late_probe

        async def second_half(ctx):
            node.bus._url = ASYNC_URL
            await node.bus.wait_connected(20.0)
            # The held NOTIFYs land first, so a duplicate cannot hide behind later frames.
            await asyncio.gather(*held)
            await asyncio.sleep(0.5)
            for i in range(3, 6):
                await ctx.send({"type": "trace_event", "n": i})

        first = [{"type": "trace_event", "n": i} for i in range(3)]
        run_scripted(node, user.id, conv.id, origin, scripted(first, gate, send_after=second_half))
        await until(lambda: 5 in trace_ns(origin))
        assert held, "no publish was held: the late-NOTIFY window was never forced"
        await asyncio.sleep(0.3)
        assert trace_ns(origin) == [0, 1, 2, 3, 4, 5]
        gate.set()
        await idle(node.runner)
    finally:
        await drop_node(node)


# --- a relayed call runs once, and never after the requester gave up ---------------------


class Holder:
    """A process holding the user's desktop: its runner, and the calls it dispatched."""

    def __init__(self, node: Node) -> None:
        self.node = node
        self.calls: list[dict] = []
        self.release = asyncio.Event()
        self.hang = False

    async def forward(self, conn, params):
        self.calls.append(params)
        if self.hang:
            await asyncio.Event().wait()
        return {"content": [{"type": "text", "text": f"done by {self.node.runner.process_id[:4]}"}]}


async def make_holder(session_factory, user_id) -> Holder:
    holder = Holder(await make_node(session_factory))
    await holder.node.bus.wait_connected(10.0)
    relay_bus.install(holder.node.runner, holder.forward)
    await holder.node.runner.subscribe_user(user_id, Viewer())  # the desktop's own socket
    return holder


@pytest.fixture
def desktop_registry():
    registry = RelayRegistry()
    with patch("backend.api.relay_bus.relay_registry", registry):
        yield registry


@pytest.mark.asyncio
async def test_with_two_holders_exactly_one_dispatches(nodes, session_factory, desktop_registry):
    a, _b = nodes
    user = await _make_user(session_factory)
    holders = [await make_holder(session_factory, user.id) for _ in range(2)]
    desktop_registry.register(str(user.id), object())
    try:
        result = await relay_bus.request(a.runner, user.id, {"tool": "read_file"})
        await asyncio.sleep(0.5)  # a second dispatch, if there were one, would be here by now
        assert sum(len(h.calls) for h in holders) == 1
        assert result["content"][0]["text"].startswith("done by")
    finally:
        for h in holders:
            await drop_node(h.node)


@pytest.mark.asyncio
async def test_a_late_accept_after_the_timeout_dispatches_nothing(
    nodes, session_factory, desktop_registry
):
    a, _b = nodes
    user = await _make_user(session_factory)
    holder = await make_holder(session_factory, user.id)
    desktop_registry.register(str(user.id), object())
    try:
        with patch("backend.api.relay_bus.BUS_RELAY_PRESENCE_TIMEOUT_SECONDS", 0.0005):
            assert await relay_bus.request(a.runner, user.id, {"tool": "read_file"}) is None
        await asyncio.sleep(1.0)  # the holder accepted too late: no `go` was ever sent
        assert holder.calls == []
    finally:
        await drop_node(holder.node)


@pytest.mark.asyncio
async def test_a_holder_killed_mid_call_is_result_lost_within_the_keepalive_bound(
    nodes, session_factory, desktop_registry
):
    a, _b = nodes
    user = await _make_user(session_factory)
    holder = await make_holder(session_factory, user.id)
    holder.hang = True  # the desktop never answers
    desktop_registry.register(str(user.id), object())
    try:
        with (
            patch("backend.api.relay_bus.BUS_RELAY_KEEPALIVE_SECONDS", 0.15),
            patch("backend.api.relay_bus.BUS_RELAY_KEEPALIVE_MISSES", 3),
        ):
            task = asyncio.create_task(relay_bus.request(a.runner, user.id, {"tool": "read_file"}))
            await until(lambda: len(holder.calls) == 1)
            started = time.monotonic()
            await holder.node.runner.shutdown(0)  # the holder dies: no more keepalives
            result = await asyncio.wait_for(task, 10)
            took = time.monotonic() - started
        assert result["isError"] is True
        assert "lost" in result["content"][0]["text"]
        assert took < 3.0  # three missed beats, not the 315 s of the desktop call
        assert len(holder.calls) == 1  # and it was not sent again
    finally:
        await holder.node.bus.stop()


# --- a turn whose process died is resolved --------------------------------------------------


@contextlib.contextmanager
def fast_liveness():
    """Beats every 0.3 s and a dead-after bound of 1.5 s, everywhere it is read."""
    real = start_turn_heartbeat
    with (
        patch.object(chat_module, "start_turn_heartbeat", partial(real, interval_seconds=0.3)),
        patch("backend.services.turn_queue.CHAT_TURN_DEAD_AFTER_SECONDS", 1.5),
        patch("backend.constants.CHAT_TURN_DEAD_AFTER_SECONDS", 1.5),
    ):
        yield


async def noop(*_a, **_k):
    return None


async def running_turn_on(a: Node, session_factory, user, conv):
    reached, gate = asyncio.Event(), asyncio.Event()

    async def supervisor(**kwargs):
        reached.set()
        await gate.wait()
        return SupervisorResult(response="ok", persona_name="p")

    ctx = _patched_supervisor(supervisor)
    ctx.__enter__()
    start(a.runner, session_factory, user, conv.id, Viewer())
    await reached.wait()
    return ctx, gate


async def kill_without_a_trace(a: Node):
    """The process dies: its turn writes no end and beats no more."""
    with (
        patch("backend.services.turn_heartbeat._write_end", noop),
        patch("backend.services.turn_heartbeat.touch_turn_heartbeat", noop),
    ):
        await a.runner.shutdown(0.05)


@pytest.mark.asyncio
async def test_the_read_after_the_bound_ends_a_dead_turn_and_offers_retry(nodes, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    with fast_liveness():
        ctx, _gate = await running_turn_on(a, session_factory, user, conv)
        try:
            set_turn_runner(b.runner)
            detail = await _get_conversation_detail(user, conv.id)
            assert detail.active_turn is not None  # alive: a fresh beat
            await kill_without_a_trace(a)
            await asyncio.sleep(2.2)  # past the dead-after bound
            detail = await _get_conversation_detail(user, conv.id)
        finally:
            ctx.__exit__(None, None, None)
    assert detail.active_turn is None
    retry = detail.messages[-1].retry
    assert retry.allowed is True and retry.running is False


@pytest.mark.asyncio
async def test_a_stop_for_a_dead_turn_ends_it_as_stopped_and_not_before_the_bound(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    actor = Actor.from_user(user)
    with fast_liveness():
        ctx, _gate = await running_turn_on(a, session_factory, user, conv)
        try:
            await kill_without_a_trace(a)
            # Within the bound it is not known dead: nothing is ended.
            assert await stop_dead_turn(b.runner, actor, conv.id) is None
            await asyncio.sleep(2.2)
            frames = await stop_dead_turn(b.runner, actor, conv.id)
        finally:
            ctx.__exit__(None, None, None)
    assert frames is not None
    assert [f.get("code") for f in frames if f["type"] == "error"] == ["stopped"]
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]  # the stopped reply is stored
    assert await read_live_turn(user.id, conv.id) is None
    # Ending it twice is a no-op: it is over.
    assert await stop_dead_turn(b.runner, actor, conv.id) is None


@pytest.mark.asyncio
async def test_a_new_prompt_after_the_bound_is_accepted_and_before_it_refused(
    nodes, session_factory
):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def answers(**kwargs):
        return SupervisorResult(response="fine", persona_name="p")

    with fast_liveness():
        ctx, _gate = await running_turn_on(a, session_factory, user, conv)
        try:
            await kill_without_a_trace(a)
            refused = Viewer()
            frame = {"message": "again", "conversation_id": str(conv.id)}
            with _patched_supervisor(answers):
                start(b.runner, session_factory, user, conv.id, refused, frame)
                await idle(b.runner)
            assert [f["code"] for f in refused.of_type("error")] == ["turn_in_progress"]
            await asyncio.sleep(2.2)
            accepted = Viewer()
            with _patched_supervisor(answers):
                start(b.runner, session_factory, user, conv.id, accepted, frame)
                await idle(b.runner)
        finally:
            ctx.__exit__(None, None, None)
    assert [f["content"] for f in accepted.of_type("response")] == ["fine"]


@pytest.mark.asyncio
async def test_a_slow_turn_with_a_fresh_heartbeat_is_never_ended(nodes, session_factory):
    a, _b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    actor = Actor.from_user(user)
    with fast_liveness():
        ctx, gate = await running_turn_on(a, session_factory, user, conv)
        try:
            await asyncio.sleep(3.0)  # twice the bound: slow, but it keeps beating
            assert await end_dead_turn(user.id, conv.id) is None
            assert await stop_dead_turn(a.runner, actor, conv.id) is None
            live = await read_live_turn(user.id, conv.id)
            assert live is not None and live.status == "running"
            gate.set()
            await settled(a.runner)
        finally:
            ctx.__exit__(None, None, None)
    msgs = await _fetch_messages(session_factory, conv.id)
    assert [m.role for m in msgs] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_the_owner_publishes_a_liveness_frame_with_each_beat(nodes, session_factory):
    a, b = nodes
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    remote = Viewer()
    await b.runner.watch(user.id, conv.id, remote)
    gate = asyncio.Event()
    with patch("backend.turns.in_process.CHAT_TURN_LIVENESS_INTERVAL_SECONDS", 0.2):
        run_scripted(a, user.id, conv.id, Viewer(), scripted([], gate))
        await until(lambda: len(remote.of_type("turn_alive")) >= 2)
    gate.set()
    await idle(a.runner)
    assert conv_channel(conv.id)  # (the frames above came over its channel)


# --- the second-prompt lock, under a real race -----------------------------------------


@pytest.mark.asyncio
async def test_two_concurrent_prompts_for_one_conversation_exactly_one_is_stored(session_factory):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    barrier = asyncio.Barrier(2)

    async def store(text: str):
        async with session_factory() as db:
            conversation = await db.get(type(conv), conv.id)
            await barrier.wait()
            return await persist_user_message(db, conversation, text, with_heartbeat=True)

    results = await asyncio.gather(store("one"), store("two"), return_exceptions=True)
    stored = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, ConversationTurnInProgressError)]
    assert len(stored) == 1 and len(refused) == 1, results
    assert len(await _fetch_messages(session_factory, conv.id)) == 1


@pytest.mark.asyncio
async def test_the_chat_endpoint_on_b_ends_a_dead_turn_when_its_owner_cannot_answer_stop(
    nodes, session_factory, dev_auth
):
    from backend.db.models.identity import User
    from backend.tests.integration.test_conversation_activity import (
        QueueSocket,
        dev_user_conversation,
    )

    a, b = nodes
    user_id, conv_id = await dev_user_conversation(session_factory)
    async with session_factory() as db:
        user = await db.get(User, user_id)
    socket_b = QueueSocket()
    set_turn_runner(b.runner)
    task = asyncio.create_task(chat_module._handle_chat(socket_b, "dev", None))
    try:
        await until(lambda: len(b.runner._user_subs.get(user_id, [])) == 1)
        set_turn_runner(a.runner)
        with fast_liveness():
            conv = type("C", (), {"id": conv_id})
            ctx, _gate = await running_turn_on(a, session_factory, user, conv)
            try:
                await kill_without_a_trace(a)
                await asyncio.sleep(2.2)  # past the dead-after bound
                socket_b.inbox.put_nowait({"type": "stop", "conversation_id": str(conv_id)})
                await until(
                    lambda: [f.get("code") for f in socket_b.of_type("error")] == ["stopped"]
                )
            finally:
                ctx.__exit__(None, None, None)
        assert socket_b.of_type("turn_state")[-1]["status"] == "idle"
    finally:
        socket_b.inbox.put_nowait(None)
        await asyncio.wait_for(task, 5)
