"""Integration tests for the mobile OAuth consent return flow.

Covers POST /api/oauth/pending/{state}/mobile-return (scheme allowlist, ownership
guard) and the oauth_mcp_callback redirect behaviour when a mobile_return_url is
registered.

Requires a real PostgreSQL instance with pgcrypto (collhive_test database).
Migrations are applied once per session; each test runs inside a rolled-back
transaction (except where noted — callback tests commit via complete_consent, so
they use a committed session factory pattern with schema teardown at session end).
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.auth.jwt import get_current_user
from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer
from backend.db.models.identity import User
from backend.db.models.oauth_consent import OauthConsentPending
from backend.db.session import get_db
from backend.main import create_app
from backend.tests.fixtures.oauth_consent import stream_via_post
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


@pytest_asyncio.fixture
async def session_factory():
    """Fresh-engine sessionmaker for tests that must commit (callback path)."""
    engine = create_async_engine(ASYNC_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(db: AsyncSession) -> User:
    await db.flush()
    user = User(
        email=f"user-{uuid.uuid4()}@test.com",
        display_name="Test User",
        sso_subject=f"sub-{uuid.uuid4()}",
        role="user",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_user_committed(maker: async_sessionmaker) -> User:
    async with maker() as s:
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


async def _make_oauth_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
        base_url="https://example.com/mcp",
        auth_type="oauth",
        oauth_client_id="client-123",
        oauth_authorize_url="https://idp.example.com/authorize",
        oauth_token_url="https://idp.example.com/token",
        oauth_scopes=["read"],
    )
    db.add(server)
    await db.flush()
    return server


async def _make_oauth_server_committed(maker: async_sessionmaker) -> McpServer:
    async with maker() as s:
        server = McpServer(
            display_name=f"OAuth Server {uuid.uuid4().hex[:8]}",
            base_url="https://example.com/mcp",
            auth_type="oauth",
            oauth_client_id="client-123",
            oauth_authorize_url="https://idp.example.com/authorize",
            oauth_token_url="https://idp.example.com/token",
            oauth_scopes=["read"],
        )
        s.add(server)
        # Store an encrypted client secret so complete_consent can decrypt it.
        await s.flush()
        await s.execute(
            text(
                "UPDATE mcp_servers SET oauth_client_secret = pgp_sym_encrypt('secret-xyz', :key)"
                " WHERE id = :id"
            ),
            {"key": KEY, "id": str(server.id)},
        )
        await s.commit()
        await s.refresh(server)
        return server


async def _make_pending(
    db: AsyncSession,
    user: User,
    server: McpServer,
    *,
    return_url: str | None = None,
) -> OauthConsentPending:
    ctx: dict = {"reason": "initial"}
    if return_url is not None:
        ctx["mobile_return_url"] = return_url
    pending = OauthConsentPending(
        state=uuid.uuid4(),
        user_id=user.id,
        mcp_server_id=server.id,
        original_request_context=ctx,
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    db.add(pending)
    await db.flush()
    return pending


async def _make_pending_committed(
    maker: async_sessionmaker,
    user: User,
    server: McpServer,
    *,
    return_url: str | None = None,
) -> OauthConsentPending:
    ctx: dict = {"reason": "initial"}
    if return_url is not None:
        ctx["mobile_return_url"] = return_url
    async with maker() as s:
        pending = OauthConsentPending(
            state=uuid.uuid4(),
            user_id=user.id,
            mcp_server_id=server.id,
            original_request_context=ctx,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        s.add(pending)
        await s.commit()
        await s.refresh(pending)
        return pending


async def _ensure_public_url(maker: async_sessionmaker) -> None:
    from backend.db.models.tenant import TenantConfig

    async with maker() as s:
        cfg = (await s.execute(select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test Tenant",
                app_display_name="Test App",
                public_url="https://collhive.example.com",
            )
            s.add(cfg)
        else:
            cfg.public_url = "https://collhive.example.com"
        await s.commit()


async def _token_count(s: AsyncSession, user_id, server_id) -> int:
    return (
        await s.execute(
            text("SELECT count(*) FROM oauth_tokens WHERE user_id = :u AND mcp_server_id = :s"),
            {"u": str(user_id), "s": str(server_id)},
        )
    ).scalar_one()


def _make_app(user: User, db: AsyncSession):
    """Build a FastAPI app with auth overridden to the test fixtures.

    DB is not overridden here: the global `get_db` override
        (backend/tests/integration/conftest.py) already routes every app-routed DB
    call to this test's `db` session via the `_current_test_session` contextvar.
    """
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    return app


def _make_app_committed(user: User, maker: async_sessionmaker):
    """Build a FastAPI app with auth overridden; uses committed sessions for DB."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    async def override_db():
        async with maker() as s:
            yield s

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_db
    return app


