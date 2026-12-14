"""Shared agent exceptions.

Exists so that exceptions raised at *different* layers of the agent stack but
handled at a *single* boundary (``backend/api/chat.py``'s turn handler, the
automations runner) are the SAME class object — not two same-named classes that
an ``except`` clause silently fails to catch.

That is not hypothetical: ``RBACDeniedError`` was previously defined twice —
once in ``agents/supervisor.py`` (group-level denial) and once in
``agents/groups/base.py`` (skill-level denial). ``chat.py`` imported only the
supervisor's, so a **skill-level** denial fell through to the generic
``except Exception``: the user saw "An internal error occurred" instead of
"Access denied", and the audit row was written ``status=error`` instead of
``rbac_denied`` — making skill-level denials invisible to an admin querying
denials, and contradicting ARCHITECTURE's "Field population by status" matrix.

This module is the canonical home. It deliberately imports nothing from the
agent modules, so both ``supervisor.py`` and ``groups/base.py`` can import it
without a cycle (``supervisor`` already imports ``groups.base``, so the
dependency cannot run the other way).
"""

from typing import Any, Literal

#: Which axis of ``SkillUnavailableError`` fired — carried so the error-matrix branch that renders
#: the owner-facing message (``backend/automations/graph_runner.py``) can name the actual
#: remedy instead of a one-size-fits-all "has been disabled" sentence.
SkillUnavailableReason = Literal["persona_disabled", "skill_disabled"]


