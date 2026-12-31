"""Read-only Admin Control tool over the System Config domain.

Mirrors ``backend/admin_agent/tools/llm_models.py`` — this domain's read
tool. Calls the shared service layer (``backend/services/system_config.py``)
— never reimplements admin logic — and is ``mutating=False``, so the
confirm-gate in ``wrapper.run_admin_tool`` is a no-op for it in practice.

``system_config`` is a singleton row — there is no id parameter, unlike the
collection-shaped domains (``llm_models``/``skills``/``rbac``). No secrets
live on this table (see ``system_config_write.py``'s module docstring).
"""

from __future__ import annotations

from pydantic import BaseModel

from backend.admin_agent.tools.registry import admin_tool
from backend.schemas.system_config import SystemConfigResponse
from backend.services.actor import Actor
from backend.services.system_config import get_system_config as _get_system_config_service


class GetSystemConfigInput(BaseModel):
    """No parameters — there is exactly one system_config row."""


@admin_tool(
    name="get_system_config",
    mutating=False,
    input_model=GetSystemConfigInput,
    description=(
        "Get the platform's system configuration: model settings "
        "(supervisor/admin_agent/title_generator/guard/summary/prompt_improvement: each "
        "ONE ordered "
        "<name>_models list of models and model chains, entry 1 the first "
        "choice; empty = not set), "
        "chat-policy fields, tool_error_policy, ask_before_tool, "
        "automations_allow_writes, push_notifications_enabled, update channel, "
        "offline/maintenance mode. No secrets are stored here. Read-only."
    ),
)
async def get_system_config(args: GetSystemConfigInput, *, actor: Actor) -> SystemConfigResponse:
    return await _get_system_config_service()
