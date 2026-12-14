"""Structural guard: backend/services/_auth_shared.py must never open a
session of its own.

``backend/services/_auth_shared.py`` is a query/write-helper module that
deliberately DIVERGES from the normal service shape: instead of opening
its own session (``async with backend.services._session.session() as db:
...``), every function in it takes the CALLER's already-open ``db`` and never
owns a session — see the module's docstring for why (``get_current_user``'s
one-connection-per-request contract, and the load-bearing
ordering inside ``load_and_renew_session``'s renewal step all depend on every
auth query running on the SAME connection the auth boundary function is
holding; a helper opening its own session here would silently be a DIFFERENT
connection).

Uses the shared AST detector in ``backend/tests/fixtures/no_own_session.py``
(self-tests for the detector itself live once, in
``test_no_own_session_detector.py`` — see that module's docstring for the
detection rationale and each sibling ``test_*_no_own_session.py`` guard for
the same pattern applied to a different domain).
"""

from __future__ import annotations

from pathlib import Path

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

REPO = Path(backend.__file__).resolve().parent.parent
_MODULE = REPO / "backend" / "services" / "_auth_shared.py"

GUARDED_MODULE_NAMES = (_MODULE.name,)


def test_auth_shared_module_exists():
    assert _MODULE.is_file(), f"expected {_MODULE} to exist — did it get renamed/moved?"


def test_auth_shared_never_opens_its_own_session():
    found = session_opening_violations(_MODULE)
    assert not found, (
        f"{_MODULE.relative_to(REPO)} has {found} — this helper must take the "
        f"CALLER's db session and NEVER open its own (see this test's module "
        f"docstring — this is exactly the edit that would silently regress "
        f"the one-connection-per-request contract and the commit "
        f"ordering)."
    )
