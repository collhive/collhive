"""A rejected ``tools/list`` answer is never stored.

``fetch_manifest`` validates the answer and raises ``ManifestFetchError`` on
a malformed one. Each of its four writers keeps the previous
``mcp_servers.capability_manifest`` and does what it does on any failed
fetch: the admin refresh answers 502 "Manifest fetch failed: …",
registration proceeds without a manifest, the 24 h refresher counts the
server as failed, and the dispatch-time live refresh proceeds with the call.

The real ``fetch_manifest`` runs in every test here — only its HTTP
transport is fake (``backend.tests.fixtures.fake_tools_list``).

Also: the readers that still parsed a manifest directly (the skill-draft
path, the local-server promote count) read a malformed STORED manifest —
one written before this change — without raising.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend import housekeeping
from backend.agents.groups.base import PersonaSubagent
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpServerKind,
)
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.mcp_client.manifest import fetch_manifest
from backend.schemas.mcp_servers import McpServerCreate
from backend.services import mcp_servers as mcp_servers_service
from backend.services.errors import ValidationError
from backend.services.local_mcp_servers import promote_discovered_manifest
from backend.services.skills import draft_description
from backend.tests.fixtures.fake_tools_list import FakeToolsListServer
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

PREVIOUS = {"tools": [{"name": "kept", "inputSchema": {"type": "object"}}]}
MALFORMED = {"tools": None}
REJECTION = "result.tools: Input should be a valid list"
EARLIER = datetime(2026, 1, 1, tzinfo=UTC)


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


async def _server(db: AsyncSession, manifest: object) -> McpServer:
    server = McpServer(
        display_name=f"Rejection Server {uuid.uuid4().hex[:8]}",
        base_url=f"https://mcp-{uuid4().hex[:8]}.example.com",
        capability_manifest=manifest,
        manifest_refreshed_at=EARLIER,
        updated_at=EARLIER,
    )
    db.add(server)
    await db.flush()
    return server


async def _server_with_tool_in_use(db: AsyncSession) -> McpServer:
    """A server whose previous manifest lists ``kept``, declared by a shared
    skill — so storing a manifest without it would report ``kept`` as a
    removed tool still in use."""
    server = await _server(db, PREVIOUS)
    skill = Skill(name=f"skill-{uuid4().hex[:8]}", display_name="In-Use Skill", enabled=True)
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="kept"))
    await db.flush()
    return server


async def _user(db: AsyncSession) -> User:
    user = User(
        email=f"admin-{uuid4()}@test.local",
        display_name="Admin",
        sso_subject=f"sub-{uuid4()}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _stored_manifest(db: AsyncSession, server_id) -> object:
    db.expire_all()
    return (
        await db.execute(select(McpServer.capability_manifest).where(McpServer.id == server_id))
    ).scalar_one()


async def _assert_untouched(db: AsyncSession, server_id, caplog) -> None:
    """The row is exactly as seeded, and no removed-tools report was logged."""
    db.expire_all()
    manifest, refreshed_at, updated_at = (
        await db.execute(
            select(
                McpServer.capability_manifest,
                McpServer.manifest_refreshed_at,
                McpServer.updated_at,
            ).where(McpServer.id == server_id)
        )
    ).one()
    assert manifest == PREVIOUS
    assert refreshed_at == EARLIER
    assert updated_at == EARLIER
    assert not [r for r in caplog.records if "removed tools still in use" in r.getMessage()]


# ---------------------------------------------------------------------------
# Writer 1 — the admin refresh (refresh_manifest)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_refresh_answers_502_naming_the_problem_and_keeps_the_manifest(
    db, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    server = await _server_with_tool_in_use(db)
    server_id, base_url = server.id, server.base_url
    await db.commit()
    FakeToolsListServer([MALFORMED]).install(monkeypatch)

    with pytest.raises(ValidationError) as exc_info:
        await mcp_servers_service.refresh_manifest(server_id)

    # A raise, so no ManifestRefreshResult (and no removed-tools report) at all.
    assert exc_info.value.status_code == 502
    assert str(exc_info.value) == (
        f"Manifest fetch failed: tools/list returned an invalid answer from "
        f"{base_url!r}: {REJECTION}"
    )
    await _assert_untouched(db, server_id, caplog)


@pytest.mark.asyncio
async def test_admin_refresh_past_the_whole_fetch_deadline_answers_502(db, monkeypatch, caplog):
    """The whole-fetch deadline (MANIFEST_TOTAL_TIMEOUT_S, shrunk here) is a
    ManifestFetchError like any other: 502, nothing stored."""
    caplog.set_level(logging.INFO)
    server = await _server_with_tool_in_use(db)
    server_id, base_url = server.id, server.base_url
    await db.commit()
    monkeypatch.setitem(fetch_manifest.__kwdefaults__, "total_timeout_s", 0.2)
    FakeToolsListServer(
        [
            {"tools": [{"name": "a", "inputSchema": {}}], "nextCursor": "2"},
            {"tools": [{"name": "b", "inputSchema": {}}]},
        ],
        delays={1: 1.0},
    ).install(monkeypatch)

    with pytest.raises(ValidationError) as exc_info:
        await mcp_servers_service.refresh_manifest(server_id)

    assert exc_info.value.status_code == 502
    assert str(exc_info.value) == (
        f"Manifest fetch failed: tools/list from {base_url!r} took longer than 0.2s across pages"
    )
    await _assert_untouched(db, server_id, caplog)


@pytest.mark.asyncio
async def test_admin_refresh_stores_a_valid_paginated_answer_merged(db, monkeypatch):
    """Control: the same path with a valid (two-page) answer does store it."""
    server = await _server(db, PREVIOUS)
    server_id = server.id
    await db.commit()
    FakeToolsListServer(
        [
            {"tools": [{"name": "a", "inputSchema": {}}], "nextCursor": "2"},
            {"tools": [{"name": "b", "inputSchema": {}, "x-extra": 1}]},
        ]
    ).install(monkeypatch)

    result = await mcp_servers_service.refresh_manifest(server_id)

    assert result.tool_count == 2
    assert await _stored_manifest(db, server_id) == {
        "tools": [{"name": "a", "inputSchema": {}}, {"name": "b", "inputSchema": {}, "x-extra": 1}]
    }


# ---------------------------------------------------------------------------
# Writer 2 — registration (create_mcp_server → _try_refresh_manifest)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_registration_succeeds_without_a_manifest(session_factory, monkeypatch, caplog):
    async with session_factory() as s:
        admin = User(
            email=f"admin-{uuid4()}@test.local",
            display_name="Admin",
            sso_subject=f"sub-{uuid4()}",
            role="admin",
        )
        s.add(admin)
        await s.commit()
        await s.refresh(admin)
    server = FakeToolsListServer([MALFORMED]).install(monkeypatch)
    body = McpServerCreate(display_name=f"Rejected {uuid4().hex[:6]}", base_url="https://r.test")

    with caplog.at_level(logging.WARNING, logger="backend.services.mcp_servers"):
        before = asyncio.all_tasks()
        created = await mcp_servers_service.create_mcp_server(make_actor(admin), body)
        await asyncio.gather(*(asyncio.all_tasks() - before))

    assert len(server.requests) == 1  # the real fetch ran and was rejected
    assert any(
        "proceeding without manifest" in r.getMessage() and created.display_name in r.getMessage()
        for r in caplog.records
    )
    async with session_factory() as s:
        persisted = await s.get(McpServer, created.id)
        assert persisted is not None
        assert persisted.capability_manifest is None
        assert persisted.manifest_refreshed_at is None


@pytest.mark.asyncio
async def test_create_time_fetch_keeps_an_existing_manifest(db, monkeypatch, caplog):
    """_try_refresh_manifest on a row that already carries a manifest."""
    caplog.set_level(logging.INFO)
    server = await _server_with_tool_in_use(db)
    await db.commit()
    FakeToolsListServer([MALFORMED]).install(monkeypatch)

    await mcp_servers_service._try_refresh_manifest(server, db)

    assert any("proceeding without manifest" in r.getMessage() for r in caplog.records)
    await _assert_untouched(db, server.id, caplog)


# ---------------------------------------------------------------------------
# Writer 3 — the 24 h background refresher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_refresher_counts_the_server_as_failed(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    server = await _server_with_tool_in_use(db)
    server_id, name = server.id, server.display_name
    await db.commit()
    FakeToolsListServer(lambda body: MALFORMED).install(monkeypatch)

    await housekeeping._refresh_all_manifests()

    messages = [r.getMessage() for r in caplog.records]
    assert f"Manifest refresh failed for {name!r} [{server_id}]" in messages
    [summary] = [m for m in messages if m.startswith("Manifest refresh complete")]
    ok, failed = map(int, re.match(r".*: (\d+) ok, (\d+) failed", summary).groups())
    assert ok == 0
    assert failed >= 1
    await _assert_untouched(db, server_id, caplog)


# ---------------------------------------------------------------------------
# Writer 4 — the dispatch-time live refresh (_ensure_tool_in_manifest)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dispatch_time_refresh_proceeds_with_the_call(db, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    server = await _server_with_tool_in_use(db)
    await db.commit()
    fake = FakeToolsListServer([MALFORMED]).install(monkeypatch)
    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())

    # Returns (the call is attempted) rather than raising "still absent".
    assert await subagent._ensure_tool_in_manifest(server, "not-cached", None, db) is None

    assert len(fake.requests) == 1
    assert any("proceeding with call attempt" in r.getMessage() for r in caplog.records)
    await _assert_untouched(db, server.id, caplog)


@pytest.mark.asyncio
async def test_dispatch_time_refresh_past_the_whole_fetch_deadline_proceeds(
    db, monkeypatch, caplog
):
    """Inside an employee's turn, a slow paginating server is cut off by the
    whole-fetch deadline (shrunk here) and the call proceeds."""
    caplog.set_level(logging.INFO)
    server = await _server_with_tool_in_use(db)
    await db.commit()
    monkeypatch.setitem(fetch_manifest.__kwdefaults__, "total_timeout_s", 0.2)
    fake = FakeToolsListServer(
        [
            {"tools": [{"name": "a", "inputSchema": {}}], "nextCursor": "2"},
            {"tools": [{"name": "not-cached", "inputSchema": {}}]},
        ],
        delays={1: 1.0},
    ).install(monkeypatch)
    subagent = PersonaSubagent(persona_id=uuid4(), skill_id=uuid4())

    assert await subagent._ensure_tool_in_manifest(server, "not-cached", None, db) is None

    assert len(fake.requests) == 2
    assert any("proceeding with call attempt" in r.getMessage() for r in caplog.records)
    await _assert_untouched(db, server.id, caplog)


# ---------------------------------------------------------------------------
# Readers of a malformed STORED manifest (rows written)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stored", [{"tools": None}, {"tools": "x"}, {"tools": ["junk"]}, []])
@pytest.mark.asyncio
async def test_skill_draft_reads_a_malformed_manifest_as_no_tools(db, stored):
    admin = await _user(db)
    server = await _server(db, stored)

    with pytest.raises(ValidationError) as exc_info:
        await draft_description(make_actor(admin), server.id, "missing")

    assert exc_info.value.status_code == 400
    assert "not found on server" in str(exc_info.value)


@pytest.mark.parametrize(
    ("stored", "count"),
    [
        ({"tools": None}, 0),
        ({"tools": {"name": "x"}}, 0),
        ({"tools": ["junk", {"name": "ok", "inputSchema": {}}]}, 1),
    ],
)
@pytest.mark.asyncio
async def test_local_promote_counts_a_malformed_manifest_without_raising(db, stored, count):
    admin = await _user(db)
    server = McpServer(
        display_name=f"Local {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind=McpServerKind.LOCAL,
        auth_type=None,
    )
    db.add(server)
    await db.flush()
    db.add(
        LocalMcpServer(
            id=server.id,
            command="node",
            args=[],
            env=None,
            declared_manifest={"tools": []},
            discovered_manifest=stored,
        )
    )
    await db.flush()

    captured: dict = {}

    def fake_write_admin_action(**kwargs):
        captured.update(kwargs)

    with patch(
        "backend.services.local_mcp_servers.write_admin_action", side_effect=fake_write_admin_action
    ):
        await promote_discovered_manifest(make_actor(admin), server.id)

    assert captured["confirmed_payload"]["promoted_tool_count"] == count
