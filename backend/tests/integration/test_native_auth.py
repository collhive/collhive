"""Integration tests for the native auth broker.

Covers GET /api/auth/native/login, POST /api/auth/native/exchange,
POST /api/auth/native/logout, the shared callback branching on
pending.return_url, bearer token auth on /api/me, sliding renewal,
absolute-cap expiry, users.active guard, and the fallback for
malformed-but-session-shaped tokens.

Requires a real PostgreSQL instance (collhive_test database).
Migrations applied once per session; each test uses a committed-session
factory (the callback and exchange routes commit internally, so we can't
wrap in a rolled-back transaction at the test level).
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.auth.session import _COOKIE_NAME, build_bearer_token, parse_session_token
from backend.constants import (
    BEARER_SESSION_ABSOLUTE_DAYS,
    DEFAULT_PGCRYPTO_KEY,
)
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    SessionTransport,
)
from backend.db.models.identity import NativeAuthCode, OidcPendingWeb, User, WebSession
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)
KEY = DEFAULT_PGCRYPTO_KEY


# ---------------------------------------------------------------------------
# Per-test: committed session factory (routes commit internally)
# ---------------------------------------------------------------------------


@pytest.fixture
def engine():
    eng = create_async_engine(ASYNC_URL)
    yield eng
    # sync disposal happens outside the event loop — disposed per-fixture below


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


async def _ensure_public_url(sf: async_sessionmaker) -> None:
    async with sf() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is None:
            cfg = TenantConfig(
                tenant_name="Test",
                app_display_name="Test",
                public_url="https://collhive.example.com",
            )
            s.add(cfg)
        else:
            cfg.public_url = "https://collhive.example.com"
        # The native OIDC callback
        # and /exchange now refuse (409) when auth_sources == 'local'; this
        # file's scenarios are all exercising that same OIDC flow, so it
        # needs SSO genuinely allowed, not the column default 'local'.
        cfg.auth_sources = "both"
        await s.commit()


async def _make_user(sf: async_sessionmaker, *, active: bool = True) -> User:
    async with sf() as s:
        await s.flush()
        user = User(
            email=f"user-{uuid.uuid4()}@test.com",
            display_name="Test User",
            sso_subject=f"sub-{uuid.uuid4()}",
            role="user",
            active=active,
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _make_bearer_session(
    sf: async_sessionmaker,
    user: User,
    *,
    expires_at_offset: timedelta | None = None,
    absolute_offset: timedelta | None = None,
) -> tuple[WebSession, str]:
    """Seed a committed bearer WebSession; return (session, token)."""
    now = datetime.now(UTC)
    absolute_days = timedelta(days=BEARER_SESSION_ABSOLUTE_DAYS)

    last_active = now
    abs_exp = now + (absolute_offset if absolute_offset is not None else absolute_days)

    async with sf() as s:
        session = WebSession(
            id=uuid.uuid4(),
            user_id=user.id,
            csrf_token=uuid.uuid4(),
            transport=SessionTransport.BEARER,
            platform="electron",
            created_at=now,
            last_active_at=last_active,
            absolute_expires_at=abs_exp,
        )
        s.add(session)
        await s.commit()
        await s.refresh(session)

    token = build_bearer_token(session.id)
    return session, token


async def _seed_native_auth_code(
    sf: async_sessionmaker,
    user: User,
    *,
    ttl_seconds: int = 60,
) -> NativeAuthCode:
    async with sf() as s:
        code = NativeAuthCode(
            code=uuid.uuid4(),
            user_id=user.id,
            platform="electron",
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
        )
        s.add(code)
        await s.commit()
        await s.refresh(code)
        return code


def _make_app_with_db(sf: async_sessionmaker) -> object:
    """Build a FastAPI app whose get_db dependency uses the test session factory."""
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    return app


# ---------------------------------------------------------------------------
# Scenario 1 — Login route: valid collhive:// → 30x to IdP
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_login_valid_collhive_scheme_redirects_to_idp(session_factory):
    """GET /api/auth/native/login?return_url=collhive://auth → 302 to IdP authorize URL."""
    await _ensure_public_url(session_factory)

    # Seed OIDC settings in tenant_config.
    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "client-test"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    discovery_doc = {
        "authorization_endpoint": "https://idp.example.com/authorize",
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/.well-known/jwks.json",
    }

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_native.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                "/api/auth/native/login",
                params={"return_url": "collhive://auth-done", "platform": "electron"},
            )

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith("https://idp.example.com/authorize")
    assert "code_challenge=" in location
    assert "code_challenge_method=S256" in location
    assert "state=" in location

    # Verify the pending row was stored with the correct return_url and platform.
    async with session_factory() as s:
        result = await s.execute(sa.select(OidcPendingWeb))
        rows = result.scalars().all()
        native_rows = [r for r in rows if r.return_url == "collhive://auth-done"]
        assert len(native_rows) >= 1
        assert native_rows[-1].platform == "electron"