# ---------------------------------------------------------------------------
# Scenario 1 — valid collhive:// return URL is accepted and persisted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_collhive_scheme_accepted(db):
    """POST with collhive:// return URL → 204 and mobile_return_url stored in JSONB."""
    user = await _make_user(db)
    server = await _make_oauth_server(db)
    pending = await _make_pending(db, user, server)
    state_str = str(pending.state)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{state_str}/mobile-return",
            json={"return_url": "collhive://oauth-done"},
        )

    assert resp.status_code == 204

    # Refresh the row (still in the same rolled-back transaction).
    await db.refresh(pending)
    stored_ctx = pending.original_request_context or {}
    assert stored_ctx.get("mobile_return_url") == "collhive://oauth-done"


# ---------------------------------------------------------------------------
# Scenario 2 — exp:// allowed in dev, rejected in production
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_exp_scheme_accepted_in_dev(db, monkeypatch):
    """POST with exp:// return URL is accepted for local development — the dev
    auth bypass on (exp:// needs the bypass, not merely a
    non-production ENVIRONMENT)."""
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    monkeypatch.setenv("ENVIRONMENT", "dev")
    user = await _make_user(db)
    server = await _make_oauth_server(db)
    pending = await _make_pending(db, user, server)
    state_str = str(pending.state)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{state_str}/mobile-return",
            json={"return_url": "exp://192.168.1.10:8081/--/oauth-done"},
        )

    assert resp.status_code == 204

    await db.refresh(pending)
    assert (pending.original_request_context or {}).get("mobile_return_url") == (
        "exp://192.168.1.10:8081/--/oauth-done"
    )


@pytest.mark.asyncio
async def test_register_exp_scheme_rejected_outside_dev_without_the_bypass(db, monkeypatch):
    """On a staging (non-production) deployment WITHOUT the
    dev bypass, exp:// is refused — an exp:// URL names any host's Expo
    project, so it could hand the claim handle to an attacker's app."""
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.delenv("DEV_AUTH_BYPASS", raising=False)

    user = await _make_user(db)
    server = await _make_oauth_server(db)
    pending = await _make_pending(db, user, server)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{pending.state}/mobile-return",
            json={"return_url": "exp://attacker.example.com:8081/--/oauth-done"},
        )

    assert resp.status_code == 422
    assert "DEV_AUTH_BYPASS" in resp.text
    await db.refresh(pending)
    assert "mobile_return_url" not in (pending.original_request_context or {})


@pytest.mark.asyncio
async def test_register_exp_scheme_rejected_in_production(db, monkeypatch):
    """POST with exp:// return URL is rejected with 422 when ENVIRONMENT=production."""
    monkeypatch.setenv("ENVIRONMENT", "production")

    user = await _make_user(db)
    server = await _make_oauth_server(db)
    pending = await _make_pending(db, user, server)
    state_str = str(pending.state)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{state_str}/mobile-return",
            json={"return_url": "exp://192.168.1.10:8081/--/oauth-done"},
        )

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Scenario 3 — https:// open-redirect is rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_https_scheme_rejected(db):
    """POST with https:// return URL → 422 (open-redirect guard)."""
    user = await _make_user(db)
    server = await _make_oauth_server(db)
    pending = await _make_pending(db, user, server)
    state_str = str(pending.state)

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{state_str}/mobile-return",
            json={"return_url": "https://evil.example.com/steal-tokens"},
        )

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Scenario 4 — wrong owner returns 404; unknown state returns 404
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_register_wrong_owner_returns_404(db):
    """POST against another user's pending state → 404 (ownership guard)."""
    owner = await _make_user(db)
    attacker = await _make_user(db)
    server = await _make_oauth_server(db)
    pending = await _make_pending(db, owner, server)
    state_str = str(pending.state)

    # App is authenticated as `attacker`, not `owner`.
    app = _make_app(attacker, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{state_str}/mobile-return",
            json={"return_url": "collhive://oauth-done"},
        )

    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_register_unknown_state_returns_404(db):
    """POST with a valid UUID that has no matching pending row → 404."""
    user = await _make_user(db)
    nonexistent_state = str(uuid.uuid4())

    app = _make_app(user, db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/api/oauth/pending/{nonexistent_state}/mobile-return",
            json={"return_url": "collhive://oauth-done"},
        )

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Scenario 5 — callback happy path with registered return URL → 302 to collhive://
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_happy_path_redirects_to_mobile_url(session_factory):
    """Callback with registered mobile_return_url → 302 to collhive://…?status=ok."""
    await _ensure_public_url(session_factory)
    user = await _make_user_committed(session_factory)
    server = await _make_oauth_server_committed(session_factory)
    pending = await _make_pending_committed(
        session_factory, user, server, return_url="collhive://oauth-done"
    )
    state_str = str(pending.state)

    # Mock the IdP token exchange so no real HTTP call is made.
    import httpx

    mock_response = httpx.Response(
        200,
        json={"access_token": "tok-abc", "token_type": "Bearer"},
        request=httpx.Request("POST", server.oauth_token_url),
    )

    app = _make_app_committed(user, session_factory)
    with patch("backend.oauth.consent.httpx.AsyncClient") as mock_client_cls:
        mock_http = AsyncMock()
        mock_http.__aenter__ = AsyncMock(return_value=mock_http)
        mock_http.__aexit__ = AsyncMock(return_value=False)
        mock_http.post = AsyncMock(return_value=mock_response)
        mock_http.stream = stream_via_post(mock_http.post)
        mock_client_cls.return_value = mock_http

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                f"/api/oauth/mcp/{server.id}/callback",
                params={"code": "auth-code-xyz", "state": state_str},
            )

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith("collhive://oauth-done")
    # `status=ready` (never the earlier `status=ok`, which an
    # app too old to claim would read as success and loop) and the one-time
    # claim handle in the fragment.
    base, _, fragment = location.partition("#")
    assert base == "collhive://oauth-done?status=ready"
    handle = parse_qs(fragment)["collhive_claim"][0]
    # No sensitive data in the redirect URL.
    assert "tok-abc" not in location
    assert "auth-code-xyz" not in location

    # Nothing is stored until the app claims it — as the user who started it.
    async with session_factory() as s:
        assert await _token_count(s, user.id, server.id) == 0
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        claimed = await client.post("/api/oauth/consents/claim", json={"handle": handle})
    assert claimed.status_code == 200, claimed.text
    async with session_factory() as s:
        assert await _token_count(s, user.id, server.id) == 1


