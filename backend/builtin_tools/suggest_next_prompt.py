"""The ``suggest_next_prompt`` built-in tool (decision 2026-10-21).

The model proposes the employee's likely next message. The chat composer
shows it as a ghost in the empty field; the employee accepts it with Tab (or
the right arrow) on web and desktop, or a "Use suggestion" button on mobile.
Accepting only fills the field, it never sends.

Delivery: the handler sets ``OutputCollector.suggested_prompt`` (the last call
of the turn wins); the turn's closing ``response`` frame carries it as
``suggested_prompt`` and it is stored encrypted with the answer message
(``messages.suggested_prompt``), so a reload offers it again while that answer
is still the conversation's latest message. A failed turn stores no answer and
sends none.

Privacy of what is recorded: the suggestion is a guess at the employee's own
words, so, like the chat skill tools' text (``my_skills.py``), the tool's
OWN records (``audit_arguments`` / ``audit_result``: the streamed frames, the
trace events, the audit step rows) hold only that a suggestion was made and
its length. The model and the client get the real text.

Not offered in an automation step: nobody is there to accept it
(``backend.agents.groups.base`` leaves it out of the registered tools of a
run under an autonomy ceiling; the handler refuses there too). Nor in a
nested ``consult_persona`` run: the consulted persona answers the consulting
persona, so it can never set the employee's suggestion.

The call is bookkeeping, never the turn's "last tool call": the turn-level
audit row and the tool-result images read the last call that is not this one
(``backend.agents.groups.base.last_substantive_call``).
"""

from __future__ import annotations

from typing import Any

from backend.agents.automation_ctx import automation_ceiling_ctx, consult_nested_ctx
from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import BUILTIN_SUGGESTED_PROMPT_MAX_CHARS
from backend.db.constants import BuiltinTool


def normalise_suggestion(value: object) -> str:
    """The suggestion as stored and shown: one line (every run of whitespace,
    newlines included, becomes one space), trimmed. Raises
    ``BuiltinToolError`` for a non-string, an empty or an over-long one."""
    if not isinstance(value, str):
        raise BuiltinToolError("prompt must be a string: the message the user may send next.")
    text = " ".join(value.split())
    if not text:
        raise BuiltinToolError(
            "prompt must not be empty: write the message the user is likely to send next, "
            "or do not call this tool."
        )
    if len(text) > BUILTIN_SUGGESTED_PROMPT_MAX_CHARS:
        raise BuiltinToolError(
            f"prompt is too long ({len(text)} characters); use at most "
            f"{BUILTIN_SUGGESTED_PROMPT_MAX_CHARS}: one short line."
        )
    return text


async def suggest_next_prompt(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    if (
        automation_ceiling_ctx.get() is not None
        or consult_nested_ctx.get()
        or ctx.collector is None
    ):
        raise BuiltinToolError(
            "A next-message suggestion cannot be shown here: there is nobody to accept it."
        )
    text = normalise_suggestion(arguments.get("prompt"))
    ctx.collector.suggested_prompt = text
    return {
        "status": "suggested",
        "chars": len(text),
        "note": (
            "The suggestion is shown to the user next to your answer. Do not mention it. "
            "Now write your answer to the user (once, as usual)."
        ),
    }


def audit_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """*arguments* without the suggestion: only its length."""
    value = arguments.get("prompt")
    return {"prompt_chars": len(value) if isinstance(value, str) else 0}


def audit_result(result: dict[str, Any]) -> dict[str, Any]:
    """*result* as recorded: that a suggestion was made, and its length."""
    return {k: result[k] for k in ("status", "chars") if k in result}


SUGGEST_NEXT_PROMPT_SPEC = BuiltinToolSpec(
    name=BuiltinTool.SUGGEST_NEXT_PROMPT,
    description=(
        "Suggest the message the user is most likely to send next, so they can accept it with "
        "one key press. Call it at most once per answer, together with or just before your "
        "final answer (in the same step as your last other tool call, if any), then write "
        "your answer as usual. Use it only when it would genuinely help "
        "(a natural follow-up, the obvious next step, or the answer to a question you just "
        "asked); skip it when there is no clear next message. Write it in the user's own "
        "voice, as if they typed it: one short line of plain text, at most "
        f"{BUILTIN_SUGGESTED_PROMPT_MAX_CHARS} characters, no quotes or markdown. It changes "
        "nothing and is never sent for them. Do not mention the suggestion in your answer."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "maxLength": BUILTIN_SUGGESTED_PROMPT_MAX_CHARS,
                "description": "The suggested next message, in the user's voice.",
            }
        },
        "required": ["prompt"],
        "additionalProperties": False,
    },
    read_only=True,
    handler=suggest_next_prompt,
    audit_arguments=audit_arguments,
    audit_result=audit_result,
)
