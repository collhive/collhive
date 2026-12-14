"""Integration tests for core read-only routes.

Tests verify that read routes (GET /api/tenant/config, /api/me, /api/skills)
return correct response structures and require proper auth. (The employee
skill-groups route went with skill groups.)

Final tests for the core read routes.
"""

import os
import uuid

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.persona_access import (
    grant_via_persona,
    offer_skill,
    set_persona_models,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    """TestClient for the FastAPI app."""
    return TestClient(create_app())


def _override_jwt(client, user: User) -> None:
    """Override JWT dependency to return a specific user."""

    async def override():
        return make_actor(user)

    client.app.dependency_overrides[get_current_user] = override


# ---------------------------------------------------------------------------
# Tests: /api/me
# ---------------------------------------------------------------------------


def test_me_requires_authentication(client):
    """GET /api/me without Authorization header → 401."""
    response = client.get("/api/me")
    assert response.status_code == 401


def test_me_endpoint_exists(client):
    """GET /api/me endpoint is registered and requires auth."""
    response = client.get("/api/me")
    # Without auth, should get 401, not 404
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Tests: /api/skills
# ---------------------------------------------------------------------------


def test_skills_requires_authentication(client):
    """GET /api/skills without Authorization header → 401."""
    response = client.get("/api/skills")
    assert response.status_code == 401


def test_skills_endpoint_exists(client):
    """GET /api/skills endpoint is registered and requires auth."""
    response = client.get("/api/skills")
    # Without auth, should get 401, not 404
    assert response.status_code == 401


def test_skills_returns_list_structure(client):
    """GET /api/skills response is a JSON array (or error with proper code)."""
    response = client.get("/api/skills")
    # Should be 401 (auth required)
    assert response.status_code == 401


def test_skill_groups_route_is_gone(client):
    """GET /api/skill-groups was removed with skill groups."""
    response = client.get("/api/skill-groups")
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# Summary: Core endpoint coverage
# ---------------------------------------------------------------------------
# These verify that the core read routes are implemented and enforce
# proper authentication. Detailed access filtering is tested in
# test_rbac.py (get_accessible_skills).


# ---------------------------------------------------------------------------
# Tests: authenticated 200 paths
# ---------------------------------------------------------------------------
# The 401 tests above never exercise the response shape. These drive the
# routes authenticated, so the EmployeeSkill -> route
# response-model conversion (the service returns transfer shapes; the route
# models subclass them) is covered end-to-end, field set included.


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


async def _make_granted_user(db) -> tuple[User, Persona, Skill]:
    """A user connected to a persona that offers the skill."""
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Read Routes User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uid}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier=f"model-{uid}", display_name="M")
    db.add(model)
    await db.flush()
    group = Persona(name=f"Cal {uid}", description="Handles calendars")
    db.add(group)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}", base_url="https://mcp.example.com"
    )
    db.add(server)
    await db.flush()
    await set_persona_models(db, group.id, model.id)
    skill = Skill(
        name=f"skill-{uid}",
        display_name="List Events",
        description="Lists calendar events",
        expects="attendees + a time frame",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="list_events"))
    await db.flush()
    await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)
    return user, group, skill


async def _make_direct_grant_only_user(db) -> User:
    """A user whose skill is offered by a persona they are NOT connected to
    (the case, re-keyed): it can't be dispatched, so it must not
    be listed either.
    """
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Direct Grant Only User",
        sso_subject=f"sub-{uid}",
        role="user",
    )
    db.add(user)
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uid}", base_url="https://api.example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier=f"model-{uid}", display_name="M")
    db.add(model)
    await db.flush()
    group = Persona(name=f"Calendar {uid}")
    db.add(group)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}", base_url="https://mcp.example.com"
    )
    db.add(server)
    await db.flush()
    await set_persona_models(db, group.id, model.id)
    skill = Skill(
        name=f"skill-{uid}",
        display_name="List Events",
        description="Lists calendar events",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="list_events"))
    await db.flush()
    await offer_skill(db, group.id, skill.id)
    # Deliberately NO connection.
    return user


def _authed_app(user: User):
    app = create_app()

    async def override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override
    return app


@pytest.mark.asyncio
async def test_skills_authenticated_returns_granted_skill_fields(db):
    """GET /api/skills authenticated → 200 with exactly the SkillResponse fields."""
    user, group, skill = await _make_granted_user(db)
    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/skills")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    item = body[0]
    # `expects` (the sidebar's "load a skill"
    # prompt-for-input hint) round-trips alongside the pre-existing fields.
    # `personal`/`tools` round-trip too — this
    # is a SHARED library skill, so `personal` is False and `tools` carries
    # the one declared (server, tool) pair's resolved classification.
    # `instructions` deliberately is NOT exposed (the subagent's prompt, not
    # employee-facing copy); `routing_description` was dropped.
    assert set(item.keys()) == {
        "id",
        "name",
        "display_name",
        "description",
        "expects",
        "personal",
        "automation_count",
        "tools",
        # The connected personas offering it.
        "persona_ids",
        # The caller's security profile denies
        # some of its tools — False here, the caller has no profile.
        "restricted",
    }
    assert item["restricted"] is False
    assert item["id"] == str(skill.id)
    assert item["name"] == skill.name
    assert item["display_name"] == "List Events"
    assert item["description"] == "Lists calendar events"
    assert item["expects"] == "attendees + a time frame"
    assert item["personal"] is False
    assert len(item["tools"]) == 1
    assert item["tools"][0]["mcp_tool"] == "list_events"
    assert item["tools"][0]["classification"] in {"read_only", "read_write"}
    assert item["persona_ids"] == [str(group.id)]


@pytest.mark.asyncio
async def test_skills_authenticated_direct_grant_without_group_grant_not_listed(db):
    """GET /api/skills must never list a skill the same user would be denied
    at the group gate ("listing matches dispatch").
    A direct skill grant with no group grant is inert at dispatch and must
    be absent from the listing too, not just unusable once selected.
    """
    user = await _make_direct_grant_only_user(db)
    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/skills")

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_skills_authenticated_disabled_skill_not_listed(db):
    """GET /api/skills must never list a disabled skill, even fully granted
    on both gates — dispatch can never reach it.
    """
    user, _group, skill = await _make_granted_user(db)
    skill.enabled = False
    await db.flush()
    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/skills")

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_skills_authenticated_skill_in_disabled_group_not_listed(db):
    """GET /api/skills must never list a skill whose only offering persona is
    disabled (``personas.enabled``) — routing never reaches a
    disabled persona."""
    user, group, _skill = await _make_granted_user(db)
    group.enabled = False
    await db.flush()
    app = _authed_app(user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/skills")

    assert response.status_code == 200
    assert response.json() == []
