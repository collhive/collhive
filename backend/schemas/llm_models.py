"""Pydantic schemas for the admin LLM Models API (LLM Models domain).

Moved out of ``backend/api/admin/llm_models.py`` (behavior-preserving
refactor) so the shared service layer (``backend.services.llm_models``) and
the REST adapter — and the Admin Control MCP tools
(``backend/admin_agent/tools/llm_models.py`` / ``llm_models_write.py``) —
can all import them without a circular import. Mirrors
``backend/schemas/skills.py``'s shape/structure exactly. Class names are
preserved verbatim from the pre-refactor inline versions (``ModelCreate``,
``ModelPatch``, ``ModelResponse``, ``ModelAssignment``,
``ModelDeleteBlockers``) so the OpenAPI component names — and therefore the
generated TypeScript types — are byte-identical; this is a pure move, not a
schema-shape change.

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, StrictInt

from backend.constants import (
    DEFAULT_HONOR_RETRY_AFTER,
    DEFAULT_LLM_MAX_RETRIES,
    DEFAULT_LLM_OUTPUT_RETRIES,
    DEFAULT_RETRY_AFTER_MAX_SECONDS,
    DEFAULT_RETRY_FIXED_WAIT_SECONDS,
)
from backend.db.constants import Modality, RetryWaitStrategy


class ModelCreate(BaseModel):
    model_identifier: str
    display_name: str
    context_window: int | None = None
    cost_per_1k_input_tokens: Decimal | None = None
    cost_per_1k_output_tokens: Decimal | None = None
    thinking_level: Literal["off", "minimal", "low", "medium", "high", "xhigh"] | None = None
    modalities: list[Modality] = []
    # The model's retry policy. Bounds are checked by
    # ``backend.services.llm_models.validate_retry_settings`` (a 422
    # ``RetrySettingError``), the same for REST and the Admin Assistant.
    # StrictInt: lax mode would coerce a JSON ``true`` to 1 and store it; a
    # non-integer is a type error, FastAPI's standard list-shaped 422.
    max_retries: StrictInt = DEFAULT_LLM_MAX_RETRIES
    honor_retry_after: bool = DEFAULT_HONOR_RETRY_AFTER
    retry_after_max_seconds: StrictInt = DEFAULT_RETRY_AFTER_MAX_SECONDS
    retry_wait_strategy: RetryWaitStrategy = RetryWaitStrategy.EXPONENTIAL_JITTER
    retry_fixed_wait_seconds: StrictInt = DEFAULT_RETRY_FIXED_WAIT_SECONDS
    # Pydantic-ai's output retries for this model.
    output_retries: StrictInt = DEFAULT_LLM_OUTPUT_RETRIES
    # Optional cap on one reply's output tokens, sent as
    # `max_tokens` on every call to the model; null/omitted = the provider's
    # default. Bounds: ``validate_retry_settings`` (422 ``out_of_range``).
    max_output_tokens: StrictInt | None = None
    # Optional cap on one tool result sent to the model, in
    # characters; null/omitted = automatic (a share of the context window).
    max_tool_result_chars: StrictInt | None = None
    # Optional thinking budget in tokens, sent in the provider's
    # own form INSTEAD of the thinking level; null/omitted = the level only.
    # Which models take one, the bounds and the rules against the thinking
    # level and Max output tokens: ``validate_thinking_budget`` /
    # ``validate_output_cap`` (422 ``RetrySettingError``).
    thinking_budget_tokens: StrictInt | None = None


class ModelPatch(BaseModel):
    display_name: str | None = None
    context_window: int | None = None
    cost_per_1k_input_tokens: Decimal | None = None
    cost_per_1k_output_tokens: Decimal | None = None
    thinking_level: Literal["off", "minimal", "low", "medium", "high", "xhigh"] | None = None
    modalities: list[Modality] | None = None
    # `| None` only so a field CAN be omitted (exclude_unset); an
    # explicit null is refused (422 ``required``) — every column is NOT NULL.
    # StrictInt as on ``ModelCreate``.
    max_retries: StrictInt | None = None
    honor_retry_after: bool | None = None
    retry_after_max_seconds: StrictInt | None = None
    retry_wait_strategy: RetryWaitStrategy | None = None
    retry_fixed_wait_seconds: StrictInt | None = None
    output_retries: StrictInt | None = None
    # An explicit null CLEARS the cap (back to the provider's
    # default); omitting it leaves the stored value alone (exclude_unset).
    max_output_tokens: StrictInt | None = None
    # An explicit null CLEARS the limit (back to automatic).
    max_tool_result_chars: StrictInt | None = None
    # An explicit null CLEARS the budget (back to the level only).
    thinking_budget_tokens: StrictInt | None = None


class ModelResponse(BaseModel):
    id: UUID
    provider_id: UUID
    model_identifier: str
    display_name: str
    context_window: int | None
    cost_per_1k_input_tokens: Decimal | None
    cost_per_1k_output_tokens: Decimal | None
    thinking_level: str | None
    modalities: list[str]
    enabled: bool
    max_retries: int
    honor_retry_after: bool
    retry_after_max_seconds: int
    retry_wait_strategy: RetryWaitStrategy
    retry_fixed_wait_seconds: int
    output_retries: int
    max_output_tokens: int | None
    max_tool_result_chars: int | None
    thinking_budget_tokens: int | None
    # Whether this model takes a thinking budget (the rule is
    # ``backend.providers.thinking_budget``), and when not, the sentence why —
    # the admin form shows the field disabled with it.
    thinking_budget_supported: bool
    thinking_budget_unsupported_reason: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


RetrySettingField = Literal[
    "max_retries",
    "honor_retry_after",
    "retry_after_max_seconds",
    "retry_wait_strategy",
    "retry_fixed_wait_seconds",
    "output_retries",
    "max_output_tokens",  # shares the structured 422
    "max_tool_result_chars",  # shares it too
    "thinking_budget_tokens",  # and this one
]


class RetrySettingError(BaseModel):
    """A refused retry setting — the 422 ``detail`` of the model
    create/update APIs, shaped like ``ToolCallLimitError``: ``field`` names
    the model field the refusal is about so the model form shows it under
    the right input; ``message`` is the sentence for a human (and the Admin
    Assistant's refusal text)."""

    # ``thinking_budget_unsupported`` (the provider or model takes a
    # thinking level only) and ``thinking_off`` (a budget with the level ``off``).
    code: Literal["out_of_range", "required", "thinking_budget_unsupported", "thinking_off"]
    field: RetrySettingField
    message: str


class ModelRefusalResponse(BaseModel):
    """The 422 body of the model create/update routes when the service
    refuses a retry setting (FastAPI wraps it in ``detail``)."""

    detail: RetrySettingError


class RequestValidationErrorItem(BaseModel):
    """One entry of FastAPI's own request-validation 422 (its built-in
    ``ValidationError`` shape, restated so a route can declare it beside its
    own refusal)."""

    loc: list[str | int]
    msg: str
    type: str


class RequestValidationErrorResponse(BaseModel):
    """FastAPI's own request-validation 422 body (a wrong type, an unknown
    ``retry_wait_strategy``): ``detail`` is a LIST, unlike
    ``ModelRefusalResponse``'s object."""

    detail: list[RequestValidationErrorItem]


#: ``responses=`` for the model create/update routes — the 422 is either the
#: service's refusal (``detail`` an object) or FastAPI's request validation
#: (``detail`` a list); a client must tell them apart by shape.
MODEL_REFUSAL_RESPONSES: dict[int | str, dict[str, object]] = {
    422: {
        "model": ModelRefusalResponse | RequestValidationErrorResponse,
        "description": "A retry setting was refused, or the request failed validation.",
    }
}


class ModelAssignment(BaseModel):
    id: UUID
    name: str
    # The chain the owner's list holds the model through
    # (``None`` = the list names the model itself).
    via_chain: str | None = None


class ModelDeleteBlockers(BaseModel):
    audit_history: bool
    # The system settings (``supervisor``, ``admin_agent``,
    # ``title_generator``, ``guard``) whose model list holds this model,
    # directly or through a chain (these were the column names
    # ``supervisor_model_id`` / ``admin_agent_model_id`` before).
    system_assignments: list[str]
    # Personas whose model list holds this model.
    persona_assignments: list[ModelAssignment]
    skill_assignments: list[ModelAssignment]

    def has_any(self) -> bool:
        return bool(
            self.audit_history
            or self.system_assignments
            or self.persona_assignments
            or self.skill_assignments
        )
