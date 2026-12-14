"""Read-only Admin Control tools over the API Wrappers domain.

Mirrors ``backend/admin_agent/tools/mcp_servers.py`` / ``skills.py`` — this
domain's read tools. Both call the shared service layer
(``backend/services/api_wrappers.py``) — never reimplement admin logic —
and are ``mutating=False``, so the confirm-gate in
``wrapper.run_admin_tool`` is a no-op for them in practice.

Deliberately **read-only, list/get only**: the wrapper *builder*
(create/update/delete, the operations editor, AI discovery, per-op testing)
is a rich UI flow and is NOT exposed as a tool here — the assistant only
gets enough to answer questions about, and reference, existing wrappers.

Secret-safety: ``WrapperResponse`` (and therefore these tools' output) never
carries a raw credential — see ``backend/schemas/api_wrappers.py``'s
docstring. ``token_injection`` is injection config, not the token itself;
the actual OAuth token lives encrypted in ``oauth_tokens`` and is resolved
only at dispatch time, which neither the service nor these tools touch.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.api_wrappers import WrapperResponse
from backend.services.actor import Actor
from backend.services.api_wrappers import get_wrapper as _get_wrapper_service
from backend.services.api_wrappers import list_wrappers as _list_wrappers_service


class ListWrappersInput(BaseModel):
    """No parameters — lists every registered API wrapper."""


class GetWrapperInput(BaseModel):
    wrapper_id: UUID


@admin_tool(
    name="list_wrappers",
    mutating=False,
    input_model=ListWrappersInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "List every registered API wrapper (id, linked MCP server, display "
        "name, transport, auth type, operation count, per-wrapper test "
        "summary). Read-only. Never returns credential material."
    ),
)
async def list_wrappers(args: ListWrappersInput, *, actor: Actor) -> list[WrapperResponse]:
    return await _list_wrappers_service()


@admin_tool(
    name="get_wrapper",
    mutating=False,
    input_model=GetWrapperInput,
    description=(
        "(Tools page, MCP servers tab.) "
        "Get full details of one API wrapper by id, including its "
        "operations and the latest test result per operation. Read-only. "
        "Never returns credential material."
    ),
)
async def get_wrapper(args: GetWrapperInput, *, actor: Actor) -> WrapperResponse:
    return await _get_wrapper_service(args.wrapper_id)
