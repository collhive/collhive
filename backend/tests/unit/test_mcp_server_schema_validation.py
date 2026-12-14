"""Unit tests for backend.schemas.mcp_servers validation.

credential_scope/credential_scheme were plain `str` with no
Literal/enum, so an out-of-set value (from the admin UI's own broken
create-form select, or an LLM-picked value via the admin-control tools)
sailed through Pydantic and hit the DB CHECK constraint as a raw
IntegrityError (-> 500), not a clean ValidationError (-> 422).

credential_header was never validated; "" (or whitespace, or an
RFC-7230-illegal character) was accepted and permanently broke every
subsequent call to that server with `LocalProtocolError: Illegal header
name` at the transport layer, visible only as a WARNING on the
manifest-refresh paths.

Both are pure-Pydantic checks — no DB, no service layer — since the whole
point is that invalid input must never reach either.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.api.admin.deps import get_admin_user
from backend.main import create_app
from backend.schemas.mcp_servers import McpServerCreate, McpServerPatch


def _create_kwargs(**overrides):
    base = {"display_name": "Test Server", "base_url": "https://mcp.example.com"}
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# credential_scope / credential_scheme Literal validation
# ---------------------------------------------------------------------------


def test_create_rejects_out_of_set_credential_scope():
    with pytest.raises(ValidationError):
        McpServerCreate(**_create_kwargs(credential_scope="shared_key"))


def test_create_rejects_out_of_set_credential_scheme():
    with pytest.raises(ValidationError):
        McpServerCreate(**_create_kwargs(credential_scheme="Bearer"))  # wrong case


def test_create_accepts_every_valid_credential_scope():
    for value in ("shared", "per_user"):
        McpServerCreate(**_create_kwargs(credential_scope=value))


def test_create_accepts_every_valid_credential_scheme():
    for value in ("bearer", "basic", "header"):
        McpServerCreate(**_create_kwargs(credential_scheme=value))


def test_create_defaults_are_the_pre_fix_equivalent_shape():
    server = McpServerCreate(**_create_kwargs())
    assert server.credential_scope == "shared"
    assert server.credential_scheme == "bearer"
    assert server.credential_header == "Authorization"


def test_patch_rejects_out_of_set_credential_scope():
    with pytest.raises(ValidationError):
        McpServerPatch(credential_scope="everyone")


def test_patch_rejects_out_of_set_credential_scheme():
    with pytest.raises(ValidationError):
        McpServerPatch(credential_scheme="api_key")


def test_patch_omitted_fields_stay_none():
    patch = McpServerPatch()
    assert patch.credential_scope is None
    assert patch.credential_scheme is None
    assert patch.credential_header is None


# ---------------------------------------------------------------------------
# credential_header validation
# ---------------------------------------------------------------------------


def test_create_rejects_blank_credential_header():
    with pytest.raises(ValidationError):
        McpServerCreate(**_create_kwargs(credential_header=""))


def test_create_rejects_whitespace_only_credential_header():
    with pytest.raises(ValidationError):
        McpServerCreate(**_create_kwargs(credential_header="   "))


@pytest.mark.parametrize(
    "bad_header",
    [
        "X Bad Name",  # space
        "X-Api-Key:",  # colon
        "X-Api-Key\r\nX-Injected: yes",  # CRLF injection attempt
        "X\tTab",  # tab
    ],
)
def test_create_rejects_rfc7230_illegal_header_names(bad_header):
    with pytest.raises(ValidationError):
        McpServerCreate(**_create_kwargs(credential_header=bad_header))


def test_create_strips_surrounding_whitespace_from_a_valid_header():
    server = McpServerCreate(**_create_kwargs(credential_header="  X-Api-Key  "))
    assert server.credential_header == "X-Api-Key"


def test_patch_rejects_blank_credential_header():
    with pytest.raises(ValidationError):
        McpServerPatch(credential_header="")


def test_patch_none_credential_header_is_a_no_op_not_a_validation_error():
    """None means "don't change" on a partial update — must not be rejected."""
    patch = McpServerPatch(credential_header=None)
    assert patch.credential_header is None


def test_patch_accepts_a_valid_header_name():
    patch = McpServerPatch(credential_header="X-Custom-Token")
    assert patch.credential_header == "X-Custom-Token"


# ---------------------------------------------------------------------------
# REST — a bad enum value 422s at the request-parsing boundary,
# never reaches the service/DB layer at all (no DB fixture needed here).
# ---------------------------------------------------------------------------


def test_post_mcp_server_with_bad_credential_scope_returns_422_not_500():
    app = create_app()
    admin = SimpleNamespace(id=uuid.uuid4(), email="admin@example.com")

    async def override_admin():
        return admin

    app.dependency_overrides[get_admin_user] = override_admin
    client = TestClient(app)

    # The version middleware reads the tenant config through the app's real engine;
    # a connection pooled there on this client's loop is reused, and stranded, by a
    # later test on another loop. This test never needs the database.
    with patch(
        "backend.middleware.version.get_version_config",
        new=AsyncMock(return_value=(None, None)),
    ):
        resp = client.post(
            "/api/admin/tools/mcp-servers",
            json={
                "display_name": "Bad Server",
                "base_url": "https://mcp.example.com",
                "credential_scope": "shared_key",
            },
        )
    assert resp.status_code == 422, resp.text
