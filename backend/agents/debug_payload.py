"""The DEBUG ``llm_request_payload``: what a model call was actually sent.

``TrackedModel`` (``backend/activity/tracked_model.py``) wraps every model the registry
builds, so pydantic-ai hands it the exact messages (``ModelRequest.instructions`` and any
system prompt part included) and the ``ModelRequestParameters`` with each tool's name,
description and parameter schema of every model request. ``build_request_payload`` turns
those into the payload; nothing is reconstructed from the agent's internals.

The run helpers in ``backend.agents.llm`` open a ``RequestCapture`` (a ``ContextVar``) around
a run only for a debug turn: no capture, nothing is built and nothing is emitted. The payload
is stream-only (``backend.telemetry.writer`` never persists it).

The history converter (``messages_to_debug``) is shared with the response payload.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from uuid import UUID

from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    SystemPromptPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import ModelRequestParameters

from backend.agents._history import estimate_tokens, messages_chars
from backend.constants import CHARS_PER_TOKEN, DEBUG_TRUNCATION_CHARS
from backend.db.constants import TraceEventType
from backend.providers.labels import ModelLabel, model_identifier
from backend.telemetry.writer import write_trace_event

logger = logging.getLogger(__name__)

#: Why a payload has no system prompt text.
SYSTEM_PROMPT_NONE = "none"
SYSTEM_PROMPT_UNREADABLE = "unreadable"


@dataclasses.dataclass
class RequestCapture:
    """Where and how one run's model requests are recorded (debug turns only)."""

    audit_event_id: UUID
    seq: list[int]
    actor: str
    agent_purpose: str
    #: ``id`` of every part of the history the run started from; the run's own prompt follows.
    history_part_ids: frozenset[int] = frozenset()
    #: Keeps those parts alive, so an ``id`` is never reused while the run is going.
    history: Sequence[ModelMessage] = ()
    #: The run's input as text, used when its prompt cannot be found in the messages.
    message: str = ""
    #: ``primary`` or ``backup`` (``backup_position`` = its place in the list).
    role: str = "primary"
    backup_position: int | None = None
    #: Characters per token the history was sized with.
    chars_per_token: float = float(CHARS_PER_TOKEN)
    #: Whether this purpose's calls can write the employee's final answer.
    final_answer: bool = False
    #: Model requests made so far under this capture (1-based in the payload).
    calls: int = 0


request_capture_ctx: ContextVar[RequestCapture | None] = ContextVar(
    "request_capture_ctx", default=None
)


@contextmanager
def capture_requests(capture: RequestCapture | None) -> Iterator[None]:
    """Record the model requests made inside the block (``None`` = record nothing)."""
    token = request_capture_ctx.set(capture)
    try:
        yield
    finally:
        request_capture_ctx.reset(token)


# -- message conversion (shared with the response payload) ------------------------


def input_for_trace(input: Any) -> str:  # noqa: A002
    """A model input (text, or a list of text and attachments) as one string: a
    ``BinaryContent`` shows as ``[image: <media type>]``."""
    if isinstance(input, str):
        return input
    if isinstance(input, Sequence):
        parts: list[str] = []
        for item in input:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, BinaryContent):
                parts.append(f"[image: {item.media_type}]")
            else:
                parts.append(str(item))
        return " ".join(parts)
    return str(input)


def retry_feedback_of(part: Any) -> tuple[Any, str | None] | None:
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


def retry_feedback_text(content: Any) -> str:
    """A retry's content as one line: error details as ``loc: msg`` pairs."""
    if isinstance(content, list):
        return "; ".join(f"{e.get('loc', '')}: {e.get('msg', '')}" for e in content)
    return str(content)


def _cut(text: str, entry: dict[str, Any]) -> str:
    """*text* cut at ``DEBUG_TRUNCATION_CHARS``; the entry then says how long it really was."""
    if len(text) > DEBUG_TRUNCATION_CHARS:
        entry["chars"] = len(text)
    return text[:DEBUG_TRUNCATION_CHARS]


def messages_to_debug(all_messages: Sequence[ModelMessage]) -> list[dict]:
    """Convert pydantic-ai messages to a compact, readable list for a debug payload.

    One entry per part: the employee's text (``user``), the model's text
    (``assistant``) or reasoning (``thinking``), a tool call with its arguments
    (``tool_call``), a tool's result with the tool's name (``tool_return``) and retry
    feedback (``retry_feedback``: a retried ``ToolReturnPart``, a ``RetryFeedbackPart`` or a
    legacy ``RetryPromptPart``). A system prompt part is not an entry - the request payload
    carries the system prompt on its own. A tool result or reply cut at
    ``DEBUG_TRUNCATION_CHARS`` has a ``chars`` field with its full length.
    """
    out: list[dict] = []
    for msg in all_messages:
        if isinstance(msg, ModelRequest):
            for part in msg.parts:
                if isinstance(part, UserPromptPart):
                    out.append({"kind": "user", "content": input_for_trace(part.content)})
                elif (retry := retry_feedback_of(part)) is not None:
                    entry: dict[str, Any] = {
                        "kind": "retry_feedback",
                        "feedback": retry_feedback_text(retry[0]),
                    }
                    if retry[1]:
                        entry["tool_name"] = retry[1]
                    out.append(entry)
                elif isinstance(part, ToolReturnPart):
                    entry = {"kind": "tool_return", "tool_name": part.tool_name}
                    entry["content"] = _cut(part.model_response_str(), entry)
                    out.append(entry)
        elif isinstance(msg, ModelResponse):
            for part in msg.parts:
                if isinstance(part, ToolCallPart):
                    args = part.args
                    if not isinstance(args, dict):
                        try:
                            args = json.loads(args) if args else {}
                        except Exception:
                            args = str(args)
                    out.append({"kind": "tool_call", "tool_name": part.tool_name, "args": args})
                elif hasattr(part, "content") and part.content:
                    entry = {"kind": "thinking" if isinstance(part, ThinkingPart) else "assistant"}
                    entry["content"] = _cut(str(part.content), entry)
                    out.append(entry)
    return out


