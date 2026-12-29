"""Typed payload shapes for each TraceEventType value.

These are documentation types — the DB stores payloads as raw JSONB dicts.
The frontend uses these shapes to render the Detailed View trace panel.
"""

from typing import Any, Literal

from pydantic import BaseModel


class RoutedPayload(BaseModel):
    """The ``group_routed`` event (the event type keeps its legacy name):
    the persona that answers the turn.
    ``reason`` says how it was chosen — ``single_persona`` (the
    conversation selects one persona: no Supervisor call), ``routed`` (the
    Supervisor picked it among two or more) or ``skill_invoked`` (the
    employee invoked one of its skills; ``skill_id`` is that skill).
    Streamed unconditionally as the ``routed`` WS frame, which carries the
    persona's display fields only — never the skill (the
    redaction rule; ``skill_id`` stays on the detailed-view trace row)."""

    persona_id: str
    persona_name: str
    persona_icon_url: str | None = None
    reason: Literal["single_persona", "routed", "skill_invoked"] | None = None
    skill_id: str | None = None


class ClarificationRequestedPayload(BaseModel):
    question: str


class RbacCheckPayload(BaseModel):
    persona_name: str | None = None
    skill_name: str | None = None
    # Set on a persona-direct call's check.
    mcp_tool: str | None = None
    granted: bool


class RbacDeniedPayload(BaseModel):
    persona_name: str | None = None
    skill_name: str | None = None
    # "security_profile" when the user's own
    # security profile refused (the tool, its server or the skill) rather
    # than no persona offering the skill. Absent on a persona denial.
    reason: str | None = None


class SkillSelectedPayload(BaseModel):
    skill_name: str


class ToolSelectedPayload(BaseModel):
    """``tool_selected``: the persona
    called one of the tools it attaches, no skill involved — the twin of
    ``skill_selected``. Emitted only after ``check_tool_access`` allowed the
    call, so it never names a tool the employee was refused."""

    persona_name: str
    mcp_server: str
    mcp_tool: str


class IdentityProxiedPayload(BaseModel):
    integration: str
    auth_type: str
    per_user_identity: bool | None = None


class ToolCalledPayload(BaseModel):
    tool: str
    arguments: dict[str, Any]
    # Set in a chat turn only: the server the call went to, and
    # its `mutating` classification (`_mutating_for_call`) — absent when the
    # classification failed. Read back for a reloaded prompt's write warning.
    mcp_server_id: str | None = None
    mcp_server: str | None = None
    mutating: bool | None = None
    # Set when the ask-before-running gate decided no card was needed:
    # `user` (the employee's own "don't ask again" grant), `tool` (the admin's
    # Don't ask) or `workspace` (the default says no card).
    ask_skipped: Literal["user", "tool", "workspace"] | None = None


class ModelCutPayload(BaseModel):
    """That a tool result was cut before the model saw it: the
    ``call`` id ``read_more`` takes, the characters sent to the model and the
    characters of the full result (the row's own ``result`` keeps the full
    one). Sizes only — never any text, so a redacted result stays redacted."""

    call: str
    sent_chars: int
    full_chars: int


class ToolResultCompactedPayload(BaseModel):
    """The ``tool_result_compacted`` event: an old tool result was
    replaced by a short stub in the context of the tool loop. ``tool`` is the
    tool's model-facing name, ``tool_call_id`` the engine's id for the call and
    ``call`` the ``read_more`` id that shows the result again; the sizes are
    characters (the result in full, as it sat in the context, and the stub), and
    ``estimated_tokens`` / ``threshold_tokens`` the context estimate against the
    line (60% of the called model's window). Ids, a name and sizes only - never
    any of the result's text."""

    tool: str
    tool_call_id: str
    call: str
    full_chars: int
    sent_chars: int
    stub_chars: int
    estimated_tokens: int
    threshold_tokens: int


class ToolResultPayload(BaseModel):
    result: Any
    # Set only when the result sent to the model was cut.
    model_cut: ModelCutPayload | None = None


class ResponseSynthesizedPayload(BaseModel):
    response_length: int


class ErrorPayload(BaseModel):
    error: str
    tool: str | None = None


