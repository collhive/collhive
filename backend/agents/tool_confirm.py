"""The "ask before running" gate of the tool chokepoint.

Runs for every tool call of a persona's loop (``PersonaSubagent._execute_skill_call``)
AFTER the access check (RBAC, security profile) and the repeat-call check, BEFORE
anything is dispatched:

* Chat (a turn that can pause): when the tool asks (``decide_ask``) and the
  employee has not already approved this exact call, the turn PAUSES -
  ``TurnPausedError("tool_confirm")`` carries the whole pending call; the caller
  stores the checkpoint and the turn holds no task, slot or connection. An
  approved call (``TurnGathered.approved``) never asks again.
* A WRITE in an unattended automation step (any AI step of an employee's own
  automation, ``automation_step_ctx``): a tool classified read-only needs nothing here; any
  other (mutating or unclassified) runs only if its owner approved it for that step and the
  workspace still allows automations to write (read live, per call). Otherwise the call is
  refused with a result naming the tool, traced as ``autonomy_denied`` and audited. The access
  checks before the gate (RBAC, the security profile, the tool view) are unchanged: an approval
  never widens them.
* An unattended automation step (``automation_step_ctx``): nobody can click, so a
  tool that asks runs only if its owner pre-approved it for that step; otherwise
  the call is refused with a result that names the tool and says why, and the
  refusal is traced and audited. A read-only ceiling (every admin blueprint block)
  never asks: it already refuses everything that is not read-only.
* A chat turn skips the card too when the employee chose "don't ask again" for the
  tool (``decide_ask`` reads it per call, so a grant recorded earlier in the same
  turn already applies); an automation step never reads that grant.
* A built-in call its tool marks as FORCED (``BuiltinToolSpec.forces_ask`` - issue
  a non-empty ``approve_tools``, which lets tools run unattended) ALWAYS shows
  the card: the grant, the admin's ``dont_ask`` and a ``never`` default are all
  ignored, the card never offers "don't ask again", and it names the tools being
  approved. With nobody who can be asked (a run that cannot pause) the call is
  refused instead of going through.
* Any other run (a direct call with no turn record, no automation): nobody to
  ask, nothing paused - the call goes on, as before this feature.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from backend.agents.automation_ctx import (
    AutomationStepScope,
    automation_ceiling_ctx,
    automation_step_ctx,
)
from backend.agents.exceptions import TurnPausedError
from backend.agents.resume import PendingConfirm, turn_gathered
from backend.builtin_tools.registry import get_spec as get_builtin_spec
from backend.constants import (
    AUTOMATION_WRITE_NOT_APPROVED_MESSAGE,
    AUTOMATION_WRITES_DISABLED_MESSAGE,
    TOOL_CONFIRM_FORCED_UNASKABLE_MESSAGE,
    TOOL_CONFIRM_NOT_PREAPPROVED_MESSAGE,
)
from backend.db.constants import (
    AuditStepStatus,
    MaxAutonomy,
    McpServerKind,
    TraceEventType,
    TurnWaitReason,
)
from backend.mcp_client.mutating import infer_destructive
from backend.services import tool_ask_grants, tool_confirm
from backend.services.automation_writes import automations_allow_writes
from backend.telemetry.writer import write_audit_tool_call_step, write_trace_event

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


#: Why the gate let the CURRENT call go on without a card: ``user`` (the
#: employee's own "don't ask again" grant), ``tool`` (the admin's ``dont_ask``) or
#: ``workspace`` (the default says no card). ``None`` when the call was approved, a card
#: was raised, or the gate did not apply. Set per call by ``confirm_gate`` and read by the
#: dispatch to put it on the call's ``tool_called`` trace row, so an auditor can tell a
#: grant from an admin setting or the default.
ask_skipped_ctx: ContextVar[str | None] = ContextVar("ask_skipped_ctx", default=None)


@dataclass(frozen=True)
class GateCall:
    """The call the gate looks at (all of it known before dispatch)."""

    mcp_server_id: UUID
    user_id: UUID
    server_name: str
    server_kind: str | None
    mcp_tool: str
    tool_name: str
    tool_call_id: str
    position: int
    skill_name: str | None
    persona_name: str
    arguments: dict[str, Any]
    raw_arguments: dict[str, Any]
    digest: str


def _forced(call: GateCall) -> bool:
    """Whether the built-in tool being called marks THIS call as one that always asks
    (``BuiltinToolSpec.forces_ask``). Judged on the raw arguments."""
    if call.server_kind != McpServerKind.BUILTIN:
        return False
    spec = get_builtin_spec(call.mcp_tool)
    return spec is not None and spec.forces_ask is not None and spec.forces_ask(call.raw_arguments)


async def _forced_card_arguments(
    db: AsyncSession, call: GateCall, arguments: dict[str, Any]
) -> dict[str, Any]:
    """The card's arguments of a forced call, with ``approve_tools`` written as the
    names the employee reads ("Server: Tool label") instead of ids: the card names the
    tools being approved. The trace's pending record then holds names, never more."""
    out = dict(arguments)
    raw = call.raw_arguments.get("approve_tools")
    if not isinstance(raw, list):
        return out
    names: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            server_id = UUID(str(item.get("server_id")))
        except ValueError:
            names.append(str(item.get("tool")))
            continue
        names.append(
            await tool_confirm.tool_with_server_label(db, server_id, str(item.get("tool")))
        )
    out["approve_tools"] = names
    return out


