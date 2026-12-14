"""Ask before running: the per-tool setting, the workspace default and the
classification matrix, plus the admin surfaces (REST, Admin Assistant, system config).

A tool asks when its own setting says so (``ask``), never when it says ``dont_ask``,
and otherwise when the workspace default does: ``write_tools`` for anything not
classified read-only (unclassified included), ``destructive_only`` for a tool
classified destructive, ``never``. The classification is the existing one - MCP
``readOnlyHint`` / ``destructiveHint``, an HTTP wrapper's method, and the
environment / service / built-in manifests' own flags.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.builtin_tools.registry import REGISTRY
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
    AdminActionType,
    AskBeforeTool,
    McpServerKind,
    ToolAskMode,
    WrapperTransport,
)
from backend.db.models.api_wrappers import ApiWrapper
from backend.db.models.configuration import LocalMcpServer, McpServer, ToolAskSetting
from backend.db.models.identity import User
from backend.db.models.platform import SystemConfig
from backend.main import create_app
from backend.schemas.system_config import SystemConfigPatch
from backend.services import builtin_tools as builtin_svc
from backend.services import tool_confirm
from backend.services.mcp_servers import list_mcp_server_tools
from backend.services.system_config import update_system_config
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


async def _admin(db) -> User:
    uid = uuid.uuid4()
    user = User(email=f"a-{uid}@t.local", display_name="A", sso_subject=f"s-{uid}", role="admin")
    db.add(user)
    await db.flush()
    return user


async def _set_default(db, value: AskBeforeTool) -> None:
    row = await db.get(SystemConfig, 1)
    if row is None:
        row = SystemConfig(id=1, platform_version="test")
        db.add(row)
    row.ask_before_tool = value.value
    await db.flush()


def _native(manifest: dict) -> McpServer:
    return McpServer(
        display_name=f"Native {uuid.uuid4().hex[:8]}",
        base_url="https://mcp.example.com",
        kind=McpServerKind.NATIVE_MCP,
        capability_manifest=manifest,
    )


READ = {"readOnlyHint": True}
WRITE = {"readOnlyHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True}
HINT_ONLY_DESTRUCTIVE = {"destructiveHint": True}
MANIFEST = {
    "tools": [
        {"name": "read", "annotations": READ},
        {"name": "write", "annotations": WRITE},
        {"name": "wipe", "annotations": DESTRUCTIVE},
        {"name": "hint_only", "annotations": HINT_ONLY_DESTRUCTIVE},
        {"name": "plain"},
    ]
}

# (default, tool) -> asks, for the MANIFEST above with no tool-own setting.
EXPECTED = {
    AskBeforeTool.WRITE_TOOLS: {
        "read": False,
        "write": True,
        "wipe": True,
        "hint_only": True,
        "plain": True,  # unclassified counts as a write
    },
    AskBeforeTool.DESTRUCTIVE_ONLY: {
        "read": False,
        "write": False,
        "wipe": True,
        "hint_only": True,
        "plain": False,
    },
    AskBeforeTool.NEVER: dict.fromkeys(["read", "write", "wipe", "hint_only", "plain"], False),
}


# --- the pure rule ---------------------------------------------------------


@pytest.mark.parametrize("default", list(AskBeforeTool))
@pytest.mark.parametrize("mutating", [False, True, None])
@pytest.mark.parametrize("destructive", [False, True])
def test_default_asks_truth_table(default, mutating, destructive):
    got = tool_confirm.default_asks(default, mutating=mutating, destructive=destructive)
    if default == AskBeforeTool.NEVER:
        assert got is False
    elif default == AskBeforeTool.WRITE_TOOLS:
        assert got is (mutating is not False)
    else:
        assert got is destructive


# --- classification x default x per-tool override (native server) --------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("default", list(AskBeforeTool))
async def test_the_matrix_of_classification_and_workspace_default(db, default):
    await _set_default(db, default)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}
    assert {name: t.asks for name, t in tools.items()} == EXPECTED[default]
    assert all(t.ask_mode == "default" and t.asks_reason == "workspace" for t in tools.values())
    # What the page says is what a call does: decide_ask agrees for every tool.
    for name, t in tools.items():
        decision = await tool_confirm.decide_ask(
            db, server.id, name, mutating=t.mutating, user_id=None
        )
        assert decision.ask is t.asks and decision.source == "workspace"


@pytest.mark.asyncio
@pytest.mark.parametrize("default", list(AskBeforeTool))
async def test_a_tools_own_setting_wins_over_the_default_either_way(db, default):
    await _set_default(db, default)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    db.add_all(
        [
            ToolAskSetting(mcp_server_id=server.id, mcp_tool="read", mode=ToolAskMode.ASK),
            ToolAskSetting(mcp_server_id=server.id, mcp_tool="wipe", mode=ToolAskMode.DONT_ASK),
        ]
    )
    await db.flush()
    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}
    assert tools["read"].asks is True and tools["read"].asks_reason == "tool"
    assert tools["read"].ask_mode == "ask"
    assert tools["wipe"].asks is False and tools["wipe"].asks_reason == "tool"
    assert tools["wipe"].ask_mode == "dont_ask"
    # Everything else still follows the default.
    for name in ("write", "hint_only", "plain"):
        assert tools[name].asks is EXPECTED[default][name]
    assert (
        await tool_confirm.decide_ask(db, server.id, "read", mutating=False, user_id=None)
    ).ask is True
    assert (
        await tool_confirm.decide_ask(db, server.id, "wipe", mutating=True, user_id=None)
    ).ask is False


# --- every kind of server --------------------------------------------------


@pytest.mark.asyncio
async def test_a_wrapper_classifies_by_http_method_and_delete_is_destructive(db):
    await _set_default(db, AskBeforeTool.DESTRUCTIVE_ONLY)
    server = McpServer(
        display_name=f"W {uuid.uuid4().hex[:6]}",
        base_url="https://api.example.com",
        kind=McpServerKind.WRAPPER,
    )
    db.add(server)
    await db.flush()
    db.add(
        ApiWrapper(
            mcp_server_id=server.id,
            transport=WrapperTransport.HTTP,
            base_config={"base_url": "https://api.example.com"},
            token_injection={"type": "header", "header": "Authorization", "secret": "x"},
            operations=[
                {"name": "get_it", "method": "GET", "path": "/a"},
                {"name": "post_it", "method": "POST", "path": "/b"},
                {"name": "delete_it", "method": "DELETE", "path": "/c"},
            ],
        )
    )
    await db.flush()
    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}
    assert {n: (t.mutating, t.destructive, t.asks) for n, t in tools.items()} == {
        "get_it": (False, False, False),
        "post_it": (True, False, False),
        "delete_it": (True, True, True),
    }
    await _set_default(db, AskBeforeTool.WRITE_TOOLS)
    tools = {t.name: t.asks for t in await list_mcp_server_tools(server.id)}
    assert tools == {"get_it": False, "post_it": True, "delete_it": True}


@pytest.mark.asyncio
async def test_a_local_server_classifies_from_its_declared_manifest(db):
    await _set_default(db, AskBeforeTool.WRITE_TOOLS)
    manifest = {
        "tools": [
            {"name": "ls", "annotations": READ},
            {"name": "rm", "annotations": DESTRUCTIVE},
            {"name": "mystery"},
        ]
    }
    server = McpServer(display_name=f"L {uuid.uuid4().hex[:6]}", kind=McpServerKind.LOCAL)
    db.add(server)
    await db.flush()
    db.add(LocalMcpServer(id=server.id, command="true", declared_manifest=manifest))
    await db.flush()
    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}
    assert {n: t.asks for n, t in tools.items()} == {"ls": False, "rm": True, "mystery": True}
    assert tools["rm"].destructive is True and tools["ls"].destructive is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [McpServerKind.ENVIRONMENT, McpServerKind.SERVICE])
async def test_environment_and_service_tools_read_their_own_flags(db, kind):
    """Both synthesise a manifest carrying ``readOnlyHint`` / ``destructiveHint`` from the
    tool's own ``read_only`` / ``destructive`` flags (``backend.environments``)."""
    from backend.environments.service_manifest import service_manifest

    manifest = service_manifest(
        [
            {"name": "peek", "read_only": True, "destructive": False},
            {"name": "edit", "read_only": False, "destructive": False},
            {"name": "drop", "read_only": False, "destructive": True},
        ]
    )
    server = McpServer(display_name=f"X {uuid.uuid4().hex[:6]}", kind=kind)
    db.add(server)
    await db.flush()
    with patch("backend.mcp_client.mutating.resolve_server_manifest", return_value=manifest):
        from backend.mcp_client.mutating import infer_destructive_for_listing

        destructive = await infer_destructive_for_listing(db, server, ["peek", "edit", "drop"])
    assert destructive == {"peek": False, "edit": False, "drop": True}


