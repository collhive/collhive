"""The chat skill tools (decision 2026-10-20): ``list_my_skills``,
``read_my_skill``, ``create_my_skill``, ``update_my_skill``,
``delete_my_skill``.

They let a persona's run manage the caller's OWN personal skills, through the
same service functions and checks as the "Teach a skill" screen
(``backend/services/personal_skills.py``): the name, "What it should do",
"Expects" and the "Tools it may use" checklist (the home persona's attached
tools minus what the caller's security profile denies). Nothing else of a
skill is reachable: no instructions, no model override, no tool outside the
checklist.

**Scope, enforced in the service from the run's own context, never from an
argument.** The persona is the one whose run makes the call (chat: the
answering persona; automation: the step's persona), the user is that run's
user. Only personal skills whose home persona (``skills.owner_persona_id``)
is that persona are visible; a skill on another persona, a shared or admin
skill and another user's skill all read as the same "not found". A created
skill lands on that persona.

**They never run a skill.** Reading is a definition; invoking stays the
employee's ``/`` (or an automation step's pinned skill).

**Writes follow the normal rules.** ``create``/``update``/``delete`` are
classified mutating (no ``readOnlyHint``): an admin automation block's
read-only ceiling refuses them, an employee's own personal-skill step and a
chat turn allow them. There is no confirmation step (a generic one for every
write tool is the ask-before-running setting).

**Privacy of what is recorded.** A personal skill's text is hidden from
admins, and the trace stream and the audit step rows
are admin-readable. So these tools' OWN records (``audit_arguments`` /
``audit_result``, hence the streamed frames, the ``tool_called`` /
``tool_result`` trace events and the audit step rows) hold only ids, counts
and text LENGTHS, never a name, description or hint. The model and the turn's
later prompts still read the real values. The turn's answer is not one of
these records: its summary (``audit_tool_calls.response_summary``) is logged
like any other chat answer and may quote a personal skill (decision
2026-10-21).
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import (
    BUILTIN_SKILL_DESCRIPTION_MAX_CHARS,
    BUILTIN_SKILL_EXPECTS_MAX_CHARS,
    BUILTIN_SKILL_NAME_MAX_CHARS,
    BUILTIN_SKILL_TOOLS_MAX,
)
from backend.db.constants import BuiltinTool
from backend.schemas.employee import EmployeeSkill
from backend.schemas.personal_skills import (
    PersonalSkillCreate,
    PersonalSkillToolIn,
    PersonalSkillUpdate,
)
from backend.services.errors import NotFoundError, ServiceError, ToolNotTeachableError

_NOT_FOUND = (
    "No skill with that id among your own skills on this persona. Call list_my_skills to see them."
)
_PERSONA_UNAVAILABLE = (
    "Skills cannot be managed here: this persona is not available to the user right now."
)
_NO_PERSONA = "Skills cannot be managed here: this call was not made by a persona."

_TOOLS_PROPERTY = {
    "type": "array",
    "maxItems": BUILTIN_SKILL_TOOLS_MAX,
    "description": (
        "The tools the skill may use, from 'available_tools' in the list_my_skills result: "
        "each item is the tool's server_id and its tool name. Leave it empty for a skill that "
        "only answers from its description."
    ),
    "items": {
        "type": "object",
        "properties": {
            "server_id": {"type": "string", "description": "The server's id."},
            "tool": {"type": "string", "description": "The tool's name on that server."},
        },
        "required": ["server_id", "tool"],
        "additionalProperties": False,
    },
}
_SKILL_ID_PROPERTY = {
    "type": "string",
    "description": "The skill's id, from list_my_skills.",
}
_SCOPE_NOTE = (
    "Only your own personal skills on this persona are visible to this tool: never a "
    "shared or admin skill, another person's, or a skill on another persona. It never "
    "runs a skill."
)


def _service():
    """The personal-skills service, imported on first use: it reaches the
    tool resolver, which imports this package's registry."""
    from backend.services import personal_skills

    return personal_skills


def _persona(ctx: BuiltinToolContext) -> UUID:
    if ctx.persona_id is None:
        raise BuiltinToolError(_NO_PERSONA)
    return ctx.persona_id


def _skill_id(arguments: dict[str, Any]) -> UUID:
    value = arguments.get("skill_id")
    if not isinstance(value, str):
        raise BuiltinToolError("skill_id must be a string: the id from list_my_skills.")
    try:
        return UUID(value)
    except ValueError:
        # An id that is not even a UUID is, to the model, simply not one of its skills.
        raise BuiltinToolError(_NOT_FOUND) from None