class RBACDeniedError(Exception):
    """Raised when none of the user's connected personas offers the skill.

    Covers every enforcement point — the Supervisor's fresh re-read that
    the persona it picked is still live, the Subagent's per-call
    ``check_access`` (``ProfileDeniedError`` below for its profile half),
    the ``consult_persona`` guard and the
    automation pinned-skill gate — deliberately
    as one class, so a single ``except RBACDeniedError`` at the turn
    boundary catches every denial.

    The exception message carries the denied persona/skill name for the audit
    trail; the user-facing frame must NOT (skill-name redaction happens at the
    render layer — leaking the name would enable skill-name probing).

    ``skill_display_name`` is an OPTIONAL,
    separate channel for a caller that has a legitimate reason to name the
    skill to its own audience — today only the automations runner, whose
    owner already picked the block naming this skill from an admin-curated
    library (not the chat skill-name-probing concern above). Defaults to
    ``None``; every pre-existing raise site is unaffected (positional
    ``message`` only).

    ``persona_name`` / ``skill_name`` (``persona_name`` replaced
    the legacy ``group_name``) are a SEPARATE, ADMIN-ONLY channel: the
    persona the denial was evaluated under and the skill's name, carried on
    the exception so
    the turn-boundary handler (``backend/api/chat.py``, the automations
    runner) can populate the ``audit_tool_calls.skill_group``/``skill_name``
    columns even though the turn produced no ``SupervisorResult`` (a denial
    raises before one exists). This is DISTINCT from
    ``skill_display_name`` above — that one is read by a caller that shows
    the name to the automation's OWNER; these two are read only by the
    server-side audit write and must never be threaded into any
    employee-facing frame (WS ``error`` frame, persisted assistant message,
    trace payload) — see ``rbac_denied``'s redaction rule.
    Both default to ``None``; every pre-existing raise site is unaffected.
    """

    def __init__(
        self,
        message: str,
        *,
        skill_display_name: str | None = None,
        persona_name: str | None = None,
        skill_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.skill_display_name = skill_display_name
        self.persona_name = persona_name
        self.skill_name = skill_name


class ProfileDeniedError(RBACDeniedError):
    """Raised when the user's SECURITY PROFILE denies the server or the tool
    being called (a profile has no skill list since
    migration 0109) — the profile half of the single gate
    (``backend.rbac.enforce.check_access``).

    A subclass of ``RBACDeniedError`` on purpose: every existing ``except
    RBACDeniedError`` boundary (chat, the automations runner, the consult
    guard) still catches it and records ``rbac_denied``; a boundary that
    wants to say "your security profile does not allow this" catches this
    class FIRST. ``profile_name`` is OWNER/USER-facing (it is the user's
    own profile); the message and ``skill_name`` follow
    ``RBACDeniedError``'s admin-audit-only rule, and no channel ever
    carries a tool name to the user.
    """

    def __init__(
        self,
        message: str,
        *,
        profile_name: str | None,
        skill_display_name: str | None = None,
        persona_name: str | None = None,
        skill_name: str | None = None,
    ) -> None:
        super().__init__(
            message,
            skill_display_name=skill_display_name,
            persona_name=persona_name,
            skill_name=skill_name,
        )
        self.profile_name = profile_name


class PersonaDoesNotOfferSkillError(RBACDeniedError):
    """An AI step of an admin blueprint runs under the persona through which its owner
    reaches the blueprint — and THAT persona does not offer the step's
    skill (any more). Refused at run start (``run_graph``) and, as a
    backstop, at the step (``ai_step_dispatch.run_library_skill_step``),
    before any model call.

    A subclass of ``RBACDeniedError`` so ``run_graph``'s denial branch
    handles it like a pinned skill the owner lost: the run closes
    ``rbac_denied``, the instance goes to ``status='error'`` and the owner
    resumes it once fixed. ``reason`` is the closed refusal code the trace
    row and the owner's message carry; ``persona_display_name`` is
    OWNER-facing (the persona the owner reaches the blueprint through — they
    already see it on their board), like ``skill_display_name``."""

    reason = "persona_does_not_offer_skill"

    def __init__(
        self,
        message: str,
        *,
        persona_display_name: str,
        skill_display_name: str | None = None,
        persona_name: str | None = None,
        skill_name: str | None = None,
    ) -> None:
        super().__init__(
            message,
            skill_display_name=skill_display_name,
            persona_name=persona_name,
            skill_name=skill_name,
        )
        self.persona_display_name = persona_display_name


class PersonalSkillDormantError(RBACDeniedError):
    """A PERSONAL skill pinned by the owner's own automation is
    dormant: the owner is no longer connected to the persona it was taught
    on (its home persona), or that persona is disabled. Refused before any
    model call. A subclass of ``RBACDeniedError`` so every existing
    boundary records ``rbac_denied``; ``persona_display_name`` is
    OWNER-facing — the owner's message names the persona only, never the
    skill; the skill's name stays in the admin-only
    exception message."""

    def __init__(self, message: str, *, persona_display_name: str) -> None:
        super().__init__(message, persona_name=persona_display_name)
        self.persona_display_name = persona_display_name


class AutomationPersonaUnreachableError(RBACDeniedError):
    """An employee's OWN automation belongs to one persona and
    its owner can no longer reach it: disconnected from it, or it is
    disabled. The automation is kept (dormant) and every run — schedule,
    webhook, manual, resume — is refused at start, before any step. A
    subclass of ``RBACDeniedError`` so every boundary records
    ``rbac_denied``; ``persona_display_name`` is OWNER-facing (the owner
    already sees that persona) — the message names the persona only, never a
    skill."""

    def __init__(self, message: str, *, persona_display_name: str) -> None:
        super().__init__(message, persona_name=persona_display_name)
        self.persona_display_name = persona_display_name


class AutomationBrokenStepError(RBACDeniedError):
    """A personal-skill step of the owner's own automation points at a skill
    that was deleted. The automation is paused when
    the skill is deleted; this is the run-start backstop for a run that
    still got here (a manual run, a webhook). The owner replaces or removes
    the step, then resumes."""


class PersonaToolNotAttachedError(RBACDeniedError):
    """The persona-attached-tool gate (``check_tool_access``) refused a call:
    the run's persona no longer attaches the tool for this user (detached,
    or the persona was disconnected or disabled mid-run). A subclass of ``RBACDeniedError`` so every
    existing boundary records ``rbac_denied``; ``persona_display_name`` is
    OWNER-facing (the persona the run uses, which the owner already sees),
    the tool name stays in the admin-only message."""

    def __init__(self, message: str, *, persona_display_name: str) -> None:
        super().__init__(message, persona_name=persona_display_name)
        self.persona_display_name = persona_display_name


class NoRunPersonaError(RBACDeniedError):
    """A ``free_prompt`` AI step of an employee's OWN automation runs as
    their first connected, usable persona (every
    AI step runs as a persona) — and they reach none. Raised by
    ``ai_step_dispatch.run_free_prompt_step`` before any model call.

    A subclass of ``RBACDeniedError`` so ``run_graph``'s denial branch
    handles it like any lost access (``rbac_denied``, the instance to
    ``status='error'``, the owner resumes it once connected); that branch
    names the remedy — a persona connection — instead of a skill."""


class SkillUnavailableError(Exception):
    """Raised when a ``library_skill`` ai_step's pinned skill, or every
    persona through which its owner reaches it, has been disabled by an
    administrator (re-keyed onto personas).

    This is the ``enabled``-axis twin of the pinned-skill access gate: in
    chat, a disabled persona never enters the routing set and a disabled
    skill is never offered (``Supervisor.run``), so a ``library_skill``
    ai_step must refuse both too — it goes straight to a
    ``PersonaSubagent`` with a specific ``skill_id`` in hand.
    ``reason="persona_disabled"`` means every persona through which the
    owner reaches the skill is disabled (``personas.enabled``; the value
    was ``"group_disabled"`` — never persisted, so the
    rename touched no stored row). The governing principle (verbatim,
    maintainer): **an automation can never reach a capability
    the user couldn't reach themselves in chat, and may reach less.**

    Deliberately its own exception class, not a repurposed
    ``RBACDeniedError`` — this is a *configuration/availability* denial
    (nothing to do with the owner's persona connections or security
    profile; the SAME denial would fire for every user connected to that
    persona), whereas ``RBACDeniedError`` is an *access* denial. Keeping
    them distinct lets the error-matrix branch, the audit ``status``
    column, and an admin reading Audit Logs tell "this needs a persona
    connection" apart from "this persona/skill needs re-enabling" —
    different remedies, different people to page.

    Carries the same two channels ``RBACDeniedError`` does, for the same
    reasons: ``skill_display_name`` is OWNER-facing (the automation's owner
    already picked this block from an admin-curated library, so naming the
    skill in the error message is not a skill-name-probing concern the way
    it is in chat — mirrors ``RBACDeniedError.skill_display_name``);
    ``group_name``/``skill_name`` are ADMIN-AUDIT-ONLY, carried so the turn
    boundary (``backend/automations/runner.py::_execute_ai_step``) can
    populate ``audit_tool_calls.skill_group``/``skill_name`` even though no
    ``SupervisorResult`` exists (the denial raises before dispatch). Never
    threaded into any employee-facing frame.

    ``group_name`` and ``group_display_name`` keep their legacy attribute
    names but both carry the offering PERSONA's name
    (skill groups are gone). They stay two channels:
    ``group_name`` is admin-audit-only (above),
    ``group_display_name`` is the OWNER-facing label the
    ``persona_disabled`` render branch
    (``backend/automations/graph_runner.py``) quotes — back when
    ``group_name`` was a group's internal routing slug, quoting it there
    was the same category of bug ``skill_display_name`` exists to avoid.

    ``reason`` states WHICH axis fired —
    ``"persona_disabled"`` or ``"skill_disabled"`` — so the error-matrix
    branch that renders the owner-facing message
    (``backend/automations/graph_runner.py``) can name the actual remedy.
    The two axes need different words: a disabled PERSONA means the admin
    has nothing to act on by opening the (enabled) skill itself — they need
    to re-enable the *persona*; a disabled SKILL means the opposite.
    Collapsing both into one generic "has been disabled" sentence (as the
    first cut of this fix did) sent the admin to fix the wrong thing
    whenever the persona (then: the group), not the skill, was the
    disabled one. Required (no default) — every
    raise site in ``run_library_skill_step`` sets it explicitly, so a call
    site can't silently omit it and fall back to a guessed, possibly wrong,
    axis.
    """

    def __init__(
        self,
        message: str,
        *,
        reason: SkillUnavailableReason,
        skill_display_name: str | None = None,
        group_name: str | None = None,
        group_display_name: str | None = None,
        skill_name: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.skill_display_name = skill_display_name
        self.group_name = group_name
        self.group_display_name = group_display_name
        self.skill_name = skill_name


class TurnPausedError(Exception):
    """Raised inside a chat turn's tool loop when the turn must PAUSE: the soft tool-call limit asks
    the employee whether to go on (``kind`` ``"tool_limit"``), or a local-tool call needs the
    desktop app and none is connected (``kind`` ``"desktop"``).

    Not a failure: it propagates out of the run (every ``except Exception``
    on the way re-raises it) to ``backend/api/chat.py``, which stores the
    turn's checkpoint, marks the prompt ``paused`` and ENDS the turn's task - a
    paused turn holds no task, slot or connection. The call that triggered it
    was never dispatched; the resumed attempt's model plans it again.

    ``user_choice``: the ``ask_user`` tool asked the employee to
    choose between options; the call is completed with their answer when the
    turn resumes, not planned again.

    ``tool_confirm``: a tool the admin (or the workspace default) set
    to ask before running is about to be called; the call was not dispatched and
    runs only if the employee approves the card.

    ``calls_made`` is how many calls the answer had attempted before the one
    that paused (what the resumed attempt's limits count from); ``soft_limit``
    and ``hard_limit`` are the question's numbers (``tool_limit`` only)."""

    def __init__(
        self,
        kind: str,
        *,
        calls_made: int = 0,
        soft_limit: int | None = None,
        hard_limit: int | None = None,
        fallback_message: str = "",
        choice: Any = None,
        confirm: Any = None,
    ) -> None:
        super().__init__(f"turn paused: {kind}")
        self.kind = kind
        # ``user_choice``: the ``PendingChoice`` the ``ask_user``
        # handler built; the engine adds the model's call (id, server) as the
        # pause propagates out of the dispatch.
        self.choice = choice
        # ``tool_confirm``: the ``PendingConfirm`` of a tool that
        # asks before it runs - the call was NOT dispatched. Built whole by the
        # gate (``backend.agents.tool_confirm``); a call inside a consulted
        # persona's run gets its consult added as the pause propagates.
        self.confirm = confirm
        self.calls_made = calls_made
        self.soft_limit = soft_limit
        self.hard_limit = hard_limit
        # What a call that cannot pause (a consulted persona's nested run)
        # fails with instead.
        self.fallback_message = fallback_message
