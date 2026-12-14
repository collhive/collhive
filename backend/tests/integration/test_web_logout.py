"""Integration tests for POST /api/auth/web/logout.

Covers the backend side of the signed-out landing page:
  1. OIDC configured + end_session_endpoint in discovery → 200, idp_logout_url contains
     the endpoint, client_id, and urlencoded post_logout_redirect_uri={public_url}/signed-out;
     session row is DELETED; Set-Cookie deletion headers present.
  2. OIDC not configured → idp_logout_url is null; session still deleted.
  3. Discovery doc WITHOUT end_session_endpoint → idp_logout_url is null.
  4. discover() RAISING → idp_logout_url is null (logout never blocked; session deleted).
  5. Session cookie no longer authenticates after logout (401 on /api/auth/web/me).

Requires a real PostgreSQL instance (collhive_test database).
Each test uses a committed session factory; session rows are committed by the route
internally, so per-test rollback is not used.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.auth.session import (
    _COOKIE_NAME,
    _CSRF_COOKIE_NAME,
    build_cookie_value,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    SessionTransport,
)
from backend.db.models.identity import User, WebSession
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_PUBLIC_URL = "https://collhive.example.com"
_FRONTEND_ORIGIN = "https://chat.example.com"
_OIDC_ISSUER = "https://idp.example.com"
_OIDC_CLIENT_ID = "my-client"
_END_SESSION_ENDPOINT = "https://idp.example.com/protocol/openid-connect/logout"


# ---------------------------------------------------------------------------
# Per-test: committed session factory (routes commit internally)
# ---------------------------------------------------------------------------


@pytest.fixture
def engine():
    eng = create_async_engine(ASYNC_URL)
    yield eng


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
    with_oidc: bool = False,
    frontend_url: str | None = None,
) -> None:
    """Upsert tenant_config with public_url; optionally seed OIDC fields and frontend_url."""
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

        if with_oidc:
            cfg.oidc_issuer = _OIDC_ISSUER
            cfg.oidc_client_id = _OIDC_CLIENT_ID
            cfg.oidc_scopes = "openid email"
        else:
            cfg.oidc_issuer = None
            cfg.oidc_client_id = None

        cfg.frontend_url = frontend_url

        await s.commit()


async def _make_user(sf: async_sessionmaker) -> User:
    async with sf() as s:
        await s.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_web_session(sf: async_sessionmaker, user: User) -> tuple[WebSession, str]:
    """Create a committed cookie-transport WebSession; return (session, cookie_value)."""
    now = datetime.now(UTC)
    async with sf() as s:
        session = WebSession(
            id=uuid.uuid4(),
            user_id=user.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.COOKIE,
            created_at=now,
            last_active_at=now,
            absolute_expires_at=now + timedelta(hours=24),
        )
        s.add(session)
        await s.commit()
        await s.refresh(session)

    cookie_value = build_cookie_value(session.id)
    return session, cookie_value


def _make_app_with_db(sf: async_sessionmaker):
    """Build a FastAPI app whose get_db dependency uses the test session factory."""
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    return app


# ---------------------------------------------------------------------------
# Scenario 1a — OIDC configured, no frontend_url → falls back to public_url
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logout_with_oidc_returns_idp_url_and_deletes_session(session_factory):
    """OIDC fully configured and end_session_endpoint in discovery doc.
    tenant_config.frontend_url is unset → post_logout_redirect_uri falls back to
    public_url (same-origin deployment).

    - 200 with idp_logout_url containing endpoint + client_id + urlencoded redirect.
    - Session row is deleted from DB.
    - Set-Cookie headers clear both session and CSRF cookies.
    """
    await _ensure_tenant_config(session_factory, with_oidc=True)
    user = await _make_user(session_factory)
    session, cookie_value = await _make_web_session(session_factory, user)

    discovery_doc = {
        "authorization_endpoint": f"{_OIDC_ISSUER}/authorize",
        "token_endpoint": f"{_OIDC_ISSUER}/token",
        "jwks_uri": f"{_OIDC_ISSUER}/jwks",
        "end_session_endpoint": _END_SESSION_ENDPOINT,
    }

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_web.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={_COOKIE_NAME: cookie_value},
        ) as client:
            resp = await client.post("/api/auth/web/logout")

    assert resp.status_code == 200
    body = resp.json()
    idp_url = body["idp_logout_url"]
    assert idp_url is not None

    # The URL must start with the end_session_endpoint.
    assert idp_url.startswith(_END_SESSION_ENDPOINT)

    # Parse and validate query params.
    parsed = urlparse(idp_url)
    params = parse_qs(parsed.query)
    assert params["client_id"] == [_OIDC_CLIENT_ID]
    post_logout_uri = params["post_logout_redirect_uri"][0]
    # No frontend_url set → falls back to public_url (same-origin deployment).
    assert post_logout_uri == f"{_PUBLIC_URL}/signed-out"

    # Session row must be gone.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None

    # Set-Cookie headers must delete both cookies (max-age=0 or expires in the past).
    set_cookie_header = resp.headers.get("set-cookie", "")
    assert _COOKIE_NAME in set_cookie_header
    assert _CSRF_COOKIE_NAME in set_cookie_header


# ---------------------------------------------------------------------------
# Scenario 1b — OIDC configured + tenant_config.frontend_url set → uses frontend origin
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logout_post_logout_uri_uses_frontend_origin_when_set(session_factory):
    """When tenant_config.frontend_url is set (cross-origin deployment), the
    post_logout_redirect_uri must use the frontend origin, not the backend
    public_url, so the IdP returns the browser to the correct /signed-out page.
    """
    await _ensure_tenant_config(session_factory, with_oidc=True, frontend_url=_FRONTEND_ORIGIN)
    user = await _make_user(session_factory)
    _, cookie_value = await _make_web_session(session_factory, user)

    discovery_doc = {
        "authorization_endpoint": f"{_OIDC_ISSUER}/authorize",
        "token_endpoint": f"{_OIDC_ISSUER}/token",
        "jwks_uri": f"{_OIDC_ISSUER}/jwks",
        "end_session_endpoint": _END_SESSION_ENDPOINT,
    }

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_web.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={_COOKIE_NAME: cookie_value},
        ) as client:
            resp = await client.post("/api/auth/web/logout")

    assert resp.status_code == 200
    body = resp.json()
    idp_url = body["idp_logout_url"]
    assert idp_url is not None

    parsed = urlparse(idp_url)
    params = parse_qs(parsed.query)
    post_logout_uri = params["post_logout_redirect_uri"][0]
    # frontend_url is set → redirect URI must use that origin, not public_url.
    assert post_logout_uri == f"{_FRONTEND_ORIGIN}/signed-out"
    assert _PUBLIC_URL not in post_logout_uri


# ---------------------------------------------------------------------------
# Scenario 2 — OIDC not configured → idp_logout_url null; session deleted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logout_without_oidc_returns_null_and_deletes_session(session_factory):
    """When OIDC is not configured (oidc_issuer / oidc_client_id are NULL),
    logout returns 200 with idp_logout_url=null; the session row is still deleted.
    """
    await _ensure_tenant_config(session_factory, with_oidc=False)
    user = await _make_user(session_factory)
    session, cookie_value = await _make_web_session(session_factory, user)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={_COOKIE_NAME: cookie_value},
    ) as client:
        resp = await client.post("/api/auth/web/logout")

    assert resp.status_code == 200
    body = resp.json()
    assert body["idp_logout_url"] is None

    # Session row must be gone.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None


# ---------------------------------------------------------------------------
# Scenario 3 — Discovery doc WITHOUT end_session_endpoint → null
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logout_discovery_doc_without_end_session_endpoint_returns_null(session_factory):
    """When the OIDC discovery document does not contain end_session_endpoint,
    idp_logout_url must be null (logout still succeeds).
    """
    await _ensure_tenant_config(session_factory, with_oidc=True)
    user = await _make_user(session_factory)
    session, cookie_value = await _make_web_session(session_factory, user)

    # Discovery doc deliberately missing end_session_endpoint.
    discovery_doc = {
        "authorization_endpoint": f"{_OIDC_ISSUER}/authorize",
        "token_endpoint": f"{_OIDC_ISSUER}/token",
        "jwks_uri": f"{_OIDC_ISSUER}/jwks",
    }

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_web.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={_COOKIE_NAME: cookie_value},
        ) as client:
            resp = await client.post("/api/auth/web/logout")

    assert resp.status_code == 200
    body = resp.json()
    assert body["idp_logout_url"] is None

    # Session row must be deleted regardless.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None


# ---------------------------------------------------------------------------
# Scenario 4 — discover() RAISING → null (logout never blocked; session deleted)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logout_discovery_failure_returns_null_and_still_deletes_session(session_factory):
    """When discover() raises (e.g. IdP unreachable), logout continues:
    idp_logout_url=null and the session row is still deleted.
    """
    await _ensure_tenant_config(session_factory, with_oidc=True)
    user = await _make_user(session_factory)
    session, cookie_value = await _make_web_session(session_factory, user)

    app = _make_app_with_db(session_factory)
    with patch(
        "backend.api.auth_web.discover",
        AsyncMock(side_effect=RuntimeError("IdP unreachable")),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            cookies={_COOKIE_NAME: cookie_value},
        ) as client:
            resp = await client.post("/api/auth/web/logout")

    # Must succeed despite the discovery failure.
    assert resp.status_code == 200
    body = resp.json()
    assert body["idp_logout_url"] is None

    # Session row must be deleted regardless.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None


# ---------------------------------------------------------------------------
# Scenario 5 — Session cookie no longer authenticates after logout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_cookie_rejected_after_logout(session_factory):
    """After POST /api/auth/web/logout, the same session cookie returns 401
    on an authenticated endpoint (/api/auth/web/me).
    """
    await _ensure_tenant_config(session_factory, with_oidc=False)
    user = await _make_user(session_factory)
    _, cookie_value = await _make_web_session(session_factory, user)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={_COOKIE_NAME: cookie_value},
    ) as client:
        # Verify the session works before logout.
        me_before = await client.get("/api/auth/web/me")
        assert me_before.status_code == 200

        # /api/auth/web/me must PERSIST last_seen_at. The
        # auth dependency returns a frozen Actor, so the route re-loads the
        # caller in its own session and writes through that row — a regression
        # to writing through a detached object would be SILENT (200 with no
        # row change), which is why this is asserted against the DB.
        async with session_factory() as s:
            refreshed = await s.get(User, user.id)
            assert refreshed.last_seen_at is not None, (
                "GET /api/auth/web/me did not persist last_seen_at — see "
                "backend/api/auth_web.py::web_me"
            )

        # Log out.
        logout_resp = await client.post("/api/auth/web/logout")
        assert logout_resp.status_code == 200

    # Re-issue the request with the old cookie on a fresh client to avoid
    # httpx per-request cookie deprecation warning.
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={_COOKIE_NAME: cookie_value},
    ) as client2:
        me_after = await client2.get("/api/auth/web/me")
    assert me_after.status_code == 401
