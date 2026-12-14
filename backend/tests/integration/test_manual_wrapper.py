"""Integration tests for manual-wrapper backend acceptance.

Covers HTTP + CLI create paths, empty operations, PATCH-regenerates-manifest,
operation-order preservation, and server-side validation of duplicate names /
bad response_shape / missing required fields (cases 6-8 — flag any failure as a
defense-in-depth gap; the form validates client-side but the server should too).
Case 9 pins the DELETE route's ``ConflictError`` → 409 translation added for
a blocking skill (which previously turned the delete into a raw
``ForeignKeyViolationError`` 500) alongside the no-blockers 204 happy path;
the service-layer coverage for the shared/personal-skill split lives in
``test_api_wrappers_service.py``.

Harness: httpx.AsyncClient + ASGITransport keeps all async I/O on one event loop,
avoiding the asyncpg "another operation is in progress" error that TestClient triggers
when the session is shared between the test fixture and the ASGI app.
"""

import asyncio
import os
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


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


async def _make_admin_user(db: AsyncSession) -> User:
    uid = uuid.uuid4()
    await db.flush()
    user = User(
        email=f"admin-{uid}@test.local",
        display_name="Test Admin",
        sso_subject=f"sub-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User, db: AsyncSession):
    """Return a FastAPI app with auth + DB dependencies wired to the test session."""
    app = create_app()

    async def override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_admin_user] = override_user
    return app


def _http_op(name: str, *, method: str = "GET", path: str = "/items", **extra) -> dict:
    return {
        "name": name,
        "description": "",
        "method": method,
        "path": path,
        "parameters": [],
        "response_shape": None,
        "enabled": True,
        **extra,
    }


def _cli_op(name: str, *, subcommand: str = "run", **extra) -> dict:
    return {
        "name": name,
        "description": "",
        "subcommand": subcommand,
        "args_template": "",
        "parameters": [],
        "response_shape": None,
        "enabled": True,
        **extra,
    }


def _http_body(*, operations: list[dict], **overrides) -> dict:
    return {
        "display_name": overrides.get("display_name", f"Test Wrapper {uuid.uuid4().hex[:8]}"),
        "auth_type": overrides.get("auth_type", "none"),
        "transport": "http",
        "base_config": {"base_url": "https://api.example.com/v1"},
        "token_injection": {
            "type": "header",
            "name": "Authorization",
            "value_template": "Bearer {token}",
        },
        "operations": operations,
        "enabled": True,
    }


def _cli_body(*, operations: list[dict], **overrides) -> dict:
    return {
        "display_name": overrides.get("display_name", f"Test CLI Wrapper {uuid.uuid4().hex[:8]}"),
        "auth_type": overrides.get("auth_type", "none"),
        "transport": "cli_subprocess",
        "base_config": {"binary_path": "/usr/bin/true"},
        "token_injection": {"type": "env_var", "name": "FOO_TOKEN"},
        "operations": operations,
        "enabled": True,
    }


async def _get_server_for_wrapper(db: AsyncSession, wrapper_id: str) -> McpServer:
    row = await db.execute(
        select(McpServer)
        .join(ApiWrapper, ApiWrapper.mcp_server_id == McpServer.id)
        .where(ApiWrapper.id == wrapper_id)
    )
    return row.scalar_one()


# ---------------------------------------------------------------------------
# Case 1 — HTTP create with two operations + capability_manifest assertion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_http_manual_wrapper_with_two_operations(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(
                operations=[
                    _http_op("search"),
                    _http_op("create-item", method="POST", path="/items"),
                ]
            ),
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()

    assert {op["name"] for op in body["operations"]} == {"search", "create-item"}
    assert body["transport"] == "http"

    server = await _get_server_for_wrapper(db, body["id"])
    tool_names = {t["name"] for t in (server.capability_manifest or {}).get("tools", [])}
    assert tool_names == {"search", "create-item"}


# ---------------------------------------------------------------------------
# Case 2 — CLI create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_cli_manual_wrapper(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_cli_body(operations=[_cli_op("greet", subcommand="hello")]),
        )

    assert resp.status_code == 201, resp.text
    body = resp.json()

    assert body["transport"] == "cli_subprocess"
    assert body["base_config"]["binary_path"] == "/usr/bin/true"
    assert len(body["operations"]) == 1
    assert body["operations"][0]["name"] == "greet"


# ---------------------------------------------------------------------------
# Case 3 — Empty operations list allowed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_empty_operations_list(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[]),
        )

    assert resp.status_code == 201, resp.text

    server = await _get_server_for_wrapper(db, resp.json()["id"])
    tools = (server.capability_manifest or {}).get("tools", [])
    assert tools == []


