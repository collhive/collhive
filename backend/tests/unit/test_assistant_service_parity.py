"""The Admin Assistant can do everything the admin UI can do for services, definitions
and definition sources: a structural guard.

Every route of the three routers (``backend/api/admin/tool_services.py``,
``definitions.py``, ``definition_sources.py``) must map to a registered Assistant tool, or
sit in ``EXCEPTIONS`` with a reason. A route added later with no tool turns this red, as
does a mapping whose route is gone, a tool that is not registered, and a tool whose gate
(``mutating``) differs from what the route does.
"""

from __future__ import annotations

import dataclasses
import uuid
from unittest.mock import patch

import pytest
from fastapi.routing import APIRoute

import backend.admin_agent.tools as admin_tools  # noqa: F401  (registers every tool)
from backend.admin_agent.tools.registry import get_admin_tool
from backend.admin_agent.tools.wrapper import AdminToolAuditCtx, run_admin_tool
from backend.api.admin import definition_sources, definitions, sandbox_runners, tool_services

S = "/api/admin/tools/services"
D = "/api/admin/tools"
SRC = "/api/admin/system/definition-sources"
RUN = "/api/admin/system/sandbox-runners"

#: (method, path) -> (tool, mutating). A POST that writes nothing is listed in
#: ``READ_ONLY_POSTS``; every other non-GET route must map to a mutating tool.
MAPPED: dict[tuple[str, str], tuple[str, bool]] = {
    # services
    ("GET", S): ("list_services", False),
    ("GET", f"{S}/containers"): ("list_service_containers", False),
    ("POST", f"{S}/containers/{{container_id}}/stop"): ("stop_service_container", True),
    ("GET", f"{S}/{{service_id}}/sessions"): ("list_service_sessions", False),
    ("DELETE", f"{S}/{{service_id}}/sessions/{{session_id}}"): ("end_service_session", True),
    ("GET", f"{S}/{{service_id}}/daemons"): ("get_service_daemons", False),
    ("POST", f"{S}/{{service_id}}/daemons/restart"): ("restart_service_daemons", True),
    ("POST", S): ("create_service", True),
    ("GET", f"{S}/{{service_id}}"): ("get_service", False),
    ("PATCH", f"{S}/{{service_id}}"): ("update_service", True),
    ("DELETE", f"{S}/{{service_id}}"): ("delete_service", True),
    ("POST", f"{S}/{{service_id}}/build"): ("build_service", True),
    ("POST", f"{S}/{{service_id}}/storage/delete"): ("delete_service_storage", True),
    ("GET", f"{S}/{{service_id}}/revisions"): ("list_service_versions", False),
    ("GET", f"{S}/{{service_id}}/revisions/{{revision_id}}"): ("get_service_version", False),
    ("POST", f"{S}/{{service_id}}/revisions"): ("retry_service_extraction", True),
    ("GET", f"{S}/{{service_id}}/builds"): ("list_service_builds", False),
    ("GET", f"{S}/{{service_id}}/builds/{{build_id}}"): ("get_service_build", False),
    # publish and rollback are the same route; the Assistant has one tool for each direction
    ("POST", f"{S}/{{service_id}}/revisions/{{revision_id}}/publish"): (
        "publish_service_version",
        True,
    ),
    ("POST", f"{S}/{{service_id}}/try"): ("try_service_tool", True),
    ("GET", f"{S}/{{service_id}}/secrets"): ("list_service_secrets", False),
    ("PUT", f"{S}/{{service_id}}/secrets/{{name}}"): ("set_service_secret", True),
    ("DELETE", f"{S}/{{service_id}}/secrets/{{name}}"): ("clear_service_secret", True),
    ("GET", f"{S}/{{service_id}}/tool-settings"): ("list_service_tool_settings", False),
    ("PUT", f"{S}/{{service_id}}/tool-settings/{{tool_name}}"): ("set_service_tool_setting", True),
    ("POST", f"{S}/{{service_id}}/read-tools"): ("read_service_tools_as_me", True),
    ("GET", f"{S}/{{service_id}}/helper-files"): ("list_service_helper_files", False),
    ("POST", f"{S}/{{service_id}}/helper-files"): ("write_service_helper_file", True),
    ("GET", f"{S}/{{service_id}}/helper-files/{{path:path}}"): ("read_service_helper_file", False),
    ("PUT", f"{S}/{{service_id}}/helper-files/{{path:path}}"): ("write_service_helper_file", True),
    ("DELETE", f"{S}/{{service_id}}/helper-files/{{path:path}}"): (
        "delete_service_helper_file",
        True,
    ),
    # definitions
    ("GET", f"{D}/definitions/catalog"): ("list_definition_catalog", False),
    ("POST", f"{D}/definitions/catalog/preview"): ("preview_catalog_definition", False),
    ("POST", f"{D}/definitions/catalog/use"): ("use_catalog_definition", True),
    ("GET", f"{D}/services/{{service_id}}/update-preview"): ("preview_service_update", False),
    ("POST", f"{D}/services/{{service_id}}/update"): ("update_service_from_definition", True),
    ("POST", f"{D}/services/{{service_id}}/update/settings"): (
        "apply_service_definition_settings",
        True,
    ),
    ("GET", f"{D}/environments/{{environment_id}}/update-preview"): (
        "preview_workspace_update",
        False,
    ),
    ("POST", f"{D}/environments/{{environment_id}}/update"): (
        "update_workspace_from_definition",
        True,
    ),
    ("POST", f"{D}/definitions/preview"): ("preview_definition_file", False),
    ("POST", f"{D}/definitions/import"): ("import_definition_file", True),
    ("GET", f"{D}/environments/{{environment_id}}/export"): ("export_workspace_definition", False),
    ("GET", f"{D}/services/{{service_id}}/export"): ("export_service_definition", False),
    # definition sources
    ("GET", SRC): ("list_definition_sources", False),
    ("GET", f"{SRC}/{{source_id}}/definitions"): ("list_source_definitions", False),
    ("POST", SRC): ("create_definition_source", True),
    ("PATCH", f"{SRC}/{{source_id}}"): ("update_definition_source", True),
    ("DELETE", f"{SRC}/{{source_id}}"): ("delete_definition_source", True),
    ("PUT", f"{SRC}/{{source_id}}/token"): ("set_definition_source_token", True),
    ("DELETE", f"{SRC}/{{source_id}}/token"): ("clear_definition_source_token", True),
    ("POST", f"{SRC}/{{source_id}}/refresh"): ("refresh_definition_source", True),
    # Sandbox runners
    ("GET", RUN): ("list_sandbox_runners", False),
    ("POST", RUN): ("create_sandbox_runner", True),
    ("PATCH", f"{RUN}/{{runner_id}}"): ("update_sandbox_runner", True),
    ("DELETE", f"{RUN}/{{runner_id}}"): ("delete_sandbox_runner", True),
    ("PUT", f"{RUN}/{{runner_id}}/token"): ("set_sandbox_runner_token", True),
    ("DELETE", f"{RUN}/{{runner_id}}/token"): ("clear_sandbox_runner_token", True),
    # "Check now" stores a health reading, no setting: read-only like the other health reads
    ("POST", f"{RUN}/{{runner_id}}/check"): ("check_sandbox_runner", False),
    ("POST", f"{RUN}/{{runner_id}}/default"): ("set_default_sandbox_runner", True),
}

