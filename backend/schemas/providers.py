"""Pydantic schemas for the LLM Providers domain.

The request/response models here are moved verbatim (same class names, same
fields — so the OpenAPI → TypeScript codegen output is unchanged) out of
``backend/api/admin/providers.py`` as part of the service-layer
migration. ``backend/api/admin/providers.py`` imports them from here, and
``backend/services/providers.py`` returns them.

``ProviderSummary`` is intentionally NOT ``ProviderResponse`` — it exists
only so the LLM Models Admin Control tools
(``backend/admin_agent/tools/llm_models.py``) can let the assistant resolve
a provider's id, and it carries only non-secret fields (id, name, kind,
base_url, enabled). It must never gain an ``api_key``/credential field: provider
create/update/delete/rotate-key stay entirely out of the Admin Control tool
surface (they handle the pgp_sym_encrypt'd secret) — see
``backend/services/providers.py``'s module docstring.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, computed_field

from backend.db.constants import ProviderKind, ThinkingBudgetSupport
from backend.providers.registry import default_discovery_url


class ProviderSummary(BaseModel):
    id: UUID
    name: str
    kind: ProviderKind
    base_url: str
    enabled: bool

    model_config = {"from_attributes": True}


class ProviderCreate(BaseModel):
    name: str
    # Required, no default: the pydantic-ai provider class the
    # models are built with. The name is a free label.
    kind: ProviderKind
    # Blank or omitted = the kind's SDK default (``default_base_url``);
    # refused (422) for a kind with no default (``base_url_required``).
    base_url: str | None = None
    org_id: str | None = None
    default_params: dict | None = None
    api_key: str
    model_discovery_url: str | None = None


class ProviderPatch(BaseModel):
    name: str | None = None
    # Omitted = unchanged. Changing it is allowed: the models use the new
    # kind's SDK on their next call (the model cache is cleared).
    kind: ProviderKind | None = None
    base_url: str | None = None
    org_id: str | None = None
    default_params: dict | None = None
    model_discovery_url: str | None = None


class ProviderRotateKey(BaseModel):
    api_key: str


class ProviderResponse(BaseModel):
    id: UUID
    name: str
    kind: ProviderKind
    base_url: str
    org_id: str | None
    default_params: dict | None
    model_discovery_url: str | None
    enabled: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}

    @computed_field
    @property
    def discovery_url_default(self) -> str | None:
        """The model-list URL Discover uses while ``model_discovery_url`` is
        unset (``backend.providers.registry.default_discovery_url`` for this
        provider's kind and Base URL), or ``None`` when the kind has no
        default listing. The admin UI shows it as the placeholder / "Leave
        blank to use" default."""
        return default_discovery_url(self.kind, self.base_url)


class ProviderKindInfo(BaseModel):
    """One provider kind, as ``GET /api/admin/providers/kinds`` lists it
    — everything the admin's create page and Provider block
    need to label the kind and guide the Base URL field."""

    kind: ProviderKind
    label: str
    # The SDK's own default Base URL; None when the kind has none (the
    # admin must type one — ``base_url_required``).
    default_base_url: str | None
    base_url_required: bool
    base_url_help: str
    # Org ID is an OpenAI concept: the field is shown for these kinds only.
    org_id_applies: bool
    # Whether a default model-list URL exists for this kind;
    # ``discovery_path`` is what Discover appends to the Base URL for it.
    discovery_available: bool
    discovery_path: str | None
    # Whether the kind's models take a thinking budget in tokens.
    thinking_budget: ThinkingBudgetSupport
    # The sentence the model form shows when it is ``never`` (else null).
    thinking_budget_unsupported_reason: str | None


class ProviderTestResult(BaseModel):
    reachable: bool
    latency_ms: int | None = None
    error: str | None = None


class ProviderAssignment(BaseModel):
    id: UUID
    name: str
    # The chain the owner's list holds the model through
    # (``None`` = the list names the model itself).
    via_chain: str | None = None


class ProviderDeleteBlockers(BaseModel):
    audit_history: bool
    system_assignments: list[str]
    # Personas whose model list holds one of the provider's models.
    persona_assignments: list[ProviderAssignment]
    skill_assignments: list[ProviderAssignment]

    def has_any(self) -> bool:
        return bool(
            self.audit_history
            or self.system_assignments
            or self.persona_assignments
            or self.skill_assignments
        )
