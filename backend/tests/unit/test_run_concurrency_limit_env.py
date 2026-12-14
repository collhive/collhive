"""`RUN_CONCURRENCY_LIMIT` is a validated, operator-tunable env var
(decision 2026-09-08) — see `backend/constants.py`'s own
comment above `_parse_run_concurrency_limit` for why it is resolved (and
validated) directly at import, unlike most env vars in that file.

Hermetic — no live database. `backend.constants` is a plain data module
resolved entirely at import time, so exercising an env override means
reloading it with `importlib.reload` after setting the env var; each
test restores both (env via `monkeypatch.undo()`, the module via a
second reload) *before returning*, rather than relying on fixture
teardown ordering between `monkeypatch` and a module-reload fixture —
`backend.constants` is process-global, shared with every other test file
already collected in this run.
"""

from __future__ import annotations

import importlib

import pytest

from backend import constants


@pytest.fixture(autouse=True)
def _assert_clean_constants_module():
    """`backend.constants` is process-global module state — never let one
    test's leftover reload (a bug that skips restoring it) corrupt every
    OTHER test in the suite that imports `RUN_CONCURRENCY_LIMIT` (or any
    other constant) expecting the real, no-override default. Asserts
    clean on both sides so a leak fails LOUDLY at its source."""
    assert constants.RUN_CONCURRENCY_LIMIT == constants.DEFAULT_RUN_CONCURRENCY_LIMIT, (
        "a previous test left backend.constants reloaded with a non-default "
        "RUN_CONCURRENCY_LIMIT — restore it (monkeypatch.undo() + importlib.reload()) "
        "before returning"
    )
    yield
    assert constants.RUN_CONCURRENCY_LIMIT == constants.DEFAULT_RUN_CONCURRENCY_LIMIT, (
        "this test left backend.constants reloaded with a non-default "
        "RUN_CONCURRENCY_LIMIT — restore it before returning"
    )


def test_run_concurrency_limit_env_override_is_honoured(monkeypatch):
    """An explicit `RUN_CONCURRENCY_LIMIT` env var wins over the default.

    Mutation proof: reverting the fix (going back to the bare
    `RUN_CONCURRENCY_LIMIT = 8` literal, with no `os.environ.get` at all)
    makes this go red — the reloaded module still reports `8`, never `20`.
    """
    monkeypatch.setenv(constants.ENV_RUN_CONCURRENCY_LIMIT, "20")
    try:
        importlib.reload(constants)
        assert constants.RUN_CONCURRENCY_LIMIT == 20
    finally:
        monkeypatch.undo()
        importlib.reload(constants)


def test_run_concurrency_limit_defaults_when_unset(monkeypatch):
    monkeypatch.delenv(constants.ENV_RUN_CONCURRENCY_LIMIT, raising=False)
    importlib.reload(constants)
    assert constants.RUN_CONCURRENCY_LIMIT == constants.DEFAULT_RUN_CONCURRENCY_LIMIT == 8


@pytest.mark.parametrize("raw", ["0", "-1", "not-a-number", "3.5"])
def test_run_concurrency_limit_rejects_invalid_values(monkeypatch, raw):
    """0, negative, and non-integer values are all rejected with a clear
    `ValueError` naming the offending variable — never a silent
    "permanently 429" (0/negative) or a bare traceback deep inside some
    unrelated consumer (non-integer).

    Mutation proof: reverting the `value < 1` check (or the `int(raw)`
    try/except) makes the `"0"`/`"-1"` and `"not-a-number"`/`"3.5"` cases
    respectively go red — `importlib.reload` would succeed instead of
    raising, and `RUN_CONCURRENCY_LIMIT` would end up `0`, `-1`, or raise
    a DIFFERENT, unnamed exception.
    """
    monkeypatch.setenv(constants.ENV_RUN_CONCURRENCY_LIMIT, raw)
    try:
        with pytest.raises(ValueError, match=constants.ENV_RUN_CONCURRENCY_LIMIT):
            importlib.reload(constants)
    finally:
        monkeypatch.undo()
        importlib.reload(constants)
