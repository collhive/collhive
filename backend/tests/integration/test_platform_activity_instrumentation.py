"""Platform activity instrumentation against a real database:
the process's connection names, who holds each pooled connection, the
per-process snapshot row and its reaper, and the guarantee that no content ever
reaches the snapshot."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.activity import inflight
from backend.activity.holder import Holder, HolderKind, holder_scope
from backend.activity.process import IDENTITY
from backend.activity.publisher import ActivityPublisher
from backend.activity.snapshot import build_snapshot
from backend.activity.tracked_model import TrackedModel
from backend.bus import start_bus, stop_bus
from backend.bus.postgres import PostgresBus
from backend.constants import ENV_ENVIRONMENT, POSTGRES_APPLICATION_NAME_MAX_BYTES
from backend.db import activity_pool
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_DATABASE_URL,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.platform import ProcessActivityRow
from backend.db.session import create_app_engine
from backend.providers.labels import ModelLabel, tag_model
from backend.services import process_activity
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


@pytest_asyncio.fixture
async def probe():
    """A separate engine to ask pg_stat_activity about the app's connections."""
    engine = create_async_engine(ASYNC_URL)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def app_engine():
    """An engine configured exactly like the process's own, with the holder
    bookkeeping installed on it (the pool state is restored afterwards)."""
    saved = (activity_pool._engine, activity_pool._max_overflow)
    engine = create_app_engine(ASYNC_URL, pool_size=3, max_overflow=2)
    activity_pool.install(engine, max_overflow=2)
    try:
        yield engine
    finally:
        await engine.dispose()
        activity_pool._engine, activity_pool._max_overflow = saved
        activity_pool._held.clear()


# --- application_name -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_app_engines_connection_is_named_for_its_process(app_engine, probe):
    async with app_engine.connect() as conn:
        name = (
            await conn.execute(
                text("SELECT application_name FROM pg_stat_activity WHERE pid = pg_backend_pid()")
            )
        ).scalar_one()
        pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
    assert name == IDENTITY.application_name
    assert name.startswith(f"collhive-{IDENTITY.role}-")
    assert name.endswith(f"-{IDENTITY.pid}")
    assert len(name.encode()) <= POSTGRES_APPLICATION_NAME_MAX_BYTES
    assert pid > 0


async def _listen_names(probe) -> list[str]:
    async with probe.connect() as conn:
        rows = await conn.execute(
            text("SELECT application_name FROM pg_stat_activity WHERE application_name LIKE :p"),
            {"p": "%:listen"},
        )
        return [r[0] for r in rows]


@pytest.mark.asyncio
async def test_the_buss_listen_connection_is_named_for_its_process(probe):
    name = IDENTITY.listen_application_name
    assert len(name.encode()) <= POSTGRES_APPLICATION_NAME_MAX_BYTES
    bus = PostgresBus(ASYNC_URL, application_name=name)
    await bus.start()
    try:
        await bus.wait_connected()
        assert name in await _listen_names(probe)
    finally:
        await bus.stop()


@pytest.mark.asyncio
async def test_start_bus_passes_the_name_to_the_listen_connection(probe, monkeypatch):
    monkeypatch.setenv(ENV_DATABASE_URL, ASYNC_URL)
    monkeypatch.setenv(ENV_ENVIRONMENT, "test")
    await start_bus(application_name=IDENTITY.listen_application_name)
    try:
        from backend.bus import get_bus

        await get_bus().wait_connected()
        assert IDENTITY.listen_application_name in await _listen_names(probe)
    finally:
        await stop_bus()


# --- who holds a pooled connection --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_checked_out_connection_is_recorded_under_its_backend_pid_with_its_holder(
    app_engine,
):
    user, conv, prompt = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    holder = Holder(
        kind=HolderKind.TURN, user_id=user, conversation_id=conv, turn_id=prompt, label="chat turn"
    )
    with holder_scope(holder):
        async with app_engine.connect() as conn:
            pid = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            held = {h.backend_pid: h for h in activity_pool.held_connections()}
            assert set(held) == {pid}
            assert held[pid].holder == holder
            assert held[pid].checked_out_at is not None
            stats = activity_pool.pool_stats()
            assert stats is not None
            assert (stats.size, stats.checked_out, stats.max_overflow) == (3, 1, 2)
    assert activity_pool.held_connections() == []


@pytest.mark.asyncio
async def test_outside_any_scope_the_holder_is_system_with_the_task_name(app_engine):
    async def borrow():
        async with app_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            return activity_pool.held_connections()

    held = await asyncio.create_task(borrow(), name="some-reaper")
    assert len(held) == 1
    assert held[0].holder.kind == HolderKind.SYSTEM
    assert held[0].holder.label == "some-reaper"
    assert held[0].holder.user_id is None


