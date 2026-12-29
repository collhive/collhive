"""The helper library tools (decisions 2026-10-21): ``save_helper``
and ``delete_helper`` — the model keeps the scripts it found useful in an
execution environment, so later sessions do not rewrite them.

**Scope, from the run, never from an argument.** The user is the run's user
and the persona the persona making the call (chat: the answering persona;
automation: the step's persona, so an automation step sees and changes the
OWNER's helpers for (owner, persona, environment)). The environment is chosen
by the optional ``environment`` argument, validated against the environments
the persona attaches (``backend.services.environment_helpers.resolve_environment``):
omitted, it is the persona's only environment; with several, the model names
one (display name or id); one the persona does not attach is refused.

**What a save does.** Creates the helper, or replaces the one of that name
(names are case-insensitive plain file names), within the environment's limits:
a NEW helper past the count limit, or content past the size limit, is refused
with a sentence saying what to do (replace or delete one first); nothing is
ever dropped automatically. The helper is then written into the user's live
session of that environment, when there is one, so it is usable at once;
otherwise the next session's first call puts it in ``/work/helpers``.

**Records.** Helper code is recorded like any ``write_file`` content (the
trace stream and the audit step rows): no redaction, so these
specs carry no ``audit_arguments`` / ``audit_result``.

**Writes follow the normal rules.** Both tools are mutating (no
``readOnlyHint``): an admin automation block's read-only ceiling refuses them.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import (
    ENVIRONMENT_HELPER_DESCRIPTION_MAX_CHARS,
    ENVIRONMENT_HELPER_NAME_MAX_CHARS,
    ENVIRONMENT_HELPERS_DIR,
    WORKSPACE_TAKES_SECRETS_HELPERS_MESSAGE,
)
from backend.db.constants import BuiltinTool
from backend.environments.context import turn_session_owner
from backend.environments.helpers import helper_path
from backend.services import environment_helpers as helpers_service
from backend.services.environment_helpers import HelperRefusedError

_NO_PERSONA = "Helpers cannot be managed here: this call was not made by a persona."

_ENVIRONMENT_PROPERTY = {
    "type": "string",
    "description": (
        "The environment's name. Optional when this persona has only one environment; "
        "required when it has several."
    ),
}
_NAME_PROPERTY = {
    "type": "string",
    "maxLength": ENVIRONMENT_HELPER_NAME_MAX_CHARS,
    "description": (
        "A plain file name with an extension, for example 'parse_dxf.py': letters, digits, "
        "'_', '.' and '-', no path."
    ),
}
_SCOPE_NOTE = (
    "Helpers are private: kept for this user, on this persona, in one environment; "
    "never shared with other users, personas or environments."
)


def _persona(ctx: BuiltinToolContext) -> UUID:
    if ctx.persona_id is None:
        raise BuiltinToolError(_NO_PERSONA)
    return ctx.persona_id


async def _refuse_when_taking_secrets(environment_id: UUID) -> None:
    """A workspace that takes secrets runs no code the model wrote, so it keeps no helpers."""
    if await helpers_service.environment_takes_secrets(environment_id):
        raise HelperRefusedError(WORKSPACE_TAKES_SECRETS_HELPERS_MESSAGE)


def _environment_argument(arguments: dict[str, Any]) -> object:
    return arguments.get("environment")


async def save_helper(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    from backend.environments.helper_sync import sync_live_session

    persona_id = _persona(ctx)
    try:
        scope = await helpers_service.resolve_environment(
            persona_id, _environment_argument(arguments), ctx.user_id
        )
        await _refuse_when_taking_secrets(scope.environment_id)
        meta, replaced = await helpers_service.save_helper(
            ctx.user_id,
            persona_id,
            scope,
            name=arguments.get("name"),
            description=arguments.get("description"),
            content=arguments.get("content"),
        )
    except HelperRefusedError as exc:
        raise BuiltinToolError(str(exc)) from exc
    available_now = await sync_live_session(
        scope.environment_id, turn_session_owner.get(), ctx.user_id, persona_id
    )
    count = len(await helpers_service.list_helpers(ctx.user_id, persona_id, scope.environment_id))
    return {
        "status": "replaced" if replaced else "created",
        "environment": scope.display_name,
        "name": meta.name,
        "path": helper_path(meta.name),
        "size_bytes": meta.byte_size,
        "helpers_saved": f"{count} of {scope.helper_max_count}",
        "note": (
            f"Saved. It is in {ENVIRONMENT_HELPERS_DIR} of the running session now and in "
            "every later session of this environment."
            if available_now
            else f"Saved. It will be in {ENVIRONMENT_HELPERS_DIR} from the next session "
            "(or the next call) of this environment."
        ),
    }


async def delete_helper(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    from backend.environments.helper_sync import sync_live_session

    persona_id = _persona(ctx)
    try:
        scope = await helpers_service.resolve_environment(
            persona_id, _environment_argument(arguments), ctx.user_id
        )
        await _refuse_when_taking_secrets(scope.environment_id)
        meta = await helpers_service.delete_helper(
            ctx.user_id, persona_id, scope.environment_id, arguments.get("name")
        )
    except HelperRefusedError as exc:
        raise BuiltinToolError(str(exc)) from exc
    removed_now = await sync_live_session(
        scope.environment_id, turn_session_owner.get(), ctx.user_id, persona_id
    )
    return {
        "status": "deleted",
        "environment": scope.display_name,
        "name": meta.name,
        "note": (
            f"Deleted, and removed from {ENVIRONMENT_HELPERS_DIR} of the running session."
            if removed_now
            else "Deleted. A running session's copy goes at its next call."
        ),
    }


SAVE_HELPER_SPEC = BuiltinToolSpec(
    name=BuiltinTool.SAVE_HELPER,
    description=(
        "Save a script you found useful in an execution environment, so later sessions of "
        "that environment start with it in " + ENVIRONMENT_HELPERS_DIR + "/<name> (read-only) "
        "and it is listed in that environment's exec tool description: reuse it instead of "
        "rewriting the code. Saving under an existing name replaces that helper. Save only "
        "scripts that will be useful again, with a one-line description of what they do. "
        "The environment keeps a limited number of helpers of limited size; when full, saving "
        "a new one is refused and you must replace or delete one first (delete_helper). "
        "Never put secrets in a helper. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {
            "environment": _ENVIRONMENT_PROPERTY,
            "name": _NAME_PROPERTY,
            "description": {
                "type": "string",
                "maxLength": ENVIRONMENT_HELPER_DESCRIPTION_MAX_CHARS,
                "description": "One line: what the helper does and how to call it.",
            },
            "content": {"type": "string", "description": "The script's full text."},
        },
        "required": ["name", "description", "content"],
        "additionalProperties": False,
    },
    read_only=False,
    handler=save_helper,
    commits_turn_first=True,
)

DELETE_HELPER_SPEC = BuiltinToolSpec(
    name=BuiltinTool.DELETE_HELPER,
    description=(
        "Delete one of your saved helper scripts by name, for example one that is outdated, "
        "or to make room when the library is full. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {"environment": _ENVIRONMENT_PROPERTY, "name": _NAME_PROPERTY},
        "required": ["name"],
        "additionalProperties": False,
    },
    read_only=False,
    destructive=True,
    handler=delete_helper,
    commits_turn_first=True,
)
