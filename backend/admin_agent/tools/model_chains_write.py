"""Mutating Admin Control tools over model chains.

Four ``mutating=True`` tools — create, rename, set members, delete — each a
thin adapter over ``backend.services.model_chains``, the one owner of chain
logic (the REST adapter ``/api/admin/model-chains`` calls the same
functions). Nothing here re-implements a rule: name uniqueness, member
validation, the in-use check and the ``audit_admin_actions`` row all live in
the service. Every call goes through ``wrapper.run_admin_tool``'s confirm
gate: blocked until the admin approves it in the panel.

A ``ServiceError`` (``NotFoundError`` / ``ConflictError`` /
``ValidationError``) reaches the wrapper, which hands its message back as
the tool's refusal. One translation happens here: a refused delete's 409
carries its blockers as structured ``detail`` (``ModelChainDeleteBlockers``
— what the Chains tab lists), not in its message, so ``delete_model_chain``
re-raises it with the usages written into the message — the assistant can
then name every setting that still uses the chain.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, Field

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.schemas.model_chains import (
    ModelChainCreate,
    ModelChainDeleteBlockers,
    ModelChainResponse,
    ModelChainUsage,
)
from backend.services.actor import Actor
from backend.services.errors import ConflictError
from backend.services.model_chains import create_model_chain as _create_model_chain
from backend.services.model_chains import delete_model_chain as _delete_model_chain
from backend.services.model_chains import rename_model_chain as _rename_model_chain
from backend.services.model_chains import set_model_chain_members as _set_model_chain_members


class RenameModelChainInput(BaseModel):
    chain_id: UUID
    name: str = Field(min_length=1)


class SetModelChainMembersInput(BaseModel):
    chain_id: UUID
    # The full ordered member list; replaces the current one. At least one.
    model_ids: list[UUID] = Field(min_length=1)


class DeleteModelChainInput(BaseModel):
    chain_id: UUID


def _usage_label(usage: ModelChainUsage) -> str:
    if usage.kind == "persona":
        return f"the persona {usage.name!r}"
    if usage.kind == "persona_check":
        return f"the persona {usage.name!r}"  # the name already ends "(Answer check)"
    if usage.kind == "skill":
        return f"the skill {usage.name!r}'s model override"
    return f"the {usage.name} setting"


def usages_message(exc: ConflictError) -> str:
    """A refused chain delete as text: the service's message plus every
    setting that uses the chain (the 409's ``ModelChainDeleteBlockers``)."""
    blockers = ModelChainDeleteBlockers.model_validate(exc.detail or {"usages": []})
    if not blockers.usages:
        return str(exc)
    used_by = "; ".join(_usage_label(u) for u in blockers.usages)
    return (
        f"{exc} It is in the model list of: {used_by}. Remove it from those "
        "lists first, then delete it."
    )


@admin_tool(
    name="create_model_chain",
    mutating=True,
    input_model=ModelChainCreate,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.MODEL_CHAINS],
        focus=Ref("result.id"),
    ),
    description=(
        "Create a model chain: a unique name and model_ids, the full "
        "ordered list of models (at least one, each at most once; first "
        "tried first). A chain holds models only, never other chains. Use "
        "list_providers + list_models to find model ids. MUTATING — this "
        "call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is created."
    ),
)
async def create_model_chain(args: ModelChainCreate, *, actor: Actor) -> ModelChainResponse:
    return await _create_model_chain(actor, args)


@admin_tool(
    name="rename_model_chain",
    mutating=True,
    input_model=RenameModelChainInput,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.MODEL_CHAINS],
        focus=Ref("result.id"),
    ),
    description=(
        "Rename a model chain by id (the name must be unique). MUTATING — "
        "this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def rename_model_chain(args: RenameModelChainInput, *, actor: Actor) -> ModelChainResponse:
    return await _rename_model_chain(actor, args.chain_id, args.name)


@admin_tool(
    name="set_model_chain_members",
    mutating=True,
    input_model=SetModelChainMembersInput,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.MODEL_CHAINS],
        focus=Ref("result.id"),
    ),
    description=(
        "Set a model chain's members by id: model_ids is the FULL ordered "
        "list (at least one, each at most once; first tried first) and "
        "replaces the current one — to add, remove or reorder one model, "
        "send the whole desired list (get_model_chain first). MUTATING — "
        "this call is blocked until the admin explicitly confirms it in the "
        "panel; if declined, nothing is changed."
    ),
)
async def set_model_chain_members(
    args: SetModelChainMembersInput, *, actor: Actor
) -> ModelChainResponse:
    return await _set_model_chain_members(actor, args.chain_id, args.model_ids)


@admin_tool(
    name="delete_model_chain",
    mutating=True,
    input_model=DeleteModelChainInput,
    # The tab reloads (and with it the shared chain list every picker reads).
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.MODEL_CHAINS]),
    description=(
        "Delete a model chain by id. Refused while any model setting's "
        "list (a persona, a skill's model override, or a system "
        "setting) names the chain — the refusal lists each one; tell the "
        "admin. MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_model_chain(args: DeleteModelChainInput, *, actor: Actor) -> dict[str, object]:
    try:
        await _delete_model_chain(actor, args.chain_id)
    except ConflictError as exc:
        raise ConflictError(usages_message(exc), detail=exc.detail) from exc
    return {"deleted": True, "chain_id": str(args.chain_id)}
