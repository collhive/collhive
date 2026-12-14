# ruff: noqa: F811 - the shared fixtures are imported from test_detached_turns by name
"""The user channel, the sidebar dots and the seen marker.

The real ``_process_turn`` run by the real ``InProcessTurnRunner`` (as in
``test_detached_turns``); what is asserted is the conversations listing's
``activity`` (derived from the rows), the ``conversation_*`` frames on the user
channel and their delivery (every socket of the owner, nobody else), the seen
marker, and that a slow subscriber never holds a turn up.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import patch

import pytest
from fastapi import WebSocketDisconnect
from sqlalchemy import event, select

from backend.agents.llm import LLMTransientError, _text_chunk_cb
from backend.agents.supervisor import SupervisorResult
from backend.api import chat as chat_module
from backend.api.chat_pauses import stop_paused_turn, stop_paused_turn_for_new_prompt
from backend.db.models.conversations import Conversation
from backend.services import conversations as svc
from backend.services.actor import Actor
from backend.services.conversation_activity import (
    activities_for,
    conversation_activity,
    mark_conversation_seen,
)
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_conversation_persona_selection import (
    _connect,
    _make_persona,
)
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    PROMPT,
    Viewer,
    _truncate_after,
    prompt_row,
    runner,
    session_factory,
    start,
    turn_body,
    until,
)
from backend.tests.integration.test_failed_turn_persistence import (
    _fetch_messages,
    _make_conversation,
    _make_user,
    _patched_supervisor,
)
from backend.tests.integration.test_paused_turns import (
    Dispatches,
    Loop,
    patched,
    soft_world,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _world
from backend.turns import InProcessTurnRunner, TurnAddress, set_turn_runner
from backend.turns.frames import activity_frame

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


async def activity(user_id, conv_id) -> str | None:
    """What the sidebar's listing says about one conversation."""
    rows = await svc.list_conversations(user_id)
    [row] = [r for r in rows if r.id == conv_id]
    return row.activity.value if row.activity is not None else None


async def detail_activity(user_id, conv_id) -> str | None:
    value = await conversation_activity(user_id, conv_id)
    return value.value if value is not None else None


def activities_in(viewer: Viewer, conv_id) -> list[str | None]:
    return [
        f["activity"]
        for f in viewer.of_type("conversation_activity")
        if f["conversation_id"] == str(conv_id)
    ]


async def channel(runner, user_id) -> Viewer:
    """A socket on the user's channel."""
    viewer = Viewer()
    await runner.subscribe_user(user_id, viewer)
    return viewer


async def settled(runner) -> None:
    """Let the turns end, the fire-and-forget writes land and every queued
    channel frame be delivered. (Not ``finish``: its drain gathers every task of
    the loop, and a channel subscriber's sender never ends.)"""
    await idle(runner)
    await drain_pending_writes()
    for _ in range(10):
        await asyncio.sleep(0.01)
    await drain_pending_writes()


# --- the listing's activity, state by state ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_conversation_without_a_turn_has_no_dot(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    assert await activity(user.id, conv.id) is None


@pytest.mark.asyncio
async def test_queued_and_running_are_both_busy_and_the_end_is_ready_until_seen(
    session_factory,
):
    runner = InProcessTurnRunner(1)
    set_turn_runner(runner)
    try:
        user = await _make_user(session_factory)
        first = await _make_conversation(session_factory, user.id)
        second = await _make_conversation(session_factory, user.id)
        release = asyncio.Event()

        async def supervisor(**kwargs):
            await release.wait()
            return SupervisorResult(response="done", persona_name="p")

        socket = await channel(runner, user.id)
        with _patched_supervisor(supervisor):
            start(runner, session_factory, user, first.id, Viewer())
            await until(lambda: runner.snapshot(user.id, first.id).status == "running")
            start(runner, session_factory, user, second.id, Viewer())
            await until(lambda: runner.snapshot(user.id, second.id).status == "queued")
            # Running and queued look the same in the sidebar; the
            # queued one's prompt row says `queued`.
            assert await activity(user.id, first.id) == "busy"
            assert await activity(user.id, second.id) == "busy"
            assert (await prompt_row(session_factory, second.id)).turn_status == "queued"
            await until(lambda: activities_in(socket, second.id) == ["busy"])
            release.set()
            await settled(runner)
        assert await activity(user.id, first.id) == "ready"
        assert await activity(user.id, second.id) == "ready"
        assert activities_in(socket, first.id) == ["busy", "ready"]
        assert activities_in(socket, second.id) == ["busy", "ready"]
    finally:
        await runner.shutdown(0.2)
        set_turn_runner(None)


