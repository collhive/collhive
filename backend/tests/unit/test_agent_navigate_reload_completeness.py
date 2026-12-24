"""Every assistant navigate destination must reload on a same-route navigate.

`router.push(route)` to the route you're ALREADY on is a no-op
in the App Router, so a client page's mount-effect fetch never re-runs when
the admin assistant creates/updates something and then `navigate_to`s
there — the new row (or changed config) doesn't appear without a manual
refresh. Every admin-control tool whose ``on_success_ui`` navigates
somewhere must land on a page that subscribes to the fix (the shared
``useAgentNavigateReload`` hook, ``apps/admin/hooks/useAgentNavigateReload.ts``)
so the reload actually happens.

This test enumerates the navigate destinations DYNAMICALLY, from the live
admin-tool registry (``backend.admin_agent.tools.registry.list_admin_tools``)
— not from a hardcoded list of tool names — so a *new* ``*_write.py`` tool
that starts navigating somewhere is caught automatically, not just the five
tools known at the time this test was written. Each destination route is
then resolved to its frontend page file via ``ROUTE_TO_PAGE_FILE`` (a
maintained map, mirroring ``test_admin_page_routes.py``'s route<->file
cross-check) and that file is asserted to reference the hook.

Proven to bite by mutation while writing it: removing the hook reference
from one of the wired page files turns this test red for exactly that
route; reverting turns it green again. Adding a new *_write.py tool that
navigates to a route missing from ``ROUTE_TO_PAGE_FILE`` also turns it red
(with a message telling you to add the mapping), rather than silently
passing on an unrecognised destination.
"""

from __future__ import annotations

from pathlib import Path

# Importing the package (not just `navigation`) runs every `*_write.py`
# module's `@admin_tool` decorators, which is what populates the registry —
# mirrors how `backend/admin_agent/agent.py` pulls the tool set together.
import backend.admin_agent.tools as admin_tools  # noqa: F401
from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES
from backend.admin_agent.tools.registry import Ref, list_admin_tools

# backend/tests/unit/test_agent_navigate_reload_completeness.py -> repo root
# is 3 parents up. Deliberately resolved relative to THIS file — see
# test_admin_page_routes.py's identical comment for why
# (`scripts/check-db-access.py` once resolved its root from `__file__` in a
# way divorced from "the tree actually under test" via `Path(__file__).parent.parent`,
# which is a live way to certify a slice green against a tree it never
# touched when run from a worktree; fixed there via `git rev-parse
# --show-toplevel`. No such divorce applies here.)
REPO_ROOT = Path(__file__).resolve().parents[3]

HOOK_NAME = "useAgentNavigateReload"

# Every admin route a `*_write.py` tool's `on_success_ui` can navigate to,
# mapped to the frontend file that owns that route's data-loading and is
# expected to call the shared reload hook. Update this alongside adding a
# new write-tool navigate target or moving a page.
ROUTE_TO_PAGE_FILE: dict[str, str] = {
    "/admin/automations/blocks": "apps/admin/app/admin/automations/blocks/AutomationsPageInner.tsx",
    "/admin/providers": "apps/admin/app/admin/providers/page.tsx",
    "/admin/tools/mcp-servers": "apps/admin/app/admin/tools/mcp-servers/McpServersPageInner.tsx",
    # The Built-in tab's data loading lives in BuiltinToolsPageInner.tsx.
    "/admin/tools/built-in": "apps/admin/app/admin/tools/built-in/BuiltinToolsPageInner.tsx",
    # page.tsx became a thin <Suspense> wrapper (reading
    # ?role=<id> via useSearchParams() needs one — confirmed the hard way,
    # a real `next build` failure without it: "useSearchParams() should be
    # wrapped in a suspense boundary"); the real data loading + this hook
    # moved to AccessPageInner.tsx, mirroring the /admin/users and
    # /admin/personas entries below, which already point at their own
    # *PageInner.tsx for the identical page.tsx-is-a-thin-wrapper reason.
    "/admin/access": "apps/admin/app/admin/access/AccessPageInner.tsx",
    "/admin/automations/skills": "apps/admin/app/admin/automations/skills/SkillsPageInner.tsx",
    "/admin/system": "apps/admin/app/admin/system/SystemPageInner.tsx",
    "/admin/branding": "apps/admin/app/admin/branding/page.tsx",
    # Personas.
    "/admin/personas": "apps/admin/app/admin/personas/PersonasPageInner.tsx",
    # The composer itself is a separate,
    # the frontend; this page is still the empty state, wired to the
    # hook with a no-op reload purely to satisfy this completeness contract
    # ahead of the composer's real data loading (see the page's own comment).
    "/admin/automations/workflows": "apps/admin/app/admin/automations/workflows/page.tsx",
    # Users.
    "/admin/users": "apps/admin/app/admin/users/UsersPageInner.tsx",
    # Security profiles.
    "/admin/security-profiles": (
        "apps/admin/app/admin/security-profiles/SecurityProfilesPageInner.tsx"
    ),
    # Groups: the list, and one group's editor (``?group=<id>``) on the same page.
    "/admin/groups": "apps/admin/app/admin/groups/GroupsPageInner.tsx",
    "/admin/groups?group={}": "apps/admin/app/admin/groups/GroupsPageInner.tsx",
    # Providers → Chains.
    "/admin/providers/chains": "apps/admin/app/admin/providers/chains/ChainsPageInner.tsx",
    # Admin → Models (the system model settings).
    # page.tsx is a thin <Suspense> wrapper (the selected tab is
    # read with useSearchParams); the data loading + this hook live in
    # ModelsPageInner.tsx. The assistant navigates here with `?tab=<setting>`;
    # the hook matches the route's pathname part.
    "/admin/models": "apps/admin/app/admin/models/ModelsPageInner.tsx",
    # The Activity page.
    "/admin/activity": "apps/admin/app/admin/activity/ActivityPageInner.tsx",
    # The Environments list, an environment's edit page and a
    # sandbox's View page (the last two are templated: ``{}`` is the record id).
    "/admin/tools/environments": (
        "apps/admin/app/admin/tools/environments/EnvironmentsPageInner.tsx"
    ),
    "/admin/tools/environments/{}": (
        "apps/admin/app/admin/tools/environments/[id]/EnvironmentEditPageInner.tsx"
    ),
    "/admin/tools/environments/sandboxes/{}": (
        "apps/admin/app/admin/tools/environments/sandboxes/[sessionId]/SandboxViewPageInner.tsx"
    ),
    # The Services list and a service's page (``{}`` is
    # the service id; its tabs are ``?tab=`` on the same route).
    "/admin/tools/services": "apps/admin/app/admin/tools/services/ServicesPageInner.tsx",
    "/admin/tools/services/{}": (
        "apps/admin/app/admin/tools/services/[id]/ServiceEditPageInner.tsx"
    ),
}


