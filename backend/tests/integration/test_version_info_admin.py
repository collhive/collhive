"""GET /api/admin/system/version and the Admin Assistant's get_collhive_version
admin only, the same data on both paths, read-only."""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.auth.jwt import get_current_user
from backend.main import create_app
from backend.services import release_info
from backend.tests.integration.conftest import make_actor

SHA = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


class _U:
    id = uuid.uuid4()
    email = "a@example.com"
    display_name = "Admin"
    role = "admin"


@pytest.fixture(autouse=True)
def _release(monkeypatch):
    monkeypatch.setenv("RELEASE_VERSION", "0.0.1")
    monkeypatch.setenv("RELEASE_COMMIT", SHA)
    monkeypatch.setenv("RELEASE_BUILT_AT", "2026-11-02T09:30:00Z")
    monkeypatch.setenv("ENVIRONMENT", "staging")
    release_info.get_version_info.cache_clear()
    yield
    release_info.get_version_info.cache_clear()


def _client(*, admin: bool | None) -> AsyncClient:
    """admin None = no auth override (a real, unauthenticated call)."""
    app = create_app()
    if admin is not None:
        actor = make_actor(_U(), is_admin=admin)

        async def _override():
            return actor

        app.dependency_overrides[get_current_user] = _override
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_an_admin_gets_the_version():
    async with _client(admin=True) as c:
        r = await c.get("/api/admin/system/version")
    assert r.status_code == 200
    assert r.json() == {
        "version": "0.0.1",
        "commit": SHA,
        "built_at": "2026-11-02T09:30:00Z",
        "environment": "staging",
    }


@pytest.mark.asyncio
async def test_a_non_admin_gets_403():
    async with _client(admin=False) as c:
        assert (await c.get("/api/admin/system/version")).status_code == 403


@pytest.mark.asyncio
async def test_an_unauthenticated_caller_gets_401():
    async with _client(admin=None) as c:
        assert (await c.get("/api/admin/system/version")).status_code == 401


@pytest.mark.asyncio
async def test_the_assistant_tool_returns_the_same_data_and_is_read_only():
    tool = get_admin_tool("get_collhive_version")
    assert tool is not None and tool.mutating is False
    result = await run_admin_tool(
        tool,
        {},
        actor=make_actor(_U()),
        audit_ctx=AdminToolAuditCtx(audit_event_id=uuid.uuid4()),
    )
    assert result.status == "success"
    async with _client(admin=True) as c:
        body = (await c.get("/api/admin/system/version")).json()
    assert result.payload.model_dump(mode="json") == body
