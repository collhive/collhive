"""Integration tests for local MCP server admin CRUD.

Covers:
  1. POST creates both mcp_servers (kind='local', base_url=NULL) and
     local_mcp_servers rows in one transaction → 201.
  2. POST with duplicate name → 409.
  3. PATCH updates fields and keeps capability_manifest in sync.
  4. DELETE guards on referencing skills → 409.
  5. DELETE cascades when skills are unblocked (no referencing skills).
  6. Migration-level constraint: local kind + NULL base_url is accepted;
     native_mcp with NULL base_url is rejected by ck_mcp_servers_base_url_required.
  7. GET list and GET single.
  8. POST with blank command → 422.
  9. PATCH blank command → 422.
 10. GET single 404 for unknown id.
 11. DELETE 404 for unknown id.

Design:
  - All HTTP tests use a per-test rolled-back transaction (the standard pattern).
    This is fine for reads; writes committed by the endpoint
    (via db.commit()) are visible within the same session because the global
    `get_db` override (backend/tests/integration/conftest.py)
    routes every app-routed DB call to the same session the test holds.
  - Constraint-level assertions (test 6) are made via direct SQLAlchemy inserts so
    the DB constraint is hit cleanly.
"""

import os
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpServerKind,
)
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.db.models.providers import LlmModel, LlmProvider
from backend.main import create_app
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_MANIFEST = {
    "tools": [
        {
            "name": "my_tool",
            "description": "A test tool",
            "inputSchema": {"type": "object", "properties": {}},
        }
    ]
}


# ---------------------------------------------------------------------------
# Per-test transactional DB session (rolled back after each test)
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
        display_name="Admin",
        sso_subject=f"sub-admin-{uid}",
        role="admin",
    )
    db.add(user)
    await db.flush()
    return user


def _make_app(user: User, db: AsyncSession):
    """Build a test app with overridden auth + DB session."""
    app = create_app()

    async def _override_user():
        return make_actor(user)

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_admin_user] = _override_user
    return app


def _server_payload(display_name: str | None = None) -> dict:
    if display_name is None:
        display_name = f"My Local Server {uuid.uuid4().hex[:8]}"
    return {
        "display_name": display_name,
        "command": "node",
        "args": ["server.js"],
        "env": {"FOO": "bar"},
        "declared_manifest": _MANIFEST,
        "enabled": True,
    }


# ---------------------------------------------------------------------------
# Test 1: POST creates both rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_local_mcp_server_happy_path(db):
    """POST creates mcp_servers (kind='local', base_url=NULL) and local_mcp_servers."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/tools/local-mcp-servers", json=payload)

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["display_name"] == payload["display_name"]
    assert body["command"] == "node"
    assert body["args"] == ["server.js"]
    assert body["env"] == {"FOO": "bar"}
    assert body["declared_manifest"] == _MANIFEST
    assert body["enabled"] is True
    assert "id" in body
    assert "mcp_server_id" in body

    # Verify mcp_servers row: kind='local', base_url=NULL
    server = (
        await db.execute(select(McpServer).where(McpServer.display_name == payload["display_name"]))
    ).scalar_one_or_none()
    assert server is not None
    assert server.kind == McpServerKind.LOCAL
    assert server.base_url is None

    # Verify local_mcp_servers sidecar row
    local = await db.get(LocalMcpServer, server.id)
    assert local is not None
    assert local.command == "node"
    assert local.declared_manifest == _MANIFEST


# ---------------------------------------------------------------------------
# Test 2: POST duplicate name → 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_duplicate_name_409(db):
    """POST with an already-used name returns 409."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload(display_name=f"Dup {uuid.uuid4().hex[:8]}")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/api/admin/tools/local-mcp-servers", json=payload)
        assert r1.status_code == 201, r1.text
        r2 = await client.post("/api/admin/tools/local-mcp-servers", json=payload)
        r3 = await client.post(
            "/api/admin/tools/local-mcp-servers",
            json={**payload, "display_name": payload["display_name"].upper()},
        )
        r4 = await client.post(
            "/api/admin/tools/local-mcp-servers",
            json={**_server_payload(), "name": "slug"},
        )

    assert r2.status_code == 409
    assert r2.json()["detail"] == "A tool source with that name already exists."
    assert r3.status_code == 409  # case-insensitive
    assert r4.status_code == 422  # a stray `name` is refused