async def _refuse_unapproved_write(
    call: GateCall,
    db: AsyncSession,
    scope: AutomationStepScope,
    audit_event_id: UUID,
    seq_ref: list[int],
    latency_ms: Callable[[], int],
    classify: Callable[[], Awaitable[bool | None]],
) -> str | None:
    """The refusal text of a write an own automation's step may not make, or
    ``None`` to go on. A tool classified read-only (``mutating`` is ``False``) is not a write.
    Any other runs only if approved for this step AND the workspace switch is still on."""
    mutating = await classify()
    if mutating is False:
        return None
    disabled = not await automations_allow_writes(db)
    if not disabled and (call.mcp_server_id, call.mcp_tool) in scope.approved:
        return None
    if not disabled:
        # A write that also ASKS keeps its refusal below (``tool_confirm`` trace,
        # "not approved for this automation step") - one refusal, not two.
        decision = await tool_confirm.decide_ask(
            db, call.mcp_server_id, call.mcp_tool, mutating=mutating, user_id=None
        )
        if decision.ask:
            return None
    reason = "writes_disabled" if disabled else "not_approved"
    label = await tool_confirm.tool_label(db, call.mcp_server_id, call.mcp_tool)
    write_trace_event(
        audit_event_id,
        seq_ref[0],
        TraceEventType.AUTONOMY_DENIED,
        "subagent",
        {
            "skill_name": call.skill_name,
            "mcp_tool": call.mcp_tool,
            "ceiling": MaxAutonomy.UNRESTRICTED,
            "mutating": mutating,
            "reason": reason,
        },
    )
    seq_ref[0] += 1
    write_audit_tool_call_step(
        audit_event_id,
        call.position,
        call.skill_name,
        call.persona_name,
        call.server_name,
        call.mcp_tool,
        AuditStepStatus.AUTONOMY_DENIED,
        (
            f"Not run: the workspace does not allow automations to write ({label})"
            if disabled
            else f"Not run: writes and was not approved for this automation step ({label})"
        ),
        latency_ms(),
        arguments=call.arguments,
        mcp_server_id=call.mcp_server_id,
    )
    template = (
        AUTOMATION_WRITES_DISABLED_MESSAGE if disabled else AUTOMATION_WRITE_NOT_APPROVED_MESSAGE
    )
    return template.format(tool=label, server=call.server_name)


