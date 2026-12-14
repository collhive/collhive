"""HTTP-level tests for /api/me/tokens.

Before this file, `PUT /api/me/tokens/{mcp_server_id}` had zero HTTP-level
coverage — `backend.services.me.set_static_credential` (the service
function) is well covered by `test_auth_services.py`, but the route
itself — its auth dependency, its 400/404 status mapping, and cross-user
isolation over a real request — was untested. This also covers the
security defect: with `LOG_REQUEST_BODIES=true`,
any 4xx on this route used to log the plaintext credential verbatim
(`backend/middleware/logging.py::_NO_BODY_LOG_PATHS` is an exact-path
set and this route is parameterised) — mirrors the existing
`test_no_plaintext_password_or_token_in_logs` in `test_auth_local.py`.
"""

from __future__ import annotations

import logging
import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer
from backend.db.models.credentials import OauthToken
from backend.db.models.identity import User
from backend.main import create_app
from backend.services.credential_crypto import decrypt_value
from backend.tests.integration.conftest import _current_test_session, make_actor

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


async def _make_role_user(db: AsyncSession) -> User:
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


async def _make_static_server(
    db: AsyncSession, *, auth_type: str = "static_api_key", credential_scope: str = "per_user"
) -> McpServer:
    server = McpServer(
        display_name=f"HTTP Test Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type=auth_type,
        credential_scope=credential_scope,
    )
    db.add(server)
    await db.flush()
    return server


def _make_app(user: User):
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    return app


@pytest.mark.asyncio
async def test_put_stores_credential_and_204(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "sk-http-test-key"}
        )

    assert resp.status_code == 204, resp.text
    row = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one()
    assert await decrypt_value(db, row.access_token) == "sk-http-test-key"


@pytest.mark.asyncio
async def test_put_nonexistent_server_404(db):
    user = await _make_role_user(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/me/tokens/{uuid.uuid4()}", json={"credential": "sk-http-test-key"}
        )

    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_put_shared_scope_server_422(db):
    """A shared-scope server has nothing for one employee to store — 422, not 500."""
    user = await _make_role_user(db)
    server = await _make_static_server(db, credential_scope="shared")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "sk-http-test-key"}
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_put_oauth_server_422(db):
    """An oauth server has no static credential at all — 422."""
    user = await _make_role_user(db)
    server = await _make_static_server(db, auth_type="oauth", credential_scope="per_user")
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "sk-http-test-key"}
        )

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_put_missing_credential_field_422(db):
    user = await _make_role_user(db)
    server = await _make_static_server(db)
    app = _make_app(user)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(f"/api/me/tokens/{server.id}", json={})

    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_put_no_auth_401(db):
    """The real (unoverridden) auth dependency rejects an unauthenticated request."""
    user = await _make_role_user(db)
    server = await _make_static_server(db)
    app = create_app()  # deliberately NOT overriding get_current_user

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "sk-http-test-key"}
        )

    assert resp.status_code == 401, resp.text
    # Prove the server row exists (isolating "no auth" from "not found").
    assert (await db.get(McpServer, server.id)) is not None
    assert user is not None  # keep the fixture referenced


@pytest.mark.asyncio
async def test_put_cross_user_isolation_over_http(db):
    """Two users' PUTs against the same server never collide — each stores their own."""
    user_a = await _make_role_user(db)
    user_b = await _make_role_user(db)
    server = await _make_static_server(db)

    app_a = _make_app(user_a)
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://test") as client:
        resp = await client.put(f"/api/me/tokens/{server.id}", json={"credential": "alice-key"})
        assert resp.status_code == 204, resp.text

    app_b = _make_app(user_b)
    async with AsyncClient(transport=ASGITransport(app=app_b), base_url="http://test") as client:
        resp = await client.put(f"/api/me/tokens/{server.id}", json={"credential": "bob-key"})
        assert resp.status_code == 204, resp.text

    row_a = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user_a.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one()
    row_b = (
        await db.execute(
            select(OauthToken).where(
                OauthToken.user_id == user_b.id, OauthToken.mcp_server_id == server.id
            )
        )
    ).scalar_one()
    assert await decrypt_value(db, row_a.access_token) == "alice-key"
    assert await decrypt_value(db, row_b.access_token) == "bob-key"


@pytest.mark.asyncio
async def test_put_credential_never_logged_on_4xx(db, caplog, monkeypatch):
    """Reproduces the exact leak, with the fix in place.

    LOG_REQUEST_BODIES=true, a request that fails with a 4xx (404 —
    nonexistent server), scanning EVERY caplog record's message and every
    `extra` attribute for the plaintext credential, mirroring
    test_auth_local.py's test_no_plaintext_password_or_token_in_logs.
    """
    monkeypatch.setenv("LOG_REQUEST_BODIES", "true")
    user = await _make_role_user(db)
    app = _make_app(user)

    secret_credential = "sk-leaky-credential-abc123"

    with caplog.at_level(logging.DEBUG):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.put(
                f"/api/me/tokens/{uuid.uuid4()}", json={"credential": secret_credential}
            )
            assert resp.status_code == 404, resp.text

    for record in caplog.records:
        message = record.getMessage()
        assert secret_credential not in message, f"leaked in log message: {message!r}"
        for field_name, field_value in vars(record).items():
            if not isinstance(field_value, str):
                continue
            assert secret_credential not in field_value, (
                f"leaked in record.{field_name} = {field_value!r}"
            )
