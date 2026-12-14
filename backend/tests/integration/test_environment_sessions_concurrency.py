"""Execution-environment sessions under concurrency.

Real committed transactions on separate connections (no ``db`` fixture):
the ceilings hold when starts race — the environment row's ``FOR UPDATE``
for one environment's count, the advisory lock for the global count — and
two calls of one owner meet at the partial unique index, the second waiting
for the first's sandbox instead of starting another.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend import orchestrator
from backend.constants import ENVIRONMENT_SESSION_WAIT_POLL_SECONDS
from backend.db.models.environments import EnvironmentSession
from backend.environments import dispatch
from backend.environments.context import SessionOwner, environment_status_cb, session_owner
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import environment_sessions as sessions
from backend.services import execution_environments as environments_svc
from backend.tests.fixtures.environment_sessions import SessionRunner, render_tool, use_runner
from backend.tests.integration.conftest import clean_committed_world, make_actor
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from backend.tests.integration.test_user_personas_service import make_user


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    yield
    await clean_committed_world()


async def _committed_world(runner: SessionRunner, *, environments: int, **env_values):
    engine = create_async_engine(ASYNC_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        admin = await make_user(s, is_admin=True)
        user = await make_user(s)
        await s.commit()
    envs = []
    for _ in range(environments):
        values = {
            "display_name": f"Env {uuid.uuid4().hex[:6]}",
            "exec_tool_enabled": True,
            "tools": [render_tool()],
            **env_values,
        }
        envs.append(
            await environments_svc.create_execution_environment(
                make_actor(admin), ExecutionEnvironmentCreate(**values)
            )
        )
    while await orchestrator.run_once(lambda *_: runner):
        pass
    conversations = []
    async with maker() as s:
        for _ in range(6):
            conv_id = uuid.uuid4()
            await s.execute(
                text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
                {"id": conv_id, "u": user.id},
            )
            conversations.append(conv_id)
        await s.commit()
    return engine, maker, envs, user, conversations


async def _reserve(env, conversation_id, user):
    return await sessions.reserve(
        env.id,
        SessionOwner(conversation_id=conversation_id),
        user_id=user.id,
        definition_hash=env.image_hash,
    )


async def _live_count(maker) -> int:
    async with maker() as s:
        return (
            await s.execute(
                select(sa.func.count())
                .select_from(EnvironmentSession)
                .where(EnvironmentSession.status != "ended")
            )
        ).scalar_one()


@pytest.mark.asyncio
async def test_racing_starts_never_pass_the_environment_ceiling():
    runner = SessionRunner()
    engine, maker, [env], user, convs = await _committed_world(
        runner, environments=1, max_instances=2
    )
    try:
        results = await asyncio.gather(*(_reserve(env, c, user) for c in convs))
        kinds = sorted(r.kind for r in results)
        assert kinds == ["created"] * 2 + ["refused"] * 4
        assert {(r.ceiling, r.limit) for r in results if r.kind == "refused"} == {
            ("environment", 2)
        }
        assert await _live_count(maker) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_racing_starts_never_pass_the_global_ceiling_across_environments():
    """Four environments, two starts each, all at once, under a global
    ceiling of 3: each environment's own row lock serializes only its two —
    the advisory lock is what keeps the four first starts from all counting
    the same total."""
    runner = SessionRunner()
    engine, maker, envs, user, convs = await _committed_world(
        runner, environments=4, max_instances=50
    )
    async with maker() as s:
        await s.execute(
            text(
                "INSERT INTO system_config (id, platform_version, environment_max_sandboxes_total)"
                " VALUES (1, 't', 3)"
                " ON CONFLICT (id) DO UPDATE SET environment_max_sandboxes_total = 3"
            )
        )
        await s.commit()
    try:
        calls = [_reserve(env, conv, user) for conv in convs[:2] for env in envs]
        results = await asyncio.gather(*calls)
        kinds = sorted(r.kind for r in results)
        assert kinds == ["created"] * 3 + ["refused"] * 5
        assert {(r.ceiling, r.limit) for r in results if r.kind == "refused"} == {("global", 3)}
        assert await _live_count(maker) == 3
    finally:
        await engine.dispose()


async def _race(runner: SessionRunner, call, second_waiting) -> list:
    """Start two calls, hold the first one's create, release it once the second is waiting.

    ``second_waiting()`` is the observable that proves the second call met the live
    ``starting`` row and entered its wait (its ``starting`` frame went out, which is sent
    right before it begins polling): a fixed sleep instead raced a loaded box, where the
    second had not yet reserved when the gate opened and so never waited at all.
    """
    first = asyncio.create_task(call("first"))
    while not runner.created:
        await asyncio.sleep(0.01)
    second = asyncio.create_task(call("second"))
    while not second_waiting():
        assert not second.done(), "the second call finished before the first one's start did"
        await asyncio.sleep(0.01)
    await asyncio.sleep(ENVIRONMENT_SESSION_WAIT_POLL_SECONDS * 2)  # it polls the row meanwhile
    assert not second.done()
    assert runner.create_gate is not None
    runner.create_gate.set()
    return await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_two_calls_of_one_owner_share_one_sandbox_the_second_waiting():
    """The first call holds its start (the runner's create is gated); the
    second meets the live row (the unique index) and waits for it — one
    sandbox, both calls run in it, the waiter sees `starting` then `ready`."""
    runner = SessionRunner()
    engine, maker, [env], user, convs = await _committed_world(runner, environments=1)
    runner.create_gate = asyncio.Event()
    owner = SessionOwner(conversation_id=convs[0])
    frames: dict[str, list[str]] = {"first": [], "second": []}

    async def call(name: str):
        async def send(frame: dict) -> None:
            frames[name].append(frame["state"])

        token = environment_status_cb.set(send)
        try:
            with session_owner(owner):
                return await dispatch.dispatch_environment_tool(
                    env.id,
                    "exec",
                    {"command": f"echo {name}"},
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    seq_ref=[0],
                )
        finally:
            environment_status_cb.reset(token)

    try:
        with use_runner(runner):  # once: `patch` is process-wide, not per task
            results = await _race(runner, call, lambda: frames["second"] == ["starting"])

        assert [r["exit_code"] for r in results] == [0, 0]
        assert len(runner.created) == 1
        assert {sid for sid, _, _ in runner.execs} == {next(iter(runner.sandboxes))}
        assert frames == {"first": ["starting", "ready"], "second": ["starting", "ready"]}
        assert await _live_count(maker) == 1
    finally:
        runner.create_gate.set()
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_waiter_judges_a_start_by_the_database_clock(monkeypatch):
    """The process clock is two hours ahead of the
    database's. The second call waits on the first call's live start (its
    `started_at` written by the database) instead of calling it dead and
    racing it — one sandbox, both calls run."""
    from datetime import UTC, datetime, timedelta

    class Ahead(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=2)

    monkeypatch.setattr("backend.environments.dispatch.datetime", Ahead)
    assert dispatch.datetime.now(UTC) > datetime.now(UTC) + timedelta(hours=1)

    runner = SessionRunner()
    engine, maker, [env], user, convs = await _committed_world(runner, environments=1)
    runner.create_gate = asyncio.Event()
    owner = SessionOwner(conversation_id=convs[0])

    second_frames: list[str] = []

    async def call(name: str):
        async def send(frame: dict) -> None:
            if name == "second":
                second_frames.append(frame["state"])

        token = environment_status_cb.set(send)
        try:
            with session_owner(owner):
                return await dispatch.dispatch_environment_tool(
                    env.id,
                    "exec",
                    {"command": f"echo {name}"},
                    user_id=user.id,
                    audit_event_id=uuid.uuid4(),
                    seq_ref=[0],
                )
        finally:
            environment_status_cb.reset(token)

    try:
        with use_runner(runner):
            results = await _race(runner, call, lambda: second_frames == ["starting"])
        assert [r["exit_code"] for r in results] == [0, 0]
        assert len(runner.created) == 1
        assert await _live_count(maker) == 1
    finally:
        runner.create_gate.set()
        await engine.dispose()
