"""Mutating Admin Control tools over the LLM Models domain.

Five ``mutating=True`` tools, each a thin adapter over the write service
(``backend.services.llm_models``) — this module reimplements NO write logic
itself, only translates between the tool-call shape and the service's
``(actor, provider_id, model_id?, ...) -> output`` signature. Mirrors
``backend/admin_agent/tools/skills_write.py`` exactly. Every call to any of
these five tools is routed through ``wrapper.run_admin_tool``'s confirm
gate (never invoked directly): a mutating tool call is BLOCKED until an
explicit admin ``approved=True`` decision, whether that comes from a
``confirm_cb`` round-trip (the WS transport,
``backend.api.admin.agent_ws``) or (non-interactive callers only)
``confirmed=True`` passed directly.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ConflictError``) are NOT caught here — the wrapper's step 3 already maps
any ``ServiceError`` to a clean ``error`` ``AdminToolResult``, so catching it
again here would be redundant.

Input models
------------
Every tool keeps the pre-refactor nested-route shape — ``provider_id``
alongside any ``model_id`` — mirroring ``backend/services/llm_models.py``'s
signatures exactly. A model is uniquely identified by ``model_id`` alone in
the DB, but the service (and this domain's REST route,
``/api/admin/providers/{provider_id}/models/{model_id}``) also verifies it
belongs to the given ``provider_id`` — preserved here so the tool surface
can't be used to bypass that check.

``create_model`` needs the target ``provider_id`` alongside the create body
— ``CreateModelInput`` is ``ModelCreate`` plus a required ``provider_id``.

``update_model`` needs ``provider_id`` + ``model_id`` alongside the partial
patch, flattened into one tool-call schema (an LLM-facing tool call gets ONE
arguments object, not a nested one) — ``UpdateModelInput`` is ``ModelPatch``
plus required ``provider_id``/``model_id``. The handler splits the patch
back out using ``args.model_fields_set`` (Pydantic tracks exactly which
fields were supplied at validation time, independent of default values) so
the ``ModelPatch`` handed to the service preserves the same "only these
fields change" partial-update semantics as an ``exclude_unset=True`` REST
PATCH.

Provider create/update/delete/rotate-key/enable/disable are intentionally
NOT exposed as tools here — see ``backend/services/providers.py``'s module
docstring; those endpoints handle the ``api_key`` secret and stay entirely
out of the Admin Control tool surface.
"""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.db.constants import SystemModelSetting
from backend.llm_discovery.schemas import (
    ModelRefreshResult,
    RefreshField,
)
from backend.schemas.llm_models import (
    ModelAssignment,
    ModelCreate,
    ModelDeleteBlockers,
    ModelPatch,
    ModelResponse,
)
from backend.services.actor import Actor
from backend.services.confirm_details import ConfirmDetails, approved_confirm_details
from backend.services.errors import ConflictError
from backend.services.llm_models import create_model as _create_model
from backend.services.llm_models import delete_model as _delete_model
from backend.services.llm_models import disable_model as _disable_model
from backend.services.llm_models import enable_model as _enable_model
from backend.services.llm_models import update_model as _update_model
from backend.services.model_refresh import (
    apply_refresh as _apply_refresh,
)
from backend.services.model_refresh import (
    confirm_details_for,
    selections_from_preview,
)
from backend.services.model_refresh import preview_refresh as _preview_refresh
from backend.services.model_settings import SYSTEM_SETTING_LABELS


class CreateModelInput(ModelCreate):
    """``ModelCreate`` plus the target provider id — see the module docstring."""

    provider_id: UUID


class UpdateModelInput(ModelPatch):
    """``ModelPatch`` plus the target provider + model id — see the module docstring."""

    provider_id: UUID
    model_id: UUID


class DeleteModelInput(BaseModel):
    provider_id: UUID
    model_id: UUID


class EnableModelInput(BaseModel):
    provider_id: UUID
    model_id: UUID


class DisableModelInput(BaseModel):
    provider_id: UUID
    model_id: UUID


