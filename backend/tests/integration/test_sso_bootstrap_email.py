"""Integration tests for SSO-bootstrap email hardening in _upsert_user.

Covers four scenarios for backend/api/auth_web.py::_upsert_user:

1. New user + empty email claim → 400; NO users row created.
2. Existing user (by sso_subject) + empty email claim → 302, login fine,
   last_seen_at updated, email unchanged.
3. Existing user + changed non-empty email claim → stored email refreshed.
4. Existing user + email claim colliding with ANOTHER user's email → email
   NOT changed, warning logged (caplog), login succeeds 302.

Requires a real PostgreSQL instance (collhive_test database).
Each test uses a committed session factory; the callback route commits internally.
"""

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import OidcPendingWeb, User
from backend.db.models.tenant import TenantConfig
from backend.db.session import get_db
from backend.main import create_app

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_PUBLIC_URL = "https://collhive.example.com"
_OIDC_ISSUER = "https://idp.example.com"
_OIDC_CLIENT_ID = "my-client"

_DISCOVERY_DOC = {
    "token_endpoint": f"{_OIDC_ISSUER}/token",
    "jwks_uri": f"{_OIDC_ISSUER}/jwks.json",
}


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


async def _ensure_tenant_config(sf: async_sessionmaker) -> None:
    """Upsert tenant_config with public_url and OIDC settings."""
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
        cfg.oidc_issuer = _OIDC_ISSUER
        cfg.oidc_client_id = _OIDC_CLIENT_ID
        cfg.oidc_scopes = "openid email"
        # The shared callback now
        # refuses (409) when auth_sources == 'local'; every scenario here
        # is exercising a real SSO callback, so it needs SSO genuinely
        # allowed, not the column default 'local'.
        cfg.auth_sources = "both"
        await s.commit()


async def _make_user(
    sf: async_sessionmaker,
    *,
    email: str,
    sso_subject: str,
    display_name: str = "Test User",
) -> User:
    """Create and commit a User; return it."""
    async with sf() as s:
        user = User(
            email=email,
            display_name=display_name,
            sso_subject=sso_subject,
            role="user",
        )
        s.add(user)
        await s.commit()
        await s.refresh(user)
        return user


async def _seed_pending_state(sf: async_sessionmaker) -> uuid.UUID:
    """Seed an OidcPendingWeb row (web flow, no return_url); return its state UUID."""
    state = uuid.uuid4()
    async with sf() as s:
        s.add(
            OidcPendingWeb(
                state=state,
                code_verifier="cv-test",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                return_url=None,
                platform=None,
            )
        )
        await s.commit()
    return state


def _make_app_with_db(sf: async_sessionmaker):
    """Build a FastAPI app whose get_db dependency uses the test session factory."""
    app = create_app()

    async def override_db():
        async with sf() as s:
            yield s

    app.dependency_overrides[get_db] = override_db
    return app


def _mock_idp_exchange(id_token: str = "fake-id-token") -> object:
    """Return a mock httpx.AsyncClient that replies with the given id_token."""
    mock_resp = httpx.Response(
        200,
        json={"id_token": id_token, "access_token": "access-tok"},
        request=httpx.Request("POST", f"{_OIDC_ISSUER}/token"),
    )
    mock_http = AsyncMock()
    mock_http.__aenter__ = AsyncMock(return_value=mock_http)
    mock_http.__aexit__ = AsyncMock(return_value=False)
    mock_http.post = AsyncMock(return_value=mock_resp)
    return mock_http


async def _hit_callback(
    app, state: uuid.UUID, fake_claims: dict, mock_http: object | None = None
) -> object:
    """Drive GET /api/auth/web/callback with mocked IdP exchange and token decode."""
    mock_http = mock_http or _mock_idp_exchange()
    with (
        patch("backend.api.auth_web.discover", AsyncMock(return_value=_DISCOVERY_DOC)),
        patch("backend.api.auth_web.httpx.AsyncClient", return_value=mock_http),
        patch("backend.api.auth_web._decode_id_token", return_value=fake_claims),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            follow_redirects=False,
        ) as client:
            return await client.get(
                "/api/auth/web/callback",
                params={"code": "auth-code-abc", "state": str(state)},
            )


async def _count_users_by_sub(sf: async_sessionmaker, sub: str) -> int:
    async with sf() as s:
        result = await s.execute(
            sa.select(sa.func.count()).select_from(User).where(User.sso_subject == sub)
        )
        return result.scalar()


async def _get_user_by_sub(sf: async_sessionmaker, sub: str) -> User | None:
    async with sf() as s:
        result = await s.execute(sa.select(User).where(User.sso_subject == sub))
        return result.scalar_one_or_none()


# ---------------------------------------------------------------------------
# Scenario 1 — New user + empty email claim → 400; NO users row created
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_user_empty_email_returns_400_no_row_created(session_factory):
    """_upsert_user must reject a new user with a blank email with HTTP 400.

    The 400 detail must contain the canonical string "The identity provider
    did not supply an email". No users row must be created for that sso_subject.
    """
    await _ensure_tenant_config(session_factory)

    sub = f"sub-newuser-noemail-{uuid.uuid4()}"
    state = await _seed_pending_state(session_factory)

    # Confirm no pre-existing user for this sub.
    assert await _count_users_by_sub(session_factory, sub) == 0

    fake_claims = {"sub": sub, "email": "", "name": ""}
    app = _make_app_with_db(session_factory)
    resp = await _hit_callback(app, state, fake_claims)

    assert resp.status_code == 400
    assert "The identity provider did not supply an email" in resp.text

    # No users row must have been created.
    assert await _count_users_by_sub(session_factory, sub) == 0