def _text(arguments: dict[str, Any], key: str, limit: int, *, required: bool = False) -> str | None:
    """A string argument, trimmed; ``None`` when absent. *required* refuses
    absent or blank."""
    if key not in arguments:
        if required:
            raise BuiltinToolError(f"{key} is required.")
        return None
    value = arguments[key]
    if not isinstance(value, str):
        raise BuiltinToolError(f"{key} must be a string.")
    value = value.strip()
    if required and not value:
        raise BuiltinToolError(f"{key} must not be blank.")
    if len(value) > limit:
        raise BuiltinToolError(f"{key} is too long ({len(value)} characters); use at most {limit}.")
    return value


def _tools(arguments: dict[str, Any]) -> list[PersonalSkillToolIn] | None:
    if "tools" not in arguments:
        return None
    raw = arguments["tools"]
    if not isinstance(raw, list):
        raise BuiltinToolError("tools must be a list of {server_id, tool} items (it may be empty).")
    if len(raw) > BUILTIN_SKILL_TOOLS_MAX:
        raise BuiltinToolError(f"too many tools; use at most {BUILTIN_SKILL_TOOLS_MAX}.")
    out: list[PersonalSkillToolIn] = []
    for position, item in enumerate(raw, start=1):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("server_id"), str)
            or not isinstance(item.get("tool"), str)
        ):
            raise BuiltinToolError(
                f"tool #{position} must be an object with a server_id and a tool name, "
                "taken from available_tools in the list_my_skills result."
            )
        try:
            server_id = UUID(item["server_id"])
        except ValueError:
            raise BuiltinToolError(
                f"tool #{position} has a server_id that is not a valid id; copy it from "
                "available_tools in the list_my_skills result."
            ) from None
        out.append(PersonalSkillToolIn(mcp_server_id=server_id, mcp_tool=item["tool"]))
    seen: set[tuple[UUID, str]] = set()
    for position, t in enumerate(out, start=1):
        key = (t.mcp_server_id, t.mcp_tool)
        if key in seen:
            raise BuiltinToolError(f"tool #{position} is listed more than once.")
        seen.add(key)
    return out


def _skill_view(skill: EmployeeSkill) -> dict[str, Any]:
    """The Teach a skill screen's fields of *skill*, plus ``automation_count``."""
    view: dict[str, Any] = {
        "id": str(skill.id),
        "name": skill.display_name,
        "description": skill.description,
        "expects": skill.expects,
        "tools": [
            {
                "server_id": str(t.mcp_server_id),
                "tool": t.mcp_tool,
                "classification": t.classification,
            }
            for t in skill.tools
        ],
        "automation_count": skill.automation_count,
    }
    if skill.restricted:
        view["note"] = (
            "Some of this skill's tools are not available to you right now "
            "(a security profile or your own credential), so they are not listed."
        )
    return view


def _refused(exc: ServiceError, *, persona_level: bool = False) -> BuiltinToolError:
    """A service refusal as the sentence the model reads (and the trace and
    step summary record: it never echoes a model-supplied string, so a
    tool is named by its position). A missing skill is always the one
    uniform sentence; for the calls that name no skill (list, create) a
    missing persona gets its own."""
    if isinstance(exc, ToolNotTeachableError):
        return BuiltinToolError(
            f"tool #{exc.position + 1} is not among this persona's available_tools "
            "(see list_my_skills)."
        )
    if isinstance(exc, NotFoundError):
        return BuiltinToolError(_PERSONA_UNAVAILABLE if persona_level else _NOT_FOUND)
    return BuiltinToolError(str(exc))


def _mark_changed(ctx: BuiltinToolContext) -> None:
    """Tell the turn's client to refetch its Skills lists (no chip)."""
    if ctx.collector is not None:
        ctx.collector.skills_changed = True


