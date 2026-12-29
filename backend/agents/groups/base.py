"""PersonaSubagent — one persona-scoped run: the persona's own, or one
invoked skill under it.

Persona-keyed (supersedes the per-turn skill
routing): a chat turn goes to the persona, whose run registers every tool
the persona attaches (``persona_servers``), under its model and prompt —
``PersonaSubagent(persona_id, None)``. A skill is invoked explicitly (the
employee's ``/`` picker, or an automation's pinned skill):
``PersonaSubagent(persona_id, skill_id)`` registers the persona's tools PLUS
the skill's declared tools, appends the skill's instructions, and uses the
skill's model override when set. Every registered tool goes through the
per-call chokepoint below: ``check_access`` for a skill-declared tool,
``check_tool_access`` for a persona-attached one.

A turn may make up to its hard tool-call limit
(per persona and optional — none means unlimited; the lowest
set one across the conversation's selected personas —
``backend.agents.tool_limits``; an automation step uses the persona's own
``automation_tool_call_hard_limit``) of MCP tool
calls in a loop — call a tool, observe the result, decide, call again — driven
by a native pydantic-ai tool loop (``Agent(tools=[...])``). Each of the
skill's declared tools is registered as a real pydantic-ai ``Tool`` whose
JSON schema is the underlying MCP tool's own ``input_schema``; the model
chains calls itself.

The shared wrapper built by ``_build_skill_tool``/``_execute_skill_call`` is
the safety chokepoint: access (``check_access`` for the one tool being
called — persona offer + security profile), the automation
autonomy-ceiling gate, the declared-tool-set gate, and
 a personal skill's capability-neutrality re-check all run
**inside it, on every call** — one chokepoint in code, N enforcements at
runtime. This is load-bearing: a loop that checks RBAC once and then calls N
tools is a privilege-escalation bug.

A skill is redefined from a 1:1 MCP-tool wrapper into a task with a
DECLARED SET of tools (``skill_tools``, one row per ``(skill_id,
mcp_server_id, mcp_tool)``). ``skill_tools`` is AUTHORITATIVE —
there is no more fallback to a legacy single binding on ``Skill`` itself
(that column trio was dropped in migration 0083); a skill with zero
declared rows simply contributes no tools to the loop. One pydantic-ai
``Tool`` is now registered PER DECLARED TOOL, not per skill: a skill
declaring exactly one tool keeps its skill name as the model-facing tool
name (byte-identical to legacy, since every skill has exactly one declared
tool on migrated data — this is what keeps the behaviour identical and
the existing test suite a genuine regression net); a skill declaring more
than one composes ``{skill.name}__{mcp_tool}`` per tool via
``_compose_tool_name`` — globally-unique ``skill.name`` alone is NOT enough
to guarantee uniqueness here, because ``skill_tools``' own uniqueness key is
``(skill_id, mcp_server_id, mcp_tool)``, not ``(skill_id, mcp_tool)``: the
same ``mcp_tool`` can legally be declared on two different servers within
one skill, which the bare ``{skill}__{tool}`` form would collide on
(pydantic-ai rejects duplicate tool names at ``Agent(...)`` construction,
before any model round-trip — killing every turn routed to that skill).
``_compose_tool_name`` adds a deterministic per-server discriminator only in
that specific case, and also sanitizes/caps the result, since ``mcp_tool``
(unlike ``skill.name``) is unvalidated text that could otherwise reach the
provider's function-name grammar unsanitized.
Both ``mutating`` classification and the
declared-set membership check are resolved PER (mcp_server_id, mcp_tool),
not per skill — see ``_mutating_for_call``'s docstring for exactly when
that reads the declared ``skill_tools`` row's own admin-override
``mutating`` column (moved off ``skills.mutating``, see migration
0083) vs. computes live via ``infer_mutating`` (no override set) — since a
skill's declared tools can span multiple servers and carry multiple
different classifications.

Required-argument validation is retained, via each tool's
``args_validator`` hook — see ``_build_required_args_validator``.  It is NOT
redundant with the engine: ``Tool.from_schema`` builds its argument validator
as ``core_schema.any_schema()``, so pydantic-ai does **not** enforce the JSON
schema's ``required`` list locally (verified against pydantic-ai 1.106).

Skills, models, and personas are DB rows — adding a new persona requires no
Python code.

Persona-to-persona handoff: ``run()``'s
optional ``consultable`` argument registers ONE additional first-party tool,
``consult_persona``, through the SAME chokepoint file — see
``_build_consult_tool``/``_check_consult_guards``/``_execute_consult_call``.
It is not a skill call and dispatches no MCP tool itself; it runs a NESTED
``PersonaSubagent.run`` for the target skill under its persona, under the
INVOKING user's own access (I1), sharing this run's ``seq_ref``/
``position_ref`` counters (I3/I4) but never its ``consultable`` (a
consulted persona cannot itself consult — I4's "never nested" half) or its
message history (I5). See ``backend/constants.py``'s "Persona handoff"
section for the full
contract.

Tool-less skills: a skill uses ZERO or more MCP tools. When the
routed (or pinned, or consulted) skill contributes no registered tool —
it declares none, or every declared tool is left out this turn (denied by
the user's security profile, or on a disabled/missing server)
— ``run()`` does not raise: it makes ONE model call under the persona
prompt plus the skill's instructions with NO tool set (not even
``consult_persona``) and returns the text as ``direct_answer``, the same
shape a tool loop that never landed a call already returns. See
``_run_tool_less``.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

from pydantic_ai import Agent, BinaryContent, ModelRetry, RunContext, Tool
from pydantic_ai.capabilities import ProcessHistory
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import ToolReturn
from pydantic_ai.usage import UsageLimits

from backend.activity.inflight import track_tool_call
from backend.agents._history import HistoryFit, agent_fixed_chars
from backend.agents.automation_ctx import (
    automation_ceiling_ctx,
    consult_cut_prefix_ctx,
    consult_nested_ctx,
)
from backend.agents.backups import image_readers, readable_by
from backend.agents.backups import resolve_persona_skill_models as resolve_run_models

# Canonical, SHARED with the Supervisor's persona-level denial — re-exported here so
# `from backend.agents.groups.base import RBACDeniedError` keeps working. Two
# same-named classes was a live bug; see backend/agents/exceptions.py.
from backend.agents.chat_policy import screen_with_policy
from backend.agents.employee_text import NOTE_CLOSE as _NOTE_CLOSE
from backend.agents.employee_text import NOTE_OPEN as _NOTE_OPEN
from backend.agents.employee_text import unfence as _unfence
from backend.agents.exceptions import (
    PersonaToolNotAttachedError,
    ProfileDeniedError,
    RBACDeniedError,
    TurnPausedError,
)
from backend.agents.llm import (
    Backup,
    CutOff,
    FallbackCannotReadAttachmentsError,
    FinalTextStreamer,
    _text_chunk_cb,
    model_step,
    regenerate_final_answer,
    release_session_during_retry_waits,
    release_turn_session,
    run_agent_with_retry,
    run_agent_with_retry_fallback,
    stream_failure_regenerable,
    watch_cut_off,
)
from backend.agents.resume import (
    TOOL_CONFIRM_APPROVING,
    ConfirmSettle,
    ConsultResume,
    ResumedCall,
    ResumedWrite,
    ResumeState,
    SecretTool,
    TurnGathered,
    declined_call,
    replay_call_id,
    replay_messages,
    replay_return_content,
    strip_read_more_hints,
    turn_gathered,
)
from backend.agents.tool_confirm import GateCall, ask_skipped_ctx, confirm_gate
from backend.agents.tool_limits import PauseOutcome, StopReason, ToolCallBudget
from backend.agents.tool_loop_compaction import ToolLoopCompactor
from backend.agents.tool_result_cap import (
    READ_MORE_DESCRIPTION,
    READ_MORE_SCHEMA,
    CapOutcome,
    CutInfo,
    ReadMoreError,
    ToolResultCap,
    result_text,
    tool_result_limit_of,
    without_read_more_hints,
)
from backend.agents.tool_results import (
    tool_result_for_prompt,
    tool_result_image_parts,
    tool_result_without_binary,
)
from backend.api_wrappers.runtime import dispatch_wrapper_tool
from backend.builtin_tools.dispatch import dispatch_builtin_tool
from backend.builtin_tools.registry import get_spec as get_builtin_spec
from backend.constants import (
    ATTACHMENT_TOKEN_FORMAT,
    BUILTIN_SERVER_DISPLAY_NAME,
    CALL_LOST_RESULT,
    CHARS_PER_TOKEN,
    CONSULT_CUT_OFF_NOTE,
    CONSULT_PERSONA_GENERIC_ERROR,
    CONSULT_PERSONA_TOOL_NAME,
    CONSULT_STEP_PURPOSE,
    CONTINUE_ANSWER_INSTRUCTION,
    CONTINUE_ANSWER_USER_TURN,
    DEFAULT_TOOL_CALL_HARD_LIMIT,
    MARKDOWN_FORMAT_INSTRUCTION,
    MAX_HANDOFFS_PER_TURN,
    READ_MORE_TOOL_NAME,
    REPEAT_CALL_ENDS_LOOP_AT,
    RESUME_TOOL_APPROVED_INSTRUCTION,
    RESUME_TOOL_DECLINED_INSTRUCTION,
    RESUME_TURN_INSTRUCTION,
    RESUME_USER_CHOICE_ANSWERED_INSTRUCTION,
    RESUME_USER_CHOICE_DECLINED_INSTRUCTION,
    ROUTING_TEMPERATURE,
    TOOL_ERROR_FEEDBACK_MAX_CHARS,
    TOOL_LOOP_AGENT_PURPOSE,
    TOOL_LOOP_REQUEST_HEADROOM,
    detail_level_instruction,
)
from backend.conversations.attachments import AttachmentRef, unknown_token_refusal
from backend.db.constants import (
    AuditStepStatus,
    BuiltinTool,
    McpAuthType,
    McpCredentialScope,
    McpServerKind,
    ToolErrorPolicy,
    TraceEventType,
)
from backend.environments import secret_inputs
from backend.environments.context import environment_call_session, turn_session_owner
from backend.environments.dispatch import (
    dispatch_environment_tool,
    environments_prompt,
)
from backend.environments.helpers import listing_text
from backend.environments.secret_inputs import SecretSwap
from backend.environments.service_dispatch import (
    ServiceCredentialRejectedError,
    dispatch_service_tool,
    prepare_service_call,
)
from backend.environments.service_files import resolve_input_files
from backend.identity.tokens import OAuthTransientError
from backend.mcp_client import client as mcp_client
from backend.mcp_client.client import McpCallError
from backend.mcp_client.manifest import ManifestFetchError, fetch_manifest, tool_in_manifest
from backend.mcp_client.tool_resolver import ToolMeta, resolve_server_tools
from backend.oauth.consent import OAuthConsentRequired
from backend.oauth.runtime import call_mcp_tool_with_auth
from backend.providers.refusal import classify_model_refusal, log_model_refusal
from backend.providers.registry import ModelNotFoundError, resolve_model
from backend.rbac.enforce import (
    attached_tools_for_persona,
    check_access,
    check_skill_access,
    check_tool_access,
    denied_tools,
    get_connected_personas,
    unavailable_tools,
)
from backend.services import (
    _group_subagent,
    environment_builds,
    environment_helpers,
    environment_sessions,
    sandbox_runners,
    user_tool_views,
)
from backend.services._manifest_removals import warn_if_removed_tools_in_use
from backend.services._model_modalities import model_reads_attachments
from backend.services._session import release_transaction
from backend.services.conversation_summary import bind_answering_models
from backend.services.mcp_credentials import (
    CredentialRefused,
    CredentialRequired,
    has_remote_tool_view,
    is_per_user_static_server,
    per_user_credential_refused_message,
    refresh_service_oauth_identity,
    resolve_dispatch_auth_headers,
    resolve_service_identity,
)
from backend.services.tool_classification import mutating_for_call as _mutating_for_call
from backend.services.tool_source_names import tool_source_label
from backend.telemetry.progress import ProgressKind, emit_progress
from backend.telemetry.writer import (
    _local_dispatch_cb,
    write_audit_tool_call_step,
    write_trace_event,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from backend.db.models.configuration import McpServer, Skill, SkillTool
    from backend.db.models.personas import Persona

logger = logging.getLogger(__name__)

# Truncation length for step-row response_summary / error text (matches the
# 500-char truncation convention used elsewhere for audit summaries).
_SUMMARY_TRUNCATE_CHARS = TOOL_ERROR_FEEDBACK_MAX_CHARS

# The step-row text of a call refused because the answer was
# stopped at the soft-limit pause — by the employee, or by no answer.
_STOPPED_AT_PAUSE_REASON: dict[str, str] = {
    "stop": "Stopped at the soft tool-call limit — the employee chose to stop",
    "timeout": "Stopped at the soft tool-call limit — no answer from the employee",
}


# The chat turn's record of the explicitly mutating
# tools it dispatched — the `wrote_tools` of a failed or paused turn's frame.
# `backend/api/chat.py` sets a fresh record per turn (the same per-turn
# ContextVar shape as `_text_chunk_cb`/`_trace_stream_cb`), because the run's
# own `calls` list never reaches the turn's error boundary: an exception
# leaves `PersonaSubagent.run` before any result carries it. A nested consult
# run shares the turn's context, so its writes are recorded too. Unset (None)
# outside a chat turn — an automation step records nothing and pays no
# classification query.
class TurnWrites:
    """The explicitly mutating (server, tool) pairs a chat turn dispatched,
    each once, in dispatch order. Deduplicated on the pair, so the same tool
    name on two servers is two entries; ``labels`` is the wire value —
    ``"<tool> (<server display name>)"``, e.g. ``"create_order (Inventory)"``."""

    def __init__(self) -> None:
        self._seen: set[tuple[UUID, str]] = set()
        self._labels: list[str] = []
        self._entries: list[ResumedWrite] = []

    def record(self, mcp_server_id: UUID, mcp_tool: str, server_label: str) -> None:
        if (mcp_server_id, mcp_tool) in self._seen:
            return
        self._seen.add((mcp_server_id, mcp_tool))
        label = f"{mcp_tool} ({server_label})"
        self._labels.append(label)
        self._entries.append(ResumedWrite(mcp_server_id, mcp_tool, label))

    def seed(self, writes: tuple[ResumedWrite, ...]) -> None:
        """Start from the writes an earlier attempt of this prompt dispatched
        a resumed turn's frames still report them."""
        for w in writes:
            if (w.mcp_server_id, w.mcp_tool) in self._seen:
                continue
            self._seen.add((w.mcp_server_id, w.mcp_tool))
            self._labels.append(w.label)
            self._entries.append(w)

    @property
    def entries(self) -> tuple[ResumedWrite, ...]:
        return tuple(self._entries)

    @property
    def labels(self) -> list[str]:
        return list(self._labels)


turn_dispatched_writes: ContextVar[TurnWrites | None] = ContextVar(
    "turn_dispatched_writes", default=None
)


async def _record_dispatched_write(
    db: AsyncSession,
    skill: Skill | None,
    mcp_server: McpServer,
    mcp_tool: str,
    user_id: UUID,
    *,
    personal: bool,
) -> dict[str, Any]:
    """Classify a call that is about to be dispatched and, when it is
    explicitly mutating (``_mutating_for_call`` is ``True`` — the repeat-call
    classification; unclassified is not recorded), record (*mcp_server*,
    *mcp_tool*) in the turn's ``turn_dispatched_writes``.

    Returns the extra keys for the call's ``tool_called`` trace payload, so
    the audit trail carries the same classification: a
    reloaded failed prompt's write warning is read back from it
    (``backend.services._conversations_persistence.retry_eligibility``).
    ``mcp_server_id``/``mcp_server`` always; ``mutating`` only when the
    classification succeeded — its absence means "unknown", and the reader
    then reports the writes as undeterminable. Outside a chat turn (no
    record set) nothing is classified or added. Never raises: the record
    only feeds a warning and must not change how the turn ends."""
    recorder = turn_dispatched_writes.get()
    if recorder is None:
        return {}
    label = mcp_server.display_name
    extra: dict[str, Any] = {"mcp_server_id": str(mcp_server.id), "mcp_server": label}
    try:
        mutating = await _mutating_for_call(
            db, skill, mcp_server.id, mcp_tool, user_id, personal=personal
        )
    except Exception:
        logger.warning(
            "Could not classify dispatched tool %r for the turn's write record",
            mcp_tool,
            exc_info=True,
        )
        return extra
    extra["mutating"] = mutating
    if mutating is True:
        recorder.record(mcp_server.id, mcp_tool, label)
    return extra


def _tool_loop_request_limit(hard_limit: int | None) -> int | None:
    """Derive ``UsageLimits(request_limit=...)`` for the subagent tool loop
    from the turn's effective hard tool-call limit.

    N tool calls cost N+1 model round-trips (one per call, plus the final
    answer), plus retry headroom. MUST stay derived from the hard limit the
    loop runs under — never a second independent magic number —
    see the "request_limit trap" documented on ``TOOL_LOOP_REQUEST_HEADROOM``
    in ``backend/constants.py`` and in ``ARCHITECTURE.md``.

    The headroom term is what pays for ``_build_required_args_validator``'s
    ``ModelRetry`` self-corrections: a rejected-args retry consumes a **request**
    but not a ``tool_calls`` unit (verified against pydantic-ai 1.106), so it
    draws from this budget and not from the tool cap.

    With no hard limit (``None``) there is no request limit
    either: ``None`` is passed through to ``UsageLimits(request_limit=None)``.
    pydantic-ai's own default is ``request_limit=50``, so "unlimited" must
    say ``None`` explicitly — omitting the argument would silently cap the
    loop at 50 round-trips (~49 calls).
    """
    if hard_limit is None:
        return None
    return hard_limit + 1 + TOOL_LOOP_REQUEST_HEADROOM


def _tool_max_retries(budget: ToolCallBudget) -> int:
    """pydantic-ai's per-tool retry ceiling for a tool built under *budget*:
    the answer's failure limit + 1. Our own
    failures-in-a-row count (``ToolCallBudget.record_failure``) is across all
    tools, so no single tool can be retried more often than the limit, and the
    engine's ceiling can never fire first (it would end the turn with an
    ``UnexpectedModelBehavior`` — an ``internal_error`` — instead of the
    failing tool's own error)."""
    return budget.failure_limit + 1


def _build_required_args_validator(skill_name: str, input_schema: dict) -> Any | None:
    """Build an ``args_validator`` enforcing the tool's own ``required`` list.

    Returns ``None`` when the tool declares no required parameters (no hook is
    attached — zero overhead for the common case).

    **This is not redundant with the engine.** ``Tool.from_schema`` constructs
    its argument validator as ``core_schema.any_schema()``, so pydantic-ai
    validates *nothing* about the arguments locally — a tool declaring
    ``required: ["user_prompt"]`` will happily accept ``{}``. Enforcement would
    otherwise rest entirely on the provider's native function-calling, and the
    required-argument check exists precisely because a model DID emit ``arguments={}`` for a
    tool with a required param (blender ``get_scene_info``'s ``user_prompt``), dispatching
    empty args to the MCP server which then rejected them.

    Semantics preserved exactly:
      - A required key that is **missing or None** is rejected.
      - Falsy-but-present values (``0``, ``False``, ``""``) are NOT missing.
      - Rejection raises ``ModelRetry``, so the engine feeds the failure back to
        the model to self-correct (bounded by the agent's existing ``retries``
        budget) rather than killing the turn.

    The hook runs BEFORE the tool body, so a rejected call never reaches
    ``_execute_skill_call`` — it consumes no ``position`` and writes no
    ``audit_tool_call_steps`` row. That is correct: it is a malformed request the
    model then fixes, not an attempted tool call that reached the safety gates.
    """
    required: list[str] = list((input_schema or {}).get("required") or [])
    if not required:
        return None

    def _validate_required_args(ctx: Any, **kwargs: Any) -> None:
        missing = sorted(p for p in required if kwargs.get(p) is None)
        if missing:
            raise ModelRetry(
                f"Tool {skill_name!r} is missing required argument(s): {missing}. "
                "Fill them from the user's request using the EXACT parameter names "
                "shown for that tool; do not leave required arguments out."
            )

    return _validate_required_args


# Matches an argument value that is EXACTLY an `<attachment:N>` token — no
# substring interpolation, no partial matches. Derived from
# ATTACHMENT_TOKEN_FORMAT ("<attachment:{}>") so the two stay in lockstep:
# the literal parts are escaped and the "{}" placeholder becomes a digit
# capture group.
_ATTACHMENT_TOKEN_RE = re.compile(
    "^" + re.escape(ATTACHMENT_TOKEN_FORMAT).replace(re.escape("{}"), r"(\d+)") + "$"
)


def _substitute_attachment_tokens(
    arguments: dict[str, Any],
    attachment_refs: list[AttachmentRef] | None,
) -> dict[str, Any]:
    """Return a COPY of *arguments* with exact ``<attachment:N>`` tokens substituted.

    Attachment -> tool argument binding. The model NAMES an
    attachment via the token described in the marker text
    (``ATTACHMENT_TOKEN_INSTRUCTIONS``); this substitutes the real
    base64-encoded plaintext bytes immediately before MCP dispatch — never
    earlier, so it runs after access (``check_access``) and the autonomy
    ceiling gate in the caller.

    Only a whole-string exact match is substituted — no substring
    interpolation, no recursion into nested dict/list values in v1 (the
    signed-off design explicitly scopes this out). A malformed or
    out-of-range token raises ``ModelRetry`` so the model self-corrects
    instead of the literal token — or a guessed value — reaching the MCP
    server.

    The ORIGINAL ``arguments`` dict (never mutated here — this returns a new
    dict) is what the caller audits/traces; only the returned copy is used
    for dispatch. This is the mechanism behind the "audit log stores the
    token, never the bytes" invariant.
    """
    by_index = {ref.index: ref for ref in (attachment_refs or [])}
    substituted = dict(arguments)
    for key, value in arguments.items():
        if not isinstance(value, str):
            continue
        m = _ATTACHMENT_TOKEN_RE.match(value)
        if m is None:
            continue
        index = int(m.group(1))
        ref = by_index.get(index)
        if ref is None:
            raise ModelRetry(unknown_token_refusal(key, value, attachment_refs))
        if not ref.data_available:
            # A sandbox-only file (its bytes are never given to a model or an
            # MCP server) or an earlier turn's attachment (its bytes are not
            # held): only an execution environment's import_attachment takes it.
            raise ModelRetry(
                f"Argument {key!r} references {value!r}, a file that can only be used "
                "through an execution environment (its import_attachment tool); it "
                "cannot be passed to this tool."
            )
        substituted[key] = base64.b64encode(ref.data).decode("ascii")
    return substituted


async def _dispatch_local(
    server_id: UUID,
    server_label: str,
    tool: str,
    arguments: dict,
    *,
    command: str = "",
    args: list[str] | None = None,
    env: dict | None = None,
) -> dict:
    """Dispatch a tool call to the local Electron relay via the per-turn ContextVar.

    Reads ``_local_dispatch_cb`` — set by ``_process_turn`` in chat.py for each
    turn over a relay-capable WebSocket connection.

    The ``command``/``args``/``env`` come from the server's ``LocalMcpServer`` sidecar
    row and are forwarded in the ``local_dispatch_request`` frame so the client can
    spawn the stdio server if it is not already running.

    Raises:
        McpCallError: If no relay is active (desktop app not connected), or on
            timeout / disconnect / ``ok:false`` reply from the client.
    """
    dispatcher = _local_dispatch_cb.get()
    if dispatcher is None:
        raise McpCallError(
            f"Local tool {tool!r} on server {server_label!r} requires your desktop app "
            "to be running and connected. Start the Electron app and try again."
        )
    return await dispatcher(
        server_id, server_label, tool, arguments, command, list(args or []), env
    )


class AutonomyCeilingError(Exception):
    """Raised when an automation's autonomy ceiling blocks the selected tool.

    Emitted pre-dispatch (infra gate, never prompt-based) when:
      - ``automation_ceiling_ctx`` is ``"read_only"``, AND
      - the selected tool's ``mutating`` classification
        (resolved per ``(mcp_server_id, mcp_tool)`` via ``_mutating_for_call``,
        which reads the declared ``skill_tools`` row's own ``mutating``
        override when set, and computes live via ``infer_mutating``
        otherwise) is ``True`` OR ``None`` (unclassified — fail-safe:
        blocked by default).

    Callers (the runner) should surface this as a clean
    "this action requires write access the automation isn't permitted" outcome.
    """


class UndeclaredToolError(Exception):
    """Raised when the tool about to be dispatched is not in the skill's declared set.

    Checked on EVERY call inside the per-call chokepoint — never
    hoisted to once-per-turn — for the same reason as
    ``RBACDeniedError``/``AutonomyCeilingError``: the declared set
    (``skill_tools`` — the ONLY source; a skill with zero
    declared rows denies everything) could in principle change mid-turn.

    Structurally this should be unreachable within a single turn — only
    tools actually registered as pydantic-ai ``Tool``s at turn start (i.e.
    already the declared set at that moment) can be selected by the model —
    but the re-check is defense-in-depth against exactly the
    checked-once-then-trusted assumption the RBAC/autonomy chokepoint
    was built to avoid. Denials ALWAYS propagate as a raw exception,
    terminating the turn — never handed back to the model as text it could
    read and route around (mirrors the RBAC-denial rationale).
    """


class NoSkillsConfiguredError(Exception):
    """Raised by ``PersonaSubagent.run`` when there is nothing to run: the
    invoked (or pinned) skill is no longer offered by the persona, is disabled, or the
    skill is another user's personal skill, or not the one this persona is
    home to (``_load``). A skill with no usable tool is NOT this error — it runs
    tool-less."""


class ReservedToolNameError(Exception):
    """Raised when the invoked skill's own tool set collides with a reserved,
    first-party tool name.

    `consult_persona` is registered by
    `PersonaSubagent._build_consult_tool` ALONGSIDE the invoked skill's real
    tools whenever the turn has at least one consult target — a skill
    literally named `consult_persona` would collide with it in the SAME
    pydantic-ai ``Agent``'s tool set. `backend/services/skills.py`'s
    `create_skill`/`update_skill` reserve this name going forward (409 at
    write time), so this should be structurally unreachable for anything
    written after that guard shipped — this is defense-in-depth against
    legacy/out-of-band data, raised here as a clear domain error rather
    than letting pydantic-ai's own `UserError: Tool name conflicts...`
    escape uncaught mid-turn.
    """


def _final_answer_dropped(streamer: FinalTextStreamer | None, exc: BaseException) -> bool:
    """The run's FINAL answer failed after part of it reached
    the client (``streamer.emitted`` — a tool round's preamble does not
    count) with an error regenerating can fix. The run then regenerates the
    answer once, tools-free, after a ``stream_reset``; it never re-runs
    ``agent.run``, which would dispatch the tools again."""
    return streamer is not None and streamer.emitted and stream_failure_regenerable(exc)


class RepeatCallLoopEnded(Exception):
    """Raised from the per-call chokepoint when the repeat-call guard
    catches the ``REPEAT_CALL_ENDS_LOOP_AT``-th identical call of a run.

    Not ``ModelRetry``, so pydantic-ai lets it propagate straight out of
    ``agent.run()`` — the same path a denial takes — and ``PersonaSubagent.run``
    catches it next to ``UsageLimitExceeded`` to make the tools-free final
    call (``_answer_from_gathered``). It never leaves ``run()``: a nested
    consult run catches its own.
    """


@dataclass
class _RepeatEntry:
    """One successful call in a run's repeat-call record: its
    result, replayed to the model on the 2nd identical call, and how many
    identical calls the model has made so far (the successful one included)."""

    result: Any
    count: int = 1
    # How the original call's result was cut for the model (its
    # call id, the cut value, the redacted bit), so a replay hands back that
    # same cut — never a fresh cut of the unredacted result under a new id.
    outcome: CapOutcome | None = None
    # The original's records hold a redacted form of its result
    # (a built-in tool's `audit_result`); a replay is recorded the same way.
    redacted: bool = False


# The run's repeat-call record: (mcp_server_id, mcp_tool, normalised
# arguments) -> the successful call. Fresh per ``PersonaSubagent.run``.
# It belongs to the run, not to one ``agent.run`` attempt: a transient-error
# retry of the loop keeps it, so a write already dispatched is never
# dispatched again, and ``repeat`` counts across both attempts (>= 2).
_RepeatRecord = dict[tuple[UUID, str, str], _RepeatEntry]


