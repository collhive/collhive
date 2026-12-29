"""Continuing a failed chat turn from where it stopped.

A tool loop that fails after some tool calls would, on ↻ Retry, run every call
again. Instead the failed attempt's gathered calls are kept — with the result
the model was sent for each (capped) — encrypted on the turn's error
reply (``messages.resume_state``), and a ``resume_of`` turn replays them to the
model as real tool call / tool return messages: nothing is dispatched again, and
the model carries on (it may call more tools).

This module is the shape of that record and the replay built from it. It has no
database or engine dependency, so the engine (``backend.agents.groups.base``),
the chat endpoint and the persistence layer all import it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.constants import (
    ASK_USER_SECRET_MAX_CHARS,
    ASK_USER_SECRET_PLACEHOLDER_PREFIX,
    RESUME_STATE_MAX_CHARS,
    RESUME_STATE_VERSION,
    TOOL_CONFIRM_DECLINED_MESSAGE,
    TOOL_CONFIRM_EXPIRED_MESSAGE,
    TOOL_CONFIRM_MAX_ARGUMENTS,
    TOOL_CONFIRM_VALUE_MAX_CHARS,
)

# The "call read_more" hints inside a cut marker. A replayed
# result's full text is not kept, so `read_more` could not page it: the hints
# are removed on replay (``…[N KB cut]…`` then says only that it was cut).
_HINT_IN_MARKER = re.compile(r" — call read_more with call=[\w.]+ to see the rest\]")
_HINT_IN_COUNT = re.compile(r" \(call read_more with call=[\w.]+\)")


class ResumeStateError(Exception):
    """A stored resume record that cannot be read (unknown version, bad JSON,
    wrong shape) — the turn is then not continuable."""


def strip_read_more_hints(value: Any) -> Any:
    """*value* with the ``read_more`` hints removed from every string in it."""
    if isinstance(value, str):
        return _HINT_IN_COUNT.sub("", _HINT_IN_MARKER.sub("]", value))
    if isinstance(value, list):
        return [strip_read_more_hints(v) for v in value]
    if isinstance(value, dict):
        return {k: strip_read_more_hints(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class ResumedCall:
    """One successful tool call of a failed attempt, as kept for a resume.

    ``tool_name`` is the model-facing name (what the model called), ``result``
    the JSON value the model was sent for it — the capped version when it was
    cut, never the full result — and ``arguments`` the call's recorded
    arguments (a built-in tool's redacted form). ``mcp_server_id``
    is ``None`` for a ``consult_persona`` call."""

    tool_name: str
    tool_call_id: str
    mcp_server_id: UUID | None
    mcp_server_name: str
    skill_name: str | None
    mcp_tool: str
    arguments: dict[str, Any]
    result: Any
    dispatch_via: str | None = None
    builtin: bool = False
    # SHA-256 hex digest of the call's canonical RAW arguments (the repeat-call
    # guard's key) - never the arguments themselves, so a built-in
    # tool's redacted content stays out of the record. ``None`` on
    # a record written without one (the key is then derived from `arguments`).
    repeat_digest: str | None = None
    # True when `arguments` is a built-in tool's redacted form, not what the
    # model sent: a replay says so beside the result.
    arguments_redacted: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "tool_call_id": self.tool_call_id,
            "mcp_server_id": str(self.mcp_server_id) if self.mcp_server_id else None,
            "mcp_server_name": self.mcp_server_name,
            "skill_name": self.skill_name,
            "mcp_tool": self.mcp_tool,
            "arguments": self.arguments,
            "result": self.result,
            "dispatch_via": self.dispatch_via,
            "builtin": self.builtin,
            "repeat_digest": self.repeat_digest,
            "arguments_redacted": self.arguments_redacted,
        }

    @classmethod
    def from_json(cls, raw: Any) -> ResumedCall:
        if not isinstance(raw, dict) or not isinstance(raw.get("arguments"), dict):
            raise ResumeStateError("a stored call is not an object")
        try:
            server_id = raw.get("mcp_server_id")
            return cls(
                tool_name=str(raw["tool_name"]),
                tool_call_id=str(raw["tool_call_id"]),
                mcp_server_id=UUID(str(server_id)) if server_id else None,
                mcp_server_name=str(raw["mcp_server_name"]),
                skill_name=str(raw["skill_name"]) if raw.get("skill_name") is not None else None,
                mcp_tool=str(raw["mcp_tool"]),
                arguments=raw["arguments"],
                result=raw.get("result"),
                dispatch_via=raw.get("dispatch_via"),
                builtin=raw.get("builtin") is True,
                repeat_digest=(
                    str(raw["repeat_digest"]) if raw.get("repeat_digest") is not None else None
                ),
                arguments_redacted=raw.get("arguments_redacted") is True,
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ResumeStateError("a stored call is malformed") from exc


@dataclass(frozen=True)
class ResumedWrite:
    """One explicitly mutating (server, tool) pair an earlier attempt of the
    turn dispatched, kept so a resumed turn's frames still name
    it: ``label`` is the wire value ``"<tool> (<server display name>)"``."""

    mcp_server_id: UUID
    mcp_tool: str
    label: str


#: How an ``ask_user`` question ended: the employee picked,
#: pressed Skip, or let it expire (24 h). The resumed attempt is told which
#: through ``ResumeState.pause_answer``.
USER_CHOICE_ANSWERED = "answered"
USER_CHOICE_SKIPPED = "skipped"
#: The outcome of any pause nobody answered within its 24 hours.
PAUSE_EXPIRED = "expired"
USER_CHOICE_EXPIRED = PAUSE_EXPIRED
USER_CHOICE_OUTCOMES = (USER_CHOICE_ANSWERED, USER_CHOICE_SKIPPED, USER_CHOICE_EXPIRED)
#: Every value a paused turn's answer may take on the runner queue
#: (``turn_request.answer``): the soft limit's Continue / Stop here, and how an
#: ``ask_user`` question ended. Never the answer's content - that lives in the
#: encrypted checkpoint.
#: How a tool's "ask before running" card ended: the employee
#: approved it, declined it, or let it expire (24 h, counted as declined).
TOOL_CONFIRM_APPROVED = "approved"
TOOL_CONFIRM_DECLINED = "declined"
TOOL_CONFIRM_EXPIRED = PAUSE_EXPIRED
#: Approved AND the employee chose "don't ask again": the call runs as
#: an approval and the grant is recorded before it does.
TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN = "approved_dont_ask_again"
TOOL_CONFIRM_OUTCOMES = (
    TOOL_CONFIRM_APPROVED,
    TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN,
    TOOL_CONFIRM_DECLINED,
    TOOL_CONFIRM_EXPIRED,
)
#: The outcomes that run the call.
TOOL_CONFIRM_APPROVING = (TOOL_CONFIRM_APPROVED, TOOL_CONFIRM_APPROVED_DONT_ASK_AGAIN)
#: A card ended by Stop (or a new prompt): never an answer, only a record.
TOOL_CONFIRM_STOPPED = "stopped"
PAUSED_ANSWERS = ("continue", "stop", *USER_CHOICE_OUTCOMES, *TOOL_CONFIRM_OUTCOMES)
#: The pause kinds a checkpoint may carry.
PAUSE_KINDS = ("tool_limit", "desktop", "user_choice", "tool_confirm")


@dataclass(frozen=True)
class SecretQuestion:
    """What makes a pending ``ask_user`` question a SECRET question (decision 2026-12-29): the
    employee types one value into a masked field, which goes to ONE tool of the turn and never to
    the model. Everything here is metadata the card shows; the value itself is sealed on the
    turn's prompt row (``backend.services.turn_secrets``) and is never part of a checkpoint."""

    #: One line (at most ``ASK_USER_SECRET_LABEL_MAX_CHARS``): "Password for your example.com
    #: account".
    label: str
    #: The tool that will use the value: its own name on its server, the server's id and the
    #: display text of the card ("Browser workspace · browser_type").
    tool: str
    server_id: UUID
    tool_label: str
    #: The site the value is for, ``https://host[:port]`` (``http://`` only for localhost); the
    #: tool - not CollHive - decides whether to use the value there.
    origin: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "tool": self.tool,
            "server_id": str(self.server_id),
            "tool_label": self.tool_label,
            "origin": self.origin,
        }

    @classmethod
    def from_json(cls, raw: Any) -> SecretQuestion:
        try:
            return cls(
                label=str(raw["label"]),
                tool=str(raw["tool"]),
                server_id=UUID(str(raw["server_id"])),
                tool_label=str(raw["tool_label"]),
                origin=str(raw["origin"]) if raw.get("origin") is not None else None,
            )
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise ResumeStateError("the pending secret question is malformed") from exc


