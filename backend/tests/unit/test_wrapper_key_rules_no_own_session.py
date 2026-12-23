"""Unit test for backend/services/_wrapper_key_rules.py.

The shared wrapper key rules take the CALLER's session (``db``) and never open their own:
they run inside the caller's transaction, so a stored credential is deleted in the same
commit as the auth change that made it stale. Structural leg only: the shared AST detector
fails on any import or call of a session-opening primitive here
(see ``backend/tests/fixtures/no_own_session.py``).
"""

from __future__ import annotations

from pathlib import Path

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_wrapper_key_rules.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


def test_module_never_imports_or_calls_a_session_opening_primitive():
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_wrapper_key_rules.py has {found} — this module must never "
        "open its own database session; it takes the caller's."
    )