# -- the request payload ------------------------------------------------------------


def _system_prompt(messages: Sequence[ModelMessage]) -> tuple[str | None, str | None]:
    """``(text, why_not)``: the system prompt the request carries - the newest
    request's instructions and every system prompt part - or why there is none."""
    try:
        texts: list[str] = [
            part.content
            for msg in messages
            if isinstance(msg, ModelRequest)
            for part in msg.parts
            if isinstance(part, SystemPromptPart) and part.content
        ]
        for msg in reversed(messages):
            if isinstance(msg, ModelRequest) and msg.instructions:
                texts.append(msg.instructions)
                break
    except Exception:
        return None, SYSTEM_PROMPT_UNREADABLE
    if not texts:
        return None, SYSTEM_PROMPT_NONE
    return "\n\n".join(texts), None


def _tools(definitions: Sequence[Any]) -> list[dict[str, Any]]:
    return [
        {
            "name": d.name,
            "description": d.description or "",
            "parameters_json_schema": d.parameters_json_schema,
        }
        for d in definitions
    ]


def _split_run(
    messages: Sequence[ModelMessage], capture: RequestCapture
) -> tuple[list[ModelMessage], str | None, list[ModelMessage]]:
    """``(before, prompt, after)``: the messages before the run's own prompt, that prompt's
    text and the run's later messages (its tool calls and their results, retries).

    The boundary is found by the parts themselves: the first part that is not one of the
    history's. When the history ends with an unanswered prompt, pydantic-ai merges the run's
    prompt into that last request, so that request is split between the two sides."""
    known = capture.history_part_ids
    for index, message in enumerate(messages):
        if not isinstance(message, ModelRequest):
            continue
        fresh = [i for i, part in enumerate(message.parts) if id(part) not in known]
        if not fresh:
            continue
        old_parts = list(message.parts[: fresh[0]])
        new_parts = list(message.parts[fresh[0] :])
        before = list(messages[:index])
        if old_parts:
            before.append(dataclasses.replace(message, parts=old_parts))
        prompts = [p for p in new_parts if isinstance(p, UserPromptPart)]
        if not prompts:
            break
        others = [p for p in new_parts if not isinstance(p, UserPromptPart)]
        after = list(messages[index + 1 :])
        if others:
            after.insert(0, dataclasses.replace(message, parts=others, instructions=None))
        return before, "\n".join(input_for_trace(p.content) for p in prompts), after
    return list(messages), None, []


def _tool_chars(tools: Sequence[dict[str, Any]]) -> int:
    return sum(
        len(t["name"])
        + len(t["description"])
        + len(json.dumps(t["parameters_json_schema"], default=str))
        for t in tools
    )


def build_request_payload(
    messages: Sequence[ModelMessage],
    params: ModelRequestParameters,
    capture: RequestCapture,
    *,
    model: Any,
    label: ModelLabel,
) -> dict[str, Any]:
    """The ``llm_request_payload`` of one model request, built from what pydantic-ai
    passed to the model (``messages`` and ``params``)."""
    system_prompt, system_prompt_missing = _system_prompt(messages)
    tools = _tools(params.function_tools)
    output_tools = _tools(params.output_tools)
    before, prompt, after = _split_run(messages, capture)
    if prompt is None:
        prompt = capture.message

    chars = (
        len(system_prompt or "")
        + _tool_chars(tools)
        + _tool_chars(output_tools)
        + messages_chars(messages)
    )
    tokens = estimate_tokens(chars, capture.chars_per_token)
    window = label.context_window
    reserve = label.max_output_tokens
    sizes: dict[str, Any] = {
        "characters": chars,
        "estimated_tokens": tokens,
        "chars_per_token": round(capture.chars_per_token, 2),
        "context_window": window,
        "answer_reserve": reserve,
        "room_tokens": (window - tokens - (reserve or 0)) if window else None,
    }

    payload: dict[str, Any] = {
        "agent_purpose": capture.agent_purpose,
        "actor": capture.actor,
        "model_name": model_identifier(model),
        "model_display_name": label.display_name,
        "provider": label.provider,
        "role": capture.role,
        "call_index": capture.calls,
        "final_answer": capture.final_answer,
        "system_prompt": system_prompt,
        "tools": tools,
        "output_tools": output_tools,
        "history": messages_to_debug(before),
        "message": prompt,
        "after_message": messages_to_debug(after),
        "sizes": sizes,
    }
    if capture.backup_position is not None:
        payload["backup_position"] = capture.backup_position
    if system_prompt_missing:
        payload["system_prompt_missing"] = system_prompt_missing
    return payload


def emit_request_payload(
    messages: Sequence[ModelMessage],
    params: ModelRequestParameters,
    *,
    model: Any,
    label: ModelLabel,
) -> None:
    """Emit the ``llm_request_payload`` of this model request when a debug run is
    capturing; never raises (a broken debug view must not fail the call)."""
    capture = request_capture_ctx.get()
    if capture is None:
        return
    try:
        capture.calls += 1
        payload = build_request_payload(messages, params, capture, model=model, label=label)
        write_trace_event(
            capture.audit_event_id,
            capture.seq[0],
            TraceEventType.LLM_REQUEST_PAYLOAD,
            capture.actor,
            payload,
        )
        capture.seq[0] += 1
    except Exception:
        logger.exception("Could not build the debug request payload")