async def confirm_gate(
    call: GateCall,
    *,
    db: AsyncSession,
    audit_event_id: UUID,
    seq_ref: list[int],
    latency_ms: Callable[[], int],
    classify: Callable[[], Awaitable[bool | None]],
) -> str | None:
    """``None`` to go on; the refusal text (an unattended step) to return to the
    model instead of dispatching; raises ``TurnPausedError`` to pause the turn.
    *classify* resolves the call's ``mutating`` (``False`` read-only) lazily - the
    tool's own setting needs none."""
    ask_skipped_ctx.set(None)
    ceiling = automation_ceiling_ctx.get()
    if ceiling == MaxAutonomy.READ_ONLY:
        return None
    scope = automation_step_ctx.get()
    record = turn_gathered.get()
    forced = _forced(call)
    if ceiling is None and (record is None or not record.can_pause):
        # A forced call needs the employee's click: nobody to ask means no call.
        return TOOL_CONFIRM_FORCED_UNASKABLE_MESSAGE if forced else None
    if ceiling is not None and scope is None:
        return None
    if (
        ceiling is None
        and record is not None
        and ((str(call.mcp_server_id), call.mcp_tool, call.digest) in record.approved)
    ):
        return None
    if ceiling is not None and scope is not None:
        refusal = await _refuse_unapproved_write(
            call, db, scope, audit_event_id, seq_ref, latency_ms, classify
        )
        if refusal is not None:
            return refusal
    if (
        ceiling is not None
        and scope is not None
        and (call.mcp_server_id, call.mcp_tool) in scope.approved
    ):
        return None
    # A chat turn reads the employee's own "don't ask again" grants; an
    # automation step never does - its owner's per-step approvals govern it.
    decision = await tool_confirm.decide_ask(
        db,
        call.mcp_server_id,
        call.mcp_tool,
        mutating=await classify(),
        user_id=call.user_id if ceiling is None else None,
        force_ask=forced and ceiling is None,
    )
    if not decision.ask:
        ask_skipped_ctx.set(decision.source)
        return None
    label = await tool_confirm.tool_label(db, call.mcp_server_id, call.mcp_tool)
    if ceiling is not None:
        message = TOOL_CONFIRM_NOT_PREAPPROVED_MESSAGE.format(tool=label, server=call.server_name)
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_CONFIRM,
            "subagent",
            {
                "call_id": call.tool_call_id,
                "prompt_id": "",
                "server": call.server_name,
                "tool": call.mcp_tool,
                "arguments": call.arguments,
                "outcome": "not_preapproved",
            },
        )
        seq_ref[0] += 1
        write_audit_tool_call_step(
            audit_event_id,
            call.position,
            call.skill_name,
            call.persona_name,
            call.server_name,
            call.mcp_tool,
            AuditStepStatus.ERROR,
            f"Not run: asks before running and was not approved for this automation step ({label})",
            latency_ms(),
            arguments=call.arguments,
            mcp_server_id=call.mcp_server_id,
        )
        return message
    arguments = await _forced_card_arguments(db, call, call.arguments) if forced else call.arguments
    pending = PendingConfirm(
        tool_call_id=call.tool_call_id,
        tool_name=call.tool_name,
        mcp_server_id=call.mcp_server_id,
        mcp_server_name=call.server_name,
        mcp_tool=call.mcp_tool,
        tool_label=label,
        position=call.position,
        arguments=arguments,
        raw_arguments=call.raw_arguments,
        skill_name=call.skill_name,
        builtin=call.server_kind == McpServerKind.BUILTIN,
        repeat_digest=call.digest,
        destructive=await infer_destructive(db, call.mcp_server_id, call.mcp_tool),
        # A forced call never offers "don't ask again".
        dont_ask_again_offered=not forced
        and await tool_ask_grants.dont_ask_again_offered(
            db, call.user_id, call.mcp_server_id, call.mcp_tool
        ),
    )
    raise TurnPausedError(
        TurnWaitReason.TOOL_CONFIRM.value, calls_made=call.position, confirm=pending
    )