@dataclass(frozen=True)
class PendingChoice:
    """The ``ask_user`` question a PAUSED turn waits on, kept in the
    encrypted checkpoint: the question as the employee sees it (already
    normalised and within the limits) and the model's pending call, which the
    resumed attempt completes with the answer as its result - the same run goes
    on, the call is never dispatched again."""

    question: str
    #: ``[{"label": str, "description": str | None}]``
    options: tuple[dict[str, Any], ...]
    multiple: bool
    allow_other: bool
    # The model's call: filled by the engine when the pause propagates out of
    # the dispatch (the handler does not know them).
    tool_call_id: str = ""
    tool_name: str = ""
    mcp_server_id: UUID | None = None
    mcp_server_name: str = ""
    mcp_tool: str = ""
    skill_name: str | None = None
    position: int = 0
    arguments: dict[str, Any] = field(default_factory=dict)
    repeat_digest: str | None = None
    # Set for a secret question: no options, nothing to choose.
    secret: SecretQuestion | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            **({"secret": self.secret.to_json()} if self.secret is not None else {}),
            "question": self.question,
            "options": [dict(o) for o in self.options],
            "multiple": self.multiple,
            "allow_other": self.allow_other,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "mcp_server_id": str(self.mcp_server_id) if self.mcp_server_id else None,
            "mcp_server_name": self.mcp_server_name,
            "mcp_tool": self.mcp_tool,
            "skill_name": self.skill_name,
            "position": self.position,
            "arguments": self.arguments,
            "repeat_digest": self.repeat_digest,
        }

    @classmethod
    def from_json(cls, raw: Any) -> PendingChoice:
        if not isinstance(raw, dict) or not isinstance(raw.get("options"), list):
            raise ResumeStateError("the pending question is malformed")
        try:
            server_id = raw.get("mcp_server_id")
            return cls(
                question=str(raw["question"]),
                options=tuple(
                    {
                        "label": str(o["label"]),
                        "description": (
                            str(o["description"]) if o.get("description") is not None else None
                        ),
                    }
                    for o in raw["options"]
                ),
                multiple=raw.get("multiple") is True,
                allow_other=raw.get("allow_other") is not False,
                tool_call_id=str(raw.get("tool_call_id") or ""),
                tool_name=str(raw.get("tool_name") or ""),
                mcp_server_id=UUID(str(server_id)) if server_id else None,
                mcp_server_name=str(raw.get("mcp_server_name") or ""),
                mcp_tool=str(raw.get("mcp_tool") or ""),
                skill_name=str(raw["skill_name"]) if raw.get("skill_name") is not None else None,
                position=int(raw.get("position", 0)),
                arguments=raw["arguments"] if isinstance(raw.get("arguments"), dict) else {},
                repeat_digest=(
                    str(raw["repeat_digest"]) if raw.get("repeat_digest") is not None else None
                ),
                secret=SecretQuestion.from_json(raw["secret"]) if raw.get("secret") else None,
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ResumeStateError("the pending question is malformed") from exc

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(str(o["label"]) for o in self.options)


@dataclass(frozen=True)
class ChoiceReply:
    """The employee's answer to a pending question, validated against it."""

    answer: tuple[str, ...] = ()
    other_text: str | None = None
    # A secret question's answer: the number of the secret the employee typed (``secret:N``). The
    # value is sealed on the prompt row, never here.
    secret_id: int | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"answer": list(self.answer), "other_text": self.other_text}
        if self.secret_id is not None:
            out["secret_id"] = self.secret_id
        return out

    @classmethod
    def from_json(cls, raw: Any) -> ChoiceReply:
        if not isinstance(raw, dict) or not isinstance(raw.get("answer"), list):
            raise ResumeStateError("the stored answer is malformed")
        other = raw.get("other_text")
        secret_id = raw.get("secret_id")
        return cls(
            answer=tuple(str(a) for a in raw["answer"]),
            other_text=str(other) if other is not None else None,
            secret_id=secret_id if isinstance(secret_id, int) and secret_id > 0 else None,
        )