def _navigate_destinations() -> set[str]:
    """Every literal route string a registered admin tool's `on_success_ui`
    navigates to. Write tools navigate via ``ADMIN_PAGE_ROUTES[AdminPage.X]``,
    which resolves to a plain string at decoration time — no `AdminPage`
    reverse-lookup needed for those, just the routes.

    The view-plane ``navigate`` tool itself (`navigation.py`) is different:
    its ``on_success_ui.navigate`` is ``Ref("result.route")`` — resolved at
    RUNTIME from the tool's own result, not a literal string on the
    decorator — so the `isinstance(nav, str)` scan below skips it by
    construction. Without unioning in ``ADMIN_PAGE_ROUTES.values()``
    directly, `navigate`'s own destinations would never be enumerated at
    all, so a future page reachable ONLY via `navigate` (no write tool ever
    lands there) would silently slip past this test.
    Today that closed set happens to equal the write tools' set, which is
    exactly why the gap is easy to miss.
    """
    routes: set[str] = set(ADMIN_PAGE_ROUTES.values())
    for tool in list_admin_tools():
        if tool.on_success_ui is None:
            continue
        nav = tool.on_success_ui.navigate
        if isinstance(nav, str):
            # A tab is a query on the same route (``/admin/system?tab=...``): the page's hook
            # matches the pathname part.
            routes.add(nav.split("?", 1)[0])
        elif isinstance(nav, Ref) and nav.template is not None:
            # An id-bearing destination: keyed by its template.
            routes.add(nav.template)
    return routes


def test_every_write_tool_navigate_destination_reloads_on_same_route_navigate():
    destinations = _navigate_destinations()
    # Guards against a silently-empty scan (registry not populated, etc.)
    # passing this test for the wrong reason.
    assert destinations, "found no admin-tool navigate destinations — the registry scan is broken"

    for route in sorted(destinations):
        page_file = ROUTE_TO_PAGE_FILE.get(route)
        assert page_file is not None, (
            f"an admin-control tool navigates to {route!r} on success, but "
            f"ROUTE_TO_PAGE_FILE (test_agent_navigate_reload_completeness.py) "
            f"has no entry for it — add the frontend file that owns this "
            f"route's data loading and wire it to useAgentNavigateReload "
            f", then map it here."
        )

        full_path = REPO_ROOT / page_file
        assert full_path.is_file(), (
            f"ROUTE_TO_PAGE_FILE maps {route!r} to {page_file!r}, but no such "
            f"file exists at {full_path} — the mapping is stale."
        )

        content = full_path.read_text()
        assert HOOK_NAME in content, (
            f"{page_file!r} owns the {route!r} route, which an admin-control "
            f"tool navigates to on success, but the file doesn't reference "
            f"{HOOK_NAME!r} — a same-route navigate_to from the assistant "
            f"would leave this page's list/form stale."
        )
