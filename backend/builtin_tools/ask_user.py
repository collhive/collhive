"""The ``ask_user`` built-in tool (decisions 2026-10-29).

The model asks the employee to choose before going on ("I found three matching
contracts - which one should I update?"). The call PAUSES the turn - the paused
turns, the machinery the soft tool-call limit and the
desktop pause use: the turn stores its checkpoint, holds no task, slot or
connection, and survives a reload or a restart. The question reaches the client
as a ``user_choice_prompt`` frame (a card in the answer bubble). When the
employee submits, the answer becomes this call's result and the SAME run resumes
where it was (``backend.agents.resume.complete_user_choice``): its tool calls and
context are replayed, nothing is dispatched again and no new turn starts. Skip -
or no answer within ``USER_CHOICE_EXPIRY_SECONDS`` - resumes it with
``{declined: true}``.

The handler only validates the question and raises ``TurnPausedError``
(``user_choice``); the engine adds the model's call to it as it propagates out
of the dispatch (``backend.agents.groups.base``), and ``backend/api/chat.py``
stores the pause. The result the model gets is ``{answer: [labels],
other_text?}`` or ``{declined: true}``.

Limits (a call outside them is refused back to the model with a sentence, so it
can retry): 2-6 options, a label of at most 80 characters, an optional
description of at most 200, a question of at most 300 (``backend.constants``).
Everything the model writes is shown to the employee as PLAIN TEXT (no links or
markup), single-line, and is the model's own - the card says so.

A SECRET question (``secret: {label, tool, origin?}``, decision 2026-12-29) asks for a password or a
one-time code the model must never see: no options, the card has one masked field. The value is
sealed on the turn's prompt row (``backend.services.turn_secrets``) and the model's result is only
``{secret: "secret:N", origin?, tool}``; it puts ``secret:N`` in the secret input of the named tool
and CollHive swaps the real value in at dispatch (``backend.environments.secret_inputs``). It lasts
for the turn it was asked in. Refused with a sentence: when the run has no tool that takes a secret
(after access and the security profile), when ``tool`` is not one of them, when the employee's
security profile forbids secret questions, and past ``ASK_USER_SECRET_MAX_PER_TURN`` in one turn.

Not available - refused with a sentence telling the model to decide itself or
say what it needs - in an automation step or other unattended run (nobody is
there to answer), in a consulted persona's nested run (only the persona
answering the employee asks), and outside a chat turn that can pause.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from backend.agents.automation_ctx import automation_ceiling_ctx, consult_nested_ctx
from backend.agents.exceptions import TurnPausedError
from backend.agents.resume import PendingChoice, SecretQuestion, SecretTool, turn_gathered
from backend.builtin_tools.base import BuiltinToolContext, BuiltinToolSpec
from backend.builtin_tools.errors import BuiltinToolError
from backend.constants import (
    ASK_USER_DESCRIPTION_MAX_CHARS,
    ASK_USER_LABEL_MAX_CHARS,
    ASK_USER_MAX_OPTIONS,
    ASK_USER_MIN_OPTIONS,
    ASK_USER_QUESTION_MAX_CHARS,
    ASK_USER_SECRET_LABEL_MAX_CHARS,
    ASK_USER_SECRET_MAX_PER_TURN,
)
from backend.db.constants import BuiltinTool, TurnWaitReason
from backend.services import turn_secrets

UNATTENDED_REFUSAL = (
    "The user cannot be asked here: this runs without anyone to answer. Decide yourself with "
    "what you have, or say in your answer what you would need to know."
)
CONSULT_REFUSAL = (
    "You cannot ask the user from a consulted run: only the persona answering the user can. "
    "Answer from what you have, or say what you would need to know so that the persona "
    "consulting you can ask."
)
NO_PAUSE_REFUSAL = (
    "The user cannot be asked in this run. Decide yourself with what you have, or say in "
    "your answer what you would need to know."
)


SECRET_NO_TOOL_REFUSAL = (
    "No tool of this run takes a secret, so you cannot ask the user for one. Ask in your answer "
    "instead, or say what you would need."
)
SECRET_PROFILE_REFUSAL = (
    "This user's security profile does not allow secret questions. Do not ask for a password or "
    "a code; say in your answer what you would need."
)
SECRET_MIXED_REFUSAL = (
    "A secret question takes only question and secret: options, multiple and allow_other are "
    "for a choice. Remove them, or drop secret to ask a choice."
)


def _one_line(value: object) -> str:
    """*value* as one trimmed line of plain text (every run of whitespace,
    newlines included, becomes one space); ``""`` for a non-string."""
    return " ".join(value.split()) if isinstance(value, str) else ""


def _flag(arguments: dict[str, Any], key: str, default: bool) -> bool:
    value = arguments.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise BuiltinToolError(f"{key} must be true or false.")
    return value


def normalise_origin(value: object) -> str | None:
    """*value* as the site a secret is for: ``https://host[:port]`` with nothing after it (no path,
    query, fragment or userinfo), or ``http://localhost[:port]``; the host in lower case. ``None``
    for no origin. ``BuiltinToolError`` for anything else."""
    if value is None:
        return None
    problem = (
        "origin must be a site address like https://example.com or https://example.com:8443: "
        "https (http only for localhost), no path, query or login in it."
    )
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise BuiltinToolError(problem)
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise BuiltinToolError(problem) from None
    if (
        parts.scheme not in ("https", "http")
        or not host
        or parts.path
        or parts.query
        or parts.fragment
        or parts.username is not None
        or parts.password is not None
        or value.endswith(("/", "?", "#"))
        or (parts.scheme == "http" and host.lower() != "localhost")
        or any(ch.isspace() or ord(ch) < 33 or ord(ch) > 126 for ch in value)
    ):
        raise BuiltinToolError(problem)
    shown_host = f"[{host.lower()}]" if ":" in host else host.lower()
    return f"{parts.scheme}://{shown_host}" + (f":{port}" if port is not None else "")


def _secret_tool(run_tools: dict[str, SecretTool], name: object) -> SecretTool:
    """The tool of this run a secret question names: by the name the model calls it, else by the
    tool's own name when only one secret-taking tool has it. ``BuiltinToolError`` otherwise."""
    available = ", ".join(sorted(run_tools))
    if not isinstance(name, str) or not name.strip():
        raise BuiltinToolError(
            f"secret.tool must name the tool that will use the value; tools that take a secret "
            f"here: {available}."
        )
    wanted = name.strip()
    if wanted in run_tools:
        return run_tools[wanted]
    matches = [t for t in run_tools.values() if t.tool == wanted]
    if len(matches) == 1:
        return matches[0]
    raise BuiltinToolError(
        f"{wanted!r} is not a tool of this run that takes a secret; tools that do: {available}."
    )