def secret_placeholder(secret_id: int) -> str:
    """The text the model gets for secret number *secret_id*: ``secret:N``."""
    return f"{ASK_USER_SECRET_PLACEHOLDER_PREFIX}{secret_id}"


def user_choice_result(
    outcome: str, reply: ChoiceReply | None, choice: PendingChoice | None = None
) -> dict[str, Any]:
    """What the ``ask_user`` call returns to the model: ``{answer: [labels],
    other_text?}`` for an answer, ``{declined: true}`` for a skipped or expired
    question. A secret question's answer is ``{secret: "secret:N", origin?, tool}`` - a placeholder
    the model puts in the tool's secret input, never the value."""
    if outcome != USER_CHOICE_ANSWERED or reply is None:
        return {"declined": True}
    if reply.secret_id is not None and choice is not None and choice.secret is not None:
        result: dict[str, Any] = {"secret": secret_placeholder(reply.secret_id)}
        if choice.secret.origin:
            result["origin"] = choice.secret.origin
        result["tool"] = choice.secret.tool
        return result
    result: dict[str, Any] = {"answer": list(reply.answer)}
    if reply.other_text:
        result["other_text"] = reply.other_text
    return result


def user_choice_record(
    choice: PendingChoice, outcome: str, reply: ChoiceReply | None
) -> dict[str, Any]:
    """The finished question as kept for the answer's card (``ResumeState.choices``,
    ``messages.user_choices``) and for the trace row."""
    answered = outcome == USER_CHOICE_ANSWERED and reply is not None
    if choice.secret is not None:
        # A secret question: what it was for and whether it was given, never the value (nor its
        # length). The card collapses to "You gave: <label>".
        return {
            "call_id": choice.tool_call_id,
            "question": choice.question,
            "options": [],
            "multiple": False,
            "allow_other": False,
            "outcome": outcome if outcome in USER_CHOICE_OUTCOMES else USER_CHOICE_SKIPPED,
            "answer": [],
            "other_text": None,
            "secret": True,
            "label": choice.secret.label,
            "origin": choice.secret.origin,
            "tool": choice.secret.tool_label,
        }
    return {
        "call_id": choice.tool_call_id,
        "question": choice.question,
        "options": [dict(o) for o in choice.options],
        "multiple": choice.multiple,
        "allow_other": choice.allow_other,
        "outcome": outcome if outcome in USER_CHOICE_OUTCOMES else USER_CHOICE_SKIPPED,
        "answer": list(reply.answer) if answered and reply is not None else [],
        "other_text": reply.other_text if answered and reply is not None else None,
    }


def choice_secret_out(choice: PendingChoice) -> dict[str, Any] | None:
    """A secret question's card metadata (``UserChoiceSecretOut``): what it is, the tool's display
    text and the site; never a value."""
    if choice.secret is None:
        return None
    return {
        "label": choice.secret.label,
        "tool": choice.secret.tool_label,
        "origin": choice.secret.origin,
    }


def choice_card(record: dict[str, Any]) -> dict[str, Any]:
    """A finished question (``user_choice_record``) as the client's card
    (``UserChoiceOut``): the record without its engine call id."""
    return {k: v for k, v in record.items() if k != "call_id"}


def validate_choice_reply(
    choice: PendingChoice, answer: Any, other_text: Any, max_other_chars: int
) -> ChoiceReply | None:
    """*answer* / *other_text* from the client as a ``ChoiceReply`` of *choice*,
    or ``None`` when it is not a valid answer to it: every label must be one of
    the offered options (no duplicates), ``other_text`` only when the question
    allows it (trimmed, at most *max_other_chars*), and exactly one selection in
    all for a single-choice question, at least one for a multiple one."""
    if not isinstance(answer, list) or not all(isinstance(a, str) for a in answer):
        return None
    labels = tuple(answer)
    if len(set(labels)) != len(labels) or any(a not in choice.labels for a in labels):
        return None
    other: str | None = None
    if other_text is not None:
        if not isinstance(other_text, str):
            return None
        trimmed = other_text.strip()
        if trimmed:
            if not choice.allow_other or len(trimmed) > max_other_chars:
                return None
            other = trimmed
    selected = len(labels) + (1 if other is not None else 0)
    if selected < 1 or (not choice.multiple and selected != 1):
        return None
    return ChoiceReply(answer=labels, other_text=other)