@pytest.mark.asyncio
async def test_an_invalidated_connection_is_gone(app_engine):
    async with app_engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
        assert len(activity_pool.held_connections()) == 1
        await conn.run_sync(lambda sync_conn: sync_conn.invalidate())
        assert activity_pool.held_connections() == []
    assert activity_pool.held_connections() == []


@pytest.mark.asyncio
async def test_a_detached_connection_closes_without_a_pool_error_and_is_terminated(
    app_engine, probe, caplog
):
    """SQLAlchemy calls ``close_detached`` with the DBAPI connection alone; a
    listener expecting a record raised inside ``_finalize_fairy`` and skipped the
    terminate."""
    conn = await app_engine.connect()
    raw = await conn.get_raw_connection()
    await conn.execute(text("SELECT 1"))
    pid = raw.driver_connection.get_server_pid()
    assert [h.backend_pid for h in activity_pool.held_connections()] == [pid]
    raw.detach()
    assert activity_pool.held_connections() == []
    with caplog.at_level("ERROR", logger="sqlalchemy.pool"):
        await conn.close()
        await asyncio.sleep(0.3)
    assert [r.getMessage() for r in caplog.records if r.name.startswith("sqlalchemy.pool")] == []
    assert activity_pool.held_connections() == []
    async with probe.connect() as c:
        alive = (
            await c.execute(
                text("SELECT count(*) FROM pg_stat_activity WHERE pid = :p"), {"p": pid}
            )
        ).scalar()
    assert alive == 0


@pytest.mark.asyncio
async def test_pool_stats_follow_the_live_pool_after_the_engine_is_disposed(app_engine):
    await app_engine.dispose()
    async with app_engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
        stats = activity_pool.pool_stats()
        assert stats is not None
        assert stats.checked_out == 1
        assert stats.max_overflow == 2
    assert activity_pool.pool_stats().checked_out == 0


@pytest.mark.asyncio
async def test_a_connection_a_cancelled_task_held_is_gone(app_engine):
    entered = asyncio.Event()

    async def hold():
        async with app_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            entered.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(hold())
    await entered.wait()
    assert len(activity_pool.held_connections()) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert activity_pool.held_connections() == []


@pytest.mark.asyncio
async def test_a_bookkeeping_failure_never_reaches_sqlalchemy(app_engine):
    with patch.object(activity_pool, "current_holder", side_effect=RuntimeError("bookkeeping")):
        async with app_engine.connect() as conn:
            assert (await conn.execute(text("SELECT 41 + 1"))).scalar_one() == 42
    # And a driver connection without a server pid is simply not recorded.
    with patch.object(activity_pool, "_server_pid", side_effect=RuntimeError("no pid")):
        async with create_app_engine(ASYNC_URL, pool_size=1, max_overflow=0).connect() as conn:
            assert (await conn.execute(text("SELECT 1"))).scalar_one() == 1


@pytest.mark.asyncio
async def test_a_connection_borrowed_by_a_request_is_held_under_the_route_template(app_engine):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from backend.middleware.activity import ActivityHolderMiddleware

    app = FastAPI()
    app.add_middleware(ActivityHolderMiddleware)

    @app.get("/api/things/{thing_id}")
    async def thing(thing_id: str) -> dict:
        async with app_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            return {"held": [h.holder.label for h in activity_pool.held_connections()]}

    raw_id = uuid.uuid4().hex
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        body = (await client.get(f"/api/things/{raw_id}")).json()
    assert body == {"held": ["GET /api/things/{thing_id}"]}


# --- the snapshot row -----------------------------------------------------------------------


@pytest_asyncio.fixture
async def clean_rows():
    engine = create_async_engine(ASYNC_URL)

    async def wipe() -> None:
        async with engine.begin() as conn:
            await conn.execute(sa.delete(ProcessActivityRow))

    await wipe()
    yield engine
    await wipe()
    await engine.dispose()


async def _rows(engine) -> list:
    async with async_sessionmaker(engine)() as s:
        return list((await s.execute(sa.select(ProcessActivityRow))).scalars())


@pytest.mark.asyncio
async def test_the_publisher_keeps_one_row_updated_in_place_and_deletes_it_on_stop(clean_rows):
    publisher = ActivityPublisher(interval_seconds=0.05)
    publisher.start()
    try:
        for _ in range(200):
            rows = await _rows(clean_rows)
            if rows:
                break
            await asyncio.sleep(0.02)
        assert len(rows) == 1
        first = rows[0]
        assert first.id == IDENTITY.process_id
        assert (first.role, first.label, first.application_name) == (
            IDENTITY.role,
            IDENTITY.label,
            IDENTITY.application_name,
        )
        # Two more intervals: the same row, refreshed - never appended.
        for _ in range(200):
            await asyncio.sleep(0.02)
            rows = await _rows(clean_rows)
            if rows and rows[0].updated_at > first.updated_at:
                break
        assert len(rows) == 1
        assert rows[0].updated_at > first.updated_at
        assert rows[0].started_at == first.started_at
        assert set(rows[0].snapshot) == {
            "pool",
            "listen_connected",
            "chat_slots",
            "connections",
            "model_calls",
            "tool_calls",
        }
    finally:
        await publisher.stop()
    assert await _rows(clean_rows) == []


