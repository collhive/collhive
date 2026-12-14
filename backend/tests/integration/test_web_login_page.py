"""Integration tests for the web-chat login page contract.

Covers the post-refactor behaviour of:
  GET /api/auth/web/login    — OIDC-only; bypass branch removed
  GET /api/auth/web/dev-login — 404 unless DEV_AUTH_BYPASS=true, else mints dev session

Scenarios:
  1. /login with bypass ON + OIDC configured → 302 to IdP authorize URL (no session, no dev user).
  2. /login bypass ON + OIDC NOT configured → 302 to /login?error=oidc_not_configured (no session).
  3. /dev-login with bypass ON → 302, session cookie set, session row created, dev admin exists.
  4. /dev-login with bypass OFF → 404, no session row.
  5. /dev-login twice → same dev user reused (no duplicates), new session row each time is fine.
  6. Logout regression: dev-login → logout → session row gone.
  7. discover() connection failure → HTTPException(503), never a raw httpx error.
  8. discover() non-200 response → HTTPException(503).
  9. /login with OIDC configured but discovery failing (503) → 302 ?error=oidc_unavailable.
 10. /login with OIDC configured but missing authorization_endpoint → 302 ?error=oidc_unavailable.

Requires a real PostgreSQL instance (collhive_test database).
Each test uses a committed session factory; routes commit internally.
"""

import os
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.auth.oidc import clear_oidc_cache, discover
from backend.auth.session import _COOKIE_NAME
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User, WebSession
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_PUBLIC_URL = "https://collhive.example.com"
_OIDC_ISSUER = "https://idp.example.com"
_OIDC_CLIENT_ID = "my-client"
_DEV_SSO_SUBJECT = "dev:bypass"


# ---------------------------------------------------------------------------
# Per-test: committed session factory (routes commit internally)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def engine():
    """This used to be
    a plain (sync-generator) ``@pytest.fixture`` that never disposed the
    engine it created — see ``test_auth_sources_api.py``'s identical
    ``engine_committed`` fixture's docstring for the full mechanism (a
    leaked, eventually-GC'd connection left "idle in transaction",
    blocking the NEXT test file's ``_clean_slate`` ``TRUNCATE`` forever —
    the deterministic hang on this module's own six-file selection).
    Disposing in a ``finally`` makes teardown run even if the test raised.
    """
    eng = create_async_engine(ASYNC_URL)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest.fixture
def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# autouse: strip dev env vars so dev-bypass never silently leaks
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for var in ("DEV_AUTH_BYPASS", "DEV_AUTH_TOKEN", "NEXT_PUBLIC_DEV_AUTH", "ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


async def _ensure_tenant_config(
    sf: async_sessionmaker,
    *,
    with_oidc: bool = True,
) -> None:
    """Upsert tenant_config with public_url; optionally seed OIDC fields."""
    async with sf() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url=_PUBLIC_URL,
            )
            s.add(cfg)
        else:
            cfg.public_url = _PUBLIC_URL

        # The OIDC entry points now
        # actually refuse (409) when auth_sources == 'local'. Every
        # scenario in this file is exercising the OIDC flow itself, so it
        # needs SSO genuinely allowed ('both', not the column default
        # 'local') regardless of whether the OIDC fields themselves are
        # populated in this particular call.
        cfg.auth_sources = "both"

        if with_oidc:
            cfg.oidc_issuer = _OIDC_ISSUER
            cfg.oidc_client_id = _OIDC_CLIENT_ID
            cfg.oidc_scopes = "openid email"
        else:
            cfg.oidc_issuer = None
            cfg.oidc_client_id = None

        await s.commit()


async def _count_web_sessions(sf: async_sessionmaker) -> int:
    async with sf() as s:
        result = await s.execute(sa.select(sa.func.count()).select_from(WebSession))
        return result.scalar()


async def _count_users(sf: async_sessionmaker) -> int:
    async with sf() as s:
        result = await s.execute(sa.select(sa.func.count()).select_from(User))
        return result.scalar()


