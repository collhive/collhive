"""Integration tests for the auth-domain service functions.

Direct-service coverage for the functions extracted out of ``backend/auth/*.py``
and ``backend/api/{auth_web,auth_native,me}.py`` — the HTTP layer itself
is pinned by the pre-existing characterization suites (``test_native_auth.py``,
``test_web_login_page.py``, ``test_web_logout.py``, ``test_sso_bootstrap_email.py``,
``test_cookie_auth_fallback.py``, ``test_connection_per_request.py``,
``test_jwt.py``, ``test_dev_auth_flag.py``, ``test_read_routes.py``,
``test_mobile_oauth_return.py``, ``test_frontend_url.py``, ``test_admin_crud.py``
— all re-verified green before and after this change).

- ``backend.services.auth_web`` — OIDC PKCE state, SSO user upsert, web/dev
  session creation, best-effort logout session delete
- ``backend.services.auth_native`` — atomic native-code exchange, session revoke
- ``backend.services.me`` — profile touch, OAuth token metadata/delete

Each test publishes its transactional session via ``_current_test_session`` so
the services' seam sessions join the same rolled-back transaction (established
service-layer pattern — see ``test_api_domain_services.py``).
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    SessionTransport,
)
from backend.db.models.configuration import McpServer
from backend.db.models.credentials import OauthToken
from backend.db.models.identity import NativeAuthCode, OidcPendingWeb, User, WebSession
from backend.db.models.tenant import TenantConfig
from backend.services import auth_native as auth_native_service
from backend.services import auth_web as auth_web_service
from backend.services import me as me_service
from backend.services.errors import NotFoundError, ValidationError
from backend.tests.integration.conftest import _current_test_session

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _make_role_user(db: AsyncSession, *, is_admin: bool = False, active: bool = True) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role="admin" if is_admin else "user",
        active=active,
    )
    db.add(user)
    await db.flush()
    return user


async def _clear_tenant_config(db: AsyncSession) -> None:
    existing = (await db.execute(select(TenantConfig))).scalars().all()
    for row in existing:
        await db.delete(row)
    await db.flush()


async def _make_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
    )
    db.add(server)
    await db.flush()
    return server


async def _make_static_server(db: AsyncSession, *, credential_scope: str = "per_user") -> McpServer:
    """A static_api_key server, per_user scope by default."""
    server = McpServer(
        display_name=f"Static Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type="static_api_key",
        credential_scope=credential_scope,
    )
    db.add(server)
    await db.flush()
    return server


# ---------------------------------------------------------------------------
# auth_web — OIDC settings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_oidc_settings_none_when_unconfigured(db):
    await _clear_tenant_config(db)
    db.add(TenantConfig(tenant_name="t", app_display_name="T", public_url="https://x.example.com"))
    await db.flush()
    assert await auth_web_service.get_oidc_settings() is None


@pytest.mark.asyncio
async def test_get_oidc_settings_returns_configured_values(db):
    await _clear_tenant_config(db)
    db.add(
        TenantConfig(
            tenant_name="t",
            app_display_name="T",
            public_url="https://x.example.com",
            oidc_issuer="https://idp.example.com",
            oidc_client_id="client-1",
            oidc_scopes="openid email",
        )
    )
    await db.flush()
    settings = await auth_web_service.get_oidc_settings()
    assert settings is not None
    assert settings.issuer == "https://idp.example.com"
    assert settings.client_id == "client-1"
    assert settings.scopes == "openid email"
    # audience falls back to client_id when unset.
    assert settings.audience == "client-1"


@pytest.mark.asyncio
async def test_get_public_and_frontend_url_value(db):
    await _clear_tenant_config(db)
    db.add(
        TenantConfig(tenant_name="t", app_display_name="T", public_url="https://pub.example.com")
    )
    await db.flush()
    assert await auth_web_service.get_public_url_value() == "https://pub.example.com"
    # No frontend_url set — falls back to public_url.
    assert await auth_web_service.get_frontend_url_value() == "https://pub.example.com"


# ---------------------------------------------------------------------------
# auth_web — OIDC pending state
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_and_load_pending_oidc_state(db):
    state = await auth_web_service.create_pending_oidc_state(
        "verifier-123", timedelta(minutes=5), return_url="collhive://cb", platform="ios"
    )
    pending = await auth_web_service.load_pending_oidc_state(state)
    assert pending.code_verifier == "verifier-123"
    assert pending.return_url == "collhive://cb"
    assert pending.platform == "ios"


@pytest.mark.asyncio
async def test_load_pending_oidc_state_not_found(db):
    with pytest.raises(NotFoundError, match="Invalid or expired state"):
        await auth_web_service.load_pending_oidc_state(uuid.uuid4())


@pytest.mark.asyncio
async def test_load_pending_oidc_state_expired_deletes_row(db):
    state = uuid.uuid4()
    db.add(
        OidcPendingWeb(
            state=state,
            code_verifier="v",
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
    )
    await db.flush()

    with pytest.raises(ValidationError, match="OIDC state expired"):
        await auth_web_service.load_pending_oidc_state(state)

    assert await db.get(OidcPendingWeb, state) is None


@pytest.mark.asyncio
async def test_delete_pending_oidc_state_is_idempotent(db):
    state = await auth_web_service.create_pending_oidc_state("v", timedelta(minutes=5))
    await auth_web_service.delete_pending_oidc_state(state)
    assert await db.get(OidcPendingWeb, state) is None
    # Deleting again (already gone) must not raise.
    await auth_web_service.delete_pending_oidc_state(state)


# ---------------------------------------------------------------------------
# auth_web — SSO user upsert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_sso_user_creates_new_user_with_role_user(db):
    """OIDC just-in-time provisioning creates a plain ``role='user'``
    account — no roles table to pick from any more."""
    sub = f"sub-{uuid.uuid4()}"
    result = await auth_web_service.upsert_sso_user(sub, "new@example.com", "New User")
    assert result.email == "new@example.com"

    user = (await db.execute(select(User).where(User.sso_subject == sub))).scalar_one()
    assert user.email == "new@example.com"
    assert user.display_name == "New User"
    assert user.role == "user"


@pytest.mark.asyncio
async def test_upsert_sso_user_new_user_blank_email_rejected(db):
    _user = await _make_role_user(db)
    with pytest.raises(ValidationError) as excinfo:
        await auth_web_service.upsert_sso_user(f"sub-{uuid.uuid4()}", "", "No Email")
    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_upsert_sso_user_existing_user_refreshes_claims(db):
    user = await _make_role_user(db)
    result = await auth_web_service.upsert_sso_user(
        user.sso_subject, "changed@example.com", "Changed Name"
    )
    assert result.email == "changed@example.com"
    await db.refresh(user)
    assert user.email == "changed@example.com"
    assert user.display_name == "Changed Name"
    assert user.last_seen_at is not None


@pytest.mark.asyncio
async def test_upsert_sso_user_email_collision_skips_refresh(db, caplog):
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    # user_a signs in again, but claims user_b's email — must be skipped.
    with caplog.at_level(logging.WARNING, logger="backend.services.auth_web"):
        result = await auth_web_service.upsert_sso_user(
            user_a.sso_subject, user_b.email, user_a.display_name
        )
    assert result.email == user_a.email  # unchanged
    await db.refresh(user_a)
    assert user_a.email != user_b.email
    assert any(
        "Skipping email refresh" in message and str(user_a.sso_subject) in message
        for message in caplog.messages
    ), f"expected a WARNING logging the skipped email refresh, got: {caplog.messages}"


# ---------------------------------------------------------------------------
# auth_web — dev admin / web session / logout
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_or_create_dev_admin_user_is_idempotent(db):
    first = await auth_web_service.get_or_create_dev_admin_user()
    second = await auth_web_service.get_or_create_dev_admin_user()
    assert first.id == second.id


@pytest.mark.asyncio
async def test_create_web_session_defaults_to_cookie_transport(db):
    user = await _make_role_user(db)
    result = await auth_web_service.create_web_session(user.id, absolute_ttl=timedelta(hours=24))
    row = await db.get(WebSession, result.id)
    assert row is not None
    assert row.user_id == user.id
    assert row.csrf_token == result.csrf_token
    # transport was never set explicitly — the column's server_default applies.
    assert row.transport == SessionTransport.COOKIE


@pytest.mark.asyncio
async def test_delete_session_by_cookie_deletes_matching_row(db):
    user = await _make_role_user(db)
    result = await auth_web_service.create_web_session(user.id, absolute_ttl=timedelta(hours=24))
    from backend.auth.session import build_cookie_value

    cookie = build_cookie_value(result.id)
    await auth_web_service.delete_session_by_cookie(cookie)
    assert await db.get(WebSession, result.id) is None


@pytest.mark.asyncio
async def test_delete_session_by_cookie_garbage_is_a_noop(db):
    # Must never raise, even for nonsense input.
    await auth_web_service.delete_session_by_cookie("not-a-real-cookie-value")


@pytest.mark.asyncio
async def test_mint_native_auth_code_creates_row(db):
    user = await _make_role_user(db)
    code = await auth_web_service.mint_native_auth_code(user.id, "ios")
    row = await db.get(NativeAuthCode, code)
    assert row is not None
    assert row.user_id == user.id
    assert row.platform == "ios"


# ---------------------------------------------------------------------------
# auth_native — atomic exchange
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exchange_native_code_happy_path(db):
    user = await _make_role_user(db)
    code = uuid.uuid4()
    db.add(
        NativeAuthCode(
            code=code,
            user_id=user.id,
            platform="android",
            expires_at=datetime.now(UTC) + timedelta(seconds=60),
        )
    )
    await db.flush()

    result = await auth_native_service.exchange_native_code(code)
    assert result is not None
    assert result.token

    # Single-use: a second exchange of the same code must fail cleanly.
    assert await auth_native_service.exchange_native_code(code) is None


@pytest.mark.asyncio
async def test_exchange_native_code_unknown_code_returns_none(db):
    assert await auth_native_service.exchange_native_code(uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_exchange_native_code_expired_returns_none_and_consumes(db):
    user = await _make_role_user(db)
    code = uuid.uuid4()
    db.add(
        NativeAuthCode(
            code=code,
            user_id=user.id,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    await db.flush()

    assert await auth_native_service.exchange_native_code(code) is None
    assert await db.get(NativeAuthCode, code) is None


@pytest.mark.asyncio
async def test_exchange_native_code_inactive_user_returns_none(db):
    user = await _make_role_user(db, active=False)
    code = uuid.uuid4()
    db.add(
        NativeAuthCode(
            code=code,
            user_id=user.id,
            expires_at=datetime.now(UTC) + timedelta(seconds=60),
        )
    )
    await db.flush()

    assert await auth_native_service.exchange_native_code(code) is None


@pytest.mark.asyncio
async def test_revoke_session_true_then_false(db):
    user = await _make_role_user(db)
    now = datetime.now(UTC)
    web_session = WebSession(
        id=uuid.uuid4(),
        user_id=user.id,
        csrf_token=uuid.uuid4(),
        transport=SessionTransport.BEARER,
        created_at=now,
        last_active_at=now,
        absolute_expires_at=now + timedelta(days=30),
    )
    db.add(web_session)
    await db.flush()

    assert await auth_native_service.revoke_session(web_session.id) is True
    assert await auth_native_service.revoke_session(web_session.id) is False


# ---------------------------------------------------------------------------
# me — profile / oauth tokens
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_touch_last_seen_and_get_profile(db):
    user = await _make_role_user(db)
    assert user.last_seen_at is None

    profile = await me_service.touch_last_seen_and_get_profile(user.id)
    assert profile.id == user.id
    assert profile.email == user.email
    assert profile.role == "user"

    # Re-read from the DB rather than trusting the service's own return
    # value: a detached mutate-and-commit-elsewhere would still
    # populate the returned MeProfile correctly while silently discarding
    # the actual write, so asserting only `profile.last_seen_at is not
    # None` would not pin the invariant this test is named for.
    await db.refresh(user)
    assert user.last_seen_at is not None
    assert profile.last_seen_at is not None


@pytest.mark.asyncio
async def test_touch_last_seen_and_get_profile_missing_user_not_found(db):
    with pytest.raises(NotFoundError):
        await me_service.touch_last_seen_and_get_profile(uuid.uuid4())


@pytest.mark.asyncio
async def test_list_oauth_tokens_reports_validity(db):
    user = await _make_role_user(db)
    server = await _make_server(db)
    db.add(
        OauthToken(
            user_id=user.id,
            mcp_server_id=server.id,
            access_token=b"encrypted",
            scopes=["read"],
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
    )
    await db.flush()

    tokens = await me_service.list_oauth_tokens(user.id)
    assert len(tokens) == 1
    assert tokens[0].mcp_server_id == server.id
    assert tokens[0].server_display_name == server.display_name
    assert tokens[0].valid is False


@pytest.mark.asyncio
async def test_list_oauth_tokens_empty_for_unknown_user(db):
    assert await me_service.list_oauth_tokens(uuid.uuid4()) == []


@pytest.mark.asyncio
async def test_delete_oauth_token_removes_row(db):
    user = await _make_role_user(db)
    server = await _make_server(db)
    db.add(
        OauthToken(
            user_id=user.id,
            mcp_server_id=server.id,
            access_token=b"encrypted",
        )
    )
    await db.flush()

    await me_service.delete_oauth_token(user.id, server.id)

    remaining = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one_or_none()
    assert remaining is None


@pytest.mark.asyncio
async def test_delete_oauth_token_missing_not_found(db):
    user = await _make_role_user(db)
    with pytest.raises(NotFoundError):
        await me_service.delete_oauth_token(user.id, uuid.uuid4())


# ---------------------------------------------------------------------------
# Me — set_static_credential
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_static_credential_stores_retrievable_row(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db)

    await me_service.set_static_credential(user.id, server.id, "my-secret-key")

    row = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one()
    assert row.access_token != b"my-secret-key"  # stored encrypted, not plaintext
    assert row.refresh_token is None
    assert row.expires_at is None

    tokens = await me_service.list_oauth_tokens(user.id)
    assert len(tokens) == 1
    assert tokens[0].mcp_server_id == server.id
    assert tokens[0].valid is True  # no expiry — always valid


@pytest.mark.asyncio
async def test_set_static_credential_replaces_existing_row(db):
    """A second call for the same (user, server) upserts, never duplicates."""
    user = await _make_role_user(db)
    server = await _make_static_server(db)

    await me_service.set_static_credential(user.id, server.id, "first-key")
    await me_service.set_static_credential(user.id, server.id, "second-key")

    rows = (
        (
            await db.execute(
                select(OauthToken).where(
                    OauthToken.user_id == user.id, OauthToken.mcp_server_id == server.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_set_static_credential_two_users_store_independently(db):
    """Mutation proof: two users' stored credentials never collide/overwrite each other."""
    user1 = await _make_role_user(db)
    user2 = await _make_role_user(db)
    server = await _make_static_server(db)

    await me_service.set_static_credential(user1.id, server.id, "user1-key")
    await me_service.set_static_credential(user2.id, server.id, "user2-key")

    row1 = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user1.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one()
    row2 = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user2.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one()
    assert row1.access_token != row2.access_token


@pytest.mark.asyncio
async def test_set_static_credential_blank_raises_validation_error(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db)
    with pytest.raises(ValidationError):
        await me_service.set_static_credential(user.id, server.id, "   ")


@pytest.mark.asyncio
async def test_set_static_credential_shared_scope_rejected(db):
    """A shared-scope server has nothing for one employee to store."""
    user = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="shared")
    with pytest.raises(ValidationError):
        await me_service.set_static_credential(user.id, server.id, "some-key")


@pytest.mark.asyncio
async def test_set_static_credential_non_static_auth_type_rejected(db):
    """An oauth/none server has no static credential at all."""
    user = await _make_role_user(db)
    server = await _make_server(db)  # auth_type defaults to None
    with pytest.raises(ValidationError):
        await me_service.set_static_credential(user.id, server.id, "some-key")


@pytest.mark.asyncio
async def test_set_static_credential_missing_server_not_found(db):
    user = await _make_role_user(db)
    with pytest.raises(NotFoundError):
        await me_service.set_static_credential(user.id, uuid.uuid4(), "some-key")
