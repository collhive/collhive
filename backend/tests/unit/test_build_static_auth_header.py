"""Unit tests for backend.mcp_client.client.build_static_auth_header.

The one place a (credential_scheme, credential_header, credential) triple
becomes the outbound HTTP header(s) for a static_api_key MCP server.
"""

import base64

import pytest

from backend.mcp_client.client import build_static_auth_header


def test_bearer_scheme_wraps_credential_in_authorization_header():
    headers = build_static_auth_header("bearer", "Authorization", "sk-my-secret")
    assert headers == {"Authorization": "Bearer sk-my-secret"}


def test_bearer_scheme_ignores_header_name_argument():
    """Bearer always writes Authorization, regardless of header_name."""
    headers = build_static_auth_header("bearer", "X-Whatever", "sk-my-secret")
    assert headers == {"Authorization": "Bearer sk-my-secret"}


def test_basic_scheme_base64_encodes_user_password():
    headers = build_static_auth_header("basic", "Authorization", "alice:hunter2")
    assert headers.keys() == {"Authorization"}
    scheme, _, encoded = headers["Authorization"].partition(" ")
    assert scheme == "Basic"
    # The credential is base64(user:password) — never handed to the admin/employee
    # already-encoded; this asserts CollHive does the encoding, not the caller.
    assert base64.b64decode(encoded).decode() == "alice:hunter2"


def test_basic_scheme_round_trips_special_characters_in_password():
    headers = build_static_auth_header("basic", "Authorization", "svc-account:p@ss:w/rd=")
    _, _, encoded = headers["Authorization"].partition(" ")
    assert base64.b64decode(encoded).decode() == "svc-account:p@ss:w/rd="


def test_header_scheme_sends_credential_verbatim_under_given_name():
    headers = build_static_auth_header("header", "X-Api-Key", "sk-my-secret")
    assert headers == {"X-Api-Key": "sk-my-secret"}


def test_header_scheme_uses_exact_header_name_not_authorization():
    headers = build_static_auth_header("header", "X-Custom-Token", "abc123")
    assert "Authorization" not in headers
    assert headers["X-Custom-Token"] == "abc123"


def test_unknown_scheme_raises_value_error():
    with pytest.raises(ValueError, match="Unknown credential scheme"):
        build_static_auth_header("digest", "Authorization", "whatever")


@pytest.mark.parametrize("scheme", ["bearer", "basic", "header"])
def test_every_known_scheme_returns_exactly_one_header(scheme):
    headers = build_static_auth_header(scheme, "X-Api-Key", "the-credential")
    assert len(headers) == 1
