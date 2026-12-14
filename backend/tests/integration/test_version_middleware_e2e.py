"""Integration test: VersionEnforcementMiddleware end-to-end against a real
database.

``backend/tests/unit/test_version_middleware_fail_open.py`` either explodes
the session seam (never reaching the query) or patches ``get_version_config``
outright, and the pre-existing ``backend/tests/integration/test_version_middleware.py``
never drives an actual HTTP request through the middleware — it only checks
version-comparison logic and a raw DB read of ``tenant_config``. Neither
regression-locks the two behaviours that are
load-bearing:

  - no ``tenant_config`` row -> ``(None, None)`` -> request ALLOWED (not 426)
  - row present but ``min_app_version`` NULL (or ``""``) -> ``(None, ...)``
    -> request ALLOWED

...nor the real 426 path end-to-end. This file drives real requests (via
``httpx.ASGITransport``, the established route-test pattern) through
``VersionEnforcementMiddleware`` against real ``tenant_config`` rows, so a
future edit that makes ``backend.services.tenant_config.get_version_config``
raise on a missing row (instead of returning ``(None, None)``) — silently
degrading every request to fail-open-with-a-``logger.exception`` — would be
caught here, not just at the unit-test seam.

Uses the standard per-test rolled-back transaction (``db`` fixture, same
shape as every other integration test — see
``backend/tests/integration/conftest.py``): the session is published via
``_current_test_session`` so the app-routed session (via
``backend.services._session``, patched to the test factory for the whole
suite by the session-scoped ``patch_app_db_session`` fixture) reads the SAME
uncommitted transaction. Each test's ``tenant_config`` row (and any
``min_app_version`` it sets) is rolled back on teardown, so it can never leak
into a neighbouring test — see the module docstring on
``test_frontend_url.py``: seeding
``min_app_version`` for the whole test *process* would make every other HTTP
request in earshot receive 426, so each row here is scoped to its own
transaction and never committed.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.tenant import TenantConfig
from backend.middleware.version import VersionEnforcementMiddleware
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_VERSION_HEADER = "X-CollHive-App-Version"
_MIN_VERSION_HEADER = "X-CollHive-Min-Version"


@pytest_asyncio.fixture
async def db():
    """Standard per-test rolled-back transaction (same pattern as every other
    integration test file — see backend/tests/integration/conftest.py)."""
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


def _make_app() -> FastAPI:
    """A minimal app carrying only the middleware under test — mirrors
    ``test_version_middleware_fail_open.py``'s ``_make_app()``, deliberately
    NOT the full ``create_app()`` app: which route we hit is irrelevant to
    the middleware, which decides before routing occurs."""
    app = FastAPI()
    app.add_middleware(VersionEnforcementMiddleware)

    @app.get("/api/whatever")
    async def whatever() -> dict:
        return {"ok": True}

    return app


async def _insert_tenant_config(
    db: AsyncSession,
    *,
    min_app_version: str | None = None,
    support_email: str | None = "support@example.com",
) -> None:
    """Insert the singleton tenant_config row within the test's own
    (rolled-back) transaction. Never committed — see module docstring."""
    result = await db.execute(sa.select(TenantConfig).limit(1))
    cfg = result.scalar_one_or_none()
    if cfg is None:
        cfg = TenantConfig(
            tenant_name="Test Tenant",
            app_display_name="Test App",
            min_app_version=min_app_version,
            support_email=support_email,
        )
        db.add(cfg)
    else:
        cfg.min_app_version = min_app_version
        cfg.support_email = support_email
    await db.flush()


@pytest.mark.asyncio
async def test_no_tenant_config_row_allows_the_request(db):
    """No tenant_config row at all -> (None, None) -> request allowed, not 426."""
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "0.0.1"})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_min_app_version_null_allows_the_request(db):
    """Row present but min_app_version NULL -> (None, ...) -> request allowed."""
    await _insert_tenant_config(db, min_app_version=None)
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "0.0.1"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_min_app_version_empty_string_allows_the_request(db):
    """Row present but min_app_version is "" -> falsy -> request allowed
    (the middleware's ``if not min_version_str`` check treats "" like NULL)."""
    await _insert_tenant_config(db, min_app_version="")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "0.0.1"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_client_below_min_version_returns_426_with_header_and_support_email(db):
    await _insert_tenant_config(db, min_app_version="2.0.0", support_email="help@example.com")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "1.9.0"})

    assert resp.status_code == 426
    assert resp.headers[_MIN_VERSION_HEADER] == "2.0.0"
    body = resp.json()
    assert body["min_version"] == "2.0.0"
    assert body["support_email"] == "help@example.com"


@pytest.mark.asyncio
async def test_client_at_min_version_allows_the_request(db):
    await _insert_tenant_config(db, min_app_version="2.0.0")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "2.0.0"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_client_above_min_version_allows_the_request(db):
    await _insert_tenant_config(db, min_app_version="2.0.0")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "2.1.0"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_missing_version_header_with_min_set_returns_426(db):
    """A defensive 426 — a client that sends no version header at all, with a
    minimum configured, is treated as stale rather than trusted."""
    await _insert_tenant_config(db, min_app_version="2.0.0")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever")
    assert resp.status_code == 426
    assert resp.headers[_MIN_VERSION_HEADER] == "2.0.0"


@pytest.mark.asyncio
async def test_non_semver_web_latest_allows_the_request_via_invalid_version_path(db):
    """ "web-latest" cannot be compared to a numeric minimum -> InvalidVersion
    is caught -> always passes through, even with a minimum configured."""
    await _insert_tenant_config(db, min_app_version="2.0.0")
    app = _make_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/whatever", headers={_VERSION_HEADER: "web-latest"})
    assert resp.status_code == 200