def validate_secret_value(value: Any) -> str | None:
    """*value*, the text the employee typed into a secret question's masked field, when it can be
    one: a non-empty string of at most ``ASK_USER_SECRET_MAX_CHARS`` characters (not trimmed: a
    leading or trailing space may be part of a password), or ``None``."""
    if not isinstance(value, str) or not value or len(value) > ASK_USER_SECRET_MAX_CHARS:
        return None
    return value


@dataclass(frozen=True)
class ConsultResume:
    """The ``consult_persona`` call a tool card paused INSIDE: a
    consulted persona's nested run asked for a tool, so the turn paused with the
    outer model's consult call still open. Kept so the resumed attempt can run
    that consult again with the nested run's finished calls replayed (nothing
    the nested run already did is dispatched twice) and the card's answer
    applied to its pending call. ``persona_key`` and ``question`` are the
    arguments of the outer consult call."""

    tool_call_id: str
    position: int
    persona_key: str
    question: str
    persona_id: UUID
    nested_calls: tuple[ResumedCall, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "position": self.position,
            "persona_key": self.persona_key,
            "question": self.question,
            "persona_id": str(self.persona_id),
            "nested_calls": [c.to_json() for c in self.nested_calls],
        }

    @classmethod
    def from_json(cls, raw: Any) -> ConsultResume:
        if not isinstance(raw, dict):
            raise ResumeStateError("the pending consult is malformed")
        try:
            return cls(
                tool_call_id=str(raw["tool_call_id"]),
                position=int(raw.get("position", 0)),
                persona_key=str(raw["persona_key"]),
                question=str(raw["question"]),
                persona_id=UUID(str(raw["persona_id"])),
                nested_calls=tuple(ResumedCall.from_json(c) for c in raw.get("nested_calls") or []),
            )
        except (KeyError, ValueError, TypeError) as exc:
            raise ResumeStateError("the pending consult is malformed") from exc


@dataclass(frozen=True)
class PendingConfirm:
    """The tool call a PAUSED turn waits to be approved, kept in the
    encrypted checkpoint: the model's call, nothing of it dispatched yet. On
    Approve the resumed attempt runs it through the same chokepoint (the access
    check, the repeat-call check and the budget run again); on Decline it is
    completed with a result saying the employee declined - the same run goes on.

    ``arguments`` is the call's recorded form (what every trace and audit row
    holds - a built-in tool's redacted summary); ``raw_arguments`` what the tool
    runs with (only in this encrypted record). ``tool_label`` is the tool's
    display label (its title, else its name). ``consult`` is set when the call
    sits inside a consulted persona's nested run."""

    tool_call_id: str
    tool_name: str
    mcp_server_id: UUID
    mcp_server_name: str
    mcp_tool: str
    tool_label: str
    position: int
    arguments: dict[str, Any]
    raw_arguments: dict[str, Any]
    skill_name: str | None = None
    builtin: bool = False
    repeat_digest: str | None = None
    consult: ConsultResume | None = None
    # Decided when the card is raised: the tool's destructive
    # classification and whether the card may offer "Approve and don't ask again"
    # (the effective profile allows it and the admin's per-tool setting is not Ask).
    # The card frame carries both, so a client never decides the buttons itself; the
    # server re-checks the second at the answer and again when it records the grant.
    destructive: bool = False
    dont_ask_again_offered: bool = False

    @property
    def approval_key(self) -> tuple[str, str, str]:
        """What an approval is remembered by: server, tool and the digest of the
        raw arguments (the repeat-call guard's key) - an approval covers exactly
        this call, never the same tool with other arguments."""
        return (str(self.mcp_server_id), self.mcp_tool, self.repeat_digest or "")

    def to_json(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "mcp_server_id": str(self.mcp_server_id),
            "mcp_server_name": self.mcp_server_name,
            "mcp_tool": self.mcp_tool,
            "tool_label": self.tool_label,
            "position": self.position,
            "arguments": self.arguments,
            # Only when it differs (a built-in tool's redacted form): otherwise the
            # arguments are stored once and read back as both.
            "raw_arguments": (self.raw_arguments if self.raw_arguments != self.arguments else None),
            "skill_name": self.skill_name,
            "builtin": self.builtin,
            "repeat_digest": self.repeat_digest,
            "consult": self.consult.to_json() if self.consult is not None else None,
            "destructive": self.destructive,
            "dont_ask_again_offered": self.dont_ask_again_offered,
        }

    @classmethod
    def from_json(cls, raw: Any) -> PendingConfirm:
        if not isinstance(raw, dict) or not isinstance(raw.get("arguments"), dict):
            raise ResumeStateError("the pending tool call is malformed")
        try:
            raw_arguments = raw.get("raw_arguments")
            return cls(
                tool_call_id=str(raw.get("tool_call_id") or ""),
                tool_name=str(raw["tool_name"]),
                mcp_server_id=UUID(str(raw["mcp_server_id"])),
                mcp_server_name=str(raw["mcp_server_name"]),
                mcp_tool=str(raw["mcp_tool"]),
                tool_label=str(raw.get("tool_label") or raw["mcp_tool"]),
                position=int(raw.get("position", 0)),
                arguments=raw["arguments"],
                raw_arguments=raw_arguments
                if isinstance(raw_arguments, dict)
                else raw["arguments"],
                skill_name=str(raw["skill_name"]) if raw.get("skill_name") is not None else None,
                builtin=raw.get("builtin") is True,
                repeat_digest=(
                    str(raw["repeat_digest"]) if raw.get("repeat_digest") is not None else None
                ),
                consult=ConsultResume.from_json(raw["consult"]) if raw.get("consult") else None,
                destructive=raw.get("destructive") is True,
                dont_ask_again_offered=raw.get("dont_ask_again_offered") is True,
            )
        except ResumeStateError:
            raise
        except (KeyError, ValueError, TypeError) as exc:
            raise ResumeStateError("the pending tool call is malformed") from exc

    def card_arguments(self) -> tuple[list[dict[str, Any]], int]:
        """The arguments as the card shows them: ``(rows, more)`` - at most
        ``TOOL_CONFIRM_MAX_ARGUMENTS`` rows ``{name, value, truncated}`` with each
        value as text shortened to ``TOOL_CONFIRM_VALUE_MAX_CHARS``, and how many
        further arguments were left out. The recorded form, never the raw one."""
        rows: list[dict[str, Any]] = []
        items = list(self.arguments.items())
        for name, value in items[:TOOL_CONFIRM_MAX_ARGUMENTS]:
            text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, default=str)
            )
            truncated = len(text) > TOOL_CONFIRM_VALUE_MAX_CHARS
            rows.append(
                {
                    "name": str(name),
                    "value": text[:TOOL_CONFIRM_VALUE_MAX_CHARS] if truncated else text,
                    "truncated": truncated,
                }
            )
        return rows, max(len(items) - TOOL_CONFIRM_MAX_ARGUMENTS, 0)


