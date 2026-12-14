"""Unit test for the AutomationRunStatus <-> AutomationRunsStatusCounts
sync assertion.

Pure Python/Pydantic — no database — so this lives in
backend/tests/unit/ per docs/claude-roles/CLAUDE-CODER.md's split.
`backend/services/automation_runs_admin.py`'s module-level assertion
(`_STATUS_FIELDS == _SCHEMA_STATUS_FIELDS`) is the actual guard; this
test exercises it via a real re-import with the schema deliberately
broken, rather than only trusting a by-hand verification.
"""

import importlib
import sys

import pytest


def _reimport_with_mutated_schema(monkeypatch: pytest.MonkeyPatch, mutate) -> None:
    """Re-imports `backend.schemas.automation_runs_admin` and
    `backend.services.automation_runs_admin` fresh, applying `mutate` to
    the schema module's `AutomationRunsStatusCounts` class right after
    the schema (re-)imports but before the service (re-)imports — this
    is what actually triggers the service's module-level assertion,
    since that assertion runs at IMPORT time, not on first call."""
    for name in ("backend.services.automation_runs_admin", "backend.schemas.automation_runs_admin"):
        sys.modules.pop(name, None)

    schema_mod = importlib.import_module("backend.schemas.automation_runs_admin")
    mutate(schema_mod)

    # Re-import the SERVICE module fresh so its module-level assertion
    # runs again against the just-mutated schema class, without falling
    # back to Python's module cache.
    importlib.import_module("backend.services.automation_runs_admin")


@pytest.fixture(autouse=True)
def _restore_modules_after():
    """Every test in this file re-imports these two modules — restore
    the REAL, unmutated versions afterward so later tests (in this file
    or any other collected in the same process) see the correct schema/
    service, not a test's own deliberately-broken one."""
    yield
    for name in ("backend.services.automation_runs_admin", "backend.schemas.automation_runs_admin"):
        sys.modules.pop(name, None)
    importlib.import_module("backend.services.automation_runs_admin")


def test_status_fields_are_in_sync_today(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation-proof baseline: the REAL, unmutated schema/service import
    cleanly today — proves the assertion isn't simply always-failing."""
    _reimport_with_mutated_schema(monkeypatch, mutate=lambda _mod: None)


def test_removing_a_schema_field_fails_loudly_at_import_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The actual regression this assertion exists to catch: a status
    field silently missing from AutomationRunsStatusCounts. Pydantic
    itself would NOT catch this (extra="ignore" by default silently
    drops the unrecognized kwarg) — the service's own assertion is the
    only thing that does."""

    def remove_success_field(schema_mod):
        # Only the CLASS ATTRIBUTE matters here — the service's own
        # assertion inspects `AutomationRunsStatusCounts.model_fields`
        # directly, it never constructs an instance, so mutating this
        # dict alone is enough to reproduce "a status field went missing
        # from the schema" without needing Pydantic to recompile its
        # compiled core validator via model_rebuild().
        del schema_mod.AutomationRunsStatusCounts.model_fields["success"]

    with pytest.raises(AssertionError, match="drifted apart"):
        _reimport_with_mutated_schema(monkeypatch, mutate=remove_success_field)
