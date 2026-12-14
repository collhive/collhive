"""Model chains — admin API shapes.

A chain is a named, ordered list of models defined on Admin → Providers →
Chains. It holds models only, never other chains. An entry
of any model setting's list may name a chain, which expands to its
members in order.

Shared by the REST adapter (``backend/api/admin/model_chains.py``) and —
the Admin Control tools, through
``backend.services.model_chains``.

Members are written whole: ``model_ids`` is the complete ordered list
(position 0 first); a write REPLACES the previous list. A chain has at least
one member when it is written; a model delete may later leave it empty (the
response then has ``members == []`` and the Chains tab says so).

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline — never hand-edit the generated output.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from backend.schemas.model_settings import ModelSettingOwnerKind

# Why a member cannot run today (it stays in the chain,
# is skipped at runtime, and is flagged on the Chains tab).
UnusableReason = Literal["model_disabled", "provider_disabled"]


class ModelChainCreate(BaseModel):
    name: str = Field(min_length=1)
    # The full ordered member list, first tried first. At least one.
    model_ids: list[UUID] = Field(min_length=1)


class ModelChainRename(BaseModel):
    name: str = Field(min_length=1)


class ModelChainMembersSet(BaseModel):
    # The full ordered member list; replaces the current one. At least one.
    model_ids: list[UUID] = Field(min_length=1)


class ModelChainMember(BaseModel):
    model_id: UUID
    # 0-based and contiguous in every response: the stored positions can
    # have gaps after a model delete (the FK cascade removes the row and
    # leaves the others), so reads renumber them in stored order.
    position: int
    display_name: str
    provider_id: UUID
    provider_name: str
    # False when the model or its provider is disabled — it is skipped at
    # runtime; ``unusable_reason`` says which (the model's own flag first).
    usable: bool
    unusable_reason: UnusableReason | None = None


class ModelChainResponse(BaseModel):
    id: UUID
    name: str
    members: list[ModelChainMember]
    created_at: datetime
    updated_at: datetime


class ModelChainUsage(BaseModel):
    """One setting that uses a chain — what a refused delete names.

    ``kind`` says what owns the setting (one model-entry table each);
    ``id`` is that owner's id (``None`` for a
    ``system`` setting — ``system_config`` is a singleton); ``name`` is the
    human label shown to the admin (a persona's name; a system
    setting is its label, e.g. "Supervisor").
    """

    kind: ModelSettingOwnerKind
    id: UUID | None = None
    name: str


class ModelChainDeleteBlockers(BaseModel):
    """The 409 body of a refused chain delete."""

    usages: list[ModelChainUsage]


class ModelChainDeleteConflict(BaseModel):
    """The full 409 response of a refused chain delete (FastAPI wraps the
    blockers in ``detail``) — declared on the route so codegen emits the
    shape for the client."""

    detail: ModelChainDeleteBlockers


class ModelChainRemoval(BaseModel):
    """One chain a model or provider delete takes a member out of (never a
    blocker). ``left_empty`` — every member of the chain
    goes with the delete, so the chain is left with no models."""

    id: UUID
    name: str
    left_empty: bool


class ModelDeleteChainImpact(BaseModel):
    """What deleting a model — or a provider, with all its models — does to
    the chains: the dry run the remove confirms show beforehand, and what
    the delete itself returns to the Admin Assistant. The server is its only
    owner.

    a model that any model list holds — directly or through
    a chain — cannot be deleted at all (a 409 naming the lists), so the only
    effect left is the model leaving the chains no list holds
    (``removed_from_chains``)."""

    removed_from_chains: list[ModelChainRemoval]