#: Routes with no Assistant tool, each with the reason. Empty on purpose: add one only with a
#: reason a reviewer accepts.
EXCEPTIONS: dict[tuple[str, str], str] = {
    ("POST", f"{S}/{{service_id}}/try/live"): (
        "mints a handle the browser uses to open a live view stream while Try it runs; the "
        "Assistant cannot watch a stream, and its own Try it tool has no view to attach"
    ),
}

#: POST routes that write nothing (a preview): their tool is read-only.
READ_ONLY_POSTS = {
    ("POST", f"{D}/definitions/catalog/preview"),
    ("POST", f"{D}/definitions/preview"),
    ("POST", f"{RUN}/{{runner_id}}/check"),
}


def _routes() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for router in (
        tool_services.router,
        definitions.router,
        definition_sources.router,
        sandbox_runners.router,
    ):
        for route in router.routes:
            assert isinstance(route, APIRoute)
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                found.append((method, route.path))
    return found


def test_the_three_routers_are_enumerated():
    # A guard that enumerated nothing would pass for ever.
    assert len(_routes()) >= 40


@pytest.mark.parametrize("method_path", _routes(), ids=lambda mp: f"{mp[0]} {mp[1]}")
def test_every_route_has_an_assistant_tool_or_a_reasoned_exception(method_path):
    if method_path in EXCEPTIONS:
        assert EXCEPTIONS[method_path].strip(), f"{method_path}: an exception needs a reason"
        return
    assert method_path in MAPPED, (
        f"{method_path[0]} {method_path[1]} has no Admin Assistant tool: add one "
        "(backend/admin_agent/tools/) and map it here, or list the route in EXCEPTIONS with a "
        "reason"
    )


