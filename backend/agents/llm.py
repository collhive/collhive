"""Shared LLM-call wrapper: each model's own retries on a temporary error
(one budget per model call, shared by the provider client's
transport and this module's run loop), then the setting's expanded backup
list walked in order."""

import asyncio
import contextlib
import dataclasses
import decimal
import logging
import random  # noqa: F401 — the wait rules call random.uniform; tests patch it through here
import sys
from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextvars import ContextVar
from typing import Any
from uuid import UUID

import httpx
import openai
from pydantic import ValidationError
from pydantic_ai import FunctionToolset, UsageLimits
from pydantic_ai.exceptions import (
    ContentFilterError,
    IncompleteToolCall,
    ModelAPIError,
    ModelContextWindowExceededError,
    ModelHTTPError,
    ModelRetry,
    ToolRetryError,
    UnexpectedModelBehavior,
)
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    TextPartDelta,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from backend.agents._history import (
    HistoryFit,
    agent_fixed_chars,
    has_attachments,
    input_text_chars,
    messages_chars,
)
from backend.agents.resume import turn_gathered
from backend.constants import (
    DEBUG_TRUNCATION_CHARS,
    FAILURE_KIND_OUTPUT_LIMIT,
    FAILURE_KIND_OUTPUT_RETRIES,
    FINAL_ANSWER_AGENT_PURPOSES,
    LLM_REQUEST_LIMIT,
    LLM_TEMPORARY_HTTP_STATUSES,
    MODEL_OUTPUT_LIMIT_MARKER,
    PROVIDER_ERROR_MESSAGE_MAX_CHARS,
    REDACTED_TOOL_LOOP_FEEDBACK,
    ROUTE_AGENT_PURPOSE,
    STREAM_TEXT_HOLDBACK_CHARS,
    TOOL_LOOP_AGENT_PURPOSE,
)
from backend.db.constants import CutOffReason, TraceEventType
from backend.providers.labels import model_identifier, model_label
from backend.providers.refusal import classify_model_refusal, without_links
from backend.providers.retry_policy import (
    RetryCall,
    RetryEvent,
    backoff_wait,
    retry_call,
    retry_policy_of,
)
from backend.telemetry.writer import write_trace_event, write_trace_event_streamed_as

logger = logging.getLogger(__name__)

# The temporary statuses plus 529 (Anthropic's
# `overloaded_error` as a real HTTP reply) — shared with the transport level.
_TRANSIENT_STATUS_CODES = LLM_TEMPORARY_HTTP_STATUSES

# The provider SDKs moved to `httpx2` (openai 3.x, anthropic),
# so a connection that breaks mid-stream raises an `httpx2` error, not an
# `httpx` one. Both libraries are covered; `httpx2` is imported defensively.
try:
    import httpx2
except ImportError:  # pragma: no cover — every supported install ships it
    httpx2 = None  # type: ignore[assignment]

_HTTPX_LIBS: tuple[Any, ...] = (httpx,) if httpx2 is None else (httpx, httpx2)
# A connection to the provider that broke: dropped mid-read, timed out, or
# closed mid-message — transient (the model's retries, then the backups).
_TRANSIENT_NETWORK_ERRORS: tuple[type[BaseException], ...] = tuple(
    getattr(lib, name)
    for lib in _HTTPX_LIBS
    for name in ("ConnectError", "ReadError", "ReadTimeout", "RemoteProtocolError")
)
_HTTP_ERRORS: tuple[type[BaseException], ...] = tuple(lib.HTTPError for lib in _HTTPX_LIBS)
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = tuple(
    lib.TransportError for lib in _HTTPX_LIBS
)

# Set to True by the chat handler when the client requests debug mode AND all
# security conditions are met (DEV_AUTH_BYPASS + the dev-bypass seed user).
debug_mode_ctx: ContextVar[bool] = ContextVar("debug_mode_ctx", default=False)

# Set by the chat handler to stream text chunks to the client as they arrive.
# Callback signature: async (chunk: str) -> None.
# Not set → silent (chunks are still accumulated and returned).
_text_chunk_cb: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar(
    "_text_chunk_cb", default=None
)


# Set by the chat handler to send the turn's `stream_reset`
# frame — awaited, so it reaches the client before the regenerated answer's
# first chunk (a trace-derived frame is a background task and could not
# promise that). Signature: async (reason, model) -> None, where reason is
# "connection_dropped" | "model_error" and model is "backup" | "same".
# Not set (an automation, a nested consult) -> nothing is sent.
_stream_reset_cb: ContextVar[Callable[[str, str], Awaitable[None]] | None] = ContextVar(
    "_stream_reset_cb", default=None
)


@dataclasses.dataclass(frozen=True)
class CutOff:
    """A final answer that ended on the model's output limit after some text
    the model that wrote it and the output tokens it spent."""

    model_name: str | None
    output_tokens: int | None
    reason: str = CutOffReason.LENGTH.value


# The raw provider stop reasons (``ModelResponse.provider_details
# ['finish_reason']``) that pydantic-ai ALSO maps to ``finish_reason ==
# 'length'`` but that mean the conversation filled the model's context window,
# not that the answer hit its output limit (Anthropic and Bedrock's
# ``model_context_window_exceeded``).
_CONTEXT_WINDOW_STOP_REASONS = frozenset({"model_context_window_exceeded"})


class CutOffWatch:
    """Where a turn's final-answer calls report a cut-off: the
    LAST final-answer call to finish decides (``info`` is ``None`` when it
    ended normally — a regeneration or the step-limit summary after an earlier
    call replaces it). Installed per consumer with ``watch_cut_off`` — the
    chat turn's persona run, a consult's nested run, an automation step, the
    Admin Assistant — so a nested run never leaks into the outer answer."""

    def __init__(self) -> None:
        self.info: CutOff | None = None


_cut_off_watch: ContextVar[CutOffWatch | None] = ContextVar("_cut_off_watch", default=None)


@contextlib.contextmanager
def watch_cut_off() -> Iterator[CutOffWatch]:
    """Collect whether the final answer of the code inside this block was cut
    off by the model's output limit."""
    watch = CutOffWatch()
    token = _cut_off_watch.set(watch)
    try:
        yield watch
    finally:
        _cut_off_watch.reset(token)


def cut_off_of(messages: Sequence[Any]) -> CutOff | None:
    """Whether a finished run's final model response was cut off by the model's
    output limit after some text: pydantic-ai's normalised
    ``ModelResponse.finish_reason == 'length'`` (every provider's own "length"
    / ``max_tokens`` / ``MAX_TOKENS`` is mapped to it), with non-blank text and
    no tool call — a run that ends this way returns that text as its
    successful output. An EMPTY length reply, or a half tool call, never
    reaches here: pydantic-ai raises, and the retry flag retries it."""
    final = messages[-1] if messages else None
    if not isinstance(final, ModelResponse) or final.finish_reason != "length":
        return None
    if any(isinstance(p, ToolCallPart) for p in final.parts):
        return None
    if not any(isinstance(p, TextPart) and p.content.strip() for p in final.parts):
        return None
    tokens = getattr(final.usage, "output_tokens", None)
    raw = (final.provider_details or {}).get("finish_reason")
    reason = (
        CutOffReason.CONTEXT_WINDOW if raw in _CONTEXT_WINDOW_STOP_REASONS else CutOffReason.LENGTH
    )
    return CutOff(
        model_name=final.model_name,
        output_tokens=tokens if isinstance(tokens, int) else None,
        reason=reason.value,
    )


