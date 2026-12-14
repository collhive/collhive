"""The ``Bus`` contract suite.

Every backend must pass the SAME tests: a second backend (Redis, later) is
added to ``BACKENDS`` and must go green here before anything above the bus
trusts it. The suite pins what ``backend/bus/protocol.py`` promises -
delivery after ``subscribe``, order within a channel, one delivery per
subscriber, a transaction-bound publish delivered only on commit and never on
rollback, ``unsubscribe``, opaque bytes, the payload limit, and the gap signal
after the listen connection was lost and came back. No table data is written:
the transaction tests run ``SELECT 1`` in the caller's session.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.bus import BusPayloadTooLargeError, conv_channel, queue_channel, user_channel
from backend.bus.memory import MemoryBus
from backend.bus.postgres import PostgresBus
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.tests.fixtures.waits import until

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
BACKENDS = ["postgres", "memory"]


@pytest_asyncio.fixture
async def maker():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture(params=BACKENDS)
async def bus(request, maker):
    if request.param == "postgres":
        instance = PostgresBus(ASYNC_URL, session_factory=maker)
    else:
        instance = MemoryBus()
    await instance.start()
    if request.param == "postgres":
        await instance.wait_connected()
    yield instance
    await instance.stop()


class Collector:
    """A subscriber callback that records what it was handed."""

    def __init__(self) -> None:
        self.payloads: list[bytes] = []

    async def __call__(self, payload: bytes) -> None:
        self.payloads.append(payload)


def channel() -> str:
    return conv_channel(uuid.uuid4())


@pytest.mark.asyncio
async def test_a_published_payload_reaches_a_subscriber(bus):
    ch, got = channel(), Collector()
    await bus.subscribe(ch, got)
    await bus.publish(ch, b"hello")
    await until(lambda: got.payloads == [b"hello"])


@pytest.mark.asyncio
async def test_payloads_are_opaque_bytes(bus):
    ch, got = channel(), Collector()
    await bus.subscribe(ch, got)
    everything = bytes(range(256)) * 4  # NUL and invalid UTF-8 included
    await bus.publish(ch, everything)
    await until(lambda: got.payloads == [everything])


@pytest.mark.asyncio
async def test_order_within_a_channel_is_the_publish_order(bus):
    ch, got = channel(), Collector()
    await bus.subscribe(ch, got)
    expected = [f"m{i:03d}".encode() for i in range(60)]
    for payload in expected:
        await bus.publish(ch, payload)
    await until(lambda: len(got.payloads) == len(expected))
    assert got.payloads == expected


@pytest.mark.asyncio
async def test_each_subscriber_gets_each_payload_once_and_channels_do_not_mix(bus):
    ch_a, ch_b = channel(), user_channel(uuid.uuid4())
    first, second, other = Collector(), Collector(), Collector()
    await bus.subscribe(ch_a, first)
    await bus.subscribe(ch_a, second)
    await bus.subscribe(ch_b, other)
    await bus.publish(ch_a, b"a1")
    await bus.publish(ch_b, b"b1")
    await bus.publish(ch_a, b"a2")
    await until(lambda: first.payloads == [b"a1", b"a2"] and second.payloads == [b"a1", b"a2"])
    await until(lambda: other.payloads == [b"b1"])
    await asyncio.sleep(0.1)
    assert first.payloads == [b"a1", b"a2"] and other.payloads == [b"b1"]


@pytest.mark.asyncio
async def test_nothing_before_subscribe_and_nothing_after_unsubscribe(bus):
    ch, got = channel(), Collector()
    await bus.publish(ch, b"before")
    await asyncio.sleep(0.1)
    await bus.subscribe(ch, got)
    await bus.publish(ch, b"during")
    await until(lambda: got.payloads == [b"during"])
    await bus.unsubscribe(ch, got)
    await bus.publish(ch, b"after")
    await asyncio.sleep(0.2)
    assert got.payloads == [b"during"]


@pytest.mark.asyncio
async def test_unsubscribing_one_subscriber_leaves_the_others(bus):
    ch, staying, leaving = channel(), Collector(), Collector()
    await bus.subscribe(ch, staying)
    await bus.subscribe(ch, leaving)
    await bus.unsubscribe(ch, leaving)
    await bus.publish(ch, b"x")
    await until(lambda: staying.payloads == [b"x"])
    assert leaving.payloads == []


@pytest.mark.asyncio
async def test_a_transaction_bound_publish_is_delivered_only_on_commit(bus, maker):
    ch, got = channel(), Collector()
    await bus.subscribe(ch, got)
    async with maker() as db:
        await db.execute(text("SELECT 1"))
        await bus.publish(ch, b"committed", session=db)
        await asyncio.sleep(0.3)
        assert got.payloads == [], "delivered before the transaction committed"
        await db.commit()
    await until(lambda: got.payloads == [b"committed"])


@pytest.mark.asyncio
async def test_a_transaction_bound_publish_is_never_delivered_on_rollback(bus, maker):
    ch, got = channel(), Collector()
    await bus.subscribe(ch, got)
    async with maker() as db:
        await db.execute(text("SELECT 1"))
        await bus.publish(ch, b"rolled back", session=db)
        await db.rollback()
    # A later publish on the same channel proves the channel works and the
    # rolled-back one is not still on its way.
    await bus.publish(ch, b"later")
    await until(lambda: got.payloads == [b"later"])
    await asyncio.sleep(0.2)
    assert got.payloads == [b"later"]


@pytest.mark.asyncio
async def test_a_rollback_does_not_swallow_the_next_transactions_publish(bus, maker):
    ch, got = channel(), Collector()
    await bus.subscribe(ch, got)
    async with maker() as db:
        await db.execute(text("SELECT 1"))
        await bus.publish(ch, b"lost", session=db)
        await db.rollback()
        await db.execute(text("SELECT 1"))
        await bus.publish(ch, b"kept", session=db)
        await db.commit()
    await until(lambda: got.payloads == [b"kept"])


@pytest.mark.asyncio
async def test_a_payload_over_the_limit_is_refused(bus):
    with pytest.raises(BusPayloadTooLargeError):
        await bus.publish(queue_channel(), b"x" * (bus.max_payload_bytes + 1))
    # ... and exactly the limit is accepted.
    got = Collector()
    await bus.subscribe(queue_channel(), got)
    await bus.publish(queue_channel(), b"y" * bus.max_payload_bytes)
    await until(lambda: len(got.payloads) == 1 and len(got.payloads[0]) == bus.max_payload_bytes)
    await bus.unsubscribe(queue_channel(), got)


@pytest.mark.asyncio
async def test_a_failing_subscriber_does_not_stop_the_others_or_the_bus(bus):
    ch, good = channel(), Collector()

    async def broken(_payload: bytes) -> None:
        raise RuntimeError("boom")

    await bus.subscribe(ch, broken)
    await bus.subscribe(ch, good)
    await bus.publish(ch, b"one")
    await bus.publish(ch, b"two")
    await until(lambda: good.payloads == [b"one", b"two"])


@pytest.mark.asyncio
async def test_after_the_listen_connection_is_lost_the_bus_reconnects_and_signals_a_gap(bus):
    ch, got = channel(), Collector()
    gaps: list[bool] = []
    bus.add_gap_listener(lambda: gaps.append(True))
    await bus.subscribe(ch, got)
    await bus.publish(ch, b"before")
    await until(lambda: got.payloads == [b"before"])

    await bus.simulate_connection_loss()
    await until(lambda: gaps == [True])
    if hasattr(bus, "wait_connected"):
        await bus.wait_connected()
    assert bus.connected
    # The subscription survived: it is listened on again, no resubscribe needed.
    await bus.publish(ch, b"after")
    await until(lambda: b"after" in got.payloads)
    assert got.payloads[0] == b"before"