async def _dev_user(sf: async_sessionmaker) -> User | None:
    """Return the dev admin user if it exists, else None."""
    async with sf() as s:
        result = await s.execute(sa.select(User).where(User.sso_subject == _DEV_SSO_SUBJECT))
        return result.scalar_one_or_none()


def _make_app_with_db(sf: async_sessionmaker):
    """Build a FastAPI app whose get_db dependency uses the test session factory."""
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    return app


_DISCOVERY_DOC = {
    "authorization_endpoint": f"{_OIDC_ISSUER}/authorize",
    "token_endpoint": f"{_OIDC_ISSUER}/token",
    "jwks_uri": f"{_OIDC_ISSUER}/jwks.json",
}


# ---------------------------------------------------------------------------
# Scenario 1 — /login with bypass ON + OIDC configured → IdP redirect, no session/user
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_login_refused_with_409_when_auth_sources_local(session_factory, monkeypatch):
    """GET /api/auth/web/login must refuse (409) when auth_sources == 'local' — a direct
    navigation here must not reach the IdP when the tenant has SSO turned off, even though the
    login pages already hide the button that would normally link here."""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=True)
    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        cfg.auth_sources = "local"
        await s.commit()

    sessions_before = await _count_web_sessions(session_factory)

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_web.discover", AsyncMock(return_value=_DISCOVERY_DOC)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get("/api/auth/web/login")

    assert resp.status_code == 409
    assert "auth_sources is 'local'" in resp.json()["detail"]

    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before, "no session must be created on the refused path"


@pytest.mark.asyncio
async def test_login_oidc_configured_redirects_to_idp_no_session_created(
    session_factory, monkeypatch
):
    """GET /api/auth/web/login with DEV_AUTH_BYPASS=true and OIDC configured:
    - Redirects (302) to the IdP authorize URL.
    - Does NOT create a web_sessions row.
    - Does NOT create or update any User row (auto-mint branch is gone).
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=True)

    sessions_before = await _count_web_sessions(session_factory)
    users_before = await _count_users(session_factory)

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_web.discover", AsyncMock(return_value=_DISCOVERY_DOC)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get("/api/auth/web/login")

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith(f"{_OIDC_ISSUER}/authorize")
    assert "code_challenge=" in location
    assert "code_challenge_method=S256" in location
    assert "state=" in location

    # No session row must have been created.
    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before

    # No new user must have been created.
    users_after = await _count_users(session_factory)
    assert users_after == users_before

    # No session cookie must be set.
    assert _COOKIE_NAME not in resp.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# Scenario 2 — /login with bypass ON + OIDC NOT configured → friendly redirect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_oidc_not_configured_redirects_to_login_error_page(
    session_factory, monkeypatch
):
    """GET /api/auth/web/login with DEV_AUTH_BYPASS=true and OIDC NOT configured:
    - Returns 302 to {frontend}/login?error=oidc_not_configured.
    - Does NOT create a web_sessions row.
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=False)

    sessions_before = await _count_web_sessions(session_factory)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get("/api/auth/web/login")

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert "login" in location
    assert "error=oidc_not_configured" in location

    # No session row must have been created.
    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before

    # No session cookie set.
    assert _COOKIE_NAME not in resp.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# Scenario 3 — /dev-login with bypass ON → session cookie set, row created, dev admin exists
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_login_bypass_on_creates_session_and_dev_admin(session_factory, monkeypatch):
    """GET /api/auth/web/dev-login with DEV_AUTH_BYPASS=true:
    - Returns 302 with the session cookie (collhive_web_session) set.
    - Creates a WebSession row in the database.
    - The dev admin user exists (created if new, reused if existing).
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=False)

    sessions_before = await _count_web_sessions(session_factory)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get("/api/auth/web/dev-login")

    assert resp.status_code == 302

    # Session cookie must be set.
    set_cookie = resp.headers.get("set-cookie", "")
    assert _COOKIE_NAME in set_cookie

    # A new session row must have been created.
    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before + 1

    # The dev admin user must exist.
    dev_user = await _dev_user(session_factory)
    assert dev_user is not None
    assert dev_user.sso_subject == _DEV_SSO_SUBJECT


# ---------------------------------------------------------------------------
# Scenario 4 — /dev-login with bypass OFF → 404, no session row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_login_bypass_off_returns_404(session_factory):
    """GET /api/auth/web/dev-login with DEV_AUTH_BYPASS unset (effectively false):
    - Returns 404.
    - Does NOT create a WebSession row.
    - Does NOT create a dev user if none existed.
    """
    # isolated_env fixture already strips DEV_AUTH_BYPASS
    await _ensure_tenant_config(session_factory, with_oidc=False)

    sessions_before = await _count_web_sessions(session_factory)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get("/api/auth/web/dev-login")

    assert resp.status_code == 404

    # No new session row must have been inserted.
    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before

    # No session cookie set.
    assert _COOKIE_NAME not in resp.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# Scenario 5 — /dev-login twice → same dev user, new session each time is fine
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_login_twice_reuses_same_dev_user(session_factory, monkeypatch):
    """GET /api/auth/web/dev-login called twice with bypass ON:
    - The same dev admin user is reused (no duplicates with sso_subject=dev:bypass).
    - A new session row is created each time (two sessions total net of this test).
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=False)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp1 = await client.get("/api/auth/web/dev-login")
        resp2 = await client.get("/api/auth/web/dev-login")

    assert resp1.status_code == 302
    assert resp2.status_code == 302

    # Exactly one dev admin user with this sso_subject must exist.
    async with session_factory() as s:
        result = await s.execute(
            sa.select(sa.func.count()).select_from(User).where(User.sso_subject == _DEV_SSO_SUBJECT)
        )
        dev_user_count = result.scalar()
    assert dev_user_count == 1


