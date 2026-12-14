"""Read-only Admin Control tools over the automation-blocks library.

The pilot Admin Control domain. Both tools call the shared
service layer (``backend/services/automation_blocks.py``) — never
reimplement admin logic — and are ``mutating=False``, so the confirm-gate in
``wrapper.run_admin_tool`` is a no-op for them in practice (the seam itself is
proven separately, against a stub ``mutating=True`` tool, in the test suite).
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.automations import BlockResponse
from backend.services.actor import Actor
from backend.services.automation_blocks import (
    get_automation_block as _get_automation_block_service,
)
from backend.services.automation_blocks import (
    list_automation_blocks as _list_automation_blocks_service,
)


class ListAutomationBlocksInput(BaseModel):
    """No parameters — lists the entire admin-wide automation-block catalog."""


class GetAutomationBlockInput(BaseModel):
    block_id: UUID


@admin_tool(
    name="list_automation_blocks",
    mutating=False,
    input_model=ListAutomationBlocksInput,
    description=(
        "List every automation block in the admin block library (id, kind, "
        "subtype, display name, enabled state, max autonomy). Read-only."
    ),
)
async def list_automation_blocks(
    args: ListAutomationBlocksInput, *, actor: Actor
) -> list[BlockResponse]:
    return await _list_automation_blocks_service(actor)


@admin_tool(
    name="get_automation_block",
    mutating=False,
    input_model=GetAutomationBlockInput,
    description=("Get full details of one automation block library entry by its id. Read-only."),
)
async def get_automation_block(args: GetAutomationBlockInput, *, actor: Actor) -> BlockResponse:
    return await _get_automation_block_service(actor, args.block_id)
