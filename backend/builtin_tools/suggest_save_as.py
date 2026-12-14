"""The ``suggest_save_as`` built-in tool (decisions 2026-11-23).

The model offers the employee a chip under its answer: "Save as a skill" or
"Automate this". Clicking it sends ``request`` as the employee's next message, and
the model then uses ``create_my_skill`` / ``create_my_automation`` in chat, with
their ask card. The tool itself never creates anything.

Delivery mirrors ``suggest_next_prompt``: the handler sets
``OutputCollector.save_as_suggestion`` (the last call of the turn wins); the turn's
closing ``response`` frame carries it as ``save_as_suggestion: {kind, request}`` and it
is stored encrypted with the answer (``messages.save_as_suggestion``), so a reload
shows it again while that answer is the conversation's latest message. The employee's
x clears the stored value (``PATCH .../messages/{id}``).

**No dead ends.** A ``kind`` whose create tool the answering persona cannot call (not
attached, or denied by the employee's security profile) is refused with a sentence the
model reads: ``skill`` needs ``create_my_skill``, ``automation`` needs
``create_my_automation``. The click is an ordinary message that the Supervisor routes
again, so with two or more personas in the conversation's live selection
(``conversation_personas``) EVERY one of them must offer the create tool to this user
(the same ``offered_builtin_tools`` rule, ``offered_builtin_tools_in_selection``): the
chip must work whichever persona the router picks. One persona: just that one.

**Not offered in an automation step or a nested consult run**, like ``suggest_next_prompt``
(``backend.agents.groups.base`` leaves it out of the registered tools there; the handler
refuses there too): nobody is there to click.

**Recorded**: the tool's own records (``audit_arguments`` / ``audit_result``: the
streamed frames, the trace events, the audit step rows) hold the ``kind`` and the
request's length, never its text. The model and the client get the real text.

Bookkeeping, never the turn's "last tool call" (``last_substantive_call``).
``commits_turn_first``: the attachment check goes through a service that opens its own
session (the lesson).
"""

from __future__ import annotations

from typing import Any

from backend.agents.automation_ctx import automation_ceiling_ctx, consult_nested_ctx
from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import BUILTIN_SAVE_AS_REQUEST_MAX_CHARS
from backend.db.constants import BuiltinTool, SaveAsKind
from backend.environments.context import turn_session_owner

#: The create tool each kind needs on the answering persona.
CREATE_TOOL_FOR_KIND: dict[str, str] = {
    SaveAsKind.SKILL: BuiltinTool.CREATE_MY_SKILL.value,
    SaveAsKind.AUTOMATION: BuiltinTool.CREATE_MY_AUTOMATION.value,
}


def normalise_request(value: object) -> str:
    """The request as stored and shown: one line (every run of whitespace becomes one
    space), trimmed. Raises ``BuiltinToolError`` for a non-string, empty or over-long one."""
    if not isinstance(value, str):
        raise BuiltinToolError(
            "request must be a string: the message the user would send to ask for it."
        )
    text = " ".join(value.split())
    if not text:
        raise BuiltinToolError(
            "request must not be empty: write the message the user would send, "
            "or do not call this tool."
        )
    if len(text) > BUILTIN_SAVE_AS_REQUEST_MAX_CHARS:
        raise BuiltinToolError(
            f"request is too long ({len(text)} characters); use at most "
            f"{BUILTIN_SAVE_AS_REQUEST_MAX_CHARS}: one short line."
        )
    return text


def _kind(value: object) -> SaveAsKind:
    try:
        return SaveAsKind(value)
    except ValueError:
        raise BuiltinToolError(
            "kind must be 'skill' (a procedure to repeat) or 'automation' (work that should recur)."
        ) from None


async def suggest_save_as(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    if (
        ctx.in_automation
        or automation_ceiling_ctx.get() is not None
        or consult_nested_ctx.get()
        or ctx.collector is None
    ):
        raise BuiltinToolError(
            "A save-as suggestion cannot be shown here: there is nobody to click it."
        )
    kind = _kind(arguments.get("kind"))
    text = normalise_request(arguments.get("request"))
    if ctx.persona_id is None:
        raise BuiltinToolError("A save-as suggestion needs the persona answering the user.")
    from backend.services import builtin_tools as builtin_tools_service

    needed = CREATE_TOOL_FOR_KIND[kind]
    owner = turn_session_owner.get()
    offered, personas = await builtin_tools_service.offered_builtin_tools_in_selection(
        ctx.user_id, ctx.persona_id, owner.conversation_id if owner is not None else None
    )
    if needed not in offered:
        why = (
            f"({needed} is not available to it)"
            if personas == 1
            else f"({needed} is not available to every persona in this conversation, and "
            f"the next message may be routed to any of them)"
        )
        raise BuiltinToolError(
            f"Not suggested: this persona cannot save a {kind.value} for the user {why}. "
            "Do not offer it; just answer."
        )
    ctx.collector.save_as_suggestion = {"kind": kind.value, "request": text}
    return {
        "status": "suggested",
        "kind": kind.value,
        "chars": len(text),
        "note": (
            "The suggestion is shown to the user as a button under your answer. Do not "
            "mention it. Now write your answer to the user (once, as usual)."
        ),
    }


def audit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """*arguments* without the request: the kind and the request's length."""
    value = arguments.get("request")
    kind = arguments.get("kind")
    return {
        "kind": kind if kind in {k.value for k in SaveAsKind} else None,
        "request_chars": len(value) if isinstance(value, str) else 0,
    }


def audit_result(result: dict[str, Any]) -> dict[str, Any]:
    """*result* as recorded: that a suggestion was made, its kind and length."""
    return {k: result[k] for k in ("status", "kind", "chars") if k in result}


SUGGEST_SAVE_AS_SPEC = BuiltinToolSpec(
    name=BuiltinTool.SUGGEST_SAVE_AS,
    description=(
        "Offer the user a button under your answer that asks you to save what just happened: "
        "kind 'skill' (\"Save as a skill\": a procedure you just worked out with them, that "
        "they would want again) or kind 'automation' (\"Automate this\": work that should "
        "recur on a schedule or a trigger). Call it only when it genuinely helps - after a "
        "repeatable procedure (skill) or work that should recur (automation) - together with "
        "or just before your final answer, at most once per answer, never twice in a row for "
        "the same kind unless the user did more repeatable work, and never right after the "
        "user dismissed one. `request` is the message the button sends for them, written in "
        "the user's own voice as if they typed it, one short line of plain text, at most "
        f'{BUILTIN_SAVE_AS_REQUEST_MAX_CHARS} characters, e.g. "Save how we built the weekly '
        'report as a skill called Weekly report". It creates nothing by itself: when the '
        "user clicks, they send that message and you then use your own skill or automation "
        "tools in the chat. Refused when you cannot save that kind for the user. Do not "
        "mention the button in your answer."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "kind": {
                "type": "string",
                "enum": [k.value for k in SaveAsKind],
                "description": "'skill' or 'automation'.",
            },
            "request": {
                "type": "string",
                "maxLength": BUILTIN_SAVE_AS_REQUEST_MAX_CHARS,
                "description": "The message the button sends, in the user's voice.",
            },
        },
        "required": ["kind", "request"],
        "additionalProperties": False,
    },
    read_only=True,
    handler=suggest_save_as,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
    commits_turn_first=True,
)