# ---------------------------------------------------------------------------
# Scenario 6 — Logout regression: dev-login → logout → session row gone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_login_then_logout_removes_session(session_factory, monkeypatch):
    """GET /api/auth/web/dev-login followed by POST /api/auth/web/logout:
    - After logout, the WebSession row is deleted from the database.
    - The session cookie no longer authenticates /api/auth/web/me (401).
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=False)

    app = _make_app_with_db(session_factory)

    # Step 1: dev-login to obtain a session cookie.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        login_resp = await client.get("/api/auth/web/dev-login")

    assert login_resp.status_code == 302

    # Extract the session cookie value from the Set-Cookie header.
    set_cookie = login_resp.headers.get("set-cookie", "")
    assert _COOKIE_NAME in set_cookie

    # Parse out the cookie value from the raw header.
    cookie_value = None
    for part in set_cookie.split(";"):
        part = part.strip()
        if part.startswith(f"{_COOKIE_NAME}="):
            cookie_value = part[len(f"{_COOKIE_NAME}=") :]
            break
    assert cookie_value is not None

    # Derive the session UUID so we can check the DB row later.
    session_id_str = cookie_value.rsplit(".", 1)[0]
    session_uuid = uuid.UUID(session_id_str)

    # Verify the session row exists.
    async with session_factory() as s:
        session_row = await s.get(WebSession, session_uuid)
    assert session_row is not None

    # Step 2: logout using the cookie.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={_COOKIE_NAME: cookie_value},
    ) as client:
        logout_resp = await client.post("/api/auth/web/logout")

    assert logout_resp.status_code == 200

    # Session row must be gone after logout.
    async with session_factory() as s:
        gone = await s.get(WebSession, session_uuid)
    assert gone is None

    # The old cookie must no longer authenticate.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={_COOKIE_NAME: cookie_value},
    ) as client:
        me_resp = await client.get("/api/auth/web/me")
    assert me_resp.status_code == 401


# ---------------------------------------------------------------------------
# OIDC discovery graceful error handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_discover_connection_failure_raises_503_not_raw_httpx_error():
    """discover() wraps httpx.ConnectError → HTTPException(503).

    A raw httpx.RequestError must never propagate to callers; the fix in
    backend/auth/oidc.py::discover() must catch it and re-raise as an
    HTTPException with status 503.

    Cache must be bypassed: we use a unique issuer and call clear_oidc_cache()
    first to ensure no stale cache hit masks the failure.
    """
    clear_oidc_cache()
    # Use a unique issuer so no prior cache entry exists.
    unique_issuer = f"https://idp-unreachable-{uuid.uuid4()}.example.com"

    with patch("backend.auth.oidc.httpx.AsyncClient") as mock_client_cls:
        # Arrange: the async context manager's GET raises ConnectError.
        mock_http = AsyncMock()
        mock_http.get.side_effect = httpx.ConnectError("Connection refused")
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_http)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

        with pytest.raises(HTTPException) as exc_info:
            await discover(unique_issuer)

    assert exc_info.value.status_code == 503
    assert "unreachable" in exc_info.value.detail.lower()


@pytest.mark.asyncio
async def test_discover_non_200_response_raises_503():
    """discover() raises HTTPException(503) when the IdP returns a non-200 status.

    This covers the pre-existing non-200 branch (which predates) and
    confirms it remains intact alongside the new connection-failure branch.
    """
    clear_oidc_cache()
    unique_issuer = f"https://idp-bad-status-{uuid.uuid4()}.example.com"

    with patch("backend.auth.oidc.httpx.AsyncClient") as mock_client_cls:
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_http = AsyncMock()
        mock_http.get.return_value = mock_resp
        mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_http)
        mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)

        with pytest.raises(HTTPException) as exc_info:
            await discover(unique_issuer)

    assert exc_info.value.status_code == 503
    assert "500" in exc_info.value.detail


# ---------------------------------------------------------------------------
# Scenario 7 — /login with OIDC configured but discovery failing → oidc_unavailable
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_oidc_configured_but_discovery_fails_redirects_to_unavailable(
    session_factory, monkeypatch
):
    """GET /api/auth/web/login with OIDC configured but discover() raising HTTPException(503):
    - Returns 302 to {frontend}/login?error=oidc_unavailable (not a 500 or bubbled 503).
    - Does NOT create a web_sessions row.

    This is the core regression fix: an unreachable IdP previously
    caused an unhandled 500; the fix converts it to a friendly frontend redirect.
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=True)

    sessions_before = await _count_web_sessions(session_factory)

    app = _make_app_with_db(session_factory)
    with patch(
        "backend.api.auth_web.discover",
        AsyncMock(side_effect=HTTPException(503, "OIDC discovery failed: IdP unreachable")),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get("/api/auth/web/login")

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert "login" in location
    assert "error=oidc_unavailable" in location
    # Must point at the frontend URL, not the IdP.
    assert _OIDC_ISSUER not in location

    # No session row must have been created.
    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before

    # No session cookie set.
    assert _COOKIE_NAME not in resp.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# Scenario 8 — /login with OIDC configured but missing authorization_endpoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_oidc_configured_but_missing_auth_endpoint_redirects_to_unavailable(
    session_factory, monkeypatch
):
    """GET /api/auth/web/login with OIDC configured but discover() returning a doc
    that lacks ``authorization_endpoint``:
    - Returns 302 to {frontend}/login?error=oidc_unavailable.
    - Does NOT create a web_sessions row.
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_tenant_config(session_factory, with_oidc=True)

    sessions_before = await _count_web_sessions(session_factory)

    # Discovery doc intentionally missing authorization_endpoint.
    incomplete_doc = {
        "token_endpoint": f"{_OIDC_ISSUER}/token",
        "jwks_uri": f"{_OIDC_ISSUER}/jwks.json",
        # authorization_endpoint deliberately absent
    }

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_web.discover", AsyncMock(return_value=incomplete_doc)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get("/api/auth/web/login")

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert "login" in location
    assert "error=oidc_unavailable" in location
    # Must not redirect to the IdP (no authorization_endpoint available).
    assert _OIDC_ISSUER not in location

    # No session row must have been created.
    sessions_after = await _count_web_sessions(session_factory)
    assert sessions_after == sessions_before

    # No session cookie set.
    assert _COOKIE_NAME not in resp.headers.get("set-cookie", "")
