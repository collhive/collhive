"""Direct tests for the four env-var helpers introduced in
`backend/constants.py` — `env_str`/`env_int`/`env_float`/`env_bool`.

These are the shared primitive every env read in the backend routes through
(see that module's own comment block for the bug they close: Docker
Compose's `${VAR:-default}` substitutes `default` when VAR is unset *or*
empty, but `os.environ.get(name, default)` only substitutes it when `name`
is entirely ABSENT — a present-but-empty value used to sail straight
through and crash `int('')`/`float('')` calls with a bare traceback naming
nothing).

Hermetic — no database, no reload of `backend.constants` needed (unlike
`test_run_concurrency_limit_env.py`, which resolves its constant at IMPORT
time; these four helpers are called fresh on every invocation).
"""

from __future__ import annotations

import pytest

from backend.constants import (
    DEFAULT_DEV_AUTH_TOKEN,
    ENV_DEV_AUTH_TOKEN,
    dev_auth_token,
    env_bool,
    env_float,
    env_int,
    env_str,
)

_VAR = "TEST_ENV_HELPER_VAR"


@pytest.fixture(autouse=True)
def _clean_var(monkeypatch):
    monkeypatch.delenv(_VAR, raising=False)
    yield
    monkeypatch.delenv(_VAR, raising=False)


# ---------------------------------------------------------------------------
# env_str
# ---------------------------------------------------------------------------


def test_env_str_absent_returns_default(monkeypatch):
    monkeypatch.delenv(_VAR, raising=False)
    assert env_str(_VAR, "fallback") == "fallback"


def test_env_str_empty_string_returns_default(monkeypatch):
    """The exact production shape: compose's ${VAR:-} hands the process an
    empty string, indistinguishable from unset — must resolve identically
    to the absent case above."""
    monkeypatch.setenv(_VAR, "")
    assert env_str(_VAR, "fallback") == "fallback"


def test_env_str_whitespace_only_returns_default(monkeypatch):
    monkeypatch.setenv(_VAR, "   ")
    assert env_str(_VAR, "fallback") == "fallback"


def test_env_str_real_value_is_returned_unstripped(monkeypatch):
    monkeypatch.setenv(_VAR, "  real-value  ")
    assert env_str(_VAR, "fallback") == "  real-value  "


def test_env_str_default_may_be_none(monkeypatch):
    """Some real call sites (ADMIN_PORTAL_ORIGIN, PGCRYPTO_KEY_NEW) treat
    "genuinely optional, no fallback string" as None, not ''."""
    monkeypatch.delenv(_VAR, raising=False)
    assert env_str(_VAR, None) is None
    monkeypatch.setenv(_VAR, "")
    assert env_str(_VAR, None) is None


# ---------------------------------------------------------------------------
# env_int
# ---------------------------------------------------------------------------


def test_env_int_absent_returns_default(monkeypatch):
    monkeypatch.delenv(_VAR, raising=False)
    assert env_int(_VAR, 24) == 24


def test_env_int_empty_string_returns_default(monkeypatch):
    """Mirrors the exact production crash:
    `int(os.environ.get("SETUP_TOKEN_TTL_HOURS", 24))` raised ValueError on
    an empty string; env_int must not."""
    monkeypatch.setenv(_VAR, "")
    assert env_int(_VAR, 24) == 24


def test_env_int_whitespace_only_returns_default(monkeypatch):
    monkeypatch.setenv(_VAR, "   ")
    assert env_int(_VAR, 24) == 24


def test_env_int_real_value_is_parsed(monkeypatch):
    monkeypatch.setenv(_VAR, "48")
    assert env_int(_VAR, 24) == 48


def test_env_int_negative_and_zero_are_parsed_not_rejected(monkeypatch):
    """env_int itself has no domain-specific >=1 rule — that lives at
    specific call sites (e.g. RUN_CONCURRENCY_LIMIT's own >= 1 check)."""
    monkeypatch.setenv(_VAR, "0")
    assert env_int(_VAR, 24) == 0
    monkeypatch.setenv(_VAR, "-3")
    assert env_int(_VAR, 24) == -3


def test_env_int_non_numeric_raises_naming_the_variable(monkeypatch):
    monkeypatch.setenv(_VAR, "not-a-number")
    with pytest.raises(ValueError, match=_VAR):
        env_int(_VAR, 24)


# ---------------------------------------------------------------------------
# env_float
# ---------------------------------------------------------------------------


def test_env_float_absent_returns_default(monkeypatch):
    monkeypatch.delenv(_VAR, raising=False)
    assert env_float(_VAR, 5.0) == 5.0


def test_env_float_empty_string_returns_default(monkeypatch):
    monkeypatch.setenv(_VAR, "")
    assert env_float(_VAR, 5.0) == 5.0


def test_env_float_real_value_is_parsed(monkeypatch):
    monkeypatch.setenv(_VAR, "2.5")
    assert env_float(_VAR, 5.0) == 2.5


def test_env_float_non_numeric_raises_naming_the_variable(monkeypatch):
    monkeypatch.setenv(_VAR, "nope")
    with pytest.raises(ValueError, match=_VAR):
        env_float(_VAR, 5.0)


# ---------------------------------------------------------------------------
# env_bool
# ---------------------------------------------------------------------------


def test_env_bool_absent_returns_default(monkeypatch):
    monkeypatch.delenv(_VAR, raising=False)
    assert env_bool(_VAR, True) is True
    assert env_bool(_VAR, False) is False


def test_env_bool_empty_string_returns_default(monkeypatch):
    monkeypatch.setenv(_VAR, "")
    assert env_bool(_VAR, True) is True
    assert env_bool(_VAR, False) is False


@pytest.mark.parametrize("raw", ["true", "True", "TRUE", "  true  "])
def test_env_bool_true_variants(monkeypatch, raw):
    monkeypatch.setenv(_VAR, raw)
    assert env_bool(_VAR, False) is True


@pytest.mark.parametrize("raw", ["false", "0", "no", "yes", "1"])
def test_env_bool_anything_else_is_falsy(monkeypatch, raw):
    """Mirrors every existing `.lower() == "true"` boolean read in this
    codebase — only the literal "true" is truthy, never "1"/"yes"."""
    monkeypatch.setenv(_VAR, raw)
    assert env_bool(_VAR, True) is False


# ---------------------------------------------------------------------------
# dev_auth_token — deliberately NOT env_str's
# empty-is-unset behaviour. An explicitly-blanked DEV_AUTH_TOKEN must never
# resolve to the well-known "dev" default.
# ---------------------------------------------------------------------------


def test_dev_auth_token_absent_returns_default(monkeypatch):
    monkeypatch.delenv(ENV_DEV_AUTH_TOKEN, raising=False)
    assert dev_auth_token() == DEFAULT_DEV_AUTH_TOKEN


def test_dev_auth_token_empty_string_stays_empty_not_the_default(monkeypatch):
    """The bug shape: DEV_AUTH_TOKEN='' must stay '' (matching no
    real bearer token an operator could send), never silently become the
    well-known "dev" string the way env_str's empty-is-unset rule would
    produce."""
    monkeypatch.setenv(ENV_DEV_AUTH_TOKEN, "")
    assert dev_auth_token() == ""
    assert dev_auth_token() != DEFAULT_DEV_AUTH_TOKEN


def test_dev_auth_token_real_value_is_returned(monkeypatch):
    monkeypatch.setenv(ENV_DEV_AUTH_TOKEN, "my-custom-token")
    assert dev_auth_token() == "my-custom-token"