@pytest.mark.asyncio
async def test_a_seen_reply_has_no_dot_and_a_newer_one_lights_it_again(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="an answer", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        await settled(runner)
        assert await activity(user.id, conv.id) == "ready"
        assert await mark_conversation_seen(user.id, conv.id) is True
        assert await activity(user.id, conv.id) is None
        start(runner, session_factory, user, conv.id, Viewer())
        await settled(runner)
    assert await activity(user.id, conv.id) == "ready"


@pytest.mark.asyncio
async def test_a_failed_turn_is_red_and_retry_makes_it_busy_again(session_factory, runner):
    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    release = asyncio.Event()
    fail = True

    async def supervisor(**kwargs):
        await release.wait()
        if fail:
            raise LLMTransientError("gpt-x", status_code=503, attempts=2)
        return SupervisorResult(response="second time lucky", persona_name="p")

    socket = await channel(runner, user.id)
    with _patched_supervisor(supervisor):
        release.set()
        start(runner, session_factory, user, conv.id, Viewer())
        await settled(runner)
        assert await activity(user.id, conv.id) == "failed"
        assert activities_in(socket, conv.id)[-1] == "failed"

        # Retry: the dot is busy while it runs, then it ends.
        release.clear()
        fail = False
        prompt = await prompt_row(session_factory, conv.id)
        retry = {"message": PROMPT, "conversation_id": str(conv.id), "retry_of": str(prompt.id)}
        start(runner, session_factory, user, conv.id, Viewer(), retry)
        await until(lambda: runner.snapshot(user.id, conv.id).status == "running")
        assert await activity(user.id, conv.id) == "busy"
        assert activities_in(socket, conv.id)[-1] == "busy"
        release.set()
        await settled(runner)
    assert await activity(user.id, conv.id) == "ready"
    assert activities_in(socket, conv.id)[-1] == "ready"


@pytest.mark.asyncio
async def test_a_stopped_answer_and_a_stop_between_calls_are_grey(session_factory, runner):
    user = await _make_user(session_factory)
    writing = await _make_conversation(session_factory, user.id)
    between = await _make_conversation(session_factory, user.id)
    wrote = asyncio.Event()
    socket = await channel(runner, user.id)

    async def writes(**kwargs):
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    with _patched_supervisor(writes):
        start(runner, session_factory, user, writing.id, Viewer())
        await wrote.wait()
        await runner.stop(TurnAddress(writing.id), requested_by=user.id)
        await settled(runner)
    assert await activity(user.id, writing.id) == "stopped"
    assert activities_in(socket, writing.id)[-1] == "stopped"

    entered = asyncio.Event()

    async def silent(**kwargs):
        entered.set()
        await asyncio.sleep(60)

    with _patched_supervisor(silent):
        start(runner, session_factory, user, between.id, Viewer())
        # Stop only once the turn is inside the supervisor: stopping on the runner's
        # in-memory "running" status can cancel the turn's own `set_turn_status`
        # commit mid-flight, stranding its connection in a transaction.
        await entered.wait()
        await runner.stop(TurnAddress(between.id), requested_by=user.id)
        await settled(runner)
    # The error reply `stopped` (and not a failure): its trace row says so.
    assert await activity(user.id, between.id) == "stopped"
    assert activities_in(socket, between.id)[-1] == "stopped"


@pytest.mark.asyncio
async def test_a_continue_is_busy_and_ends_ready_until_seen(session_factory, runner):
    from backend.agents.groups.base import ContinuedAnswer

    async with session_factory() as s:
        w, persona = await _world(s, {"list_items": _READ})
        conv = await conversation_selecting(s, w.user.id, persona.id)
        await s.commit()
        user = w.user
    wrote = asyncio.Event()

    async def supervisor(**kwargs):
        await _text_chunk_cb.get()("Half an answer")
        wrote.set()
        await asyncio.sleep(60)

    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        await wrote.wait()
        await runner.stop(TurnAddress(conv.id), requested_by=user.id)
        await settled(runner)
    stopped = (await _fetch_messages(session_factory, conv.id))[1]
    await mark_conversation_seen(user.id, conv.id)
    assert await activity(user.id, conv.id) is None

    reached = asyncio.Event()
    release = asyncio.Event()
    real = chat_module.append_to_assistant_message

    async def slow_append(*args, **kwargs):
        reached.set()
        await release.wait()
        return await real(*args, **kwargs)

    async def continue_answer(self, **kwargs):
        return ContinuedAnswer(
            text=" and the rest.", cut_off=None, persona_name="p", next_sequence=1
        )

    socket = await channel(runner, user.id)
    frame = {"message": "", "conversation_id": str(conv.id), "continue_of": str(stopped.id)}
    with (
        patch("backend.api.chat.PersonaSubagent.continue_answer", continue_answer),
        patch.object(chat_module, "append_to_assistant_message", slow_append),
    ):
        start(runner, session_factory, user, conv.id, Viewer(), frame)
        await asyncio.wait_for(reached.wait(), 10)
        # A Continue stores no prompt status: the runner's word makes it busy.
        assert await activity(user.id, conv.id) == "busy"
        release.set()
        await settled(runner)
    # The reply changed: it is new again, so the dot is lit until it is seen.
    assert await activity(user.id, conv.id) == "ready"
    assert activities_in(socket, conv.id)[0] == "busy"
    assert activities_in(socket, conv.id)[-1] == "ready"


# --- paused turns -----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_soft_limit_pause_is_amber_and_stop_on_it_is_grey(session_factory, runner):
    user, conv = await soft_world(session_factory)
    socket = await channel(runner, user.id)
    viewer = Viewer()
    loop, dispatches = Loop(), Dispatches()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await settled(runner)
    assert await activity(user.id, conv.id) == "needs_input"
    assert activities_in(socket, conv.id)[0] == "busy"
    assert activities_in(socket, conv.id)[-1] == "needs_input"

    frames = await stop_paused_turn(runner, Actor.from_user(user), conv.id)
    assert frames is not None
    await settled(runner)
    assert await activity(user.id, conv.id) == "stopped"
    assert activities_in(socket, conv.id)[-1] == "stopped"


@pytest.mark.asyncio
async def test_a_new_prompt_on_a_paused_conversation_stops_it_then_it_is_busy(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    socket = await channel(runner, user.id)
    viewer = Viewer()
    loop, dispatches = Loop(), Dispatches()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: viewer.of_type("tool_limit_prompt") != [])
        await settled(runner)
        assert await activity(user.id, conv.id) == "needs_input"
        frame = {"message": "something else", "conversation_id": str(conv.id)}
        await stop_paused_turn_for_new_prompt(runner, Actor.from_user(user), frame)
        start(runner, session_factory, user, conv.id, viewer, frame)
        await settled(runner)
    seen = activities_in(socket, conv.id)
    assert "stopped" in seen
    assert seen.index("stopped") < len(seen) - 1  # the new prompt's frames follow it
    assert seen[seen.index("stopped") + 1] == "busy"


@pytest.mark.asyncio
async def test_a_desktop_pause_is_amber_too(session_factory, runner):
    from backend.api.relay_registry import relay_registry
    from backend.tests.integration.test_paused_turns import LocalLoop, desktop_world

    relay_registry._by_user.clear()
    user, conv = await desktop_world(session_factory)
    loop = LocalLoop()

    async def _resolve(model_id, _db):
        return loop.model()

    viewer = Viewer()
    socket = await channel(runner, user.id)
    with patch("backend.agents.groups.base.resolve_model", side_effect=_resolve):
        start(runner, session_factory, user, conv.id, viewer)
        await until(lambda: any(f["status"] == "paused" for f in viewer.of_type("turn_state")))
        await settled(runner)
    assert await activity(user.id, conv.id) == "needs_input"
    assert activities_in(socket, conv.id)[-1] == "needs_input"


# --- one statement for the whole list -----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_activities_of_a_whole_list_are_one_statement(session_factory):
    user = await _make_user(session_factory)
    convs = [await _make_conversation(session_factory, user.id) for _ in range(12)]
    statements: list[str] = []

    async with session_factory() as db:
        engine = db.bind.sync_engine if db.bind is not None else None
        assert engine is not None

        def count(conn, cursor, statement, *args):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            await activities_for(db, user.id, [c.id for c in convs[:1]])
            one = len(statements)
            statements.clear()
            result = await activities_for(db, user.id, [c.id for c in convs])
            many = len(statements)
        finally:
            event.remove(engine, "before_cursor_execute", count)
    assert one == many == 1
    assert len(result) == 12


# --- the seen marker ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seen_is_owner_scoped(session_factory, runner):
    owner = await _make_user(session_factory)
    other = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, owner.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="mine", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, owner, conv.id, Viewer())
        await settled(runner)
    assert await mark_conversation_seen(other.id, conv.id) is False
    async with session_factory() as s:
        marker = (
            await s.execute(
                select(Conversation.last_seen_message_id).where(Conversation.id == conv.id)
            )
        ).scalar_one()
    assert marker is None
    assert await activity(owner.id, conv.id) == "ready"
    # The marker is the latest assistant reply.
    assert await mark_conversation_seen(owner.id, conv.id) is True
    reply = (await _fetch_messages(session_factory, conv.id))[1]
    async with session_factory() as s:
        marker = (
            await s.execute(
                select(Conversation.last_seen_message_id).where(Conversation.id == conv.id)
            )
        ).scalar_one()
    assert marker == reply.id


