"""Tests for the read-only API-wrappers Admin Control tools.

The wrapper *builder* stays UI-only, so this domain exposes ONLY read tools
(``list_wrappers`` / ``get_wrapper``, ``mutating=False``). The read execution
path itself is exercised end-to-end in ``test_api_wrappers_service.py`` (the
tools are thin adapters over ``backend.services.api_wrappers``); this file pins
the tool *contract*: registration, the non-mutating flag, the absence of any
UI-effect (no navigate on a read), and the secret-safety invariant.
"""

import backend.admin_agent.tools  # noqa: F401  (import registers the built-in tools)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.schemas.api_wrappers import WrapperResponse

_READ_TOOLS = ("list_wrappers", "get_wrapper")
_SECRET_FIELDS = {"api_key", "secret", "password", "access_token", "refresh_token", "client_secret"}


def test_read_wrapper_tools_are_registered():
    for name in _READ_TOOLS:
        assert get_admin_tool(name) is not None, f"{name} must be registered"


def test_read_wrapper_tools_are_non_mutating():
    for name in _READ_TOOLS:
        assert get_admin_tool(name).mutating is False, f"{name} must be mutating=False"


def test_read_wrapper_tools_declare_no_ui_effect():
    # A read tool navigates nowhere — no on_success_ui.
    for name in _READ_TOOLS:
        assert get_admin_tool(name).on_success_ui is None


def test_no_write_wrapper_tools_are_registered():
    # The wrapper builder is UI-only — assert none of the mutating names leaked in.
    for name in (
        "create_wrapper",
        "update_wrapper",
        "delete_wrapper",
        "discover_wrapper",
        "test_wrapper_operation",
    ):
        assert get_admin_tool(name) is None, f"{name} must NOT be a tool (builder is UI-only)"


def test_wrapper_response_carries_no_credential_field():
    # The tools return WrapperResponse; token_injection is config, never a raw secret.
    assert _SECRET_FIELDS.isdisjoint(WrapperResponse.model_fields.keys())
    assert "token_injection" in WrapperResponse.model_fields  # config IS surfaced