def normalise_secret_question(
    arguments: dict[str, Any], run_tools: dict[str, SecretTool]
) -> PendingChoice:
    """A secret question's card, from the model's *arguments* (``question`` and ``secret:
    {label, tool, origin?}``). ``BuiltinToolError`` - a sentence saying what to change - for
    anything outside the rules."""
    if any(arguments.get(key) is not None for key in ("options", "multiple", "allow_other")):
        raise BuiltinToolError(SECRET_MIXED_REFUSAL)
    question = _one_line(arguments.get("question"))
    if not question:
        raise BuiltinToolError(
            "question must be a non-empty string: one or two sentences saying what the user "
            "should type and why."
        )
    if len(question) > ASK_USER_QUESTION_MAX_CHARS:
        raise BuiltinToolError(
            f"question is too long ({len(question)} characters); use at most "
            f"{ASK_USER_QUESTION_MAX_CHARS}: one or two short sentences."
        )
    raw = arguments.get("secret")
    if not isinstance(raw, dict):
        raise BuiltinToolError("secret must be an object {label, tool, origin?}.")
    unknown = sorted(set(raw) - {"label", "tool", "origin"})
    if unknown:
        raise BuiltinToolError(f"secret has no field {unknown[0]!r}: it takes label, tool, origin.")
    label = _one_line(raw.get("label"))
    if not label:
        raise BuiltinToolError(
            "secret.label must be a non-empty line saying what the value is, e.g. 'Password for "
            "your example.com account'."
        )
    if len(label) > ASK_USER_SECRET_LABEL_MAX_CHARS:
        raise BuiltinToolError(
            f"secret.label is too long ({len(label)} characters); use at most "
            f"{ASK_USER_SECRET_LABEL_MAX_CHARS}."
        )
    tool = _secret_tool(run_tools, raw.get("tool"))
    origin = normalise_origin(raw.get("origin"))
    return PendingChoice(
        question=question,
        options=(),
        multiple=False,
        allow_other=False,
        secret=SecretQuestion(
            label=label,
            tool=tool.tool,
            server_id=tool.server_id,
            tool_label=tool.label,
            origin=origin,
        ),
    )


