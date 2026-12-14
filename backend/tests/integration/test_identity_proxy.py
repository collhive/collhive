"""Integration tests for the identity proxy.

Requires a real PostgreSQL instance with pgcrypto (collhive_test database).
Migrations are applied once per session; each test runs inside a rolled-back transaction.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.constants import DEFAULT_PGCRYPTO_KEY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.configuration import McpServer
from backend.db.models.credentials import OauthToken
from backend.db.models.identity import User
from backend.identity.proxy import TokenExpiredError, TokenNotFoundError, get_user_token
from backend.tests.integration.conftest import _current_test_session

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


async def _make_mcp_server(db: AsyncSession, name: str) -> McpServer:
    server = McpServer(
        display_name=name.title(),
        base_url=f"https://{name}.example/mcp",
        auth_type="oauth",
    )
    db.add(server)
    await db.flush()
    return server


async def _store_token(
    db: AsyncSession,
    user_id: uuid.UUID,
    mcp_server_id: uuid.UUID,
    plaintext: str,
    expires_at: datetime | None = None,
) -> None:
    """Insert an oauth_tokens row with the access_token encrypted via pgp_sym_encrypt."""
    token = OauthToken(
        user_id=user_id,
        mcp_server_id=mcp_server_id,
        access_token=await db.scalar(
            func.pgp_sym_encrypt(plaintext, KEY).cast(
                db.get_bind().dialect.type_descriptor(__import__("sqlalchemy").LargeBinary())
            )
        ),
        expires_at=expires_at,
    )
    db.add(token)
    await db.flush()


async def _store_token_raw(
    db: AsyncSession,
    user_id: uuid.UUID,
    mcp_server_id: uuid.UUID,
    plaintext: str,
    expires_at: datetime | None = None,
) -> None:
    """Insert an encrypted token row using a raw SQL expression."""
    await db.execute(
        text(
            "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, expires_at)"
            " VALUES (:user_id, :mcp_server_id, pgp_sym_encrypt(:plaintext, :key), :expires_at)"
        ),
        {
            "user_id": user_id,
            "mcp_server_id": mcp_server_id,
            "plaintext": plaintext,
            "key": KEY,
            "expires_at": expires_at,
        },
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_returns_decrypted_token(db):
    user = await _make_user(db)
    server = await _make_mcp_server(db, "salesforce")
    await _store_token_raw(db, user.id, server.id, "my-secret-token")

    result = await get_user_token(user.id, server.id, db)

    assert result == "my-secret-token"


@pytest.mark.asyncio
async def test_token_not_found_raises(db):
    user = await _make_user(db)
    server = await _make_mcp_server(db, "github")

    with pytest.raises(TokenNotFoundError):
        await get_user_token(user.id, server.id, db)


@pytest.mark.asyncio
async def test_no_expiry_is_accepted(db):
    user = await _make_user(db)
    server = await _make_mcp_server(db, "github")
    await _store_token_raw(db, user.id, server.id, "gh-token", expires_at=None)

    result = await get_user_token(user.id, server.id, db)

    assert result == "gh-token"


@pytest.mark.asyncio
async def test_future_expiry_is_accepted(db):
    user = await _make_user(db)
    server = await _make_mcp_server(db, "jira")
    future = datetime.now(tz=UTC) + timedelta(hours=1)
    await _store_token_raw(db, user.id, server.id, "jira-token", expires_at=future)

    result = await get_user_token(user.id, server.id, db)

    assert result == "jira-token"


@pytest.mark.asyncio
async def test_expired_token_raises(db):
    user = await _make_user(db)
    server = await _make_mcp_server(db, "slack")
    past = datetime.now(tz=UTC) - timedelta(seconds=1)
    await _store_token_raw(db, user.id, server.id, "old-token", expires_at=past)

    with pytest.raises(TokenExpiredError):
        await get_user_token(user.id, server.id, db)


@pytest.mark.asyncio
async def test_different_servers_are_independent(db):
    user = await _make_user(db)
    salesforce = await _make_mcp_server(db, "salesforce")
    github = await _make_mcp_server(db, "github")
    await _store_token_raw(db, user.id, salesforce.id, "sf-token")
    await _store_token_raw(db, user.id, github.id, "gh-token")

    assert await get_user_token(user.id, salesforce.id, db) == "sf-token"
    assert await get_user_token(user.id, github.id, db) == "gh-token"


@pytest.mark.asyncio
async def test_tokens_are_isolated_between_users(db):
    user_a = await _make_user(db)
    user_b = await _make_user(db)
    server = await _make_mcp_server(db, "salesforce")
    await _store_token_raw(db, user_a.id, server.id, "token-a")
    await _store_token_raw(db, user_b.id, server.id, "token-b")

    assert await get_user_token(user_a.id, server.id, db) == "token-a"
    assert await get_user_token(user_b.id, server.id, db) == "token-b"


# ---------------------------------------------------------------------------
# Extension tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oauth_refresh_token_stored_separately(db):
    """Verify refresh_token can be stored alongside access_token."""
    user = await _make_user(db)
    server = await _make_mcp_server(db, "github")

    # Store both access and refresh tokens using raw SQL
    await db.execute(
        text(
            "INSERT INTO oauth_tokens (user_id, mcp_server_id, access_token, refresh_token)"
            " VALUES (:user_id, :mcp_server_id,"
            " pgp_sym_encrypt(:access, :key), pgp_sym_encrypt(:refresh, :key))"
        ),
        {
            "user_id": user.id,
            "mcp_server_id": server.id,
            "access": "access-secret",
            "refresh": "refresh-secret",
            "key": KEY,
        },
    )
    await db.commit()

    # Verify access token can be retrieved
    result = await get_user_token(user.id, server.id, db)
    assert result == "access-secret"

    # Verify refresh token is stored (encrypted)
    result = await db.execute(
        select(OauthToken).where(
            OauthToken.user_id == user.id,
            OauthToken.mcp_server_id == server.id,
        )
    )
    token_row = result.scalar_one()
    assert token_row.refresh_token is not None


@pytest.mark.asyncio
async def test_decrypted_secret_never_appears_in_logs(db, caplog):
    """Verify access_token plaintext never appears in application logs."""
    import logging

    user = await _make_user(db)
    server = await _make_mcp_server(db, "salesforce")
    secret_token = "super-secret-token-12345"
    await _store_token_raw(db, user.id, server.id, secret_token)

    # Get token with logging enabled
    with caplog.at_level(logging.DEBUG):
        result = await get_user_token(user.id, server.id, db)

    assert result == secret_token
    # Check that no log message contains the plaintext secret
    assert secret_token not in caplog.text


@pytest.mark.asyncio
async def test_none_auth_mode_is_stored(db):
    """Verify auth_type='none' can be set on an MCP server."""
    server = McpServer(
        display_name=f"No Auth Server {uuid.uuid4().hex[:8]}",
        base_url="https://api.example/mcp",
        auth_type="none",
    )
    db.add(server)
    await db.flush()

    # Verify it's stored
    assert server.auth_type == "none"


@pytest.mark.asyncio
async def test_static_api_key_auth_type_is_stored(db):
    """Verify auth_type='static_api_key' can be set on an MCP server."""
    server = McpServer(
        display_name=f"Static Key Server {uuid.uuid4().hex[:8]}",
        base_url="https://api.example/mcp",
        auth_type="static_api_key",
    )
    db.add(server)
    await db.flush()

    # Verify it's stored
    assert server.auth_type == "static_api_key"


@pytest.mark.asyncio
async def test_token_expires_at_is_optional(db):
    """Verify expires_at field is nullable and doesn't affect happy path."""
    user = await _make_user(db)
    server = await _make_mcp_server(db, "stripe")

    # Store with no expires_at
    await _store_token_raw(db, user.id, server.id, "stripe-token-no-expiry", expires_at=None)

    result = await get_user_token(user.id, server.id, db)
    assert result == "stripe-token-no-expiry"