class PersonaConsultedPayload(BaseModel):
    """A ``consult_persona`` handoff attempt (re-keyed
    onto personas — the target is
    another persona the conversation selects; ``target_skill_id`` is always
    ``None`` since then and kept only so a legacy trace row still reads).

    Emitted ONCE, with a terminal ``status``, for an attempt REFUSED before
    the nested run ever starts (``rbac_denied``, or ``limit`` when
    ``MAX_HANDOFFS_PER_TURN`` was already used this turn — see
    ``_check_consult_guards`` in ``backend/agents/groups/base.py``). Emitted
    TWICE for an attempt that PASSES the guards — once with
    ``status="started"`` (``tool_calls`` always 0) right before the nested
    ``PersonaSubagent.run``, once at the end with the outcome. ``status``
    values:

      started      — about to run the nested persona (drives the mid-turn
                     "consulting <persona>…" chip).
      success      — the nested run produced an answer (``tool_calls`` is the
                     count of the nested run's own SUCCESSFUL tool calls).
      rbac_denied  — the invoking user can no longer use the target
                     persona (I1/I2).
      error        — the nested run raised before producing a result.
      limit        — refused structurally (I4): either `MAX_HANDOFFS_PER_TURN`
                     was already used this turn, or the nested run's own
                     dispatch hit the answer's shared tool-call budget
                     before producing any successful call.

    Streamed unconditionally as the ``consult`` WS frame, so it names the
    persona and carries opaque ids only — never the skill's name (the
    redaction rule).
    """

    target_persona_id: str
    target_persona_name: str
    target_skill_id: str | None = None
    status: Literal["started", "success", "rbac_denied", "error", "limit"]
    tool_calls: int = 0
    # On the final row of a consult whose answer was cut before
    # the consulting model saw it (a consult has no ``tool_result`` row).
    model_cut: ModelCutPayload | None = None


class ToolLimitPausedPayload(BaseModel):
    """``tool_limit_paused``: the tool loop paused at the
    answer's SOFT tool-call limit — once per answer — to ask the employee
    whether to continue. ``calls_made`` is how many calls the answer had
    attempted; ``outcome`` how the pause ended: ``continue`` (the loop ran
    on, up to ``hard_limit``), ``stop`` (the employee chose Stop here) or
    ``timeout`` (no answer in time, counted as Stop - rows from before the change,
    whose question had a time limit; it has none now). After a stop the
    answer is summarised from what was gathered, with no ``step_limit_reached``
    row. The row is written by the attempt that RESUMES
    the paused turn with the employee's answer (the pausing attempt writes a
    ``turn_paused`` row)."""

    calls_made: int
    soft_limit: int
    hard_limit: int | None
    outcome: Literal["continue", "stop", "timeout"]


class UserChoicePayload(BaseModel):
    """``user_choice``: a question the ``ask_user`` tool put to the
    employee, and how it ended - written by the attempt that RESUMES the paused
    turn (the pausing attempt wrote ``tool_called`` and a ``turn_paused`` row with
    ``reason`` ``user_choice``). ``question`` and ``options`` are what the model
    wrote (plain text); ``outcome`` is ``answered`` (``answer`` holds the labels
    chosen, ``other_text_chars`` how long what they typed under Other was), ``skipped`` (Skip) or
    ``expired`` (no answer within 24 hours). A skipped or expired question gave
    the model ``{declined: true}``."""

    question: str
    options: list[dict[str, str | None]]
    multiple: bool
    allow_other: bool
    outcome: Literal["answered", "skipped", "expired"]
    answer: list[str]
    # What the employee typed under Other is recorded as its length ONLY
    # (decision 2026-10-29): the text stays in the encrypted checkpoint and the
    # stored answer message.
    other_text_chars: int
    # The engine's id for the call, so a requeued attempt writes the row once.
    call_id: str = ""
    # The turn's prompt id: the row is written once per (prompt, call).
    prompt_id: str = ""
    # A SECRET question (decision 2026-12-29): what it was for - never the value and never its
    # length (``other_text_chars`` is 0). ``tool`` is the card's "Server · tool" text.
    secret: bool = False
    label: str | None = None
    origin: str | None = None
    tool: str | None = None


class ToolConfirmPayload(BaseModel):
    """``tool_confirm``: a tool that asks before running, and how the
    card ended - written by the attempt that RESUMES the paused turn (the pausing
    attempt wrote a ``turn_paused`` row with ``reason`` ``tool_confirm``).
    ``arguments`` are recorded as on the tool call itself (a built-in tool's
    redacted form). ``outcome``: ``approved`` (the tool then ran: its own
    ``tool_called`` / ``tool_result`` rows follow), ``approved_dont_ask_again`` (the same,
    and the employee chose not to be asked about this tool again),
    ``declined``, ``expired`` (no
    answer within 24 hours, counted as declined), ``stopped`` (the employee pressed Stop
    or sent a new prompt while the card waited: the call never ran) - the model was told
    the call was not run - or ``not_preapproved`` (an unattended automation step, where the
    owner had not approved the tool for the step: the call was refused)."""

    call_id: str = ""
    prompt_id: str = ""
    server: str
    tool: str
    arguments: dict[str, Any]
    outcome: Literal[
        "approved",
        "approved_dont_ask_again",
        "declined",
        "expired",
        "stopped",
        "not_preapproved",
    ]
