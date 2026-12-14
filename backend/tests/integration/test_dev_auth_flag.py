"""Integration tests for the dev_auth_enabled flag in GET /api/tenant/config.

Verifies that the computed `dev_auth_enabled` field in the TenantConfigResponse
is driven exclusively by the DEV_AUTH_BYPASS env var and is never persisted to
the DB.

Three scenarios:
  1. DEV_AUTH_BYPASS=true  → dev_auth_enabled == true
  2. DEV_AUTH_BYPASS unset  → dev_auth_enabled == false
  3. DEV_AUTH_BYPASS=false  → dev_auth_enabled == false
"""

import os

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.constants import ENV_DEV_AUTH_BYPASS
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Per-test: function-scoped engine + session factory
# (avoids asyncpg "another operation is in progress" on shared pools)
# ---------------------------------------------------------------------------


@pytest.fixture
def engine():
    eng = create_async_engine(ASYNC_URL)
    yield eng


@pytest.fixture
def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# autouse: strip dev env vars so tests cannot silently use bypass paths
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Strip dev-only env vars so tests cannot silently use bypass paths."""
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN", "NEXT_PUBLIC_DEV_AUTH"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


async def _ensure_tenant_config(sf: async_sessionmaker) -> None:
    """Upsert a committed tenant_config row so the route does not 404."""
    async with sf() as s:
        result = await s.execute(sa.select(TenantConfig).limit(1))
        cfg = result.scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test Tenant",
                app_display_name="Test App",
                public_url="https://backend.example.com",
            )
            s.add(cfg)
        await s.commit()


def _make_app_with_db(sf: async_sessionmaker):
    """Build a FastAPI app whose get_db dependency points to the test DB."""
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    return app


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_auth_enabled_true_when_env_set(session_factory, monkeypatch):
    """GET /api/tenant/config returns dev_auth_enabled=true when DEV_AUTH_BYPASS=true."""
    await _ensure_tenant_config(session_factory)
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "true")

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/tenant/config")

    assert response.status_code == 200
    assert response.json()["dev_auth_enabled"] is True


@pytest.mark.asyncio
async def test_dev_auth_enabled_false_when_env_unset(session_factory):
    """GET /api/tenant/config returns dev_auth_enabled=false when DEV_AUTH_BYPASS is unset."""
    await _ensure_tenant_config(session_factory)
    # isolated_env fixture already deleted the var.
    assert os.environ.get(ENV_DEV_AUTH_BYPASS) is None

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/tenant/config")

    assert response.status_code == 200
    assert response.json()["dev_auth_enabled"] is False


@pytest.mark.asyncio
async def test_dev_auth_enabled_false_when_env_explicitly_false(session_factory, monkeypatch):
    """GET /api/tenant/config returns dev_auth_enabled=false when DEV_AUTH_BYPASS=false."""
    await _ensure_tenant_config(session_factory)
    monkeypatch.setenv(ENV_DEV_AUTH_BYPASS, "false")

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/tenant/config")

    assert response.status_code == 200
    assert response.json()["dev_auth_enabled"] is False