def _note_final_answer(
    messages: Sequence[Any],
    *,
    agent_purpose: str,
    model: Any,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> None:
    """Record a cut-off final answer in the surrounding ``watch_cut_off`` and
    write its ``answer_cut_off`` trace row. Only a call whose
    purpose is a final answer counts (``FINAL_ANSWER_AGENT_PURPOSES``); never
    raises."""
    watch = _cut_off_watch.get()
    if agent_purpose not in FINAL_ANSWER_AGENT_PURPOSES:
        return
    try:
        info = cut_off_of(messages)
        if watch is not None:
            watch.info = info
        if info is None:
            return
        logger.warning(
            "Final answer cut off by the output limit (model %r, %s output tokens)",
            info.model_name,
            info.output_tokens,
        )
        if audit_event_id is not None and seq is not None:
            write_trace_event(
                audit_event_id,
                seq[0],
                TraceEventType.ANSWER_CUT_OFF,
                actor,
                {
                    "model": info.model_name,
                    "model_display_name": model_label(model).display_name,
                    "output_tokens": info.output_tokens,
                    "purpose": agent_purpose,
                    "reason": info.reason,
                },
            )
            seq[0] += 1
    except Exception:
        logger.exception("Could not record a cut-off answer")


# The DB session of the code making model calls (a
# chat turn's, an automation step's, the title generator's). A retry's wait
# — up to `retry_after_max_seconds` (an hour) per retry — commits it first
# when it is in a transaction, so the wait never pins a pooled connection
# "idle in transaction" (the pause's rule). A commit, not a rollback:
# pending work is kept, and the sessions are `expire_on_commit=False`.
# Typed `Any`: this module imports no SQLAlchemy — it calls only
# `in_transaction()` and `commit()`.
_retry_wait_session: ContextVar[Any | None] = ContextVar("_retry_wait_session", default=None)


@contextlib.contextmanager
def release_session_during_retry_waits(db: Any) -> Iterator[None]:
    """Commit *db* (when in a transaction) before every retry wait of the
    model calls made inside — at both levels."""
    token = _retry_wait_session.set(db)
    try:
        yield
    finally:
        _retry_wait_session.reset(token)


async def _release_session_before_wait() -> None:
    """Commit the caller's session before a retry wait. A commit that fails
    is logged and rolled back — so the session is
    usable again — and never raised: the wait and the retry go ahead."""
    db = _retry_wait_session.get()
    # (A stand-in session without `in_transaction` - a test double - has
    # nothing to release.)
    in_transaction = getattr(db, "in_transaction", None)
    if db is None or in_transaction is None or not in_transaction():
        return
    try:
        await db.commit()
    except Exception:  # noqa: BLE001 — never turn a retryable error into a crash
        logger.warning(
            "Committing the session before a model retry wait failed — rolling it back",
            exc_info=True,
        )
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            logger.warning("Rolling the session back after that failed too", exc_info=True)


async def release_turn_session() -> None:
    """Hand the turn's pooled connection back before a wait on the model
    commit the session the enclosing
     ``release_session_during_retry_waits`` named, when one is open. Same
     never-raises contract as the retry-wait release."""
    await _release_session_before_wait()


async def emit_text_chunk(text: str) -> None:
    """Send *text* to the turn's ``_text_chunk_cb`` as one chunk: a persona's final answer comes
    out of its tool
    loop whole, so chat relays it through the same ``text_chunk`` channel
    the streamed answering calls use. No callback set, or empty text ->
    nothing sent."""
    cb = _text_chunk_cb.get()
    if cb is not None and text:
        await cb(text)


class FinalTextStreamer:
    """Streams a tool loop's final answer to the turn's ``_text_chunk_cb``
    as it is written — pydantic-ai's
    ``event_stream_handler``, called once per model response (and per tool
    round, whose events it ignores).

    A response's text is held back until it reaches
    ``STREAM_TEXT_HOLDBACK_CHARS`` or the response ends; a response that
    starts a tool call is a tool round, and its held text is dropped, never
    streamed. Past the hold-back the text streams delta by delta.
    ``answer_streamed`` is True once a response finished with no tool call
    and every character of its text was sent — the caller then sends
    nothing more. ``emitted`` is True once the FINAL answer has started
    streaming — a chunk was sent in a response that has not (yet) started a
    tool call — after which no retry or backup may run (the client already
    shows part of the answer). Text sent by a response that then starts a
    tool call (a preamble past the hold-back) does not count: ``emitted``
    goes back to False, so a later model error is still retried and still
    moved to the backup, and the ``response`` frame replaces that text on
    the client (decision, 2026-10-04).

    Built by ``for_turn()`` only when the turn has a chunk callback (a chat
    turn, not a nested consult or an automation), so the absence of a
    streamer is the one-chunk path.
    """

    def __init__(self, cb: Callable[[str], Awaitable[None]]) -> None:
        self._cb = cb
        self.emitted = False
        self.answer_streamed = False
        # The model whose response is streaming:
        # the run's model, or its backup after a fallback — named in the
        # `llm_stream_regenerated` row of an answer that drops mid-stream.
        self.model_name: str | None = None

    @classmethod
    def for_turn(cls) -> "FinalTextStreamer | None":
        cb = _text_chunk_cb.get()
        return cls(cb) if cb is not None else None

    async def _send(self, text: str) -> None:
        if text:
            self.emitted = True
            await self._cb(text)

    async def __call__(self, ctx: Any, events: Any) -> None:
        model = getattr(ctx, "model", None)
        if model is not None:
            self.model_name = getattr(model, "model_name", None)
        held: list[str] = []
        held_len = 0
        live = False
        tool_round = False
        saw_text = False
        async for event in events:
            delta: str | None = None
            if isinstance(event, PartStartEvent):
                if isinstance(event.part, ToolCallPart):
                    tool_round = True
                    held.clear()
                    # A tool round is not the final answer: what it already
                    # sent never disarms retry or the backup.
                    self.emitted = False
                    # Nor is it what a Stop would keep as the answer.
                    record = turn_gathered.get()
                    if record is not None and record.tool_round_cb is not None:
                        record.tool_round_cb()
                elif isinstance(event.part, TextPart):
                    delta = event.part.content
            elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                delta = event.delta.content_delta
            if not delta or tool_round:
                continue
            saw_text = True
            if live:
                await self._send(delta)
                continue
            held.append(delta)
            held_len += len(delta)
            if held_len >= STREAM_TEXT_HOLDBACK_CHARS:
                live = True
                await self._send("".join(held))
                held.clear()
        if tool_round or not saw_text:
            return
        await self._send("".join(held))
        self.answer_streamed = True


def _model_can_stream(model: Any) -> bool:
    """False for the one model with no streamed request: pydantic-ai's
    ``FunctionModel`` built without a ``stream_function`` (tests only) — the
    run then goes unstreamed and the caller relays the answer as one chunk."""
    return getattr(model, "stream_function", True) is not None


def _input_for_trace(input: str | list[str | BinaryContent]) -> str:  # noqa: A002
    """Render ``input`` as a debug-friendly string.

    When *input* is a list (multi-part content with text + images), returns
    the concatenated text parts plus a placeholder for each ``BinaryContent``
    item.  When *input* is a plain string, returns it unchanged.
    """
    if isinstance(input, str):
        return input
    parts: list[str] = []
    for item in input:
        if isinstance(item, str):
            parts.append(item)
        elif isinstance(item, BinaryContent):
            parts.append(f"[image: {item.media_type}]")
        else:
            parts.append(str(item))
    return " ".join(parts)


def introspect_agent_for_trace(agent: Any) -> dict[str, Any]:
    """Best-effort introspection of a pydantic-ai ``Agent`` for the debug trace payload.

    Consolidates every attribute read used by the ``LLM_REQUEST_PAYLOAD`` debug
    trace into ONE place (the pydantic-ai 1.x -> 2.40.0 major bump).
    Before this, the same reads were duplicated between ``run_agent_with_retry``
    and ``run_agent_streaming``, so a pydantic-ai internals rename (as already
    happened once: ``agent._function_tools`` -> ``agent._function_toolset.tools``
    in 1.106) had to be fixed in two places. The next bump only needs to touch
    this function — and, per an earlier audit, ``tool_names`` is the one
    field where a public accessor is actually usable here; ``system_prompt``
    and ``output_tools`` each have their own reason (below) for staying on
    the private path even though pydantic-ai ships something public for at
    least one of them.

    Reads (all re-verified against the installed pydantic-ai 2.40.0 source, not
    from memory or docs):
      - ``tool_names`` — via the PUBLIC ``agent.toolsets`` property (returns every
        toolset registered on the agent, "including a function toolset holding
        tools that were registered on the agent directly" per its own docstring).
        The function toolset is a ``pydantic_ai.FunctionToolset`` (or a subclass,
        ``Agent``'s own ``_AgentFunctionToolset``) — both publicly exported —
        whose ``.tools: dict[str, Tool]`` field is itself public, not
        underscore-prefixed. This replaces the pre-2.40 direct read of the
        private ``agent._function_toolset.tools``; the private path is kept as a
        fallback for any object that doesn't expose ``toolsets`` (e.g. a test
        double, or a future pydantic-ai version that renames it again).
      - ``system_prompt`` — via ``agent._system_prompts``, a tuple of static
        system-prompt strings. Still PRIVATE/undocumented in 2.40.0, but NOT
        because no public accessor exists (an earlier
        version of this docstring claimed that, and it's false) — 2.40.0 ships
        ``AbstractAgent.system_prompt_parts(...)``, public and documented,
        which resolves ``self._system_prompts``/``self._system_prompt_functions``
        into ``SystemPromptPart``s. It's unusable HERE: it's ``async`` (this
        helper is sync, called inline in a `debug_mode_ctx` branch with no
        `await` available), it resolves a model and a capability from the
        agent, and it can raise ``UserError`` when no model is resolvable —
        i.e. it can raise in a code path whose entire contract is "must never
        raise". Reading the private tuple directly is cheaper and safer here;
        ``Agent.system_prompt`` (a *decorator* that registers a dynamic
        system-prompt function, not a getter of the static ones) was never a
        candidate either way.
      - ``output_tools`` — via ``agent._output_schema.toolset._tool_defs``, a list
        of ``ToolDefinition`` for structured-output tools (closed-set enum
        schemas used for supervisor routing / subagent skill selection; these
        enum values only live here, not in the function-tool list). Still
        PRIVATE in 2.40.0 — the public ``agent.toolsets`` property explicitly
        EXCLUDES output tools ("Output tools are not included", per its own
        docstring), and no other public accessor surfaces them.

    the per-run prompt is the agent's ``instructions=``, read
    from ``agent._instructions`` (private in pydantic-ai 2.55, a list of
    ``SourcedInstruction``); if that attribute is renamed the instructions part
    degrades to empty, so the DEBUG payload would show no prompt (nothing else
    breaks).

    Every field independently degrades to ``None``/empty on any failure
    (wrong shape, renamed attribute, non-Agent object) — this must NEVER raise,
    since it feeds only a debug trace payload, never the actual LLM call.

    Returns ``{"system_prompt": str, "tool_names": list[str] | None,
    "output_tools": list[dict] | None}``.
    """
    system_prompt = ""
    try:
        system_prompts = getattr(agent, "_system_prompts", ())
        # The per-run prompt is the agent's ``instructions=`` (sent on
        # every request), kept as ``SourcedInstruction``s on ``agent._instructions``.
        instructions = [
            getattr(i, "instruction", i) for i in (getattr(agent, "_instructions", None) or ())
        ]
        system_prompt = "\n\n".join(
            p for p in (*system_prompts, *instructions) if isinstance(p, str)
        )
    except Exception:
        system_prompt = ""

    tool_names: list[str] | None = None
    try:
        names: list[str] = []
        for toolset in agent.toolsets:
            if isinstance(toolset, FunctionToolset):
                names.extend(toolset.tools.keys())
        tool_names = names or None
    except Exception:
        tool_names = None
    if tool_names is None:
        # Pre-2.40 / defensive fallback for any agent-like object that doesn't
        # expose the public `toolsets` property (e.g. a test double).
        try:
            function_toolset = getattr(agent, "_function_toolset", None)
            tools = getattr(function_toolset, "tools", None)
            tool_names = list(tools.keys()) if tools else None
        except Exception:
            tool_names = None

    output_tools: list[dict] | None = None
    try:
        toolset = getattr(getattr(agent, "_output_schema", None), "toolset", None)
        tool_defs = getattr(toolset, "_tool_defs", None)
        if tool_defs:
            output_tools = [
                {
                    "name": td.name,
                    "strict": getattr(td, "strict", None),
                    "parameters_json_schema": td.parameters_json_schema,
                }
                for td in tool_defs
            ]
    except Exception:
        output_tools = None

    return {
        "system_prompt": system_prompt,
        "tool_names": tool_names,
        "output_tools": output_tools,
    }


def _coerce_decimals(value: Any) -> Any:
    """Recursively replace any ``decimal.Decimal`` in *value* with ``float``.

    Helper for ``_usage_to_jsonable`` below — walks dicts/lists/tuples so a
    ``Decimal`` nested at any depth (not just the top-level ``cost`` field)
    gets coerced. Every other type is returned unchanged.
    """
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, dict):
        return {k: _coerce_decimals(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_coerce_decimals(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_coerce_decimals(v) for v in value)
    return value


def _usage_to_jsonable(usage: Any) -> dict[str, Any]:
    """Convert a pydantic-ai ``RunUsage`` to a JSON-serialisable dict.

    THE BUG THIS PREVENTS (pydantic-ai 1.x -> 2.40.0 bump): 2.x
    added ``RunUsage.cost: Decimal | None``, populated via ``fill_response_cost()``
    (now ``_genai_prices.py`` in 2.40.0) on every priced real-provider response
    (Gemini/Claude/GPT model names all price; ``TestModel``/``FunctionModel``
    leave it ``None``, which is why the test suite alone cannot catch this).
    Plain ``dataclasses.asdict(usage)`` therefore surfaces a ``Decimal`` in the
    dict, and that dict flows into a Postgres JSONB column
    (``audit_tool_calls.token_usage``, ``audit_admin_actions.draft_payload``)
    or a WS ``send_json`` debug frame (``LLM_RESPONSE_PAYLOAD``). SQLAlchemy's
    default JSON encoder is plain ``json.dumps``, which raises
    ``TypeError: Object of type Decimal is not JSON serializable`` on that
    write — and ``backend/telemetry/writer.py``'s catch-all then silently
    swallows the failure, so the audit row simply never gets written (an
    append-only audit log failing open).

    This is the ONE chokepoint for usage serialisation in this module — every
    call site that used to do ``dataclasses.asdict(result.usage)`` calls this
    instead, so a future pydantic-ai field can't reopen the same hole.
    Recurses through nested dicts/lists/tuples (via ``_coerce_decimals``) to
    stay defensive against fields we don't know about yet. ``cost`` itself is
    kept, not dropped — it's useful data once it's a plain ``float``.
    """
    return _coerce_decimals(dataclasses.asdict(usage))


async def _prepare_history(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    kwargs: dict[str, Any],
    *,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
    usage_out: list[dict] | None = None,
    reactive: bool = False,
) -> tuple[dict[str, Any], int, bool]:
    """Settle the history THIS attempt sends, on the model it is
    about to call (``kwargs['model']`` for a backup or a regeneration, else
    the agent's own). A ``history_fit`` kwarg (``backend.agents._history
    .HistoryFit``) is replaced by the ``message_history`` that fits that
    model's window and a ``history_fit`` trace row (counts, never text) is
    written; a ready-made ``message_history`` is used as given. Returns the
    kwargs to run with, the characters this call sends as text (for
    ``input_chars``) and whether older messages were folded into the
    conversation's rolling summary for it (a call whose fit would
    leave messages out first summarises them - ``HistoryFit.prepare``;
    *reactive*: a model rejected the request as too long, so half of what was
    sent is summarised). The candidate in ``history_fit`` must be a list of
    ``{role, content}`` dicts; a malformed one raises (``agent_fixed_chars``
    itself is best effort and never does)."""
    kwargs = dict(kwargs)
    fit = kwargs.pop("history_fit", None)
    agent_chars = agent_fixed_chars(agent)
    summarised = False
    if fit is not None:
        model = kwargs.get("model") or agent.model
        messages, info = await fit.prepare(
            model,
            agent_chars=agent_chars,
            input=input,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            usage_out=usage_out,
            force=reactive,
        )
        summarised = bool(info.get("summarised"))
        kwargs["message_history"] = messages
        if audit_event_id is not None and seq is not None and (fit.candidate or fit.suffix):
            write_trace_event(audit_event_id, seq[0], TraceEventType.HISTORY_FIT, actor, info)
            seq[0] += 1
    sent = agent_chars + input_text_chars(input) + messages_chars(kwargs.get("message_history"))
    return kwargs, sent, summarised


def _write_request_payload(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    kwargs: dict[str, Any],
    agent_purpose: str,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> None:
    """The DEBUG-only ``llm_request_payload`` row of one request (written again
    for a reactive retry, whose history differs)."""
    if not (debug_mode_ctx.get() and audit_event_id is not None and seq is not None):
        return
    introspected = introspect_agent_for_trace(agent)
    model_name = getattr(agent.model, "model_name", repr(agent.model))
    write_trace_event(
        audit_event_id,
        seq[0],
        TraceEventType.LLM_REQUEST_PAYLOAD,
        actor,
        {
            "agent_purpose": agent_purpose,
            "system_prompt": introspected["system_prompt"],
            "message": _input_for_trace(input),
            "message_history": _history_to_readable(kwargs.get("message_history")),
            "model_name": model_name,
            "actor": actor,
            "tools": introspected["tool_names"],
            "output_tools": introspected["output_tools"],
        },
    )
    seq[0] += 1


def _with_stream_handler(kwargs: dict[str, Any], text_streamer: Any, model: Any) -> dict[str, Any]:
    """*kwargs* with the final answer's streamer attached when the model can stream."""
    if text_streamer is not None and _model_can_stream(model):
        return {**kwargs, "event_stream_handler": text_streamer}
    return kwargs


def _context_window_exceeded(exc: BaseException) -> bool:
    """Whether *exc* (or what it was raised from) is pydantic-ai's provider-neutral
    "the request outgrew the model's context window" error (the reactive summary trigger)."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, ModelContextWindowExceededError):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def _usage_entry(
    agent_purpose: str,
    usage: dict[str, Any],
    *,
    input_chars: int,
    input: str | list[str | BinaryContent],  # noqa: A002
    model: Any = None,
    history_kind: str | None = None,
) -> dict[str, Any]:
    """One per-call usage record: the provider's counts plus ``input_chars``
    (the characters the call sent as text, attachment bytes left
    out) and, when the call carried attachments, ``carried_attachments`` so
    the next prompt's calibration leaves it out.

    also the model that made the call (``model_id`` - the
    ``llm_models`` id, ``None`` for a model the registry did not build -
    and its ``model`` display name), its ``role`` (``primary`` or ``backup``
    with its ``backup_position``) and, for a regeneration, ``kind``: what the
    audit row's cost snapshot prices and the per-answer breakdown names."""
    label = model_label(model) if model is not None else None
    role = _model_role.get()
    entry = {
        "agent_purpose": agent_purpose,
        **usage,
        "input_chars": input_chars,
        "model_id": label.model_id if label is not None else None,
        "model": (
            (role.display_name if role is not None and role.display_name else None)
            or (label.display_name if label is not None else None)
        ),
        "role": role.role if role is not None else "primary",
    }
    if role is not None and role.position is not None:
        entry["backup_position"] = role.position
    if history_kind == "regenerate":
        entry["kind"] = "regenerate"
    if has_attachments(input):
        entry["carried_attachments"] = True
    return entry


def _note_failed_attempt(
    usage_out: list[dict] | None,
    exc: BaseException,
    agent_purpose: str,
    model: Any,
    history_kind: str | None,
) -> None:
    """A failed model attempt (a retry, a backup after it, a stream
    that dropped mid-answer) may have been billed though the run reports no
    usage for it. Record it in ``usage_out`` as an unmeasured marker - no
    invented numbers - so the answer's cost is partial (reason ``unmeasured``)
    and its tokens carry a "+". Only the model's own failures count, never the
    run's control flow (a step cap, an access denial)."""
    if usage_out is None or not _is_model_failure(exc):
        return
    try:
        entry = _usage_entry(
            agent_purpose,
            {"input_tokens": 0, "output_tokens": 0, "requests": 0, "unmeasured_requests": 1},
            input_chars=0,
            input="",
            model=model,
            history_kind=history_kind,
        )
        entry["kind"] = "failed_attempt"
        usage_out.append(entry)
    except Exception:
        pass


def _retry_feedback_of(part: Any) -> tuple[Any, str | None] | None:
    """The ``(content, tool_name)`` of a retry request part, else None.

    pydantic-ai 2.60 split the old ``RetryPromptPart`` in two: a retry that
    answers a tool call (an output tool included) is that call's own
    ``ToolReturnPart`` with ``outcome='retried'``; one that answers no call is a
    ``RetryFeedbackPart`` (no tool name). A stored ``'retry-prompt'`` part loads
    as one of those two, but a ``RetryPromptPart`` built in memory (our own
    code, a test) is still possible until v3, so it is handled too. All three
    carry ``content`` as pydantic error details (list) or the ``ModelRetry`` text.
    """
    if isinstance(part, RetryFeedbackPart):
        return part.content, None
    if isinstance(part, ToolReturnPart) and part.outcome == "retried":
        return part.content, part.tool_name
    if isinstance(part, RetryPromptPart):
        return part.content, part.tool_name
    return None


def _retry_feedback_text(content: Any) -> str:
    """A retry's content as one line: error details as ``loc: msg`` pairs."""
    if isinstance(content, list):
        return "; ".join(f"{e.get('loc', '')}: {e.get('msg', '')}" for e in content)
    return str(content)


def _history_to_readable(history: Any) -> list[dict]:
    """Convert PydanticAI ModelRequest/ModelResponse list to [{role, content}] dicts."""
    if not history:
        return []
    result = []
    for m in history:
        if isinstance(m, ModelRequest):
            texts = [str(p.content) for p in m.parts if hasattr(p, "content") and p.content]
            if texts:
                result.append({"role": "user", "content": "\n".join(texts)})
        elif isinstance(m, ModelResponse):
            texts = [str(p.content) for p in m.parts if hasattr(p, "content") and p.content]
            if texts:
                result.append({"role": "assistant", "content": "\n".join(texts)})
    return result


def _messages_to_debug(all_messages: list) -> list[dict]:
    """Convert pydantic-ai all_messages() to a compact, readable list for the debug payload.

    Covers UserPromptPart, ToolCallPart (name + args), retry feedback (a retried
    ToolReturnPart, a RetryFeedbackPart or a legacy RetryPromptPart),
    ToolReturnPart (content), and plain text parts.  Designed to make the full
    request/retry/correction exchange visible in the LLM_RESPONSE_PAYLOAD debug block.
    """
    out: list[dict] = []
    for msg in all_messages:
        if isinstance(msg, ModelRequest):
            for part in msg.parts:
                if isinstance(part, UserPromptPart):
                    out.append({"kind": "user", "content": str(part.content)})
                elif (retry := _retry_feedback_of(part)) is not None:
                    entry: dict[str, Any] = {
                        "kind": "retry_feedback",
                        "feedback": _retry_feedback_text(retry[0]),
                    }
                    if retry[1]:
                        entry["tool_name"] = retry[1]
                    out.append(entry)
                elif isinstance(part, ToolReturnPart):
                    content_val = part.content
                    out.append(
                        {
                            "kind": "tool_return",
                            "tool_name": part.tool_name,
                            "content": str(content_val)[:DEBUG_TRUNCATION_CHARS],
                        }
                    )
        elif isinstance(msg, ModelResponse):
            for part in msg.parts:
                if isinstance(part, ToolCallPart):
                    args = part.args
                    if not isinstance(args, dict):
                        try:
                            import json

                            args = json.loads(args) if args else {}
                        except Exception:
                            args = str(args)
                    out.append(
                        {
                            "kind": "tool_call",
                            "tool_name": part.tool_name,
                            "args": args,
                        }
                    )
                elif hasattr(part, "content") and part.content:
                    out.append(
                        {"kind": "assistant", "content": str(part.content)[:DEBUG_TRUNCATION_CHARS]}
                    )
    return out


def _emit_output_validation_retries(
    result: Any,
    *,
    audit_event_id: UUID,
    seq: list[int],
    actor: str,
    agent_purpose: str,
) -> None:
    """Scan result.all_messages() for retry parts (``_retry_feedback_of``), emit events.

    One ``output_validation_retry`` event per retry part.

    Called after a successful agent.run() to surface any correction steps in the
    detailed-view trace.  Increments seq[0] for each event emitted.

    when ``agent_purpose == TOOL_LOOP_AGENT_PURPOSE``, two fields
    on this event can independently name a tool before the per-call access
    check has run on it — `_build_required_args_validator` (groups/base.py)
    runs as pydantic-ai's ``args_validator``, which fires BEFORE the access chokepoint's
    `check_access` for that call: (1) the raw ``ModelRetry``
    text (→ ``feedback``), and (2) the rejected call's own arguments,
    ``prev_tool_call.args`` (→ ``rejected``) — the model's verbatim,
    possibly-freeform arguments, which can echo the skill name or its
    parameter shape even when ``feedback`` is clean. If the turn then
    completes, this function is the only thing that persists that retry
    into a trace event — live-streamed under detailed view AND returned
    verbatim on conversation reload regardless of detailed-view mode
    (`backend/services/conversations.py` returns every trace event's full
    payload; `TracePanel` just doesn't render `feedback`, so it was on the
    wire, not merely off-screen). The full, untruncated text of both fields
    is logged here (server log only) and then BOTH are replaced with a fixed
    marker / empty dict before the event reaches `write_trace_event` — the
    redaction applies to the **persisted event for everyone**, including
    admins: `backend/services/audit.py` reads the same redacted row back for
    the admin trace-payload API, so an admin sees the marker too, never the
    raw text — only the server log carries it.

    Every OTHER ``agent_purpose`` is persisted unredacted (every retry source was re-checked — the
    purposes' own ``ModelRetry`` raises
    and pydantic-ai's built-in retry prompts):

    - ``route`` (`Supervisor._route`) — names no skill: its
      output validator's ``Unknown persona …. Pick exactly one of: […]``
      and a schema failure on the closed ``persona_id`` Literal list the
      conversation's live-selected persona ids — the caller's own
      selection.
    - ``policy_guard`` — ``allowed``/``reason`` field errors, or an unknown
      output-tool name against ``'policy_verdict'``; no skill.
    - ``synthesise``/``free_prompt_step`` — plain-text
      agents with no tools or validator; pydantic-ai's ``Please return
      text.`` or ``Unknown tool name: …. No tools available.``, echoing a
      tool name the model invented from a prompt that holds no skill
      outside the caller's reach; no skill.
    - ``admin_assistant``/``wrapper_discovery``/``operation_autofill``/
      ``skill_description_draft`` — admin-only surfaces, whose reader may
      see every skill anyway. ``title_generation`` passes no
      ``audit_event_id``, so nothing is persisted.

    The tool loop's own final answer is returned unredacted too. It is not
    an RBAC leak: the loop is offered only tools the caller could reach
    when the turn started (profile-denied and disabled- or missing-server
    tools are dropped before ``Agent(...)`` is built), plus the admin-,
    author- or manifest-written text and tool results listed in UX.md
    §Skill-name Redaction (closed).
    """
    messages = result.all_messages()
    attempt = 0
    # Collect (ToolCallPart_before_retry, retry part) pairs
    # Walk through ModelResponse → ModelRequest pairs looking for a retry part
    prev_tool_call: ToolCallPart | None = None
    for msg in messages:
        if isinstance(msg, ModelResponse):
            # Track the last ToolCallPart from this response
            for part in msg.parts:
                if isinstance(part, ToolCallPart):
                    prev_tool_call = part
        elif isinstance(msg, ModelRequest):
            for part in msg.parts:
                retry = _retry_feedback_of(part)
                if retry is not None:
                    attempt += 1
                    # Build the rejected payload from the preceding ToolCallPart
                    rejected: dict[str, Any] | None = None
                    if prev_tool_call is not None:
                        raw_args = prev_tool_call.args
                        if isinstance(raw_args, dict):
                            rejected = raw_args
                        else:
                            try:
                                import json

                                rejected = json.loads(raw_args) if raw_args else {}
                            except Exception:
                                rejected = {"raw": str(raw_args)}

                    feedback = _retry_feedback_text(retry[0])

                    if agent_purpose == TOOL_LOOP_AGENT_PURPOSE:
                        # Two independent leak paths on the same event,
                        # both keyed off a call not yet access-checked — the
                        # required-args validator runs before check_access, so
                        # both `feedback` (the ModelRetry text, which names the
                        # tool) AND `rejected` (`prev_tool_call.args` — the
                        # model's verbatim, possibly-freeform arguments to
                        # that same call) can carry the skill name
                        # or its capabilities. The FULL, untruncated text is
                        # logged here (server log, admin-only, not
                        # user-reachable) — deliberately BEFORE the 500-char
                        # truncation below, so the log genuinely carries the
                        # complete text this docstring promises, not a
                        # truncated copy. Do NOT drop the event: its
                        # `attempt`/`agent_purpose` shape is still useful for
                        # admins debugging a stuck turn.
                        logger.info(
                            "tool_loop output_validation_retry (attempt %d) "
                            "full feedback [not shown to user]: %s; "
                            "rejected args [not shown to user]: %r",
                            attempt,
                            feedback,
                            rejected,
                        )
                        feedback = REDACTED_TOOL_LOOP_FEEDBACK
                        rejected = {}

                    # Truncate to 500 chars (persisted payload only — the
                    # tool_loop admin log line above already ran on the
                    # untruncated text).
                    feedback = feedback[:500]

                    write_trace_event(
                        audit_event_id,
                        seq[0],
                        TraceEventType.OUTPUT_VALIDATION_RETRY,
                        actor,
                        {
                            "agent_purpose": agent_purpose,
                            "attempt": attempt,
                            "rejected": rejected,
                            "feedback": feedback,
                        },
                    )
                    seq[0] += 1


class LLMTransientError(Exception):
    """Raised when an LLM call fails after the retry budget is exhausted."""

    def __init__(
        self,
        model_name: str,
        status_code: int | None,
        attempts: int,
        *,
        error_kind: str | None = None,
        requested_wait_ms: int | None = None,
        requested_wait_source: str = "retry_after",
    ):
        self.model_name = model_name
        self.status_code = status_code
        self.attempts = attempts
        # The kind of a provider error reported inside the
        # stream (``ProviderStreamError.error_kind``), else ``None``.
        self.error_kind = error_kind
        # Set when the provider asked for a wait longer than the
        # model's `retry_after_max_seconds` — the model stopped retrying
        # (`retry_after_exceeds_cap`); the wait it asked for, in ms.
        self.requested_wait_ms = requested_wait_ms
        # What said so — `retry_after` or `rate_limit_reset`.
        self.requested_wait_source = requested_wait_source
        kind = f", {error_kind}" if error_kind else ""
        asked = (
            f"; the provider asked to wait {requested_wait_ms} ms, over this model's cap"
            if requested_wait_ms is not None
            else ""
        )
        super().__init__(
            f"LLM call to {model_name!r} failed after {attempts} attempts "
            f"(last status: {status_code}{kind}{asked})"
        )

    @property
    def reason(self) -> str:
        """Why the model stopped: ``retry_after_exceeds_cap``
        or ``retry_exhausted``."""
        return (
            "retry_after_exceeds_cap" if self.requested_wait_ms is not None else "retry_exhausted"
        )


# ---------------------------------------------------------------------------
# Provider errors delivered inside a stream
# ---------------------------------------------------------------------------
#
# OpenAI-compatible gateways (OpenRouter) report an upstream failure as an
# ``error`` event inside an HTTP 200 SSE stream. The OpenAI SDK (and Groq's,
# the same generated client) raises it as a bare ``APIError`` with no HTTP
# status; pydantic-ai 2.40 let it through, 2.52+ wraps it as a plain
# ``ModelAPIError`` — its body is the event's ``error`` field,
# a dict or a bare string. The Anthropic SDK raises its in-stream
# ``error`` event as an ``APIStatusError`` carrying the stream's 200, which
# pydantic-ai 2.40 wrapped as a plain ``ModelAPIError`` and 2.52+ raises as a
# ``ModelHTTPError`` with the status the error type names (529 for
# ``overloaded_error``, which ``_TRANSIENT_STATUS_CODES`` does not hold).
# None of them was retried as the error it is, nor reached the backup
# list. ``normalise_provider_error`` maps them onto a ``ProviderStreamError``
# — a ``ModelHTTPError`` — at the one place every model call is made
# (``_run_agent_with_retry`` / ``_run_agent_streaming``), so the retry, the
# backup walk, the regeneration and every caller see
# the existing types. (Gemini reports an in-stream error with its numeric
# ``error.code``, which pydantic-ai already maps to a ``ModelHTTPError``.)
# The same goes for a NON-streamed 200 reply whose body is ``{"error": …}``,
# which ``OpenAIChatModel`` rejects as an invalid completion
# (``UnexpectedModelBehavior``) — only when that body is a provider error
# object. A connection that failed is not normalised: it stays a transport
# failure (``_connection_failure``), transient, ``connection_dropped``.

# Words in a provider's error type or code, in order — the first match names
# the kind. Permanent kinds go straight to the backups (no retry).
_PERMANENT_KIND_WORDS: tuple[tuple[str, str], ...] = (
    ("authentication", "auth"),
    ("unauthorized", "auth"),
    ("unauthenticated", "auth"),
    ("api_key", "auth"),
    ("invalid", "invalid_request"),
    ("context_length", "invalid_request"),
    ("too_large", "invalid_request"),
    ("permission", "permission"),
    ("forbidden", "permission"),
    ("not_found", "not_found"),
    ("billing", "billing"),
    ("insufficient_quota", "billing"),
    ("payment", "billing"),
)
_TEMPORARY_KIND_WORDS: tuple[tuple[str, str], ...] = (
    ("overload", "overloaded"),
    ("capacity", "overloaded"),
    ("rate_limit", "rate_limited"),
    ("rate limit", "rate_limited"),
    ("too_many_requests", "rate_limited"),
    ("too many requests", "rate_limited"),
    ("resource_exhausted", "rate_limited"),
    ("unavailable", "unavailable"),
    ("timeout", "timeout"),
    ("timed out", "timeout"),
    ("deadline", "timeout"),
    ("server_error", "server_error"),
    ("api_error", "server_error"),
    ("internal", "server_error"),
)
_TEMPORARY_KINDS = frozenset(kind for _, kind in _TEMPORARY_KIND_WORDS)
# The kind a numeric code names when the error carries no kind of its own.
_STATUS_KINDS = {
    401: "auth",
    402: "billing",
    403: "permission",
    404: "not_found",
    429: "rate_limited",
    502: "unavailable",
    503: "unavailable",
    504: "timeout",
    529: "overloaded",
}
# An error with no code and no recognisable kind.
PROVIDER_ERROR_KIND_UNKNOWN = "provider_error"


class ProviderStreamError(ModelHTTPError):
    """A provider error reported inside the stream, normalised
    onto ``ModelHTTPError`` so every path handles it as a provider error.

    ``status_code`` is the error's own numeric code (OpenRouter's
    ``error.code``) or ``None``; ``error_kind`` names it (``overloaded``,
    ``rate_limited``, ``invalid_request``, … — ``provider_error`` when
    nothing says); ``transient`` decides: a temporary error gets the model's retries,
    then the backup list; a permanent one goes straight to the backups.
    ``provider_message`` is the provider's message, bounded; the original
    exception is the ``__cause__``."""

    def __init__(
        self,
        *,
        model_name: str,
        status_code: int | None,
        error_kind: str,
        transient: bool,
        provider_message: str,
        source_body: dict[str, Any] | None = None,
    ) -> None:
        # The provider's own error object when it sent one (Gemini's
        # `{"error": {"status": ...}}`): ``body`` is only the bounded message,
        # and the refusal classifier needs the provider's code.
        self.source_body = source_body
        self.error_kind = error_kind
        self.transient = transient
        self.provider_message = provider_message
        super().__init__(
            status_code=status_code,  # type: ignore[arg-type]  # None: no code
            model_name=model_name,
            body=provider_message,
        )
        code = f", code {status_code}" if status_code is not None else ""
        self.message = (
            f"{model_name}: provider reported an error in a 200 reply ({error_kind}{code}): "
            f"{provider_message}"
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return (
            _rebuild_provider_stream_error,
            (
                self.model_name,
                self.status_code,
                self.error_kind,
                self.transient,
                self.provider_message,
            ),
        )


def _rebuild_provider_stream_error(
    model_name: str,
    status_code: int | None,
    error_kind: str,
    transient: bool,  # noqa: FBT001
    provider_message: str,
) -> ProviderStreamError:
    return ProviderStreamError(
        model_name=model_name,
        status_code=status_code,
        error_kind=error_kind,
        transient=transient,
        provider_message=provider_message,
    )


def _stainless_bare_api_error(exc: BaseException) -> bool:
    """A bare ``APIError`` of the OpenAI SDK (or Groq's, loaded only when a
    Groq model is in use) — raised for an ``error`` event in the stream —
    not one of its status, connection or response-validation subclasses."""
    sdks = [openai]
    groq = sys.modules.get("groq")
    if groq is not None:
        sdks.append(groq)
    for sdk in sdks:
        if isinstance(exc, sdk.APIError) and not isinstance(
            exc, sdk.APIStatusError | sdk.APIConnectionError | sdk.APIResponseValidationError
        ):
            return True
    return False


def _in_stream_error(exc: BaseException) -> tuple[object, str] | None:
    """``(body, message)`` of a provider error reported inside the stream
    (or as the body of a non-streamed 200 reply), else ``None``."""
    if _stainless_bare_api_error(exc):
        return _bare_api_error_parts(exc)
    if isinstance(exc, ModelAPIError) and exc.in_stream is True:
        # Pydantic-ai 2.60+ marks an error the provider sent inside
        # an open stream with `in_stream` and raises it as the category the
        # provider's status names (a `ModelServerError` for a 502, with the
        # status on a `ModelHTTPError`) - whatever the adapter. That flag is the
        # authority; the cause checks below stay for older/other shapes.
        cause = exc.__cause__
        if cause is not None and _stainless_bare_api_error(cause):
            return _bare_api_error_parts(cause)
        if isinstance(exc.body, dict):
            return exc.body, exc.message
    if isinstance(exc, ModelHTTPError):
        # Anthropic's in-stream `error` event since pydantic-ai 2.52: the SDK status error still
        # carries the stream's 200, but
        # pydantic-ai raises it as a ModelHTTPError with the status its error
        # type names (`overloaded_error` -> 529). Only the SDK error's own
        # status below 400 marks it — a real HTTP error reply carries its
        # >= 400 status there, and an error whose cause has no integer status
        # (Gemini's) is left as it is.
        cause = exc.__cause__
        status = getattr(cause, "status_code", None)
        body = getattr(cause, "body", None)
        if isinstance(status, int) and status < 400 and isinstance(body, dict):
            return body, exc.message
    elif isinstance(exc, ModelAPIError):
        cause = exc.__cause__
        # The OpenAI SDK's bare in-stream APIError, which pydantic-ai 2.52+
        # wraps in a plain ModelAPIError — whatever its body:
        # a gateway may send the event's `error` as a bare string.
        if cause is not None and _stainless_bare_api_error(cause):
            return _bare_api_error_parts(cause)
        # The Anthropic event before pydantic-ai 2.52: an SDK status error
        # carrying the stream's 200, wrapped as a plain ModelAPIError. A
        # connection failure carries no body, so it is not one.
        body = getattr(cause, "body", None)
        if body is None:
            body = getattr(cause, "details", None)
        status = getattr(cause, "status_code", None)
        if isinstance(body, dict) and not (isinstance(status, int) and status >= 400):
            return body, exc.message
    if isinstance(exc, UnexpectedModelBehavior) and isinstance(exc.__cause__, ValidationError):
        body = _unparsed_error_reply(exc)
        if body is not None:
            return body, exc.message
    return None


def _bare_api_error_parts(err: BaseException) -> tuple[object, str]:
    """``(body, message)`` of the SDK's bare in-stream ``APIError``. Its
    ``body`` is the event's ``error`` field; when that is a bare string
    (``{"error": "Upstream overloaded"}``) the string is the message — the
    SDK's own is a generic "An error occurred during streaming"."""
    body = getattr(err, "body", None)
    if isinstance(body, str) and body.strip():
        return body, body
    return body, str(getattr(err, "message", "") or err)


def _unparsed_error_reply(exc: UnexpectedModelBehavior) -> dict[str, Any] | None:
    """The ``{"error": …}`` object of a NON-streamed 200 reply that an
    OpenAI-compatible endpoint used to report a provider error, which
    pydantic-ai's ``OpenAIChatModel`` rejects as an invalid completion
    (``UnexpectedModelBehavior`` from a ``ValidationError``) —
    else ``None``, so a genuinely malformed reply keeps today's handling.

    pydantic-ai keeps no copy of the reply on the error, so it is read from
    the failing frame: the ``response`` the OpenAI model was validating, an
    SDK model that keeps unknown fields in ``model_extra``."""
    tb = exc.__traceback__
    while tb is not None:
        frame = tb.tb_frame
        if frame.f_code.co_filename.replace("\\", "/").endswith("pydantic_ai/models/openai.py"):
            extra = getattr(frame.f_locals.get("response"), "model_extra", None)
            error = extra.get("error") if isinstance(extra, dict) else None
            if isinstance(error, dict) and ("message" in error or "code" in error):
                return {"error": error}
        tb = tb.tb_next
    return None


def _error_fields(body: object) -> dict[str, Any]:
    """The error object of a provider error body — Anthropic's (and some
    gateways') ``{"error": {…}}`` envelope unwrapped."""
    if not isinstance(body, dict):
        return {}
    inner = body.get("error")
    return inner if isinstance(inner, dict) else body


def _match_kind(text: str, words: tuple[tuple[str, str], ...]) -> str | None:
    lowered = text.lower()
    return next((kind for word, kind in words if word in lowered), None)


def _numeric_code(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def classify_provider_error(body: object, message: str) -> tuple[int | None, str, bool]:
    """``(status_code, error_kind, transient)`` of a provider error from its
    body — OpenRouter's ``{"code": 502, "message": …}``,
    Anthropic's ``{"type": "error", "error": {"type": "overloaded_error"}}``,
    an OpenAI-style ``{"type": "server_error", "code": "rate_limit_exceeded"}``.

    Temporary: a code of 429 or 5xx; else an overloaded / rate-limited /
    unavailable / timeout / server-error kind; else no code at all.
    Permanent: any other 4xx code, or an invalid-request / auth /
    permission / not-found / billing kind. The message only names a
    temporary error's kind ("Service temporarily overloaded")."""
    fields = _error_fields(body)
    raw_code = fields.get("code")
    code = _numeric_code(raw_code)
    if code is None:
        code = _numeric_code(fields.get("status"))
    if code is not None and code < 400:
        code = None
    labels = " ".join(
        v
        for v in (raw_code, fields.get("type"), fields.get("status"))
        if isinstance(v, str) and _numeric_code(v) is None
    )
    named = _match_kind(labels, _PERMANENT_KIND_WORDS) or _match_kind(labels, _TEMPORARY_KIND_WORDS)
    if code is not None:
        transient = code == 429 or code >= 500
    elif named is not None:
        transient = named in _TEMPORARY_KINDS
    else:
        transient = True
    kind = named if named is not None and (named in _TEMPORARY_KINDS) == transient else None
    if kind is None and transient:
        kind = _match_kind(message, _TEMPORARY_KIND_WORDS)
    if kind is None and code is not None:
        kind = _STATUS_KINDS.get(code) or ("server_error" if code >= 500 else "invalid_request")
    return code, kind or PROVIDER_ERROR_KIND_UNKNOWN, transient


def _bounded(text: str) -> str:
    text = " ".join(text.split())
    if len(text) <= PROVIDER_ERROR_MESSAGE_MAX_CHARS:
        return text
    return text[: PROVIDER_ERROR_MESSAGE_MAX_CHARS - 1] + "…"


def normalise_provider_error(exc: BaseException, model_name: str) -> BaseException:
    """*exc* as a ``ProviderStreamError`` when it is a provider error
    reported inside the stream, else *exc* unchanged."""
    if isinstance(exc, ProviderStreamError):
        return exc
    parts = _in_stream_error(exc)
    if parts is None:
        return exc
    body, message = parts
    provider_message = _error_fields(body).get("message")
    if isinstance(provider_message, str) and provider_message.strip():
        message = provider_message
    code, kind, transient = classify_provider_error(body, message)
    name = getattr(exc, "model_name", None) or model_name
    return ProviderStreamError(
        model_name=name,
        status_code=code,
        error_kind=kind,
        transient=transient,
        provider_message=_bounded(message),
        source_body=body if isinstance(body, dict) else None,
    )


async def _provider_errors_normalised[T](call: Awaitable[T], model: Any) -> T:
    """Await *call* — one model run — raising a provider error reported
    inside the stream as a ``ProviderStreamError`` chained from the
    original. Everything else propagates unchanged."""
    try:
        return await call
    except Exception as exc:
        normalised = normalise_provider_error(exc, getattr(model, "model_name", repr(model)))
        if normalised is exc:
            raise
        assert isinstance(normalised, ProviderStreamError)
        logger.warning(
            "Model %r reported an error inside the stream (%s, code=%s, %s): %s",
            normalised.model_name,
            normalised.error_kind,
            normalised.status_code,
            "temporary" if normalised.transient else "permanent",
            normalised.provider_message,
        )
        raise normalised from exc


class FallbackCannotReadAttachmentsError(Exception):
    """The primary model failed and the backup cannot read the turn's attachment(s).

    a backup engages after the primary exhausts its retry or
    fails hard, and used to receive exactly the primary's input — attachment
    bytes included — so a backup without the attachment's modality got them
    and the provider rejected the request: a provider error instead of a
    fallback. The fallback wrappers below raise this INSTEAD of calling such
    a backup (its ``Backup.skip_reason`` is ``attachments_unreadable``) when no
    other backup could be called, chained from the primary's own error. A
    persona's tool-less run turns it into a direct answer on the
    Supervisor's model; anywhere else it ends the turn with a clear message
    (``backend/api/chat.py``).
    """

    def __init__(self, primary_model_name: str, fallback_model_name: str | None):
        self.primary_model_name = primary_model_name
        self.fallback_model_name = fallback_model_name
        super().__init__(
            f"Primary model {primary_model_name!r} failed and backup model "
            f"{fallback_model_name!r} cannot read the attached file(s)"
        )


# Why a backup is not called — the
# `llm_fallback_skipped` trace row's `reason`.
SKIP_MODEL_DISABLED = "model_disabled"
SKIP_PROVIDER_DISABLED = "provider_disabled"
SKIP_UNAVAILABLE = "unavailable"
SKIP_ATTACHMENTS_UNREADABLE = "attachments_unreadable"


@dataclasses.dataclass(frozen=True)
class Backup:
    """One model of a setting's EXPANDED backup list, in attempt order
    the built model, or — when it must not be called
    — ``skip_reason`` (``model_disabled`` / ``provider_disabled`` /
    ``unavailable``: it cannot be built; ``attachments_unreadable``: it
    cannot read the turn's attachments). Built by
    ``backend.agents.backups.resolve_backups``; the fallback wrappers below
    walk the list."""

    name: str
    model: Any | None = None
    model_id: UUID | None = None
    via_chain: str | None = None
    skip_reason: str | None = None
    # The model's declared modalities, read with the expansion
    # — what ``backend.agents.backups`` checks attachments and images
    # against, with no per-backup query.
    modalities: tuple[str, ...] = ()
    # The model's admin-facing name (``llm_models.display_name``) when the
    # backup came from a model setting — ``name`` is the provider's model
    # identifier for a built model. What the employee's recovery line names
    # under Detailed view.
    display_name: str | None = None

    @property
    def usable(self) -> bool:
        return self.model is not None and self.skip_reason is None

    @classmethod
    def of(cls, model: Any, *, model_id: UUID | None = None) -> "Backup":
        """A usable backup for an already-built *model*."""
        return cls(name=getattr(model, "model_name", repr(model)), model=model, model_id=model_id)

    def unreadable(self) -> "Backup":
        """This backup, skipped because it cannot read the turn's input."""
        return dataclasses.replace(self, skip_reason=SKIP_ATTACHMENTS_UNREADABLE)


class BackupList(list[Backup]):
    """The models AFTER the one a run starts on, in attempt order (issue
    a setting is ONE list, the run starts on its first usable model).
    ``leading_skips`` — the models BEFORE it that were skipped as unusable
    (disabled model or provider, cannot be built): the fallback wrappers
    trace each as ``llm_fallback_skipped`` (position 0 — ahead of the first
    call) before the run's first call, so a disabled first choice leaves the
    same trace a disabled backup always did. A plain ``list`` of backups
    works everywhere a ``BackupList`` does, with no leading skips."""

    def __init__(
        self, items: Iterable[Backup] = (), *, leading_skips: Iterable[Backup] = ()
    ) -> None:
        super().__init__(items)
        self.leading_skips: tuple[Backup, ...] = tuple(leading_skips)


def _leading_skips(backups: "Sequence[Backup]") -> tuple[Backup, ...]:
    return getattr(backups, "leading_skips", ())


def first_usable(backups: "Sequence[Backup]") -> Backup | None:
    """The first backup that may be called — the one regeneration runs on it, else on the same
    model."""
    return next((b for b in backups if b.usable), None)


# ---------------------------------------------------------------------------
# Model attribution
# ---------------------------------------------------------------------------
#
# Every model call the wrappers below make is recorded in the current
# ``ModelStep`` — one agent step and purpose — and the step writes ONE
# ``llm_step_models`` trace row when it ends, naming every model it called,
# in order, with its role (primary / backup N / via chain). A step is
# opened by the first wrapper call of a purpose (``_step_scope``), so a
# one-call purpose (routing, the guard, a title, a skill description) needs
# no bookkeeping of its own; a step that spans several wrapper calls (a
# persona's run: its tool loop, a tools-free answer, a regeneration) opens
# it explicitly with ``model_step``. A wrapper call of ANOTHER purpose inside
# it (the guard screening an employee's note mid-run) gets its own step.


@dataclasses.dataclass(frozen=True)
class _Role:
    """The role of the model a call runs on: ``primary`` (the setting's own
    model) or ``backup`` (``position`` in the setting's expanded list)."""

    role: str
    position: int | None = None
    via_chain: str | None = None
    display_name: str | None = None


# Set by the fallback walk and the regeneration around a backup's call;
# unset (``None``) means the primary.
_model_role: ContextVar[_Role | None] = ContextVar("_model_role", default=None)


def _backup_role(backups: Sequence[Backup], backup: Backup) -> _Role:
    position = next((i for i, b in enumerate(backups, start=1) if b is backup), None)
    return _Role("backup", position, backup.via_chain, backup.display_name)


def _display_name(model: Any) -> str:
    """The display name of the model a call runs on: the backup's own (from
    the expansion) when the call runs on a backup, else the model's tag."""
    role = _model_role.get()
    if role is not None and role.display_name:
        return role.display_name
    return model_label(model).display_name


def _usage_counts(usage: Any) -> tuple[int, int, int]:
    def _int(name: str) -> int:
        value = getattr(usage, name, 0)
        return value if isinstance(value, int) else 0

    return _int("input_tokens"), _int("output_tokens"), _int("requests")


def _is_model_failure(exc: BaseException) -> bool:
    """A failure of the model itself — not the run's own control flow (a
    tool loop's step cap, the repeat-call guard, an access denial)."""
    return isinstance(
        exc, (ModelAPIError, UnexpectedModelBehavior, LLMTransientError, *_HTTP_ERRORS)
    )


@dataclasses.dataclass
class TurnModels:
    """The models a chat turn (or an automation step) actually called, for its
    audit row. Filled by ``ModelStep.begin`` from the model each
    call RUNS on - the same source as the ``llm_step_models`` trace row, never
    the configured first choice - so a call that moved to a backup names the
    backup. ``routing_id`` is set only when the Supervisor made a routing call
    (two or more personas); ``answer_id`` is the model of the persona's own run
    that wrote the answer, or on a failure the last one tried (a nested
    consult's model never counts)."""

    routing_id: UUID | None = None
    answer_id: UUID | None = None


# The steps whose model writes the answer: the persona's run, and the summary that ends a
# run stopped at its tool-call limit (the synthesising model is then the answer's).
_ANSWER_WRITING_PURPOSES = frozenset({TOOL_LOOP_AGENT_PURPOSE, "synthesise"})

turn_models: ContextVar[TurnModels | None] = ContextVar("turn_models", default=None)


def _uuid_or_none(value: str | None) -> UUID | None:
    try:
        return UUID(value) if value else None
    except ValueError:
        return None


@dataclasses.dataclass
class _StepModel:
    """One model a step called."""

    display_name: str
    identifier: str
    provider: str | None
    role: str
    backup_position: int | None
    via_chain: str | None
    calls: int = 0
    retries: int = 0
    succeeded: int = 0
    failed: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    requests: int = 0
    # Set when a call to this model ended on its output limit.
    failure_kind: str | None = None

    @property
    def key(self) -> tuple[str, str, int | None]:
        return (self.identifier, self.role, self.backup_position)

    def retry(self) -> None:
        self.calls += 1
        self.retries += 1

    def ok(self, usage: Any) -> None:
        self.succeeded += 1
        i, o, r = _usage_counts(usage)
        self.input_tokens += i
        self.output_tokens += o
        self.requests += r

    def fail(self, exc: BaseException) -> None:
        if _is_model_failure(exc):
            self.failed += 1
            kind = _kind_of(exc)
            if kind in (FAILURE_KIND_OUTPUT_LIMIT, FAILURE_KIND_OUTPUT_RETRIES):
                self.failure_kind = kind

    def public(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "display_name": self.display_name,
            "identifier": self.identifier,
            "provider": self.provider,
            "role": self.role,
            "calls": self.calls,
            "retries": self.retries,
            # Only a model none of whose calls answered is marked failed.
            "failed": self.failed > 0 and self.succeeded == 0,
        }
        if self.failure_kind is not None:
            entry["failure_kind"] = self.failure_kind
        if self.backup_position is not None:
            entry["backup_position"] = self.backup_position
        if self.via_chain:
            entry["via_chain"] = self.via_chain
        return entry

    def usage(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "requests": self.requests,
        }


class ModelStep:
    """The models one agent step and purpose called — written
    as ONE ``llm_step_models`` trace row when the step ends (``write``):
    ``{purpose, models: [...], usage: [...]}``, ``usage`` aligned with
    ``models``. The row is persisted whole (admin audit data); its streamed
    copy carries ``usage`` only when the turn's DEBUG is on
    (``debug_mode_ctx`` — the DEBUG grant and the client's own switch)."""

    def __init__(
        self,
        *,
        purpose: str,
        agent_purpose: str,
        audit_event_id: UUID | None,
        seq: list[int] | None,
        actor: str,
    ) -> None:
        self.purpose = purpose
        self.agent_purpose = agent_purpose
        self.audit_event_id = audit_event_id
        self.seq = seq
        self.actor = actor
        self.models: list[_StepModel] = []

    def begin(self, model: Any) -> _StepModel:
        """Record one run started on *model* and return its entry."""
        role = _model_role.get()
        label = model_label(model)
        entry = _StepModel(
            display_name=(role.display_name if role and role.display_name else None)
            or label.display_name,
            identifier=label.identifier or model_identifier(model),
            provider=label.provider,
            role=role.role if role is not None else "primary",
            backup_position=role.position if role is not None else None,
            via_chain=role.via_chain if role is not None else None,
        )
        existing = next((m for m in self.models if m.key == entry.key), None)
        if existing is None:
            self.models.append(entry)
            existing = entry
        existing.calls += 1
        self._note_turn_model(label.model_id)
        return existing

    def _note_turn_model(self, model_id: str | None) -> None:
        """Record the model this call runs on in the turn's ``TurnModels``
        the routing call, or the persona's own run (not a
         consult's nested one, whose purpose is ``consult``)."""
        record = turn_models.get()
        parsed = _uuid_or_none(model_id)
        if record is None or parsed is None:
            return
        if self.agent_purpose == ROUTE_AGENT_PURPOSE:
            record.routing_id = parsed
        elif self.agent_purpose in _ANSWER_WRITING_PURPOSES and self.purpose == self.agent_purpose:
            record.answer_id = parsed

    def payload(self, *, with_usage: bool) -> dict[str, Any]:
        out: dict[str, Any] = {
            "purpose": self.purpose,
            "models": [m.public() for m in self.models],
        }
        if with_usage:
            out["usage"] = [m.usage() for m in self.models]
        return out

    def write(self) -> None:
        if not self.models or self.audit_event_id is None:
            return
        if self.seq is None:
            # An audit id with no sequence counter is a miswired
            # caller — the row cannot be placed, so say so.
            logger.warning(
                "llm_step_models row for the %r step not written: audit_event_id %s "
                "was given without a seq counter",
                self.purpose,
                self.audit_event_id,
            )
            return
        write_trace_event_streamed_as(
            self.audit_event_id,
            self.seq[0],
            TraceEventType.LLM_STEP_MODELS,
            self.actor,
            self.payload(with_usage=True),
            self.payload(with_usage=debug_mode_ctx.get()),
        )
        self.seq[0] += 1


_model_step: ContextVar[ModelStep | None] = ContextVar("_model_step", default=None)


@contextlib.contextmanager
def _open_step(step: ModelStep) -> Iterator[ModelStep]:
    step_token = _model_step.set(step)
    # A new step's first call runs on its own primary, whatever role the
    # enclosing step's call had (a guard screening a note on a backup's run).
    role_token = _model_role.set(None)
    try:
        yield step
    finally:
        _model_role.reset(role_token)
        _model_step.reset(step_token)
        step.write()


@contextlib.contextmanager
def model_step(
    purpose: str,
    *,
    agent_purpose: str,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> Iterator[ModelStep]:
    """Open a step that spans several wrapper calls of *agent_purpose* (a
    persona's run) — its row is written when the block ends,
    raised or not. *purpose* is what the row says (``consult`` for a
    nested consult run, else *agent_purpose*)."""
    with _open_step(
        ModelStep(
            purpose=purpose,
            agent_purpose=agent_purpose,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
        )
    ) as step:
        yield step


@contextlib.contextmanager
def _step_scope(
    agent_purpose: str, *, audit_event_id: UUID | None, seq: list[int] | None, actor: str
) -> Iterator[ModelStep]:
    """The step a wrapper call records into: the open step of the same
    *agent_purpose*, else a new one-call step (written when the call ends)."""
    current = _model_step.get()
    if current is not None and current.agent_purpose == agent_purpose:
        yield current
        return
    with model_step(
        agent_purpose,
        agent_purpose=agent_purpose,
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
    ) as step:
        yield step


# The one documented place a model call runs with
# no trace to name it in — the personal-skill SAVE-time guard screen (issue
# no turn, so no audit event; the save logs its outcome instead). Set
# only there, by ``unattributed_model_calls``; the test suite's runtime
# backstop (``backend/tests/conftest.py``) fails any other model call that is
# not inside an attributable step.
_unattributed_reason: ContextVar[str | None] = ContextVar("_unattributed_reason", default=None)


@contextlib.contextmanager
def unattributed_model_calls(reason: str) -> Iterator[None]:
    """Mark the model calls inside as deliberately unattributed — *reason*
    says why. Only the personal-skill save-time screen uses it."""
    token = _unattributed_reason.set(reason)
    try:
        yield
    finally:
        _unattributed_reason.reset(token)


def model_call_unattributed() -> str | None:
    """Why a model call made now would go unnamed in Detailed view — no
    model step open, or one with no trace to write to — else ``None`` (also
    ``None`` inside ``unattributed_model_calls``). Read by the test suite's
    runtime backstop around every pydantic-ai ``Agent`` run."""
    if _unattributed_reason.get() is not None:
        return None
    step = _model_step.get()
    if step is None:
        return "no model step is open (the call bypassed backend.agents.llm's wrappers)"
    if step.audit_event_id is None or step.seq is None:
        return (
            f"the {step.purpose!r} step has no audit_event_id/seq, so its "
            "llm_step_models row cannot be written"
        )
    return None


def _current_step() -> ModelStep:
    step = _model_step.get()
    if step is None:  # pragma: no cover — every public wrapper opens one
        raise RuntimeError("model call outside a model step")
    return step


def _trace_skip(
    backup: Backup,
    *,
    position: int,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> None:
    logger.warning(
        "Backup model %r skipped (%s) — moving to the next", backup.name, backup.skip_reason
    )
    if audit_event_id is not None and seq is not None:
        write_trace_event(
            audit_event_id,
            seq[0],
            TraceEventType.LLM_FALLBACK_SKIPPED,
            actor,
            {
                "model": backup.name,
                # What Detailed view names it by.
                "model_display_name": backup.display_name or backup.name,
                "backup_position": position,
                "reason": backup.skip_reason,
                "via_chain": backup.via_chain,
            },
        )
        seq[0] += 1


def _trace_leading_skips(
    backups: "Sequence[Backup]",
    *,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> None:
    """Trace the models skipped AHEAD of the run's first call (the list's first choices that are
    unusable — ``BackupList.leading_skips``)
    as ``llm_fallback_skipped``, ``backup_position`` 0."""
    for skipped in _leading_skips(backups):
        _trace_skip(skipped, position=0, audit_event_id=audit_event_id, seq=seq, actor=actor)


def _trace_fallback(
    from_name: str,
    backup: Backup,
    exc: BaseException,
    *,
    from_display_name: str,
    position: int,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> None:
    reason = exc.reason if isinstance(exc, LLMTransientError) else "model_error"
    logger.warning(
        "Model %r failed (%s) — switching to backup model %r", from_name, reason, backup.name
    )
    if audit_event_id is not None and seq is not None:
        write_trace_event(
            audit_event_id,
            seq[0],
            TraceEventType.LLM_FALLBACK,
            actor,
            {
                "from_model": from_name,
                # The failed model's display name, for the
                # "Switched from … to …" line.
                "from_model_display_name": from_display_name,
                "to_model": backup.name,
                "to_backup_position": position,
                # The admin-facing name — what the `recovery` frame's
                # `model_name` carries under Detailed view.
                "to_model_display_name": backup.display_name or backup.name,
                "status_code": getattr(exc, "status_code", None),
                # An in-stream provider error's kind.
                "error_kind": _kind_of(exc),
                "reason": reason,
                # The wait the provider asked for, when it was
                # over the model's cap (`retry_after_exceeds_cap`).
                **(
                    {
                        "requested_wait_ms": exc.requested_wait_ms,
                        # `retry_after` | `rate_limit_reset`.
                        "wait_source": exc.requested_wait_source,
                    }
                    if isinstance(exc, LLMTransientError) and exc.requested_wait_ms is not None
                    else {}
                ),
                "via_chain": backup.via_chain,
            },
        )
        seq[0] += 1


def _trace_refusal(
    exc: Exception,
    display_name: str,
    *,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> None:
    """The walk is exhausted on a permanent provider refusal:
    name the model on the exception (``model_display_name``, what the caller's
    log line uses) and write ONE ``llm_refused`` row — Detailed view / debug
    only. Anything else is left alone."""
    refusal = classify_model_refusal(exc)
    if refusal is None:
        return
    exc.model_display_name = display_name  # type: ignore[attr-defined]
    if audit_event_id is None or seq is None:
        return
    write_trace_event(
        audit_event_id,
        seq[0],
        TraceEventType.LLM_REFUSED,
        actor,
        {
            "model": getattr(exc, "model_name", None),
            "model_display_name": display_name,
            # Employees with Detailed view read this row: no account links.
            **{**refusal.payload(), "message": without_links(refusal.message)},
        },
    )
    seq[0] += 1


async def _walk_backups[T](
    primary_exc: Exception,
    primary_name: str,
    backups: "Sequence[Backup]",
    call: Callable[[Backup], Awaitable[T]],
    *,
    primary_model: Any,
    shown: Callable[[], bool],
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
    attempts: list[Backup] | None = None,
) -> T:
    """The fallback walk: after the primary failed
    (its own retries spent), each backup in order — an unusable one is
    not called, a ``llm_fallback_skipped`` row says why; a
    usable one gets an ``llm_fallback`` row and ``call(backup)``, which is
    one attempt plus the backup model's own retries on a transient error (``run_agent_with_retry`` /
    ``run_agent_streaming``). The first answer
    wins. Nothing moves once the answer has been shown (*shown*): that
    failure propagates for the regeneration.

    Exhausted: when no backup was called and one was skipped only because
    it cannot read the turn's attachments, ``FallbackCannotReadAttachmentsError``
    (the clear refusal); otherwise the last failure — the primary's
    when nothing was called — propagates unchanged.

    *attempts*, when given, collects every backup called, in order — what the regeneration must not
    go back to (``regenerate_final_answer``).
    *shown* returning ``True`` also stops the walk before it starts (the
    Admin Assistant's "never re-run after a write")."""
    if shown():
        raise primary_exc
    last_exc: Exception = primary_exc
    from_name = primary_name
    from_display = _display_name(primary_model)
    called = False
    unreadable: Backup | None = None
    for position, backup in enumerate(backups, start=1):
        if not backup.usable:
            if backup.skip_reason == SKIP_ATTACHMENTS_UNREADABLE and unreadable is None:
                unreadable = backup
            _trace_skip(
                backup, position=position, audit_event_id=audit_event_id, seq=seq, actor=actor
            )
            continue
        _trace_fallback(
            from_name,
            backup,
            last_exc,
            from_display_name=from_display,
            position=position,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
        )
        called = True
        if attempts is not None:
            attempts.append(backup)
        # The backup's calls are recorded with its role.
        role_token = _model_role.set(
            _Role("backup", position, backup.via_chain, backup.display_name)
        )
        try:
            return await call(backup)
        except (LLMTransientError, ModelHTTPError) as exc:
            if shown():
                raise
            last_exc = exc
            from_name = backup.name
            from_display = backup.display_name or backup.name
        finally:
            _model_role.reset(role_token)
    if not called and unreadable is not None:
        logger.warning(
            "Primary model %r failed — backup model %r cannot read the turn's attachment(s); "
            "not falling back to it",
            primary_name,
            unreadable.name,
        )
        raise FallbackCannotReadAttachmentsError(primary_name, unreadable.name) from primary_exc
    _trace_refusal(last_exc, from_display, audit_event_id=audit_event_id, seq=seq, actor=actor)
    raise last_exc


def is_output_limit(exc: BaseException) -> bool:
    """Whether *exc* is the model's reply hitting its token limit:
    pydantic-ai's ``UnexpectedModelBehavior`` carrying
    ``MODEL_OUTPUT_LIMIT_MARKER`` (no usable output before the limit), or its
    ``IncompleteToolCall`` (the same limit hit mid tool call). A content-filter
    stop (``ContentFilterError``) and every other ``UnexpectedModelBehavior`` are not."""
    if isinstance(exc, IncompleteToolCall):
        return True
    return (
        isinstance(exc, UnexpectedModelBehavior)
        and not isinstance(exc, ContentFilterError)
        and MODEL_OUTPUT_LIMIT_MARKER in str(exc)
    )


def is_output_retries_exhausted(exc: BaseException) -> bool:
    """Whether *exc* is a model that kept replying in a form the call could
    not use until pydantic-ai's output-retry ceiling ended the run: an ``UnexpectedModelBehavior``
    whose cause chain contains a
    ``ToolRetryError`` (e.g. prose where a tool call was required - "Please
    include your response in a tool call."). Anchored on the TYPE, not on the
    message. A chain that contains a ``ModelRetry`` is NOT this: an output
    validator's ``ModelRetry`` exhausted is a different failure (on a
    ToolOutput agent the cause is the ``ModelRetry`` itself; on a text-output
    agent pydantic-ai wraps it as ``ToolRetryError`` -> ``ModelRetry``). A
    schema ``ValidationError`` on the output tool, and a function tool's retry
    exhaustion, are not told apart from each other by type or structure
    (both are ``UnexpectedModelBehavior`` -> ``ValidationError``), so neither
    is this. The output-limit cases are checked first."""
    if (
        not isinstance(exc, UnexpectedModelBehavior)
        or isinstance(exc, ContentFilterError)
        or is_output_limit(exc)
    ):
        return False
    seen: set[int] = set()
    tool_retry = False
    cause: BaseException | None = exc.__cause__ or exc.__context__
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, ModelRetry):
            return False
        tool_retry = tool_retry or isinstance(cause, ToolRetryError)
        seen.add(id(cause))
        cause = cause.__cause__ or cause.__context__
    return tool_retry


def _output_retries_kwargs(model: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """``agent.run``'s per-run ``retries`` for the model RUNNING:
    its ``llm_models.output_retries`` as pydantic-ai's OUTPUT budget only
    (``{"output": n}`` - a partial dict, so the agent's ``retries=2`` keeps
    governing tool retries). Per run, so a backup hop - the same agent with
    another ``model`` - runs under the backup's own setting. A caller that
    passes its own ``retries`` keeps it."""
    if "retries" in kwargs:
        return {}
    return {"retries": {"output": retry_policy_of(model).settings.output_retries}}


def _is_transient(exc: Exception) -> bool:
    if isinstance(exc, ProviderStreamError):  # classified when normalised
        return exc.transient
    if is_output_limit(exc):  # one retry, then the backups
        return True
    if is_output_retries_exhausted(exc):  # one retry, then the backups
        return True
    if isinstance(exc, ModelHTTPError) and exc.status_code in _TRANSIENT_STATUS_CODES:
        return True
    return _connection_failure(exc)


def _connection_failure(exc: BaseException) -> bool:
    """A model call that failed because its connection to the provider did
    a raw ``httpx`` / ``httpx2`` error from a stream that
     broke mid-read, or pydantic-ai's plain ``ModelAPIError`` wrapping an
     SDK connection error (``APIConnectionError`` / ``APITimeoutError``) or a
     transport error — no provider body, nothing the provider reported."""
    if isinstance(exc, _TRANSIENT_NETWORK_ERRORS):
        return True
    if isinstance(exc, ModelAPIError) and not isinstance(exc, ModelHTTPError):
        return isinstance(exc.__cause__, (*_TRANSPORT_ERRORS, *_sdk_connection_errors()))
    return False


def _sdk_connection_errors() -> tuple[type[BaseException], ...]:
    """The provider SDKs' connection-error classes (each SDK's
    ``APIConnectionError``, its timeout a subclass) — Anthropic's and Groq's
    only when loaded."""
    errors: list[type[BaseException]] = [openai.APIConnectionError]
    for name in ("anthropic", "groq"):
        sdk = sys.modules.get(name)
        if sdk is not None and hasattr(sdk, "APIConnectionError"):
            errors.append(sdk.APIConnectionError)
    return tuple(errors)


def _status_of(exc: Exception) -> int | None:
    return exc.status_code if isinstance(exc, ModelHTTPError) else None


def _kind_of(exc: BaseException) -> str | None:
    """The kind of a provider error reported inside the stream
    — on a ``ProviderStreamError`` or the ``LLMTransientError`` its retry
    raised — else ``None``: what the failure rows name besides the code."""
    if isinstance(exc, ProviderStreamError | LLMTransientError):
        return exc.error_kind
    if is_output_limit(exc):
        return FAILURE_KIND_OUTPUT_LIMIT
    if is_output_retries_exhausted(exc):
        return FAILURE_KIND_OUTPUT_RETRIES
    return None


def _model_name_of(exc: Exception, agent: Any) -> str:
    if isinstance(exc, ModelAPIError):
        return exc.model_name
    return getattr(agent.model, "model_name", repr(agent.model))


class AnswerRegenerationFailedError(Exception):
    """A final answer dropped mid-stream, was reset and regenerated once, and
    the regeneration failed too. Never retried again — the turn
    ends with the retryable ``answer_interrupted`` error (``backend/api/chat.py``),
    and the employee's ↻ Retry applies."""

    def __init__(self, model_name: str | None) -> None:
        self.model_name = model_name
        super().__init__(
            f"The answer dropped mid-stream and its one regeneration on {model_name!r} failed too"
        )


def stream_failure_regenerable(exc: BaseException) -> bool:
    """Whether a final answer that failed AFTER text was shown is the
    model's failure, so regenerating it can help: a provider
    error (``ModelAPIError`` / ``ModelHTTPError``), a dropped connection
    (``httpx`` / ``httpx2`` ``HTTPError``), a malformed stream (``UnexpectedModelBehavior``).
    Anything else — the client gone (``WebSocketDisconnect``), a bug —
    propagates unchanged. So does a content-filter stop
    (``ContentFilterError``, an ``UnexpectedModelBehavior``): the provider
    refused the content, and writing the same answer again would be refused
    again."""
    if isinstance(exc, ContentFilterError):
        return False
    return isinstance(
        exc, (ModelAPIError, UnexpectedModelBehavior, LLMTransientError, *_HTTP_ERRORS)
    )


def _failure_name(exc: BaseException) -> str:
    """The class name a failure is reported under: a connection failure that
    pydantic-ai wrapped as a plain ``ModelAPIError`` (as 2.55 does for a
    stream that breaks mid-read — ``ModelAPIError`` from the SDK's
    ``APIConnectionError`` from ``httpx2.ReadError``) is named by
    the innermost error it wraps (``ReadError``), else the failure's own."""
    if not (
        isinstance(exc, ModelAPIError)
        and not isinstance(exc, ModelHTTPError)
        and _connection_failure(exc)
    ):
        return type(exc).__name__
    root: BaseException = exc
    while root.__cause__ is not None:
        root = root.__cause__
    return type(root).__name__


def _stream_reset_reason(exc: BaseException) -> str:
    """``connection_dropped`` for a transport failure (the connection to the
    provider broke); ``model_error`` for anything the provider reported. A
    plain ``ModelAPIError`` counts as a dropped connection only when it wraps
    one (``_connection_failure``): since pydantic-ai 2.52/2.54 it also carries
    Hugging Face's in-stream errors, Mistral's sub-400 errors and an
    undecodable 200 body."""
    if isinstance(exc, _TRANSPORT_ERRORS) or _connection_failure(exc):
        return "connection_dropped"
    return "model_error"


class _ChunkTracker:
    """Wraps the turn's ``_text_chunk_cb`` to note whether any chunk of an
    answer reached the client — what tells a final answer that
    dropped mid-stream from one that failed before showing anything."""

    def __init__(self, cb: Callable[[str], Awaitable[None]]) -> None:
        self._cb = cb
        self.emitted = False

    async def __call__(self, chunk: str) -> None:
        self.emitted = True
        await self._cb(chunk)


async def regenerate_final_answer[T](
    exc: BaseException,
    *,
    regenerate: Callable[[Any | None], Awaitable[T]],
    from_model_name: str | None,
    backups: Sequence[Backup],
    same_model_name: str | None,
    tried: Sequence[Backup] = (),
    primary_model: Any = None,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> T:
    """Regenerate a final answer that failed after text was shown — ONCE.
    The caller has checked that text reached the client and
     that ``stream_failure_regenerable(exc)``.

     1. The turn's ``stream_reset`` frame is sent (``_stream_reset_cb``,
        awaited): the client discards the partial text.
     2. ``llm_stream_regenerated`` is written to the trace (``reason``,
        ``model``: backup | same, ``from_model``, ``to_model``,
        ``status_code``, ``error``).
        ``from_model`` is *from_model_name*, else the failed call's own
        (a provider error names its model).
     3. ``regenerate(model)`` runs once — *model* is the FIRST USABLE backup
        of the expanded list that has not already been tried in this call
        (enabled, can
        read the input, not in *tried* — the backups already called, the
        one that dropped included), else the model that was streaming (the
        last of *tried*, or ``None`` — the agent's own model). The list is
        never walked mid-answer. It streams as normal and re-runs no tool:
        each caller passes a tools-free call.

     A failure of the regeneration is never regenerated again: a
     regenerable one raises ``AnswerRegenerationFailedError`` (chained), any
     other propagates unchanged.

     the row also names both models by display name
     (``from_model_display_name`` / ``to_model_display_name``, the primary's
     from *primary_model*'s tag), and the regenerated call is recorded in the
     step's ``llm_step_models`` row with the role of the model it ran on.
    """
    tried_ids = {id(b) for b in tried}
    target = next((b for b in backups if b.usable and id(b) not in tried_ids), None)
    streaming = tried[-1] if tried else None
    which = "backup" if target is not None else "same"
    reason = _stream_reset_reason(exc)
    primary_display = (
        model_label(primary_model).display_name if primary_model is not None else same_model_name
    )
    if streaming is not None:
        from_display = streaming.display_name or streaming.name
    else:
        from_display = primary_display
    regen_on = target if target is not None else streaming
    if target is not None:
        to_model_name = target.name
    else:
        to_model_name = streaming.name if streaming is not None else same_model_name
    to_display = (
        (regen_on.display_name or regen_on.name) if regen_on is not None else primary_display
    )
    regen_role = _backup_role(backups, regen_on) if regen_on is not None else None
    logger.warning(
        "Final answer dropped mid-stream (%s: %s) — regenerating once on %s model %r",
        reason,
        _failure_name(exc),
        which,
        to_model_name,
    )
    reset_cb = _stream_reset_cb.get()
    if reset_cb is not None:
        await reset_cb(reason, which)
    if audit_event_id is not None and seq is not None:
        write_trace_event(
            audit_event_id,
            seq[0],
            TraceEventType.LLM_STREAM_REGENERATED,
            actor,
            {
                "reason": reason,
                "model": which,
                "from_model": from_model_name or getattr(exc, "model_name", None),
                "from_model_display_name": from_display,
                "to_model": to_model_name,
                "to_model_display_name": to_display,
                "status_code": _status_of(exc) if isinstance(exc, Exception) else None,
                "error_kind": _kind_of(exc),
                "error": _failure_name(exc),
            },
        )
        seq[0] += 1
    role_token = _model_role.set(regen_role)
    try:
        if target is not None:
            return await regenerate(target.model)
        return await regenerate(streaming.model if streaming is not None else None)
    except Exception as regen_exc:
        if not stream_failure_regenerable(regen_exc):
            raise
        logger.warning(
            "Regenerated answer failed too (%s) — ending the turn", type(regen_exc).__name__
        )
        raise AnswerRegenerationFailedError(to_model_name) from regen_exc
    finally:
        _model_role.reset(role_token)


def _retry_reporter(
    entry: "_StepModel",
    model_in_use: Any,
    *,
    audit_event_id: UUID | None,
    seq: list[int] | None,
    actor: str,
) -> Callable[[RetryEvent], Awaitable[None]]:
    """The model call's ``on_retry``: every retry, at either
    level, is counted in the step's ``llm_step_models`` row and — with a
    trace — written as one ``llm_retrying`` row, which also sends the turn's
    ``recovery`` frame (``backend/api/chat.py``)."""

    async def _on_retry(event: RetryEvent) -> None:
        entry.retry()
        if audit_event_id is None or seq is None:
            return
        payload: dict[str, Any] = {
            "model_name": event.model_name or model_identifier(model_in_use),
            # What Detailed view names it by.
            "model_display_name": _display_name(model_in_use),
            "status_code": event.status_code,
            # An in-stream provider error's kind.
            "error_kind": event.error_kind,
            "attempt": event.attempt,
            "max_attempts": event.max_attempts,
            "wait_ms": event.wait_ms,
            # The earlier name of `wait_ms`, kept for one release.
            "retry_after_ms": event.wait_ms,
            "wait_source": event.wait_source,
        }
        if event.rate_limit:
            payload["rate_limit"] = event.rate_limit
        write_trace_event(audit_event_id, seq[0], TraceEventType.LLM_RETRYING, actor, payload)
        seq[0] += 1

    return _on_retry


async def _loop_sleep(seconds: float) -> None:
    """The run loop's retry wait (a seam for tests): an ``asyncio.sleep``,
    so a cancelled turn or a closed socket cancels it."""
    await asyncio.sleep(seconds)


async def _retry_or_raise(
    exc: Exception,
    *,
    call: RetryCall,
    entry: "_StepModel",
    agent: Any,
    blocked: bool,
    agent_purpose: str = "unknown",
) -> None:
    """The run loop's level of a model call's retries: return
        after waiting when *exc* may be retried by re-running the call, else
        raise. It sees only what the transport cannot — an error inside a 200
        stream, a connection that dropped after the response started, a
        provider with no HTTP client of ours (xAI, Hugging Face) — and what the
        transport handed back once it stopped.

        - Not temporary, or *blocked* (the final answer has started streaming
    the Admin Assistant ran a write — ``rerun_allowed``): the
          error propagates unchanged.
        - The transport stopped because the provider asked for a wait over the
          model's cap: ``LLMTransientError`` with ``requested_wait_ms`` — the
          backups take over (``retry_after_exceeds_cap``).
        - The call's budget is spent (at either level): ``LLMTransientError``.
          A reply that hit the model's output limit gets at most
          ONE retry, within the model's budget (none when it is 0).
        - Otherwise one retry of the budget, waited by the model's wait rule —
          Retry-After never applies at this level."""
    if not _is_transient(exc) or blocked:
        entry.fail(exc)
        raise exc
    model_name = _model_name_of(exc, agent)
    # Output retries share the one-retry flag: a call gets one such retry,
    # whichever of the two failures it was.
    output_limit = is_output_limit(exc) or is_output_retries_exhausted(exc)
    if is_output_retries_exhausted(exc):
        # One WARNING line, no traceback (the rate is measured from it): the
        # model and what the call was for, never the model's text.
        logger.warning(
            "Model %s exhausted its output retries (call purpose: %s)",
            model_name,
            agent_purpose,
        )
    if (
        call.over_cap_wait_ms is not None
        or call.remaining <= 0
        or (output_limit and call.output_limit_retried)
    ):
        entry.fail(exc)
        raise LLMTransientError(
            model_name=model_name,
            status_code=_status_of(exc),
            attempts=call.used + 1,
            error_kind=_kind_of(exc),
            requested_wait_ms=call.over_cap_wait_ms,
            requested_wait_source=call.over_cap_wait_source,
        ) from exc
    attempt = call.take()
    call.output_limit_retried = call.output_limit_retried or output_limit
    wait_s, source = backoff_wait(call.settings, attempt)
    event = RetryEvent(
        attempt=attempt,
        max_attempts=call.settings.max_retries,
        wait_ms=int(wait_s * 1000),
        wait_source=source,
        status_code=_status_of(exc),
        error=_failure_name(exc),
        level="loop",
        model_name=model_name,
        error_kind=_kind_of(exc),
    )
    if event.error_kind != FAILURE_KIND_OUTPUT_RETRIES:  # logged above
        logger.warning(
            "LLM transient error (%s status=%s kind=%s) — retry %d of %d in %dms",
            model_name,
            event.status_code,
            event.error_kind,
            attempt,
            event.max_attempts,
            event.wait_ms,
        )
    await call.notify(event)
    # The caller's DB session is committed before the
    # wait, so it holds no pooled connection "idle in transaction".
    await call.release()
    await _loop_sleep(wait_s)


async def run_agent_with_retry(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    actor: str = "supervisor",
    agent_purpose: str = "unknown",
    **kwargs: Any,
) -> Any:
    """``_run_agent_with_retry`` inside the step of *agent_purpose* (the open one, else a one-call
    step whose ``llm_step_models`` row
    is written when the call ends."""
    with _step_scope(agent_purpose, audit_event_id=audit_event_id, seq=seq, actor=actor):
        return await _run_agent_with_retry(
            agent,
            input,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            agent_purpose=agent_purpose,
            **kwargs,
        )


async def _run_agent_with_retry(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    actor: str = "supervisor",
    agent_purpose: str = "unknown",
    usage_out: list[dict] | None = None,
    usage_limits: UsageLimits | None = None,
    text_streamer: FinalTextStreamer | None = None,
    rerun_allowed: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> Any:
    """Run ``agent.run(input, **kwargs)`` with the running model's retries on
    a temporary error: ONE budget of its ``max_retries`` for the
    call, shared by its client's transport (a failed HTTP request re-sent on
    its own) and this loop (the whole run re-run — only for what the
    transport cannot see; ``_retry_or_raise``). At most ``max_retries + 1``
    requests, whichever level failed.

    ``rerun_allowed``: when given and it
    returns ``False`` after a failure, the run is NOT retried — the error
    propagates unchanged. The Admin Assistant passes it so a turn is never
    re-run from its prompt once a mutating admin tool has executed (a
    re-run could re-propose the same write).

    ``text_streamer`` streams the run's final answer as it is
    written, when the model used can stream; once the final answer has
    started streaming (``text_streamer.emitted``), a failure re-raises
    unchanged — no retry, since the client already shows part of the
    answer. Text a tool round sent (a long preamble) does not count.

    Extra keyword arguments (e.g. ``message_history``) are forwarded to every
    ``agent.run`` call. When ``audit_event_id`` and ``seq`` are provided, emits
    a ``llm_retrying`` trace event before every retry, at either level, and
    increments ``seq[0]``.

    When ``debug_mode_ctx`` is active and ``audit_event_id`` is set, emits a
    stream-only ``LLM_REQUEST_PAYLOAD`` trace event before calling the model.
    The payload includes ``tools`` (function-tool names), ``output_tools``
    (structured-output tool schemas, including closed-set enum values for
    ``skill_name`` routing), ``system_prompt``,
    ``message``, ``message_history``, and ``model_name``.

    When ``usage_out`` is provided, appends
    ``{"agent_purpose": agent_purpose, **_usage_to_jsonable(result.usage)}``
    after a successful run. Usage capture is fully defensive — never raises.

    ``usage_limits`` overrides the default ``UsageLimits(request_limit=LLM_REQUEST_LIMIT)``
    for both the primary and retry attempt. Used by the multi-step Subagent tool
    loop to raise the request budget in lockstep with its
    ``tool_calls_limit``; every other caller leaves this unset and keeps the
    tight ``LLM_REQUEST_LIMIT`` safety net — see the "request_limit trap" note
    in ``backend/constants.py`` / ``ARCHITECTURE.md``.

    Raises ``LLMTransientError`` once the budget is spent (or the provider
    asked for a wait over the model's cap — ``requested_wait_ms``); a
    non-transient exception from either attempt propagates unchanged.
    """
    effective_limits = (
        usage_limits if usage_limits is not None else UsageLimits(request_limit=LLM_REQUEST_LIMIT)
    )
    history_kind = getattr(kwargs.get("history_fit"), "kind", None)
    given_kwargs = dict(kwargs)
    kwargs, sent_chars, _ = await _prepare_history(
        agent,
        input,
        kwargs,
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
        usage_out=usage_out,
    )
    debug = debug_mode_ctx.get() and audit_event_id is not None and seq is not None
    _write_request_payload(agent, input, kwargs, agent_purpose, audit_event_id, seq, actor)

    model_in_use = kwargs.get("model") or agent.model
    kwargs = _with_stream_handler(kwargs, text_streamer, model_in_use)

    # Every run is recorded in the step's `llm_step_models` row.
    entry = _current_step().begin(model_in_use)
    # ONE retry budget for this model call (the running model's
    # own `max_retries`), shared by its client's transport and this loop.
    on_retry = _retry_reporter(
        entry, model_in_use, audit_event_id=audit_event_id, seq=seq, actor=actor
    )
    reactive_done = False
    with retry_call(
        retry_policy_of(model_in_use),
        on_retry=on_retry,
        before_wait=_release_session_before_wait,
    ) as call:
        while True:
            call.over_cap_wait_ms = None
            # The connection goes back to the pool
            # for as long as the model takes.
            await release_turn_session()
            try:
                result = await _provider_errors_normalised(
                    agent.run(
                        input,
                        usage_limits=effective_limits,
                        **_output_retries_kwargs(model_in_use, kwargs),
                        **kwargs,
                    ),
                    model_in_use,
                )
            except Exception as exc:
                _note_failed_attempt(usage_out, exc, agent_purpose, model_in_use, history_kind)
                blocked = (text_streamer is not None and text_streamer.emitted) or (
                    rerun_allowed is not None and not rerun_allowed()
                )
                # The model rejected the request as too long - fold
                # half of what was sent into the summary and send it again, once.
                if (
                    not reactive_done
                    and not blocked
                    and given_kwargs.get("history_fit") is not None
                    and _context_window_exceeded(exc)
                ):
                    reactive_done = True
                    retried, retried_chars, folded = await _prepare_history(
                        agent,
                        input,
                        given_kwargs,
                        audit_event_id=audit_event_id,
                        seq=seq,
                        actor=actor,
                        usage_out=usage_out,
                        reactive=True,
                    )
                    # Only when the request really shrank (characters, not message
                    # count: a summary can be bigger than the few messages it replaces).
                    if folded and retried_chars < sent_chars:
                        sent_chars = retried_chars
                        kwargs = _with_stream_handler(retried, text_streamer, model_in_use)
                        _write_request_payload(
                            agent, input, kwargs, agent_purpose, audit_event_id, seq, actor
                        )
                        continue
                await _retry_or_raise(
                    exc,
                    call=call,
                    entry=entry,
                    agent=agent,
                    blocked=blocked,
                    agent_purpose=agent_purpose,
                )
                continue
            break

    entry.ok(result.usage)
    _note_final_answer(
        result.all_messages(),
        agent_purpose=agent_purpose,
        model=model_in_use,
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
    )
    # Surface output-validation retries (closed-set enum auto-corrections) in detailed view.
    if audit_event_id is not None and seq is not None:
        _emit_output_validation_retries(
            result,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            agent_purpose=agent_purpose,
        )
    if debug:
        _model_name = getattr(agent.model, "model_name", repr(agent.model))
        _usage = _usage_to_jsonable(result.usage)
        write_trace_event(
            audit_event_id,
            seq[0],
            TraceEventType.LLM_RESPONSE_PAYLOAD,
            actor,
            {
                "agent_purpose": agent_purpose,
                "model_name": _model_name,
                "actor": actor,
                "response": str(result.output),
                "usage": _usage,
                "messages": _messages_to_debug(result.all_messages()),
            },
        )
        seq[0] += 1
    if usage_out is not None:
        try:
            usage_out.append(
                _usage_entry(
                    agent_purpose,
                    _usage_to_jsonable(result.usage),
                    input_chars=sent_chars,
                    input=input,
                    model=model_in_use,
                    history_kind=history_kind,
                )
            )
        except Exception:
            pass
    return result


async def run_agent_streaming(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    actor: str = "supervisor",
    agent_purpose: str = "unknown",
    **kwargs: Any,
) -> str:
    """``_run_agent_streaming`` inside the step of *agent_purpose* — see
    ``run_agent_with_retry``."""
    with _step_scope(agent_purpose, audit_event_id=audit_event_id, seq=seq, actor=actor):
        return await _run_agent_streaming(
            agent,
            input,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            agent_purpose=agent_purpose,
            **kwargs,
        )


async def _run_agent_streaming(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    *,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    actor: str = "supervisor",
    agent_purpose: str = "unknown",
    usage_out: list[dict] | None = None,
    usage_limits: UsageLimits | None = None,
    **kwargs: Any,
) -> str:
    """Stream ``agent.run_stream(input, **kwargs)``, returning the full accumulated text.

    Emits each text delta via ``_text_chunk_cb`` as it arrives.  If a transient
    error occurs before the first chunk is emitted, retries per the model's
    budget (safe because no partial text has been sent to the
    client).  After the first chunk is emitted
    the stream is already visible to the user — transient errors raise immediately.

    Raises ``LLMTransientError`` once the budget is spent (pre-first-chunk only).

    When ``debug_mode_ctx`` is active and ``audit_event_id`` is set, emits a
    stream-only ``LLM_REQUEST_PAYLOAD`` trace event before calling the model.
    The payload includes ``tools`` (function-tool names), ``output_tools``
    (structured-output tool schemas, including closed-set enum values for
    ``skill_name`` routing), ``system_prompt``,
    ``message``, ``message_history``, and ``model_name``.

    When ``usage_out`` is provided, appends usage after the stream completes.
    Usage capture is fully defensive — never raises.

    ``usage_limits`` overrides the default ``UsageLimits(request_limit=LLM_REQUEST_LIMIT)``
    — see ``run_agent_with_retry`` for the rationale.
    """
    effective_limits = (
        usage_limits if usage_limits is not None else UsageLimits(request_limit=LLM_REQUEST_LIMIT)
    )
    history_kind = getattr(kwargs.get("history_fit"), "kind", None)
    given_kwargs = dict(kwargs)
    kwargs, sent_chars, _ = await _prepare_history(
        agent,
        input,
        kwargs,
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
        usage_out=usage_out,
    )
    debug = debug_mode_ctx.get() and audit_event_id is not None and seq is not None
    if debug:
        introspected = introspect_agent_for_trace(agent)
        model_name = getattr(agent.model, "model_name", repr(agent.model))
        write_trace_event(
            audit_event_id,
            seq[0],
            TraceEventType.LLM_REQUEST_PAYLOAD,
            actor,
            {
                "agent_purpose": agent_purpose,
                "system_prompt": introspected["system_prompt"],
                "message": _input_for_trace(input),
                "message_history": _history_to_readable(kwargs.get("message_history")),
                "model_name": model_name,
                "actor": actor,
                "tools": introspected["tool_names"],
                "output_tools": introspected["output_tools"],
            },
        )
        seq[0] += 1

    cb = _text_chunk_cb.get()
    emitted = False
    _last_stream_messages: list = []
    _last_stream_usage: Any = None
    model_in_use = kwargs.get("model") or agent.model
    # Recorded in the step's `llm_step_models` row.
    entry = _current_step().begin(model_in_use)

    async def _do_stream() -> str:
        nonlocal emitted, _last_stream_messages, _last_stream_usage
        chunks: list[str] = []
        async with agent.run_stream(
            input,
            usage_limits=effective_limits,
            **_output_retries_kwargs(model_in_use, kwargs),
            **kwargs,
        ) as result:
            async for chunk in result.stream_text(delta=True):
                chunks.append(chunk)
                if cb is not None:
                    emitted = True
                    await cb(chunk)
            # Capture messages and usage after the stream closes.
            try:
                _last_stream_messages = result.all_messages()
            except Exception:
                _last_stream_messages = []
            try:
                _last_stream_usage = result.usage
            except Exception:
                _last_stream_usage = None
        return "".join(chunks)

    # One retry budget for this model call, shared by its
    # client's transport and this loop (see ``_run_agent_with_retry``).
    on_retry = _retry_reporter(
        entry, model_in_use, audit_event_id=audit_event_id, seq=seq, actor=actor
    )
    reactive_done = False
    with retry_call(
        retry_policy_of(model_in_use),
        on_retry=on_retry,
        before_wait=_release_session_before_wait,
    ) as call:
        while True:
            call.over_cap_wait_ms = None
            # No connection held across the stream.
            await release_turn_session()
            try:
                accumulated = await _provider_errors_normalised(_do_stream(), model_in_use)
            except Exception as exc:
                _note_failed_attempt(usage_out, exc, agent_purpose, model_in_use, history_kind)
                # Too long for the model - fold half of what was sent
                # into the summary and stream again, once (nothing was sent yet).
                if (
                    not reactive_done
                    and not emitted
                    and given_kwargs.get("history_fit") is not None
                    and _context_window_exceeded(exc)
                ):
                    reactive_done = True
                    retried, retried_chars, folded = await _prepare_history(
                        agent,
                        input,
                        given_kwargs,
                        audit_event_id=audit_event_id,
                        seq=seq,
                        actor=actor,
                        usage_out=usage_out,
                        reactive=True,
                    )
                    # Only when the request really shrank (characters, not count).
                    if folded and retried_chars < sent_chars:
                        sent_chars = retried_chars
                        kwargs = retried
                        _write_request_payload(
                            agent, input, kwargs, agent_purpose, audit_event_id, seq, actor
                        )
                        continue
                # After a chunk reached the client the failure
                # propagates unchanged — the caller regenerates the answer;
                # wrapping it would move to a backup and append a whole
                # second answer after the half-sentence already shown.
                await _retry_or_raise(
                    exc,
                    call=call,
                    entry=entry,
                    agent=agent,
                    blocked=emitted,
                    agent_purpose=agent_purpose,
                )
                continue
            break

    entry.ok(_last_stream_usage)
    _note_final_answer(
        _last_stream_messages,
        agent_purpose=agent_purpose,
        model=model_in_use,
        audit_event_id=audit_event_id,
        seq=seq,
        actor=actor,
    )
    # Surface output-validation retries for structured streaming (rarely applies to
    # text-output streaming, but consistent with the non-streaming path).
    if audit_event_id is not None and seq is not None and _last_stream_messages:

        class _StreamResultProxy:
            def all_messages(self) -> list:
                return _last_stream_messages

        _emit_output_validation_retries(
            _StreamResultProxy(),
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            agent_purpose=agent_purpose,
        )
    if debug:
        _model_name = getattr(agent.model, "model_name", repr(agent.model))
        write_trace_event(
            audit_event_id,
            seq[0],
            TraceEventType.LLM_RESPONSE_PAYLOAD,
            actor,
            {
                "agent_purpose": agent_purpose,
                "model_name": _model_name,
                "actor": actor,
                "response": accumulated,
                "messages": _messages_to_debug(_last_stream_messages),
            },
        )
        seq[0] += 1
    if usage_out is not None and _last_stream_usage is not None:
        try:
            usage_out.append(
                _usage_entry(
                    agent_purpose,
                    _usage_to_jsonable(_last_stream_usage),
                    input_chars=sent_chars,
                    input=input,
                    model=model_in_use,
                    history_kind=history_kind,
                )
            )
        except Exception:
            pass
    return accumulated


# ---------------------------------------------------------------------------
# Fallback wrappers (wrap the existing helpers — do not rewrite them)
# ---------------------------------------------------------------------------


def _aggregate_usage(calls: list[dict]) -> dict | None:
    """Aggregate a list of per-call usage dicts into a single summary dict.

    Returns ``{"input_tokens": total, "output_tokens": total, "requests": total,
    "calls": [per-call dicts]}`` or ``None`` when the list is empty.
    Sums defensively — missing or non-numeric fields are treated as zero.

    Does not sum or otherwise touch a per-call ``cost`` (added by pydantic-ai
    2.x, see ``_usage_to_jsonable``) — it's passed through unchanged inside
    each ``calls`` entry. That's still safe to JSON-serialise: every dict in
    *calls* was built by a ``run_agent_with_retry``/``run_agent_streaming``
    ``usage_out.append(...)`` call, which already ran ``_usage_to_jsonable``
    (Decimal -> float) before it ever reached this list, so the coercion has
    already happened by the time it enters aggregation.
    """
    if not calls:
        return None
    total_input = 0
    total_output = 0
    total_requests = 0
    for c in calls:
        total_input += int(c.get("input_tokens") or 0)
        total_output += int(c.get("output_tokens") or 0)
        total_requests += int(c.get("requests") or 0)
    return {
        "input_tokens": total_input,
        "output_tokens": total_output,
        "requests": total_requests,
        "calls": calls,
    }


async def run_agent_with_retry_fallback(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    *,
    backups: Sequence[Backup] = (),
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    actor: str = "supervisor",
    agent_purpose: str = "unknown",
    usage_out: list[dict] | None = None,
    usage_limits: UsageLimits | None = None,
    text_streamer: FinalTextStreamer | None = None,
    attempts: list[Backup] | None = None,
    rerun_allowed: Callable[[], bool] | None = None,
    **kwargs: Any,
) -> Any:
    """Run ``run_agent_with_retry`` on the agent's model; when it fails —
    ``LLMTransientError`` (its retries spent) or a hard ``ModelHTTPError``
    — walk *backups*, the setting's EXPANDED backup list (``_walk_backups``): each usable backup
    gets a fresh
    ``run_agent_with_retry`` (a fresh budget of its own ``max_retries``) via a
    per-run ``model=`` override; an unusable one is skipped and traced.
    No backups: the failure propagates unchanged.

    ``text_streamer`` is forwarded to every attempt; once the final answer
    has started streaming (``text_streamer.emitted`` — a tool round's
    preamble does not count) no backup is called (the error propagates for the regeneration).

    A backup that cannot read *input*'s attachments arrives
    skipped (``attachments_unreadable``); when no backup could be called
    because of it, ``FallbackCannotReadAttachmentsError`` is raised in place
    of a provider rejection. ``usage_out`` / ``usage_limits`` are forwarded
    to every attempt. *attempts* collects the backups called (for the regeneration);
    *rerun_allowed* returning ``False`` stops every retry
    and hop (see ``run_agent_with_retry``).
    """
    primary_model_name = getattr(agent.model, "model_name", repr(agent.model))
    common: dict[str, Any] = {
        "audit_event_id": audit_event_id,
        "seq": seq,
        "actor": actor,
        "agent_purpose": agent_purpose,
        "usage_out": usage_out,
        "usage_limits": usage_limits,
        "text_streamer": text_streamer,
        "rerun_allowed": rerun_allowed,
        **kwargs,
    }

    def _stop() -> bool:
        return (text_streamer is not None and text_streamer.emitted) or (
            rerun_allowed is not None and not rerun_allowed()
        )

    async def _on(backup: Backup) -> Any:
        return await run_agent_with_retry(agent, input, model=backup.model, **common)

    # The primary and every backup called are one step's models.
    with _step_scope(agent_purpose, audit_event_id=audit_event_id, seq=seq, actor=actor):
        _trace_leading_skips(backups, audit_event_id=audit_event_id, seq=seq, actor=actor)
        try:
            return await run_agent_with_retry(agent, input, **common)
        except (LLMTransientError, ModelHTTPError) as primary_exc:
            if _stop():
                raise
            failed = primary_exc

        return await _walk_backups(
            failed,
            primary_model_name,
            backups,
            _on,
            primary_model=agent.model,
            shown=_stop,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            attempts=attempts,
        )


async def run_agent_streaming_fallback(
    agent: Any,
    input: str | list[str | BinaryContent],  # noqa: A002
    *,
    backups: Sequence[Backup] = (),
    fallback_input: str | list[str | BinaryContent] | None = None,
    audit_event_id: UUID | None = None,
    seq: list[int] | None = None,
    actor: str = "supervisor",
    agent_purpose: str = "unknown",
    usage_out: list[dict] | None = None,
    usage_limits: UsageLimits | None = None,
    **kwargs: Any,
) -> str:
    """Stream with fallback: when the primary fails BEFORE any chunk reached
    the client (``LLMTransientError`` — ``run_agent_streaming`` raises it
    only pre-chunk — or a hard ``ModelHTTPError``), walk *backups* (``_walk_backups``: each its own
    retry budget,
    unusable ones skipped and traced). After a chunk no backup takes over.

    ``fallback_input``, when given, is what a backup receives
    in place of *input* — the caller leaves out what a backup cannot read
    but the turn can do without (a tool-returned image). A backup that
    cannot read an attachment the turn cannot do without arrives skipped
    (``attachments_unreadable``), as in ``run_agent_with_retry_fallback``.

    an answer that fails AFTER text reached the client (a
    ``stream_failure_regenerable`` error) is regenerated once
    (``regenerate_final_answer``): a ``stream_reset`` frame, a
    ``llm_stream_regenerated`` trace row, then one more streamed call — on
    the first usable backup not already tried in this call, else the model
    that was streaming; the list is never walked mid-answer. This call has
    no tools, so regenerating it repeats nothing.

    ``usage_out`` is forwarded to every inner ``run_agent_streaming`` call.
    """
    primary_model_name = getattr(agent.model, "model_name", repr(agent.model))
    streaming_model_name = primary_model_name
    common: dict[str, Any] = {
        "audit_event_id": audit_event_id,
        "seq": seq,
        "actor": actor,
        "agent_purpose": agent_purpose,
        "usage_out": usage_out,
        "usage_limits": usage_limits,
        **kwargs,
    }
    backup_input = input if fallback_input is None else fallback_input
    attempts: list[Backup] = []

    # Note whether any chunk reached the client, to tell an
    # answer that dropped mid-stream from one that never showed anything.
    chunk_cb = _text_chunk_cb.get()
    tracker = _ChunkTracker(chunk_cb) if chunk_cb is not None else None

    def _shown() -> bool:
        return tracker is not None and tracker.emitted

    async def _on(backup: Backup) -> str:
        nonlocal streaming_model_name
        streaming_model_name = backup.name
        return await run_agent_streaming(agent, backup_input, model=backup.model, **common)

    async def _primary_then_backups() -> str:
        try:
            return await run_agent_streaming(agent, input, **common)
        except (LLMTransientError, ModelHTTPError) as primary_exc:
            # A non-transient HTTP error before
            # any chunk reaches the backups too. After a chunk no backup
            # takes over — the answer is regenerated after a `stream_reset`.
            if _shown():
                raise
            failed = primary_exc
        return await _walk_backups(
            failed,
            primary_model_name,
            backups,
            _on,
            primary_model=agent.model,
            shown=_shown,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
            attempts=attempts,
        )

    # The regeneration's own history is fitted to the model that
    # writes it, and its trace row says it is a regeneration.
    regen_common = dict(common)
    if isinstance(regen_common.get("history_fit"), HistoryFit):
        regen_common["history_fit"] = dataclasses.replace(
            regen_common["history_fit"], kind="regenerate"
        )

    async def _regenerate(model: Any | None) -> str:
        if model is None:
            return await run_agent_streaming(agent, input, **regen_common)
        return await run_agent_streaming(agent, backup_input, model=model, **regen_common)

    # The primary, every backup called and a regeneration are
    # one step's models.
    with _step_scope(agent_purpose, audit_event_id=audit_event_id, seq=seq, actor=actor):
        _trace_leading_skips(backups, audit_event_id=audit_event_id, seq=seq, actor=actor)
        token = _text_chunk_cb.set(tracker) if tracker is not None else None
        try:
            return await _primary_then_backups()
        except Exception as exc:
            if tracker is None or not tracker.emitted or not stream_failure_regenerable(exc):
                raise
            dropped = exc
        finally:
            if token is not None:
                _text_chunk_cb.reset(token)

        return await regenerate_final_answer(
            dropped,
            regenerate=_regenerate,
            from_model_name=streaming_model_name,
            backups=backups,
            same_model_name=primary_model_name,
            tried=attempts,
            primary_model=agent.model,
            audit_event_id=audit_event_id,
            seq=seq,
            actor=actor,
        )
