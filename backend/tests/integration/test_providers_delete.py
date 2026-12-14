"""Integration tests for DELETE /api/admin/providers/{id}.

Tests the safe-delete endpoint: four safety checks, cascade semantics,
and 404 for missing providers.
Requires a real PostgreSQL instance with pgcrypto (collhive_test database).
"""

import os
import uuid

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AuditStatus,
)
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.governance import AuditEvent
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.fixtures.model_lists import set_skill_models, set_system_models
from backend.tests.fixtures.persona_access import make_persona
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Function-scoped: rolled-back transaction per test
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_provider(db: AsyncSession, *, name: str | None = None) -> LlmProvider:
    provider = LlmProvider(
        kind="openai_compatible",
        name=name or f"provider-{uuid.uuid4()}",
        base_url="https://api.example.com",
    )
    db.add(provider)
    await db.flush()
    return provider


async def _make_credential(db: AsyncSession, provider_id: uuid.UUID) -> None:
    await db.execute(
        text(
            "INSERT INTO llm_provider_credentials (provider_id, api_key)"
            " VALUES (:provider_id, pgp_sym_encrypt(:api_key, :key))"
        ),
        {"provider_id": str(provider_id), "api_key": "sk-test", "key": KEY},
    )


async def _make_model(db: AsyncSession, provider_id: uuid.UUID) -> LlmModel:
    model = LlmModel(
        provider_id=provider_id,
        model_identifier="gpt-4o",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()
    return model


async def _make_mcp_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_skill(db: AsyncSession, model_id: uuid.UUID) -> Skill:
    server = await _make_mcp_server(db)
    skill = Skill(name=f"skill-{uuid.uuid4()}", display_name="Test Skill")
    db.add(skill)
    await db.flush()
    await set_skill_models(db, skill.id, model_id)
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="test-tool"))
    await db.flush()
    return skill


async def _make_audit_event(
    db: AsyncSession, user_id: uuid.UUID, model_id: uuid.UUID
) -> AuditEvent:
    event = AuditEvent(
        user_id=user_id,
        user_role="admin",
        supervisor_model_id=model_id,
        status=AuditStatus.SUCCESS,
    )
    db.add(event)
    await db.flush()
    return event


def _make_app(user: User, db: AsyncSession):
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_provider_success(db):
    """Provider with no models, no audit history, no assignments → 204; row gone."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{provider.id}")
    assert response.status_code == 204

    gone = await db.get(LlmProvider, provider.id)
    assert gone is None


@pytest.mark.asyncio
async def test_delete_provider_with_clean_models(db):
    """Provider with models but no audit/assignments → 204; provider and models gone."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    await _make_credential(db, provider.id)
    model = await _make_model(db, provider.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{provider.id}")
    assert response.status_code == 204

    assert await db.get(LlmProvider, provider.id) is None
    assert await db.get(LlmModel, model.id) is None


@pytest.mark.asyncio
async def test_delete_provider_blocked_by_audit_history(db):
    """Provider referenced in audit_tool_calls → 409 with audit_history: true."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    await _make_audit_event(db, user.id, model.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{provider.id}")
    assert response.status_code == 409
    assert response.json()["detail"]["audit_history"] is True


@pytest.mark.asyncio
async def test_delete_provider_blocked_by_system_assignment(db):
    """A provider model in a system setting's list → 409 with system_assignments."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)

    await set_system_models(db, "supervisor", model.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{provider.id}")
    assert response.status_code == 409
    assert "supervisor" in response.json()["detail"]["system_assignments"]


@pytest.mark.asyncio
async def test_delete_provider_blocked_by_persona(db):
    """Provider model a persona runs on → 409 with persona_assignments."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    model = await _make_model(db, provider.id)
    persona = await make_persona(db, model_id=model.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{provider.id}")
    assert response.status_code == 409
    assignments = response.json()["detail"]["persona_assignments"]
    assert any(a["id"] == str(persona.id) for a in assignments)


@pytest.mark.asyncio
async def test_delete_provider_blocked_by_skill(db):
    """Provider model assigned to a skill → 409 with skill_assignments."""
    user = await _make_admin_user(db)
    provider = await _make_provider(db)
    anchor_model = await _make_model(db, provider.id)

    skill = await _make_skill(db, anchor_model.id)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{provider.id}")
    assert response.status_code == 409
    assignments = response.json()["detail"]["skill_assignments"]
    assert any(a["id"] == str(skill.id) for a in assignments)


@pytest.mark.asyncio
async def test_delete_nonexistent_provider(db):
    """DELETE for a non-existent provider ID returns 404."""
    user = await _make_admin_user(db)

    async with AsyncClient(
        transport=ASGITransport(app=_make_app(user, db)), base_url="http://test"
    ) as client:
        response = await client.delete(f"/api/admin/providers/{uuid.uuid4()}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_delete_provider_requires_auth():
    """DELETE /api/admin/providers/:id returns 401 without auth."""
    client = TestClient(create_app())
    response = client.delete(f"/api/admin/providers/{uuid.uuid4()}")
    assert response.status_code == 401