@pytest.mark.asyncio
async def test_a_failed_write_is_logged_and_the_loop_goes_on(clean_rows, caplog):
    calls = {"n": 0}
    real = process_activity.upsert_process_activity

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database away")
        return await real(*args, **kwargs)

    publisher = ActivityPublisher(interval_seconds=0.05)
    with patch("backend.activity.publisher.upsert_process_activity", flaky):
        publisher.start()
        try:
            for _ in range(200):
                if await _rows(clean_rows):
                    break
                await asyncio.sleep(0.02)
        finally:
            await publisher.stop()
    assert calls["n"] >= 2
    assert any("snapshot failed" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_the_reaper_deletes_a_stale_row_and_keeps_a_fresh_one(clean_rows):
    fresh, stale = uuid.uuid4(), uuid.uuid4()
    for pid in (fresh, stale):
        await process_activity.upsert_process_activity(
            pid,
            role="web",
            label="h:1",
            application_name="collhive-web-h-1",
            started_at=IDENTITY.started_at,
            snapshot={"connections": []},
        )
    async with clean_rows.begin() as conn:
        await conn.execute(
            sa.update(ProcessActivityRow)
            .where(ProcessActivityRow.id == stale)
            .values(updated_at=sa.func.clock_timestamp() - timedelta(hours=1))
        )
    assert await process_activity.reap_stale_process_activity() == 1
    assert [r.id for r in await _rows(clean_rows)] == [fresh]


# --- no content, ever ------------------------------------------------------------------------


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


@pytest.mark.asyncio
async def test_a_snapshot_taken_mid_turn_carries_none_of_the_content(db):
    """A known secret sits in the prompt, the tool's arguments and the tool's
    result; the snapshot, taken while the model call and the tool call are both
    in flight, names the model, tool and server and contains none of them."""
    from backend.agents.groups.base import PersonaSubagent
    from backend.tests.integration.test_tool_error_policy import (
        _grant,
        _make_group,
        _make_mcp_server,
        _make_model,
        _make_provider,
        _make_role_user,
        _make_skill,
    )

    secret = "S3CR3T-" + uuid.uuid4().hex
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    group = await _make_group(db, model.id)
    server = await _make_mcp_server(db)
    skill = await _make_skill(db, group.id, server.id, "lookup-skill", mutating=False)
    user = await _make_role_user(db)
    persona = await _grant(db, user.id, skill_id=skill.id)

    during_model: list[str] = []
    during_tool: list[str] = []
    step = [0]

    def model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        step[0] += 1
        during_model.append(json.dumps(build_snapshot()))
        if step[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name="lookup-skill", args={"query": secret})]
            )
        return ModelResponse(parts=[TextPart(content=f"answer {secret}")])

    async def resolve(model_id, _db):
        wrapped = TrackedModel(FunctionModel(model_fn), model_id)
        tag_model(wrapped, ModelLabel(display_name="Shown model", identifier="m", provider="Prov"))
        return wrapped

    async def mcp(*args, **kwargs):
        during_tool.append(json.dumps(build_snapshot()))
        return f"result {secret}"

    with (
        patch("backend.agents.groups.base.resolve_model", side_effect=resolve),
        patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=mcp),
        holder_scope(Holder(kind=HolderKind.TURN, user_id=user.id, label="chat turn")),
    ):
        result = await PersonaSubagent(persona.id, skill.id).run(
            user_id=user.id,
            audit_event_id=uuid.uuid4(),
            sequence=0,
            message=f"please look up {secret}",
            db=db,
        )
    assert secret in json.dumps(result.calls[0].tool_result)  # the secret did flow

    assert during_model and during_tool
    for snap in (*during_model, *during_tool):
        assert secret not in snap
        assert "please look up" not in snap
        assert "answer" not in snap
    # ...while the structure is there: the tool and server named, the model named.
    tool_snap = json.loads(during_tool[0])
    assert [(t["tool_name"], t["server_display_name"]) for t in tool_snap["tool_calls"]] == [
        ("test_tool", server.display_name)
    ]
    assert tool_snap["tool_calls"][0]["holder"]["user_id"] == str(user.id)
    model_snap = json.loads(during_model[0])
    assert [m["model_display_name"] for m in model_snap["model_calls"]] == ["Shown model"]
    assert inflight.model_calls_in_flight() == [] and inflight.tool_calls_in_flight() == []