# ---------------------------------------------------------------------------
# Test 3: PATCH updates fields and syncs capability_manifest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_updates_fields_and_syncs_manifest(db):
    """PATCH updates local fields; updating declared_manifest propagates to mcp_servers."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/admin/tools/local-mcp-servers", json=payload)).json()
        local_id = created["id"]

        new_manifest = {"tools": [{"name": "new_tool", "description": "updated"}]}
        patch_resp = await client.patch(
            f"/api/admin/tools/local-mcp-servers/{local_id}",
            json={"display_name": "Updated Name", "declared_manifest": new_manifest},
        )

    assert patch_resp.status_code == 200, patch_resp.text
    body = patch_resp.json()
    assert body["declared_manifest"] == new_manifest

    # Verify mcp_servers.capability_manifest is in sync.
    server = await db.get(McpServer, uuid.UUID(created["mcp_server_id"]))
    await db.refresh(server)
    assert server.capability_manifest == new_manifest
    assert server.display_name == "Updated Name"


# ---------------------------------------------------------------------------
# Test 4: DELETE guards on referencing skills → 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_blocked_by_referencing_skill(db):
    """DELETE returns 409 when a skill references the local MCP server."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/admin/tools/local-mcp-servers", json=payload)).json()
        local_id = created["id"]
        server_id = created["mcp_server_id"]

    # Create a skill referencing this server.
    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(
        provider_id=provider.id,
        model_identifier="m",
        display_name="Model",
    )
    db.add(model)
    await db.flush()
    skill = Skill(
        name=f"sk-{uuid.uuid4()}",
        display_name="Skill",
        enabled=True,
    )
    db.add(skill)
    await db.flush()
    db.add(
        SkillTool(
            skill_id=skill.id,
            mcp_server_id=uuid.UUID(server_id),
            mcp_tool="my_tool",
        )
    )
    await db.flush()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        del_resp = await client.delete(f"/api/admin/tools/local-mcp-servers/{local_id}")

    assert del_resp.status_code == 409
    assert "skill" in del_resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Test 5: DELETE cascades when no referencing skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_cascades_when_no_skills(db):
    """DELETE with no referencing skills removes both mcp_servers and local_mcp_servers."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/admin/tools/local-mcp-servers", json=payload)).json()
        local_id = created["id"]
        server_id = created["mcp_server_id"]

        del_resp = await client.delete(f"/api/admin/tools/local-mcp-servers/{local_id}")

    assert del_resp.status_code == 204

    # Both rows should be gone.
    server = await db.get(McpServer, uuid.UUID(server_id))
    # Refresh session state.
    await db.refresh(server) if server else None
    # The server may be detached/expired; a fresh select confirms deletion.
    result = await db.execute(select(McpServer).where(McpServer.id == uuid.UUID(server_id)))
    assert result.scalar_one_or_none() is None

    local_result = await db.execute(
        select(LocalMcpServer).where(LocalMcpServer.id == uuid.UUID(local_id))
    )
    assert local_result.scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# Test 6: DB constraint — local kind with NULL base_url is valid;
#          native_mcp/wrapper with NULL base_url violates the constraint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_kind_null_base_url_accepted(db):
    """A kind='local' row with base_url=NULL passes the ck_mcp_servers_base_url_required check."""
    server = McpServer(
        display_name=f"Constraint Test Local {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind=McpServerKind.LOCAL,
        auth_type=None,
        enabled=True,
        capability_manifest=_MANIFEST,
    )
    db.add(server)
    await db.flush()  # Should not raise
    assert server.id is not None


@pytest.mark.asyncio
async def test_native_mcp_null_base_url_violates_constraint(db):
    """A kind='native_mcp' row with base_url=NULL violates ck_mcp_servers_base_url_required."""
    from sqlalchemy.exc import IntegrityError

    server = McpServer(
        display_name=f"Constraint Test Native {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind=McpServerKind.NATIVE_MCP,
        auth_type=None,
        enabled=True,
    )
    db.add(server)
    with pytest.raises(IntegrityError, match="ck_mcp_servers_base_url_required"):
        await db.flush()


# ---------------------------------------------------------------------------
# Test 7: GET list and GET single
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_returns_created_server(db):
    """GET /api/admin/tools/local-mcp-servers returns the newly created server."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/api/admin/tools/local-mcp-servers", json=payload)
        list_resp = await client.get("/api/admin/tools/local-mcp-servers")

    assert list_resp.status_code == 200
    names = [s["display_name"] for s in list_resp.json()]
    assert payload["display_name"] in names