# ---------------------------------------------------------------------------
# Scenario 6 — callback error path with registered return URL → redirect status=error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_error_param_redirects_with_status_error(session_factory):
    """IdP error param with registered mobile_return_url → 302 with status=error."""
    await _ensure_public_url(session_factory)
    user = await _make_user_committed(session_factory)
    server = await _make_oauth_server_committed(session_factory)
    pending = await _make_pending_committed(
        session_factory, user, server, return_url="collhive://oauth-done"
    )
    state_str = str(pending.state)

    app = _make_app_committed(user, session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get(
            f"/api/oauth/mcp/{server.id}/callback",
            params={
                "error": "access_denied",
                "error_description": "User denied access",
                "state": state_str,
            },
        )

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith("collhive://oauth-done")
    assert "status=error" in location
    # No sensitive description in the URL.
    assert "User denied access" not in location


# ---------------------------------------------------------------------------
# Scenario 7 — callback WITHOUT mobile return URL → HTML page (regression guard)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_without_mobile_url_returns_html(session_factory):
    """Callback with no registered return URL → HTML postMessage page (existing behaviour)."""
    await _ensure_public_url(session_factory)
    user = await _make_user_committed(session_factory)
    server = await _make_oauth_server_committed(session_factory)
    # No return_url registered.
    pending = await _make_pending_committed(session_factory, user, server)
    state_str = str(pending.state)

    import httpx

    mock_response = httpx.Response(
        200,
        json={"access_token": "tok-xyz", "token_type": "Bearer"},
        request=httpx.Request("POST", server.oauth_token_url),
    )

    app = _make_app_committed(user, session_factory)
    with patch("backend.oauth.consent.httpx.AsyncClient") as mock_client_cls:
        mock_http = AsyncMock()
        mock_http.__aenter__ = AsyncMock(return_value=mock_http)
        mock_http.__aexit__ = AsyncMock(return_value=False)
        mock_http.post = AsyncMock(return_value=mock_response)
        mock_http.stream = stream_via_post(mock_http.post)
        mock_client_cls.return_value = mock_http

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                f"/api/oauth/mcp/{server.id}/callback",
                params={"code": "auth-code-abc", "state": state_str},
            )

    # No mobile return URL → a 303 to the done page, the claim
    # handle in the fragment (the popup/desktop channel), not a mobile redirect.
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith(f"/api/oauth/mcp/{server.id}/done#collhive_claim=")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get(location.partition("#")[0])
    assert page.status_code == 200
    assert "text/html" in page.headers.get("content-type", "")
    body = page.text
    # Verify postMessage markers from render_oauth_done.
    assert "collhive-oauth-callback" in body
    assert "window.opener" in body
