"""Mutating Admin Control tool over the System Config domain.

One ``mutating=True`` tool, a thin adapter over the write service
(``backend.services.system_config``) — this module reimplements NO write
logic itself. Routed through ``wrapper.run_admin_tool``'s confirm gate
(never invoked directly): the call is BLOCKED until an explicit admin
``approved=True`` decision, whether that comes from a ``confirm_cb``
round-trip (the WS transport, ``backend.api.admin.agent_ws``) or
(non-interactive callers only) ``confirmed=True`` passed directly.

``ServiceError`` subclasses raised by the service (``NotFoundError`` /
``ValidationError``) are NOT caught here — the wrapper's step 3 already
maps any ``ServiceError`` to a clean ``error`` ``AdminToolResult``, so
catching it again here would be redundant.

Input model
-----------
``update_system_config`` reuses ``SystemConfigPatch`` directly (identical
shape to the REST body) — no adapter needed, because ``system_config`` is a
singleton row (no id to flatten alongside the patch, unlike
``update_model``/``update_skill``) and carries no secrets (see
``backend/services/system_config.py``'s module docstring — this is
deliberately NOT true of ``tenant_config``'s write tool, which excludes its
OIDC/deployment fields; see ``tenant_config_write.py``).
"""

from __future__ import annotations

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage, models_route
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.db.constants import SystemModelSetting
from backend.schemas.system_config import SystemConfigPatch, SystemConfigResponse
from backend.services.actor import Actor
from backend.services.system_config import update_system_config as _update_system_config


class UpdateSystemConfigResult(SystemConfigResponse):
    """The updated config plus the page the panel lands on (``route``)."""

    route: str


def route_for(fields: set[str]) -> str:
    """Where the admin sees what a patch changed: Admin → Models, on the tab of the first model
    setting (in ``SystemModelSetting`` order) the patch touches, else
    System."""
    for setting in SystemModelSetting:
        if f"{setting}_models" in fields:
            return models_route(setting)
    return ADMIN_PAGE_ROUTES[AdminPage.SYSTEM]


@admin_tool(
    name="update_system_config",
    mutating=True,
    input_model=SystemConfigPatch,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "Update the platform's system configuration: model settings "
        "(supervisor/admin_agent/title_generator/guard/summary/prompt_improvement: each "
        "ONE ordered "
        "<name>_models list, entry 1 the first choice, whose entries are "
        '{"model_id": <id>} or {"chain_id": <model chain id>} — a chain '
        "expands to its models in order; a list sent "
        "replaces the current one and [] clears it), chat-policy fields, "
        'tool_error_policy, ask_before_tool (which tools on "Default" ask the '
        "employee to Approve or Decline before they run in chat: write_tools = every "
        "tool not known to be read-only, unclassified included (the shipped default); "
        "destructive_only = only tools marked destructive; never; a single tool's own "
        "setting, set with set_tool_ask_mode, wins over it), update channel, "
        "offline/maintenance mode, environment_max_sandboxes_total (the most "
        "execution-environment sandboxes running at once across all environments, "
        "1 to 1000), chat_user_running_turns_limit (the most chat turns one user "
        "may have running at once across their conversations, 1 to 100; extra "
        "turns wait queued), chat_max_personas_per_turn (the most personas that may "
        "answer ONE chat turn, each in its own bubble, 1 to 10, default 3; 1 turns "
        "chaining off so one persona answers), history_max_tokens (the most estimated tokens of "
        "conversation history any model call of a chat turn may carry, a whole "
        "number above 0, default 16000; each call is also trimmed to its own "
        "model's context window), summarise_older_messages (true by default: when a "
        "call cannot carry every message, the older ones are summarised into a "
        "rolling summary instead of being forgotten; the writer is the summary "
        "model list, else the answering persona's), summary_max_tokens (the most "
        "tokens that summary may take, a whole number above 0, default 2000), "
        "automations_allow_writes (true by default: an employee may approve write "
        "tools for an AI step of their own automation; false makes every "
        "automation read-only again, approvals kept but doing nothing), "
        "push_notifications_enabled (true by default: phone and desktop notifications "
        "from the installed chat; false sends none and hides the chat's Notifications "
        "item, devices already registered stay but are unused). "
        "Only the fields you provide are changed; "
        "omitted fields are left as-is. MUTATING — this call is blocked "
        "until the admin explicitly confirms it in the panel; if declined, "
        "nothing is changed."
    ),
)
async def update_system_config(
    args: SystemConfigPatch, *, actor: Actor
) -> UpdateSystemConfigResult:
    config = await _update_system_config(actor, args)
    return UpdateSystemConfigResult(
        **config.model_dump(), route=route_for(set(args.model_fields_set))
    )
