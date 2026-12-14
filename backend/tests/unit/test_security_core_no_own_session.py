"""Structural guard: the RBAC/identity/OAuth-consent helper modules
must never open a session of their own.

``backend/services/_rbac_enforce.py``, ``backend/services/_identity_proxy.py``,
``backend/services/_identity_tokens.py``, and
``backend/services/_oauth_consent.py`` are query/write-helper modules that
deliberately DIVERGE from the normal service shape: instead of opening
their own session (``async with backend.services._session.session() as db:
...``), every function in them takes the CALLER's already-open ``db`` and
never owns a session — see each module's docstring for why. This is the
most security-critical instance of the pattern in the whole codebase:
``check_skill_access`` (backed by ``_rbac_enforce.py``) is the RBAC
chokepoint called before EVERY tool dispatch on the turn's own session, and
``_identity_tokens.py`` backs ``_refresh_with_lock``'s transaction-scoped
``pg_advisory_xact_lock`` — a helper here reaching for a second connection
would silently defeat the lock (two concurrent refreshes both proceed, one
clobbers the other's token) with no test going red, because the function
would still return the right VALUE, just computed on the wrong CONNECTION.

That invariant was, until this test, enforced by prose only — exactly the
same shape of risk ``test_automations_engine_no_own_session.py``,
``test_auth_shared_no_own_session.py``, and
``test_conversations_persistence_no_own_session.py`` guard for their own
domains. This makes it a loud, immediate failure instead.

Explicit module list rather than a glob (like the conversations/
admin-chat guard): these four modules serve three distinct domains — RBAC,
identity/OAuth tokens, and OAuth consent — that do not share a common
filename prefix.

Uses the shared AST detector in ``backend/tests/fixtures/no_own_session.py``
(self-tests for the detector itself live once, in
``test_no_own_session_detector.py`` — see that module's docstring for the
detection rationale).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

REPO = Path(backend.__file__).resolve().parent.parent
_SERVICES_DIR = REPO / "backend" / "services"

GUARDED_MODULE_NAMES = (
    "_rbac_enforce.py",
    "_identity_proxy.py",
    "_identity_tokens.py",
    "_oauth_consent.py",
)


def _guarded_modules() -> list[Path]:
    return [_SERVICES_DIR / name for name in GUARDED_MODULE_NAMES]


_MODULES = _guarded_modules()


def test_all_guarded_modules_exist():
    """Sanity check the explicit list itself — a typo'd filename would make
    that module's parametrized case vacuously absent instead of failing."""
    missing = [p for p in _MODULES if not p.is_file()]
    assert not missing, (
        f"expected these security-core helper modules to exist: {missing} — "
        f"did one get renamed/moved without updating this guard's list?"
    )


@pytest.mark.parametrize("path", _MODULES, ids=lambda p: p.name)
def test_security_core_module_never_opens_its_own_session(path: Path):
    found = session_opening_violations(path)
    assert not found, (
        f"{path.relative_to(REPO)} has {found} — this security-core helper must "
        f"take the CALLER's db session and NEVER open its own (see this "
        f"test's module docstring — for _identity_tokens.py in particular, "
        f"this is exactly the edit that would silently defeat the "
        f"transaction-scoped advisory lock in "
        f"backend/identity/tokens.py::_refresh_with_lock)."
    )
