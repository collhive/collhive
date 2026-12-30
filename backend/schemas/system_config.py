"""Pydantic schemas for the admin System Config API (System Config domain).

Moved out of ``backend/api/admin/system.py`` (behavior-preserving refactor)
so the shared service layer (``backend.services.system_config``) and the
REST adapter — and the Admin Control MCP tools
(``backend/admin_agent/tools/system_config.py`` /
``system_config_write.py``) — can all import them without a circular
import. Mirrors ``backend/schemas/llm_models.py``'s shape/structure exactly.
Class names are preserved verbatim from the pre-refactor inline versions
(``SystemConfigPatch``, ``SystemConfigResponse``) so the OpenAPI component
names — and therefore the generated TypeScript types — are byte-identical;
this is a pure move, not a schema-shape change.

``system_config`` is a singleton (one row, ``CHECK (id = 1)``) with no
secrets — every field here is safe to surface through the Admin Control
tool loop (see ``system_config_write.py``'s ``update_system_config`` tool,
which reuses ``SystemConfigPatch`` directly, unlike ``tenant_config``'s tool
which must exclude its OIDC/deployment fields).

These schemas are serialised to OpenAPI / TypeScript via the codegen
pipeline: fastapi export-openapi -> packages/types/schema/openapi.json ->
@hey-api/openapi-ts -> packages/types/generated/. Never hand-edit the
generated output — change these Pydantic models instead.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from backend.constants import (
    CHAT_MAX_PERSONAS_PER_TURN_MAX,
    CHAT_MAX_PERSONAS_PER_TURN_MIN,
    CHAT_USER_RUNNING_TURNS_LIMIT_MAX,
    CHAT_USER_RUNNING_TURNS_LIMIT_MIN,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX,
    ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN,
    HISTORY_MAX_TOKENS_MAX,
    HISTORY_MAX_TOKENS_MIN,
    SUMMARY_MAX_TOKENS_MAX,
    SUMMARY_MAX_TOKENS_MIN,
)
from backend.db.constants import AskBeforeTool, ToolErrorPolicy, UpdateChannel
from backend.schemas.model_settings import ModelListEntry


class SystemConfigPatch(BaseModel):
    # Four model settings: each ONE ordered list
    # ``<setting>_models`` (models and chains, entry 1 the first choice,
    # ``backend.services.model_settings``). A list is written whole: a list
    # replaces it, ``[]``/``null`` clears it (the setting is then unset),
    # omitted leaves it.
    supervisor_models: list[ModelListEntry] | None = None
    admin_agent_models: list[ModelListEntry] | None = None
    title_generator_models: list[ModelListEntry] | None = None
    guard_models: list[ModelListEntry] | None = None
    # The "Conversation summary" list; empty = the answering
    # persona's own list writes the summary.
    summary_models: list[ModelListEntry] | None = None
    # The "Prompt improvement" list; empty = the Improve my prompt button is offered nowhere.
    prompt_improvement_models: list[ModelListEntry] | None = None
    update_channel: UpdateChannel | None = None
    offline_mode: bool | None = None
    maintenance_mode: bool | None = None
    maintenance_message: str | None = None
    chat_policy_enabled: bool | None = None
    chat_policy_whitelist: str | None = None
    chat_policy_blacklist: str | None = None
    chat_policy_refusal_message: str | None = None
    tool_error_policy: ToolErrorPolicy | None = None
    # Which tools on "Default" ask the employee before they run in
    # chat - write_tools | destructive_only | never. ``null`` leaves it unchanged.
    ask_before_tool: AskBeforeTool | None = None
    # "Allow automations to write" - off makes every automation read-only
    # (approvals kept but inert). ``null`` leaves it unchanged.
    automations_allow_writes: bool | None = None
    # "Phone and desktop notifications" - off sends nothing and hides the chat's Notifications
    # item (subscriptions stay, unused). ``null`` leaves it unchanged.
    push_notifications_enabled: bool | None = None
    # Decision 2026-10-14: the most execution-environment
    # sandboxes running at once, across every environment. The bounds are
    # checked here — the REST body and the Admin Assistant's
    # `update_system_config` share this model — and again by the service
    # (`backend.services.system_config.validate_environment_max_sandboxes_total`)
    # and a DB CHECK. ``null`` leaves it unchanged.
    environment_max_sandboxes_total: int | None = Field(
        default=None,
        ge=ENVIRONMENT_MAX_SANDBOXES_TOTAL_MIN,
        le=ENVIRONMENT_MAX_SANDBOXES_TOTAL_MAX,
    )
    # The most chat turns one user may have running at
    # once across their conversations; a turn over it waits queued. Bounds
    # checked here and by the service (`validate_chat_user_running_turns_limit`)
    # and a DB CHECK. ``null`` leaves it unchanged.
    chat_user_running_turns_limit: int | None = Field(
        default=None,
        ge=CHAT_USER_RUNNING_TURNS_LIMIT_MIN,
        le=CHAT_USER_RUNNING_TURNS_LIMIT_MAX,
    )
    # The most personas that may answer ONE chat turn, each in its own bubble (1 = a turn is
    # answered by one persona). Bounds checked here, by the service
    # (`validate_chat_max_personas_per_turn`) and a DB CHECK. ``null`` leaves it unchanged.
    chat_max_personas_per_turn: int | None = Field(
        default=None,
        ge=CHAT_MAX_PERSONAS_PER_TURN_MIN,
        le=CHAT_MAX_PERSONAS_PER_TURN_MAX,
    )
    # The most estimated tokens of conversation history any model
    # call of a chat turn may carry (a cost cap; each call is also fitted to its
    # model's context window). Must be positive - checked here and by the
    # service (`validate_history_max_tokens`) and a DB CHECK. ``null`` leaves
    # it unchanged.
    history_max_tokens: int | None = Field(
        default=None, ge=HISTORY_MAX_TOKENS_MIN, le=HISTORY_MAX_TOKENS_MAX
    )
    # Summarise the messages a call cannot carry (the rolling
    # summary), and the most tokens the summary may take. ``null`` leaves
    # either unchanged; the cap is checked here, by the service
    # (`validate_summary_max_tokens`) and a DB CHECK.
    summarise_older_messages: bool | None = None
    summary_max_tokens: int | None = Field(
        default=None, ge=SUMMARY_MAX_TOKENS_MIN, le=SUMMARY_MAX_TOKENS_MAX
    )


class SystemConfigResponse(BaseModel):
    id: int
    platform_version: str
    update_channel: UpdateChannel
    offline_mode: bool
    supervisor_models: list[ModelListEntry]
    admin_agent_models: list[ModelListEntry]
    title_generator_models: list[ModelListEntry]
    guard_models: list[ModelListEntry]
    summary_models: list[ModelListEntry]
    prompt_improvement_models: list[ModelListEntry]
    last_migration: str | None
    maintenance_mode: bool
    maintenance_message: str | None
    chat_policy_enabled: bool
    chat_policy_whitelist: str | None
    chat_policy_blacklist: str | None
    chat_policy_refusal_message: str | None
    tool_error_policy: ToolErrorPolicy
    ask_before_tool: AskBeforeTool
    automations_allow_writes: bool
    push_notifications_enabled: bool
    environment_max_sandboxes_total: int
    chat_user_running_turns_limit: int
    chat_max_personas_per_turn: int
    history_max_tokens: int
    summarise_older_messages: bool
    summary_max_tokens: int
    updated_at: datetime

    model_config = {"from_attributes": True}
