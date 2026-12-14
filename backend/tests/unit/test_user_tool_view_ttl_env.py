"""`USER_TOOL_VIEW_TTL_SECONDS` is resolved and validated at import — same shape and same reload
discipline as
`test_run_concurrency_limit_env.py`: each test restores the env and
reloads `backend.constants` before returning, since the module is
process-global."""

from __future__ import annotations

import importlib

import pytest

from backend import constants


@pytest.fixture(autouse=True)
def _assert_clean_constants_module():
    default = constants.DEFAULT_USER_TOOL_VIEW_TTL_SECONDS
    assert constants.USER_TOOL_VIEW_TTL_SECONDS == default
    yield
    assert constants.USER_TOOL_VIEW_TTL_SECONDS == default, (
        "this test left backend.constants reloaded with a non-default "
        "USER_TOOL_VIEW_TTL_SECONDS — restore it before returning"
    )


def test_default_when_unset(monkeypatch):
    monkeypatch.delenv(constants.ENV_USER_TOOL_VIEW_TTL_SECONDS, raising=False)
    importlib.reload(constants)
    assert constants.USER_TOOL_VIEW_TTL_SECONDS == 86_400


@pytest.mark.parametrize("raw", ["1", "3600", "31536000"])
def test_valid_override_is_honoured(monkeypatch, raw):
    monkeypatch.setenv(constants.ENV_USER_TOOL_VIEW_TTL_SECONDS, raw)
    try:
        importlib.reload(constants)
        assert constants.USER_TOOL_VIEW_TTL_SECONDS == int(raw)
    finally:
        monkeypatch.undo()
        importlib.reload(constants)


@pytest.mark.parametrize("raw", ["0", "-5", "31536001", "99999999999999999999", "1h", "3.5"])
def test_invalid_values_raise_at_import_naming_the_variable(monkeypatch, raw):
    """0/negative (would re-fetch every turn), above one year (a huge value
    overflows `timedelta` at dispatch) and non-integers all raise at import
    with the variable's name, never mid-turn."""
    monkeypatch.setenv(constants.ENV_USER_TOOL_VIEW_TTL_SECONDS, raw)
    try:
        with pytest.raises(ValueError, match="USER_TOOL_VIEW_TTL_SECONDS"):
            importlib.reload(constants)
    finally:
        monkeypatch.undo()
        importlib.reload(constants)
