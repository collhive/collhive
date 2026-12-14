"""``mcp_servers.auth_type`` is a closed set over HTTP.

Create and patch of a native MCP server and of an API wrapper accept only
``none``/``static_api_key``/``oauth`` or null; anything else — notably the
old create form's ``bearer``/``api_key``/``oauth2`` — is a 422 and
writes nothing. Each valid value (and null) still round-trips to the row.

Harness: httpx.AsyncClient + ASGITransport over a rolled-back per-test
session, as in ``test_manual_wrapper.py``.
"""

from __future__ import annotations

import os
import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpAuthType,
    McpServerKind,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import McpServer
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_LEGACY = ["bearer", "api_key", "oauth2"]
_VALID = [v.value for v in McpAuthType] + [None]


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


async def _make_admin(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


async def _make_native_server(db: AsyncSession) -> McpServer:
    server = McpServer(
        display_name=f"Srv {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind=McpServerKind.NATIVE_MCP,
    )
    db.add(server)
    await db.flush()
    return server


def _client(user: User) -> httpx.AsyncClient:
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _wrapper_body(**overrides) -> dict:
    return {
        "display_name": f"Wrapper {uuid.uuid4().hex[:8]}",
        "transport": "http",
        "base_config": {"base_url": "https://api.example.com/v1"},
        "token_injection": {
            "type": "header",
            "name": "Authorization",
            "value_template": "Bearer {token}",
        },
        "operations": [],
        **overrides,
    }


def _auth_type_error(resp: httpx.Response) -> bool:
    return any(err["loc"][-1] == "auth_type" for err in resp.json()["detail"])


async def _server_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(McpServer))).scalar_one()


# --- native MCP server: create -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _LEGACY + ["something-else"])
async def test_create_mcp_server_rejects_unknown_auth_type(db, value):
    admin = await _make_admin(db)
    before = await _server_count(db)
    async with _client(admin) as client:
        resp = await client.post(
            "/api/admin/tools/mcp-servers",
            json={
                "display_name": "Legacy",
                "base_url": "https://mcp.example.com",
                "auth_type": value,
            },
        )
    assert resp.status_code == 422, resp.text
    assert _auth_type_error(resp)
    assert await _server_count(db) == before


_MANUAL_OAUTH = {
    "oauth_authorize_url": "https://idp.example.com/authorize",
    "oauth_token_url": "https://idp.example.com/token",
    "oauth_client_id": "client-123",
    "oauth_client_secret": "secret-xyz",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _VALID)
async def test_create_mcp_server_accepts_each_valid_auth_type(db, value):
    admin = await _make_admin(db)
    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": []}),
    ):
        async with _client(admin) as client:
            resp = await client.post(
                "/api/admin/tools/mcp-servers",
                json={
                    "display_name": f"Valid {value}",
                    "base_url": "https://mcp.example.com",
                    "auth_type": value,
                    # An OAuth create resolves its settings; a full
                    # manual set fetches nothing (no discovery in this test).
                    **(_MANUAL_OAUTH if value == "oauth" else {}),
                },
            )
    assert resp.status_code == 201, resp.text
    assert resp.json()["auth_type"] == value
    row = await db.get(McpServer, uuid.UUID(resp.json()["id"]))
    await db.refresh(row)
    assert row.auth_type == value


@pytest.mark.asyncio
async def test_create_mcp_server_without_auth_type_stores_null(db):
    """What the admin portal's native create form sends."""
    admin = await _make_admin(db)
    with patch(
        "backend.services.mcp_servers.fetch_manifest",
        new=AsyncMock(return_value={"tools": []}),
    ):
        async with _client(admin) as client:
            resp = await client.post(
                "/api/admin/tools/mcp-servers",
                json={"display_name": "No Auth", "base_url": "https://mcp.example.com"},
            )
    assert resp.status_code == 201, resp.text
    assert resp.json()["auth_type"] is None


