"""Every service write tool lands the admin on the page that shows its change.

Each tool's declared effect is resolved against a realistic result with the same
``_resolve_ui_effect`` the wrapper uses, so a wrong route, a wrong result key or a
missing effect turns one red. A tool that targets a tab of the service page returns
its own ``route`` (``service_route``), which the effect picks up.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.actions import NavigateTo
from backend.admin_agent.tools.navigation import SERVICE_TABS, service_route
from backend.admin_agent.tools.registry import get_admin_tool, list_admin_tools
from backend.admin_agent.tools.wrapper import _resolve_ui_effect

LIST = "/admin/tools/services"
SID = str(uuid4())
PAGE = f"{LIST}/{SID}"

# tool -> (result the handler returns, expected actions)
CASES = {
    "create_service": ({"id": SID}, [NavigateTo(route=PAGE)]),
    "update_service": ({"id": SID}, [NavigateTo(route=PAGE)]),
    "build_service": ({"route": f"{PAGE}?tab=status"}, [NavigateTo(route=f"{PAGE}?tab=status")]),
    "delete_service": ({"deleted": True, "service_id": SID}, [NavigateTo(route=LIST)]),
    "write_service_helper_file": (
        {"route": f"{PAGE}?tab=code"},
        [NavigateTo(route=f"{PAGE}?tab=code")],
    ),
    "delete_service_helper_file": (
        {"route": f"{PAGE}?tab=code"},
        [NavigateTo(route=f"{PAGE}?tab=code")],
    ),
    "enable_service": (
        {"route": f"{PAGE}?tab=settings"},
        [NavigateTo(route=f"{PAGE}?tab=settings")],
    ),
    "disable_service": (
        {"route": f"{PAGE}?tab=settings"},
        [NavigateTo(route=f"{PAGE}?tab=settings")],
    ),
    "publish_service_version": (
        {"route": f"{PAGE}?tab=versions"},
        [NavigateTo(route=f"{PAGE}?tab=versions")],
    ),
    "rollback_service_version": (
        {"route": f"{PAGE}?tab=versions"},
        [NavigateTo(route=f"{PAGE}?tab=versions")],
    ),
    "retry_service_extraction": (
        {"route": f"{PAGE}?tab=status"},
        [NavigateTo(route=f"{PAGE}?tab=status")],
    ),
    "clear_service_secret": (
        {"route": f"{PAGE}?tab=secrets"},
        [NavigateTo(route=f"{PAGE}?tab=secrets")],
    ),
    "set_service_tool_setting": (
        {"route": f"{PAGE}?tab=tools"},
        [NavigateTo(route=f"{PAGE}?tab=tools")],
    ),
    "try_service_tool": ({"route": f"{PAGE}?tab=try"}, [NavigateTo(route=f"{PAGE}?tab=try")]),
    "stop_service_container": (
        {"route": f"{PAGE}?tab=status"},
        [NavigateTo(route=f"{PAGE}?tab=status")],
    ),
    "set_service_secret": (
        {"route": f"{PAGE}?tab=secrets"},
        [NavigateTo(route=f"{PAGE}?tab=secrets")],
    ),
    "set_my_service_credential": (
        {"route": f"{PAGE}?tab=try"},
        [NavigateTo(route=f"{PAGE}?tab=try")],
    ),
    "delete_service_storage": (
        {"route": f"{PAGE}?tab=settings"},
        [NavigateTo(route=f"{PAGE}?tab=settings")],
    ),
    "end_service_session": (
        {"route": f"{PAGE}?tab=status"},
        [NavigateTo(route=f"{PAGE}?tab=status")],
    ),
    "restart_service_daemons": (
        {"route": f"{PAGE}?tab=status"},
        [NavigateTo(route=f"{PAGE}?tab=status")],
    ),
    "update_service_from_definition": (
        {"route": f"{PAGE}?tab=versions"},
        [NavigateTo(route=f"{PAGE}?tab=versions")],
    ),
    "apply_service_definition_settings": (
        {"route": f"{PAGE}?tab=settings"},
        [NavigateTo(route=f"{PAGE}?tab=settings")],
    ),
    "read_service_tools_as_me": (
        {"route": f"{PAGE}?tab=tools"},
        [NavigateTo(route=f"{PAGE}?tab=tools")],
    ),
}


@pytest.mark.parametrize("tool_name", sorted(CASES))
def test_service_write_tool_navigates_to_the_page_showing_its_change(tool_name):
    result, expected = CASES[tool_name]
    tool = get_admin_tool(tool_name)
    assert tool.on_success_ui is not None, f"{tool_name} declares no on_success_ui"
    assert _resolve_ui_effect(tool.on_success_ui, result) == expected


def test_every_mutating_service_tool_is_covered():
    service_tools = {
        t.name
        for t in list_admin_tools()
        if t.mutating and ("service" in t.name) and "environment" not in t.name
    }
    assert service_tools == set(CASES)


def test_service_route_names_the_page_and_a_known_tab_only():
    assert service_route(SID) == PAGE
    for tab in SERVICE_TABS:
        assert service_route(SID, tab) == f"{PAGE}?tab={tab}"
    with pytest.raises(ValueError):
        service_route(SID, "nope")
