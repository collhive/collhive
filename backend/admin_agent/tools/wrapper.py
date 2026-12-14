"""The Admin Control per-call safety wrapper — THE chokepoint.

Every Admin Control tool call must go through ``run_admin_tool``. It runs, in
order, for EVERY call:

  1. **Confirm-gate.** ``tool.mutating and not confirmed`` blocks dispatch
     UNTIL an explicit admin decision is obtained. Two shapes:

       - **No ``confirm_cb``** (a non-interactive caller — tests, or any
         future transport that hasn't wired one up): the gate blocks
         outright and returns a ``confirm_required`` result. The handler is
         never invoked. This was the ONLY behavior at first (every real tool was
         ``mutating=False`` then, so it was a no-op seam in practice); it
         still exists so a caller with no way to ask a human never
         accidentally executes a mutating call.
       - **``confirm_cb`` present** (the WS transport,
         ``backend.api.admin.agent_ws``): ``await confirm_cb(tool, args)`` —
         the injected transport asks the admin (over the within-turn WS
         confirm-request/reply round-trip) and returns their decision as a
         bool. **Approved** → falls through into the SAME validate/execute/
         audit path below as any ``confirmed=True`` call (dual audit: this
         module's ``tool_result`` trace event AND, for a real write, the
         ``audit_admin_actions`` row written by the service layer).
         **Declined, or the confirm request timed out (identical
         treatment — see ``ADMIN_CONFIRM_TIMEOUT_SECONDS``)** → the handler
         is NEVER invoked; returns a clean ``declined`` result (a *result*,
         never a raised exception a caller has to catch specially).

     Every branch of the gate — confirm_required, approved, declined — writes
     an ``admin_confirm`` trace event recording what was asked and the
     outcome, BEFORE falling through to execute (on approval) or returning
     (on confirm_required/declined). The gate decision lives HERE, in this
     one chokepoint — a transport (WS today) injects only the yes/no
     callback, never the gate logic itself. This is deliberate: it is the
     same shape a future confirm-before-mutating gate for the EMPLOYEE chat
     tool loop will inject into its own chokepoint
     (``_execute_skill_call`` in ``agents/groups/base.py``).
  2. **Input validation** against ``tool.input_model``.
  3. **Execution** via ``tool.handler``, which calls the shared service
     layer (``backend/services/...``). ``NotFoundError``/``ServiceError`` (and,
     as a safety net, any other exception) are mapped to a clean ``error``
     ``AdminToolResult`` — never an exception that escapes this function. This
     differs from the PersonaSubagent wrapper's RBAC-denial handling
     (which re-raises so pydantic-ai's tool loop terminates the turn): here,
     ALL outcomes — including the confirm-gate denial — are *results*, per
     the design (the admin tool loop is expected to keep
     going and let the model react, e.g. by asking the user to confirm).
  4. **Audit.** Every branch above writes exactly one audit row before
     returning — success, error, AND confirm-denied.

## Audit-writer grounding (read this before changing it)

The per-call audit row is written via ``write_trace_event`` into
``audit_trace_events``, NOT via ``write_audit_tool_call_step`` into
``audit_tool_call_steps``. Concretely, three things rule
out the latter:

  - ``AuditToolCallStep`` (``audit_tool_call_steps``) has **no ``actor``
    column at all** — but the "audit home" decision (and the
    test requirements) call for a row tagged ``actor="admin_agent"``.
    ``AgentTraceEvent`` (``audit_trace_events``) is the one governance table
    that actually carries ``actor`` as a free-text column, and it is already
    the table admin-agent LLM calls use for this purpose (see
    ``backend/admin_agent/agent.py`` -> ``run_agent_with_retry(actor="admin_agent")``).
  - ``audit_tool_call_steps.status`` is a DB CHECK constraint over the closed
    ``AuditStepStatus`` set (``success`` / ``rbac_denied`` / ``autonomy_denied``
    / ``error``) — it has no value for "confirmation required", and adding one
    needs a migration extending ``ck_audit_tool_call_steps_status``. No
    migration is added here, so the interim choice below applies.
  - ``audit_tool_call_steps``'s ``skill_name``/``skill_group``/``mcp_server``/
    ``mcp_tool`` columns are all NOT NULL and shaped for the PersonaSubagent's
    MCP-skill dispatch specifically. Admin Control tools aren't
    skills routed through an MCP server — repurposing those columns with
    sentinel values would be a stretch for a table whose own docstring scopes
    it to "the multi-step Subagent execution".

``audit_trace_events.event_type`` is ALSO a DB-CHECK-constrained closed set
(``TraceEventType``). It once had no dedicated "confirmation required" value and
reused ``TraceEventType.AUTONOMY_DENIED`` as an interim placeholder, flagged
for reconsideration. **That is resolved**: migration
``0074`` adds a dedicated ``TraceEventType.ADMIN_CONFIRM`` ("admin_confirm"),
used for every confirm-gate outcome — ``confirm_required`` (no ``confirm_cb``),
``approved``, and ``declined`` (explicit decline or a timed-out confirm
request) — distinguished by the JSONB ``payload``'s ``status``/``approved``
fields, not by separate event types (no CHECK growth needed per outcome).
``AUTONOMY_DENIED`` is no longer written by this module. Success/error still
reuse the existing ``TOOL_RESULT``/``ERROR`` event types, which already fit
without any reuse stretch.

It also adds the "what changed" governance-ledger row for a REAL write: a
mutating tool call, approved via ``confirm_cb`` (or called with
``confirmed=True`` directly), executes through the service layer
(``backend/services/automation_blocks.py``), which writes its own
``audit_admin_actions`` row (``write_admin_action``) — this module never
writes one itself, only the tool-trace (``admin_confirm`` + ``tool_result``).
A ``confirm_required``/``declined`` outcome never reaches the service layer,
so it never produces an ``audit_admin_actions`` row — that ledger only ever
records an actually-applied change. This module — the read path plus the
confirm-gate — must never
write one.

## View-effect accumulator

``AdminToolAuditCtx`` also carries ``actions: list[AgentAction]`` — the
per-turn view-plane-effect accumulator threaded alongside ``audit_event_id``/
``seq``. On a successful call whose tool declares ``on_success_ui``, step 4
below resolves it (``_resolve_ui_effect``) against the handler's result and
extends this list with EVERY action the effect resolves to — not just one.
``UiEffect`` can carry both ``navigate`` and ``focus`` at once (all six
``create_*`` tools do), and both must reach the client: ``navigate`` first,
then ``focus`` (see ``_resolve_ui_effect``'s docstring — an earlier fix covered a
regression where only the first-declared field's action was ever appended, so
``FocusElement`` was never emitted by any real tool). ``AdminAgent._run_with_tools``
(``agent.py``) reads this list back out at the end of the turn and returns it
as ``AdminAgentResponse.actions`` — the same wire channel the OFF (structured-
output) path already populates, so the client's existing generic
``useAgentActions`` interpreter needs no change. Resolution happens ONLY on
``status="success"`` — an error or confirm-gate denial never contributes a
view effect.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from pydantic import ValidationError

from backend.admin_agent.actions import AgentAction, FocusElement, NavigateTo
from backend.admin_agent.tools.registry import AdminTool, Ref, UiEffect
from backend.admin_agent.tools.results import AdminToolResult
from backend.constants import SERVICE_SECRET_SCRUB_MIN_CHARS
from backend.db.constants import TraceEventType
from backend.services.actor import Actor
from backend.services.confirm_details import approved_confirm_details
from backend.services.errors import ServiceError
from backend.telemetry.writer import write_trace_event

logger = logging.getLogger(__name__)

# The actor tag every Admin Control tool-call audit row carries — matches the
# value already used for admin-agent LLM calls (backend/admin_agent/agent.py).
ADMIN_AGENT_ACTOR = "admin_agent"


@dataclass
class AdminToolAuditCtx:
    """Per-turn audit + view-effect context threaded through every
    ``run_admin_tool`` call.

    Mirrors the ``audit_event_id``/``seq`` pair already threaded through
    ``AdminAgent.run`` (see ``backend/api/admin/agent.py``, which mints
    ``audit_event_id = uuid4()`` and ``seq = [0]`` per turn). ``seq`` is a
    mutable single-element list so every call within a turn advances the same
    shared counter — the convention already used throughout ``agents/llm.py``
    and ``agents/groups/base.py``.

    ``audit_event_id`` is a soft link (no DB FK), exactly like
    ``AgentTraceEvent.audit_event_id`` elsewhere — nothing in this module
    requires a parent ``audit_tool_calls`` row to already exist.

    ``actions`` is the per-turn view-plane-effect
    accumulator — see the module docstring's "View-effect accumulator"
    section. A plain mutable list, appended to in call order across the whole
    turn (mirrors ``seq``'s shared-counter-via-closure pattern).
    """

    audit_event_id: UUID
    seq: list[int] = field(default_factory=lambda: [0])
    actions: list[AgentAction] = field(default_factory=list)
    # Set once a MUTATING
    # tool's handler has been dispatched this turn — even one that then
    # errored, since the write may have landed. From then on the turn is
    # never re-run from its prompt (no retry, no backup hop): a re-run
    # could re-propose the same write behind a fresh Approve card.
    mutating_executed: bool = False


def _audit(ctx: AdminToolAuditCtx, event_type: TraceEventType, payload: dict) -> None:
    write_trace_event(ctx.audit_event_id, ctx.seq[0], event_type, ADMIN_AGENT_ACTOR, payload)
    ctx.seq[0] += 1


def _resolve_ref(value: Any, result: Any) -> Any:
    """Resolve a ``UiEffect`` field value against a tool's return value.

    A plain string passes through unchanged. A ``Ref`` is a dotted path
    rooted at ``result`` (see ``Ref``'s docstring) — walked via dict-get or
    attribute-get at each segment, short-circuiting to ``None`` if any segment
    is missing. A ``Ref`` with a ``template`` formats the picked value into it
    (a route carrying a record id); a miss stays ``None``, never a
    template with a hole in it.
    """
    if not isinstance(value, Ref):
        return value
    obj: Any = result
    parts = value.path.split(".")
    if parts and parts[0] == "result":
        parts = parts[1:]
    for part in parts:
        if obj is None:
            return None
        obj = obj.get(part) if isinstance(obj, dict) else getattr(obj, part, None)
    if obj is not None and value.template is not None:
        return value.template.format(obj)
    return obj


def _resolve_ui_effect(effect: UiEffect, result: Any) -> list[AgentAction]:
    """Resolve one tool's declarative ``on_success_ui`` into the concrete
    ``AgentAction``(s) for the turn's view-effect accumulator.

    Deliberately minimal: only ``navigate``/``focus`` map to
    existing ``AgentAction`` wire types today. ``refresh`` has no
    corresponding action type yet (a ``Resource`` enum + action is future
    work) and is silently skipped.

    Returns a **list**, not a single-or-None action: every
    field that resolves to something actionable contributes its own action,
    in declaration order — ``navigate`` first, then ``focus``. All six
    ``create_*`` write tools set BOTH fields (``navigate`` to a literal
    route, ``focus=Ref("result.id")``), so a single-return-wins shape here
    would always emit the navigate and never the focus — which is exactly
    what shipped before this fix: the frontend selector attribute was
    correct, but the backend never emitted ``FocusElement`` for any real
    tool because ``navigate`` was checked (and returned) first. A field
    whose value resolves to nothing (e.g. a ``Ref`` that misses) simply
    contributes no action, rather than short-circuiting the rest.
    """
    actions: list[AgentAction] = []
    if effect.navigate is not None:
        route = _resolve_ref(effect.navigate, result)
        if route:
            actions.append(NavigateTo(route=str(route)))
    if effect.focus is not None:
        focus_id = _resolve_ref(effect.focus, result)
        if focus_id:
            actions.append(FocusElement(selector=f'[data-agent-id="{focus_id}"]'))
    return actions


ConfirmCallback = Callable[[AdminTool, dict], Awaitable[bool]]
"""Injected transport for the confirm-gate.

Given the tool about to run and its raw (unvalidated) args, asks the admin for
an explicit yes/no and returns the decision. The ONLY implementation today is
the WS confirm request/reply round-trip built in
``backend.api.admin.agent_ws``; this module never imports that transport —
the callback is the whole seam. A callback that raises is NOT specially
handled here (see the confirm gate below): letting a raised exception from a
bug in the callback propagate out of ``run_admin_tool`` is deliberate — a
broken confirm mechanism must fail loudly, not be quietly swallowed into a
false "declined".
"""


#: The secret values typed into this turn's tool calls (``AdminTool.secret_args``), collected
#: as the calls arrive. ``agent_ws`` sets a list for the turn and, once it is over, scrubs every
#: value from what it would send or store (debug payloads, the answer, the stored prompt). A
#: plain mutable list so a tool call running in a child task appends to the turn's own.
turn_secret_values: ContextVar[list[str] | None] = ContextVar("turn_secret_values", default=None)

#: A value shorter than the service secrets' own scrub floor is not scrubbed from free text (it
#: would mangle ordinary words); the structural redactions (trace, card, frame) apply to every
#: length.
MIN_SCRUBBED_SECRET_LENGTH = SERVICE_SECRET_SCRUB_MIN_CHARS


def _note_secret_values(tool: AdminTool, args: dict) -> None:
    sink = turn_secret_values.get()
    if sink is None:
        return
    for name in tool.secret_args:
        value = args.get(name)
        # A number sent as a secret is scrubbed in its written form too (a bool is not a secret).
        if isinstance(value, int | float) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str) and len(value) >= MIN_SCRUBBED_SECRET_LENGTH:
            if value not in sink:
                sink.append(value)


def trace_args(tool: AdminTool, args: dict) -> dict:
    """*args* as the trace may keep them: the fields a tool lists in
    ``redact_args`` (code, a call's arguments) become ``{sha256, size}`` of their
    JSON, so the trace says who ran what without holding the content. A field in
    ``secret_args`` keeps only its length: not even a hash, which would let a short
    secret be guessed from the trace."""
    if not tool.redact_args and not tool.secret_args:
        return args
    out = dict(args)
    for name in tool.secret_args:
        if name in out and out[name] is not None:
            out[name] = {"redacted": True, "length": len(str(out[name]))}
    for name in tool.redact_args:
        if name in out and out[name] is not None:
            raw = (
                out[name]
                if isinstance(out[name], str)
                else json.dumps(out[name], sort_keys=True, default=str)
            )
            data = raw.encode()
            out[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    return out


def _card_for_trace(tool: AdminTool, details: Any) -> dict:
    """The confirm card as the trace keeps it: whole, or - for a tool that sets
    ``redact_card`` (its rows and notes hold a code diff or arguments) - the row
    labels only."""
    if details is None:
        return {}
    if tool.redact_card:
        return {"confirm_rows": [[row[0]] for row in details.rows], "confirm_notes": []}
    return {"confirm_rows": details.rows, "confirm_notes": details.notes}


async def run_admin_tool(
    tool: AdminTool,
    args: dict,
    *,
    actor: Actor,
    audit_ctx: AdminToolAuditCtx,
    confirmed: bool = False,
    confirm_cb: ConfirmCallback | None = None,
) -> AdminToolResult:
    """Execute one attempted Admin Control tool call. See the module docstring."""
    token = approved_confirm_details.set(None)
    try:
        return await _run_admin_tool(
            tool,
            args,
            actor=actor,
            audit_ctx=audit_ctx,
            confirmed=confirmed,
            confirm_cb=confirm_cb,
        )
    finally:
        approved_confirm_details.reset(token)


async def _run_admin_tool(
    tool: AdminTool,
    args: dict,
    *,
    actor: Actor,
    audit_ctx: AdminToolAuditCtx,
    confirmed: bool = False,
    confirm_cb: ConfirmCallback | None = None,
) -> AdminToolResult:
    """Execute one attempted Admin Control tool call. See the module docstring."""
    _note_secret_values(tool, args)
    audited_args = trace_args(tool, args)

    # --- 1. confirm gate -----------------------------------------------------
    if tool.mutating and not confirmed:
        if confirm_cb is None:
            # No way to ask anyone — block outright. (The original only behavior.)
            _audit(
                audit_ctx,
                TraceEventType.ADMIN_CONFIRM,
                {
                    "tool": tool.name,
                    "status": "confirm_required",
                    "gate": "admin_confirm_required",
                    "mutating": True,
                    "args": audited_args,
                },
            )
            return AdminToolResult(
                tool_name=tool.name,
                status="confirm_required",
                error=(
                    f"Tool {tool.name!r} is mutating and requires an explicit admin "
                    "confirmation before it can execute."
                ),
            )

        # A confirm_cb is available: ask, then audit exactly what was asked
        # and decided — BEFORE branching on the answer, so an approval and a
        # decline are both recorded identically up to this point.
        # Tools that can say what they are about to do (``confirm_details``)
        # compute it BEFORE the question; the card shows it and, once
        # approved, the handler writes exactly that (``approved_confirm_details``).
        details = None
        args_valid = True
        parsed = None
        try:
            parsed = tool.input_model.model_validate(args)
        except ValidationError:
            args_valid = False  # reported below, on the existing invalid-args path
        if tool.confirm_details is not None and args_valid:
            try:
                details = await tool.confirm_details(parsed, actor=actor)
            except Exception as exc:  # any failure: no card, an audited error result
                message = str(exc) or type(exc).__name__
                logger.exception("confirm_details hook of %r failed", tool.name)
                _audit(
                    audit_ctx,
                    TraceEventType.ERROR,
                    {"tool": tool.name, "status": "error", "error": message, "args": audited_args},
                )
                return AdminToolResult(tool_name=tool.name, status="error", error=message)
        approved_confirm_details.set(details)
        approved = await confirm_cb(tool, args)
        _audit(
            audit_ctx,
            TraceEventType.ADMIN_CONFIRM,
            {
                "tool": tool.name,
                "status": "approved" if approved else "declined",
                "gate": "admin_confirm",
                "mutating": True,
                "args": audited_args,
                "approved": approved,
                **_card_for_trace(tool, details),
            },
        )
        if not approved:
            # Declined (explicit "no") OR the confirm request timed out — the
            # confirm_cb contract treats both identically (see its docstring
            # / ADMIN_CONFIRM_TIMEOUT_SECONDS). Never executes; a clean
            # result, not a raised exception.
            return AdminToolResult(
                tool_name=tool.name,
                status="declined",
                error=f"Tool {tool.name!r} was declined by the admin and was not executed.",
            )
        if tool.confirm_details is not None and args_valid and details is None:
            # A tool that shows a card writes only what the card showed: no
            # approved details, nothing to write.
            message = (
                f"Tool {tool.name!r} produced no confirmation details, so it was not executed."
            )
            _audit(
                audit_ctx,
                TraceEventType.ERROR,
                {"tool": tool.name, "status": "error", "error": message, "args": audited_args},
            )
            return AdminToolResult(tool_name=tool.name, status="error", error=message)
        # Approved: fall through into the SAME validate/execute/audit path
        # below as any confirmed=True call. `confirmed` is reassigned only
        # for clarity at the call site below (nothing re-checks the gate).
        confirmed = True

    # --- 2. validate input -----------------------------------------------------
    try:
        parsed_args = tool.input_model.model_validate(args)
    except ValidationError as exc:
        # No input value in the message (it goes to the trace and the model): where and why only.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}"
            for e in exc.errors(include_input=False, include_url=False)
        )
        message = f"Invalid arguments for tool {tool.name!r}: {problems}"
        _audit(
            audit_ctx,
            TraceEventType.ERROR,
            {"tool": tool.name, "status": "error", "error": message, "args": audited_args},
        )
        return AdminToolResult(tool_name=tool.name, status="error", error=message)

    # --- 3. execute -----------------------------------------------------
    if tool.mutating:
        audit_ctx.mutating_executed = True
    try:
        result = await tool.handler(parsed_args, actor=actor)
    except ServiceError as exc:
        message = str(exc)
        _audit(
            audit_ctx,
            TraceEventType.ERROR,
            {"tool": tool.name, "status": "error", "error": message, "args": audited_args},
        )
        return AdminToolResult(tool_name=tool.name, status="error", error=message)
    except Exception:
        # Safety net: an unexpected bug in a handler must still hand the
        # caller a reasoned result, not crash whatever loop is driving this
        # (a tool loop must always get a result it
        # can reason about).
        logger.exception("Unexpected error executing admin tool %r", tool.name)
        message = "Internal error executing this tool."
        _audit(
            audit_ctx,
            TraceEventType.ERROR,
            {"tool": tool.name, "status": "error", "error": message, "args": audited_args},
        )
        return AdminToolResult(tool_name=tool.name, status="error", error=message)

    # --- 4. success -----------------------------------------------------
    _audit(
        audit_ctx,
        TraceEventType.TOOL_RESULT,
        {"tool": tool.name, "status": "success", "args": audited_args},
    )
    if tool.on_success_ui is not None:
        audit_ctx.actions.extend(_resolve_ui_effect(tool.on_success_ui, result))
    return AdminToolResult(tool_name=tool.name, status="success", payload=result)