@pytest.mark.asyncio
async def test_oidc_token_exchange_asks_for_json(session_factory):
    """The SSO code exchange sends
    ``Accept: application/json``, like every MCP token-endpoint call."""
    await _ensure_tenant_config(session_factory)
    state = await _seed_pending_state(session_factory)
    mock_http = _mock_idp_exchange()
    app = _make_app_with_db(session_factory)

    await _hit_callback(app, state, {"sub": f"sub-{uuid.uuid4()}", "email": ""}, mock_http)

    mock_http.post.assert_awaited_once()
    assert mock_http.post.call_args.kwargs["headers"] == {"Accept": "application/json"}


# ---------------------------------------------------------------------------
# Scenario 2 — Existing user + empty email claim → login succeeds, email unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_user_empty_email_claim_login_succeeds_email_unchanged(session_factory):
    """Existing-user-by-sso_subject login with an empty email claim must succeed.

    The empty claim must NOT overwrite the stored email.
    last_seen_at must be updated; the 302 redirect must be returned.
    """
    await _ensure_tenant_config(session_factory)

    sub = f"sub-existing-noemail-{uuid.uuid4()}"
    original_email = "legacy@example.com"
    user = await _make_user(
        session_factory,
        email=original_email,
        sso_subject=sub,
    )
    original_last_seen = user.last_seen_at  # None on a fresh user

    state = await _seed_pending_state(session_factory)

    # IdP returns empty email for the existing user's sub.
    fake_claims = {"sub": sub, "email": "", "name": ""}
    app = _make_app_with_db(session_factory)
    resp = await _hit_callback(app, state, fake_claims)

    assert resp.status_code == 302

    # The stored email must be unchanged.
    refreshed = await _get_user_by_sub(session_factory, sub)
    assert refreshed is not None
    assert refreshed.email == original_email

    # last_seen_at must have been updated (was None, now set).
    assert refreshed.last_seen_at is not None
    assert refreshed.last_seen_at != original_last_seen


# ---------------------------------------------------------------------------
# Scenario 3 — Existing user + changed non-empty email → email refreshed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_user_new_email_claim_refreshes_stored_email(session_factory):
    """When the IdP returns a changed, non-empty email for an existing user,
    the stored email must be updated to the new value.
    """
    await _ensure_tenant_config(session_factory)

    sub = f"sub-email-change-{uuid.uuid4()}"
    old_email = f"old-{uuid.uuid4()}@example.com"
    new_email = f"new-{uuid.uuid4()}@example.com"

    await _make_user(
        session_factory,
        email=old_email,
        sso_subject=sub,
    )

    state = await _seed_pending_state(session_factory)

    fake_claims = {"sub": sub, "email": new_email, "name": "Updated Name"}
    app = _make_app_with_db(session_factory)
    resp = await _hit_callback(app, state, fake_claims)

    assert resp.status_code == 302

    refreshed = await _get_user_by_sub(session_factory, sub)
    assert refreshed is not None
    assert refreshed.email == new_email


# ---------------------------------------------------------------------------
# Scenario 4 — Email claim collides with ANOTHER user → email NOT changed, warning logged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_existing_user_email_collision_skips_update_logs_warning(session_factory, caplog):
    """When the IdP email claim is already owned by a different user, the email
    must NOT be updated. A warning must be logged. The login must still succeed (302).
    """
    await _ensure_tenant_config(session_factory)

    # The colliding user already owns the email we will receive from the IdP.
    colliding_email = f"taken-{uuid.uuid4()}@example.com"
    other_sub = f"sub-other-{uuid.uuid4()}"
    await _make_user(
        session_factory,
        email=colliding_email,
        sso_subject=other_sub,
    )

    # The logging-in user has a different email.
    logging_in_sub = f"sub-login-{uuid.uuid4()}"
    original_email = f"mine-{uuid.uuid4()}@example.com"
    await _make_user(
        session_factory,
        email=original_email,
        sso_subject=logging_in_sub,
    )

    state = await _seed_pending_state(session_factory)

    # The IdP returns the colliding email for the logging-in user.
    fake_claims = {"sub": logging_in_sub, "email": colliding_email, "name": ""}
    app = _make_app_with_db(session_factory)

    # The email-collision-skip WARNING is emitted by the service
    # (backend.services.auth_web.upsert_sso_user), not the router — scope
    # the capture there so it is actually narrowing, not an inert no-op.
    with caplog.at_level(logging.WARNING, logger="backend.services.auth_web"):
        resp = await _hit_callback(app, state, fake_claims)

    # Login must succeed.
    assert resp.status_code == 302

    # The logging-in user's stored email must be unchanged.
    refreshed = await _get_user_by_sub(session_factory, logging_in_sub)
    assert refreshed is not None
    assert refreshed.email == original_email

    # A warning must have been emitted mentioning the collision.
    warning_texts = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("already belongs to another user" in t for t in warning_texts), (
        f"Expected collision-skipping warning; got: {warning_texts}"
    )
