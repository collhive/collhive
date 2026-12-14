"""Tests for backend/constants.py's resolve_web_allowed_origin().

- WEB_ALLOWED_ORIGIN set -> that value (stripped).
- Unset, or blank -> "" (the default).
"""

from __future__ import annotations

import pytest

from backend.constants import (
    DEFAULT_WEB_ALLOWED_ORIGIN,
    ENV_WEB_ALLOWED_ORIGIN,
    resolve_web_allowed_origin,
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    monkeypatch.delenv(ENV_WEB_ALLOWED_ORIGIN, raising=False)


def test_var_set_is_used(monkeypatch):
    monkeypatch.setenv(ENV_WEB_ALLOWED_ORIGIN, "https://chat.example.com")
    assert resolve_web_allowed_origin() == "https://chat.example.com"


def test_value_is_stripped(monkeypatch):
    monkeypatch.setenv(ENV_WEB_ALLOWED_ORIGIN, "  https://chat.example.com  ")
    assert resolve_web_allowed_origin() == "https://chat.example.com"


def test_unset_returns_default():
    result = resolve_web_allowed_origin()
    assert result == DEFAULT_WEB_ALLOWED_ORIGIN
    assert result == ""


def test_blank_is_treated_as_unset(monkeypatch):
    monkeypatch.setenv(ENV_WEB_ALLOWED_ORIGIN, "   ")
    assert resolve_web_allowed_origin() == ""
