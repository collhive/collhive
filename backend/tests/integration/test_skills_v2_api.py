"""Skills v2 fields over HTTP.

``skills.instructions`` (migration 0103) round-trips through the real admin
REST adapter (``/api/admin/skills``) — create, read back, patch (omitted =
untouched, explicit ``null`` clears to ``''``) — and is never exposed on the
employee ``GET /api/skills`` listing. ``routing_description`` was dropped
by migration 0117: a body still carrying it is
refused with a 422, and no response carries it.
"""

from __future__ import annotations

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.personas import Persona
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.persona_access import grant_via_persona, set_persona_models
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


async def _make_user(db: AsyncSession, *, is_admin: bool) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="admin" if is_admin else "user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_group_and_server(db: AsyncSession) -> tuple[Persona, McpServer]:
    provider = LlmProvider(
        kind="openai_compatible", name=f"provider-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()
    group = Persona(name=f"persona-{uuid.uuid4()}")
    db.add(group)
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    await set_persona_models(db, group.id, model.id)
    return group, server


def _admin_app(user: User):
    app = create_app()

    async def _override():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return app


def _employee_app(user: User):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    return app


@pytest.mark.asyncio
async def test_admin_skill_instructions_round_trip(db):
    admin = await _make_user(db, is_admin=True)
    group, server = await _make_group_and_server(db)
    app = _admin_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/admin/skills",
            json={
                "display_name": "Summarise invoices",
                "persona_id": str(group.id),
                "instructions": "Always list totals in USD.",
                "tools": [{"mcp_server_id": str(server.id), "mcp_tool": "invoices.list"}],
            },
        )
        assert created.status_code == 201, created.text
        skill_id = created.json()["id"]
        assert created.json()["instructions"] == "Always list totals in USD."
        assert "routing_description" not in created.json()

        got = await client.get(f"/api/admin/skills/{skill_id}")
        assert got.status_code == 200
        assert got.json()["instructions"] == "Always list totals in USD."

        # A PATCH that omits the field leaves it untouched.
        renamed = await client.patch(
            f"/api/admin/skills/{skill_id}", json={"display_name": "Invoice summary"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["instructions"] == "Always list totals in USD."

        # An explicit null clears it (-> '').
        cleared = await client.patch(f"/api/admin/skills/{skill_id}", json={"instructions": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["instructions"] == ""

        patched = await client.patch(
            f"/api/admin/skills/{skill_id}", json={"instructions": "Totals in USD."}
        )
        assert patched.status_code == 200, patched.text

        listed = await client.get("/api/admin/skills", params={"persona_id": str(group.id)})
        assert listed.status_code == 200
        [row] = [s for s in listed.json() if s["id"] == skill_id]
        assert row["instructions"] == "Totals in USD."
        assert "routing_description" not in row

    row = await db.get(Skill, uuid.UUID(skill_id), populate_existing=True)
    assert row.instructions == "Totals in USD."


@pytest.mark.asyncio
async def test_admin_skill_legacy_routing_description_payload_is_422(db):
    """``routing_description`` was dropped (migration 0117). A
    create or patch still carrying it — even ``null`` or ``''`` — is a 422
    naming the field, and nothing is written; the same body without it
    succeeds."""
    admin = await _make_user(db, is_admin=True)
    group, server = await _make_group_and_server(db)
    app = _admin_app(admin)
    body = {
        "display_name": "Legacy client skill",
        "persona_id": str(group.id),
        "tools": [{"mcp_server_id": str(server.id), "mcp_tool": "t"}],
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        refused = await client.post(
            "/api/admin/skills", json={**body, "routing_description": "Old routing text."}
        )
        assert refused.status_code == 422, refused.text
        assert "routing_description" in refused.text
        count = (
            await db.execute(
                select(func.count())
                .select_from(Skill)
                .where(Skill.display_name == "Legacy client skill")
            )
        ).scalar_one()
        assert count == 0

        created = await client.post("/api/admin/skills", json=body)
        assert created.status_code == 201, created.text
        skill_id = created.json()["id"]

        for legacy_value in ("New routing.", None, ""):
            patched = await client.patch(
                f"/api/admin/skills/{skill_id}",
                json={"display_name": "Renamed", "routing_description": legacy_value},
            )
            assert patched.status_code == 422, (legacy_value, patched.text)
            assert "routing_description" in patched.text

        got = await client.get(f"/api/admin/skills/{skill_id}")
        assert got.json()["display_name"] == "Legacy client skill"


@pytest.mark.asyncio
async def test_admin_skill_create_without_instructions_defaults_to_empty(db):
    admin = await _make_user(db, is_admin=True)
    group, server = await _make_group_and_server(db)
    app = _admin_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/api/admin/skills",
            json={
                "display_name": "Plain skill",
                "persona_id": str(group.id),
                "tools": [{"mcp_server_id": str(server.id), "mcp_tool": "t"}],
            },
        )

    assert created.status_code == 201, created.text
    assert created.json()["instructions"] == ""


@pytest.mark.asyncio
async def test_employee_skills_listing_exposes_neither_instructions_nor_routing_description(db):
    user = await _make_user(db, is_admin=False)
    group, server = await _make_group_and_server(db)
    skill = Skill(
        name=f"skill-{uuid.uuid4()}",
        display_name="Invocable",
        description="Handles invocable things.",
        instructions="SECRET task prompt",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="t"))
    await db.flush()
    await grant_via_persona(db, user_id=user.id, skill_id=skill.id, persona_id=group.id)
    app = _employee_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/skills")

    assert resp.status_code == 200, resp.text
    [row] = [s for s in resp.json() if s["id"] == str(skill.id)]
    assert row["description"] == "Handles invocable things."
    assert "instructions" not in row
    assert "routing_description" not in row
