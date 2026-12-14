"""Decision 2026-10-20: one Tools section. The four admin API
prefixes moved under ``/api/admin/tools/`` outright (no alias — the old paths
404), and the Admin Assistant's environment and persona-attachment tools are
named after their tab. No database: routing and the in-process tool registry.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

import backend.admin_agent.tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.api.admin.deps import get_admin_user
from backend.auth.jwt import get_current_user
from backend.main import create_app
from backend.tests.integration.conftest import make_actor

_MOVED = {
    "/api/admin/mcp-servers": "/api/admin/tools/mcp-servers",
    "/api/admin/local-mcp-servers": "/api/admin/tools/local-mcp-servers",
    "/api/admin/api-wrappers": "/api/admin/tools/api-wrappers",
    "/api/admin/execution-environments": "/api/admin/tools/environments",
}


def _route_paths() -> set[str]:
    return set(create_app().openapi()["paths"])


def test_new_prefixes_are_served_and_old_ones_are_gone():
    paths = _route_paths()
    for old, new in _MOVED.items():
        assert any(p == new or p.startswith(f"{new}/") for p in paths), new
        assert not any(p == old or p.startswith(f"{old}/") for p in paths), old


@pytest.mark.asyncio
async def test_old_prefixes_404_over_http():
    app = create_app()

    class _Stub:
        id = uuid.uuid4()
        is_admin = True

    async def _admin():
        return make_actor(_Stub(), is_admin=True)

    app.dependency_overrides[get_current_user] = _admin
    app.dependency_overrides[get_admin_user] = _admin
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for old in _MOVED:
            assert (await client.get(old)).status_code == 404, old


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("list_execution_environments", "list_environments"),
        ("get_execution_environment", "get_environment"),
        ("create_execution_environment", "create_environment"),
        ("update_execution_environment", "update_environment"),
        ("delete_execution_environment", "delete_environment"),
        ("build_execution_environment", "build_environment"),
        ("test_execution_environment", "test_environment"),
        ("list_persona_servers", "list_persona_tools"),
        ("set_persona_server", "set_persona_tool"),
        ("detach_persona_server", "detach_persona_tool"),
    ],
)
def test_assistant_tools_renamed_without_alias(old, new):
    assert get_admin_tool(old) is None
    assert get_admin_tool(new) is not None


def test_unchanged_tool_names_stay():
    for name in (
        "list_mcp_servers",
        "create_mcp_server",
        "create_local_mcp_server",
        "list_environment_sessions",
    ):
        assert get_admin_tool(name) is not None, name
