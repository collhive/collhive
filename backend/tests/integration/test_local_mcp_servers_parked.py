"""Local MCP servers are parked with the desktop app (decision 2026-12-10).

A local server runs on an employee's machine through the desktop app, which is
not shipped yet, so no one could use a new one. While LOCAL_MCP_SERVERS_PARKED
is set, Studio learns it from GET /api/admin/system/features and hides the
"Local" kind, and the Admin Assistant is not offered create_local_mcp_server.
The tool stays registered, and editing or removing an existing local server is
still offered.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from backend.admin_agent.agent import offered_admin_tools
from backend.admin_agent.tools.registry import PARKED_ADMIN_TOOLS, get_admin_tool
from backend.auth.jwt import get_current_user
from backend.constants import LOCAL_MCP_SERVERS_PARKED
from backend.main import create_app
from backend.tests.integration.conftest import make_actor


class _U:
    id = uuid.uuid4()
    email = "a@example.com"
    display_name = "Admin"
    role = "admin"


def _client(*, admin: bool) -> AsyncClient:
    app = create_app()
    actor = make_actor(_U(), is_admin=admin)

    async def _override():
        return actor

    app.dependency_overrides[get_current_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def test_local_servers_are_parked():
    assert LOCAL_MCP_SERVERS_PARKED is True


@pytest.mark.asyncio
async def test_studio_is_told_local_servers_are_unavailable():
    async with _client(admin=True) as c:
        r = await c.get("/api/admin/system/features")
    assert r.status_code == 200
    assert r.json() == {"local_mcp_servers": False}


@pytest.mark.asyncio
async def test_a_non_admin_cannot_read_the_features():
    async with _client(admin=False) as c:
        assert (await c.get("/api/admin/system/features")).status_code == 403


def test_the_assistant_is_not_offered_the_create_tool():
    offered = {t.name for t in offered_admin_tools()}
    assert "create_local_mcp_server" not in offered
    # Existing local servers stay manageable.
    assert {"update_local_mcp_server", "delete_local_mcp_server"} <= offered


def test_the_create_tool_stays_registered_for_when_it_returns():
    assert "create_local_mcp_server" in PARKED_ADMIN_TOOLS
    assert get_admin_tool("create_local_mcp_server") is not None


def test_only_the_parked_tools_are_withheld():
    from backend.admin_agent.tools.registry import list_admin_tools

    withheld = {t.name for t in list_admin_tools()} - {t.name for t in offered_admin_tools()}
    assert withheld == PARKED_ADMIN_TOOLS
