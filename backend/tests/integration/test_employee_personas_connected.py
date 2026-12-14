"""The employee-visible persona set (
transitional union is gone): ``GET /api/personas`` (the picker and the
Workforce panel) = exactly the enabled personas the caller is CONNECTED to,
in ``created_at`` order; role grants add nothing. ``skill_count`` is what
each persona OFFERS the caller (``persona_skills``). ``GET
/api/personas/{id}/history`` follows the same set.

Helpers come from ``test_user_personas_service.py``.
"""

import os
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import Skill
from backend.db.models.identity import User
from backend.db.models.personas import Persona, PersonaSkill
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor
from backend.tests.integration.test_user_personas_service import (
    connect_rows,
    make_model,
    make_persona,
    make_user,
)

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
T0 = datetime(2026, 9, 1, tzinfo=UTC)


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


async def _persona(db: AsyncSession, model, name: str, minute: int, **kw) -> Persona:
    """A persona with an explicit ``created_at`` — rows made inside one test
    transaction would otherwise all share ``now()``, leaving order to the
    id tiebreak."""
    persona = await make_persona(db, model, name=name, **kw)
    persona.created_at = T0 + timedelta(minutes=minute)
    await db.flush()
    return persona


async def _visible(user: User) -> list[dict]:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/personas")
    assert resp.status_code == 200
    return resp.json()


async def _history_status(user: User, persona: Persona) -> int:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/personas/{persona.id}/history")
    return resp.status_code


async def _offer(db: AsyncSession, persona: Persona, *, enabled: bool = True) -> Skill:
    skill = Skill(
        name=f"skill-{persona.id.hex[:8]}-{datetime.now(UTC).timestamp()}",
        display_name="Skill",
        enabled=enabled,
    )
    db.add(skill)
    await db.flush()
    db.add(PersonaSkill(persona_id=persona.id, skill_id=skill.id))
    await db.flush()
    return skill


@pytest.mark.asyncio
async def test_connected_persona_is_visible_with_no_skills(db):
    user = await make_user(db)
    persona = await _persona(db, await make_model(db), "Finance", 0)
    await connect_rows(db, user, persona)

    body = await _visible(user)

    assert [(p["id"], p["skill_count"]) for p in body] == [(str(persona.id), 0)]
    assert "selectable" not in body[0]


@pytest.mark.asyncio
async def test_connected_persona_is_listed_once(db):
    user = await make_user(db)
    persona = await _persona(db, await make_model(db), "HR", 0)
    await connect_rows(db, user, persona)

    assert [p["id"] for p in await _visible(user)] == [str(persona.id)]


@pytest.mark.asyncio
async def test_connected_personas_are_listed_by_created_at(db):
    user = await make_user(db)
    model = await make_model(db)
    newer = await _persona(db, model, "Newer", 5)
    older = await _persona(db, model, "Older", 2)
    await _persona(db, model, "Not connected", 0)
    await connect_rows(db, user, newer, older)

    assert [p["name"] for p in await _visible(user)] == ["Older", "Newer"]


@pytest.mark.asyncio
async def test_skill_count_is_what_the_persona_offers_the_caller(db):
    user, other = await make_user(db), await make_user(db)
    persona = await _persona(db, await make_model(db), "Ops", 0)
    await connect_rows(db, user, persona)
    await _offer(db, persona)
    await _offer(db, persona)
    await _offer(db, persona, enabled=False)  # disabled — not counted
    # Personal skills are listed under their home persona for
    # their owner only: the caller's own counts on the card, another user's
    # on the same persona does not.
    await connect_rows(db, other, persona)
    mine = await _offer(db, persona)
    theirs = [await _offer(db, persona), await _offer(db, persona)]
    # A personal skill has no persona_skills row (a DB trigger enforces it).
    await db.execute(
        delete(PersonaSkill).where(PersonaSkill.skill_id.in_([mine.id, *(t.id for t in theirs)]))
    )
    mine.owner_user_id, mine.owner_persona_id = user.id, persona.id
    for skill in theirs:
        skill.owner_user_id, skill.owner_persona_id = other.id, persona.id
    await db.flush()

    rows = await _visible(user)
    assert [(p["name"], p["skill_count"]) for p in rows] == [("Ops", 3)]
    rows = await _visible(other)
    assert [(p["name"], p["skill_count"]) for p in rows] == [("Ops", 4)]


@pytest.mark.asyncio
async def test_a_connected_disabled_persona_is_not_shown(db):
    user = await make_user(db)
    persona = await _persona(db, await make_model(db), "Retired", 0, enabled=False)
    await connect_rows(db, user, persona)

    assert await _visible(user) == []


@pytest.mark.asyncio
async def test_another_users_connection_is_not_visible(db):
    user, other = await make_user(db), await make_user(db)
    persona = await _persona(db, await make_model(db), "Finance", 0)
    await connect_rows(db, other, persona)

    assert await _visible(user) == []


@pytest.mark.asyncio
async def test_history_follows_the_same_visible_set(db):
    user = await make_user(db)
    model = await make_model(db)
    connected = await _persona(db, model, "Connected", 0)
    hidden = await _persona(db, model, "Hidden", 1)
    await connect_rows(db, user, connected)

    assert await _history_status(user, connected) == 200
    assert await _history_status(user, hidden) == 404


@pytest.mark.asyncio
async def test_persona_lists_its_attached_tools_by_server_with_restricted_markers(db):
    """``servers`` lists what the persona's own run works
    with — a NULL attachment through the manifest, a list intersected with
    it, a disabled server absent; servers by name, tools by name — and
    marks ``restricted`` a tool the caller's profile denies."""

    from backend.db.models.configuration import McpServer
    from backend.tests.fixtures.persona_access import attach_server
    from backend.tests.fixtures.security_profiles import assign_profile

    def _server(name: str, *tools: str, enabled: bool = True) -> McpServer:
        return McpServer(
            display_name=name,
            base_url="https://mcp.example",
            enabled=enabled,
            capability_manifest={
                "tools": [{"name": t, "description": f"{t} tool", "inputSchema": {}} for t in tools]
            },
        )

    user = await make_user(db)
    persona = await _persona(db, await make_model(db), "Research", 0)
    await connect_rows(db, user, persona)
    github = _server("GitHub", "search", "open_pr")
    docs = _server("Docs", "read", "write")
    off = _server("Off", "x", enabled=False)
    db.add_all([github, docs, off])
    await db.flush()
    await attach_server(db, persona.id, github.id, None)
    await attach_server(db, persona.id, docs.id, ["read", "gone"])
    await attach_server(db, persona.id, off.id, None)
    await assign_profile(db, user.id, tools={(github.id, "open_pr"): "deny"})

    body = await _visible(user)

    assert body[0]["servers"] == [
        {
            "mcp_server_id": str(docs.id),
            "display_name": "Docs",
            "tools": [{"name": "read", "description": "read tool", "restricted": False}],
        },
        {
            "mcp_server_id": str(github.id),
            "display_name": "GitHub",
            "tools": [
                {"name": "open_pr", "description": "open_pr tool", "restricted": True},
                {"name": "search", "description": "search tool", "restricted": False},
            ],
        },
    ]