def normalise_question(arguments: dict[str, Any]) -> PendingChoice:
    """The question the employee will see, from the model's *arguments*. Raises
    ``BuiltinToolError`` - a sentence saying what to change - for anything outside
    the limits."""
    question = _one_line(arguments.get("question"))
    if not question:
        raise BuiltinToolError(
            "question must be a non-empty string: one or two sentences asking the user to choose."
        )
    if len(question) > ASK_USER_QUESTION_MAX_CHARS:
        raise BuiltinToolError(
            f"question is too long ({len(question)} characters); use at most "
            f"{ASK_USER_QUESTION_MAX_CHARS}: one or two short sentences."
        )
    raw_options = arguments.get("options")
    if not isinstance(raw_options, list):
        raise BuiltinToolError(
            f"options must be a list of {ASK_USER_MIN_OPTIONS} to {ASK_USER_MAX_OPTIONS} "
            "objects, each {label, description?}."
        )
    if not ASK_USER_MIN_OPTIONS <= len(raw_options) <= ASK_USER_MAX_OPTIONS:
        raise BuiltinToolError(
            f"options has {len(raw_options)} item(s); give between {ASK_USER_MIN_OPTIONS} and "
            f"{ASK_USER_MAX_OPTIONS}. Group or drop options, or ask in your answer instead."
        )
    options: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_options, start=1):
        # A bare string is a label (a common slip, harmless to accept).
        item = {"label": raw} if isinstance(raw, str) else raw
        if not isinstance(item, dict):
            raise BuiltinToolError(f"option {i} must be an object {{label, description?}}.")
        label = _one_line(item.get("label"))
        if not label:
            raise BuiltinToolError(f"option {i} needs a non-empty label.")
        if len(label) > ASK_USER_LABEL_MAX_CHARS:
            raise BuiltinToolError(
                f"the label of option {i} is too long ({len(label)} characters); use at most "
                f"{ASK_USER_LABEL_MAX_CHARS}, and put detail in its description."
            )
        if label.casefold() in seen:
            raise BuiltinToolError(f"option labels must be different; {label!r} appears twice.")
        seen.add(label.casefold())
        raw_description = item.get("description")
        if raw_description is not None and not isinstance(raw_description, str):
            raise BuiltinToolError(f"the description of option {i} must be a string.")
        description = _one_line(raw_description) or None
        if description is not None and len(description) > ASK_USER_DESCRIPTION_MAX_CHARS:
            raise BuiltinToolError(
                f"the description of option {i} is too long ({len(description)} characters); "
                f"use at most {ASK_USER_DESCRIPTION_MAX_CHARS}."
            )
        options.append({"label": label, "description": description})
    return PendingChoice(
        question=question,
        options=tuple(options),
        multiple=_flag(arguments, "multiple", False),
        allow_other=_flag(arguments, "allow_other", True),
    )


async def _secret_choice(
    ctx: BuiltinToolContext, record: Any, arguments: dict[str, Any]
) -> PendingChoice:
    """The secret question, after the rules that need the run and the employee: a tool of the run
    takes a secret, the employee's profile allows asking, and the turn is under its cap."""
    # Imported here: the profile service reaches the tool registry, which imports this module.
    from backend.services import security_profiles

    if not record.secret_tools:
        raise BuiltinToolError(SECRET_NO_TOOL_REFUSAL)
    choice = normalise_secret_question(arguments, record.secret_tools)
    if not await security_profiles.allows_secret_questions(ctx.user_id):
        raise BuiltinToolError(SECRET_PROFILE_REFUSAL)
    held = await turn_secrets.count(record.conversation_id, record.prompt_id, ctx.user_id)
    if record.conversation_id is not None and held >= ASK_USER_SECRET_MAX_PER_TURN:
        raise BuiltinToolError(
            f"You already hold {held} secrets in this turn, the most there can be "
            f"({ASK_USER_SECRET_MAX_PER_TURN}). Use the ones you have, or answer without asking "
            "for another."
        )
    return choice


