"""View-plane-only ``navigate`` Admin Control tool.

Per the "two-plane tool model" design note: pure-UI actions are not a
separate mechanism from Admin Control tools — they're tools whose "execution"
touches only the view plane, never the shared service layer / DB. ``navigate``
is the first (and, today, only) member of that family.

The agent invokes ``navigate(page=...)`` like any other tool. Its handler does
no data-plane work; it maps a CLOSED page enum to a real admin route and hands
the route back in its result. ``run_admin_tool`` (``wrapper.py``) then resolves
this tool's ``on_success_ui=UiEffect(navigate=Ref("result.route"))`` into a
``NavigateTo`` AgentAction and appends it to the turn's view-effect
accumulator — the exact same declarative mechanism a future data-plane tool
(e.g. ``create_automation``) will use for "create -> navigate + focus".

The page enum is intentionally closed (a ``StrEnum``, not a free-text route
string) so the model can only navigate to pages we've declared exist — never
an arbitrary path.
"""

from __future__ import annotations

from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, model_validator

from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.db.constants import SystemModelSetting
from backend.services.actor import Actor


class AdminPage(StrEnum):
    """Closed set of admin panel pages the assistant may navigate to.

    Grows per-domain, in lockstep with that domain's tool rollout — mirrors
    how ``_build_context``'s static dump is being retired per-domain.
    """

    AUTOMATION_BLOCKS = "automation_blocks"
    SKILLS = "skills"
    PROVIDERS = "providers"
    SYSTEM = "system"
    BRANDING = "branding"
    MCP_SERVERS = "mcp_servers"
    PERSONAS = "personas"
    AUTOMATIONS = "automations"
    # The admin Users page.
    USERS = "users"
    # The admin Security profiles page.
    SECURITY_PROFILES = "security_profiles"
    # The admin Groups page.
    GROUPS = "groups"
    # Providers → Chains (a tab of the Providers page).
    MODEL_CHAINS = "model_chains"
    # Admin → Models: the four system model
    # settings (Supervisor, Admin Assistant, title generator, guard).
    MODELS = "models"
    # Tools -> Built-in (the code-defined tools).
    BUILTIN_TOOLS = "builtin_tools"
    # The Activity page (live connections, turns, calls).
    ACTIVITY = "activity"
    # Tools -> Environments (the execution environments list).
    ENVIRONMENTS = "environments"
    # Tools -> Services (the services list).
    SERVICES = "services"


# AdminPage -> the real admin route. The one place this mapping lives —
# NOT duplicated on the client, which stays a generic interpreter of
# `navigate_to` (see apps/admin/hooks/useAgentActions.ts: `router.push(route)`).
ADMIN_PAGE_ROUTES: dict[AdminPage, str] = {
    # The Automations section shell put
    # both Blocks and Skills under real tab routes — /admin/automations
    # itself is no longer a page (apps/admin/next.config.ts 308-redirects it
    # to the tab below, the section's default). A dedicated
    # backend/tests/unit/test_admin_page_routes.py gate cross-checks every
    # value here against a real page.tsx on disk, so getting either of
    # these wrong turns that test red, not just the assistant's navigation.
    AdminPage.AUTOMATION_BLOCKS: "/admin/automations/blocks",
    # Moved under the Automations section as a tab. The standalone
    # /admin/skills route redirects here (apps/admin/next.config.ts).
    AdminPage.SKILLS: "/admin/automations/skills",
    AdminPage.PROVIDERS: "/admin/providers",
    AdminPage.SYSTEM: "/admin/system",
    AdminPage.BRANDING: "/admin/branding",
    AdminPage.MCP_SERVERS: "/admin/tools/mcp-servers",
    # The admin Personas surface.
    AdminPage.PERSONAS: "/admin/personas",
    # The admin blueprint-authoring surface (the
    # third Automations-section tab, "Automations" in the nav; the page
    # still renders the empty state until the composer ships — see that
    # page.tsx's own docstring).
    AdminPage.AUTOMATIONS: "/admin/automations/workflows",
    AdminPage.USERS: "/admin/users",
    AdminPage.SECURITY_PROFILES: "/admin/security-profiles",
    AdminPage.GROUPS: "/admin/groups",
    AdminPage.MODEL_CHAINS: "/admin/providers/chains",
    AdminPage.MODELS: "/admin/models",
    AdminPage.BUILTIN_TOOLS: "/admin/tools/built-in",
    AdminPage.ACTIVITY: "/admin/activity",
    AdminPage.ENVIRONMENTS: "/admin/tools/environments",
    AdminPage.SERVICES: "/admin/tools/services",
}

