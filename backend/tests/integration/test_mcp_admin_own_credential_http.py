"""HTTP-level tests for admin-as-a-user static credentials.

Covers the full round trip for a `per_user` MCP server
(which never uses a shared key): the admin's own Test connection/Refresh
Manifest calls resolve auth as THAT ADMIN (`acting_user_id=admin.id`), and
the admin stores their own credential through the SAME employee-facing
`PUT /api/me/tokens/{server_id}` endpoint used by
`backend/tests/integration/test_me_tokens_http.py` — there is no separate
admin-only credential-storage endpoint (an admin is just a user).

  1. Test connection: `needs_admin_credential=true` with nothing stored,
     flips to `reachable=true`/`needs_admin_credential=false` once the
     admin stores their own credential via `PUT /api/me/tokens/{id}`.
  2. Refresh Manifest: 400 with nothing stored, 200 (manifest fetched)
     once stored.
  3. Storing the admin's own credential via `PUT /api/me/tokens/{id}`
     NEVER writes `mcp_servers.static_api_key` — mutation proof: point
     `set_static_credential` at the shared-key column instead and this
     test fails.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import DEFAULT_TEST_DB_URL_ASYNC, ENV_TEST_DATABASE_URL_ASYNC
from backend.db.models.configuration import McpServer
from backend.db.models.identity import User
from backend.main import create_app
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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_per_user_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Per-User Server {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type="static_api_key",
        credential_scope="per_user",
    )
    db.add(server)
    await db.flush()
    return server


def _make_app(user: User):
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


@pytest.mark.asyncio
async def test_test_connection_needs_credential_then_succeeds_after_storing(db):
    admin = await _make_admin_user(db)
    server = await _make_per_user_server(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Nothing stored yet — needs_admin_credential.
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["reachable"] is False
        assert data["needs_admin_credential"] is True

        # 2. Admin stores their own credential via the SAME employee endpoint.
        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "admin-own-secret"}
        )
        assert resp.status_code == 204, resp.text

        # 3. Test connection now resolves and succeeds.
        with patch(
            "backend.api.admin.mcp_servers.fetch_manifest",
            new=AsyncMock(return_value={"tools": [{"name": "a"}]}),
        ):
            resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/test")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["reachable"] is True
        assert data["needs_admin_credential"] is False
        assert data["tool_count"] == 1


@pytest.mark.asyncio
async def test_refresh_manifest_400_then_succeeds_after_storing(db):
    admin = await _make_admin_user(db)
    server = await _make_per_user_server(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")
        assert resp.status_code == 400, resp.text
        assert "per-user credential" in resp.json()["detail"]

        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "admin-own-secret"}
        )
        assert resp.status_code == 204, resp.text

        with patch(
            "backend.services.mcp_servers.fetch_manifest",
            new=AsyncMock(return_value={"tools": [{"name": "a"}, {"name": "b"}]}),
        ):
            resp = await client.post(f"/api/admin/tools/mcp-servers/{server.id}/refresh")
        assert resp.status_code == 200, resp.text
        assert resp.json()["tool_count"] == 2


@pytest.mark.asyncio
async def test_admin_storing_own_credential_never_writes_shared_static_api_key(db):
    """Mutation proof: point set_static_credential at mcp_servers.static_api_key
    instead of the per-user oauth_tokens row, and this assertion fails."""
    admin = await _make_admin_user(db)
    server = await _make_per_user_server(db)
    app = _make_app(admin)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.put(
            f"/api/me/tokens/{server.id}", json={"credential": "admin-own-secret"}
        )
        assert resp.status_code == 204, resp.text

    # Fresh column-level SELECT (bypasses the identity map — expire_on_commit
    # is False, so a cached ORM attribute would prove nothing about what was
    # actually persisted) — the shared static key must stay untouched no
    # matter how the per-user store path is reached.
    static_key = (
        await db.execute(sa.select(McpServer.static_api_key).where(McpServer.id == server.id))
    ).scalar_one()
    assert static_key is None
