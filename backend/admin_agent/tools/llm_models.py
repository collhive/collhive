"""Read-only Admin Control tools over the LLM Models domain.

Mirrors ``backend/admin_agent/tools/skills.py`` / ``rbac.py`` — this
domain's read tools. All three call the shared service layer
(``backend/services/llm_models.py`` / ``backend/services/providers.py``) —
never reimplement admin logic — and are ``mutating=False``, so the
confirm-gate in ``wrapper.run_admin_tool`` is a no-op for them in practice.

``list_providers`` is READ-ONLY and returns only ``ProviderSummary`` (id,
name, kind, base_url, enabled) — never ``api_key``. It exists solely so the model
tools (``llm_models_write.py``) can reference a provider by id; provider
create/update/delete/rotate-key stay entirely outside the Admin Control
tool surface (see ``backend/services/providers.py``'s module docstring).

``list_models``/``get_model`` keep the pre-refactor nested-route shape —
both require ``provider_id`` alongside any ``model_id`` — mirroring
``backend/services/llm_models.py``'s signatures exactly.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.llm_discovery.schemas import ModelRefreshPreview
from backend.schemas.llm_models import ModelResponse
from backend.schemas.providers import ProviderSummary
from backend.services.actor import Actor
from backend.services.llm_models import get_model as _get_model_service
from backend.services.llm_models import list_models as _list_models_service
from backend.services.model_refresh import preview_refresh as _preview_refresh_service
from backend.services.providers import list_provider_summaries as _list_providers_service


class ListModelsInput(BaseModel):
    provider_id: UUID


class GetModelInput(BaseModel):
    provider_id: UUID
    model_id: UUID


class ListProvidersInput(BaseModel):
    """No parameters — lists every provider."""


@admin_tool(
    name="list_models",
    mutating=False,
    input_model=ListModelsInput,
    description=(
        "List the models registered under one LLM provider (id, model "
        "identifier, display name, context window, costs, thinking level, "
        "modalities, enabled, and the retry policy: max_retries, "
        "honor_retry_after, retry_after_max_seconds, retry_wait_strategy, "
        "retry_fixed_wait_seconds, output_retries, max_output_tokens, max_tool_result_chars, "
        "and thinking_budget_tokens with thinking_budget_supported / "
        "thinking_budget_unsupported_reason — whether the model takes a thinking "
        "budget at all). "
        "Requires the provider's id — use "
        "list_providers first if you don't already have it. Read-only."
    ),
)
async def list_models(args: ListModelsInput, *, actor: Actor) -> list[ModelResponse]:
    return await _list_models_service(args.provider_id)


@admin_tool(
    name="get_model",
    mutating=False,
    input_model=GetModelInput,
    description=(
        "Get full details of one model by its provider id + model id, "
        "including its retry policy (max_retries, honor_retry_after, "
        "retry_after_max_seconds, retry_wait_strategy, "
        "retry_fixed_wait_seconds, output_retries, max_output_tokens, "
        "max_tool_result_chars, thinking_budget_tokens, thinking_budget_supported). Read-only."
    ),
)
async def get_model(args: GetModelInput, *, actor: Actor) -> ModelResponse:
    return await _get_model_service(args.provider_id, args.model_id)


@admin_tool(
    name="list_providers",
    mutating=False,
    input_model=ListProvidersInput,
    description=(
        "List every LLM provider (id, name, kind, base_url, enabled only — never "
        "credentials). Use this to resolve a provider_id before creating or "
        "updating a model. Read-only. Provider create/update/delete is NOT "
        "available through this assistant — manage providers from the admin "
        "Providers page."
    ),
)
async def list_providers(args: ListProvidersInput, *, actor: Actor) -> list[ProviderSummary]:
    return await _list_providers_service()


class PreviewModelRefreshInput(BaseModel):
    provider_id: UUID
    model_ids: list[UUID] | None = None


@admin_tool(
    name="preview_model_refresh",
    mutating=False,
    input_model=PreviewModelRefreshInput,
    description=(
        "Show what a provider reports for its models and how that differs from "
        "the saved models: context window, max output tokens and, where the "
        "provider reports pricing (OpenRouter), the costs per 1k tokens. Takes "
        "the provider id and, optionally, model_ids (omit for every saved model "
        "of the provider); the provider's model list is fetched once. Per "
        "model: status 'changes' (fields lists each field with the current and "
        "the provider value, and whether the value came from the provider or "
        "from CollHive's known-models table), 'up_to_date', 'not_found' (the "
        "provider no longer lists it; left unchanged), 'not_checked' (the provider's list was "
        "too long to read in full, so this model could not be matched; left unchanged) "
        "or 'error' (the lookup "
        "failed, e.g. Ollama; left unchanged). A field the provider does not "
        "report is never shown as a change to empty. Writes nothing - use "
        "refresh_models_from_provider to apply. Read-only."
    ),
)
async def preview_model_refresh(
    args: PreviewModelRefreshInput, *, actor: Actor
) -> ModelRefreshPreview:
    return await _preview_refresh_service(args.provider_id, args.model_ids)