# ---------------------------------------------------------------------------
# Case 4 — PATCH regenerates capability_manifest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_updates_operations_and_regenerates_manifest(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        create_resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[_http_op("alpha")]),
        )
        assert create_resp.status_code == 201, create_resp.text
        wid = create_resp.json()["id"]

        patch_resp = await client.patch(
            f"/api/admin/tools/api-wrappers/{wid}",
            json={"operations": [_http_op("beta"), _http_op("gamma")]},
        )
        assert patch_resp.status_code == 200, patch_resp.text

    # Expire cached state so we re-read from the DB.
    db.expire_all()
    server = await _get_server_for_wrapper(db, wid)
    tool_names = {t["name"] for t in server.capability_manifest["tools"]}
    assert tool_names == {"beta", "gamma"}
    assert "alpha" not in tool_names


# ---------------------------------------------------------------------------
# Case 5 — PATCH reorder is preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_reorder_operations_preserved(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        create_resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[_http_op("a"), _http_op("b"), _http_op("c")]),
        )
        assert create_resp.status_code == 201, create_resp.text
        wid = create_resp.json()["id"]

        patch_resp = await client.patch(
            f"/api/admin/tools/api-wrappers/{wid}",
            json={"operations": [_http_op("c"), _http_op("a"), _http_op("b")]},
        )
        assert patch_resp.status_code == 200, patch_resp.text

        get_resp = await client.get(f"/api/admin/tools/api-wrappers/{wid}")
        assert get_resp.status_code == 200, get_resp.text

    names = [op["name"] for op in get_resp.json()["operations"]]
    assert names == ["c", "a", "b"]


# ---------------------------------------------------------------------------
# Case 6 — Duplicate operation names rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_duplicate_operation_names_rejected(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(
                operations=[
                    _http_op("foo"),
                    _http_op("foo", method="POST", path="/other"),
                ]
            ),
        )

    assert resp.status_code == 422, (
        f"Got {resp.status_code} — backend accepted duplicate operation names."
    )


# ---------------------------------------------------------------------------
# Case 7 — Non-dict response_shape rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_invalid_response_shape_rejected(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        bad_op = _http_op("x", response_shape="not-a-json-object")
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[bad_op]),
        )

    assert resp.status_code == 422, (
        f"Got {resp.status_code} — backend accepted a string as response_shape."
    )


# ---------------------------------------------------------------------------
# Case 8 — Missing path on HTTP operation rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_with_missing_path_on_http_operation_rejected(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        op = _http_op("x")
        del op["path"]
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[op]),
        )

    assert resp.status_code == 422, (
        f"Got {resp.status_code} — backend accepted an HTTP operation with no path."
    )


# ---------------------------------------------------------------------------
# Case 9 — DELETE route: a blocking skill translates to 409, not a raw
# ForeignKeyViolationError 500
# ---------------------------------------------------------------------------


async def _drain(before) -> None:
    """Await the fire-and-forget write_admin_action task(s) spawned since *before*
    (mirrors ``test_api_wrappers_service.py``'s own helper) — avoids an
    orphaned audit-write task racing this test's own ``db`` fixture
    rollback and surfacing as an unrelated FK-violation failure."""
    await asyncio.gather(*(asyncio.all_tasks() - before))


@pytest.mark.asyncio
async def test_delete_wrapper_route_blocked_by_skill_returns_409_naming_it(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    before = asyncio.all_tasks()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[_http_op("search")]),
        )
    await _drain(before)
    assert resp.status_code == 201, resp.text
    wrapper_body = resp.json()
    server = await _get_server_for_wrapper(db, wrapper_body["id"])

    skill = Skill(
        name=f"blocking-{uuid.uuid4()}",
        display_name="Blocking Skill",
    )
    db.add(skill)
    await db.flush()
    db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool="search"))
    await db.flush()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.delete(f"/api/admin/tools/api-wrappers/{wrapper_body['id']}")

    assert resp.status_code == 409, resp.text
    assert skill.name in resp.json()["detail"]

    # Nothing was deleted.
    assert await db.get(McpServer, server.id) is not None
    assert await db.get(ApiWrapper, wrapper_body["id"]) is not None


@pytest.mark.asyncio
async def test_delete_wrapper_route_no_blockers_returns_204(db):
    user = await _make_admin_user(db)
    app = _make_app(user, db)

    before = asyncio.all_tasks()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.post(
            "/api/admin/tools/api-wrappers",
            json=_http_body(operations=[_http_op("search")]),
        )
    await _drain(before)
    assert resp.status_code == 201, resp.text
    wrapper_body = resp.json()
    server_id = (await _get_server_for_wrapper(db, wrapper_body["id"])).id

    before = asyncio.all_tasks()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.delete(f"/api/admin/tools/api-wrappers/{wrapper_body['id']}")
    await _drain(before)

    assert resp.status_code == 204, resp.text
    assert await db.get(McpServer, server_id) is None
    assert await db.get(ApiWrapper, wrapper_body["id"]) is None