@pytest.mark.parametrize("method_path", sorted(MAPPED), ids=lambda mp: f"{mp[0]} {mp[1]}")
def test_every_mapped_tool_exists_with_the_gate_its_route_needs(method_path):
    name, mutating = MAPPED[method_path]
    tool = get_admin_tool(name)
    assert tool is not None, f"{name} is not a registered Admin Assistant tool"
    assert tool.mutating is mutating, f"{name}: mutating should be {mutating}"
    if method_path[0] == "GET" or method_path in READ_ONLY_POSTS:
        assert mutating is False
    else:
        assert mutating is True, f"{method_path} writes: its tool must ask first"
    assert tool.description
    if mutating:
        assert "MUTATING" in tool.description, f"{name}: the description must say it asks first"


def test_no_mapping_or_exception_names_a_route_that_is_gone():
    routes = set(_routes())
    assert set(MAPPED) <= routes, sorted(set(MAPPED) - routes)
    assert set(EXCEPTIONS) <= routes, sorted(set(EXCEPTIONS) - routes)
    assert not set(MAPPED) & set(EXCEPTIONS)


MUTATING_TOOLS = sorted({name for name, mutating in MAPPED.values() if mutating})


@pytest.mark.asyncio
@pytest.mark.parametrize("name", MUTATING_TOOLS)
async def test_a_missing_confirm_or_a_decline_never_runs_the_handler_of_a_mutating_tool(name):
    """The gate comes first, for every mutating tool of the three routers: with no way to ask,
    the call is blocked; with a decline (or a timeout, which is a decline) it is declined; the
    handler is never reached either way."""
    ran: list[str] = []

    async def handler(args, *, actor):
        ran.append(name)
        return {}

    tool = dataclasses.replace(get_admin_tool(name), handler=handler)
    asked: list[str] = []

    async def decline(t, a) -> bool:
        asked.append(t.name)
        return False

    with patch("backend.admin_agent.tools.wrapper.write_trace_event"):
        ctx = AdminToolAuditCtx(audit_event_id=uuid.uuid4())
        blocked = await run_admin_tool(tool, {}, actor=None, audit_ctx=ctx)  # type: ignore[arg-type]
        declined = await run_admin_tool(
            tool,
            {},
            actor=None,
            audit_ctx=ctx,
            confirm_cb=decline,  # type: ignore[arg-type]
        )
    assert blocked.status == "confirm_required"
    assert declined.status == "declined" and asked == [name]
    assert ran == [] and ctx.mutating_executed is False