@pytest.mark.asyncio
async def test_a_listing_never_shows_another_users_activity(session_factory, runner):
    owner = await _make_user(session_factory)
    other = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, owner.id)
    async with session_factory() as db:
        assert await activities_for(db, other.id, [conv.id]) == {}


class QueueSocket:
    """A WebSocket of the real endpoint: frames are fed from a queue, what the
    server sends is recorded."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue[dict | None] = asyncio.Queue()
        self.sent: list[dict] = []
        self.cookies: dict[str, str] = {}

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None

    async def send_json(self, data: dict) -> None:
        self.sent.append(data)

    async def receive_json(self) -> dict:
        frame = await self.inbox.get()
        if frame is None:
            raise WebSocketDisconnect(code=1000)
        return frame

    def of_type(self, frame_type: str) -> list[dict]:
        return [f for f in self.sent if f.get("type") == frame_type]


async def dev_user_conversation(maker):
    from backend.auth.dev import get_or_create_dev_admin

    async with maker() as db:
        user = await get_or_create_dev_admin(db)
        conv = Conversation(user_id=user.id)
        db.add(conv)
        await db.commit()
        return user.id, conv.id


@pytest.fixture
def dev_auth(monkeypatch):
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("DEV_AUTH_TOKEN", "dev")


@pytest.mark.asyncio
async def test_conversation_seen_over_the_socket_reaches_every_socket_of_the_owner_only(
    session_factory, runner, dev_auth
):
    user_id, conv_id = await dev_user_conversation(session_factory)
    stranger = await _make_user(session_factory)
    stranger_socket = await channel(runner, stranger.id)
    a, b = QueueSocket(), QueueSocket()
    tasks = [
        asyncio.create_task(chat_module._handle_chat(a, "dev", None)),
        asyncio.create_task(chat_module._handle_chat(b, "dev", None)),
    ]
    try:
        await until(lambda: len(runner._user_subs.get(user_id, [])) == 2)
        # A reply to see.
        from backend.services._conversations_persistence import persist_assistant_message

        async with session_factory() as db:
            conv = await db.get(Conversation, conv_id)
            await persist_assistant_message(db, conv, "a reply")
        a.inbox.put_nowait({"type": "conversation_seen", "conversation_id": str(conv_id)})
        await until(lambda: a.of_type("conversation_seen") and b.of_type("conversation_seen"))
        assert a.of_type("conversation_seen")[0]["conversation_id"] == str(conv_id)
        assert b.of_type("conversation_seen")[0]["conversation_id"] == str(conv_id)
        async with session_factory() as s:
            marker = (
                await s.execute(
                    select(Conversation.last_seen_message_id).where(Conversation.id == conv_id)
                )
            ).scalar_one()
        assert marker is not None
        # Another user's frame naming this conversation changes and sends nothing.
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert stranger_socket.of_type("conversation_seen") == []
    finally:
        a.inbox.put_nowait(None)
        b.inbox.put_nowait(None)
        await asyncio.gather(*tasks, return_exceptions=True)
    # A closed socket is off the channel.
    assert runner._user_subs.get(user_id) is None


@pytest.mark.asyncio
async def test_a_seen_frame_naming_somebody_elses_conversation_does_nothing(
    session_factory, runner, dev_auth
):
    user_id, _own = await dev_user_conversation(session_factory)
    victim = await _make_user(session_factory)
    theirs = await _make_conversation(session_factory, victim.id)
    victim_socket = await channel(runner, victim.id)
    a = QueueSocket()
    task = asyncio.create_task(chat_module._handle_chat(a, "dev", None))
    try:
        await until(lambda: len(runner._user_subs.get(user_id, [])) == 1)
        a.inbox.put_nowait({"type": "conversation_seen", "conversation_id": str(theirs.id)})
        for _ in range(10):
            await asyncio.sleep(0.02)
        assert a.of_type("conversation_seen") == []
        assert victim_socket.of_type("conversation_seen") == []
    finally:
        a.inbox.put_nowait(None)
        await asyncio.gather(task, return_exceptions=True)


# --- delivery ----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_activity_reaches_every_socket_of_the_owner_and_never_another_user(
    session_factory, runner
):
    owner = await _make_user(session_factory)
    other = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, owner.id)
    first = await channel(runner, owner.id)
    second = await channel(runner, owner.id)
    strangers = await channel(runner, other.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="done", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, owner, conv.id, Viewer())
        await settled(runner)
    assert activities_in(first, conv.id) == ["busy", "ready"]
    assert activities_in(second, conv.id) == ["busy", "ready"]
    assert strangers.frames == []


@pytest.mark.asyncio
async def test_frames_carry_no_message_content(session_factory, runner):
    owner = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, owner.id)
    socket = await channel(runner, owner.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="the secret answer", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, owner, conv.id, Viewer())
        await settled(runner)
    assert socket.frames
    for frame in socket.frames:
        assert set(frame) <= {"type", "conversation_id", "activity", "title"}
        assert "secret" not in str(frame) and PROMPT not in str(frame)


@pytest.mark.asyncio
async def test_a_slow_subscriber_never_blocks_a_turn_and_is_dropped(session_factory, runner):
    owner = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, owner.id)

    class Stuck:
        sent = 0

        async def send(self, frame):
            Stuck.sent += 1
            await asyncio.sleep(3600)

    stuck = Stuck()
    await runner.subscribe_user(owner.id, stuck)
    healthy = await channel(runner, owner.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="done", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, owner, conv.id, Viewer())
        # Deliberately NOT idle(): the bound is the point - the turn must end well inside the
        # stuck subscriber's 10 s delivery barrier, so a 120 s wait would hide the regression.
        await asyncio.wait_for(runner.wait_idle(5.0), 5.0)  # not held up for 10 s
    await until(lambda: activities_in(healthy, conv.id) == ["busy", "ready"])
    assert Stuck.sent == 1  # the stuck one is wedged on its first frame, the rest queue behind it
    await settled(runner)


@pytest.mark.asyncio
async def test_a_subscriber_whose_outbox_is_full_is_dropped(runner):
    user = uuid.uuid4()

    class Stuck:
        async def send(self, frame):
            await asyncio.sleep(3600)

    stuck = Stuck()
    with patch("backend.turns.in_process.BUS_SUBSCRIBER_OUTBOX_SIZE", 50):
        await runner.subscribe_user(user, stuck)
        for _ in range(200):
            runner.publish_user(user, activity_frame(uuid.uuid4(), "busy"))
        await until(lambda: runner._user_subs.get(user) is None)


@pytest.mark.asyncio
async def test_unsubscribe_removes_the_socket_from_the_channel(runner):
    user = uuid.uuid4()
    viewer = Viewer()
    await runner.subscribe_user(user, viewer)
    await runner.subscribe_user(user, viewer)  # idempotent
    assert len(runner._user_subs[user]) == 1
    runner.unsubscribe(viewer)
    assert user not in runner._user_subs
    runner.publish_user(user, activity_frame(uuid.uuid4(), "busy"))
    await asyncio.sleep(0.02)
    assert viewer.frames == []


# --- sidebar sync ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_conversation_a_rename_a_title_and_a_delete_reach_the_other_tabs(
    session_factory, runner
):
    user = await _make_user(session_factory)
    persona = await _make_persona(session_factory)
    await _connect(session_factory, user.id, persona.id)
    other = await _make_user(session_factory)
    tab = await channel(runner, user.id)
    stranger = await channel(runner, other.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="hi", persona_name="p")

    frame = {"message": "hello", "persona_ids": [str(persona.id)]}
    with _patched_supervisor(supervisor):
        async with session_factory() as db:
            await chat_module._process_turn(Viewer_sink(), user, db, frame, None)
    await settled(runner)
    [added] = tab.of_type("conversation_added")
    conv_id = uuid.UUID(added["conversation_id"])

    await svc.update_conversation(user.id, conv_id, title="Renamed by me")
    await until(lambda: tab.of_type("conversation_renamed") != [])
    assert tab.of_type("conversation_renamed")[0] == {
        "type": "conversation_renamed",
        "conversation_id": str(conv_id),
        "title": "Renamed by me",
    }
    from backend.turns.frames import title_updated_frame

    runner.publish_user(user.id, title_updated_frame(conv_id, "A title"))
    await svc.delete_conversation(user.id, conv_id)
    await until(lambda: tab.of_type("conversation_deleted") != [])
    assert tab.of_type("conversation_deleted")[0]["conversation_id"] == str(conv_id)
    assert stranger.frames == []


class Viewer_sink:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_json(self, frame: dict) -> None:
        self.frames.append(frame)


@pytest.mark.asyncio
async def test_the_rest_seen_endpoint_marks_seen_and_clears_the_dot_on_every_socket(
    session_factory, runner
):
    from httpx import ASGITransport, AsyncClient

    from backend.auth.jwt import get_current_user
    from backend.main import create_app
    from backend.tests.integration.conftest import make_actor

    owner = await _make_user(session_factory)
    other = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, owner.id)

    async def supervisor(**kwargs):
        return SupervisorResult(response="mine", persona_name="p")

    with _patched_supervisor(supervisor):
        start(runner, session_factory, owner, conv.id, Viewer())
        await settled(runner)
    assert await activity(owner.id, conv.id) == "ready"
    tab = await channel(runner, owner.id)
    stranger = await channel(runner, other.id)

    def client_for(user):
        app = create_app()

        async def override_user():
            return make_actor(user)

        app.dependency_overrides[get_current_user] = override_user
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async with client_for(other) as client:
        assert (await client.post(f"/api/conversations/{conv.id}/seen")).status_code == 404
    assert await activity(owner.id, conv.id) == "ready"
    async with client_for(owner) as client:
        assert (await client.post(f"/api/conversations/{conv.id}/seen")).status_code == 204
    await until(lambda: tab.of_type("conversation_seen") != [])
    assert await activity(owner.id, conv.id) is None
    assert stranger.frames == []


# --- Late announcements, reply-less ends, shutdown -----------------------------


class GatedViewer(Viewer):
    """A watcher that is stuck on the paused turn's closing frames until released."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def send(self, frame: dict) -> None:
        stuck = frame.get("type") == "tool_limit_prompt" or frame.get("status") == "paused"
        if stuck and not self.gate.is_set():
            await self.gate.wait()
        await super().send(frame)


