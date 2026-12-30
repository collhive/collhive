"""The Admin Control tool for any model setting (one
list per setting).

Six settings share one shape — ONE ordered model list whose entries are each
a model or a chain; entry 1 is the first choice: the Supervisor, the Admin
Assistant, the title generator and the chat-policy guard (``system_config``),
each persona, and each skill's model override. The reuse requirement
asks for ONE tool shape for setting any of them, going through the same
service function as the API.

**Shape: one tool, ``set_model_setting``, with a ``setting`` discriminator**
(``supervisor`` / ``admin_agent`` / ``title_generator`` / ``guard`` /
``persona`` / ``skill``; ``owner_id`` names the persona or skill). Chosen
over one tool per owner because the input is identical for all six — six
near-copies would differ only in which update they call, and the assistant
would have six descriptions of the same rules to keep straight. The
handler dispatches to the owner's own update service —
``update_system_config`` / ``update_persona`` / ``update_skill``, exactly
what each REST PATCH calls — with only the list field set. Each of those
runs the one shared validation, ``backend.services.model_settings.validate``,
then ``persist``, and writes its own ``audit_admin_actions`` row. So this
module re-implements no rule: the validation (unknown model or chain, an
entry twice, an empty persona list) and an owner's own refusals all come from
the shared path, and their ``ValidationError`` message is the tool's refusal.

The persona and skill tools (``update_persona`` / ``update_skill``) and
``update_system_config`` still accept the same list field — this tool is
the one place the assistant can set any setting without knowing each
owner's field names.

On success the panel navigates to the page that shows the change: a persona
to Personas, a skill to Skills, a system setting to Models ON THAT SETTING'S
TAB (``?tab=<setting>``).

Confirm gate: ``mutating=True``, so ``wrapper.run_admin_tool`` blocks the
call until the admin approves it, and marks the turn ``mutating_executed``
once it runs (the Admin Assistant never re-runs a
turn after a write).
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from backend.admin_agent.tools.navigation import ADMIN_PAGE_ROUTES, AdminPage, models_route
from backend.admin_agent.tools.registry import Ref, UiEffect, admin_tool
from backend.db.constants import SystemModelSetting
from backend.schemas.model_settings import ModelListEntry
from backend.schemas.personas import PersonaPatch
from backend.schemas.skills import SkillUpdate
from backend.schemas.system_config import SystemConfigPatch
from backend.services.actor import Actor
from backend.services.errors import ValidationError
from backend.services.personas import update_persona as _update_persona
from backend.services.skills import update_skill as _update_skill
from backend.services.system_config import update_system_config as _update_system_config

ModelSettingName = Literal[
    "supervisor",
    "admin_agent",
    "title_generator",
    "guard",
    "summary",
    "prompt_improvement",
    "persona",
    "persona_check",
    "skill",
]

_OWNED = ("persona", "persona_check", "skill")


class SetModelSettingInput(BaseModel):
    """Which setting, and its whole new list."""

    setting: ModelSettingName
    # The persona's or skill's id; required for those two, refused otherwise.
    owner_id: UUID | None = None
    models: list[ModelListEntry]


def _result(args: SetModelSettingInput, models: list[ModelListEntry], route: str) -> dict[str, Any]:
    return {
        "setting": args.setting,
        "owner_id": str(args.owner_id) if args.owner_id is not None else None,
        "models": [e.model_dump(mode="json") for e in models],
        # What the panel navigates to on success (``on_success_ui``).
        "route": route,
    }


@admin_tool(
    name="set_model_setting",
    mutating=True,
    input_model=SetModelSettingInput,
    on_success_ui=UiEffect(navigate=Ref("result.route")),
    description=(
        "Set one model setting's ordered model list. "
        "setting: supervisor, admin_agent, title_generator, guard, summary or "
        "prompt_improvement (the system settings; an empty prompt_improvement list "
        "switches Improve my prompt off for everyone), persona, persona_check (a "
        "persona's Answer check "
        "list: the models that review an answer the persona wrote) or skill "
        "(a skill's model override) — "
        "for persona, persona_check and skill also pass owner_id (the "
        "persona's or skill's id). models: the WHOLE ordered list, tried in order — entry 1 is the "
        "first choice, the rest are used when the earlier ones fail; each "
        'entry is {"model_id": <id>} or {"chain_id": <model chain id>} (a '
        "chain expands to its models in order, so a chain as entry 1 means "
        "its models first, then the rest of the list), each at most once. "
        "It replaces the current list and [] clears it (the system settings, "
        "a skill's override and a persona's Answer check list may be empty — "
        "a skill then uses its persona's list, and a persona with an empty "
        "Answer check list offers no answer check; a persona's own list needs "
        "at least one). Use "
        "get_system_config / get_persona / get_skill to read the current "
        "setting, list_model_chains for chain ids. MUTATING — this call is "
        "blocked until the admin explicitly confirms it in the panel; if "
        "declined, nothing is changed."
    ),
)
async def set_model_setting(args: SetModelSettingInput, *, actor: Actor) -> dict[str, Any]:
    if args.setting in _OWNED and args.owner_id is None:
        raise ValidationError(f"owner_id is required for a {args.setting} setting.")
    if args.setting not in _OWNED and args.owner_id is not None:
        raise ValidationError(
            f"owner_id is only for a persona, persona_check or skill setting, not {args.setting!r}."
        )

    if args.setting == "persona":
        assert args.owner_id is not None
        persona = await _update_persona(actor, args.owner_id, PersonaPatch(models=args.models))
        return _result(args, persona.models, ADMIN_PAGE_ROUTES[AdminPage.PERSONAS])

    if args.setting == "persona_check":
        assert args.owner_id is not None
        persona = await _update_persona(
            actor, args.owner_id, PersonaPatch(check_models=args.models)
        )
        return _result(args, persona.check_models, ADMIN_PAGE_ROUTES[AdminPage.PERSONAS])

    if args.setting == "skill":
        assert args.owner_id is not None
        skill = await _update_skill(actor, args.owner_id, SkillUpdate(models=args.models))
        return _result(args, skill.models, ADMIN_PAGE_ROUTES[AdminPage.SKILLS])

    setting = SystemModelSetting(args.setting)
    field = f"{setting}_models"
    config = await _update_system_config(actor, SystemConfigPatch(**{field: args.models}))
    return _result(args, getattr(config, field), models_route(setting))
