"""Unit test for backend/services/_dev_seed.py.

Unlike its sibling ``test_*_no_own_session.py`` guards (e.g.
``test_tenant_config_urls_no_own_session.py``), this module has only the
STRUCTURAL leg, not a behavioural one: every function in ``_dev_seed.py``
is a pure, literal predicate on an already-loaded ORM row's own columns (or
a bare env-var read) — none of them takes a ``db`` at all, so there is no
"fake db, assert the seam explodes if touched" behavioural test to write in
the first place (see the module's own docstring: "No sqlalchemy /
backend.db.models import at module scope ... these two predicates are pure
... not a query"). The structural leg still matters on its own: a future
edit that added, say, a lookup helper here and reached for
``AsyncSessionLocal``/``get_db`` directly (bypassing the
``backend.services._session`` seam entirely) would be exactly the kind of
regression the shared AST detector exists to catch — see
``backend/tests/fixtures/no_own_session.py``'s own docstring.
"""

from __future__ import annotations

from pathlib import Path

import backend
from backend.tests.fixtures.no_own_session import session_opening_violations

_MODULE_PATH = Path(backend.__file__).resolve().parent / "services" / "_dev_seed.py"

GUARDED_MODULE_NAMES = (_MODULE_PATH.name,)


def test_module_never_imports_or_calls_a_session_opening_primitive():
    """Runs the shared AST detector directly against ``_dev_seed.py`` —
    see this file's own module docstring for why there is no behavioural
    leg alongside it."""
    found = session_opening_violations(_MODULE_PATH)
    assert not found, (
        f"backend/services/_dev_seed.py has {found} — this module must never "
        "open its own database session (see the module's own docstring and "
        "this test's module docstring)."
    )