@pytest.mark.asyncio
async def test_every_builtin_tool_follows_its_own_read_only_and_destructive_flags(db):
    await _set_default(db, AskBeforeTool.WRITE_TOOLS)
    server = await builtin_svc.ensure_builtin_server(db)
    tools = {t.name: t for t in await list_mcp_server_tools(server.id)}
    assert set(tools) == {str(name) for name in REGISTRY}
    for name, spec in REGISTRY.items():
        t = tools[str(name)]
        assert t.mutating is (not spec.read_only), name
        assert t.asks is (not spec.read_only), name  # write_tools: anything not read-only
        assert t.destructive is (spec.destructive and not spec.read_only), name
    await _set_default(db, AskBeforeTool.DESTRUCTIVE_ONLY)
    again = {t.name: t for t in await list_mcp_server_tools(server.id)}
    for name, spec in REGISTRY.items():
        assert again[str(name)].asks is (spec.destructive and not spec.read_only), name


# --- tools that disappear and come back ------------------------------------


@pytest.mark.asyncio
async def test_a_setting_survives_its_tool_leaving_the_manifest_and_applies_again(db):
    admin = await _admin(db)
    server = _native({"tools": [{"name": "write", "annotations": WRITE}]})
    db.add(server)
    await db.flush()
    await tool_confirm.set_tool_ask_mode(admin, server.id, "write", "dont_ask")
    # The tool leaves the manifest: the listing shows only what exists ...
    server.capability_manifest = {"tools": []}
    await db.flush()
    assert await list_mcp_server_tools(server.id) == []
    # ... a setting for a tool the server does not list now cannot be set ...
    from backend.services.errors import NotFoundError

    with pytest.raises(NotFoundError):
        await tool_confirm.set_tool_ask_mode(admin, server.id, "write", "ask")
    # ... but the stored one is kept, and applies when the tool is back.
    assert await tool_confirm.tool_own_mode(db, server.id, "write") == ToolAskMode.DONT_ASK
    server.capability_manifest = {"tools": [{"name": "write", "annotations": WRITE}]}
    await db.flush()
    [tool] = await list_mcp_server_tools(server.id)
    assert tool.ask_mode == "dont_ask" and tool.asks is False


