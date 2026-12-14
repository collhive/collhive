"""Shared AST detector for the "no own session" structural guards.

A handful of ``backend/services/_*.py`` modules deliberately DIVERGE from the
normal service shape: instead of opening their own session (``async
with backend.services._session.session() as db: ...``), every function in
them takes the CALLER's already-open ``db`` and never owns a session — see
each guarded module's own docstring for its domain-specific reason (a
one-connection-per-request contract, a session-level advisory lock that must
stay on one connection across several commits, a chat turn's failed-turn
rollback-then-persist path, the per-call RBAC/autonomy chokepoint,
etc.). That invariant used to be enforced by prose only — someone "cleaning
up" one of these modules by switching a function to the normal service shape
(``async with session() as db: ...``), or reaching for
``AsyncSessionLocal()`` / ``async_sessionmaker(...)`` / ``AsyncSession(engine)``
directly, would still pass every existing test: the function still returns
the right VALUE, it's just computed on the wrong CONNECTION. Nothing about
that class of bug shows up as a wrong answer — it shows up as a doubled pool
checkout, a lock silently not held, or a rollback that doesn't cover what it
should. This detector makes it a loud, immediate failure instead.

Consolidated here from six near-identical copies that had
accumulated one per slice — see ``backend/tests/unit/test_no_own_session_detector.py``
for the self-test battery proving this detector actually catches each
violation form, and each ``test_*_no_own_session.py`` file for how a
specific domain's guarded module list uses it.

Detection has TWO independent legs, because either alone has a blind spot,
proven by injection:

  1. **Call-name matching** — a bare ``session(``/``get_db(``/etc. call, or
     an attribute call like ``x.session(``. Misses an ALIASED import: ``from
     backend.services._session import session as _seam_session`` then
     ``_seam_session()`` — the call's name is ``_seam_session``, which
     matches nothing, no matter how many names are added to the forbidden
     set (the alias is arbitrary). This is exactly the idiom
     ``backend/auth/session.py`` legitimately uses one file away — it is not
     a hypothetical.
  2. **Import matching** — flags the ``ImportFrom`` node itself by its
     ORIGINAL (pre-``as``) name, regardless of what local name it is bound
     to. This is what catches the aliased case above, and also means the
     mere act of importing ``get_db``/``session`` into one of these helper
     modules is flagged even before it is ever called — there is no
     legitimate reason for a db-taking helper to import either.

An AST-based check (matching ``scripts/check-db-access.py``'s technique) so a
match inside a comment or docstring can't fool it — only a real call/import
expression counts.
"""

from __future__ import annotations

import ast
from pathlib import Path

# The ways a guarded module could accidentally open its own connection:
#   session(...)            — the backend.services._session seam
#   get_db(...)              — the FastAPI dependency / raw generator
#   AsyncSessionLocal(...)  — the raw production sessionmaker
#   async_sessionmaker(...) — hand-rolling a fresh one (as tests do)
# Matched on the CALLED NAME only (bare `session(` or `x.session(` /
# `foo.AsyncSessionLocal(` etc.) — deliberately over-inclusive rather than
# trying to resolve exactly what's imported, since a false positive here is
# a one-line annoyance and a false negative is the whole point of this check.
# Does NOT catch an aliased import-then-call (`... import session as
# _seam_session`) — that is covered by FORBIDDEN_IMPORTS below instead.
FORBIDDEN_CALL_NAMES = frozenset({"session", "get_db", "AsyncSessionLocal", "async_sessionmaker"})

# (module, original-imported-name) pairs that must never be imported into one
# of these guarded modules, regardless of local alias (`as ...`). Matching on
# the pre-`as` name is what makes this immune to aliasing — `import session
# as _seam_session` still names "session" as the thing imported FROM
# "backend.services._session", so it is caught here even though no call
# anywhere in the file is spelled "session(...)".
FORBIDDEN_IMPORTS = frozenset(
    {
        ("backend.services._session", "session"),
        ("backend.db.session", "get_db"),
        ("backend.db.session", "AsyncSessionLocal"),
        # get_default_session_factory is a real public seam function (added in
        # for manual_run's detached background task) that deliberately
        # returns the REAL AsyncSessionLocal, ignoring any test override — a
        # helper reaching for it would both open a fresh connection AND escape
        # the test transaction.
        ("backend.services._session", "get_default_session_factory"),
        # AsyncSession(engine) is a plausible hand-roll of a fresh session
        # bypassing the seam entirely.
        ("backend.db.session", "engine"),
    }
)


def _called_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def session_opening_violations(path: Path) -> list[tuple[int, str]]:
    """Return every (lineno, description) where ``path`` opens its own session.

    Parses ``path`` as Python and walks the AST looking for the two forbidden
    forms above. Empty means clean.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _called_name(node)
            if name in FORBIDDEN_CALL_NAMES:
                found.append((node.lineno, f"call to {name}"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if (node.module, alias.name) in FORBIDDEN_IMPORTS:
                    shown = (
                        alias.name if alias.asname is None else f"{alias.name} as {alias.asname}"
                    )
                    found.append((node.lineno, f"import {shown} from {node.module}"))
    return found
