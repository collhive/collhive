"""Tests for POST /api/admin/tools/mcp-servers/{id}/test.

Verifies that the endpoint calls fetch_manifest (real JSON-RPC) rather than
a shallow HTTP GET, and that all failure modes are surfaced in the response.

Patching: monkeypatch replaces the names `fetch_manifest`,
`_get_mcp_server_service`, and `_resolve_auth_headers_service`
in the `backend.api.admin.mcp_servers` module namespace. This works because
the endpoint imports them with `from backend.mcp_client.manifest import
fetch_manifest` / `from backend.services.mcp_servers import get_mcp_server
as _get_mcp_server_service` / `from backend.services.mcp_servers import
resolve_mcp_server_auth_headers as _resolve_auth_headers_service`
(the endpoint no longer holds a `db`, so the server lookup and the
static-credential auth-header resolution are both faked at the service seam
instead of `get_db`). If those import styles ever change, update the patch
paths to match.
"""

import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api.admin.deps import get_admin_user
from backend.main import create_app
from backend.mcp_client.manifest import ManifestFetchError
from backend.services.errors import NotFoundError
from backend.services.mcp_credentials import AdminAuth
from backend.tests.fixtures.fake_tools_list import FakeToolsListServer

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _patch_server_lookup(monkeypatch, server_present: bool = True) -> None:
    """Fake the router's server lookup (patch-where-imported)."""
    if server_present:

        async def fake_get(server_id):
            # kind/auth_type: the router asks whether a 401 was upstream
            # refusing an admin's own OAuth token.
            return SimpleNamespace(
                base_url="http://mcp.example.com",
                kind="native_mcp",
                auth_type=None,
                display_name="Server",
            )

    else:

        async def fake_get(server_id):
            raise NotFoundError("MCP server not found")

    monkeypatch.setattr("backend.api.admin.mcp_servers._get_mcp_server_service", fake_get)


def _patch_auth_headers(
    monkeypatch,
    headers: dict[str, str] | None = None,
    skip_reason: str | None = None,
    needs_admin_credential: bool = False,
    *,
    capture_kwargs: dict | None = None,
) -> None:
    """Fake the router's static-credential auth-header resolution.

    *capture_kwargs*, if given, is filled in with the kwargs the endpoint
    actually called this fake with — used to prove `acting_user_id` is the
    calling admin's own id, not just accepted-and-ignored.
    """

    async def fake_resolve(server_id, *, acting_user_id=None):
        if capture_kwargs is not None:
            capture_kwargs["server_id"] = server_id
            capture_kwargs["acting_user_id"] = acting_user_id
        return AdminAuth(headers, skip_reason, needs_admin_credential)

    monkeypatch.setattr("backend.api.admin.mcp_servers._resolve_auth_headers_service", fake_resolve)


def _make_client() -> TestClient:
    app = create_app()

    # SimpleNamespace avoids SQLAlchemy ORM instrumentation; the endpoint
    # never reads user fields — it only uses the injected admin object for auth.
    admin = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com")

    async def override_admin():
        return admin

    app.dependency_overrides[get_admin_user] = override_admin
    return TestClient(app)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_test_endpoint_success_with_tool_count(monkeypatch):
    """fetch_manifest returns 3 tools → reachable=true, tool_count=3."""

    async def fake_fetch(base_url, **kwargs):
        return {"tools": [{"name": "a"}, {"name": "b"}, {"name": "c"}]}

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is True
    assert data["tool_count"] == 3
    assert isinstance(data["latency_ms"], int)
    assert data["error"] is None


@pytest.mark.parametrize(
    ("manifest", "count"),
    [({"tools": None}, 0), ({"tools": "x"}, 0), ({"tools": ["junk", {"name": "a"}]}, 1)],
)
def test_test_endpoint_counts_a_malformed_manifest_without_raising(monkeypatch, manifest, count):
    """The count goes through the tolerant ``manifest_tools``
    reader, so a malformed value (whatever ``fetch_manifest`` is patched to
    hand back) never turns the probe into a 500."""

    async def fake_fetch(base_url, **kwargs):
        return manifest

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    assert r.json()["reachable"] is True
    assert r.json()["tool_count"] == count


def test_test_endpoint_reports_a_rejected_answer_naming_the_location(monkeypatch):
    """Through the REAL ``fetch_manifest`` (fake transport only):
    a malformed ``tools/list`` answer is unreachable, with the validation
    location in the error and nothing of the body."""
    FakeToolsListServer([{"tools": [{"name": "t", "inputSchema": "BODY-MARKER"}]}]).install(
        monkeypatch
    )
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is False
    assert "result.tools.0.inputSchema: Input should be a valid dictionary" in data["error"]
    assert "BODY-MARKER" not in data["error"]


