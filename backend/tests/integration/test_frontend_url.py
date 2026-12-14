"""Integration tests for tenant_config.frontend_url feature.

Covers:
  1. get_frontend_url: row with frontend_url set → returns it (stripped, no trailing slash).
  2. get_frontend_url: frontend_url NULL but public_url set → falls back to public_url.
  3. get_frontend_url: both NULL → raises RuntimeError (from public_url guard).
  4. Admin PATCH frontend_url valid https URL → 200, persisted + in Response.
  5. PATCH frontend_url with no scheme → 422.
  6. PATCH frontend_url=null → clears the column (exclude_unset path).
  7. PATCH frontend_url http:// when ENVIRONMENT=production → 422.
  8. dev-login redirect target uses frontend_url when set (not public_url).
  9. Seed backfill: WEB_ALLOWED_ORIGIN env set + existing row with frontend_url NULL
     → seed_tenant_config populates frontend_url.

Requires a real PostgreSQL instance (collhive_test database).
Tests 1–3 use a rolled-back transaction; tests 4–9 use committed sessions because
routes/seeding call db.commit() internally.
"""

import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app
from backend.services._tenant_config_urls import get_frontend_url
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_PUBLIC_URL = "https://backend.example.com"
_FRONTEND_URL = "  https://chat.example.com/  "  # intentional whitespace + trailing slash
_FRONTEND_URL_CLEAN = "https://chat.example.com"


# ---------------------------------------------------------------------------
# Per-test rolled-back transaction (for direct DB helper tests)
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
# Per-test committed session factory (for route tests that call db.commit())
# ---------------------------------------------------------------------------


@pytest.fixture
def engine_committed():
    eng = create_async_engine(ASYNC_URL)
    yield eng


@pytest.fixture
def session_factory(engine_committed):
    return async_sessionmaker(engine_committed, expire_on_commit=False)


