"""The frames-over-the-bus layer's integrity rules,
on the in-process bus (no database): the whole header is authenticated, an
unopenable payload never advances a stream, a user channel carries only its own
user's payloads, an answer is accepted only from the channel and owner it was
expected on, a merged chunk frame always fits one notification (CJK, accents and
newlines included), a renewed process stream never restarts at 1, a slow socket
is closed, and the bus's key is not the stored messages' key."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any
from unittest.mock import patch

import pytest

from backend.bus import conv_channel, user_channel
from backend.bus.memory import MemoryBus
from backend.services._conversations_crypto import derive_user_bus_key, derive_user_dek
from backend.turns import InProcessTurnRunner
from backend.turns import frame_bus as frame_bus_module
from backend.turns.frame_bus import KIND_CONTROL, KIND_FRAME, FrameBus, _Item


class Sink:
    def __init__(self) -> None:
        self.conv: list[tuple[UUIDLike, dict]] = []
        self.user: list[dict] = []
        self.controls: list[dict] = []

    def make(self, bus: MemoryBus) -> FrameBus:
        async def on_conv(user_id, conv_id, msg):
            self.controls.append(msg)

        async def on_user(user_id, msg):
            self.controls.append(msg)

        return FrameBus(
            bus,
            deliver_conv=lambda u, c, f, x: self.conv.append((c, f)),
            deliver_user=lambda u, f, x: self.user.append(f),
            on_conv_control=on_conv,
            on_user_control=on_user,
        )


UUIDLike = Any


async def sealed(fb: FrameBus, channel: str, item: _Item, n: int) -> bytes:
    return await fb._build(channel, item, n)


def frame_item(user: uuid.UUID, conv: uuid.UUID, body: dict, *, kind: str = KIND_FRAME) -> _Item:
    return _Item(kind, user, "stream-a", body, None, conv)


def tampered(raw: bytes, **changes: Any) -> bytes:
    env = json.loads(raw)
    env.update(changes)
    return json.dumps(env).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [{"k": "c"}, {"x": "someone-else"}, {"s": "stream-b"}, {"v": 2}],
)
async def test_an_altered_header_does_not_open_and_does_not_move_the_stream(change):
    sink = Sink()
    fb = sink.make(MemoryBus())
    user, conv = uuid.uuid4(), uuid.uuid4()
    channel = conv_channel(conv)
    raw = await sealed(fb, channel, frame_item(user, conv, {"type": "x", "n": 1}), 1)

    await fb._receive(channel, tampered(raw, **change))
    assert sink.conv == [] and fb._seen == {}

    # The untouched payload, afterwards, is still number 1 of its stream.
    await fb._receive(channel, raw)
    assert [f["n"] for _c, f in sink.conv] == [1]


@pytest.mark.asyncio
async def test_a_changed_sequence_number_or_owner_does_not_open():
    sink = Sink()
    fb = sink.make(MemoryBus())
    user, conv = uuid.uuid4(), uuid.uuid4()
    channel = conv_channel(conv)
    raw = await sealed(fb, channel, frame_item(user, conv, {"type": "x"}), 1)
    await fb._receive(channel, tampered(raw, n=2))
    await fb._receive(channel, tampered(raw, u=str(uuid.uuid4())))
    assert sink.conv == [] and fb._seen == {}


@pytest.mark.asyncio
async def test_an_unopenable_payload_never_advances_the_sequence():
    sink = Sink()
    fb = sink.make(MemoryBus())
    user, conv = uuid.uuid4(), uuid.uuid4()
    channel = conv_channel(conv)
    good = [await sealed(fb, channel, frame_item(user, conv, {"n": i}), i) for i in (1, 2, 3)]
    # Garbage claiming to be number 3 arrives first: it must not make 1 and 2 look old.
    await fb._receive(channel, tampered(good[2], d="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"))
    for raw in good:
        await fb._receive(channel, raw)
    assert [f["n"] for _c, f in sink.conv] == [1, 2, 3]


@pytest.mark.asyncio
async def test_a_user_channel_carries_only_its_own_users_payloads():
    sink = Sink()
    fb = sink.make(MemoryBus())
    owner, other = uuid.uuid4(), uuid.uuid4()
    channel = user_channel(owner)
    # A payload perfectly sealed - for ANOTHER user - on this user's channel.
    foreign = _Item(KIND_FRAME, other, "p", {"type": "conversation_deleted"}, None, None)
    await fb._receive(channel, await sealed(fb, channel, foreign, 1))
    assert sink.user == [] and fb._seen == {}
    mine = _Item(KIND_FRAME, owner, "p", {"type": "conversation_deleted"}, None, None)
    await fb._receive(channel, await sealed(fb, channel, mine, 1))
    assert len(sink.user) == 1


@pytest.mark.asyncio
async def test_an_answer_is_accepted_only_from_the_channel_and_owner_it_was_expected_on():
    sink = Sink()
    fb = sink.make(MemoryBus())
    user, other, conv = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    async def answer(channel: str, owner: uuid.UUID, conversation: uuid.UUID | None, n: int):
        item = _Item(
            KIND_CONTROL, owner, f"s{n}", {"rid": "r1", "from": "x", "ok": True}, None, conversation
        )
        await fb._receive(channel, await sealed(fb, channel, item, 1))

    waiter = fb.expect("r1", user)
    await answer(user_channel(other), other, None, 1)  # another user's channel
    await answer(conv_channel(conv), user, conv, 2)  # the right user, the wrong channel
    assert not waiter.done()
    await answer(user_channel(user), user, None, 3)
    assert waiter.done() and waiter.result()["ok"] is True

    conv_waiter = fb.expect("r2", user, conv)
    item = _Item(KIND_CONTROL, user, "s4", {"rid": "r2", "from": "x"}, None, None)
    await fb._receive(user_channel(user), await sealed(fb, user_channel(user), item, 1))
    assert not conv_waiter.done()


@pytest.mark.asyncio
async def test_merged_chunks_of_cjk_accents_and_newlines_stay_inline():
    bus = MemoryBus()
    sink = Sink()
    fb = sink.make(bus)
    user, conv = uuid.uuid4(), uuid.uuid4()
    channel = conv_channel(conv)
    seen: list[bytes] = []

    async def record(payload: bytes) -> None:
        seen.append(payload)

    await bus.subscribe(channel, record)
    samples = {
        "cjk": "你好世界" * 8,
        "accents": "café crème brûlée naïve " * 3,
        "newlines": "line\n" * 20,
    }
    for name, piece in samples.items():
        offset = 0
        total = ""
        before = len(seen)
        for _ in range(400):
            fb.publish_conv(
                user,
                conv,
                {"type": "text_chunk", "turn_id": name, "content": piece, "offset": offset},
            )
            offset += len(piece)
            total += piece
        await asyncio.wait_for(fb._outbound[channel].idle.wait(), 10)
        await asyncio.sleep(0.05)
        new = seen[before:]
        envelopes = [json.loads(p) for p in new]
        assert envelopes and all("p" not in e for e in envelopes), name  # none spilled to a row
        assert all(len(p) <= bus.max_payload_bytes for p in new), name
        assert len(new) < 400, name  # and they were merged
    assert fb.chunk_budget <= 4096


@pytest.mark.asyncio
async def test_a_renewed_process_stream_never_restarts_at_one():
    bus = MemoryBus()
    sink = Sink()
    fb = sink.make(bus)
    user = uuid.uuid4()
    first_sid = fb.process_sid
    with patch.object(frame_bus_module, "SEQ_STREAMS_MAX", 3):
        convs = [uuid.uuid4() for _ in range(6)]
        for conv in convs:
            fb._next_seq(conv_channel(conv), fb.process_sid)
        assert fb.process_sid != first_sid  # evicted: a new stream, not a restart at 1
        sid = fb.process_sid
    # A frame queued under the old sid is sent under the current one.
    item = _Item(KIND_FRAME, user, first_sid, {"type": "x"}, None, convs[0])
    await fb._send(conv_channel(convs[0]), item)
    assert item.sid == sid


class SlowSocket:
    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.closed: list[int] = []

    async def send(self, frame: dict) -> None:
        await asyncio.sleep(self.delay)

    async def close(self, code: int) -> None:
        self.closed.append(code)


@pytest.mark.asyncio
async def test_a_socket_dropped_for_being_slow_is_closed_with_1011():
    runner = InProcessTurnRunner(2, bus=MemoryBus())
    user = uuid.uuid4()
    full = SlowSocket(3600)
    await runner.subscribe_user(user, full)
    with patch("backend.turns.in_process.BUS_SUBSCRIBER_OUTBOX_SIZE", 3):
        # (the pump is created with the size patched)
        runner._pumps.clear()
        for i in range(50):
            runner.publish_user(user, {"type": "conversation_deleted", "conversation_id": str(i)})
        for _ in range(100):
            if full.closed:
                break
            await asyncio.sleep(0.05)
    assert full.closed == [1011]
    assert user not in runner._user_subs

    stuck = SlowSocket(3600)
    await runner.subscribe_user(user, stuck)
    with patch("backend.turns.in_process.SUBSCRIBER_SEND_TIMEOUT_SECONDS", 0.1):
        runner.publish_user(user, {"type": "conversation_deleted", "conversation_id": "x"})
        for _ in range(100):
            if stuck.closed:
                break
            await asyncio.sleep(0.05)
    assert stuck.closed == [1011]
    await runner.shutdown(0.1)


def test_the_bus_key_is_not_the_stored_messages_key():
    user = uuid.uuid4()
    assert derive_user_bus_key(user).hex() != derive_user_dek(user)
    assert len(derive_user_bus_key(user)) == 32
    assert derive_user_bus_key(user) != derive_user_bus_key(uuid.uuid4())