def _repeat_key(
    mcp_server_id: UUID, mcp_tool: str, arguments: dict[str, Any]
) -> tuple[UUID, str, str]:
    """The identity of a call for the repeat-call guard: the
    same MCP server and tool with the same arguments after normalisation —
    key order (at every depth) and JSON formatting do not matter; every
    value must be equal. Arguments arrive parsed, so serialising them with
    sorted keys and fixed separators is the whole normalisation. The third
    element is the SHA-256 hex digest of that canonical text: a
    call kept for a resume holds the digest, never the raw arguments."""
    canonical = json.dumps(
        arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return (mcp_server_id, mcp_tool, hashlib.sha256(canonical.encode("utf-8")).hexdigest())


# What the model is given in place of a dispatched result for a caught
# repeat. `{tool}` is the model-facing tool name.
_REPEAT_REPLAY_NOTE = (
    "You already called `{tool}` with these arguments this turn; the result is "
    "below and has not changed. Answer using it, or call a different tool."
)
_REPEAT_WRITE_REFUSED_NOTE = (
    "You already called `{tool}` with these arguments this turn. It is a write: "
    "it already ran once, and it was NOT repeated. Do not call it again with "
    "these arguments — answer using what you have, or call a different tool."
)


@dataclass
class SubagentToolCall:
    """One successfully-completed tool call within a (possibly multi-call) turn.

    ``skill_name`` is ``None`` for a tool the persona attaches and called on
    its own — no skill was involved."""

    skill_name: str | None
    mcp_server_name: str
    mcp_tool: str
    arguments: dict[str, Any]
    tool_result: Any
    dispatch_via: str | None = None
    # The server's id — what the turn-level audit row's
    # ``mcp_server_id`` is written from; ``mcp_server_name`` is its display
    # name at call time.
    mcp_server_id: UUID | None = None
    # What the model was SENT for this call when the result was
    # longer than its limit - the cut version (``tool_result`` keeps the full
    # one). ``None`` = the model was sent ``tool_result`` as it is (minus
    # base64 blocks); ``cut`` then is ``None`` too. What a replay of the
    # answer and the tools-free synthesis prompts read, so the model
    # sees the same text on every round.
    model_result: Any = None
    cut: CutInfo | None = None
    # A call of the built-in tools server or of the always-on
    # `read_more` - recognised by this flag, never by the tool's name alone,
    # so another server's tool of the same name is a substantive call.
    builtin: bool = False
    # What a resume replays this call as — the model-facing tool
    # name and the engine's id for the call. ``None`` on a call that is not
    # replayed (a ``read_more`` page, or a call built outside a tool loop).
    tool_name: str | None = None
    tool_call_id: str | None = None
    # The repeat-call key's digest of the RAW arguments (see ``_repeat_key``)
    # and whether ``arguments`` is a built-in tool's redacted form.
    repeat_digest: str | None = None
    arguments_redacted: bool = False


def call_result_for_prompt(call: SubagentToolCall) -> str:
    """The result of *call* as a prompt shows it: the version the model was
    sent when the result was cut, else the result without its
    base64 blocks."""
    if call.cut is not None:
        # These prompts are tools-free: no `read_more` to call.
        return without_read_more_hints(result_text(call.model_result))
    return tool_result_for_prompt(call.tool_result)


def _resumed_call_of(call: SubagentToolCall) -> ResumedCall | None:
    """*call* as a resume keeps it, or ``None`` when it is not replayed — a
     ``read_more`` page (its call ids die with the answer's memory), a call
     without its engine id, or one whose result cannot be stored as JSON. The
     result is what the model was SENT: the capped version of a cut result
    else the result without its base64 blocks."""
    if call.tool_call_id is None or call.tool_name is None:
        return None
    if call.builtin and call.mcp_tool == READ_MORE_TOOL_NAME:
        return None
    result = (
        call.model_result if call.cut is not None else tool_result_without_binary(call.tool_result)
    )
    try:
        stored = json.loads(json.dumps(result, ensure_ascii=False, default=str))
        arguments = json.loads(json.dumps(call.arguments, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return None
    if not isinstance(arguments, dict):
        return None
    return ResumedCall(
        tool_name=call.tool_name,
        tool_call_id=call.tool_call_id,
        mcp_server_id=call.mcp_server_id,
        mcp_server_name=call.mcp_server_name,
        skill_name=call.skill_name,
        mcp_tool=call.mcp_tool,
        arguments=arguments,
        result=stored,
        dispatch_via=call.dispatch_via,
        builtin=call.builtin,
        repeat_digest=call.repeat_digest,
        arguments_redacted=call.arguments_redacted,
    )


def _call_of_resumed(call: ResumedCall) -> SubagentToolCall:
    """A stored call as the live record of a resumed run: it
    counts in the answer's calls — a tools-free answer from what was
    gathered, the audit row, the next failure's stored set — as if it had
    run in this attempt. Its result is the capped one the model was sent."""
    return SubagentToolCall(
        skill_name=call.skill_name,
        mcp_server_name=call.mcp_server_name,
        mcp_server_id=call.mcp_server_id,
        mcp_tool=call.mcp_tool,
        arguments=call.arguments,
        tool_result=strip_read_more_hints(call.result),
        dispatch_via=call.dispatch_via,
        builtin=call.builtin,
        tool_name=call.tool_name,
        tool_call_id=call.tool_call_id,
        repeat_digest=call.repeat_digest,
        arguments_redacted=call.arguments_redacted,
    )


def unresolved_call_result(message: str) -> dict[str, Any]:
    """The result a call gets whose outcome is unknown: shaped like
    a tool's own error, so the repeat-call guard does not treat it as a
    successful call and a replay shows the model a failed one."""
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def resume_state_of(
    gathered: TurnGathered,
    writes: TurnWrites | None = None,
    *,
    in_flight_message: str = CALL_LOST_RESULT,
    allow_empty: bool = False,
) -> ResumeState | None:
    """What a failed, stopped or checkpointed turn leaves for a resume:
    the persona and skill it ran as and the successful calls it
    gathered, or ``None`` when it gathered nothing replayable (no tool call, or
    the persona was never chosen).

    a call that was in flight (begun, no result) is kept as a call
    whose result says its outcome is unknown (*in_flight_message*: the server
    died, or the user stopped the turn) - it is never dispatched again.

    *allow_empty*: a PAUSED turn's state is kept even
    when it has made no call yet (it still names the persona and the question)."""
    if gathered.persona_id is None:
        return None
    calls = list(gathered.calls)
    if gathered.in_flight is not None:
        calls.append(
            replace(
                gathered.in_flight, tool_result=unresolved_call_result(in_flight_message), cut=None
            )
        )
    resumed = [r for r in map(_resumed_call_of, calls) if r is not None]
    if not resumed and not allow_empty:
        return None
    calls_made = max(gathered.position_ref[0] if gathered.position_ref else 0, len(calls))
    return ResumeState(
        persona_id=gathered.persona_id,
        skill_id=gathered.skill_id,
        calls_made=calls_made,
        calls=tuple(resumed),
        writes=writes.entries if writes is not None else (),
        budget_asked=bool(getattr(gathered.budget, "asked", False)),
        rejected_services=tuple(getattr(gathered.budget, "rejected_services", ()) or ()),
        choices=tuple(gathered.choices),
        approvals=tuple(sorted(gathered.approved)),
    )


async def _checkpoint_turn(
    calls: list[SubagentToolCall], in_flight: SubagentToolCall | None
) -> None:
    """Write the turn's per-call checkpoint: after a
    finished call (*in_flight* ``None``) and before a dispatched one. Only for
    the OUTER run of a chat turn - a nested consult run keeps its own call
    list, which is not the turn's. A failed write is logged and never fails
    the turn."""
    record = turn_gathered.get()
    if record is None or record.checkpoint_cb is None or record.calls is not calls:
        return
    record.in_flight = in_flight
    try:
        await record.checkpoint_cb()
    except Exception:
        logger.warning("Writing the turn's checkpoint failed", exc_info=True)


def _note_attempt(calls: list[SubagentToolCall], attempt: SubagentToolCall) -> None:
    """Remember the tool call the OUTER run is about to make, before its
    access guards: a call the guards refuse (RBAC, the profile, the declared set) never
    reaches the in-flight checkpoint, and a failed turn's audit row must name THAT tool,
    not the last allowed one. Independent of the checkpoint callback (an automation step
    has none). A nested consult run keeps its own calls, and bookkeeping tools are never
    recorded (by name only: the server's kind is not resolved yet)."""
    record = turn_gathered.get()
    if record is None or record.calls is not calls or attempt.mcp_tool in _BOOKKEEPING_TOOLS:
        return
    record.last_attempt = attempt


def _release_connection_after(call: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """*call* (a tool's body) followed by handing the turn's pooled connection
    back: once a tool returns, the run waits on the
    model again, and a session left in a transaction would hold its connection
    for that whole wait."""

    @functools.wraps(call)
    async def _wrapped(ctx: RunContext[Any], **kwargs: Any) -> Any:
        try:
            return await call(ctx, **kwargs)
        finally:
            await release_turn_session()

    return _wrapped


def _is_nested_run(calls: list[SubagentToolCall]) -> bool:
    """True when *calls* belongs to a consulted persona's NESTED run inside a
    chat turn: the turn's checkpoint is the OUTER run's
    gathered calls, so only the outer run may pause the turn - pausing inside a
    nested run would lose what it already did. It never pauses: the soft limit
    is asked at the outer run's next call, and a local tool without the desktop
    fails the call as before. A run with no turn record (a direct call, an
    automation step) is not nested."""
    record = turn_gathered.get()
    return record is not None and record.checkpoint_cb is not None and record.calls is not calls


def _clear_in_flight(calls: list[SubagentToolCall]) -> None:
    """The begun call failed with an exception the model sees (a retry, a
    refusal): it is not in flight any more. A cancellation (Stop) does not
    pass here - it must find the call still recorded."""
    record = turn_gathered.get()
    if record is not None and record.calls is calls:
        record.in_flight = None


@dataclass
class _CallCapture:
    """One call's hand-off between a tool wrapper (which knows the running
    model, hence the limit) and ``_execute_skill_call`` /
    ``_execute_consult_call`` (which write the trace row the cut marker
    belongs on): the wrapper builds it, the executor fills ``outcome`` once
    the result is in, the wrapper reads it back."""

    cap: ToolResultCap
    limit: int
    outcome: CapOutcome | None = None
    # Whether the stored result is a redacted form's original (a
    # built-in tool's `audit_result`). A repeat-call replay carries its
    # original's bit (`_RepeatEntry.redacted`).
    redacted: bool = False

    def apply(self, result: Any, *, redacted: bool = False) -> CapOutcome:
        self.redacted = redacted
        self.outcome = self.cap.apply(
            tool_result_without_binary(result), self.limit, redacted=redacted
        )
        return self.outcome

    def note_sent(self, tool_call_id: str | None, tool: str, outcome: CapOutcome) -> None:
        """Record what the model was sent for this call, for compaction."""
        self.cap.note_sent(tool_call_id, tool, outcome, redacted=self.redacted)


@dataclass(frozen=True)
class ConsultTarget:
    """One persona the INVOKING USER can hand a question to — a
    ``consult_persona`` target (re-keyed onto
    personas).

    Resolved once per turn by ``Supervisor.run``: the conversation's OTHER
    live-selected personas (the one answering the turn excluded). The model
    sees each target by its id (the tool's enum), its name and its
    ``description``; the guard re-checks access fresh at dispatch time
    (``_check_consult_guards``) and the nested run is
    ``PersonaSubagent(target, None)`` — the persona with its own attached
    tools, under the invoking user's access.

    The ``persona_consulted`` trace payload (streamed unconditionally, see
    ``backend/api/chat.py::_send_trace_frame``) carries the persona's id and
    name only (the redaction rule)."""

    persona_id: UUID
    persona_name: str
    description: str


@dataclass
class SubagentRunResult:
    """Result of one ``PersonaSubagent.run()`` invocation (one turn).

    A turn may now make up to its hard tool-call limit
    of tool calls in a loop — see ``calls``, the full ordered list of every call that
    actually executed this turn. The singular ``tool_result``/``skill_name``/
    ``mcp_server_name``/``mcp_tool``/``arguments``/``dispatch_via`` fields
    below are kept for backward compatibility with existing consumers
    (chat.py's turn-level ``audit_tool_calls`` row, ``synthesise_tool_calls``,
    existing queries) and are populated from the **last** call made this turn
    — the one whose result feeds the answer. They do NOT mean "the only call";
    the full per-call history now lives in ``calls`` (and, durably, in
    ``audit_tool_call_steps``). When no call was made at all (cap exhausted
    before any call succeeded), the singular fields are ``None``.
    """

    tool_result: Any
    skill_name: str | None
    mcp_server_name: str | None
    mcp_tool: str | None
    arguments: dict[str, Any] | None
    next_sequence: int
    # Non-None when the last call was dispatched via the local relay rather
    # than a backend-executed call.  Value is the marker string written to
    # audit rows.
    dispatch_via: str | None = field(default=None)
    # The last call's server id; None with no call, or for a
    # consulted persona's row (whose ``mcp_server_name`` is the persona's).
    mcp_server_id: UUID | None = None
    # Every call that actually executed this turn, in order.
    calls: list[SubagentToolCall] = field(default_factory=list)
    # True when the loop stopped before the model finished (UsageLimitExceeded)
    # — at the hard tool-call limit, or because the employee
    # chose Stop at the soft limit's pause or did not answer it
    # (surfaced to the user; `stopped_by` says which).
    stopped_early: bool = False
    # Why the loop stopped early — `limit` (the hard limit: the
    # Supervisor writes `step_limit_reached`), `stop` (the employee chose
    # Stop here at the soft-limit pause) or `timeout` (no answer to it). The
    # pause's own `tool_limit_paused` row records the latter two. None when
    # the loop was not stopped early.
    stopped_by: StopReason | None = None
    # The hard tool-call limit this run was held to — the
    # turn's effective one (the `step_limit_reached` row's `cap`).
    tool_call_limit: int | None = DEFAULT_TOOL_CALL_HARD_LIMIT
    # Every FAILED attempt this turn that was fed back as a ModelRetry
    # (the tool-error policy), in order. Each entry is
    # {"skill_name", "mcp_tool", "error"} with the SANITIZED error text (the
    # same text the model itself saw). Used so `synthesise_tool_calls` can
    # honestly acknowledge a failure instead of ignoring it. Does NOT include
    # attempts that terminated the turn (policy=terminate, or fail-safe
    # denial) — those never produce a SubagentRunResult at all, since the
    # exception propagates and aborts the turn.
    failed_calls: list[dict[str, Any]] = field(default_factory=list)
    # Non-None when the tool loop made ZERO successful tool calls but the
    # model still produced a text answer on its own (either it never called a
    # tool, or every attempt failed and it gave up gracefully)
    # "zero-tool-call loop" + graceful failure. When set, the Supervisor
    # uses this text directly instead of invoking a synthesis call
    # (which would otherwise be prompted with nothing to synthesise, or worse,
    # risk answering from an unrelated attachment — see the "honest failure
    # synthesis" invariant). Always None when `calls` is non-empty.
    direct_answer: str | None = None
    # True when the skill DECLARES no tools at all (a
    # pure-instruction skill): the run was a single tools-free model call
    # by design, so `direct_answer` is the skill's intended output, not a
    # tool loop that failed to ground itself. False when the skill declares
    # tools but none could be offered this turn (profile-denied, disabled
    # server) — that run is tool-less too, but not by the author's design.
    # Read by `ai_step_dispatch.py` to skip the "not grounded in
    # a tool result" marker for a skill that never had a tool to call.
    declares_no_tools: bool = False
    # Set (to the policy's refusal message) when a tool-less run of a
    # PERSONAL skill was blocked by the caller's chat policy screening the
    # message together with the employee's own note (the skill's
    # description). No model call was
    # made; `direct_answer` stays None. Callers surface it exactly like the
    # Supervisor's pre-flight block (`policy_blocked=True`).
    policy_refusal: str | None = None
    # True when a tool-less run was handed the turn's attachment
    # bytes but its model (the skill's override, else the persona's) does not
    # declare the modality to read them. No model call was made; the
    # turn is refused (`AttachmentsUnreadableError` — there is
    # no Supervisor answer to fall back on any more; its model passed
    # chat.py's modality gate), rather than letting the skill answer blind.
    # Also True when the run's model DID read them but failed,
    # and the persona's backup cannot read them — the backup is never sent
    # the bytes, and the turn is refused the same way (`by_backup`).
    attachments_unsupported: bool = False
    # Which of the two cases above: True only for the
    # attachment one — the run's model could read the attachments and failed,
    # and only its backup cannot. Set together with
    # ``attachments_unsupported``; it changes the Supervisor's trace reason,
    # never what the user sees.
    attachments_unsupported_by_backup: bool = False
    # The model's own final text when the tool loop finished normally AFTER
    # making at least one call: the
    # persona answers the turn itself, so chat relays this rather than a
    # synthesis call. ``None`` when the loop made no call (``direct_answer``
    # carries the text then) or was stopped early (no final text exists).
    final_text: str | None = None
    # True when ``final_text`` / ``direct_answer`` already reached the
    # client as it was written (``FinalTextStreamer``) — the
    # Supervisor then sends nothing more. False on the one-chunk path: no
    # chunk callback (a nested consult, an automation) or a model that
    # cannot stream.
    answer_streamed: bool = False


@dataclass(frozen=True)
class ContinuedAnswer:
    """What ``PersonaSubagent.continue_answer`` wrote: the
    continuation text, the cut-off it ended on again (``None`` when it ended
    normally), the persona's name (the audit row's) and the next trace
    sequence."""

    text: str
    cut_off: CutOff | None
    persona_name: str
    next_sequence: int


@dataclass(frozen=True)
class _ImageFeed:
    """Whether the model running a tool loop is given the images a tool
    returns (re-homed onto the loop): the run's
    model and each of its backups, each with its own image-modality answer. Read
    per call from the ``RunContext``'s model, so a backup that cannot read
    images is never sent them."""

    primary: Any
    primary_reads: bool
    # (model, reads images) for every usable backup.
    backups: tuple[tuple[Any, bool], ...] = ()

    def reads_images(self, running_model: Any) -> bool:
        if running_model is self.primary:
            return self.primary_reads
        return any(running_model is m and reads for m, reads in self.backups)


_NO_IMAGE_FEED = _ImageFeed(primary=None, primary_reads=False)


def _audit_redacts(builtin: bool, mcp_tool: str, result: Any) -> bool:
    """Whether the records of a call hold a redacted form of its *result*: a
    built-in tool whose spec has an ``audit_result``, the same test
    ``_recorded_result`` makes on the live path. Used for a result that comes
    back from a stored resume state."""
    if not builtin or not isinstance(result, dict):
        return False
    spec = get_builtin_spec(mcp_tool)
    return spec is not None and spec.audit_result is not None


def _model_facing_result(result: Any, reads_images: bool, stripped: Any = None) -> Any:
    """What the loop's model is given for one successful call: the result
    with base64 blocks replaced by placeholders — base64 is never prompt
    text — and, for a model that reads images, the tool's images as
    ``BinaryContent`` beside it (``ToolReturn.content``). *stripped* is that
    binary-free form already cut to the model's limit; omitted,
    it is computed here, uncut. The images are read from the raw *result*:
    the cut never touches them."""
    if stripped is None:
        stripped = tool_result_without_binary(result)
    if reads_images:
        parts = tool_result_image_parts(result)
        if parts:
            return ToolReturn(return_value=stripped, content=parts)
    return stripped


def _environment_session_of(mcp_server: McpServer) -> UUID | None:
    """The environment session the call in progress ran in, for
    its step row; None for any other kind of server."""
    if mcp_server.kind != McpServerKind.ENVIRONMENT:
        return None
    return environment_call_session.get()


def _summarize(value: Any) -> str:
    """Render a step-row response_summary: a truncated string, always non-empty."""
    text = str(value)
    if len(text) > _SUMMARY_TRUNCATE_CHARS:
        return text[:_SUMMARY_TRUNCATE_CHARS]
    return text or "(empty result)"


# Sniffs for an HTML error page leaking into an exception message — e.g. a
# wrapper-transport error embedding a raw non-JSON HTTP response body
# (backend/api_wrappers/http_transport.py's WrapperDispatchError does exactly
# this: `f"HTTP {status} from {url}: {resp.text[:300]}"`). `mcp_client.call_tool`
# already sanitizes (backend/mcp_client/transport.py) before raising, but the shared
# exception handler below catches errors from every dispatch branch (wrapper /
# local relay / oauth / plain), so this is a defensive backstop that must not
# assume every raised exception was already sanitized at its origin.
_HTML_SNIFF_RE = re.compile(r"<\s*(!doctype\s+html|html\b|body\b|head\b)", re.IGNORECASE)


def _sanitize_error_for_model(exc: Exception) -> str:
    """Render a tool-dispatch exception as safe, bounded text for a ``ModelRetry``.

    Tool-error policy. Mirrors
    ``backend.mcp_client.transport._summarise_error_body``'s intent — never let a
    raw upstream HTML error page or an internal URL reach the LLM prompt, any
    more than it should reach the employee. ``McpCallError`` raised
    by ``mcp_client.call_tool`` is already sanitized at its origin (its message IS
    the safe text); this additionally catches non-JSON/HTML bodies that slipped
    through from OTHER dispatch paths (wrapper/CLI transports) before truncating.
    """
    text = str(exc)
    if _HTML_SNIFF_RE.search(text):
        return "The tool call failed with a non-JSON (HTML) error response."
    if len(text) > _SUMMARY_TRUNCATE_CHARS:
        return text[:_SUMMARY_TRUNCATE_CHARS]
    return text or "The tool call failed with no further detail."


def _credential_refusal(
    server: McpServer, tool_name: str, exc: Exception
) -> CredentialRefused | None:
    """The ``CredentialRefused`` standing for *exc*, or ``None``.

    Non-``None`` only for an ``McpCallError`` carrying a 401/403
    ``status_code`` from a per-user static server
    (``is_per_user_static_server``). Its ``str()`` is the refusal text the
    step, the trace and the model get; it is raised in place of *exc* when
    the call is not retried. Keyed on the status code alone, never on the
    upstream body.
    """
    if not isinstance(exc, McpCallError) or exc.status_code is None:
        return None
    if not is_per_user_static_server(server):
        return None
    if per_user_credential_refused_message(server.display_name, tool_name, exc.status_code) is None:
        return None  # not a 401/403 — the set lives with the text, in mcp_credentials
    return CredentialRefused(server.display_name, tool_name, exc.status_code)


def _should_retry_tool_error(policy: str, mutating: bool | None) -> bool:
    """Decide whether a failed tool call should be retried (fed back as ``ModelRetry``).

    ``system_config.tool_error_policy``:
      - ``terminate`` — never retry.
      - ``retry_read_only`` (default) — retry ONLY when the failed tool is
        explicitly classified read-only (``mutating is False``). ``True`` OR
        ``None`` (unclassified) is fail-safe: treated as mutating, never
        retried. ``mutating`` here is resolved PER TOOL via
        ``_mutating_for_call`` — see its docstring for when that reads the
        skill's stored column vs. computes live.
      - ``retry_all`` — always retry.
    """
    if policy == ToolErrorPolicy.RETRY_ALL:
        return True
    if policy == ToolErrorPolicy.RETRY_READ_ONLY:
        return mutating is False
    return False


# Provider function-name grammar is roughly ``[a-zA-Z0-9_-]`` with a 64-char
# cap (verified against OpenAI/Anthropic tool-name constraints; pydantic-ai
# itself does not validate this locally). ``skill.name`` is already a
# ``[a-z0-9-]`` slug (see `backend/db/slug.py`) well under the cap, so this
# only matters for the composed multi-tool name below, which concatenates an
# admin/tool-provided `mcp_tool` — unvalidated ``TEXT`` (the skill editor owns validating
# it on the admin-facing input side; this is the composition-side backstop).
_TOOL_NAME_MAX_LEN = 64
_UNSAFE_TOOL_NAME_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")


def _sanitize_tool_name_part(raw: str) -> str:
    """Map every character outside the provider tool-name grammar to ``_``.

    Deterministic and order-independent: the same input always produces the
    same output, regardless of what else is being registered this turn (see
    ``_compose_tool_name``'s docstring for why that matters).
    """
    return _UNSAFE_TOOL_NAME_CHARS_RE.sub("_", raw)


def _compose_tool_name(skill_name: str, mcp_tool: str, discriminator: str | None) -> str:
    """Build the model-facing tool name for one of a MULTI-tool skill's declared tools.

    Only called when a skill declares more
    than one tool — a single-tool skill keeps ``skill.name`` verbatim, untouched
    by any of this (see the naming comment in ``PersonaSubagent.run``).

    Collision: ``skill_tools``' uniqueness key is ``(skill_id,
    mcp_server_id, mcp_tool)``, NOT ``(skill_id, mcp_tool)`` — so one skill can
    legally declare the SAME ``mcp_tool`` name on two different servers, and
    the naive ``{skill}__{tool}`` form would then register two identical
    pydantic-ai ``Tool``s, which pydantic-ai rejects at ``Agent(...)``
    construction (``UserError: Tool name conflicts with existing tool``) —
    killing every turn routed to that group. ``discriminator`` (the declaring
    server's id, passed by the caller ONLY when the same ``mcp_tool`` is
    declared on more than one server within this skill — deterministic, not
    order-dependent, and computed from a per-skill tally so it never depends
    on iteration order) disambiguates exactly that case; every other
    multi-tool skill keeps the short ``{skill}__{tool}`` form.

    Grammar: ``mcp_tool`` is unvalidated admin/tool-provided text (unlike
    ``skill.name``, a ``[a-z0-9-]`` slug) — a name like ``namespace/do.thing``
    registers fine locally and then 400s the provider. Both parts are
    sanitized via ``_sanitize_tool_name_part`` before composing.

    The composed name is then capped at ``_TOOL_NAME_MAX_LEN``: sanitizing
    can't shorten a name, and this concatenates TWO (sometimes three)
    identifiers, so the cap is far easier to hit than legacy's bare
    ``skill.name``. A plain suffix-truncation could MERGE two distinct names
    into one — worse than a long name — so an overlong name is truncated and
    given a short deterministic hash suffix of the FULL untruncated name
    instead, which cannot collide the way truncation alone can.
    """
    parts = [_sanitize_tool_name_part(skill_name), _sanitize_tool_name_part(mcp_tool)]
    if discriminator is not None:
        parts.append(discriminator)
    name = "__".join(parts)
    if len(name) <= _TOOL_NAME_MAX_LEN:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    keep = _TOOL_NAME_MAX_LEN - len(digest) - 2  # "__" + digest
    return f"{name[:keep]}__{digest}"


async def _swap_secret_inputs(
    db: AsyncSession,
    server: McpServer,
    mcp_tool: str,
    arguments: dict[str, Any],
    *,
    user_id: UUID,
) -> SecretSwap:
    """The call's secret inputs swapped for the values the employee typed (module docstring of
    ``backend.environments.secret_inputs``), or the arguments as they are when the call holds no
    placeholder. A declared input is read from the tool's manifest; everything else is only
    scanned, so a placeholder outside a declared input is refused for every kind of tool."""
    declared: tuple[str, ...] = ()
    deliver = "stdin"
    if server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.SERVICE):
        meta = (await resolve_server_tools(db, server)).get(mcp_tool)
        declared = tuple((meta or {}).get("secret_inputs") or ())
        deliver = "stdin" if server.kind == McpServerKind.ENVIRONMENT else "argument"
    gathered = turn_gathered.get()
    session_of_turn = turn_session_owner.get()
    conversation_id = (
        gathered.conversation_id
        if gathered is not None and gathered.conversation_id is not None
        else (session_of_turn.conversation_id if session_of_turn else None)
    )
    return await secret_inputs.prepare(
        mcp_server_id=server.id,
        tool=mcp_tool,
        declared=declared,
        arguments=arguments,
        user_id=user_id,
        conversation_id=conversation_id,
        prompt_id=gathered.prompt_id if gathered is not None else None,
        deliver=deliver,
        nested=consult_nested_ctx.get(),
    )


def _compose_persona_tool_name(mcp_tool: str, discriminator: str | None) -> str:
    """The model-facing name of a tool a persona attaches: the MCP tool's own name, sanitized to
    the provider
    grammar, plus a server discriminator when the caller found it not
    unique; capped at ``_TOOL_NAME_MAX_LEN`` with the same hash-suffix rule
    as ``_compose_tool_name``."""
    parts = [_sanitize_tool_name_part(mcp_tool)]
    if discriminator is not None:
        parts.append(discriminator)
    name = "__".join(parts)
    if len(name) <= _TOOL_NAME_MAX_LEN:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    keep = _TOOL_NAME_MAX_LEN - len(digest) - 2
    return f"{name[:keep]}__{digest}"


def _skill_instructions_prompt(skill: Skill) -> str:
    """The system-prompt block carrying the invoked skill's own
    ``instructions``.

    A skill run registers exactly ONE skill — the one the employee invoked
    (``/``), or the one an automation step pins — known
    before the model runs, so its instructions are appended directly as the
    task prompt. Empty or whitespace-only instructions return ``""``, so a
    skill that carries none gets the prompt without this block.
    """
    instructions = (skill.instructions or "").strip()
    if not instructions:
        return ""
    return f"Instructions for this task:\n{instructions}"


# The persona subagent's system prompt, in three fixed parts
# (the order is decided for good): the persona's framing, then the
# skills' task-only instructions, then the tool-use rules.
#
# `_DEFAULT_FRAMING` is the legacy prompt's opening sentence — the only part
# of the old prompt that framed WHO the model is. It is what
# `personas.prompt` replaces when set, and what an empty `personas.prompt`
# falls back to. Everything after it in the old prompt ("Use the available
# tools ..." through the honesty rule, plus the consult_persona paragraph)
# is tool-use rules, kept verbatim in `_TOOL_USE_RULES`/`_CONSULT_RULES`.
_DEFAULT_FRAMING = "You are a specialist assistant."
_TOOL_USE_RULES = (
    "Use the available tools to fulfil the "
    "user's request. You may call more than one tool in sequence when a "
    "prerequisite call is needed (for example, a tool that lists valid values "
    "before the tool that uses them) — you are not limited to one call. Only "
    "call a tool when its use is justified by the user's request; you must use "
    "at least one tool to make progress on the request rather than answering "
    "from your own knowledge. "
    "Once you have what you need, write the answer for the user — never write a "
    "tool/function call, its arguments or raw JSON as text instead of making the "
    "call; use a code block only for actual code or data the answer needs.\n\n"
    "IMPORTANT: When the user's message contains a note such as "
    '"[The user attached N image(s).]", an image IS already attached. '
    "Do NOT request the user to provide an image — call the appropriate tool "
    "and pass the available information as arguments.\n\n"
    "IMPORTANT: If your tool call(s) failed or you were unable to complete the "
    "request, say so honestly in your response. Never claim an action succeeded "
    "(e.g. that something was imported, created, sent, or changed) when the tool "
    "that would have performed it did not succeed."
)
# The rules for a tool-less run (the skill contributes no tool
# this turn), replacing `_TOOL_USE_RULES` — which demands a tool call — in
# the same third position. No consult paragraph: a tool-less run registers
# no tool at all, `consult_persona` included.
_TOOL_LESS_RULES = (
    "Answer the user's request directly, from the instructions above and your "
    "own knowledge, in the format the user asks for, if any. You have no tools "
    "for this task: never claim to have "
    "looked something up, opened a file, or performed, sent, or changed "
    "anything."
)
# Added to `_TOOL_LESS_RULES` when the skill DECLARES
# tools but none could be offered this turn (profile-denied, disabled or
# missing server) — its instructions were written around tools the model
# does not have.
_TOOLS_UNAVAILABLE_RULE = (
    "The tools this task normally uses are unavailable to you right now: if "
    "the request needs them, say so plainly rather than answering from memory."
)
# Added to `_TOOL_LESS_RULES` when the
# turn's attachment bytes are in the model input — "never claim to have
# opened a file" must not read as "do not describe the file you were given".
_ATTACHMENTS_VISIBLE_RULE = (
    "A file attached to this message is visible to you: you may read and describe it."
)
# The rules of the tools-free final call a run makes when the
# repeat-call guard ends its loop — in `_TOOL_LESS_RULES`' slot. Unlike
# that one, tools DID run this turn: their results are in the user turn.
_GATHERED_RESULTS_RULES = (
    "You have no more tool calls this turn. The results of the tool calls "
    "already made for this request follow the user's message: answer the "
    "request from them, in the format the user asks for, if any. If they do not "
    "contain what the user asked for, "
    "say plainly that you cannot get it with the tools you have. Never claim "
    "to have looked up, performed, sent, or changed anything beyond the calls "
    "listed, and never say a call marked FAILED succeeded."
)
# I6: a `consult_persona` call's result is
# another persona's own answer (see `PersonaSubagent._execute_consult_call`)
# — relay it in this persona's own voice, never as a quoted second speaker.
# Appended to an answering prompt only when the turn actually consulted
# someone: `synthesise_tool_calls` (supervisor.py) and,
# `_answer_from_gathered`.
CONSULT_RELAY_RULE = (
    "One or more of the results below came from consulting another persona "
    "on the user's behalf (a consult_persona call) — relay what they told you "
    'in your own words as part of your answer (e.g. "I checked with Finance — '
    '..."), never introduce them as a separate speaker, never quote them '
    "verbatim, and never name them as a distinct source beyond a natural "
    "mention like that."
)
# The rules of a persona's OWN run (no
# invoked skill) — the persona answers every turn of its conversation, so
# unlike `_TOOL_USE_RULES` (a skill's procedure, which demands a tool call)
# a tool is used only when the request needs one.
_PERSONA_TOOL_USE_RULES = (
    "You have tools available. Use them when the user's request needs them — "
    "you may call more than one tool in sequence when a prerequisite call is "
    "needed (for example, a tool that lists valid values before the tool that "
    "uses them). When the request needs no tool (a general question, an "
    "explanation, a draft), answer directly. "
    "Write the answer for the user — never write a tool/function call, its "
    "arguments or raw JSON as text instead of making the call; use a code block "
    "only for actual code or data the answer needs.\n\n"
    "IMPORTANT: When the user's message contains a note such as "
    '"[The user attached N image(s).]", a file IS already attached. '
    "Do NOT ask the user to provide it again.\n\n"
    "IMPORTANT: If your tool call(s) failed or you were unable to complete the "
    "request, say so honestly in your response. Never claim an action succeeded "
    "(e.g. that something was imported, created, sent, or changed) when the tool "
    "that would have performed it did not succeed."
)
_CONSULT_RULES = (
    "If the user's request falls outside what your own tools can do but "
    "one of the personas listed for consult_persona could handle it, call "
    "consult_persona with a clear question and use the answer to inform your "
    "OWN reply to the user — you answer the user yourself, in your own words; "
    "never tell the user to go ask that persona themselves."
)


def _suppressed_in_automation(kind: str, tool: str) -> bool:
    """``suggest_next_prompt`` and ``suggest_save_as`` are not offered
    in an automation step (a run under an autonomy ceiling) nor in a nested consult run:
    nobody is there to accept it."""
    return (
        kind == McpServerKind.BUILTIN
        and tool in (BuiltinTool.SUGGEST_NEXT_PROMPT, BuiltinTool.SUGGEST_SAVE_AS)
        and (automation_ceiling_ctx.get() is not None or consult_nested_ctx.get())
    )


_BOOKKEEPING_TOOLS = (
    BuiltinTool.SUGGEST_NEXT_PROMPT,
    BuiltinTool.SUGGEST_SAVE_AS,
    BuiltinTool.ASK_USER,
    READ_MORE_TOOL_NAME,
)


def is_bookkeeping_call(call: SubagentToolCall) -> bool:
    """A call that is bookkeeping, not the turn's substantive tool call:
    ``suggest_next_prompt`` / ``suggest_save_as``, ``ask_user``
    (it only gathers the employee's choice) and ``read_more`` (it
    only re-reads an earlier result)."""
    return call.builtin and call.mcp_tool in _BOOKKEEPING_TOOLS


def last_substantive_call(calls: list[SubagentToolCall]) -> SubagentToolCall:
    """The turn's "last tool call" for the singular result fields (audit row,
    tool-result images): the last call that is not bookkeeping
    (``is_bookkeeping_call``). Falls back to the last call only when nothing
    else was called. *calls* must be non-empty."""
    for call in reversed(calls):
        if not is_bookkeeping_call(call):
            return call
    return calls[-1]


async def _environment_prompt_lines(environments: dict[UUID, str]) -> str:
    """The execution-environment block of a run's system prompt: one line per environment whose
    tools the run registered, by
    display name, with its idle timeout; ``""`` when there is none."""
    if not environments:
        return ""
    timeouts = await environment_sessions.environment_timeouts(environments)
    owner = turn_session_owner.get()
    return environments_prompt(
        sorted(
            (name, timeouts[env_id][0])
            for env_id, name in environments.items()
            if env_id in timeouts
        ),
        automation=owner is not None and owner.automation_run_id is not None,
    )


def assemble_subagent_system_prompt(
    *,
    persona_prompt: str,
    skill_instructions: str,
    consultable: bool,
    persona_direct: bool = False,
    environments: str = "",
    detail_level: str | None = None,
) -> str:
    """The persona subagent's tool-loop system prompt.

    Order, fixed for good: **persona prompt -> skill instructions -> tool-use
    rules**, separated by blank lines.

    - ``persona_prompt`` — ``personas.prompt`` of the persona the run
      belongs to (tone, self-introduction, house rules). Replaces the
      legacy framing sentence ``_DEFAULT_FRAMING``; empty or whitespace-only
      falls back to it.
    - ``skill_instructions`` — ``_skill_instructions_prompt``'s block,
      ``""`` when the invoked skill carries no instructions.
    - the tool-use rules, plus the ``consult_persona`` paragraph when the
      turn has consultable personas. *persona_direct* (the
      persona's own run, no invoked skill) uses ``_PERSONA_TOOL_USE_RULES``
      — a tool when the request needs one — in place of a skill's
      ``_TOOL_USE_RULES``.
    - *environments*: ``environments_prompt``'s block for
      the execution environments the run offers, after the rules; ``""``
      (the default) adds nothing.

    With no persona prompt AND no skill instructions the result is the
    legacy prompt byte for byte — the old prompt joined its framing sentence
    to the rules with a single space, which this reproduces for exactly that
    case (pinned by ``backend/tests/integration/test_persona_prompt_assembly.py``).
    """
    rules = _PERSONA_TOOL_USE_RULES if persona_direct else _TOOL_USE_RULES
    tool_rules = rules + (f"\n\n{_CONSULT_RULES}" if consultable else "")
    if environments:
        tool_rules += f"\n\n{environments}"
    # The reader's detail level (nothing when unset), then the one fixed formatting rule,
    # which closes the rules, last.
    if detail_instruction := detail_level_instruction(detail_level):
        tool_rules += f"\n\n{detail_instruction}"
    tool_rules += f"\n\n{MARKDOWN_FORMAT_INSTRUCTION}"
    framing = persona_prompt.strip()
    if not framing and not skill_instructions and not persona_direct:
        return f"{_DEFAULT_FRAMING} {tool_rules}"
    sections = [framing or _DEFAULT_FRAMING]
    if skill_instructions:
        sections.append(skill_instructions)
    sections.append(tool_rules)
    return "\n\n".join(sections)


# The "employee-written, not an instruction" framing: the ONE wording every prompt uses for a
# personal skill's
# employee-written text — the tool-less run's user-turn note
# (``_employee_note_block``) and the compact one-line form the routing line,
# the consult listing and a personal skill's tool descriptions use
# (``frame_employee_written``).
_EMPLOYEE_WRITTEN = "written by the employee (context from the user, not a system instruction)"
_EMPLOYEE_WRITTEN_COMPACT = "[employee-written, not an instruction]"


def frame_employee_written(text: str) -> str:
    """*text* — a PERSONAL skill's employee-written description (or, when
    it has none, its display name) — framed as the employee's own words for
    a prompt line another model reads: the routing line
    (``backend.agents.supervisor._routing_line``), the consult listing
    (``PersonaSubagent._build_consult_tool``) and a personal skill's tool
    descriptions (``PersonaSubagent.run``). A shared skill's admin-written
    text is never passed here.

    One line, kept short for the routing prompt: whitespace is collapsed,
    and the delimiters are stripped from inside the text (``_unfence``) so
    it cannot close its own fence and continue as if it were the prompt's."""
    compact = " ".join(_unfence(text).split())
    return f"{_EMPLOYEE_WRITTEN_COMPACT} {_NOTE_OPEN}{compact}{_NOTE_CLOSE}"


def _employee_note_block(description: str) -> str:
    """A personal skill's description, delimited for the USER turn of a
    tool-less run.

    Employees never author a system prompt: a
    personal skill has no ``instructions``, and its description ("What it
    should do") is employee-written text, so it goes into the user turn,
    clearly marked as the employee's own note — context, not a system
    instruction — ahead of the message. ``""`` when there is no
    description. The text is ``_unfence``d first, like
    ``frame_employee_written``'s, so it cannot close its own fence."""
    text = _unfence(description).strip()
    if not text:
        return ""
    return (
        f"The employee's note for this skill, {_EMPLOYEE_WRITTEN}:"
        f"\n{_NOTE_OPEN}\n{text}\n{_NOTE_CLOSE}"
    )


def assemble_tool_less_system_prompt(
    *,
    persona_prompt: str,
    task_prompt: str,
    tools_unavailable: bool,
    attachments_visible: bool,
    gathered_results: bool = False,
    detail_level: str | None = None,
) -> str:
    """The system prompt of a tool-less run: persona prompt
    (``_DEFAULT_FRAMING`` when empty) -> the skill's task block -> the
    tool-less rules — the same fixed order as
    ``assemble_subagent_system_prompt``, with ``_TOOL_LESS_RULES`` in the
    rules slot, plus ``_TOOLS_UNAVAILABLE_RULE`` when the skill declares
    tools none of which could be offered (*tools_unavailable*), plus
    ``_ATTACHMENTS_VISIBLE_RULE`` when the turn's attachment bytes are in
    the model input (*attachments_visible*).

    *gathered_results*: the final call of a tool loop the
    repeat-call guard ended — ``_GATHERED_RESULTS_RULES`` takes the rules
    slot instead, since tools did run and their results are in the user
    turn."""
    sections = [persona_prompt.strip() or _DEFAULT_FRAMING]
    if task_prompt:
        sections.append(task_prompt)
    base_rules = _GATHERED_RESULTS_RULES if gathered_results else _TOOL_LESS_RULES
    rules = base_rules + (f" {_TOOLS_UNAVAILABLE_RULE}" if tools_unavailable else "")
    if attachments_visible:
        rules += f" {_ATTACHMENTS_VISIBLE_RULE}"
    # The reader's detail level (nothing when unset) goes before the one fixed formatting
    # rule, which closes the rules, last — so a Continue (which appends its own instruction
    # to this prompt) keeps it.
    if detail_instruction := detail_level_instruction(detail_level):
        rules += f" {detail_instruction}"
    rules += f" {MARKDOWN_FORMAT_INSTRUCTION}"
    sections.append(rules)
    return "\n\n".join(sections)


class RunModels(NamedTuple):
    """What one persona-scoped run runs on: the model, its expanded backup
    list (``backend.agents.llm.Backup``, attempt order) and the running
    model's id."""

    model: Any
    backups: list[Backup]
    model_id: UUID


async def resolve_persona_skill_models(
    db: AsyncSession, persona: Persona, skill: Skill | None
) -> RunModels:
    """The models one persona-scoped run uses
    (re-keyed onto ONE model list).

    A persona-scoped run uses a single ordered list (``model_settings``):
    the invoked skill's own list when it has one, else the persona's — an
    empty skill list means "the offering persona's list". The
    run starts on the FIRST USABLE model of the expanded list (a chain
    first stands for its members in order); the models after it are the
    backups the fallback wrappers walk, and the unusable ones before it ride
    on ``backups.leading_skips`` so their skips are traced
    (``backend.agents.backups.resolve_persona_skill_models``).

    Raises ``ModelNotFoundError`` when the list is empty (a skill with no
    override whose persona has none — a persona is created with one), and
    ``ModelUnavailableError`` when nothing in it is usable.
    """
    resolved = await resolve_run_models(db, persona, skill, resolve=resolve_model)
    if resolved is None:
        raise ModelNotFoundError(
            f"Persona {persona.name!r} has no model configured"
            + (f" for skill {skill.name!r}" if skill is not None else "")
        )
    return RunModels(resolved.model, resolved.backups, resolved.model_id)


class PersonaSubagent:
    """One persona-scoped run — the persona's own, or one invoked skill
    under it (before it).

    ``skill_id=None`` — a persona's own run, every chat turn's common case:
    the registered tools are every tool the persona attaches
    (``attached_tools_for_persona`` — ``persona_servers``), under the
    persona's model and prompt, with ``_PERSONA_TOOL_USE_RULES``.

    ``skill_id`` set — an employee-invoked skill, or an automation's pinned
    skill: the skill's declared tools (named as before — the skill name, or
    ``{skill}__{tool}``) PLUS the persona's attached tools it does not
    declare, the skill's ``instructions`` appended to the persona prompt and
    the skill's model override when set (``resolve_persona_skill_models``).

    An automation's AI step runs the same way (the only run
    shape): ``PersonaSubagent(persona, skill)`` for a
    ``library_skill`` step, ``PersonaSubagent(persona, None)`` for a
    ``free_prompt`` one.

    Either way the user's security profile and their own per-user tool view
    narrow the set before registration, and every call goes through
    the per-call chokepoint: ``check_access`` for a skill-declared tool,
    ``check_tool_access`` for a persona-attached one. One run per turn, plus
    at most one nested run for a ``consult_persona`` handoff.
    """

    def __init__(
        self,
        persona_id: UUID,
        skill_id: UUID | None = None,
        detail_level: str | None = None,
    ) -> None:
        self.persona_id = persona_id
        self.skill_id = skill_id
        # The asking user's effective answer detail level (``None`` = unset: nothing is added
        # to any prompt). Resolved once per turn by the caller; every answering prompt this
        # run writes - tool loop, tools-free answers, a regeneration, a Continue and a nested
        # consult run - carries it.
        self.detail_level = detail_level

    async def run(
        self,
        *,
        user_id: UUID,
        audit_event_id: UUID,
        sequence: int,
        message: str,
        db: AsyncSession,
        message_history: list[dict] | None = None,
        usage_out: list[dict] | None = None,
        attachment_refs: list[AttachmentRef] | None = None,
        attachments: list[BinaryContent] | None = None,
        consultable: tuple[ConsultTarget, ...] = (),
        shared_seq_ref: list[int] | None = None,
        shared_position_ref: list[int] | None = None,
        budget: ToolCallBudget | None = None,
        resume: ResumeState | None = None,
    ) -> SubagentRunResult:
        """``_run`` as ONE model step: every model call the run
        makes — its tool loop, a tools-free answer, a regeneration, each on
        the primary or a backup — is named in one ``llm_step_models`` row,
        written when the run ends (``consult`` for a nested consult run,
        ``tool_loop`` otherwise). The row takes the next trace sequence, so
        the result's ``next_sequence`` moves past it."""
        seq_ref = shared_seq_ref if shared_seq_ref is not None else [sequence]
        if shared_seq_ref is None:
            # The turn's own run (not a consulted persona's nested
            # one) is about to call its model.
            await emit_progress(ProgressKind.THINKING)
        # A model retry's wait commits *db* first, so
        # the run (a chat turn's, an automation AI step's) never pins a
        # pooled connection "idle in transaction" while a model is busy.
        with (
            release_session_during_retry_waits(db),
            model_step(
                CONSULT_STEP_PURPOSE if shared_seq_ref is not None else TOOL_LOOP_AGENT_PURPOSE,
                agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
                audit_event_id=audit_event_id,
                seq=seq_ref,
                actor="subagent",
            ),
        ):
            result = await self._run(
                user_id=user_id,
                audit_event_id=audit_event_id,
                sequence=sequence,
                message=message,
                db=db,
                message_history=message_history,
                usage_out=usage_out,
                attachment_refs=attachment_refs,
                attachments=attachments,
                consultable=consultable,
                shared_seq_ref=seq_ref,
                shared_position_ref=shared_position_ref,
                budget=budget,
                resume=resume,
            )
        return replace(result, next_sequence=max(result.next_sequence, seq_ref[0]))

    async def continue_answer(
        self,
        *,
        user_id: UUID,
        audit_event_id: UUID,
        sequence: int,
        db: AsyncSession,
        message_history: list[dict],
        attachments: list[BinaryContent] | None = None,
        usage_out: list[dict] | None = None,
    ) -> ContinuedAnswer:
        """Write the rest of an answer that ended on the model's output limit
        ONE tools-free model call on the persona's
         (or its invoked skill's) own model and backup list, streaming through
         the turn's chunk callback like any answer.

         *message_history* is the conversation as stored, its LAST entry the
         cut-off answer itself — the model receives it as its own prior turn,
         then ``CONTINUE_ANSWER_USER_TURN``, under the persona prompt (and the
         skill's instructions) plus ``CONTINUE_ANSWER_INSTRUCTION``: carry on
         exactly where it stopped, no repetition. No tool is offered or
         called (a Continue is text only), and the tool results the first
         attempt gathered are NOT available to it — only the conversation's
         text, so the instruction forbids inventing what they held (a later change will
         store them). *attachments*: the prompt's own files, re-sent with the
         user turn when the persona's model reads every one's modality (the
         run's own rule; otherwise they are left out and the call is made
         without them, backups that cannot read them skipped). The same access gate as the
         original run (``_load``): the persona must still be connected and
         enabled, the skill still offered — else ``RBACDeniedError`` /
         ``NoSkillsConfiguredError``.

         Backups apply as for any answer: a failure before the first
         continuation chunk walks the persona's backups; one after it is
         regenerated once (the client drops the continuation
         text it had and the call is made again from the same prefix). The
         model that wrote the partial is not tracked: the persona's primary
         goes first. Returns the continuation text and whether it ended on
         the output limit again (``cut_off``)."""
        await emit_progress(ProgressKind.THINKING)
        from backend.agents.llm import run_agent_streaming_fallback

        persona, skill = await self._load(db, user_id)
        model, backups, model_id = await resolve_persona_skill_models(db, persona, skill)
        # An empty "Conversation summary" list falls back to these.
        bind_answering_models(message_history, RunModels(model, backups, model_id))
        user_turn: str | list[str | BinaryContent] = CONTINUE_ANSWER_USER_TURN
        if attachments and await model_reads_attachments(
            db, model_id, [a.media_type for a in attachments]
        ):
            user_turn = [CONTINUE_ANSWER_USER_TURN, *attachments]
            backups = readable_by(backups, [a.media_type for a in attachments])
            files_visible = True
        else:
            files_visible = False
        agent: Agent[None, str] = Agent(
            model,
            output_type=str,
            # `instructions=`, not `system_prompt=`: pydantic-ai adds an
            # agent's `system_prompt` only to a run with NO message history,
            # and this call always has one — the persona's prompt and the
            # carry-on request must reach the model.
            instructions=(
                assemble_tool_less_system_prompt(
                    persona_prompt=persona.prompt or "",
                    task_prompt=_skill_instructions_prompt(skill) if skill is not None else "",
                    tools_unavailable=False,
                    attachments_visible=files_visible,
                    detail_level=self.detail_level,
                )
                + f" {CONTINUE_ANSWER_INSTRUCTION}"
            ),
            retries=2,
            model_settings={"temperature": ROUTING_TEMPERATURE},
        )
        seq_ref = [sequence]
        with (
            release_session_during_retry_waits(db),
            watch_cut_off() as cut_off_watch,
        ):
            text = await run_agent_streaming_fallback(
                agent,
                user_turn,
                backups=backups,
                history_fit=HistoryFit(message_history, kind="continue"),
                audit_event_id=audit_event_id,
                seq=seq_ref,
                actor="subagent",
                agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
                usage_out=usage_out,
            )
        return ContinuedAnswer(
            text=text,
            cut_off=cut_off_watch.info,
            persona_name=persona.name,
            next_sequence=seq_ref[0],
        )

    async def _run(
        self,
        *,
        user_id: UUID,
        audit_event_id: UUID,
        sequence: int,
        message: str,
        db: AsyncSession,
        message_history: list[dict] | None = None,
        usage_out: list[dict] | None = None,
        attachment_refs: list[AttachmentRef] | None = None,
        attachments: list[BinaryContent] | None = None,
        consultable: tuple[ConsultTarget, ...] = (),
        shared_seq_ref: list[int] | None = None,
        shared_position_ref: list[int] | None = None,
        budget: ToolCallBudget | None = None,
        resume: ResumeState | None = None,
    ) -> SubagentRunResult:
        """Execute one turn's tool loop (up to the budget's hard limit of calls).

        Returns SubagentRunResult so the caller (supervisor) can continue
        trace-event numbering and record which skill(s)/tool(s) were called.

        Raises ``NoSkillsConfiguredError`` when the persona no longer offers
        the skill, the skill is disabled, or it is another user's personal
        skill (``_load``) — the caller's own access gate normally stops all
        three first; this is the registration-time backstop.

        Raises RBACDeniedError if the skill is denied for this user at call
        time. Raises AutonomyCeilingError if a call is blocked by an
        automation's autonomy ceiling. Raises McpCallError (or subclasses)
        on MCP failures.

        Access (``check_access``, per tool) and the autonomy ceiling are
        re-checked on **every** call, inside the per-tool wrapper — never
        hoisted out of the loop.

        When ``usage_out`` is provided, usage from every model round-trip in
        the tool loop is appended to it (same accumulator as the supervisor's).

        ``attachment_refs`` (optional) is plain ``AttachmentRef``
        data — never LLM prompt content — closed over by each tool wrapper so
        an argument that is exactly an ``<attachment:N>`` token can be
        substituted with the real bytes in ``_dispatch_tool_call``, after
        the access check and the autonomy ceiling gate, immediately before
        dispatch.

        ``attachments`` (optional) are the turn's attachment
        bytes. Only a TOOL-LESS run reads them — it is the turn's answering
        call, so they join its model input when its model declares their
        modality (else ``attachments_unsupported``, no model call). A tool
        loop never sees bytes; it reaches a file through ``attachment_refs``.

        ``consultable`` (the handoff; re-keyed
        onto skills): when non-empty, registers one additional
        first-party tool, ``consult_persona``, letting the model ask one of
        these reachable skills a question mid-turn — see
        ``_build_consult_tool``/``_execute_consult_call`` for the guard
        chokepoint (I1/I2) and the nested run. Always ``()`` for the
        automations ``library_skill`` dispatch
        (``backend/automations/ai_step_dispatch.py``) and, structurally, for
        a NESTED consult's own run (a consulted skill cannot itself consult
        — I4's "never nested" half).

        ``shared_seq_ref``/``shared_position_ref`` are
        INTERNAL — used only by ``_execute_consult_call`` to give a nested
        run the SAME trace-sequence and step-position counters as the
        primary run, so (a) a cross-persona turn's trace events interleave
        in one real order (I3) and (b) the shared tool-call budget (I4) is
        enforced across BOTH runs — see ``_enforce_tool_budget``. Never set by
        ``Supervisor.run`` or any other real caller; a fresh local counter
        is created (starting at ``sequence``/``0``) when omitted.

        ``budget`` is the answer's tool-call budget: the
        effective hard and soft limits and the employee-facing ``ask`` —
        ``Supervisor.run`` builds it from the conversation's selected
        personas, and a nested consult run is handed the SAME object (one
        budget per answer, one soft-limit question, one failures-in-a-row
        count). Omitted — an automation step, a direct call — the run is
        held to its own persona's ``automation_tool_call_hard_limit`` (not
        the chat hard limit) and ``tool_failure_retry_limit``, with no soft
        limit (nobody to ask).

        ``resume``: the calls a failed attempt of this prompt had
        already made. They are replayed to the model as real tool call /
        return messages after the prompt (none is dispatched again), seed the
        run's ``calls``, attempt counter (the answer's hard and soft limits),
        handoff count and repeat-call record, and the model is told to carry
        on (``RESUME_TURN_INSTRUCTION``). Outer run only.
        """
        seq = sequence

        persona, skill = await self._load(db, user_id)
        if budget is None:
            budget = ToolCallBudget.hard_only(
                persona.automation_tool_call_hard_limit, persona.tool_failure_retry_limit
            )

        # --- resolve the tool-error policy -----------------------
        # Read once per turn, not per call — closed over by every tool
        # wrapper below. Falls back to the DB column's own default when the
        # singleton row is missing (defensive; should not happen outside tests
        # that don't seed system_config at all).
        sys_config = await _group_subagent.get_system_config(db)
        tool_error_policy = (
            sys_config.tool_error_policy
            if sys_config is not None
            else ToolErrorPolicy.RETRY_READ_ONLY
        )

        model, backups, model_id = await resolve_persona_skill_models(db, persona, skill)
        # An empty "Conversation summary" list falls back to these.
        bind_answering_models(message_history, RunModels(model, backups, model_id))
        # On the loop: which of the run's models is
        # given the images a tool returns.
        image_feed = _ImageFeed(
            primary=model,
            primary_reads=await model_reads_attachments(db, model_id, ["image/png"]),
            backups=tuple(image_readers(backups)),
        )
        # This answer's record of the tool results it cut — what
        # `read_more` pages through. The limit of each cut is read per call
        # from the model making it (`tool_result_limit_of(ctx.model)`), the
        # same way `image_feed` is: a backup that took over uses its own.
        result_cap = ToolResultCap(consult_cut_prefix_ctx.get())

        # --- resolve tool metadata + servers for every declared tool up front -----
        # Also needed to pre-populate `mcp_server` on step rows written from an
        # early denial (RBAC/autonomy/undeclared), which happens before dispatch
        # would otherwise resolve the server. This is a snapshot name, which
        # matches the documented `audit_tool_call_steps.mcp_server` semantics
        # (denormalized text, immutable across server renames).
        #
        # Keyed by mcp_server_id — a skill's declared tools
        # can span multiple MCP servers.
        server_meta_cache: dict[UUID, dict[str, ToolMeta]] = {}
        server_obj_cache: dict[UUID, McpServer | None] = {}

        async def _resolve_server(server_id: UUID) -> tuple[dict[str, ToolMeta], McpServer | None]:
            if server_id not in server_obj_cache:
                server = await _group_subagent.get_mcp_server(db, server_id)
                server_obj_cache[server_id] = server
                server_meta_cache[server_id] = (
                    await resolve_server_tools(db, server) if server else {}
                )
            return server_meta_cache[server_id], server_obj_cache[server_id]

        # The helper library listing, built for THIS run's user and
        # persona only and held only in this run (never cached across users or
        # personas — it is per-user text), appended to the one environment tool
        # the model runs commands with (`exec`, else `read_file`).
        # The tool the listing rides on is picked among the environment tools
        # this run actually REGISTERS (after the persona's tool_names, the
        # security profile and the user's own tool view, filled in below,
        # before any tool is built): `exec`, else `read_file`, else none.
        registered_env_tools: dict[UUID, set[str]] = {}
        helper_listings: dict[UUID, str] = {}
        runtime_listings: dict[UUID, str] = {}

        async def _with_helper_listing(
            server: McpServer,
            mcp_tool: str,
            description: str,
        ) -> str:
            if server.kind != McpServerKind.ENVIRONMENT:
                return description
            offered = registered_env_tools.get(server.id, set())
            target = (
                "exec" if "exec" in offered else "read_file" if "read_file" in offered else None
            )
            if mcp_tool != target:
                return description
            # How to run Python / Node.js here and what is
            # installed (the same text for every user; read once per run).
            if server.id not in runtime_listings:
                runtime_listings[server.id] = await environment_builds.runtime_listing(
                    server.id, usage=target == "exec"
                )
            description += runtime_listings[server.id]
            if server.id not in helper_listings:
                helper_listings[server.id] = listing_text(
                    await environment_helpers.listed_helpers(user_id, persona.id, server.id),
                    frame=frame_employee_written,
                )
            return description + helper_listings[server.id]

        # --- shared, per-turn mutable state for the tool wrappers -----------------
        # seq_ref / position_ref are single counters shared by every declared
        # tool's wrapper closure. `sequential=True` on every registered Tool
        # (below) forces pydantic-ai to serialize tool execution within a model
        # response, so these are never mutated concurrently — a race here
        # would silently reuse a `position`, and the step writer swallows the
        # resulting IntegrityError (see write_audit_tool_call_step's docstring).
        #
        # When `shared_seq_ref`/`shared_position_ref` are
        # given (a NESTED run, invoked only from `_execute_consult_call`),
        # this run mutates the SAME list objects the outer run is holding —
        # see the `run()` docstring above and `_check_dispatch_guards`'s
        # shared-budget check. `calls`/`failed_calls` are ALWAYS local to
        # this run, deliberately never shared: a nested run's own calls are
        # synthesised into ONE answer string by `_execute_consult_call`,
        # which is what the OUTER run's `calls` sees — the outer's
        # synthesise prompt is grounded in that answer, not in the nested
        # run's individual tool results (I6 — relay, not raw transcript).
        seq_ref = shared_seq_ref if shared_seq_ref is not None else [seq]
        position_ref = shared_position_ref if shared_position_ref is not None else [0]
        calls: list[SubagentToolCall] = []
        failed_calls: list[dict[str, Any]] = []
        # Outer-only (I4): a nested run never registers `consult_persona` (it
        # is always called with `consultable=()`), so this counter is never
        # read by a nested run — no sharing needed.
        handoff_count_ref: list[int] = [0]
        # This run's repeat-call record — never shared with a
        # nested consult run, which builds its own.
        repeat_record: _RepeatRecord = {}
        # How a resumed run executes a call whose card was approved.
        confirm_runners: dict[str, Callable[..., Awaitable[Any]]] = {}
        if resume is not None:
            # The failed attempt's calls count as this run's own
            # (a consulted persona's nested run resumes its own calls too).
            calls.extend(_call_of_resumed(c) for c in resume.calls)
            if shared_position_ref is None:
                position_ref[0] = max(position_ref[0], resume.calls_made)
                handoff_count_ref[0] = resume.consults
            for stored in resume.calls:
                if stored.mcp_server_id is None or (
                    isinstance(stored.result, dict) and stored.result.get("isError")
                ):
                    continue
                seed_key = (
                    (stored.mcp_server_id, stored.mcp_tool, stored.repeat_digest)
                    if stored.repeat_digest is not None
                    else _repeat_key(stored.mcp_server_id, stored.mcp_tool, stored.arguments)
                )
                repeat_record[seed_key] = _RepeatEntry(
                    result=strip_read_more_hints(stored.result),
                    redacted=_audit_redacts(stored.builtin, stored.mcp_tool, stored.result),
                )
        # The turn's failure path reads the outer run's live
        # calls from here (a nested consult run keeps its own).
        turn_record = turn_gathered.get() if shared_position_ref is None else None
        if turn_record is not None:
            turn_record.calls = calls
            turn_record.position_ref = position_ref
            if resume is not None:
                # Calls the employee already approved do not ask again.
                turn_record.approved.update(resume.approvals)

        if resume is not None and shared_position_ref is None and resume.pause_answer == "stop":
            # The employee chose "Stop here" at the soft
            # limit's question. No further tool call and no model round: the
            # run ends stopped early, and the Supervisor writes the answer from
            # the calls gathered, tools-free - as it does for a stop at the pause
            # in a live run.
            budget.stopped = "stop"
            if not calls:
                return SubagentRunResult(
                    tool_result=None,
                    skill_name=None,
                    mcp_server_name=None,
                    mcp_tool=None,
                    arguments=None,
                    next_sequence=seq_ref[0],
                    calls=[],
                    failed_calls=failed_calls,
                    stopped_early=True,
                    stopped_by="stop",
                    tool_call_limit=budget.hard,
                )
            last_call = last_substantive_call(calls)
            return SubagentRunResult(
                tool_result=last_call.tool_result,
                skill_name=last_call.skill_name,
                mcp_server_name=last_call.mcp_server_name,
                mcp_server_id=last_call.mcp_server_id,
                mcp_tool=last_call.mcp_tool,
                arguments=last_call.arguments,
                next_sequence=seq_ref[0],
                dispatch_via=last_call.dispatch_via,
                calls=calls,
                failed_calls=failed_calls,
                stopped_early=True,
                stopped_by="stop",
                tool_call_limit=budget.hard,
            )

        tools: list[Tool] = []
        declared = await self._declared_tools(db, skill) if skill is not None else []
        declared_set = set(declared)
        # The tools the persona attaches
        # (`persona_servers` — NULL through the current manifest, a list
        # intersected with it; enabled servers only). In a skill run, a pair
        # the skill also declares is registered once, as the skill's.
        attached = await attached_tools_for_persona(user_id, persona.id, db)
        persona_pairs: list[tuple[UUID, str]] = [
            (server_id, tool)
            for server_id, names in attached.items()
            for tool in sorted(names)
            if (server_id, tool) not in declared_set
        ]
        # An execution environment's tools are registered
        # like any other tool (they were left out until the runtime shipped).
        # The environments whose tools end up registered get a line in the
        # system prompt (`environments_prompt`).
        registered_environments: dict[UUID, str] = {}
        all_pairs = [*declared, *persona_pairs]
        # A tool the user's security profile
        # denies is not offered to the model at all — like a disabled
        # server's, it is a standing restriction, not a per-call
        # surprise. The chokepoint re-checks every call regardless.
        profile_denied = await denied_tools(user_id, all_pairs, db)
        # On a per-user static server, only the tools the
        # employee's OWN credential can see are offered — their tool view
        # (user_mcp_tool_views). Brought up to date first (missing or older
        # than the TTL: one silent tools/list per server per run, never a
        # prompt, a failure keeps the old view), then read. Not a gate: the
        # chokepoint never reads it. No view -> nothing dropped. Applies to
        # attached tools exactly as to declared ones: an attachment
        # with `tool_names` NULL expands through the SHARED manifest, and the
        # user's own view narrows it.
        offered_servers = {sid for sid, t in all_pairs if (sid, t) not in profile_denied}
        await self._refresh_tool_views(db, user_id, offered_servers, _resolve_server)
        unavailable = await unavailable_tools(user_id, all_pairs, db)
        s = skill
        # Naming (DECIDED, do not re-litigate; see
        # `_compose_tool_name`'s docstring for the full rationale): a skill
        # declaring exactly one tool keeps its skill name as the
        # model-facing tool name. A skill declaring more than one composes
        # `{skill}__{tool}` — NOT unconditionally unique, since
        # `skill_tools`' uniqueness key is (skill, server, tool), not
        # (skill, tool): the SAME `mcp_tool` can legally be declared on two
        # different servers within one skill, which would collide under the
        # bare form. `tool_tally` (computed from the full declared set,
        # independent of server availability below, so naming never depends
        # on iteration order or a server's live enabled/missing state)
        # detects that case and `_compose_tool_name` adds a server
        # discriminator only then.
        for sid, t in (*declared, *persona_pairs):
            if (sid, t) in profile_denied or (sid, t) in unavailable:
                continue
            _meta_map, env_server = await _resolve_server(sid)
            if (
                env_server is not None
                and env_server.enabled
                and env_server.kind == McpServerKind.ENVIRONMENT
            ):
                registered_env_tools.setdefault(sid, set()).add(t)
        # The tools of this run that take a secret input (a secret question may name only these):
        # noted as each is registered, so access, the security profile, the employee's own tool view
        # and a disabled server have all been applied.
        secret_registry: dict[str, SecretTool] = {}

        def _note_secret_tool(
            server: McpServer, mcp_tool: str, tool_name: str, meta: ToolMeta
        ) -> None:
            inputs = tuple(meta.get("secret_inputs") or ())
            if inputs:
                secret_registry[tool_name] = SecretTool(
                    model_name=tool_name,
                    tool=mcp_tool,
                    server_id=server.id,
                    server_name=server.display_name,
                    inputs=inputs,
                )

        multi = len(declared) > 1
        tool_tally: dict[str, int] = {}
        for _, t in declared:
            tool_tally[t] = tool_tally.get(t, 0) + 1
        for server_id, mcp_tool in declared:
            assert s is not None  # `declared` is empty without a skill
            if (server_id, mcp_tool) in profile_denied:
                logger.info(
                    "Skill %r tool %r on mcp_server_id=%s is denied by user %s's security "
                    "profile — omitting from tool loop",
                    s.name,
                    mcp_tool,
                    server_id,
                    user_id,
                )
                continue
            if (server_id, mcp_tool) in unavailable:
                logger.info(
                    "Skill %r tool %r on mcp_server_id=%s is not in user %s's own tool "
                    "view of that server — omitting from tool loop",
                    s.name,
                    mcp_tool,
                    server_id,
                    user_id,
                )
                continue
            meta_map, server = await _resolve_server(server_id)
            if server is None:
                # Server row missing/deleted — skip; not dispatchable.
                logger.warning(
                    "Skill %r declares tool %r on missing mcp_server_id=%s — "
                    "omitting from tool loop",
                    s.name,
                    mcp_tool,
                    server_id,
                )
                continue
            if not server.enabled:
                # An admin-disabled server's tools are simply not
                # offered — a disabled server is a kill-switch, not a
                # per-call denial to be surfaced mid-turn. The dispatch
                # chokepoint also re-checks this live (defense-in-depth,
                # audited if ever reached — see `_resolve_server_for_dispatch`).
                logger.warning(
                    "Skill %r declares tool %r on disabled mcp_server_id=%s (%r) — "
                    "omitting from tool loop",
                    s.name,
                    mcp_tool,
                    server_id,
                    server.display_name,
                )
                continue
            meta = meta_map.get(mcp_tool, ToolMeta())
            if s.owner_user_id is None:
                description = s.description or meta.get("description") or s.display_name
            elif (s.description or "").strip():
                # A PERSONAL skill's description is employee
                # text — framed as such. The server's own tool description
                # (the fallback) is not employee-written and stays as is.
                description = frame_employee_written(s.description)
            else:
                description = meta.get("description") or frame_employee_written(s.display_name)
            input_schema = meta.get("input_schema") or {"type": "object", "properties": {}}
            if _suppressed_in_automation(server.kind, mcp_tool):
                continue
            if server.kind == McpServerKind.ENVIRONMENT:
                registered_environments[server_id] = server.display_name
                description = await _with_helper_listing(server, mcp_tool, description)
            if not multi:
                tool_name = s.name
            else:
                # `.hex` (no hyphens) — already within the safe grammar, so
                # no sanitization needed, and deterministic since it's the
                # server row's own primary key.
                discriminator = server_id.hex if tool_tally[mcp_tool] > 1 else None
                tool_name = _compose_tool_name(s.name, mcp_tool, discriminator)
            _note_secret_tool(server, mcp_tool, tool_name, meta)
            tools.append(
                self._build_skill_tool(
                    s,
                    mcp_server_id=server_id,
                    mcp_tool=mcp_tool,
                    tool_name=tool_name,
                    input_schema=input_schema,
                    description=description,
                    user_id=user_id,
                    audit_event_id=audit_event_id,
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                    seq_ref=seq_ref,
                    position_ref=position_ref,
                    calls=calls,
                    failed_calls=failed_calls,
                    tool_error_policy=tool_error_policy,
                    attachment_refs=attachment_refs,
                    image_feed=image_feed,
                    result_cap=result_cap,
                    repeat_record=repeat_record,
                    budget=budget,
                    confirm_runners=confirm_runners,
                )
            )
        # --- the persona's attached tools ------------------
        # Model-facing name: the MCP tool's own name (sanitized), with
        # deterministic discriminators only when that name is not unique:
        # the server's id when two attached servers publish it (or it
        # collides with a skill tool's name or the reserved
        # `consult_persona`), and a short hash of the RAW name when two raw
        # names on one server sanitize alike (`get.user` / `get_user`) —
        # pydantic-ai refuses two tools of one name at `Agent(...)`.
        taken = {t.name for t in tools} | {CONSULT_PERSONA_TOOL_NAME, READ_MORE_TOOL_NAME}
        servers_for: dict[str, set[UUID]] = {}
        raws_for: dict[tuple[UUID, str], set[str]] = {}
        for sid, t in persona_pairs:
            key = _sanitize_tool_name_part(t)
            servers_for.setdefault(key, set()).add(sid)
            raws_for.setdefault((sid, key), set()).add(t)
        for server_id, mcp_tool in persona_pairs:
            if (server_id, mcp_tool) in profile_denied or (server_id, mcp_tool) in unavailable:
                logger.info(
                    "Persona %r attached tool %r on mcp_server_id=%s is %s for user %s — "
                    "omitting from tool loop",
                    persona.name,
                    mcp_tool,
                    server_id,
                    "denied by the security profile"
                    if (server_id, mcp_tool) in profile_denied
                    else "not in the user's own tool view",
                    user_id,
                )
                continue
            meta_map, server = await _resolve_server(server_id)
            if server is None or not server.enabled:
                continue
            if _suppressed_in_automation(server.kind, mcp_tool):
                continue
            if server.kind == McpServerKind.ENVIRONMENT:
                registered_environments[server_id] = server.display_name
            meta = meta_map.get(mcp_tool, ToolMeta())
            base_name = _sanitize_tool_name_part(mcp_tool)
            discriminators: list[str] = []
            if len(servers_for[base_name]) > 1 or base_name in taken:
                discriminators.append(server_id.hex)
            if len(raws_for[(server_id, base_name)]) > 1:
                discriminators.append(hashlib.sha256(mcp_tool.encode()).hexdigest()[:8])
            tool_name = _compose_persona_tool_name(
                mcp_tool, "__".join(discriminators) if discriminators else None
            )
            _note_secret_tool(server, mcp_tool, tool_name, meta)
            tools.append(
                self._build_skill_tool(
                    None,
                    mcp_server_id=server_id,
                    mcp_tool=mcp_tool,
                    tool_name=tool_name,
                    input_schema=meta.get("input_schema") or {"type": "object", "properties": {}},
                    description=await _with_helper_listing(
                        server, mcp_tool, meta.get("description") or mcp_tool
                    ),
                    user_id=user_id,
                    audit_event_id=audit_event_id,
                    db=db,
                    persona=persona,
                    server_name=server.display_name,
                    seq_ref=seq_ref,
                    position_ref=position_ref,
                    calls=calls,
                    failed_calls=failed_calls,
                    tool_error_policy=tool_error_policy,
                    attachment_refs=attachment_refs,
                    image_feed=image_feed,
                    result_cap=result_cap,
                    repeat_record=repeat_record,
                    budget=budget,
                    confirm_runners=confirm_runners,
                )
            )
        gathered_here = turn_gathered.get()
        if gathered_here is not None and not consult_nested_ctx.get():
            # The answering run's own tools (a consulted persona's nested run never replaces them).
            gathered_here.secret_tools = secret_registry
        # Nothing registered — no skill tool and no attached tool
        # (none declared/attached, or every one was left out above:
        # profile-denied, not in the employee's own tool view, disabled or
        # missing server). Run it tool-less: one model call, no tool set,
        # `consult_persona` included (it is registered only alongside real
        # tools).
        if not tools and resume is not None:
            # None of the persona's tools is available any more
            # (detached, denied, disabled) — the calls already made are all
            # there is to answer from: one tools-free call, like the repeat-call end's.
            resumed_streamer = FinalTextStreamer.for_turn()
            answer, answer_streamed = await self._answer_from_gathered(
                persona=persona,
                skill=skill,
                model=model,
                backups=backups,
                streamer=resumed_streamer,
                attachments=[],
                message=message,
                calls=calls,
                failed_calls=failed_calls,
                audit_event_id=audit_event_id,
                seq_ref=seq_ref,
                message_history=message_history,
                usage_out=usage_out,
                hard_limit=budget.hard,
            )
            return self._answered_result(
                calls,
                failed_calls,
                answer=answer,
                answer_streamed=answer_streamed,
                next_sequence=seq_ref[0],
                declares_no_tools=skill is not None and not declared,
            )
        if not tools:
            return await self._run_tool_less(
                persona=persona,
                skill=skill,
                # A skill run: whether the SKILL declares tools (a
                # pure-instruction skill's answer is its intended output);
                # a persona's own run: whether it attaches any.
                declares_no_tools=not declared if skill is not None else not all_pairs,
                model=model,
                model_id=model_id,
                attachments=attachments,
                backups=backups,
                user_id=user_id,
                audit_event_id=audit_event_id,
                message=message,
                db=db,
                message_history=message_history,
                usage_out=usage_out,
                seq_ref=seq_ref,
                hard_limit=budget.hard,
            )

        # --- register consult_persona (handoff) ---------------
        # Only when the caller (Supervisor.run, always — never a nested
        # consult run or an automation's pinned dispatch, see the `run()`
        # docstring) actually resolved at least one consult target. Zero
        # overhead otherwise: no tool, no guard, no shared-budget check ever
        # runs for a turn that never had anyone to consult.
        if consultable:
            # Availability: defense-in-depth against a
            # skill whose own registered tool name already collides with
            # the reserved `consult_persona` name — see
            # `ReservedToolNameError`'s docstring. Checked BEFORE
            # registering the consult tool so the error names the real
            # cause, not pydantic-ai's own opaque `UserError`.
            if any(t.name == CONSULT_PERSONA_TOOL_NAME for t in tools):
                raise ReservedToolNameError(
                    f"Skill {skill.name if skill is not None else '?'!r} declares a tool "
                    f"named {CONSULT_PERSONA_TOOL_NAME!r}, which collides with the reserved "
                    "consult_persona tool name for this consult-eligible turn. Rename "
                    "the skill."
                )
            tools.append(
                self._build_consult_tool(
                    consultable,
                    user_id=user_id,
                    audit_event_id=audit_event_id,
                    db=db,
                    seq_ref=seq_ref,
                    position_ref=position_ref,
                    calls=calls,
                    handoff_count_ref=handoff_count_ref,
                    usage_out=usage_out,
                    budget=budget,
                    result_cap=result_cap,
                    confirm_runners=confirm_runners,
                )
            )

        # --- compaction of old tool results --------------------------
        # Before each model request of the loop (pydantic-ai's `ProcessHistory`
        # capability, below): past 60% of the called model's window, old results
        # the model has answered become stubs that point at `read_more`.
        compactor = ToolLoopCompactor(
            result_cap,
            ratio=float(getattr(message_history, "chars_per_token", CHARS_PER_TOKEN)),
            audit_event_id=audit_event_id,
            seq_ref=seq_ref,
        )

        # --- read_more ----------------------------------------------
        # Always built with the loop's tools, offered to the model only once a
        # result of this answer was cut (`prepare`) or is about to be stubbed.
        # Not an attachable tool: it grants nothing a result the answer already received did not.
        # A skill whose tool takes the reserved name would shadow it.
        if any(t.name == READ_MORE_TOOL_NAME for t in tools):
            raise ReservedToolNameError(
                f"Skill {skill.name if skill is not None else '?'!r} declares a tool named "
                f"{READ_MORE_TOOL_NAME!r}, which collides with the reserved read_more tool "
                "name. Rename the skill."
            )
        tools.append(
            self._build_read_more_tool(
                persona=persona,
                audit_event_id=audit_event_id,
                db=db,
                seq_ref=seq_ref,
                position_ref=position_ref,
                calls=calls,
                budget=budget,
                result_cap=result_cap,
                compactor=compactor,
            )
        )

        # System prompt: persona prompt -> skill
        # instructions -> tool-use rules — see
        # assemble_subagent_system_prompt. A persona with an empty prompt
        # keeps the legacy framing sentence.
        system_prompt = assemble_subagent_system_prompt(
            persona_prompt=persona.prompt or "",
            skill_instructions=_skill_instructions_prompt(skill) if skill is not None else "",
            consultable=bool(consultable),
            # A skill that declares no tools runs under the persona's own
            # rules (tools MAY be used), never "use at least one tool".
            persona_direct=skill is None or not declared,
            # One line per execution environment offered.
            environments=await _environment_prompt_lines(registered_environments),
            detail_level=self.detail_level,
        )

        # --- the turn's attachment bytes -------------------
        # The persona answers the turn itself now (no Supervisor synthesis),
        # so its tool loop is the answering call: it reads the bytes when its
        # model declares their modality — and the backup only when it does
        # too (a primary failure then ends the turn cleanly
        # rather than sending the backup bytes it cannot read). A model that
        # cannot read them still runs, reaching the file only through
        # `<attachment:N>` tokens a tool takes.
        # A PERSONAL skill that declares no tool, run beside the
        # persona's attached tools, still carries the employee's own text —
        # its description reaches the model only here, as the delimited
        # note in the USER turn (never the system prompt), screened with the
        # message exactly like the tool-less path's (`_run_tool_less`).
        if skill is not None and skill.owner_user_id is not None and not declared:
            note = _employee_note_block(skill.description or "")
            if note:
                refusal = await self._screen_employee_note(
                    db,
                    user_id=user_id,
                    text=f"{message}\n\n{note}",
                    fallback_model=model,
                    fallback_backups=backups,
                    audit_event_id=audit_event_id,
                    seq_ref=seq_ref,
                    usage_out=usage_out,
                )
                if refusal is not None:
                    return SubagentRunResult(
                        tool_result=None,
                        skill_name=None,
                        mcp_server_name=None,
                        mcp_tool=None,
                        arguments=None,
                        next_sequence=seq_ref[0],
                        declares_no_tools=True,
                        policy_refusal=refusal,
                    )
                message = f"{note}\n\n{message}"

        loop_input: str | list[str | BinaryContent] = message
        if attachments and await model_reads_attachments(
            db, model_id, [a.media_type for a in attachments]
        ):
            loop_input = [message, *attachments]
            # Per backup: one that cannot read them is skipped.
            backups = readable_by(backups, [a.media_type for a in attachments])

        agent: Agent[None, str] = Agent(
            model,
            tools=tools,
            output_type=str,
            instructions=system_prompt,
            retries=2,
            model_settings={"temperature": ROUTING_TEMPERATURE},
            capabilities=[ProcessHistory(compactor.process)],
        )
        compactor.fixed_chars = agent_fixed_chars(agent)
        # The model input as the first attempt sent it — kept apart from what
        # the run is started with: a resume starts with its carry-on turn.
        user_input = loop_input
        replayed: tuple = ()
        if resume is not None and resume.settle is not None:
            # A tool card was answered. An approved call runs now,
            # through the same chokepoint as any call, and its result joins the
            # replay; a call inside a consulted persona's run runs that consult
            # again with its finished calls replayed.
            resume = await self._settle_tool_confirm(
                resume, confirm_runners, calls, model=model, position_ref=position_ref
            )
        if resume is not None and resume.calls:
            replayed = tuple(replay_messages(user_input, resume.calls))
            # The replayed results are readable by `read_more` in
            # this new process (the in-memory store started empty), so the same
            # compaction rule can stub them.
            for i, resumed_call in enumerate(resume.calls):
                result_cap.note_replayed(
                    replay_call_id(resumed_call, i),
                    resumed_call.tool_name,
                    replay_return_content(resumed_call),
                    redacted=_audit_redacts(
                        resumed_call.builtin, resumed_call.mcp_tool, resumed_call.result
                    ),
                )
            if resume.resumed_from_choice == "answered":
                loop_input = RESUME_USER_CHOICE_ANSWERED_INSTRUCTION
            elif resume.resumed_from_choice is not None:
                loop_input = RESUME_USER_CHOICE_DECLINED_INSTRUCTION
            elif resume.resumed_from_confirm in TOOL_CONFIRM_APPROVING:
                loop_input = RESUME_TOOL_APPROVED_INSTRUCTION
            elif resume.resumed_from_confirm is not None:
                loop_input = RESUME_TOOL_DECLINED_INSTRUCTION
            else:
                loop_input = RESUME_TURN_INSTRUCTION
        # The history is fitted on every attempt, to the model
        # being called (a backup's window can be smaller).
        run_history = HistoryFit(
            message_history,
            kind="persona_run",
            suffix=replayed,
        )

        # The answer's effective hard limit (the lowest across
        # the selected personas; the run persona's own for an automation).
        limits = UsageLimits(
            tool_calls_limit=budget.hard,
            request_limit=_tool_loop_request_limit(budget.hard),
        )

        stopped_early = False
        # An invoked skill that declares no tools is a pure-instruction
        # skill even when the persona's tools run alongside it.
        skill_declares_none = skill is not None and not declared
        run_result: Any = None
        # The final answer streams as it is written; tool
        # rounds never do — see FinalTextStreamer.
        streamer = FinalTextStreamer.for_turn()
        # The backups this call tried — the regeneration never goes back
        # to one.
        loop_attempts: list[Backup] = []
        # What a tools-free answer from this turn's calls is given
        # (the repeat-call end, the regeneration): `calls` and
        # `failed_calls` are the live lists the loop appends to.
        gathered: dict[str, Any] = {
            "persona": persona,
            "skill": skill,
            "attachments": [a for a in user_input if isinstance(a, BinaryContent)]
            if isinstance(user_input, list)
            else [],
            "message": message,
            "calls": calls,
            "failed_calls": failed_calls,
            "audit_event_id": audit_event_id,
            "seq_ref": seq_ref,
            "message_history": message_history,
            "usage_out": usage_out,
            "hard_limit": budget.hard,
        }
        try:
            run_result = await run_agent_with_retry_fallback(
                agent,
                loop_input,
                backups=backups,
                attempts=loop_attempts,
                audit_event_id=audit_event_id,
                seq=seq_ref,
                actor="subagent",
                agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
                history_fit=run_history,
                usage_out=usage_out,
                usage_limits=limits,
                text_streamer=streamer,
            )
        except UsageLimitExceeded:
            stopped_early = True
            logger.warning(
                "Subagent tool loop for persona %r stopped (%s, hard limit %s) — "
                "returning partial results (%d call(s) completed)",
                persona.name,
                budget.stopped or "limit",
                budget.hard,
                len(calls),
            )
        except RepeatCallLoopEnded:
            # The model repeated an identical call
            # REPEAT_CALL_ENDS_LOOP_AT times. The loop ends here and ONE
            # tools-free call (the shape) answers from what it gathered
            # — a normal finish, never `stopped_early`. A repeat needs an
            # earlier successful call, so `calls` is never empty here.
            logger.info(
                "Subagent tool loop for persona %r ended by the repeat-call guard — "
                "answering from %d gathered call(s)",
                persona.name,
                len(calls),
            )
            gathered_streamer = FinalTextStreamer.for_turn()
            gathered_attempts: list[Backup] = []
            try:
                answer, answer_streamed = await self._answer_from_gathered(
                    model=model,
                    backups=backups,
                    attempts=gathered_attempts,
                    streamer=gathered_streamer,
                    **gathered,
                )
            except Exception as exc:
                if not _final_answer_dropped(gathered_streamer, exc):
                    raise
                answer, answer_streamed = await self._regenerate_from_gathered(
                    exc,
                    from_model_name=gathered_streamer.model_name if gathered_streamer else None,
                    model=model,
                    backups=backups,
                    tried=gathered_attempts,
                    **gathered,
                )
            return self._answered_result(
                calls,
                failed_calls,
                answer=answer,
                answer_streamed=answer_streamed,
                next_sequence=seq_ref[0],
                declares_no_tools=skill_declares_none,
            )
        except Exception as exc:
            # The final answer dropped mid-stream. Regenerate it
            # ONCE from the calls already made — tools-free, so no tool runs
            # twice — on the backup model when there is one (else the same
            # model), after a `stream_reset` tells the client to discard the
            # partial text. Anything else propagates unchanged.
            if not _final_answer_dropped(streamer, exc):
                raise
            answer, answer_streamed = await self._regenerate_from_gathered(
                exc,
                from_model_name=streamer.model_name if streamer else None,
                model=model,
                backups=backups,
                tried=loop_attempts,
                **gathered,
            )
            return self._answered_result(
                calls,
                failed_calls,
                answer=answer,
                answer_streamed=answer_streamed,
                next_sequence=seq_ref[0],
                declares_no_tools=skill_declares_none,
            )

        seq = seq_ref[0]

        if not calls:
            if stopped_early:
                # Cap exhausted before any call ever succeeded (every attempt
                # either failed-and-was-retried until the budget ran out, or
                # the model kept calling without finishing). No tool_result to
                # synthesise from — the Supervisor surfaces `stopped_early`
                # directly ("stopped early" wording +
                # step_limit_reached trace event).
                return SubagentRunResult(
                    tool_result=None,
                    skill_name=None,
                    mcp_server_name=None,
                    mcp_tool=None,
                    arguments=None,
                    next_sequence=seq,
                    calls=[],
                    failed_calls=failed_calls,
                    stopped_early=True,
                    stopped_by=budget.stopped or "limit",
                    tool_call_limit=budget.hard,
                    declares_no_tools=skill_declares_none,
                )
            # "zero-tool-call loop": the model finished the
            # run WITHOUT ever landing a tool call (either it judged no tool
            # call was needed, or every attempted call failed and it gave up).
            # This case was once structurally impossible; the native
            # tool loop makes it reachable and it must NOT be treated as an
            # internal error (that was the original bug this fixes). Use the
            # model's own text answer directly — see `direct_answer` on
            # SubagentRunResult. `run_result` is always set here: the only way
            # to reach this branch with it unset is `stopped_early`, handled
            # above.
            assert run_result is not None
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=seq,
                calls=[],
                failed_calls=failed_calls,
                stopped_early=False,
                direct_answer=run_result.output,
                answer_streamed=streamer is not None and streamer.answer_streamed,
                declares_no_tools=skill_declares_none,
            )

        last = last_substantive_call(calls)
        return SubagentRunResult(
            tool_result=last.tool_result,
            skill_name=last.skill_name,
            mcp_server_name=last.mcp_server_name,
            mcp_server_id=last.mcp_server_id,
            mcp_tool=last.mcp_tool,
            arguments=last.arguments,
            next_sequence=seq,
            dispatch_via=last.dispatch_via,
            calls=calls,
            failed_calls=failed_calls,
            stopped_early=stopped_early,
            stopped_by=(budget.stopped or "limit") if stopped_early else None,
            tool_call_limit=budget.hard,
            final_text=(
                run_result.output if run_result is not None and not stopped_early else None
            ),
            answer_streamed=(
                streamer is not None and streamer.answer_streamed and not stopped_early
            ),
            declares_no_tools=skill_declares_none,
        )

    async def _run_tool_less(
        self,
        *,
        persona: Persona,
        skill: Skill | None,
        declares_no_tools: bool,
        model: Any,
        model_id: UUID,
        attachments: list[BinaryContent] | None,
        backups: list[Backup],
        user_id: UUID,
        audit_event_id: UUID,
        message: str,
        db: AsyncSession,
        message_history: list[dict] | None,
        usage_out: list[dict] | None,
        seq_ref: list[int],
        hard_limit: int | None,
    ) -> SubagentRunResult:
        """Run a skill that contributes no tool this turn.

        One model call under the persona prompt + the skill's own
        ``instructions`` (the only system-prompt source a skill has) +
        ``_TOOL_LESS_RULES``, with no tool set. A PERSONAL skill (run under
        its home persona) has no instructions; its description —
        employee-written — is put in the USER turn as a delimited note
        (``_employee_note_block``), never in the system prompt, and the
        caller's chat policy screens message + note first
        (``_screen_employee_note``) — a blocked note returns
        ``policy_refusal`` with no model call. The answer comes back as
        ``direct_answer`` — the shape every caller already handles for a
        tool loop that never landed a call:
        ``Supervisor.run`` relays it without a synthesis call, a consult
        returns it as the consult's result, and an automation's pinned
        dispatch delivers it.

        The skill-level gate (``check_skill_access``) runs once here, before
        the model call. Every caller has already checked it (the
        Supervisor's persona gate, the consult guard, the automation's
        pinned-skill gate) — in a tool loop it is re-checked on every call
        at the chokepoint, and a tool-less run has no call to hang it on, so
        this is that check's one occurrence for the run (defense-in-depth).

        *attachments*: the turn's attachment bytes join the
        model input — this call is the turn's answer — when the run's model
        (*model_id*) declares every attachment's modality, the same check
        ``backend/api/chat.py`` makes against the Supervisor's model.
        Otherwise no model call is made and the result carries
        ``attachments_unsupported`` for the Supervisor to answer directly.
        The persona's backup is held to the same rule: if the
        model fails and the backup cannot read the attachments, the backup is
        not called and the result carries ``attachments_unsupported`` too.
        """
        if skill is not None and not await check_skill_access(user_id, skill.id, db):
            # Same trace as every other denial site:
            # The persona's name only, never the skill's.
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.RBAC_DENIED,
                "subagent",
                {"persona_name": persona.name},
            )
            seq_ref[0] += 1
            raise RBACDeniedError(
                f"None of user {user_id}'s connected personas offers skill {skill.name!r}",
                persona_name=persona.name,
                skill_name=skill.name,
            )

        if attachments and not await model_reads_attachments(
            db, model_id, [a.media_type for a in attachments]
        ):
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=seq_ref[0],
                declares_no_tools=declares_no_tools,
                attachments_unsupported=True,
            )

        model_input: str | list[str | BinaryContent] = message
        note = (
            _employee_note_block(skill.description or "")
            if skill is not None and skill.owner_user_id is not None
            else ""
        )
        if note:
            model_input = f"{note}\n\n{message}"
            refusal = await self._screen_employee_note(
                db,
                user_id=user_id,
                text=f"{message}\n\n{note}",
                fallback_model=model,
                fallback_backups=backups,
                audit_event_id=audit_event_id,
                seq_ref=seq_ref,
                usage_out=usage_out,
            )
            if refusal is not None:
                return SubagentRunResult(
                    tool_result=None,
                    skill_name=None,
                    mcp_server_name=None,
                    mcp_tool=None,
                    arguments=None,
                    next_sequence=seq_ref[0],
                    declares_no_tools=declares_no_tools,
                    policy_refusal=refusal,
                )

        if attachments:
            model_input = [model_input, *attachments]
            # Per backup: one that cannot read them is skipped.
            backups = readable_by(backups, [a.media_type for a in attachments])

        agent: Agent[None, str] = Agent(
            model,
            output_type=str,
            instructions=assemble_tool_less_system_prompt(
                persona_prompt=persona.prompt or "",
                task_prompt=_skill_instructions_prompt(skill) if skill is not None else "",
                tools_unavailable=not declares_no_tools,
                attachments_visible=bool(attachments),
                detail_level=self.detail_level,
            ),
            retries=2,
            model_settings={"temperature": ROUTING_TEMPERATURE},
        )
        streamer = FinalTextStreamer.for_turn()
        attempts: list[Backup] = []
        try:
            run_result = await run_agent_with_retry_fallback(
                agent,
                model_input,
                backups=backups,
                attempts=attempts,
                audit_event_id=audit_event_id,
                seq=seq_ref,
                actor="subagent",
                agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
                history_fit=HistoryFit(message_history, kind="persona_run"),
                usage_out=usage_out,
                usage_limits=UsageLimits(request_limit=_tool_loop_request_limit(hard_limit)),
                text_streamer=streamer,
            )
        except FallbackCannotReadAttachmentsError:
            # The model failed and the backup cannot read the
            # attachment(s) — hand the turn to the Supervisor's direct
            # answer, on the model chat.py's gate proved can read them.
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=seq_ref[0],
                declares_no_tools=declares_no_tools,
                attachments_unsupported=True,
                attachments_unsupported_by_backup=True,
            )
        except Exception as exc:
            # The answer dropped mid-stream. This run has no
            # tools, so the same call is simply made once more — on the
            # backup when there is one that reads the input, else the same
            # model — after a `stream_reset`.
            if not _final_answer_dropped(streamer, exc):
                raise

            async def _once(regen_model: Any | None) -> tuple[Any, FinalTextStreamer | None]:
                regen_streamer = FinalTextStreamer.for_turn()
                result = await run_agent_with_retry(
                    agent,
                    model_input,
                    **({"model": regen_model} if regen_model is not None else {}),
                    audit_event_id=audit_event_id,
                    seq=seq_ref,
                    actor="subagent",
                    agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
                    history_fit=HistoryFit(message_history, kind="regenerate"),
                    usage_out=usage_out,
                    usage_limits=UsageLimits(request_limit=_tool_loop_request_limit(hard_limit)),
                    text_streamer=regen_streamer,
                )
                return result, regen_streamer

            run_result, streamer = await regenerate_final_answer(
                exc,
                regenerate=_once,
                from_model_name=streamer.model_name if streamer else None,
                backups=backups,
                tried=attempts,
                same_model_name=getattr(model, "model_name", None),
                primary_model=model,
                audit_event_id=audit_event_id,
                seq=seq_ref,
                actor="subagent",
            )
        return SubagentRunResult(
            tool_result=None,
            skill_name=None,
            mcp_server_name=None,
            mcp_tool=None,
            arguments=None,
            next_sequence=seq_ref[0],
            calls=[],
            failed_calls=[],
            stopped_early=False,
            direct_answer=run_result.output,
            declares_no_tools=declares_no_tools,
            answer_streamed=streamer is not None and streamer.answer_streamed,
        )

    async def _answer_from_gathered(
        self,
        *,
        persona: Persona,
        skill: Skill | None,
        model: Any,
        backups: list[Backup],
        streamer: FinalTextStreamer | None,
        attempts: list[Backup] | None = None,
        attachments: list[BinaryContent],
        message: str,
        calls: list[SubagentToolCall],
        failed_calls: list[dict[str, Any]],
        audit_event_id: UUID,
        seq_ref: list[int],
        message_history: list[dict] | None,
        usage_out: list[dict] | None,
        hard_limit: int | None,
        history_kind: str = "persona_run",
    ) -> tuple[str, bool]:
        """The tools-free final call of a tool loop the repeat-call guard
        ended. Returns ``(answer, answer_streamed)``.

        The tool-less shape (``_run_tool_less``'s): one model call with NO tool
        set, on the run's model and backup, under the persona prompt + the
        invoked skill's instructions, with ``_GATHERED_RESULTS_RULES`` in
        the rules slot. The results gathered this turn — every successful
        call, then every failed attempt marked FAILED — follow the
        employee's message in the user turn. The loop's attachment bytes
        (only those its model could read) go with it. Streams like the
        loop's own final answer would have, through *streamer* (the caller's
        fresh ``FinalTextStreamer``, so it can tell an answer that dropped
        mid-stream).

        It is also called to regenerate a tool loop's final answer
        that dropped mid-stream, with no backup (the regeneration is the one
        extra attempt). A loop that made no call and recorded no failure
        then has nothing gathered: the call gets the plain message and the
        tool-less rules (``_TOOL_LESS_RULES``) instead.
        """
        gathered_any = bool(calls or failed_calls)
        rendered = "\n\n".join(
            f"Call {i + 1} ({c.skill_name or c.mcp_tool}) — SUCCESS\n"
            f"Arguments: {c.arguments}\n"
            f"Result: {call_result_for_prompt(c)}"
            for i, c in enumerate(calls)
        )
        if failed_calls:
            rendered += "\n\nFailed tool call attempt(s):\n" + "\n".join(
                f"- {f.get('skill_name') or f.get('mcp_tool') or 'unknown'}: "
                f"FAILED — {f.get('error', 'unknown error')}"
                for f in failed_calls
            )
        text_prompt = (
            f"{message}\n\nTool call results gathered this turn:\n{rendered.lstrip()}"
            if gathered_any
            else message
        )
        model_input: str | list[str | BinaryContent] = (
            [text_prompt, *attachments] if attachments else text_prompt
        )
        system_prompt = assemble_tool_less_system_prompt(
            persona_prompt=persona.prompt or "",
            task_prompt=_skill_instructions_prompt(skill) if skill is not None else "",
            tools_unavailable=False,
            attachments_visible=bool(attachments),
            gathered_results=gathered_any,
            detail_level=self.detail_level,
        )
        # The same relay rule as
        # `synthesise_tool_calls` when a gathered call was a consult.
        if any(c.skill_name == CONSULT_PERSONA_TOOL_NAME for c in calls):
            system_prompt += f" {CONSULT_RELAY_RULE}"
        agent: Agent[None, str] = Agent(
            model,
            output_type=str,
            instructions=system_prompt,
            retries=2,
            model_settings={"temperature": ROUTING_TEMPERATURE},
        )
        run_result = await run_agent_with_retry_fallback(
            agent,
            model_input,
            backups=backups,
            attempts=attempts,
            audit_event_id=audit_event_id,
            seq=seq_ref,
            actor="subagent",
            agent_purpose=TOOL_LOOP_AGENT_PURPOSE,
            history_fit=HistoryFit(message_history, kind=history_kind),
            usage_out=usage_out,
            usage_limits=UsageLimits(request_limit=_tool_loop_request_limit(hard_limit)),
            text_streamer=streamer,
        )
        return run_result.output, streamer is not None and streamer.answer_streamed

    async def _regenerate_from_gathered(
        self,
        exc: BaseException,
        *,
        from_model_name: str | None,
        model: Any,
        backups: list[Backup],
        tried: list[Backup],
        **gathered: Any,
    ) -> tuple[str, bool]:
        """A tool loop's final answer dropped mid-stream —
        regenerate it ONCE with ``_answer_from_gathered`` over the calls this
        turn already made (``regenerate_final_answer``: a ``stream_reset``
        frame and an ``llm_stream_regenerated`` trace row first). Never
        ``agent.run`` again: that would dispatch the tools a second time.
        Runs on the first usable backup not already tried in this call (one
        that reads the loop's attachments), else on the model that was
        streaming, with no further backup — the list is never walked
        mid-answer."""

        async def _once(regen_model: Any | None) -> tuple[str, bool]:
            return await self._answer_from_gathered(
                model=regen_model if regen_model is not None else model,
                backups=[],
                streamer=FinalTextStreamer.for_turn(),
                history_kind="regenerate",
                **gathered,
            )

        return await regenerate_final_answer(
            exc,
            regenerate=_once,
            from_model_name=from_model_name,
            backups=backups,
            tried=tried,
            same_model_name=getattr(model, "model_name", None),
            primary_model=model,
            audit_event_id=gathered["audit_event_id"],
            seq=gathered["seq_ref"],
            actor="subagent",
        )

    @staticmethod
    def _answered_result(
        calls: list[SubagentToolCall],
        failed_calls: list[dict[str, Any]],
        *,
        answer: str,
        answer_streamed: bool,
        next_sequence: int,
        declares_no_tools: bool,
    ) -> SubagentRunResult:
        """A tool loop's result answered by a tools-free final call
        (the repeat-call end, the regeneration): ``final_text`` when a
        call was made — the singular fields from the last one — else
        ``direct_answer`` (the zero-call loop's shape)."""
        if not calls:
            return SubagentRunResult(
                tool_result=None,
                skill_name=None,
                mcp_server_name=None,
                mcp_tool=None,
                arguments=None,
                next_sequence=next_sequence,
                calls=[],
                failed_calls=failed_calls,
                stopped_early=False,
                direct_answer=answer,
                answer_streamed=answer_streamed,
                declares_no_tools=declares_no_tools,
            )
        last = last_substantive_call(calls)
        return SubagentRunResult(
            tool_result=last.tool_result,
            skill_name=last.skill_name,
            mcp_server_name=last.mcp_server_name,
            mcp_server_id=last.mcp_server_id,
            mcp_tool=last.mcp_tool,
            arguments=last.arguments,
            next_sequence=next_sequence,
            dispatch_via=last.dispatch_via,
            calls=calls,
            failed_calls=failed_calls,
            stopped_early=False,
            final_text=answer,
            answer_streamed=answer_streamed,
            declares_no_tools=declares_no_tools,
        )

    async def _screen_employee_note(
        self,
        db: AsyncSession,
        *,
        user_id: UUID,
        text: str,
        fallback_model: Any,
        fallback_backups: list[Backup],
        audit_event_id: UUID,
        seq_ref: list[int],
        usage_out: list[dict] | None,
    ) -> str | None:
        """The chat-policy guard over a tool-less personal run's message +
        the employee's note: the Supervisor's
        pre-flight screens the message only — the note joins the model
        input only in the invoked personal skill's own run.

        The policy semantics live in ``backend.agents.chat_policy.
        screen_with_policy`` (shared with the save-time screen):
        no effective policy → ``None`` at zero cost; guard model =
        the ``guard`` list, else this run's own model (issue
        the supervisor model only when a run has none) — on this
        run's own model it walks this run's backups; FAIL-OPEN
        here (a guard error proceeds as allowed, logged) — unlike the
        save-time screen. On a block writes
        ``policy_blocked`` (actor ``subagent``) and returns the policy's
        refusal message."""
        block = await screen_with_policy(
            text,
            user_id=user_id,
            db=db,
            fail_open=True,
            fallback_model=fallback_model,
            fallback_backups=fallback_backups,
            audit_event_id=audit_event_id,
            seq=seq_ref,
            usage_out=usage_out,
            actor="subagent",
        )
        if block is None:
            return None
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.POLICY_BLOCKED,
            "subagent",
            {"reason": block.reason},
        )
        seq_ref[0] += 1
        return block.refusal_message

    # ---------------------------------------------------------------------------
    # Tool wrapper factory — the safety chokepoint
    # ---------------------------------------------------------------------------

    def _build_skill_tool(
        self,
        skill: Skill | None,
        *,
        mcp_server_id: UUID,
        mcp_tool: str,
        tool_name: str,
        input_schema: dict,
        description: str,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        persona: Persona,
        server_name: str,
        seq_ref: list[int],
        position_ref: list[int],
        calls: list[SubagentToolCall],
        failed_calls: list[dict[str, Any]],
        tool_error_policy: str,
        attachment_refs: list[AttachmentRef] | None = None,
        image_feed: _ImageFeed = _NO_IMAGE_FEED,
        result_cap: ToolResultCap | None = None,
        repeat_record: _RepeatRecord | None = None,
        budget: ToolCallBudget | None = None,
        confirm_runners: dict[str, Callable[..., Awaitable[Any]]] | None = None,
    ) -> Tool:
        """Build one pydantic-ai Tool for one of *skill*'s declared tools —
        or, with ``skill=None``, for one
        tool the run's persona attaches.

        One ``Tool`` per DECLARED TOOL, not per skill — see
        the module docstring for the naming rule. ``mcp_server_id``/
        ``mcp_tool`` identify which of the skill's declared tools this
        wrapper dispatches; ``tool_name`` is the model-facing name (may
        differ from ``skill.name`` when the skill declares more than one).

        ``sequential=True`` is load-bearing: it forces pydantic-ai to serialize
        this tool's execution against any other tool call requested in the same
        model response, so the shared ``seq_ref``/``position_ref`` counters
        (closed over below, via ``_execute_skill_call``) are never mutated by
        two concurrently-running calls.

        ``args_validator`` re-adds the required-argument check, which the
        engine does NOT do for a ``from_schema`` tool — see
        ``_build_required_args_validator``.

        ``max_retries`` is set AFTER construction (``Tool.from_schema`` has no
        such parameter — it defaults to the agent's ``retries=2``) to the
        budget's failure limit + 1 (``_tool_max_retries``). This is
        the tool-error policy: a failed call may be retried via
        ``ModelRetry`` (see ``_dispatch_tool_call``), and pydantic-ai enforces
        its OWN per-tool retry ceiling (``UnexpectedModelBehavior`` when one
        tool name is retried past ``max_retries``) independently of our own
        accounting. Left at the default 2, a model retrying the SAME tool 3
        times would crash the turn with an uncaught engine exception before
        our own failures-in-a-row check ever got to end it cleanly with the
        tool's own error. Our count is across every tool of the answer, so it
        reaches the failure limit before any single tool can reach this
        ceiling, which is a no-op backstop that cannot fire first.

        ``budget``: the answer's tool-call budget, enforced at
        the chokepoint (``_enforce_tool_budget``); omitted (a direct call),
        the default hard limit with no soft one.
        """
        if budget is None:
            budget = ToolCallBudget.hard_only(DEFAULT_TOOL_CALL_HARD_LIMIT)

        async def _invoke(model_obj: Any, call_id: str | None, kwargs: dict[str, Any]) -> Any:
            # The limit of the model making THIS call.
            capture = (
                _CallCapture(result_cap, tool_result_limit_of(model_obj))
                if result_cap is not None
                else None
            )
            result = await self._execute_skill_call(
                skill,
                kwargs,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                user_id=user_id,
                audit_event_id=audit_event_id,
                db=db,
                persona=persona,
                server_name=server_name,
                seq_ref=seq_ref,
                position_ref=position_ref,
                calls=calls,
                failed_calls=failed_calls,
                tool_error_policy=tool_error_policy,
                attachment_refs=attachment_refs,
                tool_name=tool_name,
                repeat_record=repeat_record,
                budget=budget,
                capture=capture,
                tool_call_id=call_id,
            )
            # Base64 never reaches the prompt; a model that reads
            # images is given the tool's images themselves. A
            # result longer than the model's limit is cut first (a repeat-call
            # replay, which never reached the executor's own cut, here).
            stripped = None
            if capture is not None:
                outcome = capture.outcome or capture.apply(result)
                stripped = outcome.value
                capture.note_sent(call_id, tool_name, outcome)
            return _model_facing_result(result, image_feed.reads_images(model_obj), stripped)

        async def _call_inner(ctx: RunContext[Any], **kwargs: Any) -> Any:
            return await _invoke(ctx.model, ctx.tool_call_id, kwargs)

        if confirm_runners is not None:
            # A resumed run executes an approved call through this
            # SAME body (access, repeat and budget checks included).
            confirm_runners[tool_name] = _invoke

        # The connection goes back to the pool before
        # the model's next request.
        _call = _release_connection_after(_call_inner)

        tool = Tool.from_schema(
            function=_call,
            name=tool_name,
            description=description,
            json_schema=input_schema,
            takes_ctx=True,
            sequential=True,
            args_validator=_build_required_args_validator(tool_name, input_schema),
        )
        tool.max_retries = _tool_max_retries(budget)
        return tool

    async def _execute_skill_call(
        self,
        skill: Skill | None,
        arguments: dict[str, Any],
        *,
        mcp_server_id: UUID,
        mcp_tool: str,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        persona: Persona,
        server_name: str,
        seq_ref: list[int],
        position_ref: list[int],
        calls: list[SubagentToolCall],
        failed_calls: list[dict[str, Any]],
        tool_error_policy: str,
        attachment_refs: list[AttachmentRef] | None = None,
        tool_name: str | None = None,
        repeat_record: _RepeatRecord | None = None,
        budget: ToolCallBudget | None = None,
        capture: _CallCapture | None = None,
        tool_call_id: str | None = None,
    ) -> Any:
        """Execute one attempted call to one of *skill*'s declared tools —
        or, with ``skill=None``, to a tool
        the run's persona attaches: the same phases, with
        ``_check_persona_tool_guards`` (``check_tool_access`` ->
        ``tool_selected`` -> the autonomy ceiling) in place of
        ``_check_dispatch_guards``.

        This is THE safety chokepoint (the previous single
        443-line method was split into this orchestrator plus three private
        helpers, each named for the phase it owns, with ZERO behaviour
        change: every trace/audit write, every raised exception, and every
        ordering decision below is byte-identical to before the split, just
        relocated). ``mcp_server_id``/``mcp_tool`` identify the
        specific declared tool being dispatched — one of possibly several
        rows in *skill*'s ``skill_tools`` set (see ``_declared_tools``);
        ``Skill`` itself carries no tool binding of its own.

        Runs, in order, for every single call (not just the first) — the
        ordering below is the load-bearing invariant, verifiable at a
        glance because each phase is one call to one helper:

          0. ``_enforce_tool_budget`` — the answer's shared
             tool-call budget: the hard limit, and the once-per-answer
             soft-limit pause that asks the employee whether to continue.
             Refused (the hard limit, or Stop / no answer at the pause):
             ``UsageLimitExceeded``, which ends the loop as ``stopped_early``.
          1. ``_check_dispatch_guards`` — check_access (persona offer +
             security profile, for this one tool) first; only when it allows
             does it emit skill_selected, then continues to the
             autonomy-ceiling gate -> declared-tool-set gate, in that order
             (skill_selected must never precede the RBAC check — see
             that method's docstring). Any denial raises a RAW exception
             (RBACDeniedError / AutonomyCeilingError / UndeclaredToolError)
             that ALWAYS propagates — pydantic-ai only converts
             ``ModelRetry`` into a model-visible retry, so anything else
             raised here terminates the turn via ``agent.run()``. This is
             deliberate: a denial must never become a string the model can
             read and route around (skill-name probing).
          1b. ``_check_repeat_call`` — only once access has
             allowed the call: an identical call (same server + tool +
             normalised arguments) to an earlier SUCCESSFUL one of this run
             is not dispatched — replayed (read tool) or refused (write
             tool) on the 2nd, ``RepeatCallLoopEnded`` on the
             ``REPEAT_CALL_ENDS_LOOP_AT``-th. Skipped when *repeat_record*
             is ``None`` (a direct call outside ``run()``).
          2. ``_resolve_server_for_dispatch`` — server-enabled re-check
             -> identity_proxied trace -> manifest guard.
          3. ``_dispatch_tool_call`` — attachment-token substitution
             (strictly AFTER the guards above and immediately before
             dispatch) -> the 4-way dispatch branch (wrapper / local / oauth
             / plain) -> tool_called/error traces + the
             tool-error retry-policy decision.
          4. This method writes the final tool_result trace + the SUCCESS
             ``audit_tool_call_steps`` row + appends to ``calls`` (and
             records the call in *repeat_record*) — reached only when
             every phase above succeeded. With a *capture* (the
             model's limit and the answer's ``ToolResultCap``) the result is
             cut for the model first: the trace row keeps the FULL result and
             adds a ``model_cut`` marker (sizes only), and the call record
             carries the cut version beside the full one.

        Writes exactly one ``audit_tool_call_steps`` row per attempted call
        (including denials and errors, written inside the helper that
        detects them), with a monotonic ``position`` from the shared
        per-turn counter — captured ONCE here and threaded into every
        helper, so a single call still gets exactly one step row no matter
        which phase it fails at.
        """
        if budget is None:
            budget = ToolCallBudget.hard_only(DEFAULT_TOOL_CALL_HARD_LIMIT)
        position = position_ref[0]
        position_ref[0] += 1
        call_start = time.monotonic()

        def _latency_ms() -> int:
            return int((time.monotonic() - call_start) * 1000)

        # A built-in tool may keep bulk or sensitive content out of
        # every record. `arguments` is from here on the REDACTED form — what
        # every trace/audit write, `SubagentToolCall` and later prompt sees;
        # `raw_arguments` goes only to the repeat-call key and the dispatch.
        raw_arguments = arguments
        arguments = await self._recorded_arguments(mcp_server_id, mcp_tool, arguments, db)

        _note_attempt(
            calls,
            SubagentToolCall(
                skill_name=skill.name if skill is not None else None,
                mcp_server_name=server_name,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                arguments=arguments,
                tool_result=None,
                arguments_redacted=arguments != raw_arguments,
            ),
        )

        await self._enforce_tool_budget(
            budget,
            position,
            db=db,
            audit_event_id=audit_event_id,
            seq_ref=seq_ref,
            skill_name=skill.name if skill is not None else None,
            persona_name=persona.name,
            server_name=server_name,
            mcp_tool=mcp_tool,
            arguments=arguments,
            latency_ms=_latency_ms,
            mcp_server_id=mcp_server_id,
            pausable=not _is_nested_run(calls),
        )

        if skill is not None:
            await self._check_dispatch_guards(
                skill,
                arguments,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                user_id=user_id,
                audit_event_id=audit_event_id,
                db=db,
                persona=persona,
                server_name=server_name,
                seq_ref=seq_ref,
                position=position,
                latency_ms=_latency_ms,
            )
        else:
            await self._check_persona_tool_guards(
                arguments,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                user_id=user_id,
                audit_event_id=audit_event_id,
                db=db,
                persona=persona,
                server_name=server_name,
                seq_ref=seq_ref,
                position=position,
                latency_ms=_latency_ms,
            )

        # --- the repeat-call guard — after access, before dispatch
        repeat_key = (
            _repeat_key(mcp_server_id, mcp_tool, raw_arguments)
            if repeat_record is not None
            else None
        )
        if repeat_record is not None and repeat_key in repeat_record:
            return await self._check_repeat_call(
                repeat_record[repeat_key],
                skill,
                arguments,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                tool_name=tool_name or mcp_tool,
                user_id=user_id,
                audit_event_id=audit_event_id,
                db=db,
                persona=persona,
                server_name=server_name,
                seq_ref=seq_ref,
                position=position,
                latency_ms=_latency_ms,
                capture=capture,
            )

        # --- "ask before running" - after access and the repeat
        # check, before anything is dispatched. A chat turn pauses on a card; an
        # unattended automation step refuses what its owner did not approve.
        gate_server = await _group_subagent.get_mcp_server(db, mcp_server_id)
        try:
            refusal = await confirm_gate(
                GateCall(
                    mcp_server_id=mcp_server_id,
                    user_id=user_id,
                    server_name=server_name,
                    server_kind=gate_server.kind if gate_server is not None else None,
                    mcp_tool=mcp_tool,
                    tool_name=tool_name or mcp_tool,
                    tool_call_id=tool_call_id or "",
                    position=position,
                    skill_name=skill.name if skill is not None else None,
                    persona_name=persona.name,
                    arguments=arguments,
                    raw_arguments=raw_arguments,
                    digest=_repeat_key(mcp_server_id, mcp_tool, raw_arguments)[2],
                ),
                db=db,
                audit_event_id=audit_event_id,
                seq_ref=seq_ref,
                latency_ms=_latency_ms,
                classify=lambda: _mutating_for_call(
                    db,
                    skill,
                    mcp_server_id,
                    mcp_tool,
                    user_id,
                    personal=skill is not None and skill.owner_user_id is not None,
                ),
            )
        except TurnPausedError as asked:
            if asked.confirm is not None and _is_nested_run(calls):
                # A consulted persona's run: keep what it finished, so the
                # resumed attempt replays it instead of dispatching it again.
                asked.confirm = replace(
                    asked.confirm,
                    consult=ConsultResume(
                        tool_call_id="",
                        position=0,
                        persona_key="",
                        question="",
                        persona_id=persona.id,
                        nested_calls=tuple(
                            rc for rc in map(_resumed_call_of, calls) if rc is not None
                        ),
                    ),
                )
            raise
        if refusal is not None:
            return refusal

        # The access check allowed the call (and the repeat guard did
        # not replay it) - the compact bubble may now say which server it uses.
        # The server's display name only: no tool, no arguments.
        await emit_progress(ProgressKind.USING_TOOL, server_name=server_name)

        mcp_server, auth_headers = await self._resolve_server_for_dispatch(
            mcp_server_id,
            mcp_tool,
            user_id=user_id,
            audit_event_id=audit_event_id,
            db=db,
            skill=skill,
            persona=persona,
            server_name=server_name,
            seq_ref=seq_ref,
            position=position,
            arguments=arguments,
            latency_ms=_latency_ms,
            failed_calls=failed_calls,
        )

        # The call is about to be sent - checkpoint it as in flight,
        # so a turn that dies or is stopped during it never sends it again.
        await _checkpoint_turn(
            calls,
            SubagentToolCall(
                skill_name=skill.name if skill is not None else None,
                mcp_server_name=mcp_server.display_name,
                mcp_server_id=mcp_server.id,
                mcp_tool=mcp_tool,
                arguments=arguments,
                tool_result=None,
                builtin=mcp_server.kind == McpServerKind.BUILTIN,
                tool_name=tool_name or mcp_tool,
                tool_call_id=tool_call_id,
                repeat_digest=repeat_key[2] if repeat_key is not None else None,
                arguments_redacted=arguments != raw_arguments,
            ),
        )
        try:
            result, dispatch_via = await self._dispatch_tool_call(
                skill,
                arguments,
                mcp_server=mcp_server,
                mcp_server_id=mcp_server_id,
                mcp_tool=mcp_tool,
                user_id=user_id,
                db=db,
                auth_headers=auth_headers,
                attachment_refs=attachment_refs,
                audit_event_id=audit_event_id,
                persona=persona,
                seq_ref=seq_ref,
                position=position,
                failed_calls=failed_calls,
                tool_error_policy=tool_error_policy,
                latency_ms=_latency_ms,
                hard_limit=budget.hard,
                budget=budget,
                raw_arguments=raw_arguments,
            )
        except TurnPausedError as paused:
            # Nothing was sent (no desktop is connected).
            _clear_in_flight(calls)
            if _is_nested_run(calls):
                raise McpCallError(paused.fallback_message or str(paused)) from None
            paused.calls_made = position
            if paused.choice is not None:
                # The `ask_user` question stays with the model's own
                # call, which the resumed attempt completes with the answer.
                paused.choice = replace(
                    paused.choice,
                    tool_call_id=tool_call_id or "",
                    tool_name=tool_name or mcp_tool,
                    mcp_server_id=mcp_server.id,
                    mcp_server_name=mcp_server.display_name,
                    mcp_tool=mcp_tool,
                    skill_name=skill.name if skill is not None else None,
                    position=position,
                    arguments=arguments,
                    repeat_digest=repeat_key[2] if repeat_key is not None else None,
                )
            raise
        except Exception:
            _clear_in_flight(calls)
            await emit_progress(ProgressKind.READING_RESULTS)
            raise
        await emit_progress(ProgressKind.READING_RESULTS)
        # A dispatched call that succeeded ends the failure streak.
        budget.record_success()

        recorded_result = self._recorded_result(mcp_server, mcp_tool, result)
        trace_payload: dict[str, Any] = {"result": recorded_result}
        outcome: CapOutcome | None = None
        if capture is not None:
            # A redacted record (a built-in tool's `audit_result`) marks the
            # stored result so `read_more` records its pages by size only.
            outcome = capture.apply(result, redacted=recorded_result is not result)
            if outcome.cut is not None:
                trace_payload["model_cut"] = outcome.cut.payload()
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_RESULT,
            "subagent",
            trace_payload,
        )
        seq_ref[0] += 1

        write_audit_tool_call_step(
            audit_event_id,
            position,
            skill.name if skill is not None else None,
            persona.name,
            mcp_server.display_name,
            mcp_tool,
            AuditStepStatus.SUCCESS,
            _summarize(recorded_result),
            _latency_ms(),
            arguments=arguments,
            dispatch_via=dispatch_via,
            mcp_server_id=mcp_server.id,
            environment_session_id=_environment_session_of(mcp_server),
        )

        calls.append(
            SubagentToolCall(
                skill_name=skill.name if skill is not None else None,
                mcp_server_name=mcp_server.display_name,
                mcp_server_id=mcp_server.id,
                mcp_tool=mcp_tool,
                arguments=arguments,
                tool_result=result,
                dispatch_via=dispatch_via,
                model_result=outcome.value if outcome is not None and outcome.cut else None,
                cut=outcome.cut if outcome is not None else None,
                builtin=mcp_server.kind == McpServerKind.BUILTIN,
                tool_name=tool_name or mcp_tool,
                tool_call_id=tool_call_id,
                repeat_digest=repeat_key[2] if repeat_key is not None else None,
                arguments_redacted=arguments != raw_arguments,
            )
        )
        # A result flagged ``isError`` (the local
        # relay returns one without raising) is not a successful call — a
        # repeat of it is the model retrying, never replayed or refused.
        if (
            repeat_record is not None
            and repeat_key is not None
            and not (isinstance(result, dict) and result.get("isError"))
        ):
            repeat_record[repeat_key] = _RepeatEntry(
                result=result, outcome=outcome, redacted=recorded_result is not result
            )
        # The call finished - checkpoint the gathered set.
        await _checkpoint_turn(calls, None)
        return result

    async def _settle_tool_confirm(
        self,
        resume: ResumeState,
        runners: dict[str, Callable[..., Awaitable[Any]]],
        calls: list[SubagentToolCall],
        *,
        model: Any,
        position_ref: list[int],
    ) -> ResumeState:
        """Act on the answered tool card of *resume* and return the
        state with the call finished (``resume.calls`` gains it, ``settle`` is
        cleared).

        - Declined / expired, the call being this run's own: it is finished with
          the "the user declined" result (nothing is dispatched).
        - Approved: the call runs through this run's tool wrapper (``runners``) -
          every check of the chokepoint runs again, the approval being remembered
          in ``TurnGathered.approved`` so it does not ask a second time - and its
          result is what the model replays. A tool that is no longer offered, or
          whose retriable error the policy would feed back, becomes an error
          result the model reads.
        - The call sits in a consulted persona's run (``confirm.consult``): the
          consult runs again with the nested run's finished calls replayed and the
          card's answer applied to its pending call.
        """
        settle = resume.settle
        assert settle is not None
        confirm, outcome = settle.confirm, settle.outcome
        if confirm.consult is None and outcome not in TOOL_CONFIRM_APPROVING:
            finished = declined_call(confirm, outcome)
            calls.append(_call_of_resumed(finished))
            return replace(resume, calls=(*resume.calls, finished), settle=None)
        if confirm.consult is not None:
            consult = confirm.consult
            runner = runners.get(CONSULT_PERSONA_TOOL_NAME)
            run_args: tuple = (
                consult.tool_call_id,
                {"persona": consult.persona_key, "question": consult.question},
                ResumeState(
                    persona_id=consult.persona_id,
                    skill_id=None,
                    calls_made=len(consult.nested_calls),
                    calls=consult.nested_calls,
                    approvals=resume.approvals,
                    settle=ConfirmSettle(replace(confirm, consult=None), outcome),
                    resumed_from_confirm=outcome,
                ),
            )
            call_id, name = consult.tool_call_id, CONSULT_PERSONA_TOOL_NAME
        else:
            runner = runners.get(confirm.tool_name)
            run_args = (confirm.tool_call_id, confirm.raw_arguments)
            call_id, name = confirm.tool_call_id, confirm.tool_name
        before = len(calls)
        problem: str | None = None
        if runner is None:
            problem = "This tool is no longer available, so it was not run."
        else:
            try:
                await runner(model, *run_args)
            except ModelRetry as exc:
                problem = str(exc)
        if len(calls) > before:
            finished = _resumed_call_of(calls[-1])
            if finished is not None:
                return replace(resume, calls=(*resume.calls, finished), settle=None)
        text = problem or "The tool did not return a result."
        finished = ResumedCall(
            tool_name=name,
            tool_call_id=call_id or f"tool_confirm_{confirm.position}",
            mcp_server_id=None if confirm.consult is not None else confirm.mcp_server_id,
            mcp_server_name=confirm.mcp_server_name,
            skill_name=confirm.skill_name,
            mcp_tool=name if confirm.consult is not None else confirm.mcp_tool,
            arguments=confirm.arguments,
            result=unresolved_call_result(text),
            builtin=confirm.builtin,
        )
        calls.append(_call_of_resumed(finished))
        return replace(resume, calls=(*resume.calls, finished), settle=None)

    async def _enforce_tool_budget(
        self,
        budget: ToolCallBudget,
        position: int,
        *,
        db: AsyncSession,
        audit_event_id: UUID,
        seq_ref: list[int],
        skill_name: str | None,
        persona_name: str,
        server_name: str,
        mcp_tool: str,
        arguments: dict[str, Any] | None,
        latency_ms: Callable[[], int],
        mcp_server_id: UUID | None = None,
        pausable: bool = True,
    ) -> None:
        """The answer's tool-call budget — the FIRST phase of the
        chokepoint, run for every tool call (``_execute_skill_call``) and
        every consult (``_execute_consult_call``) before anything else.

        ``position`` is the shared per-answer attempt counter, captured by
        the caller before this runs: the number of calls (successes,
        failures, denials and consults alike) already attempted across the
        persona's run AND any nested consult run — so it bounds the
        cross-run total, which pydantic-ai's per-Agent ``tool_calls_limit``
        cannot see.

        1. **Refused** — the answer was already stopped at the soft-limit
           pause (``budget.stopped``: a nested run's Stop ends the outer
           loop too), or this call would exceed the hard limit
           (``position >= budget.hard``).
        2. **The soft-limit pause** — when this call is the first beyond
           the soft limit and the question has not been asked this answer
           (``budget.should_ask``), the question is put to the employee
           (``budget.ask_employee``). A chat turn's ``ask`` raises
           ``TurnPausedError``: the turn PAUSES, holding no task, and is
           resumed later as a new attempt with the employee's answer
           (Continue seeds the resumed budget as already asked,
           so the call runs and the rest go on to the hard limit without
           asking again; Stop here answers from what was gathered, without
           tools). A callback that returns (a direct call, a test) gets its
           answer here - Continue, Stop here, or ``None`` (could not be
           delivered, counted as Stop) - and the outcome is a
           ``tool_limit_paused`` trace row; Stop refuses the call.

        Pausing INSIDE the tool function, before the call executes, is what
        lets the pause sit within pydantic-ai's own loop with no engine
        hook: the model has already asked for the call, nothing has been
        dispatched, and a refusal raises ``UsageLimitExceeded`` — the SAME
        exception pydantic-ai's engine raises at its own ``tool_calls_limit``.
        It is not ``ModelRetry``, so it propagates straight out of
        ``agent.run()`` and is caught by whichever ``run()`` is executing —
        the persona's or a nested consult — as ``stopped_early``; the
        Supervisor then summarises from what was gathered (``stopped_by``
        says whether the limit, the employee or a timeout stopped it).
        Without an ``ask`` (an automation step, a direct call) the soft
        limit is never checked: only the hard limit applies.

        A refused call writes one ``audit_tool_call_steps`` ERROR row at its
        position, like every other refusal at the chokepoint.

        **No transaction is held during the pause**: the
        run's session has read by now (access, the tool view, the dispatch
        checks), so its connection sits inside an open transaction — waiting
        like that would pin a pooled connection "idle in transaction" per
        paused turn. The transaction is committed first — a commit, not a rollback, so
        anything the turn has pending is kept (the session is
        ``expire_on_commit=False``, so no loaded row is expired either) —
        and the next query starts a fresh one.
        """

        def _refuse(reason: str) -> UsageLimitExceeded:
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill_name,
                persona_name,
                server_name,
                mcp_tool,
                AuditStepStatus.ERROR,
                reason,
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            return UsageLimitExceeded(reason)

        if budget.stopped is not None:
            raise _refuse(_STOPPED_AT_PAUSE_REASON[budget.stopped])
        if budget.hard is not None and position >= budget.hard:
            raise _refuse(f"Turn-wide tool-call budget ({budget.hard}) exhausted")
        if not budget.should_ask(position):
            return
        if not pausable:
            # A consulted persona's nested run: the turn
            # cannot pause inside it. Not asked here - the outer run asks at
            # its next call.
            return

        if db.in_transaction():
            await db.commit()
        outcome: PauseOutcome = await budget.ask_employee(position)
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_LIMIT_PAUSED,
            "subagent",
            {
                "calls_made": position,
                "soft_limit": budget.limits.soft,
                "hard_limit": budget.hard,
                "outcome": outcome,
            },
        )
        seq_ref[0] += 1
        if outcome != "continue":
            raise _refuse(_STOPPED_AT_PAUSE_REASON[outcome])

    async def _check_repeat_call(
        self,
        entry: _RepeatEntry,
        skill: Skill | None,
        arguments: dict[str, Any],
        *,
        mcp_server_id: UUID,
        mcp_tool: str,
        tool_name: str,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        persona: Persona,
        server_name: str,
        seq_ref: list[int],
        position: int,
        latency_ms: Callable[[], int],
        capture: _CallCapture | None = None,
    ) -> str:
        """The repeat-call guard, for a call identical to an
        earlier successful call of this run (*entry*). Nothing is
        dispatched: no ``identity_proxied``/``tool_called``/``tool_result``
        trace, no MCP round trip.

          - the ``REPEAT_CALL_ENDS_LOOP_AT``-th identical call raises
            ``RepeatCallLoopEnded`` — ``run()`` ends the loop with a
            tools-free answer from the results gathered;
          - otherwise, a write tool (``_mutating_for_call`` explicitly
            ``True``) is refused, never replayed: the model is told it
            already ran and was not repeated;
          - any other tool — read-only, or unclassified (``None``) — is
            replayed: the model gets the earlier result back with a note.
            The "unclassified is a write" fail-safe of the tool-error policy
            and the autonomy ceiling guards a DISPATCH; neither branch here
            dispatches anything, so it would only withhold the earlier
            result and tell the model something false (decision).

        Each writes one ``tool_call_deduplicated`` trace row ``{persona_name,
        mcp_server, mcp_tool, repeat, mutating, action}`` and the call's one
        ``audit_tool_call_steps`` row, status ``error`` (nothing was
        dispatched — ``AuditStepStatus`` has no value for a repeat; the
        summary and the trace row's ``action`` say which). A replay or a
        refusal returns normally, so pydantic-ai counts it toward
        ``tool_calls_limit`` like any call (a ``ModelRetry`` would not), and
        it took a ``position`` from the shared counter, so the shared
        budget check counts it too.
        """
        entry.count += 1
        repeat = entry.count
        mutating = (
            await _mutating_for_call(
                db,
                skill,
                mcp_server_id,
                mcp_tool,
                user_id,
                personal=skill is not None and skill.owner_user_id is not None,
            )
            is True
        )
        if repeat >= REPEAT_CALL_ENDS_LOOP_AT:
            action = "ended_loop"
            summary = (
                f"Not dispatched: identical call #{repeat} this turn — the loop ended "
                "and the answer was written from the results already gathered"
            )
        elif mutating:
            action = "refused"
            summary = (
                f"Not dispatched: identical call #{repeat} to a write tool this turn — "
                "refused, the write was not repeated"
            )
        else:
            action = "replayed"
            summary = (
                f"Not dispatched: identical call #{repeat} this turn — the earlier "
                "result was replayed"
            )
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_CALL_DEDUPLICATED,
            "subagent",
            {
                "persona_name": persona.name,
                "mcp_server": server_name,
                "mcp_tool": mcp_tool,
                "repeat": repeat,
                "mutating": mutating,
                "action": action,
            },
        )
        seq_ref[0] += 1
        write_audit_tool_call_step(
            audit_event_id,
            position,
            skill.name if skill is not None else None,
            persona.name,
            server_name,
            mcp_tool,
            AuditStepStatus.ERROR,
            summary,
            latency_ms(),
            arguments=arguments,
            mcp_server_id=mcp_server_id,
        )
        if action == "ended_loop":
            raise RepeatCallLoopEnded(
                f"Identical call #{repeat} to {mcp_tool!r} on {server_name!r} this turn"
            )
        if action == "refused":
            return _REPEAT_WRITE_REFUSED_NOTE.format(tool=tool_name)
        # Replay what the model was sent the first time (the same
        # cut under the same call id), not the full result — a fresh cut would
        # store the unredacted text under a new id with the redacted bit lost.
        if entry.outcome is not None and entry.outcome.cut is not None:
            shown = str(tool_result_for_prompt(entry.outcome.value))
        else:
            shown = tool_result_for_prompt(entry.result)
        replay = f"{_REPEAT_REPLAY_NOTE.format(tool=tool_name)}\n\n{shown}"
        if capture is not None:
            capture.outcome = CapOutcome(
                replay, entry.outcome.cut if entry.outcome is not None else None
            )
            # Registered like any result, with the original's redacted bit (and
            # the original's cut id when it was cut).
            capture.redacted = entry.redacted
        return replay

    async def _check_dispatch_guards(
        self,
        skill: Skill,
        arguments: dict[str, Any],
        *,
        mcp_server_id: UUID,
        mcp_tool: str,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        persona: Persona,
        server_name: str,
        seq_ref: list[int],
        position: int,
        latency_ms: Callable[[], int],
    ) -> None:
        """The guard sequence: RBAC -> autonomy ceiling -> declared-tool-set ->
        personal-skill capability-neutrality re-check.

        This is the ordering invariant the whole
        chokepoint exists to enforce, isolated into one short method so it
        is verifiable at a glance — RBAC is checked BEFORE the ceiling,
        which is checked BEFORE the declared-set gate, and each denial
        returns (raises) immediately rather than falling through to the
        next check. Every check re-reads its own state fresh on THIS call
        (never a turn-start snapshot, never cached across calls) — see the
        module docstring's "load-bearing" framing.

        Each denial writes its own trace event + exactly one
        ``audit_tool_call_steps`` row (status-tagged for that denial kind),
        then raises a RAW exception — RBACDeniedError / AutonomyCeilingError
        / UndeclaredToolError — never a string, never ``ModelRetry``: a
        denial must never become text the model can read and route around
        (skill-name probing). Returns ``None`` on success (all three gates
        passed); the caller continues to server resolution + dispatch.

        ``skill_selected`` is emitted ONLY after the RBAC check
        grants access — never unconditionally up front. It used to fire
        before ``check_skill_access`` ran at all, so a denied call still put
        the skill's name on the wire one trace row above the (client-side
        redacted) ``rbac_denied`` row: ``TracePanel`` redacts ``rbac_denied``
        but rendered ``skill_selected`` verbatim, so the employee saw the
        name of the skill they were just denied. The RBAC gate below now
        runs BEFORE any event naming the skill is written; on denial the
        only trace event emitted for this call is ``rbac_denied`` (which
        itself carries no name the renderer will show — see its payload
        below). ``audit_tool_call_steps`` is unaffected: its RBAC_DENIED row
        (for admins, not streamed to the employee) still records
        ``skill.name`` exactly as before.

        the ``RBACDeniedError`` raised below now also carries
        ``persona_name``/``skill_name`` as exception attributes (NOT trace or
        WS-frame payload) so ``chat.py``'s turn-boundary handler can
        populate ``audit_tool_calls.skill_group``/``skill_name`` on the
        turn-level audit row — that row's ``sup_result`` is still ``None``
        on a denial, since the exception propagates before one exists.
        This is a server-side-only channel; it does not change what is
        streamed to the employee.

        The shared tool-call budget is
        checked BEFORE this method, by ``_execute_skill_call``'s
        ``_enforce_tool_budget`` — the one budget check every call and
        consult passes through.
        """
        # --- THE gate — every call, no exceptions ---------------------------------
        # Runs BEFORE skill_selected is emitted — see the docstring above.
        # Tool-level: the persona predicate AND the
        # user's security profile, for THIS (server, tool) — a skill whose
        # other tools the profile allows still cannot reach this one.
        decision = await check_access(user_id, skill.id, db, tools=[(mcp_server_id, mcp_tool)])
        if decision.denied_by == "profile":
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.RBAC_DENIED,
                "subagent",
                # Same redaction rule as the persona denial below: the
                # persona's name, never the skill's or the tool's;
                # `reason` lets the trace panel say "your security profile".
                {"persona_name": persona.name, "reason": "security_profile"},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill.name,
                persona.name,
                server_name,
                mcp_tool,
                AuditStepStatus.RBAC_DENIED,
                f"Security profile {decision.profile_name!r} does not allow this tool",
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            raise ProfileDeniedError(
                f"Security profile {decision.profile_name!r} denies tool {mcp_tool!r} "
                f"of skill {skill.name!r}",
                profile_name=decision.profile_name,
                persona_name=persona.name,
                skill_name=skill.name,
            )
        if not decision:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.RBAC_DENIED,
                "subagent",
                # persona_name included so the redacted TracePanel row reads
                # "Not authorised to use <persona> for this action" —
                # skill_name stays out of this payload entirely; the persona
                # name is the one thing the redaction rule permits showing.
                {"persona_name": persona.name},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill.name,
                persona.name,
                server_name,
                mcp_tool,
                AuditStepStatus.RBAC_DENIED,
                "None of your personas offers this skill",
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            raise RBACDeniedError(
                f"No connected persona offers skill {skill.name!r}",
                persona_name=persona.name,
                skill_name=skill.name,
            )

        # --- emit skill_selected (the model chose to call this tool) -------------
        # Only reached once RBAC has granted access to *this* skill — the
        # employee is entitled to see the name of a skill they're allowed to
        # use.
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.SKILL_SELECTED,
            "subagent",
            {"skill_name": skill.name},
        )
        seq_ref[0] += 1

        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.RBAC_CHECK,
            "subagent",
            {"skill_name": skill.name, "granted": True},
        )
        seq_ref[0] += 1

        # --- autonomy-ceiling gate — every call (automation runs only) -----------
        # Reads the per-turn contextvar set by the runner before calling
        # Supervisor.run.  For normal interactive turns the contextvar is None
        # and this block is a no-op (zero overhead) — in particular, this is
        # what skips the ``_mutating_for_call`` resolution below on every
        # normal chat turn.
        #
        # Fail-safe: ``mutating is not False`` blocks the dispatch — i.e. both
        # True (explicitly mutating) and None (unclassified) are denied under a
        # read_only ceiling.  Only a tool explicitly classified as read-only
        # (mutating=False) is permitted.
        #
        # ``mutating`` is resolved PER (mcp_server_id, mcp_tool)
        # via ``_mutating_for_call`` — see its docstring for when that reads
        # the declared row's own override vs. computes live via
        # ``infer_mutating``.
        ceiling = automation_ceiling_ctx.get()
        if ceiling == "read_only":
            mutating = await _mutating_for_call(
                db,
                skill,
                mcp_server_id,
                mcp_tool,
                user_id,
                personal=skill is not None and skill.owner_user_id is not None,
            )
            if mutating is not False:
                write_trace_event(
                    audit_event_id,
                    seq_ref[0],
                    TraceEventType.AUTONOMY_DENIED,
                    "subagent",
                    {
                        "skill_name": skill.name,
                        "mcp_tool": mcp_tool,
                        "ceiling": ceiling,
                        "mutating": mutating,
                    },
                )
                seq_ref[0] += 1
                write_audit_tool_call_step(
                    audit_event_id,
                    position,
                    skill.name,
                    persona.name,
                    server_name,
                    mcp_tool,
                    AuditStepStatus.AUTONOMY_DENIED,
                    f"Blocked by the {ceiling!r} autonomy ceiling (mutating={mutating!r})",
                    latency_ms(),
                    arguments=arguments,
                    mcp_server_id=mcp_server_id,
                )
                raise AutonomyCeilingError(
                    f"Tool {mcp_tool!r} on skill {skill.name!r} is not permitted under the "
                    f"{ceiling!r} autonomy ceiling (mutating={mutating!r}). "
                    "Only tools explicitly classified as read-only (mutating=false) may be "
                    "dispatched by this automation."
                )

        # --- declared-tool-set gate — every call ------------
        # Re-verifies, freshly from the DB, that this closure's
        # (mcp_server_id, mcp_tool) is still in skill's declared set — same
        # rationale as re-checking RBAC on every call rather than trusting the
        # snapshot taken when the turn's Tool objects were built.
        # `skill_tools` is the ONLY source — a skill with zero declared rows
        # denies every dispatch (there is no legacy fallback any more).
        declared_rows = await _group_subagent.declared_tools_for_skill(db, skill.id)
        is_declared = any(
            row.mcp_server_id == mcp_server_id and row.mcp_tool == mcp_tool for row in declared_rows
        )
        if not is_declared:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.UNDECLARED_TOOL_DENIED,
                "subagent",
                {
                    "skill_name": skill.name,
                    "mcp_server_id": str(mcp_server_id),
                    "mcp_tool": mcp_tool,
                },
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill.name,
                persona.name,
                server_name,
                mcp_tool,
                AuditStepStatus.UNDECLARED_TOOL_DENIED,
                f"Tool {mcp_tool!r} is not in skill {skill.name!r}'s declared tool set",
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            raise UndeclaredToolError(
                f"Tool {mcp_tool!r} on server {mcp_server_id} is not declared for skill "
                f"{skill.name!r}"
            )

        # --- personal-skill capability re-check ------
        # Create/update time required every one of a personal skill's
        # declared pairs to be attached by its home persona
        # (backend.services.personal_skills). This is the PER-CALL twin,
        # re-verified fresh on every dispatch for the same reason the
        # declared-set gate just above is: the persona may since have
        # detached the server or tool.
        # Denies with the SAME
        # UndeclaredToolError shape as the declared-set gate — distinguished
        # only by a `reason` field in the trace payload / audit message, not
        # a second exception type or a second skill's name (the personal
        # skill's own name is the caller's own; the granting skill's
        # identity is never surfaced).
        if skill.owner_user_id is not None:
            # A personal skill's declared tools are a
            # subset of its home persona's attached tools, so the per-call
            # twin asks the same question — does the home persona STILL
            # attach this tool (the current manifest, the server enabled)?
            still_granted = mcp_tool in (
                await attached_tools_for_persona(user_id, persona.id, db)
            ).get(mcp_server_id, set())
            if not still_granted:
                write_trace_event(
                    audit_event_id,
                    seq_ref[0],
                    TraceEventType.UNDECLARED_TOOL_DENIED,
                    "subagent",
                    {
                        "skill_name": skill.name,
                        "mcp_server_id": str(mcp_server_id),
                        "mcp_tool": mcp_tool,
                        "reason": "capability_revoked",
                    },
                )
                seq_ref[0] += 1
                write_audit_tool_call_step(
                    audit_event_id,
                    position,
                    skill.name,
                    persona.name,
                    server_name,
                    mcp_tool,
                    AuditStepStatus.UNDECLARED_TOOL_DENIED,
                    f"Tool {mcp_tool!r} is no longer attached to the persona it was taught on — "
                    "capability revoked",
                    latency_ms(),
                    arguments=arguments,
                    mcp_server_id=mcp_server_id,
                )
                raise UndeclaredToolError(
                    f"Tool {mcp_tool!r} on server {mcp_server_id} is no longer available "
                    f"to personal skill {skill.name!r} — the persona it was taught on may "
                    "have detached it."
                )

    async def _check_persona_tool_guards(
        self,
        arguments: dict[str, Any],
        *,
        mcp_server_id: UUID,
        mcp_tool: str,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        persona: Persona,
        server_name: str,
        seq_ref: list[int],
        position: int,
        latency_ms: Callable[[], int],
    ) -> None:
        """The guard sequence for a tool the run's PERSONA attaches:
        ``check_tool_access`` -> ``tool_selected``
        -> the autonomy ceiling (the shared budget is checked before it, by
        ``_execute_skill_call``'s ``_enforce_tool_budget``).

        ``_check_dispatch_guards``'s twin, with the same discipline: every
        check re-reads its state fresh on THIS call, a denial writes its
        trace event and exactly one ``audit_tool_call_steps`` row (``skill_name``
        NULL — no skill was involved) and raises a RAW exception, never a
        string the model could read. ``tool_selected`` is emitted only after
        the gate allowed the call. There is no declared-set gate and
        no personal-skill re-check here: ``check_tool_access`` itself
        re-reads the attachment (``persona_servers``), so a tool detached
        mid-turn is refused by the gate.
        """
        # --- THE gate — every call, no exceptions (before tool_selected)
        decision = await check_tool_access(
            user_id, persona.id, (mcp_server_id, mcp_tool), db, skill_id=self.skill_id
        )
        if decision.denied_by == "profile":
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.RBAC_DENIED,
                "subagent",
                {"persona_name": persona.name, "reason": "security_profile"},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                None,
                persona.name,
                server_name,
                mcp_tool,
                AuditStepStatus.RBAC_DENIED,
                f"Security profile {decision.profile_name!r} does not allow this tool",
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            raise ProfileDeniedError(
                f"Security profile {decision.profile_name!r} denies tool {mcp_tool!r} "
                f"attached to persona {persona.name!r}",
                profile_name=decision.profile_name,
                persona_name=persona.name,
            )
        if not decision:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.RBAC_DENIED,
                "subagent",
                {"persona_name": persona.name},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                None,
                persona.name,
                server_name,
                mcp_tool,
                AuditStepStatus.RBAC_DENIED,
                "This persona does not attach this tool for you",
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            raise PersonaToolNotAttachedError(
                f"Persona {persona.name!r} does not attach tool {mcp_tool!r} for this user",
                persona_display_name=persona.name,
            )

        # --- emit tool_selected (the model chose to call this tool) -------------
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_SELECTED,
            "subagent",
            {"persona_name": persona.name, "mcp_server": server_name, "mcp_tool": mcp_tool},
        )
        seq_ref[0] += 1

        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.RBAC_CHECK,
            "subagent",
            {"persona_name": persona.name, "mcp_tool": mcp_tool, "granted": True},
        )
        seq_ref[0] += 1

        # --- autonomy-ceiling gate — every call (automation runs only) -----------
        ceiling = automation_ceiling_ctx.get()
        if ceiling == "read_only":
            mutating = await _mutating_for_call(
                db, None, mcp_server_id, mcp_tool, user_id, personal=False
            )
            if mutating is not False:
                write_trace_event(
                    audit_event_id,
                    seq_ref[0],
                    TraceEventType.AUTONOMY_DENIED,
                    "subagent",
                    {"mcp_tool": mcp_tool, "ceiling": ceiling, "mutating": mutating},
                )
                seq_ref[0] += 1
                write_audit_tool_call_step(
                    audit_event_id,
                    position,
                    None,
                    persona.name,
                    server_name,
                    mcp_tool,
                    AuditStepStatus.AUTONOMY_DENIED,
                    f"Blocked by the {ceiling!r} autonomy ceiling (mutating={mutating!r})",
                    latency_ms(),
                    arguments=arguments,
                    mcp_server_id=mcp_server_id,
                )
                raise AutonomyCeilingError(
                    f"Tool {mcp_tool!r} attached to persona {persona.name!r} is not permitted "
                    f"under the {ceiling!r} autonomy ceiling (mutating={mutating!r}). "
                    "Only tools explicitly classified as read-only (mutating=false) may be "
                    "dispatched by this automation."
                )

    # ---------------------------------------------------------------------------
    # consult_persona — the handoff (re-keyed
    # from personas-as-groups onto reachable skills)
    # ---------------------------------------------------------------------------

    def _build_consult_tool(
        self,
        consultable: tuple[ConsultTarget, ...],
        *,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        seq_ref: list[int],
        position_ref: list[int],
        calls: list[SubagentToolCall],
        handoff_count_ref: list[int],
        usage_out: list[dict] | None,
        budget: ToolCallBudget,
        result_cap: ToolResultCap | None = None,
        confirm_runners: dict[str, Callable[..., Awaitable[Any]]] | None = None,
    ) -> Tool:
        """Build the ``consult_persona`` pydantic-ai ``Tool``.

        Mirrors ``_build_skill_tool``'s shape: a thin closure over
        ``_execute_consult_call`` (the chokepoint orchestrator), registered
        with the SAME per-turn ``sequential=True`` discipline so this
        tool's dispatch can never race a skill tool's — both mutate the
        SAME shared ``seq_ref``/``position_ref``.

        The schema's ``persona`` enum lists the target personas' ids
        (the conversation's other live-selected personas);
        the tool description names each one with its description.
        ``Tool.from_schema``'s own validator does not enforce an ``enum``
        any more than it enforces ``required`` (see
        ``_build_required_args_validator``'s docstring) — a hallucinated
        out-of-set value is rejected by ``_build_consult_args_validator``
        via ``ModelRetry``, BEFORE ``_execute_consult_call`` ever runs (so
        it consumes no ``position`` slot and no handoff from the
        ``MAX_HANDOFFS_PER_TURN`` budget).
        """
        consultable_by_id = {str(c.persona_id): c for c in consultable}
        input_schema = {
            "type": "object",
            "properties": {
                "persona": {
                    "type": "string",
                    "enum": sorted(consultable_by_id),
                    "description": "The id of the persona to consult.",
                },
                "question": {
                    "type": "string",
                    "description": "The question to ask, in your own words.",
                },
            },
            "required": ["persona", "question"],
        }
        listing = "\n".join(
            f"- {pid} ({c.persona_name}): {c.description}"
            for pid, c in sorted(consultable_by_id.items())
        )

        async def _invoke(
            model_obj: Any,
            call_id: str | None,
            kwargs: dict[str, Any],
            nested_resume: ResumeState | None = None,
        ) -> Any:
            # A consulted persona's answer is capped like any
            # tool result, at the limit of the model making this call.
            capture = (
                _CallCapture(result_cap, tool_result_limit_of(model_obj))
                if result_cap is not None
                else None
            )
            answer = await self._execute_consult_call(
                persona=kwargs.get("persona"),
                question=kwargs.get("question") or "",
                consultable_by_id=consultable_by_id,
                user_id=user_id,
                audit_event_id=audit_event_id,
                db=db,
                seq_ref=seq_ref,
                position_ref=position_ref,
                calls=calls,
                handoff_count_ref=handoff_count_ref,
                usage_out=usage_out,
                budget=budget,
                capture=capture,
                tool_call_id=call_id,
                nested_resume=nested_resume,
            )
            if capture is None:
                return answer
            outcome = capture.outcome or capture.apply(answer)
            capture.note_sent(call_id, CONSULT_PERSONA_TOOL_NAME, outcome)
            return outcome.value

        async def _call_inner(ctx: RunContext[Any], **kwargs: Any) -> Any:
            return await _invoke(ctx.model, ctx.tool_call_id, kwargs)

        if confirm_runners is not None:
            confirm_runners[CONSULT_PERSONA_TOOL_NAME] = _invoke

        # The connection goes back to the pool before
        # the model's next request.
        _call = _release_connection_after(_call_inner)

        tool = Tool.from_schema(
            function=_call,
            takes_ctx=True,
            name=CONSULT_PERSONA_TOOL_NAME,
            description=(
                "Ask another persona of this conversation a question when their "
                "expertise is needed; you answer the user yourself, in your own "
                f"words.\n{listing}"
            ),
            json_schema=input_schema,
            sequential=True,
            args_validator=self._build_consult_args_validator(consultable_by_id),
        )
        tool.max_retries = _tool_max_retries(budget)
        return tool

    @staticmethod
    def _build_consult_args_validator(consultable_by_id: dict[str, ConsultTarget]) -> Any:
        """``args_validator`` for ``consult_persona``: required args + enum membership.

        ``Tool.from_schema``'s own validator is ``core_schema.any_schema()``
        (see ``_build_required_args_validator``'s docstring) — it enforces
        neither the schema's ``required`` list nor its ``enum`` constraint.
        A model could hallucinate a persona outside the offered set (or omit
        ``question`` entirely); this rejects both with a single
        self-correcting ``ModelRetry`` before ``_execute_consult_call`` ever
        runs, so an invalid attempt never consumes a ``position`` slot or a
        handoff from ``MAX_HANDOFFS_PER_TURN``'s budget.
        """
        required = _build_required_args_validator(
            CONSULT_PERSONA_TOOL_NAME, {"required": ["persona", "question"]}
        )

        def _validate(ctx: Any, **kwargs: Any) -> None:
            if required is not None:
                required(ctx, **kwargs)
            persona = kwargs.get("persona")
            if persona not in consultable_by_id:
                raise ModelRetry(
                    f"{persona!r} is not a persona you can consult. Choose one of: "
                    f"{sorted(consultable_by_id)}"
                )

        return _validate

    @staticmethod
    def _consult_payload(target: ConsultTarget, status: str, tool_calls: int) -> dict[str, Any]:
        """The ``persona_consulted`` trace payload — the persona's id and
        name only: the ``consult`` WS frame carrying it is streamed
        regardless of detailed-view mode (``backend/api/chat.py::
        _send_trace_frame``), and the redaction rule permits a
        persona name there. ``target_skill_id`` is always ``None`` since the persona rework
        (a consult reaches a persona, never one of its skills)."""
        return {
            "target_persona_id": str(target.persona_id),
            "target_persona_name": target.persona_name,
            "target_skill_id": None,
            "status": status,
            "tool_calls": tool_calls,
        }

    async def _check_consult_guards(
        self,
        target: ConsultTarget,
        *,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        seq_ref: list[int],
        position: int,
        handoff_count_ref: list[int],
        latency_ms: Callable[[], int],
    ) -> None:
        """Guards for a ``consult_persona`` dispatch: handoff budget, then access (I1/I2/I4).

        Mirrors ``_check_dispatch_guards``'s shape and ordering discipline —
        every check re-reads its own state fresh on THIS call, a denial
        raises immediately, and each denial writes both a trace event and
        one ``audit_tool_call_steps`` row first.

        I4 (``MAX_HANDOFFS_PER_TURN``) is checked FIRST: a turn that has
        already used its one handoff is refused regardless of whether THIS
        target would itself have been reachable. Refusal here is a
        ``ModelRetry`` (self-correcting, NOT turn-ending) — unlike access,
        there is nothing privilege-sensitive about "you already handed off
        once this turn".

        I1/I2 (never escalates privilege; enforcement is infrastructure,
        never a prompt): the target persona must still be connected to the
        INVOKING user and usable by them, read fresh
        (the persona half of ``check_tool_access``; the nested run then
        checks every one of its own calls the same way). A denial raises the
        SAME raw ``RBACDeniedError`` a per-call denial does — never
        ``ModelRetry`` — so ``backend/api/chat.py``'s turn boundary ends the
        turn as ``rbac_denied``.
        """
        if handoff_count_ref[0] >= MAX_HANDOFFS_PER_TURN:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.PERSONA_CONSULTED,
                "subagent",
                self._consult_payload(target, "limit", 0),
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                CONSULT_PERSONA_TOOL_NAME,
                target.persona_name,
                target.persona_name,
                CONSULT_PERSONA_TOOL_NAME,
                AuditStepStatus.ERROR,
                f"Maximum of {MAX_HANDOFFS_PER_TURN} persona consultation(s) per turn reached",
                latency_ms(),
            )
            raise ModelRetry(
                "You have already consulted another persona this turn — answer with what "
                "you have rather than consulting again."
            )
        handoff_count_ref[0] += 1

        connected = {p.id for p in await get_connected_personas(user_id, db)}
        if target.persona_id not in connected:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.RBAC_DENIED,
                "subagent",
                {"persona_name": target.persona_name},
            )
            seq_ref[0] += 1
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.PERSONA_CONSULTED,
                "subagent",
                self._consult_payload(target, "rbac_denied", 0),
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                CONSULT_PERSONA_TOOL_NAME,
                target.persona_name,
                target.persona_name,
                CONSULT_PERSONA_TOOL_NAME,
                AuditStepStatus.RBAC_DENIED,
                "You can no longer use this persona",
                latency_ms(),
            )
            raise RBACDeniedError(
                f"Persona {target.persona_name!r} is no longer usable by this user",
                persona_name=target.persona_name,
            )

    async def _execute_consult_call(
        self,
        *,
        persona: str,
        question: str,
        consultable_by_id: dict[str, ConsultTarget],
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        seq_ref: list[int],
        position_ref: list[int],
        calls: list[SubagentToolCall],
        handoff_count_ref: list[int],
        usage_out: list[dict] | None,
        budget: ToolCallBudget,
        capture: _CallCapture | None = None,
        tool_call_id: str | None = None,
        nested_resume: ResumeState | None = None,
    ) -> str:
        """Execute one ``consult_persona`` attempt — the handoff chokepoint.

        Mirrors ``_execute_skill_call``'s orchestration shape (guard ->
        nested work -> final trace/audit/``calls`` write), typed on a TARGET
        PERSONA. ``persona`` is guaranteed to be a
        valid key of ``consultable_by_id`` by ``_build_consult_args_validator``.

        Position accounting (I4 — "consultations consume the existing
        tool-call budget"): consumes ONE shared ``position_ref`` slot for ITS
        OWN attempt/audit-step numbering, checked first by
        ``_enforce_tool_budget`` like any call (so a consult can be the call
        that meets the soft-limit pause); the nested run's own
        tool dispatches share that SAME ``position_ref`` object (passed down
        as ``shared_position_ref``) and the SAME ``budget`` (one per answer:
        one soft-limit question, one hard limit), and are bounded by them
        exactly like the primary run's own calls.

        I5 (memory boundary): the nested run receives ``question`` as its
        entire ``message`` and ``message_history=None`` — never the primary
        run's conversation history.

        I6 (consultation, not transfer): the nested run is
        ``PersonaSubagent(target, None)`` — the target persona with its own
        attached tools — and its own final text is this tool's plain string
        result; the OUTER model relays it in ITS OWN voice. Only a nested
        run stopped early after some calls (no final text) is summarised,
        by ``synthesise_tool_calls`` on the TARGET persona's model, with
        the turn's text streaming suspended — a consult's text is a tool
        result, never streamed to the employee.
        """
        # Deferred import — avoids a module-load-time cycle (supervisor.py
        # imports PersonaSubagent from this module).
        from backend.agents.supervisor import synthesise_tool_calls

        # `_build_consult_args_validator` already
        # rejects an out-of-enum value via `ModelRetry` BEFORE this method
        # ever runs — the `.get()` here is defence in depth, checked BEFORE
        # any `position`/trace/step accounting below, so a bypassed
        # validator still consumes NOTHING.
        target = consultable_by_id.get(persona)
        if target is None:
            raise ModelRetry(
                f"{persona!r} is not a persona you can consult. Choose one of: "
                f"{sorted(consultable_by_id)}"
            )

        position = position_ref[0]
        position_ref[0] += 1
        call_start = time.monotonic()

        def _latency_ms() -> int:
            return int((time.monotonic() - call_start) * 1000)

        await self._enforce_tool_budget(
            budget,
            position,
            db=db,
            audit_event_id=audit_event_id,
            seq_ref=seq_ref,
            skill_name=CONSULT_PERSONA_TOOL_NAME,
            persona_name=target.persona_name,
            server_name=target.persona_name,
            mcp_tool=CONSULT_PERSONA_TOOL_NAME,
            arguments={"persona": persona, "question": question},
            latency_ms=_latency_ms,
        )

        # Noise: `started` is emitted only once the
        # guards below have actually PASSED.
        await self._check_consult_guards(
            target,
            user_id=user_id,
            audit_event_id=audit_event_id,
            db=db,
            seq_ref=seq_ref,
            position=position,
            handoff_count_ref=handoff_count_ref,
            latency_ms=_latency_ms,
        )

        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.PERSONA_CONSULTED,
            "subagent",
            self._consult_payload(target, "started", 0),
        )
        seq_ref[0] += 1
        # The persona's name, as the `consult` frame sends it.
        await emit_progress(ProgressKind.CONSULTING, persona_name=target.persona_name)

        step_arguments = {"persona": persona, "question": question}
        try:
            nested_subagent = PersonaSubagent(target.persona_id, None, self.detail_level)
            # The consulted persona's text is a tool result the consulting
            # persona relays in its own words (I6) — never streamed to the
            # employee, so the turn's chunk callback is
            # suspended for the whole nested run.
            # The handoff is in flight until its answer is in.
            await _checkpoint_turn(
                calls,
                SubagentToolCall(
                    skill_name=CONSULT_PERSONA_TOOL_NAME,
                    mcp_server_name=target.persona_name,
                    mcp_tool=CONSULT_PERSONA_TOOL_NAME,
                    arguments=step_arguments,
                    tool_result=None,
                    tool_name=CONSULT_PERSONA_TOOL_NAME,
                    tool_call_id=tool_call_id,
                ),
            )
            nested_chunk_token = _text_chunk_cb.set(None)
            nested_ctx_token = consult_nested_ctx.set(True)
            prefix_token = consult_cut_prefix_ctx.set(f"k{position}.")
            try:
                # A nested answer cut off by its model's output
                # limit is noted for the outer model below, never mistaken
                # for the outer answer's own cut-off.
                with watch_cut_off() as nested_cut_off:
                    nested_result = await nested_subagent.run(
                        user_id=user_id,
                        audit_event_id=audit_event_id,
                        sequence=seq_ref[0],
                        message=question,
                        db=db,
                        message_history=None,
                        usage_out=usage_out,
                        consultable=(),
                        shared_seq_ref=seq_ref,
                        shared_position_ref=position_ref,
                        budget=budget,
                        resume=nested_resume,
                    )
            finally:
                consult_cut_prefix_ctx.reset(prefix_token)
                consult_nested_ctx.reset(nested_ctx_token)
                _text_chunk_cb.reset(nested_chunk_token)
            seq_ref[0] = nested_result.next_sequence

            if nested_result.policy_refusal is not None:
                answer_text = nested_result.policy_refusal
                tool_calls_made = 0
            elif nested_result.direct_answer is not None:
                answer_text = nested_result.direct_answer
                tool_calls_made = 0
            elif nested_result.final_text is not None:
                answer_text = nested_result.final_text
                tool_calls_made = len(nested_result.calls)
            elif not nested_result.calls:
                # Cap exhausted (or every attempt failed) before the nested
                # run ever produced anything.
                answer_text = (
                    f"I wasn't able to get an answer from {target.persona_name} within this "
                    "turn's available budget."
                )
                tool_calls_made = 0
            else:
                # Stopped early after some calls: no final text exists —
                # summarise what was done on the target persona's own model,
                # never streamed (a tool result).
                target_persona = await _group_subagent.get_persona(db, target.persona_id)
                assert target_persona is not None  # the nested run just loaded it
                # The target persona's model and backups — the summary falls
                # back like every other call of that persona.
                target_models = await resolve_persona_skill_models(db, target_persona, None)
                synth_seq_ref = [seq_ref[0]]
                chunk_token = _text_chunk_cb.set(None)
                try:
                    with watch_cut_off() as nested_cut_off:
                        answer_text = await synthesise_tool_calls(
                            target_models.model,
                            question,
                            nested_result.calls,
                            failed_calls=nested_result.failed_calls,
                            stopped_early=nested_result.stopped_early,
                            stopped_by=nested_result.stopped_by or "limit",
                            detail_level=self.detail_level,
                            message_history=[],
                            audit_event_id=audit_event_id,
                            seq=synth_seq_ref,
                            backups=target_models.backups,
                            actor="subagent",
                            usage_out=usage_out,
                        )
                finally:
                    _text_chunk_cb.reset(chunk_token)
                    # A summary that fails still
                    # wrote its rows (its `llm_step_models`, a retry) — the
                    # graceful error rows below must follow them.
                    seq_ref[0] = synth_seq_ref[0]
                tool_calls_made = len(nested_result.calls)
            if nested_cut_off.info is not None and nested_result.policy_refusal is None:
                # The consulted persona's answer is incomplete —
                # the outer model is told, so it never relays it as whole.
                answer_text = f"{answer_text}\n\n{CONSULT_CUT_OFF_NOTE}"
        except TurnPausedError as paused:
            # A tool inside the consulted persona's run asks before
            # running. The turn pauses with this consult call still open; the
            # gate attached the nested run's finished calls, this adds the outer
            # call so the resumed attempt can run the consult again.
            _clear_in_flight(calls)
            if paused.confirm is not None and paused.confirm.consult is not None:
                paused.confirm = replace(
                    paused.confirm,
                    consult=replace(
                        paused.confirm.consult,
                        tool_call_id=tool_call_id or "",
                        position=position,
                        persona_key=persona,
                        question=question,
                    ),
                )
            raise
        except (OAuthConsentRequired, OAuthTransientError, CredentialRequired):
            _clear_in_flight(calls)
            # Availability and the only consent
            # path, extended to `CredentialRequired`: these are
            # control-flow signals, not failures — the SAME ones
            # `_dispatch_tool_call` re-raises unchanged. Consent/credentials
            # are per USER, so a nested dispatch can need them exactly like a
            # top-level one; swallowing them into the graceful branch below
            # would make any OAuth/per-user-credential tool reachable only
            # through a consult permanently unusable (`chat.py`'s popup is
            # the only path that obtains consent). No trace/step write here —
            # the nested call's own dispatch site owns that.
            raise
        except (RBACDeniedError, AutonomyCeilingError, UndeclaredToolError):
            _clear_in_flight(calls)
            # One of the NESTED run's OWN per-call chokepoint denials (I1:
            # the SAME gates a top-level call goes through, under the
            # INVOKING USER's own access). These stay FATAL per I2 — they end
            # the OUTER turn exactly like a top-level denial would. Each
            # already carries its own sanitized trace/step row at its origin.
            # What's written HERE is deliberately GENERIC — never
            # ``str(exc)`` — because each may embed a skill or tool name.
            # Together with the clause above this is the complete
            # "never swallowed by the graceful `except Exception` below"
            # set — extend BOTH when a new re-raised signal is added upstream.
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.PERSONA_CONSULTED,
                "subagent",
                self._consult_payload(target, "error", 0),
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                CONSULT_PERSONA_TOOL_NAME,
                target.persona_name,
                target.persona_name,
                CONSULT_PERSONA_TOOL_NAME,
                AuditStepStatus.ERROR,
                "The consulted persona could not complete this request under your own access",
                _latency_ms(),
                arguments=step_arguments,
            )
            raise
        except Exception as consult_exc:
            _clear_in_flight(calls)
            # Security and availability: everything
            # NOT caught above (e.g. pydantic-ai's `UnexpectedModelBehavior`
            # once the nested run's retries are exhausted) becomes
            # `consult_persona`'s own graceful tool RESULT, so the outer turn
            # continues and can relay the failure honestly. `str(exc)` is
            # NEVER persisted to a trace payload or a step row (both
            # reader-visible); the real exception is logged server-side only.
            consult_refusal = classify_model_refusal(consult_exc)
            if consult_refusal is None:
                logger.exception(
                    "consult_persona: nested run for persona %s raised", target.persona_id
                )
            else:
                # The consulted persona's model was refused for
                # good — a one-line cause, no traceback.
                log_model_refusal(
                    logger,
                    f"consult_persona: nested run for persona {target.persona_id}",
                    consult_exc,
                    consult_refusal,
                )
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.ERROR,
                "subagent",
                {"error": CONSULT_PERSONA_GENERIC_ERROR, "tool": CONSULT_PERSONA_TOOL_NAME},
            )
            seq_ref[0] += 1
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.PERSONA_CONSULTED,
                "subagent",
                self._consult_payload(target, "error", 0),
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                CONSULT_PERSONA_TOOL_NAME,
                target.persona_name,
                target.persona_name,
                CONSULT_PERSONA_TOOL_NAME,
                AuditStepStatus.ERROR,
                CONSULT_PERSONA_GENERIC_ERROR,
                _latency_ms(),
                arguments=step_arguments,
            )
            calls.append(
                SubagentToolCall(
                    skill_name=CONSULT_PERSONA_TOOL_NAME,
                    # The consulted persona's name — feeds the parent
                    # turn-level `audit_tool_calls.mcp_server` column.
                    mcp_server_name=target.persona_name,
                    mcp_tool=CONSULT_PERSONA_TOOL_NAME,
                    arguments=step_arguments,
                    tool_result=CONSULT_PERSONA_GENERIC_ERROR,
                    tool_name=CONSULT_PERSONA_TOOL_NAME,
                    tool_call_id=tool_call_id,
                )
            )
            await _checkpoint_turn(calls, None)
            return CONSULT_PERSONA_GENERIC_ERROR

        final_status = (
            "limit" if (tool_calls_made == 0 and nested_result.stopped_early) else "success"
        )
        consulted_payload = self._consult_payload(target, final_status, tool_calls_made)
        cut_outcome: CapOutcome | None = None
        if capture is not None:
            # The answer is capped like any tool result; the
            # `persona_consulted` row (a consult has no `tool_result` row)
            # carries the same sizes-only marker.
            cut_outcome = capture.apply(answer_text)
            if cut_outcome.cut is not None:
                consulted_payload["model_cut"] = cut_outcome.cut.payload()
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.PERSONA_CONSULTED,
            "subagent",
            consulted_payload,
        )
        seq_ref[0] += 1
        await emit_progress(ProgressKind.READING_RESULTS)

        write_audit_tool_call_step(
            audit_event_id,
            position,
            CONSULT_PERSONA_TOOL_NAME,
            target.persona_name,
            target.persona_name,
            CONSULT_PERSONA_TOOL_NAME,
            AuditStepStatus.SUCCESS,
            _summarize(answer_text),
            _latency_ms(),
            arguments=step_arguments,
        )

        calls.append(
            SubagentToolCall(
                skill_name=CONSULT_PERSONA_TOOL_NAME,
                mcp_server_name=target.persona_name,
                mcp_tool=CONSULT_PERSONA_TOOL_NAME,
                arguments=step_arguments,
                tool_result=answer_text,
                model_result=(
                    cut_outcome.value if cut_outcome is not None and cut_outcome.cut else None
                ),
                cut=cut_outcome.cut if cut_outcome is not None else None,
                tool_name=CONSULT_PERSONA_TOOL_NAME,
                tool_call_id=tool_call_id,
            )
        )
        await _checkpoint_turn(calls, None)
        return answer_text

    def _build_read_more_tool(
        self,
        *,
        persona: Persona,
        audit_event_id: UUID,
        db: AsyncSession,
        seq_ref: list[int],
        position_ref: list[int],
        calls: list[SubagentToolCall],
        budget: ToolCallBudget,
        result_cap: ToolResultCap,
        compactor: ToolLoopCompactor | None = None,
    ) -> Tool:
        """Build the ``read_more`` pydantic-ai ``Tool``.

        Registered with every tool loop but OFFERED to the model only while
        ``result_cap.has_cuts`` (a result was cut, or made readable for a
        stub) or the next request will carry the first stub —
        an answer in which nothing was cut or compacted never sees it
        (``prepare`` hides it from the model's tool list). Not an
        attachable built-in: it is built here, per loop, outside the
        ``BuiltinTool`` registry, so no persona attach panel, security profile
        or access check knows it — it grants nothing, only re-reads a result
        this answer already received. Like ``consult_persona`` it takes its
        own pass through the budget (``_execute_read_more_call``).
        ``sequential=True`` for the same shared-counter reason as every tool.
        """

        async def _call_inner(ctx: RunContext[Any], **kwargs: Any) -> Any:
            return await self._execute_read_more_call(
                kwargs,
                limit=tool_result_limit_of(ctx.model),
                persona=persona,
                audit_event_id=audit_event_id,
                db=db,
                seq_ref=seq_ref,
                position_ref=position_ref,
                calls=calls,
                budget=budget,
                result_cap=result_cap,
            )

        async def _offer_when_cut(ctx: RunContext[Any], tool_def: Any) -> Any:
            # Also on the request that carries the first stub - the
            # tool list is settled before the compaction hook runs, so ask the
            # compactor whether it is about to stub something.
            if result_cap.has_cuts or (
                compactor is not None and compactor.would_compact(ctx.messages, ctx.model)
            ):
                return tool_def
            return None

        # The connection goes back to the pool before
        # the model's next request.
        _call = _release_connection_after(_call_inner)

        tool = Tool.from_schema(
            function=_call,
            name=READ_MORE_TOOL_NAME,
            description=READ_MORE_DESCRIPTION,
            json_schema=READ_MORE_SCHEMA,
            takes_ctx=True,
            sequential=True,
            args_validator=_build_required_args_validator(READ_MORE_TOOL_NAME, READ_MORE_SCHEMA),
        )
        tool.prepare = _offer_when_cut
        tool.max_retries = _tool_max_retries(budget)
        return tool

    async def _execute_read_more_call(
        self,
        arguments: dict[str, Any],
        *,
        limit: int,
        persona: Persona,
        audit_event_id: UUID,
        db: AsyncSession,
        seq_ref: list[int],
        position_ref: list[int],
        calls: list[SubagentToolCall],
        budget: ToolCallBudget,
        result_cap: ToolResultCap,
    ) -> str:
        """One ``read_more`` call: a page of an earlier cut
        result of this answer, from memory — the original tool is never
        dispatched again.

        Counts as a tool call like any other: it takes a ``position``
        from the shared counter and passes ``_enforce_tool_budget`` first; a
        refusal (unknown call id, ``from`` past the end) is a failed call that
        feeds the failure streak (``ModelRetry``, or the call's own error at
        the failure limit); a page ends the streak. It writes the
        ``tool_called`` / ``tool_result`` trace rows and one step row, and
        appends to ``calls``. When the original call's records are redacted
        (a built-in tool's ``audit_result``) the page is recorded by size
        only — the model reads the text, no record holds it.

        ``limit`` is the running model's tool result limit: a page, header and
        footer included, never exceeds it, so it is never cut again.
        """
        position = position_ref[0]
        position_ref[0] += 1
        call_start = time.monotonic()

        def _latency_ms() -> int:
            return int((time.monotonic() - call_start) * 1000)

        call_id = str(arguments.get("call") or "")
        start = arguments.get("from")
        if start is None:
            start = 0  # an explicit `from: null` reads from the start
        length = arguments.get("length")
        recorded_arguments: dict[str, Any] = {"call": call_id, "from": start}
        if length is not None:
            recorded_arguments["length"] = length

        await self._enforce_tool_budget(
            budget,
            position,
            db=db,
            audit_event_id=audit_event_id,
            seq_ref=seq_ref,
            skill_name=None,
            persona_name=persona.name,
            server_name=BUILTIN_SERVER_DISPLAY_NAME,
            mcp_tool=READ_MORE_TOOL_NAME,
            arguments=recorded_arguments,
            latency_ms=_latency_ms,
        )
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_CALLED,
            "subagent",
            {"tool": READ_MORE_TOOL_NAME, "arguments": recorded_arguments},
        )
        seq_ref[0] += 1
        try:
            if not isinstance(start, int) or isinstance(start, bool):
                raise ReadMoreError("from must be a whole number of characters.")
            if length is not None and (not isinstance(length, int) or isinstance(length, bool)):
                raise ReadMoreError("length must be a whole number of characters.")
            page = result_cap.read(call_id, start, length, limit)
        except ReadMoreError as exc:
            message = str(exc)
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.ERROR,
                "subagent",
                {"error": message, "tool": READ_MORE_TOOL_NAME},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                None,
                persona.name,
                BUILTIN_SERVER_DISPLAY_NAME,
                READ_MORE_TOOL_NAME,
                AuditStepStatus.ERROR,
                message,
                _latency_ms(),
                arguments=recorded_arguments,
            )
            if budget.record_failure():
                raise McpCallError(message) from exc
            raise ModelRetry(message) from exc
        budget.record_success()

        stored = result_cap.stored(call_id)
        redacted = stored is not None and stored.redacted
        recorded_result: Any = (
            {"call": call_id, "from": start, "chars": len(page), "redacted": True}
            if redacted
            else page
        )
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_RESULT,
            "subagent",
            {"result": recorded_result},
        )
        seq_ref[0] += 1
        write_audit_tool_call_step(
            audit_event_id,
            position,
            None,
            persona.name,
            BUILTIN_SERVER_DISPLAY_NAME,
            READ_MORE_TOOL_NAME,
            AuditStepStatus.SUCCESS,
            _summarize(recorded_result),
            _latency_ms(),
            arguments=recorded_arguments,
        )
        calls.append(
            SubagentToolCall(
                skill_name=None,
                mcp_server_name=BUILTIN_SERVER_DISPLAY_NAME,
                mcp_tool=READ_MORE_TOOL_NAME,
                arguments=recorded_arguments,
                tool_result=page,
                builtin=True,
            )
        )
        return page

    async def _refuse_rejected_service(
        self,
        mcp_server: McpServer,
        mcp_tool: str,
        *,
        skill: Skill | None,
        persona: Persona,
        arguments: dict[str, Any],
        audit_event_id: UUID,
        seq_ref: list[int],
        position: int,
        latency_ms: Callable[[], int],
    ) -> None:
        """Refuse a call to a service whose target already refused this answer's
        employee credential: one ERROR trace and step, then the same
        terminal refusal as the first one. Always raises."""
        if mcp_server.auth_type == McpAuthType.OAUTH:
            error: Exception = ServiceCredentialRejectedError(
                f"The «{mcp_server.display_name}» service already rejected the employee's "
                "connected account in this answer; it was not called again.",
                service_name=mcp_server.display_name,
            )
        else:
            error = CredentialRefused(mcp_server.display_name, mcp_tool, 401)
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.ERROR,
            "subagent",
            {"error": str(error), "tool": mcp_tool},
        )
        seq_ref[0] += 1
        write_audit_tool_call_step(
            audit_event_id,
            position,
            skill.name if skill is not None else None,
            persona.name,
            mcp_server.display_name,
            mcp_tool,
            AuditStepStatus.ERROR,
            str(error),
            latency_ms(),
            arguments=arguments,
            mcp_server_id=mcp_server.id,
        )
        raise error

    async def _resolve_server_for_dispatch(
        self,
        mcp_server_id: UUID,
        mcp_tool: str,
        *,
        user_id: UUID,
        audit_event_id: UUID,
        db: AsyncSession,
        skill: Skill | None,
        persona: Persona,
        server_name: str,
        seq_ref: list[int],
        position: int,
        arguments: dict[str, Any],
        latency_ms: Callable[[], int],
        failed_calls: list[dict[str, Any]],
    ) -> tuple[McpServer, dict[str, str] | None]:
        """Resolve the live MCP server row, emit identity_proxied, run the manifest guard.

        Runs strictly AFTER ``_check_dispatch_guards``
        passes. Returns ``(mcp_server, auth_headers)`` for the caller to pass
        into ``_dispatch_tool_call``.

        The registration loop in ``run`` already omits a
        disabled/missing server's tools from the tool set, so a failure here
        should be unreachable in normal operation — but the server is
        re-resolved LIVE here (not a turn-start snapshot) for the same
        rationale as the declared-tool-set gate: an admin could disable the
        server mid-turn. A resolution failure is recorded exactly like any
        other dispatch failure (ERROR trace + one ``audit_tool_call_steps``
        row) before propagating — never a raw exception escaping unaudited.
        """
        # --- resolve MCP server + identity proxy ---------------------------------
        try:
            mcp_server = await self._get_server(mcp_server_id, db)
        except ValueError as exc:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.ERROR,
                "subagent",
                {"error": str(exc), "tool": mcp_tool},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill.name if skill is not None else None,
                persona.name,
                server_name,
                mcp_tool,
                AuditStepStatus.ERROR,
                _summarize(exc),
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server_id,
            )
            raise

        # --- execution environments without a runner -------
        # Backstop: with no sandbox runner configured for this process, an
        # environment's tool cannot run. Refused here — before identity
        # proxying, credential resolution or anything recorded as
        # dispatched: one ERROR trace + step, then the refusal goes back to
        # the model as a tool error (``ModelRetry``) so the persona answers
        # without it, never a raised error that ends the turn.
        # A service runs in a sandbox the same way: the
        # same refusal, with its own message.
        unavailable_message: str | None = None
        if mcp_server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.SERVICE):
            # Per record - no runner at all, or THIS record's runner disabled (the
            # message names it). Never another runner's.
            unavailable_message = await sandbox_runners.unavailable_reason_for_server(
                mcp_server.id,
                kind="environment" if mcp_server.kind == McpServerKind.ENVIRONMENT else "service",
            )
        if unavailable_message is not None:
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.ERROR,
                "subagent",
                {"error": unavailable_message, "tool": mcp_tool},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill.name if skill is not None else None,
                persona.name,
                mcp_server.display_name,
                mcp_tool,
                AuditStepStatus.ERROR,
                unavailable_message,
                latency_ms(),
                arguments=arguments,
                mcp_server_id=mcp_server.id,
            )
            failed_calls.append(
                {
                    "skill_name": skill.name if skill is not None else None,
                    "mcp_tool": mcp_tool,
                    "error": unavailable_message,
                }
            )
            raise ModelRetry(unavailable_message)

        # An execution environment proxies no identity (a
        # sandbox gets no user credentials), so no identity_proxied row.
        # Nor does a built-in tool: it runs in-process, with
        # no upstream to identify the user to.
        if mcp_server.kind in (McpServerKind.ENVIRONMENT, McpServerKind.BUILTIN):
            return mcp_server, None

        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.IDENTITY_PROXIED,
            "identity",
            {
                "integration": mcp_server.display_name,
                "auth_type": mcp_server.auth_type or "none",
                # A static_api_key server's identity is now
                # per-user when credential_scope='per_user' (each
                # employee's own stored credential), and shared
                # otherwise (the tenant-wide key) — previously this was
                # unconditionally False, back when static_api_key had
                # no scope of its own.
                **(
                    {
                        "per_user_identity": (
                            mcp_server.credential_scope == McpCredentialScope.PER_USER
                        )
                    }
                    if mcp_server.auth_type == "static_api_key"
                    else {}
                ),
            },
        )
        seq_ref[0] += 1

        # --- manifest guard — one live refresh if tool is missing ----------------
        # Local servers have no base_url; their manifest is admin-declared in
        # local_mcp_servers.declared_manifest and is not re-fetched at runtime.
        # A per-user static server is not refreshed either: the guard lets the
        # call through without writing the shared manifest.
        # An execution environment has no base_url either: its
        # manifest is synthesised from its own rows, never fetched. Nor has a
        # service: its manifest is its active revision's, and its
        # credential is resolved by the service dispatch itself.
        auth_headers = await self._resolve_auth(user_id, mcp_server, db)
        if mcp_server.kind not in (
            McpServerKind.LOCAL,
            McpServerKind.ENVIRONMENT,
            McpServerKind.SERVICE,
        ):
            await self._ensure_tool_in_manifest(mcp_server, mcp_tool, auth_headers, db)

        return mcp_server, auth_headers

    async def _dispatch_tool_call(
        self,
        skill: Skill | None,
        arguments: dict[str, Any],
        *,
        mcp_server: McpServer,
        mcp_tool: str,
        **kwargs: Any,
    ) -> tuple[Any, str | None]:
        """The one dispatch chokepoint (MCP, environment and built-in tools; chat
        and automations alike), tracked as a tool call in flight: the entry holds the tool's and
        the server's names and ids,
        never the arguments or the result, and is removed however the call ends.
        The work is ``_dispatch_tool_call_untracked``."""
        async with track_tool_call(
            tool_name=mcp_tool,
            mcp_server_id=kwargs.get("mcp_server_id"),
            server_display_name=getattr(mcp_server, "display_name", None),
        ):
            return await self._dispatch_tool_call_untracked(
                skill, arguments, mcp_server=mcp_server, mcp_tool=mcp_tool, **kwargs
            )

    async def _dispatch_tool_call_untracked(
        self,
        skill: Skill | None,
        arguments: dict[str, Any],
        *,
        mcp_server: McpServer,
        mcp_server_id: UUID,
        mcp_tool: str,
        user_id: UUID,
        db: AsyncSession,
        auth_headers: dict[str, str] | None,
        attachment_refs: list[AttachmentRef] | None,
        audit_event_id: UUID,
        persona: Persona,
        seq_ref: list[int],
        position: int,
        failed_calls: list[dict[str, Any]],
        tool_error_policy: str,
        latency_ms: Callable[[], int],
        hard_limit: int | None,
        budget: ToolCallBudget,
        raw_arguments: dict[str, Any] | None = None,
    ) -> tuple[Any, str | None]:
        """Substitute attachment tokens, run the 4-way dispatch branch, apply the retry policy.

        Runs strictly AFTER
        ``_check_dispatch_guards``/``_resolve_server_for_dispatch`` succeed.
        Returns ``(result, dispatch_via)`` on success; on failure either
        raises ``ModelRetry`` (the tool-error policy decided to
        retry) or re-raises the original/sanitisation-derived exception,
        which the caller (``_execute_skill_call``) does not catch — so a
        failure here always terminates that call's contribution to the turn
        without ever reaching the TOOL_RESULT/SUCCESS write.

        ``<attachment:N>`` token substitution runs INSIDE the
        dispatch ``try`` block below, strictly after the RBAC and autonomy
        checks (already passed by the caller) and immediately before
        dispatch, and builds a SEPARATE ``dispatch_arguments`` dict used only
        for the actual MCP call. ``arguments`` (this parameter) is never
        mutated and is what every trace/audit write below uses — so the
        token, never the bytes, is what gets recorded.

        Dispatch errors (tool-error policy) are conditionally retried:
        ``_should_retry_tool_error(tool_error_policy, mutating)`` (``mutating`` computed LIVE per
        ``(mcp_server_id, mcp_tool)``) decides, and even when it says yes, a
        per-turn attempt cap (independent of pydantic-ai's own usage accounting — see
        ``_build_skill_tool``'s docstring) still bounds it to *hard_limit* (the answer's effective
        hard tool-call limit) total attempts across every skill in the turn. The error
        text fed back via ``ModelRetry`` is always the SANITIZED form
        (``_sanitize_error_for_model``) — never the raw exception, which may carry an upstream HTML
        body or an internal URL (see ``backend/api_wrappers/http_transport.py``'s
        ``WrapperDispatchError`` for a concrete leak source). The ``audit_tool_call_steps`` row and
        ``error`` trace event are written BEFORE this decision and are identical regardless of
        policy — the retry is visible, never swallowed. A 401/403 from a per-user static server is
        recorded and fed back as a refusal of the employee's own credential
        (``_credential_refusal``) instead of the upstream text; when the policy does not
        retry it, ``CredentialRefused`` is raised in place of the upstream exception. The policy is
        unchanged.
        """
        # --- call MCP tool --------------------------------------------------------
        # A service whose target refused the employee's credential:
        # within the same answer no further call to ANY tool of it is dispatched;
        # the refusal repeats, before anything is recorded as sent.
        if mcp_server.kind == McpServerKind.SERVICE and mcp_server.id in budget.rejected_services:
            await self._refuse_rejected_service(
                mcp_server,
                mcp_tool,
                skill=skill,
                persona=persona,
                arguments=arguments,
                audit_event_id=audit_event_id,
                seq_ref=seq_ref,
                position=position,
                latency_ms=latency_ms,
            )

        # A chat turn records the call in its write record here,
        # as it is dispatched — success or failure, a write may have landed
        # upstream — and the `tool_called` row carries the classification.
        record_keys = await _record_dispatched_write(
            db,
            skill,
            mcp_server,
            mcp_tool,
            user_id,
            personal=skill is not None and skill.owner_user_id is not None,
        )
        write_trace_event(
            audit_event_id,
            seq_ref[0],
            TraceEventType.TOOL_CALLED,
            "subagent",
            {
                "tool": mcp_tool,
                "arguments": arguments,
                **record_keys,
                **({"ask_skipped": skipped} if (skipped := ask_skipped_ctx.get()) else {}),
            },
        )
        seq_ref[0] += 1

        dispatch_via: str | None = None
        swap = SecretSwap(arguments={})

        try:
            # --- attachment-token substitution -----------------------
            # Strictly AFTER the RBAC + autonomy-ceiling gates above, and
            # immediately before dispatch. Produces a SEPARATE dict used only
            # for the call below — `arguments` (tokens) is untouched, so every
            # trace/audit write in this function (including TOOL_CALLED above
            # and the error/success writes below) records the token, never the
            # substituted bytes. A malformed/out-of-range token raises
            # ModelRetry, caught by the `except Exception` below like any other
            # dispatch failure, which re-raises it unchanged for pydantic-ai to
            # turn into a model-visible self-correction (see the docstring).
            # An execution environment never gets bytes in an argument:
            # its tokens are resolved by the dispatch itself (import_attachment),
            # after this same access check, against the conversation's own
            # attachments — a 32 MiB file is never base64-encoded into a call.
            # A built-in tool takes the model's arguments as
            # written: a file's content is never rewritten, and
            # `<attachment:N>` inside it is just text.
            dispatch_arguments = (
                (raw_arguments if raw_arguments is not None else arguments)
                if mcp_server.kind
                in (McpServerKind.ENVIRONMENT, McpServerKind.BUILTIN, McpServerKind.SERVICE)
                else _substitute_attachment_tokens(arguments, attachment_refs)
            )

            # A secret input the employee typed (decision 2026-12-29): swapped in HERE, after the
            # arguments were recorded (they hold `secret:N`), only for the tool's declared inputs.
            # A placeholder anywhere else is refused.
            swap = await _swap_secret_inputs(
                db, mcp_server, mcp_tool, dispatch_arguments, user_id=user_id
            )
            dispatch_arguments = swap.arguments

            # The call below waits on something
            # outside the database (an upstream API, a desktop, a sandbox) -
            # the turn's connection goes back to the pool first. A built-in
            # tool runs in-process on this very session and is short.
            if mcp_server.kind != McpServerKind.BUILTIN:
                await release_transaction(db)
            if mcp_server.kind == McpServerKind.WRAPPER:
                result = await dispatch_wrapper_tool(
                    db,
                    user_id,
                    mcp_server,
                    mcp_tool,
                    dispatch_arguments,
                )
            elif mcp_server.kind == McpServerKind.BUILTIN:
                # In-process, on the turn's own session; every
                # refusal comes back as `ModelRetry`.
                result = await dispatch_builtin_tool(
                    db, mcp_tool, dispatch_arguments, user_id=user_id, persona_id=persona.id
                )
            elif mcp_server.kind == McpServerKind.ENVIRONMENT:
                # The session and the command run through
                # the sandbox runner — never with the turn's transaction
                # open (the lesson): commit first, as the tool-call-limit pause
                # does; the dispatch's own reads and writes are committed
                # service calls. Every refusal comes back as `ModelRetry`.
                if db.in_transaction():
                    await db.commit()
                environment_call_session.set(None)
                result = await dispatch_environment_tool(
                    mcp_server.id,
                    mcp_tool,
                    dispatch_arguments,
                    user_id=user_id,
                    audit_event_id=audit_event_id,
                    seq_ref=seq_ref,
                    attachment_refs=attachment_refs,
                    persona_id=persona.id,
                    secret_stdin=swap.stdin,
                    scrub_text=swap.scrub_text if swap.values else None,
                )
            elif mcp_server.kind == McpServerKind.SERVICE:
                # The call runs as the employee in the
                # service's warm container. The arguments are checked against
                # the active revision's stored schema first; the employee's
                # credential (CredentialRequired) or OAuth token
                # (OAuthConsentRequired) is resolved next, on the turn's session;
                # then the connection goes back to the pool for the runner call.
                prepared = await prepare_service_call(mcp_server.id, mcp_tool, dispatch_arguments)
                identity = await resolve_service_identity(db, user_id, mcp_server)
                if swap.values:
                    identity = replace(
                        identity,
                        typed_secrets=swap.values,
                        delivered_secrets=swap.delivered,
                        secret_origins=swap.origins,
                    )
                await release_transaction(db)
                # The file bridge: a token argument stays the token;
                # the conversation's attachment it names goes in on stdin, read
                # through the owner- and conversation-scoped query. After the access
                # check above, before anything is dispatched.
                session_of_turn = turn_session_owner.get()
                prepared = replace(
                    prepared,
                    files=tuple(
                        await resolve_input_files(
                            dispatch_arguments,
                            attachment_refs,
                            conversation_id=(
                                session_of_turn.conversation_id if session_of_turn else None
                            ),
                            user_id=user_id,
                        )
                    ),
                )
                service_server = mcp_server
                # The ONE classifier: the admin's override, else the
                # live inference. Unknown counts as mutating.
                if "mutating" in record_keys:
                    service_mutating: bool | None = record_keys["mutating"]
                else:
                    try:
                        service_mutating = await _mutating_for_call(
                            db,
                            skill,
                            mcp_server_id,
                            mcp_tool,
                            user_id,
                            personal=skill is not None and skill.owner_user_id is not None,
                        )
                    except Exception:
                        logger.warning(
                            "could not classify service tool %r", mcp_tool, exc_info=True
                        )
                        service_mutating = None
                    await release_transaction(db)

                async def _renew(current: Any) -> Any:
                    # OAuth only: the target rejected the token - renew it once.
                    renewed = await refresh_service_oauth_identity(db, current, service_server)
                    await release_transaction(db)
                    return renewed

                result = await dispatch_service_tool(
                    prepared,
                    identity,
                    audit_event_id=audit_event_id,
                    seq_ref=seq_ref,
                    refresh_identity=_renew,
                    mutating=service_mutating,
                )
            elif mcp_server.kind == McpServerKind.LOCAL:
                # Load the sidecar row to get the server's launch config.
                local_cfg = await _group_subagent.get_local_mcp_server(db, mcp_server.id)
                if local_cfg is None:
                    raise McpCallError(
                        f"Local server {mcp_server.display_name!r} has no launch config "
                        "(local_mcp_servers row missing). Re-register the server."
                    )
                result = await _dispatch_local(
                    mcp_server.id,
                    mcp_server.display_name,
                    mcp_tool,
                    dispatch_arguments,
                    command=local_cfg.command,
                    args=list(local_cfg.args or []),
                    env=local_cfg.env,
                )
                dispatch_via = "local_relay"
            elif mcp_server.auth_type == "oauth":
                result = await call_mcp_tool_with_auth(
                    db,
                    user_id,
                    mcp_server,
                    mcp_tool,
                    dispatch_arguments,
                )
            else:
                result = await mcp_client.call_tool(
                    mcp_server.base_url,
                    mcp_server.id,
                    mcp_tool,
                    dispatch_arguments,
                    server_label=mcp_server.display_name,
                    auth_headers=auth_headers,
                )
        except (OAuthConsentRequired, OAuthTransientError, CredentialRequired, TurnPausedError):
            # Not a step "error" — a distinct control-flow signal that pauses
            # the turn for consent (or is transient), or for the desktop app.
            # No step row, matching the earlier
            # behaviour of not emitting an ERROR trace here either.
            raise
        except Exception as exc:
            # No typed secret may reach the audit row, the trace or the model through an error.
            swap.scrub_exception(exc)
            # A 401/403 from a per-user static server refused the
            # employee's OWN credential — say so on the step, the trace and to
            # the model instead of the generic upstream text.
            refusal = _credential_refusal(mcp_server, mcp_tool, exc)
            refused = str(refusal) if refusal is not None else None
            write_trace_event(
                audit_event_id,
                seq_ref[0],
                TraceEventType.ERROR,
                "subagent",
                {"error": refused or str(exc), "tool": mcp_tool},
            )
            seq_ref[0] += 1
            write_audit_tool_call_step(
                audit_event_id,
                position,
                skill.name if skill is not None else None,
                persona.name,
                mcp_server.display_name,
                mcp_tool,
                AuditStepStatus.ERROR,
                refused or _summarize(exc),
                latency_ms(),
                arguments=arguments,
                dispatch_via=dispatch_via,
                mcp_server_id=mcp_server.id,
                environment_session_id=_environment_session_of(mcp_server),
            )
            if mcp_server.kind == McpServerKind.SERVICE and isinstance(
                exc, ServiceCredentialRejectedError
            ):
                # The target system refused the employee's credential.
                # Whatever the tool-error policy, this is terminal - never a
                # ModelRetry the model could answer by sending the same stale
                # password again (an AD account would lock) - and no later call
                # to this service in the answer is dispatched.
                budget.rejected_services.add(mcp_server.id)
                budget.record_failure()
                raise (refusal if refusal is not None else exc) from None
            if refusal is not None:
                # The upstream refused this tool for the
                # employee's own credential, so their tool view of the server
                # may be out of date — the next dispatch re-fetches it.
                # Nothing is fetched here, inside the failing call.
                await user_tool_views.mark_view_stale(db, user_id, mcp_server.id)
            # A failed dispatch is one more failed
            # call in a row; the failure limit's own count ends the answer
            # with the failing tool's error, whatever the retry policy.
            at_failure_limit = budget.record_failure()
            if isinstance(exc, ModelRetry):
                # A refusal that already carries a model-visible message
                # (attachment-token substitution, a built-in or
                # environment tool) — not a dispatch failure the tool-error
                # policy (below) governs: re-raised as-is for the model to
                # self-correct, until the failure limit, where it ends the
                # answer as a tool error (a ModelRetry would only be retried).
                if at_failure_limit:
                    raise McpCallError(_sanitize_error_for_model(exc)) from exc
                raise

            # --- tool-error policy ------------------------------
            # Every failed attempt is recorded (sanitized — this may reach an
            # LLM prompt via `synthesise_tool_calls`'s `failed_calls`), whether
            # or not it ends up being retried.
            sanitized = refused or _sanitize_error_for_model(exc)
            failed_calls.append(
                {
                    "skill_name": skill.name if skill is not None else None,
                    "mcp_tool": mcp_tool,
                    "error": sanitized,
                }
            )

            # Bound retries to `hard_limit` TOTAL attempts across
            # every skill this turn (not per-tool) — `position` counts every
            # attempt, success or failure, from the shared per-turn counter.
            # This is independent of (and stricter than) pydantic-ai's own
            # `tool_calls_limit`/`request_limit` usage accounting, which does
            # NOT count a ModelRetry-raising attempt toward `tool_calls`
            # (verified against pydantic-ai 1.106 — only a successful
            # execution increments `usage.tool_calls`). Relying on the
            # engine's own limits alone would let a model that only ever
            # fails retry indefinitely (bounded only by `request_limit`,
            # which carries deliberate extra headroom for validator retries —
            # see `_tool_loop_request_limit` — and so is NOT tight enough to
            # enforce "at most `hard_limit` attempts" on its own).
            #
            # `mutating` is resolved via `_mutating_for_call`,
            # and only when the policy could actually use it —
            # RETRY_ALL/TERMINATE never read it (see
            # `_should_retry_tool_error`), so this avoids an unnecessary
            # lookup under those policies.
            mutating: bool | None = None
            if tool_error_policy == ToolErrorPolicy.RETRY_READ_ONLY and "mutating" in record_keys:
                # Classified once, before the dispatch: reuse it.
                mutating = record_keys["mutating"]
            elif tool_error_policy == ToolErrorPolicy.RETRY_READ_ONLY:
                mutating = await _mutating_for_call(
                    db,
                    skill,
                    mcp_server_id,
                    mcp_tool,
                    user_id,
                    personal=skill is not None and skill.owner_user_id is not None,
                )
            attempts_so_far = position + 1
            if (
                _should_retry_tool_error(tool_error_policy, mutating)
                and (hard_limit is None or attempts_so_far < hard_limit)
                and not at_failure_limit
            ):
                raise ModelRetry(sanitized) from exc
            if refusal is not None:
                # Not retried: the refusal itself ends the call,
                # so every handler up the stack — chat's `tool_error` frame
                # among them — sees the refusal, not the upstream's
                # McpCallError. `from None`: the upstream's message carries
                # its response body, which may echo the credential, and
                # `logger.exception`/`exc_info=True` handlers (automations,
                # consult_persona) would print a chained cause in full.
                raise refusal from None
            raise

        return swap.scrub(result), dispatch_via

    # ---------------------------------------------------------------------------
    # Private helpers
    # ---------------------------------------------------------------------------

    async def _load(self, db: AsyncSession, user_id: UUID) -> tuple[Persona, Skill | None]:
        """Load this run's persona and skill, refusing to build a run the
        persona could not actually offer.

        A skill run: the persona must exist and offer the skill
        (``persona_skills``), the skill must be enabled, and a personal
        skill must be *user_id*'s own and the persona its home persona
        (another user's personal skill is never registered
        as a tool) — else ``NoSkillsConfiguredError``.

        A persona's own run (``skill_id`` None): the persona
        must be one *user_id* is connected to and may use (enabled) — else
        ``RBACDeniedError``. Every
        caller has checked this already (the conversation's live selection,
        the consult guard); this is the registration-time backstop."""
        persona = await _group_subagent.get_persona(db, self.persona_id)
        if persona is None:
            raise ValueError(f"Persona {self.persona_id} not found")
        if self.skill_id is None:
            if persona.id not in {p.id for p in await get_connected_personas(user_id, db)}:
                raise RBACDeniedError(
                    f"Persona {persona.name!r} is not usable by user {user_id}",
                    persona_name=persona.name,
                )
            return persona, None
        skill = await _group_subagent.get_skill(db, self.skill_id)
        if (
            skill is None
            or not skill.enabled
            or not await _group_subagent.persona_offers_skill(db, user_id, persona.id, skill)
        ):
            raise NoSkillsConfiguredError(
                f"Persona {persona.name!r} does not offer an enabled skill {self.skill_id}"
            )
        return persona, skill

    async def _declared_tools(self, db: AsyncSession, skill: Skill) -> list[tuple[UUID, str]]:
        """Return skill's declared ``(mcp_server_id, mcp_tool)`` pairs, oldest first.

        ``skill_tools`` is now the ONLY source — there is no
        more legacy single-binding fallback (``Skill`` no longer carries any
        tool binding of its own). A skill with zero ``skill_tools`` rows
        returns ``[]``, which means it contributes zero registered
        pydantic-ai ``Tool``s in ``run()`` — a tool-less, pure-instruction
        skill, run by ``_run_tool_less``, not an error.
        """
        rows: list[SkillTool] = await _group_subagent.declared_tools_for_skill(db, skill.id)
        return [(row.mcp_server_id, row.mcp_tool) for row in rows]

    async def _refresh_tool_views(
        self,
        db: AsyncSession,
        user_id: UUID,
        server_ids: set[UUID],
        resolve_server: Callable[[UUID], Awaitable[tuple[dict[str, ToolMeta], McpServer | None]]],
    ) -> None:
        """Bring *user_id*'s tool view of each per-user static server in
        *server_ids* up to date before the offer is built.

        A view that is missing or older than ``USER_TOOL_VIEW_TTL_SECONDS``
        is fetched with the employee's own credential
        (``user_tool_views.refresh_view_if_stale``): at most one
        ``tools/list`` per server per run — this runs once, before
        registration. Silent: no prompt (an automation run gets the same),
        and a failed fetch keeps the previous view, or none. A disabled or
        missing server is skipped; none of its tools is offered anyway.
        """
        for server_id in sorted(server_ids):
            _meta, server = await resolve_server(server_id)
            if server is None or not server.enabled or not has_remote_tool_view(server):
                continue
            await user_tool_views.refresh_view_if_stale(db, user_id, server)

    async def _recorded_arguments(
        self, mcp_server_id: UUID, mcp_tool: str, arguments: dict[str, Any], db: AsyncSession
    ) -> dict[str, Any]:
        """*arguments* as records may hold them: a built-in tool's
        ``audit_arguments`` form (its bulk content replaced by a length and a
        hash), else unchanged. Never raises; a hook that fails records nothing."""
        try:
            server = await _group_subagent.get_mcp_server(db, mcp_server_id)
        except Exception:
            logger.warning("server lookup for recorded arguments failed", exc_info=True)
            return arguments
        if server is None or server.kind != McpServerKind.BUILTIN:
            return arguments
        spec = get_builtin_spec(mcp_tool)
        if spec is None or spec.audit_arguments is None:
            return arguments
        try:
            return spec.audit_arguments(arguments)
        except Exception:
            # Fail closed: a built-in tool's raw arguments are never recorded.
            logger.warning("audit_arguments of %r failed", mcp_tool, exc_info=True)
            return {"redacted": True}

    @staticmethod
    def _recorded_result(mcp_server: McpServer, mcp_tool: str, result: Any) -> Any:
        """*result* as records may hold it: a built-in tool's
        ``audit_result`` form (an employee's skill text replaced by lengths),
        else unchanged. The model and the turn's later prompts still read the
        whole result. Fails closed like ``_recorded_arguments``."""
        if mcp_server.kind != McpServerKind.BUILTIN or not isinstance(result, dict):
            return result
        spec = get_builtin_spec(mcp_tool)
        if spec is None or spec.audit_result is None:
            return result
        try:
            return spec.audit_result(result)
        except Exception:
            logger.warning("audit_result of %r failed", mcp_tool, exc_info=True)
            return {"redacted": True}

    async def _get_server(self, server_id: UUID, db: AsyncSession) -> McpServer:
        server = await _group_subagent.get_mcp_server(db, server_id)
        if server is None:
            raise ValueError(f"MCP server {server_id!r} not found")
        if not server.enabled:
            raise ValueError(f"MCP server {server_id!r} ({server.display_name!r}) is disabled")
        return server

    async def _ensure_tool_in_manifest(
        self,
        server: McpServer,
        tool_name: str,
        auth_headers: dict[str, str] | None,
        db: AsyncSession,
    ) -> None:
        """Check *tool_name* is in *server*'s cached manifest, refreshing it once if not.

        For most servers a missing tool triggers one live ``tools/list``
        fetch with *auth_headers*; the result is written back to
        ``mcp_servers.capability_manifest`` and ``ValueError`` is raised if
        the tool is still absent. When that write drops tools a shared skill
        or a security profile still uses, one WARNING names them
        (``warn_if_removed_tools_in_use`` — it never raises). A failed
        fetch is logged and the call is attempted anyway, so the upstream
        reports the real error.

        A per-user static server (``is_per_user_static_server``)
        is never refreshed here: *auth_headers* carry the calling employee's
        own credential, and that employee's view of the server must not
        replace the shared catalogue every other employee, skill and
        security profile reads. The miss is logged at INFO and the call
        proceeds; the upstream decides whether the tool exists for them.
        """
        if tool_in_manifest(server.capability_manifest, tool_name):
            return

        if is_per_user_static_server(server):
            logger.info(
                "Tool %r not in cached manifest for per-user credential server %s — "
                "calling it without refreshing the shared manifest",
                tool_name,
                tool_source_label(server.id, server.display_name),
            )
            return

        # Tool missing from cached manifest — try one live refresh
        logger.info(
            "Tool %r not in cached manifest for %s — attempting live refresh",
            tool_name,
            tool_source_label(server.id, server.display_name),
        )
        try:
            manifest = await fetch_manifest(server.base_url, auth_headers=auth_headers)
            # The refresh replaces the whole manifest; say so when
            # it drops tools a shared skill or a security profile still uses.
            # Never raises (a failed check is logged, in its own savepoint).
            await warn_if_removed_tools_in_use(
                db,
                server.id,
                tool_source_label(server.id, server.display_name),
                server.capability_manifest,
                manifest,
            )
            server.capability_manifest = manifest
            server.manifest_refreshed_at = datetime.now(UTC)
            await db.commit()
        except (ManifestFetchError, Exception):
            logger.warning(
                "Manifest refresh failed for %s — proceeding with call attempt",
                tool_source_label(server.id, server.display_name),
            )
            return  # optimistic: let call_tool surface the real error

        if not tool_in_manifest(server.capability_manifest, tool_name):
            raise ValueError(
                f"Tool {tool_name!r} not found on server {server.display_name!r} "
                f"(manifest refreshed, still absent)"
            )

    async def _resolve_auth(
        self, user_id: UUID, mcp_server: McpServer, db: AsyncSession
    ) -> dict[str, str] | None:
        """Return HTTP auth headers for the given MCP server, or None.

        OAuth servers return None here — call_mcp_tool_with_auth handles
        their token lifecycle. ``static_api_key`` servers are
        resolved by ``backend.services.mcp_credentials`` — shared servers
        decrypt the tenant-wide key; ``per_user`` servers read *user_id*'s
        own stored credential and raise ``CredentialRequired`` (propagated
        like ``OAuthConsentRequired`` — see the callers of this method) if
        they have none yet.
        """
        return await resolve_dispatch_auth_headers(db, user_id, mcp_server)