@dataclass(frozen=True)
class ConfirmSettle:
    """A finished tool card the resumed run still has to act on (NOT stored): an
    approved call it must run, or - when the call sits inside a consulted
    persona's run - the answer its nested run must be given."""

    confirm: PendingConfirm
    outcome: str


def declined_message(confirm: PendingConfirm, outcome: str) -> str:
    """What the model is told about a call whose card was declined or expired."""
    template = (
        TOOL_CONFIRM_EXPIRED_MESSAGE
        if outcome == TOOL_CONFIRM_EXPIRED
        else TOOL_CONFIRM_DECLINED_MESSAGE
    )
    return template.format(tool=confirm.tool_label, server=confirm.mcp_server_name)


def declined_call(confirm: PendingConfirm, outcome: str) -> ResumedCall:
    """The finished call a declined (or expired) card leaves: its result says the
    employee declined and the tool did NOT run. Shaped like a tool's own error so
    the repeat-call guard never takes it for a finished call - the model may ask
    again, and be asked of."""
    return ResumedCall(
        tool_name=confirm.tool_name,
        tool_call_id=confirm.tool_call_id or f"tool_confirm_{confirm.position}",
        mcp_server_id=confirm.mcp_server_id,
        mcp_server_name=confirm.mcp_server_name,
        skill_name=confirm.skill_name,
        mcp_tool=confirm.mcp_tool,
        arguments=confirm.arguments,
        result={
            "isError": True,
            "declined": True,
            "content": [{"type": "text", "text": declined_message(confirm, outcome)}],
        },
        builtin=confirm.builtin,
        arguments_redacted=confirm.arguments != confirm.raw_arguments,
    )


#: The audit step text of a card that ended without the call running.
CONFIRM_NOT_RUN_SUMMARY = {
    TOOL_CONFIRM_DECLINED: "Not run: the user declined the request to run this tool",
    TOOL_CONFIRM_EXPIRED: "Not run: the request to run this tool expired after 24 hours",
}


def tool_confirm_record(confirm: PendingConfirm, outcome: str) -> dict[str, Any]:
    """The finished card as kept for its trace row and audit step."""
    return {
        "call_id": confirm.tool_call_id,
        "server": confirm.mcp_server_name,
        "mcp_server_id": str(confirm.mcp_server_id),
        "tool": confirm.mcp_tool,
        "arguments": confirm.arguments,
        "outcome": (
            outcome
            if outcome in (*TOOL_CONFIRM_OUTCOMES, TOOL_CONFIRM_STOPPED)
            else TOOL_CONFIRM_DECLINED
        ),
    }


@dataclass(frozen=True)
class PauseInfo:
    """Why a checkpoint belongs to a PAUSED turn, kept
    inside the encrypted checkpoint so nothing about the question is stored in
    clear: ``kind`` is ``tool_limit``, ``desktop`` or ``user_choice``; ``turn_id`` the id the
    turn's frames carry (the resumed attempt keeps it, so a client that
    followed the first one follows the rest); for ``tool_limit`` the
    question's numbers."""

    kind: str
    turn_id: str | None = None
    calls_made: int = 0
    soft_limit: int | None = None
    hard_limit: int | None = None
    # ``user_choice``: the question asked, and - once the employee
    # has answered it - their answer (stored here, encrypted with the rest of
    # the checkpoint, never in the request row, which is clear JSON).
    choice: PendingChoice | None = None
    reply: ChoiceReply | None = None
    # How the question ended (answered | skipped | expired), written at claim
    # time with the reply, so a requeued attempt keeps it (the queue request's
    # `answer` is not the record of it). For a ``tool_confirm`` pause:
    # approved | declined | expired.
    outcome: str | None = None
    # ``tool_confirm``: the tool call waiting to be approved.
    confirm: PendingConfirm | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "turn_id": self.turn_id,
            "calls_made": self.calls_made,
            "soft_limit": self.soft_limit,
            "hard_limit": self.hard_limit,
        }
        if self.choice is not None:
            out["choice"] = self.choice.to_json()
        if self.reply is not None:
            out["reply"] = self.reply.to_json()
        if self.outcome is not None:
            out["outcome"] = self.outcome
        if self.confirm is not None:
            out["confirm"] = self.confirm.to_json()
        return out

    @classmethod
    def from_json(cls, raw: Any) -> PauseInfo:
        if not isinstance(raw, dict) or raw.get("kind") not in PAUSE_KINDS:
            raise ResumeStateError("the pause record is malformed")
        try:
            soft, hard = raw.get("soft_limit"), raw.get("hard_limit")
            return cls(
                kind=str(raw["kind"]),
                turn_id=str(raw["turn_id"]) if raw.get("turn_id") is not None else None,
                calls_made=int(raw.get("calls_made", 0)),
                soft_limit=int(soft) if soft is not None else None,
                hard_limit=int(hard) if hard is not None else None,
                choice=(PendingChoice.from_json(raw["choice"]) if raw.get("choice") else None),
                reply=ChoiceReply.from_json(raw["reply"]) if raw.get("reply") else None,
                outcome=(
                    str(raw["outcome"])
                    if raw.get("outcome") in (*USER_CHOICE_OUTCOMES, *TOOL_CONFIRM_OUTCOMES)
                    else None
                ),
                confirm=PendingConfirm.from_json(raw["confirm"]) if raw.get("confirm") else None,
            )
        except (ValueError, TypeError) as exc:
            raise ResumeStateError("the pause record is malformed") from exc