# --- the admin REST route --------------------------------------------------


def _client(user: User) -> AsyncClient:
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=True)

    app.dependency_overrides[get_current_user] = _override
    app.dependency_overrides[get_admin_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_the_rest_route_sets_lists_and_audits(db):
    admin = await _admin(db)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    with patch("backend.services.tool_confirm.write_admin_action") as audit:
        async with _client(admin) as client:
            url = f"/api/admin/tools/mcp-servers/{server.id}"
            r = await client.put(f"{url}/tools/write/ask", json={"mode": "dont_ask"})
            assert r.status_code == 200, r.text
            assert r.json() == {
                "mcp_server_id": str(server.id),
                "tool": "write",
                "previous": "default",
                "mode": "dont_ask",
            }
            listing = {t["name"]: t for t in (await client.get(f"{url}/tools")).json()}
            assert listing["write"]["ask_mode"] == "dont_ask"
            assert listing["write"]["asks"] is False
            assert listing["plain"]["ask_mode"] == "default" and listing["plain"]["asks"] is True
            # Back to Default removes the row.
            r = await client.put(f"{url}/tools/write/ask", json={"mode": "default"})
            assert r.json()["previous"] == "dont_ask"
            assert await tool_confirm.tool_own_mode(db, server.id, "write") is None
            # Unknown tool / server / mode.
            bad_tool = await client.put(f"{url}/tools/nope/ask", json={"mode": "ask"})
            assert bad_tool.status_code == 404
            missing = f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/tools/write/ask"
            assert (await client.put(missing, json={"mode": "ask"})).status_code == 404
            bad_mode = await client.put(f"{url}/tools/write/ask", json={"mode": "sometimes"})
            assert bad_mode.status_code == 422
    rows = [c.kwargs for c in audit.call_args_list]
    assert all(
        r["action_type"] == AdminActionType.TOOL_ASK_MODE_CHANGED and r["admin_user_id"] == admin.id
        for r in rows
    )
    assert [
        (
            r["confirmed_payload"]["tool"],
            r["confirmed_payload"]["previous"],
            r["confirmed_payload"]["mode"],
        )
        for r in rows
    ] == [("write", "default", "dont_ask"), ("write", "dont_ask", "default")]
    assert rows[0]["confirmed_payload"]["mcp_server_id"] == str(server.id)


@pytest.mark.asyncio
async def test_an_unchanged_setting_writes_no_audit_row(db):
    admin = await _admin(db)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    with patch("backend.services.tool_confirm.write_admin_action") as audit:
        assert await tool_confirm.set_tool_ask_mode(admin, server.id, "write", "default") == (
            "default",
            "default",
        )
    audit.assert_not_called()


@pytest.mark.asyncio
async def test_only_an_admin_may_set_it(db):
    uid = uuid.uuid4()
    user = User(email=f"u-{uid}@t.local", display_name="U", sso_subject=f"s-{uid}", role="user")
    db.add(user)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    app = create_app()

    async def _override():
        return make_actor(user, is_admin=False)

    app.dependency_overrides[get_current_user] = _override
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.put(
            f"/api/admin/tools/mcp-servers/{server.id}/tools/write/ask", json={"mode": "ask"}
        )
    assert r.status_code == 403


# --- the Admin Assistant ---------------------------------------------------


async def _run_tool(name: str, args: dict, admin: User, *, approve: bool):
    tool = get_admin_tool(name)
    assert tool is not None
    asked: list[object] = []

    async def _confirm(*a, **kw) -> bool:
        asked.append(a)
        return approve

    before = asyncio.all_tasks()
    result = await run_admin_tool(
        tool,
        args,
        actor=make_actor(admin, is_admin=True),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
        confirm_cb=_confirm,
    )
    pending = asyncio.all_tasks() - before
    if pending:
        await asyncio.gather(*pending)
    return result, asked


@pytest.mark.asyncio
async def test_the_assistant_sets_a_tools_mode_only_through_the_confirm_gate(db):
    admin = await _admin(db)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    args = {"server_id": str(server.id), "tool": "write", "mode": "ask"}

    declined, asked = await _run_tool("set_tool_ask_mode", args, admin, approve=False)
    assert asked and declined.status != "success"
    assert await tool_confirm.tool_own_mode(db, server.id, "write") is None  # nothing written

    approved, asked = await _run_tool("set_tool_ask_mode", args, admin, approve=True)
    assert asked and approved.status == "success", approved
    assert approved.payload.mode == "ask" and approved.payload.previous == "default"
    assert await tool_confirm.tool_own_mode(db, server.id, "write") == ToolAskMode.ASK
    assert get_admin_tool("set_tool_ask_mode").mutating is True

    bad, _ = await _run_tool("set_tool_ask_mode", {**args, "tool": "nope"}, admin, approve=True)
    assert bad.status == "error"


@pytest.mark.asyncio
async def test_the_assistant_lists_each_tools_setting(db):
    admin = await _admin(db)
    server = _native(MANIFEST)
    db.add(server)
    await db.flush()
    result, _ = await _run_tool(
        "list_mcp_server_tools", {"server_id": str(server.id)}, admin, approve=False
    )
    by_name = {t.name: t for t in result.payload}
    assert by_name["write"].asks is True and by_name["read"].asks is False
    assert by_name["wipe"].destructive is True


# --- the workspace default -------------------------------------------------


@pytest.mark.asyncio
async def test_a_fresh_install_starts_at_write_tools(db):
    row = await db.get(SystemConfig, 1)
    if row is not None:
        await db.execute(text("UPDATE system_config SET ask_before_tool = DEFAULT"))
        await db.refresh(row)
        assert row.ask_before_tool == "write_tools"
    assert await tool_confirm.workspace_default(db) in (
        AskBeforeTool.WRITE_TOOLS,
        AskBeforeTool.DESTRUCTIVE_ONLY,
        AskBeforeTool.NEVER,
    )
    assert AskBeforeTool.WRITE_TOOLS.value == "write_tools"


@pytest.mark.asyncio
async def test_system_config_patch_sets_the_default_and_null_leaves_it(db):
    admin = await _admin(db)
    await _set_default(db, AskBeforeTool.WRITE_TOOLS)
    actor = make_actor(admin, is_admin=True)
    out = await update_system_config(actor, SystemConfigPatch(ask_before_tool=AskBeforeTool.NEVER))
    assert out.ask_before_tool == AskBeforeTool.NEVER
    assert await tool_confirm.workspace_default(db) == AskBeforeTool.NEVER
    out = await update_system_config(actor, SystemConfigPatch(ask_before_tool=None))
    assert out.ask_before_tool == AskBeforeTool.NEVER  # null leaves it unchanged
    out = await update_system_config(
        actor, SystemConfigPatch(ask_before_tool=AskBeforeTool.DESTRUCTIVE_ONLY)
    )
    assert out.ask_before_tool == AskBeforeTool.DESTRUCTIVE_ONLY


@pytest.mark.asyncio
async def test_the_rest_route_rejects_an_unknown_default(db):
    admin = await _admin(db)
    await _set_default(db, AskBeforeTool.WRITE_TOOLS)
    async with _client(admin) as client:
        bad = await client.patch("/api/admin/system/config", json={"ask_before_tool": "sometimes"})
        assert bad.status_code == 422
        good = await client.patch("/api/admin/system/config", json={"ask_before_tool": "never"})
        assert good.status_code == 200, good.text
        assert good.json()["ask_before_tool"] == "never"
        got = await client.get("/api/admin/system/config")
        assert got.json()["ask_before_tool"] == "never"


@pytest.mark.asyncio
async def test_the_assistant_updates_the_default_through_update_system_config(db):
    admin = await _admin(db)
    await _set_default(db, AskBeforeTool.WRITE_TOOLS)
    result, asked = await _run_tool(
        "update_system_config", {"ask_before_tool": "destructive_only"}, admin, approve=True
    )
    assert asked and result.status == "success", result
    assert await tool_confirm.workspace_default(db) == AskBeforeTool.DESTRUCTIVE_ONLY


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["exec", "session_end"])
async def test_environment_exec_and_session_end_are_writes_but_not_destructive(db, tool):
    """The maintainer's call: they ask under "Write tools" (they change the sandbox) and
    not under "Destructive tools only" (they cannot touch anything outside it)."""
    from backend.environments.manifest import environment_manifest
    from backend.mcp_client.mutating import infer_destructive_for_listing, infer_mutating

    server = McpServer(display_name=f"E {uuid.uuid4().hex[:6]}", kind=McpServerKind.ENVIRONMENT)
    db.add(server)
    await db.flush()
    manifest = environment_manifest(display_name="Sandbox", exec_tool_enabled=True, tools=[])
    with patch("backend.mcp_client.mutating.resolve_server_manifest", return_value=manifest):
        destructive = (await infer_destructive_for_listing(db, server, [tool]))[tool]
        mutating = await infer_mutating(db, server.id, tool)
    assert mutating is True and destructive is False
    assert tool_confirm.default_asks(
        AskBeforeTool.WRITE_TOOLS, mutating=mutating, destructive=destructive
    )
    assert not tool_confirm.default_asks(
        AskBeforeTool.DESTRUCTIVE_ONLY, mutating=mutating, destructive=destructive
    )
