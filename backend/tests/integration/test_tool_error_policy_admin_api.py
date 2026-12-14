"""Integration tests for the tool-error-policy admin API.

Covers PATCH/GET /api/admin/system/config for the `tool_error_policy` field:
  1. PATCH sets it; GET round-trips it.
  2. Omitting it on PATCH does not clear/reset it (exclude_unset semantics).
  3. An invalid value 422s (closed set enforced by the ToolErrorPolicy enum).
  4. The field defaults to retry_read_only for a freshly-seeded singleton.

Mirrors test_chat_policy_admin_api.py's fixtures/helpers exactly (same singleton
system_config row, same transactional-rollback DB fixture).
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
    await db.flush()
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


# ---------------------------------------------------------------------------
# Test 1: PATCH sets tool_error_policy; GET round-trips it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_sets_tool_error_policy(db):
    """PATCH /api/admin/system/config sets tool_error_policy; GET returns it."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        patch_resp = await client.patch(
            "/api/admin/system/config",
            json={"tool_error_policy": "retry_all"},
        )
        get_resp = await client.get("/api/admin/system/config")

    assert patch_resp.status_code == 200, patch_resp.text
    assert patch_resp.json()["tool_error_policy"] == "retry_all"

    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["tool_error_policy"] == "retry_all"


# ---------------------------------------------------------------------------
# Test 2: omitting the field on PATCH does not clear/reset it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_omitted_tool_error_policy_unchanged(db):
    """A PATCH that omits tool_error_policy must not touch the stored value."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Set it explicitly first.
        await client.patch(
            "/api/admin/system/config",
            json={"tool_error_policy": "terminate"},
        )
        # Now PATCH something unrelated, omitting tool_error_policy entirely.
        other_resp = await client.patch(
            "/api/admin/system/config",
            json={"maintenance_message": "scheduled maintenance"},
        )
        get_resp = await client.get("/api/admin/system/config")

    assert other_resp.status_code == 200, other_resp.text
    assert other_resp.json()["tool_error_policy"] == "terminate"
    assert other_resp.json()["maintenance_message"] == "scheduled maintenance"

    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["tool_error_policy"] == "terminate"


# ---------------------------------------------------------------------------
# Test 3: an invalid value 422s
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_system_config_invalid_tool_error_policy_returns_422(db):
    """A value outside {terminate, retry_read_only, retry_all} → 422, not 500."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/system/config",
            json={"tool_error_policy": "not-a-real-policy"},
        )

    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Test 4: default value on a freshly-seeded singleton is retry_read_only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_system_config_default_tool_error_policy(db):
    """GET without ever PATCHing returns the seeded default: retry_read_only."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/admin/system/config")

    assert resp.status_code == 200, resp.text
    assert resp.json()["tool_error_policy"] == "retry_read_only"
