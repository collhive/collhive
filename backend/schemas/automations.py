"""Pydantic schemas for the user-facing Automations API.

These schemas are serialised to OpenAPI / TypeScript via the codegen pipeline:
  fastapi export-openapi → packages/types/schema/openapi.json
  @hey-api/openapi-ts → packages/types/generated/

Never hand-edit the generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, computed_field, field_validator, model_validator

from backend.db.constants import (
    AUTOMATION_BLOCK_VALID_SUBTYPES,
    AiStepSource,
    AutomationBlockKind,
    AutomationBlockSubtype,
    ConversationMode,
    MaxAutonomy,
    WebhookAuthType,
)
from backend.schemas.cron_schedule import (
    DAILY_AT_RETIRED_MESSAGE,
    MAX_CRON_LENGTH,
    MAX_TIMEZONE_LENGTH,
    CronScheduleError,
    scheduled_step_summary,
    validate_cron_schedule,
    validate_jitter,
)

# ---------------------------------------------------------------------------
# Blocks (read-only from the user's perspective; admin-authored)
# ---------------------------------------------------------------------------


class BlockResponse(BaseModel):
    """Response shape for a single automation block (admin API).

    Lives here (not in the admin router module) so the shared service layer
    ``backend.services.automation_blocks`` and the REST adapter can both import
    it without a circular import — see that service's module docstring.
    """

    id: UUID
    kind: str
    subtype: str
    display_name: str
    description: str | None = None
    config: dict[str, Any]
    parameter_schema: dict[str, Any]
    max_autonomy: str | None = None
    caps: dict[str, Any]
    enabled: bool
    required_skill_id: UUID | None = None
    # ai_step Source mode — meaningful only for
    # kind=action, subtype=ai_step; NULL on every other block. See
    # validate_ai_step_source_pairing below and migration 0084.
    source: str | None = None
    source_skill_id: UUID | None = None
    # Usage (the Blocks editor's "used in N automations"
    # / "Used in" chip list): the number of DISTINCT automations composing
    # a step from this block, and their display names. Computed by the
    # service layer in ONE extra query for the whole list (never N+1 — see
    # backend.services.automation_blocks.list_automation_blocks), not
    # stored. Always present (0 / [] for an unused block). ``used_in`` is
    # ALWAYS the true total count; ``used_in_names`` is capped to
    # ``AUTOMATION_BLOCK_USED_IN_NAMES_LIMIT`` (this list is unbounded input to the admin
    # assistant's prompt via the ``list_automation_blocks`` tool, which returns this same
    # response shape), ordered by automation display name, so ``used_in``
    # can exceed ``len(used_in_names)`` for a heavily-used block.
    used_in: int = 0
    used_in_names: list[str] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Block write requests + their validators (moved verbatim out
# of ``backend/api/admin/automation_blocks.py`` so the shared service layer
# (``backend.services.automation_blocks``) and the REST adapter — and,
# eventually, a Admin Control MCP tool using the same ``input_model`` —
# can all import them without a circular import. Kind/subtype-pair and
# subtype-specific config validation for CREATE happens here, at parse time
# (a ``BlockCreate`` is self-contained and needs no DB access to be valid).
# The equivalent EFFECTIVE-value validation for UPDATE cannot live here — it
# needs the existing row merged with the patch — so ``update_automation_block``
# calls the same ``validate_*``/``is_*`` functions directly against values it
# has already merged.
# ---------------------------------------------------------------------------

_VALID_KINDS = {v.value for v in AutomationBlockKind}
# 'unrestricted' is the generic personal-skill block's level only.
_VALID_MAX_AUTONOMY = {v.value for v in MaxAutonomy if v is not MaxAutonomy.UNRESTRICTED}

# Flattened (kind, subtype) pairs derived from the single source of truth
# (backend.db.constants.AUTOMATION_BLOCK_VALID_SUBTYPES) — a closed set, kept
# in sync with the ``ck_automation_blocks_kind_subtype`` DB CHECK (migration
# 0065).
_VALID_KIND_SUBTYPE_PAIRS: set[tuple[str, str]] = {
    (kind.value, subtype.value)
    for kind, subtypes in AUTOMATION_BLOCK_VALID_SUBTYPES.items()
    for subtype in subtypes
}


def validate_kind_subtype_pair(kind: str, subtype: str) -> None:
    """Raise ``ValueError`` unless (kind, subtype) is one of the valid pairs."""
    if (kind, subtype) not in _VALID_KIND_SUBTYPE_PAIRS:
        raise ValueError(
            f"Invalid (kind, subtype) pair: kind={kind!r}, subtype={subtype!r}. "
            f"Valid pairs: {sorted(_VALID_KIND_SUBTYPE_PAIRS)}"
        )


_VALID_WEBHOOK_AUTH_TYPES = {v.value for v in WebhookAuthType}


def validate_webhook_config(config: dict[str, Any] | None) -> None:
    """Raise ``ValueError`` unless ``config`` is a valid webhook-trigger config.

    A ``trigger/webhook`` block's ``config`` declares the auth METHOD only
    (no secret lives here; that is minted
    per-automation at runtime):

      auth_type: required, one of "token" | "hmac".
      if auth_type == "hmac": ``signature_header`` required (non-empty
        string); ``provider`` optional (non-empty string if present).
      if auth_type == "token": no extra fields required.
    """
    config = config or {}
    auth_type = config.get("auth_type")
    if auth_type not in _VALID_WEBHOOK_AUTH_TYPES:
        raise ValueError(
            "webhook trigger config.auth_type must be one of "
            f"{sorted(_VALID_WEBHOOK_AUTH_TYPES)}; got {auth_type!r}"
        )
    if auth_type == WebhookAuthType.HMAC.value:
        signature_header = config.get("signature_header")
        if not isinstance(signature_header, str) or not signature_header.strip():
            raise ValueError(
                "webhook trigger config.signature_header is required (non-empty "
                "string) when auth_type='hmac'"
            )
        provider = config.get("provider")
        if provider is not None and (not isinstance(provider, str) or not provider.strip()):
            raise ValueError(
                "webhook trigger config.provider must be a non-empty string when present"
            )


def is_webhook_trigger(kind: str, subtype: str) -> bool:
    return (
        kind == AutomationBlockKind.TRIGGER.value
        and subtype == AutomationBlockSubtype.WEBHOOK.value
    )


_VALID_CONVERSATION_MODES = {v.value for v in ConversationMode}


def is_chat_delivery(kind: str, subtype: str) -> bool:
    return (
        kind == AutomationBlockKind.DELIVERY.value and subtype == AutomationBlockSubtype.CHAT.value
    )


def validate_chat_delivery_config(config: dict[str, Any] | None) -> None:
    """Raise ``ValueError`` unless ``config`` is a valid delivery/chat config.

    A ``delivery/chat`` block's ``config`` declares only an OPTIONAL
    ``conversation_mode`` (see ``ConversationMode``):

      conversation_mode: optional, one of "per_run" | "single". Omitted
        means "per_run" (the runner's fail-safe default — mirrors the
        pre-existing seeded "Chat Delivery" block, whose config is ``{}``).
    """
    config = config or {}
    mode = config.get("conversation_mode")
    if mode is not None and mode not in _VALID_CONVERSATION_MODES:
        raise ValueError(
            "delivery/chat config.conversation_mode must be omitted (defaults to "
            f"'per_run') or one of {sorted(_VALID_CONVERSATION_MODES)}; got {mode!r}"
        )


def is_webhook_delivery(kind: str, subtype: str) -> bool:
    return (
        kind == AutomationBlockKind.DELIVERY.value
        and subtype == AutomationBlockSubtype.WEBHOOK.value
    )


def validate_webhook_delivery_config(config: dict[str, Any] | None) -> None:
    """Raise ``ValueError`` unless ``config`` is a valid delivery/webhook config.

    A ``delivery/webhook`` block's ``config`` declares only the auth METHOD
    (mirrors ``validate_webhook_config`` for the INBOUND
    trigger side; no secret or target URL lives here — the target URL is
    user-supplied at compose time and the signing secret is CollHive-generated
    at compose time, see ``backend/api/automations.py::create_automation``):

      auth_type: required, one of "token" | "hmac".
      if auth_type == "hmac": ``signature_header`` required (non-empty
        string) — the header CollHive will send the computed signature in.
      if auth_type == "token": no extra fields required.
    """
    config = config or {}
    auth_type = config.get("auth_type")
    if auth_type not in _VALID_WEBHOOK_AUTH_TYPES:
        raise ValueError(
            "delivery/webhook config.auth_type must be one of "
            f"{sorted(_VALID_WEBHOOK_AUTH_TYPES)}; got {auth_type!r}"
        )
    if auth_type == WebhookAuthType.HMAC.value:
        signature_header = config.get("signature_header")
        if not isinstance(signature_header, str) or not signature_header.strip():
            raise ValueError(
                "delivery/webhook config.signature_header is required (non-empty "
                "string) when auth_type='hmac'"
            )


def is_ai_step(kind: str, subtype: str) -> bool:
    return (
        kind == AutomationBlockKind.ACTION.value and subtype == AutomationBlockSubtype.AI_STEP.value
    )


# 'personal_skill' is the ONE generic system block's source — never
# valid on an admin-authored block (the DB CHECK ``ck_automation_blocks_personal_
# skill_source`` pins it to that block's fixed id).
_VALID_AI_STEP_SOURCES = {v.value for v in AiStepSource if v is not AiStepSource.PERSONAL_SKILL}


def validate_ai_step_source_pairing(
    kind: str, subtype: str, source: str | None, source_skill_id: UUID | None
) -> None:
    """Raise ``ValueError`` unless (source, source_skill_id) is valid for (kind, subtype).

    Mirrors ``ck_automation_blocks_source``/``ck_automation_blocks_source_skill_pairing``
    (migration 0084) plus the one rule those DB CHECKs cannot express on
    their own (they don't reference ``kind``/``subtype``) — that ``source``
    is required for an ai_step block and forbidden everywhere else:

      (kind, subtype) == (action, ai_step):
        source is REQUIRED, one of ``AiStepSource``.
        source == 'library_skill' -> source_skill_id REQUIRED.
        source == 'free_prompt'   -> source_skill_id FORBIDDEN.
      any other (kind, subtype):
        source and source_skill_id must both be NULL.

    Does NOT check that ``source_skill_id`` references a real skill — that
    needs DB access and happens in the service layer (mirrors
    ``required_skill_id``'s own split: shape here, existence there).
    """
    if is_ai_step(kind, subtype):
        if source is None:
            raise ValueError(
                f"source is required for an action/ai_step block: one of "
                f"{sorted(_VALID_AI_STEP_SOURCES)}"
            )
        if source not in _VALID_AI_STEP_SOURCES:
            raise ValueError(
                f"source must be one of {sorted(_VALID_AI_STEP_SOURCES)}; got {source!r}"
            )
        if source == AiStepSource.LIBRARY_SKILL.value and source_skill_id is None:
            raise ValueError("source_skill_id is required when source='library_skill'")
        if source == AiStepSource.FREE_PROMPT.value and source_skill_id is not None:
            raise ValueError("source_skill_id must be null when source='free_prompt'")
    elif source is not None or source_skill_id is not None:
        raise ValueError(
            "source/source_skill_id are only valid on an action/ai_step block "
            f"(got kind={kind!r}, subtype={subtype!r})"
        )


class BlockCreate(BaseModel):
    """Body for POST /api/admin/automation-blocks."""

    kind: str
    subtype: str
    display_name: str
    description: str | None = None
    config: dict[str, Any] | None = None
    parameter_schema: dict[str, Any] | None = None
    max_autonomy: str | None = None
    caps: dict[str, Any] | None = None
    enabled: bool = True
    # Optional visibility gate: when set, only users a connected persona
    # offers this skill to will see the block in the user picker.  NULL =
    # always visible.
    # The admin UI for this field is separate; this task accepts/returns/validates it.
    required_skill_id: UUID | None = None
    # ai_step Source mode — required for
    # kind=action, subtype=ai_step; forbidden otherwise. See
    # validate_ai_step_source_pairing.
    source: str | None = None
    source_skill_id: UUID | None = None

    @field_validator("kind")
    @classmethod
    def kind_must_be_valid(cls, v: str) -> str:
        if v not in _VALID_KINDS:
            raise ValueError(f"kind must be one of {sorted(_VALID_KINDS)}; got {v!r}")
        return v

    @field_validator("display_name")
    @classmethod
    def display_name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("display_name must not be empty")
        return v

    @field_validator("max_autonomy")
    @classmethod
    def max_autonomy_must_be_valid(cls, v: str | None) -> str | None:
        if v is not None and v not in _VALID_MAX_AUTONOMY:
            raise ValueError(
                f"max_autonomy must be null or one of {sorted(_VALID_MAX_AUTONOMY)}; got {v!r}"
            )
        return v

    @field_validator("source")
    @classmethod
    def source_must_be_valid(cls, v: str | None) -> str | None:
        if v is not None and v not in _VALID_AI_STEP_SOURCES:
            raise ValueError(
                f"source must be null or one of {sorted(_VALID_AI_STEP_SOURCES)}; got {v!r}"
            )
        return v

    @model_validator(mode="after")
    def kind_subtype_pair_must_be_valid(self) -> BlockCreate:
        # kind is already validated above; subtype pair validation happens here
        # (needs both fields) rather than on the subtype field alone — subtype
        # is a closed set, kind-aware (see AUTOMATION_BLOCK_VALID_SUBTYPES).
        validate_kind_subtype_pair(self.kind, self.subtype)
        if is_webhook_trigger(self.kind, self.subtype):
            validate_webhook_config(self.config)
        if is_chat_delivery(self.kind, self.subtype):
            validate_chat_delivery_config(self.config)
        if is_webhook_delivery(self.kind, self.subtype):
            validate_webhook_delivery_config(self.config)
        validate_ai_step_source_pairing(self.kind, self.subtype, self.source, self.source_skill_id)
        return self


class BlockUpdate(BaseModel):
    """Body for PATCH /api/admin/automation-blocks/{id}. All fields optional."""

    kind: str | None = None
    subtype: str | None = None
    display_name: str | None = None
    description: str | None = None
    config: dict[str, Any] | None = None
    parameter_schema: dict[str, Any] | None = None
    max_autonomy: str | None = None
    caps: dict[str, Any] | None = None
    enabled: bool | None = None
    # Optional visibility gate — send null to clear (make the block always visible).
    required_skill_id: UUID | None = None
    # ai_step Source mode — send null to clear. The
    # (kind, subtype)-aware pairing rule (required for ai_step, forbidden
    # otherwise) needs the block's EFFECTIVE state after the patch — same
    # reason subtype's own pair validation lives in
    # update_automation_block(), not here (see the note below).
    source: str | None = None
    source_skill_id: UUID | None = None

    @field_validator("kind")
    @classmethod
    def kind_must_be_valid(cls, v: str | None) -> str | None:
        if v is not None and v not in _VALID_KINDS:
            raise ValueError(f"kind must be one of {sorted(_VALID_KINDS)}; got {v!r}")
        return v

    @field_validator("display_name")
    @classmethod
    def display_name_not_empty(cls, v: str | None) -> str | None:
        if v is not None:
            v = v.strip()
            if not v:
                raise ValueError("display_name must not be empty")
        return v

    @field_validator("max_autonomy")
    @classmethod
    def max_autonomy_must_be_valid(cls, v: str | None) -> str | None:
        # Allow explicit null to clear the field.
        if v is not None and v not in _VALID_MAX_AUTONOMY:
            raise ValueError(
                f"max_autonomy must be null or one of {sorted(_VALID_MAX_AUTONOMY)}; got {v!r}"
            )
        return v

    @field_validator("source")
    @classmethod
    def source_must_be_valid(cls, v: str | None) -> str | None:
        # Allow explicit null to clear the field.
        if v is not None and v not in _VALID_AI_STEP_SOURCES:
            raise ValueError(
                f"source must be null or one of {sorted(_VALID_AI_STEP_SOURCES)}; got {v!r}"
            )
        return v

    # Note: subtype is no longer independently validated here (was "must not
    # be empty"). Pair validation (kind, subtype) needs the block's EFFECTIVE
    # kind/subtype after applying the patch, which requires the fetched row —
    # done in update_automation_block() (backend/services/automation_blocks.py),
    # not at the Pydantic layer. The (source, source_skill_id) pairing is the
    # same shape of problem and is validated in the same place, the same way.


class BlockedWriteTool(BaseModel):
    """One tool an AI step could call that the autonomy ceiling blocks —
    ``AutomationStepOut.blocked_write_tools`` and
    ``AutomationBlockOut.blocked_write_tools``. The composer names these
    next to the step's "writes — unavailable in automations" marker."""

    server: str = Field(description="The MCP server's name.")
    tool: str = Field(description="The MCP tool's name on that server.")
    via: Literal["skill", "persona"] = Field(
        description=(
            "Where the step gets the tool: 'skill' — the step's skill declares it; "
            "'persona' — the persona the step runs under attaches it."
        )
    )
    persona_name: str | None = Field(
        default=None,
        description=("For via='persona': the persona attaching the tool. NULL for via='skill'."),
    )
    mcp_server_id: UUID | None = Field(
        default=None, description="The tool's server id (matches an approval)."
    )
    approval: Literal["needs_approval", "approved", "per_enabler"] | None = Field(
        default=None,
        description=(
            "On a step of an employee's OWN automation, or of their instance of an "
            "admin blueprint, while the workspace allows automations to write: whether "
            "its owner approved this write tool for the step. 'per_enabler' on the admin's "
            "authoring view of a blueprint: no one approves it there - each employee who "
            'enables the blueprint approves it for their own instance (the "Writes" badge). '
            "NULL where writes are not available (the workspace switch is off): the tool is "
            "blocked."
        ),
    )


class AutomationBlockOut(BaseModel):
    """A block the user can select when composing an automation.

    Despite the name (kept for API stability), this is not action-only:
    ``GET /api/automations/blocks?kind=trigger`` returns trigger blocks too
    (added for the compose UI). ``kind``/``subtype`` let the caller tell
    them apart — e.g. filter to ``kind=trigger, subtype=webhook`` to offer a
    webhook option in the compose UI.
    """

    id: UUID
    kind: str
    subtype: str
    display_name: str
    description: str | None = None
    parameter_schema: dict[str, Any] = Field(default_factory=dict)
    max_autonomy: str | None = None
    default_item_cap: int | None = Field(
        default=None,
        description=(
            "For a for_each block: the admin-configured "
            "default per-run iteration cap, projected from config."
            "default_item_cap (coerced the same defensively-tolerant way "
            "the engine reads it for execution — a missing/malformed value "
            "reads as None here, exactly like the engine falls back to its "
            "own DEFAULT_AUTOMATION_LOOP_ITEM_CAP constant instead of "
            "crashing). NULL for every other block kind."
        ),
    )
    hard_ceiling: int | None = Field(
        default=None,
        description=(
            "For a for_each block: the admin-configured "
            "hard safety ceiling, projected from caps.hard_ceiling (same "
            "defensive coercion as default_item_cap above). NULL for every "
            "other block kind."
        ),
    )
    conversation_mode: str | None = Field(
        default=None,
        description=(
            "For a delivery block: the admin-configured "
            "conversation_mode ('per_run' | 'single'), projected from "
            "config.conversation_mode when it is one of those two valid "
            "values (see ConversationMode) — a missing or malformed value "
            "reads as None here, matching the runner's own absent-means-"
            "per_run fallback rather than echoing back a bad value. NULL "
            "for every other block kind, or when the config key is absent."
        ),
    )
    condition_operators: list[str] | None = Field(
        default=None,
        description=(
            "For a condition/expression block: the closed "
            "set of operator strings the engine accepts for its predicate "
            "(graph_runner.CONDITION_OPERATORS), sorted for a stable wire "
            "order — lets the composer's condition form populate an "
            "operator dropdown without hardcoding the vocabulary "
            "client-side. NULL for every other block kind."
        ),
    )
    blocked_write_tools: list[BlockedWriteTool] = Field(
        default_factory=list,
        description=(
            "(It was the boolean "
            "blocked_write_skill.) The tools this block's step would call that "
            "the read-only autonomy ceiling blocks, as far as the block alone "
            "says: the declared tools (via='skill') of the skill it dispatches "
            "(source_skill_id) and of its required_skill_id whose mutating is "
            "True OR NULL — the ceiling's own fail-safe predicate ('mutating is "
            "not False', agents/groups/base.py). The persona the step will run "
            "as is not known for a block nobody has placed yet, so its attached "
            "tools are not counted here; AutomationStepOut.blocked_write_tools "
            "counts them once the step is saved. Server-derived at "
            "response-build time, never a stored column. The runtime ceiling "
            "remains the actual boundary; this field only drives the block "
            "picker's disabled-row UI. Empty when the block blocks nothing."
        ),
    )

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Step output shape
# ---------------------------------------------------------------------------


class StepToolRef(BaseModel):
    """A tool by its server's id and its manifest name."""

    mcp_server_id: UUID
    mcp_tool: str


class StepToolAsk(BaseModel):
    """One tool a step of the owner's own automation could call that ASKS before
    running - its own "Ask before running" or the workspace default
    says so - and whether the owner has approved it for this step."""

    mcp_server_id: UUID
    server: str
    mcp_tool: str
    label: str
    approved: bool
    # What makes it need approval: it asks (the tool's own setting, or the workspace default),
    # or it only writes ("write": mutating or unclassified, no card in chat).
    reason: Literal["tool", "workspace", "write"]
    # The tool writes (mutating or unclassified) - an automation may call it only once approved.
    writes: bool = False
    # Where the step gets the tool: its skill declares it, or its persona attaches it.
    via: Literal["skill", "persona"] = "persona"


class StepToolAsksOut(BaseModel):
    """The tools of one automation step that ask before running, and which of
    them the owner approved for it. An unattended run refuses a tool
    that asks unless it is approved here. ``webhook_triggered``: the automation
    has a webhook trigger, so content from outside drives these tools - the
    builder says so when it asks. Empty ``tools`` for a step that cannot ask (an
    admin block, capped read-only; a step with no tool that asks)."""

    step_id: UUID
    tools: list[StepToolAsk]
    webhook_triggered: bool
    # True when at least one tool that asks is not approved: an unattended run of this
    # step will refuse it (the run still ends successfully; the model's answer and the
    # trace say so). The builder shows "Needs tool approval" from this on load.
    needs_approval: bool
    # The workspace lets automations write (Admin -> System). False: every
    # automation is read-only, approvals do nothing, and `needs_approval` is False.
    writes_allowed: bool = True


class StepToolApprovalsIn(BaseModel):
    """Body of ``PUT /api/automations/{id}/steps/{step_id}/tool-approvals``
    exactly the tools the owner approves for the step (the whole
     set; anything not listed is not approved). Each must be one of the step's
     tools that ask - else 422."""

    tools: list[StepToolRef] = []


class AutomationPersonalSkillOption(BaseModel):
    """One of the caller's PERSONAL skills an own automation's builder can
    offer in its "Your skills" group — the owner's
    enabled personal skills taught on the automation's persona. Never lists
    another user's skill."""

    skill_id: UUID
    display_name: str
    description: str | None = None
    block_id: UUID = Field(
        description=(
            "The generic personal-skill system block every such step "
            "points at — send it as GraphStepIn.block_id alongside "
            "personal_skill_id."
        )
    )
    parameter_schema: dict[str, Any] = Field(
        default_factory=dict,
        description="The step's params schema (the block's): a required 'prompt'.",
    )
    persona_id: UUID

    model_config = {"from_attributes": True}


class AutomationStepOut(BaseModel):
    id: UUID
    block_id: UUID
    personal_skill_id: UUID | None = Field(
        default=None,
        description=(
            "The PERSONAL skill this step runs — set only on a "
            "step of the owner's own automation whose block is the generic "
            "personal-skill system block (the skill is named by the step, "
            "never by a per-skill block). NULL on every other step, and on "
            "a broken personal-skill step (see personal_skill_deleted)."
        ),
    )
    personal_skill_deleted: bool = Field(
        default=False,
        description=(
            "True when this was a personal-skill "
            "step and the skill has since been deleted: the step stays, "
            "marked broken (the composer shows 'This skill was deleted. "
            "Replace or remove this step.'); the automation is paused and "
            "cannot be enabled, resumed or run until the step is fixed."
        ),
    )
    role: str
    position: int
    params: dict[str, Any] = Field(default_factory=dict)
    output_key: str | None = Field(
        default=None,
        description=(
            "the variable-namespace handle this step's output "
            "is exposed under (referenced elsewhere in the graph as "
            "'{output_key.path}'). NULL for a step that doesn't publish a "
            "variable — every legacy/back-compat automation keeps this NULL "
            "throughout. Unique per automation (DB-enforced — migration "
            "0077's grammar CHECK also rejects the reserved roots "
            "'trigger'/'each')."
        ),
    )
    container_step_id: UUID | None = Field(
        default=None,
        description=(
            "the id of the enclosing 'for_each' step, when "
            "this step is nested in a loop body. NULL for a top-level step "
            "(not nested in any loop). A step belongs to at most one "
            "container — single self-FK column, no multi-parent nesting."
        ),
    )
    next_run_at: datetime | None = Field(
        default=None,
        description=(
            "The scheduler cursor, scoped per "
            "TRIGGER step (was AutomationOut.next_run_at, automation-wide, "
            "before migration 0078). (migration 0094) "
            "this is the CALLER'S OWN instance-step cursor — "
            "automation_instance_steps.next_run_at — not a blueprint-wide "
            "value; two different owners of the same shared blueprint can see "
            "two different values here. Always NULL for a non-trigger-role "
            "step. NULL on a trigger step means event-driven (e.g. webhook) "
            "or not currently scheduled (disabled/paused_reconsent/error). "
            "The frontend derives an automation's 'Next run' by taking the "
            "earliest non-null value across its trigger step(s)."
        ),
    )
    delivery_conversation_id: UUID | None = Field(
        default=None,
        description=(
            "The CALLER'S OWN 'single'-mode delivery thread for "
            "this step (automation_instance_steps.delivery_conversation_id) — "
            "populated ONLY on a DELIVERY-role step using "
            "config.conversation_mode='single', NULL for every other role and "
            "for a 'per_run'-mode delivery step (each per_run delivery gets "
            "its own throwaway conversation instead, never stored here)."
        ),
    )

    @computed_field(  # type: ignore[prop-decorator]
        description=(
            "For a scheduled trigger step whose schedule is a "
            "cron, the plain-English summary ('Mondays at 09:00 (America/New_York)') "
            "from the same describer the schedule preview uses. NULL for any "
            "other step, for an interval_seconds schedule (it wins over cron, "
            "as in the scheduler) and when there is no cron."
        )
    )
    @property
    def schedule_summary(self) -> str | None:
        return scheduled_step_summary(self.role, self.params)

    blocked_write_tools: list[BlockedWriteTool] = Field(
        default_factory=list,
        description=(
            "The only preview field (the boolean blocked_write_skill is gone: "
            "blocked iff this list is non-empty). The tools this step could call that "
            "the read-only autonomy ceiling blocks: the declared tools of the step's skill "
            "(source_skill_id, and required_skill_id) whose mutating is not "
            "False (via='skill'), plus — for an AI step — the tools the persona "
            "the step runs as attaches that infer_mutating does not classify "
            "read-only (via='persona', named): for an admin blueprint the "
            "persona through which the caller reaches it, for an employee's own "
            "automation the caller's first connected, usable persona offering "
            "the step's skill (a free_prompt step: their first connected, usable "
            "persona). Server-derived at response-build time, never a "
            "stored column — it PREVIEWS what the ceiling will do; the runtime "
            "ceiling remains the actual boundary. Populated on every response "
            "for a SINGLE automation (create, get, resume, update, webhook "
            "rotate) — the LIST endpoint leaves it empty (it doesn't populate "
            "the graph)."
        ),
    )

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Graph output shapes — the Graph READ API. Raw projections of storage: the client (the Board)
# joins edges -> paths itself via (from_step_id, outcome_key) == (condition_step_id,
# outcome_key), rather than the server resolving path names/colors onto
# edges. Rationale of record: every server-derived copy of a stored
# fact is a place the two can diverge — the most instructive bug
# class (an outcome-key drift) was exactly that; keeping edges/paths raw
# means a rename/recolour stays a single-row mutation with nothing else to
# keep in sync.
# ---------------------------------------------------------------------------


class AutomationEdgeOut(BaseModel):
    """One edge of the automation DAG — a raw projection of ``automation_edges``.

    Board: computes path membership by traversing edges from a
    condition step. Canvas: draws these directly as bezier edges.
    """

    id: UUID
    from_step_id: UUID
    to_step_id: UUID
    outcome_key: str | None = Field(
        default=None,
        description=(
            "NULL for a plain (non-branch) edge. Set to an "
            "AutomationPathOut.outcome_key value for an edge leaving a "
            "condition step along a specific branch — join on "
            "(condition_step_id, outcome_key) to resolve that branch's "
            "name/color."
        ),
    )

    model_config = {"from_attributes": True}


class AutomationPathOut(BaseModel):
    """A condition step's named outcome ("branch") — a raw projection of
    ``automation_paths``. Feeds the composer's paths bar, card left-borders,
    and outcome chips. ``color`` comes straight from the stored column
    — never derived.
    """

    id: UUID
    condition_step_id: UUID
    outcome_key: str
    name: str
    color: str
    when: str = Field(
        description=(
            "Which boolean "
            "branch this path represents ('true' | 'false' — see "
            "backend.db.constants.PathWhen), pinned by migration 0080 "
            "(replaces the retired created_at/id positional convention). "
            "Previously only the engine read this column "
            "('AutomationPathOut does not expose when'); this field closes that gap as a "
            "raw projection like its siblings, so the PUT /graph and the "
            "when-mapping display can round-trip paths without re-deriving the mapping client-side."
        ),
    )

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Automation list / detail output
# ---------------------------------------------------------------------------


class WebhookCredentialOut(BaseModel):
    """One inbound ``trigger/webhook`` credential. A blueprint or
    automation may declare several webhook-trigger steps, each with its own credential.

    Earlier, a blueprint/automation was implicitly assumed to have at
    most one webhook-triggered credential worth showing, and every mint
    site (``enable_blueprint``, ``create_automation``, a graph save) picked
    the FIRST ``trigger/webhook`` step it found. A graph may in fact declare
    more than one ``trigger/webhook`` step (nothing in
    ``backend.automations.graph_validation`` forbids it — it never did);
    each one now mints its OWN row, independently rotatable
    (``POST .../webhook/rotate``/``POST .../instance/webhook/rotate`` both
    take an optional ``step_id`` query param to disambiguate — REQUIRED
    when more than one row exists, a 409 whose ``step_ids`` names every
    candidate). ``AutomationOut.webhooks`` carries one entry per row this
    automation/instance owns, ordered by the owning step's position (then
    a tiebreak — see that field's own docstring) so a mint/rotate
    response's list order always matches what a following GET would show
    for the same rows.

    ``step_id``/``step_name`` name WHICH trigger step this credential
    belongs to — steps have no name of their own (``AutomationStepOut``
    carries none), so ``step_name`` is the owning block's ``display_name``
    (e.g. "Webhook Trigger") as the closest stable per-credential label a
    UI can show.
    """

    step_id: UUID | None = Field(
        default=None,
        description=(
            "The trigger/webhook step this credential authenticates. NULL "
            "only for a legacy row that predates per-step "
            "credentials (migration 0076's one-time backfill could not "
            "always resolve one) — every row minted "
            "since then always carries one. A legacy NULL row still "
            "has its own stable identity for rotation purposes: when a "
            "409 (ambiguous rotate — more than one credential, no step_id "
            "given) lists it among its candidates, that entry is the "
            "row's OWN internal id rather than a step id it doesn't have "
            "— pass that value back as the rotate route's step_id query "
            "param to target it specifically; the route accepts either. "
            "Prefer `rotate_token` below over reimplementing this "
            "fallback client-side."
        ),
    )
    rotate_token: str = Field(
        description=(
            "The value to pass as the rotate route's "
            "`step_id` query param for THIS entry, always non-null: "
            "`step_id` when this row has one, else the row's OWN internal "
            "id (the same fallback token a 409's `step_ids` would name for "
            "a legacy row — see `step_id`'s own docstring). Sending this "
            "value back makes the ambiguous-rotate 409 unreachable from a "
            "caller that always rotates via this field: every entry in a "
            "given `webhooks` list already carries a distinct token, "
            "token or step id, so a per-row rotate is always unambiguous."
        )
    )
    step_name: str = Field(
        description="The owning step's block display_name — see this class's own docstring."
    )
    url: str = Field(
        description=(
            "Not secret — a CollHive-hosted URL. This alone cannot fire the "
            "automation; a caller still needs the secret/signature."
        )
    )
    auth_mode: str = Field(description="'token' or 'hmac'.")
    signature_header: str | None = Field(
        default=None, description="Populated only when auth_mode='hmac'."
    )
    secret: str | None = Field(
        default=None,
        description=(
            "The plaintext secret, returned EXACTLY ONCE — only on the "
            "response from the call that minted or rotated THIS row (e.g. "
            "enable/create mints every new webhook-trigger step's row at "
            "once, so more than one entry may carry a secret in that one "
            "response; a rotate mints exactly one). NULL on every other "
            "entry, and on every field of every entry on a plain get/list."
        ),
    )

    model_config = {"from_attributes": True}


class AutomationOut(BaseModel):
    id: UUID
    instance_id: UUID = Field(
        description=(
            "The CALLER'S OWN automation_instances.id — the "
            "row every mutation below (PATCH, resume, run, disable) actually "
            "writes. 'id' above is the BLUEPRINT's id (automations.id, == "
            "'blueprint_id' below) — the shared definition; two different "
            "owners of the same shared blueprint get two different "
            "instance_id values here for the identical 'id'."
        )
    )
    blueprint_id: UUID = Field(
        description=(
            "Same value as 'id' above, exposed under its own "
            "name for a client that already reads 'id' as the instance "
            "identity elsewhere (e.g. after GET /automations/blueprints) and "
            "needs an unambiguous field to enable/reference the shared "
            "definition by."
        )
    )
    display_name: str
    display_name_overridden: bool = Field(
        default=False,
        description=(
            "True when the employee gave their instance of an admin blueprint a "
            "name of its own (display_name is then that name); the UI offers 'Use the shared "
            "name' only while this is set."
        ),
    )
    persona_id: UUID | None = Field(
        default=None,
        description=(
            "The ONE persona an employee's own automation belongs "
            "to (chosen at create, immutable). NULL for an instance of an "
            "admin blueprint, which runs as the persona through which its "
            "owner reaches it (persona_automations)."
        ),
    )
    persona_name: str | None = Field(
        default=None,
        description="The name of persona_id's persona. NULL when persona_id is.",
    )
    needs_tool_approval: bool = Field(
        default=False,
        description=(
            "True when a step of this own automation has a tool needing its "
            "owner's approval (it writes, or asks before running) that is not approved. Always "
            "False while the workspace does not allow automations to write. For an instance "
            "of an admin blueprint it is the caller's own: an unapproved "
            "write tool of a step THEY run, never another enabler's. The page and the persona "
            "card show 'Needs tool approval'."
        ),
    )
    persona_reachable: bool = Field(
        default=True,
        description=(
            "False when this is an own automation "
            "whose persona the caller cannot reach right now (disconnected, "
            "disabled): the automation is dormant — kept, every run refused "
            "at start naming the persona only. The Automations screen shows "
            "it 'Paused: can't reach <persona>'. Always True for an "
            "admin-blueprint instance."
        ),
    )
    broken_steps: bool = Field(
        default=False,
        description=(
            "True when a personal-skill step of this "
            "automation lost its skill (see AutomationStepOut."
            "personal_skill_deleted). Computed on the list too, where steps "
            "are not populated."
        ),
    )
    enabled: bool
    status: str
    run_log_conversation_id: UUID | None = Field(
        default=None,
        description=(
            "The automation's run log - its read-only monitoring "
            "conversation (`automation_instances.conversation_id`) - when one "
            'exists; the automation\'s page links to it ("View run log").'
        ),
    )
    last_run_at: datetime | None = None
    last_error: str | None = Field(
        default=None,
        description=(
            "Why the automation last stopped. NULL when there is no "
            "error to report. A sanitized, human-readable string — never a raw "
            "exception (see backend/automations/runner.py's two-tier error "
            "discipline). Cleared on a successful run or a resume."
        ),
    )
    created_at: datetime
    updated_at: datetime
    steps: list[AutomationStepOut] = Field(default_factory=list)
    webhooks: list[WebhookCredentialOut] = Field(
        default_factory=list,
        description=(
            "A blueprint or automation may have several webhook "
            "triggers; one entry per trigger/webhook "
            "step's minted credential — a blueprint/automation may declare "
            "more than one such step, each independently rotatable. Empty "
            "ONLY for a scheduled (non-webhook) automation — populated on "
            "EVERY response that returns a full AutomationOut (create, "
            "get, list, PATCH, resume, rotate; PATCH/resume "
            "used to leave this empty, which used to leave this empty regardless of "
            "whether a webhook trigger existed). `secret` is populated "
            "only on the entry(ies) THIS response minted/rotated; every "
            "other entry — and every entry on a plain get/list/PATCH/"
            "resume — carries `secret=None`. Ordered by the "
            "owning step's position, then created_at, then id as a final "
            "tiebreak for two steps saved at the same position. Every "
            "mint/rotate/get/list response builds this list through the "
            "SAME ordering, so it is "
            "always identical to what a following GET would show for the "
            "same rows. This list is the "
            "ONLY way to read webhook-trigger credentials as of this "
            "response shape — the compat singular `webhook_url`/"
            "`webhook_secret`/`webhook_auth_type`/`webhook_signature_header` "
            "fields this list temporarily mirrored are retired now "
            "that the UI reads this list directly."
        ),
    )
    delivery_webhook_secret: str | None = Field(
        default=None,
        description=(
            "The OUTBOUND delivery webhook's CollHive-GENERATED "
            "signing secret, returned EXACTLY ONCE — only on the POST /api/automations "
            "response that mints it (a delivery/webhook automation). Unlike the "
            "inbound trigger webhook's `webhooks[].url`/`.auth_mode`/`.signature_header` "
            "(which are non-secret and populated on every response), ALL THREE "
            "delivery_webhook_* fields are NULL on every GET/list — there is no "
            "rotation endpoint yet (a documented follow-up), so there is no other "
            "response that would legitimately need to echo them. The user's "
            "receiver must be configured with this secret before the automation's "
            "next run — CollHive stores only the encrypted form after this response."
        ),
    )
    delivery_webhook_auth_type: str | None = Field(
        default=None,
        description=(
            "'token' or 'hmac' — populated ONLY alongside "
            "delivery_webhook_secret on the minting response (see that field's "
            "description for why this is NOT populated on GET/list, unlike the "
            "inbound `webhooks[].auth_mode`)."
        ),
    )
    delivery_webhook_signature_header: str | None = Field(
        default=None,
        description=(
            "Only populated (alongside delivery_webhook_secret, "
            "on the minting response) when delivery_webhook_auth_type='hmac' — the "
            "header name CollHive will send the computed HMAC-SHA256 signature in on "
            "every outbound delivery POST."
        ),
    )
    edges: list[AutomationEdgeOut] = Field(
        default_factory=list,
        description=(
            "The automation's DAG "
            "edges, RAW — a faithful projection of automation_edges, no "
            "server-side path/color join (see AutomationEdgeOut). The client "
            "joins edges->paths via (from_step_id, outcome_key) == "
            "(condition_step_id, outcome_key). Populated on every response for "
            "a SINGLE automation (create, get, resume, update, webhook "
            "rotate) — the LIST endpoint leaves this empty (the Board renders "
            "one automation at a time; keeps the list response lean)."
        ),
    )
    paths: list[AutomationPathOut] = Field(
        default_factory=list,
        description=(
            "The automation's "
            "condition-step outcomes ('branches'), RAW — feeds the composer's "
            "paths bar / card left-borders / outcome chips (see "
            "AutomationPathOut). Populated on every response for a SINGLE "
            "automation (create, get, resume, update, webhook rotate) — the "
            "LIST endpoint leaves this empty."
        ),
    )

    model_config = {"from_attributes": True}


# ---------------------------------------------------------------------------
# Blueprints — an admin-authored, published blueprint the
# caller may enable, and the response to enabling one.
# ---------------------------------------------------------------------------


class BlueprintOut(BaseModel):
    """An admin blueprint the caller can see — ``GET
    /api/automations/blueprints``.

    The listing predicate is "``published`` OR the caller already has an
    instance of it" (see ``list_available_blueprints``). It was once "a
    PUBLISHED admin blueprint" full stop, and unpublishing then silently
    dropped a still-running, still-enabled blueprint out of the listing
    entirely — an enabler could neither see nor manage (pause/disable) an
    automation that kept executing on schedule. So an unpublished blueprint
    with no instance of the caller's own is correctly invisible (nothing
    new to discover), but an unpublished blueprint the caller already
    enabled STAYS listed, with ``published: false`` so the UI can render
    "no longer offered" while leaving Pause/Disable reachable.
    ``enable_blueprint`` is UNCHANGED — it still 404s an unpublished
    blueprint (``_load_published_blueprint``) regardless of this listing,
    so nobody can newly enable one just because a prior enabler kept it
    visible for themselves.

    the persona link governs.** A published blueprint is
    listed only when a persona the caller is connected to (and may use)
    offers it (``persona_automations``); an instance the caller already
    has keeps its row listed after that persona goes away, with
    ``enableable: false`` and the reason "none of your personas offers this
    automation".

    Deliberately leaner than ``AutomationOut``: a blueprint the caller has
    not (yet) enabled has no instance state (no ``enabled``/``status``/
    ``last_run_at``/``last_error``/per-step ``next_run_at``) to report — only
    the shared DEFINITION. ``enabled_for_me``/``instance_id`` are the one
    per-caller fact this endpoint does carry (server-derived, never a stored
    column), so the UI can show "Enabled" vs. an "Enable" button without a
    second round trip.
    """

    id: UUID
    display_name: str
    created_at: datetime
    updated_at: datetime
    published: bool = Field(
        description=(
            "False means an admin has unpublished "
            "this blueprint — it only still appears here because the caller "
            "has their own instance of it (see this schema's own docstring); "
            "a caller with no instance never sees an unpublished row at all."
        )
    )
    enabled_for_me: bool = Field(
        description="True iff the caller already has their own instance of this blueprint."
    )
    instance_id: UUID | None = Field(
        default=None,
        description="The caller's own instance id, when enabled_for_me is True. NULL otherwise.",
    )
    enableable: bool = Field(
        default=True,
        description=(
            "False "
            "when ``published`` is false (enabling would 404 — see "
            "``enable_blueprint``), OR no persona the caller is "
            "connected to offers it — enabling would 409 — OR at least one of "
            "this blueprint's steps "
            "resolves to a DISABLED block (AutomationBlock.enabled=False) — "
            "enabling would 400 — OR a "
            "``library_skill`` ai_step step pins a skill no persona the caller "
            "is connected to offers (``check_skills_dispatchable_batch`` "
            "mirroring ``enable_blueprint``'s own skill-access check) — "
            "enabling would 409. "
            "Deliberately a FLAG, not an exclusion from this list: excluding "
            "the row entirely would also hide an ALREADY-enabled blueprint "
            "from the caller who enabled it before it was unpublished, "
            "before one of its blocks was disabled, or before the persona "
            "connection it relied on was removed — enableable=False lets the UI grey out "
            "the Enable action while leaving the row (and any existing "
            "enabled_for_me=True instance) visible and manageable. 'manageable' means the "
            "CLIENT must still offer a route to that instance even when enableable=False — see "
            "``AutomationBlueprintStrip``'s own docstring for the bug this "
            "closed (the pill was inert for an enabled_for_me row too)."
        ),
    )
    enableable_reason: str | None = Field(
        default=None,
        description=(
            "A short, human-readable reason the "
            "blueprint strip can show (as visible/AT-reachable text — e.g. "
            "via aria-describedby — never a title-only "
            "tooltip) when enableable=False: 'no longer offered by your "
            "admin' (unpublished), 'none of your personas offers this "
            "automation' (no connected persona offers it), "
            "'uses a step that's been disabled' (a "
            "disabled block), or 'uses a skill offered by the <persona> "
            "persona, which you're not connected to' / 'uses a skill that "
            "none of your personas offers' (a library_skill step's pinned "
            "skill isn't reachable for the caller; names the "
            "PERSONA, never the skill, mirroring enable_blueprint's own 409 "
            "wording). NULL whenever "
            "enableable is True; never populated otherwise."
        ),
    )
    steps: list[AutomationStepOut] = Field(
        default_factory=list,
        description=(
            "The blueprint's own steps, DEFAULT params (no instance overlay — "
            "the caller may not have one yet). next_run_at/"
            "delivery_conversation_id are always NULL here (those are "
            "per-instance state)."
        ),
    )
    edges: list[AutomationEdgeOut] = Field(default_factory=list)
    paths: list[AutomationPathOut] = Field(default_factory=list)
    persona_ids: list[UUID] = Field(
        default_factory=list,
        description=(
            "Every persona this blueprint is attached to "
            "(``persona_automations``, an ATTACHMENT — a blueprint may be "
            "attached to zero, one, or several personas). Lets the chat client "
            "show 'runs under · <persona>' for a shared blueprint the way the sidebar "
            "already shows a skill's persona affiliation. Empty for an "
            "unattached blueprint."
        ),
    )
    needs_tool_approval: bool = Field(
        default=False,
        description=(
            "True when the caller has enabled this blueprint and a step they "
            "run has a write tool they have not approved (an admin edit clears their approvals "
            "of the step it changed). Always False for a blueprint they have not enabled, and "
            "while the workspace does not allow automations to write."
        ),
    )

    model_config = {"from_attributes": True}


class BlueprintEnableRequest(BaseModel):
    """Body for ``POST /api/automations/blueprints/{id}/enable``. Per-step param overrides, keyed
    by the blueprint's own step id —
    a step absent from this map uses the blueprint's own default
    (``automation_steps.params``) as its instance-step's starting value.
    """

    params: dict[UUID, dict[str, Any]] = Field(
        default_factory=dict,
        description=(
            "step_id -> param overrides. Each step's EFFECTIVE params "
            "(the block default overlaid by this map's entry, if any) are "
            "validated against that step's own block.parameter_schema "
            "'required' list before the instance is created. A key not "
            "declared in that step's block.parameter_schema.properties is "
            "rejected (400) rather than silently accepted."
        ),
    )
    delivery_target_url: str | None = Field(
        default=None,
        description=(
            "REQUIRED (400 if "
            "missing) when the blueprint's own delivery step resolves to a "
            "'webhook' block — mirrors AutomationCreate.delivery_target_url "
            "exactly: SSRF-validated (validate_delivery_url), the caller's "
            "HTTPS URL CollHive will POST this INSTANCE's ai_step results to, "
            "signed with a secret minted for THIS instance alone (mint_"
            "delivery_webhook, instance_id-scoped — a second caller enabling "
            "the same blueprint supplies their own URL and gets their own "
            "secret). Ignored for any other delivery block (e.g. 'chat')."
        ),
    )


# ---------------------------------------------------------------------------
# Schedule sub-object (used in create and update)
# ---------------------------------------------------------------------------


class AutomationSchedule(BaseModel):
    """Schedule spec: provide ``interval_seconds`` or ``cron`` (decision 2026-11-17 — ``cron`` +
    ``timezone`` replace the retired ``daily_at``).

    ``cron``              — a 5-field cron expression (minute hour day-of-month
                            month day-of-week), e.g. ``0 9 * * 1`` for Mondays
                            at 09:00. Must parse and have a future occurrence.
    ``timezone``          — IANA zone name the cron is read in (default UTC);
                            only valid together with ``cron``.
    ``interval_seconds``  — fire every N seconds (≥ 60; the scheduler enforces
                            AUTOMATION_MIN_POLL_INTERVAL_SECONDS as a floor).
    ``jitter_seconds``    — optional spread of a cron schedule: each
                            run lands at a random second in
                            ``[occurrence, occurrence + jitter_seconds]``. Refused
                            with ``interval_seconds``.

    When both ``interval_seconds`` and ``cron`` are supplied,
    ``interval_seconds`` takes precedence (mirrors the scheduler's own
    _compute_next_run_at precedence).  When neither is supplied the request is
    rejected. A ``daily_at`` is refused (422) — BREAKING for callers that still
    send it.
    """

    cron: str | None = Field(
        default=None,
        max_length=MAX_CRON_LENGTH,
        description='5-field cron expression, e.g. "0 9 * * 1" (Mondays at 09:00).',
    )
    timezone: str | None = Field(
        default=None,
        max_length=MAX_TIMEZONE_LENGTH,
        description='IANA timezone the cron is read in, e.g. "America/New_York" (default UTC). '
        "Only with cron.",
    )
    interval_seconds: int | None = Field(
        default=None,
        description="Run every N seconds (minimum 60).",
        ge=60,
    )
    jitter_seconds: int | None = Field(
        default=None,
        strict=True,
        description=(
            "Optional, cron only: each run happens at a random time up to this many seconds "
            "after the cron time (e.g. cron '0 9 * * *' with 7200 runs sometime between 09:00 "
            "and 11:00). 60 to 43200, and smaller than the shortest gap between the cron's runs."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _refuse_daily_at(cls, data: object) -> object:
        if isinstance(data, dict) and "daily_at" in data:
            raise ValueError(DAILY_AT_RETIRED_MESSAGE)
        return data

    @model_validator(mode="after")
    def _validate_cron(self) -> AutomationSchedule:
        if self.timezone is not None and self.cron is None:
            raise ValueError("timezone is only valid together with cron.")
        if self.jitter_seconds is not None and (
            self.cron is None or self.interval_seconds is not None
        ):
            raise ValueError(
                "jitter_seconds (a random spread after the cron time) is only valid together "
                "with cron, not with interval_seconds."
            )
        if self.cron is not None:
            try:
                validate_cron_schedule(self.cron, self.timezone)
                if self.jitter_seconds is not None:
                    validate_jitter(self.cron, self.timezone, self.jitter_seconds)
            except CronScheduleError as exc:
                raise ValueError(str(exc)) from None
        return self


class SchedulePreviewRequest(BaseModel):
    """Body for POST /api/automations/schedule/preview."""

    cron: str = Field(max_length=MAX_CRON_LENGTH, description="5-field cron expression to preview.")
    timezone: str | None = Field(
        default=None,
        max_length=MAX_TIMEZONE_LENGTH,
        description="IANA timezone the cron is read in (default UTC).",
    )
    jitter_seconds: int | None = Field(
        default=None,
        description="Optional spread: preview each occurrence as a window.",
    )


class SchedulePreviewWindow(BaseModel):
    """One upcoming occurrence of a previewed schedule."""

    start: datetime = Field(description="The cron occurrence, UTC.")
    window_end: datetime | None = Field(
        default=None,
        description="With a spread, the latest the run can land (start + jitter_seconds), UTC; "
        "null for a fixed-time schedule.",
    )


class SchedulePreviewResponse(BaseModel):
    """What the editor shows for a cron + timezone: worked out by the same
    function the scheduler uses, so the two cannot disagree. ``valid=false``
    carries the reason in ``error`` and an empty ``next_runs`` (a bad schedule
    is a normal answer here, not an HTTP error)."""

    valid: bool
    error: str | None = None
    summary: str | None = Field(
        default=None, description='Plain English, e.g. "Mondays at 09:00 (America/New_York)".'
    )
    next_runs: list[datetime] = Field(
        default_factory=list,
        description="The next 3 occurrences, UTC (with a spread, each is its window's start).",
    )
    windows: list[SchedulePreviewWindow] = Field(
        default_factory=list,
        description="The same 3 occurrences with the end of each window.",
    )


# ---------------------------------------------------------------------------
# Create request
# ---------------------------------------------------------------------------


class AutomationCreate(BaseModel):
    """Body for POST /api/automations.

    Creates one automation with three steps:
      trigger  → the resolved trigger block (see ``trigger_block_id``) with
                 either schedule params (scheduled) or empty params (webhook).
      action   → the chosen action_block_id with action_params.
      delivery → the resolved delivery block (see ``delivery_block_id``) with
                 empty params.

    ``trigger_block_id`` (REQUIRED): the id of an enabled trigger block. There is no seeded-default
    fallback any more — ``get_seeded_trigger_block`` (a bare
    ``scalar_one_or_none()`` over "any enabled scheduled trigger block")
    had the identical single-row failure mode ``get_seeded_delivery_block``
    had (``MultipleResultsFound``, HTTP 500, the moment a second enabled
    ``trigger/scheduled`` block existed), so the caller now always names
    the block it means, the same way it always has for the ``trigger/
    webhook`` case. When the resolved block's ``subtype == 'scheduled'``,
    ``schedule`` is required (as before). Pass the id of an enabled
    ``trigger/webhook`` block to mint a webhook instead: ``schedule`` is
    ignored, ``next_run_at`` is left NULL, and the response carries a
    one-time entry in ``webhooks`` (``url`` + ``secret``, see
    ``AutomationOut`` — the pre-existing
    compat singular ``webhook_url``/``webhook_secret`` fields this
    docstring used to describe). A missing field is a 422 (Pydantic); an
    id that isn't a valid enabled trigger block the caller may use is a
    400 (``get_trigger_block_by_id`` — "the caller may use" is an
    enforced access check, not just enabled+kind: a
    block with a non-NULL ``required_skill_id`` that no persona the caller
    is connected to offers is rejected the same way, mirroring the visibility filter
    ``GET /api/automations/blocks`` already applies).

    ``action_block_id``: the id of an enabled action block the caller may
    use — same access-visibility rule as ``trigger_block_id``/
    ``delivery_block_id`` (``get_action_block``); a
    missing field is a 422 (Pydantic), an invalid or access-hidden id is a
    400.

    ``delivery_block_id`` (made REQUIRED):
    the id of an enabled ``kind=delivery`` block. There is no seeded-default
    fallback any more — ``get_seeded_delivery_block`` (a bare
    ``scalar_one_or_none()`` over "any enabled chat delivery block") raised
    ``MultipleResultsFound`` (HTTP 500) the moment a second one existed, so
    the caller now always names the block it means; a missing field is a
    422 (Pydantic), an id that isn't a valid enabled delivery block the
    caller may use is a 400 (``get_delivery_block_by_id`` — same
    enabled+kind check the pre-existing explicit-id path already used, plus
    the same access-visibility check as ``trigger_block_id`` above as well.
    Where the delivered message lands is governed by ``conversation_mode``.

    ``delivery_target_url``: required when the resolved
    delivery block is ``webhook`` — see that field's description. Mints an
    outbound signing secret returned once in the response
    (``delivery_webhook_secret``/``delivery_webhook_auth_type``/
    ``delivery_webhook_signature_header``).
    """

    display_name: str = Field(min_length=1, max_length=255)
    suffix_if_taken: bool = Field(
        default=False,
        description=(
            "Names are unique per employee (case and surrounding whitespace "
            "ignored) and a clash is a 409. With true, a taken name instead gets ' 2', "
            "' 3', ... appended: the starter flow's fallback when nothing was typed."
        ),
    )
    persona_id: UUID = Field(
        description=(
            "The persona this automation belongs to — one the "
            "caller is connected to and may use (enabled); anything else is "
            "a 400 that names nothing. Fixed for good: there is no field to "
            "change it on PATCH or on a graph save. Every AI step runs as "
            "this persona, and an action block whose skill the persona does "
            "not offer is refused."
        )
    )
    trigger_block_id: UUID = Field(
        description=(
            "ID of an enabled trigger block the caller may use. Required "
            "— there is no seeded-default fallback; the composer's block catalogue "
            "(GET /api/automations/blocks?kind=trigger) is the source of this id. A "
            "'scheduled' block requires 'schedule'; a 'webhook' block ignores it and "
            "mints a webhook instead."
        ),
    )
    action_block_id: UUID = Field(
        description=(
            "ID of an enabled action block the caller may use — access-hidden "
            "(a non-NULL required_skill_id none of the caller's personas offers) is "
            "rejected the same as unknown/disabled/wrong-kind."
        )
    )
    action_params: dict[str, Any] = Field(
        default_factory=dict,
        description="User-supplied params validated against the action block's parameter_schema.",
    )
    schedule: AutomationSchedule | None = Field(
        default=None,
        description=(
            "Required when the resolved trigger block is 'scheduled' (the default). "
            "Ignored when it is 'webhook'."
        ),
    )
    delivery_block_id: UUID = Field(
        description=(
            "ID of an enabled kind=delivery block the caller may use. Required "
            " — there is no seeded-default fallback; the composer's "
            "block catalogue (GET /api/automations/blocks?kind=delivery) is the "
            "source of this id."
        ),
    )
    delivery_target_url: str | None = Field(
        default=None,
        description=(
            "REQUIRED when the resolved delivery block is "
            "'webhook' (400 if missing) — the user-supplied HTTPS URL CollHive will "
            "POST the ai_step result to, signed. Validated by the SSRF guard "
            "(backend.automations.delivery_webhook.validate_delivery_url — "
            "https-only, rejects loopback/private/link-local/multicast/reserved "
            "resolved addresses, including the cloud metadata address); a rejected "
            "URL is HTTP 400. Ignored for any other delivery block (e.g. 'chat')."
        ),
    )

    @field_validator("display_name")
    @classmethod
    def display_name_trimmed(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("display_name must not be empty")
        return v


# ---------------------------------------------------------------------------
# Update request
# ---------------------------------------------------------------------------


class AutomationUpdate(BaseModel):
    """Body for PATCH /api/automations/{id}.

    All fields are optional.  Provide only the fields you want to change.
    Re-enabling a paused/disabled automation sets status=active and
    recomputes next_run_at from the existing trigger step's params.
    """

    # Renames (trimmed; blank is a 422; a name another of the caller's
    # automations already has — case and surrounding whitespace ignored — is a 409).
    display_name: str | None = Field(default=None, min_length=1, max_length=255)
    enabled: bool | None = None
    action_params: dict[str, Any] | None = None
    schedule: AutomationSchedule | None = None

    @field_validator("display_name")
    @classmethod
    def display_name_trimmed(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("display_name must not be empty")
        return v


# ---------------------------------------------------------------------------
# Instance update — PATCH /api/automations/blueprints/{id}/instance
#
# ---------------------------------------------------------------------------


class InstanceUpdateRequest(BaseModel):
    """Body for ``PATCH /api/automations/blueprints/{id}/instance`` — the caller's
    own instance-scoped twin of ``AutomationUpdate``, for a blueprint the caller merely ENABLED
    rather than authored. All fields optional; provide only what changes.

    Unlike ``AutomationUpdate`` (which is reachable only for a blueprint the
    caller themselves authored, and freely rewrites the shared blueprint
    STEP rows alongside the instance), every write this schema drives lands
    ONLY on the caller's own ``automation_instances``/
    ``automation_instance_steps`` rows — it NEVER touches ``automations``/
    ``automation_steps`` (the shared definition), because a shared blueprint
    may have N other enablers whose instances must not be corrupted by one
    caller's edit.

    - ``enabled``  — mirrors ``AutomationUpdate.enabled``: True on a
                     DISABLED instance sets status=active and recomputes
                     every trigger instance-step's next_run_at; False sets
                     status=disabled and clears every trigger instance-
                     step's next_run_at. **Not** the route for recovering
                     an ``error`` instance: the
                     code guards on ``not instance.enabled``, which is
                     already True for an errored instance (the runner
                     leaves ``enabled=True`` on error — only ``status``
                     moves to ``error``), so ``enabled: true`` against an
                     errored instance is a no-op here. Use
                     ``POST .../instance/resume`` instead.
    - ``params``   — step_id -> the FULL REPLACEMENT params for that
                     step's ``automation_instance_steps`` row (not merged
                     with the existing value). Validated against that
                     step's own block.parameter_schema 'required' list AND
                     'properties' key set (an undeclared key is 400),
                     exactly like ``BlueprintEnableRequest.params`` at
                     enable time. A step id absent from this map is left
                     untouched.
    - ``schedule`` — mirrors ``AutomationUpdate.schedule``: replaces every
                     TRIGGER step's instance-step params with the new
                     schedule and recomputes its next_run_at. Independent
                     of ``params`` — a trigger step named in BOTH is
                     resolved by ``schedule`` (processed second).
    - ``display_name`` — the caller's OWN name for this
                     automation, stored on the instance row only (the shared
                     blueprint's name is never touched). Omit to leave it;
                     ``null`` or a blank string clears it, and the
                     blueprint's name returns. Unique among the caller's
                     automations (409 on a clash).
    """

    enabled: bool | None = None
    params: dict[UUID, dict[str, Any]] | None = Field(
        default=None,
        description=(
            "step_id -> full replacement params for that INSTANCE step "
            "only — never the shared blueprint's own default. Validated "
            "against that step's block.parameter_schema exactly like "
            "BlueprintEnableRequest.params."
        ),
    )
    schedule: AutomationSchedule | None = None
    display_name: str | None = Field(default=None, max_length=255)

    @field_validator("display_name")
    @classmethod
    def display_name_trimmed(cls, v: str | None) -> str | None:
        """Trimmed; blank means "clear" (stored as NULL), like ``null``."""
        if v is None:
            return None
        return v.strip() or None


# ---------------------------------------------------------------------------
# Manual run ("Run now")
# ---------------------------------------------------------------------------


class AutomationRunRequest(BaseModel):
    """Optional body for POST /api/automations/{id}/run.

    Every field is optional — an omitted/empty body preserves the
    pre-existing behaviour exactly (single-trigger automations run
    implicitly; a multi-trigger automation still 400s on ambiguity).

    ``trigger_step_id`` lets the caller disambiguate which trigger step
    fired a manual run when the automation has more than one — the
    multi-trigger 400 pre-check (``run_automation_now``) accepts an explicit
    step instead of always erroring. The endpoint validates the step
    belongs to this automation and is ``role=trigger`` (422 otherwise)
    before ever starting a run. Multi-trigger *authoring* doesn't exist yet in
    the composer, so this is unreachable via today's UI — the backend accepts
    it now so the API doesn't have to grow a body param later.
    """

    trigger_step_id: UUID | None = Field(
        default=None,
        description=(
            "Which trigger step fired this manual run, when the automation "
            "has more than one trigger. Must belong to this automation and "
            "be role=trigger (422 otherwise). Omit for a single-trigger "
            "automation (implicit resolution, unchanged pre-existing "
            "behaviour)."
        ),
    )


class AutomationRunResponse(BaseModel):
    """202 body for POST /api/automations/{id}/run.

    The run itself executes in the background — this only confirms it started.
    """

    automation_id: UUID
    status: str = "started"


# ---------------------------------------------------------------------------
# Whole-graph save — PUT /api/automations/{id}/graph
# ---------------------------------------------------------------------------
#
# ``role``/``when`` are deliberately typed ``str`` here (not the
# ``StepRole``/``PathWhen`` StrEnums), matching this module's existing
# convention for ``AutomationBlockOut.kind``/``.subtype`` (plain str,
# validated by an explicit function). A field-level Pydantic enum would 422
# via FastAPI's own body-validation-error shape, bypassing
# ``GraphValidationIssue``'s step/edge/path addressing entirely — exactly the
# "field-addressable so the UI can pin errors to cards" property the validator needs
# for. ``backend.automations.graph_validation.validate_graph`` is what
# rejects an invalid value, as an ordinary addressable issue
# (``invalid_role``/``invalid_path_when``), not the request parser.


class GraphDeliveryWebhookIn(BaseModel):
    """The outbound-webhook target for a NEW ``delivery/webhook`` step in a
    whole-graph save payload.

    Only meaningful when this step is being INSERTED (its id is absent from
    the automation's currently-stored steps) and its resolved block is
    ``kind=delivery, subtype=webhook`` — ``save_automation_graph`` ignores it
    entirely for any other step (an existing delivery/webhook step keeps its
    stored sidecar untouched on resave, exactly like the inbound trigger
    webhook case; see ``_identity_and_mint_issues``). ``target_url`` is
    SSRF-validated the same way ``create_automation`` validates
    ``AutomationCreate.delivery_target_url`` (``validate_delivery_url``) —
    a rejected URL is a field-addressable 422 (``invalid_delivery_target_url``),
    not a 400, since this is inside the graph-save chokepoint.
    """

    target_url: str


class GraphStepIn(BaseModel):
    """One step in a whole-graph save payload.

    ``id`` is REQUIRED and always client-supplied (e.g. via
    ``crypto.randomUUID()`` in a future draft, which needs a stable
    per-step id for its own React state before Save exists anyway). The
    save endpoint decides what it MEANS by comparing it against the
    automation's currently stored step ids — this is the resolved reading of
    the record's "new steps id-less (server assigns)": the id a brand
    new step is ultimately stored under IS entirely the server's call (it
    simply accepts the client's proposed value as that new row's primary
    key, a plain UUID column with no sequence to violate), but the WIRE
    payload needs *some* stable token so ``edges``/``paths``/
    ``container_step_id`` can reference a brand new step within the SAME
    request — an id-less step could never be wired to anything.

      - id matches one of the automation's current stored step ids →
        UPDATE in place (role/position/params/output_key/container_step_id
        — never ``block_id``, see the endpoint's identity-abuse check).
        Sidecars (webhook credential), the scheduler cursor
        (``next_run_at``), and the delivery conversation
        (``delivery_conversation_id``) all key off this SAME id, so they
        survive untouched.
      - id matches nothing stored → INSERT a new step using this id as its
        primary key.
      - a stored step whose id is absent from the payload entirely →
        DELETED (cascades edges/paths/sidecars/contained body steps).

    ``delivery_webhook`` — see
    ``GraphDeliveryWebhookIn``. Optional on every step; only consulted for a
    NEW step whose resolved block is ``delivery/webhook``. Retires the
    ``unsupported_new_delivery_webhook_step`` restriction.
    """

    id: UUID
    block_id: UUID
    personal_skill_id: UUID | None = Field(
        default=None,
        description=(
            "For a step of the owner's own automation that runs "
            "a PERSONAL skill: the skill's id, with block_id the generic "
            "personal-skill system block (GET /api/automations/{id}/"
            "personal-skills returns both). Refused (422, "
            "'personal_skill_not_found') unless the skill is the caller's "
            "own and taught on the automation's persona — the same answer "
            "for another user's skill as for a missing one. Fixed on an "
            "existing step, like block_id."
        ),
    )
    role: str
    position: int = 0
    params: dict[str, Any] = Field(default_factory=dict)
    output_key: str | None = None
    container_step_id: UUID | None = None
    delivery_webhook: GraphDeliveryWebhookIn | None = None


class GraphEdgeIn(BaseModel):
    """One DAG edge in a whole-graph save payload.

    Edges carry no identity of their own pre-save (their only external
    identity is the ``(from_step_id, outcome_key)`` -> ``automation_paths``
    composite FK) — recreated wholesale every save, never diffed against
    the stored set.
    """

    from_step_id: UUID
    to_step_id: UUID
    outcome_key: str | None = None


class GraphPathIn(BaseModel):
    """One condition outcome ("branch") in a whole-graph save payload.

    Paths are recreated wholesale every save, same as edges — ``id`` is
    OPTIONAL and, when given, is used only so a
    ``GraphValidationIssue.path_id`` can point back at the exact payload row
    that has a problem (the future draft will hold real ids for paths
    loaded from a prior GET and client-generated ids for freshly-added
    ones, mirroring ``GraphStepIn.id``); it plays no role in identity
    preservation (paths have no sidecars/cursors to preserve). Omitted →
    the endpoint assigns a fresh id at insert time.

    ``color`` is OPTIONAL (locked decision): when absent, the endpoint
    auto-assigns one from the handoff's path-color palette, deterministic
    by the path's position within its condition's own list of paths in this
    payload.
    """

    id: UUID | None = None
    condition_step_id: UUID
    outcome_key: str
    name: str
    color: str | None = None
    when: str


class AutomationGraphSave(BaseModel):
    """Body for PUT /api/automations/{id}/graph.

    The client's complete draft graph — the whole-graph save reconciles the
    stored graph to match this exactly, inside ONE transaction, after
    validating it in full. See
    ``backend.api.automations.save_automation_graph`` for the reconciliation
    algorithm and ``backend.automations.graph_validation.validate_graph``
    for the validation rules.
    """

    steps: list[GraphStepIn] = Field(default_factory=list)
    edges: list[GraphEdgeIn] = Field(default_factory=list)
    paths: list[GraphPathIn] = Field(default_factory=list)
    version: datetime = Field(
        description=(
            "Optimistic concurrency token — must equal the automation's "
            "current updated_at (as returned by the last GET/PUT response) "
            "or the save is rejected with 409 Conflict without writing "
            "anything."
        )
    )


class GraphValidationEdgeRef(BaseModel):
    """Identifies the specific edge a ``GraphValidationIssue`` is about, by
    its natural ``(from_step_id, to_step_id, outcome_key)`` identity — an
    edge carries no stable id of its own pre-save (see ``GraphEdgeIn``)."""

    from_step_id: UUID
    to_step_id: UUID
    outcome_key: str | None = None


class GraphValidationIssue(BaseModel):
    """One finding from ``backend.automations.graph_validation.validate_graph``
    — also the shape of every entry in the 422
    response body's ``detail`` array for ``PUT /api/automations/{id}/graph``
    (see ``GraphValidationErrorResponse`` below for that envelope).

    Field-addressable by design: at most one of ``step_id``/``edge``/
    ``path_id`` is populated (a graph-wide issue, e.g. a cycle spanning
    several steps, may set none of them) so the UI can pin each finding to
    the offending card/edge/outcome-chip instead of showing an
    undifferentiated error list. ``code`` is a STABLE machine key (documented
    in ``graph_validation.py``'s module docstring; never renamed/reused once
    shipped) — the UI may key off it for icons/copy, so treat it as part of
    the API contract. ``message`` is a human-readable summary safe to
    display verbatim.
    """

    code: str
    message: str
    step_id: UUID | None = None
    edge: GraphValidationEdgeRef | None = None
    path_id: UUID | None = None

    model_config = {"from_attributes": True}


class GraphValidationErrorResponse(BaseModel):
    """422 response envelope for ``PUT /api/automations/{id}/graph``.

    Declared purely so ``GraphValidationIssue`` reaches ``packages/types``
    via codegen — the endpoint itself never constructs this model. It
    documents the shape FastAPI/Starlette's default exception handler
    already produces for ``raise HTTPException(422, [issue.model_dump(...)
    for issue in issues])``: any non-``None`` ``HTTPException.detail`` is
    serialised verbatim as ``{"detail": <that value>}``, so a ``list[...]``
    detail becomes exactly ``{"detail": [...]}`` — this schema mirrors that
    envelope, it doesn't change it.
    """

    detail: list[GraphValidationIssue]


class GraphValidateResponse(BaseModel):
    """Response for ``POST /api/automations/{id}/graph/validate``.

    Always returned with HTTP 200 — ``issues`` is exactly the
    ``GraphValidationIssue`` list ``save_automation_graph``'s 422 ``detail``
    would carry for this SAME payload against this SAME automation's
    currently-stored state, because both endpoints call the identical shared
    helper (``backend.api.automations._compute_full_graph_issues``) — they
    cannot drift apart. An empty list means the payload would save cleanly
    right now.
    """

    issues: list[GraphValidationIssue] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# GET /api/automations/deliveries
# ---------------------------------------------------------------------------


class AutomationDeliveryOut(BaseModel):
    """One row of ``GET /api/automations/deliveries`` — feeds the chat's
    delivery-thread strip (the sidebar's Deliveries section it once backed): one entry
    per executed ``delivery/chat`` dispatch, newest first.

    Ownership-scoped identically to every other ``/api/automations`` read
    (``backend.services.automation_deliveries.list_recent_deliveries`` joins
    through the CALLER'S OWN ``automation_instances`` — another user's
    delivery is never reachable, not merely hidden by the client).

    ``id`` is the underlying ``automation_run_deliveries`` row's own id —
    stable per (run, delivery step, conversation) triple, safe as a React
    list key.

    ``persona_id`` is the FIRST persona (by ``persona_automations.created_at``)
    this delivery's blueprint is attached to, or ``None`` when it isn't
    attached to any — the chat resolves the full persona (name/icon) from
    its own already-fetched ``GET /api/personas`` list rather than this
    endpoint re-serialising it. A blueprint attached to more than one
    persona surfaces only the first; there is exactly one avatar slot to
    fill and no ordering signal beyond attachment recency.

    ``run_at`` is the delivering run's ``started_at`` — what the chat
    formats as the run time on the delivery-thread strip.

    ``message_count`` is ``count(messages WHERE conversation_id = this
    delivery's conversation AND automation_run_id = this delivery's run)``
    — the messages THIS run posted to THIS conversation, not the
    conversation's lifetime total (which would overcount a reused
    ``single``-mode delivery thread that has received more than one run).

    ``run_id``/``status``/``token_usage`` — the
    delivering run's own id and its ``automation_runs.status``/
    ``.token_usage`` (see ``AutomationRunStatus`` for the closed value set),
    added so the chat shell's delivery-thread view
    can render the run divider (persona, run time, status) without a second
    round trip. ``status`` is never ``running`` here in practice — a run
    that hasn't closed yet has posted no ``delivery/chat`` message and so
    has no ``automation_run_deliveries`` row to surface — but the field is
    typed as the plain ``AutomationRunStatus`` string, not narrowed, since
    nothing here enforces that invariant structurally.

    ``automation_id``/``instance_id`` are the delivering
    BLUEPRINT's own id (``AutomationInstance.blueprint_id``) and the
    CALLER's own instance id (``AutomationInstance.id`` — the SAME id
    ``EmployeePersonaAutomation.id`` uses, see that schema's own docstring)
    — ``automation_id`` is the blueprint id the delivery-thread strip's
    "view automation" link uses; ``instance_id`` is the caller's own
    instance id, kept for joining against ``EmployeePersonaAutomation.id``.
    The strip itself matches a delivery by ``conversation_id``.
    """

    id: UUID
    conversation_id: UUID
    run_id: UUID
    automation_id: UUID
    instance_id: UUID
    persona_id: UUID | None = None
    display_name: str
    run_at: datetime
    message_count: int
    status: str
    token_usage: dict | None = None


# ---------------------------------------------------------------------------
# Run history — GET /api/automations/{id}/runs
# ---------------------------------------------------------------------------


class AutomationRunOut(BaseModel):
    """One row of ``GET /api/automations/{id}/runs`` —
    backs the automation instance view's "Recent runs" table, newest first.

    Ownership-scoped identically to every other instance-scoped read here:
    resolved via the CALLER's OWN ``load_own_instance`` — another user's
    run history is never reachable, not merely hidden by the client.

    Unlike ``GET /api/automations/deliveries`` (one row per
    ``automation_run_deliveries`` — a single run that both delivered and
    then later failed writes TWO delivery rows), this endpoint lists ``automation_runs`` rows
    directly: exactly ONE row per run, and ``status`` is already that run's
    own single terminal (or in-flight) value — the "worst status" a run
    can show is simply its own ``status``, with nothing to merge.

    ``conversation_id`` is the MOST RECENT (by
    ``automation_run_deliveries.created_at``) delivery thread this run
    produced, or ``None`` when the run produced no chat delivery at all
    (a delivery/webhook-only or monitoring-only automation, or a run that
    failed before reaching any delivery step). For the double-delivery
    case (a run that delivered successfully and then failed later in the
    same graph), this is the LATER of the two conversations — the failure
    thread, written after the success thread — since that is where the
    run's own final ``status``/reason actually lives; "open thread ›"
    should not land the user on a thread that looks fine when the run
    itself did not end that way.
    """

    id: UUID
    trigger: str
    started_at: datetime
    finished_at: datetime | None = None
    status: str
    error: str | None = None
    token_usage: dict | None = None
    conversation_id: UUID | None = None
    # How many of the run's AI steps ended on the
    # model's output limit (their partial output flowed on). Above zero, the
    # Recent runs row shows a "cut off" warning.
    cut_off_steps: int = 0
    # ↻ Retry / Continue of a FAILED run, decided by the server
    # (``backend.services.automation_run_actions``) — the client renders them.
    # ``can_retry``: the run's state is still stored (retryable failure, under
    # 7 days). ``can_continue``: also its failed AI step made a tool call and
    # the graph was not edited since. ``wrote``: the run already made a write
    # (a delivery, a mutating tool) — Retry asks first; ``wrote_tools`` names
    # them (``"<tool> (<server>)"``, ``"chat delivery"``, ``"webhook delivery"``).
    can_retry: bool = False
    can_continue: bool = False
    wrote: bool = False
    wrote_tools: list[str] = []
    # The run this one retried / continued (null on every other run).
    retry_of_run_id: UUID | None = None
    continue_of_run_id: UUID | None = None