@admin_tool(
    name="create_model",
    mutating=True,
    input_model=CreateModelInput,
    on_success_ui=UiEffect(
        navigate=ADMIN_PAGE_ROUTES[AdminPage.PROVIDERS],
        focus=Ref("result.id"),
    ),
    description=(
        "Create a new model under an LLM provider. Requires the provider's "
        "id — use list_providers first if you don't already have it. "
        "The retry policy for a temporary failure (rate limited, overloaded, "
        "connection dropped): max_retries (0-20, default 3 — extra attempts "
        "before the backups), honor_retry_after (default true — respect the "
        "provider's Retry-After and its quota reset; false uses the model's own "
        "wait rule even when the provider says its quota resets hours later), "
        "retry_after_max_seconds (1-3600, default 120 — the longest "
        "provider-requested wait to honour), retry_wait_strategy "
        "('exponential_jitter' default, or 'fixed'), retry_fixed_wait_seconds "
        "(1-300, default 5 — the wait under 'fixed'), output_retries (0-5, "
        "default 2 — how many times the model is re-asked when its reply is not "
        "the output the call required, e.g. prose where a tool call was required; "
        "tool-call retries are separate and unchanged). "
        "max_output_tokens (1-1000000, optional — the most tokens one reply may "
        "write, sent to the provider as max_tokens; empty = the provider's "
        "default). A model that stops before answering with 'ran out of room' "
        "needs it raised. "
        "thinking_budget_tokens (optional — the most tokens the model may spend "
        "thinking, sent to the provider in its own form INSTEAD of the thinking "
        "level; only for Gemini, OpenRouter and Anthropic models that are not "
        "adaptive-thinking, otherwise refused: the provider takes a thinking "
        "level only; an Anthropic budget is at least 1024; it must be smaller "
        "than max_output_tokens and cannot be combined with thinking_level "
        "'off'; empty = the thinking level only). "
        "max_tool_result_chars (1024-4194304 characters, optional — the most of "
        "one tool result sent to the model; a longer result is cut to its start "
        "and end and the model can page through the rest; empty = automatic, 5% "
        "of the context window, between 4 KB and 64 KB). "
        "MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, the model is NOT created. "
        "Use when the admin asks to add/register a new model."
    ),
)
async def create_model(args: CreateModelInput, *, actor: Actor) -> ModelResponse:
    body = ModelCreate(**args.model_dump(exclude={"provider_id"}))
    return await _create_model(actor, args.provider_id, body)


@admin_tool(
    name="update_model",
    mutating=True,
    input_model=UpdateModelInput,
    description=(
        "Update an existing model by provider id + model id. Only the "
        "fields you provide are changed; omitted fields are left as-is. "
        "Omit a field to keep it; null is not accepted, except for "
        "max_output_tokens, max_tool_result_chars and thinking_budget_tokens, where null "
        "clears it back to the provider's default, to automatic or to the thinking level only. "
        "The retry policy for a temporary failure (rate limited, overloaded, "
        "connection dropped): max_retries (0-20, default 3 — extra attempts "
        "before the backups), honor_retry_after (default true — respect the "
        "provider's Retry-After and its quota reset; false uses the model's own "
        "wait rule even when the provider says its quota resets hours later), "
        "retry_after_max_seconds (1-3600, default 120 — the longest "
        "provider-requested wait to honour), retry_wait_strategy "
        "('exponential_jitter' default, or 'fixed'), retry_fixed_wait_seconds "
        "(1-300, default 5 — the wait under 'fixed'), output_retries (0-5, "
        "default 2 — how many times the model is re-asked when its reply is not "
        "the output the call required, e.g. prose where a tool call was required; "
        "tool-call retries are separate and unchanged). "
        "max_output_tokens (1-1000000, optional — the most tokens one reply may "
        "write, sent to the provider as max_tokens; empty = the provider's "
        "default). A model that stops before answering with 'ran out of room' "
        "needs it raised. "
        "thinking_budget_tokens (optional — the most tokens the model may spend "
        "thinking, sent to the provider in its own form INSTEAD of the thinking "
        "level; only for Gemini, OpenRouter and Anthropic models that are not "
        "adaptive-thinking, otherwise refused: the provider takes a thinking "
        "level only; an Anthropic budget is at least 1024; it must be smaller "
        "than max_output_tokens and cannot be combined with thinking_level "
        "'off'; empty = the thinking level only). "
        "max_tool_result_chars (1024-4194304 characters, optional — the most of "
        "one tool result sent to the model; a longer result is cut to its start "
        "and end and the model can page through the rest; empty = automatic, 5% "
        "of the context window, between 4 KB and 64 KB). "
        "MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is changed."
    ),
)
async def update_model(args: UpdateModelInput, *, actor: Actor) -> ModelResponse:
    patch = ModelPatch(
        **{
            field_name: getattr(args, field_name)
            for field_name in args.model_fields_set
            if field_name not in ("provider_id", "model_id")
        }
    )
    return await _update_model(actor, args.provider_id, args.model_id, patch)


def blockers_message(exc: ConflictError, noun: str = "model") -> str:
    """A refused model (or provider) delete as text: the service's message plus
    every list that holds the model and the audit-history blocker (the 409's
    ``ModelDeleteBlockers``) — the wrapper relays only ``str(exc)``,
    so without this the assistant could not name what to take it out of."""
    blockers = ModelDeleteBlockers.model_validate(exc.detail or {})
    parts: list[str] = []

    def via(a: ModelAssignment) -> str:
        return f" (through the chain {a.via_chain!r})" if a.via_chain else ""

    for setting in blockers.system_assignments:
        label = SYSTEM_SETTING_LABELS.get(SystemModelSetting(setting), setting)
        parts.append(f"the {label} setting")
    parts += [f"the persona {a.name!r}{via(a)}" for a in blockers.persona_assignments]
    parts += [
        f"the model override of the skill {a.name!r}{via(a)}" for a in blockers.skill_assignments
    ]
    if blockers.audit_history:
        parts.append("audit history (it cannot be removed)")
    if not parts:
        return str(exc)
    return (
        f"{exc} It is in: {'; '.join(parts)}. Take the {noun} out of those model lists "
        "first, then delete it."
    )


