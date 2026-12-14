"""Ending sessions when their owner goes, in the right order.

Committed worlds on real connections (no ``db`` fixture): every sandbox
delete happens AFTER the owner's removal committed — observed from another
connection at the moment the fake runner is asked: the owner's row is
already gone and no connection sits "idle in transaction". For a deleted
environment, its sandboxes are removed BEFORE its images (the runner skips an
image a container still uses).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from backend import orchestrator
from backend.environments import dispatch
from backend.environments.context import SessionOwner, session_owner
from backend.schemas.execution_environments import ExecutionEnvironmentCreate
from backend.services import conversations as conversations_svc
from backend.services import execution_environments as environments_svc
from backend.services._conversations_persistence import reap_expired_conversations
from backend.services._session import session
from backend.telemetry.writer import drain_pending_writes
from backend.tests.fixtures.environment_sessions import SessionRunner, render_tool, use_runner
from backend.tests.integration.conftest import clean_committed_world, make_actor
from backend.tests.integration.test_environment_sessions import ASYNC_URL
from backend.tests.integration.test_user_personas_service import make_user


@pytest_asyncio.fixture(autouse=True)
async def _truncate_after():
    yield
    await clean_committed_world()


class World:
    runner: SessionRunner
    engine: Any
    maker: Any
    admin: Any
    user: Any
    env: Any
    conversations: list[uuid.UUID]
    observer: Any
    seen: list[tuple[str, int, int]]


async def _world(conversations: int = 2) -> World:
    w = World()
    w.runner = SessionRunner()
    w.engine = create_async_engine(ASYNC_URL)
    w.maker = async_sessionmaker(w.engine, expire_on_commit=False)
    async with w.maker() as s:
        w.admin = await make_user(s, is_admin=True)
        w.user = await make_user(s)
        await s.commit()
    w.env = await environments_svc.create_execution_environment(
        make_actor(w.admin),
        ExecutionEnvironmentCreate(
            display_name=f"Env {uuid.uuid4().hex[:6]}",
            exec_tool_enabled=True,
            tools=[render_tool()],
        ),
    )
    while await orchestrator.run_once(lambda *_: w.runner):
        pass
    w.conversations = []
    async with w.maker() as s:
        for _ in range(conversations):
            conv_id = uuid.uuid4()
            await s.execute(
                sql_text("INSERT INTO conversations (id, user_id) VALUES (:id, :u)"),
                {"id": conv_id, "u": w.user.id},
            )
            w.conversations.append(conv_id)
        await s.commit()
    with use_runner(w.runner):
        for conv_id in w.conversations:
            with session_owner(SessionOwner(conversation_id=conv_id)):
                await dispatch.dispatch_environment_tool(
                    w.env.id,
                    "exec",
                    {"command": "true"},
                    user_id=w.user.id,
                    audit_event_id=uuid.uuid4(),
                    seq_ref=[0],
                )
    w.observer = create_async_engine(ASYNC_URL, poolclass=NullPool)
    w.seen = []
    return w


def _observe(w: World, owner_sql: str):
    """At every runner call: how many rows *owner_sql* still finds, and how
    many connections sit idle in a transaction."""

    async def observe(call: str) -> None:
        await drain_pending_writes()
        async with w.observer.connect() as conn:
            remaining = (await conn.execute(sql_text(owner_sql))).scalar_one()
            idle_tx = (
                await conn.execute(
                    sql_text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                        " AND state LIKE 'idle in transaction%' AND pid <> pg_backend_pid()"
                    )
                )
            ).scalar_one()
        w.seen.append((call, remaining, idle_tx))

    return observe


def _assert_after_the_commit(w: World, expected_calls: int) -> None:
    removes = [entry for entry in w.seen if entry[0] == "remove_sandbox"]
    assert len(removes) == expected_calls, w.seen
    for call, remaining, idle_tx in removes:
        assert remaining == 0, f"{call} ran before the owner's removal committed"
        assert idle_tx == 0, f"{call} ran with a connection idle in a transaction"


async def _close(w: World) -> None:
    await w.observer.dispose()
    await w.engine.dispose()


@pytest.mark.asyncio
async def test_deleting_a_conversation_removes_its_sandbox_after_the_commit():
    w = await _world(conversations=1)
    try:
        w.runner.observe = _observe(
            w, f"SELECT count(*) FROM conversations WHERE id = '{w.conversations[0]}'"
        )
        with use_runner(w.runner):
            await conversations_svc.delete_conversation(w.user.id, w.conversations[0])
        _assert_after_the_commit(w, 1)
    finally:
        await _close(w)


@pytest.mark.asyncio
async def test_deleting_every_conversation_removes_the_sandboxes_after_the_commit():
    w = await _world(conversations=2)
    try:
        w.runner.observe = _observe(
            w, f"SELECT count(*) FROM conversations WHERE user_id = '{w.user.id}'"
        )
        with use_runner(w.runner):
            assert await conversations_svc.delete_all_conversations(w.user.id) == 2
        _assert_after_the_commit(w, 2)
    finally:
        await _close(w)


@pytest.mark.asyncio
async def test_retention_removes_the_sandboxes_after_the_commit():
    w = await _world(conversations=2)
    try:
        async with w.maker() as s:
            await s.execute(
                sql_text(
                    "UPDATE conversations SET last_message_at = now() - interval '40 days'"
                    " WHERE id = :c"
                ),
                {"c": w.conversations[0]},
            )
            await s.execute(
                sql_text(
                    "INSERT INTO tenant_config (id, tenant_name, app_display_name,"
                    " conversation_retention_days) VALUES (gen_random_uuid(), 'T', 'T', 30)"
                )
            )
            await s.commit()
        w.runner.observe = _observe(
            w, f"SELECT count(*) FROM conversations WHERE id = '{w.conversations[0]}'"
        )
        with use_runner(w.runner):
            async with session() as db:
                assert await reap_expired_conversations(db) == 1
        _assert_after_the_commit(w, 1)
    finally:
        await _close(w)


@pytest.mark.asyncio
async def test_deleting_an_environment_removes_its_sandboxes_after_the_commit_then_its_images():
    w = await _world(conversations=2)
    try:
        w.runner.observe = _observe(
            w, f"SELECT count(*) FROM execution_environments WHERE id = '{w.env.id}'"
        )
        w.runner.calls.clear()
        with use_runner(w.runner):
            await environments_svc.delete_execution_environment(make_actor(w.admin), w.env.id)
        _assert_after_the_commit(w, 2)
        # The sandboxes go first — the image removal skips an
        # image a container still uses.
        assert w.runner.calls == ["remove_sandbox", "remove_sandbox", "remove_environment_images"]
        assert w.runner.images_removed_for == [str(w.env.id)]
    finally:
        await _close(w)