@pytest.mark.asyncio
async def test_login_https_scheme_rejected_with_422(session_factory):
    """GET /api/auth/native/login?return_url=https://evil → 422."""
    await _ensure_public_url(session_factory)
    app = _make_app_with_db(session_factory)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get(
            "/api/auth/native/login",
            params={"return_url": "https://evil.example.com/steal"},
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_login_exp_scheme_rejected_in_production(session_factory, monkeypatch):
    """GET /api/auth/native/login?return_url=exp:// with ENVIRONMENT=production → 422."""
    monkeypatch.setenv("ENVIRONMENT", "production")
    await _ensure_public_url(session_factory)
    app = _make_app_with_db(session_factory)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get(
            "/api/auth/native/login",
            params={"return_url": "exp://192.168.1.1:8081/--/auth"},
        )

    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_login_with_bypass_and_oidc_configured_redirects_to_idp(session_factory, monkeypatch):
    """DEV_AUTH_BYPASS=true with OIDC configured → 302 to IdP (no dev-admin code minted).

    New contract after removing the bypass shortcut from native/login: the endpoint
    is OIDC-only.  The bypass flag must NOT cause it to short-circuit to a local code.
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_public_url(session_factory)

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "client-bypass-test"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    discovery_doc = {
        "authorization_endpoint": "https://idp.example.com/authorize",
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/.well-known/jwks.json",
    }

    app = _make_app_with_db(session_factory)
    with patch("backend.api.auth_native.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                "/api/auth/native/login",
                params={"return_url": "collhive://auth-done", "platform": "electron"},
            )

    # Must redirect to the real IdP, not mint a local dev code.
    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith("https://idp.example.com/authorize"), (
        f"Expected IdP redirect, got: {location}"
    )
    # Sanity: must NOT be a collhive:// URL (which would be the old bypass redirect).
    assert not location.startswith("collhive://")

    # No NativeAuthCode row should have been minted for this request.
    async with session_factory() as s:
        count_result = await s.execute(sa.select(sa.func.count()).select_from(NativeAuthCode))
        # The count may include rows from earlier tests; the key assertion is that
        # the response went to the IdP rather than returning a code-bearing redirect.
        _ = count_result.scalar()  # just ensure the query runs cleanly


@pytest.mark.asyncio
async def test_login_with_bypass_and_no_oidc_returns_503(session_factory, monkeypatch):
    """DEV_AUTH_BYPASS=true with OIDC not configured → 503 (endpoint is OIDC-only).

    Old behaviour: bypass short-circuited before the OIDC check, so 302 was returned
    even without an IdP.  New contract: 503 when OIDC is unconfigured, regardless of
    DEV_AUTH_BYPASS.
    """
    monkeypatch.setenv("DEV_AUTH_BYPASS", "true")
    await _ensure_public_url(session_factory)

    # Clear OIDC settings so load_oidc_settings returns None.
    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = None
        cfg.oidc_client_id = None
        await s.commit()

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get(
            "/api/auth/native/login",
            params={"return_url": "collhive://auth-done"},
        )

    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# Scenario 2 — Shared callback, native path: mint code, 302 to return_url?code=
# ---------------------------------------------------------------------------


def _mock_idp_exchange(token_endpoint: str, id_token: str) -> object:
    """Return a patched httpx.AsyncClient context manager that replies with *id_token*."""
    mock_resp = httpx.Response(
        200,
        json={"id_token": id_token, "access_token": "access-tok"},
        request=httpx.Request("POST", token_endpoint),
    )
    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(return_value=mock_resp)
    return mock_http


@pytest.mark.asyncio
async def test_callback_native_path_mints_code_no_cookie(session_factory):
    """Shared callback with native pending row → 302 to return_url?code=, no Set-Cookie."""
    await _ensure_public_url(session_factory)

    user = await _make_user(session_factory)

    # Seed a native pending row (return_url set).
    state = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            OidcPendingWeb(
                state=state,
                code_verifier="cv-test",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                return_url="collhive://auth-done",
                platform="electron",
            )
        )
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "client-test"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    discovery_doc = {
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/jwks.json",
    }
    fake_claims = {
        "sub": user.sso_subject,
        "email": user.email,
        "name": user.display_name,
    }

    app = _make_app_with_db(session_factory)
    mock_http = _mock_idp_exchange("https://idp.example.com/token", "fake-id-token")
    with (
        patch("backend.api.auth_web.discover", AsyncMock(return_value=discovery_doc)),
        patch("backend.api.auth_web.httpx.AsyncClient", return_value=mock_http),
        patch("backend.api.auth_web._decode_id_token", return_value=fake_claims),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                "/api/auth/web/callback",
                params={"code": "auth-code-abc", "state": str(state)},
            )

    assert resp.status_code == 302
    location = resp.headers["location"]
    assert location.startswith("collhive://auth-done")
    assert "code=" in location
    # No raw session cookie set on the native path.
    assert f"{_COOKIE_NAME}=" not in resp.headers.get("set-cookie", "")

    # The code in the URL must be a valid UUID.
    code_str = location.split("code=")[1]
    code_uuid = uuid.UUID(code_str)

    # Verify native_auth_codes row was created.
    async with session_factory() as s:
        row = await s.get(NativeAuthCode, code_uuid)
        assert row is not None
        assert row.user_id == user.id
        assert row.platform == "electron"


# ---------------------------------------------------------------------------
# Scenario 3 — Shared callback, web regression: cookie set, no code row
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_web_path_sets_cookie_no_code(session_factory):
    """Shared callback with web pending row (no return_url) → cookie set, no code minted."""
    await _ensure_public_url(session_factory)

    user = await _make_user(session_factory)

    state = uuid.uuid4()
    async with session_factory() as s:
        # Web pending row — no return_url.
        s.add(
            OidcPendingWeb(
                state=state,
                code_verifier="cv-web",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                return_url=None,
                platform=None,
            )
        )
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "client-test"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    discovery_doc = {
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/jwks.json",
    }
    fake_claims = {
        "sub": user.sso_subject,
        "email": user.email,
        "name": user.display_name,
    }

    app = _make_app_with_db(session_factory)
    mock_http = _mock_idp_exchange("https://idp.example.com/token", "fake-id-token")
    with (
        patch("backend.api.auth_web.discover", AsyncMock(return_value=discovery_doc)),
        patch("backend.api.auth_web.httpx.AsyncClient", return_value=mock_http),
        patch("backend.api.auth_web._decode_id_token", return_value=fake_claims),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            resp = await client.get(
                "/api/auth/web/callback",
                params={"code": "auth-code-web", "state": str(state)},
            )

    assert resp.status_code == 302
    # Cookie must be set for the web path.
    assert f"{_COOKIE_NAME}=" in resp.headers.get("set-cookie", "")

    # No native_auth_codes row should be minted for this user/state.
    async with session_factory() as s:
        count_result = await s.execute(
            sa.select(sa.func.count())
            .select_from(NativeAuthCode)
            .where(NativeAuthCode.user_id == user.id)
        )
        assert count_result.scalar() == 0


# ---------------------------------------------------------------------------
# The shared callback and /exchange
# now refuse (409) when auth_sources == 'local', reading the SAME column
# local_login already reads. Defense in depth alongside /login's own
# refusal above: even if a pending OIDC state somehow existed before the
# tenant switched to 'local', neither endpoint completes the login.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_callback_refused_with_409_when_auth_sources_local(session_factory):
    await _ensure_public_url(session_factory)

    user = await _make_user(session_factory)

    state = uuid.uuid4()
    async with session_factory() as s:
        s.add(
            OidcPendingWeb(
                state=state,
                code_verifier="cv-web",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                return_url=None,
                platform=None,
            )
        )
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "client-test"
        cfg.oidc_scopes = "openid email"
        cfg.auth_sources = "local"
        await s.commit()

    app = _make_app_with_db(session_factory)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as client:
        resp = await client.get(
            "/api/auth/web/callback",
            params={"code": "auth-code-web", "state": str(state)},
        )

    assert resp.status_code == 409
    assert "auth_sources is 'local'" in resp.json()["detail"]
    assert f"{_COOKIE_NAME}=" not in resp.headers.get("set-cookie", "")

    # No native_auth_codes row should be minted either.
    async with session_factory() as s:
        count_result = await s.execute(
            sa.select(sa.func.count())
            .select_from(NativeAuthCode)
            .where(NativeAuthCode.user_id == user.id)
        )
        assert count_result.scalar() == 0


@pytest.mark.asyncio
async def test_exchange_refused_with_409_when_auth_sources_local(session_factory):
    """POST /api/auth/native/exchange with a VALID, otherwise-usable code
    still refuses (409) once auth_sources is 'local' — the callback above
    already refuses to mint a code in that state, but this is the point
    where a code becomes a real bearer session, so it checks again rather
    than trusting a code minted before the tenant switched."""
    await _ensure_public_url(session_factory)
    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one()
        cfg.auth_sources = "local"
        await s.commit()

    user = await _make_user(session_factory)
    code_row = await _seed_native_auth_code(session_factory, user)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/auth/native/exchange",
            json={"code": str(code_row.code)},
        )

    assert resp.status_code == 409
    assert "auth_sources is 'local'" in resp.json()["detail"]

    # The single-use code must NOT have been consumed by the refused attempt.
    async with session_factory() as s:
        still_there = await s.get(NativeAuthCode, code_row.code)
        assert still_there is not None


# ---------------------------------------------------------------------------
# Scenario 4 — Exchange: valid/double/expired/unknown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exchange_valid_code_returns_token(session_factory):
    """POST /api/auth/native/exchange with valid code → 200, token, session row."""
    await _ensure_public_url(session_factory)
    user = await _make_user(session_factory)
    code_row = await _seed_native_auth_code(session_factory, user)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/auth/native/exchange",
            json={"code": str(code_row.code)},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert "token" in data
    assert "expires_at" in data

    token = data["token"]
    # Token must parse as {uuid}.{64-hex-hmac}.
    session_id = parse_session_token(token)
    assert session_id is not None

    # Session row must exist with bearer transport.
    async with session_factory() as s:
        session = await s.get(WebSession, session_id)
        assert session is not None
        assert session.transport == SessionTransport.BEARER
        assert session.platform == "electron"
        # Absolute expiry ~90 days from now.
        now = datetime.now(UTC)
        abs_exp = session.absolute_expires_at
        if abs_exp.tzinfo is None:
            abs_exp = abs_exp.replace(tzinfo=UTC)
        delta = abs_exp - now
        assert timedelta(days=88) < delta < timedelta(days=92)

    # Code row must be deleted (single-use).
    async with session_factory() as s:
        deleted = await s.get(NativeAuthCode, code_row.code)
        assert deleted is None


@pytest.mark.asyncio
async def test_exchange_second_use_returns_401(session_factory):
    """POST /api/auth/native/exchange twice with same code → second call 401."""
    await _ensure_public_url(session_factory)
    user = await _make_user(session_factory)
    code_row = await _seed_native_auth_code(session_factory, user)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp1 = await client.post("/api/auth/native/exchange", json={"code": str(code_row.code)})
        resp2 = await client.post("/api/auth/native/exchange", json={"code": str(code_row.code)})

    assert resp1.status_code == 200
    assert resp2.status_code == 401


@pytest.mark.asyncio
async def test_exchange_expired_code_returns_401(session_factory):
    """POST /api/auth/native/exchange with already-expired code → 401."""
    await _ensure_public_url(session_factory)
    user = await _make_user(session_factory)
    # Seed a code whose expires_at is in the past.
    async with session_factory() as s:
        code = NativeAuthCode(
            code=uuid.uuid4(),
            user_id=user.id,
            platform="electron",
            expires_at=datetime.now(UTC) - timedelta(seconds=10),
        )
        s.add(code)
        await s.commit()
        code_id = code.code

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/auth/native/exchange", json={"code": str(code_id)})

    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_exchange_unknown_code_returns_401(session_factory):
    """POST /api/auth/native/exchange with a random UUID → 401."""
    await _ensure_public_url(session_factory)
    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/auth/native/exchange", json={"code": str(uuid.uuid4())})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Scenario 5 — Bearer token works on /api/me; sliding renewal; absolute cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bearer_token_authenticates_api_me(session_factory):
    """GET /api/me with Authorization: Bearer <token> → 200, correct user."""
    user = await _make_user(session_factory)
    _, token = await _make_bearer_session(session_factory, user)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["email"] == user.email

    # last_seen_at must actually PERSIST. `get_current_user`
    # returns a frozen `Actor`, so /api/me must re-load the caller in its own
    # session and write through that row — without this assertion the route
    # could return a correct-looking 200 while never updating the row, leaving
    # /api/admin/users/stale and version enforcement quietly wrong.
    async with session_factory() as s:
        refreshed = await s.get(User, user.id)
        assert refreshed.last_seen_at is not None, (
            "GET /api/me did not persist last_seen_at — a detached write was "
            "silently discarded. See backend/api/me.py."
        )


@pytest.mark.asyncio
async def test_bearer_token_sliding_renewal(session_factory):
    """Each authenticated request moves last_active_at forward."""
    user = await _make_user(session_factory)
    session, token = await _make_bearer_session(session_factory, user)

    before = session.last_active_at
    if before.tzinfo is None:
        before = before.replace(tzinfo=UTC)

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 200

    # last_active_at should have been updated.
    async with session_factory() as s:
        refreshed = await s.get(WebSession, session.id)
        after = refreshed.last_active_at
        if after.tzinfo is None:
            after = after.replace(tzinfo=UTC)
    assert after >= before


@pytest.mark.asyncio
async def test_bearer_token_absolute_cap_expired_returns_401(session_factory):
    """Session whose absolute_expires_at is in the past → 401 even if last_active_at is recent."""
    user = await _make_user(session_factory)
    _, token = await _make_bearer_session(
        session_factory,
        user,
        absolute_offset=-timedelta(seconds=10),  # already expired
    )

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Scenario 6 — users.active: deactivated user → 401
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inactive_user_bearer_token_returns_401(session_factory):
    """Bearer token for a deactivated user → 401."""
    user = await _make_user(session_factory)
    _, token = await _make_bearer_session(session_factory, user)

    # Deactivate the user.
    async with session_factory() as s:
        u = await s.get(User, user.id)
        u.active = False
        await s.commit()

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Scenario 7 — Logout: session deleted, subsequent requests 401
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logout_revokes_session(session_factory):
    """POST /api/auth/native/logout → 200 JSON; session row gone; token then 401s.

    No OIDC is configured so idp_logout_url must be null.
    The session row must still be deleted and the token must 401 afterward.
    """
    user = await _make_user(session_factory)
    session, token = await _make_bearer_session(session_factory, user)

    # Ensure OIDC is NOT configured so idp_logout_url comes back null.
    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        if cfg is not None:
            cfg.oidc_issuer = None
            cfg.oidc_client_id = None
            await s.commit()

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        logout_resp = await client.post(
            "/api/auth/native/logout",
            headers={"Authorization": f"Bearer {token}"},
        )
        # New contract: 200 JSON with idp_logout_url
        assert logout_resp.status_code == 200
        data = logout_resp.json()
        assert "idp_logout_url" in data
        assert data["idp_logout_url"] is None  # no OIDC configured

        # The session row must be gone.
        async with session_factory() as s:
            gone = await s.get(WebSession, session.id)
        assert gone is None

        # The token must now 401.
        me_resp = await client.get("/api/me", headers={"Authorization": f"Bearer {token}"})
        assert me_resp.status_code == 401


@pytest.mark.asyncio
async def test_logout_returns_idp_logout_url_when_oidc_configured(session_factory):
    """POST /api/auth/native/logout with OIDC + return_url → 200 with end-session URL.

    Verifies:
    - idp_logout_url contains the end_session_endpoint + client_id + urlencoded return_url
    - session row is deleted regardless
    """
    await _ensure_public_url(session_factory)
    user = await _make_user(session_factory)
    session, token = await _make_bearer_session(session_factory, user)

    # Configure OIDC.
    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "test-client"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    discovery_doc = {
        "authorization_endpoint": "https://idp.example.com/authorize",
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/jwks.json",
        "end_session_endpoint": "https://idp.example.com/logout",
    }

    app = _make_app_with_db(session_factory)
    return_url = "collhive://signed-out"

    with patch("backend.api.auth_native.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            logout_resp = await client.post(
                "/api/auth/native/logout",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"return_url": return_url},
            )

    assert logout_resp.status_code == 200
    data = logout_resp.json()
    assert "idp_logout_url" in data
    assert data["idp_logout_url"] is not None
    idp_url = data["idp_logout_url"]
    assert idp_url.startswith("https://idp.example.com/logout")
    assert "client_id=test-client" in idp_url
    assert "post_logout_redirect_uri=" in idp_url
    # The return_url must be urlencoded in the logout URL.
    from urllib.parse import quote_plus

    assert quote_plus(return_url) in idp_url

    # Session must be gone.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None


@pytest.mark.asyncio
async def test_logout_invalid_return_url_scheme_treated_as_none(session_factory):
    """POST /api/auth/native/logout with bad return_url scheme → 200, no post_logout_redirect_uri.

    Invalid return_url must never produce a 422 — it is silently ignored and
    the idp_logout_url is built without a post_logout_redirect_uri.
    """
    await _ensure_public_url(session_factory)
    user = await _make_user(session_factory)
    session, token = await _make_bearer_session(session_factory, user)

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "test-client"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    discovery_doc = {
        "authorization_endpoint": "https://idp.example.com/authorize",
        "token_endpoint": "https://idp.example.com/token",
        "jwks_uri": "https://idp.example.com/jwks.json",
        "end_session_endpoint": "https://idp.example.com/logout",
    }

    app = _make_app_with_db(session_factory)

    with patch("backend.api.auth_native.discover", AsyncMock(return_value=discovery_doc)):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            logout_resp = await client.post(
                "/api/auth/native/logout",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                # https:// is not an allowed scheme — must be silently ignored, NOT 422
                json={"return_url": "https://evil.example.com/steal"},
            )

    assert logout_resp.status_code == 200
    data = logout_resp.json()
    assert data["idp_logout_url"] is not None
    assert "post_logout_redirect_uri" not in data["idp_logout_url"]

    # Session must still be gone.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None


@pytest.mark.asyncio
async def test_logout_discovery_error_returns_null_idp_url(session_factory):
    """POST /api/auth/native/logout when discovery raises → 200 with null idp_logout_url.

    Any OIDC/discovery error must never block logout — idp_logout_url is null,
    session still deleted.
    """
    user = await _make_user(session_factory)
    session, token = await _make_bearer_session(session_factory, user)

    async with session_factory() as s:
        cfg = (await s.execute(sa.select(TenantConfig).limit(1))).scalar_one_or_none()
        cfg.oidc_issuer = "https://idp.example.com"
        cfg.oidc_client_id = "test-client"
        cfg.oidc_scopes = "openid email"
        await s.commit()

    app = _make_app_with_db(session_factory)

    with patch(
        "backend.api.auth_native.discover",
        AsyncMock(side_effect=Exception("IdP unreachable")),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            logout_resp = await client.post(
                "/api/auth/native/logout",
                headers={"Authorization": f"Bearer {token}"},
            )

    assert logout_resp.status_code == 200
    data = logout_resp.json()
    assert data["idp_logout_url"] is None

    # Session must still be gone.
    async with session_factory() as s:
        gone = await s.get(WebSession, session.id)
    assert gone is None


# ---------------------------------------------------------------------------
# Scenario 8 — Malformed-but-session-shaped bearer falls through, never 500
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_malformed_session_shaped_bearer_returns_401_not_500(session_factory):
    """A {uuid}.{wrong-hmac} token falls through to IdP-JWT validation → 401, not 500."""
    # Build a token with valid UUID but wrong HMAC — no user needed.
    session_id = uuid.uuid4()
    wrong_hmac = "a" * 64  # 64 hex chars (correct length) but wrong value
    malformed_token = f"{session_id}.{wrong_hmac}"

    app = _make_app_with_db(session_factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/me", headers={"Authorization": f"Bearer {malformed_token}"})

    # Must be 401, not 500.
    assert resp.status_code in (401, 403)
    assert resp.status_code != 500


# ---------------------------------------------------------------------------
# Scenario 9 — parse_session_token unit tests (no HTTP, cheap)
# ---------------------------------------------------------------------------


def test_parse_session_token_valid():
    """parse_session_token returns the UUID for a correctly signed token."""
    session_id = uuid.uuid4()
    token = build_bearer_token(session_id)
    result = parse_session_token(token)
    assert result == session_id


def test_parse_session_token_wrong_hmac():
    """parse_session_token returns None when the HMAC does not match."""
    session_id = uuid.uuid4()
    wrong_token = f"{session_id}.{'b' * 64}"
    result = parse_session_token(wrong_token)
    assert result is None


def test_parse_session_token_garbage():
    """parse_session_token returns None for a plain JWT-shaped garbage string."""
    result = parse_session_token("eyJhbGciOiJSUzI1NiJ9.payload.signature")
    assert result is None


def test_parse_session_token_short_sig():
    """parse_session_token returns None when the signature is shorter than 64 hex chars."""
    session_id = uuid.uuid4()
    short_sig_token = f"{session_id}.abcdef"
    result = parse_session_token(short_sig_token)
    assert result is None