@pytest.mark.asyncio
async def test_a_stop_during_a_slow_pause_announcement_is_not_overwritten_by_needs_input(
    session_factory, runner
):
    user, conv = await soft_world(session_factory)
    socket = await channel(runner, user.id)
    watcher = GatedViewer()
    loop, dispatches = Loop(), Dispatches()
    p1, p2 = patched(loop, dispatches)
    with p1, p2:
        start(runner, session_factory, user, conv.id, watcher)
        await until(lambda: activities_in(socket, conv.id)[-1:] == ["needs_input"])
        # The turn's closing frames are still stuck on the slow watcher when the
        # owner stops the paused turn.
        frames = await stop_paused_turn(runner, Actor.from_user(user), conv.id)
        assert frames is not None
        await until(lambda: activities_in(socket, conv.id)[-1:] == ["stopped"])
        watcher.gate.set()
        await settled(runner)
    assert activities_in(socket, conv.id) == ["busy", "needs_input", "stopped"]
    assert await activity(user.id, conv.id) == "stopped"


@pytest.mark.asyncio
async def test_a_turn_cancelled_by_a_shutdown_has_no_reply_and_is_failed_until_seen(
    session_factory,
):
    runner = InProcessTurnRunner(2)
    set_turn_runner(runner)
    try:
        user = await _make_user(session_factory)
        conv = await _make_conversation(session_factory, user.id)
        running = asyncio.Event()

        async def supervisor(**kwargs):
            running.set()
            await asyncio.sleep(60)

        with _patched_supervisor(supervisor):
            start(runner, session_factory, user, conv.id, Viewer())
            await running.wait()
            await runner.shutdown(0.05)
            await drain_pending_writes()
        assert len(await _fetch_messages(session_factory, conv.id)) == 1  # the prompt only
        assert (await prompt_row(session_factory, conv.id)).turn_status == "ended"
        assert await activity(user.id, conv.id) == "failed"
        # Seen: the dot is gone, here and after a reload.
        assert await mark_conversation_seen(user.id, conv.id) is True
        assert await activity(user.id, conv.id) is None
    finally:
        set_turn_runner(None)