@dataclass(frozen=True)
class ResumeState:
    """Everything a resumed turn needs of the failed attempt: the persona (and
    invoked skill) it ran as, the calls to replay, and ``calls_made`` — how many
    tool calls it attempted in all (a ``read_more`` page, which is not replayed,
    still counts toward the answer's limits)."""

    persona_id: UUID
    skill_id: UUID | None
    calls_made: int
    calls: tuple[ResumedCall, ...]
    # The writes the failed attempt dispatched (a consulted persona's and a
    # failed call's included): seeded into the resumed turn's write record, so
    # its error and pause frames keep reporting them.
    writes: tuple[ResumedWrite, ...] = ()
    # The answer's soft-limit question was already asked
    # (the employee chose Continue): the resumed attempt does not ask again, so
    # the soft limit is asked once per answer whatever happens in between; the
    # hard limit still holds.
    budget_asked: bool = False
    # The services whose target refused the employee's credential this
    # answer; the resumed attempt keeps refusing them before dispatch.
    rejected_services: tuple[UUID, ...] = ()
    # Set only on the checkpoint of a PAUSED turn.
    pause: PauseInfo | None = None
    # The ``ask_user`` questions this answer has put to the employee
    # and what they chose (``user_choice_record``), oldest first - what the
    # answer's collapsed "You chose: ..." cards are built from.
    choices: tuple[dict[str, Any], ...] = ()
    # The tool calls the employee approved this answer, as
    # ``(server id, tool, digest of the raw arguments)``. A call in this set does
    # not ask again - after a backup or retry re-run of the loop, a Continue of a
    # failed attempt, or a requeued resume - so an approval is spent on one call
    # and never asked twice.
    approvals: tuple[tuple[str, str, str], ...] = ()
    # The files this turn's earlier attempts delivered before they
    # paused, as the ids of their pending (already stored, encrypted)
    # attachments, in delivery order - never their bytes. Set only on a PAUSED
    # turn's checkpoint (and the per-call checkpoints of the attempt that
    # resumed it); the attempt that writes the reply adopts them.
    delivered_files: tuple[UUID, ...] = ()
    # NOT stored: a finished tool card the resumed run still has to act on.
    settle: ConfirmSettle | None = None
    # NOT stored: how the tool card this attempt resumes from ended
    # (approved | declined | expired); picks the carry-on instruction.
    resumed_from_confirm: str | None = None
    # NOT stored: how the employee answered the soft-limit question
    # (``continue`` | ``stop``), set on the state the resumed attempt is started
    # with. ``stop`` writes the answer from the gathered calls without tools.
    pause_answer: str | None = None
    # NOT stored: how the `ask_user` question this attempt resumes from ended
    # (answered | skipped | expired). Picks the carry-on instruction: nothing
    # failed, so the "stopped because of an error" one is wrong.
    resumed_from_choice: str | None = None

    def dumps(self) -> str:
        return json.dumps(
            {
                "v": RESUME_STATE_VERSION,
                "persona_id": str(self.persona_id),
                "skill_id": str(self.skill_id) if self.skill_id else None,
                "calls_made": self.calls_made,
                "calls": [c.to_json() for c in self.calls],
                "writes": [
                    {
                        "mcp_server_id": str(w.mcp_server_id),
                        "mcp_tool": w.mcp_tool,
                        "label": w.label,
                    }
                    for w in self.writes
                ],
                "budget_asked": self.budget_asked,
                "rejected_services": [str(s) for s in self.rejected_services],
                "pause": self.pause.to_json() if self.pause is not None else None,
                "choices": list(self.choices),
                "approvals": [list(a) for a in self.approvals],
                "delivered_files": [str(f) for f in self.delivered_files],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )

    @classmethod
    def loads(cls, text: str) -> ResumeState:
        try:
            raw = json.loads(text)
            if not isinstance(raw, dict) or raw.get("v") != RESUME_STATE_VERSION:
                raise ResumeStateError("unknown resume record version")
            skill = raw.get("skill_id")
            calls = tuple(ResumedCall.from_json(c) for c in raw["calls"])
            writes = tuple(
                ResumedWrite(
                    mcp_server_id=UUID(str(w["mcp_server_id"])),
                    mcp_tool=str(w["mcp_tool"]),
                    label=str(w["label"]),
                )
                for w in raw.get("writes") or []
            )
            return cls(
                persona_id=UUID(str(raw["persona_id"])),
                skill_id=UUID(str(skill)) if skill else None,
                calls_made=max(int(raw.get("calls_made", len(calls))), len(calls)),
                calls=calls,
                writes=writes,
                budget_asked=raw.get("budget_asked") is True,
                rejected_services=tuple(UUID(str(s)) for s in raw.get("rejected_services") or []),
                pause=PauseInfo.from_json(raw["pause"]) if raw.get("pause") else None,
                choices=tuple(c for c in raw.get("choices") or [] if isinstance(c, dict)),
                approvals=tuple(
                    (str(a[0]), str(a[1]), str(a[2]))
                    for a in raw.get("approvals") or []
                    if isinstance(a, list) and len(a) == 3
                ),
                delivered_files=tuple(UUID(str(f)) for f in raw.get("delivered_files") or []),
            )
        except ResumeStateError:
            raise
        except (KeyError, ValueError, TypeError) as exc:
            raise ResumeStateError("the resume record is malformed") from exc

    @property
    def consults(self) -> int:
        """How many of the calls were ``consult_persona`` handoffs (they count
        toward the turn's handoff limit)."""
        return sum(1 for c in self.calls if c.mcp_server_id is None)


def complete_user_choice(state: ResumeState) -> tuple[ResumeState, dict[str, Any] | None]:
    """The state of a turn paused on an ``ask_user`` question, once the question
    is settled: the pending call becomes a finished one whose result
    is the employee's answer - or ``{declined: true}`` when they skipped or it
    expired - so the resumed run replays it like any earlier call and the model
    goes on from there, the same run, nothing dispatched again. The pause is
    cleared and the finished question is added to ``choices``.

    Returns ``(state, record)`` with the ``user_choice_record`` of the question,
    or ``(state, None)`` unchanged when *state* is not paused on one."""
    pause = state.pause
    if pause is None or pause.kind != "user_choice" or pause.choice is None:
        return state, None
    choice = pause.choice
    # The outcome stored with the claim wins over the queue request's answer.
    outcome = pause.outcome if pause.outcome in USER_CHOICE_OUTCOMES else state.pause_answer
    if outcome not in USER_CHOICE_OUTCOMES:
        outcome = USER_CHOICE_ANSWERED if pause.reply is not None else USER_CHOICE_SKIPPED
    if outcome == USER_CHOICE_ANSWERED and pause.reply is None:
        outcome = USER_CHOICE_SKIPPED
    record = user_choice_record(choice, outcome, pause.reply)
    call = ResumedCall(
        tool_name=choice.tool_name,
        tool_call_id=choice.tool_call_id or f"ask_user_{choice.position}",
        mcp_server_id=choice.mcp_server_id,
        mcp_server_name=choice.mcp_server_name,
        skill_name=choice.skill_name,
        mcp_tool=choice.mcp_tool,
        arguments=choice.arguments,
        result=user_choice_result(outcome, pause.reply, choice),
        builtin=True,
        repeat_digest=choice.repeat_digest,
    )
    calls = (*state.calls, call)
    done = replace(
        state,
        calls=calls,
        calls_made=max(state.calls_made, choice.position + 1, len(calls)),
        pause=None,
        pause_answer=None,
        resumed_from_choice=outcome,
        choices=(*state.choices, record),
    )
    return done, record


def complete_tool_confirm(state: ResumeState) -> tuple[ResumeState, dict[str, Any] | None]:
    """The state of a turn paused on a tool card, once the card is settled.
    The pause is cleared and the card's outcome recorded; then

    - **declined / expired**, the call being the turn's own: the pending call
      becomes a finished one whose result says the employee declined, so the
      resumed run replays it like any earlier call and the model goes on - the same
      run, nothing dispatched;
    - **approved**: the call and its approval are kept (``approvals``,
      ``settle``) for the resumed run to execute through the chokepoint before the
      model's next round - the call is never planned again by the model;
    - the call inside a consulted persona's run: ``settle`` carries the answer
      for the nested run, whichever it is.

    Returns ``(state, record)`` with the ``tool_confirm_record`` of the card, or
    ``(state, None)`` unchanged when *state* is not paused on one."""
    pause = state.pause
    if pause is None or pause.kind != "tool_confirm" or pause.confirm is None:
        return state, None
    confirm = pause.confirm
    outcome = pause.outcome if pause.outcome in TOOL_CONFIRM_OUTCOMES else state.pause_answer
    if outcome not in TOOL_CONFIRM_OUTCOMES:
        outcome = TOOL_CONFIRM_DECLINED
    record = tool_confirm_record(confirm, outcome)
    approvals = state.approvals
    if outcome in TOOL_CONFIRM_APPROVING and confirm.approval_key not in approvals:
        approvals = (*approvals, confirm.approval_key)
    if outcome not in TOOL_CONFIRM_APPROVING and confirm.consult is None:
        call = declined_call(confirm, outcome)
        calls = (*state.calls, call)
        done = replace(
            state,
            calls=calls,
            calls_made=max(state.calls_made, confirm.position + 1, len(calls)),
            pause=None,
            pause_answer=None,
            resumed_from_confirm=outcome,
            approvals=approvals,
        )
        return done, record
    start = confirm.consult.position if confirm.consult is not None else confirm.position
    done = replace(
        state,
        calls_made=max(len(state.calls), start),
        pause=None,
        pause_answer=None,
        resumed_from_confirm=outcome,
        approvals=approvals,
        settle=ConfirmSettle(confirm, outcome),
    )
    return done, record


def storable(state: ResumeState) -> str | None:
    """The JSON to store for *state*, or ``None`` when it has nothing to
    replay (a PAUSED turn's state is kept even with no call: it still names the
    persona and the question) or is larger than ``RESUME_STATE_MAX_CHARS`` (the
    turn then offers ↻ Retry only)."""
    if not state.calls and state.pause is None:
        return None
    text = state.dumps()
    return text if len(text) <= RESUME_STATE_MAX_CHARS else None


@dataclass(frozen=True)
class SecretTool:
    """A tool of the answering run that takes a secret input (``x-collhive-secret``): what a
    secret question may name. ``model_name`` is the name the model calls it by, ``tool`` its
    own name
    on its server."""

    model_name: str
    tool: str
    server_id: UUID
    server_name: str
    inputs: tuple[str, ...]

    @property
    def label(self) -> str:
        """The card's text: "Browser workspace · browser_type"."""
        return f"{self.server_name} · {self.tool}"


@dataclass
class TurnGathered:
    """What a chat turn lets the engine record for a possible resume: the
    persona (and invoked skill) the answering run uses, and the live list of
    the run's successful tool calls (``SubagentToolCall``). Set per turn by
    ``backend.api.chat`` in ``turn_gathered``; read when the turn fails."""

    persona_id: UUID | None = None
    skill_id: UUID | None = None
    calls: list[Any] = field(default_factory=list)
    # The finished ``ask_user`` questions (``user_choice_record``),
    # seeded from the resumed attempt's state; and whether this turn can pause
    # for the employee's answer (a chat turn handed to a runner can).
    choices: list[dict[str, Any]] = field(default_factory=list)
    can_pause: bool = False
    # The tool calls the employee approved in this answer - see
    # ``ResumeState.approvals``. Seeded from the resumed attempt's state, added to
    # when a card is approved, and written into every checkpoint.
    approved: set[tuple[str, str, str]] = field(default_factory=set)
    # The answering run's shared attempt counter (its ``position_ref``): how
    # many tool calls were attempted in all, successful or not.
    position_ref: list[int] | None = None
    # The tool call the outer run has begun and
    # not finished (a ``SubagentToolCall`` with no result yet), or ``None``. A
    # turn that is stopped, or dies, during it keeps the call in its set with
    # an error result saying its outcome is unknown - it is never sent again.
    in_flight: Any = None
    # The last tool call the outer run BEGAN (a ``SubagentToolCall``
    # whose arguments are already the audit-safe form), kept after it ended or
    # failed - a failed call is in neither ``calls`` nor ``in_flight`` once the
    # exception propagates. What a failed turn's audit row names as its tool.
    # Bookkeeping built-ins (``suggest_next_prompt`` ...) are never recorded here.
    last_attempt: Any = None
    # The Supervisor's live per-call usage list (the same object
    # ``SupervisorResult.usage`` aggregates), so a failed turn's audit row can
    # carry the tokens spent before the failure.
    usage_acc: list[dict[str, Any]] | None = None
    # The answer's live ``ToolCallBudget`` (set by the Supervisor): the
    # checkpoint records whether its soft-limit question was already asked.
    budget: Any = None
    # Set by the chat turn: called when a model response starts a tool call -
    # whatever answer-looking text it streamed before it (a long preamble) was
    # a tool round's, not the answer. Never raises.
    tool_round_cb: Callable[[], None] | None = None
    # Set by the chat turn: writes the per-call checkpoint of the turn's prompt
    # (after every finished call, and before every dispatched one). Never
    # raises (the caller logs a failed write); ``None`` outside a chat turn.
    checkpoint_cb: Callable[[], Awaitable[None]] | None = None
    # The run stubbed some earlier tool results to make room (set by
    # `backend.agents.tool_loop_compaction`, a nested consult run's included).
    # Written to the assistant message when the turn ends - the quiet note.
    tool_results_compacted: bool = False
    # The conversation and the prompt this chat turn answers (what the typed secrets of a secret
    # question are sealed on and looked up by); ``None`` outside a chat turn.
    conversation_id: UUID | None = None
    prompt_id: UUID | None = None
    # The tools of the answering run that take a secret input, by the name the model calls them
    # by: set by the engine as it registers the run's tools (after access and the security
    # profile), read by ``ask_user``'s secret question.
    secret_tools: dict[str, SecretTool] = field(default_factory=dict)


turn_gathered: ContextVar[TurnGathered | None] = ContextVar("turn_gathered", default=None)


REDACTED_ARGUMENTS_NOTE = (
    "The arguments shown on this call are a redacted summary kept for privacy, "
    "not what you sent; the call ran with your original arguments and succeeded."
)


def replay_call_id(call: ResumedCall, index: int, fallback_id_prefix: str = "resumed") -> str:
    """The id a replay gives *call* (its engine id, else ``resumed_<index>``):
    what pairs its return with its call, and what keys the replayed result in
    the resumed run's memory."""
    return call.tool_call_id or f"{fallback_id_prefix}_{index}"


def replay_return_content(call: ResumedCall) -> Any:
    """What the replayed return of *call* holds: its result (read_more hints
    removed), and — when its arguments are a redacted summary — a note saying
    so, so the call does not look malformed to the model."""
    result = strip_read_more_hints(call.result)
    if not call.arguments_redacted:
        return result
    return {"note": REDACTED_ARGUMENTS_NOTE, "result": result}


def replay_messages(
    first_request: str | list[Any],
    calls: tuple[ResumedCall, ...],
    *,
    fallback_id_prefix: str = "resumed",
) -> list[ModelMessage]:
    """The messages that follow the conversation history in a resumed run:
    the prompt as the failed attempt first sent it (*first_request*: text, or
    text plus attachment parts), then each stored call as a model response
    holding the tool call and a request holding its return, in order. Each
    call gets its own response / request pair, which every provider's
    tool-use protocol accepts."""
    out: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=first_request)])]
    for i, call in enumerate(calls):
        call_id = replay_call_id(call, i, fallback_id_prefix)
        out.append(
            ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name=call.tool_name, args=call.arguments, tool_call_id=call_id
                    )
                ]
            )
        )
        out.append(
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name=call.tool_name,
                        content=replay_return_content(call),
                        tool_call_id=call_id,
                    )
                ]
            )
        )
    return out
