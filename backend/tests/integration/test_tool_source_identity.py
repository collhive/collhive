"""A tool source is its id plus a unique display name.

- display names are unique (case-insensitive) on API-wrapper create/rename too
  (the other kinds have their own tests beside their services), and a stray
  ``name`` is a 422;
- the audit stats ``mcp_server`` dimension/filter groups by the server's id,
  labelled with its CURRENT display name, across old (text-only) and new rows
  and across a rename; a deleted server keeps its recorded text;
- the audit writers store the id and fall back to NULL (never lose the row)
  when the server is gone;
- the MCP client's circuit breaker is keyed by the server's id, not a name.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
    AuditStepStatus,
)
from backend.db.models.configuration import McpServer
from backend.db.models.governance import AuditEvent, AuditToolCallStep
from backend.db.models.identity import User
from backend.main import create_app
from backend.mcp_client import client as mcp_client
from backend.telemetry.writer import (
    drain_pending_writes,
    write_audit_event,
    write_audit_tool_call_step,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _admin(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _app(user: User):
    app = create_app()

    async def _override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


def _wrapper_body(display_name: str, **extra) -> dict:
    return {
        "display_name": display_name,
        "transport": "http",
        "base_config": {"base_url": "https://api.example.com"},
        "token_injection": {},
        "auth_type": "none",
        **extra,
    }


@pytest.mark.asyncio
async def test_wrapper_create_and_rename_enforce_unique_display_names(db):
    admin = await _admin(db)
    db.add(McpServer(display_name="Taken By A Native", base_url="https://x.example"))
    await db.flush()
    async with AsyncClient(transport=ASGITransport(app=_app(admin)), base_url="http://test") as c:
        ok = await c.post("/api/admin/tools/api-wrappers", json=_wrapper_body("Acme Wrapper"))
        assert ok.status_code == 201, ok.text
        assert "name" not in ok.json() and "mcp_server_name" not in ok.json()
        dup = await c.post("/api/admin/tools/api-wrappers", json=_wrapper_body("taken by a NATIVE"))
        assert dup.status_code == 409
        assert dup.json()["detail"] == "A tool source with that name already exists."
        other = await c.post("/api/admin/tools/api-wrappers", json=_wrapper_body("Other Wrapper"))
        rename = await c.patch(
            f"/api/admin/tools/api-wrappers/{other.json()['id']}",
            json={"display_name": "ACME wrapper"},
        )
        assert rename.status_code == 409
        named = await c.post(
            "/api/admin/tools/api-wrappers", json=_wrapper_body("Third", name="slug")
        )
        assert named.status_code == 422


@pytest.mark.asyncio
async def test_a_race_lost_rename_is_a_409_even_when_a_later_statement_would_autoflush(
    session_factory, monkeypatch
):
    """The pre-check passes (a concurrent request took the name after it); the
    unique index fires on the next flush. A native server save whose later
    statements autoflush (a static key), and an environment save that replaces
    its tools, must both answer 409, not 500. Committed rows: the 409 path
    rolls its transaction back."""
    from backend.services import execution_environments as env_svc
    from backend.services import mcp_servers as mcp_svc

    async def _no_check(*_a, **_k):
        return None

    monkeypatch.setattr(mcp_svc, "check_display_name_free", _no_check)
    monkeypatch.setattr(env_svc, "check_display_name_free", _no_check)

    tag = uuid.uuid4().hex[:8]
    taken_name = f"Race Taken {tag}"
    async with session_factory() as s:
        uid = uuid.uuid4()
        admin = User(
            email=f"admin-{uid}@test.local",
            display_name="Admin",
            sso_subject=f"sub-{uid}",
            role="admin",
        )
        taken = McpServer(display_name=taken_name, base_url="https://taken.example")
        mine = McpServer(display_name=f"Race Mine {tag}", base_url="https://mine.example")
        s.add_all([admin, taken, mine])
        await s.commit()
    env_id = None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=_app(admin)), base_url="http://test"
        ) as c:
            resp = await c.patch(
                f"/api/admin/tools/mcp-servers/{mine.id}",
                json={"display_name": taken_name.upper(), "static_api_key": "k"},
            )
            assert resp.status_code == 409, resp.text

            created = await c.post(
                "/api/admin/tools/environments", json={"display_name": f"Race Env {tag}"}
            )
            assert created.status_code == 201, created.text
            env_id = created.json()["id"]
            resp = await c.patch(
                f"/api/admin/tools/environments/{env_id}",
                json={
                    "display_name": taken_name.lower(),
                    "tools": [
                        {
                            "name": "t",
                            "input_schema": {"type": "object", "properties": {}},
                            "argv_template": ["echo"],
                            "read_only": True,
                        }
                    ],
                },
            )
            assert resp.status_code == 409, resp.text
    finally:
        async with session_factory() as s:
            for sid in (taken.id, mine.id, env_id and uuid.UUID(env_id)):
                if sid:
                    row = await s.get(McpServer, sid)
                    if row is not None:
                        await s.delete(row)
            await s.commit()


async def _event(db, user, **kw) -> AuditEvent:
    ev = AuditEvent(
        timestamp=datetime.now(UTC),
        user_id=user.id,
        user_role="user",
        status=AuditStatus.SUCCESS,
        **kw,
    )
    db.add(ev)
    await db.flush()
    return ev


async def _group_by_server(client: AsyncClient, **extra) -> dict[str, int]:
    now = datetime.now(UTC)
    resp = await client.post(
        "/api/admin/audit/stats/query",
        json={
            "metric": "count",
            "dimensions": ["mcp_server"],
            "time_range": {
                "start": (now - timedelta(hours=2)).isoformat(),
                "end": (now + timedelta(hours=1)).isoformat(),
            },
            **extra,
        },
    )
    assert resp.status_code == 200, resp.text
    return {row[0]: row[1] for row in resp.json()["rows"]}


@pytest.mark.asyncio
async def test_stats_group_by_server_id_labelled_with_the_current_display_name(db):
    admin = await _admin(db)
    server = McpServer(display_name="Calendar", base_url="https://c.example")
    db.add(server)
    await db.flush()
    # An old row (text only, never matched), two new rows written under two names.
    await _event(db, admin, mcp_server="calendar-slug")
    await _event(db, admin, mcp_server="Calendar", mcp_server_id=server.id)
    await _event(db, admin, mcp_server="Calendar (old label)", mcp_server_id=server.id)
    server.display_name = "Calendar Pro"
    await db.flush()

    async with AsyncClient(transport=ASGITransport(app=_app(admin)), base_url="http://test") as c:
        groups = await _group_by_server(c)
        assert groups == {"Calendar Pro": 2, "calendar-slug": 1}
        # A filter by the current label reaches every row of that server.
        filtered = await _group_by_server(
            c, filters=[{"field": "mcp_server", "op": "eq", "value": "Calendar Pro"}]
        )
        assert filtered == {"Calendar Pro": 2}

    # The server is deleted: its rows keep the text recorded at call time.
    await db.delete(server)
    await db.flush()
    async with AsyncClient(transport=ASGITransport(app=_app(admin)), base_url="http://test") as c:
        groups = await _group_by_server(c)
    assert groups == {"Calendar": 1, "Calendar (old label)": 1, "calendar-slug": 1}


@pytest.mark.asyncio
async def test_audit_listing_shows_the_current_display_name(db):
    admin = await _admin(db)
    server = McpServer(display_name="Billing", base_url="https://b.example")
    db.add(server)
    await db.flush()
    ev = await _event(db, admin, mcp_server="billing-slug", mcp_server_id=server.id)
    async with AsyncClient(transport=ASGITransport(app=_app(admin)), base_url="http://test") as c:
        resp = await c.get(f"/api/admin/audit/events/{ev.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["mcp_server"] == "Billing"
    assert resp.json()["mcp_server_id"] == str(server.id)


async def _committed_server(session_factory, display_name: str) -> McpServer:
    async with session_factory() as s:
        server = McpServer(display_name=display_name, base_url="https://z.example")
        s.add(server)
        await s.commit()
        return server


@pytest.mark.asyncio
async def test_writers_store_the_server_id_and_survive_a_missing_server(session_factory):
    server = await _committed_server(session_factory, f"Writer {uuid.uuid4().hex[:8]}")
    async with session_factory() as s:
        user = User(
            email=f"u-{uuid.uuid4()}@t.local",
            display_name="U",
            sso_subject=f"s-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.commit()
    gone = uuid.uuid4()  # a server id that does not exist (deleted mid-call)

    ids = []
    for server_id in (server.id, gone):
        audit_id = write_audit_event(
            user.id, "user", AuditStatus.SUCCESS, mcp_server="Label", mcp_server_id=server_id
        )
        write_audit_tool_call_step(
            audit_id,
            0,
            None,
            "g",
            "Label",
            "t",
            AuditStepStatus.SUCCESS,
            "ok",
            1,
            mcp_server_id=server_id,
        )
        ids.append(audit_id)
    await drain_pending_writes()

    async with session_factory() as s:
        events = {
            e.id: e
            for e in (await s.execute(select(AuditEvent).where(AuditEvent.id.in_(ids)))).scalars()
        }
        steps = {
            st.audit_tool_call_id: st
            for st in (
                await s.execute(
                    select(AuditToolCallStep).where(AuditToolCallStep.audit_tool_call_id.in_(ids))
                )
            ).scalars()
        }
    assert events[ids[0]].mcp_server_id == server.id and steps[ids[0]].mcp_server_id == server.id
    # The vanished server costs only the link: the rows are written, text kept.
    assert events[ids[1]].mcp_server_id is None and events[ids[1]].mcp_server == "Label"
    assert steps[ids[1]].mcp_server_id is None and steps[ids[1]].mcp_server == "Label"


def test_circuit_breaker_is_keyed_by_server_id_not_by_label():
    a, b = uuid.uuid4(), uuid.uuid4()
    mcp_client._circuit_breakers.clear()
    assert mcp_client._cb(a) is mcp_client._cb(a)
    assert mcp_client._cb(a) is not mcp_client._cb(b)
    assert set(mcp_client._circuit_breakers) == {a, b}
    mcp_client._circuit_breakers.clear()


@pytest.mark.asyncio
async def test_a_tripped_breaker_follows_the_id_across_a_rename(monkeypatch):
    server_id = uuid.uuid4()
    mcp_client._circuit_breakers.clear()
    mcp_client._cb(server_id).open_until = asyncio.get_running_loop().time() + 10_000
    monkeypatch.setattr(mcp_client.time, "monotonic", lambda: 0.0)
    for label in ("Old name", "New name"):
        with pytest.raises(mcp_client.CircuitOpenError):
            await mcp_client.call_tool("https://x.example", server_id, "t", {}, server_label=label)
    mcp_client._circuit_breakers.clear()


@pytest.mark.asyncio
async def test_a_real_chat_turn_links_its_audit_rows_to_the_server_id(session_factory):
    """A chat turn whose persona dispatches an MCP tool writes the server's id on
    both the turn's ``audit_tool_calls`` row (``backend/api/chat.py``) and the
    call's ``audit_tool_call_steps`` row (``backend/agents/groups/base.py``)."""
    from unittest.mock import patch

    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from backend.api import chat as chat_module
    from backend.tests.fixtures.persona_access import (
        attach_server,
        connect,
        conversation_selecting,
        ensure_model_id,
        make_persona,
    )

    tag = uuid.uuid4().hex[:8]
    async with session_factory() as s:
        uid = uuid.uuid4()
        user = User(
            email=f"u-{uid}@test.local",
            display_name="U",
            sso_subject=f"sub-{uid}",
            role="user",
        )
        s.add(user)
        server = McpServer(
            display_name=f"Turn Server {tag}",
            base_url="https://turn.example/mcp",
            enabled=True,
            auth_type="none",
            capability_manifest={
                "tools": [
                    {
                        "name": "lookup",
                        "description": "Look something up",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            },
        )
        s.add(server)
        await s.flush()
        model_id = await ensure_model_id(s)
        persona = await make_persona(s, model_id=model_id)
        await connect(s, user.id, persona.id)
        await attach_server(s, persona.id, server.id)
        conv = await conversation_selecting(s, user.id, persona.id)
        await s.commit()

    calls = [0]

    def model_fn(messages, info):
        calls[0] += 1
        if calls[0] == 1:
            return ModelResponse(
                parts=[ToolCallPart(tool_name=info.function_tools[0].name, args={})]
            )
        return ModelResponse(parts=[TextPart(content="done")])

    async def _resolve(_model_id, _db):
        return FunctionModel(model_fn)

    async def _call_tool(*_a, **_k):
        return "found it"

    class _Socket:
        async def send_json(self, _data):
            pass

    async with session_factory() as db:
        with (
            patch("backend.agents.groups.base.resolve_model", side_effect=_resolve),
            patch("backend.agents.groups.base.mcp_client.call_tool", side_effect=_call_tool),
        ):
            await chat_module._process_turn(
                _Socket(), user, db, {"message": "look it up", "conversation_id": str(conv.id)}
            )
    await drain_pending_writes()

    async with session_factory() as s:
        events = (
            (await s.execute(select(AuditEvent).where(AuditEvent.conversation_id == conv.id)))
            .scalars()
            .all()
        )
        assert len(events) == 1
        steps = (
            (
                await s.execute(
                    select(AuditToolCallStep).where(
                        AuditToolCallStep.audit_tool_call_id == events[0].id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert calls[0] == 2
    assert events[0].mcp_server_id == server.id
    assert events[0].mcp_server == server.display_name
    assert len(steps) == 1 and steps[0].mcp_server_id == server.id