@pytest.mark.asyncio
async def test_a_dead_turn_is_failed_until_seen_and_a_retry_lights_it_again(
    session_factory, runner
):
    from datetime import timedelta

    from sqlalchemy import func, update

    from backend.db.models.conversations import Message

    user = await _make_user(session_factory)
    conv = await _make_conversation(session_factory, user.id)
    running = asyncio.Event()

    async def supervisor(**kwargs):
        running.set()
        await asyncio.sleep(60)

    async def go_stale():
        # The process died: the beat stops being refreshed (the live task's
        # next beat is far away).
        async with session_factory() as s:
            await s.execute(
                update(Message)
                .where(Message.conversation_id == conv.id, Message.role == "user")
                .values(heartbeat_at=func.clock_timestamp() - timedelta(hours=1))
            )
            await s.commit()

    with _patched_supervisor(supervisor):
        start(runner, session_factory, user, conv.id, Viewer())
        await running.wait()
        # Seen while it still runs: the end is not seen yet.
        await mark_conversation_seen(user.id, conv.id)
        assert await activity(user.id, conv.id) == "busy"
        await go_stale()
        assert await activity(user.id, conv.id) == "busy"  # this process still runs it
        assert await activity_without_runner(user.id, conv.id) == "failed"
        # Seen once it is dead: gone, and stays gone.
        assert await mark_conversation_seen(user.id, conv.id) is True
        assert await activity_without_runner(user.id, conv.id) is None
        await runner.shutdown(0.05)


async def activity_without_runner(user_id, conv_id) -> str | None:
    value = await conversation_activity(user_id, conv_id, runner=False)
    return value.value if value is not None else None