# --- native MCP server: patch --------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _LEGACY)
async def test_patch_mcp_server_rejects_unknown_auth_type(db, value):
    admin = await _make_admin(db)
    server = await _make_native_server(db)
    async with _client(admin) as client:
        resp = await client.patch(
            f"/api/admin/tools/mcp-servers/{server.id}", json={"auth_type": value}
        )
    assert resp.status_code == 422, resp.text
    assert _auth_type_error(resp)
    await db.refresh(server)
    assert server.auth_type is None


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [v.value for v in McpAuthType])
async def test_patch_mcp_server_accepts_each_valid_auth_type(db, value):
    admin = await _make_admin(db)
    server = await _make_native_server(db)
    body: dict = {"auth_type": value}
    if value == McpAuthType.OAUTH:
        # The service requires a complete OAuth config to switch to oauth.
        body |= {
            "oauth_authorize_url": "https://idp.example.com/authorize",
            "oauth_token_url": "https://idp.example.com/token",
            "oauth_client_id": "client",
            "oauth_client_secret": "secret",
        }
    async with _client(admin) as client:
        resp = await client.patch(f"/api/admin/tools/mcp-servers/{server.id}", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["auth_type"] == value
    await db.refresh(server)
    assert server.auth_type == value


# --- API wrapper: create and patch --------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _LEGACY)
async def test_create_wrapper_rejects_unknown_auth_type(db, value):
    admin = await _make_admin(db)
    before = await _server_count(db)
    async with _client(admin) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers", json=_wrapper_body(auth_type=value)
        )
    assert resp.status_code == 422, resp.text
    assert _auth_type_error(resp)
    assert await _server_count(db) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _VALID)
async def test_create_wrapper_accepts_each_valid_auth_type(db, value):
    admin = await _make_admin(db)
    async with _client(admin) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers", json=_wrapper_body(auth_type=value)
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["auth_type"] == value


@pytest.mark.asyncio
async def test_create_wrapper_default_auth_type_is_still_oauth(db):
    admin = await _make_admin(db)
    async with _client(admin) as client:
        resp = await client.post("/api/admin/tools/api-wrappers", json=_wrapper_body())
    assert resp.status_code == 201, resp.text
    assert resp.json()["auth_type"] == "oauth"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _LEGACY)
async def test_patch_wrapper_rejects_unknown_auth_type(db, value):
    admin = await _make_admin(db)
    async with _client(admin) as client:
        created = await client.post(
            "/api/admin/tools/api-wrappers", json=_wrapper_body(auth_type="none")
        )
        assert created.status_code == 201, created.text
        wrapper_id = created.json()["id"]
        resp = await client.patch(
            f"/api/admin/tools/api-wrappers/{wrapper_id}", json={"auth_type": value}
        )
    assert resp.status_code == 422, resp.text
    assert _auth_type_error(resp)
    wrapper = await db.get(ApiWrapper, uuid.UUID(wrapper_id))
    server = await db.get(McpServer, wrapper.mcp_server_id)
    await db.refresh(server)
    assert server.auth_type == "none"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [v.value for v in McpAuthType])
async def test_patch_wrapper_accepts_each_valid_auth_type(db, value):
    admin = await _make_admin(db)
    async with _client(admin) as client:
        created = await client.post(
            "/api/admin/tools/api-wrappers", json=_wrapper_body(auth_type="none")
        )
        assert created.status_code == 201, created.text
        wrapper_id = created.json()["id"]
        resp = await client.patch(
            f"/api/admin/tools/api-wrappers/{wrapper_id}", json={"auth_type": value}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["auth_type"] == value


# --- the DB CHECK (ck_mcp_servers_auth_type, migration 0110) -------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _LEGACY + ["something-else"])
async def test_db_check_rejects_orm_insert_of_unknown_auth_type(db, value):
    """The CHECK is the backstop behind the schemas: a direct ORM write of a
    value outside the closed set fails at the database."""
    savepoint = await db.begin_nested()
    db.add(
        McpServer(
            display_name=f"Bad {uuid.uuid4().hex[:8]}",
            base_url="https://mcp.example.com",
            auth_type=value,
        )
    )
    with pytest.raises(IntegrityError, match="ck_mcp_servers_auth_type"):
        await db.flush()
    await savepoint.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", _VALID)
async def test_db_check_accepts_orm_insert_of_each_valid_auth_type(db, value):
    server = McpServer(
        display_name=f"Good {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        auth_type=value,
    )
    db.add(server)
    await db.flush()
    await db.refresh(server)
    assert server.auth_type == value
