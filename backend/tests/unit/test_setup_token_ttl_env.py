"""Direct regression test for a production boot crash.

`docker-compose.prod.yml` passes `SETUP_TOKEN_TTL_HOURS: ${SETUP_TOKEN_TTL_HOURS:-}`
through as an empty string when unset in `.env`. Before the fix,
`backend.services.auth_local._setup_token_ttl` did
`int(os.environ.get(ENV_SETUP_TOKEN_TTL_HOURS, DEFAULT_SETUP_TOKEN_TTL_HOURS))` —
the key IS present (as ''), so the default is never substituted, and
`int('')` raises `ValueError: invalid literal for int() with base 10: ''`
before the app ever starts.

Hermetic — no database; `_setup_token_ttl` is a pure function over
`os.environ` and `timedelta`.

Mutation proof: reverting
`_setup_token_ttl` to the pre-fix
`int(os.environ.get(ENV_SETUP_TOKEN_TTL_HOURS, DEFAULT_SETUP_TOKEN_TTL_HOURS))`
makes `test_empty_string_behaves_as_unset` below go red with the exact
`ValueError`.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from backend.constants import DEFAULT_SETUP_TOKEN_TTL_HOURS, ENV_SETUP_TOKEN_TTL_HOURS
from backend.services.auth_local import _setup_token_ttl


@pytest.fixture(autouse=True)
def _clean_var(monkeypatch):
    monkeypatch.delenv(ENV_SETUP_TOKEN_TTL_HOURS, raising=False)
    yield
    monkeypatch.delenv(ENV_SETUP_TOKEN_TTL_HOURS, raising=False)


def test_unset_uses_the_default(monkeypatch):
    monkeypatch.delenv(ENV_SETUP_TOKEN_TTL_HOURS, raising=False)
    assert _setup_token_ttl() == timedelta(hours=DEFAULT_SETUP_TOKEN_TTL_HOURS)


def test_empty_string_behaves_as_unset(monkeypatch):
    """The exact production shape: compose passes the var
    through as '' rather than leaving it truly absent."""
    monkeypatch.setenv(ENV_SETUP_TOKEN_TTL_HOURS, "")
    assert _setup_token_ttl() == timedelta(hours=DEFAULT_SETUP_TOKEN_TTL_HOURS)


def test_whitespace_only_behaves_as_unset(monkeypatch):
    monkeypatch.setenv(ENV_SETUP_TOKEN_TTL_HOURS, "   ")
    assert _setup_token_ttl() == timedelta(hours=DEFAULT_SETUP_TOKEN_TTL_HOURS)


def test_real_value_is_honoured(monkeypatch):
    monkeypatch.setenv(ENV_SETUP_TOKEN_TTL_HOURS, "48")
    assert _setup_token_ttl() == timedelta(hours=48)


def test_non_numeric_value_raises_naming_the_variable(monkeypatch):
    monkeypatch.setenv(ENV_SETUP_TOKEN_TTL_HOURS, "not-a-number")
    with pytest.raises(ValueError, match=ENV_SETUP_TOKEN_TTL_HOURS):
        _setup_token_ttl()