# AdminPage -> the human-readable name shown in the UI the page actually
# resolves to — the sidebar nav (apps/admin/app/admin/_components/AdminShell.tsx's
# NAV_GROUPS — the client chrome split out of layout.tsx)
# for a standalone page, or the Automations section's own tab strip
# (apps/admin/app/admin/automations/layout.tsx's TABS) for AUTOMATION_BLOCKS
# and SKILLS, which are tabs, not sidebar entries.
# Deliberately NOT derived from the enum value
# (`args.page.value.replace("_", " ")`) — that trick breaks for
# AUTOMATION_BLOCKS, whose value is
# "automation_blocks" but whose tab reads "Blocks" (the tab labelled
# "Automations" is the third, placeholder tab, not reachable by this enum
# at all yet). The `navigate` tool's own description names no pages, so
# this acknowledgement string is the model's only cue for which page names
# exist — worth getting right for a weak model.
ADMIN_PAGE_LABELS: dict[AdminPage, str] = {
    AdminPage.AUTOMATION_BLOCKS: "Blocks",
    AdminPage.SKILLS: "Skills",
    AdminPage.PROVIDERS: "Providers",
    AdminPage.SYSTEM: "System",
    AdminPage.BRANDING: "Branding",
    AdminPage.MCP_SERVERS: "Tools (MCP servers tab)",
    AdminPage.PERSONAS: "Personas",
    AdminPage.AUTOMATIONS: "Automations",
    AdminPage.USERS: "Users",
    AdminPage.SECURITY_PROFILES: "Security profiles",
    AdminPage.GROUPS: "Groups",
    AdminPage.MODEL_CHAINS: "Chains",
    AdminPage.MODELS: "Models",
    AdminPage.BUILTIN_TOOLS: "Tools (Built-in tab)",
    AdminPage.ACTIVITY: "Activity",
    AdminPage.ENVIRONMENTS: "Tools (Environments tab)",
    AdminPage.SERVICES: "Tools (Services tab)",
}


#: The Groups page opens one group's editor from ``?group=<id>``.
GROUP_QUERY = "group"
#: Route template of one group's editor, for a ``Ref`` filled with the group's id.
GROUP_ROUTE_TEMPLATE = f"{ADMIN_PAGE_ROUTES[AdminPage.GROUPS]}?{GROUP_QUERY}={{}}"


def group_route(group_id: object) -> str:
    """The Groups page with *group_id*'s editor open."""
    return GROUP_ROUTE_TEMPLATE.format(group_id)


#: Admin → Models has one tab per system model setting, the
#: selected one in the URL (``?tab=<SystemModelSetting value>``), so a
#: navigation lands on the tab of the setting that changed.
MODELS_TAB_QUERY = "tab"


def models_route(setting: SystemModelSetting | str | None = None) -> str:
    """The Models page route, on *setting*'s tab when one is named."""
    base = ADMIN_PAGE_ROUTES[AdminPage.MODELS]
    return base if setting is None else f"{base}?{MODELS_TAB_QUERY}={SystemModelSetting(setting)}"


#: The service page (``/admin/tools/services/{id}``) has one tab per concern,
#: the selected one in the URL (``?tab=<name>``).
SERVICE_TABS = (
    "code",
    "packages",
    "network",
    "auth",
    "settings",
    "tools",
    "secrets",
    "versions",
    "try",
    "status",
)
SERVICE_TAB_QUERY = "tab"


def service_route(service_id: object, tab: str | None = None) -> str:
    """The route of one service's page, on *tab* when one is named."""
    base = f"{ADMIN_PAGE_ROUTES[AdminPage.SERVICES]}/{service_id}"
    if tab is None:
        return base
    if tab not in SERVICE_TABS:
        raise ValueError(f"unknown service tab {tab!r}")
    return f"{base}?{SERVICE_TAB_QUERY}={tab}"


class NavigateInput(BaseModel):
    page: AdminPage
    # Only for the Groups page: open that group's editor (ids from list_groups).
    group_id: UUID | None = None

    @model_validator(mode="after")
    def _group_id_only_on_groups(self) -> NavigateInput:
        if self.group_id is not None and self.page is not AdminPage.GROUPS:
            raise ValueError("group_id is only for the groups page")
        return self


@admin_tool(
    name="navigate",
    mutating=False,
    input_model=NavigateInput,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "Navigate the admin panel UI to a known page. View-plane only — reads "
        "or changes no data. Use this when the admin asks to open/show a page, "
        "e.g. 'open the automation blocks page' or 'show me the automations "
        "library'. For the groups page, group_id (from list_groups) opens that group."
    ),
)
async def navigate(args: NavigateInput, *, actor: Actor) -> dict[str, str]:
    route = ADMIN_PAGE_ROUTES[args.page]
    if args.group_id is not None:
        route = group_route(args.group_id)
    page_label = ADMIN_PAGE_LABELS[args.page]
    return {"acknowledged": f"Navigating to the {page_label} page.", "route": route}
