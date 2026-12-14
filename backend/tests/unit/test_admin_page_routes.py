"""``ADMIN_PAGE_ROUTES`` must point at real Next.js routes.

The existing admin-control-tool tests (e.g. ``test_skills_admin_tools.py``)
assert each mutating tool's ``on_success_ui`` payload matches
``ADMIN_PAGE_ROUTES`` — that only proves the map and the tools that read it
agree with EACH OTHER. It proves nothing about whether the route the map
names actually exists. Renaming a route every affected tool references
may happen to keep the two in step, but *moving* ``/admin/skills`` is a
risk: if the move and the map disagree, the assistant silently navigates
to a dead path — nothing in the
existing suite would catch it, because none of it cross-checks these strings
against the real Next route tree.

This test closes that gap directly: it walks ``apps/admin/app/admin`` for real
``page.tsx`` files and asserts every ``ADMIN_PAGE_ROUTES`` value corresponds
to one. Proven to bite by mutation while writing it: pointing a map entry at
a nonexistent path turns this test red; reverting turns it green again.
"""

from __future__ import annotations

from pathlib import Path

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES

# backend/tests/unit/test_admin_page_routes.py -> repo root is 3 parents up.
# Deliberately resolved relative to THIS file, not the invoking directory or
# any git-derived root, so the test always scans the checkout it ships with.
# `scripts/check-db-access.py` shipped the failure mode this guards against
#: it derived its root from `Path(__file__).parent.parent`,
# so running one checkout's copy from inside a git worktree silently scanned
# a DIFFERENT tree than the one under review — certifying a slice green
# against code it never touched. Fixed there by resolving the root from the
# invoking directory instead (`git rev-parse --show-toplevel`). Here there is
# no such divorce to fix: this file and the `apps/` tree it inspects are
# always in the same checkout by construction, so `__file__`-relative is the
# correct choice, not the same mistake repeated.
REPO_ROOT = Path(__file__).resolve().parents[3]
ADMIN_APP_DIR = REPO_ROOT / "apps" / "admin" / "app" / "admin"


def _real_admin_routes() -> set[str]:
    """Every real route under /admin, derived from `page.tsx` files on disk."""
    assert ADMIN_APP_DIR.is_dir(), f"expected an admin app directory at {ADMIN_APP_DIR}"
    routes: set[str] = set()
    for page in ADMIN_APP_DIR.rglob("page.tsx"):
        rel_dir = page.relative_to(ADMIN_APP_DIR).parent
        segments = [] if str(rel_dir) == "." else list(rel_dir.parts)
        routes.add("/".join(["/admin", *segments]))
    return routes


def test_every_admin_page_route_maps_to_a_real_nextjs_route():
    real_routes = _real_admin_routes()
    # Guards against a silently-empty scan (wrong root, moved tree, etc.)
    # passing this test for the wrong reason.
    assert real_routes, f"found no page.tsx files under {ADMIN_APP_DIR} — the scan is broken"

    for page, route in ADMIN_PAGE_ROUTES.items():
        assert route in real_routes, (
            f"AdminPage.{page.name} maps to {route!r} in ADMIN_PAGE_ROUTES, but "
            f"no page.tsx exists for that route under {ADMIN_APP_DIR} — the admin "
            f"assistant's `navigate` tool would send an admin to a dead page. "
            f"Real admin routes found on disk: {sorted(real_routes)}"
        )
