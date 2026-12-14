"""What an MCP server publishes, for the admin's "View tools" panel.

- ``ToolOut.used_by``: the shared skills declaring each ``(server, tool)``
  pair, sorted by display name — never a personal skill, neither by name
  nor by count.
- ``GET /api/admin/tools/mcp-servers/{id}/manifest``: the manifest as stored plus
  its refresh time, per server kind (native cached, wrapper synthesised
  from its operations, local declared); null when there is none; 404 for
  an unknown server; admin-only.
- ``McpServerResponse.tool_count``: a native server's cached tool count,
  null when never fetched and for wrapper/local rows.
- The admin assistant's ``list_mcp_server_tools`` (carries ``used_by``) and
  ``get_mcp_server_manifest`` read tools.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    McpServerKind,
    WrapperTransport,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer, McpServer, Skill, SkillTool
from backend.db.models.identity import User
from backend.main import create_app
from backend.mcp_client.tool_resolver import resolve_server_tools
from backend.services._manifest_removals import removed_tools_in_use
from backend.services.errors import NotFoundError
from backend.services.mcp_servers import (
    get_mcp_server,
    get_mcp_server_manifest,
    list_mcp_server_tools,
    list_mcp_servers,
    refresh_manifest,
)
from backend.tests.fixtures.persona_access import (
    ensure_model_id,
    make_home_persona,
    make_persona,
    offer_skill,
    own_skill,
)
from backend.tests.integration.conftest import _current_test_session, make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)

_REFRESHED = datetime(2026, 9, 30, 9, 14, tzinfo=UTC)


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


async def _user(db: AsyncSession, *, role: str = "admin") -> User:
    uid = uuid.uuid4()
    user = User(
        email=f"user-{uid}@test.local",
        display_name="Test User",
        sso_subject=f"sub-{uid}",
        role=role,
    )
    db.add(user)
    await db.flush()
    return user


async def _native(
    db: AsyncSession, manifest: dict | None, *, refreshed_at: datetime | None = None
) -> McpServer:
    server = McpServer(
        display_name=f"Native {uuid.uuid4().hex[:8]}",
        base_url=f"https://mcp-{uuid.uuid4().hex[:8]}.example.com",
        kind=McpServerKind.NATIVE_MCP,
        capability_manifest=manifest,
        manifest_refreshed_at=refreshed_at,
    )
    db.add(server)
    await db.flush()
    return server


async def _wrapper(db: AsyncSession, operations: list[dict]) -> McpServer:
    server = McpServer(
        display_name=f"Wrapper {uuid.uuid4().hex[:8]}",
        base_url="https://api.example.com",
        kind=McpServerKind.WRAPPER,
        manifest_refreshed_at=_REFRESHED,
    )
    db.add(server)
    await db.flush()
    db.add(
        ApiWrapper(
            mcp_server_id=server.id,
            transport=WrapperTransport.HTTP,
            base_config={"base_url": "https://api.example.com", "headers": {"X-Tenant": "t-1"}},
            token_injection={"type": "header", "header": "Authorization", "secret": "sk-leak"},
            operations=operations,
        )
    )
    await db.flush()
    return server


async def _local(db: AsyncSession, declared_manifest: dict) -> McpServer:
    server = McpServer(
        display_name=f"Local {uuid.uuid4().hex[:8]}",
        base_url=None,
        kind=McpServerKind.LOCAL,
        capability_manifest=declared_manifest,
        manifest_refreshed_at=_REFRESHED,
    )
    db.add(server)
    await db.flush()
    db.add(
        LocalMcpServer(
            id=server.id,
            command="node",
            args=["server.js"],
            declared_manifest=declared_manifest,
        )
    )
    await db.flush()
    return server


async def _skill(db: AsyncSession, server: McpServer, display_name: str, *tools: str) -> Skill:
    skill = Skill(name=f"skill-{uuid.uuid4().hex[:8]}", display_name=display_name, enabled=True)
    db.add(skill)
    await db.flush()
    for tool in tools:
        db.add(SkillTool(skill_id=skill.id, mcp_server_id=server.id, mcp_tool=tool))
    await db.flush()
    return skill


async def _personal_skill(db: AsyncSession, server: McpServer, *tools: str) -> Skill:
    owner = await _user(db, role="user")
    home = await make_home_persona(db, owner.id, model_id=await ensure_model_id(db))
    skill = await _skill(db, server, "Aardvark Personal Skill", *tools)
    await own_skill(db, skill, owner.id, home.id)
    return skill


def _app(user: User, *, admin: bool = True):
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=admin)

    app.dependency_overrides[get_current_user] = _override
    if admin:
        app.dependency_overrides[get_admin_user] = _override
    return app


def _client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _run_and_drain(*args, **kwargs):
    before = asyncio.all_tasks()
    result = await run_admin_tool(*args, **kwargs)
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result


def _manifest(*names: str) -> dict:
    return {"tools": [{"name": n, "description": f"{n} desc"} for n in names]}


# ---------------------------------------------------------------------------
# used_by
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_used_by_lists_shared_skills_sorted_and_never_a_personal_one(db):
    server = await _native(db, _manifest("search", "personal_only", "unused"))
    other_server = await _native(db, _manifest("search"))
    zeta = await _skill(db, server, "Zeta Skill", "search")
    alpha = await _skill(db, server, "Alpha Skill", "search")
    # Offered by a shared persona: still a shared skill.
    await offer_skill(db, (await make_persona(db, model_id=await ensure_model_id(db))).id, zeta.id)
    # A personal skill on "search" (next to shared ones) and alone on
    # "personal_only" — named nowhere, counted nowhere.
    await _personal_skill(db, server, "search", "personal_only")
    # The same tool name on ANOTHER server is not a use of this one.
    await _skill(db, other_server, "Other Server Skill", "search")

    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}

    assert [(s.skill_id, s.display_name) for s in tools["search"].used_by] == [
        (alpha.id, "Alpha Skill"),
        (zeta.id, "Zeta Skill"),
    ]
    assert tools["personal_only"].used_by == []
    assert tools["unused"].used_by == []


@pytest.mark.asyncio
async def test_used_by_for_wrapper_and_local_servers(db):
    wrapper = await _wrapper(db, [{"name": "get_thing", "method": "GET", "path": "/thing"}])
    local = await _local(db, _manifest("local_tool"))
    await _skill(db, wrapper, "Wrapper Skill", "get_thing")
    await _skill(db, local, "Local Skill", "local_tool")

    [wrapper_tool] = await list_mcp_server_tools(wrapper.id)
    [local_tool] = await list_mcp_server_tools(local.id)

    assert [s.display_name for s in wrapper_tool.used_by] == ["Wrapper Skill"]
    assert [s.display_name for s in local_tool.used_by] == ["Local Skill"]


@pytest.mark.asyncio
async def test_tools_endpoint_carries_used_by(db):
    admin = await _user(db)
    server = await _native(db, _manifest("search"))
    skill = await _skill(db, server, "Search Skill", "search")

    async with _client(_app(admin)) as client:
        resp = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/tools")

    assert resp.status_code == 200, resp.text
    [tool] = resp.json()
    assert tool["used_by"] == [{"skill_id": str(skill.id), "display_name": "Search Skill"}]


# ---------------------------------------------------------------------------
# GET /api/admin/tools/mcp-servers/{id}/manifest
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manifest_native_is_the_cached_manifest_and_refresh_time(db):
    admin = await _user(db)
    manifest = {
        "tools": [
            {
                "name": "search",
                "description": "Search",
                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
                "annotations": {"readOnlyHint": True},
            }
        ]
    }
    server = await _native(db, manifest, refreshed_at=_REFRESHED)

    async with _client(_app(admin)) as client:
        resp = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/manifest")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["manifest"] == manifest
    assert datetime.fromisoformat(body["manifest_refreshed_at"]) == _REFRESHED


@pytest.mark.asyncio
async def test_manifest_native_never_fetched_is_null(db):
    admin = await _user(db)
    server = await _native(db, None)

    async with _client(_app(admin)) as client:
        resp = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/manifest")

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"manifest": None, "manifest_refreshed_at": None}


@pytest.mark.asyncio
async def test_manifest_wrapper_is_synthesised_from_operations_without_its_config(db):
    admin = await _user(db)
    server = await _wrapper(
        db,
        [
            {
                "name": "get_thing",
                "description": "Get a thing",
                "method": "GET",
                "path": "/things/{id}",
                "parameters": [
                    {"name": "id", "param_in": "path", "type": "string", "required": True}
                ],
            },
            {"name": "hidden", "method": "DELETE", "path": "/x", "enabled": False},
        ],
    )

    async with _client(_app(admin)) as client:
        resp = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/manifest")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["manifest"] == {
        "tools": [
            {
                "name": "get_thing",
                "description": "Get a thing",
                "inputSchema": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                },
            }
        ]
    }
    # Nothing of the wrapper's own config reaches the response — not its
    # token injection, not its base config, not an operation's path/method.
    for leaked in ("sk-leak", "token_injection", "base_config", "X-Tenant", "/things/"):
        assert leaked not in resp.text
    assert datetime.fromisoformat(body["manifest_refreshed_at"]) == _REFRESHED


@pytest.mark.asyncio
async def test_manifest_wrapper_with_no_wrapper_row_is_null(db):
    server = McpServer(
        display_name=f"Orphan Wrapper {uuid.uuid4().hex[:8]}",
        base_url="https://api.example.com",
        kind=McpServerKind.WRAPPER,
    )
    db.add(server)
    await db.flush()

    result = await get_mcp_server_manifest(server.id)

    assert result.manifest is None


@pytest.mark.asyncio
async def test_manifest_local_is_the_declared_manifest(db):
    admin = await _user(db)
    declared = _manifest("local_tool")
    server = await _local(db, declared)

    async with _client(_app(admin)) as client:
        resp = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/manifest")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["manifest"] == declared
    assert datetime.fromisoformat(body["manifest_refreshed_at"]) == _REFRESHED


@pytest.mark.asyncio
async def test_manifest_unknown_server_is_404(db):
    admin = await _user(db)

    async with _client(_app(admin)) as client:
        resp = await client.get(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/manifest")

    assert resp.status_code == 404
    with pytest.raises(NotFoundError):
        await get_mcp_server_manifest(uuid.uuid4())


@pytest.mark.asyncio
async def test_manifest_non_admin_is_refused(db):
    user = await _user(db, role="user")
    server = await _native(db, _manifest("search"))

    async with _client(_app(user, admin=False)) as client:
        manifest = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/manifest")
        tools = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/tools")

    # Refused exactly like its neighbour.
    assert manifest.status_code == 403
    assert tools.status_code == 403


# ---------------------------------------------------------------------------
# McpServerResponse.tool_count
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_count_native_fetched_never_fetched_wrapper_and_local(db):
    admin = await _user(db)
    fetched = await _native(db, _manifest("a", "b", "c"), refreshed_at=_REFRESHED)
    empty = await _native(db, {"tools": []}, refreshed_at=_REFRESHED)
    never = await _native(db, None)
    wrapper = await _wrapper(db, [{"name": "get_thing", "method": "GET", "path": "/t"}])
    local = await _local(db, _manifest("local_tool"))

    expected = {fetched.id: 3, empty.id: 0, never.id: None, wrapper.id: None, local.id: None}

    listed = {s.id: s.tool_count for s in await list_mcp_servers() if s.id in expected}
    assert listed == expected
    for server_id, count in expected.items():
        assert (await get_mcp_server(server_id)).tool_count == count

    async with _client(_app(admin)) as client:
        resp = await client.get("/api/admin/tools/mcp-servers")
    assert resp.status_code == 200, resp.text
    over_http = {
        uuid.UUID(s["id"]): s["tool_count"] for s in resp.json() if uuid.UUID(s["id"]) in expected
    }
    assert over_http == expected


# ---------------------------------------------------------------------------
# Admin assistant parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_tool_list_mcp_server_tools_carries_used_by(db):
    admin = await _user(db)
    server = await _native(db, _manifest("search", "personal_only"))
    await _skill(db, server, "Search Skill", "search")
    await _personal_skill(db, server, "personal_only")

    tool = get_admin_tool("list_mcp_server_tools")
    assert tool is not None
    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )

    assert result.status == "success"
    by_name = {t.name: t for t in result.payload}
    assert [s.display_name for s in by_name["search"].used_by] == ["Search Skill"]
    assert by_name["personal_only"].used_by == []


@pytest.mark.asyncio
async def test_admin_tool_get_mcp_server_manifest_is_read_only_and_returns_the_manifest(db):
    admin = await _user(db)
    manifest = _manifest("search")
    server = await _native(db, manifest, refreshed_at=_REFRESHED)

    tool = get_admin_tool("get_mcp_server_manifest")
    assert tool is not None
    assert tool.mutating is False
    assert tool.on_success_ui is None

    confirm_calls: list = []

    async def _confirm(tool_, args):
        confirm_calls.append(tool_.name)
        return False

    result = await _run_and_drain(
        tool,
        {"server_id": str(server.id)},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_confirm,
    )

    assert result.status == "success"
    assert result.payload.manifest == manifest
    assert result.payload.manifest_refreshed_at == _REFRESHED
    assert confirm_calls == []  # a read runs without the confirm gate

    missing = await _run_and_drain(
        tool,
        {"server_id": str(uuid.uuid4())},
        actor=admin,
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert missing.status == "error"
    assert "not found" in missing.error.lower()


# ---------------------------------------------------------------------------
# A malformed stored manifest never breaks a listing
# ---------------------------------------------------------------------------
#
# ``fetch_manifest`` stores the upstream ``result`` unvalidated. Every reader
# goes through ``backend.mcp_client.manifest.manifest_tools``: a manifest that is not
# a dict, or whose ``tools`` is not a list, has no tools; a bad entry is
# skipped on its own. (manifest, the tool names it yields)
MALFORMED_MANIFESTS = [
    pytest.param({"tools": None}, [], id="tools-null"),
    pytest.param({"tools": 5}, [], id="tools-int"),
    pytest.param(["not", "a", "dict"], [], id="list"),
    pytest.param("str", [], id="string"),
    pytest.param(
        {"tools": [{"name": "a"}, "x", {"description": "no name"}, {"name": 7}]},
        ["a"],
        id="mixed-entries",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("manifest", "names"), MALFORMED_MANIFESTS)
async def test_malformed_manifest_listing_get_tools_and_manifest_endpoints(db, manifest, names):
    admin = await _user(db)
    server = await _native(db, manifest, refreshed_at=_REFRESHED)

    async with _client(_app(admin)) as client:
        listing = await client.get("/api/admin/tools/mcp-servers")
        single = await client.get(f"/api/admin/tools/mcp-servers/{server.id}")
        tools = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/tools")
        raw = await client.get(f"/api/admin/tools/mcp-servers/{server.id}/manifest")

    assert listing.status_code == 200, listing.text
    [row] = [s for s in listing.json() if s["id"] == str(server.id)]
    # Fetched, so a count — 0 when nothing usable — never null ("never fetched").
    assert row["tool_count"] == len(names)
    assert single.status_code == 200, single.text
    assert single.json()["tool_count"] == len(names)
    # The Manifest column's count and the panel's list agree.
    assert tools.status_code == 200, tools.text
    assert [t["name"] for t in tools.json()] == names
    # The raw view shows what is stored, malformed or not.
    assert raw.status_code == 200, raw.text
    assert raw.json()["manifest"] == manifest


@pytest.mark.asyncio
@pytest.mark.parametrize(("manifest", "names"), MALFORMED_MANIFESTS)
async def test_refresh_manifest_to_and_from_a_malformed_manifest_never_raises(db, manifest, names):
    server = await _native(db, _manifest("a", "b"), refreshed_at=_REFRESHED)
    # An unclassified declared tool: the refresh's reclassification pass
    # reads the (malformed) manifest too.
    await _skill(db, server, "Uses A", "a")

    async def fetch_malformed(base_url, **kwargs):
        return manifest

    with patch("backend.services.mcp_servers.fetch_manifest", side_effect=fetch_malformed):
        to_malformed = await refresh_manifest(server.id)
    assert to_malformed.tool_count == len(names)
    assert (await get_mcp_server(server.id)).tool_count == len(names)

    async def fetch_good(base_url, **kwargs):
        return _manifest("a", "c")

    with patch("backend.services.mcp_servers.fetch_manifest", side_effect=fetch_good):
        from_malformed = await refresh_manifest(server.id)
    assert from_malformed.tool_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("manifest", "names"), MALFORMED_MANIFESTS)
async def test_removed_tools_in_use_with_a_malformed_manifest(db, manifest, names):
    server = await _native(db, _manifest("a", "b"))
    await _skill(db, server, "Uses A", "a")
    await _skill(db, server, "Uses B", "b")

    # Malformed NEW manifest: everything it does not usably list was removed.
    removed = await removed_tools_in_use(db, server.id, _manifest("a", "b"), manifest)
    assert [e.mcp_tool for e in removed] == sorted({"a", "b"} - set(names))

    # Malformed PREVIOUS manifest: only its usable tools can have been removed.
    removed = await removed_tools_in_use(db, server.id, manifest, {"tools": []})
    assert [e.mcp_tool for e in removed] == names


@pytest.mark.asyncio
async def test_resolve_server_tools_keeps_the_valid_entries_of_a_mixed_list(db):
    """The dispatch path's reader: a bad entry no longer drops the whole list
    (it used to raise into the never-raise wrapper and return ``{}``)."""
    server = await _native(
        db,
        {
            "tools": [
                {"name": "a", "description": "A", "inputSchema": {"type": "object"}},
                "x",
                {"name": "b", "description": 5, "inputSchema": "not a schema"},
            ]
        },
    )

    tools = await resolve_server_tools(db, server)

    assert tools == {
        "a": {"description": "A", "input_schema": {"type": "object"}},
        "b": {"description": None, "input_schema": None},
    }
