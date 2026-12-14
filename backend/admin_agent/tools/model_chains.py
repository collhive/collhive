"""Read-only Admin Control tools over model chains.

A chain is a named, ordered list of models (Admin → Providers → Chains); a
model setting's list may name one, which expands to its members in
order. Both tools call ``backend.services.model_chains`` — the one owner of
chain logic, shared with the REST adapter ``/api/admin/model-chains`` — and
are ``mutating=False``, so the confirm gate in ``wrapper.run_admin_tool`` is
a no-op for them.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.model_chains import ModelChainResponse
from backend.services.actor import Actor
from backend.services.model_chains import get_model_chain as _get_model_chain_service
from backend.services.model_chains import list_model_chains as _list_model_chains_service


class ListModelChainsInput(BaseModel):
    """No parameters — lists every chain."""


class GetModelChainInput(BaseModel):
    chain_id: UUID


@admin_tool(
    name="list_model_chains",
    mutating=False,
    input_model=ListModelChainsInput,
    description=(
        "List every model chain (Providers → Chains): id, name and its "
        "members in the order they are tried (model id, display name, "
        "provider, and usable=false with unusable_reason when the model or "
        "its provider is disabled — such a member is skipped at runtime). A "
        "chain can be an entry of any model setting's list, as "
        '{"chain_id": <id>}. Read-only.'
    ),
)
async def list_model_chains(
    args: ListModelChainsInput, *, actor: Actor
) -> list[ModelChainResponse]:
    return await _list_model_chains_service()


@admin_tool(
    name="get_model_chain",
    mutating=False,
    input_model=GetModelChainInput,
    description="Get one model chain by id, with its members in order. Read-only.",
)
async def get_model_chain(args: GetModelChainInput, *, actor: Actor) -> ModelChainResponse:
    return await _get_model_chain_service(args.chain_id)
