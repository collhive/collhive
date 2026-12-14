# ruff: noqa: F811 - the shared fixtures are imported by name
"""A chat runner's connections.

A turn a runner claimed from the queue holds no pooled connection while it waits
on a model or a tool, and a runner's pool is sized from its slot cap at one
connection per ``CHAT_RUNNER_SLOTS_PER_CONNECTION`` slots (plus headroom), not
one per slot. The second test MEASURES that: a full runner (every slot busy,
each turn waiting on a slow model and slow tools between short database bursts)
on exactly the pool a ``chat`` worker would get, and reports the peak number of
connections checked out at once.
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend.constants import (
    CHAT_RUNNER_CONCURRENCY,
    CHAT_RUNNER_SLOTS_PER_CONNECTION,
    DEFAULT_DB_MAX_OVERFLOW,
    POOL_HEADROOM,
)
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.services._session import override_session_factory
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.chat_queue import intake, queue_runner
from backend.tests.fixtures.persona_access import conversation_selecting
from backend.tests.fixtures.waits import idle
from backend.tests.integration.test_detached_turns import (  # noqa: F401 - fixtures
    Viewer,
    _truncate_after,
    prompt_row,
    session_factory,
)
from backend.tests.integration.test_repeat_call_guard import _READ, _world
from backend.turns import InProcessTurnRunner, set_turn_runner

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

pytestmark = pytest.mark.usefixtures("persona_selection_held_live", "one_retry_test_doubles")


class Checkouts:
    """Live and peak pool checkouts of one engine, and a probe at chosen moments."""

    def __init__(self, engine) -> None:
        self.live = 0
        self.peak = 0
        sa.event.listen(engine.sync_engine, "checkout", self._out)
        sa.event.listen(engine.sync_engine, "checkin", self._in)

    def _out(self, *_a) -> None:
        self.live += 1
        self.peak = max(self.peak, self.live)

    def _in(self, *_a) -> None:
        self.live -= 1


def pool_of_a_chat_worker(slots: int) -> int:
    return POOL_HEADROOM + -(-slots // CHAT_RUNNER_SLOTS_PER_CONNECTION)


async def _setup(engine, n_conversations: int):
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        w, persona = await _world(s, {"get_balance": _READ})
        convs = [
            await conversation_selecting(s, w.user.id, persona.id) for _ in range(n_conversations)
        ]
        await s.commit()
    return maker, w.user, convs


@pytest.mark.asyncio
async def test_a_runner_claimed_turn_holds_no_pooled_connection_while_it_waits():
    engine = create_async_engine(ASYNC_URL)
    observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    checkouts = Checkouts(engine)
    turns = InProcessTurnRunner(4)
    set_turn_runner(turns)
    try:
        maker, user, [conv] = await _setup(engine, 1)
        violations: list[str] = []

        async def check(where: str) -> None:
            await drain_pending_writes()  # (fire-and-forget audit writes run on their own)
            if checkouts.live:
                violations.append(f"a pooled connection was checked out during {where}")
            async with observer.connect() as conn:
                idle = (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE datname = "
                            "current_database() AND state = 'idle in transaction' "
                            "AND pid <> pg_backend_pid()"
                        )
                    )
                ).scalar_one()
            if idle:
                violations.append(f"a connection was idle in transaction during {where}")

        async def mcp(base_url, server_name, tool_name, arguments, **kwargs):
            await check(f"the {tool_name} tool call")
            return {"tool": tool_name, "ok": True}

        n = [0]

        async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            await check("a model call")
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="final")])
            n[0] += 1
            if n[0] <= 2:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="get_balance", args={"n": n[0]})]
                )
            return ModelResponse(parts=[TextPart(content="final")])

        async def _resolve(model_id, _db):
            return FunctionModel(fn)

        viewer = Viewer()
        with (
            override_session_factory(maker),
            patch("backend.services.turn_heartbeat.AsyncSessionLocal", maker),
            patch("backend.services.audit.AsyncSessionLocal", maker),
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
        ):
            await intake(
                turns,
                maker,
                user,
                viewer,
                {"message": "hi", "conversation_id": str(conv.id)},
            )
            assert checkouts.live == 0
            assert await queue_runner(turns).claim_available() == 1
            await idle(turns)
            await drain_pending_writes()
        assert violations == []
        assert viewer.of_type("response"), viewer.frames
    finally:
        await turns.shutdown(0.2)
        set_turn_runner(None)
        await observer.dispose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_full_runner_on_the_chat_workers_pool_measures_its_peak_connections(capsys):
    slots = CHAT_RUNNER_CONCURRENCY
    pool_size = pool_of_a_chat_worker(slots)
    # The engine a chat worker would build: the computed pool, the default overflow.
    engine = create_async_engine(
        ASYNC_URL, pool_size=pool_size, max_overflow=DEFAULT_DB_MAX_OVERFLOW, pool_timeout=20
    )
    checkouts = Checkouts(engine)
    turns = InProcessTurnRunner(slots)
    set_turn_runner(turns)
    # Every turn waits at its first model call until all slots are claimed and
    # asserted busy, so the assertion cannot race a turn that finishes first on a
    # loaded host. The turns are then let go one permit at a time (staggered like
    # real arrivals), not as one stampede on the pool.
    permits = asyncio.Semaphore(0)
    admitted: set[int] = set()
    try:
        maker, user, convs = await _setup(engine, slots)
        n = {}

        async def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if id(messages[0]) not in admitted:
                admitted.add(id(messages[0]))
                await permits.acquire()
            await asyncio.sleep(0.4)  # the model: slow, connection-free
            if not info.function_tools:
                return ModelResponse(parts=[TextPart(content="final")])
            key = id(messages[0])
            n[key] = n.get(key, 0) + 1
            if n[key] <= 3:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="get_balance", args={"n": n[key]})]
                )
            return ModelResponse(parts=[TextPart(content="final")])

        async def _resolve(model_id, _db):
            return FunctionModel(fn)

        async def mcp(base_url, server_name, tool_name, arguments, **kwargs):
            await asyncio.sleep(0.3)  # the tool: slow, connection-free
            return {"tool": tool_name, "ok": True}

        viewers = [Viewer() for _ in convs]
        samples: list[int] = []

        async def sample() -> None:
            while True:
                samples.append(checkouts.live)
                await asyncio.sleep(0.02)

        sampler = asyncio.create_task(sample())
        with (
            override_session_factory(maker),
            patch("backend.services.turn_heartbeat.AsyncSessionLocal", maker),
            patch("backend.services.audit.AsyncSessionLocal", maker),
            patch("backend.turns.chat_runner.get_user_running_turns_limit", return_value=1000),
            patch("backend.services.chat_turn.get_user_running_turns_limit", return_value=1000),
            patch("backend.api.chat.get_user_running_turns_limit", return_value=1000),
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
        ):
            for conv, viewer in zip(convs, viewers, strict=True):
                await intake(
                    turns, maker, user, viewer, {"message": "hi", "conversation_id": str(conv.id)}
                )
            started = await queue_runner(turns).claim_available()
            assert started == slots  # every slot is busy at once
            assert turns.running_count == slots
            samples.clear()  # (the burst of claims is over; measure the turns' run)
            for _ in range(slots):
                permits.release()
                await asyncio.sleep(0.05)
            await idle(turns)
            await drain_pending_writes()
        sampler.cancel()
        assert all(v.of_type("response") for v in viewers), "a turn did not finish"
        # No turn ever waited on the pool past its timeout, and the peak stayed inside
        # pool + overflow (checkouts beyond the pool wait their turn, they do not fail).
        assert checkouts.peak <= pool_size + DEFAULT_DB_MAX_OVERFLOW
        within = sum(1 for x in samples if x <= pool_size) / max(len(samples), 1)
        with capsys.disabled():
            print(
                f"\nMEASURED chat runner pool: {slots} slots busy at once, pool_size={pool_size} "
                f"(+{DEFAULT_DB_MAX_OVERFLOW} overflow), peak connections checked out="
                f"{checkouts.peak}, mean over the run="
                f"{sum(samples) / max(len(samples), 1):.1f}, "
                f"share of samples at or under the pool={within:.0%}"
            )
    finally:
        for _ in range(slots):
            permits.release()
        await turns.shutdown(0.5)
        set_turn_runner(None)
        await engine.dispose()
