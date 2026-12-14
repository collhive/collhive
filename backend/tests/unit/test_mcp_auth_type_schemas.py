"""``auth_type`` on the MCP server and API wrapper write schemas is the closed
set ``McpAuthType``.

Pure Pydantic — no database. The HTTP-level 422s and the DB CHECK are
covered in ``backend/tests/integration/test_mcp_auth_type_closed_set.py`` and
``backend/tests/contracts/test_migrations_part*.py``.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.db.constants import McpAuthType
from backend.schemas.api_wrappers import WrapperCreate, WrapperPatch
from backend.schemas.mcp_servers import McpServerCreate, McpServerPatch

_MCP_CREATE = {"display_name": "S", "base_url": "https://mcp.example.com"}
_WRAPPER_CREATE = {
    "display_name": "W",
    "transport": "http",
    "base_config": {"base_url": "https://api.example.com"},
    "token_injection": {},
}

_MODELS = [
    pytest.param(McpServerCreate, _MCP_CREATE, id="McpServerCreate"),
    pytest.param(McpServerPatch, {}, id="McpServerPatch"),
    pytest.param(WrapperCreate, _WRAPPER_CREATE, id="WrapperCreate"),
    pytest.param(WrapperPatch, {}, id="WrapperPatch"),
]

# The old create form's vocabulary, plus near-misses of the real values.
_UNKNOWN = ["bearer", "api_key", "oauth2", "", "OAUTH", "static-api-key", "basic"]


def test_mcp_auth_type_is_exactly_the_three_values():
    assert {v.value for v in McpAuthType} == {"none", "static_api_key", "oauth"}


@pytest.mark.parametrize(("model", "base"), _MODELS)
@pytest.mark.parametrize("value", [v.value for v in McpAuthType])
def test_each_closed_set_value_is_accepted(model, base, value):
    parsed = model.model_validate({**base, "auth_type": value})
    assert parsed.auth_type == value
    assert parsed.model_dump(mode="json")["auth_type"] == value


@pytest.mark.parametrize(("model", "base"), _MODELS)
def test_null_is_accepted(model, base):
    assert model.model_validate({**base, "auth_type": None}).auth_type is None


@pytest.mark.parametrize(("model", "base"), _MODELS)
@pytest.mark.parametrize("value", _UNKNOWN)
def test_unknown_value_is_rejected(model, base, value):
    with pytest.raises(ValidationError) as exc:
        model.model_validate({**base, "auth_type": value})
    assert any(err["loc"] == ("auth_type",) for err in exc.value.errors())


def test_defaults_are_unchanged():
    assert McpServerCreate.model_validate(_MCP_CREATE).auth_type is None
    assert McpServerPatch.model_validate({}).auth_type is None
    assert WrapperCreate.model_validate(_WRAPPER_CREATE).auth_type == McpAuthType.OAUTH
    assert WrapperPatch.model_validate({}).auth_type is None


def test_response_schemas_stay_free_text():
    """Only the write side is closed; responses keep ``str | None``."""
    from backend.schemas.api_wrappers import WrapperResponse
    from backend.schemas.mcp_servers import McpServerResponse

    assert McpServerResponse.model_fields["auth_type"].annotation == (str | None)
    assert WrapperResponse.model_fields["auth_type"].annotation == (str | None)