# ---------------------------------------------------------------------------
# autouse: strip dev env vars
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in (
        "DEV_AUTH_BYPASS",
        "DEV_AUTH_TOKEN",
        "NEXT_PUBLIC_DEV_AUTH",
        "ENVIRONMENT",
        "WEB_ALLOWED_ORIGIN",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


async def _upsert_tenant_config(
    db: AsyncSession,
    *,
    public_url: str | None = _PUBLIC_URL,
    frontend_url: str | None = None,
) -> TenantConfig:
    """Upsert the singleton tenant_config row within the given session."""
    result = await db.execute(sa.select(TenantConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(
            tenant_name="Test",
            app_display_name="Test",
            public_url=public_url,
            frontend_url=frontend_url,
        )
        db.add(cfg)
    else:
        cfg.public_url = public_url
        cfg.frontend_url = frontend_url
    await db.flush()
    return cfg


async def _ensure_tenant_config_committed(
    sf: async_sessionmaker,
    *,
    public_url: str | None = _PUBLIC_URL,
    frontend_url: str | None = None,
) -> None:
    """Upsert tenant_config in a committed session (for route tests)."""
    async with sf() as s:
        result = await s.execute(sa.select(TenantConfig).limit(1))
        cfg = result.scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url=public_url,
                frontend_url=frontend_url,
            )
            s.add(cfg)
        else:
            cfg.public_url = public_url
            cfg.frontend_url = frontend_url
        await s.commit()


async def _make_admin_user_committed(sf: async_sessionmaker) -> User:
    """Create an admin User in a committed session."""
    async with sf() as s:
        uid = uuid.uuid4()
        await s.flush()
        user = User(
            email=f"admin-{uid}@test.local",
            display_name="Test Admin",
            sso_subject=f"sub-admin-{uid}",
            role="admin",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


def _make_app_with_db(sf: async_sessionmaker, admin_user: User | None = None):
    """Build a FastAPI app with DB override; optionally bypass auth as admin."""
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db

    if admin_user is not None:

        async def override_admin():
            return make_actor(admin_user)

        app.dependency_overrides[get_current_user] = override_admin
        app.dependency_overrides[get_admin_user] = override_admin

    return app


# ---------------------------------------------------------------------------
# Test 1 — get_frontend_url: frontend_url set → returns it stripped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_frontend_url_returns_stripped_value_when_set(db):
    """get_frontend_url returns the stripped, slash-removed value when set."""
    await _upsert_tenant_config(db, frontend_url=_FRONTEND_URL)
    result = await get_frontend_url(db)
    # strip() + rstrip("/") applied inside the helper.
    assert result == _FRONTEND_URL_CLEAN


# ---------------------------------------------------------------------------
# Test 2 — get_frontend_url: frontend_url NULL, public_url set → fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_frontend_url_falls_back_to_public_url_when_frontend_url_null(db):
    """get_frontend_url returns public_url when frontend_url is NULL."""
    await _upsert_tenant_config(db, public_url=_PUBLIC_URL, frontend_url=None)
    result = await get_frontend_url(db)
    assert result == _PUBLIC_URL


# ---------------------------------------------------------------------------
# Test 3 — get_frontend_url: both NULL → RuntimeError
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_frontend_url_raises_when_both_null(db):
    """get_frontend_url raises RuntimeError when both frontend_url and public_url are NULL."""
    await _upsert_tenant_config(db, public_url=None, frontend_url=None)
    with pytest.raises(RuntimeError, match="public_url"):
        await get_frontend_url(db)


# ---------------------------------------------------------------------------
# Test 4 — Admin PATCH frontend_url valid https URL → 200, persisted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_frontend_url_valid_https_returns_200_and_persists(session_factory):
    """PATCH /api/admin/tenant/config with valid https frontend_url → 200 + in Response."""
    await _ensure_tenant_config_committed(session_factory, public_url=_PUBLIC_URL)
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    target_url = "https://chat.example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/tenant/config",
            json={"frontend_url": target_url},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["frontend_url"] == target_url

    # Verify the value is persisted to the DB.
    async with session_factory() as s:
        result = await s.execute(sa.select(TenantConfig).limit(1))
        cfg = result.scalar_one()
    assert cfg.frontend_url == target_url


# ---------------------------------------------------------------------------
# Test 5 — PATCH frontend_url with no scheme → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_frontend_url_no_scheme_returns_422(session_factory):
    """PATCH frontend_url without http/https scheme → 422 Unprocessable Entity."""
    await _ensure_tenant_config_committed(session_factory, public_url=_PUBLIC_URL)
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/tenant/config",
            json={"frontend_url": "chat.example.com"},
        )

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Test 6 — PATCH frontend_url=null → clears the column
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_frontend_url_null_clears_column(session_factory):
    """PATCH {frontend_url: null} clears tenant_config.frontend_url (exclude_unset path)."""
    # Start with frontend_url set.
    await _ensure_tenant_config_committed(
        session_factory,
        public_url=_PUBLIC_URL,
        frontend_url="https://chat.example.com",
    )
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/tenant/config",
            json={"frontend_url": None},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["frontend_url"] is None

    # Verify the column is NULL in the DB.
    async with session_factory() as s:
        result = await s.execute(sa.select(TenantConfig).limit(1))
        cfg = result.scalar_one()
    assert cfg.frontend_url is None


# ---------------------------------------------------------------------------
# Test 7 — PATCH frontend_url http:// in production → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_frontend_url_http_in_production_returns_422(session_factory, monkeypatch):
    """PATCH frontend_url with http:// scheme when ENVIRONMENT=production → 422."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    await _ensure_tenant_config_committed(session_factory, public_url=_PUBLIC_URL)
    admin = await _make_admin_user_committed(session_factory)
    app = _make_app_with_db(session_factory, admin_user=admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.patch(
            "/api/admin/tenant/config",
            json={"frontend_url": "http://chat.example.com"},
        )

    assert resp.status_code == 422
    detail = resp.json().get("detail", "")
    assert "https" in detail.lower()


# ---------------------------------------------------------------------------
# Test 8 — dev-login redirect target uses frontend_url when set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_login_redirect_uses_frontend_url_when_set(session_factory, monkeypatch):
    """GET /api/auth/web/dev-login with frontend_url set → 302 Location starts with frontend_url."""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    frontend = "https://chat.acme.com"
    await _ensure_tenant_config_committed(
        session_factory,
        public_url=_PUBLIC_URL,
        frontend_url=frontend,
    )
    app = _make_app_with_db(session_factory)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get("/api/auth/web/dev-login")

    assert resp.status_code == 302
    location = resp.headers["location"]
    # The redirect must go to frontend_url, not to public_url.
    assert location.startswith(frontend), f"Expected {frontend!r} prefix, got {location!r}"
    assert _PUBLIC_URL not in location


# ---------------------------------------------------------------------------
# Test 9 — Seed backfill from WEB_ALLOWED_ORIGIN
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_seed_backfills_frontend_url_from_env(session_factory, monkeypatch):
    """seed_tenant_config() populates frontend_url from WEB_ALLOWED_ORIGIN when
    the existing row has frontend_url IS NULL and the env var is set.

    NOTE: seed_tenant_config uses backend.db.seed.AsyncSessionLocal which reads
    DATABASE_URL. We patch it to use the test session factory so the backfill
    writes to the test database.
    """
    env_value = "https://chat.seed-test.com"
    monkeypatch.setenv("WEB_ALLOWED_ORIGIN", env_value)
    monkeypatch.setenv("PUBLIC_URL", _PUBLIC_URL)  # keep PUBLIC_URL for the seed guard

    # Ensure the row already exists with frontend_url NULL.
    await _ensure_tenant_config_committed(
        session_factory,
        public_url=_PUBLIC_URL,
        frontend_url=None,
    )

    from backend import db as db_pkg  # noqa: PLC0415
    from backend.db.seed import seed_tenant_config

    # Patch AsyncSessionLocal used by seed_tenant_config to point at the test DB.
    with patch.object(db_pkg.seed, "AsyncSessionLocal", session_factory):
        await seed_tenant_config()

    async with session_factory() as s:
        result = await s.execute(sa.select(TenantConfig).limit(1))
        cfg = result.scalar_one()

    # Trailing "/" is stripped by _frontend_url_from_env.
    assert cfg.frontend_url == env_value.rstrip("/")