async def ask_user(ctx: BuiltinToolContext, arguments: dict[str, Any]) -> dict[str, Any]:
    if automation_ceiling_ctx.get() is not None:
        raise BuiltinToolError(UNATTENDED_REFUSAL)
    if consult_nested_ctx.get():
        raise BuiltinToolError(CONSULT_REFUSAL)
    record = turn_gathered.get()
    if record is None or not record.can_pause:
        raise BuiltinToolError(NO_PAUSE_REFUSAL)
    if arguments.get("secret") is not None:
        choice = await _secret_choice(ctx, record, arguments)
    else:
        choice = normalise_question(arguments)
    # The turn pauses; the answer becomes this call's result when it resumes.
    raise TurnPausedError(TurnWaitReason.USER_CHOICE.value, choice=choice)


ASK_USER_SPEC = BuiltinToolSpec(
    name=BuiltinTool.ASK_USER,
    description=(
        "Ask the user to choose between options before you go on, e.g. which of several "
        "matching items to act on, or which way to proceed. Use it only when you cannot sensibly "
        "decide yourself and the choice matters; do not ask for what you can find out, and do not "
        "ask several questions in a row. The user sees your question and options as a card, picks "
        "(or skips), and you get the answer back as this tool's result: {answer: [the labels "
        "chosen], other_text?: what they typed under Other} or {declined: true} when they skip "
        "or do not answer, in which case decide yourself or say in your answer what you need. "
        f"Give {ASK_USER_MIN_OPTIONS} to {ASK_USER_MAX_OPTIONS} options, each with a short label "
        f"(at most {ASK_USER_LABEL_MAX_CHARS} characters) and, when it helps, a description (at "
        f"most {ASK_USER_DESCRIPTION_MAX_CHARS}). The question is one or two sentences, at most "
        f"{ASK_USER_QUESTION_MAX_CHARS} characters. Everything is shown as plain text: no "
        "markdown or links. By default the user may also type their own answer under Other; set "
        "allow_other to false for a strict choice. Set multiple to true to let them pick more than "
        "one. SECRET: to get a password or a one-time code that a tool needs, never to be shown "
        "to you, pass secret {label, tool, origin?} with the question and no options: label "
        f"(at most {ASK_USER_SECRET_LABEL_MAX_CHARS} characters) says what it is, e.g. 'Password "
        "for your example.com account'; tool is the tool of this run that will use it; origin "
        "is the site's address (https://host[:port]) when it is for one site. The user types it "
        "into a masked field and you get {secret: 'secret:N', origin?, tool} (or {declined: "
        "true}): put exactly 'secret:N' as the value of the tool's secret input and nothing "
        "else. You never see the value; it lasts only for this turn, and the tool, not "
        "CollHive, checks where it is used. Only when a tool of this run takes a secret; at "
        f"most {ASK_USER_SECRET_MAX_PER_TURN} per turn. It is not available in automations or "
        "when you are consulted by another persona."
    ),
    input_schema={
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "maxLength": ASK_USER_QUESTION_MAX_CHARS,
                "description": "What you need the user to decide, in one or two sentences.",
            },
            "options": {
                "type": "array",
                "minItems": ASK_USER_MIN_OPTIONS,
                "maxItems": ASK_USER_MAX_OPTIONS,
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "maxLength": ASK_USER_LABEL_MAX_CHARS},
                        "description": {
                            "type": "string",
                            "maxLength": ASK_USER_DESCRIPTION_MAX_CHARS,
                        },
                    },
                    "required": ["label"],
                    "additionalProperties": False,
                },
                "description": "The choices offered, each with a short label.",
            },
            "multiple": {
                "type": "boolean",
                "default": False,
                "description": "True to let the user pick more than one option.",
            },
            "allow_other": {
                "type": "boolean",
                "default": True,
                "description": "True (the default) adds an Other row where the user can type.",
            },
            "secret": {
                "type": "object",
                "properties": {
                    "label": {
                        "type": "string",
                        "maxLength": ASK_USER_SECRET_LABEL_MAX_CHARS,
                        "description": "What the value is, e.g. 'Password for your example.com "
                        "account'.",
                    },
                    "tool": {
                        "type": "string",
                        "description": "The tool of this run that will use the value.",
                    },
                    "origin": {
                        "type": "string",
                        "description": "The site it is for: https://host[:port], nothing after.",
                    },
                },
                "required": ["label", "tool"],
                "additionalProperties": False,
                "description": "Ask for a secret instead of a choice (no options).",
            },
        },
        "required": ["question"],
        "additionalProperties": False,
    },
    # It changes nothing in any system: a read-only ceiling must not turn it
    # into a hard denial (an automation gets the handler's sentence instead).
    read_only=True,
    handler=ask_user,
)
