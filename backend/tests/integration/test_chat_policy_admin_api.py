"""Integration tests for the Chat Policy admin API.

Covers:
  System-config endpoints (PATCH/GET /api/admin/system/config) — chat-policy fields:
    1. PATCH sets all five chat-policy fields; GET round-trips them.
    2. PATCH with null clears a previously-set nullable field.
    3. PATCH with a non-existent model in guard_models → 422 (unknown_model).
    4. PATCH with a valid guard_models list (real LlmModel row) → 200.

  (The per-role chat-policy endpoints went with roles;
  a profile's chat policy is covered by test_chat_policy_profile.py.)

Design notes:
- Per-test transactional rollback, _make_app(), ASGITransport.
- system_config is a singleton (id=1, seeded by migrations).  PATCH tests update it
  directly via the HTTP endpoint; they rely on the transactional rollback to leave no
  permanent changes.  The guard_models validation tests create a real LlmModel
  (and its LlmProvider) in the test transaction.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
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
    """Create and flush an admin User within the test transaction."""
    uid = uuid.uuid4()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User, db: AsyncSession):
    """Build a FastAPI test app with overridden auth + DB session."""
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


async def _make_llm_model(db: AsyncSession):
    """Create a minimal LlmProvider + LlmModel and return the model."""
    from backend.db.models.providers import LlmModel, LlmProvider

    provider = LlmProvider(
        kind="openai_compatible",
        name=f"provider-{uuid.uuid4()}",
        base_url="https://example.com",
    )
    db.add(provider)
    await db.flush()

    model = LlmModel(
        provider_id=provider.id,
        model_identifier="test-model",
        display_name="Test Model",
    )
    db.add(model)
    await db.flush()
    return model


# ---------------------------------------------------------------------------
# Test 1: PATCH sets all five chat-policy fields; GET round-trips them
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_sets_all_chat_policy_fields(db):
    """PATCH /api/admin/system/config sets all 5 chat-policy fields; GET returns them."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    patch_body = {
        "chat_policy_enabled": True,
        "chat_policy_whitelist": "HR and benefits topics",
        "chat_policy_blacklist": "Competitor products",
        "chat_policy_refusal_message": "Sorry, that topic is restricted.",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        patch_resp = await client.patch("/api/admin/system/config", json=patch_body)
        get_resp = await client.get("/api/admin/system/config")

    assert patch_resp.status_code == 200, patch_resp.text
    patch_data = patch_resp.json()
    assert patch_data["chat_policy_enabled"] is True
    assert patch_data["chat_policy_whitelist"] == "HR and benefits topics"
    assert patch_data["chat_policy_blacklist"] == "Competitor products"
    assert patch_data["chat_policy_refusal_message"] == "Sorry, that topic is restricted."

    assert get_resp.status_code == 200, get_resp.text
    get_data = get_resp.json()
    assert get_data["chat_policy_enabled"] is True
    assert get_data["chat_policy_whitelist"] == "HR and benefits topics"
    assert get_data["chat_policy_blacklist"] == "Competitor products"
    assert get_data["chat_policy_refusal_message"] == "Sorry, that topic is restricted."


# ---------------------------------------------------------------------------
# Test 2: PATCH with null clears a nullable field
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_null_clears_nullable_field(db):
    """PATCH with null explicitly clears a previously-set nullable field."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # First set the whitelist
        await client.patch(
            "/api/admin/system/config",
            json={"chat_policy_whitelist": "HR topics"},
        )
        # Verify it was set
        mid_resp = await client.get("/api/admin/system/config")
        assert mid_resp.json()["chat_policy_whitelist"] == "HR topics"

        # Now clear it with null
        clear_resp = await client.patch(
            "/api/admin/system/config",
            json={"chat_policy_whitelist": None},
        )

    assert clear_resp.status_code == 200, clear_resp.text
    assert clear_resp.json()["chat_policy_whitelist"] is None


# ---------------------------------------------------------------------------
# Test 3: PATCH with a non-existent model in guard_models → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_nonexistent_guard_model_returns_422(db):
    """PATCH guard_models naming a UUID that has no LlmModel row → 422 with
    the shared model-settings refusal (it was a 400 on
    ``guard_model_id``)."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    fake_model_id = str(uuid.uuid4())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/system/config",
            json={"guard_models": [{"model_id": fake_model_id}]},
        )

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "unknown_model" and detail["setting"] == "guard_models"
    assert fake_model_id in detail["message"]


# ---------------------------------------------------------------------------
# Test 4: PATCH with a valid guard_models list (real row) → 200
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_valid_guard_model_accepted(db):
    """PATCH guard_models with a real LlmModel UUID → 200; list stored."""
    admin = await _make_admin_user(db)
    model = await _make_llm_model(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/system/config",
            json={"guard_models": [{"model_id": str(model.id)}]},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["guard_models"] == [{"model_id": str(model.id)}]
