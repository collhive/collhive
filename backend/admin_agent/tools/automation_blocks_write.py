"""Mutating Admin Control tools over the automation-block library (the confirm-mechanism
security culmination).

Three ``mutating=True`` tools, each a thin adapter over the write
service (``backend.services.automation_blocks``) — this module reimplements
NO write logic itself, only translates between the tool-call shape and the
service's ``(actor, input) -> output`` signature. Every call to any of
these three tools is routed through ``wrapper.run_admin_tool``'s confirm
gate (never invoked directly): a mutating tool call is BLOCKED until an
explicit admin ``approved=True`` decision, whether that comes from a
``confirm_cb`` round-trip (the WS transport,
``backend.api.admin.agent_ws``) or (non-interactive callers only)
``confirmed=True`` passed directly.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ConflictError`` / ``ValidationError``) are NOT caught here — the wrapper's
step 3 already maps any ``ServiceError`` to a clean ``error``
``AdminToolResult``, so catching it again here would be redundant.

Input models
------------
``create_automation_block`` reuses ``BlockCreate`` directly (identical shape
to the REST body) — no adapter needed.

``update_automation_block`` needs the target id alongside the partial patch
BUT is a single flat tool-call schema (an LLM-facing tool call gets ONE
arguments object, not a nested one) — ``UpdateAutomationBlockInput`` is
``BlockUpdate`` plus a required ``block_id``. The handler splits the two
back apart using ``args.model_fields_set`` (Pydantic tracks exactly which
fields were supplied at validation time, independent of default values) so
the ``BlockUpdate`` handed to the service preserves the same "only these
fields change" partial-update semantics as an ``exclude_unset=True`` REST
PATCH — a field the model didn't mention is genuinely untouched, not reset
to its default.

``delete_automation_block`` needs only the target id.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.automations import BlockCreate, BlockResponse, BlockUpdate
from backend.services.actor import Actor
from backend.services.automation_blocks import create_automation_block as _create_block
from backend.services.automation_blocks import delete_automation_block as _delete_block
from backend.services.automation_blocks import update_automation_block as _update_block


class UpdateAutomationBlockInput(BlockUpdate):
    """``BlockUpdate`` plus the target block id — see the module docstring."""

    block_id: UUID


class DeleteAutomationBlockInput(BaseModel):
    block_id: UUID


@admin_tool(
    name="create_automation_block",
    mutating=True,
    input_model=BlockCreate,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.AUTOMATION_BLOCKS],
        focus=Ref("result.id"),
    ),
    description=(
        "Create a new automation block in the admin automation-block library "
        "(a trigger, action, or delivery block admins compose automations "
        "from). MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, the block is NOT created. Use "
        "when the admin asks to create/add a new automation block. For an "
        "action/ai_step block, source is required: 'free_prompt' (source_skill_id "
        "must be omitted) or 'library_skill' (source_skill_id is required)."
    ),
)
async def create_automation_block(args: BlockCreate, *, actor: Actor) -> BlockResponse:
    return await _create_block(actor, args)


@admin_tool(
    name="update_automation_block",
    mutating=True,
    input_model=UpdateAutomationBlockInput,
    description=(
        "Update an existing automation block by id. Only the fields you "
        "provide are changed; omitted fields are left as-is. MUTATING — this "
        "call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed. For an action/ai_step "
        "block: source cannot be cleared to null — it must stay 'free_prompt' "
        "or 'library_skill'. To switch source to 'free_prompt', you must send "
        "source_skill_id: null explicitly in the same call — omitting it "
        "leaves any existing skill id in place and the update is rejected. "
        "Switching to 'library_skill' requires a non-null source_skill_id. "
        "Patching kind or subtype away from action/ai_step requires clearing "
        "both source and source_skill_id to null in that same call."
    ),
)
async def update_automation_block(
    args: UpdateAutomationBlockInput, *, actor: Actor
) -> BlockResponse:
    patch = BlockUpdate(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name != "block_id"
        }
    )
    return await _update_block(actor, args.block_id, patch)


@admin_tool(
    name="delete_automation_block",
    mutating=True,
    input_model=DeleteAutomationBlockInput,
    description=(
        "Delete an automation block by id. Fails with an error if the block "
        "is still referenced by an automation step (delete or reassign those "
        "steps first). MUTATING — this call is blocked until the admin "
        "explicitly confirms it in the panel; if declined, nothing is "
        "deleted."
    ),
)
async def delete_automation_block(
    args: DeleteAutomationBlockInput, *, actor: Actor
) -> dict[str, object]:
    await _delete_block(actor, args.block_id)
    return {"deleted": True, "block_id": str(args.block_id)}