async def list_my_skills(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    persona_id = _persona(ctx)
    try:
        skills = await _service().list_personal_skills_on_persona(ctx.user_id, persona_id)
        servers = await _service().list_teachable_servers(ctx.user_id, persona_id)
    except ServiceError as exc:
        raise _refused(exc, persona_level=True) from exc
    return {
        "skills": [_skill_view(s) for s in skills],
        "available_tools": [
            {
                "server_id": str(srv.mcp_server_id),
                "server": srv.display_name,
                "tools": [
                    {"tool": t.mcp_tool, "classification": t.classification} for t in srv.tools
                ],
            }
            for srv in servers
        ],
    }


async def read_my_skill(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    persona_id = _persona(ctx)
    skill_id = _skill_id(arguments)
    try:
        skill = await _service().get_personal_skill_on_persona(ctx.user_id, persona_id, skill_id)
    except ServiceError as exc:
        raise _refused(exc) from exc
    return {"skill": _skill_view(skill)}


async def create_my_skill(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    persona_id = _persona(ctx)
    name = _text(arguments, "name", BUILTIN_SKILL_NAME_MAX_CHARS, required=True)
    description = _text(arguments, "description", BUILTIN_SKILL_DESCRIPTION_MAX_CHARS)
    expects = _text(arguments, "expects", BUILTIN_SKILL_EXPECTS_MAX_CHARS)
    tools = _tools(arguments)
    assert name is not None
    try:
        skill = await _service().create_personal_skill(
            ctx.user_id,
            PersonalSkillCreate(
                display_name=name,
                description=description or None,
                expects=expects or None,
                persona_id=persona_id,
                tools=tools or [],
            ),
        )
    except ServiceError as exc:
        raise _refused(exc, persona_level=True) from exc
    _mark_changed(ctx)
    return {
        "status": "created",
        "skill": _skill_view(skill),
        "note": "The skill now appears in the user's Skills list and the / picker.",
    }


async def update_my_skill(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    persona_id = _persona(ctx)
    skill_id = _skill_id(arguments)
    patch: dict[str, Any] = {}
    name = _text(arguments, "name", BUILTIN_SKILL_NAME_MAX_CHARS)
    if name is not None:
        if not name:
            raise BuiltinToolError("name must not be blank.")
        patch["display_name"] = name
    for key, limit in (
        ("description", BUILTIN_SKILL_DESCRIPTION_MAX_CHARS),
        ("expects", BUILTIN_SKILL_EXPECTS_MAX_CHARS),
    ):
        value = _text(arguments, key, limit)
        if value is not None:
            patch[key] = value or None  # an empty string clears it, as on the screen
    tools = _tools(arguments)
    if tools is not None:
        patch["tools"] = tools
    if not patch:
        raise BuiltinToolError(
            "nothing to change: send at least one of name, description, expects or tools."
        )
    try:
        skill = await _service().update_personal_skill(
            ctx.user_id, skill_id, PersonalSkillUpdate(**patch), persona_id=persona_id
        )
    except ServiceError as exc:
        raise _refused(exc) from exc
    _mark_changed(ctx)
    return {"status": "updated", "skill": _skill_view(skill)}


async def delete_my_skill(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    persona_id = _persona(ctx)
    skill_id = _skill_id(arguments)
    try:
        # Read first: the same scope check, and the count the answer reports.
        skill = await _service().get_personal_skill_on_persona(ctx.user_id, persona_id, skill_id)
        await _service().delete_personal_skill(ctx.user_id, skill_id, persona_id=persona_id)
    except ServiceError as exc:
        raise _refused(exc) from exc
    _mark_changed(ctx)
    return {
        "status": "deleted",
        "skill_id": str(skill_id),
        "automations_paused": skill.automation_count,
        "note": (
            "Steps of the user's own automations that used this skill are marked broken and "
            "those automations are paused until the steps are replaced or removed."
            if skill.automation_count
            else "No automation used this skill."
        ),
    }


# --- what records may hold ---------------------------------------------------


def _chars(value: object) -> int:
    return len(value) if isinstance(value, str) else 0


def audit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """*arguments* without a skill's text: ids, counts and lengths only."""
    out: dict[str, Any] = {}
    if "skill_id" in arguments:
        out["skill_id"] = arguments["skill_id"]
    for key in ("name", "description", "expects"):
        if key in arguments:
            out[f"{key}_chars"] = _chars(arguments[key])
    if "tools" in arguments:
        tools = arguments["tools"]
        out["tool_count"] = len(tools) if isinstance(tools, list) else 0
    return out


def _skill_record(view: object) -> dict[str, Any]:
    if not isinstance(view, dict):
        return {}
    return {
        "id": view.get("id"),
        "name_chars": _chars(view.get("name")),
        "description_chars": _chars(view.get("description")),
        "expects_chars": _chars(view.get("expects")),
        "tool_count": len(view["tools"]) if isinstance(view.get("tools"), list) else 0,
        "automation_count": view.get("automation_count", 0),
    }


def audit_result(result: dict[str, Any]) -> dict[str, Any]:
    """*result* without a skill's text: per skill its id, text lengths and
    counts; the checklist as a count; status and ids as they are."""
    out: dict[str, Any] = {}
    for key in ("status", "skill_id", "automations_paused"):
        if key in result:
            out[key] = result[key]
    if isinstance(result.get("skill"), dict):
        out["skill"] = _skill_record(result["skill"])
    if isinstance(result.get("skills"), list):
        out["skills"] = [_skill_record(s) for s in result["skills"]]
    if isinstance(result.get("available_tools"), list):
        out["available_tool_servers"] = len(result["available_tools"])
    return out


LIST_MY_SKILLS_SPEC = BuiltinToolSpec(
    name=BuiltinTool.LIST_MY_SKILLS,
    description=(
        "List the skills the user has taught this persona (their personal skills on it), each "
        "with its id, name, 'What it should do' text, 'Expects' hint, tools and the number of "
        "their automations that use it. Also returns 'available_tools': the tools a skill on "
        "this persona may use (this persona's attached tools that the user is allowed), each "
        "with its server_id: use it when creating or changing a skill. " + _SCOPE_NOTE
    ),
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    read_only=True,
    handler=list_my_skills,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)

READ_MY_SKILL_SPEC = BuiltinToolSpec(
    name=BuiltinTool.READ_MY_SKILL,
    description=(
        "Read one of the user's personal skills on this persona: its name, 'What it should "
        "do' text, 'Expects' hint, tools and the number of their automations that use it. "
        + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {"skill_id": _SKILL_ID_PROPERTY},
        "required": ["skill_id"],
        "additionalProperties": False,
    },
    read_only=True,
    handler=read_my_skill,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)

CREATE_MY_SKILL_SPEC = BuiltinToolSpec(
    name=BuiltinTool.CREATE_MY_SKILL,
    description=(
        "Teach this persona a new skill for the user: a named task described in plain words, "
        "optionally with the tools it may use. The skill is saved for the user on this "
        "persona and shows up in their Skills list and the / picker; the user runs it "
        "themselves with /. It can only use tools this persona already attaches (see "
        "available_tools in list_my_skills), so it never adds access. Write 'description' as "
        "the task to do, not as endpoints. Create a skill only when the user asked for one. "
        + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "maxLength": BUILTIN_SKILL_NAME_MAX_CHARS,
                "description": "A short name for the skill.",
            },
            "description": {
                "type": "string",
                "maxLength": BUILTIN_SKILL_DESCRIPTION_MAX_CHARS,
                "description": "'What it should do': the task, in plain words.",
            },
            "expects": {
                "type": "string",
                "maxLength": BUILTIN_SKILL_EXPECTS_MAX_CHARS,
                "description": "Optional: what the skill needs from the user, e.g. 'a date range'.",
            },
            "tools": _TOOLS_PROPERTY,
        },
        "required": ["name"],
        "additionalProperties": False,
    },
    read_only=False,
    handler=create_my_skill,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)

UPDATE_MY_SKILL_SPEC = BuiltinToolSpec(
    name=BuiltinTool.UPDATE_MY_SKILL,
    description=(
        "Change one of the user's personal skills on this persona. Send only what changes: "
        "'name', 'description' ('What it should do'), 'expects' (an empty string clears the "
        "description or hint) and/or 'tools' (the COMPLETE new tool list: it replaces the old "
        "one; use list_my_skills for the allowed tools). Change a skill only when the user "
        "asked for it. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {
            "skill_id": _SKILL_ID_PROPERTY,
            "name": {"type": "string", "maxLength": BUILTIN_SKILL_NAME_MAX_CHARS},
            "description": {
                "type": "string",
                "maxLength": BUILTIN_SKILL_DESCRIPTION_MAX_CHARS,
            },
            "expects": {"type": "string", "maxLength": BUILTIN_SKILL_EXPECTS_MAX_CHARS},
            "tools": _TOOLS_PROPERTY,
        },
        "required": ["skill_id"],
        "additionalProperties": False,
    },
    read_only=False,
    handler=update_my_skill,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)

DELETE_MY_SKILL_SPEC = BuiltinToolSpec(
    name=BuiltinTool.DELETE_MY_SKILL,
    description=(
        "Delete one of the user's personal skills on this persona. Steps of the user's own "
        "automations that use it are marked broken and those automations are paused until the "
        "steps are replaced or removed; the answer reports how many. Delete a skill only when "
        "the user asked for it. " + _SCOPE_NOTE
    ),
    input_schema={
        "type": "object",
        "properties": {"skill_id": _SKILL_ID_PROPERTY},
        "required": ["skill_id"],
        "additionalProperties": False,
    },
    read_only=False,
    destructive=True,
    handler=delete_my_skill,
    commits_turn_first=True,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)
