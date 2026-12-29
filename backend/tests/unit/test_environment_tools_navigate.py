"""Every environment write tool lands the admin on the page that shows its change.

The tools used to declare no ``on_success_ui`` at all, so a successful create /
update / delete left the open page showing the old state until a manual refresh.
These tests resolve each tool's declared effect against a realistic result with
the same ``_resolve_ui_effect`` the wrapper uses, so a wrong route, a wrong
result key or a missing effect turns one red.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.actions import FocusElement, NavigateTo
from backend.admin_agent.tools.registry import get_admin_tool, list_admin_tools
from backend.admin_agent.tools.wrapper import _resolve_ui_effect

LIST = "/admin/tools/environments"
ENV_ID = str(uuid4())
SESSION_ID = str(uuid4())

# tool -> (result the handler returns, expected actions)
CASES = {
    "create_environment": (
        {"id": ENV_ID},
        [NavigateTo(route=LIST), FocusElement(selector=f'[data-agent-id="{ENV_ID}"]')],
    ),
    "update_environment": ({"id": ENV_ID}, [NavigateTo(route=f"{LIST}/{ENV_ID}")]),
    "build_environment": ({"environment_id": ENV_ID}, [NavigateTo(route=f"{LIST}/{ENV_ID}")]),
    "test_environment": ({"environment_id": ENV_ID}, [NavigateTo(route=f"{LIST}/{ENV_ID}")]),
    "delete_environment": (
        {"deleted": True, "environment_id": ENV_ID},
        [NavigateTo(route=LIST)],
    ),
    "delete_environment_helper": (
        {"deleted": True, "helper_id": str(uuid4()), "environment_id": ENV_ID},
        [NavigateTo(route=f"{LIST}/{ENV_ID}")],
    ),
    "write_environment_helper_file": (
        {"route": f"{LIST}/{ENV_ID}"},
        [NavigateTo(route=f"{LIST}/{ENV_ID}")],
    ),
    "delete_environment_helper_file": (
        {"route": f"{LIST}/{ENV_ID}"},
        [NavigateTo(route=f"{LIST}/{ENV_ID}")],
    ),
    "update_environment_daemons": ({"id": ENV_ID}, [NavigateTo(route=f"{LIST}/{ENV_ID}")]),
    "restart_environment_session_daemons": (
        {"id": SESSION_ID},
        [NavigateTo(route=f"{LIST}/sandboxes/{SESSION_ID}")],
    ),
    "stop_environment_session": (
        {"id": SESSION_ID, "environment_id": ENV_ID},
        [NavigateTo(route=f"{LIST}/sandboxes/{SESSION_ID}")],
    ),
}


@pytest.mark.parametrize("tool_name", sorted(CASES))
def test_environment_write_tool_navigates_to_the_page_showing_its_change(tool_name):
    result, expected = CASES[tool_name]
    tool = get_admin_tool(tool_name)
    assert tool.on_success_ui is not None, f"{tool_name} declares no on_success_ui"
    assert _resolve_ui_effect(tool.on_success_ui, result) == expected


def test_every_mutating_environment_tool_is_covered():
    env_tools = {t.name for t in list_admin_tools() if t.mutating and "environment" in t.name}
    assert env_tools == set(CASES)
