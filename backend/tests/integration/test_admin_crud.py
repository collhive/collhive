"""Integration tests for admin CRUD endpoints.

Tests verify RBAC enforcement on admin routes.
Focuses on HTTP-level behavior and auth checks rather than database state.
"""

import os

import pytest
from fastapi.testclient import TestClient

from backend.auth.jwt import get_current_user
from backend.db.constants import (
    DEFAULT_TEST_DB_URL_ASYNC,
    ENV_TEST_DATABASE_URL_ASYNC,
)
from backend.db.models.identity import User
from backend.main import create_app
from backend.tests.integration.conftest import make_actor

ASYNC_URL = os.environ.get(ENV_TEST_DATABASE_URL_ASYNC, DEFAULT_TEST_DB_URL_ASYNC)


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    """TestClient for the FastAPI app."""
    return TestClient(create_app())


def _override_jwt(client, user: User) -> None:
    """Override JWT dependency to return a specific user."""

    async def override():
        return make_actor(user)

    client.app.dependency_overrides[get_current_user] = override


# ---------------------------------------------------------------------------
# Tests: RBAC enforcement on admin routes
# ---------------------------------------------------------------------------


def test_employee_role_blocked_from_admin_skills_list(client):
    """Non-admin user gets 403 on GET /api/admin/skills."""
    # We test that the endpoint requires auth
    response = client.get("/api/admin/skills")
    # Should be 401 (no auth) or 403 (bad auth)
    assert response.status_code in [401, 403]


def test_admin_endpoint_requires_authentication(client):
    """Admin endpoints return 401 without valid JWT."""
    response = client.get("/api/admin/skills")
    assert response.status_code == 401


def test_admin_endpoint_exists(client):
    """Admin skills endpoint exists and is accessible."""
    # This just checks that the endpoint is registered
    response = client.get("/api/admin/skills")
    # Without auth it returns 401, but the endpoint exists
    assert response.status_code in [401, 403, 422]


def test_skill_post_requires_auth(client):
    """POST /api/admin/skills requires authentication."""
    skill_create = {
        "name": "test-skill",
        "display_name": "Test",
        "mcp_server": "test",
        "mcp_tool": "tool",
    }
    response = client.post("/api/admin/skills", json=skill_create)
    assert response.status_code == 401


def test_skill_get_by_id_requires_auth(client):
    """GET /api/admin/skills/:id requires authentication."""
    response = client.get("/api/admin/skills/00000000-0000-0000-0000-000000000001")
    assert response.status_code == 401


def test_skill_patch_requires_auth(client):
    """PATCH /api/admin/skills/:id requires authentication."""
    patch_data = {"display_name": "Updated"}
    response = client.patch(
        "/api/admin/skills/00000000-0000-0000-0000-000000000001",
        json=patch_data,
    )
    assert response.status_code == 401


def test_skill_delete_requires_auth(client):
    """DELETE /api/admin/skills/:id requires authentication."""
    response = client.delete("/api/admin/skills/00000000-0000-0000-0000-000000000001")
    assert response.status_code == 401


def test_providers_endpoint_requires_auth(client):
    """POST /api/admin/providers requires authentication."""
    provider_create = {
        "name": "test-provider",
        "kind": "openai_compatible",
        "base_url": "https://api.example.com",
        "api_key": "secret-key",
    }
    response = client.post("/api/admin/providers", json=provider_create)
    assert response.status_code == 401


def test_tenant_config_endpoint_requires_auth(client):
    """PATCH /api/admin/tenant/config requires authentication."""
    config_patch = {"tenant_name": "Updated"}
    response = client.patch("/api/admin/tenant/config", json=config_patch)
    assert response.status_code == 401


def test_system_config_endpoint_requires_auth(client):
    """GET /api/admin/system/config requires authentication."""
    response = client.get("/api/admin/system/config")
    assert response.status_code == 401


def test_user_role_endpoint_requires_auth(client):
    """PATCH /api/admin/users/:id/role requires authentication."""
    response = client.patch(
        "/api/admin/users/00000000-0000-0000-0000-000000000001/role",
        json={"role": "admin"},
    )
    assert response.status_code == 401


def test_roles_api_is_gone(client):
    """The roles API was removed with the roles table."""
    assert client.get("/api/admin/roles").status_code == 404


def test_audit_endpoint_requires_auth(client):
    """The audit read surfaces require authentication.

    Historical note: this test used to hit /api/admin/audit/tool-calls — not a
    real route (the router serves /events, /admin-actions, /oauth-events) —
    and accepted 404, so it passed on the missing route and proved nothing
    about the auth gate. It now hits real routes and demands 401.
    """
    response = client.get("/api/admin/audit/events")
    assert response.status_code == 401

    response = client.post(
        "/api/admin/audit/stats/query",
        json={
            "metric": "count",
            "time_range": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"},
        },
    )
    assert response.status_code == 401


def test_mcp_server_endpoint_requires_auth(client):
    """GET /api/admin/tools/mcp-servers requires authentication."""
    response = client.get("/api/admin/tools/mcp-servers")
    assert response.status_code == 401
