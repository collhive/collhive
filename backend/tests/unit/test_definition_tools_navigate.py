"""Every mutating definition and definition-source tool lands the admin on the page that shows its
change, resolved with the wrapper's own ``_resolve_ui_effect`` against a
realistic result; a read tool never navigates."""

from __future__ import annotations

from uuid import uuid4

import pytest

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.actions import NavigateTo
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import _resolve_ui_effect
from backend.tests.unit.test_assistant_service_parity import MAPPED

SID = str(uuid4())
RUNNERS_TAB = "/admin/system?tab=sandbox-runners"
SOURCES_TAB = "/admin/system?tab=definition-sources"
CASES = {
    "use_catalog_definition": (
        {"kind": "service", "server_id": SID, "route": f"/admin/tools/services/{SID}"},
        f"/admin/tools/services/{SID}",
    ),
    "import_definition_file": (
        {"kind": "workspace", "server_id": SID, "route": f"/admin/tools/environments/{SID}"},
        f"/admin/tools/environments/{SID}",
    ),
    "update_service_from_definition": (
        {"route": f"/admin/tools/services/{SID}?tab=versions"},
        f"/admin/tools/services/{SID}?tab=versions",
    ),
    "apply_service_definition_settings": (
        {"route": f"/admin/tools/services/{SID}?tab=settings"},
        f"/admin/tools/services/{SID}?tab=settings",
    ),
    "update_workspace_from_definition": (
        {"route": f"/admin/tools/environments/{SID}"},
        f"/admin/tools/environments/{SID}",
    ),
    **{
        name: ({"route": "/admin/system"}, SOURCES_TAB)
        for name in (
            "create_definition_source",
            "update_definition_source",
            "delete_definition_source",
            "set_definition_source_token",
            "clear_definition_source_token",
            "refresh_definition_source",
        )
    },
    **{
        name: ({"route": "/admin/system"}, RUNNERS_TAB)
        for name in (
            "create_sandbox_runner",
            "update_sandbox_runner",
            "delete_sandbox_runner",
            "set_sandbox_runner_token",
            "clear_sandbox_runner_token",
            "set_default_sandbox_runner",
        )
    },
}


@pytest.mark.parametrize("tool_name", sorted(CASES))
def test_the_tool_lands_the_admin_on_the_page_showing_its_change(tool_name):
    result, route = CASES[tool_name]
    tool = get_admin_tool(tool_name)
    assert tool is not None and tool.mutating and tool.on_success_ui is not None
    assert _resolve_ui_effect(tool.on_success_ui, result) == [NavigateTo(route=route)]


def test_every_mutating_definition_tool_is_covered_and_no_read_tool_navigates():
    definition_tools = {
        name
        for (_method, path), (name, mutating) in MAPPED.items()
        if mutating and ("definition" in path or "update" in path)
    }
    assert definition_tools <= set(CASES) | {"update_service_from_definition"}
    for (_m, _p), (name, mutating) in MAPPED.items():
        if not mutating:
            assert get_admin_tool(name).on_success_ui is None, f"{name} is a read: no navigation"