@pytest.mark.asyncio
async def test_get_single_returns_correct_data(db):
    """GET /api/admin/tools/local-mcp-servers/{id} returns the correct server."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/admin/tools/local-mcp-servers", json=payload)).json()
        get_resp = await client.get(f"/api/admin/tools/local-mcp-servers/{created['id']}")

    assert get_resp.status_code == 200
    assert get_resp.json()["display_name"] == payload["display_name"]


# ---------------------------------------------------------------------------
# Test 8: POST with blank command → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_blank_command_422(db):
    """POST with an empty/whitespace command returns 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()
    payload["command"] = "   "

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/admin/tools/local-mcp-servers", json=payload)

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Test 9: PATCH blank command → 422
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_blank_command_422(db):
    """PATCH with a blank command returns 422."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/admin/tools/local-mcp-servers", json=payload)).json()
        resp = await client.patch(
            f"/api/admin/tools/local-mcp-servers/{created['id']}",
            json={"command": "  "},
        )

    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Test 10: GET single 404 for unknown id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_single_404_unknown_id(db):
    """GET /api/admin/tools/local-mcp-servers/{id} returns 404 for an unknown id."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/api/admin/tools/local-mcp-servers/{uuid.uuid4()}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Test 11: DELETE 404 for unknown id
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_404_unknown_id(db):
    """DELETE /api/admin/tools/local-mcp-servers/{id} returns 404 for an unknown id."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.delete(f"/api/admin/tools/local-mcp-servers/{uuid.uuid4()}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Test 12: PATCH declared_manifest backfills mutating=NULL skills
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_declared_manifest_backfills_null_skills(db):
    """PATCHing declared_manifest with fresh MCP annotations reclassifies the
    server's mutating=NULL skills, never touching an explicit override."""
    admin = await _make_admin_user(db)
    app = _make_app(admin, db)
    payload = _server_payload()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = (await client.post("/api/admin/tools/local-mcp-servers", json=payload)).json()
        local_id = created["id"]
        server_id = uuid.UUID(created["mcp_server_id"])

    provider = LlmProvider(
        kind="openai_compatible", name=f"p-{uuid.uuid4()}", base_url="https://example.com"
    )
    db.add(provider)
    await db.flush()
    model = LlmModel(provider_id=provider.id, model_identifier="m", display_name="Model")
    db.add(model)
    await db.flush()

    null_skill = Skill(
        name=f"sk-null-{uuid.uuid4()}",
        display_name="Null Skill",
        enabled=True,
    )
    overridden_skill = Skill(
        name=f"sk-override-{uuid.uuid4()}",
        display_name="Overridden Skill",
        enabled=True,
    )
    db.add_all([null_skill, overridden_skill])
    await db.flush()
    # The mutating classification lives on the skill_tools
    # join row now, not on skills.
    null_tool = SkillTool(
        skill_id=null_skill.id, mcp_server_id=server_id, mcp_tool="read-thing", mutating=None
    )
    overridden_tool = SkillTool(
        skill_id=overridden_skill.id,
        mcp_server_id=server_id,
        mcp_tool="write-thing",
        mutating=False,  # admin override; manifest below says mutating
    )
    db.add_all([null_tool, overridden_tool])
    await db.flush()

    new_manifest = {
        "tools": [
            {"name": "read-thing", "annotations": {"readOnlyHint": True}},
            {"name": "write-thing", "annotations": {"readOnlyHint": False}},
        ]
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        patch_resp = await client.patch(
            f"/api/admin/tools/local-mcp-servers/{local_id}",
            json={"declared_manifest": new_manifest},
        )

    assert patch_resp.status_code == 200, patch_resp.text

    await db.refresh(null_tool)
    await db.refresh(overridden_tool)
    assert null_tool.mutating is False
    assert overridden_tool.mutating is False  # unchanged despite manifest saying True