def test_test_endpoint_empty_tool_list(monkeypatch):
    """fetch_manifest returns empty tools list → reachable=true, tool_count=0."""

    async def fake_fetch(base_url, **kwargs):
        return {"tools": []}

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is True
    assert data["tool_count"] == 0


def test_test_endpoint_manifest_fetch_error(monkeypatch):
    """ManifestFetchError → reachable=false with the error message."""

    async def fake_fetch(base_url, **kwargs):
        raise ManifestFetchError("tools/list returned HTTP 401 from 'http://server/'")

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is False
    assert "HTTP 401" in data["error"]
    assert data["tool_count"] is None


def test_test_endpoint_timeout(monkeypatch):
    """httpx.TimeoutException → reachable=false with timeout message."""

    async def fake_fetch(base_url, **kwargs):
        raise httpx.TimeoutException("operation timed out")

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is False
    assert "timed out" in data["error"].lower()


def test_test_endpoint_connect_error(monkeypatch):
    """httpx.ConnectError → reachable=false with transport error message."""

    async def fake_fetch(base_url, **kwargs):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is False
    assert "Transport error" in data["error"]
    assert "ConnectError" in data["error"]


def test_test_endpoint_nonexistent_server(monkeypatch):
    """404 when the server_id is not found in the database."""
    _patch_server_lookup(monkeypatch, server_present=False)
    _patch_auth_headers(monkeypatch)
    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# Static-credential auth headers
# ---------------------------------------------------------------------------


def test_test_endpoint_passes_resolved_auth_headers_to_fetch_manifest(monkeypatch):
    """The exact headers _resolve_auth_headers_service resolves reach fetch_manifest."""
    seen_kwargs: dict = {}

    async def fake_fetch(base_url, **kwargs):
        seen_kwargs.update(kwargs)
        return {"tools": []}

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch, headers={"Authorization": "Basic dXNlcjpwYXNz"})

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    assert r.json()["reachable"] is True
    assert seen_kwargs.get("auth_headers") == {"Authorization": "Basic dXNlcjpwYXNz"}


def test_test_endpoint_skip_reason_short_circuits_without_calling_fetch_manifest(monkeypatch):
    """A per-user server with no usable credential never reaches fetch_manifest."""

    async def fake_fetch(base_url, **kwargs):
        raise AssertionError("fetch_manifest must not be called when auth is skipped")

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch, skip_reason="'Foo' uses a per-user credential — skipping")

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is False
    assert "per-user credential" in data["error"]


# ---------------------------------------------------------------------------
# needs_admin_credential + acting_user_id wiring
# ---------------------------------------------------------------------------


def test_test_endpoint_needs_admin_credential_flag_propagates(monkeypatch):
    """The resolver's needs_admin_credential marker reaches the response body verbatim."""

    async def fake_fetch(base_url, **kwargs):
        raise AssertionError("fetch_manifest must not be called when auth is skipped")

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(
        monkeypatch,
        skip_reason="'Foo' uses a per-user credential — store your own credential",
        needs_admin_credential=True,
    )

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    data = r.json()
    assert data["reachable"] is False
    assert data["needs_admin_credential"] is True


def test_test_endpoint_needs_admin_credential_defaults_false(monkeypatch):
    """A plain success (or a non-credential skip) never sets the flag."""

    async def fake_fetch(base_url, **kwargs):
        return {"tools": []}

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    _patch_auth_headers(monkeypatch)

    r = _make_client().post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")
    assert r.status_code == 200
    assert r.json()["needs_admin_credential"] is False


def test_test_endpoint_passes_calling_admins_id_as_acting_user_id(monkeypatch):
    """Mutation proof: if the endpoint stopped passing acting_user_id, this fails."""

    async def fake_fetch(base_url, **kwargs):
        return {"tools": []}

    monkeypatch.setattr("backend.api.admin.mcp_servers.fetch_manifest", fake_fetch)
    _patch_server_lookup(monkeypatch)
    captured: dict = {}
    _patch_auth_headers(monkeypatch, capture_kwargs=captured)

    app = _admin_app_with_id()
    admin_id, client = app
    r = client.post(f"/api/admin/tools/mcp-servers/{uuid.uuid4()}/test")

    assert r.status_code == 200
    assert captured["acting_user_id"] == admin_id


def _admin_app_with_id() -> tuple[uuid.UUID, TestClient]:
    """Like _make_client(), but also hands back the admin's id to assert against."""
    app = create_app()
    admin_id = uuid.uuid4()
    admin = SimpleNamespace(id=admin_id, email="admin@example.com")

    async def override_admin():
        return admin

    app.dependency_overrides[get_admin_user] = override_admin
    return admin_id, TestClient(app)
