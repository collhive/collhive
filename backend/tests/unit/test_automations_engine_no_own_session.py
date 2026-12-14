"""Structural guard: backend/services/_automations_*.py must never open a
session of its own.

``backend/services/_automations_engine.py``, ``_automations_lock.py``, and
``_automations_shared.py`` are query/write-helper modules that deliberately
DIVERGE from the normal service shape: instead of opening their own
session (``async with backend.services._session.session() as db: ...``),
every function in them takes the CALLER's already-open ``db`` and never
owns a session — see each module's docstring for why (the scheduler's claim
transaction, the session-level PG advisory lock, and a run's several
commits all have to stay on the connection the ENGINE — scheduler.py /
runner.py / graph_runner.py / manual_run.py — is holding; a helper opening
its own session would silently be a DIFFERENT connection).

That invariant was, until this test, enforced by prose only. This is
precisely how it would break: someone "cleans up" one of these modules by
switching a function to the normal service shape (``async with session() as
db: ...``), or reaches for ``AsyncSessionLocal()``/``async_sessionmaker(...)``
directly — every existing test still passes, because the function still
returns the right VALUE, it's just computed on the wrong CONNECTION. Nothing
about that class of bug shows up as a wrong answer; it shows up as a
production automation that silently stops running. This test makes it a
loud, immediate failure instead.

Uses the shared AST detector in ``backend/tests/fixtures/no_own_session.py``
(self-tests for the detector itself live once, in
``test_no_own_session_detector.py`` — see that module's docstring for the
detection rationale and each sibling ``test_*_no_own_session.py`` guard for
the same pattern applied to a different domain).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

REPO = Path(backend.__file__).resolve().parent.parent
_AUTOMATIONS_ENGINE_DIR = REPO / "backend" / "services"


def _automations_engine_modules() -> list[Path]:
    """Every ``backend/services/_automations_*.py`` module — not hardcoded,
    so a NEW module added to this family is covered automatically."""
    return sorted(_AUTOMATIONS_ENGINE_DIR.glob("_automations_*.py"))


_MODULES = _automations_engine_modules()

GUARDED_MODULE_NAMES = tuple(p.name for p in _MODULES)


def test_at_least_one_automations_engine_module_exists():
    """Sanity check on the glob itself — a typo'd pattern that silently
    matched zero files would make every parametrized case below vacuously
    pass, defeating the whole point of this test."""
    assert _MODULES, (
        f"expected at least one backend/services/_automations_*.py module "
        f"under {_AUTOMATIONS_ENGINE_DIR}, found none — the glob pattern or "
        f"the directory itself may have moved"
    )


@pytest.mark.parametrize("path", _MODULES, ids=lambda p: p.name)
def test_automations_engine_module_never_opens_its_own_session(path: Path):
    found = session_opening_violations(path)
    assert not found, (
        f"{path.relative_to(REPO)} has {found} — a backend/services/"
        f"_automations_*.py helper must take the CALLER's db session and "
        f"NEVER open its own (see this test's module docstring). This is exactly the "
        f"edit that would silently destroy the double-run guarantee."
    )
