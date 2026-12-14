"""What a failed turn's audit row says of what the turn was doing.

A turn that fails before the Supervisor returns has no ``SupervisorResult`` to
describe it. The turn does know what it was doing - the persona and invoked skill
(``TurnGathered``), the last tool it began, the tokens spent so far - the same record
the Continue feature reads (``backend.agents.resume``). This module turns that record
into the audit row's columns, plus the failure's own three: ``error_code`` (the code
the ``turn_error`` trace row and the ``error`` frame carry), ``error_phase``
(``AuditErrorPhase``) and ``error_type`` (the exception's CLASS name).

Never the exception text: it can hold user data or a tool's echo of a credential, and
stays in the log. The tool's arguments are the audit-safe form the run recorded when it
began the call (a built-in tool's ``audit_arguments``); a call whose arguments were not
recorded through that hook gets the hook applied here - never more than a successful
row would hold.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select

from backend.agents.llm import _aggregate_usage
from backend.agents.resume import TurnGathered
from backend.builtin_tools.registry import get_spec as get_builtin_spec
from backend.db.constants import AuditErrorPhase
from backend.db.models.configuration import Skill
from backend.db.models.personas import Persona
from backend.services._session import session

logger = logging.getLogger(__name__)

#: A failure's code -> where it failed. Codes not listed fall to ``other``
#: (``internal_error`` and the access refusals are placed from what the turn had begun).
_PHASE_OF_CODE: dict[str, AuditErrorPhase] = {
    "routing_error": AuditErrorPhase.ROUTING,
    "persona_required": AuditErrorPhase.ROUTING,
    "skill_not_invocable": AuditErrorPhase.ROUTING,
    "no_skills": AuditErrorPhase.ROUTING,
    "llm_transient": AuditErrorPhase.MODEL,
    "model_output_limit": AuditErrorPhase.MODEL,
    "model_output_retries": AuditErrorPhase.MODEL,
    "model_refused": AuditErrorPhase.MODEL,
    "context_too_long": AuditErrorPhase.MODEL,
    "content_filtered": AuditErrorPhase.MODEL,
    "model_no_image_support": AuditErrorPhase.MODEL,
    "model_no_document_support": AuditErrorPhase.MODEL,
    "fallback_no_attachment_support": AuditErrorPhase.MODEL,
    "tool_error": AuditErrorPhase.TOOL,
    "undeclared_tool": AuditErrorPhase.TOOL,
    "oauth_transient_error": AuditErrorPhase.TOOL,
    "oauth_consent_error": AuditErrorPhase.TOOL,
    "oauth_server_not_found": AuditErrorPhase.TOOL,
    "answer_interrupted": AuditErrorPhase.ANSWER,
}

#: Codes whose phase depends on how far the turn got.
_PLACED_BY_PROGRESS = {"internal_error", "rbac_denied", "profile_denied"}


#: The exception classes of a failed tool dispatch. An automation run files such a failure
#: under ``internal_error`` (retryable), so the code alone cannot say "tool".
_TOOL_EXCEPTION_TYPES = frozenset({"McpCallError", "WrapperDispatchError"})


def error_phase_of(
    code: str, *, persona_known: bool, routed: bool, error_type: str | None = None
) -> AuditErrorPhase:
    """Where the turn failed, from its error *code* and how far it had got.
    ``persona_known``: a persona was chosen (or the turn's own, for a Continue);
    ``routed``: a routing call actually ran (the Supervisor with two or more personas).
    ``routing`` is only ever said of a turn that routed; a failure before a persona
    existed in a turn that never routed (loading the history, preparing attachments) is
    ``other``."""
    phase = _PHASE_OF_CODE.get(code)
    if phase is not None:
        return phase
    if code == "internal_error" and persona_known and error_type in _TOOL_EXCEPTION_TYPES:
        return AuditErrorPhase.TOOL
    if code in _PLACED_BY_PROGRESS:
        if persona_known:
            return AuditErrorPhase.TOOL if code != "internal_error" else AuditErrorPhase.OTHER
        return AuditErrorPhase.ROUTING if routed else AuditErrorPhase.OTHER
    return AuditErrorPhase.OTHER


@dataclass(frozen=True)
class FailedTurnAudit:
    """The audit-row columns a failed turn can fill. ``None`` = nothing known."""

    skill_group: str | None = None
    skill_name: str | None = None
    mcp_server: str | None = None
    mcp_server_id: UUID | None = None
    mcp_tool: str | None = None
    arguments: dict[str, Any] | None = None
    token_usage: dict[str, Any] | None = None
    dispatch_via: str | None = None
    error_code: str | None = None
    error_phase: str | None = None
    error_type: str | None = None


def audit_safe_arguments(call: Any) -> dict[str, Any] | None:
    """*call*'s arguments as the audit row may hold them. A call the run recorded
    through a built-in tool's ``audit_arguments`` hook already carries that form
    (``arguments_redacted``); one that did not gets the hook applied here, and a hook
    that fails records nothing (fail closed)."""
    arguments = getattr(call, "arguments", None)
    if not isinstance(arguments, dict):
        return None
    if getattr(call, "arguments_redacted", False) or not getattr(call, "builtin", False):
        return arguments
    spec = get_builtin_spec(call.mcp_tool)
    if spec is None or spec.audit_arguments is None:
        return arguments
    try:
        return spec.audit_arguments(arguments)
    except Exception:
        logger.warning("audit_arguments of %r failed", call.mcp_tool, exc_info=True)
        return {"redacted": True}


async def failed_turn_audit(
    gathered: TurnGathered | None,
    *,
    code: str | None,
    error_type: str | None,
    routed: bool = False,
) -> FailedTurnAudit:
    """The audit columns of a turn that failed with *code* (``None`` for a turn that
    ended some other way): persona, skill, the tool begun last with its audit-safe
    arguments, the tokens spent so far, and the failure's own code, phase and type.
    *routed*: a routing call ran. Never raises - a lookup that fails leaves its columns
    empty."""
    return await describe_failed_turn(
        persona_id=gathered.persona_id if gathered is not None else None,
        skill_id=gathered.skill_id if gathered is not None else None,
        call=gathered.last_attempt if gathered is not None else None,
        usage_calls=gathered.usage_acc if gathered is not None else None,
        code=code,
        error_type=error_type,
        routed=routed,
    )


async def describe_failed_turn(
    *,
    persona_id: UUID | None,
    skill_id: UUID | None,
    call: Any,
    usage_calls: list[dict[str, Any]] | None,
    code: str | None,
    error_type: str | None,
    routed: bool = False,
) -> FailedTurnAudit:
    """``failed_turn_audit`` from its parts: *call* is anything shaped like a
    ``SubagentToolCall`` / ``ResumedCall`` (a stopped paused turn has the stored one).
    A Stop is not an error: its ``error_type`` is always NULL."""
    phase = (
        error_phase_of(
            code, persona_known=persona_id is not None, routed=routed, error_type=error_type
        ).value
        if code is not None
        else None
    )
    if code == "stopped":
        error_type = None
    persona_name: str | None = None
    skill_name: str | None = getattr(call, "skill_name", None)
    try:
        async with session() as db:
            if persona_id is not None:
                persona_name = await db.scalar(select(Persona.name).where(Persona.id == persona_id))
            if skill_name is None and skill_id is not None:
                skill_name = await db.scalar(select(Skill.name).where(Skill.id == skill_id))
    except Exception:
        logger.warning("Looking up the persona and skill of a failed turn failed", exc_info=True)
    return FailedTurnAudit(
        skill_group=persona_name,
        skill_name=skill_name,
        mcp_server=getattr(call, "mcp_server_name", None),
        mcp_server_id=getattr(call, "mcp_server_id", None),
        mcp_tool=getattr(call, "mcp_tool", None),
        arguments=audit_safe_arguments(call) if call is not None else None,
        token_usage=_aggregate_usage(usage_calls) if usage_calls else None,
        dispatch_via=getattr(call, "dispatch_via", None),
        error_code=code,
        error_phase=phase,
        error_type=error_type,
    )