@admin_tool(
    name="delete_model",
    mutating=True,
    input_model=DeleteModelInput,
    description=(
        "Delete a model by provider id + model id. Fails (409) while the model "
        "appears in any model list — a persona's, a skill's model override or "
        "a system setting's (supervisor, admin_agent, title_generator, guard, summary, "
        "prompt_improvement), "
        "either as an entry or inside a model chain that list holds — or has "
        "audit history; the refusal names each list: take the model out of "
        "them first. A model chain no list holds never blocks the delete: the "
        "model is REMOVED from every chain that holds it (Providers → "
        "Chains), and a chain whose only model it was is left empty — the "
        "result's removed_from_chains lists each chain and left_empty; tell "
        "the admin. "
        "MUTATING — this call is blocked until the admin explicitly "
        "confirms it in the panel; if declined, nothing is deleted."
    ),
)
async def delete_model(args: DeleteModelInput, *, actor: Actor) -> dict[str, object]:
    try:
        impact = await _delete_model(actor, args.provider_id, args.model_id)
    except ConflictError as exc:
        raise ConflictError(blockers_message(exc), detail=exc.detail) from exc
    return {
        "deleted": True,
        "model_id": str(args.model_id),
        # Which chains the model left (the server
        # owns this answer — backend.services.model_chains).
        "removed_from_chains": [r.model_dump(mode="json") for r in impact.removed_from_chains],
    }


@admin_tool(
    name="enable_model",
    mutating=True,
    input_model=EnableModelInput,
    description=(
        "Enable a model by provider id + model id, making it selectable "
        "again as a system, persona or skill model. MUTATING — this call is blocked until "
        "the admin explicitly confirms it in the panel; if declined, "
        "nothing is changed."
    ),
)
async def enable_model(args: EnableModelInput, *, actor: Actor) -> ModelResponse:
    return await _enable_model(actor, args.provider_id, args.model_id)


@admin_tool(
    name="disable_model",
    mutating=True,
    input_model=DisableModelInput,
    description=(
        "Disable a model by provider id + model id, removing it from "
        "future system/persona/skill model selection without deleting it. MUTATING — "
        "this call is blocked until the admin explicitly confirms it in "
        "the panel; if declined, nothing is changed."
    ),
)
async def disable_model(args: DisableModelInput, *, actor: Actor) -> ModelResponse:
    return await _disable_model(actor, args.provider_id, args.model_id)


class RefreshModelsInput(BaseModel):
    provider_id: UUID
    # Omit for every saved model of the provider.
    model_ids: list[UUID] | None = None
    # Omit for every field the PROVIDER reported a different value for. A
    # field is applied from CollHive's known-models table only when it is named
    # here.
    fields: list[RefreshField] | None = None


async def _refresh_confirm_details(args: RefreshModelsInput, *, actor: Actor) -> ConfirmDetails:
    """The confirm card: one row per field that will be written, with the
    provider values as read now. Approval writes exactly these."""
    preview = await _preview_refresh(args.provider_id, args.model_ids)
    return confirm_details_for(preview, selections_from_preview(preview, args.fields))


@admin_tool(
    name="refresh_models_from_provider",
    mutating=True,
    input_model=RefreshModelsInput,
    on_success_ui=UiEffect(navigate=ADMIN_PAGE_ROUTES[AdminPage.PROVIDERS]),
    confirm_details=_refresh_confirm_details,
    description=(
        "Update saved models from what their provider reports: context window, "
        "max output tokens and, where the provider reports pricing (OpenRouter), "
        "the costs per 1k tokens. Takes the provider id, optionally model_ids "
        "(omit for every saved model of the provider) and optionally fields "
        "(any of context_window, max_output_tokens, cost_per_1k_input_tokens, "
        "cost_per_1k_output_tokens). With fields omitted, only values the "
        "PROVIDER itself reported are applied; a value that comes only from "
        "CollHive's known-models table (the provider reports none, e.g. OpenAI) is "
        "applied only when you name its field in fields. Run preview_model_refresh "
        "first and tell the admin what will change. The admin's confirm card lists "
        "every field to be written (model, current, provider value); approval "
        "writes exactly those values, and a field whose provider value changed "
        "since is skipped and reported. A field the provider does not report is "
        "never cleared, a model the provider no longer lists is left unchanged, and "
        "a model whose new values break a model rule (a max output at or above the "
        "context window) is refused and reported. Each updated model gets the usual "
        "model-update audit row. The result lists, per model, applied / unchanged / "
        "refused. "
        "MUTATING - this call is blocked until the admin explicitly confirms it "
        "in the panel; if declined, nothing is changed."
    ),
)
async def refresh_models_from_provider(
    args: RefreshModelsInput, *, actor: Actor
) -> ModelRefreshResult:
    approved = approved_confirm_details.get()
    if approved is not None:
        selections = approved.payload
    else:
        # Called without a confirm card (a non-interactive caller that passed
        # confirmed=True): write what the provider reports right now.
        preview = await _preview_refresh(args.provider_id, args.model_ids)
        selections = selections_from_preview(preview, args.fields)
    return await _apply_refresh(actor, args.provider_id, selections)
